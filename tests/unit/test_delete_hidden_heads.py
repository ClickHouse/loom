"""`knowledge.delete` and `knowledge.bulk_delete` remove what their caller is served at an
address, and nothing else: the document its label scope serves, where it is stored, and
an older one under the other name that the scope admits, which reads would serve next. A
document the caller is not served, live or deleted, under either name, stays as it is. An
address where the caller is served none answers as a missing one, with a missing one's
statements and governance records, and a hidden document beside a served one adds nothing
to the call. Both ops run end to end over one store in memory, keyed by namespace and
address, that records each statement they send."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import governance_journal, label_scope, naming, pg
from server.core.errors import DocumentLockedError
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
LABELLED = 7  # the shadow's label set the caller reads
UNREAD = LABELLED + 1  # a label set of the shadow the caller does not read
REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold
PERSON = "human:ada@example.com"
SET_AT = datetime(2030, 1, 1)
OPS = ["knowledge.delete", "knowledge.bulk_delete"]


def _doc(
    namespace: str,
    version: int = 5,
    *,
    hidden: bool = False,
    deleted: bool = False,
    protected: bool = False,
) -> DocumentRow:
    """A document at URI: under the shadow it carries LABELLED, or UNREAD when `hidden`;
    under the target, REMOVAL when `hidden`. A tombstone when `deleted`; a person
    protected it when `protected`."""
    shadow = namespace == SHADOW
    return DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=URI,
        doc_id="11111111-1111-1111-1111-111111111111",
        title="Plan",
        content="text",
        tags=[],
        version=version,
        revision=1,
        ingested_at=SET_AT,
        label_set_id=(UNREAD if hidden else LABELLED) if shadow else 0,
        reach_removed=[REMOVAL] if hidden and not shadow else [],
        superseded_at=SET_AT if deleted else None,
        protected_by=PERSON if protected else "",
        protected_at=SET_AT if protected else None,
    )


@dataclass
class Store:
    """Documents and their live chunk counts by (namespace, source_uri), with each
    statement sent and each governance record opened, in order."""

    rows: dict[tuple[str, str], DocumentRow] = field(default_factory=dict)
    chunks: dict[tuple[str, str], int] = field(default_factory=dict)
    sent: list[tuple[str, str]] = field(default_factory=list)  # statement, namespace
    records: list[tuple[str, str]] = field(default_factory=list)  # path, namespace

    def put(self, doc: DocumentRow, chunks: int = 0) -> None:
        self.rows[(doc.namespace, doc.source_uri)] = doc
        self.chunks[(doc.namespace, doc.source_uri)] = chunks

    def live(self, namespace: str) -> bool:
        row = self.rows.get((namespace, URI))
        return row is not None and row.superseded_at is None

    def clear(self) -> None:
        self.rows.clear()
        self.chunks.clear()
        self.sent.clear()
        self.records.clear()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()

    async def get_one(
        org: str, namespace: str, uri: str, *, include_superseded: bool = False, **_: Any
    ) -> DocumentRow | None:
        s.sent.append(("documents.get_one", namespace))
        row = s.rows.get((namespace, uri))
        if row is None or (row.superseded_at is not None and not include_superseded):
            return None
        return row

    async def get_many_by_uris(
        org: str, namespace: str, uris: list[str], *, include_superseded: bool = False, **_: Any
    ) -> list[DocumentRow]:
        s.sent.append(("documents.get_many", namespace))
        found = [s.rows[(namespace, u)] for u in uris if (namespace, u) in s.rows]
        return [d for d in found if include_superseded or d.superseded_at is None]

    def land(rows: list[dict[str, Any]], retire_older: Any) -> None:
        s.sent.append(("documents.insert", rows[0]["namespace"]))
        for r in rows:
            key = (r["namespace"], r["source_uri"])
            s.rows[key] = DocumentRow(**r)
            if retire_older is True or r["source_uri"] in (retire_older or ()):
                s.chunks[key] = 0

    async def insert_one(row: dict[str, Any], *, retire_older: bool = False, **_: Any) -> None:
        land([row], retire_older)

    async def insert_many(rows: list[dict[str, Any]], *, retire_older: Any = (), **_: Any) -> int:
        land(rows, retire_older)
        return len(rows)

    async def count_active_for_doc(org: str, namespace: str, uri: str) -> int:
        s.sent.append(("chunks.count", namespace))
        return s.chunks.get((namespace, uri), 0)

    async def count_active_by_uri(
        org: str, namespace: str, uris: list[str], **_: Any
    ) -> dict[str, int]:
        s.sent.append(("chunks.count", namespace))
        return {u: n for u in uris if (n := s.chunks.get((namespace, u), 0))}

    async def mark_doc_superseded(org: str, namespace: str, uri: str, **_: Any) -> None:
        s.sent.append(("chunks.retire", namespace))
        s.chunks[(namespace, uri)] = 0

    async def forget_published(org: str, namespace: str, through: dict[str, int]) -> None:
        if through:  # as the store's: no catalog read for none
            s.sent.append(("datasets.forget", namespace))

    async def after_delete(ctx: Any) -> Any:
        s.sent.append(("effects", ctx.namespace))
        return SimpleNamespace(marks_cleared=[])

    async def after_delete_many(ctxs: list[Any]) -> list[Any]:
        s.sent.append(("effects", ctxs[0].namespace))
        return [SimpleNamespace(marks_cleared=[]) for _ in ctxs]

    @asynccontextmanager
    async def removal(path: str, *, namespace: str, **_: Any) -> Any:
        s.records.append((path, namespace))
        yield []

    async def assert_not_held(org: str, namespace: str, uris: list[str], **kw: Any) -> None:
        assert kw.get("scope") is not None, "the head is read through the label scope"
        s.sent.append(("holds.check", namespace))

    async def held_set(org: str, namespace: str) -> Any:
        s.sent.append(("holds.read", namespace))
        return SimpleNamespace(covers=lambda names, uri: ())

    async def unpublished_head(org: str, namespace: str, read: dict[str, int]) -> str | None:
        s.sent.append(("heads.check", namespace))  # one statement under the Postgres authority
        return None

    async def rules_for_many(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        return {ns: review_rules_of([], "off") for ns in namespaces}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        """The caller reads the shadow's LABELLED, not UNREAD, and lacks REMOVAL. The
        loader read the shadow's sets, so no head's set is read by its id."""
        return label_scope.LabelScope(
            targets=targets,
            shadows={SHADOW: (LABELLED,)},
            unheld={NS: (REMOVAL,)},
            loaded={SHADOW: frozenset({LABELLED, UNREAD})},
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


async def _delete(op: str) -> tuple[str, int]:
    """`op`'s answer for URI over the wire, and the chunks it counts there."""
    if op == "knowledge.delete":
        one = KnowledgeDeleteInput(org=ORG, namespace=NS, source_uri=URI)
        out = await kh.handle_knowledge_delete(one)
        return out.model_dump_json(), out.chunks_tombstoned
    many = KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=[URI])
    answer = await kh.handle_knowledge_bulk_delete_op(many)
    return answer.model_dump_json(), answer.deleted[0].chunks_tombstoned


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("stored", [NS, SHADOW], ids=["target", "shadow"])
async def test_a_served_document_alone_is_deleted_where_it_is_stored(
    store: Store, op: str, stored: str
) -> None:
    store.put(_doc(stored), chunks=3)
    _, chunks = await _delete(op)
    assert chunks == 3 and not store.live(stored) and store.chunks[(stored, URI)] == 0
    assert store.records == [(op, NS)]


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
    chunks, or sends a statement or opens a governance record that a call at an empty
    address does not: each would depend on a row the caller cannot read. The answer is
    the empty address's, byte for byte."""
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
async def test_a_hidden_document_under_the_other_name_stays_beside_the_served_one(
    store: Store, op: str, served: str
) -> None:
    """Fails when the call removes the document under the other name that its caller is
    not served, or sends a statement or opens a record for it: only the served document
    goes, and the call is the one a delete of that document alone makes."""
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
async def test_an_older_document_its_caller_reads_under_the_other_name_goes_too(
    store: Store, op: str, served: str
) -> None:
    """The address holds a document under each name, and the caller's labels admit both:
    reads serve the newer one, and the older one once the newer one is gone. Fails when
    the call leaves the older one, which the caller is then served. The answer counts the
    served document's chunks."""
    other = SHADOW if served == NS else NS
    store.put(_doc(served, version=9), chunks=3)
    store.put(_doc(other, version=5), chunks=2)
    _, chunks = await _delete(op)
    assert chunks == 3 and not store.live(served) and not store.live(other)
    assert store.chunks == {(served, URI): 0, (other, URI): 0}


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
