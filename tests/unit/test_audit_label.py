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

import json
import uuid
from collections.abc import Iterator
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


async def test_an_audit_list_page_reads_past_the_rows_the_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page reads on past the rows the caller is not served until it holds its rows or
    the rows end, so a run of them answers no page and no cursor of its own."""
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
    # Newest first: the request ids sort as the rows' order.
    stored = _page(LABELLED_SUBJECT, PLAIN_SUBJECT, LABELLED_SUBJECT, LABELLED_SUBJECT)[::-1]

    async def list_page(org: str, *, limit: int, before: Any = None, **_: Any) -> list[AuditRow]:
        rows = [r for r in stored if before is None or (r.ts, r.request_id) < before]
        return rows[:limit]

    monkeypatch.setattr(handler.audit_repo, "list_page", list_page)
    _scope(monkeypatch, NO_SHADOW)
    out = await handler.handle_audit_list(AuditListInput(org=ORG, namespace=TARGET, limit=1))
    assert [r.request_id for r in out.rows] == ["r1"] and out.next_cursor is None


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
                {
                    "ts": now,
                    "event_type": "memory.set",
                    "org": ORG,
                    "namespace": TARGET,
                    "actor": "a",
                    "subject": s,
                    "request_id": f"r{n}",
                }
                for n, s in enumerate((LABELLED_SUBJECT, PLAIN_SUBJECT))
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
