"""The trackers' `issue_event_fields` option: the fields of an issue's history a source's
documents show as History turns. How it parses and what it refuses, the list a source's
entry answers, the default when none is stored, [] reading no history, and the gate a
call that sends it waits for."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.knowledge.app import source_gates
from server.knowledge.domain import kinds
from server.knowledge.domain.kinds.issues import (
    EVENT_FIELDS,
    chosen_event_fields,
    default_event_fields,
)
from server.knowledge.domain.sources import ISSUE_EVENTS_MIGRATION, KnowledgeSource

ORG, NS = "acme", "team"
MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
GITHUB_ITEMS = [{"type": "repository", "id": "acme/api", "owner": "acme", "name": "api"}]
TEAM_ITEMS = [{"type": "team", "id": "t1"}]


def test_each_kind_defaults_to_the_status_resolution_and_assignee_it_reports() -> None:
    assert default_event_fields("github") == ("status", "resolution", "assignee")
    assert default_event_fields("linear") == ("status", "assignee")
    assert default_event_fields("slack") == ()


@pytest.mark.parametrize("kind", ["github", "linear"])
def test_the_option_stores_the_fields_once_in_the_kind_s_order(kind: str) -> None:
    sent = ["title", "status", "title"]
    parsed = kinds.parse_kind_options(kind, {"issue_event_fields": sent}, prior={})
    assert parsed == {"issue_event_fields": ("status", "title")}
    assert kinds.parse_kind_options(kind, {"issue_event_fields": []}, prior={}) == {
        "issue_event_fields": ()
    }


@pytest.mark.parametrize(
    ("kind", "sent", "message"),
    [
        (
            "github",
            ["priority"],
            "kind_options.issue_event_fields: priority is not a field the github history "
            "reports; fields: " + ", ".join(EVENT_FIELDS["github"]),
        ),
        (
            "linear",
            ["resolution"],
            "kind_options.issue_event_fields: resolution is not a field the linear history "
            "reports; fields: " + ", ".join(EVENT_FIELDS["linear"]),
        ),
        (
            "github",
            "status",
            "kind_options.issue_event_fields: a list of fields the github history reports: "
            + ", ".join(EVENT_FIELDS["github"]),
        ),
        (
            "linear",
            [1],
            "kind_options.issue_event_fields: a list of fields the linear history reports: "
            + ", ".join(EVENT_FIELDS["linear"]),
        ),
    ],
)
def test_a_field_the_kind_s_history_does_not_report_is_refused_by_name(
    kind: str, sent: Any, message: str
) -> None:
    with pytest.raises(BadConfigError) as refused:
        kinds.parse_kind_options(kind, {"issue_event_fields": sent}, prior={})
    assert refused.value.extra["reason"] == "kind_options"
    assert refused.value.message == message


@pytest.mark.parametrize(("kind", "items"), [("github", GITHUB_ITEMS), ("linear", TEAM_ITEMS)])
def test_the_entry_answers_the_list_in_effect(kind: str, items: list[dict[str, Any]]) -> None:
    plain = KnowledgeSource(ORG, NS, "tracker", kind, "s1", items=items)
    answered = kinds.entry_options(plain)
    assert answered is not None
    assert answered["issue_event_fields"] == list(default_event_fields(kind))
    assert chosen_event_fields(kind, plain.kind_options) == default_event_fields(kind)
    none = KnowledgeSource(
        ORG, NS, "tracker", kind, "s1", items=items, kind_options={"issue_event_fields": ()}
    )
    answered = kinds.entry_options(none)
    assert answered is not None and answered["issue_event_fields"] == []
    assert chosen_event_fields(kind, none.kind_options) == ()


def test_a_linear_source_that_reads_no_issues_answers_no_fields() -> None:
    project = [{"type": "project", "id": "p1"}]
    answered = kinds.entry_options(
        KnowledgeSource(ORG, NS, "tracker", "linear", "s1", items=project)
    )
    assert answered is not None and "issue_event_fields" not in answered


@pytest.mark.parametrize(("kind", "items"), [("github", GITHUB_ITEMS), ("linear", TEAM_ITEMS)])
def test_a_call_that_sends_the_fields_waits_for_the_gate(
    kind: str, items: list[dict[str, Any]]
) -> None:
    sent = {"issue_event_fields": ["status"]}
    assert source_gates.gate_of(kind, items, sent, {}) == ISSUE_EVENTS_MIGRATION
    assert source_gates.gate_of(kind, items, {}, {}) < ISSUE_EVENTS_MIGRATION


def test_the_gate_names_its_migration_file() -> None:
    names = [p.name for p in MIGRATIONS.glob(f"{ISSUE_EVENTS_MIGRATION:03d}_*.sql")]
    assert names == [f"{ISSUE_EVENTS_MIGRATION:03d}_discussion_turn_kind.sql"]
