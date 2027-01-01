import io
import json
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
import router


TASK = "Find the requested files and report their paths"


def model(rates, efforts=None, default="medium"):
    return {
        "rates": rates,
        "efforts": efforts or ["medium", "high"],
        "default_effort": default,
        "description": "Performs focused checks.",
        "multi_agent_version": "v2",
        "context_window": 500000,
        "input_modalities": ["text"],
    }


def event(**kwargs):
    return {
        "hook_event_name": "PreToolUse",
        "session_id": "session-1",
        "tool_name": "collaborationspawn_agent",
        "model": "a-different-root",
        "tool_input": {
            "task_name": "find_files_private_label",
            "message": "a private or sealed message",
            "model": "current-child-model",
            "reasoning_effort": "high",
            "fork_turns": "none",
            **kwargs,
        },
    }


def response(choice="option_1", probability=0.95, **fields):
    return io.BytesIO(json.dumps({"answers": {"route": {
        "type": "choice", "choice": choice,
        "probabilities": {choice: probability}, **fields,
    }}}).encode())


class RouterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name).resolve()
        self.logs = self.path / "logs"
        temp_path = patch.object(router, "preparation_dir", return_value=self.path / "prepare")
        temp_path.start()
        self.addCleanup(temp_path.stop)
        self.user_config = self.path / "codex-home" / "config.toml"
        self.cwd = self.path / "workspace" / "project"
        self.workspace_config = self.cwd.parent / ".codex" / "config.toml"
        self.user_config.parent.mkdir()
        self.cwd.mkdir(parents=True)
        self.workspace_config.parent.mkdir()
        (self.cwd.parent / ".git").mkdir()
        self.env = {
            "JEV_ROUTER_MODE": "route", "TYPESAFE_API_KEY": "test-key",
            "CODEX_HOME": str(self.user_config.parent), "ProgramData": str(self.path / "program-data"),
        }
        system_config = patch.object(router, "SYSTEM_CONFIG_DIR", self.path / "system-config")
        system_config.start()
        self.addCleanup(system_config.stop)
        self.models = {
            "current-child-model": model([100, 10, 600]),
            "available-cheaper-model": model([20, 2, 120], ["high", "max", "ultra"], "high"),
            "cheap-input-only": model([5, 1, 900], ["max"], "max"),
            "costs-the-same": model([100, 10, 600], ["max"], "max"),
        }
        snapshot = patch.object(router.catalog, "read_snapshot", return_value={"models": self.models})
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def prepare_task_name(self, **kwargs):
        suffix = router.prepare({"task": TASK, "session_id": "session-1", **kwargs})["task_name_suffix"]
        return "find_files_" + suffix

    def prepared_event(self, **kwargs):
        launch = event(task_name=self.prepare_task_name(model="current-child-model"), **kwargs)
        launch["cwd"] = str(self.cwd)
        return launch

    def prepared_event_with_default_model(self, **kwargs):
        launch = event(task_name=self.prepare_task_name(), **kwargs)
        launch["model"] = "current-child-model"
        launch["cwd"] = str(self.cwd)
        del launch["tool_input"]["model"], launch["tool_input"]["reasoning_effort"]
        return launch

    def decision_records(self):
        return [json.loads(line) for path in sorted(self.logs.glob("*.log")) for line in path.read_text().splitlines()]

    def startup(self):
        event_input = io.TextIOWrapper(io.BytesIO(b'{"session_id":"session-1"}'))
        with (
            patch.dict(router.os.environ, {**self.env, "PLUGIN_DATA": str(self.path)}),
            patch.object(router.sys, "argv", ["router.py", "guide"]),
            patch.object(router.sys, "stdin", event_input),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            router.main()
        event_input.close()
        return json.loads(stdout.getvalue())

    def test_route_only_changes_model_and_effort_and_sends_task(self):
        self.user_config.write_text(
            'model = "current-child-model"\nmodel_reasoning_effort = "medium"\n[agents]\nmax_threads = 4\n'
        )
        explicit_model_only = self.prepared_event(environment_ids=["local"])
        del explicit_model_only["tool_input"]["reasoning_effort"]
        full_history = self.prepared_event_with_default_model(environment_ids=["local"])
        del full_history["tool_input"]["fork_turns"]
        cases = [
            (
                self.prepared_event(environment_ids=["local"]),
                {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": "unknown-model"},
            ),
            (explicit_model_only, self.env),
            (self.prepared_event_with_default_model(environment_ids=["local"]), self.env),
            (full_history, self.env),
        ]
        for launch, env in cases:
            args = launch["tool_input"]
            launch["tool_call_id"] = "tool-call-1"
            with (
                self.subTest(
                    model_in_spawn="model" in args, effort=args.get("reasoning_effort"),
                    fork_turns=args.get("fork_turns"),
                ),
                patch.object(router, "build_opener") as opener,
            ):
                if "model" not in args and sys.version_info < (3, 11):
                    self.skipTest("Reading Codex configuration requires Python 3.11")
                request = opener.return_value.open
                reply = response(probabilities={"keep": 0.05, "option_1": 0.95}, confidence=0.9, private_debug="private")
                reply.status = 200
                request.return_value = reply
                output = router.route(launch, self.path, env)
                request.assert_called_once()
                wire = request.call_args.args[0]
                self.assertEqual(wire.get_header("Authorization"), "Bearer test-key")
                body = wire.data.decode()
                payload = json.loads(body)
                self.assertEqual(payload["state"], {"task": TASK})
                keep = payload["questions"]["route"]["criteria"]["keep"]
                self.assertIn("current-child-model", keep)
                self.assertIn("100 / 10 / 600", keep)
                if "reasoning_effort" in args:
                    self.assertIn("high reasoning effort", keep)
                else:
                    self.assertNotIn("reasoning effort", keep)
                self.assertNotIn(args["message"], body)
                self.assertNotIn(args["task_name"], body)
                self.assertNotIn(launch["cwd"], body)
                outcome = output["hookSpecificOutput"]
                self.assertEqual(outcome["permissionDecision"], "allow")
                self.assertEqual(outcome["updatedInput"], {
                    **args, "model": "available-cheaper-model", "reasoning_effort": "ultra",
                })
        log = "".join(path.read_text() for path in self.logs.glob("*.log"))
        self.assertNotIn("private", log)
        self.assertNotIn(TASK, log)
        self.assertNotIn("test-key", log)
        records = self.decision_records()
        self.assertEqual(len(records), len(cases))
        for (launch, _), record in zip(cases, records):
            self.assertEqual(record["decision"], "candidate")
            self.assertEqual(record["reason"], "accepted")
            self.assertIs(record["classifier_attempted"], True)
            self.assertEqual(record["selected_option"], "option_1")
            self.assertEqual(record["probabilities"], {"keep": 0.05, "option_1": 0.95})
            self.assertEqual(record["confidence"], 0.9)
            self.assertEqual(record["cutoff"], 0.80)
            self.assertEqual(record["original_model"], "current-child-model")
            self.assertEqual(record["original_rates"], [100, 10, 600])
            self.assertEqual(record["original_effort"], launch["tool_input"].get("reasoning_effort"))
            self.assertEqual((record["model"], record["effort"]), ("available-cheaper-model", "ultra"))
            self.assertEqual(record["options"]["option_1"], {
                "model": "available-cheaper-model", "effort": "ultra", "rates": [20, 2, 120],
            })
            self.assertEqual((record["session_id"], record["tool_call_id"]), ("session-1", "tool-call-1"))
            self.assertEqual(record["http_status"], 200)
            self.assertGreaterEqual(record["elapsed_ms"], 0)

    def test_type_safe_selects_a_model_at_locally_fixed_effort(self):
        self.models["max-effort-model"] = model([30, 2.5, 90], ["medium", "max"])
        self.models["unsupported-effort-model"] = model([10, 1, 60])
        for option, slug, effort, rates in (
            ("option_1", "available-cheaper-model", "ultra", "20 / 2 / 120"),
            ("option_2", "max-effort-model", "max", "30 / 2.5 / 90"),
        ):
            with self.subTest(effort=effort), patch.object(router, "build_opener") as opener:
                request = opener.return_value.open
                request.return_value = response(option, effort="low", reasoning_effort="low")
                output = router.route(self.prepared_event(), self.path, self.env)
                question = json.loads(request.call_args.args[0].data)["questions"]["route"]
                instructions = question["instructions"]
                for tier, scope in (
                    ("Luna", "focused"), ("Terra", "synthesis"),
                    ("Sol", "ambiguity"), ("Astra", "sustained"),
                ):
                    self.assertRegex(instructions, rf"\b{tier}\b[^\n]*\b{scope}\b")
                self.assertIn("Standard", instructions)
                self.assertRegex(instructions.lower(), r"\b(?:1m|million) tokens\b")
                self.assertIn("credits", instructions.lower())
                self.assertRegex(instructions.lower(), r"input.*cached[ -]input.*output")
                criteria = question["criteria"]
                self.assertEqual(set(criteria), {"keep", "option_1", "option_2"})
                self.assertIn(slug, criteria[option])
                self.assertIn(f"fixed {effort} reasoning effort", criteria[option])
                self.assertIn(rates, criteria[option])
                rewrite = output["hookSpecificOutput"]["updatedInput"]
                self.assertEqual((rewrite["model"], rewrite["reasoning_effort"]), (slug, effort))

    @unittest.skipUnless(sys.version_info >= (3, 11), "Reading Codex configuration requires Python 3.11")
    def test_omitted_model_skips_configured_defaults(self):
        default = 'default_subagent_model = "costs-the-same"\n'
        custom_role = self.workspace_config.parent / "agents" / "nested" / "custom.toml"
        custom_role.parent.mkdir(parents=True)
        with patch.object(router, "build_opener") as opener:
            for path, settings in (
                (self.user_config, "[agents]\n" + default),
                (self.workspace_config, "[agents]\n" + default),
                (self.user_config, "[profiles.example.agents]\n" + default),
                (self.user_config.with_name("example.config.toml"), "[agents]\n" + default),
                (self.user_config, '[agents.default]\ndescription = "Custom default"\n'),
                (custom_role, 'name = "default"\n'),
            ):
                with self.subTest(path=path, settings=settings):
                    path.write_text(settings)
                    try:
                        for env in (self.env, {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": "inherit"}):
                            self.assertEqual(router.route(self.prepared_event_with_default_model(), self.path, env), {})
                    finally:
                        path.unlink()
            opener.assert_not_called()

    @unittest.skipUnless(sys.version_info >= (3, 11), "Reading Codex configuration requires Python 3.11")
    def test_omitted_model_skips_if_configuration_cannot_be_read(self):
        self.user_config.write_text("[invalid")
        with patch.object(router, "build_opener") as opener:
            self.assertEqual(router.route(self.prepared_event_with_default_model(), self.path, self.env), {})

            self.user_config.write_text('model = "current-child-model"\n')
            read_toml = router.read_toml

            def read_config(path):
                if path == self.user_config:
                    raise PermissionError("Cannot read user config")
                return read_toml(path)

            with patch.object(router, "read_toml", side_effect=read_config):
                self.assertEqual(router.route(self.prepared_event_with_default_model(), self.path, self.env), {})
            opener.assert_not_called()

    def test_explicit_model_routes_despite_configuration_overrides_or_errors(self):
        self.user_config.write_text("[invalid")
        self.workspace_config.write_text('[agents]\ndefault_subagent_model = "available-cheaper-model"\n')
        with patch.object(router, "build_opener") as opener:
            opener.return_value.open.return_value = response()
            output = router.route(self.prepared_event(), self.path, self.env)
        self.assertEqual(output["hookSpecificOutput"]["updatedInput"]["model"], "available-cheaper-model")

    def test_omitted_model_skips_if_toml_parser_is_unavailable(self):
        with patch.object(router, "tomllib", None), patch.object(router, "build_opener") as opener:
            self.assertEqual(router.route(self.prepared_event_with_default_model(), self.path, self.env), {})
            opener.assert_not_called()

    def test_legacy_explicit_baseline_opts_out_of_omitted_model_routing(self):
        with patch.object(router, "build_opener") as opener:
            for baseline in ("current-child-model", "unknown-model"):
                with self.subTest(baseline=baseline):
                    env = {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": baseline}
                    self.assertEqual(router.route(self.prepared_event_with_default_model(), self.path, env), {})
            opener.assert_not_called()

    def test_skips_default_model_when_parent_is_unpriced(self):
        launch = self.prepared_event_with_default_model()
        launch["model"] = "a-different-root"
        with patch.object(router, "build_opener") as opener:
            self.assertEqual(router.route(launch, self.path, self.env), {})
            opener.assert_not_called()

    def test_skips_invalid_explicit_model_even_with_resolvable_baseline(self):
        env = {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": "inherit"}
        with patch.object(router, "build_opener") as opener:
            for invalid in (None, ""):
                with self.subTest(model=invalid):
                    launch = self.prepared_event_with_default_model()
                    launch["tool_input"]["model"] = invalid
                    self.assertEqual(router.route(launch, self.path, env), {})
            opener.assert_not_called()

    def test_skips_full_history_when_candidate_cannot_support_it(self):
        env = {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": "inherit"}
        parent = self.models["current-child-model"]
        cheaper = self.models["available-cheaper-model"]
        parent.update(max_context_window=600_000, input_modalities=["text", "image"])
        cheaper.update(max_context_window=600_000, input_modalities=["text", "image"])
        with patch.object(router, "build_opener") as opener:
            for override in (
                {"context_window": 256_000}, {"max_context_window": 500_000},
                {"effective_context_window_percent": 95},
                {"multi_agent_version": "v3"}, {"input_modalities": ["text"]},
            ):
                with self.subTest(override=override), patch.dict(cheaper, override):
                    launch = self.prepared_event_with_default_model(fork_turns="all")
                    self.assertEqual(router.route(launch, self.path, env), {})
            opener.assert_not_called()

    def test_price_changes_come_from_catalog_and_never_cross_a_rate(self):
        original = self.models["current-child-model"]["rates"]
        self.assertEqual(list(router.cheaper_models(self.models, original)), ["available-cheaper-model"])
        self.models["available-cheaper-model"]["rates"] = [110, 2, 120]
        self.models["new-model-name"] = model([30, 3, 90], ["medium", "max"])
        self.assertEqual(list(router.cheaper_models(self.models, original)), ["new-model-name"])

    def test_skips_unclear_or_pinned_launches_and_is_off_by_default(self):
        ignored = [
            event(task_name="find_files_debug"), event(task_name="worker"),
            event(task_name="keep_" + self.prepare_task_name(model="current-child-model")),
            event(fork_turns="all"), self.prepared_event(fork_turns=None),
            self.prepared_event(agent_type="configured-role"),
            self.prepared_event_with_default_model(agent_type="configured-role"),
            event(task_name=self.prepare_task_name(model="unknown-model"), model="unknown-model"),
            self.prepared_event(service_tier="fast"),
        ]
        env = {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": "inherit"}
        with patch.object(router, "build_opener") as opener:
            self.assertEqual(router.route(event(), self.path, {}), {})
            for launch in ignored:
                with self.subTest(args=launch["tool_input"]):
                    self.assertEqual(router.route(launch, self.path, env), {})
            opener.assert_not_called()

    def test_legacy_observe_mode_is_off(self):
        launch = self.prepared_event()
        env = {**self.env, "JEV_ROUTER_MODE": "observe", "PLUGIN_DATA": str(self.path)}
        with patch.object(router, "build_opener") as opener:
            self.assertEqual(router.route(launch, self.path, env), {})
            opener.assert_not_called()
        self.assertFalse(self.logs.exists())
        self.assertEqual(router.claim(launch["tool_input"]["task_name"], "session-1", "current-child-model"), TASK)
        with (
            patch.dict(router.os.environ, env, clear=True),
            patch.object(router.sys, "argv", ["router.py", "refresh"]),
            patch.object(router.catalog, "refresh") as refresh,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            router.main()
            refresh.assert_not_called()
            self.assertEqual(json.loads(stdout.getvalue()), {})

    def test_routes_at_probability_cutoff_without_confidence_check(self):
        with patch.object(router, "build_opener") as opener:
            for fields in ({}, {"confidence": 0.2}):
                with self.subTest(**fields):
                    opener.return_value.open.return_value = response(probability=0.80, **fields)
                    output = router.route(self.prepared_event(), self.path, self.env)
                    rewrite = output["hookSpecificOutput"]["updatedInput"]
                    self.assertEqual((rewrite["model"], rewrite["reasoning_effort"]), ("available-cheaper-model", "ultra"))

    def test_unusable_choice_or_provider_error_keeps_original(self):
        replies = (
            ("below cutoff", response(probabilities={"keep": 0.2001, "option_1": 0.7999}), "below_cutoff"),
            ("missing probability", response(probabilities={}), "invalid_response"),
            ("non-numeric probability", response(probability="0.90"), "invalid_response"),
            ("probability above one", response(probability=1.01), "invalid_response"),
            ("unknown option", response(choice="invalid"), "invalid_response"),
            ("malformed JSON", io.BytesIO(b"{malformed"), "invalid_response"),
            ("keep selected", response(choice="keep", probabilities={"keep": 0.95, "option_1": 0.05}), "explicit_keep"),
        )
        failures = (
            (TimeoutError(), "timeout", None),
            (URLError(TimeoutError()), "timeout", None),
            (HTTPError(router.API_URL, 429, "rate limited", None, None), "http_error", 429),
            (URLError("connection refused"), "network_error", None),
        )
        with patch.object(router, "build_opener") as opener:
            request = opener.return_value.open
            for case, reply, reason in replies:
                with self.subTest(case=case):
                    request.return_value = reply
                    self.assertEqual(router.route(self.prepared_event(), self.path, self.env), {})
                    readback = self.decision_records()[-1]
                    self.assertEqual((readback["decision"], readback["reason"]), ("keep", reason))
                    self.assertIs(readback["classifier_attempted"], True)
            for error, reason, status in failures:
                with self.subTest(reason=reason):
                    request.side_effect = error
                    self.assertEqual(router.route(self.prepared_event(), self.path, self.env), {})
                    readback = self.decision_records()[-1]
                    self.assertEqual((readback["decision"], readback["reason"]), ("keep", reason))
                    self.assertIs(readback["classifier_attempted"], True)
                    self.assertEqual(readback.get("http_status"), status)
        records = self.decision_records()
        self.assertEqual(len(records), len(replies) + len(failures))
        self.assertEqual((records[0]["selected_option"], records[0]["probabilities"]), (
            "option_1", {"keep": 0.2001, "option_1": 0.7999},
        ))
        keep = records[len(replies) - 1]
        self.assertEqual((keep["selected_option"], keep["probabilities"]), ("keep", {"keep": 0.95, "option_1": 0.05}))

    def test_logs_pin_missing_preparation_and_no_compatible_candidate_as_skips(self):
        with patch.object(router, "build_opener") as opener:
            self.assertEqual(router.route(event(), self.path, self.env), {})
            self.assertEqual(router.route(event(task_name="keep_fixed"), self.path, self.env), {})
            self.models["available-cheaper-model"]["rates"] = [110, 2, 120]
            self.assertEqual(router.route(self.prepared_event(), self.path, self.env), {})
            opener.assert_not_called()
        records = self.decision_records()
        self.assertEqual([record["reason"] for record in records], [
            "missing_preparation", "pinned", "no_compatible_candidate",
        ])
        for record in records:
            self.assertEqual(record["decision"], "skip")
            self.assertIs(record["classifier_attempted"], False)
            self.assertEqual(record["parent_model"], "a-different-root")
            self.assertEqual(record["requested_model"], "current-child-model")

    def test_startup_creates_today_and_prunes_expired_date_files_only(self):
        now = datetime(2027, 1, 31, 12).astimezone()
        legacy = self.path / "decisions.jsonl"
        legacy.write_text("legacy record")
        self.logs.mkdir()
        kept = (
            "02_01_2027.log", "01_02_2027.log", "1_01_2027.log", "32_12_2026.log", "notes.log", "31_12_2026.log.bak",
        )
        expired = ("01_01_2027.log", "31_12_2026.log")
        for name in kept + expired:
            path = self.logs / name
            path.write_text(path.name)
        with patch.object(router, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            output = self.startup()
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertEqual((self.logs / "31_01_2027.log").read_text(), "")
        for name in expired:
            self.assertFalse((self.logs / name).exists())
        self.assertEqual({name: (self.logs / name).read_text() for name in kept}, {name: name for name in kept})
        self.assertEqual(legacy.read_text(), "legacy record")

        today = self.logs / "31_01_2027.log"
        today.unlink()
        today.mkdir()
        expired_log = self.logs / expired[0]
        expired_log.write_text("expired record")
        with patch.object(router, "datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            output = self.startup()
        self.assertEqual(output["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertTrue(today.is_dir())
        self.assertFalse(expired_log.exists())

    def test_active_session_appends_to_the_current_day_after_midnight(self):
        before = datetime(2027, 1, 31, 23, 59, 59).astimezone()
        after = datetime(2027, 2, 1, 0, 0, 1).astimezone()
        with patch.object(router, "datetime", wraps=datetime) as clock:
            clock.now.return_value = before
            self.startup()
            self.assertEqual((self.logs / "31_01_2027.log").read_text(), "")
            router.route(event(), self.path, self.env)
            self.startup()
            clock.now.return_value = after
            router.route(event(), self.path, self.env)
        for instant in (before, after):
            with self.subTest(day=instant.date()):
                record = json.loads((self.logs / instant.strftime("%d_%m_%Y.log")).read_text())
                timestamp = datetime.fromisoformat(record["timestamp"])
                self.assertEqual(timestamp, instant)
                self.assertEqual(timestamp.utcoffset(), instant.utcoffset())
                self.assertEqual(record["session_id"], "session-1")

    def test_concurrent_calls_append_complete_records(self):
        launches = [{**event(), "tool_call_id": f"call-{index}"} for index in range(24)]
        with ThreadPoolExecutor(max_workers=8) as executor:
            outputs = list(executor.map(lambda launch: router.route(launch, self.path, self.env), launches))
        self.assertEqual(outputs, [{}] * len(launches))
        self.assertCountEqual(
            [record["tool_call_id"] for record in self.decision_records()],
            [launch["tool_call_id"] for launch in launches],
        )

    def test_log_filesystem_failure_preserves_guidance_and_route(self):
        self.logs.write_text("file blocking log directory")
        self.assertEqual(self.startup()["hookSpecificOutput"]["hookEventName"], "SessionStart")
        with patch.object(router, "build_opener") as opener:
            opener.return_value.open.return_value = response()
            output = router.route(self.prepared_event(), self.path, self.env)
        rewrite = output["hookSpecificOutput"]["updatedInput"]
        self.assertEqual((rewrite["model"], rewrite["reasoning_effort"]), ("available-cheaper-model", "ultra"))
        self.assertEqual(self.logs.read_text(), "file blocking log directory")

    def test_probe_uses_exact_task_name_without_jev(self):
        env = {
            "JEV_ROUTER_MODE": "probe",
            "JEV_ROUTER_PROBE_MODEL": "available-cheaper-model",
            "JEV_ROUTER_PROBE_EFFORT": "high",
        }
        with patch.object(router, "build_opener") as opener:
            self.assertEqual(router.route(event(), self.path, env), {})
            for name in ("spawn_agent", "collaborationspawn_agent", "collaboration.spawn_agent", "Agent"):
                launch = event(task_name="jev_router_probe")
                launch["tool_name"] = name
                rewrite = router.route(launch, self.path, env)["hookSpecificOutput"]["updatedInput"]
                self.assertEqual(rewrite["model"], "available-cheaper-model")
                self.assertEqual(rewrite["reasoning_effort"], "high")
            launch = event(task_name="jev_router_probe")
            args = launch["tool_input"]
            del args["model"], args["fork_turns"]
            for effort in ("high", "max", "ultra"):
                with self.subTest(effort=effort):
                    output = router.route(launch, self.path, {**env, "JEV_ROUTER_PROBE_EFFORT": effort})
                    rewrite = output["hookSpecificOutput"]["updatedInput"]
                    self.assertEqual(rewrite, {**args, "model": "available-cheaper-model", "reasoning_effort": effort})
            opener.assert_not_called()

    def test_preparation_is_one_use_bound_and_expires(self):
        launch = self.prepared_event()
        task_name = launch["tool_input"]["task_name"]
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: router.claim(task_name, "session-1", "current-child-model"), range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertIsNone(router.claim(self.prepared_event()["tool_input"]["task_name"], "wrong", "current-child-model"))
        self.assertIsNone(router.claim(self.prepared_event()["tool_input"]["task_name"], "session-1", "wrong"))
        launch = self.prepared_event()
        with patch.object(router.time, "time", return_value=router.time.time() + router.PREPARATION_TTL + 1):
            self.assertIsNone(router.claim(launch["tool_input"]["task_name"], "session-1", "current-child-model"))

    def test_preparation_binds_omitted_model_and_preserves_old_explicit_tokens(self):
        self.assertEqual(router.claim(self.prepare_task_name(), "session-1", None), TASK)
        self.assertIsNone(router.claim(self.prepare_task_name(), "session-1", "current-child-model"))

        token = "a" * 32
        path = router.preparation_dir() / f"{token}.json"
        task_name = f"find_files_jv_{token}"
        record = {"task": TASK, "session_id": "session-1", "model": "current-child-model", "created": router.time.time()}
        for requested_model, expected in [(None, None), ("another-model", None), ("current-child-model", TASK)]:
            with self.subTest(requested_model=requested_model):
                path.write_text(json.dumps(record))
                path.chmod(0o600)
                self.assertEqual(router.claim(task_name, "session-1", requested_model), expected)

    def test_preparation_rejects_explicit_null_or_empty_model(self):
        for invalid in (None, ""):
            with self.subTest(model=invalid):
                self.assertEqual(router.prepare({"task": TASK, "session_id": "session-1", "model": invalid}), {})

    def test_guidance_and_disabled_mode(self):
        start = {"session_id": "session-1"}
        for mode in ("off", "observe", "route", "probe"):
            with self.subTest(mode=mode):
                output = router.guidance(start, {"JEV_ROUTER_MODE": mode})
                if mode != "route":
                    self.assertEqual(output, {})
                    continue
                info = output["hookSpecificOutput"]
                self.assertEqual(info["hookEventName"], "SessionStart")
                self.assertIn(str(Path(router.__file__).resolve()), info["additionalContext"])
                self.assertIn('session_id="session-1"', info["additionalContext"])
                self.assertIn("jev-router:route-subagents", info["additionalContext"])
        launch = self.prepared_event()
        with patch.object(router, "build_opener") as opener:
            self.assertEqual(router.route(launch, self.path, {}), {})
            opener.assert_not_called()
        self.assertIsNotNone(router.claim(launch["tool_input"]["task_name"], "session-1", "current-child-model"))

    def test_legacy_isolated_spawn_keeps_message(self):
        launch = self.prepared_event()
        launch["tool_input"].pop("fork_turns")
        launch["tool_input"]["fork_context"] = False
        with patch.object(router, "build_opener") as opener:
            opener.return_value.open.return_value = response()
            output = router.route(launch, self.path, self.env)
        self.assertEqual(output["hookSpecificOutput"]["updatedInput"]["message"], launch["tool_input"]["message"])


if __name__ == "__main__":
    unittest.main()
