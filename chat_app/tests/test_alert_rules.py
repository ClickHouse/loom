"""The chart's alert rules, read as files: each carries a severity, the release's job and
its runbook anchor, selects only the release's job and reads a series an app instrument
exports. promtool runs them when helm and promtool are on PATH."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from loom_chat_app import metrics
from opentelemetry.metrics import Counter, Histogram, _Gauge

APP = Path(__file__).resolve().parents[1]
RULES = APP / "chart" / "rules"
SEVERITIES = {"critical", "high", "warning", "info"}
SELECTOR = re.compile(r"([A-Za-z_:][A-Za-z0-9_:]*)\s*\{([^}]*)\}")
# Prometheus's OTLP receiver: a unit adds its word, a braced unit nothing; a unit-1
# gauge gains `ratio` and a counter `total`.
UNIT_WORDS = {"s": "seconds", "d": "days", "1": "", "": ""}


def exported(name: str, kind: str, unit: str) -> str:
    tokens = name.split(".")
    word = "" if unit.startswith("{") else UNIT_WORDS.get(unit, unit)
    if word and word not in tokens:
        tokens.append(word)
    if kind == "counter":
        tokens.append("total")
    if kind == "gauge" and unit == "1":
        tokens.append("ratio")
    return "_".join(tokens)


def series() -> set[str]:
    """The series name each of the app's instruments is stored under."""
    found = set()
    for value in vars(metrics).values():
        if isinstance(value, Counter | _Gauge):
            kind = "counter" if isinstance(value, Counter) else "gauge"
            found.add(exported(value._name, kind, value._unit))  # type: ignore[attr-defined]
        elif isinstance(value, Histogram):
            base = exported(value._name, "histogram", value._unit)  # type: ignore[attr-defined]
            found |= {f"{base}_bucket", f"{base}_count", f"{base}_sum"}
    return found


def rules() -> list[dict[str, Any]]:
    found = []
    for path in sorted(RULES.glob("*.rules.yaml")):
        for group in yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]:
            found += group["rules"]
    return found


def test_the_export_names_follow_the_otlp_translation() -> None:
    assert exported("loom.chat_app.dead_turns", "gauge", "{turn}") == "loom_chat_app_dead_turns"
    assert exported("loom.chat_app.queued", "gauge", "1") == "loom_chat_app_queued_ratio"
    assert exported("loom.chat_app.turns", "counter", "") == "loom_chat_app_turns_total"
    assert exported("loom.chat_app.store_lag", "gauge", "s") == "loom_chat_app_store_lag_seconds"
    assert {"loom_chat_app_ready", "loom_chat_app_not_ready"} <= series()


def test_each_rule_has_a_severity_the_job_and_its_runbook() -> None:
    found = rules()
    assert [r["alert"] for r in found] == ["LoomChatAppDeadLetters", "LoomChatAppNotReady"]
    for rule in found:
        assert rule["labels"]["severity"] in SEVERITIES
        assert rule["labels"]["job"] == "__JOB__"
        notes = rule["annotations"]
        assert {"summary", "description"} <= set(notes)
        assert notes["runbook_url"] == f"__RUNBOOK_URL__#{rule['alert'].lower()}"


def test_each_expression_reads_an_app_series_of_the_job_only() -> None:
    known = series()
    for rule in rules():
        selected = SELECTOR.findall(rule["expr"])
        assert selected, rule["alert"]
        for name, matchers in selected:
            assert name in known, f"{rule['alert']}: {name} is no app series"
            assert matchers.strip() == 'job="__JOB__"', f"{rule['alert']}: {matchers}"


def test_promtool_fires_and_stays_quiet_where_the_cases_say() -> None:
    if not (shutil.which("helm") and shutil.which("promtool")):
        pytest.skip("needs helm and promtool; the chat app workflow's rules job runs them")
    tool = APP / "tools" / "rules_promtool.py"
    done = subprocess.run(
        [sys.executable, "-IBu", str(tool)], capture_output=True, text=True, timeout=300
    )
    assert done.returncode == 0, done.stdout + done.stderr
