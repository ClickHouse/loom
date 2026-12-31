# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""knowledge.upsert and knowledge.delete, the working-memory writes and memory.record.write
over rows their caller is not served (a document at the address under the other name, a
block's row under the other name, a record of the key under the derived shadow) remove
them on the request and before the answer, as private work (`labels.remove_unserved`), so
the request sends, counts and answers what the same call over none of them does. The
harness is `test_hidden_removals_private`'s: each call runs in an HTTP request whose bag
counts its statements, and each statement the fakes take is noted with whether the request
counted it."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core import label_scope, request_work, rmt_carry
from server.core.logging_config import request_id_var
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.source_claims_fake import claims  # noqa: F401 — the module's source claims
from tests.unit.test_hidden_removals_private import (
    _call,
    _Lines,
    _org_labelled,
    _Running,
    _same_request,
)
from tests.unit.test_label_one_document import world  # noqa: F401 — fixture
from tests.unit.test_record_write_cas import table  # noqa: F401 — fixture
from tests.unit.test_working_memory_pg import store  # noqa: F401 — fixture

# ------------------------------------------------------------------------ knowledge.upsert


async def test_a_write_over_a_hidden_document_under_the_other_name_counts_as_one_over_none(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a published knowledge.upsert stored in the namespace, whose address holds
    a document under the derived shadow that the caller is not served, removes that
    document on the request (the address's claim, the reads of both heads and the
    tombstone counted for it), or leaves it for after the answer, or answers, notes or
    logs otherwise than a write at an address with no such document. The document is
    removed before the answer."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput, KnowledgeUpsertOutput
    from server.knowledge.app import writes
    from server.knowledge.store import documents as documents_repo
    from server.memory.app import labels as write_labels
    from server.memory.domain.labels import LabelSet
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False)
    running = _Running()
    get_one, delete_found = documents_repo.get_one, writes._delete_found

    async def noted_get_one(org: str, namespace: str, uri: str, **kw: Any) -> Any:
        running.note(f"read {namespace}")
        return await get_one(org, namespace, uri, **kw)

    async def noted_delete(input: Any, namespace: str, *a: Any, **kw: Any) -> Any:
        running.note(f"tombstone {namespace}")
        return await delete_found(input, namespace, *a, **kw)

    async def unlabelled(*_a: Any, **_kw: Any) -> LabelSet:
        return LabelSet((), (), "bot", "agent")

    async def revised(org: str, read: LabelSet, *_a: Any, **_kw: Any) -> LabelSet:
        return read

    async def record_write(*_a: Any, **_kw: Any) -> None:
        return None

    async def upsert(body: Any, **_kw: Any) -> KnowledgeUpsertOutput:
        running.note(f"store {body.namespace}")
        world.put(docs._doc(body.namespace, 2))
        return KnowledgeUpsertOutput(
            doc_id="11111111-1111-1111-1111-111111111111",
            chunks_created=1,
            chunks_superseded=0,
            embedding_model="m",
            embedding_dim=4,
            written=True,
            outcome="published",
            revision=2,
        )

    async def audit(**_kw: Any) -> None:
        running.note("audit")

    monkeypatch.setattr(documents_repo, "get_one", noted_get_one)
    monkeypatch.setattr(writes, "_delete_found", noted_delete)
    monkeypatch.setattr(write_labels, "label_for_write", unlabelled)
    monkeypatch.setattr(write_labels, "with_revised_items", revised)
    monkeypatch.setattr(write_labels, "record_write", record_write)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(writes.audit, "emit_unawaited", audit)

    async def write() -> Any:
        out = await writes.handle_knowledge_upsert_op(
            KnowledgeUpsertInput(org=docs.ORG, namespace=docs.NS, source_uri=docs.URI, content="x")
        )
        return out.model_dump()

    _org_labelled(monkeypatch, True)  # the figures are held, in both worlds
    await _call(running, write, caplog)
    hidden_document = docs._doc(docs.SHADOW, 1)
    world.live.clear()
    world.put(hidden_document)
    hidden = await _call(running, write, caplog)
    assert list(world.live) == [docs.NS] and world.acted == [docs.SHADOW]
    world.live.clear()
    none = await _call(running, write, caplog)
    assert hidden.answer == none.answer and hidden.answer["outcome"] == "published"
    _same_request(hidden, none)
    assert hidden.withheld
    assert (f"tombstone {docs.SHADOW}", False) in hidden.sent


# ------------------------------------------------------------------------ knowledge.delete


async def test_a_cut_removal_of_a_hidden_document_beside_a_pending_write_is_logged_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the removal of the document under the other name that a write not yet
    published leaves, and that its caller is served none of, runs as work the request
    counts, or when its cut at the end of the address's claim is logged with the request's
    id: only a call over such a document would log it. The cut is logged for the operator
    from no request."""
    from server.core.pg_lease import PublicationPending
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app import writes
    from tests.unit import test_label_one_document as docs

    reached: list[bool] = []

    async def stuck(org: str, stored_in: str, source_uri: str) -> None:
        reached.append(request_work.current() is None)
        await asyncio.sleep(30)

    monkeypatch.setattr(writes, "_replace_other_name", stuck)
    # The claim ends 0.05 s past its reserve.
    monkeypatch.setattr(
        rmt_carry, "lease_end", lambda: time.monotonic() + writes._CLAIM_RESERVE_S + 0.05
    )
    body = KnowledgeUpsertInput(
        org=docs.ORG, namespace=docs.NS, source_uri=docs.URI, content="new text"
    )
    body._retires_other_name = True
    body._other_name_unserved = True

    async def pending_write() -> None:
        request_id_var.set("req-1")
        with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
            await writes._retire_beside(body, PublicationPending())

    lines = _Lines()
    logging.getLogger().addHandler(lines)
    try:
        await asyncio.create_task(pending_write())
    finally:
        logging.getLogger().removeHandler(lines)
    assert reached == [True]
    assert lines.lines == [
        ("knowledge.upsert: 1 row(s) the request is not served stay: TimeoutError", None)
    ]


@pytest.mark.parametrize("served", [False, True], ids=["hidden alone", "beside a served one"])
async def test_a_document_delete_over_a_hidden_document_counts_as_one_over_none(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, served: bool
) -> None:
    """Fails when knowledge.delete, at an address that holds a document under the derived
    shadow the caller is not served, alone or beside the target's document it is served,
    removes that document as statements the request counts (its reads and its tombstone),
    or leaves it for after the answer, or answers, notes or logs otherwise than the same
    delete at an address with no such document. The document is removed before the
    answer."""
    from server.knowledge.store import documents as documents_repo
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False)
    running = _Running()
    get_one, delete_found = documents_repo.get_one, docs.writes._delete_found

    async def noted_get_one(org: str, namespace: str, uri: str, **kw: Any) -> Any:
        running.note(f"read {namespace}")
        return await get_one(org, namespace, uri, **kw)

    async def noted_delete(input: Any, namespace: str, *a: Any, **kw: Any) -> Any:
        running.note(f"tombstone {namespace}")
        return await delete_found(input, namespace, *a, **kw)

    monkeypatch.setattr(documents_repo, "get_one", noted_get_one)
    monkeypatch.setattr(docs.writes, "_delete_found", noted_delete)

    async def delete() -> Any:
        return (await docs._delete()).model_dump()

    def address(*names: str) -> None:
        world.live.clear()
        for name in names:
            world.put(docs._doc(name, 2 if name == docs.SHADOW else 1))

    target = [docs.NS] if served else []
    address(*target)
    _org_labelled(monkeypatch, True)  # the figures are held, in both worlds
    await _call(running, delete, caplog)
    address(*target, docs.SHADOW)
    hidden = await _call(running, delete, caplog)
    assert world.live == {} and (f"tombstone {docs.SHADOW}", False) in hidden.sent
    address(*target)
    none = await _call(running, delete, caplog)
    assert hidden.answer == none.answer and hidden.answer["deleted"] is served
    _same_request(hidden, none)
    assert hidden.withheld


def _noted_documents(
    world: Any, monkeypatch: pytest.MonkeyPatch, running: _Running, *, authority: str
) -> dict[str, Any]:
    """The document world's reads, counts, head checks, refusals, governance removals and
    tombstones, each noted on the running world. Returns, by namespace, the head Postgres
    holds above ClickHouse's copy at the address (a `DocumentHead`, none at first): the
    head check answers it, and ClickHouse's copy where there is none."""
    from server.core import pg
    from server.knowledge.store import chunks as knowledge_repo
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store.pg_documents import HeadUnpublished
    from tests.unit import test_label_one_document as docs

    above: dict[str, Any] = {}
    delete_found = docs.writes._delete_found
    removal = docs.writes.governance_journal.removal

    async def noted_get_one(
        org: str, namespace: str, uri: str, *, include_superseded: bool = False, **_: Any
    ) -> Any:
        running.note(f"read {namespace}")
        doc = world.live.get(namespace)
        return None if doc is None or (doc.superseded_at and not include_superseded) else doc

    async def noted_count(org: str, namespace: str, uri: str) -> int:
        """The address's active chunks under `namespace`, whichever document holds them."""
        running.note(f"count {namespace}")
        return world.chunks.get(namespace, 0)

    async def noted_heads(org: str, namespace: str, uris: list[str], **_: Any) -> Any:
        running.note(f"heads {namespace}")
        if namespace in above:
            return {docs.URI: above[namespace]}
        doc = world.live.get(namespace)
        if doc is None:
            return {}
        deleted = doc.superseded_at is not None
        return {doc.source_uri: documents_repo.DocumentHead(doc.version, "", "-", 2, deleted)}

    async def noted_refusal(org: str, namespace: str, uri: str) -> Exception:
        running.note(f"refusal {namespace}")
        return HeadUnpublished(uri)

    async def noted_delete(input: Any, namespace: str, *a: Any, **kw: Any) -> Any:
        running.note(f"tombstone {namespace}")
        return await delete_found(input, namespace, *a, **kw)

    @asynccontextmanager
    async def noted_removal(path: str, *a: Any, **kw: Any) -> Any:
        running.note(f"removal {kw['namespace']}")
        async with removal(path, *a, **kw) as filed:
            yield filed

    monkeypatch.setattr(documents_repo, "get_one", noted_get_one)
    monkeypatch.setattr(documents_repo, "document_heads", noted_heads)
    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", noted_count)
    monkeypatch.setattr(docs.writes, "head_refusal", noted_refusal)
    monkeypatch.setattr(docs.writes, "_delete_found", noted_delete)
    monkeypatch.setattr(docs.writes.governance_journal, "removal", noted_removal)
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    return above


async def _delete_noting_labels() -> Any:
    """A served-none knowledge.delete's answer, with the labels the request noted for its
    audit rows and whether it touched a labelled row."""
    from tests.unit import test_label_one_document as docs

    out = (await docs._delete()).model_dump()
    return out, dict(request_work.row_labels() or {}), request_work.touched_labelled()


@pytest.mark.parametrize("labelled", [True, False], ids=["labelled org", "org with no labels"])
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("head", ["live", "deleted"])
async def test_a_document_delete_over_a_hidden_target_head_counts_as_one_over_none(
    world: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    head: str,
    authority: str,
    labelled: bool,
) -> None:
    """Fails when knowledge.delete served no document, at an address whose head under the
    namespace the call names is one the caller is not served (it carries a removal the
    caller does not hold), live or deleted, counts other statements than the same delete
    at an address with no document. That delete counts the chunk count and the head read
    of a missing document's steps, and under Postgres its check of the head; it counts no
    governance removal and no tombstone. Fails too when the delete answers otherwise,
    holds the store figures back by anything but the org, or notes a label for its audit
    rows. A live head is removed as private work once the delete's own steps answered; a
    deleted one is left as it is."""
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False, unheld="r9")
    _org_labelled(monkeypatch, labelled)
    running = _Running()
    _noted_documents(world, monkeypatch, running, authority=authority)
    hidden_head = docs._doc(docs.NS, 2, removed="r9")
    if head == "deleted":
        hidden_head = hidden_head.model_copy(update={"superseded_at": docs.SET_AT})
    world.put(hidden_head)
    world.chunks[docs.NS] = 3  # the hidden document's, never orphans
    hidden = await _call(running, _delete_noting_labels, caplog)
    # The live head goes in a removal of its own, which the request counts none of.
    went = [(f"removal {docs.NS}", False), (f"tombstone {docs.NS}", False)]
    assert [s for s in hidden.sent if s[0].split()[0] in ("removal", "tombstone")] == (
        went if head == "live" else []
    )
    assert world.live == ({} if head == "live" else {docs.NS: hidden_head})
    world.live.clear()
    world.chunks.clear()
    none = await _call(running, _delete_noting_labels, caplog)
    assert hidden.answer == none.answer
    assert (none.answer[0]["deleted"], none.answer[1:]) == (False, ({}, False))
    _same_request(hidden, none)
    assert (hidden.withheld, none.withheld) == (labelled, labelled)


@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "guarded"])
@pytest.mark.parametrize("row", ["hidden row", "no row"])
async def test_under_postgres_a_delete_below_a_hidden_head_clickhouse_does_not_hold_counts_as_with_no_head(
    world: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    row: str,
    guarded: bool,
) -> None:
    """Fails when knowledge.delete served no document, under the Postgres authority, at
    an address whose head under the namespace the call names is above the row its read
    found there (one ClickHouse does not hold, as after a restore to an earlier point)
    and carries a removal the caller does not hold, refuses 409, reads what a refusal
    reads, or answers or counts other than the same delete over what ClickHouse holds
    there with no head above it: an older row of that hidden document, whose chunks are
    its own, or no row, whose chunks are orphans."""
    from server.knowledge.store import documents as documents_repo
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False, unheld="r9")
    _org_labelled(monkeypatch, True)
    running = _Running()
    above = _noted_documents(world, monkeypatch, running, authority="postgres")
    fields = {"expected_revision": 3} if guarded else {}

    async def delete() -> Any:
        return (await docs._delete(**fields)).model_dump()

    def stage(*, head: bool) -> None:
        world.live.clear()
        if row == "hidden row":
            world.put(docs._doc(docs.NS, 2, removed="r9"))
        world.chunks[docs.NS] = 3
        above.clear()
        if head:
            above[docs.NS] = documents_repo.DocumentHead(3, "", "-", 3, False, ("r9",))

    stage(head=True)
    hidden = await _call(running, delete, caplog)
    # No refusal's reads. The older row ClickHouse holds goes to its removal as private
    # work, whose commit Postgres refuses over the head above it; the orphans go in the
    # request's own removal, as with no head.
    assert [what for what, counted in hidden.sent if what.startswith("refusal")] == []
    assert [what for what, counted in hidden.sent if what.startswith("removal") and counted] == (
        [] if row == "hidden row" else [f"removal {docs.NS}"]
    )
    stage(head=False)
    alone = await _call(running, delete, caplog)
    assert hidden.answer == alone.answer
    assert (hidden.answer["outcome"], hidden.answer["chunks_tombstoned"]) == (
        ("unchanged", 0) if row == "hidden row" else ("deleted", 3)
    )
    _same_request(hidden, alone)


@pytest.mark.parametrize("guarded", [False, True], ids=["unguarded", "guarded"])
@pytest.mark.parametrize("row", ["hidden row", "no row"])
async def test_under_postgres_a_delete_below_a_served_head_clickhouse_does_not_hold_refuses(
    world: Any, monkeypatch: pytest.MonkeyPatch, row: str, guarded: bool
) -> None:
    """Fails when knowledge.delete served no document, under the Postgres authority, at
    an address whose head under the namespace the call names is above the row its read
    found there and is one the caller is served, answers as for no document: reads would
    serve that head once it is published, so the delete is refused 409, or answers
    `conflict` when guarded, before it records or retires anything."""
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store.pg_documents import HeadUnpublished
    from tests.unit import test_label_one_document as docs

    docs._scope(monkeypatch, served=False, unheld="r9")
    running = _Running()
    above = _noted_documents(world, monkeypatch, running, authority="postgres")
    if row == "hidden row":
        world.put(docs._doc(docs.NS, 2, removed="r9"))
    world.chunks[docs.NS] = 3
    above[docs.NS] = documents_repo.DocumentHead(3, "", "-", 3, False, ())
    if guarded:
        out = await docs._delete(expected_revision=3)
        assert (out.outcome, out.conflict, out.deleted) == ("conflict", True, False)
    else:
        with pytest.raises(HeadUnpublished):
            await docs._delete()
        assert ("refusal c", False) in running.world.sent
    assert world.chunks == {docs.NS: 3} and docs.NS not in world.acted


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary (clickhouse-local)")
async def test_under_postgres_a_served_tombstone_below_a_hidden_head_counts_as_the_tombstone_alone(
    world: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when knowledge.delete served no document, under the Postgres authority, over
    a deleted document it is served whose head ClickHouse holds below a head it does not
    hold, one carrying a removal the caller does not hold, answers or counts otherwise
    than the same delete over that deleted document alone. Both run its delete again: the
    governance removal, the retirement of the leftover chunks at or below its version,
    answered as `deleted` with their count, and the catalog read of the datasets up to its
    version. The hidden head's own catalog row, which ClickHouse holds, adds no read of
    the snapshots to keep and no delete (`datasets._ids` reads up to the version
    retired)."""
    from server.core import governance_journal
    from server.knowledge.store import chunks as knowledge_repo
    from server.knowledge.store import datasets as datasets_repo
    from server.knowledge.store import documents as documents_repo
    from server.knowledge.store import pg_datasets
    from tests.unit import test_label_one_document as docs

    caplog.set_level(logging.WARNING)
    docs._scope(monkeypatch, served=False, unheld="r9")
    _org_labelled(monkeypatch, True)
    running = _Running()
    above = _noted_documents(world, monkeypatch, running, authority="postgres")
    catalog: list[str] = []  # the rows ClickHouse's dataset catalog holds, as inserts

    class Catalog(LocalCH):
        """The dataset catalog on clickhouse-local, whose deletes are noted, not run."""

        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            running.note("catalog " + sql.split(" FROM ")[0].removeprefix("SELECT DISTINCT "))
            return await super().query_all(sql, params, **kw)

        async def execute(self, sql: str, params: Any = None, **_: Any) -> int:
            running.note(sql.split(" WHERE ")[0])
            return 0

    async def found(input: Any, namespace: str, *a: Any, **kw: Any) -> Any:
        running.note(f"tombstone {namespace}")
        return await docs._DELETE_FOUND(input, namespace, *a, **kw)

    async def record_pending() -> None:
        running.note("record")

    async def by_uri(org: str, namespace: str, uris: list[str], *, before_version: int) -> Any:
        running.note(f"leftovers {namespace} below {before_version}")
        return {docs.URI: world.chunks[namespace]} if world.chunks.get(namespace) else {}

    async def superseded(org: str, namespace: str, uri: str, **kw: Any) -> None:
        running.note(f"retire {namespace} below {kw['before_version']}")

    forget = datasets_repo.forget_published

    async def forget_published(org: str, namespace: str, through: dict[str, int]) -> None:
        running.note(f"forget {namespace} through {through}")
        await forget(org, namespace, through)

    async def pg_forget(*_: Any) -> tuple[set[str], set[int]]:
        running.note("pg catalog")
        return set(), set()

    monkeypatch.setattr(docs.writes, "_delete_found", found)
    monkeypatch.setattr(governance_journal, "record_pending", record_pending)
    monkeypatch.setattr(knowledge_repo, "count_active_by_uri", by_uri)
    monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", superseded)
    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    monkeypatch.setattr(
        datasets_repo, "_default_client", lambda: Catalog(ddl("datasets"), *catalog)
    )
    monkeypatch.setattr(pg_datasets, "forget_published", pg_forget)

    def address(*, hidden_head: bool) -> None:
        """The served deleted document at v1 with two leftover chunks; with the hidden head,
        Postgres's head at v2 and its catalog row in ClickHouse."""
        world.live.clear()
        world.put(docs._doc(docs.NS, 1).model_copy(update={"superseded_at": docs.SET_AT}))
        world.chunks[docs.NS] = 2
        above.clear()
        catalog.clear()
        if hidden_head:
            above[docs.NS] = documents_repo.DocumentHead(2, "", "-", 2, False, ("r9",))
            catalog.append(
                "INSERT INTO loom.datasets (org, namespace, source_uri, dataset_id,"
                f" doc_version, snapshot_id, version) VALUES ('{docs.ORG}', '{docs.NS}',"
                f" '{docs.URI}', 'ds_hidden', 2, 20, 1)"
            )

    address(hidden_head=True)
    hidden = await _call(running, _delete_noting_labels, caplog)
    address(hidden_head=False)
    alone = await _call(running, _delete_noting_labels, caplog)
    assert hidden.answer == alone.answer
    assert (alone.answer[0]["deleted"], alone.answer[0]["chunks_tombstoned"]) == (True, 2)
    _same_request(hidden, alone)
    assert ("removal c", True) in alone.sent and ("record", True) in alone.sent
    assert ("forget c through {'docs://plan.md': 1}", True) in alone.sent
    assert ("retire c below 2", True) in alone.sent
    assert [what for what, _ in hidden.sent if what.startswith("refusal")] == []


# ------------------------------------------------------------- working memory, ClickHouse


def _noted_ch(monkeypatch: pytest.MonkeyPatch, ch: Any, running: _Running) -> None:
    insert, query_all = ch.insert, ch.query_all

    async def noted_insert(name: str, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            running.note(f"insert {row['namespace']} {'tombstone' if row['tombstoned_at'] else ''}")
        await insert(name, rows)

    async def noted_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
        running.note("query " + " ".join(sql.split())[:40])
        return await query_all(sql, params)

    monkeypatch.setattr(ch, "insert", noted_insert)
    monkeypatch.setattr(ch, "query_all", noted_all)


@pytest.mark.parametrize("op", ["set", "delete"])
async def test_a_block_write_over_a_hidden_row_under_the_other_name_counts_as_one_over_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, op: str
) -> None:
    """Fails when a working-memory write or delete of a block whose only live row is under
    the derived shadow and hidden from the caller sends that row's tombstone as a statement
    the request counts (on a write, a second insert; on a delete, its only one), or leaves
    it for after the answer, or answers otherwise than the same call over a block with no
    row. The row is tombstoned, above its version, before the answer, under the lease the
    call holds."""
    from server.memory.api.models_working_memory import (
        WorkingMemoryDeleteInput,
        WorkingMemorySetInput,
    )
    from server.memory.app import working_memory as wm
    from tests.unit import test_working_memory_labels as blocks

    caplog.set_level(logging.WARNING)
    ch = blocks._CH([])
    blocks._env(monkeypatch, ch, admitted=False)
    running = _Running()
    _noted_ch(monkeypatch, ch, running)

    async def call() -> Any:
        if op == "set":
            out = await wm.handle_working_memory_set(
                WorkingMemorySetInput(**blocks.IDENTITY, content="fresh"), label=blocks._label()
            )
            return out.model_dump(exclude={"version"})
        out = await wm.handle_working_memory_delete(WorkingMemoryDeleteInput(**blocks.IDENTITY))
        return out.model_dump()

    _org_labelled(monkeypatch, True)  # the figures are held, in both worlds
    await _call(running, call, caplog)
    hidden_row = blocks._row(blocks.SHADOW, 9, "secret", entries=blocks.R1)
    ch.rows = [hidden_row]
    ch.events.clear()
    hidden = await _call(running, call, caplog)
    [tombstone] = [r for r in ch.inserted if r["namespace"] == blocks.SHADOW]
    assert tombstone["tombstoned_at"] is not None and tombstone["version"] > 9
    ch.rows = []
    none = await _call(running, call, caplog)
    assert hidden.answer == none.answer
    _same_request(hidden, none)
    assert hidden.withheld
    assert (f"insert {blocks.SHADOW} tombstone", False) in hidden.sent


# -------------------------------------------------------------- working memory, Postgres


@pytest.mark.parametrize("op", ["set", "delete"])
async def test_under_postgres_a_block_write_over_a_hidden_shadow_row_counts_as_one_over_none(
    store: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, op: str
) -> None:
    """Fails when a working-memory write stored under the namespace, or a delete, of a
    block whose only row is under the derived shadow and hidden from the caller deletes
    that row in the request's transaction (a statement a block with no row does not
    send), or leaves it for after the answer, or answers otherwise than the same call over
    no row. The row is deleted, in a transaction of its own, before the answer."""
    from server.memory.api.models_working_memory import (
        WorkingMemoryDeleteInput,
        WorkingMemorySetInput,
    )
    from server.memory.app import working_memory as wm
    from tests.unit import test_working_memory_pg as pgwm

    caplog.set_level(logging.WARNING)
    pgwm._labelled(monkeypatch)
    running = _Running()
    run = store._run

    def noted(sql: str) -> None:
        running.note(" ".join(sql.split())[:30])
        run(sql)

    monkeypatch.setattr(store, "_run", noted)

    async def call(key: str) -> Any:
        if op == "set":
            out = await wm.handle_working_memory_set(
                WorkingMemorySetInput(**pgwm.IDENTITY, block_key=key, content="plain"),
                label=pgwm._label(),
            )
            return out.model_dump(exclude={"version", "block_key"})
        out = await wm.handle_working_memory_delete(
            WorkingMemoryDeleteInput(**pgwm.IDENTITY, block_key=key)
        )
        return out.model_dump(exclude={"block_key"})

    await wm.handle_working_memory_set(
        WorkingMemorySetInput(**pgwm.IDENTITY, block_key="notes", content="secret"),
        label=pgwm._label("r1#0"),
    )
    monkeypatch.setattr(label_scope, "_loader", None)  # a reader of `n` alone
    _org_labelled(monkeypatch, True)  # the figures are held, in both worlds
    await _call(running, lambda: call("warm"), caplog)
    hidden = await _call(running, lambda: call("notes"), caplog)
    assert pgwm.SHADOW_KEY not in store.rows
    none = await _call(running, lambda: call("other"), caplog)
    assert hidden.answer == none.answer
    _same_request(hidden, none)
    assert hidden.withheld
    assert any(what.startswith("DELETE") and not counted for what, counted in hidden.sent)


@pytest.mark.parametrize("op", ["set", "delete"])
async def test_under_postgres_a_hidden_shadow_row_written_since_its_read_stays(
    store: Any, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when the removal of a hidden shadow row that a working-memory write stored
    under the namespace, or a delete, leaves deletes the row after another writer moved it
    since the call read it: the removal runs in a transaction of its own after the call's,
    and a row written between the two is not one the call removes. The row stays at the
    version the other writer stored."""
    from server.memory.api.models_working_memory import (
        WorkingMemoryDeleteInput,
        WorkingMemorySetInput,
    )
    from server.memory.app import labels
    from server.memory.app import working_memory as wm
    from tests.unit import test_working_memory_pg as pgwm

    pgwm._labelled(monkeypatch)
    await wm.handle_working_memory_set(
        WorkingMemorySetInput(**pgwm.IDENTITY, block_key="notes", content="secret"),
        label=pgwm._label("r1#0"),
    )
    monkeypatch.setattr(label_scope, "_loader", None)  # a reader of `n` alone
    remove = labels.remove_unserved

    async def moved_first(name: str, count: int, work: Any, **kw: Any) -> None:
        # Another writer's commit lands between the call's transaction and the removal's.
        store.rows[pgwm.SHADOW_KEY]["version"] += 1
        await remove(name, count, work, **kw)

    monkeypatch.setattr(labels, "remove_unserved", moved_first)
    moved = store.rows[pgwm.SHADOW_KEY]["version"] + 1
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        if op == "set":
            await wm.handle_working_memory_set(
                WorkingMemorySetInput(**pgwm.IDENTITY, block_key="notes", content="plain"),
                label=pgwm._label(),
            )
        else:
            await wm.handle_working_memory_delete(
                WorkingMemoryDeleteInput(**pgwm.IDENTITY, block_key="notes")
            )
    row = store.rows.get(pgwm.SHADOW_KEY, {})
    assert (row.get("content"), row.get("version")) == ("secret", moved)


# ---------------------------------------------------------------------- memory.record.write


async def test_a_record_write_over_a_hidden_shadow_record_counts_as_one_over_none(
    table: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a keyed record write, whose key holds an active record under the derived
    shadow that the caller is not served, supersedes that record as a statement the
    request counts, or leaves it for after the answer, or answers otherwise than a write at
    a key with no such record. The record is superseded before the answer, ahead of the
    record the write stores."""
    from server.memory.app import records
    from server.memory.store import records as records_store
    from server.memory.store.records import ActiveRecord
    from tests.unit import test_record_write_cas as cas

    caplog.set_level(logging.WARNING)
    running = _Running()
    supersede, insert = table.supersede, table.insert

    async def active(org: str, namespace: str, schema: str, key: str, **kw: Any) -> list[Any]:
        running.note("query active records")
        rows = [
            r
            for r in table.rows
            if (r["schema_name"], r["memory_key"], r["status"]) == (schema, key, "active")
        ]
        return [
            ActiveRecord(
                r["record_id"],
                None,
                r["record_json"],
                r["created_at"],
                namespace=r["namespace"],
                version=r["version"],
                input_namespaces=tuple(r["input_namespaces"]),
                label_set_id=r["label_set_id"],
            )
            for r in rows
        ]

    async def noted_supersede(org: str, namespace: str, *a: Any, **kw: Any) -> None:
        running.note(f"supersede {namespace}")
        await supersede(org, namespace, *a, **kw)

    async def noted_insert(table_name: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        running.note(f"insert {table_name}")
        await insert(table_name, rows, **kw)

    hidden_set = label_scope.label_identity(["r1#0"], 0)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        # The shadow's sets were read whole, and the caller reads none of them.
        loaded = {"notes~derived": frozenset({hidden_set})}
        return label_scope.LabelScope(targets=targets, loaded=loaded)

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(records_store, "active_records_of_key", active)
    monkeypatch.setattr(records, "supersede_active_record", noted_supersede)
    monkeypatch.setattr(table, "insert", noted_insert)

    async def write(key: str) -> Any:
        out = await records.write_record(cas._input(memory_key=key))
        return out.model_dump(exclude={"record_id", "memory_key"})

    _org_labelled(monkeypatch, True)  # the figures are held, in both worlds
    await _call(running, lambda: write("warm"), caplog)
    table.rows.append(
        {
            "org": "acme",
            "namespace": "notes~derived",
            "schema_name": "contact",
            "memory_key": "k",
            "record_id": "22222222-2222-2222-2222-222222222222",
            "record_json": "{}",
            "created_at": None,
            "status": "active",
            "version": 9,
            "valid_to": None,
            "source_class": "",
            "input_namespaces": ["r1#0"],
            "label_set_id": hidden_set,
        }
    )
    hidden = await _call(running, lambda: write("k"), caplog)
    assert [r["status"] for r in table.rows if r["namespace"] == "notes~derived"] == ["superseded"]
    none = await _call(running, lambda: write("other"), caplog)
    assert hidden.answer == none.answer
    _same_request(hidden, none)
    assert hidden.withheld
    assert ("supersede notes~derived", False) in hidden.sent
    assert request_work.current() is None
