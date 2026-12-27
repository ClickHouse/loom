"""An audit row that names another namespace, as a reader of the row's own namespace gets
it: a document move's rows name the namespace at the move's other end only to a reader of
it, and a declassification's row names the label namespaces it dropped only to a reader
of each, in stored order, with the others counted in `dropped_hidden`; every other field
as stored.

These tests fail when a row names a namespace its reader does not read, when a reader of
every name gets the row other than as stored, or when an audit reader (`audit.list`,
`erasure.export`, a snapshot's audit tail) answers the row without asking which of its
names the caller reads.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.erasure.domain.failure_reason import caller_audit_subject
from server.identity.app import restricted_access
from server.insights.store.audit import AuditRow
from server.memory.app import copy_rule_audit
from server.memory.domain import audit_naming
from server.operations.base import Role

ORG, NS = "acme", "team"
MOVE, DECLASSIFIED = "knowledge.move", "governance.declassified"
# The row of a confirmed declassification, filed under its target `team`.
DROPPED: dict[str, Any] = {
    "target": NS,
    "selector_sha256": "cd" * 32,
    "run": "r1",
    "reviewed": False,
    "dropped": ["legal", "finance", "board"],
    "count": 2,
    "moved": 1,
    "preview_sha256": "ab" * 32,
    "reason": "cleared by counsel",
    "rows": {"memory": ["m1", "m3"]},
}
# The rows of two moves, both filed under `team`: a document that arrived from `board`,
# and the op's own row of one that left for `legal`.
ARRIVED: dict[str, Any] = {"from_namespace": "board", "source_uris": ["file:///a.md"]}
LEFT: dict[str, Any] = {
    "org": ORG,
    "namespace": NS,
    "to_namespace": "legal",
    "source_uris": ["file:///b.md"],
}
# Stored as the audit log stores them: key order and spacing are the writer's.
STORED = {name: json.dumps(row) for name, row in (("d", DROPPED), ("a", ARRIVED), ("l", LEFT))}
NAMES = {"legal", "finance", "board"}
# The value that confirmed the declassification, as a row with a name left out carries it.
WITHHELD_VALUE = {"chars": 64}
# The three rows for a caller who reads `legal` alone.
SCOPED_DROPPED = {
    **DROPPED,
    "dropped": ["legal"],
    "dropped_hidden": 2,
    "preview_sha256": WITHHELD_VALUE,
}
SCOPED_ARRIVED = {**ARRIVED, "from_namespace": ""}
PAGE = [(DECLASSIFIED, STORED["d"]), (MOVE, STORED["a"]), (MOVE, STORED["l"])]
SCOPED_PAGE = [SCOPED_DROPPED, SCOPED_ARRIVED, LEFT]


def _read(event: str, readable: set[str], stored: str) -> Any:
    return json.loads(caller_audit_subject(event, stored, readable_names=frozenset(readable)))


def test_a_reader_of_every_namespace_named_gets_the_row_as_stored() -> None:
    # Byte for byte: no key is added, sorted or spaced again.
    for event, stored in PAGE:
        assert caller_audit_subject(event, stored, readable_names=frozenset(NAMES)) == stored
        more = frozenset({*NAMES, "other"})
        assert caller_audit_subject(event, stored, readable_names=more) == stored


def test_a_dropped_namespace_the_reader_does_not_read_is_counted_never_named() -> None:
    assert _read(DECLASSIFIED, {"legal"}, STORED["d"]) == SCOPED_DROPPED
    # The list keeps its stored order.
    got = _read(DECLASSIFIED, {"board", "legal"}, STORED["d"])
    assert (got["dropped"], got["dropped_hidden"]) == (["legal", "board"], 1)
    assert {k: v for k, v in got.items() if k not in ("dropped", "dropped_hidden")} == {
        **{k: v for k, v in DROPPED.items() if k != "dropped"},
        "preview_sha256": WITHHELD_VALUE,
    }


def test_a_reader_of_no_dropped_namespace_and_the_default_get_the_count_alone() -> None:
    answers = (
        caller_audit_subject(DECLASSIFIED, STORED["d"]),
        caller_audit_subject(DECLASSIFIED, STORED["d"], readable_names=frozenset({"other"})),
        # The names `code.repos` lists to a caller are not names it reads.
        caller_audit_subject(DECLASSIFIED, STORED["d"], listed_namespaces=frozenset(NAMES)),
    )
    for answered in answers:
        assert json.loads(answered) == {
            **DROPPED,
            "dropped": [],
            "dropped_hidden": 3,
            "preview_sha256": WITHHELD_VALUE,
        }
        assert not any(name in answered for name in NAMES)


def test_the_confirming_value_is_whole_only_beside_every_name() -> None:
    """The value covers each entry dropped, so a row with a name left out carries its
    length alone, the form an op's audit subject keeps such a field in."""
    from server.observability import audit

    assert audit.names_a_hash("preview_sha256")
    assert audit.hashes_as_lengths({"preview_sha256": "ab" * 32}) == {
        "preview_sha256": WITHHELD_VALUE
    }
    assert _read(DECLASSIFIED, NAMES, STORED["d"])["preview_sha256"] == "ab" * 32
    scoped = _read(DECLASSIFIED, {"legal", "finance"}, STORED["d"])
    assert scoped["preview_sha256"] == WITHHELD_VALUE
    # The digest of the selector covers no name: it is as stored on every row.
    assert scoped["selector_sha256"] == "cd" * 32
    # No value to withhold stays as stored, and a value that is not text keeps no length.
    for stored, answered in (("", ""), (None, None), (["ab"], {"chars": 0})):
        row = json.dumps({"dropped": ["board"], "preview_sha256": stored})
        assert _read(DECLASSIFIED, set(), row)["preview_sha256"] == answered
    row = json.dumps({"dropped": ["board"]})
    assert "preview_sha256" not in _read(DECLASSIFIED, set(), row)


@pytest.mark.parametrize(
    "row",
    [
        # A reviewed confirm rewrites nothing and drops nothing.
        {**DROPPED, "reviewed": True, "dropped": [], "count": 0},
        {"target": NS, "count": 1, "preview_sha256": "ab" * 32},
    ],
)
def test_a_declassification_that_dropped_nothing_is_answered_as_stored(
    row: dict[str, Any],
) -> None:
    stored = json.dumps(row)
    assert caller_audit_subject(DECLASSIFIED, stored) == stored


def test_a_dropped_list_of_another_shape_names_only_what_the_reader_reads() -> None:
    """A value that is not a list is read as its one entry, and an entry that is not a
    name is left out and counted."""
    odd = json.dumps({"dropped": ["legal", 7, ["board"], None, {"finance": 1}]})
    assert _read(DECLASSIFIED, {"legal"}, odd) == {"dropped": ["legal"], "dropped_hidden": 4}
    one = json.dumps({"dropped": "legal"})
    assert caller_audit_subject(DECLASSIFIED, one, readable_names=frozenset({"legal"})) == one
    assert _read(DECLASSIFIED, set(), one) == {"dropped": [], "dropped_hidden": 1}
    nested = json.dumps({"dropped": {"legal": 1}})
    assert _read(DECLASSIFIED, {"legal"}, nested) == {"dropped": [], "dropped_hidden": 1}


def test_a_move_names_its_other_end_only_to_a_reader_of_it() -> None:
    # Where a document came from, on the row filed where it went.
    assert _read(MOVE, {"board"}, STORED["a"]) == ARRIVED
    for readable in (set(), {"legal", "finance"}, {NS}):
        assert _read(MOVE, readable, STORED["a"]) == SCOPED_ARRIVED
    # Where it went, on the op's own row, filed where it was; the row's own namespace,
    # which every reader of the row reads, is as stored.
    assert _read(MOVE, {"legal"}, STORED["l"]) == LEFT
    for readable in (set(), {"board", "finance"}, {NS}):
        assert _read(MOVE, readable, STORED["l"]) == {**LEFT, "to_namespace": ""}
    answers = (
        caller_audit_subject(MOVE, STORED["a"]),
        caller_audit_subject(MOVE, STORED["l"]),
        # The names `code.repos` lists to a caller are not names it reads.
        caller_audit_subject(MOVE, STORED["a"], listed_namespaces=frozenset(NAMES)),
        caller_audit_subject(MOVE, STORED["l"], listed_namespaces=frozenset(NAMES)),
    )
    for answered in answers:
        assert not any(name in answered for name in NAMES)


@pytest.mark.parametrize(
    "row",
    [
        {"source_uris": ["file:///a.md"]},
        {"from_namespace": "", "source_uris": ["file:///a.md"]},
        {"org": ORG, "namespace": NS, "to_namespace": None, "source_uris": []},
    ],
)
def test_a_move_row_that_names_no_other_namespace_is_answered_as_stored(
    row: dict[str, Any],
) -> None:
    stored = json.dumps(row)
    assert caller_audit_subject(MOVE, stored) == stored


@pytest.mark.parametrize("name", [7, ["legal"], {"legal": 1}, True])
def test_a_move_whose_other_end_is_not_a_name_is_blank(name: Any) -> None:
    for field in ("from_namespace", "to_namespace"):
        stored = json.dumps({field: name, "source_uris": []})
        assert _read(MOVE, NAMES, stored) == {field: "", "source_uris": []}


@pytest.mark.parametrize("stored", ["not json", "[1, 2]", '"legal"', "", "null"])
def test_a_subject_that_is_not_an_object_is_withheld_whole(stored: str) -> None:
    for event in (MOVE, DECLASSIFIED):
        for readable in (frozenset(), frozenset(NAMES)):
            assert caller_audit_subject(event, stored, readable_names=readable) == "{}"


def test_another_event_naming_the_same_fields_is_answered_as_stored() -> None:
    for stored in (*STORED.values(), "not json"):
        assert caller_audit_subject("memory.set", stored) == stored


def test_an_event_is_scoped_by_one_rule() -> None:
    from server.code.domain.audit_names import NAMING_OPS
    from server.identity.domain.label_settings_audit import CHANGED_EVENT
    from server.memory.domain.copy_rules import SOURCE_NAMING_EVENTS

    assert set(audit_naming.NAMING_EVENTS) == {MOVE, DECLASSIFIED}
    others = {*NAMING_OPS, *SOURCE_NAMING_EVENTS, CHANGED_EVENT}
    assert not set(audit_naming.NAMING_EVENTS) & others


async def test_the_rows_a_move_writes_are_the_rows_a_reader_is_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a move stores the namespace at its other end in a field, or under an
    event, the readers do not scope."""
    from server.knowledge.api.models_knowledge import KnowledgeMoveInput
    from server.knowledge.api.ops_knowledge import knowledge_move
    from server.knowledge.app import move
    from server.observability import audit

    emitted: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(event_type: str, **row: Any) -> str:
        emitted.append((event_type, row["namespace"], row["subject"]))
        return ""

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(move, "writer_actor", lambda: "user:root")
    # The row where the document went.
    moved = SimpleNamespace(org=ORG, namespace="board", source_uri="file:///a.md")
    await move._audit_moved(moved, NS)  # type: ignore[arg-type]
    [(event, filed, subject)] = emitted
    assert (event, filed, subject) == (MOVE, NS, ARRIVED)
    # The op's own row where it was, which the transport writes from the input.
    sent = KnowledgeMoveInput(
        org=ORG, namespace=NS, to_namespace="legal", source_uris=["file:///b.md"]
    )
    assert knowledge_move.audit and knowledge_move.name == MOVE
    assert audit.op_subject(knowledge_move, sent, None) == LEFT
    assert audit_naming.MOVE_EVENT == MOVE


async def test_the_row_a_declassification_writes_is_the_row_a_reader_is_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a confirm stores the namespaces it dropped in a field or a shape the
    readers do not scope."""
    from server.memory.api.models_declassify import GovernanceDeclassifyInput
    from server.memory.app import declassify

    emitted: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(event_type: str, **row: Any) -> str:
        emitted.append((event_type, row["namespace"], row["subject"]))
        return ""

    async def record(change: Any) -> list[str]:
        return []

    monkeypatch.setattr(declassify.audit, "emit", emit)
    monkeypatch.setattr(declassify.governance_journal, "record", record)
    monkeypatch.setattr(declassify, "writer_actor", lambda: "user:root")
    sent = GovernanceDeclassifyInput(
        org=ORG, namespace=NS, run="r1", drop_namespaces=["legal", "board"], reason="why"
    )
    await declassify._record(sent, "ab" * 32, drop=["board", "legal"], written=[])
    [(event, filed, subject)] = emitted
    assert (event, filed) == (DECLASSIFIED, NS)
    assert audit_naming.DECLASSIFIED_EVENT == declassify.EVENT == DECLASSIFIED
    stored = json.dumps(subject)
    assert caller_audit_subject(event, stored, readable_names=frozenset(NAMES)) == stored
    assert _read(event, {"legal"}, stored) == {
        **subject,
        "dropped": ["legal"],
        "dropped_hidden": 1,
        "preview_sha256": WITHHELD_VALUE,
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


async def test_a_row_that_names_no_other_namespace_costs_no_check(asked: list[str]) -> None:
    others = [
        ("memory.set", STORED["d"]),
        ("knowledge.add", STORED["a"]),
        (MOVE, "not json"),
        (MOVE, json.dumps({"from_namespace": "", "to_namespace": None, "source_uris": []})),
        (MOVE, json.dumps({"from_namespace": ["legal"]})),
        (DECLASSIFIED, "[1]"),
        (DECLASSIFIED, json.dumps({"dropped": [], "target": "legal"})),
        (DECLASSIFIED, json.dumps({"dropped": [7, None, ""]})),
    ]
    assert await copy_rule_audit.readable_names(ORG, others, op="audit.list") == frozenset()
    assert asked == []
    # Rows that name the same namespace make one check of it.
    copied = ("memory.copy_to", json.dumps({"from_namespace": "legal"}))
    readable = await copy_rule_audit.readable_names(
        ORG, [*others, *PAGE, copied, *PAGE], op="erasure.export"
    )
    assert readable == frozenset({"legal"}) and sorted(asked) == ["board", "finance", "legal"]


async def test_audit_list_names_only_the_namespaces_the_caller_reads(asked: list[str]) -> None:
    from server.insights.app import audit as handler

    now = datetime(2030, 1, 1, tzinfo=UTC)
    page = [
        AuditRow(
            ts=now,
            event_type=event,
            org=ORG,
            namespace=NS,
            actor="user:root",
            subject=stored,
            request_id=f"r{n}",
        )
        for n, (event, stored) in enumerate([*PAGE, *PAGE])
    ]
    rows = await handler._caller_rows(ORG, page)
    assert [json.loads(r.subject) for r in rows] == [*SCOPED_PAGE, *SCOPED_PAGE]
    # A row whose names the caller all reads is as stored.
    assert rows[2].subject == STORED["l"]
    # One check for each distinct name of the page.
    assert sorted(asked) == ["board", "finance", "legal"]


async def test_erasure_export_names_only_the_namespaces_the_caller_reads(
    asked: list[str],
) -> None:
    from server.erasure.app import handlers

    rows: list[dict[str, object]] = [
        {"event_type": event, "namespace": NS, "subject": stored} for event, stored in PAGE
    ]
    ledger, audited = await handlers._as_the_caller_reads(ORG, [], rows)
    assert ledger == [] and [json.loads(str(r["subject"])) for r in audited] == SCOPED_PAGE
    assert sorted(asked) == ["board", "finance", "legal"]


async def test_the_snapshot_tail_names_only_the_namespaces_the_caller_reads(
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
            return [
                {"ts": now, "event_type": event, "actor": "user:root", "subject_json": stored}
                for event, stored in PAGE
            ]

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
    assert [json.loads(a.subject_json) for a in out.audit_tail] == SCOPED_PAGE
    assert sorted(asked) == ["board", "finance", "legal"]
    assert noted == [("namespace.snapshot", "legal", "op")]
