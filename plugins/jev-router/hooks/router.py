"""Route eligible Codex child launches without reading session content."""

import json
import os
import re
import sys
import time
from http.client import HTTPException
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

import catalog


API_URL = "https://api.typesafe.ai/v1/systemone"
JEV_MODEL = "jev-1.16.0"
SPAWN_NAMES = {
    "Agent", "spawn_agent", "collaboration.spawn_agent", "collaborationspawn_agent",
    "multi_agent_v1.spawn_agent", "multi_agent_v1spawn_agent",
}
TASK_NAME = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")
SIGNALS = frozenset("""browse catalog check classify collect compare count docs
    document entries evidence explore extract fact facts file files find inspect inventory
    list locate lookup map match measure metadata proof read records references scan
    search sources summarize summary symbols test tests validate verify""".split())
COMPLEX_WORK = frozenset("""architecture audit auth authorization build concurrency create
    debug delete deploy design diagnose edit fix implement incident integration migrate
    keep patch payment performance pinned production refactor regression release replace review
    security ship strategy write""".split())
EFFORTS = ("medium", "high", "low", "minimal", "none")
MAX_EVENT_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024
MAX_LOG_BYTES = 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def allowable_rates(rates):
    return (
        isinstance(rates, list)
        and len(rates) == 3
        and all(type(rate) in (int, float) and 0 <= rate < float("inf") for rate in rates)
    )


def cheaper_models(models, baseline):
    if not allowable_rates(baseline):
        return {}
    candidates = {}
    for slug, model in models.items():
        rates = model.get("rates")
        if not allowable_rates(rates) or rates == baseline:
            continue
        if any(candidate > original for candidate, original in zip(rates, baseline)):
            continue
        supported = model.get("efforts", [])
        default = model.get("default_effort")
        effort = default if default in EFFORTS and default in supported else next(
            (level for level in EFFORTS if level in supported), None,
        )
        if effort is not None:
            candidates[slug] = (model, effort)
    return dict(sorted(candidates.items(), key=lambda item: (item[1][0]["rates"], item[0])))


def task_signals(name):
    if not isinstance(name, str) or len(name) > 80 or not TASK_NAME.fullmatch(name):
        return []
    words = set(name.split("_"))
    signals = sorted(words & SIGNALS)
    if words & COMPLEX_WORK or len(signals) < 2:
        return []
    return signals


def classify(signals, candidates, key):
    criteria = {"keep": "Use the existing model for ambiguous work, judgment, or uncertain fit."}
    options = {}
    alternatives = list(candidates.items())
    if len(alternatives) > 4:
        alternatives = alternatives[:2] + alternatives[-2:]
    for index, (slug, (model, effort)) in enumerate(alternatives, start=1):
        option = f"option_{index}"
        description = " ".join(model.get("description", "").split())[:180]
        criteria[option] = f"{slug} with {effort} reasoning effort. {description}"
        options[option] = (slug, effort)
    body = {
        "model": JEV_MODEL,
        "state": {"task_signals": signals},
        "questions": {
            "route": {
                "type": "choice",
                "instructions": (
                    "Choose a cheaper model and effort only for clearly bounded evidence "
                    "gathering or verification that it can likely complete without rework. "
                    "Use keep when the task signals are insufficient."
                ),
                "criteria": criteria,
            },
        },
    }
    req = Request(API_URL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    req.add_unredirected_header("Authorization", f"Bearer {key}")
    with build_opener(NoRedirect()).open(req, timeout=1.5) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        return None
    answer = json.loads(raw)["answers"]["route"]
    choice = answer.get("choice")
    if answer.get("type") != "choice" or choice not in options:
        return None
    probability = answer["probabilities"][choice]
    confidence = answer.get("confidence")
    if not (type(probability) in (int, float) and 0.85 <= probability <= 1):
        return None
    if not (type(confidence) in (int, float) and 0.70 <= confidence <= 1):
        return None
    return options[choice]


def log_decision(data_dir, mode, original, choice, started):
    path = data_dir / "decisions.jsonl"
    record = {
        "timestamp": time.time(),
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "mode": mode,
        "original_model": original,
        "decision": "keep",
    }
    if choice:
        record.update(decision="candidate", model=choice[0], effort=choice[1])
    try:
        if path.exists() and path.stat().st_size >= MAX_LOG_BYTES:
            return
        data_dir.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record) + "\n")
    except OSError:
        return


def route(event, data_dir, env):
    started = time.monotonic()
    mode = env.get("JEV_ROUTER_MODE", "off")
    if mode not in ("observe", "route", "probe") or not isinstance(event, dict):
        return {}
    tool_name = event.get("tool_name")
    args = event.get("tool_input")
    if not isinstance(tool_name, str) or tool_name not in SPAWN_NAMES:
        return {}
    if event.get("hook_event_name") != "PreToolUse" or not isinstance(args, dict):
        return {}
    if args.get("agent_type") or args.get("service_tier") not in (None, "standard", "default"):
        return {}
    is_v2 = args.get("fork_turns") == "none" and "fork_context" not in args
    is_v1 = args.get("fork_context") is False and "fork_turns" not in args
    if not (is_v2 or is_v1):
        return {}
    original = args.get("model")
    if not isinstance(original, str) or not original:
        return {}
    if mode == "probe":
        if not is_v2 or args.get("task_name") != "jev_router_probe":
            return {}
        target = env.get("JEV_ROUTER_PROBE_MODEL", "")
        effort = env.get("JEV_ROUTER_PROBE_EFFORT")
        if target == original or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", target) or effort not in EFFORTS:
            return {}
        choice = (target, effort)
    else:
        key = env.get("TYPESAFE_API_KEY")
        signals = task_signals(args.get("task_name"))
        if not key or not signals:
            return {}
        snapshot = catalog.read_snapshot(data_dir)
        models = (snapshot or {}).get("models", {})
        source = models.get(original)
        if not source:
            return {}
        candidates = cheaper_models(models, source.get("rates"))
        if not candidates:
            return {}
        try:
            choice = classify(signals, candidates, key)
        except (HTTPException, KeyError, OSError, TypeError, ValueError):
            choice = None
    log_decision(data_dir, mode, original, choice, started)
    if not choice or mode == "observe":
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {**args, "model": choice[0], "reasoning_effort": choice[1]},
        },
    }


def main():
    result = {}
    data_dir = os.environ.get("PLUGIN_DATA")
    command = sys.argv[1:] or ["route"]
    try:
        if (
            command == ["refresh"]
            and data_dir
            and os.environ.get("JEV_ROUTER_MODE") in ("observe", "route")
            and os.environ.get("TYPESAFE_API_KEY")
        ):
            result = {"refreshed": catalog.refresh(Path(data_dir))}
        elif command == ["route"] and data_dir:
            event = sys.stdin.buffer.read(MAX_EVENT_BYTES + 1)
            if len(event) <= MAX_EVENT_BYTES:
                result = route(json.loads(event), Path(data_dir), os.environ)
    except Exception:
        # Router failure should leave Codex's requested launch intact.
        result = {}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
