import io
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


def response(choice="option_1", probability=0.95, confidence=0.85):
    return io.BytesIO(json.dumps({"answers": {"route": {
        "type": "choice", "choice": choice, "confidence": confidence,
        "probabilities": {choice: probability},
    }}}).encode())


class RouterTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        temp_path = patch.object(router, "preparation_dir", return_value=self.path / "prepare")
        temp_path.start()
        self.addCleanup(temp_path.stop)
        self.env = {"JEV_ROUTER_MODE": "route", "TYPESAFE_API_KEY": "test-key"}
        self.models = {
            "current-child-model": model([100, 10, 600]),
            "available-cheaper-model": model([20, 2, 120], ["high"], "high"),
            "cheap-input-only": model([5, 1, 900]),
            "costs-the-same": model([100, 10, 600]),
        }
        snapshot = patch.object(router.catalog, "read_snapshot", return_value={"models": self.models})
        snapshot.start()
        self.addCleanup(snapshot.stop)

    def prepare_task_name(self, **kwargs):
        suffix = router.prepare({"task": TASK, "session_id": "session-1", **kwargs})["task_name_suffix"]
        return "find_files_" + suffix

    def prepared_event(self, **kwargs):
        return event(task_name=self.prepare_task_name(model="current-child-model"), **kwargs)

    def prepared_event_with_default_model(self, **kwargs):
        launch = event(task_name=self.prepare_task_name(), **kwargs)
        launch["model"] = "current-child-model"
        del launch["tool_input"]["model"], launch["tool_input"]["reasoning_effort"]
        return launch

    def test_route_only_changes_model_and_effort_and_sends_task(self):
        inherit_env = {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": "inherit"}
        full_history = self.prepared_event_with_default_model(environment_ids=["local"])
        del full_history["tool_input"]["fork_turns"]
        cases = [
            (
                self.prepared_event(environment_ids=["local"]),
                {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": "unknown-model"},
            ),
            (self.prepared_event_with_default_model(environment_ids=["local"]), inherit_env),
            (full_history, inherit_env),
        ]
        for launch, env in cases:
            args = launch["tool_input"]
            with (
                self.subTest(model_in_spawn="model" in args, fork_turns=args.get("fork_turns")),
                patch.object(router, "build_opener") as opener,
            ):
                request = opener.return_value.open
                request.return_value = response()
                output = router.route(launch, self.path, env)
                request.assert_called_once()
                wire = request.call_args.args[0]
                self.assertEqual(wire.get_header("Authorization"), "Bearer test-key")
                body = wire.data.decode()
                self.assertEqual(json.loads(body)["state"], {"task": TASK})
                self.assertNotIn(args["message"], body)
                self.assertNotIn(args["task_name"], body)
                outcome = output["hookSpecificOutput"]
                self.assertEqual(outcome["permissionDecision"], "allow")
                self.assertEqual(outcome["updatedInput"], {
                    **args, "model": "available-cheaper-model", "reasoning_effort": "high",
                })
        log = (self.path / "decisions.jsonl").read_text()
        self.assertNotIn("private", log)
        self.assertNotIn(TASK, log)
        self.assertNotIn("test-key", log)

    def test_configured_subagent_model_takes_precedence_over_parent_model(self):
        launch = self.prepared_event_with_default_model()
        launch["model"] = "available-cheaper-model"
        env = {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": "current-child-model"}
        with patch.object(router, "build_opener") as opener:
            opener.return_value.open.return_value = response()
            output = router.route(launch, self.path, env)

        self.assertEqual(output["hookSpecificOutput"]["updatedInput"]["model"], "available-cheaper-model")
        record = json.loads((self.path / "decisions.jsonl").read_text())
        self.assertEqual(record["original_model"], "current-child-model")

    def test_skips_default_model_when_baseline_is_unresolved(self):
        with patch.object(router, "build_opener") as opener:
            for env in (self.env, {**self.env, "JEV_ROUTER_SUBAGENT_BASELINE": "unknown-model"}):
                self.assertEqual(router.route(self.prepared_event_with_default_model(), self.path, env), {})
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
        self.models["new-model-name"] = model([30, 3, 90])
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
        self.assertFalse((self.path / "decisions.jsonl").exists())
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

    def test_uncertainty_or_provider_error_keeps_original(self):
        with patch.object(router, "build_opener") as opener:
            for reply in [response(confidence=0.2), response(choice="invalid"), response(choice="keep")]:
                opener.return_value.open.return_value = reply
                self.assertEqual(router.route(self.prepared_event(), self.path, self.env), {})
            opener.return_value.open.side_effect = TimeoutError()
            self.assertEqual(router.route(self.prepared_event(), self.path, self.env), {})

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
            rewrite = router.route(launch, self.path, env)["hookSpecificOutput"]["updatedInput"]
            self.assertEqual(rewrite, {**args, "model": "available-cheaper-model", "reasoning_effort": "high"})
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
