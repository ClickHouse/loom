"""A document address has one current document across a namespace and its derived shadow:
a delete acts on the document its caller is served, judged by the target's rules wherever
it is stored, and removes the one under the other name once a document the caller is
served there is judged too; it answers a caller served none as for a missing document, and
keeps a document a legal hold covers without saying so. A write stored apart from a
document it replaces is judged as a write over it, and a published write removes an older
document under the other name that its caller is served and keeps a newer one. A write over
a document its caller is not served, under either name, removes that document under its
own claim before its row, and stores nothing when the removal is refused; one a hold keeps
refuses it as a hidden kept version does, and a write over one sends the statements a
write at an empty address sends, whatever tags it carries. A read is served
the newest document its scope admits under either name, a capped shadow's included. A
duplicate resolution retires the chunks of the document its caller is served, where it is
stored, and a metadata edit stores its row there; a caller served none is answered as for
a missing document. The documents live in a dict read through `documents.get_one`, under
a label scope that serves or hides the shadow's label set; `knowledge.delete`'s own steps
and the review verdicts run as written."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest
from fastapi import HTTPException

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.auth.namespace_labels import LabelStateUnavailable
from server.core import diagnostics, label_scope, naming, per_item_scope, pg, request_work
from server.core.errors import (
    AuthInsufficientError,
    DocumentLockedError,
    ErasureUnfinished,
    HoldsUnreadableError,
    LegalHoldError,
    LoomServerError,
    ValidationError,
)
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.knowledge.api.models_knowledge import (
    KnowledgeAddInput,
    KnowledgeDedupResolveInput,
    KnowledgeDedupResolveOutput,
    KnowledgeDeleteInput,
    KnowledgeDeleteOutput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import (
    dedup,
    document_effects,
    document_rules,
    legal_holds,
    protection,
    source_claims,
    writes,
)
from server.knowledge.app.anchoring import AnchorOutcome
from server.knowledge.domain import mark_notes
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
# The document store's read, which a store fake replaces.
_GET_MANY = documents_repo.get_many_by_uris
_HEADS_UNDER_CLAIM = source_claims.heads_under_claim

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
        input: KnowledgeDeleteInput,
        namespace: str,
        doc: DocumentRow | None,
        active: int,
        *_: Any,
        **__: Any,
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
    """The request reads the target, and the shadow's label set LABELLED when `served`; a
    target row carrying the removal entry `unheld` is one it does not read. Its loader read
    the shadow's sets, LABELLED and the one past it that hidden heads carry, as a loader
    reads every set of a shadow, so no head's set is read by its id."""
    shadows = {SHADOW: (LABELLED,)} if served else {}
    loaded = {SHADOW: frozenset({LABELLED, LABELLED + 1})}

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
    # The missing document's steps answer first; the hidden document goes after them.
    retired = [f"orphans of {NS}"] if orphans else []
    assert (world.acted, world.live) == ([*retired, SHADOW], {})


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


OTHER, KEPT, PER_ITEM = LABELLED + 1, LABELLED + 2, LABELLED + 3  # the shadow's other sets
CALLER, ANOTHER = "ada@example.com", "bo@example.com"  # the person reading, and another

# The head a writer that takes no claim stores in the race, by kind: its label set, the
# request's per-item mode, and the kept entry it carries (a person's kept version is read
# under auth, as the person the request reads as).
_LANDS: dict[str, tuple[int, Rows, str]] = {
    "other label": (OTHER, Rows.NONE, ""),
    "kept, mode none": (KEPT, Rows.NONE, ""),
    "per-item": (PER_ITEM, Rows.NONE, ""),
    "another's kept": (KEPT, Rows.ADMITTED, ANOTHER),
    "per-item served": (PER_ITEM, Rows.ADMITTED, ""),
    "own kept": (KEPT, Rows.ADMITTED, CALLER),
}
_SERVED = {"per-item served", "own kept"}


def _scope_of(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """The request reads the target and LABELLED, and, but for `other label`, KEPT, a
    person's kept set, and PER_ITEM, a set that carries items. Its loader read every set
    of the shadow."""
    shadows = {SHADOW: (LABELLED,) if kind == "other label" else (LABELLED, KEPT, PER_ITEM)}

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets,
            shadows=shadows,
            loaded={SHADOW: frozenset({LABELLED, OTHER, KEPT, PER_ITEM})},
            kept={SHADOW: frozenset({KEPT})},
            per_item={SHADOW: frozenset({PER_ITEM})},
        )

    monkeypatch.setattr(label_scope, "_loader", loader)


@contextlib.contextmanager
def _read_as(person: str) -> Iterator[None]:
    """Auth is required, and the request's token reads as `person`, inside the block
    alone: its patches and token are undone on leaving it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(write_labels.settings), "auth_actually_required", lambda _: True)
        patch.setattr(write_labels.run_reads, "person_read_as", lambda auth: person)
        auth = AuthInfo(
            subject=f"human:{person}", org=ORG, namespaces=(NS,), roles=(), is_service_account=False
        )
        token = current_auth_var.set(auth)
        try:
            yield
        finally:
            current_auth_var.reset(token)


@pytest.mark.parametrize("kind", list(_LANDS))
@pytest.mark.parametrize("expected_revision", [None, 2], ids=["unguarded", "guarded"])
async def test_a_head_stored_since_the_pair_read_that_the_caller_is_not_served_is_left(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: str, expected_revision: int | None
) -> None:
    """Under the ClickHouse authority a writer that takes no claim (an older build's) can
    store a head between the delete's read of the address under both names and its read
    of the head it deletes. Fails when the delete judges, deletes or names such a head the
    request is not served as the address's pair serves it (`write_labels.served_by`): one
    of a label set it does not read, a kept version under the per-item mode `none`, a row
    of a set that carries items under that mode, or another person's kept version under
    the mode `admitted`. The delete then runs as for no document there: it answers as
    none and removes the other name's document. A head the request is served (a per-item row
    under `admitted`, its person's own kept version) is deleted with the other name's
    document, or named in the guard's conflict, which removes nothing."""
    world.put(_doc(NS, 1))
    world.put(_doc(SHADOW, 2))
    _scope_of(monkeypatch, kind)
    label, mode, kept_by = _LANDS[kind]
    entries = [label_scope.kept_entry(kept_by)] if kept_by else []
    landed = _doc(SHADOW, 3).model_copy(update={"label_set_id": label, "input_namespaces": entries})
    count = knowledge_repo.count_active_for_doc

    async def lands_first(org: str, namespace: str, uri: str) -> int:
        if namespace == SHADOW and world.live[SHADOW].version == 2:
            world.put(landed)
        return await count(org, namespace, uri)

    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", lands_first)
    with contextlib.ExitStack() as held:
        if kept_by:
            held.enter_context(_read_as(CALLER))
        held.enter_context(per_item_scope.bound(PerItemScope(Items.ADMITTED, mode)))
        out = await _delete(expected_revision=expected_revision)
    if kind in _SERVED and expected_revision:
        assert (out.outcome, out.revision) == ("conflict", 3)
        assert (world.acted, world.live) == ([], {NS: _doc(NS, 1), SHADOW: landed})
    elif kind in _SERVED:
        assert (out.outcome, out.revision, out.deleted) == ("deleted", 0, True)
        assert (world.acted, world.live) == ([SHADOW, NS], {})
    else:
        none = writes._delete_answer(None, deleted=False, chunks=0)
        assert out.model_dump_json() == none.model_dump_json()
        assert (world.acted, world.live) == ([NS], {SHADOW: landed})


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

        async def refusing(
            input: KnowledgeDeleteInput, namespace: str, *args: Any, **kw: Any
        ) -> Any:
            if namespace == SHADOW:
                raise refused
            return await found(input, namespace, *args, **kw)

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

    async def delete_found(
        input: KnowledgeDeleteInput, namespace: str, *args: Any, **kw: Any
    ) -> Any:
        found = _DELETE_FOUND if namespace == SHADOW else deletes
        return await found(input, namespace, *args, **kw)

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


@pytest.mark.parametrize("served", [False, True], ids=["hidden", "served"])
async def test_a_delete_whose_publication_is_owed_still_removes_the_other_names_document(
    world: World, monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """The served target document's tombstone commits with its publication owed
    (PublicationPending). Fails when the delete raises it before it removes the older
    shadow document, one the caller is served or one it is not: that document is served
    at the address once the tombstone is published, and a client never resends a
    committed delete. Both go, and the delete still answers PublicationPending."""
    from server.core.pg_lease import PublicationPending

    world.put(_doc(SHADOW, 1, "source:wiki"))
    world.put(_doc(NS, 2))
    _scope(monkeypatch, served=served)
    found = writes._delete_found  # the fixture's

    async def owed(input: KnowledgeDeleteInput, namespace: str, *args: Any, **kw: Any) -> Any:
        out = await found(input, namespace, *args, **kw)
        if namespace == NS:
            raise PublicationPending
        return out

    monkeypatch.setattr(writes, "_delete_found", owed)
    with pytest.raises(PublicationPending):
        await _delete()
    assert (world.acted, world.live) == ([NS, SHADOW], {})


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
    # The caller reads the target and no label set of its shadow, whose sets its loader read.
    unserved = label_scope.LabelScope(
        targets=(NS,), shadows={}, loaded={SHADOW: frozenset({LABELLED})}
    )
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


def _removals_unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's removals read failed (`summary_unread`, `removals_unverified`): the
    scope hides every row that carries any removal entry, which its caller may read."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets,
            shadows={},
            summary_unread=True,
            removals_unverified=True,
            loaded={SHADOW: frozenset()},
        )

    monkeypatch.setattr(label_scope, "_loader", loader)


@pytest.mark.parametrize(
    ("namespace", "hidden", "unheld"),
    [
        pytest.param(SHADOW, {"label_set_id": LABELLED}, "", id="another-labels-document"),
        pytest.param(NS, {"reach_removed": ["fin#0:x"]}, "fin#0:x", id="a-removed-document"),
    ],
)
async def test_an_add_over_a_document_its_caller_is_not_served_answers_as_a_first_add(
    monkeypatch: pytest.MonkeyPatch, namespace: str, hidden: dict[str, Any], unheld: str
) -> None:
    """Fails when knowledge.add settles against, inherits from or answers with a document
    at its address that its caller's label scope leaves out (another label's in the
    shadow, or one under a removal the caller lacks): its answer differs from a first
    add's at an empty address (`unchanged` for the same text), or its row carries that
    document's label or settings, or when it reads the target's holds more times than
    that add does, each run as one request (the read `_holds_kept` makes before the claim
    over a document the caller is not served is the one the add makes whatever the
    address holds). That document goes unserved, and the add's row lands above it."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    removed: list[DocumentRow] = []
    holds_read: list[str] = []
    read_holds = legal_holds.held_set

    async def held_set(org: str, target: str) -> Any:
        holds_read.append(target)
        return await read_holds(org, target)

    monkeypatch.setattr(legal_holds, "held_set", held_set)

    async def remove_unserved(org: str, doc: DocumentRow, **_: Any) -> None:
        removed.append(doc)
        gone = {"version": doc.version + 1, "superseded_at": SET_AT}
        store.documents[doc.source_uri] = doc.model_copy(update=gone)

    monkeypatch.setattr(writes, "_remove_unserved", remove_unserved)

    def body(uri: str) -> KnowledgeAddInput:
        return KnowledgeAddInput(
            org=ORG, namespace=namespace, source_uri=uri, content="the same text", title="T"
        )

    _scope(monkeypatch, served=True)
    await writes.handle_knowledge_add(body(URI))
    held = store.documents[URI].model_copy(update={**hidden, "auto_anchors_off": 1})
    store.documents[URI] = held
    _scope(monkeypatch, served=False, unheld=unheld)
    holds_read.clear()
    with request_work.bind(request_work.RequestWork()):
        over_hidden = await writes.handle_knowledge_add(body(URI))
    read_over_hidden = list(holds_read)
    holds_read.clear()
    with request_work.bind(request_work.RequestWork()):
        first = await writes.handle_knowledge_add(body("docs://other.md"))
    assert read_over_hidden == holds_read != []
    assert (over_hidden.outcome, over_hidden.revision) == ("published", held.revision + 1)
    differ = {"doc_id", "source_uri", "revision"}
    assert over_hidden.model_dump(exclude=differ) == first.model_dump(exclude=differ)
    assert removed == [held]
    stored = store.documents[URI]
    assert stored.superseded_at is None and stored.doc_id == over_hidden.doc_id
    assert (stored.label_set_id, stored.reach_removed, stored.auto_anchors_off) == (0, [], 0)


async def test_an_add_while_the_removals_cannot_be_read_refuses_before_its_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when knowledge.add, while the request's removals cannot be read, writes over
    the document at its address that carries a removal entry, or reads the target's holds
    first: its scope then hides rows its caller may read, so the add refuses on the scope
    alone (503 `label_state_unavailable`), and that document stays as it was."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    holds_read: list[str] = []
    read_holds = legal_holds.held_set

    async def held_set(org: str, target: str) -> Any:
        holds_read.append(target)
        return await read_holds(org, target)

    monkeypatch.setattr(legal_holds, "held_set", held_set)
    body = KnowledgeAddInput(
        org=ORG, namespace=NS, source_uri=URI, content="the same text", title="T"
    )
    _scope(monkeypatch, served=True)
    await writes.handle_knowledge_add(body)
    kept = store.documents[URI].model_copy(update={"reach_removed": ["fin#0:x"]})
    store.documents[URI] = kept
    inserts = store.document_inserts
    _removals_unread(monkeypatch)
    holds_read.clear()
    with (
        request_work.bind(request_work.RequestWork()),
        pytest.raises(LabelStateUnavailable) as refused,
    ):
        await writes.handle_knowledge_add(body.model_copy(update={"content": "new text"}))
    assert type(refused.value) is LabelStateUnavailable
    assert (refused.value.status_code, refused.value.extra["reason"]) == (
        503,
        "label_state_unavailable",
    )
    assert (holds_read, store.documents, store.document_inserts) == ([], {URI: kept}, inserts)


async def test_an_add_whose_label_scope_cannot_be_built_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A grant read that fails refuses the add's scope (503 `label_state_unavailable`),
    as it refuses an upsert's. Fails when the add stores a row, holds a draft or
    resolves its links before that: nothing is read past the scope, and nothing is
    written."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    _scope(monkeypatch, served=True)
    body = KnowledgeAddInput(
        org=ORG, namespace=NS, source_uri=URI, content="the first text", title="T"
    )
    await writes.handle_knowledge_add(body)
    before = dict(store.documents)
    done: list[str] = []

    async def unread(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        raise LabelStateUnavailable("the grants could not be read")

    async def resolve(*_: Any, **__: Any) -> Any:
        done.append("links")

    async def store_draft(**_: Any) -> Any:
        done.append("draft")

    monkeypatch.setattr(label_scope, "_loader", unread)
    monkeypatch.setattr(writes.link_targets, "resolve", resolve)
    monkeypatch.setattr(writes.drafts, "store_draft", store_draft)
    with pytest.raises(LabelStateUnavailable) as refused:
        await writes.handle_knowledge_add(body.model_copy(update={"content": "new text"}))
    assert (refused.value.status_code, refused.value.extra["reason"]) == (
        503,
        "label_state_unavailable",
    )
    assert (done, store.documents) == ([], before)


@pytest.mark.parametrize(
    ("deleted", "served", "ends"),
    [(False, False, True), (True, False, True), (False, True, False), (True, True, False)],
)
async def test_a_write_ends_what_a_document_left_only_when_its_caller_is_not_served_it(
    monkeypatch: pytest.MonkeyPatch, deleted: bool, served: bool, ends: bool
) -> None:
    """Fails when a write decided over as none leaves what the deleted document then at
    its address left there for its row to take, the one it removed or one deleted before
    (`document_effects.end_left_behind`, right before the row is stored), or when a
    write served the head pays for that end: over a deleted document it is served, its own
    effects end the edges that document left (`LinkItem.new_over_deleted`)."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    head = _doc(SHADOW, 1)
    store.documents[URI] = head.model_copy(update={"superseded_at": SET_AT}) if deleted else head
    ended: list[tuple[int, bool, int]] = []  # each end: version, deleted, rows stored by then

    async def remove_unserved(org: str, doc: DocumentRow, **_: Any) -> None:
        gone = {"version": doc.version + 1, "superseded_at": SET_AT}
        store.documents[doc.source_uri] = doc.model_copy(update=gone)

    async def end_left_behind(
        priors: Sequence[DocumentRow], *, actor: str
    ) -> document_effects.EndedLineage:
        for prior in priors:
            ended.append((prior.version, prior.superseded_at is not None, store.document_inserts))
        return document_effects.EndedLineage()

    monkeypatch.setattr(writes, "_remove_unserved", remove_unserved)
    monkeypatch.setattr(document_effects, "end_left_behind", end_left_behind)
    scope = label_scope.LabelScope(
        targets=(NS,),
        shadows={SHADOW: (LABELLED,)} if served else {},
        loaded={SHADOW: frozenset({LABELLED})},
    )
    out = await writes.handle_knowledge_upsert(
        KnowledgeUpsertInput(org=ORG, namespace=SHADOW, source_uri=URI, content="new text"),
        scope=scope,
    )
    assert out.outcome == "published"
    assert ended == ([(1 if deleted else 2, True, 0)] if ends else [])


@pytest.mark.parametrize("loaded", [True, False], ids=["set loaded", "set read by id"])
async def test_a_write_leaves_a_persons_kept_version_stored_since_it_read_the_address(
    monkeypatch: pytest.MonkeyPatch, loaded: bool
) -> None:
    """Another writer stores a person's kept version at the address between this write's
    read of it and its claim; one there at that read refuses the write (422
    `row_key_held`). Fails when the write removes the kept version unannounced, as it
    removes another label's document, or lands over it: it answers 409 (HeadMoved), whose
    retry reads the address again, and the kept version stays. A set the scope's loader
    did not read is read by its id once."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    removed: list[DocumentRow] = []

    async def remove_unserved(org: str, doc: DocumentRow, **_: Any) -> None:
        removed.append(doc)

    monkeypatch.setattr(writes, "_remove_unserved", remove_unserved)

    def body(content: str) -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org=ORG, namespace=SHADOW, source_uri=URI, content=content, title="T"
        )

    await writes.handle_knowledge_upsert(body("the first text"))
    first = store.documents[URI]
    kept = first.model_copy(
        update={
            "version": first.version + 100,
            "revision": 2,
            "label_set_id": KEPT,
            "input_namespaces": [label_scope.kept_entry(ANOTHER)],
        }
    )
    # The caller reads the target and no set of its shadow, whose sets its loader read
    # when `loaded`.
    scope = label_scope.LabelScope(
        targets=(NS,),
        shadows={},
        loaded={SHADOW: frozenset({KEPT})} if loaded else {},
        kept={SHADOW: frozenset({KEPT})} if loaded else {},
    )
    reads: list[tuple[str, str, set[int]]] = []

    async def sets_by_id(org: str, shadow: str, ids: Any) -> dict[int, tuple[str, ...]]:
        reads.append((org, shadow, set(ids)))
        return {KEPT: (label_scope.kept_entry(ANOTHER),)}

    monkeypatch.setattr(write_labels.namespace_labels, "sets_by_id", sets_by_id)
    take = source_claims.holding_source

    @asynccontextmanager
    async def holding(org: str, namespace: str, uri: str, **kw: Any) -> Any:
        store.documents[URI] = kept  # stored once the write read the address
        async with take(org, namespace, uri, **kw):
            yield

    monkeypatch.setattr(source_claims, "holding_source", holding)
    with pytest.raises(HeadMoved):
        await writes.handle_knowledge_upsert(body("the second text"), scope=scope)
    assert (removed, store.documents[URI]) == ([], kept)
    assert reads == ([] if loaded else [(ORG, SHADOW, {KEPT})])


def _columns(label: int, entries: list[str]) -> dict[str, Any]:
    """A write's label columns (`labels.label_columns`) of the set `label` of `entries`."""
    return {
        "input_namespaces": entries,
        "label_set_id": label,
        "reach_removed": [],
        "derived_from_run": "",
    }


class _Moved(NamedTuple):
    """A head another writer stores at the address between a write's read of it and its
    claim: whether the write is the caller's kept one, the head's label set, the person
    whose kept entry it carries, whether it is deleted, whether the target holds a newer
    version the caller is served, the write's guard, whether a hold placed since covers a
    source tag of the head the write does not send, whether the write is refused 409, and
    for a rebuild whether the version stored at its claim carries a label set the caller
    does not read (`OTHER`)."""

    kept_write: bool
    label: int
    kept_by: str = ""
    deleted: bool = False
    newer: bool = False
    guard: int | None = None
    held: bool = False
    refused: bool = True
    unread: bool = False


_MOVED: dict[str, _Moved] = {
    "kept write, shared version read": _Moved(True, LABELLED),
    "kept write, shared version not read": _Moved(True, OTHER),
    "kept write, shared version not read, guarded": _Moved(True, OTHER, guard=0),
    "kept write, deleted shared version": _Moved(True, LABELLED, deleted=True, refused=False),
    "another's kept": _Moved(False, KEPT, ANOTHER),
    "another's kept, guarded": _Moved(False, KEPT, ANOTHER, guard=0),
    "own kept, newer target version": _Moved(False, KEPT, CALLER, newer=True),
    "own kept": _Moved(False, KEPT, CALLER, refused=False),
    "own kept, kept write": _Moved(True, KEPT, CALLER, refused=False),
    "another's kept, a hold placed since": _Moved(False, KEPT, ANOTHER, held=True),
    "own kept, a hold placed since": _Moved(False, KEPT, CALLER, held=True, refused=False),
}

# The caller reads the target, LABELLED and KEPT, a person's kept set, and its loader read
# every set of the shadow.
_READS_KEPT = label_scope.LabelScope(
    targets=(NS,),
    shadows={SHADOW: (LABELLED, KEPT)},
    loaded={SHADOW: frozenset({LABELLED, OTHER, KEPT})},
    kept={SHADOW: frozenset({KEPT})},
)


def _target_apart(monkeypatch: pytest.MonkeyPatch, target: DocumentRow | None) -> None:
    """`target` is the document under the target's name at the address: the store keys a
    document by its address alone, so the target's is held apart from it."""
    read = documents_repo.get_one

    async def by_name(org: str, namespace: str, uri: str, **kw: Any) -> DocumentRow | None:
        return target if namespace == NS else await read(org, namespace, uri, **kw)

    monkeypatch.setattr(documents_repo, "get_one", by_name)


def _held_since(monkeypatch: pytest.MonkeyPatch, head: DocumentRow) -> None:
    """A hold placed once the write read the address covers `wiki`, a source tag of `head`
    that the write does not send: a write over `head` is refused, 423 when the caller is
    served `head` (`legal_holds.assert_tags_kept`), else 422 `row_key_held`, decided from
    the target's held set, which covers it."""
    from server.knowledge.domain.legal_holds import HeldSet

    assert "source:wiki" in head.tags

    async def assert_tags_kept(org: str, namespace: str, writes: Any, **_: Any) -> None:
        if any(stored == head for stored, _tags in writes.values()):
            raise LegalHoldError("held", namespace=NS)

    async def held_set(org: str, namespace: str) -> HeldSet:
        assert namespace == NS, "the target's holds cover both names"
        return HeldSet({"wiki": (1,)}, {})

    monkeypatch.setattr(legal_holds, "assert_tags_kept", assert_tags_kept)
    monkeypatch.setattr(legal_holds, "held_set", held_set)


def _labelled_columns(kept_write: bool) -> dict[str, Any]:
    """The label columns of the caller's kept write, or of a shared write stored apart."""
    if kept_write:
        return _columns(KEPT, [label_scope.kept_entry(CALLER)])
    return _columns(LABELLED, ["notes"])


@pytest.mark.parametrize("case", list(_MOVED))
async def test_a_write_under_its_claim_refuses_a_head_its_read_would_refuse(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A head stored at the address since the write read it is judged under the claim as
    the write's read of the address judges one (`labels.refuse_over_other_side`), under
    auth as the caller and the per-item mode `admitted`. Fails when a kept write lands
    over or removes a shared version, served or not, so that version stops being served
    to everyone but the caller; when a write removes or lands over another person's kept
    version; or when a write that is not kept rewrites the caller's own kept version while
    the caller is served the target's newer version. Each of those answers 409
    (HeadMoved), guarded or not, naming nothing but the address, as its read of the
    address would have refused it before any hold check, and the head stays: another
    person's kept version answers 409 too when a hold placed since covers a source tag of
    it that the write does not send, which the hold check would answer 422 `row_key_held`,
    as over a head the caller is not served. Fails too
    when a write over the caller's own kept version, which it is served with no newer
    version beside it, is decided over as none, or when a kept write over a deleted shared
    version is refused: each lands above the head with the next revision and its own
    label, unless a hold placed since refuses it (423)."""
    from tests.unit.document_store_fake import DocumentWrites

    moved = _MOVED[case]
    store = DocumentWrites(monkeypatch)
    removed: list[DocumentRow] = []

    async def remove_unserved(org: str, doc: DocumentRow, **_: Any) -> None:
        removed.append(doc)

    monkeypatch.setattr(writes, "_remove_unserved", remove_unserved)
    entries = [label_scope.kept_entry(moved.kept_by)] if moved.kept_by else []
    landed = _doc(SHADOW, 3, *(["source:wiki"] if moved.held else [])).model_copy(
        update={
            "label_set_id": moved.label,
            "input_namespaces": entries,
            "superseded_at": SET_AT if moved.deleted else None,
        }
    )
    _target_apart(monkeypatch, _doc(NS, 4) if moved.newer else None)
    if moved.held:
        _held_since(monkeypatch, landed)
    take = source_claims.holding_source

    @asynccontextmanager
    async def holding(org: str, namespace: str, uri: str, **kw: Any) -> Any:
        store.documents[URI] = landed  # stored once the write read the address
        async with take(org, namespace, uri, **kw):
            yield

    monkeypatch.setattr(source_claims, "holding_source", holding)
    body = KnowledgeUpsertInput(
        org=ORG,
        namespace=SHADOW,
        source_uri=URI,
        content="new text",
        title="T",
        expected_revision=moved.guard,
    )
    body._label_columns = columns = _labelled_columns(moved.kept_write)
    with _read_as(CALLER), per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)):
        if moved.refused or moved.held:
            with pytest.raises((HeadMoved, LegalHoldError)) as refused:
                await writes.handle_knowledge_upsert(body, scope=_READS_KEPT)
        else:
            out = await writes.handle_knowledge_upsert(body, scope=_READS_KEPT)
    stored = store.documents[URI]
    if moved.refused or moved.held:
        if moved.refused:
            _names_the_address_alone(refused.value)
        else:
            assert isinstance(refused.value, LegalHoldError)
        assert (removed, stored) == ([], landed)
        return
    assert (out.outcome, out.revision, removed) == ("published", landed.revision + 1, [])
    assert (stored.doc_id, stored.revision, stored.content, stored.superseded_at) == (
        out.doc_id,
        out.revision,
        "new text",
        None,
    )
    assert (stored.label_set_id, stored.input_namespaces) == (
        columns["label_set_id"],
        columns["input_namespaces"],
    )


# The refusal of a write over a version at its address the caller does not read.
_ROW_KEY_HELD = {
    "code": "VALIDATION_FAILED",
    "message": write_labels.DOCUMENT_ROW_KEY_HELD_TEXT,
    "reason": "row_key_held",
}


def _names_the_address_alone(error: Exception) -> None:
    """`error` is the address's 409 (HeadMoved), naming nothing but the address."""
    named = HeadMoved(URI)
    assert isinstance(error, HeadMoved)
    assert (str(error), error.extra) == (str(named), named.extra)


async def test_holds_unread_under_the_claim_refuse_a_write_before_a_head_its_read_would_refuse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under its claim a write reads the target's holds before it judges the head there.
    Fails when a write whose holds cannot be read under the claim answers 409 (HeadMoved)
    for another person's kept version stored since its read of the address: the holds are
    read whatever the address holds, so that 503 HOLDS_UNREADABLE, worded as the write's
    own hold check, comes first, and the kept version stays. The read before the claim
    (`_target_holds`) answers; the one under it does not."""
    from server.knowledge.domain.legal_holds import EMPTY
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    removed: list[DocumentRow] = []
    reads: list[str] = []

    async def remove_unserved(org: str, doc: DocumentRow, **_: Any) -> None:
        removed.append(doc)

    async def unreadable(org: str, namespace: str) -> Any:
        reads.append(namespace)
        if len(reads) == 1:
            return EMPTY
        raise HoldsUnreadable("the holds store did not answer")

    monkeypatch.setattr(writes, "_remove_unserved", remove_unserved)
    monkeypatch.setattr(legal_holds, "held_set", unreadable)
    landed = _doc(SHADOW, 3).model_copy(
        update={"label_set_id": KEPT, "input_namespaces": [label_scope.kept_entry(ANOTHER)]}
    )
    _target_apart(monkeypatch, None)
    take = source_claims.holding_source

    @asynccontextmanager
    async def holding(org: str, namespace: str, uri: str, **kw: Any) -> Any:
        store.documents[URI] = landed  # stored once the write read the address
        async with take(org, namespace, uri, **kw):
            yield

    monkeypatch.setattr(source_claims, "holding_source", holding)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=SHADOW, source_uri=URI, content="new text", title="T"
    )
    body._label_columns = _labelled_columns(False)
    with (
        _read_as(CALLER),
        per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)),
        pytest.raises(HoldsUnreadableError) as refused,
    ):
        await writes.handle_knowledge_upsert(body, scope=_READS_KEPT)
    assert refused.value.message == unreadable_message("retag")  # the write's own check's
    assert (removed, store.documents, store.document_inserts) == ([], {URI: landed}, 0)


# A head stored at the address once a write's label was decided and before it read the
# address, whose text the write sends (`_Moved`; the guard names the head's revision). A
# deleted, held or unread one moves at the claim: to a deleted version, or to the next
# version, which carries a source tag a hold placed since covers and the write does not
# send, or a label set the caller does not read and that is no kept one. Label 0 is a
# write under no label scope at the target, as an unlabelled `knowledge.add` or
# `knowledge.upsert` writes.
_REBUILT: dict[str, _Moved] = {
    "kept write, shared version": _Moved(True, LABELLED),
    "kept write, shared version, guarded": _Moved(True, LABELLED, guard=1),
    "own kept, newer target version": _Moved(False, KEPT, CALLER, newer=True),
    "own kept": _Moved(False, KEPT, CALLER, refused=False),
    "own kept, kept write": _Moved(True, KEPT, CALLER, refused=False),
    "deleted since": _Moved(False, LABELLED, deleted=True),
    "a hold placed since": _Moved(False, LABELLED, held=True, refused=False),
    "a hold placed since, guarded": _Moved(False, LABELLED, guard=1, held=True, refused=False),
    "unlabelled, a hold placed since": _Moved(False, 0, held=True, refused=False),
    "unlabelled, a hold placed since, guarded": _Moved(False, 0, guard=1, held=True, refused=False),
    "moved to a version not read": _Moved(False, LABELLED, unread=True),
    "moved to a version not read, guarded": _Moved(False, LABELLED, guard=1, unread=True),
    "moved to a version not read, a hold placed since": _Moved(
        False, LABELLED, held=True, refused=False, unread=True
    ),
}


def _moved_at_the_claim(
    monkeypatch: pytest.MonkeyPatch, world: Any, head: DocumentRow, moved: _Moved
) -> DocumentRow:
    """The head the rebuild reads under its claim: `head`, or for a deleted, held or unread
    case the version another writer stores between the write's read and its claim, deleted,
    carrying a source tag a hold placed since covers (`_held_since`), or carrying `OTHER`,
    a set the caller does not read."""
    if not (moved.deleted or moved.held or moved.unread):
        return head
    since = head.model_copy(
        update={
            "version": head.version + 1,
            "revision": head.revision + 1,
            "tags": [*head.tags, "source:wiki"] if moved.held else head.tags,
            "superseded_at": SET_AT if moved.deleted else None,
            "label_set_id": OTHER if moved.unread else head.label_set_id,
        }
    )
    if moved.held:
        _held_since(monkeypatch, since)
    take = source_claims.holding_source

    @asynccontextmanager
    async def holding(org: str, namespace: str, uri: str, **kw: Any) -> Any:
        world.documents[URI] = since  # stored once the write read the address
        async with take(org, namespace, uri, **kw):
            yield

    monkeypatch.setattr(source_claims, "holding_source", holding)
    return since


@pytest.mark.parametrize("case", list(_REBUILT))
async def test_a_rebuild_under_its_claim_refuses_a_head_its_read_would_refuse(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """A write of the text the address holds, with a `derived_from` list, settles
    `unchanged` before its claim and applies its list to the head under it (a rebuild).
    Fails when that head is one the write's read of the address would refuse, a shared
    version under a kept write or the caller's own kept version under a write that is not
    kept beside a newer version the caller is served, and the list applies to it: the
    rebuild answers 409 (HeadMoved), guarded or not, naming nothing but the address, and
    applies none; so does a head deleted since, which holds no text to rebuild, and one
    that moved to a version the caller does not read, which the write decides over as none
    and never rebuilds. Fails too when a head that moved at the claim to a version carrying
    a held source tag the write does not send settles as a conflict or 409, or takes the
    list: the rebuild is refused, guarded or not, labelled or not, and applies none: 423
    over a version the caller is served, and 422 `row_key_held` over one it does not read,
    decided from the target's held set. A write over the caller's own kept version, kept or
    not, with no newer version beside it rebuilds it."""
    from tests.fixtures.built_from_writes import SOURCE, BuiltFromWrites

    moved = _REBUILT[case]
    world = BuiltFromWrites(monkeypatch)
    derived = [{"source_uri": SOURCE, "revision": 2}]

    labelled = bool(moved.label)

    def body(guard: int | None = None) -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org=ORG,
            namespace=SHADOW if labelled else NS,
            source_uri=URI,
            content="page text",
            title="T",
            derived_from=derived,
            expected_revision=guard,
        )

    await writes.handle_knowledge_upsert(body())
    entries = [label_scope.kept_entry(moved.kept_by)] if moved.kept_by else []
    head = world.documents[URI].model_copy(
        update={"label_set_id": moved.label, "input_namespaces": entries}
    )
    world.documents[URI], world.effects = head, []
    if labelled:
        _target_apart(monkeypatch, _doc(NS, head.version + 1) if moved.newer else None)
    since = _moved_at_the_claim(monkeypatch, world, head, moved)
    again = body(moved.guard)
    if labelled:
        again._label_columns = _labelled_columns(moved.kept_write)
    scope = _READS_KEPT if labelled else None
    with _read_as(CALLER), per_item_scope.bound(PerItemScope(Items.ADMITTED, Rows.ADMITTED)):
        if moved.refused or moved.held:
            with pytest.raises((HeadMoved, LegalHoldError, ValidationError)) as refused:
                await writes.handle_knowledge_upsert(again, scope=scope)
            if moved.refused:
                _names_the_address_alone(refused.value)
            elif moved.unread:
                assert refused.value.to_detail() == _ROW_KEY_HELD
            else:
                assert isinstance(refused.value, LegalHoldError)
            assert (world.effects, world.documents[URI]) == ([], since)
            return
        out = await writes.handle_knowledge_upsert(again, scope=scope)
    assert (out.outcome, out.written, world.documents[URI]) == ("unchanged", False, head)
    (rebuilt,) = world.effects
    assert rebuilt.row is rebuilt.prior and rebuilt.row == head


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

    async def delete_found(
        input: KnowledgeDeleteInput, *_: Any, **__: Any
    ) -> KnowledgeDeleteOutput:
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


def _labelled_upsert(monkeypatch: pytest.MonkeyPatch, *, apart: bool = True) -> None:
    """knowledge.upsert over the wire labels its write with a set that stores it in the
    shadow (`apart`) or one that carries nothing and stores it in the target, under the
    request's scope `_UNSERVED`, whatever it reads."""
    from server.memory.domain.labels import LabelSet

    entries = ("d",) if apart else ()
    label = LabelSet(entries=entries, reach_removed=(), writer_rule="", writer_kind="")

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
    routes: Sequence[tuple[str, Any]] = (),
    raised: list[LoomServerError] | None = None,
) -> tuple[dict[str, Any], list[Any]]:
    """The answer of knowledge.upsert of `body` over the documents `pair` with the
    target's `holds`, its refusal's detail for a refusal, in one request, and every
    statement it sent to ClickHouse, which answers a read whose SQL holds a needle of
    `routes` with its rows. A refusal is added to `raised` too."""
    from server.core import ch_schema_guard, request_work
    from tests.unit.ch_fake import RecordingCH

    async def nothing_pending(**_: Any) -> dict[str, str]:
        return {}

    # The guard's ledger read is the service's own, at most once a minute, not the write's.
    monkeypatch.setattr(ch_schema_guard, "pending_tables", nothing_pending)
    ch = RecordingCH(strict=False).on("FROM loom.legal_holds", holds)
    for needle, rows in routes:
        ch.on(needle, rows)
    ch.install(monkeypatch)

    async def paired(*_: Any) -> Any:
        return pair

    monkeypatch.setattr(source_claims, "document_pair", paired)
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        try:
            answer = (await writes.handle_knowledge_upsert_op(body)).model_dump()
        except LoomServerError as e:
            answer = e.to_detail()
            if raised is not None:
                raised.append(e)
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
    embeds anything, so neither the answer nor its timing says which. Fails too when a
    hold on a live target document that the caller is not served, under a write that
    lands in the shadow where it is served no live document, lets the write through: it
    refuses the write so too."""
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
    # A live document under the other name, which the write would remove unserved.
    elsewhere = _doc(NS, 1)
    elsewhere_answer, elsewhere_sent = await _upsert_sent(
        monkeypatch,
        Pair(served=None, hidden=(elsewhere,), live=(elsewhere,)),
        [_hold(("document", URI, ""))],
        body,
    )
    assert kept_answer == held_answer == elsewhere_answer == _ROW_KEY_HELD
    assert held_sent == kept_sent == elsewhere_sent and len(held_sent) == 1  # the holds alone


@pytest.mark.legal_holds  # the target's holds read as stored
@pytest.mark.parametrize("probe", ["conflict", "draft"])
async def test_a_write_with_no_served_head_is_refused_over_a_held_hidden_other_name_document(
    monkeypatch: pytest.MonkeyPatch, probe: str
) -> None:
    """Fails when a labelled write landing in the shadow that would remove nothing, a
    guarded write at a revision the address does not hold (`conflict`) or one judged a
    draft, answers by a hold on a live target document that its caller is not served,
    where it is served no live document in the shadow: over a hidden kept version there,
    or a held hidden head there, every write is refused 422 `row_key_held` before
    anything is stored, so over the held target document it is refused alike, after the
    same statements (the target's holds, read once). With no hold it answers as it
    settles. A write landing in the target, where no kept version is stored, answers as it
    settles over a held hidden shadow document: a refusal there would say a hold."""
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    if probe == "draft":  # judged a draft, as Agent drafts judges an agent's write

        async def draft(*_: Any, **__: Any) -> str:
            return "draft"

        monkeypatch.setattr(writes, "_verdict", draft)
    store = DocumentWrites(monkeypatch)
    _shadow_apart(monkeypatch, store, None)
    revision = {"expected_revision": 3} if probe == "conflict" else {}
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T", **revision
    )
    hold = [_hold(("document", URI, ""))]
    _labelled_upsert(monkeypatch)  # lands in the shadow

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _UNSERVED_EITHER

    monkeypatch.setattr(label_scope, "scope", scope)
    kept = _doc(SHADOW, 1)
    kept_answer, kept_sent = await _upsert_sent(
        monkeypatch, Pair(served=None, hidden=(kept,), live=(kept,), kept_side=(kept,)), [], body
    )
    head = _doc(SHADOW, 1)
    head_answer, head_sent = await _upsert_sent(
        monkeypatch, Pair(served=None, hidden=(head,), live=(head,)), hold, body
    )
    target = _doc(NS, 1, removed="r1")
    store.documents[URI] = target
    pair = Pair(served=None, hidden=(target,), live=(target,))
    held_answer, held_sent = await _upsert_sent(monkeypatch, pair, hold, body)
    assert kept_answer == head_answer == held_answer == _ROW_KEY_HELD
    assert held_sent == head_sent == kept_sent and len(held_sent) == 1  # the holds alone
    assert (store.embedder.texts, store.document_inserts, store.documents) == (
        [],
        0,
        {URI: target},
    )
    free_answer, _ = await _upsert_sent(monkeypatch, pair, [], body)
    assert free_answer["outcome"] == probe
    # Landing in the target, the held hidden shadow document decides nothing here.
    _labelled_upsert(monkeypatch, apart=False)
    store.documents.clear()
    shadowed = _doc(SHADOW, 1)
    over = Pair(served=None, hidden=(shadowed,), live=(shadowed,))
    for holds in (hold, []):
        answer, _ = await _upsert_sent(monkeypatch, over, holds, body)
        assert answer["outcome"] == probe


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


def _shadow_apart(
    monkeypatch: pytest.MonkeyPatch, store: Any, doc: DocumentRow | None
) -> dict[str, DocumentRow]:
    """`doc` is the document under the shadow's name at the address, which the store holds
    by name (`DocumentStore.apart`), apart from the target's, which it keys by address
    alone. Each read of the shadow's address is logged in the store's log. Returns the
    shadow's documents by address, which the store's writes and deletes there change and
    a test may change."""
    store.apart[SHADOW] = {} if doc is None else {URI: doc}
    read = documents_repo.get_one

    async def by_name(org: str, namespace: str, uri: str, **kw: Any) -> DocumentRow | None:
        if namespace == SHADOW:
            store.log.append("shadow read")
        return await read(org, namespace, uri, **kw)

    monkeypatch.setattr(documents_repo, "get_one", by_name)
    return store.apart[SHADOW]


@pytest.mark.legal_holds  # the target's holds read as stored
@pytest.mark.parametrize("lands", ["target", "shadow"])
async def test_a_hidden_document_under_the_other_name_goes_under_the_writes_own_claim(
    monkeypatch: pytest.MonkeyPatch, lands: str
) -> None:
    """Fails when a published write whose other name holds a live document at the address
    that its caller is not served takes a claim, reads the store or the holds, or sends a
    statement that a write at an empty address does not: once published, it took the
    address's claim again and read both names there, so its timing said that a document
    the caller cannot read is there. The write removes that document under its own claim,
    which covers both names, before its row lands, deciding from the holds it read under
    the claim, and reads the other name there whatever it holds, whichever name it lands
    in: a write landing in the shadow over a target document carrying a removal entry the
    request does not hold too. The removal itself is faked; it and the read of the other
    name after it aside, which runs as private work, both writes send, read and answer
    alike."""
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    shadow = lands == "shadow"
    _labelled_upsert(monkeypatch, apart=shadow)
    if shadow:

        async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
            return _UNSERVED_EITHER

        monkeypatch.setattr(label_scope, "scope", scope)
    store = DocumentWrites(monkeypatch)
    apart = _shadow_apart(monkeypatch, store, None)
    # The other name's documents: the shadow's, held apart, or the target's, by address.
    others = store.documents if shadow else apart
    other = NS if shadow else SHADOW
    read = documents_repo.get_one

    async def logged(org: str, namespace: str, uri: str, **kw: Any) -> DocumentRow | None:
        if namespace != other:
            return await read(org, namespace, uri, **kw)
        store.log.append("other read")
        if not shadow:  # the shadow's read runs uncounted (`documents._newest`)
            return await read(org, namespace, uri, **kw)
        # The target's address, read from ClickHouse and counted in the request.
        found = await _GET_MANY(org, namespace, [uri], **kw)
        return found[0] if found else None

    monkeypatch.setattr(documents_repo, "get_one", logged)
    counted: list[bool] = []

    def target_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The target's row at URI as ClickHouse holds it, and whether the request counts
        the read."""
        if params.get("ns") != NS or URI not in params.get("uris", ()):
            return []
        counted.append(not diagnostics.codes_only())
        return [r.model_dump() for r in (others.get(URI),) if r is not None and shadow]

    removed: list[tuple[DocumentRow, Any]] = []

    async def remove_unserved(org: str, doc: DocumentRow, **kw: Any) -> None:
        removed.append((doc, kw.get("held")))
        store.log.append("removed")
        others[URI] = doc.model_copy(update={"superseded_at": SET_AT})

    monkeypatch.setattr(writes, "_remove_unserved", remove_unserved)
    nothing = Pair(served=None, hidden=(), live=())

    def body(uri: str = URI) -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org=ORG, namespace=NS, source_uri=uri, content="new text", title="T"
        )

    # The process's first labelled write fills its caches (the label set, the model).
    await _upsert_sent(monkeypatch, nothing, [], body("docs://first.md"))
    hidden = _doc(other, 1, removed="r1")
    sent: dict[str, tuple[dict[str, Any], list[Any], list[str], list[list[str]]]] = {}
    for case, pair in (("empty", nothing), ("hidden", Pair(None, (hidden,), (hidden,)))):
        apart.clear()
        store.documents.clear()
        if case == "hidden":
            others[URI] = hidden
        store.chunks.clear()
        store.log.clear()
        store.claims.takes.clear()
        counted.clear()
        routes = [("FROM loom.documents FINAL", target_rows)]
        answer, statements = await _upsert_sent(monkeypatch, pair, [], body(), routes)
        sent[case] = (answer, statements, list(store.log), store.claims.taken())
        # In the shadow, the target read again after a removal runs as private work.
        assert counted == ([True] if shadow else []) + ([False] if shadow and pair.live else [])
    (empty, empty_sent, empty_log, empty_claims) = sent["empty"]
    (answer, hidden_sent, hidden_log, hidden_claims) = sent["hidden"]
    assert answer["outcome"] == empty["outcome"] == "published"
    assert {k: v for k, v in answer.items() if k != "doc_id"} == {
        k: v for k, v in empty.items() if k != "doc_id"
    }
    if shadow:  # one statement more: the target read again after the removal (`counted`)
        target_reads = [
            i
            for i, (_, sql, p) in enumerate(hidden_sent)
            if "FROM loom.documents" in sql and (p or {}).get("ns") == NS
        ]
        del hidden_sent[target_reads[-1]]
    assert [(kind, sql) for kind, sql, _ in hidden_sent] == [
        (kind, sql) for kind, sql, _ in empty_sent
    ]
    assert _holds_reads(hidden_sent) == 2
    assert hidden_claims == empty_claims and len(empty_claims) == 1
    # The removal, then the other name read again under the claim
    # (`writes._remove_landed_over`), before the row: the target's from ClickHouse, the
    # shadow's from the store.
    removal = slice(hidden_log.index("removed"), hidden_log.index("row written"))
    assert hidden_log[removal] == ["removed", "other read"] + (
        [] if shadow else ["shadow read", "rows read"]
    )
    assert hidden_log[: removal.start] + hidden_log[removal.stop :] == empty_log
    assert empty_log.count("other read") == 1  # under the claim, whatever it holds
    ((doc, held),) = removed
    assert doc == hidden and held is not None  # the holds read under the claim decide
    landed = (apart if shadow else store.documents)[URI]
    assert (landed.namespace, landed.content, landed.superseded_at) == (
        SHADOW if shadow else NS,
        "new text",
        None,
    )
    assert others[URI].superseded_at is not None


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
async def test_a_hidden_document_under_the_other_name_the_write_cannot_remove_refuses_it(
    monkeypatch: pytest.MonkeyPatch, refusal: str, postgres: bool
) -> None:
    """Fails when a write stores its row while a live document under the other name of its
    address, which its caller is not served, stays because its removal was refused: the
    write published first and left that document, logging the refusal, so whether it was
    there decided what the write did once its row was in. The write removes it under its
    own claim before the row, and a removal that cannot finish refuses the write, which
    stores nothing, answered as over a hidden document under the name it lands in: a hold
    in the holds read under the claim or placed since 422 `row_key_held`, holds that
    cannot be read 503 as the write's own hold check words it, and a head moved since or
    one ClickHouse does not hold 409. The holds are read once before the claim, for the
    request, and once under it."""
    from server.core import request_work
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch, postgres=postgres)
    hidden = _doc(SHADOW, 1)
    apart = _shadow_apart(monkeypatch, store, hidden)
    reads = _removal_refused(monkeypatch, refusal, store)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    with (
        request_work.bind(request_work.RequestWork()),
        pytest.raises(LoomServerError) as raised,
    ):
        await writes._target_holds(ORG, NS)  # the read before the claim, as every write's
        await writes.handle_knowledge_upsert(body, scope=_UNSERVED)
    error = raised.value
    if refusal.startswith("held"):
        assert error.to_detail() == _ROW_KEY_HELD
    elif refusal.startswith("holds unreadable"):
        assert isinstance(error, HoldsUnreadableError)
        assert error.message == unreadable_message("retag")  # the write's own check's
    else:  # as the store words it under the other name too
        moved = HeadMoved(URI) if refusal == "head moved" else HeadUnpublished(URI)
        assert (error.status_code, error.to_detail()) == (409, moved.to_detail())
    assert reads == [NS, NS]
    # Nothing of the write is stored, and the hidden document stays as it was.
    assert (store.documents, store.chunks, store.document_inserts) == ({}, [], 0)
    assert apart == {URI: hidden}


# The request reads the target and the shadow's label set LABELLED.
_READS_SHADOW = label_scope.LabelScope(
    targets=(NS,), shadows={SHADOW: (LABELLED,)}, loaded={SHADOW: frozenset({LABELLED})}
)


def _removal_apart(
    monkeypatch: pytest.MonkeyPatch, store: Any, refused: dict[str, Exception] | None = None
) -> None:
    """A removal of a document deletes it in `store` under its own name (the shadow's held
    apart, `_shadow_apart`), logged in the store's log as `removed`; a removal under a
    name in `refused` meets that refusal at the store's tombstone check and removes
    nothing, but for DocumentErased: an erasure took the document first and left its
    tombstone."""

    @asynccontextmanager
    async def removal(path: str, **_: Any) -> Any:
        yield []

    async def delete_found(
        input: KnowledgeDeleteInput, namespace: str, doc: DocumentRow, *_: Any, **__: Any
    ) -> KnowledgeDeleteOutput:
        refusal = (refused or {}).get(namespace)
        if refusal is None or isinstance(refusal, DocumentErased):
            store.delete(URI, past=0, namespace=namespace)
            store.log.append("erased" if refusal else "removed")
        if refusal is not None:
            raise refusal
        return writes._delete_answer(doc, deleted=True, chunks=0)

    monkeypatch.setattr(writes, "_delete_found", delete_found)
    monkeypatch.setattr(writes.governance_journal, "removal", removal)


async def test_a_served_document_under_the_other_name_goes_once_the_write_is_published(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a published write leaves an older live document under the other name of
    its address that its caller is served, or removes it before the write's row is in:
    the address would hold two current documents, or a write refused at its row would
    have removed it. Once the row is written, that document goes."""
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch, apart=False)

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _READS_SHADOW

    monkeypatch.setattr(label_scope, "scope", scope)
    store = DocumentWrites(monkeypatch)
    served = _doc(SHADOW, 1)
    apart = _shadow_apart(monkeypatch, store, served)
    _removal_apart(monkeypatch, store)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    answer, _ = await _upsert_sent(monkeypatch, Pair(served, (), (served,)), [], body)
    assert answer["outcome"] == "published"
    stored = store.documents[URI]
    assert (stored.namespace, stored.content, stored.superseded_at) == (NS, "new text", None)
    assert apart[URI].superseded_at is not None
    assert store.log.index("row written") < store.log.index("removed")


async def test_a_hidden_document_under_the_other_name_erased_as_it_is_removed_lets_the_write_land(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write whose removal under its claim of a live document under the other
    name of its address, which its caller is not served, meets an erasure that took that
    document first is refused, or stores its row beside a live one: the erasure left the
    document's tombstone there, so the address holds one current document, the write's,
    which lands at the first revision under its own name."""
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch, apart=False)
    store = DocumentWrites(monkeypatch)
    hidden = _doc(SHADOW, 1)
    apart = _shadow_apart(monkeypatch, store, hidden)
    _removal_apart(monkeypatch, store, {SHADOW: DocumentErased()})
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    answer, _ = await _upsert_sent(monkeypatch, Pair(None, (hidden,), (hidden,)), [], body)
    assert (answer["outcome"], answer["revision"]) == ("published", 1)
    stored = store.documents[URI]
    assert (stored.namespace, stored.content, stored.revision, stored.superseded_at) == (
        NS,
        "new text",
        1,
        None,
    )
    assert apart[URI].superseded_at is not None
    assert store.log.index("erased") < store.log.index("row written")


@pytest.mark.legal_holds  # the refusal's own read of the holds as stored
async def test_a_hold_placed_since_on_a_served_other_name_document_refuses_before_the_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a hold placed on a live document under the other name of a write's
    address that its caller is served, after the write first read the target's holds and
    before its claim, lets the write store its row: the removal of that document once the
    row is published is refused, so it stays beside the row and the address holds two
    current documents. The holds the write reads under its claim refuse it 423 before the
    row, as a delete of the held document is refused, and nothing is removed or stored."""
    from server.knowledge.domain.legal_holds import EMPTY, HeldSet
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch, apart=False)

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _READS_SHADOW

    async def not_admin(*_: Any) -> bool:
        return False

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(legal_holds.authz, "row_reach", not_admin)
    reads: list[str] = []

    async def held_set(org: str, namespace: str) -> HeldSet:
        reads.append(namespace)
        return EMPTY if len(reads) == 1 else HeldSet({"crm": (1,)}, {})

    monkeypatch.setattr(legal_holds, "held_set", held_set)
    store = DocumentWrites(monkeypatch)
    served = _doc(SHADOW, 1, "source:crm")
    apart = _shadow_apart(monkeypatch, store, served)
    _removal_apart(monkeypatch, store)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    answer, _ = await _upsert_sent(
        monkeypatch, Pair(served, (), (served,)), [_hold(("source", "crm", "src-1"))], body
    )
    assert answer == {
        "code": LegalHoldError.code,
        "message": "A namespace admin has preserved this document, so it can't be deleted or "
        "moved now.",
        "namespace": NS,
        "source_uri": URI,
        "held": [URI],
        "held_count": 1,
    }
    assert reads == [NS, NS]  # before the claim, then under it
    assert (store.documents, store.document_inserts, apart) == ({}, 0, {URI: served})
    assert "removed" not in store.log


@pytest.mark.parametrize("pending", [False, True], ids=["published", "not yet published"])
async def test_a_served_other_name_document_found_only_under_the_claim_goes_after_the_row(
    monkeypatch: pytest.MonkeyPatch, pending: bool
) -> None:
    """Fails when a live document under the other name of a write's address that its
    caller is served, stored there since the write read the address and before its
    claim, stays beside the row: the claim's read, the read whose documents a hold there
    refuses the write over (423), decides that the write retires it, once the row is
    published, or for a row committed but not yet published, under the write's own claim
    before it answers."""
    from server.core.pg_lease import PublicationPending
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch, apart=False)

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _READS_SHADOW

    monkeypatch.setattr(label_scope, "scope", scope)
    store = DocumentWrites(monkeypatch)
    since = _doc(SHADOW, 1)
    apart = _shadow_apart(monkeypatch, store, since)
    _removal_apart(monkeypatch, store)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    if pending:
        insert = documents_repo.insert_many

        async def unpublished(rows: list[Any], **kw: Any) -> int:
            await insert(rows, **kw)
            raise PublicationPending

        monkeypatch.setattr(documents_repo, "insert_many", unpublished)
    # The read before the claim found nothing under either name.
    answer, _ = await _upsert_sent(monkeypatch, Pair(None, (), ()), [], body)
    outcome = answer["code"] if pending else answer["outcome"]
    assert outcome == ("PUBLICATION_PENDING" if pending else "published")
    stored = store.documents[URI]
    assert (stored.namespace, stored.content, stored.superseded_at) == (NS, "new text", None)
    assert apart[URI].superseded_at is not None
    assert store.log.index("row written") < store.log.index("removed")


async def test_a_served_other_name_document_gone_by_the_claim_takes_no_second_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a published write whose read before its claim found a live document
    under the other name of its address that its caller is served, gone by the claim,
    takes the address's claim again to retire it: only the claim's read, which finds
    nothing there, decides the retirement, so the write takes its own claim alone."""
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch, apart=False)

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _READS_SHADOW

    monkeypatch.setattr(label_scope, "scope", scope)
    store = DocumentWrites(monkeypatch)
    _shadow_apart(monkeypatch, store, None)  # deleted since the read before the claim
    retire = writes._supersede_other_name
    retired: list[tuple[str, ...]] = []

    async def supersede(*named: str) -> None:
        retired.append(named)
        await retire(*named)

    monkeypatch.setattr(writes, "_supersede_other_name", supersede)
    gone = _doc(SHADOW, 1)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    answer, _ = await _upsert_sent(monkeypatch, Pair(gone, (), (gone,)), [], body)
    assert answer["outcome"] == "published"
    assert (len(store.claims.taken()), retired) == (1, [])
    assert store.documents[URI].content == "new text"


@pytest.mark.parametrize("when", ["before the claim", "under the claim"])
async def test_holds_unread_over_a_served_held_other_name_document_refuse_as_the_write_check(
    monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Fails when holds that cannot be read while a write is refused 423 over a held live
    document under the other name of its address that its caller is served answer
    otherwise than the write's own hold check: 503 HOLDS_UNREADABLE worded `retag`, with
    nothing stored or removed, before the claim and under it."""
    from server.knowledge.domain.legal_holds import EMPTY, HeldSet
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch, apart=False)

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _READS_SHADOW

    reads: list[str] = []

    async def held_set(org: str, namespace: str) -> HeldSet:
        reads.append(namespace)
        first = len(reads) == 1 and when == "under the claim"
        return EMPTY if first else HeldSet({"crm": (1,)}, {})

    async def unread(*_: Any) -> Any:
        raise HoldsUnreadable("the holds store did not answer")

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds, "_active_holds", unread)
    store = DocumentWrites(monkeypatch)
    served = _doc(SHADOW, 1, "source:crm")
    apart = _shadow_apart(monkeypatch, store, served)
    _removal_apart(monkeypatch, store)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    answer, _ = await _upsert_sent(monkeypatch, Pair(served, (), (served,)), [], body)
    assert answer == HoldsUnreadableError(unreadable_message("retag")).to_detail()
    assert reads == ([NS] if when == "before the claim" else [NS, NS])
    assert (store.documents, store.document_inserts, apart) == ({}, 0, {URI: served})
    assert "removed" not in store.log


@pytest.mark.parametrize("hidden", ["none", "the head", "under the other name"])
async def test_an_unfinished_erasure_answers_a_write_over_a_hidden_document_as_an_empty_one(
    monkeypatch: pytest.MonkeyPatch, hidden: str
) -> None:
    """Fails when an unfinished erasure of the target answers a write over a live document
    at its address that its caller is not served, under the name the write lands in or the
    other, otherwise than a write at an empty address: the removal of that document under
    the claim meets the erasure first, and worded as a delete its 503 says the document is
    there. Each is 503, worded as the write's own store words it, holding the whole
    namespace back, and stores no row, leaving the hidden document as it was. Their
    statements differ, as a removal's own do: at an empty address the write sends its
    chunk and side rows before the store's check refuses its row, and over a hidden
    document it stops at the removal, before them."""
    from server.erasure.domain import stored_hold
    from server.knowledge.store import erasure_hold
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch, apart=False)

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _UNSERVED_EITHER

    async def hold(org: str, namespace: str, *, what: str, sessions: Any = (), **_: Any) -> None:
        """A namespace erasure of the target is unfinished."""
        erasing = [{"scope_type": "namespace", "scope_value": NS}]
        stored_hold.refuse_held(erasing, namespace, sessions, what=what)

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(erasure_hold, "hold", hold)
    store = DocumentWrites(monkeypatch)
    insert = documents_repo.insert_many

    async def held_insert(rows: list[Any], **kw: Any) -> int:
        """The store's own check, right before the insert."""
        for ns in dict.fromkeys(str(r["namespace"]) for r in rows):
            await erasure_hold.hold(ORG, ns, what="A document write")
        return int(await insert(rows, **kw))

    monkeypatch.setattr(documents_repo, "insert_many", held_insert)
    apart = _shadow_apart(monkeypatch, store, None)
    head, other = _doc(NS, 1, removed="r1"), _doc(SHADOW, 1)
    pair: Pair[DocumentRow] = Pair(None, (), ())
    if hidden == "the head":
        store.documents[URI] = head
        pair = Pair(None, (head,), (head,))
    elif hidden == "under the other name":
        apart[URI] = other
        pair = Pair(None, (other,), (other,))
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    raised: list[LoomServerError] = []
    answer, _ = await _upsert_sent(monkeypatch, pair, [], body, raised=raised)
    refused = ErasureUnfinished(
        "A document write waits for an unfinished erasure that may reach it"
    )
    assert (answer, raised[0].status_code) == (refused.to_detail(), 503)
    assert isinstance(raised[0], ErasureUnfinished) and raised[0].whole_namespace
    assert store.document_inserts == 0
    assert store.documents.get(URI) == (head if hidden == "the head" else None)
    assert apart.get(URI) == (other if hidden == "under the other name" else None)


async def test_a_rebuild_over_a_hidden_document_under_the_other_name_leaves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write of the text the address holds with a `derived_from` list, which
    settles `unchanged` and applies its list to the head under its claim (a rebuild),
    removes a live document under the other name of its address that its caller is not
    served, or answers by it: a rebuild stores no revision, so it removes nothing, and it
    rebuilds the head as at an address with no such document."""
    from tests.fixtures.built_from_writes import SOURCE, BuiltFromWrites

    world = BuiltFromWrites(monkeypatch)

    def body() -> KnowledgeUpsertInput:
        return KnowledgeUpsertInput(
            org=ORG,
            namespace=NS,
            source_uri=URI,
            content="page text",
            title="T",
            derived_from=[{"source_uri": SOURCE, "revision": 2}],
        )

    await writes.handle_knowledge_upsert(body())
    head = world.documents[URI]
    world.effects = []
    hidden = _doc(SHADOW, 1)
    apart = _shadow_apart(monkeypatch, world, hidden)
    _removal_apart(monkeypatch, world)
    world.log.clear()
    out = await writes.handle_knowledge_upsert(body(), scope=_UNSERVED)
    assert (out.outcome, out.written, world.documents[URI]) == ("unchanged", False, head)
    (rebuilt,) = world.effects
    assert rebuilt.row is rebuilt.prior and rebuilt.row == head
    assert apart == {URI: hidden}
    assert "removed" not in world.log
    assert world.log.count("shadow read") == 1  # under the claim, as every write reads it


@pytest.mark.legal_holds  # the target's holds read as stored
@pytest.mark.parametrize("served", [False, True], ids=["hidden", "served"])
async def test_a_bulk_entry_over_a_held_document_under_the_other_name_is_refused_alone(
    monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """Fails when a `knowledge.bulk_add` entry written alone in the shadow, whose write
    would remove a live document under the other name of its address that a hold covers,
    is stored, or refuses the call: that entry is refused as knowledge.upsert refuses the
    write, 422 `row_key_held` when its caller is not served the document and 423 when it
    is, and the call's other entry is stored. Nothing of the refused entry is embedded or
    stored, and the held document stays."""
    from server.core import ch_schema_guard, request_work
    from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
    from server.memory.domain.labels import Pair
    from tests.unit.ch_fake import RecordingCH
    from tests.unit.document_store_fake import DocumentWrites

    free = "docs://free.md"
    _labelled_upsert(monkeypatch)
    held = _doc(NS, 1, "source:crm", removed="" if served else "r1")

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _UNSERVED if served else _UNSERVED_EITHER

    async def pair(org: str, namespace: str, uri: str) -> Pair[DocumentRow]:
        if uri != URI:
            return Pair(None, (), ())
        return Pair(held, (), (held,)) if served else Pair(None, (held,), (held,))

    async def served_documents(org: str, namespace: str, uris: Any) -> dict[str, DocumentRow]:
        return {URI: held} if served else {}

    async def not_admin(*_: Any) -> bool:
        return False

    async def nothing_pending(**_: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(source_claims, "document_pair", pair)
    monkeypatch.setattr(source_claims, "served_documents", served_documents)
    monkeypatch.setattr(legal_holds.authz, "row_reach", not_admin)
    monkeypatch.setattr(ch_schema_guard, "pending_tables", nothing_pending)
    RecordingCH(strict=False).on(
        "FROM loom.legal_holds", [_hold(("source", "crm", "src-1"))]
    ).install(monkeypatch)
    store = DocumentWrites(monkeypatch)
    store.documents[URI] = held
    apart = _shadow_apart(monkeypatch, store, None)
    call = KnowledgeBulkAddInput(
        org=ORG,
        namespace=NS,
        entries=[{"source_uri": u, "content": "new text", "title": "T"} for u in (URI, free)],
    )
    with request_work.bind(request_work.RequestWork()):
        out = await writes.handle_knowledge_bulk_add_op(call)
    assert out.outcomes is not None
    refused, landed = out.outcomes
    assert (refused.source_uri, refused.outcome, refused.written) == (URI, "refused", False)
    assert refused.refused is not None
    if served:
        assert (refused.refused.code, refused.refused.reason) == (LegalHoldError.code, "")
    else:
        assert (refused.refused.code, refused.refused.reason) == (
            "VALIDATION_FAILED",
            "row_key_held",
        )
        assert refused.refused.message == write_labels.DOCUMENT_ROW_KEY_HELD_TEXT
    assert (landed.source_uri, landed.outcome, landed.written) == (free, "published", True)
    assert [w.source_uri for w in out.written] == [free]
    assert (list(apart), store.documents) == ([free], {URI: held})


_OTHER_NAME_HELD = [
    pytest.param("unchanged", False, False, id="unchanged-hidden"),
    pytest.param("unchanged", True, False, id="unchanged-served"),
    pytest.param("conflict", False, False, id="conflict-hidden"),
    pytest.param("conflict", True, False, id="conflict-served"),
    pytest.param("draft", False, False, id="draft-hidden"),
    pytest.param("removes", False, False, id="removes-hidden"),
    pytest.param("removes", True, False, id="removes-served"),
    pytest.param("removes", True, True, id="removes-served-admin"),
]


@pytest.mark.legal_holds  # the target's holds read as stored
@pytest.mark.parametrize(("case", "served", "admin"), _OTHER_NAME_HELD)
async def test_a_hold_on_a_document_under_the_other_name_refuses_only_a_write_that_removes_it(
    monkeypatch: pytest.MonkeyPatch, case: str, served: bool, admin: bool
) -> None:
    """Fails when a hold on a live document under the other name of a write's address
    refuses a write that removes nothing, or lets a write that would remove it embed or
    land. Beside a head under its own name that its caller is served, a write of the text
    that head holds (`unchanged`), a guarded write at another revision (`conflict`) and
    one held as a draft answer as they do with no hold. A write that would remove the
    document is refused before it embeds: 422 `row_key_held` when its caller is not served
    the document, the answer over every version at the address it does not read, and 423
    when it is, worded as a delete of the held document is, naming the hold to a namespace
    admin."""
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch, apart=False)
    if served:

        async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
            return _READS_SHADOW

        monkeypatch.setattr(label_scope, "scope", scope)
    if case == "draft":

        async def rules_for_many(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
            return {ns: review_rules_of([], "agent_drafts") for ns in namespaces}

        monkeypatch.setattr(document_rules, "rules_for_many", rules_for_many)

    async def row_reach(*_: Any) -> bool:
        return admin

    monkeypatch.setattr(legal_holds.authz, "row_reach", row_reach)
    store = DocumentWrites(monkeypatch)
    head, other = _doc(NS, 1), _doc(SHADOW, 1, "source:crm")
    store.documents[URI] = head
    apart = _shadow_apart(monkeypatch, store, other)
    fields: dict[str, Any] = {"content": "new text", "title": "T"}
    if case == "unchanged":  # guarded: an unguarded write of the same text stores it again
        fields = {"content": head.content, "title": head.title, "expected_revision": 1}
    elif case == "conflict":
        fields["expected_revision"] = 3
    body = KnowledgeUpsertInput(org=ORG, namespace=NS, source_uri=URI, **fields)
    pair = Pair(head, () if served else (other,), (head, other))

    async def answered(holds: list[dict[str, Any]]) -> dict[str, Any]:
        answer, _ = await _upsert_sent(monkeypatch, pair, holds, body)
        if draft := answer.pop("draft_id", ""):  # a fresh id for each draft
            answer["note"] = answer["note"].replace(draft, "<draft>")
        return answer

    answer = await answered([_hold(("source", "crm", "src-1"))])
    # Nothing is embedded or stored, and both documents stay as they were.
    assert (store.embedder.texts, store.document_inserts) == ([], 0)
    assert (store.documents, apart) == ({URI: head}, {URI: other})
    if case != "removes":
        assert answer["outcome"] == case
        assert answer == await answered([])
    elif served:  # 423, worded as a delete of the document is
        assert LegalHoldError.status_code == 423
        refused = {
            "code": LegalHoldError.code,
            "namespace": NS,
            "source_uri": URI,
            "held": [URI],
            "held_count": 1,
        }
        if admin:
            assert answer.pop("message").startswith(f"'{URI}' is on legal hold H-1 (")
            assert answer == refused | {"hold_ids": ["H-1"]}
        else:
            assert answer == refused | {
                "message": "A namespace admin has preserved this document, so it can't be "
                "deleted or moved now."
            }
    else:
        assert answer == _ROW_KEY_HELD


@pytest.mark.legal_holds  # the target's holds read as stored
@pytest.mark.parametrize("refusal", ["quota", "checks required", "bad base64"])
async def test_a_write_refused_before_it_stores_answers_alike_over_a_held_other_name_document(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """Fails when a write that the org's documents limit, a required regression suite or
    an original that is no base64 refuses before it stores anything answers otherwise
    over a held live document under the other name of its address that its caller is not
    served than at an address with no such document: the hold, which refuses only a write
    that would remove the document, is checked after every refusal of what the write
    sends, so the caller learns of it only at the cost of a write that is stored unless
    storing its original or embedding it fails. Both send the same statements and store
    nothing."""
    from server.core import org_quota
    from server.core.errors import ChecksRequiredError, QuotaExceededError
    from server.knowledge.app import document_gate
    from server.memory.domain.labels import Pair
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch, apart=False)  # lands in the target
    if refusal == "quota":

        async def refuse(*_: Any, **__: Any) -> None:
            raise QuotaExceededError("documents", 1, 1, 1, "2024-05-01T10:00:00+00:00")

        monkeypatch.setattr(org_quota, "refuse", refuse)
    elif refusal == "checks required":

        async def require(*_: Any) -> Any:
            raise ChecksRequiredError(())

        monkeypatch.setattr(document_gate, "require", require)
    store = DocumentWrites(monkeypatch)
    apart = _shadow_apart(monkeypatch, store, None)
    sent = {"original_bytes_b64": "not base64!"} if refusal == "bad base64" else {}
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T", **sent
    )
    empty, empty_sent = await _upsert_sent(monkeypatch, Pair(None, (), ()), [], body)
    hidden = _doc(SHADOW, 1, "source:crm")
    apart[URI] = hidden
    pair = Pair(None, (hidden,), (hidden,))
    held, held_sent = await _upsert_sent(
        monkeypatch, pair, [_hold(("source", "crm", "src-1"))], body
    )
    codes = {"quota": QuotaExceededError.code, "checks required": ChecksRequiredError.code}
    assert held == empty and empty["code"] == codes.get(refusal, ValidationError.code)
    if refusal == "bad base64":
        assert empty["message"].startswith("original_bytes_b64 is not valid base64")
    assert held_sent == empty_sent
    assert (store.embedder.texts, store.document_inserts) == ([], 0)
    assert (store.documents, apart) == ({}, {URI: hidden})


# The request reads the target, but not a target row carrying the removal entry `r1`, and
# the shadow's label set LABELLED.
_READS_SHADOW_ONLY = label_scope.LabelScope(
    targets=(NS,),
    shadows={SHADOW: (LABELLED,)},
    unheld={NS: ("r1",)},
    loaded={SHADOW: frozenset({LABELLED})},
)


@pytest.mark.legal_holds  # the target's holds read as stored
async def test_a_bulk_entry_refused_before_it_stores_answers_alike_over_a_held_other_name_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a `knowledge.bulk_add` entry written alone in the shadow beside a head
    its caller is served, which a required regression suite refuses before it stores
    anything, answers otherwise over a held live target document its caller is not
    served than over the head alone: the entry is refused as knowledge.upsert refuses
    the write, after the same statements, and the hold decides nothing. With no suite
    holding its text, the hold refuses it 422 `row_key_held`. An entry sends no
    original's bytes, and one landing in the target is written with the batch, so the
    suite, which holds the text it sends, is the refusal of what such an entry sends that
    it meets before the hold check."""
    from server.core import ch_schema_guard, request_work
    from server.core.errors import ChecksRequiredError
    from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput
    from server.knowledge.app import document_gate
    from server.memory.domain.labels import Pair
    from tests.unit.ch_fake import RecordingCH
    from tests.unit.document_store_fake import DocumentWrites

    _labelled_upsert(monkeypatch)  # lands in the shadow

    async def scope(*_: Any, **__: Any) -> label_scope.LabelScope:
        return _READS_SHADOW_ONLY

    async def require(*_: Any) -> Any:
        raise ChecksRequiredError(())

    async def served_documents(*_: Any) -> dict[str, DocumentRow]:
        return {}

    async def nothing_pending(**_: Any) -> dict[str, str]:
        return {}

    monkeypatch.setattr(label_scope, "scope", scope)
    admitted = document_gate.require
    monkeypatch.setattr(document_gate, "require", require)
    monkeypatch.setattr(source_claims, "served_documents", served_documents)
    monkeypatch.setattr(ch_schema_guard, "pending_tables", nothing_pending)
    store = DocumentWrites(monkeypatch)
    head = _doc(SHADOW, 1)
    apart = _shadow_apart(monkeypatch, store, head)
    call = KnowledgeBulkAddInput(
        org=ORG, namespace=NS, entries=[{"source_uri": URI, "content": "new text", "title": "T"}]
    )

    async def answered(pair: Pair[DocumentRow], holds: list[Any]) -> tuple[Any, list[Any]]:
        async def paired(*_: Any) -> Pair[DocumentRow]:
            return pair

        monkeypatch.setattr(source_claims, "document_pair", paired)
        ch = RecordingCH(strict=False).on("FROM loom.legal_holds", holds)
        ch.install(monkeypatch)
        with request_work.bind(request_work.RequestWork()):
            out = await writes.handle_knowledge_bulk_add_op(call)
        return out.model_dump(), [(c.kind, c.sql, c.params) for c in ch.calls]

    alone, alone_sent = await answered(Pair(head, (), (head,)), [])
    hidden = _doc(NS, 1, "source:crm", removed="r1")
    store.documents[URI] = hidden
    held, held_sent = await answered(
        Pair(head, (hidden,), (head, hidden)), [_hold(("source", "crm", "src-1"))]
    )
    assert held == alone and held_sent == alone_sent
    refused = alone["outcomes"][0]
    assert (refused["outcome"], refused["refused"]["code"]) == ("refused", "CHECKS_REQUIRED")
    monkeypatch.setattr(document_gate, "require", admitted)
    past_suite, _ = await answered(
        Pair(head, (hidden,), (head, hidden)), [_hold(("source", "crm", "src-1"))]
    )
    refused = past_suite["outcomes"][0]["refused"]
    assert (refused["code"], refused["reason"]) == ("VALIDATION_FAILED", "row_key_held")
    assert (store.embedder.texts, store.document_inserts) == ([], 0)
    assert (store.documents, apart) == ({URI: hidden}, {URI: head})


# The request reads the target, but not a target row carrying the removal entry `r1`, and
# no label set of its shadow.
_UNSERVED_EITHER = label_scope.LabelScope(
    targets=(NS,), shadows={}, unheld={NS: ("r1",)}, loaded={SHADOW: frozenset({LABELLED})}
)


@pytest.mark.parametrize("held", ["under the claim", "at the tombstone"])
async def test_a_removal_refused_after_another_went_leaves_that_one_removed_and_no_row(
    monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """Pins what a write over hidden documents under both names of its address leaves
    when it cannot remove the second. A hold in the holds read under the claim covering
    either refuses the write before either is removed. A hold placed since, which the
    store's tombstone check meets at the other name's document, refuses the write once
    the head under the name it lands in went: the head stays removed, the other name's
    document stays, and the write stores no row."""
    from server.knowledge.domain.legal_holds import EMPTY, HeldSet
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch)
    head, other = _doc(NS, 1, removed="r1"), _doc(SHADOW, 1, "source:crm")
    store.documents[URI] = head
    apart = _shadow_apart(monkeypatch, store, other)
    placed = LegalHoldError("held", namespace=NS, source_uri=URI, held=[URI], held_count=1)
    _removal_apart(monkeypatch, store, {SHADOW: placed} if held != "under the claim" else {})

    async def held_set(org: str, namespace: str) -> HeldSet:
        return HeldSet({"crm": (1,)}, {}) if held == "under the claim" else EMPTY

    monkeypatch.setattr(legal_holds, "held_set", held_set)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T"
    )
    with pytest.raises(ValidationError) as raised:
        await writes.handle_knowledge_upsert(body, scope=_UNSERVED_EITHER)
    assert raised.value.to_detail() == _ROW_KEY_HELD
    assert (store.chunks, store.document_inserts, apart) == ([], 0, {URI: other})
    if held == "under the claim":
        assert (store.documents, store.log.count("removed")) == ({URI: head}, 0)
    else:
        assert store.documents[URI].superseded_at is not None
        assert store.log.count("removed") == 1


@pytest.mark.parametrize("refusal", ["head moved", "unpublished"])
async def test_a_guarded_write_whose_other_name_document_moved_is_refused_not_a_conflict(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """Fails when a guarded write whose removal of a hidden document under the other name
    of its address meets a head moved there, or one ClickHouse does not hold, answers a
    `conflict`: that names the head under the name the write lands in, which did not
    move, here at the revision the caller sent. The write is refused 409 as the store
    words it and stores nothing. Under the Postgres authority, whose commit refuses a
    moved head."""
    from tests.unit.document_store_fake import DocumentWrites

    store = DocumentWrites(monkeypatch, postgres=True)
    hidden = _doc(SHADOW, 1)
    apart = _shadow_apart(monkeypatch, store, hidden)
    _removal_refused(monkeypatch, refusal, store)
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri=URI, content="new text", title="T", expected_revision=0
    )
    with pytest.raises(HeadMoved) as raised:
        await writes.handle_knowledge_upsert(body, scope=_UNSERVED)
    moved = HeadMoved(URI) if refusal == "head moved" else HeadUnpublished(URI)
    assert (raised.value.status_code, raised.value.to_detail()) == (409, moved.to_detail())
    assert (store.documents, store.chunks, store.document_inserts) == ({}, [], 0)
    assert apart == {URI: hidden}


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


def _names_read(monkeypatch: pytest.MonkeyPatch, *, possible: bool) -> list[str]:
    """The names each document read is sent under, in order, in an org that may hold a
    labelled row when `possible`."""
    read: list[str] = []
    inner = documents_repo.get_one

    async def get_one(org: str, namespace: str, uri: str, **kw: Any) -> DocumentRow | None:
        read.append(namespace)
        return await inner(org, namespace, uri, **kw)

    async def labels_possible(org: str) -> bool:
        return possible

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    return read


_GONE_AT = {"superseded_at": SET_AT}
# Another person's own kept version, of a set past the one a reader of the shadow reads.
_KEPT_BY_ANOTHER = {
    "label_set_id": LABELLED + 1,
    "input_namespaces": [label_scope.kept_entry("someone@acme.test")],
}
# The heads under the target and the shadow, and which of them is served to a reader who
# does not read the shadow's set and to one who does.
_MOVED_HEADS = {
    "moved": ((1, _GONE_AT), (2, {}), None, SHADOW),
    "moved, then deleted there": ((1, _GONE_AT), (2, _GONE_AT), None, SHADOW),
    "moved back, then deleted": ((3, _GONE_AT), (2, _GONE_AT), NS, NS),
    "deleted beside another person's kept version": ((2, _GONE_AT), (1, _KEPT_BY_ANOTHER), NS, NS),
    "deleted": ((1, _GONE_AT), None, NS, NS),
}


@pytest.mark.parametrize("case", list(_MOVED_HEADS))
async def test_a_tombstone_is_served_only_where_no_row_under_the_other_name_outranks_it(
    world: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Fails when a read that keeps deleted documents (`knowledge.get` with
    `include_superseded`, a read at a past time) serves the tombstone a labelled write left
    under the target when it moved the document into the shadow, to a reader who does not
    read the shadow row's set: the live row, or its later deletion, outranks that
    tombstone (`label_scope.judged_rows`), so the address answers as one that holds
    nothing. Also fails when the reads sent depend on what the address holds. A reader of
    the set is served the shadow's row, and another person's kept version decides
    nothing."""
    target, shadow, unread, read = _MOVED_HEADS[case]
    world.put(_doc(NS, target[0]).model_copy(update=target[1]))
    if shadow is not None:
        world.put(_doc(SHADOW, shadow[0]).model_copy(update=shadow[1]))
    names = _names_read(monkeypatch, possible=True)
    _scope(monkeypatch, served=False)
    served = await source_claims.served_document(ORG, NS, URI, include_superseded=True)
    assert served == (world.live[unread] if unread else None)
    assert names == [NS, SHADOW]
    _scope(monkeypatch, served=True)
    assert (
        await source_claims.served_document(ORG, NS, URI, include_superseded=True)
        == (world.live[read])
    )


async def test_an_empty_address_is_read_as_a_moved_one_is(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read that keeps deleted documents sends other reads at an address that
    holds nothing than at one whose document a labelled write moved out of the reader's
    reach, or reads the shadow in an org that holds no labelled row, where no shadow row
    can outrank a tombstone and a reader of no shadow set reads the target alone."""
    _scope(monkeypatch, served=False)
    names = _names_read(monkeypatch, possible=True)
    assert await source_claims.served_document(ORG, NS, URI, include_superseded=True) is None
    assert names == [NS, SHADOW]
    names = _names_read(monkeypatch, possible=False)
    assert await source_claims.served_document(ORG, NS, URI, include_superseded=True) is None
    assert names == [NS]


def _resolving(monkeypatch: pytest.MonkeyPatch, world: World) -> None:
    """A duplicate resolution's chunk retirement recorded in `world.acted`, and the head
    an act reads under the claim: the document under the name read, as `world` holds it."""

    async def retire(org: str, namespace: str, uri: str, **_: Any) -> None:
        world.acted.append(f"retired {namespace}")

    async def heads(org: str, namespace: str, read: dict[str, Any]) -> source_claims.Heads:
        return source_claims.Heads(
            rows={uri: world.live.get(namespace) for uri in read}, moved=frozenset()
        )

    monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", retire)
    monkeypatch.setattr(source_claims, "heads_under_claim", heads)


async def _resolve() -> KnowledgeDedupResolveOutput:
    """`knowledge.dedup_resolve` naming the address as the duplicate the call retires."""
    return await dedup.handle_knowledge_dedup_resolve(
        KnowledgeDedupResolveInput(
            org=ORG,
            namespace=NS,
            canonical_uri="docs://other.md",
            duplicate_uri=URI,
            decision="keep_canonical",
            confirm_duplicate_uri=URI,
        )
    )


@pytest.mark.parametrize(("served", "retired"), [(True, SHADOW), (False, NS)])
async def test_a_dedup_resolve_retires_the_duplicate_the_caller_is_served(
    world: World, monkeypatch: pytest.MonkeyPatch, served: bool, retired: str
) -> None:
    """Fails when the resolve retires the chunks under the namespace's own name alone: the
    labelled duplicate the caller was shown stays searchable while the answer names it
    superseded, and where the address holds a document under each name it retires the one
    the caller is not served."""
    _resolving(monkeypatch, world)
    world.put(_doc(SHADOW, 2))
    if not served:
        world.put(_doc(NS, 1))
    _scope(monkeypatch, served=served)
    out = await _resolve()
    assert (out.superseded_uri, world.acted) == (URI, [f"retired {retired}"])
    world.acted.clear()
    world.put(_doc(NS, 1))
    out = await _resolve()
    assert (out.superseded_uri, world.acted) == (URI, [f"retired {retired}"])


async def test_a_dedup_resolve_leaves_a_hidden_documents_chunks_and_answers_as_for_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the resolve retires the chunks of a document under the namespace that the
    caller is not served: a side effect on a row its labels hide. The answer is the one
    for an address with no document, whose orphan chunks it retires."""
    _resolving(monkeypatch, world)
    _scope(monkeypatch, served=False, unheld="r9")
    missing = await _resolve()
    assert world.acted == [f"retired {NS}"]
    world.acted.clear()
    world.put(_doc(NS, 2, removed="r9"))
    hidden = await _resolve()
    assert hidden.model_dump_json() == missing.model_dump_json()
    assert (world.acted, list(world.live)) == ([], [NS])


async def test_a_dedup_resolve_of_a_protected_shadow_document_is_refused_to_an_agent(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the served shadow document goes unjudged (the head read under the
    namespace's own name is none): the agent retires a document a person protected."""
    _resolving(monkeypatch, world)
    world.put(_doc(SHADOW, 2, protected_by=PERSON))
    _scope(monkeypatch, served=True)
    with pytest.raises(DocumentLockedError):
        await _resolve()
    assert world.acted == []


@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "read"])
async def test_a_dedup_resolve_judges_a_deleted_document_only_when_the_caller_reads_it(
    world: World, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """A person protected the document, then deleted it. Fails when an agent's resolve at
    its address is refused for a deleted document the caller's labels hide, where an
    empty address is resolved (the refusal would confirm the document), or is resolved
    for one the caller reads, which the person's protection still covers."""
    _resolving(monkeypatch, world)
    _scope(monkeypatch, served=False, unheld="r9")
    empty = await _resolve()
    retired = list(world.acted)
    deleted = _doc(NS, 2, protected_by=PERSON, removed="r9" if hidden else "")
    world.put(deleted.model_copy(update={"superseded_at": SET_AT}))
    if not hidden:
        with pytest.raises(DocumentLockedError):
            await _resolve()
        return
    assert (await _resolve()).model_dump() == empty.model_dump()
    assert world.acted == retired * 2  # the address's orphan chunks go, as for none


@dataclass
class Edits:
    stored: list[tuple[str, str]] = field(default_factory=list)  # (head's name, row's name)
    admitted: list[str] = field(default_factory=list)  # the names whose suites admitted
    reindexed: list[tuple[str, bool]] = field(default_factory=list)  # (name, duplicate hints)


@pytest.fixture
def edits(world: World, monkeypatch: pytest.MonkeyPatch) -> Edits:
    """`knowledge.update_metadata` over `world`, its steps past the judge recorded: the
    suites' admission of a changed title, the stored row and a reindex."""
    e = Edits()
    _resolving(monkeypatch, world)

    async def kept(*_: Any, **__: Any) -> None:
        return None

    async def no_links(*_: Any, **__: Any) -> None:
        return None

    async def require(org: str, namespace: str, uri: str, sha: str) -> Any:
        e.admitted.append(namespace)
        return SimpleNamespace(held=())

    async def store_edit(live: DocumentRow, row: dict[str, Any], *_: Any, **__: Any) -> None:
        e.stored.append((live.namespace, row["namespace"]))

    async def after_publish(ctx: Any) -> AnchorOutcome:
        return AnchorOutcome()

    async def upsert(body: KnowledgeUpsertInput, **kw: Any) -> Any:
        e.reindexed.append((body.namespace, kw.get("duplicate_hints", True)))
        return SimpleNamespace(chunks_superseded=1, revision=3)

    monkeypatch.setattr(legal_holds, "assert_tags_kept", kept)
    monkeypatch.setattr(writes.link_targets, "resolve", no_links)
    monkeypatch.setattr(writes.document_gate, "require", require)
    monkeypatch.setattr(writes, "_store_edit", store_edit)
    monkeypatch.setattr(writes.document_effects, "after_publish", after_publish)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    return e


async def _edit(**fields: Any) -> Any:
    return await writes._update_metadata(
        KnowledgeUpdateMetadataInput(org=ORG, namespace=NS, source_uri=URI, **fields)
    )


async def test_a_metadata_edit_of_a_served_shadow_document_is_stored_under_the_shadow(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the edit reads the namespace's own name alone (a labelled document
    answers 404), stores or reindexes it under another name than the one it is stored
    under, or has its new title admitted by the shadow's suites, which no one sets, in
    place of the target's."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    out = await _edit(title="New", reindex=True)
    assert (out.updated, out.title, out.revision) == (True, "New", 3)
    assert (edits.stored, edits.admitted) == ([(SHADOW, SHADOW)], [NS])
    # The reindex answers no duplicate hint, which the edit does not serve.
    assert edits.reindexed == [(SHADOW, False)]
    assert world.rules_read == [{NS}]  # judged by the target's rules


async def test_a_metadata_edit_of_a_hidden_document_answers_as_for_a_missing_one(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the edit acts on a document the caller's labels hide: a target document
    carrying a removal the caller does not hold, or a shadow document of a label set it
    does not read. Each answers the 404 of an address with no document."""
    _scope(monkeypatch, served=False, unheld="r9")
    with pytest.raises(HTTPException) as missing:
        await _edit(title="New")
    for doc in (_doc(NS, 2, removed="r9"), _doc(SHADOW, 3)):
        world.live.clear()
        world.put(doc)
        with pytest.raises(HTTPException) as hidden:
            await _edit(title="New")
        assert (hidden.value.status_code, hidden.value.detail) == (404, missing.value.detail)
    assert (edits.stored, edits.reindexed) == ([], [])


def _person_or_agent(monkeypatch: pytest.MonkeyPatch, actor: str) -> None:
    """The call's actor, over HTTP, where a person may protect a document or show its
    hidden passages; the fleet runs the migration that stores the passages shown."""

    async def fleet() -> None:
        return None

    monkeypatch.setattr(document_rules, "review_actor", lambda: actor)
    monkeypatch.setattr(document_rules.invocation, "call_transport", lambda: "http")
    monkeypatch.setattr(writes.hidden_visible, "require_fleet", fleet)


async def _answered(**fields: Any) -> tuple[Any, ...]:
    """What the caller of the edit sees: the answer, or the refusal's class, status and
    text."""
    try:
        out = await _edit(**fields)
    except Exception as e:  # noqa: BLE001 — every refusal is compared whole
        status = getattr(e, "status_code", None) or getattr(e, "http_status", None)
        return (type(e).__name__, status, getattr(e, "detail", None), str(e))
    return ("answer", out.model_dump())


async def test_the_audit_row_of_a_shadow_documents_shown_passages_names_its_target(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the `knowledge.hidden_visible` audit row of a person's choice of hidden
    passages on a served shadow document is filed under the shadow, whose audit list no
    one reads as the document's, in place of the target the call named."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    _person_or_agent(monkeypatch, PERSON)
    plan = writes.hidden_visible.VisibleEdit(
        fields={
            "hidden_visible": [],
            "hidden_visible_by": PERSON,
            "hidden_visible_at": SET_AT,
            "hidden_reviewed": ["s1"],
        },
        flags=None,
        visible=(),
    )
    emitted: list[tuple[str, dict[str, Any]]] = []

    async def shown_plan(*_: Any) -> Any:
        return plan

    async def emit(event: str, **kw: Any) -> None:
        emitted.append((event, kw))

    monkeypatch.setattr(writes, "_shown_plan", shown_plan)
    monkeypatch.setattr(writes.audit, "emit", emit)
    await _edit(hidden_visible="all_current")
    assert edits.stored == [(SHADOW, SHADOW)]
    shown = [kw for event, kw in emitted if event == "knowledge.hidden_visible"]
    assert [(kw["namespace"], kw["subject"]["source_uri"]) for kw in shown] == [(NS, URI)]


@pytest.mark.parametrize("actor", [AGENT, PERSON], ids=["agent", "person"])
@pytest.mark.parametrize(
    "sent",
    [{"protected": True}, {"protected": False}, {"hidden_visible": "all_current"}],
    ids=["protect", "unprotect", "hidden_visible"],
)
async def test_a_protection_or_visibility_edit_of_a_hidden_document_answers_as_a_missing_one(
    world: World,
    edits: Edits,
    monkeypatch: pytest.MonkeyPatch,
    actor: str,
    sent: dict[str, Any],
) -> None:
    """`protected` and `hidden_visible` refuse an agent and check a person's right on the
    document: fails when either answers a document the caller's labels hide (a target
    document carrying a removal it does not hold, a shadow document of a set it does not
    read) other than as an address with no document, which would confirm it exists."""
    _person_or_agent(monkeypatch, actor)
    _scope(monkeypatch, served=False, unheld="r9")
    missing = await _answered(**sent)
    for doc in (_doc(NS, 2, removed="r9"), _doc(SHADOW, 3, protected_by=PERSON)):
        world.live.clear()
        world.put(doc)
        assert await _answered(**sent) == missing
    assert edits.stored == []


PROTECTOR = f"human:{ANOTHER}"  # set the protection: a person neither actor is


def _remover(monkeypatch: pytest.MonkeyPatch, *, admin: bool) -> list[str]:
    """A removal's checks: no spelling ties the caller to PROTECTOR, the server is not
    a single user's, and the caller administers the target when `admin`, as the gate
    answers, which refuses every caller a derived shadow. The namespaces asked, in order."""
    reached: list[str] = []

    async def row_reach(org: str, namespace: str, role: Any) -> bool:
        reached.append(namespace)
        return admin and not naming.is_reserved_name(namespace)

    async def subject_aliases(org: str, subject: str) -> list[str]:
        return [subject]

    monkeypatch.setattr(protection.authz, "row_reach", row_reach)
    monkeypatch.setattr(protection.aliases, "subject_aliases", subject_aliases)
    monkeypatch.setattr(protection, "single_user_person", lambda: "")
    return reached


@pytest.mark.parametrize("actor", [AGENT, PERSON], ids=["agent", "person"])
@pytest.mark.parametrize("protected", [True, False], ids=["set", "unset"])
async def test_a_protection_edit_of_a_hidden_document_another_person_protected_is_missing(
    world: World,
    edits: Edits,
    monkeypatch: pytest.MonkeyPatch,
    actor: str,
    protected: bool,
) -> None:
    """Another person protected the document, and the caller administers the target.
    Fails when a document the caller's labels hide (a target row carrying a removal it
    does not hold, a shadow row of a set it does not read) is answered other than as an
    address with no document: an agent's 403, a person's unchanged answer or removal, or
    any check of who may remove it, which would confirm it exists."""
    _person_or_agent(monkeypatch, actor)
    _scope(monkeypatch, served=False, unheld="r9")
    reached = _remover(monkeypatch, admin=True)
    missing = await _answered(protected=protected)
    assert missing[:2] == ("HTTPException", 404)
    for doc in (
        _doc(NS, 2, removed="r9", protected_by=PROTECTOR),
        _doc(SHADOW, 3, protected_by=PROTECTOR),
    ):
        world.live.clear()
        world.put(doc)
        assert await _answered(protected=protected) == missing
    assert (edits.stored, reached) == ([], [])


@pytest.mark.parametrize("admin", [True, False], ids=["admin", "not admin"])
async def test_a_removal_of_a_served_shadow_documents_protection_is_judged_in_its_target(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch, admin: bool
) -> None:
    """A labelled document is administered in its target, the namespace a grant names.
    Fails when the removal asks whether the caller administers the derived shadow that
    stores the document, which the gate refuses every caller, so no admin removes the
    protection; or when the refusal names the shadow."""
    world.put(_doc(SHADOW, 2, protected_by=PROTECTOR))
    _scope(monkeypatch, served=True)
    _person_or_agent(monkeypatch, PERSON)
    reached = _remover(monkeypatch, admin=admin)
    if admin:
        out = await _edit(protected=False)
        assert out.updated and edits.stored == [(SHADOW, SHADOW)]
    else:
        with pytest.raises(AuthInsufficientError) as refused:
            await _edit(protected=False)
        assert refused.value.extra == {
            "reason": "protection_owner",
            "can_remove": [PROTECTOR, f"admins of {NS}"],
        }
        assert SHADOW not in refused.value.message and edits.stored == []
    assert reached == [NS]


@pytest.mark.parametrize("protected", ["prefix", "document"])
async def test_an_agents_metadata_edit_of_a_protected_shadow_document_is_refused(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch, protected: str
) -> None:
    """A document stored in the shadow is judged by its target's rules: fails when an
    agent's edit of one under a protected prefix of the target, or protected one by one,
    is stored, or is judged by the shadow's rules, which no one sets."""
    if protected == "prefix":
        world.prefixes[NS] = ["docs://"]
        world.put(_doc(SHADOW, 2))
    else:
        world.put(_doc(SHADOW, 2, protected_by=PERSON))
    _scope(monkeypatch, served=True)
    with pytest.raises(DocumentLockedError) as refused:
        await _edit(title="New")
    assert refused.value.status_code == 423
    assert edits.stored == [] and world.rules_read and all(r == {NS} for r in world.rules_read)


async def test_a_metadata_edit_of_a_shadow_document_refuses_a_replaces_entry(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document stored apart from the target replaces none of the target's, as a labelled
    write's `replaces` is refused: fails when the edit links it."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    with pytest.raises(ValidationError):
        await _edit(replaces=["docs://old.md"])
    assert edits.stored == []


async def test_an_empty_replaces_on_a_shadow_document_changes_nothing(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shadow document holds no `replaces` link, so an empty list clears none, as a
    labelled write's empty list is taken: fails when the edit refuses it, or plans a
    relink, whose effects would run under the target's name over the shadow's row."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    sent: list[Any] = []

    async def resolve(*_: Any, replaces: Any = None, **__: Any) -> None:
        sent.append(replaces)

    monkeypatch.setattr(writes.link_targets, "resolve", resolve)
    out = await _edit(replaces=[])
    assert (out.outcome, out.updated, edits.stored, sent) == ("unchanged", False, [], [None])


def _moved_by_another_writer(monkeypatch: pytest.MonkeyPatch, world: World) -> DocumentRow:
    """The head another writer stores at the address in the shadow, under a label set the
    caller does not read, once the edit has read the served document and before it takes
    the source's claim. The head under the claim is read as written (`heads_under_claim`),
    from what `world` holds then."""
    hidden = _doc(SHADOW, 3).model_copy(
        update={"label_set_id": LABELLED + 1, "description": "hidden"}
    )
    take = source_claims.holding_source

    @asynccontextmanager
    async def holding(org: str, namespace: str, uri: str, **kw: Any) -> Any:
        world.put(hidden)
        async with take(org, namespace, uri, **kw):
            yield

    async def many(org: str, namespace: str, uris: Any, **_: Any) -> list[DocumentRow]:
        doc = world.live.get(namespace)
        return [doc] if doc is not None and doc.source_uri in uris else []

    monkeypatch.setattr(source_claims, "holding_source", holding)
    monkeypatch.setattr(source_claims, "heads_under_claim", _HEADS_UNDER_CLAIM)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", many)
    return hidden


@pytest.mark.parametrize("expected_revision", [None, 2])
async def test_a_metadata_edit_whose_head_moved_to_a_hidden_label_answers_as_for_a_missing_one(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch, expected_revision: int | None
) -> None:
    """The edit's label check before the claim does not cover the head read under it: fails
    when the edit is judged and stored over a head of a label set the caller does not read,
    or answers that head's fields, or its revision as a conflict, in place of the 404 of an
    address with no document."""
    _scope(monkeypatch, served=True)
    with pytest.raises(HTTPException) as missing:
        await _edit(title="New")
    world.put(_doc(SHADOW, 2))
    _moved_by_another_writer(monkeypatch, world)
    with pytest.raises(HTTPException) as hidden:
        await _edit(title="New", expected_revision=expected_revision)
    assert (hidden.value.status_code, hidden.value.detail) == (404, missing.value.detail)
    assert (edits.stored, world.rules_read) == ([], [])


async def test_a_conflict_after_the_head_moved_names_no_head_the_caller_does_not_read(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit refused over a head that moved (`HeadMoved`) answers a guarded edit's
    conflict with the head read now: fails when it names the revision of a head stored
    since under a label set the caller does not read, or notes it as a head ClickHouse
    does not hold: the reads that choose the refusal (`head_refusal`) find it in
    ClickHouse at its head's version."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    hidden = _doc(SHADOW, 3).model_copy(update={"label_set_id": LABELLED + 1})

    async def refused(live: DocumentRow, row: dict[str, Any], *_: Any, **__: Any) -> None:
        world.put(hidden)
        raise HeadMoved(URI)

    async def head_versions(org: str, namespace: str, uris: Any) -> dict[str, int]:
        return {URI: hidden.version}

    async def head_columns(org: str, namespace: str, uris: Any, *_: Any, **__: Any) -> Any:
        return {URI: {"source_uri": URI, "version": hidden.version, "superseded_at": None}}

    monkeypatch.setattr(writes, "_store_edit", refused)
    monkeypatch.setattr(documents_repo, "head_versions", head_versions)
    monkeypatch.setattr(documents_repo, "head_columns", head_columns)
    out = await _edit(title="New", expected_revision=2)
    assert out.conflict and out.current is not None
    assert (out.current.revision, out.current.content_sha256) == (0, "")
    assert out.note == ""


@pytest.mark.parametrize("expected_revision", [None, 2])
async def test_an_edit_refused_at_its_commit_reads_the_head_under_the_name_its_row_is_stored(
    world: World, edits: Edits, monkeypatch: pytest.MonkeyPatch, expected_revision: int | None
) -> None:
    """Fails when the reads that choose the refusal of an edit whose row the commit refused
    (`head_refusal`) ask about the head under the target's name for a row stored in the
    derived shadow: the shadow's head, which ClickHouse does not hold, is missed, so the
    409 loses its reason and a guarded edit's `conflict` its note."""
    world.put(_doc(SHADOW, 2))
    _scope(monkeypatch, served=True)
    head = 5  # the shadow's head: above its row, at a version ClickHouse does not hold
    asked: list[tuple[str, str]] = []

    async def refused(live: DocumentRow, row: dict[str, Any], *_: Any, **__: Any) -> None:
        raise HeadMoved(URI)

    async def head_versions(org: str, namespace: str, uris: Any) -> dict[str, int]:
        asked.append(("version", namespace))
        return {URI: head} if namespace == SHADOW else {}

    async def head_columns(org: str, namespace: str, uris: Any, *_: Any, **__: Any) -> Any:
        asked.append(("row", namespace))
        return {URI: {"source_uri": URI, "version": 2, "superseded_at": None}}

    monkeypatch.setattr(writes, "_store_edit", refused)
    monkeypatch.setattr(documents_repo, "head_versions", head_versions)
    monkeypatch.setattr(documents_repo, "head_columns", head_columns)
    if expected_revision is None:
        with pytest.raises(HeadUnpublished) as refusal:
            await _edit(title="New")
        assert refusal.value.to_detail()["reason"] == "head_unpublished"
    else:
        out = await _edit(title="New", expected_revision=expected_revision)
        assert out.conflict
        assert out.note == mark_notes.refusal_text("conflict_unpublished", uri=URI)
    assert asked == [("version", SHADOW), ("row", SHADOW), ("version", SHADOW)]
