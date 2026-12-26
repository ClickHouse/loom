"""The chat app chart's alert rules (chat_app/chart/rules/*.rules.yaml), read as files:
each has a runbook section on the alerts page, carries a severity, the release's job and
its runbook anchor, and has a firing and a quiet promtool case. promtool itself runs in
the chat app workflow (chat_app/tools/rules_promtool.py). The rules stay out of the
server chart's, whose series must all be server instruments."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from tests.unit.test_alert_rules import ALERTS_PAGE, case_problems, rule_problems

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "chat_app" / "chart" / "rules"


def _rules() -> list[dict[str, Any]]:
    found = []
    for path in sorted(RULES.glob("*.rules.yaml")):
        for group in yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]:
            found += group["rules"]
    return found


def test_each_chat_app_alert_has_a_runbook_section() -> None:
    alerts = [r["alert"] for r in _rules()]
    assert alerts
    headings = set(re.findall(r"^## (\w+)$", ALERTS_PAGE.read_text(encoding="utf-8"), re.M))
    assert [a for a in alerts if a not in headings] == []


def test_each_chat_app_rule_has_a_severity_its_job_and_a_runbook() -> None:
    assert [p for r in _rules() for p in rule_problems(r)] == []


def test_each_chat_app_alert_has_a_firing_and_a_quiet_case() -> None:
    tests = {
        p.name: yaml.safe_load(p.read_text(encoding="utf-8"))
        for p in sorted((RULES / "tests").glob("*.test.yaml"))
    }
    assert case_problems([r["alert"] for r in _rules()], tests) == []


def test_the_server_chart_holds_no_chat_app_rule() -> None:
    server = ROOT / "deploy" / "helm" / "loom" / "rules"
    assert not [p for p in server.glob("*.rules.yaml") if "chat_app" in p.read_text()]
