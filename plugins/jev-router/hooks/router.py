"""Route eligible Codex child launches using parent-provided task context."""

import json
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import time
from http.client import HTTPException
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

import catalog

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None


API_URL = "https://api.typesafe.ai/v1/systemone"
SYSTEM_CONFIG_DIR = Path("/etc/codex")
JEV_MODEL = "jev-1.16.0"
SPAWN_NAMES = {
    "Agent", "spawn_agent", "collaboration.spawn_agent", "collaborationspawn_agent",
    "multi_agent_v1.spawn_agent", "multi_agent_v1spawn_agent",
}
ROUTING_EFFORTS = ("ultra", "max")
PROBE_EFFORTS = ("none", "minimal", "low", "medium", "high", "max", "ultra")
MAX_EVENT_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024
MAX_LOG_BYTES = 1024 * 1024
PREPARATION_TTL = 300
TOKEN = re.compile(r"(?:^|_)jv_([a-f0-9]{32})$")

ROUTING_INSTRUCTIONS = (
    "Choose the lowest-cost compatible model that is likely to complete the stated work "
    "accurately at its assigned reasoning effort. Judge the scope, ambiguity, dependencies, "
    "and verification required. A coding task can fit any tier.\n\n"
    "Luna fits focused coding work with a clear target and an easy way to verify the result. "
    "Examples include finding call sites, auditing project metadata, checking a specific test "
    "failure, and making a small edit with clear acceptance criteria.\n\n"
    "Terra fits scoped work that needs more synthesis across related files or evidence. "
    "Examples include reviewing a patch within one component, comparing an implementation "
    "with its tests, and diagnosing a localized UI issue from code and screenshots.\n\n"
    "Sol fits work that requires coordinating changes across several components or resolving "
    "meaningful ambiguity before implementing and verifying a fix. Examples include tracing "
    "a bug across module boundaries and carrying out a multi-file change with integration tests.\n\n"
    "Astra fits demanding work with sustained reasoning across systems or several plausible "
    "explanations that are expensive to distinguish. Examples include tracing an intermittent "
    "failure across services and evaluating a complex migration with significant correctness tradeoffs.\n\n"
    "Use a higher tier when the brief gives a concrete reason the cheaper option may miss "
    "the required result. Consider the published rates and the likely cost of rework.\n\n"
    "Each alternative has a fixed reasoning effort. Max uses deeper reasoning. Ultra can also "
    "delegate work and add usage. Rates are Standard Codex credits per million tokens, in order "
    "of uncached input / cached input / output."
)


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
        effort = next((level for level in ROUTING_EFFORTS if level in supported), None)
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


def format_rates(rates):
    return " / ".join(str(rate).removesuffix(".0") for rate in rates)


def classify(task, candidates, key, *, original, original_rates, original_effort=None):
    keep_effort = f" with {original_effort} reasoning effort" if original_effort else ""
    criteria = {
        "keep": (
            f"Keep {original}{keep_effort}. Rates: {format_rates(original_rates)}. "
            "Use when no cheaper option is likely to meet the task requirements."
        ),
    }
    options = {}
    alternatives = list(candidates.items())
    if len(alternatives) > 4:
        alternatives = alternatives[:2] + alternatives[-2:]
    for index, (slug, (model, effort)) in enumerate(alternatives, start=1):
        option = f"option_{index}"
        criteria[option] = (
            f"{slug} with fixed {effort} reasoning effort. Rates: {format_rates(model['rates'])}."
        )
        options[option] = (slug, effort)
    body = {
        "model": JEV_MODEL,
        "state": {"task": task},
        "questions": {
            "route": {
                "type": "choice",
                "instructions": ROUTING_INSTRUCTIONS,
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


def read_toml(path):
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(mode):
        raise ValueError("Codex config is not a regular file")
    with path.open("rb") as stream:
        content = stream.read(MAX_EVENT_BYTES + 1)
    if len(content) > MAX_EVENT_BYTES:
        raise ValueError("Codex config is too large to check")
    return tomllib.loads(content.decode("utf-8"))


def raise_walk_error(error):
    if not isinstance(error, FileNotFoundError):
        raise error


def parent_is_baseline(cwd, env):
    if tomllib is None or not isinstance(cwd, str):
        return False
    workspace = Path(cwd)
    if not workspace.is_absolute():
        return False
    home = Path(env["CODEX_HOME"]).expanduser() if env.get("CODEX_HOME") else Path.home() / ".codex"
    system = SYSTEM_CONFIG_DIR
    if os.name == "nt":
        system = Path(env.get("ProgramData", r"C:\ProgramData")) / "OpenAI" / "Codex"
    if not home.is_absolute() or not system.is_absolute():
        return False
    try:
        resolved_workspace = workspace.resolve(strict=True)
        if not resolved_workspace.is_dir():
            return False
        roots = {home, system}
        for directory in (workspace, resolved_workspace):
            roots.update(parent / ".codex" for parent in (directory, *directory.parents))
        # shortcut: hooks only expose the parent model, use the resolved child default when Codex makes it available.
        configs = [root / "config.toml" for root in roots]
        configs.extend(path for path in home.iterdir() if path.name.endswith(".config.toml"))
        configs.extend((system / "managed_config.toml", system / "requirements.toml"))
        for path in configs:
            config = read_toml(path)
            profiles = config.get("profiles", {})
            if not isinstance(profiles, dict):
                return False
            for layer in (config, *profiles.values()):
                if not isinstance(layer, dict):
                    return False
                agents = layer.get("agents", {})
                if not isinstance(agents, dict) or {"default_subagent_model", "default"} & agents.keys():
                    return False
                if layer.get("model_provider", "openai") != "openai" or any(
                    key in layer for key in ("openai_base_url", "model_catalog_json", "config_server")
                ):
                    return False
        for root in roots:
            for directory, _, files in os.walk(root / "agents", onerror=raise_walk_error):
                for name in files:
                    if not name.endswith(".toml"):
                        continue
                    if name == "default.toml" or read_toml(Path(directory) / name).get("name") == "default":
                        return False
    except (OSError, ValueError, RuntimeError):
        return False
    return True


def guidance(event, env):
    session_id = event.get("session_id") if isinstance(event, dict) else None
    if env.get("JEV_ROUTER_MODE") != "route" or not isinstance(session_id, str) or not session_id:
        return {}
    helper = str(Path(__file__).resolve())
    command = subprocess.list2cmdline(["python3", "-B", helper, "prepare"]) if os.name == "nt" else shlex.join(["python3", "-B", helper, "prepare"])
    instructions = (
        "When already delegating, prefer an isolated subagent if a short brief is enough. "
        "Keep inherited history when the task needs it. See the jev-router:route-subagents skill. "
        "For an eligible spawn that specifies a model or uses the parent's model by default, invoke "
        f"{command} with JSON on stdin containing session_id={json.dumps(session_id)}, "
        "and task (a concise routing summary for TypeSafe with scope and required checks). "
        "Include model only if the spawn specifies a model. "
        "Append the returned task_name_suffix to task_name with an underscore. "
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
        if target == original or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", target) or effort not in PROBE_EFFORTS:
            return {}
        choice = (target, effort)
    else:
        key = env.get("TYPESAFE_API_KEY")
        task_name = args.get("task_name")
        if not key or not isinstance(task_name, str) or task_name.startswith("keep_") or not TOKEN.search(task_name):
            return {}
        original = requested
        if requested is None:
            legacy_baseline = env.get("JEV_ROUTER_SUBAGENT_BASELINE", "")
            if not parent_model or legacy_baseline not in ("", "inherit") or not parent_is_baseline(event.get("cwd"), env):
                return {}
            original = parent_model
        snapshot = catalog.read_snapshot(data_dir)
        models = (snapshot or {}).get("models", {})
        source = models.get(original)
        if not source:
            return {}
        parent = models.get(parent_model, {}) if is_v2 and fork_turns == "all" else None
        original_rates = source.get("rates")
        candidates = cheaper_models(models, original_rates, parent)
        if not candidates:
            return {}
        task = claim(task_name, event.get("session_id"), requested)
        if not task:
            return {}
        original_effort = args.get("reasoning_effort")
        if original_effort not in source["efforts"]:
            original_effort = None
        try:
            choice = classify(
                task, candidates, key, original=original, original_rates=original_rates,
                original_effort=original_effort,
            )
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
