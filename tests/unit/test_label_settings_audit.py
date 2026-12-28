"""A label settings change's audit row as a reader of its namespace gets it: the label
namespaces the reader reads named, in stored order, and the others counted in
`default_label_hidden`, as the settings read answers them; every other field as stored.

These tests fail when the row names a label namespace its reader does not read, when a
reader of every name gets the row other than as stored, or when an audit reader
(`audit.list`, `erasure.export`, a snapshot's audit tail) answers the row without asking
which of its names the caller reads.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import authz
from server.auth.namespace_labels import NamespaceLabelFacts
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.api.models_labels import LabelSettingsOut
from server.identity.app import label_settings, restricted_access
from server.insights.store.audit import AuditRow
from server.memory.app import copy_rule_audit
from server.operations.base import Role

ORG, NS = "acme", "team"
EVENT = label_settings.CHANGED_EVENT
COUNTS = {"grant_holders": 3, "persons_losing": 1, "caller_keeps": True}
SUBJECT: dict[str, Any] = {
    "from": {"default_label": ["legal", "finance"], "working_for": []},
    "to": {"default_label": ["finance", "board", "legal"], "working_for": ["x"]},
    "counts": COUNTS,
    "preview_sha256": "ab" * 32,
}
# Stored as the audit log stores it: key order and spacing are the writer's.
STORED = json.dumps(SUBJECT)
NAMES = {"legal", "finance", "board"}
# The value that confirmed the change, as a row with a name left out carries it.
WITHHELD_VALUE = {"chars": 64}
# The row for a caller who reads `legal` alone.
SCOPED = {
    **SUBJECT,
    "from": {"default_label": ["legal"], "default_label_hidden": 1, "working_for": []},
    "to": {"default_label": ["legal"], "default_label_hidden": 2, "working_for": ["x"]},
    "preview_sha256": WITHHELD_VALUE,
}


def _read(readable: set[str], stored: str = STORED) -> Any:
    answered = caller_audit_subject(EVENT, stored, org=ORG, readable_names=frozenset(readable))
    return json.loads(answered)


def test_a_reader_of_every_label_namespace_gets_the_row_as_stored() -> None:
    # Byte for byte: no key is added, sorted or spaced again.
    assert caller_audit_subject(EVENT, STORED, org=ORG, readable_names=frozenset(NAMES)) == STORED
    more = frozenset({*NAMES, "other"})
    assert caller_audit_subject(EVENT, STORED, org=ORG, readable_names=more) == STORED


def test_a_label_namespace_the_reader_does_not_read_is_counted_never_named() -> None:
    assert _read({"legal"}) == SCOPED
    # Each list keeps its stored order.
    assert _read({"legal", "board"})["to"] == {
        "default_label": ["board", "legal"],
        "default_label_hidden": 1,
        "working_for": ["x"],
    }
    # A list whose names the reader all reads says so beside the one that leaves a name out.
    got = _read({"legal", "finance"})
    assert got["from"] == {
        "default_label": ["legal", "finance"],
        "default_label_hidden": 0,
        "working_for": [],
    }
    assert (got["to"]["default_label"], got["to"]["default_label_hidden"]) == (
        ["finance", "legal"],
        1,
    )
    # The count is the field the settings read counts them in.
    assert "default_label_hidden" in LabelSettingsOut.model_fields


def test_a_reader_of_no_label_namespace_and_the_default_get_the_counts_alone() -> None:
    answers = (
        caller_audit_subject(EVENT, STORED, org=ORG),
        caller_audit_subject(EVENT, STORED, org=ORG, readable_names=frozenset({"other"})),
        # The names `code.repos` lists to a caller are not names it reads.
        caller_audit_subject(EVENT, STORED, org=ORG, listed_namespaces=frozenset(NAMES)),
    )
    for answered in answers:
        assert json.loads(answered) == {
            **SUBJECT,
            "from": {"default_label": [], "default_label_hidden": 2, "working_for": []},
            "to": {"default_label": [], "default_label_hidden": 3, "working_for": ["x"]},
            "preview_sha256": WITHHELD_VALUE,
        }
        assert not any(name in answered for name in NAMES)


def test_the_confirming_value_is_whole_only_beside_every_name() -> None:
    """The value covers each name of the label, so a row with a name left out carries
    its length alone, the form an op's audit subject keeps such a field in."""
    from server.observability import audit

    assert audit.names_a_hash("preview_sha256")
    assert audit.hashes_as_lengths({"preview_sha256": "ab" * 32}) == {
        "preview_sha256": WITHHELD_VALUE
    }
    assert _read(NAMES)["preview_sha256"] == "ab" * 32
    assert _read({"legal", "finance"})["preview_sha256"] == WITHHELD_VALUE
    # No value to withhold stays as stored, and a value that is not text keeps no length.
    change = {"from": {"default_label": []}, "to": {"default_label": ["board"]}}
    for stored, answered in (("", ""), (None, None), (["ab"], {"chars": 0})):
        got = _read(set(), json.dumps({**change, "preview_sha256": stored}))
        assert got["preview_sha256"] == answered
    assert "preview_sha256" not in _read(set(), json.dumps(change))


@pytest.mark.parametrize(
    "change",
    [
        {"from": {"working_for": []}, "to": {"working_for": ["x"]}},
        {"from": {"declassify_role": "admin"}, "to": {"declassify_role": "group:legal"}},
        {"from": {"default_label": []}, "to": {"default_label": []}},
        {"counts": {}, "preview_sha256": ""},
    ],
)
def test_a_change_that_names_no_label_namespace_is_answered_as_stored(
    change: dict[str, Any],
) -> None:
    stored = json.dumps({"counts": COUNTS, **change})
    assert caller_audit_subject(EVENT, stored, org=ORG) == stored


@pytest.mark.parametrize("stored", ["not json", "[1, 2]", '"legal"', "", "null"])
def test_a_subject_that_is_not_an_object_is_withheld_whole(stored: str) -> None:
    for readable in (frozenset(), frozenset(NAMES)):
        assert caller_audit_subject(EVENT, stored, org=ORG, readable_names=readable) == "{}"


@pytest.mark.parametrize("side", ['["legal"]', '"legal"', "null", "7"])
def test_a_subject_whose_side_is_not_an_object_is_withheld_whole(side: str) -> None:
    for stored in (
        f'{{"from": {side}, "to": {{"default_label": ["legal"]}}}}',
        f'{{"from": {{"default_label": ["legal"]}}, "to": {side}}}',
    ):
        assert caller_audit_subject(EVENT, stored, org=ORG, readable_names=frozenset(NAMES)) == "{}"


def test_a_label_of_another_shape_names_only_what_the_reader_reads() -> None:
    """A label that is not a list is read as its one entry, and an entry that is not a
    name is left out and counted."""
    odd = json.dumps(
        {
            "from": {"default_label": "legal"},
            "to": {"default_label": ["legal", 7, ["board"], None, {"finance": 1}]},
        }
    )
    assert _read({"legal"}, odd) == {
        "from": {"default_label": ["legal"], "default_label_hidden": 0},
        "to": {"default_label": ["legal"], "default_label_hidden": 4},
    }
    assert _read(set(), odd)["from"] == {"default_label": [], "default_label_hidden": 1}
    nested = json.dumps({"from": {"default_label": {"legal": 1}}, "to": {}})
    assert _read({"legal"}, nested)["from"] == {"default_label": [], "default_label_hidden": 1}


def test_another_event_naming_the_same_fields_is_answered_as_stored() -> None:
    assert caller_audit_subject("memory.set", STORED, org=ORG) == STORED
    assert caller_audit_subject("memory.set", "not json", org=ORG) == "not json"


async def test_the_row_the_writer_stores_is_the_row_a_reader_is_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the change's writer stores the default label in a field or a shape the
    readers do not scope."""
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, **row: Any) -> str:
        assert (row["org"], row["namespace"], row["actor"]) == (ORG, NS, "user:root")
        emitted.append((event_type, row["subject"]))
        return ""

    async def journalled(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(label_settings.audit, "emit", emit)
    monkeypatch.setattr(label_settings.governance_journal, "governed_write", journalled)
    change = label_settings.Plan(
        NamespaceLabelFacts(default_label=("legal",)),
        NamespaceLabelFacts(default_label=("legal", "board"), label_person_writes=True),
        frozenset({"default_label", "label_person_writes"}),
        {"grant_holders": 1},
        "h",
    )
    await label_settings.apply(ORG, NS, change, "p", actor="user:root")
    [(event, subject)] = emitted
    assert event == EVENT
    stored = json.dumps(subject)
    assert caller_audit_subject(event, stored, org=ORG, readable_names=frozenset(NAMES)) == stored
    assert _read({"legal"}, stored) == {
        "from": {
            "default_label": ["legal"],
            "default_label_hidden": 0,
            "label_person_writes": False,
        },
        "to": {"default_label": ["legal"], "default_label_hidden": 1, "label_person_writes": True},
        "counts": {"grant_holders": 1},
        "preview_sha256": {"chars": 1},
    }


@pytest.fixture
def noted() -> list[tuple[str, str, str]]:
    """The restricted-access note of each check that passed: its op, the namespace and
    the tag that says what named it."""
    return []


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch, noted: list[tuple[str, str, str]]) -> list[str]:
    """A caller who reads `legal` alone: the namespaces whose viewer check ran."""
    checked: list[str] = []

    async def row_reach(org: str, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        assert (org, role) == (ORG, Role.VIEWER)
        checked.append(namespace)
        return namespace == "legal"

    async def note(auth: Any, *, op: str, namespace: str, transport: str, **_: Any) -> bool:
        noted.append((op, namespace, transport))
        return False

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(restricted_access, "note_restricted_access", note)
    return checked


async def test_a_row_that_names_no_label_namespace_costs_no_check(asked: list[str]) -> None:
    others = [
        ("memory.set", STORED),
        (EVENT, "not json"),
        (EVENT, json.dumps({"from": "legal", "to": {"default_label": ["legal"]}})),
        (EVENT, json.dumps({"from": {"working_for": []}, "to": {"working_for": ["x"]}})),
        (EVENT, json.dumps({"from": {"default_label": []}, "to": {"default_label": [7]}})),
    ]
    assert await copy_rule_audit.readable_names(ORG, others, op="audit.list") == frozenset()
    assert asked == []
    # A change and a copy that name the same namespace make one check of it.
    copied = ("memory.copy_to", json.dumps({"from_namespace": "legal"}))
    readable = await copy_rule_audit.readable_names(
        ORG, [*others, (EVENT, STORED), copied, (EVENT, STORED)], op="erasure.export"
    )
    assert readable == frozenset({"legal"}) and sorted(asked) == ["board", "finance", "legal"]


async def test_audit_list_names_only_the_label_namespaces_the_caller_reads(
    asked: list[str],
) -> None:
    from server.insights.app import audit as handler

    now = datetime(2030, 1, 1, tzinfo=UTC)
    page = [
        AuditRow(
            ts=now,
            event_type=EVENT,
            org=ORG,
            namespace=NS,
            actor="user:root",
            subject=STORED,
            request_id=f"r{n}",
        )
        for n in range(2)
    ]
    rows = await handler._caller_rows(ORG, page)
    assert [json.loads(r.subject) for r in rows] == [SCOPED, SCOPED]
    # One check for each distinct name of the page.
    assert sorted(asked) == ["board", "finance", "legal"]


async def test_erasure_export_names_only_the_label_namespaces_the_caller_reads(
    asked: list[str],
) -> None:
    from server.erasure.app import handlers

    rows: list[dict[str, object]] = [{"event_type": EVENT, "namespace": NS, "subject": STORED}]
    ledger, audited = await handlers._as_the_caller_reads(ORG, [], rows)
    assert ledger == [] and [json.loads(str(r["subject"])) for r in audited] == [SCOPED]
    assert sorted(asked) == ["board", "finance", "legal"]


async def test_the_snapshot_tail_names_only_the_label_namespaces_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], noted: list[tuple[str, str, str]]
) -> None:
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    now = datetime(2030, 1, 1, tzinfo=UTC)

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "loom.audit_log" not in sql:
                return []
            return [{"ts": now, "event_type": EVENT, "actor": "user:root", "subject_json": STORED}]

        async def query_one(self, sql: str, params: Any = None) -> None:
            return None

        async def insert(self, *a: Any, **k: Any) -> None:
            return None

    async def _no_types(org: str, namespace: str) -> list[Any]:
        return []

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    out = await ns_handlers.handle_namespace_snapshot(
        NamespaceSnapshotInput(org=ORG, namespace=NS, include_audit_tail_n=5)
    )
    assert [json.loads(a.subject_json) for a in out.audit_tail] == [SCOPED]
    assert sorted(asked) == ["board", "finance", "legal"]
    # A restricted namespace the caller reads is recorded as one the op named, the tag
    # `audit.list` and `erasure.export` record it with: an audit row named it here.
    assert noted == [("namespace.snapshot", "legal", "op")]
