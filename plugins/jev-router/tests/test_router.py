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


def model(rates, efforts=None, default="medium"):
    return {
        "rates": rates,
        "efforts": efforts or ["medium", "high"],
        "default_effort": default,
        "description": "Performs focused checks.",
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

    def prepared_event(self, **kwargs):
        suffix = router.prepare({"task": "Find all private files and report their paths", "model": "current-child-model", "session_id": "session-1"})["task_name_suffix"]
        return event(task_name="find_files_" + suffix, **kwargs)

    def test_route_only_changes_model_and_effort_and_sends_task(self):
        launch = self.prepared_event(environment_ids=["local"])
        with patch.object(router, "build_opener") as opener:
            request = opener.return_value.open
            request.return_value = response()
            output = router.route(launch, self.path, self.env)
        wire = request.call_args.args[0]
        self.assertEqual(wire.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(json.loads(wire.data)["state"], {"task": "Find all private files and report their paths"})
        outcome = output["hookSpecificOutput"]
        self.assertEqual(outcome["permissionDecision"], "allow")
        self.assertEqual(outcome["updatedInput"], {
            **launch["tool_input"], "model": "available-cheaper-model", "reasoning_effort": "high",
        })
        log = (self.path / "decisions.jsonl").read_text()
        self.assertNotIn("private", log)
        self.assertNotIn("test-key", log)

    def test_price_changes_come_from_catalog_and_never_cross_a_rate(self):
        original = self.models["current-child-model"]["rates"]
        self.assertEqual(list(router.cheaper_models(self.models, original)), ["available-cheaper-model"])
        self.models["available-cheaper-model"]["rates"] = [110, 2, 120]
        self.models["new-model-name"] = model([30, 3, 90])
        self.assertEqual(list(router.cheaper_models(self.models, original)), ["new-model-name"])

    def test_skips_unclear_or_pinned_launches_and_is_off_by_default(self):
        ignored = [
            event(task_name="find_files_debug"), event(task_name="worker"),
            event(task_name="keep_find_files"),
            event(fork_turns="all"), event(fork_turns=None),
            event(agent_type="configured-role"), event(model=None),
            event(model="unknown-model"), event(service_tier="fast"),
        ]
        with patch.object(router, "build_opener") as opener:
            self.assertEqual(router.route(event(), self.path, {}), {})
            for launch in ignored:
                with self.subTest(args=launch["tool_input"]):
                    self.assertEqual(router.route(launch, self.path, self.env), {})
            opener.assert_not_called()

    def test_observe_never_rewrites_even_with_a_candidate(self):
        with patch.object(router, "build_opener") as opener:
            opener.return_value.open.return_value = response()
            self.assertEqual(router.route(self.prepared_event(), self.path, {**self.env, "JEV_ROUTER_MODE": "observe"}), {})
        record = json.loads((self.path / "decisions.jsonl").read_text())
        self.assertEqual(record["model"], "available-cheaper-model")
        self.assertEqual(record["mode"], "observe")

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

    def test_guidance_and_disabled_mode(self):
        start = {"session_id": "session-1"}
        for mode in ("off", "observe", "route", "probe"):
            with self.subTest(mode=mode):
                output = router.guidance(start, {"JEV_ROUTER_MODE": mode})
                if mode in ("off", "probe"):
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
