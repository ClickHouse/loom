"""`knowledge.delete` and `knowledge.bulk_delete` remove what their caller is served at an
address: the document its label scope serves, where it is stored, and an older one under
the other name that the scope admits, which reads would serve next. An older one under
the other name that the caller is not served is superseded, as a write's revision
supersedes it, and goes as uncounted work under the call's own record; a newer one, a
kept one and every other document the caller is not served stay as they are. An address
whose head the caller is not served answers as a missing one, with a missing one's
counted statements and governance records, and a hidden document beside a served one
adds nothing the caller can read to the call. Both ops run end to end inside a request
over one store in memory, keyed by namespace and address, that records each statement
they send, counted or not, as the store's own reads count them."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import (
    diagnostics,
    governance_journal,
    label_scope,
    naming,
    per_item_scope,
    pg,
    request_work,
)
from server.core.ch import uncounted_in_request
from server.core.errors import DocumentLockedError, LegalHoldError
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import KnowledgeBulkDeleteInput, KnowledgeDeleteInput
from server.knowledge.app import document_effects, document_rules, legal_holds
from server.knowledge.app import writes as kh
from server.knowledge.domain.review_rules import review_rules_of
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.memory.app import labels as write_labels
from tests.unit.source_claims_fake import claims as claims  # the fixture

ORG, NS = "o", "n"
SHADOW = naming.shadow_of(NS)
URI = "docs://plan.md"
URIS = [URI, "docs://notes.md", "docs://faq.md", "docs://log.md"]  # a bulk call's
LABELLED = 7  # the shadow's label set the caller reads
UNREAD = LABELLED + 1  # a label set of the shadow the caller does not read
KEPT = LABELLED + 2  # a person's kept set of the shadow
REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold
PERSON = "human:ada@example.com"
SET_AT = datetime(2030, 1, 1)
OPS = ["knowledge.delete", "knowledge.bulk_delete"]


def _doc(
    namespace: str,
    version: int = 5,
    *tags: str,
    hidden: bool = False,
    deleted: bool = False,
    protected: bool = False,
    kept: bool = False,
    uri: str = URI,
) -> DocumentRow:
    """A document at `uri`: under the shadow it carries LABELLED, UNREAD when `hidden`, or
    KEPT with its person's kept entry when `kept`; under the target, REMOVAL when
    `hidden`. A tombstone when `deleted`; a person protected it when `protected`."""
    shadow = namespace == SHADOW
    label = KEPT if kept else UNREAD if hidden else LABELLED
    return DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=uri,
        doc_id="11111111-1111-1111-1111-111111111111",
        title="Plan",
        content="text",
        tags=list(tags),
        version=version,
        revision=1,
        ingested_at=SET_AT,
        label_set_id=label if shadow else 0,
        input_namespaces=[label_scope.kept_entry("ada@example.com")] if kept else [],
        reach_removed=[REMOVAL] if hidden and not shadow else [],
        superseded_at=SET_AT if deleted else None,
        protected_by=PERSON if protected else "",
        protected_at=SET_AT if protected else None,
    )


@dataclass
class Store:
    """Documents and their live chunk counts by (namespace, source_uri), with each
    statement sent, counted in the request (`sent`) or not (`private`), and each
    governance record opened, in order. The caller's label scope reads `shadows` of the
    shadow, its loader read `loaded`, and `kept` are the kept sets; the target's holds
    cover the sources in `held`. A commit of a row named in `fail` raises its error: after
    landing for a publication still owed, before for a refusal."""

    rows: dict[tuple[str, str], DocumentRow] = field(default_factory=dict)
    chunks: dict[tuple[str, str], int] = field(default_factory=dict)
    sent: list[tuple[str, str]] = field(default_factory=list)  # statement, namespace
    private: list[tuple[str, str]] = field(default_factory=list)
    records: list[tuple[str, str]] = field(default_factory=list)  # path, namespace
    shadows: tuple[int, ...] = (LABELLED,)
    loaded: frozenset[int] = frozenset({LABELLED, UNREAD})
    kept: frozenset[int] = frozenset()
    held: set[str] = field(default_factory=set)
    fail: dict[tuple[str, str], Exception] = field(default_factory=dict)

    def put(self, doc: DocumentRow, chunks: int = 0) -> None:
        self.rows[(doc.namespace, doc.source_uri)] = doc
        self.chunks[(doc.namespace, doc.source_uri)] = chunks

    def live(self, namespace: str, uri: str = URI) -> bool:
        row = self.rows.get((namespace, uri))
        return row is not None and row.superseded_at is None

    def send(self, statement: str, namespace: str) -> None:
        """Record a statement where the request counts it: not inside private work."""
        (self.private if diagnostics.codes_only() else self.sent).append((statement, namespace))

    def clear(self) -> None:
        self.rows.clear()
        self.chunks.clear()
        self.sent.clear()
        self.private.clear()
        self.records.clear()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()

    async def get_one(
        org: str, namespace: str, uri: str, *, include_superseded: bool = False, **_: Any
    ) -> DocumentRow | None:
        found = await get_many_by_uris(org, namespace, [uri], include_superseded=include_superseded)
        return found[0] if found else None

    async def get_many_by_uris(
        org: str, namespace: str, uris: list[str], *, include_superseded: bool = False, **_: Any
    ) -> list[DocumentRow]:
        # As the store's: a shadow's heads are read uncounted in a request.
        with uncounted_in_request(naming.is_shadow(namespace)):
            s.send("documents.get", namespace)
        found = [s.rows[(namespace, u)] for u in uris if (namespace, u) in s.rows]
        return [d for d in found if include_superseded or d.superseded_at is None]

    def land(rows: list[dict[str, Any]], retire_older: Any) -> None:
        s.send("documents.insert", rows[0]["namespace"])
        failing = [e for r in rows if (e := s.fail.get((r["namespace"], r["source_uri"])))]
        if failing and not isinstance(failing[0], PublicationPending):
            raise failing[0]
        for r in rows:
            key = (r["namespace"], r["source_uri"])
            s.rows[key] = DocumentRow(**r)
            if retire_older is True or r["source_uri"] in (retire_older or ()):
                s.chunks[key] = 0
        if failing:
            raise failing[0]

    async def insert_one(row: dict[str, Any], *, retire_older: bool = False, **_: Any) -> None:
        land([row], retire_older)

    async def insert_many(rows: list[dict[str, Any]], *, retire_older: Any = (), **_: Any) -> int:
        land(rows, retire_older)
        return len(rows)

    async def count_active_for_doc(org: str, namespace: str, uri: str) -> int:
        s.send("chunks.count", namespace)
        return s.chunks.get((namespace, uri), 0)

    async def count_active_by_uri(
        org: str, namespace: str, uris: list[str], **_: Any
    ) -> dict[str, int]:
        s.send("chunks.count", namespace)
        return {u: n for u in uris if (n := s.chunks.get((namespace, u), 0))}

    async def mark_doc_superseded(org: str, namespace: str, uri: str, **_: Any) -> None:
        s.send("chunks.retire", namespace)
        s.chunks[(namespace, uri)] = 0

    async def forget_published(org: str, namespace: str, through: dict[str, int]) -> None:
        if through:  # as the store's: no catalog read for none
            s.send("datasets.forget", namespace)

    def effects_read(namespace: str) -> None:
        """The effects' read of what `namespace` links, once per request: its answer is
        kept in a request memo (`request_work.memo`), as the effects' reach reads are."""
        known = request_work.memo("effects.links")
        if namespace not in known:
            known[namespace] = True
            s.send("effects.links", namespace)

    async def after_delete(ctx: Any) -> Any:
        effects_read(ctx.namespace)
        s.send("effects", ctx.namespace)
        return SimpleNamespace(marks_cleared=[])

    async def after_delete_many(ctxs: list[Any]) -> list[Any]:
        effects_read(ctxs[0].namespace)
        s.send("effects", ctxs[0].namespace)
        return [SimpleNamespace(marks_cleared=[]) for _ in ctxs]

    @asynccontextmanager
    async def removal(path: str, *, namespace: str, **_: Any) -> Any:
        s.records.append((path, namespace))
        yield []

    async def assert_not_held(org: str, namespace: str, uris: list[str], **kw: Any) -> None:
        assert kw.get("scope") is not None, "the head is read through the label scope"
        s.send("holds.check", namespace)

    async def held_set(org: str, namespace: str) -> Any:
        s.send("holds.read", namespace)
        return SimpleNamespace(covers=lambda names, uri: tuple(1 for _ in s.held & set(names)))

    async def unpublished_head(org: str, namespace: str, read: dict[str, int]) -> str | None:
        s.send("heads.check", namespace)  # one statement under the Postgres authority
        return None

    async def rules_for_many(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        return {ns: review_rules_of([], "off") for ns in namespaces}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        """The caller reads the shadow's `s.shadows`, not UNREAD, and lacks REMOVAL."""
        return label_scope.LabelScope(
            targets=targets,
            shadows={SHADOW: s.shadows} if s.shadows else {},
            unheld={NS: (REMOVAL,)},
            loaded={SHADOW: s.loaded},
            kept={SHADOW: s.kept} if s.kept else {},
        )

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", count_active_for_doc)
    monkeypatch.setattr(knowledge_repo, "count_active_by_uri", count_active_by_uri)
    monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", mark_doc_superseded)
    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    monkeypatch.setattr(document_effects, "after_delete", after_delete)
    monkeypatch.setattr(document_effects, "after_delete_many", after_delete_many)
    monkeypatch.setattr(governance_journal, "removal", removal)
    monkeypatch.setattr(legal_holds, "assert_not_held", assert_not_held)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(kh, "unpublished_head", unpublished_head)
    monkeypatch.setattr(document_rules, "rules_for_many", rules_for_many)
    monkeypatch.setattr(document_rules, "review_actor", lambda: "sa:writer")
    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(write_labels, "items_of_set", no_items)
    return s


class Call(NamedTuple):
    """One call's answer over the wire, the chunks it counts at URI and in total, and what
    its request noted for its audit rows (`audit_label.note`) and its `Server-Timing`."""

    answer: str
    chunks: int
    total: int
    noted: tuple[dict[Any, Any], bool]
    withheld: bool


@contextmanager
def _per_item(rows: Rows | None) -> Iterator[None]:
    """The request's per-item rows `rows`, unbound for None."""
    if rows is None:
        yield
        return
    with per_item_scope.bound(PerItemScope(Items.ADMITTED, rows)):
        yield


async def _delete(op: str, *, rows: Rows | None = None, uris: tuple[str, ...] = (URI,)) -> Call:
    """`op` at URI, or a bulk delete of `uris`, inside an HTTP request of its own; the
    chunks counted at the first."""
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag), _per_item(rows):
        if op == "knowledge.delete":
            one = KnowledgeDeleteInput(org=ORG, namespace=NS, source_uri=URI)
            out = await kh.handle_knowledge_delete(one)
            answer, chunks = out.model_dump_json(), out.chunks_tombstoned
            total = chunks
        else:
            many = KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=list(uris))
            got = await kh.handle_knowledge_bulk_delete_op(many)
            answer, chunks = got.model_dump_json(), got.deleted[0].chunks_tombstoned
            total = got.total_chunks_tombstoned
        withheld = request_work.store_parts_withheld()
    noted = (dict(bag.row_labels), bag.labelled_noted)
    return Call(answer, chunks, total, noted, withheld)


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("stored", [NS, SHADOW], ids=["target", "shadow"])
async def test_a_served_document_alone_is_deleted_where_it_is_stored(
    store: Store, op: str, stored: str
) -> None:
    store.put(_doc(stored), chunks=3)
    call = await _delete(op)
    assert call.chunks == 3 and not store.live(stored) and store.chunks[(stored, URI)] == 0
    assert store.records == [(op, NS)]


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("world", ["missing", "served", "hidden"])
async def test_every_answer_withholds_its_store_parts(store: Store, op: str, world: str) -> None:
    """Fails when an answer carries its store parts in `Server-Timing`: the counted reads
    of the target's heads read the bytes of a document the caller is not served, so a
    header present only where none is would tell the two apart."""
    if world != "missing":
        store.put(_doc(NS, hidden=world == "hidden"), chunks=1)
    assert (await _delete(op)).withheld


# Each head a caller is not served: under the shadow, a label set it does not read; under
# the target, a removal it does not hold, live or a tombstone with leftover chunks.
_HIDDEN = {
    "shadow": _doc(SHADOW, hidden=True),
    "target": _doc(NS, hidden=True),
    "deleted target": _doc(NS, hidden=True, deleted=True),
}


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("hidden", list(_HIDDEN))
async def test_a_document_its_caller_is_not_served_answers_as_a_missing_one(
    store: Store, op: str, hidden: str
) -> None:
    """Fails when the call removes a document its caller is not served, retires its
    chunks, or sends a counted statement or opens a governance record that a call at an
    empty address does not: each would depend on a row the caller cannot read. The answer
    is the empty address's, byte for byte."""
    missing = await _delete(op)
    sent, records = list(store.sent), list(store.records)
    store.clear()
    doc = _HIDDEN[hidden]
    store.put(doc, chunks=2)
    assert await _delete(op) == missing
    assert (store.sent, store.records) == (sent, records)
    assert store.rows == {(doc.namespace, URI): doc} and store.chunks[(doc.namespace, URI)] == 2


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("served", [NS, SHADOW], ids=["target served", "shadow served"])
async def test_a_newer_hidden_document_under_the_other_name_stays_beside_the_served_one(
    store: Store, op: str, served: str
) -> None:
    """Fails when the call removes the newer document under the other name that its
    caller is not served, or sends a counted statement or opens a record for it: only the
    served document goes, and the call is the one a delete of that document alone makes."""
    store.put(_doc(served), chunks=3)
    alone = await _delete(op)
    sent, records = list(store.sent), list(store.records)
    store.clear()
    other = SHADOW if served == NS else NS
    hidden = _doc(other, version=9, hidden=True)
    store.put(_doc(served), chunks=3)
    store.put(hidden, chunks=2)
    assert await _delete(op) == alone
    assert (store.sent, store.records) == (sent, records)
    assert not store.live(served) and store.rows[(other, URI)] == hidden
    assert store.chunks == {(served, URI): 0, (other, URI): 2}


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("served", [NS, SHADOW], ids=["target served", "shadow served"])
@pytest.mark.parametrize("held", [False, True], ids=["unheld", "held"])
async def test_an_older_hidden_document_under_the_other_name_goes_as_superseded(
    store: Store, op: str, served: str, held: bool
) -> None:
    """The address holds a served document and an older one under the other name that
    the caller is not served: a write of the address would have superseded the older one,
    and left it would serve its readers a stale version once the newer one went. Fails
    when the call leaves it, or when its removal shows in the answer, a counted statement,
    a governance record or an audit row's label: each equals the delete of the served
    document alone, and its own statements run uncounted. A hold on its source keeps it,
    unsaid."""
    store.held = {"wiki"} if held else set()
    store.put(_doc(served, version=9), chunks=3)
    alone = await _delete(op)
    sent, records = list(store.sent), list(store.records)
    store.clear()
    other = SHADOW if served == NS else NS
    older = _doc(other, 5, "source:wiki", hidden=True)
    store.put(_doc(served, version=9), chunks=3)
    store.put(older, chunks=2)
    assert await _delete(op) == alone
    assert (store.sent, store.records) == (sent, records)
    assert not store.live(served) and store.chunks[(served, URI)] == 0
    if held:
        assert store.rows[(other, URI)] == older and store.chunks[(other, URI)] == 2
        assert ("documents.insert", other) not in store.private
    else:
        assert not store.live(other) and store.chunks[(other, URI)] == 0
        assert ("documents.insert", other) in store.private


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("served", [NS, SHADOW], ids=["target served", "shadow served"])
async def test_an_older_document_its_caller_reads_under_the_other_name_goes_too(
    store: Store, op: str, served: str
) -> None:
    """The address holds a document under each name, and the caller's labels admit both:
    reads serve the newer one, and the older one once the newer one is gone. Fails when
    the call leaves the older one, which the caller is then served, or counts its chunks:
    the answer counts the served document's, in total too."""
    other = SHADOW if served == NS else NS
    store.put(_doc(served, version=9), chunks=3)
    store.put(_doc(other, version=5), chunks=2)
    call = await _delete(op)
    assert (call.chunks, call.total) == (3, 3)
    assert not store.live(served) and not store.live(other)
    assert store.chunks == {(served, URI): 0, (other, URI): 0}


@pytest.mark.parametrize("op", OPS)
async def test_a_held_source_on_the_older_document_its_caller_reads_refuses_the_call(
    store: Store, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The older shadow document the caller's labels admit carries a held source. Fails
    when its source tags go unchecked under the claim (`prior_names`): the call deletes
    the served document, the hold keeps the older one, and the caller is served it next.
    The call is refused 423 before anything is deleted or recorded."""
    store.put(_doc(NS, version=9), chunks=3)
    store.put(_doc(SHADOW, 5, "source:wiki"), chunks=2)
    checked: list[Any] = []

    async def assert_not_held(org: str, namespace: str, uris: list[str], **kw: Any) -> None:
        names = kw.get("prior_names")
        checked.append(names)
        if names and any("wiki" in n for n in names.values()):
            raise LegalHoldError("held", namespace=NS)

    monkeypatch.setattr(legal_holds, "assert_not_held", assert_not_held)
    with pytest.raises(LegalHoldError) as refused:
        await _delete(op)
    assert refused.value.status_code == 423
    assert checked == [None, {URI: frozenset({"wiki"})}]
    assert store.live(NS) and store.live(SHADOW) and store.records == []
    assert store.chunks == {(NS, URI): 3, (SHADOW, URI): 2}


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("protected", ["older", "both"])
async def test_a_protected_document_under_the_other_name_refuses_the_agents_call(
    store: Store, op: str, protected: str
) -> None:
    """The older document under the other name, which the caller's labels admit, is
    judged as a delete of it. Fails when an agent's call deletes either document while
    that one is protected, or names the address twice when both are."""
    store.put(_doc(NS, version=9, protected=protected == "both"), chunks=3)
    store.put(_doc(SHADOW, version=5, protected=True), chunks=2)
    with pytest.raises(DocumentLockedError) as refused:
        await _delete(op)
    assert store.live(NS) and store.live(SHADOW) and store.records == []
    if op == "knowledge.bulk_delete":
        assert refused.value.extra["source_uris"] == [URI]


def _kept_sets(store: Store) -> None:
    """The caller reads KEPT, a person's kept set of the shadow, as their own."""
    store.shadows, store.kept = (LABELLED, KEPT), frozenset({KEPT})
    store.loaded = frozenset({LABELLED, UNREAD, KEPT})


@pytest.mark.parametrize("op", OPS)
async def test_a_delete_served_a_kept_version_leaves_the_shared_document(
    store: Store, op: str
) -> None:
    """The caller is served their kept version, newer than the shared document every
    other reader reads. Fails when the call removes the shared document with it, as an
    older copy under the other name or as a superseded one: a delete of a kept version
    leaves the shared one as it was."""
    _kept_sets(store)
    store.put(_doc(SHADOW, 9, kept=True), chunks=3)
    store.put(_doc(NS, 5), chunks=2)
    call = await _delete(op, rows=Rows.ADMITTED)
    assert call.chunks == 3 and not store.live(SHADOW) and store.live(NS)
    assert store.chunks == {(SHADOW, URI): 0, (NS, URI): 2}


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("rows", [Rows.ADMITTED, Rows.NONE], ids=["kept served", "kept hidden"])
async def test_a_delete_served_the_shared_document_leaves_an_older_kept_version(
    store: Store, op: str, rows: Rows
) -> None:
    """The caller is served the shared document, newer than a kept version under the
    shadow, which the caller's per-item rows admit or not. Fails when the call removes the
    kept version, as an older copy it reads or as a superseded one: a kept version stays
    its person's whatever is deleted beside it."""
    _kept_sets(store)
    kept = _doc(SHADOW, 5, kept=True)
    store.put(_doc(NS, 9), chunks=3)
    store.put(kept, chunks=2)
    call = await _delete(op, rows=rows)
    assert call.chunks == 3 and not store.live(NS) and store.rows[(SHADOW, URI)] == kept
    assert store.chunks == {(NS, URI): 0, (SHADOW, URI): 2}


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("read", ["read", "unreadable"])
async def test_a_capped_shadows_unloaded_set_is_read_uncounted_or_refuses(
    store: Store, monkeypatch: pytest.MonkeyPatch, op: str, read: str
) -> None:
    """The shadow's loaded sets lack UNREAD, the set of a newer document there the caller
    is not served, so the pair read reads it by its id (`labels.with_capped_kept`). Fails
    when that read is counted in the request, or the call differs from the delete of the
    served document alone; when the read fails, when the call does not refuse 503
    `label_state_unavailable` with nothing deleted or recorded."""
    store.loaded = frozenset({LABELLED})

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        store.send("labels.sets_by_id", shadow)
        if read == "unreadable":
            raise RuntimeError("store unavailable")
        return {}

    monkeypatch.setattr(namespace_labels, "sets_by_id", sets_by_id)
    store.put(_doc(NS), chunks=3)
    alone = await _delete(op)
    sent, records = list(store.sent), list(store.records)
    store.clear()
    hidden = _doc(SHADOW, version=9, hidden=True)
    store.put(_doc(NS), chunks=3)
    store.put(hidden, chunks=2)
    if read == "unreadable":
        with pytest.raises(LabelStateUnavailable) as refused:
            await _delete(op)
        detail = refused.value.to_detail()
        assert (refused.value.status_code, detail["reason"]) == (503, "label_state_unavailable")
        assert store.live(NS) and store.records == []
        assert store.chunks == {(NS, URI): 3, (SHADOW, URI): 2}
    else:
        assert await _delete(op) == alone
        assert (store.sent, store.records) == (sent, records)
        assert not store.live(NS) and store.rows[(SHADOW, URI)] == hidden
    assert ("labels.sets_by_id", SHADOW) in store.private
    assert ("labels.sets_by_id", SHADOW) not in store.sent


@pytest.mark.parametrize("op", OPS)
async def test_a_served_tombstone_beside_a_hidden_shadow_document_is_the_tombstones_delete(
    store: Store, op: str
) -> None:
    """The target holds a deleted document the caller is served, with leftover chunks,
    and the shadow a live one the caller is not served. Fails when the hidden document
    changes the call: the answer, its counted statements and its records equal those of
    the tombstone alone, whose leftovers go, and the hidden document stays with its
    chunks."""
    store.put(_doc(NS, deleted=True), chunks=2)
    alone = await _delete(op)
    sent, records = list(store.sent), list(store.records)
    assert alone.chunks == 2 and store.chunks[(NS, URI)] == 0
    store.clear()
    hidden = _doc(SHADOW, version=9, hidden=True)
    store.put(_doc(NS, deleted=True), chunks=2)
    store.put(hidden, chunks=4)
    assert await _delete(op) == alone
    assert (store.sent, store.records) == (sent, records)
    assert store.rows[(SHADOW, URI)] == hidden
    assert store.chunks == {(NS, URI): 0, (SHADOW, URI): 4}


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("served", [NS, SHADOW], ids=["target served", "shadow served"])
async def test_a_publication_owed_on_the_served_commit_still_supersedes_the_older_copy(
    store: Store, op: str, served: str
) -> None:
    """The served document's commit lands with its publication still owed (503
    `PUBLICATION_PENDING`, committed). Fails when the older copy under the other name that
    the caller is not served stays: the served document is gone, the caller is told not
    to repeat the call, and a later delete by a caller served a tombstone there removes no
    copy, so its readers would be served the stale version. Its counted statements and
    records are those of the call without the copy."""
    other = SHADOW if served == NS else NS
    store.fail[(served, URI)] = PublicationPending()
    store.put(_doc(served, version=9), chunks=3)
    with pytest.raises(PublicationPending):
        await _delete(op)
    sent, records = list(store.sent), list(store.records)
    store.clear()
    store.put(_doc(served, version=9), chunks=3)
    store.put(_doc(other, 5, hidden=True), chunks=2)
    with pytest.raises(PublicationPending):
        await _delete(op)
    assert (store.sent, store.records) == (sent, records)
    assert not store.live(served) and not store.live(other)
    assert store.chunks == {(served, URI): 0, (other, URI): 0}
    assert ("documents.insert", other) in store.private


async def test_a_refused_namespace_pass_leaves_none_of_the_shadow_passs_superseded_copies(
    store: Store,
) -> None:
    """A bulk delete served URI's document from the shadow, beside an older target copy
    the caller is not served, and another address's from the target, whose commit a hold
    placed since the check refuses. Fails when the copy stays: the shadow's commit went
    first and deleted the served document, so the copy would be served to its readers, and
    no later delete by a caller served none there removes it. The refused address stays."""
    other = URIS[1]
    store.put(_doc(SHADOW, version=9), chunks=3)
    store.put(_doc(NS, 5, hidden=True), chunks=2)
    store.put(_doc(NS, uri=other), chunks=1)
    store.fail[(NS, other)] = LegalHoldError("held", namespace=NS)
    with pytest.raises(LegalHoldError):
        await _delete("knowledge.bulk_delete", uris=(URI, other))
    assert not store.live(SHADOW) and not store.live(NS)
    assert store.live(NS, other) and store.chunks[(NS, other)] == 1


async def test_counted_work_after_the_shadow_passs_copies_is_that_of_a_world_without_them(
    store: Store,
) -> None:
    """A bulk delete served URI's document from the shadow, beside an older target copy
    the caller is not served, and another address's from the target: the copy goes after
    the shadow's commit, before the namespace's counted pass. Fails when that pass sends
    other counted statements than in a world without the copy, such as a read it skips
    because the copy's effects warmed a memo of the request (`request_work.memos_apart`
    keeps theirs apart), or when the answer or the records differ."""
    other = URIS[1]

    def world(copy: bool) -> None:
        store.put(_doc(SHADOW, version=9), chunks=3)
        store.put(_doc(NS, 9, uri=other), chunks=1)
        if copy:
            store.put(_doc(NS, 5, hidden=True), chunks=2)

    world(copy=False)
    alone = await _delete("knowledge.bulk_delete", uris=(URI, other))
    sent, records = list(store.sent), list(store.records)
    store.clear()
    world(copy=True)
    assert await _delete("knowledge.bulk_delete", uris=(URI, other)) == alone
    assert (store.sent, store.records) == (sent, records)
    assert ("effects.links", NS) in store.sent and ("effects.links", NS) in store.private
    assert not store.live(SHADOW) and not store.live(NS) and not store.live(NS, other)


async def test_superseded_copies_go_in_one_commit_per_name(store: Store) -> None:
    """A bulk delete of four addresses: three served from the target, each beside an older
    shadow copy the caller is not served, one of them under a held source, and one served
    from the shadow beside an older target copy. Fails when the copies go one commit each,
    which would make the call's time grow with the hidden copies, or when the held one
    goes: the others go in one commit per name, and the held one stays."""
    for uri in URIS[:3]:
        store.put(_doc(NS, 9, uri=uri), chunks=3)
        tags = ("source:wiki",) if uri == URIS[2] else ()
        store.put(_doc(SHADOW, 5, *tags, hidden=True, uri=uri), chunks=2)
    store.put(_doc(SHADOW, 9, uri=URIS[3]), chunks=3)
    store.put(_doc(NS, 5, hidden=True, uri=URIS[3]), chunks=2)
    store.held = {"wiki"}
    await _delete("knowledge.bulk_delete", uris=tuple(URIS))
    inserts = [ns for statement, ns in store.private if statement == "documents.insert"]
    assert sorted(inserts) == sorted([NS, SHADOW])
    gone = [(SHADOW, URIS[0]), (SHADOW, URIS[1]), (NS, URIS[3])]
    assert all(not store.live(ns, uri) and store.chunks[(ns, uri)] == 0 for ns, uri in gone)
    assert store.live(SHADOW, URIS[2]) and store.chunks[(SHADOW, URIS[2])] == 2


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("sets", ["loaded", "read by id", "unreadable"])
async def test_a_caller_who_reads_no_shadow_set_still_supersedes_a_hidden_shadow_copy(
    store: Store, monkeypatch: pytest.MonkeyPatch, op: str, sets: str
) -> None:
    """The caller reads no label set of the shadow, which holds an older copy of the
    target's served document. Fails when the call leaves the copy, counts the shadow's
    read, or differs from the delete of the served document alone. When the shadow's
    loaded sets lack the copy's, it is read by its id, uncounted; when that read fails,
    the call answers 503 `label_state_unavailable` with nothing deleted or recorded."""
    store.shadows = ()
    if sets != "loaded":
        store.loaded = frozenset()

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        store.send("labels.sets_by_id", shadow)
        if sets == "unreadable":
            raise RuntimeError("store unavailable")
        return {}

    monkeypatch.setattr(namespace_labels, "sets_by_id", sets_by_id)
    store.put(_doc(NS, version=9), chunks=3)
    alone = await _delete(op)
    sent, records = list(store.sent), list(store.records)
    store.clear()
    store.put(_doc(NS, version=9), chunks=3)
    store.put(_doc(SHADOW, version=5), chunks=2)
    if sets == "unreadable":
        with pytest.raises(LabelStateUnavailable) as refused:
            await _delete(op)
        assert refused.value.to_detail()["reason"] == "label_state_unavailable"
        assert store.live(NS) and store.live(SHADOW) and store.records == []
    else:
        assert await _delete(op) == alone
        assert (store.sent, store.records) == (sent, records)
        assert not store.live(NS) and not store.live(SHADOW)
        assert store.chunks == {(NS, URI): 0, (SHADOW, URI): 0}
    assert ("documents.get", SHADOW) in store.private
    assert ("documents.get", SHADOW) not in store.sent
    assert (("labels.sets_by_id", SHADOW) in store.private) == (sets != "loaded")
