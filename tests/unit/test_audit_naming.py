"""An audit row that names another namespace, as a reader of the row's own namespace gets
it: a document move's rows name the namespace at the move's other end only to a reader of
it, and a declassification's row names the label namespaces it dropped only to a reader
of each, in stored order, with the others counted in `dropped_hidden`; every other field
as stored. A restore's row names the namespace its snapshot was taken from, and a
procedure fork's row the namespace of the original, only to a reader of it, and a
namespace of another org than the row's, with that org, to no reader. The row of a
sign-in, an account link, a password link or a token mint names the namespaces the account
or the token holds only as the reader's read of the whole org shows them, with the others
counted in `namespaces_hidden`, and a token's role map and the namespaces a bot's consent
covers the same way; a row names the namespace it is filed under to every reader of it.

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
RESTORE, FORK = "namespace.restore", "procedure.fork"
MINT = "token.minted"
# The events whose row lists the namespaces an account or a token holds.
HELD_EVENTS = [
    "auth.sso_linked",
    "auth.sso_signin",
    "auth.password_signin",
    "auth.password_link_made",
    "auth.password_set",
    "auth.platform_admin_minted",
    MINT,
]
# The row of a sign-in by a person who holds three namespaces, and the row of a token
# minted on two of them, each as its writer files it under `-`.
SIGNED_IN: dict[str, Any] = {
    "client": "cli",
    "family": "f1",
    "namespaces": ["legal", "board", "finance"],
    "roles": ["viewer"],
}
MINTED: dict[str, Any] = {
    "subject": "sa:ci",
    "name": "ci",
    "jti": "j1",
    "namespaces": ["legal", "board"],
    "roles": ["writer"],
    "ns_roles": {"legal": "admin", "board": "viewer"},
    "consumer": "",
}
# The two rows for a caller whose read of the org shows `legal` alone.
SCOPED_SIGNED_IN = {**SIGNED_IN, "namespaces": ["legal"], "namespaces_hidden": 2}
SCOPED_MINTED = {
    **MINTED,
    "namespaces": ["legal"],
    "namespaces_hidden": 1,
    "ns_roles": {"legal": "admin"},
    "ns_roles_hidden": 1,
}
# The events whose row lists the namespaces a bot's consent covers, each with its role.
CONSENT_EVENTS = [
    "auth.delegation_granted",
    "auth.delegation_revoked",
    "auth.delegation_admin_consent_set",
]
# The row of a person's consent for a bot on three namespaces, as its writer files it
# under `-`.
CONSENTED: dict[str, Any] = {
    "bot": "helpdesk",
    "person": "ada",
    "consent_id": "c1",
    "ns_roles": [["legal", "viewer"], ["board", "writer"], ["finance", "viewer"]],
    "audiences": [],
    "expires_at": "2030-01-01T00:00:00.000Z",
    "renewed": False,
}
# The row a restore leaves under its target `team`, of a snapshot taken in `board`.
RESTORED: dict[str, Any] = {
    "snapshot_id": "88888888-8888-4888-8888-888888888888",
    "source_org": ORG,
    "source_namespace": "board",
    "snapshot_created_at": "2030-01-01T00:00:00+00:00",
    "counts": {"memories": 2, "types": 0, "grants": 1, "erased_skipped": 0},
}
# The op's own row of a fork into `team` of a procedure of `board`, as the transport
# shapes the call: the org of the original is blank for the call's own.
FORKED: dict[str, Any] = {
    "org": ORG,
    "namespace": NS,
    "agent": "-",
    "user_id": "-",
    "session_id": "-",
    "from_namespace": "board",
    "from_org": "",
    "memory_key": "procedure:deploy",
    "new_name": "",
    "reason": {"chars": 7},
}
# Each event with its row, the field that names the other namespace and the field that
# names that namespace's org.
NAMED_ELSEWHERE = [
    (RESTORE, RESTORED, "source_namespace", "source_org"),
    (FORK, FORKED, "from_namespace", "from_org"),
]


def _read(event: str, readable: set[str], stored: str) -> Any:
    return json.loads(
        caller_audit_subject(event, stored, org=ORG, readable_names=frozenset(readable))
    )


def test_a_reader_of_every_namespace_named_gets_the_row_as_stored() -> None:
    # Byte for byte: no key is added, sorted or spaced again.
    for event, stored in PAGE:
        assert (
            caller_audit_subject(event, stored, org=ORG, readable_names=frozenset(NAMES)) == stored
        )
        more = frozenset({*NAMES, "other"})
        assert caller_audit_subject(event, stored, org=ORG, readable_names=more) == stored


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
        caller_audit_subject(DECLASSIFIED, STORED["d"], org=ORG),
        caller_audit_subject(
            DECLASSIFIED, STORED["d"], org=ORG, readable_names=frozenset({"other"})
        ),
        # The names `code.repos` lists to a caller are not names it reads.
        caller_audit_subject(
            DECLASSIFIED, STORED["d"], org=ORG, listed_namespaces=frozenset(NAMES)
        ),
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
    assert caller_audit_subject(DECLASSIFIED, stored, org=ORG) == stored


def test_a_dropped_list_of_another_shape_names_only_what_the_reader_reads() -> None:
    """A value that is not a list is read as its one entry, and an entry that is not a
    name is left out and counted."""
    odd = json.dumps({"dropped": ["legal", 7, ["board"], None, {"finance": 1}]})
    assert _read(DECLASSIFIED, {"legal"}, odd) == {"dropped": ["legal"], "dropped_hidden": 4}
    one = json.dumps({"dropped": "legal"})
    assert (
        caller_audit_subject(DECLASSIFIED, one, org=ORG, readable_names=frozenset({"legal"})) == one
    )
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
        caller_audit_subject(MOVE, STORED["a"], org=ORG),
        caller_audit_subject(MOVE, STORED["l"], org=ORG),
        # The names `code.repos` lists to a caller are not names it reads.
        caller_audit_subject(MOVE, STORED["a"], org=ORG, listed_namespaces=frozenset(NAMES)),
        caller_audit_subject(MOVE, STORED["l"], org=ORG, listed_namespaces=frozenset(NAMES)),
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
    assert caller_audit_subject(MOVE, stored, org=ORG) == stored


@pytest.mark.parametrize("name", [7, ["legal"], {"legal": 1}, True])
def test_a_move_whose_other_end_is_not_a_name_is_blank(name: Any) -> None:
    for field in ("from_namespace", "to_namespace"):
        stored = json.dumps({field: name, "source_uris": []})
        assert _read(MOVE, NAMES, stored) == {field: "", "source_uris": []}


@pytest.mark.parametrize("stored", ["not json", "[1, 2]", '"legal"', "", "null"])
def test_a_subject_that_is_not_an_object_is_withheld_whole(stored: str) -> None:
    for event in (MOVE, DECLASSIFIED):
        for readable in (frozenset(), frozenset(NAMES)):
            assert caller_audit_subject(event, stored, org=ORG, readable_names=readable) == "{}"


def test_another_event_naming_the_same_fields_is_answered_as_stored() -> None:
    for stored in (*STORED.values(), "not json"):
        assert caller_audit_subject("memory.set", stored, org=ORG) == stored


def test_an_event_is_scoped_by_one_rule() -> None:
    from server.code.domain.audit_names import NAMING_OPS
    from server.identity.domain.label_settings_audit import CHANGED_EVENT
    from server.memory.domain.copy_rules import SOURCE_NAMING_EVENTS

    assert set(audit_naming.NAMING_EVENTS) == {
        MOVE,
        DECLASSIFIED,
        RESTORE,
        FORK,
        *HELD_EVENTS,
        *CONSENT_EVENTS,
    }
    others = {*NAMING_OPS, *SOURCE_NAMING_EVENTS, CHANGED_EVENT}
    assert not set(audit_naming.NAMING_EVENTS) & others


@pytest.mark.parametrize(("event", "row", "name", "of_org"), NAMED_ELSEWHERE)
def test_a_restore_and_a_fork_name_their_source_only_to_a_reader_of_it(
    event: str, row: dict[str, Any], name: str, of_org: str
) -> None:
    stored = json.dumps(row)
    reads = frozenset({"board"})
    # Byte for byte to a reader of the source, whichever way the row says the org is its own.
    assert caller_audit_subject(event, stored, readable_names=reads, org=ORG) == stored
    same = json.dumps({**row, of_org: ORG})
    assert caller_audit_subject(event, same, readable_names=reads, org=ORG) == same
    for readable in (set(), {"legal", "finance"}, {NS}):
        answered = caller_audit_subject(event, stored, readable_names=frozenset(readable), org=ORG)
        assert json.loads(answered) == {**row, name: ""}
        assert "board" not in answered
    # The names `code.repos` lists to a caller are not names it reads.
    listed = caller_audit_subject(event, stored, listed_namespaces=reads, org=ORG)
    assert json.loads(listed) == {**row, name: ""}


@pytest.mark.parametrize(("event", "row", "name", "of_org"), NAMED_ELSEWHERE)
def test_a_source_in_another_org_is_named_to_no_reader(
    event: str, row: dict[str, Any], name: str, of_org: str
) -> None:
    """The caller's reads are of the row's org: a namespace it reads there says nothing
    of one with the same name in another org, so neither that name nor that org is
    answered."""
    stored = json.dumps({**row, of_org: "rival"})
    for readable in (frozenset(), frozenset({"board"})):
        answered = caller_audit_subject(event, stored, readable_names=readable, org=ORG)
        assert json.loads(answered) == {**row, name: "", of_org: ""}
        assert "rival" not in answered and "board" not in answered
        assert audit_naming.other_namespaces(event, stored, ORG) == set()
    # An audit subject keeps an org's name whole, so two long names that begin alike
    # are two orgs.
    long = "a" * 300
    near = json.dumps({**row, of_org: long + "b"})
    answered = caller_audit_subject(event, near, org=long, readable_names=frozenset({"board"}))
    assert json.loads(answered) == {**row, name: "", of_org: ""}
    own = json.dumps({**row, of_org: long})
    assert caller_audit_subject(event, own, org=long, readable_names=frozenset({"board"})) == own
    # The org is blank beside a source that names no namespace too.
    orphan = json.dumps({**row, name: "", of_org: "rival"})
    assert json.loads(caller_audit_subject(event, orphan, org=ORG)) == {**row, name: "", of_org: ""}


@pytest.mark.parametrize(("event", "row", "name", "of_org"), NAMED_ELSEWHERE)
def test_a_restore_or_a_fork_row_that_names_no_source_is_answered_as_stored(
    event: str, row: dict[str, Any], name: str, of_org: str
) -> None:
    for unnamed in ({**row, name: ""}, {k: v for k, v in row.items() if k not in (name, of_org)}):
        stored = json.dumps(unnamed)
        assert caller_audit_subject(event, stored, org=ORG) == stored
        assert audit_naming.other_namespaces(event, stored, ORG) == set()


async def test_the_row_a_fork_writes_is_the_row_a_reader_is_scoped() -> None:
    """Fails when the transport shapes a fork's call into a row whose fields the readers
    do not scope."""
    from server.memory.api.models_procedure import ProcedureForkInput
    from server.memory.api.ops_procedure import procedure_fork
    from server.observability import audit

    sent = ProcedureForkInput(
        org=ORG,
        namespace=NS,
        from_namespace="board",
        memory_key="procedure:deploy",
        reason="because",
    )
    assert procedure_fork.audit and procedure_fork.name == FORK
    subject = audit.op_subject(procedure_fork, sent, None)
    assert {k: subject[k] for k in FORKED} == FORKED
    stored = json.dumps(subject)
    assert (
        caller_audit_subject(FORK, stored, readable_names=frozenset({"board"}), org=ORG) == stored
    )
    assert "board" not in caller_audit_subject(FORK, stored, org=ORG)
    away = json.dumps(
        audit.op_subject(procedure_fork, sent.model_copy(update={"from_org": "rival"}), None)
    )
    answered = caller_audit_subject(FORK, away, readable_names=frozenset({"board"}), org=ORG)
    assert "board" not in answered and "rival" not in answered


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
    assert caller_audit_subject(event, stored, org=ORG, readable_names=frozenset(NAMES)) == stored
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


# A caller who reads `legal` alone lists three rows of each event: a source it reads, one
# it does not, and one of another org that has a namespace of the name it reads.
ELSEWHERE_PAGE = [
    (event, json.dumps({**row, name: source, of_org: of}))
    for event, row, name, of_org in NAMED_ELSEWHERE
    for source, of in (("legal", row[of_org]), ("board", row[of_org]), ("legal", "rival"))
]
SCOPED_ELSEWHERE = [
    {**row, name: answered, of_org: of}
    for event, row, name, of_org in NAMED_ELSEWHERE
    for answered, of in (("legal", row[of_org]), ("", row[of_org]), ("", ""))
]


async def test_the_readers_ask_for_a_restore_s_and_a_fork_s_source_in_the_row_s_org(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    """Fails when `audit.list`, `erasure.export` or a snapshot's audit tail answers a
    restore's or a fork's row without the org its rows are read in, or checks a name of
    another org in the caller's own."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.erasure.app import handlers
    from server.identity.api.models import NamespaceSnapshotInput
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
            row_hash="ab" * 32,
        )
        for n, (event, stored) in enumerate(ELSEWHERE_PAGE)
    ]
    rows = await handler._caller_rows(ORG, page)
    assert [json.loads(r.subject) for r in rows] == SCOPED_ELSEWHERE
    # A row answered as stored keeps its hash, and a row with a name left out answers none.
    assert [r.row_hash for r in rows] == ["ab" * 32, "", ""] * 2
    assert sorted(asked) == ["board", "legal"]

    asked.clear()
    exported: list[dict[str, object]] = [
        {"event_type": event, "namespace": NS, "subject": stored}
        for event, stored in ELSEWHERE_PAGE
    ]
    _, audited = await handlers._as_the_caller_reads(ORG, [], exported)
    assert [json.loads(str(r["subject"])) for r in audited] == SCOPED_ELSEWHERE
    assert sorted(asked) == ["board", "legal"]

    asked.clear()

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "loom.audit_log" not in sql:
                return []
            return [
                {
                    "ts": now,
                    "event_type": event,
                    "org": ORG,
                    "namespace": NS,
                    "actor": "user:root",
                    "subject": stored,
                    "request_id": f"r{n}",
                }
                for n, (event, stored) in enumerate(ELSEWHERE_PAGE)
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
        NamespaceSnapshotInput(org=ORG, namespace=NS, include_audit_tail_n=10)
    )
    assert [json.loads(a.subject_json) for a in out.audit_tail] == SCOPED_ELSEWHERE
    assert sorted(asked) == ["board", "legal"]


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
                {
                    "ts": now,
                    "event_type": event,
                    "org": ORG,
                    "namespace": NS,
                    "actor": "user:root",
                    "subject": stored,
                    "request_id": f"r{n}",
                }
                for n, (event, stored) in enumerate(PAGE)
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


@pytest.mark.parametrize("event", HELD_EVENTS)
def test_a_row_that_lists_held_namespaces_names_only_those_the_reader_is_shown(
    event: str,
) -> None:
    stored = json.dumps(SIGNED_IN)
    # Byte for byte to a reader of every name.
    assert caller_audit_subject(event, stored, org=ORG, readable_names=frozenset(NAMES)) == stored
    assert _read(event, {"legal"}, stored) == SCOPED_SIGNED_IN
    # The list keeps its stored order.
    got = _read(event, {"finance", "legal"}, stored)
    assert (got["namespaces"], got["namespaces_hidden"]) == (["legal", "finance"], 1)
    for answered in (
        caller_audit_subject(event, stored, org=ORG),
        caller_audit_subject(event, stored, org=ORG, readable_names=frozenset({"other"})),
        # The names `code.repos` lists to a caller are not names it reads.
        caller_audit_subject(event, stored, org=ORG, listed_namespaces=frozenset(NAMES)),
    ):
        assert json.loads(answered) == {**SIGNED_IN, "namespaces": [], "namespaces_hidden": 3}
        assert not any(name in answered for name in NAMES)


def test_a_minted_token_s_role_map_keeps_only_the_namespaces_the_reader_is_shown() -> None:
    stored = json.dumps(MINTED)
    assert caller_audit_subject(MINT, stored, org=ORG, readable_names=frozenset(NAMES)) == stored
    assert _read(MINT, {"legal"}, stored) == SCOPED_MINTED
    assert "board" not in caller_audit_subject(
        MINT, stored, org=ORG, readable_names=frozenset({"legal"})
    )
    # A token with no role map keeps the field as its writer stored it.
    flat = {**MINTED, "ns_roles": None}
    assert _read(MINT, {"legal"}, json.dumps(flat)) == {
        **flat,
        "namespaces": ["legal"],
        "namespaces_hidden": 1,
    }
    assert caller_audit_subject(
        MINT, json.dumps(flat), org=ORG, readable_names=frozenset(NAMES)
    ) == (json.dumps(flat))
    # A map of another shape names nothing to a reader of none of it.
    odd = {**MINTED, "namespaces": [], "ns_roles": ["board"]}
    assert "board" not in caller_audit_subject(MINT, json.dumps(odd), org=ORG)


@pytest.mark.parametrize("event", HELD_EVENTS)
def test_a_claim_of_every_namespace_names_none_and_is_answered_as_stored(event: str) -> None:
    stored = json.dumps({**MINTED, "namespaces": ["*"], "ns_roles": {"*": "viewer"}})
    assert caller_audit_subject(event, stored, org=ORG) == stored
    assert audit_naming.held_namespaces(event, stored, ORG) == set()
    beside = json.dumps({**SIGNED_IN, "namespaces": ["*", "board"]})
    assert json.loads(caller_audit_subject(event, beside, org=ORG)) == {
        **SIGNED_IN,
        "namespaces": ["*"],
        "namespaces_hidden": 1,
    }


@pytest.mark.parametrize("event", CONSENT_EVENTS)
def test_a_consent_s_row_keeps_only_the_pairs_whose_namespace_the_reader_is_shown(
    event: str,
) -> None:
    stored = json.dumps(CONSENTED)
    # Byte for byte to a reader of every name.
    assert caller_audit_subject(event, stored, org=ORG, readable_names=frozenset(NAMES)) == stored
    assert _read(event, {"legal"}, stored) == {
        **CONSENTED,
        "ns_roles": [["legal", "viewer"]],
        "ns_roles_hidden": 2,
    }
    # The list keeps its stored order.
    got = _read(event, {"finance", "legal"}, stored)
    assert got["ns_roles"] == [["legal", "viewer"], ["finance", "viewer"]]
    assert got["ns_roles_hidden"] == 1
    answered = caller_audit_subject(event, stored, org=ORG)
    assert json.loads(answered) == {**CONSENTED, "ns_roles": [], "ns_roles_hidden": 3}
    assert not any(name in answered for name in NAMES)
    # The names are asked of the caller's read of the org, never of a viewer check.
    assert audit_naming.held_namespaces(event, stored, ORG) == NAMES
    assert audit_naming.other_namespaces(event, stored, ORG) == set()
    # An entry that is no pair names nothing: it is left out and counted.
    odd = {**CONSENTED, "ns_roles": [["legal", "viewer"], "board", ["finance"], {"board": 1}]}
    assert _read(event, NAMES, json.dumps(odd)) == {
        **odd,
        "ns_roles": [["legal", "viewer"]],
        "ns_roles_hidden": 3,
    }
    assert audit_naming.held_namespaces(event, json.dumps(odd), ORG) == {"legal"}
    # A consent on every namespace names none.
    every = json.dumps({**CONSENTED, "ns_roles": [["*", "viewer"]]})
    assert caller_audit_subject(event, every, org=ORG) == every


def test_held_namespaces_are_asked_of_the_org_read_and_the_others_of_a_viewer_check() -> None:
    for event in HELD_EVENTS:
        stored = json.dumps(MINTED)
        assert audit_naming.other_namespaces(event, stored, ORG) == set()
        assert copy_rule_audit.audit_names(event, stored, ORG) == set()
        assert audit_naming.held_namespaces(event, stored, ORG) == {"legal", "board"}
    for event, stored in PAGE:
        assert audit_naming.held_namespaces(event, stored, ORG) == set()


@pytest.fixture
def org_read(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """A caller whose read of the whole org shows `legal` alone: the names each read of
    that scope was asked for."""
    reads: list[list[str]] = []
    scope = object()

    async def resolve_org_scope(org: str) -> object:
        assert org == ORG
        return scope

    async def admitted(asked_scope: object, names: list[str]) -> list[str]:
        assert asked_scope is scope
        reads.append(list(names))
        return [name for name in names if name == "legal"]

    monkeypatch.setattr(copy_rule_audit, "resolve_org_scope", resolve_org_scope)
    monkeypatch.setattr(copy_rule_audit, "admitted", admitted)
    return reads


HELD_PAGE = [
    ("auth.sso_signin", json.dumps(SIGNED_IN)),
    (MINT, json.dumps(MINTED)),
    ("auth.sso_linked", json.dumps({"email": "a@example.com", "by": "self", "namespaces": []})),
    (MINT, json.dumps({**MINTED, "namespaces": ["legal"], "ns_roles": {"legal": "admin"}})),
]
SCOPED_HELD_PAGE = [
    SCOPED_SIGNED_IN,
    SCOPED_MINTED,
    {"email": "a@example.com", "by": "self", "namespaces": []},
    {**MINTED, "namespaces": ["legal"], "ns_roles": {"legal": "admin"}},
]


async def test_the_readers_take_held_namespaces_from_the_caller_s_read_of_the_org(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], org_read: list[list[str]]
) -> None:
    """Fails when `audit.list`, `erasure.export` or a snapshot's audit tail answers a
    sign-in's, a link's or a mint's row without asking which of its namespaces the
    caller's read of the org shows, or asks a viewer check of each."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.erasure.app import handlers
    from server.identity.api.models import NamespaceSnapshotInput
    from server.insights.app import audit as handler

    now = datetime(2030, 1, 1, tzinfo=UTC)
    page = [
        AuditRow(
            ts=now,
            event_type=event,
            org=ORG,
            namespace="-",
            actor="user:root",
            subject=stored,
            request_id=f"r{n}",
            row_hash="ab" * 32,
        )
        for n, (event, stored) in enumerate(HELD_PAGE)
    ]
    rows = await handler._caller_rows(ORG, page)
    assert [json.loads(r.subject) for r in rows] == SCOPED_HELD_PAGE
    # A row answered as stored keeps its hash, and a row with a name left out answers none.
    assert [r.row_hash for r in rows] == ["", "", "ab" * 32, "ab" * 32]
    assert rows[3].subject == HELD_PAGE[3][1]
    # One read of the scope for the page, and no viewer check of a name.
    assert org_read == [["board", "finance", "legal"]] and asked == []

    org_read.clear()
    exported: list[dict[str, object]] = [
        {"event_type": event, "namespace": "-", "subject": stored} for event, stored in HELD_PAGE
    ]
    _, audited = await handlers._as_the_caller_reads(ORG, [], exported)
    assert [json.loads(str(r["subject"])) for r in audited] == SCOPED_HELD_PAGE
    assert org_read == [["board", "finance", "legal"]] and asked == []

    org_read.clear()

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "loom.audit_log" not in sql:
                return []
            return [
                {
                    "ts": now,
                    "event_type": event,
                    "org": ORG,
                    "namespace": NS,
                    "actor": "user:root",
                    "subject": stored,
                    "request_id": f"r{n}",
                }
                for n, (event, stored) in enumerate(HELD_PAGE)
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
        NamespaceSnapshotInput(org=ORG, namespace="legal", include_audit_tail_n=10)
    )
    assert [json.loads(a.subject_json) for a in out.audit_tail] == SCOPED_HELD_PAGE
    # The tail's rows are filed under `legal`, which the scope is not asked about.
    assert org_read == [["board", "finance"]] and asked == []


async def test_a_page_with_no_held_namespace_reads_no_org_scope(
    asked: list[str], org_read: list[list[str]]
) -> None:
    unnamed = [
        ("auth.sso_linked", json.dumps({"email": "a@example.com", "namespaces": []})),
        (MINT, json.dumps({**MINTED, "namespaces": ["*"], "ns_roles": None})),
        ("auth.sso_signin", "not json"),
    ]
    readable = await copy_rule_audit.readable_names(ORG, [*PAGE, *unnamed], op="audit.list")
    assert readable == frozenset({"legal"}) and org_read == []
    # The names of both kinds are answered together, each asked its own way.
    asked.clear()
    readable = await copy_rule_audit.readable_names(ORG, [*PAGE, *HELD_PAGE], op="audit.list")
    assert readable == frozenset({"legal"})
    assert sorted(asked) == ["board", "finance", "legal"]
    assert org_read == [["board", "finance", "legal"]]


async def test_an_org_scope_that_cannot_be_read_withholds_every_held_name(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    from server.auth import fail_closed
    from server.core.errors import BackendUnavailableError

    marked: list[bool] = []

    async def unread(org: str) -> object:
        raise BackendUnavailableError("the label state is unread")

    monkeypatch.setattr(copy_rule_audit, "resolve_org_scope", unread)
    monkeypatch.setattr(fail_closed, "note_answered_unverified", lambda: marked.append(True))
    readable = await copy_rule_audit.readable_names(ORG, HELD_PAGE, op="audit.list")
    assert readable == frozenset() and marked == [True] and asked == []
    for (event, stored), row in zip(HELD_PAGE[:2], (SIGNED_IN, MINTED), strict=True):
        answered = json.loads(caller_audit_subject(event, stored, org=ORG, readable_names=readable))
        assert answered["namespaces"] == [] and answered["namespaces_hidden"] == len(
            row["namespaces"]
        )


async def test_the_rows_the_mints_and_a_password_link_write_are_the_rows_a_reader_is_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a writer files the namespaces a token or an account holds in a field the
    readers do not scope."""
    import argparse

    from server.cli import access
    from server.identity.app import password_link
    from server.insights.app import admin_routes
    from server.observability import audit

    written: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(event: str, *, org: str, namespace: str, actor: str, subject: Any) -> bool:
        written.append((event, namespace, subject))
        return True

    async def save_pending(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(password_link.oauth.store, "save_pending", save_pending)
    granted = SimpleNamespace(
        namespaces=["legal", "board"],
        roles=["writer"],
        ns_roles={"legal": "admin", "board": "viewer"},
    )
    await admin_routes._audit_mint(
        SimpleNamespace(subject="root"),  # type: ignore[arg-type]
        SimpleNamespace(org=ORG, name="ci", consumer=""),  # type: ignore[arg-type]
        granted,  # type: ignore[arg-type]
        "sa:ci",
        "j1",
    )
    accounts = [{"org": ORG, "namespace": "legal"}, {"org": ORG, "namespace": "board"}]
    await password_link.make_link("A@example.com", accounts, by="root")
    assert await access._audit_platform_admin_mint(
        argparse.Namespace(org=ORG, subject="root", ttl_days=1),
        {"jti": "j2", "namespaces": ["legal", "board"]},
    )
    assert [(event, filed) for event, filed, _ in written] == [
        (MINT, "-"),
        ("auth.password_link_made", "-"),
        ("auth.platform_admin_minted", "-"),
    ]
    for event, _, subject in written:
        stored = json.dumps(subject)
        both = frozenset({"legal", "board"})
        assert caller_audit_subject(event, stored, org=ORG, readable_names=both) == stored
        answered = caller_audit_subject(event, stored, org=ORG, readable_names=frozenset({"legal"}))
        assert "board" not in answered
        assert json.loads(answered)["namespaces"] == ["legal"]
        assert json.loads(answered)["namespaces_hidden"] == 1


async def test_the_row_an_adopt_writes_is_the_row_a_reader_is_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an adopt files the namespaces of the accounts it links in a field the
    readers do not scope."""
    from server.identity.app import account_admin

    written: list[tuple[str, str, dict[str, Any]]] = []

    async def emit(event: str, *, org: str, namespace: str, actor: str, subject: Any) -> bool:
        written.append((event, namespace, subject))
        return True

    async def link_live(email: str, accounts: list[tuple[str, str]], by: str) -> Any:
        return accounts

    monkeypatch.setattr(account_admin.audit, "emit", emit)
    monkeypatch.setattr(account_admin.sso_links, "link_live", link_live)
    monkeypatch.setattr(account_admin.settings, "oauth_login_provider", "oidc")
    plan = [
        {"email": "a@example.com", "org": ORG, "owner": "a", "namespace": name, "skip": False}
        for name in ("legal", "board")
    ]
    assert await account_admin.adopt(plan, by="root", keep_tokens=True) == 2
    [(event, filed, subject)] = written
    assert (event, filed) == ("auth.sso_linked", "-")
    stored = json.dumps(subject)
    assert _read(event, {"legal", "board"}, stored) == subject
    answered = _read(event, {"legal"}, stored)
    assert (answered["namespaces"], answered["namespaces_hidden"]) == (["legal"], 1)


async def _snapshot(
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
    events: list[tuple[str, str]],
    copied_from: tuple[str, ...] = (),
) -> Any:
    """A snapshot of `namespace` whose audit log holds `events` and whose memories are one
    row copied from each namespace of `copied_from`, keyed by it."""
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput
    from server.memory.app import snapshot_rows

    now = datetime(2030, 1, 1, tzinfo=UTC)

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "loom.audit_log" not in sql:
                return []
            return [
                {
                    "ts": now,
                    "event_type": event,
                    "org": ORG,
                    "namespace": namespace,
                    "actor": "user:root",
                    "subject": stored,
                    "request_id": f"r{n}",
                }
                for n, (event, stored) in enumerate(events)
            ]

        async def query_one(self, sql: str, params: Any = None) -> None:
            return None

        async def insert(self, *a: Any, **k: Any) -> None:
            return None

    async def _rows(*a: Any, **k: Any) -> Any:
        return snapshot_rows.NamespaceRows(
            [
                {
                    "memory_id": f"00000000-0000-4000-8000-00000000000{n}",
                    "agent": "a",
                    "user_id": "-",
                    "session_id": "-",
                    "run_id": "-",
                    "memory_key": source,
                    "memory_type": "semantic",
                    "value": '"v"',
                    "confidence": 1.0,
                    "source_trace": "",
                    "pinned": 0,
                    "sensitivity": "",
                    "cross_promoted_from_namespace": source,
                    "cross_promoted_from_memory_id": "99999999-9999-4999-8999-999999999999",
                }
                for n, source in enumerate(copied_from)
            ]
        )

    async def _no_types(org: str, namespace: str) -> list[Any]:
        return []

    monkeypatch.setattr(ns_handlers, "get_client", lambda: _CH())
    monkeypatch.setattr(snapshot_rows, "read_namespace", _rows)
    monkeypatch.setattr(types, "list_type_configs", _no_types)
    monkeypatch.setattr(registry, "resolve_subject", lambda *a: "alice")
    return await ns_handlers.handle_namespace_snapshot(
        NamespaceSnapshotInput(org=ORG, namespace=namespace, include_audit_tail_n=10)
    )


async def test_a_row_names_the_namespace_it_is_filed_under_to_every_reader_of_it(
    monkeypatch: pytest.MonkeyPatch, asked: list[str], org_read: list[list[str]]
) -> None:
    """A token minted on one namespace is filed under it and lists it, and a caller is
    served that row as a reader of the namespace, which its read of the whole org can
    leave out. Fails when `audit.list`, `erasure.export` or a snapshot's audit tail
    counts the namespace a row is filed under among the ones it hides, or names it in a
    row filed elsewhere."""
    from server.erasure.app import handlers
    from server.insights.app import audit as handler

    minted = {**MINTED, "namespaces": ["board"], "ns_roles": {"board": "viewer"}}
    stored = json.dumps(minted)
    hidden = {
        **minted,
        "namespaces": [],
        "namespaces_hidden": 1,
        "ns_roles": {},
        "ns_roles_hidden": 1,
    }
    page = [
        AuditRow(
            ts=datetime(2030, 1, 1, tzinfo=UTC),
            event_type=MINT,
            org=ORG,
            namespace=filed,
            actor="user:root",
            subject=stored,
            request_id=f"r{n}",
            row_hash="ab" * 32,
        )
        for n, filed in enumerate(("board", "-"))
    ]
    own, elsewhere = await handler._caller_rows(ORG, page)
    assert (own.subject, own.row_hash) == (stored, "ab" * 32)
    assert (json.loads(elsewhere.subject), elsewhere.row_hash) == (hidden, "")

    exported: list[dict[str, object]] = [
        {"event_type": MINT, "namespace": filed, "subject": stored} for filed in ("board", "-")
    ]
    _, audited = await handlers._as_the_caller_reads(ORG, [], exported)
    assert audited[0]["subject"] == stored
    assert json.loads(str(audited[1]["subject"])) == hidden

    out = await _snapshot(monkeypatch, "board", [(MINT, stored)])
    assert [a.subject_json for a in out.audit_tail] == [stored]
    # The caller's read of the org shows `legal` alone: it is asked about `board` for the
    # row filed elsewhere, on the page and in the export, and not for the tail, whose rows
    # are filed under `board`. No name took a viewer check.
    assert org_read == [["board"]] * 2 and asked == []


async def test_rows_that_list_only_the_namespace_they_are_filed_under_read_no_org_scope(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    """A token minted on one namespace is filed under it and lists it alone, so a page of
    that namespace's rows, an export of it and its snapshot's audit tail list no other
    held namespace. Fails when `audit.list`, `erasure.export` or a snapshot's audit tail
    resolves the caller's read of the org for such rows, or marks the request when that
    read cannot be made: every name of the rows is one their reader is told."""
    from server.auth import fail_closed
    from server.core.errors import BackendUnavailableError
    from server.erasure.app import handlers
    from server.insights.app import audit as handler

    resolved: list[str] = []
    marked: list[bool] = []

    async def unread(org: str) -> object:
        resolved.append(org)
        raise BackendUnavailableError("the label state is unread")

    monkeypatch.setattr(copy_rule_audit, "resolve_org_scope", unread)
    monkeypatch.setattr(fail_closed, "note_answered_unverified", lambda: marked.append(True))
    stored = json.dumps({**MINTED, "namespaces": ["board"], "ns_roles": {"board": "viewer"}})
    page = [
        AuditRow(
            ts=datetime(2030, 1, 1, tzinfo=UTC),
            event_type=MINT,
            org=ORG,
            namespace="board",
            actor="user:root",
            subject=stored,
            request_id=f"r{n}",
            row_hash="ab" * 32,
        )
        for n in range(2)
    ]
    rows = await handler._caller_rows(ORG, page)
    assert [(r.subject, r.row_hash) for r in rows] == [(stored, "ab" * 32)] * 2

    exported: list[dict[str, object]] = [
        {"event_type": MINT, "namespace": "board", "subject": stored} for _ in range(2)
    ]
    _, audited = await handlers._as_the_caller_reads(ORG, [], exported)
    assert [r["subject"] for r in audited] == [stored] * 2

    out = await _snapshot(monkeypatch, "board", [(MINT, stored)] * 2)
    assert [a.subject_json for a in out.audit_tail] == [stored] * 2
    assert resolved == [] and marked == [] and asked == []


async def test_a_snapshot_row_s_lineage_is_named_by_the_viewer_check_alone(
    monkeypatch: pytest.MonkeyPatch, asked: list[str]
) -> None:
    """A snapshot's audit tail answers the namespaces an account holds by the caller's
    read of the whole org, and a row's lineage by a viewer check of its source. Fails
    when a row copied from a namespace that only the caller's read of the org shows
    keeps its lineage, or when a source the caller reads loses it."""
    scope = object()

    async def resolve_org_scope(org: str) -> object:
        return scope

    async def admitted(asked_scope: object, names: list[str]) -> list[str]:
        return [name for name in names if name == "board"]

    monkeypatch.setattr(copy_rule_audit, "resolve_org_scope", resolve_org_scope)
    monkeypatch.setattr(copy_rule_audit, "admitted", admitted)
    signed_in = json.dumps({**SIGNED_IN, "namespaces": ["board"]})
    out = await _snapshot(
        monkeypatch, NS, [("auth.sso_signin", signed_in)], copied_from=("board", "legal")
    )
    # The tail names `board`, which the caller's read of the org shows.
    assert [a.subject_json for a in out.audit_tail] == [signed_in]
    # The viewer check, which admits `legal` alone, decides each row's lineage.
    lineage = {
        m.memory_key: (m.cross_promoted_from_namespace, m.cross_promoted_from_memory_id)
        for m in out.memories
    }
    assert lineage == {
        "board": ("", ""),
        "legal": ("legal", "99999999-9999-4999-8999-999999999999"),
    }
    assert sorted(asked) == ["board", "legal"]
