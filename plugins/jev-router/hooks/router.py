"""Route eligible Codex child launches using parent-provided task context."""

import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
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
EFFORTS = ("medium", "high", "low", "minimal", "none")
MAX_EVENT_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024
MAX_LOG_BYTES = 1024 * 1024
PREPARATION_TTL = 300
TOKEN = re.compile(r"(?:^|_)jv_([a-f0-9]{32})$")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def allowable_rates(rates):
    return (
        isinstance(rates, list)
        and len(rates) == 3
        and all(type(rate) in (int, float) and 0 <= rate < float("inf") for rate in rates)
    )


def cheaper_models(models, baseline, parent=None):
    if not allowable_rates(baseline):
        return {}
    candidates = {}
    for slug, model in models.items():
        rates = model.get("rates")
        if not allowable_rates(rates) or rates == baseline:
            continue
        if any(candidate > original for candidate, original in zip(rates, baseline)):
            continue
        if parent is not None and not supports_history(model, parent):
            continue
        supported = model.get("efforts", [])
        default = model.get("default_effort")
        effort = default if default in EFFORTS and default in supported else next(
            (level for level in EFFORTS if level in supported), None,
        )
        if effort is not None:
            candidates[slug] = (model, effort)
    return dict(sorted(candidates.items(), key=lambda item: (item[1][0]["rates"], item[0])))


def supports_history(model, parent):
    window = parent.get("context_window")
    candidate_window = model.get("context_window", 0)
    parent_max = parent.get("max_context_window", window)
    candidate_max = model.get("max_context_window", candidate_window)
    parent_percent = parent.get("effective_context_window_percent", 100)
    candidate_percent = model.get("effective_context_window_percent", 100)
    modalities = parent.get("input_modalities")
    return (
        parent.get("multi_agent_version") in ("v2", "v3")
        and model.get("multi_agent_version") == parent["multi_agent_version"]
        and type(window) is int and window > 0
        and candidate_window * candidate_percent >= window * parent_percent
        and candidate_max * candidate_percent >= parent_max * parent_percent
        and bool(modalities)
        and all(modality in model.get("input_modalities", []) for modality in modalities)
    )


def classify(task, candidates, key):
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
        "state": {"task": task},
        "questions": {
            "route": {
                "type": "choice",
                "instructions": (
                    "Choose a cheaper model and effort only when it can likely complete "
                    "the task without rework. Use keep when the task or fit is uncertain."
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


def preparation_dir():
    return Path(tempfile.gettempdir()) / f"jev-router-{getattr(os, 'getuid', lambda: 'user')()}"


def prepare(data):
    task, model, session_id = (data.get(key) for key in ("task", "model", "session_id"))
    if not all(isinstance(value, str) and value.strip() for value in (task, session_id)):
        return {}
    if "model" in data and not (isinstance(model, str) and model.strip() and len(model) <= 256):
        return {}
    if len(task.encode()) > 65536 or len(session_id) > 256:
        return {}
    directory = preparation_dir()
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not directory.is_dir() or directory.is_symlink() or info.st_mode & 0o077:
        return {}
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        return {}
    for path in directory.glob("*.json"):
        try:
            if time.time() - path.stat().st_mtime > PREPARATION_TTL:
                path.unlink()
        except OSError:
            pass
    token = secrets.token_hex(16)
    path = directory / f"{token}.json"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump({"task": task, "model": model, "session_id": session_id, "created": time.time()}, stream)
    return {"task_name_suffix": f"jv_{token}"}


def claim(task_name, session_id, model):
    if not isinstance(task_name, str) or not isinstance(session_id, str) or not session_id:
        return None
    match = TOKEN.search(task_name)
    if not match:
        return None
    source = preparation_dir() / f"{match.group(1)}.json"
    claimed = source.with_name(f"{match.group(1)}.{secrets.token_hex(8)}.claimed")
    try:
        os.rename(source, claimed)
        try:
            data = json.loads(claimed.read_text())
        finally:
            claimed.unlink(missing_ok=True)
        age = time.time() - data["created"]
        if data["session_id"] != session_id or data["model"] != model or not 0 <= age <= PREPARATION_TTL:
            return None
        return data["task"] if isinstance(data["task"], str) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def guidance(event, env):
    session_id = event.get("session_id") if isinstance(event, dict) else None
    if env.get("JEV_ROUTER_MODE") != "route" or not isinstance(session_id, str) or not session_id:
        return {}
    helper = str(Path(__file__).resolve())
    command = subprocess.list2cmdline(["python3", "-B", helper, "prepare"]) if os.name == "nt" else shlex.join(["python3", "-B", helper, "prepare"])
    instructions = (
        "When already delegating, prefer an isolated subagent if a short brief is enough. "
        "Keep inherited history when the task needs it. See the jev-router:route-subagents skill. "
        "For an eligible spawn with an explicit model or a configured routing baseline, invoke "
        f"{command} with JSON on stdin containing session_id={json.dumps(session_id)}, "
        "and task (a concise routing summary for TypeSafe). Include model only if the spawn "
        "specifies a model. Append the returned task_name_suffix to task_name with an underscore. "
        "Send the complete original instructions in message. If preparation fails, launch normally."
    )
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": instructions}}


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
    if mode not in ("route", "probe") or not isinstance(event, dict):
        return {}
    tool_name = event.get("tool_name")
    args = event.get("tool_input")
    if not isinstance(tool_name, str) or tool_name not in SPAWN_NAMES:
        return {}
    if event.get("hook_event_name") != "PreToolUse" or not isinstance(args, dict):
        return {}
    if args.get("agent_type") or args.get("service_tier") not in (None, "standard", "default"):
        return {}
    fork_turns = args.get("fork_turns", "all")
    is_v2 = "fork_context" not in args and fork_turns in ("all", "none")
    is_v1 = args.get("fork_context") is False and "fork_turns" not in args
    if not (is_v2 or is_v1):
        return {}
    requested = args.get("model")
    if "model" in args and not (isinstance(requested, str) and requested.strip()):
        return {}
    parent_model = event.get("model")
    if not isinstance(parent_model, str):
        parent_model = None
    if mode == "probe":
        if not is_v2 or args.get("task_name") != "jev_router_probe":
            return {}
        original = requested or parent_model
        target = env.get("JEV_ROUTER_PROBE_MODEL", "")
        effort = env.get("JEV_ROUTER_PROBE_EFFORT")
        if target == original or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", target) or effort not in EFFORTS:
            return {}
        choice = (target, effort)
    else:
        key = env.get("TYPESAFE_API_KEY")
        task_name = args.get("task_name")
        if not key or not isinstance(task_name, str) or task_name.startswith("keep_"):
            return {}
        # The hook reports the parent model, but cannot tell us the effective Codex subagent default.
        baseline = env.get("JEV_ROUTER_SUBAGENT_BASELINE")
        original = requested or (parent_model if baseline == "inherit" else baseline)
        if not original:
            return {}
        snapshot = catalog.read_snapshot(data_dir)
        models = (snapshot or {}).get("models", {})
        source = models.get(original)
        if not source:
            return {}
        parent = models.get(parent_model, {}) if is_v2 and fork_turns == "all" else None
        candidates = cheaper_models(models, source.get("rates"), parent)
        if not candidates:
            return {}
        task = claim(task_name, event.get("session_id"), requested)
        if not task:
            return {}
        try:
            choice = classify(task, candidates, key)
        except (HTTPException, KeyError, OSError, TypeError, ValueError):
            choice = None
    log_decision(data_dir, mode, original, choice, started)
    if not choice:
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
            and os.environ.get("JEV_ROUTER_MODE") == "route"
            and os.environ.get("TYPESAFE_API_KEY")
        ):
            result = {"refreshed": catalog.refresh(Path(data_dir))}
        elif command == ["route"] and data_dir:
            event = sys.stdin.buffer.read(MAX_EVENT_BYTES + 1)
            if len(event) <= MAX_EVENT_BYTES:
                result = route(json.loads(event), Path(data_dir), os.environ)
        elif command in (["prepare"], ["guide"]):
            event = sys.stdin.buffer.read(MAX_EVENT_BYTES + 1)
            if len(event) <= MAX_EVENT_BYTES:
                data = json.loads(event)
                if isinstance(data, dict):
                    result = prepare(data) if command == ["prepare"] else guidance(data, os.environ)
    except Exception:
        # Router failure should leave Codex's requested launch intact.
        result = {}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
