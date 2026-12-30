"""A document address has one current document across a namespace and its derived shadow:
a delete acts on the document its caller is served, judged by the target's rules wherever
it is stored, and removes the one under the other name once a document the caller is
served there is judged too; it answers a caller served none as for a missing document, and
keeps a document a legal hold covers without saying so. A write stored apart from a
document it replaces is judged as a write over it, and a published write removes an older
document under the other name and keeps a newer one. A write over a document its caller
is not served removes that document first, and stores nothing when the removal is refused;
one a hold keeps refuses it as a hidden kept version does, and a write over one sends the
statements a write at an empty address sends, whatever tags it carries. A read is served
the newest document its scope admits under either name, a capped shadow's included. The
documents live in a dict read through `documents.get_one`, under a label scope that
serves or hides the shadow's label set; `knowledge.delete`'s own steps and the review
verdicts run as written."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.errors import (
    AuthInsufficientError,
    DocumentLockedError,
    HoldsUnreadableError,
    LegalHoldError,
    LoomServerError,
)
from server.knowledge.api.models_knowledge import (
    KnowledgeDeleteInput,
    KnowledgeDeleteOutput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import document_rules, legal_holds, source_claims, writes
from server.knowledge.domain.legal_holds import Hold, HoldsUnreadable, Target, unreadable_message
from server.knowledge.domain.review_rules import review_rules_of
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import legal_holds as holds_store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import DocumentErased, HeadMoved, HeadUnpublished
from server.memory.app import labels as write_labels
from tests.unit.source_claims_fake import claims as claims  # the fixture

# The hold check and the delete of a found document as written, before a fixture
# replaces them.
_ASSERT_NOT_HELD = legal_holds.assert_not_held
_DELETE_FOUND = writes._delete_found

ORG, NS, URI = "acme", "c", "docs://plan.md"
SHADOW = naming.shadow_of(NS)
LABELLED = 7  # the shadow's label set
AGENT = "sa:writer"  # an agent: no person's actor
PERSON = "human:ada@example.com"
SET_AT = datetime(2030, 1, 1)


def _doc(
    namespace: str, version: int, *tags: str, protected_by: str = "", removed: str = ""
) -> DocumentRow:
    """A live document at URI; `removed`, a removal entry it carries (`reach_removed`)."""
    return DocumentRow(
        org=ORG,
        namespace=namespace,
        source_uri=URI,
        doc_id="11111111-1111-1111-1111-111111111111",
        title="Plan",
        content="text",
        tags=list(tags),
        version=version,
        revision=version,
        ingested_at=SET_AT,
        label_set_id=LABELLED if namespace == SHADOW else 0,
        protected_by=protected_by,
        protected_at=SET_AT if protected_by else None,
        reach_removed=[removed] if removed else [],
    )


@dataclass
class World:
    live: dict[str, DocumentRow] = field(default_factory=dict)  # namespace -> live document
    acted: list[str] = field(default_factory=list)  # where a document went, in order
    addressed: set[str] = field(default_factory=set)  # the namespaces the inputs named
    checked: list[tuple[str, Any]] = field(default_factory=list)  # hold checks: name, tags
    filed: list[str] = field(default_factory=list)  # the namespaces removals are filed under
    chunks: dict[str, int] = field(default_factory=dict)  # orphan chunks, by namespace
    held_sources: set[str] = field(default_factory=set)  # sources a hold of `c` covers
    prefixes: dict[str, list[str]] = field(default_factory=dict)  # protected, by namespace
    review: str = "off"  # the target's Agent drafts setting
    rules_read: list[set[str]] = field(default_factory=list)

    def put(self, doc: DocumentRow) -> None:
        self.live[doc.namespace] = doc


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def get_one(org: str, namespace: str, uri: str, **_: Any) -> DocumentRow | None:
        return w.live.get(namespace) if uri == URI else None

    async def delete_found(
        input: KnowledgeDeleteInput, namespace: str, doc: DocumentRow | None, active: int, *_: Any
    ) -> KnowledgeDeleteOutput:
        w.addressed.add(input.namespace)
        if doc is None:  # a source with no document: its orphan chunks go
            w.chunks.pop(namespace, None)
            w.acted.append(f"orphans of {namespace}")
            return writes._delete_answer(None, deleted=active > 0, chunks=active)
        assert doc.namespace == namespace
        w.live.pop(namespace)
        w.acted.append(namespace)
        return writes._delete_answer(doc, deleted=True, chunks=0)

    async def chunks(org: str, namespace: str, uri: str) -> int:
        return 0 if namespace in w.live else w.chunks.get(namespace, 0)

    @asynccontextmanager
    async def removal(path: str, *, namespace: str, **_: Any) -> Any:
        w.filed.append(namespace)
        yield []

    async def assert_not_held(org: str, namespace: str, uris: list[str], **kw: Any) -> None:
        assert kw.get("scope") is not None, "the head is read through the label scope"
        w.checked.append((namespace, kw.get("prior_names")))

    async def held_set(org: str, namespace: str) -> Any:
        assert namespace == NS, "the target's holds cover both names"
        return SimpleNamespace(covers=lambda names, uri: tuple(1 for _ in w.held_sources & names))

    async def rules_for_many(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        w.rules_read.append(set(namespaces))
        stored = {
            ns: [{"prefix": p, "set_by": PERSON, "set_at": SET_AT} for p in w.prefixes.get(ns, [])]
            for ns in namespaces
        }
        return {ns: review_rules_of(stored[ns], w.review if ns == NS else "off") for ns in stored}

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(writes, "_delete_found", delete_found)
    monkeypatch.setattr(writes.governance_journal, "removal", removal)
    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", chunks)
    monkeypatch.setattr(legal_holds, "assert_not_held", assert_not_held)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(document_rules, "rules_for_many", rules_for_many)
    monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()  # the shadow's label sets carry no item

    monkeypatch.setattr(write_labels, "items_of_set", no_items)
    return w


def _scope(monkeypatch: pytest.MonkeyPatch, *, served: bool, unheld: str = "") -> None:
    """The request reads the target, and the shadow's label set, which its loader read,
    when `served`; a target row carrying the removal entry `unheld` is one it does not
    read."""
    shadows = {SHADOW: (LABELLED,)} if served else {}
    loaded = {SHADOW: frozenset({LABELLED})}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        lapsed = {NS: (unheld,)} if unheld else {}
        return label_scope.LabelScope(
            targets=targets, shadows=shadows, unheld=lapsed, loaded=loaded
        )

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _delete(**fields: Any) -> KnowledgeDeleteOutput:
    return await writes.handle_knowledge_delete(
        KnowledgeDeleteInput(org=ORG, namespace=NS, source_uri=URI, **fields)
    )


async def test_a_delete_acts_on_the_served_shadow_document_and_removes_the_targets(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(NS, 1))
    world.put(_doc(SHADOW, 2, "source:wiki"))
    _scope(monkeypatch, served=True)
    out = await _delete()
    assert (out.deleted, world.acted, world.live) == (True, [SHADOW, NS], {})
    # The request keeps naming the target: only the store calls go to the shadow.
    assert world.addressed == {NS} and world.filed == [NS, NS]
    # The target's holds, before the claim and again on the served document's own tags.
    assert world.checked == [(NS, None), (NS, {URI: frozenset({"wiki"})})]


async def test_a_delete_served_the_target_document_removes_an_older_shadow_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(SHADOW, 1))
    world.put(_doc(NS, 2))
    _scope(monkeypatch, served=True)
    out = await _delete()
    assert (out.deleted, world.acted) == (True, [NS, SHADOW])
    # Again under the claim, on the source tags of the shadow document removed with it.
    assert world.checked == [(NS, None), (NS, {URI: frozenset()})]


async def test_a_delete_served_no_document_removes_the_hidden_one_as_for_a_missing_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer to a caller served no document tells a hidden one from none:
    both answers go through `knowledge.delete`'s own steps and must match byte for byte."""
    _scope(monkeypatch, served=False)
    missing = await _delete()
    world.put(_doc(SHADOW, 2))
    hidden = await _delete()
    assert hidden.model_dump_json() == missing.model_dump_json() and not hidden.deleted
    assert (world.acted, world.live) == ([SHADOW], {})


@pytest.mark.parametrize("orphans", [0, 3], ids=["no chunks", "orphan chunks"])
async def test_a_delete_served_no_document_retires_the_orphans_a_missing_one_would(
    world: World, monkeypatch: pytest.MonkeyPatch, orphans: int
) -> None:
    """Fails when a caller served no document skips the missing document's steps: the
    target's orphan chunks at the address stay, and the answer differs from the one for
    a missing document with those chunks."""
    _scope(monkeypatch, served=False)
    world.chunks[NS] = orphans
    missing = await _delete()
    world.chunks[NS] = orphans
    world.put(_doc(SHADOW, 2))
    world.acted.clear()
    hidden = await _delete()
    assert hidden.model_dump_json() == missing.model_dump_json()
    assert (hidden.deleted, hidden.chunks_tombstoned) == (orphans > 0, orphans)
    retired = [f"orphans of {NS}"] if orphans else []
    assert (world.acted, world.live) == ([SHADOW, *retired], {})


async def test_a_hidden_document_under_the_target_holds_its_chunks(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the chunks of a target document the caller is not served are counted as
    the address's orphans: the answer would count a document the caller cannot read."""
    _scope(monkeypatch, served=False, unheld="r9")
    missing = await _delete()
    world.put(_doc(NS, 2, removed="r9"))
    world.chunks[NS] = 3
    hidden = await _delete()
    assert hidden.model_dump_json() == missing.model_dump_json()
    assert (world.acted, world.live) == ([NS], {})


async def _failing_count(org: str, namespace: str, uri: str) -> int:
    """The chunk count of a store that fails under the shadow."""
    if namespace == SHADOW:
        raise RuntimeError("store unavailable")
    return 0


async def test_a_failure_removing_a_hidden_document_answers_as_for_a_missing_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a backend error while a delete served no document removes a hidden one
    reaches the caller: the error tells the caller the address holds a document it cannot
    read. The document stays for the next delete or write of the address."""
    _scope(monkeypatch, served=False)
    missing = await _delete()
    world.put(_doc(SHADOW, 2))
    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", _failing_count)
    hidden = await _delete()
    assert hidden.model_dump_json() == missing.model_dump_json()
    assert (world.acted, sorted(world.live)) == ([], [SHADOW])


async def _unreadable_holds(org: str, namespace: str) -> Any:
    raise HoldsUnreadable("store unavailable")


@pytest.mark.parametrize("served", [False, True], ids=["hidden", "served"])
@pytest.mark.parametrize(
    ("failure", "refusal"),
    [
        ("store", RuntimeError),
        ("holds unread", HoldsUnreadableError),
        ("held", LegalHoldError),
        ("held since", LegalHoldError),
        ("moved", HeadMoved),
    ],
)
async def test_a_document_left_under_the_other_name_fails_the_delete_only_when_served(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    served: bool,
    failure: str,
    refusal: type[Exception],
) -> None:
    """Fails when the other name's document that stays after the served one was deleted is
    answered wrongly: one the caller is not served must leave the delete's answer as it
    is, and one it is served must fail the call, since that document would still be
    served. It stays on a backend error, holds that cannot be read, a hold of the target
    its removal reads, one placed after that read (the store's refusal of its tombstone),
    or a head that moved since its read."""
    world.put(_doc(SHADOW, 1, "source:wiki"))
    world.put(_doc(NS, 2))
    _scope(monkeypatch, served=served)
    if failure == "store":
        monkeypatch.setattr(knowledge_repo, "count_active_for_doc", _failing_count)
    elif failure == "holds unread":
        monkeypatch.setattr(legal_holds, "held_set", _unreadable_holds)
    elif failure == "held":
        world.held_sources.add("wiki")
    else:  # the store refuses the shadow's tombstone
        found = writes._delete_found
        refused = HeadMoved(URI) if failure == "moved" else LegalHoldError("held", namespace=NS)

        async def refusing(input: KnowledgeDeleteInput, namespace: str, *args: Any) -> Any:
            if namespace == SHADOW:
                raise refused
            return await found(input, namespace, *args)

        monkeypatch.setattr(writes, "_delete_found", refusing)
    if served:
        with pytest.raises(refusal):
            await _delete()
    else:
        assert (await _delete()).deleted
    assert (world.acted, sorted(world.live)) == ([NS], [SHADOW])


@pytest.mark.parametrize("served", [False, True], ids=["hidden", "served"])
async def test_a_document_left_over_a_head_clickhouse_does_not_hold_names_the_reason_when_served(
    world: World, monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """Fails when the other name's document that stays over a head ClickHouse does not
    hold is answered wrongly once the served one was deleted. The store refuses its
    tombstone at the commit, and its removal as written (`_delete_found`) reads the head's
    version around a read of the row to choose the refusal: one the caller is served fails
    the call with 409 `reason: "head_unpublished"`, the served document deleted, and one
    it is not served leaves the delete's answer as it is."""
    world.put(_doc(SHADOW, 1, "source:wiki"))
    world.put(_doc(NS, 2))
    _scope(monkeypatch, served=served)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    deletes = writes._delete_found  # the fixture's, which deletes what it is given
    head = 5  # the shadow's head: above its row, at a version ClickHouse does not hold
    head_reads: list[str] = []

    async def delete_found(input: KnowledgeDeleteInput, namespace: str, *args: Any) -> Any:
        found = _DELETE_FOUND if namespace == SHADOW else deletes
        return await found(input, namespace, *args)

    async def insert_one(row: dict[str, Any], *, over: int, **_: Any) -> None:
        """The commit, which refuses a tombstone written over a row below the head."""
        assert (row["namespace"], row["superseded_at"] is None, over) == (SHADOW, False, 1)
        raise HeadMoved(URI)

    async def head_versions(org: str, namespace: str, uris: Any) -> dict[str, int]:
        assert (namespace, list(uris)) == (SHADOW, [URI])
        head_reads.append("version")
        return {URI: head}

    async def head_columns(
        org: str, namespace: str, uris: list[str], columns: Any, **_: Any
    ) -> dict[str, dict[str, Any]]:
        assert (namespace, uris) == (SHADOW, [URI])
        head_reads.append("row")
        return {URI: {"source_uri": URI, "version": 1, "superseded_at": None}}

    monkeypatch.setattr(writes, "_delete_found", delete_found)
    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    monkeypatch.setattr(documents_repo, "head_versions", head_versions)
    monkeypatch.setattr(documents_repo, "head_columns", head_columns)
    if served:
        with pytest.raises(HeadUnpublished) as refused:
            await _delete()
        detail = refused.value.to_detail()
        assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "head_unpublished")
        assert refused.value.source_uri == URI
    else:
        assert (await _delete()).deleted
    assert head_reads == ["version", "row", "version"]
    # The served document is deleted and the other name's stays, whoever is served it.
    assert (world.acted, sorted(world.live)) == ([NS], [SHADOW])


def _held(monkeypatch: pytest.MonkeyPatch, world: World, source: str) -> None:
    """The target's legal holds as written, one active hold on `source` covering every
    document that carries its tag, judged on the heads in `world` by a caller who does not
    administer the namespace."""
    hold = Hold(
        org=ORG,
        namespace=NS,
        hold_no=1,
        state="active",
        reason="",
        targets=(Target("source", source),),
        placed_by=PERSON,
        placed_at=SET_AT,
        updated_by=PERSON,
        updated_at=SET_AT,
        released_by="",
        released_at=None,
        erased_at=None,
        version=1,
    )

    async def active(org: str, namespace: str) -> list[Hold]:
        return [hold]

    async def heads(ch: Any, sql: str, params: dict[str, Any], *_: Any) -> list[Any]:
        """The head at URI under the namespace read, with its label columns when asked."""
        doc = world.live.get(params["ns"])
        if doc is None:
            return []
        row = {"source_uri": URI, "stags": doc.tags, "title": doc.title}
        if "label_set_id" in sql:
            row |= {"label_set_id": doc.label_set_id, "reach_removed": doc.reach_removed}
        return [row]

    async def not_admin(*_: Any) -> bool:
        return False

    monkeypatch.setattr(legal_holds, "assert_not_held", _ASSERT_NOT_HELD)
    monkeypatch.setattr(legal_holds, "_active_holds", active)
    monkeypatch.setattr(holds_store, "query_all_sliced", heads)
    monkeypatch.setattr(legal_holds.authz, "row_reach", not_admin)
    world.held_sources.add(source)


async def test_a_source_hold_on_a_hidden_target_head_does_not_refuse(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the holds are judged on the source tags of a target head the caller is
    not served: a delete of the served shadow document would be refused 423, which tells
    the caller the hidden head carries a held source. The served document's own tags, and
    the address, still refuse."""
    _held(monkeypatch, world, "wiki")
    _scope(monkeypatch, served=True, unheld="r9")
    world.put(_doc(NS, 1, "source:wiki", removed="r9"))
    world.put(_doc(SHADOW, 2))
    out = await _delete()
    # The hidden head stays, as the hold on its source keeps it, and is not named.
    assert (out.deleted, world.acted, list(world.live)) == (True, [SHADOW], [NS])

    world.put(_doc(SHADOW, 3, "source:wiki"))
    with pytest.raises(LegalHoldError):
        await _delete()
    assert sorted(world.live) == [NS, SHADOW]


async def test_a_held_shadow_document_removed_with_the_served_target_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the holds are judged on the served target head's tags alone: the hold on
    the source of the served shadow document removed with it keeps that document, the
    delete answers deleted=True, and the next read serves the held document."""
    _held(monkeypatch, world, "wiki")
    _scope(monkeypatch, served=True)
    world.put(_doc(SHADOW, 1, "source:wiki"))
    world.put(_doc(NS, 2, "source:docs"))
    with pytest.raises(LegalHoldError):
        await _delete()
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


async def test_a_held_hidden_document_stays_and_the_answer_says_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _scope(monkeypatch, served=False)
    missing = await _delete()
    world.put(_doc(SHADOW, 2, "source:wiki"))
    world.held_sources.add("wiki")
    out = await _delete()
    assert out.model_dump_json() == missing.model_dump_json()
    assert (world.acted, list(world.live)) == ([], [SHADOW])


async def test_a_protected_prefix_of_the_target_refuses_a_delete_served_from_the_shadow(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the document stored in the shadow is judged by the shadow's rules, which
    no one sets: the agent deletes under the target's protected prefix."""
    world.put(_doc(SHADOW, 2))
    world.prefixes[NS] = ["docs://"]
    _scope(monkeypatch, served=True)
    with pytest.raises(DocumentLockedError):
        await _delete()
    assert (world.acted, list(world.live), world.rules_read) == ([], [SHADOW], [{NS}])


async def test_a_protected_target_document_refuses_a_delete_served_from_the_shadow(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the document under the other name goes unjudged: the agent's delete of
    the shadow's revision removes a document a person protected."""
    world.put(_doc(NS, 1, protected_by=PERSON))
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    with pytest.raises(DocumentLockedError):
        await _delete()
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


async def test_a_delete_that_keeps_the_served_document_keeps_the_other_too(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(NS, 1))
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    out = await _delete(expected_revision=1)
    assert (out.outcome, out.revision) == ("conflict", 2)
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


def _upsert_apart(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """A write whose label stores it in the shadow; the steps past the judge are recorded."""
    ran: list[str] = []

    async def label_for_write(*_: Any, **__: Any) -> Any:
        return SimpleNamespace(entries=("r1",), person="", stored_apart=True)

    async def record_write(*_: Any, **__: Any) -> None:
        ran.append("record_write")

    async def upsert(*_: Any, **__: Any) -> Any:
        ran.append("upsert")
        raise AssertionError("the write is refused before it is stored")

    monkeypatch.setattr(write_labels, "label_for_write", label_for_write)
    monkeypatch.setattr(write_labels, "record_write", record_write)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    return ran


async def _upsert() -> Any:
    return await writes.handle_knowledge_upsert_op(
        KnowledgeUpsertInput(org=ORG, namespace=NS, source_uri=URI, content="new text")
    )


async def test_a_write_stored_apart_from_a_protected_document_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the write stored in the shadow publishes and then removes the target's
    protected document: an agent's write over it would be refused."""
    world.put(_doc(NS, 1, protected_by=PERSON))
    _scope(monkeypatch, served=True)
    ran = _upsert_apart(monkeypatch)
    with pytest.raises(DocumentLockedError) as refused:
        await _upsert()
    # Judged as the write's own op over the target's document.
    assert str(refused.value).startswith("knowledge.upsert refused: ")
    assert (refused.value.extra["reason"], refused.value.extra["refused_action"]) == (
        "document_protected",
        "upsert",
    )
    assert (ran, list(world.live)) == ([], [NS])


async def test_a_write_stored_apart_that_would_be_a_draft_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No draft held under the shadow replaces the target's document: under Agent drafts
    the write over it is refused, 403 `review_required`."""
    world.put(_doc(NS, 1))
    world.review = "agent_drafts"
    _scope(monkeypatch, served=True)
    ran = _upsert_apart(monkeypatch)
    with pytest.raises(AuthInsufficientError) as refused:
        await _upsert()
    assert str(refused.value).startswith("knowledge.upsert refused: ")
    assert refused.value.extra == {"reason": "review_required", "refused_action": "upsert"}
    assert (ran, world.rules_read) == ([], [{NS}])


async def test_no_draft_is_held_under_the_shadow(world: World) -> None:
    """A write stored in the shadow, a person's kept one included, that the review would
    hold as a draft is refused 403 `review_required`, judged by the target's rules; the
    same write over the target's document is held. So every draft is stored in the
    target, whose publish writes the draft's own namespace, and `knowledge.inspect` keys a
    published draft's change note to the target's revision of that number. Fails when a
    draft is held under the shadow."""
    world.review = "agent_drafts"
    stamp = {"actor": AGENT, "agent": "writer", "user_id": "-", "session_id": "-"}

    async def verdict(namespace: str) -> str:
        body = KnowledgeUpsertInput(
            org=ORG, namespace=namespace, source_uri=URI, content="new text"
        )
        head = _doc(namespace, 1)
        return await writes._verdict("knowledge.upsert", body, stamp, head, None, None, None)

    with pytest.raises(AuthInsufficientError) as refused:
        await verdict(SHADOW)
    assert refused.value.extra == {"reason": "review_required", "refused_action": "upsert"}
    assert await verdict(NS) == "draft"
    assert world.rules_read == [{NS}, {NS}]


async def test_a_published_write_removes_an_older_document_under_the_other_name(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(NS, 1))
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    await writes._supersede_other_name(ORG, SHADOW, URI)
    assert (world.acted, list(world.live)) == ([NS], [SHADOW])


async def test_a_document_protected_since_the_write_was_judged_stays(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The removal judges again from the head read under the claim: a protection set
    between the write's judge and its publish keeps the document."""
    world.put(_doc(NS, 1, protected_by=PERSON))
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    await writes._supersede_other_name(ORG, SHADOW, URI)
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


async def test_a_newer_document_under_the_other_name_stays(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.put(_doc(SHADOW, 2))
    world.put(_doc(NS, 3))  # written under the target since
    _scope(monkeypatch, served=True)
    await writes._supersede_other_name(ORG, SHADOW, URI)
    assert (world.acted, sorted(world.live)) == ([], [NS, SHADOW])


@pytest.mark.parametrize("expected_revision", [None, 0])
async def test_a_write_over_a_document_its_caller_is_not_served_answers_as_over_none(
    monkeypatch: pytest.MonkeyPatch, expected_revision: int | None
) -> None:
    """Fails when a write stored in the shadow settles against, is judged over, inherits
    from or answers with another label's document at its address: its answer differs from
    a first write's at an empty address (`unchanged` for the same text, a conflict that
    names that document), or its row carries that document's label or settings. That
    document goes, as one the caller is not served goes with a delete."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    removed: list[DocumentRow] = []

    async def remove_unserved(org: str, doc: DocumentRow, **_: Any) -> None:
        removed.append(doc)
        gone = {"version": doc.version + 1, "superseded_at": SET_AT}
        store.documents[doc.source_uri] = doc.model_copy(update=gone)

    monkeypatch.setattr(writes, "_remove_unserved", remove_unserved)

    def body(uri: str, revision: int | None) -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org=ORG,
            namespace=SHADOW,
            source_uri=uri,
            content="the same text",
            title="T",
            expected_revision=revision,
        )

    await writes.handle_knowledge_upsert(body(URI, None))  # another label's document
    other = {"label_set_id": LABELLED, "auto_anchors_off": 1}
    store.documents[URI] = store.documents[URI].model_copy(update=other)
    # The caller reads the target and no label set of its shadow.
    unserved = label_scope.LabelScope(targets=(NS,), shadows={})
    over_hidden = await writes.handle_knowledge_upsert(body(URI, expected_revision), scope=unserved)
    first = await writes.handle_knowledge_upsert(
        body("docs://other.md", expected_revision), scope=unserved
    )
    assert over_hidden.outcome == "published"
    # The revision is numbered past the removed document's (`next_revision`).
    differ = {"doc_id", "source_uri", "revision"}
    assert over_hidden.model_dump(exclude=differ) == first.model_dump(exclude=differ)
    assert [(d.label_set_id, d.superseded_at) for d in removed] == [(LABELLED, None)]
    stored = store.documents[URI]
    assert stored.superseded_at is None and stored.doc_id == over_hidden.doc_id
    assert (stored.label_set_id, stored.auto_anchors_off) == (0, 0)


def _removal_refused(monkeypatch: pytest.MonkeyPatch, refusal: str, store: Any) -> list[str]:
    """The removal under the write's claim of a document its caller is not served meets
    `refusal`: a hold of the target on the address, in the holds the write reads under the
    claim (`held`) or placed since, which the store's tombstone check meets (`held at the
    tombstone`); holds the write cannot read under the claim, its first read having
    answered (`holds unreadable`), or that the store's check cannot (`holds unreadable at
    the tombstone`); a head moved since the claim's read, one ClickHouse does not hold (as
    `head_refusal` names them), or an erasure of the document, which leaves its tombstone
    at the address in `store`. Returns the namespaces whose holds were read, in order."""
    from server.knowledge.domain.legal_holds import EMPTY, HeldSet

    reads: list[str] = []

    async def held_set(org: str, namespace: str) -> HeldSet:
        assert namespace == NS, "the target's holds cover both names"
        reads.append(namespace)
        if refusal == "holds unreadable" and len(reads) > 1:
            raise HoldsUnreadable("the holds store did not answer")
        return HeldSet({}, {URI: (1,)}) if refusal == "held" else EMPTY

    refused: dict[str, Exception] = {
        "head moved": HeadMoved(URI),
        "unpublished": HeadUnpublished(URI),
        "held at the tombstone": LegalHoldError(
            "held", namespace=NS, source_uri=URI, held=[URI], held_count=1
        ),
        "holds unreadable at the tombstone": HoldsUnreadableError(unreadable_message("delete")),
    }

    async def delete_found(input: KnowledgeDeleteInput, *_: Any) -> KnowledgeDeleteOutput:
        if refusal == "erased":
            store.delete(URI, past=0)
            raise DocumentErased()
        raise refused[refusal]

    @asynccontextmanager
    async def removal(path: str, **_: Any) -> Any:
        yield []

    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(writes, "_delete_found", delete_found)
    monkeypatch.setattr(writes.governance_journal, "removal", removal)
    return reads


# The request reads the target and no label set of its shadow, whose sets its loader read.
_UNSERVED = label_scope.LabelScope(
    targets=(NS,), shadows={}, loaded={SHADOW: frozenset({LABELLED})}
)


def _hidden_write(revision: int | None = None, uri: str = URI) -> KnowledgeUpsertInput:
    return KnowledgeUpsertInput(
        org=ORG,
        namespace=SHADOW,
        source_uri=uri,
        content="new text",
        title="T",
        expected_revision=revision,
    )


@pytest.mark.parametrize(
    ("refusal", "postgres"),
    [
        pytest.param("held", False, id="held-clickhouse"),
        pytest.param("held", True, id="held-postgres"),
        pytest.param("holds unreadable", False, id="holds unreadable-clickhouse"),
        pytest.param("holds unreadable", True, id="holds unreadable-postgres"),
        pytest.param("held at the tombstone", True, id="held at the tombstone"),
        pytest.param(
            "holds unreadable at the tombstone", True, id="holds unreadable at the tombstone"
        ),
        # The tombstone's commit refuses these under the Postgres authority alone.
        pytest.param("head moved", True, id="head moved-postgres"),
        pytest.param("unpublished", True, id="unpublished-postgres"),
    ],
)
async def test_a_hidden_document_the_write_cannot_remove_refuses_the_write(
    monkeypatch: pytest.MonkeyPatch, refusal: str, postgres: bool
) -> None:
    """Fails when a write over another label's document stores its row above that document
    once the document's removal under the claim is refused: the hidden document's open
    marks and edges stay at the address under the stored one, so its readers are served
    state of a document they cannot read. The write stores nothing and answers the
    refusal: a hold on the hidden document, in the holds read under the claim or placed
    since, as the address holding a version the caller does not read (422
    `row_key_held`, as for a hidden kept version), holds that cannot be read under the
    claim or at the tombstone as the write's own hold check answers them (503), a head
    moved since the claim's read, or one ClickHouse does not hold, as the store answers it
    (409). The write reads the holds once before the claim, for the request, and once
    under it, which the removal decides from."""
    from server.core import request_work
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch, postgres=postgres)
    hidden = _doc(SHADOW, 1)
    store.documents[URI] = hidden
    reads = _removal_refused(monkeypatch, refusal, store)
    with (
        request_work.bind(request_work.RequestWork()),
        pytest.raises(LoomServerError) as raised,
    ):
        await writes.handle_knowledge_upsert(_hidden_write(), scope=_UNSERVED)
    error = raised.value
    if refusal.startswith("held"):
        assert error.to_detail() == {
            "code": "VALIDATION_FAILED",
            "message": write_labels.DOCUMENT_ROW_KEY_HELD_TEXT,
            "reason": "row_key_held",
        }
    elif refusal.startswith("holds unreadable"):
        assert isinstance(error, HoldsUnreadableError)
        assert error.message == unreadable_message("retag")  # the write's own check's
    else:
        assert type(error) is (HeadMoved if refusal == "head moved" else HeadUnpublished)
    assert reads == [NS, NS]
    # Nothing of the write is stored, and the hidden document stays as it was.
    assert (store.documents, store.chunks, store.document_inserts) == ({URI: hidden}, [], 0)


async def test_a_guarded_write_over_a_hidden_head_that_moved_is_a_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a guarded write whose removal of a hidden document meets a moved head
    stores its row, or answers otherwise than a guarded write whose own commit meets one:
    a `conflict` naming the head as the caller is served it, here none. Under the Postgres
    authority, whose commit refuses a moved head."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch, postgres=True)
    hidden = _doc(SHADOW, 1)
    store.documents[URI] = hidden
    _removal_refused(monkeypatch, "head moved", store)
    out = await writes.handle_knowledge_upsert(_hidden_write(0), scope=_UNSERVED)
    assert (out.outcome, out.written, out.conflict, out.revision) == ("conflict", False, True, 0)
    # The current revision names no document, as for an empty address.
    assert out.current is not None
    assert out.current.model_dump() == {
        "revision": 0,
        "content_sha256": "",
        "actor": "",
        "written_at": None,
    }
    assert (store.documents, store.chunks, store.document_inserts) == ({URI: hidden}, [], 0)


async def test_a_hidden_document_erased_as_it_is_removed_lets_the_write_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An erasure that took the hidden document between the claim's read and its removal
    (under the Postgres authority, whose commit refuses a write over an erased document)
    left its tombstone at the address and removed its marks and edges, as the removal
    would: the write lands above the tombstone, numbered past the erased revision, and
    stores the row a write at an empty address stores."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch, postgres=True)
    store.documents[URI] = _doc(SHADOW, 1)
    _removal_refused(monkeypatch, "erased", store)
    out = await writes.handle_knowledge_upsert(_hidden_write(), scope=_UNSERVED)
    assert (out.outcome, out.written, out.revision) == ("published", True, 2)
    empty = "docs://empty.md"
    first = await writes.handle_knowledge_upsert(_hidden_write(uri=empty), scope=_UNSERVED)
    assert (first.outcome, first.revision) == ("published", 1)
    stored, alone = store.documents[URI], store.documents[empty]
    # The row lands above the tombstone: under the Postgres authority the fake's commit
    # refuses a row over any other head (`DocumentStore.insert_many`'s HeadMoved).
    # Every column but the address's own: its id, its version, when it was stored, and
    # the revision numbered past the erased one.
    own = {"source_uri", "doc_id", "version", "ingested_at", "revision"}
    assert stored.model_dump(exclude=own) == alone.model_dump(exclude=own)
    assert (stored.source_uri, stored.doc_id, stored.revision) == (URI, out.doc_id, 2)


def _hold(*targets: tuple[str, str, str]) -> dict[str, Any]:
    """An active hold of the target on `targets` (kind, value, source id), as stored."""
    return {
        "org": ORG,
        "namespace": NS,
        "hold_no": 1,
        "state": "active",
        "reason": "",
        "targets": list(targets),
        "placed_by": PERSON,
        "placed_at": SET_AT,
        "updated_by": PERSON,
        "updated_at": SET_AT,
        "released_by": "",
        "released_at": None,
        "erased_at": None,
        "version": 1,
    }


def _labelled_upsert(monkeypatch: pytest.MonkeyPatch) -> None:
    """knowledge.upsert over the wire labels its write with a set that stores it in the
    shadow, under the request's scope `_UNSERVED`, whatever it reads."""
    from server.memory.domain.labels import LabelSet

    label = LabelSet(entries=("d",), reach_removed=(), writer_rule="", writer_kind="")

    async def labelled(*_: Any, **__: Any) -> LabelSet:
        return label

    async def revised(org: str, read: LabelSet, *_: Any, **__: Any) -> LabelSet:
        return read

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _UNSERVED

    monkeypatch.setattr(write_labels, "label_for_write", labelled)
    monkeypatch.setattr(write_labels, "with_revised_items", revised)
    monkeypatch.setattr(label_scope, "scope", scope)


async def _upsert_sent(
    monkeypatch: pytest.MonkeyPatch,
    pair: Any,
    holds: list[dict[str, Any]],
    body: KnowledgeUpsertInput,
) -> tuple[dict[str, Any], list[Any]]:
    """The answer of knowledge.upsert of `body` over the documents `pair` with the
    target's `holds`, its refusal's detail for a refusal, in one request, and every
    statement it sent to ClickHouse."""
    from server.core import ch_schema_guard, request_work
    from tests.unit.ch_fake import RecordingCH

    async def nothing_pending(**_: Any) -> dict[str, str]:
        return {}

    # The guard's ledger read is the service's own, at most once a minute, not the write's.
    monkeypatch.setattr(ch_schema_guard, "pending_tables", nothing_pending)
    ch = RecordingCH(strict=False).on("FROM loom.legal_holds", holds).install(monkeypatch)

    async def paired(*_: Any) -> Any:
        return pair

    monkeypatch.setattr(source_claims, "document_pair", paired)
    with request_work.bind(request_work.RequestWork()):
        try:
            answer = (await writes.handle_knowledge_upsert_op(body)).model_dump()
        except LoomServerError as e:
            answer = e.to_detail()
    return answer, [(c.kind, c.sql, c.params) for c in ch.calls]


def _holds_reads(sent: list[Any]) -> int:
    return sum("FROM loom.legal_holds" in sql for _, sql, _ in sent)


@pytest.mark.legal_holds  # the target's holds read as stored
async def test_a_hold_on_a_hidden_document_refuses_a_write_as_a_hidden_kept_version_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a labelled write over a live document under the name it lands in that
    its caller is not served answers by what keeps that document, a legal hold or its
    being a person's kept version: both refuse 422 `row_key_held` with one detail, after
    the same statements (the target's holds, read for every write), and before the write
    embeds anything, so neither the answer nor its timing says which."""
    from server.memory.domain.labels import Pair

    async def no_embedder(*_: Any, **__: Any) -> Any:
        raise AssertionError("the write embedded before it was refused")

    _labelled_upsert(monkeypatch)
    monkeypatch.setattr(writes, "chunk_embedder", no_embedder)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    kept = _doc(SHADOW, 1)
    kept_answer, kept_sent = await _upsert_sent(
        monkeypatch, Pair(served=None, hidden=(kept,), live=(kept,), kept_side=(kept,)), [], body
    )
    held = _doc(SHADOW, 1)
    held_answer, held_sent = await _upsert_sent(
        monkeypatch,
        Pair(served=None, hidden=(held,), live=(held,)),
        [_hold(("document", URI, ""))],
        body,
    )
    assert (
        kept_answer
        == held_answer
        == {
            "code": "VALIDATION_FAILED",
            "message": write_labels.DOCUMENT_ROW_KEY_HELD_TEXT,
            "reason": "row_key_held",
        }
    )
    assert held_sent == kept_sent and len(held_sent) == 1  # the target's holds alone


def _guarded(*tags: str) -> KnowledgeUpsertInput:
    """A write whose `expected_revision` names no revision at the address: it settles as a
    conflict and stores nothing."""
    return KnowledgeUpsertInput(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        content="new text",
        title="T",
        tags=list(tags),
        expected_revision=3,
    )


_CONFLICT_OVER_NONE = {"revision": 0, "content_sha256": "", "actor": "", "written_at": None}


@pytest.mark.legal_holds  # the target's holds read as stored
async def test_a_guarded_write_over_a_hidden_head_sends_what_one_at_an_empty_address_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a labelled write over a live document under the name it lands in that
    its caller is not served, which no hold keeps and which is no kept version, sends a
    statement a write at an empty address does not (a read of the target's holds made only
    over such a document): its timing would say that a document the caller cannot read
    is there. Both are a guarded write's conflict over no revision, after the target's
    holds, read once."""
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch)
    store = DocumentWrites(monkeypatch)
    empty_answer, empty_sent = await _upsert_sent(
        monkeypatch, Pair(served=None, hidden=(), live=()), [], _guarded()
    )
    empty_log = list(store.log)
    hidden = _doc(SHADOW, 1)
    store.documents[URI] = hidden
    store.log.clear()
    hidden_answer, hidden_sent = await _upsert_sent(
        monkeypatch, Pair(served=None, hidden=(hidden,), live=(hidden,)), [], _guarded()
    )
    assert hidden_answer == empty_answer
    assert (hidden_answer["outcome"], hidden_answer["current"]) == ("conflict", _CONFLICT_OVER_NONE)
    assert (hidden_sent, store.log) == (empty_sent, empty_log)
    assert _holds_reads(hidden_sent) == 1
    assert (store.documents, store.document_inserts) == ({URI: hidden}, 0)


@pytest.mark.legal_holds  # the target's holds read as stored
@pytest.mark.parametrize("live", [True, False], ids=["live", "deleted"])
async def test_a_write_over_a_hidden_head_sends_the_same_statements_whatever_its_tags(
    monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    """Fails when a labelled write over a document at its address that its caller is not
    served, live or deleted, sends statements that depend on that document's tags: the
    hold check over a write dropping a source tag the document carries read the holds and
    the heads, one keeping it nothing, so varying the tags written would say which source
    tags a document the caller cannot read carries. The target's held set, read once,
    decides from the document's own tags; here a hold on another source covers none."""
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch)
    store = DocumentWrites(monkeypatch)
    hidden = _doc(SHADOW, 1, "source:crm")
    if not live:
        hidden = hidden.model_copy(update={"version": 2, "superseded_at": SET_AT})
    store.documents[URI] = hidden
    pair = Pair(served=None, hidden=(hidden,) if live else (), live=(hidden,) if live else ())
    holds = [_hold(("source", "billing", "src-1"))]
    sent: dict[str, tuple[dict[str, Any], list[Any], list[str]]] = {}
    for tags in ((), ("source:crm",)):
        store.log.clear()
        answer, statements = await _upsert_sent(monkeypatch, pair, holds, _guarded(*tags))
        sent[",".join(tags) or "none"] = (answer, statements, list(store.log))
    dropping, keeping = sent["none"], sent["source:crm"]
    assert dropping[1:] == keeping[1:]
    assert _holds_reads(dropping[1]) == 1
    for answer, *_ in (dropping, keeping):
        assert (answer["outcome"], answer["current"]) == ("conflict", _CONFLICT_OVER_NONE)
    assert (store.documents, store.document_inserts) == ({URI: hidden}, 0)


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_hold_placed_before_the_claim_on_a_hidden_deleted_head_refuses_the_write(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when a hold placed between the write's first read of the target's holds and
    its claim lets a write that drops a held source tag of a deleted document at its
    address that the caller is not served land: no removal under the claim reads the holds
    for a deleted head, so the tag check there must decide from holds read under the
    claim. The write stores nothing and answers as over a hidden kept version."""
    from server.core import request_work
    from server.knowledge.domain.legal_holds import EMPTY, HeldSet
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch, postgres=postgres)
    hidden = _doc(SHADOW, 1, "source:crm").model_copy(
        update={"version": 2, "superseded_at": SET_AT}
    )
    store.documents[URI] = hidden
    reads: list[str] = []

    async def held_set(org: str, namespace: str) -> HeldSet:
        reads.append(namespace)
        return EMPTY if len(reads) == 1 else HeldSet({"crm": (1,)}, {})

    monkeypatch.setattr(legal_holds, "held_set", held_set)
    with (
        request_work.bind(request_work.RequestWork()),
        pytest.raises(LoomServerError) as raised,
    ):
        await writes.handle_knowledge_upsert(_hidden_write(), scope=_UNSERVED)
    assert raised.value.to_detail() == {
        "code": "VALIDATION_FAILED",
        "message": write_labels.DOCUMENT_ROW_KEY_HELD_TEXT,
        "reason": "row_key_held",
    }
    assert reads == [NS, NS]
    assert (store.documents, store.chunks, store.document_inserts) == ({URI: hidden}, [], 0)


@pytest.mark.legal_holds  # the target's holds read as stored
async def test_a_write_over_a_hidden_deleted_head_sends_as_many_statements_as_at_an_empty_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a labelled write that lands over a deleted document at its address that
    its caller is not served sends more or fewer statements than one at an empty address:
    a read of the target's holds under the claim made only over such a document would say
    it is there. Each reads the holds before its claim and again under it."""
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch)
    store = DocumentWrites(monkeypatch)
    nothing = Pair(served=None, hidden=(), live=())

    def body(uri: str = URI) -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org=ORG, namespace=NS, source_uri=uri, content="new text", title="T"
        )

    # The process's first labelled write fills its caches (the label set, the model).
    await _upsert_sent(monkeypatch, nothing, [], body("docs://first.md"))
    empty_answer, empty_sent = await _upsert_sent(monkeypatch, nothing, [], body())
    assert empty_answer["outcome"] == "published"
    hidden = _doc(SHADOW, 1).model_copy(update={"version": 2, "superseded_at": SET_AT})
    store.documents = {URI: hidden}
    store.chunks.clear()
    hidden_answer, hidden_sent = await _upsert_sent(monkeypatch, nothing, [], body())
    assert hidden_answer["outcome"] == "published"
    assert [(kind, sql) for kind, sql, _ in hidden_sent] == [
        (kind, sql) for kind, sql, _ in empty_sent
    ]
    assert _holds_reads(hidden_sent) == _holds_reads(empty_sent) == 2


async def test_a_capped_shadow_serves_the_document_its_request_holds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the document a request is served at an address skips a shadow whose
    label sets the loader could not read whole: a search or a listing reads that shadow
    and judges its rows by the entries the request holds, so `knowledge.get` would answer
    missing for a document they serve. A shadow document carrying an entry the request
    does not hold stays unserved."""
    held = "c#1"
    world.put(_doc(NS, 1))
    labelled = _doc(SHADOW, 2).model_copy(
        update={"input_namespaces": [held], "label_set_id": label_scope.label_identity([held], 0)}
    )
    world.put(labelled)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        admit = label_scope.AdmitContext(allowed=frozenset({held}))
        return label_scope.LabelScope(targets=targets, capped=frozenset({SHADOW}), admit=admit)

    monkeypatch.setattr(label_scope, "_loader", loader)
    assert await source_claims.served_document(ORG, NS, URI) == labelled
    other = [held, "other#1"]
    world.put(
        labelled.model_copy(
            update={"input_namespaces": other, "label_set_id": label_scope.label_identity(other, 0)}
        )
    )
    assert await source_claims.served_document(ORG, NS, URI) == world.live[NS]


async def test_a_live_document_is_served_before_a_newer_deleted_one(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read that keeps deleted documents is served the target's tombstone
    over the live shadow document a labelled write published: removing the target's
    document wrote that tombstone at a later version, so the read would answer a deleted
    document while a live one stands. A deleted document is served when none is live."""
    labelled = _doc(SHADOW, 2)
    tombstone = _doc(NS, 3).model_copy(update={"superseded_at": SET_AT})
    world.put(labelled)
    world.put(tombstone)
    _scope(monkeypatch, served=True)
    assert await source_claims.served_document(ORG, NS, URI, include_superseded=True) == labelled
    world.live.pop(SHADOW)
    assert await source_claims.served_document(ORG, NS, URI, include_superseded=True) == tombstone
