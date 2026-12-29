"""The audit row of a labelled row names it only to a reader the label scope admits.

A write, removal or read of a row stored in a derived shadow, or carrying a removal, files
its audit row under the target, where every reader of the target lists it. The row's label
rides the audit subject (`audit_label.FIELD`): set by the receipts that name their rows, and
for every other audit row of the request taken from the rows its row builders and served
reads noted that the subject names by key, id, URI or content hash
(`test_audit_label_reads.py`). `audit.list`, a namespace snapshot's audit
tail and `erasure.export` serve such a row only when the caller's label scope admits every
label it carries, and serve no label.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import audit_label, label_scope, request_work
from server.core.label_scope import LabelScope
from server.erasure.domain.failure_reason import caller_audit_subject
from server.insights.store.audit import AuditRow
from server.observability.audit import audit_row
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ORG, TARGET, SHADOW, OTHER = "acme", "c", "c~derived", "d"
READ_SET, OTHER_SET = 7, 8
REMOVAL = "finance#0:default_label"
MEMORY_ID = "11111111-1111-1111-1111-111111111111"
# A labelled write's version row, as `memory.set` stores it in the target's shadow.
LABELLED = {
    "org": ORG,
    "namespace": SHADOW,
    "memory_id": MEMORY_ID,
    "memory_key": "plan",
    "input_namespaces": ["r1#0"],
    "label_set_id": READ_SET,
    "reach_removed": [],
}
LABEL = {
    "namespace": SHADOW,
    "input_namespaces": ["r1#0"],
    "label_set_id": READ_SET,
    "reach_removed": [],
}
# A row of the target that carries a removal.
REMOVED = {
    "namespace": TARGET,
    "input_namespaces": [],
    "label_set_id": 0,
    "reach_removed": [REMOVAL],
}
PLAIN = {"namespace": TARGET, "memory_key": "plain", "label_set_id": 0, "reach_removed": []}

# Scopes of the target: one that reads the set the labelled row carries, one that holds no
# shadow set, one that leaves out the rows that carry the removal.
READS_SET = LabelScope(targets=(TARGET,), shadows={SHADOW: (READ_SET,)})
NO_SHADOW = LabelScope(targets=(TARGET,))
HIDES_REMOVAL = LabelScope(targets=(TARGET,), unheld={TARGET: (REMOVAL,)})


def _subject(**fields: Any) -> str:
    return json.dumps(fields, sort_keys=True)


@pytest.fixture
def bag() -> Iterator[request_work.RequestWork]:
    """A request's work bag, bound for the test alone."""
    work = request_work.RequestWork()
    with request_work.bind(work):
        yield work


def _scope(monkeypatch: pytest.MonkeyPatch, scope: LabelScope) -> list[tuple[str, Any]]:
    """Install a loader that answers `scope` for every target; the calls it answered."""
    asked: list[tuple[str, Any]] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((org, targets))
        return scope

    monkeypatch.setattr(label_scope, "_loader", load)
    return asked


def test_a_row_every_reader_of_its_namespace_reads_has_no_label() -> None:
    assert audit_label.label_of(PLAIN) is None
    assert audit_label.label_of({}) is None
    assert audit_label.subject_field(PLAIN) == {audit_label.FIELD: []}


def test_a_shadow_row_and_a_row_with_a_removal_have_their_labels() -> None:
    """The label names where the row is stored and its label columns, from a mapping or an
    object, or from the name a write stores under when the columns do not carry it. A row
    with a label set is stored in the shadow, so a read that presented it under the
    target's name still names the shadow."""
    assert audit_label.label_of(LABELLED) == LABEL
    assert audit_label.label_of(SimpleNamespace(**LABELLED)) == LABEL
    columns = {k: v for k, v in LABELLED.items() if k != "namespace"}
    assert audit_label.label_of(columns, namespace=SHADOW) == LABEL
    assert audit_label.label_of({**LABELLED, "namespace": TARGET}) == LABEL
    assert audit_label.label_of(REMOVED) == REMOVED
    # Once each, the unlabelled rows left out.
    field = audit_label.subject_field(LABELLED, PLAIN, LABELLED, REMOVED)
    assert field == {audit_label.FIELD: [LABEL, REMOVED]}


def _stored(namespace: str, subject: Any, org: str = ORG) -> Any:
    """The subject an audit row of `org` and `namespace` stores."""
    return json.loads(audit_row("memory.delete", org, namespace, "a", subject)["subject"])


def test_an_audit_row_takes_the_labels_of_the_noted_rows_its_subject_names(
    bag: request_work.RequestWork,
) -> None:
    """A subject that sets no labels takes the label of each row the request noted under
    its org and target, a shadow's included, whose key, id, URI or content hash it holds as
    a value at any depth. A subject that names no noted row, or names one of another org or
    target, is stored as given."""
    audit_label.note(PLAIN)
    audit_label.note(LABELLED)
    audit_label.note(LABELLED)
    elsewhere = {**LABELLED, "namespace": f"{OTHER}~derived", "memory_key": "draft"}
    audit_label.note(elsewhere)
    assert bag.row_labels == {
        (ORG, TARGET, "plan"): [LABEL],
        (ORG, TARGET, MEMORY_ID): [LABEL],
        (ORG, OTHER, "draft"): [{**LABEL, "namespace": f"{OTHER}~derived"}],
        (ORG, OTHER, MEMORY_ID): [{**LABEL, "namespace": f"{OTHER}~derived"}],
    }
    for namespace, subject in (
        (TARGET, {"memory_key": "plan"}),
        (SHADOW, {"memory_key": "plan"}),
        (TARGET, {"ids": [{"id": uuid.UUID(MEMORY_ID)}]}),
        (TARGET, {"keys": ["other", "plan"], "memory_key": "plan"}),
    ):
        as_stored = json.loads(json.dumps(subject, default=str))
        assert _stored(namespace, subject) == {**as_stored, audit_label.FIELD: [LABEL]}, subject
    for namespace, subject, org in (
        (TARGET, {"memory_key": "other"}, ORG),
        (TARGET, {"plan": 1}, ORG),  # a field name is not a value
        (TARGET, {"memory_key": "draft"}, ORG),  # a row of another target
        ("e", {"memory_key": "plan"}, ORG),
        (TARGET, {"memory_key": "plan"}, "globex"),
    ):
        assert _stored(namespace, subject, org) == subject, (namespace, subject, org)


def test_an_audit_row_that_sets_its_labels_keeps_them(bag: request_work.RequestWork) -> None:
    """A receipt that names its rows keeps the labels it sets and is stored without the
    field when it sets none; a subject that is not an object is stored as given."""
    audit_label.note(LABELLED)
    own = audit_label.subject_field(REMOVED)
    assert audit_label.stored_subject(ORG, TARGET, {"k": "plan", **own}) == {"k": "plan", **own}
    none = audit_label.subject_field(PLAIN)
    assert audit_label.stored_subject(ORG, TARGET, {"k": "plan", **none}) == {"k": "plan"}
    assert audit_label.stored_subject(ORG, TARGET, ["plan"]) == ["plan"]
    assert audit_label.stored_subject(ORG, TARGET, "plan") == "plan"


def test_outside_a_request_nothing_is_noted() -> None:
    with request_work.bind(None):
        audit_label.note(LABELLED)
        assert audit_label.stored_subject(ORG, TARGET, {"k": "plan"}) == {"k": "plan"}


def test_a_row_written_unnoted_labels_no_audit_row(bag: request_work.RequestWork) -> None:
    """A version a write or delete leaves behind without serving it to its caller is noted
    for no audit row, so the caller's own row of the key is stored as with no such
    version; a row written after the block is noted again."""
    with audit_label.unnoted():
        audit_label.note(LABELLED)
    assert bag.row_labels == {}
    assert _stored(TARGET, {"memory_key": "plan"}) == {"memory_key": "plan"}
    audit_label.note(LABELLED)
    assert _stored(TARGET, {"memory_key": "plan"}) == {
        "memory_key": "plan",
        audit_label.FIELD: [LABEL],
    }


def test_a_request_of_many_labelled_rows_labels_each_audit_row_by_its_own(
    bag: request_work.RequestWork,
) -> None:
    """There is no bound on what a request notes, and an audit row takes the labels of the
    rows it names alone, so a request that touches many labelled rows hides no other row
    from a reader."""
    for set_id in range(1, 200):
        audit_label.note(
            {**LABELLED, "memory_id": "", "memory_key": f"k{set_id}", "label_set_id": set_id}
        )
    assert len(bag.row_labels) == 199
    assert _stored(TARGET, {"memory_key": "k42"}) == {
        "memory_key": "k42",
        audit_label.FIELD: [{**LABEL, "label_set_id": 42}],
    }
    assert _stored(TARGET, {"memory_key": "plain"}) == {"memory_key": "plain"}


async def test_the_versions_a_write_or_delete_leaves_behind_are_noted_for_no_audit_row(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A keyed write or delete tombstones the versions under the other name or hidden from
    its caller unannounced (`tombstone_unannounced`, `_remove_unserved`), so the caller's
    own audit row of the key or address takes none of their labels."""
    from server.knowledge.app import writes
    from server.memory.app import handlers as mem

    async def rewritten(row: Any, **_: Any) -> None:
        audit_label.note(row)

    monkeypatch.setattr(mem, "_write_tombstone_row", rewritten)
    monkeypatch.setattr(mem, "_retire_searched", rewritten)
    monkeypatch.setattr(mem, "_retire_followers", rewritten)
    hidden = SimpleNamespace(**LABELLED, version=1, memory_type="semantic")
    assert await mem.tombstone_unannounced([hidden, hidden], trace="t", op="memory.delete")
    document = SimpleNamespace(**{**LABELLED, "source_uri": "notes/a.md"})

    async def removed(org: str, doc: Any, now: Any) -> None:
        audit_label.note(doc)

    monkeypatch.setattr(writes, "_remove_document", removed)
    await writes._remove_unserved(ORG, document)
    assert bag.row_labels == {}
    assert _stored(TARGET, {"memory_key": "plan"}) == {"memory_key": "plan"}


def test_the_memory_and_document_builders_note_a_labelled_row(
    bag: request_work.RequestWork,
) -> None:
    from server.knowledge.store.documents import build_document_row
    from server.memory.store.rows import MemoryRow, build_memory_version_row

    existing = MemoryRow(
        memory_id=MEMORY_ID,
        org=ORG,
        namespace=SHADOW,
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="plan",
        memory_type="semantic",
        value="v",
        confidence=1,
        version=1,
        pinned=False,
        created_at=datetime(2030, 1, 1, tzinfo=UTC),
        expires_at=None,
        input_namespaces=["r1#0"],
        label_set_id=READ_SET,
        content_sha256="h1",
    )
    build_memory_version_row(existing, version=2)
    assert bag.row_labels == {
        (ORG, TARGET, "plan"): [LABEL],
        (ORG, TARGET, MEMORY_ID): [LABEL],
        (ORG, TARGET, "h1"): [LABEL],
    }
    bag.row_labels.clear()
    doc = build_document_row(
        prior=None,
        org=ORG,
        namespace=SHADOW,
        source_uri="notes/a.md",
        title="t",
        content="text",
        version=1,
        input_namespaces=["r1#0"],
        label_set_id=OTHER_SET,
    )
    document = [{**LABEL, "label_set_id": OTHER_SET}]
    assert bag.row_labels == {
        (ORG, TARGET, "notes/a.md"): document,
        (ORG, TARGET, str(doc["doc_id"])): document,
        (ORG, TARGET, doc["content_sha256"]): document,
    }


async def test_a_served_chunk_read_notes_its_labelled_document(
    bag: request_work.RequestWork, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`served_chunks`, the chunk read `knowledge.synthesize` serves, reads the label
    columns with each chunk and notes them: the call's audit row, which names the source
    URIs it was asked about, carries the document's label."""
    from server.knowledge.app import document_reads, pg_serving
    from server.knowledge.store import chunks as chunks_store

    stored = {
        "org": ORG,
        "namespace": SHADOW,
        "source_uri": "notes/a.md",
        "chunk_idx": 0,
        "content": "text",
        "ingested_at": datetime(2030, 1, 1, tzinfo=UTC),
        "embedding_model": "m",
        "created_at": datetime(2030, 1, 1, tzinfo=UTC),
        "label_set_id": READ_SET,
        "reach_removed": [],
    }

    async def listed(*_: Any, **__: Any) -> list[Any]:
        return [chunks_store._hydrate(stored)]

    async def kept(org: str, rows: list[Any]) -> tuple[list[Any], int]:
        return rows, 0

    monkeypatch.setattr(document_reads.copy_freshness, "hidden", AsyncMock(return_value=False))
    monkeypatch.setattr(chunks_store, "list_for_doc", listed)
    monkeypatch.setattr(pg_serving, "keep_served", kept)
    monkeypatch.setattr(document_reads, "get_embedder", lambda: SimpleNamespace(model_name="m"))
    chunks, _ = await document_reads.served_chunks(ORG, TARGET, "notes/a.md")
    assert [c.source_uri for c in chunks] == ["notes/a.md"]
    asked = {"source_uris": ["notes/a.md"], "task": {"chars": 4}}
    row = audit_row("knowledge.synthesize", ORG, TARGET, "a", asked)
    # A chunk is a dependent row: it carries its document's set and no input namespaces.
    assert json.loads(row["subject"])[audit_label.FIELD] == [{**LABEL, "input_namespaces": []}]


async def test_a_reader_is_served_a_row_whose_every_label_its_scope_admits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One scope per target; a subject with no label is served without one."""
    shadow_row = _subject(k="plan", row_labels=[LABEL])
    removed_row = _subject(k="old", row_labels=[REMOVED])
    both = _subject(k="two", row_labels=[LABEL, REMOVED])
    other_set = _subject(k="x", row_labels=[{**LABEL, "label_set_id": OTHER_SET}])
    plain = _subject(k="plain")
    subjects = [shadow_row, removed_row, both, other_set, plain]
    for scope, served in (
        (READS_SET, [True, True, True, False, True]),
        (NO_SHADOW, [False, True, False, False, True]),
        (HIDES_REMOVAL, [False, False, False, False, True]),
    ):
        asked = _scope(monkeypatch, scope)
        assert await audit_label.served(ORG, subjects) == served, scope
        assert asked == [(ORG, (TARGET,))]
    asked = _scope(monkeypatch, READS_SET)
    assert await audit_label.served(ORG, [plain, plain]) == [True, True]
    assert asked == []


async def test_a_label_that_cannot_be_read_serves_the_row_to_nobody(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scope(monkeypatch, READS_SET)
    unreadable = [
        '{"row_labels": [',  # cut short
        json.dumps(["row_labels"]),  # not an object
        _subject(row_labels="c~derived"),
        _subject(row_labels=[{"label_set_id": READ_SET}]),  # no namespace
        _subject(row_labels=[None]),
    ]
    assert await audit_label.served(ORG, unreadable) == [False] * len(unreadable)
    # A subject that only mentions the word carries no label.
    assert await audit_label.served(ORG, [_subject(note="row_labels")]) == [True]


async def test_a_request_with_no_caller_is_served_no_shadow_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no loader, as with no caller, the scope is the plain filter, which reads no
    shadow."""
    monkeypatch.setattr(label_scope, "_loader", None)
    assert await audit_label.served(ORG, [_subject(row_labels=[LABEL])]) == [False]


async def test_a_scope_that_cannot_be_loaded_fails_the_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unread(org: str, targets: Any) -> LabelScope:
        raise RuntimeError("grants unread")

    monkeypatch.setattr(label_scope, "_loader", unread)
    with pytest.raises(RuntimeError):
        await audit_label.served(ORG, [_subject(row_labels=[LABEL])])


def test_no_reader_is_served_the_labels() -> None:
    """A subject without labels is served byte for byte as stored."""
    stored = '{"z": 1, "a": "row"}'
    assert audit_label.without_labels(stored) is stored
    assert audit_label.without_labels("not json row_labels") == "not json row_labels"
    labelled = _subject(memory_key="plan", row_labels=[LABEL])
    assert json.loads(audit_label.without_labels(labelled)) == {"memory_key": "plan"}
    served = caller_audit_subject("memory.set", labelled, org=ORG)
    assert json.loads(served) == {"memory_key": "plan"} and SHADOW not in served


async def test_the_memory_set_receipt_carries_the_stored_rows_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import set_commit
    from server.observability import audit

    emitted: list[dict[str, Any]] = []

    async def emit(event_type: str, **row: Any) -> str:
        emitted.append(row)
        return ""

    monkeypatch.setattr(set_commit.pg, "enabled", lambda: False)
    monkeypatch.setattr(audit, "emit_strict", emit)
    body = MemorySetInput(org=ORG, namespace=TARGET, agent="a", memory_key="plan", value="v")
    for row, labels in ((LABELLED, [LABEL]), (PLAIN, [])):
        await set_commit._audit_set_receipt(
            body,
            ch=None,
            memory_id="m1",
            content_hash={"content_sha256": "h"},
            source_class="first_party",
            verdict="new",
            actor="sa:x",
            memory_row=row,
        )
        assert emitted[-1]["subject"][audit_label.FIELD] == labels


def _page(*subjects: str) -> list[AuditRow]:
    now = datetime(2030, 1, 1, tzinfo=UTC)
    return [
        AuditRow(
            ts=now,
            event_type="memory.set",
            org=ORG,
            namespace=TARGET,
            actor="a",
            subject=s,
            request_id=f"r{i}",
        )
        for i, s in enumerate(subjects)
    ]


LABELLED_SUBJECT = _subject(memory_key="plan", content_sha256="h", row_labels=[LABEL])
PLAIN_SUBJECT = _subject(memory_key="plain")


async def test_audit_list_serves_only_the_rows_the_scope_admits_without_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.insights.app import audit as handler

    _scope(monkeypatch, NO_SHADOW)
    rows = await handler._caller_rows(ORG, _page(LABELLED_SUBJECT, PLAIN_SUBJECT))
    assert [r.subject for r in rows] == [PLAIN_SUBJECT]
    _scope(monkeypatch, READS_SET)
    rows = await handler._caller_rows(ORG, _page(LABELLED_SUBJECT, PLAIN_SUBJECT))
    assert [json.loads(r.subject) for r in rows] == [
        {"memory_key": "plan", "content_sha256": "h"},
        {"memory_key": "plain"},
    ]


async def test_an_audit_list_page_the_caller_is_served_none_of_still_pages_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cursor follows the rows read, so a page of rows the caller is not served does
    not end the listing before the rows it is."""
    import server.auth.authz as authz
    import server.auth.context as ctx
    from server.auth import sharing
    from server.auth.jwt import AuthInfo
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app import audit as handler
    from server.operations.base import Role

    auth = AuthInfo(
        subject="ops", org=ORG, namespaces=(TARGET,), roles=(Role.VIEWER,), is_service_account=False
    )
    monkeypatch.setattr(ctx, "current_auth", lambda: auth)
    monkeypatch.setattr(ctx, "restricted_namespaces_hidden_from", AsyncMock(return_value=[]))
    monkeypatch.setattr(sharing, "readable", AsyncMock(return_value=[]))
    monkeypatch.setattr(authz, "row_in_scope", AsyncMock(return_value=True))
    monkeypatch.setattr(handler, "gate_row", AsyncMock())
    page = _page(LABELLED_SUBJECT, LABELLED_SUBJECT)
    monkeypatch.setattr(handler.audit_repo, "list_page", AsyncMock(return_value=page))
    _scope(monkeypatch, NO_SHADOW)
    out = await handler.handle_audit_list(AuditListInput(org=ORG, namespace=TARGET, limit=1))
    assert out.rows == [] and out.next_cursor is not None


async def test_the_snapshot_tail_serves_only_the_rows_the_scope_admits_without_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.identity.app.namespace as registry
    import server.identity.app.namespace_snapshot as ns_handlers
    import server.memory.app.namespace_types as types
    from server.identity.api.models import NamespaceSnapshotInput

    now = datetime.now(UTC)

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "loom.audit_log" not in sql:
                return []
            return [
                {"ts": now, "event_type": "memory.set", "actor": "a", "subject_json": s}
                for s in (LABELLED_SUBJECT, PLAIN_SUBJECT)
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
    asked = NamespaceSnapshotInput(org=ORG, namespace=TARGET, include_audit_tail_n=5)
    for scope, tail in (
        (NO_SHADOW, [{"memory_key": "plain"}]),
        (READS_SET, [{"memory_key": "plan", "content_sha256": "h"}, {"memory_key": "plain"}]),
    ):
        _scope(monkeypatch, scope)
        out = await ns_handlers.handle_namespace_snapshot(asked)
        assert [json.loads(a.subject_json) for a in out.audit_tail] == tail


async def test_an_export_serves_and_counts_only_the_audit_rows_the_scope_admits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.erasure.app import handlers

    async def none(*_: Any, **__: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(handlers, "readable_names", none)
    monkeypatch.setattr(handlers, "listed_namespaces", AsyncMock(return_value=frozenset()))
    rows = [
        {"event_type": "memory.set", "namespace": TARGET, "subject": s}
        for s in (LABELLED_SUBJECT, PLAIN_SUBJECT)
    ]
    for scope, served in (
        (NO_SHADOW, [{"memory_key": "plain"}]),
        (READS_SET, [{"memory_key": "plan", "content_sha256": "h"}, {"memory_key": "plain"}]),
    ):
        _scope(monkeypatch, scope)
        _, audit_rows = await handlers._as_the_caller_reads(ORG, [], rows)
        assert [json.loads(str(r["subject"])) for r in audit_rows] == served


def test_a_snapshot_tail_withholds_the_documents_a_write_cited() -> None:
    """The tail leaves the server in a file no per-item check reads: a `knowledge:`
    reference names a document, which may be a mirrored item, in a single write's fields
    and in each entry of a bulk write's. A memory key stays, and a subject that cites no
    document is served byte for byte."""
    cited = {
        "memory_key": "plan",
        "derived_from": ["knowledge:docs/https://docs.example.com/plan", "notes/a"],
        "labels": {"b": {"derived_from": ["knowledge:docs/https://docs.example.com/b"]}},
    }
    subject = json.dumps(cited)
    served = json.loads(caller_audit_subject("memory.set", subject, org=ORG, withhold_items=True))
    assert served["derived_from"] == ["notes/a"]
    assert served["labels"] == {"b": {"derived_from": []}}
    # Only the snapshot's tail withholds them: `audit.list` checks each row it serves.
    assert caller_audit_subject("memory.set", subject, org=ORG) == subject
    plain = '{"memory_key":"plan","derived_from":["notes/a"]}'
    assert audit_label.without_items(plain) == plain
    assert audit_label.without_items('"knowledge:"') == '"knowledge:"'


# --- the read of a per-item decision ------------------------------------------------------

# A collection's mirror, which opens to no token, and the address there of the item a
# per-item decision is read through (`decision_mirror.governing_item`): a tracker issue's
# link, which ends in the words of its title.
COLLECTION, MIRROR = "eng", "acl-0123456789abcdef01234567"
ITEM = "https://tracker.example.com/acme/issue/IT-42/offboard-ada-at-example-com#source-1"
OTHER_ITEM = "chat://acme/random/1700000000.000200#source-1"
DECISION_KEY, DECISION_ID = "decision:plan~0123456789abcdef", "33333333-3333-3333-3333-333333333333"
# The decision's row in the mirror: stored there with no label set and no removal.
MIRROR_ROW = {
    "org": ORG,
    "namespace": MIRROR,
    "memory_id": DECISION_ID,
    "memory_key": DECISION_KEY,
    "label_set_id": 0,
    "reach_removed": [],
}
# The entry the audit row of its read carries.
ITEM_ENTRY = {
    "namespace": f"{COLLECTION}~derived",
    "input_namespaces": [],
    "label_set_id": 0,
    "reach_removed": [],
    "items": [{"mirror": MIRROR, "address_sha256": hashlib.sha256(ITEM.encode()).hexdigest()}],
}


def _read_subject(key: str, memory_id: str, row: Any, *items: str) -> str:
    """A `memory.sensitive_read` subject as stored under the collection: of a per-item
    decision of the mirror read through each of `items`, or of an ordinary row."""
    labels = audit_label.subject_field(row)
    for item in items:
        labels[audit_label.FIELD] += audit_label.per_item_field(row, COLLECTION, MIRROR, item)[
            audit_label.FIELD
        ]
    fields = {"memory_key": key, "memory_id": memory_id, **labels}
    stored = audit_row("memory.sensitive_read", ORG, COLLECTION, "sa:member", fields)
    return str(stored["subject"])


PER_ITEM_READ = _read_subject(DECISION_KEY, DECISION_ID, MIRROR_ROW, ITEM)
TWO_ITEMS_READ = _read_subject(DECISION_KEY, DECISION_ID, MIRROR_ROW, ITEM, OTHER_ITEM)
ORDINARY_READ = _read_subject("plain", MEMORY_ID, PLAIN)
# A collection scope that reads every label set its shadow holds.
READS_EVERY_SET = LabelScope(
    targets=(COLLECTION,), shadows={f"{COLLECTION}~derived": (READ_SET, OTHER_SET)}
)


@pytest.fixture
def audit_read() -> Iterator[request_work.RequestWork]:
    """A request bound as the transport binds `audit.list`, an op with no census class: it
    serves every per-item row the caller's check admits."""
    from server.core import per_item_scope
    from server.core.per_item_scope import RequestFacts

    facts = RequestFacts(op="audit.list", transport="http")
    work = request_work.RequestWork()
    with request_work.bind(work), per_item_scope.bound(per_item_scope.resolve(None, None, facts)):
        yield work


# The mirror's copies, which the read of the copies an entry names finds by their hash.
COPIES = (ITEM, OTHER_ITEM)


def _copies(
    monkeypatch: pytest.MonkeyPatch, copies: Sequence[str] = COPIES, *, fails: bool = False
) -> list[list[Any]]:
    """Install the read of the copies an entry names: those of the mirror's `copies` whose
    address hash a call names, as private work; each call's items."""
    from server.core import diagnostics
    from server.core.label_scope import ItemRef

    calls: list[list[Any]] = []

    async def addresses(org: str, named: Sequence[audit_label.NamedItem]) -> list[ItemRef]:
        assert org == ORG and diagnostics.codes_only()
        calls.append(sorted(named))
        if fails:
            raise RuntimeError("copies unread")
        held = {audit_label.NamedItem(MIRROR, audit_label.address_sha256(c)): c for c in copies}
        return [ItemRef(MIRROR, held[n]) for n in named if n in held]

    monkeypatch.setattr(audit_label, "_item_addresses", addresses)
    return calls


def _lists(
    monkeypatch: pytest.MonkeyPatch, admitted: set[str] | None, *, fails: bool = False
) -> list[tuple[list[Any], bool, bool]]:
    """Install the per-item check: the current list of each item of the mirror in
    `admitted` admits the caller, None for a check that could not verify its answer; each
    call's items, whether it ran bound to check rows alone (marking no mirror read) and as
    private work. The request is its caller's own read under no audience, and the mirror
    holds `COPIES`."""
    from server.core import diagnostics, per_item_scope
    from server.core.label_scope import ItemRef, ItemsChecked

    calls: list[tuple[list[Any], bool, bool]] = []
    _copies(monkeypatch)

    async def check(org: str, items: Any) -> ItemsChecked | None:
        assert org == ORG
        calls.append(
            (sorted(items), per_item_scope.current().checks_rows, diagnostics.codes_only())
        )
        if fails:
            raise RuntimeError("lists unread")
        if admitted is None:
            return None
        return ItemsChecked(frozenset(ItemRef(MIRROR, i) for i in admitted))

    monkeypatch.setattr(label_scope, "_item_check", check)
    monkeypatch.setattr(audit_label, "_copies_check", lambda names: list(names) == [COLLECTION])
    return calls


def _reads_page(*subjects: str) -> list[AuditRow]:
    """`audit.list`'s page of the collection: a member's sensitive reads."""
    return [
        AuditRow(
            ts=datetime(2030, 1, 1, tzinfo=UTC),
            event_type="memory.sensitive_read",
            org=ORG,
            namespace=COLLECTION,
            actor="sa:member",
            subject=s,
            request_id=f"r{i}",
            row_hash=f"{i}" * 64,
        )
        for i, s in enumerate(subjects)
    ]


def test_the_read_of_a_per_item_decision_names_its_item_and_serves_it_to_no_reader() -> None:
    """Fails when the audit row of a per-item decision's read is stored without the entry
    of the item it is read through, or when a reader is served the entry, which names the
    mirror and the item. Fails, too, when the stored row holds the item's address, which
    can end in the words of an upstream title, a person's name or email address among
    them, while the audit trail outlives the item and every erasure: the entry names it by
    the SHA-256 of the address alone. The row of an ordinary read carries none."""
    assert json.loads(PER_ITEM_READ)[audit_label.FIELD] == [ITEM_ENTRY]
    assert "offboard-ada" not in PER_ITEM_READ and "issue/IT-42" not in PER_ITEM_READ
    served = caller_audit_subject("memory.sensitive_read", PER_ITEM_READ, org=ORG)
    assert json.loads(served) == {"memory_key": DECISION_KEY, "memory_id": DECISION_ID}
    assert MIRROR not in served and audit_label.address_sha256(ITEM) not in served
    assert audit_label.FIELD not in ORDINARY_READ
    # The entry rides beside the row's own label.
    field = audit_label.per_item_field(LABELLED, COLLECTION, MIRROR, ITEM)
    assert field == {audit_label.FIELD: [LABEL, ITEM_ENTRY]}


def test_a_build_that_does_not_read_items_serves_a_per_item_read_to_nobody() -> None:
    """Fails when the entry, judged by its label columns alone as a build without the item
    check judges it, is admitted by a scope of the collection that reads every label set
    of its shadow, or by one that leaves nothing of the collection out: during a rolling
    upgrade such a build would serve the row to every viewer."""
    columns = {k: v for k, v in ITEM_ENTRY.items() if k != audit_label.ITEMS}
    for scope in (READS_EVERY_SET, NO_SHADOW, LabelScope(targets=(COLLECTION,))):
        assert not label_scope.admits(columns, scope), scope


async def test_audit_list_names_a_per_item_read_only_to_a_caller_its_items_list_admits(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """Fails when `audit.list` serves a viewer of the collection whom the item's list does
    not admit the audit row of a member's read of a per-item decision, or its key or id. A
    caller the list admits is served it without the entry, under its stored hash, and the
    answer is marked as one that read a mirror; an ordinary `high` read is served to both,
    with no check asked."""
    from server.insights.app import audit as handler

    _scope(monkeypatch, READS_EVERY_SET)
    page = _reads_page(PER_ITEM_READ, ORDINARY_READ)
    calls = _lists(monkeypatch, set())
    rows = await handler._caller_rows(ORG, page)
    assert [r.subject for r in rows] == [ORDINARY_READ]
    assert [r.row_hash for r in rows] == [page[1].row_hash]
    assert DECISION_KEY not in rows[0].model_dump_json()
    assert calls == [([label_scope.ItemRef(MIRROR, ITEM)], True, True)]
    assert not request_work.mirror_marked()
    _lists(monkeypatch, {ITEM})
    rows = await handler._caller_rows(ORG, page)
    assert [json.loads(r.subject) for r in rows] == [
        {"memory_key": DECISION_KEY, "memory_id": DECISION_ID},
        {"memory_key": "plain", "memory_id": MEMORY_ID},
    ]
    assert [r.row_hash for r in rows] == [p.row_hash for p in page]
    assert [r.actor for r in rows] == ["sa:member", "sa:member"]
    assert request_work.mirror_marked()
    calls = _lists(monkeypatch, set())
    ordinary = await handler._caller_rows(ORG, _reads_page(ORDINARY_READ))
    assert [r.subject for r in ordinary] == [ORDINARY_READ]
    assert calls == []


async def test_a_per_item_read_is_served_only_where_every_item_it_names_is_admitted(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """One check for every item of the page, each once, whatever the label scope reads; a
    row whose own label the scope refuses stays refused."""
    asked = _scope(monkeypatch, NO_SHADOW)
    calls = _lists(monkeypatch, {ITEM})
    labelled = _subject(
        memory_key=DECISION_KEY,
        row_labels=[LABEL, audit_label.item_entry(COLLECTION, MIRROR, ITEM)],
    )
    subjects = [PER_ITEM_READ, TWO_ITEMS_READ, PER_ITEM_READ, ORDINARY_READ, labelled]
    assert await audit_label.served(ORG, subjects) == [True, False, True, True, False]
    both = sorted([label_scope.ItemRef(MIRROR, ITEM), label_scope.ItemRef(MIRROR, OTHER_ITEM)])
    assert calls == [(both, True, True)]
    # The item entries load no label scope; the row's own label loads its target's.
    assert asked == [(ORG, (TARGET,))]


@pytest.mark.parametrize(
    "check",
    [
        "unverified",
        "fails",
        "none_installed",
        "no_copies_check",
        "no_copies_read",
        "copies_read_fails",
        "no_copy",
    ],
)
async def test_a_per_item_read_whose_item_cannot_be_checked_is_served_to_nobody(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork, check: str
) -> None:
    """Fails when a check that could not verify its answer, one that fails, no item check
    at all, no check of whether the request reads per-item decisions, no read of the copies
    an entry names by hash, one that fails, or a mirror that holds no copy of that hash (a
    purged item) serves the audit row of a per-item read, or fails the page's ordinary
    rows. An item no copy is found for asks no check."""
    _scope(monkeypatch, READS_EVERY_SET)
    unverified = check in ("unverified", "fails", "none_installed")
    calls = _lists(monkeypatch, None if unverified else {ITEM}, fails=check == "fails")
    if check == "none_installed":
        monkeypatch.setattr(label_scope, "_item_check", None)
    if check == "no_copies_check":
        monkeypatch.setattr(audit_label, "_copies_check", None)
    if check == "no_copies_read":
        monkeypatch.setattr(audit_label, "_item_addresses", None)
    if check == "copies_read_fails":
        _copies(monkeypatch, fails=True)
    if check == "no_copy":
        _copies(monkeypatch, (OTHER_ITEM,))
    assert await audit_label.served(ORG, [PER_ITEM_READ, ORDINARY_READ]) == [False, True]
    assert not request_work.mirror_marked()
    if check in ("copies_read_fails", "no_copy"):
        assert calls == []


async def test_a_per_item_read_is_served_only_to_a_request_that_serves_per_item_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request whose scope serves no per-item row of other writers (a
    snapshot's default, `include_per_item: false` or `"own"`), or one with no request bag,
    whose answer cannot be marked, is served the audit row of a per-item read; the first
    asks no check."""
    from server.core import per_item_scope
    from server.core.per_item_scope import CensusClass, RequestFacts

    _scope(monkeypatch, READS_EVERY_SET)
    calls = _lists(monkeypatch, {ITEM})
    facts = RequestFacts(op="namespace.snapshot", transport="http")
    for sent in (None, False, "own"):
        scope = per_item_scope.resolve(CensusClass.BULK, sent, facts)
        with request_work.bind(request_work.RequestWork()), per_item_scope.bound(scope):
            assert await audit_label.served(ORG, [PER_ITEM_READ]) == [False], sent
    assert calls == []
    every = per_item_scope.resolve(None, None, RequestFacts(op="audit.list", transport="http"))
    with per_item_scope.bound(every):
        assert await audit_label.served(ORG, [PER_ITEM_READ]) == [False]
    assert len(calls) == 1


async def test_a_bots_read_under_a_group_audience_is_served_no_per_item_read(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """A bot's read under a group audience reads no per-item decision
    (`source_access.serves_copies`), though the item check admits it when every person
    its bindings name is on the item's list. Fails when such a read is served the audit
    row of a per-item decision's read, or asks the check, or when the bot's own read under
    no audience is not served it."""
    from server.auth import reach
    from server.auth.reach import Audience, Reach
    from server.knowledge.app import source_access
    from server.settings import settings
    from tests.unit.principals import acting_as, principal

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)
    _scope(monkeypatch, READS_EVERY_SET)
    calls = _lists(monkeypatch, {ITEM})
    monkeypatch.setattr(audit_label, "_copies_check", source_access.serves_copies)
    group = Reach(org=ORG, bot="desk-bot", audience=Audience("group", name="eng", sent="group:eng"))
    bot = principal("viewer", org=ORG, namespaces=(COLLECTION,), subject="sa:desk-bot")
    with acting_as(bot):
        with reach.bound(group, metered=False):
            assert await audit_label.served(ORG, [PER_ITEM_READ, ORDINARY_READ]) == [False, True]
        assert calls == []
        assert await audit_label.served(ORG, [PER_ITEM_READ, ORDINARY_READ]) == [True, True]
    assert len(calls) == 1


async def test_an_unreadable_item_entry_serves_the_row_to_nobody(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    _scope(monkeypatch, READS_EVERY_SET)
    _lists(monkeypatch, {ITEM})
    entry = {k: v for k, v in ITEM_ENTRY.items() if k != audit_label.ITEMS}
    digest = audit_label.address_sha256(ITEM)
    unreadable = [
        {**entry, "items": "acl-0123"},
        {**entry, "items": []},
        {**entry, "items": [{"mirror": MIRROR}]},
        {**entry, "items": [{"mirror": "", "address_sha256": digest}]},
        {**entry, "items": [{"mirror": MIRROR, "address_sha256": digest.upper()}]},
        {**entry, "items": [{"mirror": MIRROR, "address_sha256": digest[:63]}]},
        # The address itself, which no entry is written with, names no item.
        {**entry, "items": [{"mirror": MIRROR, "source_uri": ITEM}]},
        {**entry, "items": [[MIRROR, digest]]},
    ]
    subjects = [_subject(memory_key=DECISION_KEY, row_labels=[e]) for e in unreadable]
    assert await audit_label.served(ORG, subjects) == [False] * len(subjects)


async def test_an_export_names_a_per_item_read_only_as_audit_list_does(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """`erasure.export`'s audit section reads through the same check, and serves no
    entry."""
    from server.erasure.app import handlers

    monkeypatch.setattr(handlers, "readable_names", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(handlers, "listed_namespaces", AsyncMock(return_value=frozenset()))
    _scope(monkeypatch, READS_EVERY_SET)
    rows: list[dict[str, object]] = [
        {"event_type": "memory.sensitive_read", "namespace": COLLECTION, "subject": s}
        for s in (PER_ITEM_READ, ORDINARY_READ)
    ]
    ordinary = {"memory_key": "plain", "memory_id": MEMORY_ID}
    decision = {"memory_key": DECISION_KEY, "memory_id": DECISION_ID}
    for admitted, served in ((set(), [ordinary]), ({ITEM}, [decision, ordinary])):
        _lists(monkeypatch, admitted)
        _, audit_rows = await handlers._as_the_caller_reads(ORG, [], rows)
        assert [json.loads(str(r["subject"])) for r in audit_rows] == served


def test_wire_installs_what_a_per_item_read_is_checked_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the composition root leaves out the check of whether a request reads
    per-item decisions, the item check or the read of the copies an entry names by hash:
    with any of them missing, every per-item read's audit row is served to nobody, its
    reader included."""
    from server import wiring
    from server.core import pg
    from server.knowledge.app import item_check, source_access

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(audit_label, "_copies_check", None)
    monkeypatch.setattr(audit_label, "_item_addresses", None)
    monkeypatch.setattr(label_scope, "_item_check", None)
    wiring.wire()
    assert audit_label._copies_check is source_access.serves_copies
    assert audit_label._item_addresses is item_check.addresses
    assert label_scope.item_check() is item_check.check


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_hash_an_entry_names_finds_its_copy_in_the_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hash `item_entry` stores is the one ClickHouse computes over a copy's address,
    for an address beyond ASCII too. Fails when the read of the copies an entry names
    finds none of a copy the entry was written for, finds a copy of another mirror whose
    hash it names under its own, or answers a copy twice for its two versions."""
    from server.core.label_scope import ItemRef
    from server.knowledge.app import item_check
    from server.knowledge.store import source_access as store

    other_mirror = "acl-fedcba9876543210fedcba98"
    accented = "https://tracker.example.com/acme/issue/IT-7/réunion#source-1"

    def doc(namespace: str, uri: str, version: int = 1) -> str:
        return (
            "INSERT INTO loom.documents (org, namespace, source_uri, content, version) "
            f"VALUES ('{ORG}', '{namespace}', '{uri}', 'text', {version})"
        )

    local = LocalCH(
        ddl("documents"),
        doc(MIRROR, ITEM),
        doc(MIRROR, ITEM, 2),
        doc(MIRROR, accented),
        doc(other_mirror, OTHER_ITEM),
    )
    monkeypatch.setattr(store, "_default_client", lambda: local)
    named = [
        audit_label.NamedItem(MIRROR, entry["address_sha256"])
        for uri in (ITEM, accented, OTHER_ITEM, "chat://acme/gone#source-1")
        for entry in audit_label.item_entry(COLLECTION, MIRROR, uri)[audit_label.ITEMS]
    ]
    found = await item_check.addresses(ORG, named)
    assert sorted(found) == [ItemRef(MIRROR, ITEM), ItemRef(MIRROR, accented)]
    assert await item_check.addresses(ORG, []) == []
