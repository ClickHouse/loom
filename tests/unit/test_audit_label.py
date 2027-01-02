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
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import audit_label, diagnostics, label_scope, request_work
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
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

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


def test_a_subject_given_the_label_of_a_row_it_names_keeps_the_noted_labels_too(
    bag: request_work.RequestWork,
) -> None:
    """Fails when a subject given the label of a row no note reaches (a decision beside
    its document's address hash) drops the labels the request noted of the rows it names
    by a value, holds an entry twice, or, given no label, sets the field, which would keep
    the noted labels off it."""
    audit_label.note(LABELLED)
    subject = {"memory_key": "plan", "address_sha256": "ab" * 32}
    given = audit_label.with_labels(ORG, TARGET, subject, [REMOVED, None, REMOVED])
    assert given == {**subject, audit_label.FIELD: [REMOVED, LABEL]}
    assert audit_label.stored_subject(ORG, TARGET, given) == given
    plain = audit_label.with_labels(ORG, TARGET, subject, [audit_label.label_of(PLAIN)])
    assert plain == subject
    assert audit_label.stored_subject(ORG, TARGET, plain) == {**subject, audit_label.FIELD: [LABEL]}
    unread = audit_label.unread_entry(TARGET)
    assert audit_label.with_labels(ORG, TARGET, {"k": "x"}, [unread]) == {
        "k": "x",
        audit_label.FIELD: [unread],
    }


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

    async def removed(org: str, doc: Any, now: Any, **_: Any) -> None:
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
    from server.knowledge.app import document_reads, pg_serving, source_claims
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
    # The labelled document is the one served at the address.
    served = AsyncMock(return_value=SimpleNamespace(namespace=SHADOW))
    monkeypatch.setattr(source_claims, "served_document", served)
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


@needs_clickhouse
async def test_a_count_judges_each_audit_row_as_its_readers_serve_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A statement that counts audit rows reads each row's labels with `LABELS_SQL`, and
    `served_labels` judges them. Fails when a count would count a row `served` does not
    serve the reader, or leave out one it does, for any stored subject without an item
    entry: one with no label, one that only mentions the word, labelled ones, ones whose
    labels cannot be read, and the rows of reviews: of a per-item decision that carry no
    item entry, which no reader is served, and of any other decision."""
    subjects = [
        _subject(k="plain"),
        _subject(note="row_labels"),
        _review_subject("participant"),
        _review_subject(""),
        _subject(note="review_rule"),
        _subject(review_rule="writer", row_labels=[LABEL]),
        _subject(review_rule="", k="plain"),
        _subject(k="plan", row_labels=[LABEL]),
        _subject(k="old", row_labels=[REMOVED]),
        _subject(k="two", row_labels=[LABEL, REMOVED]),
        _subject(k="x", row_labels=[{**LABEL, "label_set_id": OTHER_SET}]),
        _subject(k="none", row_labels=[]),
        '{"row_labels": [',
        json.dumps(["row_labels"]),
        _subject(row_labels="c~derived"),
        _subject(row_labels=[{"label_set_id": READ_SET}]),
        _subject(row_labels=[None]),
    ]
    ch = LocalCH(
        ddl("audit_log"),
        *(
            "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id)"
            f" VALUES ('memory.set', '{ORG}', '{TARGET}', 'a', '{subject}', 'r')"
            for subject in subjects
        ),
    )
    rows = await ch.query_all(
        f"SELECT subject, {audit_label.LABELS_SQL} AS labels FROM loom.audit_log"
    )
    assert sorted(r["subject"] for r in rows) == sorted(subjects)
    for scope in (READS_SET, NO_SHADOW, HIDES_REMOVAL):
        _scope(monkeypatch, scope)
        shown = await audit_label.served_labels(ORG, [r["labels"] for r in rows])
        served = await audit_label.served(ORG, [r["subject"] for r in rows])
        assert [r["labels"] in shown for r in rows] == served, scope


async def test_a_count_judges_each_label_once_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a label is judged once a row, when rows with no label load a scope, or
    when the judging is public work, which would add the reads of the label scope to the
    answer's `Server-Timing` only when the count met a labelled row."""
    private: list[bool] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        private.append(diagnostics.codes_only())
        return NO_SHADOW

    monkeypatch.setattr(label_scope, "_loader", load)
    assert await audit_label.served_labels(ORG, ["", ""]) == {""}
    assert private == []
    label, removed = json.dumps([LABEL]), json.dumps([REMOVED])
    shown = await audit_label.served_labels(ORG, ["", label, removed, label, "null", '"c"'])
    assert shown == {"", removed}
    assert private == [True]


@needs_clickhouse
async def test_a_count_leaves_out_a_row_with_an_item_entry_though_its_reader_is_served_it(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """`served` judges an item entry by the decision the row's own key names, which the
    label `LABELS_SQL` reads does not carry, so a count leaves out the read of a per-item
    decision even for a reader `served` admits to it. Fails when `served_labels` counts
    the label of such a row: it would judge the entry with no decision behind it. Judging
    a label of an item entry alone loads no label scope."""
    asked = _scope(monkeypatch, NO_SHADOW)
    _decisions(monkeypatch, {DECISION_KEY: ITEM})
    assert json.loads(PER_ITEM_READ)["memory_key"] == DECISION_KEY
    ch = LocalCH(
        ddl("audit_log"),
        "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id)"
        f" VALUES ('memory.sensitive_read', '{ORG}', '{COLLECTION}', 'a', '{PER_ITEM_READ}', 'r')",
    )
    rows = await ch.query_all(
        f"SELECT subject, {audit_label.LABELS_SQL} AS labels FROM loom.audit_log"
    )
    assert [r["subject"] for r in rows] == [PER_ITEM_READ]
    assert json.loads(rows[0]["labels"]) == [_entry(ITEM)]
    assert await audit_label.served(ORG, [PER_ITEM_READ]) == [True]
    assert await audit_label.served_labels(ORG, [rows[0]["labels"]]) == {""}
    assert asked == []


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
        _, audit_rows = await handlers._as_answered(
            ORG, [], await handlers._label_served(ORG, rows)
        )
        assert [json.loads(str(r["subject"])) for r in audit_rows] == served


def test_a_snapshot_tail_withholds_the_documents_a_write_cited() -> None:
    """The tail leaves the server in a file no per-item check reads: a `knowledge:`
    reference names a document, which may be a mirrored item, in a single write's fields
    and in each entry of a bulk write's. A row is stored without them, but a row an earlier
    build wrote still holds them. A memory key stays, and a subject that cites no document
    is served byte for byte."""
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


# A per-item item's address in a collection's mirror, which a write cites by the namespace
# it read it under: a tracker issue's link, which ends in the words of its title.
CITED_ITEM = "https://tracker.example.com/acme/issue/IT-42/offboard-ada-at-example-com#source-1"


def test_a_per_item_writes_audit_row_stores_no_document_it_cited() -> None:
    """Fails when the audit row of a stored write whose label carries per-item items keeps
    a `knowledge:` reference its write sent, in a single write's fields or in an entry of a
    bulk write's: a reference names a document by its address, which can be a per-item
    item's and end in an upstream title's words, while `loom.audit_log` outlives the item
    and every erasure. A memory key it cites stays. Fails too when a write whose label
    carries no item loses a reference: the cited items of `governance.labelled_list` are
    read from the row (`declassify.cited`). The snapshot's tail serves no document
    reference of either."""
    from server.memory.app import labels
    from server.memory.domain.labels import LabelSet

    refs = (f"knowledge:eng/{CITED_ITEM}", "memory:eng/notes/a")
    plain = LabelSet((), (), "person", "agent", derived_from=refs)
    drawn = replace(plain, items=(label_scope.ItemRef(MIRROR, CITED_ITEM),), item_set_id=7)
    single = {"memory_key": "plan", **labels.audit_fields(drawn)}
    stored = audit_row("memory.set", ORG, TARGET, "sa:writer", single)["subject"]
    assert json.loads(stored)["derived_from"] == ["memory:eng/notes/a"]
    assert "knowledge:" not in stored and "offboard-ada" not in stored
    bulk = {"count": 2, **labels.bulk_audit_fields([("a", drawn), ("b", plain)])}
    stored_bulk = audit_row("memory.bulk_set", ORG, TARGET, "sa:writer", bulk)["subject"]
    assert {k: e["derived_from"] for k, e in json.loads(stored_bulk)["labels"].items()} == {
        "a": ["memory:eng/notes/a"],
        "b": list(refs),
    }
    kept = {"memory_key": "plan", **labels.audit_fields(plain)}
    stored_kept = audit_row("memory.set", ORG, TARGET, "sa:writer", kept)["subject"]
    assert stored_kept == json.dumps(kept, sort_keys=True)
    assert json.loads(stored_kept)["derived_from"] == list(refs)
    for subject in (stored_kept, stored_bulk):
        served = audit_label.without_items(subject)
        assert "knowledge:" not in served and "offboard-ada" not in served


@pytest.mark.parametrize(
    ("op", "fields"),
    [
        (
            "decision.record",
            {"category": "access", "scenario": "s", "reasoning": "r", "outcome": "o"},
        ),
        ("memory.move", {"from_key": "plan", "to_key": "plan-b"}),
    ],
)
def test_an_ops_audit_row_stores_no_document_its_input_cites(
    op: str, fields: dict[str, str]
) -> None:
    """Fails when the audit row the transport writes for an op that declares no
    `audit_subject` keeps a `source_resource_id` citing a document: the input subject keeps
    an `_id` field as sent (`audit.input_subject`), and a citation names a document by its
    address, which can be a per-item item's as a reader of its collection is served it and
    end in an upstream title's words. Another resource id stays, and the snapshot's tail
    serves a stored citation as the row would now store it."""
    from server.observability import audit
    from server.operations.registry import OPERATIONS_BY_NAME

    spec = OPERATIONS_BY_NAME[op]
    assert spec.audit and spec.audit_subject is None
    common = {"org": ORG, "namespace": TARGET, "agent": "bot", **fields}
    cited = spec.input_model(**common, source_resource_id=f"knowledge:eng/{CITED_ITEM}")
    subject = audit.op_subject(spec, cited, None)
    assert subject["source_resource_id"] == f"knowledge:eng/{CITED_ITEM}"
    stored = audit_row(op, ORG, TARGET, "sa:writer", subject)["subject"]
    assert "source_resource_id" not in json.loads(stored) and "offboard-ada" not in stored
    assert audit_label.without_items(json.dumps(subject, sort_keys=True)) == stored
    other = audit.op_subject(spec, spec.input_model(**common, source_resource_id="ticket-9"), None)
    kept = json.loads(audit_row(op, ORG, TARGET, "sa:writer", other)["subject"])
    assert kept["source_resource_id"] == "ticket-9"


# --- the read of a per-item decision ------------------------------------------------------

# A collection's mirror, which opens to no token, and the address there of the item a
# per-item decision is read through (`decision_mirror.governing_item`): a tracker issue's
# link, which ends in the words of its title.
COLLECTION, MIRROR = "eng", "acl-0123456789abcdef01234567"
ITEM = CITED_ITEM
OTHER_ITEM = "chat://acme/random/1700000000.000200#source-1"
DECISION_KEY, DECISION_ID = "decision:plan~0123456789abcdef", "33333333-3333-3333-3333-333333333333"
OTHER_KEY, OTHER_ID = "decision:ship~0123456789abcdef", "44444444-4444-4444-4444-444444444444"
# The decision's row in the mirror: stored there with no label set and no removal.
MIRROR_ROW = {
    "org": ORG,
    "namespace": MIRROR,
    "memory_id": DECISION_ID,
    "memory_key": DECISION_KEY,
    "label_set_id": 0,
    "reach_removed": [],
}


def _hmac(item: str) -> str:
    """The keyed hash an entry names `item` of the mirror by (`decision_mirror.item_hmac`)."""
    from server.memory.app import decision_mirror

    return decision_mirror.item_hmac(MIRROR, item)


def _entry(item: str) -> dict[str, Any]:
    """The entry the audit row of a read through `item` carries."""
    return {
        "namespace": f"{COLLECTION}~derived",
        "input_namespaces": [],
        "label_set_id": 0,
        "reach_removed": [],
        "items": [{"mirror": MIRROR, "address_hmac": _hmac(item)}],
    }


def _read_subject(key: str, memory_id: str, row: Any, *items: str) -> str:
    """A `memory.sensitive_read` subject as stored under the collection: of a per-item
    decision of the mirror read through each of `items`, or of an ordinary row."""
    labels = audit_label.subject_field(row)
    for item in items:
        labels[audit_label.FIELD] += audit_label.per_item_field(
            row, COLLECTION, MIRROR, _hmac(item)
        )[audit_label.FIELD]
    fields = {"memory_key": key, "memory_id": memory_id, **labels}
    stored = audit_row("memory.sensitive_read", ORG, COLLECTION, "sa:member", fields)
    return str(stored["subject"])


PER_ITEM_READ = _read_subject(DECISION_KEY, DECISION_ID, MIRROR_ROW, ITEM)
TWO_ITEMS_READ = _read_subject(DECISION_KEY, DECISION_ID, MIRROR_ROW, ITEM, OTHER_ITEM)
OTHER_READ = _read_subject(OTHER_KEY, OTHER_ID, {**MIRROR_ROW, "memory_key": OTHER_KEY}, OTHER_ITEM)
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


def _decisions(
    monkeypatch: pytest.MonkeyPatch, governs: dict[str, str], *, fails: bool = False
) -> list[tuple[str, str, list[str], bool, bool]]:
    """Install the decisions' own check: the caller is admitted to the per-item decision at
    each key of `governs`, which governs from the item there, and to none other; each
    call's collection, mirror and keys, whether it ran bound to check rows alone and as
    private work. As the decision's check does, a call that admits a decision marks the
    request as one that read a mirror, and admits none outside a request, where no answer
    can be marked. The request is its caller's own read under no audience."""
    from server.core import diagnostics, per_item_scope

    calls: list[tuple[str, str, list[str], bool, bool]] = []

    async def decisions(org: str, collection: str, mirror: str, keys: Any) -> dict[str, str]:
        assert org == ORG
        calls.append(
            (
                collection,
                mirror,
                list(keys),
                per_item_scope.current().checks_rows,
                diagnostics.codes_only(),
            )
        )
        if fails:
            raise RuntimeError("records unread")
        found = {k: _hmac(governs[k]) for k in keys if k in governs}
        return found if found and request_work.mark_mirrored() else {}

    monkeypatch.setattr(audit_label, "_decision_items", decisions)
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
    them, while the audit trail outlives the item and every erasure. The row of an
    ordinary read carries none."""
    assert json.loads(PER_ITEM_READ)[audit_label.FIELD] == [_entry(ITEM)]
    assert "offboard-ada" not in PER_ITEM_READ and "issue/IT-42" not in PER_ITEM_READ
    served = caller_audit_subject("memory.sensitive_read", PER_ITEM_READ, org=ORG)
    assert json.loads(served) == {"memory_key": DECISION_KEY, "memory_id": DECISION_ID}
    assert MIRROR not in served and _hmac(ITEM) not in served
    assert audit_label.FIELD not in ORDINARY_READ
    # The entry rides beside the row's own label.
    field = audit_label.per_item_field(LABELLED, COLLECTION, MIRROR, _hmac(ITEM))
    assert field == {audit_label.FIELD: [LABEL, _entry(ITEM)]}
    assert audit_label.per_item_field(LABELLED, COLLECTION, MIRROR, "") == {
        audit_label.FIELD: [LABEL]
    }


def test_the_item_entry_names_the_item_by_a_keyed_hash_of_its_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the entry names the item by its address or by a hash anyone can compute
    from a guessed address (a bare SHA-256): it is the HMAC-SHA-256 of the compact JSON
    `[mirror, address]` under a key derived from the root secret and the label
    `per-item-read-audit`, so one address gives another value in another mirror and under
    another root secret. The value binds no org, so an absorb under another org name keeps
    the row's item."""
    import hashlib
    import hmac

    from server.memory.app import decision_mirror
    from server.settings import settings

    def expected(secret: str, mirror: str) -> str:
        key = hmac.new(secret.encode(), b"per-item-read-audit", hashlib.sha256).digest()
        value = json.dumps([mirror, ITEM], separators=(",", ":"), ensure_ascii=False)
        return hmac.new(key, value.encode(), hashlib.sha256).hexdigest()

    digest = decision_mirror.item_hmac(MIRROR, ITEM)
    assert digest == expected(settings.jwt_secret, MIRROR)
    assert digest != hashlib.sha256(ITEM.encode()).hexdigest()
    assert decision_mirror.item_hmac("acl-fedcba9876543210fedcba98", ITEM) != digest
    assert decision_mirror.item_hmac(MIRROR, "") == ""
    monkeypatch.setattr(settings, "jwt_secret", "a-rotated-root-secret-of-32-characters")
    assert decision_mirror.item_hmac(MIRROR, ITEM) != digest


def test_a_build_that_does_not_read_items_serves_a_per_item_read_to_nobody() -> None:
    """Fails when the entry, judged by its label columns alone as a build without the item
    check judges it, is admitted by a scope of the collection that reads every label set
    of its shadow, or by one that leaves nothing of the collection out: during a rolling
    upgrade such a build would serve the row to every viewer."""
    columns = {k: v for k, v in _entry(ITEM).items() if k != audit_label.ITEMS}
    for scope in (READS_EVERY_SET, NO_SHADOW, LabelScope(targets=(COLLECTION,))):
        assert not label_scope.admits(columns, scope), scope


async def test_audit_list_names_a_per_item_read_only_to_a_caller_the_decision_admits(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """Fails when `audit.list` serves a viewer of the collection whom the decision's own
    check refuses the audit row of a member's read of a per-item decision, or its key or
    id. A caller the check admits to the decision, which still governs from the item the
    row names, is served it without the entry, under its stored hash, and the answer is
    marked as one that read a mirror; an ordinary `high` read is served to both, with no
    check asked."""
    from server.insights.app import audit as handler

    _scope(monkeypatch, READS_EVERY_SET)
    page = _reads_page(PER_ITEM_READ, ORDINARY_READ)
    calls = _decisions(monkeypatch, {})
    rows = await handler._caller_rows(ORG, page)
    assert [r.subject for r in rows] == [ORDINARY_READ]
    assert [r.row_hash for r in rows] == [page[1].row_hash]
    assert DECISION_KEY not in rows[0].model_dump_json()
    assert calls == [(COLLECTION, MIRROR, [DECISION_KEY], True, True)]
    assert not request_work.mirror_marked()
    _decisions(monkeypatch, {DECISION_KEY: ITEM})
    rows = await handler._caller_rows(ORG, page)
    assert [json.loads(r.subject) for r in rows] == [
        {"memory_key": DECISION_KEY, "memory_id": DECISION_ID},
        {"memory_key": "plain", "memory_id": MEMORY_ID},
    ]
    assert [r.row_hash for r in rows] == [p.row_hash for p in page]
    assert [r.actor for r in rows] == ["sa:member", "sa:member"]
    assert request_work.mirror_marked()
    calls = _decisions(monkeypatch, {})
    ordinary = await handler._caller_rows(ORG, _reads_page(ORDINARY_READ))
    assert [r.subject for r in ordinary] == [ORDINARY_READ]
    assert calls == []


def _review_subject(rule: str, *items: str) -> str:
    """The subject of a `decision.review` row filed under the collection, as stored: of a
    per-item decision's review when `rule` names what let the caller review it, with the
    decision's key and the entry of each of `items`, or with neither, as a build that
    wrote no entry stored it; of a review of any other decision when `rule` is ''."""
    fields: dict[str, Any] = {
        "memory_id": DECISION_ID,
        "action": "confirm",
        "via": "decision.review",
        "participant": True,
        "review_id": "r1",
        "changed": True,
    }
    if rule:
        fields["review_rule"] = rule
    if items:
        entries = [audit_label.item_entry(COLLECTION, MIRROR, _hmac(i)) for i in items]
        fields |= {"memory_key": DECISION_KEY, audit_label.FIELD: entries}
    stored = audit_row("decision.review", ORG, COLLECTION, "human:ana@acme.com", fields)
    return str(stored["subject"])


async def test_a_per_item_review_row_that_names_no_item_is_listed_to_no_caller(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """Fails when `audit.list` or `erasure.export` serves the row of a review of a per-item
    decision that names its `review_rule` and no item, as a build that wrote no item entry
    stored it, to any caller on a token: a viewer of the collection the item's list leaves
    out, the participant who reviewed it, or an admin of the collection whose label scope
    reads every set, though the decision's own check admits the last two. Such a row cannot
    be judged against the item's list, so it is served to nobody, as a row whose entry no
    longer admits anyone. A row that carries the entry is served to the callers the check
    admits, and the review row of any other decision, which names no rule, to all three."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.erasure.app import handlers
    from server.insights.app import audit as handler
    from server.operations.base import Role

    monkeypatch.setattr(handlers, "readable_names", AsyncMock(return_value=frozenset()))
    monkeypatch.setattr(handlers, "listed_namespaces", AsyncMock(return_value=frozenset()))
    old, entered, other = (
        _review_subject("participant"),
        _review_subject("participant", ITEM),
        _review_subject(""),
    )
    page = [
        AuditRow(
            ts=datetime(2030, 1, 1, tzinfo=UTC),
            event_type="decision.review",
            org=ORG,
            namespace=COLLECTION,
            actor="human:ana@acme.com",
            subject=s,
            request_id=f"r{i}",
            row_hash=f"{i}" * 64,
        )
        for i, s in enumerate((old, entered, other))
    ]
    exported: list[dict[str, object]] = [
        {
            "event_type": "decision.review",
            "namespace": COLLECTION,
            "subject": s,
            "request_id": r.request_id,
        }
        for s, r in zip((old, entered, other), page, strict=True)
    ]
    callers = (
        ("viewer@acme.com", Role.VIEWER, NO_SHADOW, {}),
        ("ana@acme.com", Role.VIEWER, NO_SHADOW, {DECISION_KEY: ITEM}),
        ("admin@acme.com", Role.ADMIN, READS_EVERY_SET, {DECISION_KEY: ITEM}),
    )
    try:
        for subject, role, scope, governs in callers:
            auth = AuthInfo(
                subject=subject,
                org=ORG,
                namespaces=(COLLECTION,),
                roles=(role,),
                is_service_account=False,
            )
            set_current_auth(auth)
            _scope(monkeypatch, scope)
            _decisions(monkeypatch, governs)
            served = ["r1", "r2"] if governs else ["r2"]  # the entered row, the other
            listed = await handler._caller_rows(ORG, page)
            assert [r.request_id for r in listed] == served, subject
            sent = await handlers._label_served(ORG, exported)
            assert [r["request_id"] for r in sent] == served, subject
    finally:
        set_current_auth(None)


async def test_a_page_marks_a_mirror_read_only_for_the_rows_it_answers(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """A page reads past its own rows (here the row after it), and the item check admits
    a per-item read there too. Fails when the answer is marked as one that read a mirror
    for a row it does not answer, which drops its `Server-Timing` store parts on account
    of a row past the page, or when the page that answers the per-item read is not
    marked."""
    from server.insights.app import audit_pages

    _scope(monkeypatch, READS_EVERY_SET)
    _decisions(monkeypatch, {DECISION_KEY: ITEM})
    # Newest first: the ordinary read (`r1`), then the per-item one (`r0`).
    log = _reads_page(PER_ITEM_READ, ORDINARY_READ)[::-1]

    async def read(*, limit: int, before: Any = None, write: Any = None) -> list[AuditRow]:
        return [
            r
            for r in log
            if (before is None or (r.ts, r.request_id) < before)
            and (write is None or (r.ts, r.request_id) == write)
        ][:limit]

    keep = partial(audit_pages.served, ORG)
    cut = audit_pages.first_writes(1)
    page, after = await audit_pages.filled(ORG, read, keep, cut, None, size=1)
    assert [r.subject for r in page] == [ORDINARY_READ] and after is not None
    assert not request_work.mirror_marked()
    page, after = await audit_pages.filled(ORG, read, keep, cut, after, size=1)
    assert [r.subject for r in page] == [PER_ITEM_READ] and after is None
    assert request_work.mirror_marked()


async def test_a_per_item_read_is_served_only_where_every_item_it_names_is_admitted(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """One check for every decision of the page, each key once, whatever the label scope
    reads; a row that names an item its decision does not govern from is refused, and so
    is a row whose own label the scope refuses."""
    asked = _scope(monkeypatch, NO_SHADOW)
    calls = _decisions(monkeypatch, {DECISION_KEY: ITEM, OTHER_KEY: OTHER_ITEM})
    labelled = _subject(
        memory_key=DECISION_KEY,
        row_labels=[LABEL, audit_label.item_entry(COLLECTION, MIRROR, _hmac(ITEM))],
    )
    subjects = [PER_ITEM_READ, TWO_ITEMS_READ, OTHER_READ, PER_ITEM_READ, ORDINARY_READ, labelled]
    assert await audit_label.served(ORG, subjects) == [True, False, True, True, True, False]
    assert calls == [(COLLECTION, MIRROR, [DECISION_KEY, OTHER_KEY], True, True)]
    # The item entries load no label scope; the row's own label loads its target's.
    assert asked == [(ORG, (TARGET,))]


@pytest.mark.parametrize(
    "check", ["refuses", "fails", "none_installed", "no_copies_check", "another_item"]
)
async def test_a_per_item_read_whose_decision_is_not_served_is_served_to_nobody(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork, check: str
) -> None:
    """Fails when the audit row of a per-item read is served though the decision's own
    check refuses the caller (a purged or moved decision, whose record the mirror no longer
    holds, among them), fails, or is not installed, though no check says whether the
    request reads per-item decisions, or though the decision governs from another item
    than the one the row names now; or when any of them fails the page's ordinary rows. A
    refusal leaves the answer unmarked; a caller the check admits to the decision, which it
    reads, gets the mark."""
    _scope(monkeypatch, READS_EVERY_SET)
    governs = {DECISION_KEY: OTHER_ITEM if check == "another_item" else ITEM}
    _decisions(monkeypatch, {} if check == "refuses" else governs, fails=check == "fails")
    if check == "none_installed":
        monkeypatch.setattr(audit_label, "_decision_items", None)
    if check == "no_copies_check":
        monkeypatch.setattr(audit_label, "_copies_check", None)
    assert await audit_label.served(ORG, [PER_ITEM_READ, ORDINARY_READ]) == [False, True]
    assert request_work.mirror_marked() == (check == "another_item")


async def test_a_per_item_read_is_served_only_to_a_request_that_serves_per_item_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request whose scope serves no per-item row of other writers (a
    snapshot's default, `include_per_item: false` or `"own"`), or one with no request bag,
    whose answer cannot be marked, is served the audit row of a per-item read, or when
    either asks the check."""
    from server.core import per_item_scope
    from server.core.per_item_scope import CensusClass, RequestFacts

    _scope(monkeypatch, READS_EVERY_SET)
    calls = _decisions(monkeypatch, {DECISION_KEY: ITEM})
    facts = RequestFacts(op="namespace.snapshot", transport="http")
    for sent in (None, False, "own"):
        scope = per_item_scope.resolve(CensusClass.BULK, sent, facts)
        with request_work.bind(request_work.RequestWork()), per_item_scope.bound(scope):
            assert await audit_label.served(ORG, [PER_ITEM_READ]) == [False], sent
    assert calls == []
    every = per_item_scope.resolve(None, None, RequestFacts(op="audit.list", transport="http"))
    with per_item_scope.bound(every):
        assert await audit_label.served(ORG, [PER_ITEM_READ]) == [False]
    assert calls == []


async def test_a_bots_read_under_a_group_audience_is_served_no_per_item_read(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """A bot's read under a group audience reads no per-item decision
    (`source_access.serves_copies`). Fails when such a read is served the audit row of a
    per-item decision's read, or asks the check, or when the bot's own read under no
    audience is not served it."""
    from server.auth import reach
    from server.auth.reach import Audience, Reach
    from server.knowledge.app import source_access
    from server.settings import settings
    from tests.unit.principals import acting_as, principal

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _: True)
    _scope(monkeypatch, READS_EVERY_SET)
    calls = _decisions(monkeypatch, {DECISION_KEY: ITEM})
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
    """An entry that names no item, names one by its address (as a previous build writes
    it) or by a hash of another form, or rides a subject that names no decision by its
    key, serves the row to nobody, whatever the check would answer."""
    import hashlib

    _scope(monkeypatch, READS_EVERY_SET)
    _decisions(monkeypatch, {DECISION_KEY: ITEM})
    entry = {k: v for k, v in _entry(ITEM).items() if k != audit_label.ITEMS}
    digest = _hmac(ITEM)
    unreadable = [
        {**entry, "items": "acl-0123"},
        {**entry, "items": []},
        {**entry, "items": [{"mirror": MIRROR}]},
        {**entry, "items": [{"mirror": "", "address_hmac": digest}]},
        {**entry, "items": [{"mirror": MIRROR, "address_hmac": digest.upper()}]},
        {**entry, "items": [{"mirror": MIRROR, "address_hmac": digest[:63]}]},
        # The address itself, which a previous build writes, names no item.
        {**entry, "items": [{"mirror": MIRROR, "source_uri": ITEM}]},
        {
            **entry,
            "items": [
                {"mirror": MIRROR, "address_sha256": hashlib.sha256(ITEM.encode()).hexdigest()}
            ],
        },
        {**entry, "items": [[MIRROR, digest]]},
    ]
    subjects = [_subject(memory_key=DECISION_KEY, row_labels=[e]) for e in unreadable]
    subjects += [
        _subject(memory_id=DECISION_ID, row_labels=[_entry(ITEM)]),
        _subject(memory_key="", row_labels=[_entry(ITEM)]),
        _subject(memory_key=[DECISION_KEY], row_labels=[_entry(ITEM)]),
    ]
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
    for governs, served in (({}, [ordinary]), ({DECISION_KEY: ITEM}, [decision, ordinary])):
        _decisions(monkeypatch, governs)
        _, audit_rows = await handlers._as_answered(
            ORG, [], await handlers._label_served(ORG, rows)
        )
        assert [json.loads(str(r["subject"])) for r in audit_rows] == served


def test_wire_installs_what_a_per_item_read_is_checked_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the composition root leaves out the check of whether a request reads
    per-item decisions or the decisions' own check: with either missing, every per-item
    read's audit row is served to nobody, its reader included."""
    from server import wiring
    from server.core import pg
    from server.knowledge.app import source_access
    from server.memory.app import decision_mirror

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(audit_label, "_copies_check", None)
    monkeypatch.setattr(audit_label, "_decision_items", None)
    wiring.wire()
    assert audit_label._copies_check is source_access.serves_copies
    assert audit_label._decision_items is decision_mirror.admitted_item_hmacs


class _Records:
    """A ClickHouse client that holds the active decision records of the mirror, each key
    governing from an item, and counts the statements that read them."""

    def __init__(self, governs: dict[str, str]) -> None:
        self.governs = governs
        self.asked: list[list[str]] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        assert "loom.memory_records" in sql
        self.asked.append(list(params["keys"]))
        record = {
            "rid": "55555555-5555-5555-5555-555555555555",
            "created_at": datetime(2030, 1, 1),
            "valid_at": datetime(2030, 1, 1),
            "identity_agent": "loom-decisions",
            "user_id": "-",
            "session_id": "-",
            "source_class": "derived",
            "version": 1,
            "proposed": 0,
        }
        return [
            {
                **record,
                "memory_key": k,
                "record_json": json.dumps({"scope": "IT-42", "origin_item": self.governs[k]}),
            }
            for k in params["keys"]
            if k in self.governs
        ]


@pytest.mark.parametrize("visible", [(), (ORDINARY_READ,)])
async def test_a_private_audit_check_leaves_store_diagnostics_alone(
    monkeypatch: pytest.MonkeyPatch,
    audit_read: request_work.RequestWork,
    visible: tuple[str, ...],
) -> None:
    """A refused event cannot change the diagnostics by triggering a private mirror check."""
    from server.insights.app import audit as handler
    from server.memory.app import decision_mirror

    _scope(monkeypatch, READS_EVERY_SET)
    client = _Records({DECISION_KEY: ITEM})
    plan = SimpleNamespace(sources={("s1", MIRROR): COLLECTION}, failed=False, unread=False)
    monkeypatch.setattr(
        decision_mirror.decision_gates, "per_item_ready", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        decision_mirror.mirrors, "single_live_mirror", AsyncMock(return_value=MIRROR)
    )
    monkeypatch.setattr(decision_mirror, "get_client", lambda: client)
    monkeypatch.setattr(decision_mirror, "_plan", AsyncMock(return_value=plan))
    monkeypatch.setattr(decision_mirror, "_open_keys", AsyncMock(return_value=set()))
    monkeypatch.setattr(audit_label, "_decision_items", decision_mirror.admitted_item_hmacs)
    monkeypatch.setattr(audit_label, "_copies_check", lambda names: list(names) == [COLLECTION])
    with request_work.http_owner({}), request_work.bind(audit_read):
        page = await handler._caller_rows(ORG, _reads_page(*visible))
        assert not request_work.store_parts_withheld()
        filtered = await handler._caller_rows(ORG, _reads_page(*visible, PER_ITEM_READ))
        assert [r.subject for r in filtered] == [r.subject for r in page] == list(visible)
        assert client.asked == [[DECISION_KEY]]
        assert not request_work.mirror_marked()
        assert not request_work.store_parts_withheld()


async def test_a_page_reads_the_records_of_its_decisions_in_one_statement(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork
) -> None:
    """Fails when the check of a page's per-item reads reads a decision's record once per
    row rather than once for every key of the page, or serves a row whose decision the
    mirror no longer holds (purged, or moved out of it), whose decision governs from
    another item now, or whose item's list refuses the caller. A served row marks the
    answer as one that read a mirror, as the decision's read does."""
    from server.memory.app import decision_mirror

    gone_key, refused_key = "decision:gone~0123456789abcdef", "decision:held~0123456789abcdef"
    client = _Records({DECISION_KEY: ITEM, OTHER_KEY: ITEM, refused_key: OTHER_ITEM})
    admitted_items: list[set[str]] = []

    async def plan(org: str, collection: str, *, counting: bool) -> object:
        assert (collection, counting) == (COLLECTION, False)
        return SimpleNamespace(sources={("s1", MIRROR): COLLECTION}, failed=False, unread=False)

    async def open_keys(plan: object, collection: str, mirror: str, items: Any) -> set[str]:
        admitted_items.append(set(items.values()))
        return {key for key, item in items.items() if item == ITEM}

    async def item_mirror(org: str, collection: str) -> str:
        assert collection == COLLECTION
        return MIRROR

    monkeypatch.setattr(decision_mirror, "get_client", lambda: client)
    monkeypatch.setattr(decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(decision_mirror, "_plan", plan)
    monkeypatch.setattr(decision_mirror, "_open_keys", open_keys)
    monkeypatch.setattr(audit_label, "_decision_items", decision_mirror.admitted_item_hmacs)
    monkeypatch.setattr(audit_label, "_copies_check", lambda names: list(names) == [COLLECTION])
    _scope(monkeypatch, READS_EVERY_SET)
    row = {**MIRROR_ROW, "memory_key": gone_key}
    subjects = [
        PER_ITEM_READ,
        # read through OTHER_ITEM, but the decision governs from ITEM now
        OTHER_READ,
        _read_subject(gone_key, OTHER_ID, row, ITEM),
        _read_subject(refused_key, OTHER_ID, {**row, "memory_key": refused_key}, OTHER_ITEM),
        ORDINARY_READ,
    ]
    # Inside a content read, as `audit.list`, `erasure.export` and `memory.lineage` run.
    with request_work.collect_served() as served:
        assert await audit_label.served(ORG, subjects) == [True, False, False, False, True]
    assert client.asked == [sorted([DECISION_KEY, OTHER_KEY, gone_key, refused_key])]
    assert admitted_items == [{ITEM, OTHER_ITEM}]
    assert request_work.mirror_marked()
    # The check serves no item, so the run's record takes none from it.
    assert served.items == set()


@pytest.mark.parametrize("live", ["", "acl-fedcba9876543210fedcba98"])
async def test_a_per_item_read_whose_mirror_the_collection_no_longer_reads_is_served_to_nobody(
    monkeypatch: pytest.MonkeyPatch, audit_read: request_work.RequestWork, live: str
) -> None:
    """Fails when the audit row of a per-item read is served though a read of the
    collection no longer folds in the mirror the row names (`decision_mirror.item_mirror`
    answers no live mirror, before every server reads per-item decisions or with several,
    or another one), so the decision itself answers as missing, even with its record in
    the mirror and its item's list admitting the caller; such a check reads no record."""
    from server.memory.app import decision_mirror

    client = _Records({DECISION_KEY: ITEM})

    async def item_mirror(org: str, collection: str) -> str:
        return live

    async def plan(org: str, collection: str, *, counting: bool) -> object:
        return SimpleNamespace(sources={("s1", MIRROR): COLLECTION}, failed=False, unread=False)

    async def open_keys(plan: object, collection: str, mirror: str, items: Any) -> set[str]:
        return set(items)

    monkeypatch.setattr(decision_mirror, "get_client", lambda: client)
    monkeypatch.setattr(decision_mirror, "item_mirror", item_mirror)
    monkeypatch.setattr(decision_mirror, "_plan", plan)
    monkeypatch.setattr(decision_mirror, "_open_keys", open_keys)
    monkeypatch.setattr(audit_label, "_decision_items", decision_mirror.admitted_item_hmacs)
    monkeypatch.setattr(audit_label, "_copies_check", lambda names: list(names) == [COLLECTION])
    _scope(monkeypatch, READS_EVERY_SET)
    assert await audit_label.served(ORG, [PER_ITEM_READ, ORDINARY_READ]) == [False, True]
    assert client.asked == []
    assert not request_work.mirror_marked()
