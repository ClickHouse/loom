"""A bulk document write decides over each document as its caller is served it. A
`knowledge.bulk_add` entry over a head under a removal its caller does not hold settles,
is judged, inherits and answers as over no document, before its claims and under them,
and that head goes under the claim before the entry's row lands above it, its revision
numbered past it. `knowledge.bulk_delete` deletes the document its caller is served where
it is stored, the target's derived shadow included, and answers a document its caller is
not served as a missing one, judging, deleting and counting none of it; the internal
callers that delete whatever a reader may see still delete it. The documents live in
memory (`document_store_fake` for the writes, a namespace-keyed shelf for the deletes)
under a label scope that hides a removal entry or serves the shadow's label set."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

from server.core import governance_journal, label_scope, naming
from server.core.errors import DocumentLockedError
from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput, KnowledgeBulkDeleteInput
from server.knowledge.api.ops_knowledge import knowledge_bulk_delete
from server.knowledge.app import document_effects, document_rules, legal_holds
from server.knowledge.app import writes as kh
from server.knowledge.domain.review_rules import review_rules_of
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.memory.app import labels as write_labels
from tests.unit.document_store_fake import DocumentWrites
from tests.unit.source_claims_fake import claims as claims  # the fixture

ORG, NS = "o", "n"
SHADOW = naming.shadow_of(NS)
URI, OTHER = "docs://plan.md", "docs://other.md"
LABELLED = 7  # the shadow's label set
REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold
AGENT = "sa:writer"
PERSON = "human:ada@example.com"
SET_AT = datetime(2030, 1, 1)


def _lacks_the_removal(monkeypatch: pytest.MonkeyPatch, *, shadow_served: bool = False) -> None:
    """The caller's label scope of the target leaves out a row carrying REMOVAL, and reads
    the shadow's label set LABELLED when `shadow_served`. Its loader read the shadow's
    sets, so no head's set is read by its id."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets,
            shadows={SHADOW: (LABELLED,)} if shadow_served else {},
            unheld={NS: (REMOVAL,)},
            loaded={SHADOW: frozenset({LABELLED})},
        )

    monkeypatch.setattr(label_scope, "_loader", loader)


def _rules(monkeypatch: pytest.MonkeyPatch) -> None:
    """The review reads no protected prefix and no Agent drafts setting."""

    async def rules_for_many(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        return {ns: review_rules_of([], "off") for ns in namespaces}

    monkeypatch.setattr(document_rules, "rules_for_many", rules_for_many)


# -- knowledge.bulk_add -------------------------------------------------------------------


def _bulk(*uris: str, expected: int | None = None, replace: bool = False) -> Any:
    entries = [
        {"source_uri": u, "content": "the same text", "title": "T", "expected_revision": expected}
        for u in uris
    ]
    body = KnowledgeBulkAddInput.model_validate(
        {"org": ORG, "namespace": NS, "entries": entries, "replace": replace}
    )
    return asyncio.run(kh.handle_knowledge_bulk_add(body))


def _removing(monkeypatch: pytest.MonkeyPatch, store: DocumentWrites) -> list[DocumentRow]:
    """Each document removed unserved, tombstoned as `_remove_unserved` leaves it."""
    removed: list[DocumentRow] = []

    async def remove_unserved(org: str, doc: DocumentRow) -> None:
        removed.append(doc)
        gone = {"version": doc.version + 1, "superseded_at": SET_AT}
        store.documents[doc.source_uri] = doc.model_copy(update=gone)

    monkeypatch.setattr(kh, "_remove_unserved", remove_unserved)
    return removed


def _hide(store: DocumentWrites, **more: Any) -> DocumentRow:
    """The document at URI carries REMOVAL, a protection-free setting of its own and
    another writer's authorship."""
    held = store.documents[URI]
    hidden = held.model_copy(
        update={
            "reach_removed": [REMOVAL],
            "auto_anchors_off": 1,
            "actor": "human:bo@example.com",
            "user_id": "bo",
            "ingested_at": SET_AT,
            **more,
        }
    )
    store.documents[URI] = hidden
    return hidden


# The row columns that name the address, its version or its document.
_ADDRESS = {"source_uri", "doc_id", "version", "revision"}


@pytest.mark.parametrize(
    ("expected", "replace", "protected"),
    [
        (None, False, False),
        (0, False, False),
        (5, False, False),
        (None, True, False),
        (None, False, True),
    ],
    ids=["unguarded", "create-only", "stale", "replace", "protected"],
)
def test_a_bulk_entry_over_a_head_its_caller_is_not_served_answers_as_over_none(
    monkeypatch: pytest.MonkeyPatch, expected: int | None, replace: bool, protected: bool
) -> None:
    """Fails when an entry over a head under a removal its caller does not hold settles
    against, is judged over, inherits from or answers with that head: its outcome differs
    from the same entry's at an empty address (a `conflict` naming the head's revision,
    `unchanged` for the head's own text under `replace`, a refusal for an agent's write
    of a protected head), or its row keeps the head's author, time or settings. A write
    that stores goes over the head once it is removed unserved, its revision numbered past
    it; one that stores nothing leaves the head."""
    store = DocumentWrites(monkeypatch)
    _bulk(URI)
    if protected:
        _rules(monkeypatch)
        monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
    hidden = _hide(store, **({"protected_by": PERSON, "protected_at": SET_AT} if protected else {}))
    removed = _removing(monkeypatch, store)
    _lacks_the_removal(monkeypatch)
    out = _bulk(URI, OTHER, expected=expected, replace=replace)
    over_hidden, first = out.outcomes or []
    assert over_hidden.model_dump(exclude={"source_uri", "revision"}) == first.model_dump(
        exclude={"source_uri", "revision"}
    )
    if not first.written:  # a conflict, as at an empty address: the head stays
        assert (over_hidden.outcome, over_hidden.revision) == ("conflict", 0)
        assert (removed, store.documents[URI]) == ([], hidden)
        return
    assert (over_hidden.outcome, over_hidden.revision) == ("published", hidden.revision + 1)
    assert [w.source_uri for w in out.written] == [URI, OTHER] and out.unchanged == []
    assert [d.version for d in removed] == [hidden.version]
    stored = store.documents[URI]
    assert stored.model_dump(exclude=_ADDRESS) == store.documents[OTHER].model_dump(
        exclude=_ADDRESS
    )
    assert (stored.reach_removed, stored.auto_anchors_off) == ([], 0)


@pytest.mark.parametrize("expected", [None, 1], ids=["unguarded", "guarded"])
def test_a_head_its_caller_is_not_served_found_under_the_claims_is_written_over_as_none(
    monkeypatch: pytest.MonkeyPatch, expected: int | None
) -> None:
    """Another writer stores a head under a removal the caller does not hold while the
    batch embeds. Fails when the entry settles against that head (a guarded entry's
    conflict naming its revision) or lands over it without removing it: a guarded entry
    answers the conflict an empty address would, an unguarded one removes the head
    unserved and lands above it."""
    store = DocumentWrites(monkeypatch)
    _bulk(URI)
    removed = _removing(monkeypatch, store)
    _lacks_the_removal(monkeypatch)
    embed_many = store.embedder.embed_many
    landed: list[DocumentRow] = []

    async def another_write_lands(texts: list[str]) -> list[list[float]]:
        if not landed:  # once the batch read its sources, before its claims
            held = store.documents[URI]
            moved = {"version": held.version + 100, "revision": 2, "reach_removed": [REMOVAL]}
            store.documents[URI] = held.model_copy(update=moved)
            landed.append(store.documents[URI])
        return await embed_many(texts)

    store.embedder.embed_many = another_write_lands  # type: ignore[method-assign]
    entries = [
        {"source_uri": URI, "content": "new text", "title": "T", "expected_revision": expected}
    ]
    out = asyncio.run(
        kh.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": entries})
        )
    )
    [o] = out.outcomes or []
    if expected is not None:
        assert (o.outcome, o.revision, o.conflict) == ("conflict", 0, True)
        assert o.current is not None and (o.current.revision, o.current.content_sha256) == (0, "")
        assert (removed, store.documents[URI]) == ([], landed[0])
        return
    assert (o.outcome, o.revision) == ("published", 3)
    assert removed == landed
    assert store.documents[URI].reach_removed == [] and store.documents[URI].content == "new text"


# -- knowledge.bulk_delete ----------------------------------------------------------------


def _doc(namespace: str, uri: str, *, removed: str = "", protected_by: str = "") -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=uri,
        doc_id="11111111-1111-1111-1111-111111111111",
        title="Plan",
        content="text",
        tags=["source:wiki"] if namespace == SHADOW else [],
        version=5,
        revision=1,
        ingested_at=SET_AT,
        label_set_id=LABELLED if namespace == SHADOW else 0,
        reach_removed=[removed] if removed else [],
        protected_by=protected_by,
        protected_at=SET_AT if protected_by else None,
    )


@dataclass
class Shelf:
    """Documents and their live chunk counts by (namespace, source_uri)."""

    rows: dict[tuple[str, str], DocumentRow] = field(default_factory=dict)
    chunks: dict[tuple[str, str], int] = field(default_factory=dict)
    # Each hold check: the namespace, whether it read through a label scope, the names.
    checked: list[tuple[str, bool, Any]] = field(default_factory=list)
    forgotten: list[tuple[str, dict[str, int]]] = field(default_factory=list)
    effects: list[tuple[str, str]] = field(default_factory=list)

    def put(self, doc: DocumentRow, chunks: int = 0) -> None:
        self.rows[(doc.namespace, doc.source_uri)] = doc
        self.chunks[(doc.namespace, doc.source_uri)] = chunks

    def live(self, namespace: str, uri: str) -> bool:
        row = self.rows.get((namespace, uri))
        return row is not None and row.superseded_at is None


@pytest.fixture
def shelf(monkeypatch: pytest.MonkeyPatch) -> Shelf:
    s = Shelf()

    async def get_many_by_uris(
        org: str, namespace: str, uris: list[str], *, include_superseded: bool = False, **_: Any
    ) -> list[DocumentRow]:
        found = [s.rows[(namespace, u)] for u in uris if (namespace, u) in s.rows]
        return [d for d in found if include_superseded or d.superseded_at is None]

    async def insert_many(rows: list[Any], *, retire_older: Any = (), **_: Any) -> int:
        assert len({r["namespace"] for r in rows}) == 1, "one namespace's rows a call"
        for r in rows:
            key = (r["namespace"], r["source_uri"])
            s.rows[key] = DocumentRow(**r)
            if r["source_uri"] in retire_older:
                s.chunks[key] = 0
        return len(rows)

    async def count_active_by_uri(
        org: str, namespace: str, uris: list[str], *, before_version: int | None = None
    ) -> dict[str, int]:
        return {u: n for u in uris if (n := s.chunks.get((namespace, u), 0))}

    async def forget_published(org: str, namespace: str, retired: dict[str, int]) -> None:
        s.forgotten.append((namespace, dict(retired)))

    async def after_delete_many(contexts: list[Any]) -> None:
        s.effects.extend((c.namespace, c.source_uri) for c in contexts)

    @asynccontextmanager
    async def removal(path: str, *, namespace: str, **_: Any) -> Any:
        assert namespace == NS, "filed under the target"
        yield []

    async def assert_not_held(org: str, namespace: str, uris: list[str], **kw: Any) -> None:
        s.checked.append((namespace, kw.get("scope") is not None, kw.get("prior_names")))

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()

    monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    monkeypatch.setattr(knowledge_repo, "count_active_by_uri", count_active_by_uri)
    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    monkeypatch.setattr(document_effects, "after_delete_many", after_delete_many)
    monkeypatch.setattr(governance_journal, "removal", removal)
    monkeypatch.setattr(legal_holds, "assert_not_held", assert_not_held)
    monkeypatch.setattr(write_labels, "items_of_set", no_items)
    monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
    _rules(monkeypatch)
    return s


def _bulk_delete(*uris: str) -> Any:
    """knowledge.bulk_delete as the op's handler runs it."""
    body = KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=list(uris))
    assert knowledge_bulk_delete.handler is kh.handle_knowledge_bulk_delete_op
    return asyncio.run(kh.handle_knowledge_bulk_delete_op(body))


def _counts(out: Any) -> dict[str, int]:
    return {d.source_uri: d.chunks_tombstoned for d in out.deleted}


def test_a_bulk_delete_deletes_a_served_shadow_document_where_it_is_stored(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bulk delete reads the named namespace alone: the shadow document its
    caller is served stays live and counts nothing, while a delete of it alone deletes it.
    The target's holds are checked through the caller's label scope, and again on the
    served shadow document's own source tags."""
    shelf.put(_doc(SHADOW, URI), chunks=2)
    shelf.put(_doc(NS, OTHER), chunks=3)
    _lacks_the_removal(monkeypatch, shadow_served=True)
    out = _bulk_delete(URI, OTHER)
    assert (_counts(out), out.total_chunks_tombstoned) == ({URI: 2, OTHER: 3}, 5)
    assert not shelf.live(SHADOW, URI) and not shelf.live(NS, OTHER)
    assert sorted(shelf.effects) == [(NS, OTHER), (SHADOW, URI)]
    assert shelf.checked == [(NS, True, None), (NS, True, {URI: frozenset({"wiki"})})]


@pytest.mark.parametrize("protected", [False, True], ids=["plain", "protected"])
def test_a_bulk_delete_answers_a_document_its_caller_is_not_served_as_a_missing_one(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, protected: bool
) -> None:
    """Fails when a bulk delete judges, deletes or counts a target document under a
    removal its caller does not hold: an agent's call is refused 423 naming a protected
    one, or the answer counts its chunks, where an empty address answers none. The
    document stays with its chunks, and the internal path that deletes whatever a reader
    may see (`handle_knowledge_bulk_delete`) still deletes it."""
    _lacks_the_removal(monkeypatch)
    missing = _bulk_delete(URI)
    shelf.put(_doc(NS, URI, removed=REMOVAL, protected_by=PERSON if protected else ""), chunks=3)
    hidden = _bulk_delete(URI)
    assert hidden.model_dump_json() == missing.model_dump_json()
    assert shelf.live(NS, URI) and shelf.chunks[(NS, URI)] == 3
    assert shelf.effects == [] and all(URI not in held for _, held in shelf.forgotten)
    body = KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=[URI])
    if protected:  # the internal path judges what it deletes as its route
        with pytest.raises(DocumentLockedError):
            asyncio.run(kh.handle_knowledge_bulk_delete(body))
        return
    out = asyncio.run(kh.handle_knowledge_bulk_delete(body))
    assert _counts(out) == {URI: 3} and not shelf.live(NS, URI)
