"""The issue forms parse, and the fields `loom report --open` prefills exist."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from server.cli.doctor import BUG_FORM

FORMS = Path(__file__).resolve().parents[2] / ".github" / "ISSUE_TEMPLATE"
FIELD_TYPES = {"markdown", "textarea", "input", "dropdown", "checkboxes"}


def _forms() -> list[Path]:
    return sorted(p for p in FORMS.glob("*.y*ml") if p.name != "config.yml")


@pytest.mark.parametrize("path", _forms(), ids=lambda p: p.name)
def test_form_is_valid(path: Path) -> None:
    form = yaml.safe_load(path.read_text())
    assert form["name"] and form["description"] and form["body"]
    ids = [f["id"] for f in form["body"] if "id" in f]
    assert len(ids) == len(set(ids)), f"duplicate field id in {path.name}"
    assert all(re.fullmatch(r"[a-z][a-z0-9-]*", i) for i in ids), ids
    for field in form["body"]:
        assert field["type"] in FIELD_TYPES
        assert field["type"] != "markdown" or "id" not in field
        if field["type"] != "markdown":
            assert field["attributes"]["label"]
        if field["type"] == "dropdown":
            assert all(isinstance(o, str) for o in field["attributes"]["options"])


def test_report_prefills_an_existing_field() -> None:
    form = yaml.safe_load((FORMS / BUG_FORM).read_text())
    ids = {f.get("id") for f in form["body"]}
    assert "environment" in ids


# The four forms that ask how someone found the project. The other forms stay
# about the problem itself. A redaction checkbox, where the form has one, stays
# last so it covers the new text.
DISCOVERY_FORMS = {
    "10_question.yaml",
    "20_feature-request.yaml",
    "30_bug-report.yaml",
    "70_installation-issue.yaml",
}
HOW_FOUND_OPTIONS = [
    "Search engine",
    "An AI assistant or coding agent suggested it",
    "A list or directory (awesome list, MCP registry, plugin marketplace)",
    "ClickHouse docs, blog or website",
    "A colleague or my team",
    "A post, talk or video",
    "Other",
]


@pytest.mark.parametrize("path", _forms(), ids=lambda p: p.name)
def test_discovery_fields(path: Path) -> None:
    form = yaml.safe_load(path.read_text())
    fields = [f for f in form["body"] if f.get("id") in {"how-found", "where-exactly"}]
    if path.name not in DISCOVERY_FORMS:
        assert fields == []
        return
    assert [f["id"] for f in fields] == ["how-found", "where-exactly"]
    how_found, where = fields
    assert how_found["type"] == "dropdown"
    assert how_found["attributes"]["label"] == "How did you find ClickHouse Loom?"
    assert how_found["attributes"]["options"] == HOW_FOUND_OPTIONS
    assert len(set(HOW_FOUND_OPTIONS)) == len(HOW_FOUND_OPTIONS)
    assert "default" not in how_found["attributes"]
    assert how_found["validations"] == {"required": False}
    assert where["type"] == "input"
    assert where["attributes"]["label"] == "Where exactly?"
    assert where["validations"] == {"required": False}
    tail = [f.get("id") for f in form["body"][-3:]]
    if form["body"][-1].get("id") == "redacted":
        assert tail == ["how-found", "where-exactly", "redacted"]
    else:
        assert tail[-2:] == ["how-found", "where-exactly"]


def test_blank_issues_off_and_security_linked() -> None:
    config = yaml.safe_load((FORMS / "config.yml").read_text())
    assert config["blank_issues_enabled"] is False
    assert any("security" in link["url"] for link in config["contact_links"])
