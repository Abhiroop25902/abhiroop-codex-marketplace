"""Refresh the local model and credit-rate snapshot outside the spawn hook."""

import json
import math
import os
import re
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from html.parser import HTMLParser
from http.client import HTTPException
from pathlib import Path
from urllib.request import urlopen


PRICING_URL = "https://learn.chatgpt.com/docs/pricing.md"
SNAPSHOT_NAME = "snapshot.json"
MAX_AGE = 24 * 60 * 60
MAX_PRICING_BYTES = 1_000_000
RATE_HEADER = ("credits per 1m tokens", "input tokens", "cached input tokens", "output tokens")
CREDIT_AMOUNT = re.compile(r"((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?) credits?")


class TableRows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables = []
        self.table = None
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag in {"th", "td"} and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in {"th", "td"} and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None and self.table is not None:
            self.table.append(self.row)
            self.row = None
            self.cell = None
        elif tag == "table" and self.table is not None:
            self.tables.append(self.table)
            self.table = None
            self.row = None
            self.cell = None


def model_key(name):
    return re.sub(r"[\s\u2010-\u2015\u2212]+", "-", name.strip().casefold())


def valid_number(value):
    return type(value) in {int, float} and 0 <= value < math.inf


def parse_rates(markdown):
    # shortcut: parse the current official HTML table, revisit if the rate-card layout changes.
    section = re.search(r"^## Token rates\s*$\n(.*?)(?=^## |\Z)", markdown, re.M | re.S)
    if not section:
        return {}
    parser = TableRows()
    parser.feed(section[1])
    table = next(
        (rows for rows in parser.tables if rows and tuple(map(str.casefold, rows[0])) == RATE_HEADER),
        [],
    )
    rates = {}
    for row in table[1:]:
        if len(row) != 4:
            continue
        values = [CREDIT_AMOUNT.fullmatch(cell) for cell in row[1:]]
        if not all(values):
            continue
        key = model_key(row[0])
        numeric = [float(value[1].replace(",", "")) for value in values]
        if not all(map(valid_number, numeric)):
            continue
        if key in rates and rates[key] != numeric:
            rates[key] = None
        else:
            rates[key] = numeric
    return {key: rate for key, rate in rates.items() if rate is not None}


def valid_model(slug, model):
    if not isinstance(slug, str) or not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", slug):
        return False
    if not isinstance(model, dict):
        return False
    name, description = model.get("name"), model.get("description")
    efforts, rates = model.get("efforts"), model.get("rates")
    window = model.get("context_window", 0)
    max_window = model.get("max_context_window", window)
    percent = model.get("effective_context_window_percent", 100)
    modalities = model.get("input_modalities", [])
    return (
        isinstance(name, str) and 0 < len(name) <= 150
        and isinstance(description, str) and len(description) <= 1_000
        and isinstance(efforts, list) and bool(efforts)
        and all(isinstance(effort, str) and re.fullmatch(r"[a-z0-9_-]{1,30}", effort) for effort in efforts)
        and model.get("default_effort") in efforts
        and isinstance(rates, list) and len(rates) == 3 and all(map(valid_number, rates))
        and type(window) is int and window >= 0
        and type(max_window) is int and max_window >= window
        and type(percent) is int and 0 < percent <= 100
        and isinstance(modalities, list) and all(isinstance(modality, str) for modality in modalities)
    )


def read_snapshot(data_dir: Path) -> dict | None:
    try:
        snapshot = json.loads((data_dir / SNAPSHOT_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(snapshot, dict):
        return None
    models = snapshot.get("models")
    fetched_at = snapshot.get("fetched_at")
    now = time.time()
    if (
        valid_number(fetched_at) and now - MAX_AGE < fetched_at <= now
        and isinstance(models, dict) and models
        and all(valid_model(slug, model) for slug, model in models.items())
    ):
        return snapshot
    return None


def local_catalog():
    configured_home = os.environ.get("CODEX_HOME")
    codex_home = Path(configured_home).expanduser() if configured_home else Path.home() / ".codex"
    source = json.loads((codex_home / "models_cache.json").read_text(encoding="utf-8"))
    if not isinstance(source, dict) or not isinstance(source.get("models"), list):
        return None
    timestamp = source.get("fetched_at")
    if not isinstance(timestamp, str):
        return None
    fetched_at = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if fetched_at.tzinfo is None or not 0 <= time.time() - fetched_at.timestamp() < MAX_AGE:
        return None
    return fetched_at.timestamp(), source["models"]


def join_catalog(catalog, rates):
    models = {}
    for entry in catalog:
        if (
            not isinstance(entry, dict)
            or entry.get("visibility") != "list"
            or entry.get("multi_agent_version") not in ("v2", "v3")
        ):
            continue
        slug = entry.get("slug")
        name = entry.get("display_name")
        efforts = entry.get("supported_reasoning_levels")
        modalities = entry.get("input_modalities", ["text"])
        if not (
            isinstance(slug, str) and isinstance(name, str) and isinstance(efforts, list)
            and isinstance(modalities, list) and "text" in modalities
        ):
            continue
        candidates = [rates[key] for key in {model_key(slug), model_key(name)} if key in rates]
        if not candidates or any(candidate != candidates[0] for candidate in candidates):
            continue
        record = {
            "name": name,
            "description": entry.get("description", ""),
            "efforts": [effort.get("effort") for effort in efforts if isinstance(effort, dict)],
            "rates": candidates[0],
            "default_effort": entry.get("default_reasoning_level"),
            "multi_agent_version": entry["multi_agent_version"],
            "input_modalities": modalities,
            "effective_context_window_percent": entry.get("effective_context_window_percent", 100),
        }
        window = entry.get("context_window")
        maximum = entry.get("max_context_window")
        if type(window) is int and window > 0:
            record["context_window"] = window
            record["max_context_window"] = maximum if type(maximum) is int and maximum >= window else window
        if valid_model(slug, record):
            models[slug] = record
    return models


def refresh(data_dir: Path) -> bool:
    previous = read_snapshot(data_dir)
    if previous and all("multi_agent_version" in model for model in previous["models"].values()):
        return True
    temporary = None
    try:
        source = local_catalog()
        if not source:
            return False
        fetched_at, catalog = source
        with urlopen(PRICING_URL, timeout=5) as response:
            pricing = response.read(MAX_PRICING_BYTES + 1)
        if len(pricing) > MAX_PRICING_BYTES:
            return False
        models = join_catalog(catalog, parse_rates(pricing.decode("utf-8")))
        if not models:
            return False
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=data_dir, delete=False) as output:
            temporary = Path(output.name)
            json.dump({"models": models, "fetched_at": fetched_at}, output, allow_nan=False)
        temporary.replace(data_dir / SNAPSHOT_NAME)
    except (OSError, ValueError, TypeError, HTTPException):
        return False
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    return True
