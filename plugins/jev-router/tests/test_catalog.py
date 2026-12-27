import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hooks"))
import catalog


def price_document(*rows):
    headers = "".join(f"<th>{label}</th>" for label in catalog.RATE_HEADER)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"## Token rates\n\n<table><tr>{headers}</tr>{body}</table>\n\n## More\n".encode()


def preset(slug, name, **overrides):
    return {
        "slug": slug,
        "display_name": name,
        "description": "Published model description",
        "visibility": "list",
        "multi_agent_version": "v2",
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": [{"effort": "medium"}, {"effort": "high"}],
        **overrides,
    }


class CatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        self.data = directory / "data"
        self.codex = directory / "codex"
        self.codex.mkdir()
        self.now = 1_800_000_000
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.codex)}))
        self.enterContext(patch.object(catalog.time, "time", side_effect=lambda: self.now))

    def save_catalog(self, *models):
        cached = {
            "models": models,
            "fetched_at": datetime.fromtimestamp(self.now - 1, timezone.utc).isoformat(),
            "identity": "never copied",
        }
        (self.codex / "models_cache.json").write_text(json.dumps(cached))

    def test_refresh_discovers_repricing_and_changes_to_model_availability(self):
        self.save_catalog(
            preset("gpt-99-fox", "GPT‑99 Fox"),
            preset("gpt-99-crane", "GPT-99 Crane", visibility="hide"),
            preset("gpt-99-eel", "GPT-99 Eel", multi_agent_version="disabled"),
        )
        first = price_document(
            ("GPT-99 Fox", "50 credits", "2.5 credits", "1,000 credits"),
            ("GPT-99 Crane", "2 credits", "1 credit", "4 credits"),
            ("GPT-99 Eel", "2 credits", "1 credit", "4 credits"),
        )
        second = price_document(
            ("GPT-99 Fox", "30 credits", "2 credits", "50 credits"),
            ("GPT-100-Owl", "31 credits", "3 credits", "51 credits"),
        )
        with patch.object(catalog, "urlopen", side_effect=[io.BytesIO(first), io.BytesIO(second)]) as fetch:
            self.assertTrue(catalog.refresh(self.data))
            original = catalog.read_snapshot(self.data)
            self.assertEqual(set(original), {"models", "fetched_at"})
            self.assertEqual(set(original["models"]), {"gpt-99-fox"})
            self.assertEqual(original["models"]["gpt-99-fox"]["rates"], [50, 2.5, 1000])
            self.assertTrue(catalog.refresh(self.data))
            self.assertEqual(fetch.call_count, 1)

            self.now += catalog.MAX_AGE
            self.assertIsNone(catalog.read_snapshot(self.data))
            self.save_catalog(preset("gpt-99-fox", "GPT-99 Fox"), preset("gpt-100-owl", "GPT-100 Owl"))
            self.assertTrue(catalog.refresh(self.data))
            updated = catalog.read_snapshot(self.data)["models"]
            self.assertEqual(set(updated), {"gpt-99-fox", "gpt-100-owl"})
            self.assertEqual(updated["gpt-99-fox"]["rates"], [30, 2, 50])

    def test_failed_refresh_keeps_the_previous_file_and_stale_snapshot_is_ignored(self):
        self.save_catalog(preset("gpt-99-fox", "GPT-99 Fox"))
        payload = price_document(("GPT-99 Fox", "5 credits", "1 credit", "25 credits"))
        with patch.object(catalog, "urlopen", return_value=io.BytesIO(payload)):
            self.assertTrue(catalog.refresh(self.data))
        path = self.data / catalog.SNAPSHOT_NAME
        old_contents = path.read_bytes()
        self.now += catalog.MAX_AGE
        self.save_catalog(preset("gpt-99-fox", "GPT-99 Fox"))
        with patch.object(catalog, "urlopen", side_effect=OSError):
            self.assertFalse(catalog.refresh(self.data))
        self.assertIsNone(catalog.read_snapshot(self.data))
        self.assertEqual(path.read_bytes(), old_contents)

    def test_refresh_upgrades_fresh_legacy_snapshot_with_history_metadata(self):
        compatibility = {
            "multi_agent_version": "v2",
            "context_window": 128_000,
            "max_context_window": 256_000,
            "effective_context_window_percent": 95,
            "input_modalities": ["text", "image"],
        }
        self.save_catalog(
            preset("gpt-99-fox", "GPT-99 Fox", **compatibility),
            preset("gpt-99-eel", "GPT-99 Eel", input_modalities=["image"]),
        )
        self.data.mkdir()
        path = self.data / catalog.SNAPSHOT_NAME
        legacy = {
            "name": "GPT-99 Fox", "description": "Published model description",
            "efforts": ["medium"], "rates": [5, 1, 25], "default_effort": "medium",
        }
        path.write_text(json.dumps({"fetched_at": self.now - 1, "models": {"gpt-99-fox": legacy}}))
        self.assertIsNotNone(catalog.read_snapshot(self.data))

        payload = price_document(
            ("GPT-99 Fox", "5 credits", "1 credit", "25 credits"),
            ("GPT-99 Eel", "2 credits", "1 credit", "10 credits"),
        )
        with patch.object(catalog, "urlopen", return_value=io.BytesIO(payload)) as fetch:
            self.assertTrue(catalog.refresh(self.data))
            fetch.assert_called_once()
        models = catalog.read_snapshot(self.data)["models"]
        self.assertEqual(set(models), {"gpt-99-fox"})
        self.assertEqual({field: models["gpt-99-fox"][field] for field in compatibility}, compatibility)

    def test_ambiguous_rates_and_unpriced_models_are_excluded(self):
        pricing = price_document(
            ("GPT-99 Fox", "1 credit", "0 credits", "5 credits"),
            ("GPT‑99 Fox", "2 credits", "0 credits", "5 credits"),
            ("GPT-99 Crane", "US$2", "0 credits", "5 credits"),
        )
        self.assertEqual(catalog.parse_rates(pricing.decode()), {})
