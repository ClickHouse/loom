"""A bulk document write decides over each document as its caller is served it. A
`knowledge.bulk_add` entry over a head under a removal its caller does not hold settles,
is judged, inherits and answers as over no document, before its claims and under them,
and that head goes under the claim before the entry's row lands above it, its revision
numbered past it: the batch removes every such head at once, before it stores any draft.
An entry over such a head that a hold keeps is refused 422 `row_key_held` alone, as a
single write is; one whose head's removal the store refuses answers as a single write
does (`row_key_held` for a hold placed since, its own 409 or a guarded write's conflict
for a moved head), and the other entries land. Holds the store cannot read and an
unfinished erasure refuse the whole call, and the heads removed alone before such a
refusal stay removed. `knowledge.bulk_delete` deletes the document
its caller is served where it is stored, the target's derived shadow included and first,
then the older one under the other name it reads, judged with it, and answers a document
its caller is not served, live or the target's deleted head, as a missing one, judging and
counting none of it and sending the statements a missing one sends, its store figures held
back where the org may hold a labelled row; a live one goes after the call's passes as
private work, as `knowledge.delete` removes it, a pass committed with its publication owed
included, and one a hold keeps or whose removal fails stays, the answer unchanged. The
internal callers that delete whatever a reader may see still delete it. The documents live
in memory (`document_store_fake` for the writes, a namespace-keyed shelf for the deletes)
under a label scope that hides a removal entry or serves the shadow's label set."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.core import ch, diagnostics, governance_journal, label_scope, naming, pg, request_work
from server.core.errors import (
    DocumentLockedError,
    ErasureUnfinished,
    HoldsUnreadableError,
    LegalHoldError,
    LoomServerError,
)
from server.core.pg_lease import PublicationPending
from server.core.store import governance_outbox
from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput, KnowledgeBulkDeleteInput
from server.knowledge.api.ops_knowledge import knowledge_bulk_delete
from server.knowledge.app import document_effects, document_rules, drafts, legal_holds
from server.knowledge.app import writes as kh
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.legal_holds import Hold, HoldsUnreadable, Target, hold_label
from server.knowledge.domain.review_rules import review_rules_of
from server.knowledge.store import chunks as knowledge_repo
from server.knowledge.store import datasets as datasets_repo
from server.knowledge.store import document_drafts, erasure_hold
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved, HeadUnpublished
from server.memory.app import labels as write_labels
from server.settings import settings
from tests.unit.document_store_fake import DocumentWrites
from tests.unit.source_claims_fake import claims as claims  # the fixture

ORG, NS = "o", "n"
SHADOW = naming.shadow_of(NS)
URI, OTHER, THIRD = "docs://plan.md", "docs://other.md", "docs://notes.md"
LABELLED = 7  # the shadow's label set
UNREAD = LABELLED + 1  # a label set of the shadow the caller does not read
REMOVAL = "fin#0:default_label"  # a removal entry of the target the caller does not hold
AGENT = "sa:writer"
PERSON = "human:ada@example.com"
SET_AT = datetime(2030, 1, 1)
JOURNAL_REMOVAL = governance_journal.removal  # the journal's, which the fixtures stub


def _lacks_the_removal(monkeypatch: pytest.MonkeyPatch, *, shadow_served: bool = False) -> None:
    """The caller's label scope of the target leaves out a row carrying REMOVAL, and reads
    the shadow's label set LABELLED when `shadow_served`. Its loader read the shadow's
    sets, so no head's set is read by its id."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        return label_scope.LabelScope(
            targets=targets,
            shadows={SHADOW: (LABELLED,)} if shadow_served else {},
            unheld={NS: (REMOVAL,)},
            loaded={SHADOW: frozenset({LABELLED, UNREAD})},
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


@dataclass
class Removed:
    """What a batch's removal of the documents its caller is not served did."""

    tombstones: list[DocumentRow] = field(default_factory=list)  # each one written
    commits: int = 0  # the commits sent that carried tombstones, refused ones too
    holds_read: int = 0  # the reads of the target's holds, failed ones too
    filed: list[tuple[str, str]] = field(default_factory=list)  # each record's path, name
    # Whether each commit of tombstones went with sequential reads.
    sequential: list[bool] = field(default_factory=list)

    def of(self) -> list[tuple[str, str, int]]:
        """Each tombstone's address, document and revision."""
        return [(t.source_uri, t.doc_id, t.revision) for t in self.tombstones]


def _removing(
    monkeypatch: pytest.MonkeyPatch,
    store: DocumentWrites,
    *,
    held: frozenset[str] = frozenset(),
    holds_unread: bool = False,
    refused: frozenset[str] = frozenset(),
    refusal: Callable[[str], Exception] = HeadMoved,
) -> Removed:
    """The removal of documents a caller is not served at the stores' seams: the target's
    holds cover each address of `held`, or cannot be read with `holds_unread`; a tombstone
    lands in `store`, or the store refuses a commit that carries one of an address of
    `refused` with `refusal` of that address, writing none of it; and its effects, chunk
    counts and datasets are none."""
    r = Removed()
    insert_many = documents_repo.insert_many  # the store's

    async def tombstones_too(rows: list[Any], **kw: Any) -> int:
        if gone := [DocumentRow(**row) for row in rows if row["superseded_at"] is not None]:
            r.commits += 1
            r.sequential.append(ch.sequential_reads_active())
            if stays := [t.source_uri for t in gone if t.source_uri in refused]:
                raise refusal(stays[0])
            r.tombstones.extend(gone)
        return await insert_many(rows, **kw)

    async def held_set(org: str, namespace: str) -> Any:
        assert namespace == NS, "the target's holds"
        r.holds_read += 1
        if holds_unread:
            raise HoldsUnreadable("the read was cut off")
        return SimpleNamespace(covers=lambda names, uri: uri in held)

    async def no_chunks(*_: Any, **__: Any) -> dict[str, int]:
        return {}

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    @asynccontextmanager
    async def removal(path: str, *, namespace: str, **_: Any) -> Any:
        r.filed.append((path, namespace))
        yield []

    monkeypatch.setattr(documents_repo, "insert_many", tombstones_too)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(knowledge_repo, "count_active_by_uri", no_chunks)
    monkeypatch.setattr(datasets_repo, "forget_published", nothing)
    monkeypatch.setattr(document_effects, "after_delete_many", nothing)
    monkeypatch.setattr(governance_journal, "removal", removal)
    return r


def _hide(store: DocumentWrites, uri: str = URI, /, **more: Any) -> DocumentRow:
    """The document at `uri` carries REMOVAL, a protection-free setting of its own and
    another writer's authorship."""
    held = store.documents[uri]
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
    store.documents[uri] = hidden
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
    over_hidden, at_empty = out.outcomes or []
    assert over_hidden.model_dump(exclude={"source_uri", "revision"}) == at_empty.model_dump(
        exclude={"source_uri", "revision"}
    )
    if not at_empty.written:  # a conflict, as at an empty address: the head stays
        assert (over_hidden.outcome, over_hidden.revision) == ("conflict", 0)
        assert (removed.tombstones, store.documents[URI]) == ([], hidden)
        return
    assert (over_hidden.outcome, over_hidden.revision) == ("published", hidden.revision + 1)
    assert [w.source_uri for w in out.written] == [URI, OTHER] and out.unchanged == []
    assert removed.of() == [(URI, hidden.doc_id, hidden.revision)]
    assert removed.tombstones[0].version > hidden.version
    assert removed.filed == [("knowledge.delete", NS)]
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
        assert (removed.tombstones, store.documents[URI]) == ([], landed[0])
        return
    assert (o.outcome, o.revision) == ("published", 3)
    assert removed.of() == [(URI, landed[0].doc_id, 2)]
    assert store.documents[URI].reach_removed == [] and store.documents[URI].content == "new text"


def _held_refusal(uri: str) -> dict[str, Any]:
    """The outcome of an entry refused as a single write over a document at `uri` that the
    caller is not served and may not land on or remove is: 422 `row_key_held`, which
    names no hold."""
    return kh._refused_as_alone(uri, kh._row_key_held()).model_dump()


def test_a_batch_removes_the_heads_its_caller_is_not_served_at_once_and_refuses_a_held_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three entries over heads under a removal their caller does not hold, a hold
    covering one of them. Fails when the entry over the held head stores anything or
    answers other than a single write's `row_key_held`, when the other entries do not
    land, or when the batch reads the holds, commits tombstones or files a record once per
    head: the holds are read once before the checks and once under the claims, one commit
    tombstones the two other heads, and each of their entries lands above what its address
    holds, its revision numbered past its head."""
    store = DocumentWrites(monkeypatch)
    third = "docs://third.md"
    _bulk(URI, OTHER, third)
    kept, gone = _hide(store), [_hide(store, OTHER), _hide(store, third)]
    removed = _removing(monkeypatch, store, held=frozenset({URI}))
    _lacks_the_removal(monkeypatch)
    entries = [{"source_uri": u, "content": "new text", "title": "T"} for u in (URI, OTHER, third)]
    out = asyncio.run(
        kh.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": entries})
        )
    )
    first, *rest = out.outcomes or []
    assert first.model_dump() == _held_refusal(URI)
    assert [(o.source_uri, o.outcome, o.revision) for o in rest] == [
        (g.source_uri, "published", g.revision + 1) for g in gone
    ]
    assert [w.source_uri for w in out.written] == [OTHER, third]
    assert (removed.holds_read, removed.commits) == (2, 1)
    assert removed.of() == [(g.source_uri, g.doc_id, g.revision) for g in gone]
    assert removed.filed == [("knowledge.delete", NS)]
    assert store.documents[URI] == kept
    assert all(store.documents[g.source_uri].version > g.version for g in gone)


def test_a_batch_reads_after_its_own_removal_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The batch removes a head its caller is not served, then reads what the address
    holds to number the entry's row past it. Fails when the removal or that read goes
    without sequential consistency (`own_write_reads`): a replica behind the removal's
    commit answers the head the tombstone went over, and the entry's row, numbered past
    that head, lands below the tombstone, so the address reads as deleted."""
    store = DocumentWrites(monkeypatch)
    _bulk(URI)
    _hide(store)
    removed = _removing(monkeypatch, store)
    _lacks_the_removal(monkeypatch)
    get_many_by_uris = documents_repo.get_many_by_uris
    after: list[tuple[list[str], bool]] = []  # each read of heads once the removal committed

    async def noted(org: str, namespace: str, uris: list[str], **kw: Any) -> list[DocumentRow]:
        if removed.tombstones:
            after.append((list(uris), ch.sequential_reads_active()))
        return await get_many_by_uris(org, namespace, uris, **kw)

    monkeypatch.setattr(documents_repo, "get_many_by_uris", noted)
    entries = [{"source_uri": URI, "content": "new text", "title": "T"}]
    asyncio.run(
        kh.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": entries})
        )
    )
    assert len(removed.tombstones) == 1 and removed.sequential == [True]
    assert after[0] == ([URI], True)
    assert store.documents[URI].version > removed.tombstones[0].version


# How the store refuses the tombstone of a head the caller is not served, for that head.
_STAYS: dict[str, Callable[[str], LoomServerError]] = {
    "moved": HeadMoved,
    "unpublished": HeadUnpublished,
    "held since": lambda uri: LegalHoldError("on hold", namespace=NS, held=[uri]),
}


def _bulk_new(*entries: tuple[str, int | None]) -> Any:
    """knowledge.bulk_add of new text at each (address, expected revision)."""
    body = [
        {"source_uri": u, "content": "new text", "title": "T", "expected_revision": expected}
        for u, expected in entries
    ]
    return asyncio.run(
        kh.handle_knowledge_bulk_add(
            KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": body})
        )
    )


@pytest.mark.parametrize("why", list(_STAYS))
@pytest.mark.parametrize("stays", ["one head", "every head"])
def test_an_entry_whose_head_stays_answers_as_a_single_write_and_the_others_land(
    monkeypatch: pytest.MonkeyPatch, stays: str, why: str
) -> None:
    """The store refuses the tombstone of a head the caller is not served, and with it
    the batch's one commit of them: the head moved since the claims' read, ClickHouse does
    not hold it, or a hold placed since keeps it. Fails when an entry over a head that
    stays stores anything or answers other than a single write whose removal is refused
    (its own 409, `head_unpublished` included, or 422 `row_key_held` for a hold), or when
    that head's refusal refuses an entry whose head the store lets go: each head is
    removed alone after the refused commit, and the entries over those that went land
    above their tombstones."""
    store = DocumentWrites(monkeypatch)
    _bulk(URI, OTHER)
    hidden = {URI: _hide(store), OTHER: _hide(store, OTHER)}
    refused = frozenset({URI}) if stays == "one head" else frozenset(hidden)
    removed = _removing(monkeypatch, store, refused=refused, refusal=_STAYS[why])
    _lacks_the_removal(monkeypatch)
    out = _bulk_new((URI, None), (OTHER, None))
    by_uri = {o.source_uri: o for o in out.outcomes or []}
    code, reason = {
        "moved": ("PRECONDITION_FAILED", ""),
        "unpublished": ("PRECONDITION_FAILED", "head_unpublished"),
        "held since": ("VALIDATION_FAILED", "row_key_held"),
    }[why]
    for uri, head in hidden.items():
        if uri in refused:
            alone = _held_refusal(uri) if why == "held since" else None
            if alone is None:
                alone = kh._refused_as_alone(uri, _STAYS[why](uri)).model_dump()
            assert by_uri[uri].model_dump() == alone
            assert by_uri[uri].refused is not None
            assert (by_uri[uri].refused.code, by_uri[uri].refused.reason) == (code, reason)
            assert store.documents[uri] == head
        else:
            assert (by_uri[uri].outcome, by_uri[uri].revision) == ("published", head.revision + 1)
            assert store.documents[uri].content == "new text"
    assert [w.source_uri for w in out.written] == [u for u in hidden if u not in refused]
    assert removed.commits == 3  # the two together, then each alone
    assert removed.of() == [
        (h.source_uri, h.doc_id, h.revision) for u, h in hidden.items() if u not in refused
    ]


def test_a_guarded_entry_whose_head_moved_at_its_removal_answers_the_conflict_of_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A create-only entry is over a head the caller is not served, whose tombstone the
    store refuses (HeadMoved); the call's other entry, guarded with a stale revision, is
    at an empty address. Fails when the first stores anything or answers other than the
    second's conflict: a single write answers a guarded write that a moved head refused
    with its conflict, naming the head as its caller is served it, none here."""
    store = DocumentWrites(monkeypatch)
    _bulk(URI)
    hidden = _hide(store)
    removed = _removing(monkeypatch, store, refused=frozenset({URI}))
    _lacks_the_removal(monkeypatch)
    out = _bulk_new((URI, 0), (OTHER, 5))
    over_hidden, at_empty = out.outcomes or []
    assert over_hidden.model_dump(exclude={"source_uri"}) == at_empty.model_dump(
        exclude={"source_uri"}
    )
    assert (over_hidden.outcome, over_hidden.revision, over_hidden.conflict) == (
        "conflict",
        0,
        True,
    )
    assert (store.documents[URI], OTHER in store.documents) == (hidden, False)
    assert (out.written, removed.commits, removed.tombstones) == ([], 1, [])


# The refusals no removal of the namespace passes: what the call raises, and the store's
# refusal of a removal.
_NAMESPACE_WIDE: dict[str, tuple[type[LoomServerError], Callable[[str], LoomServerError]]] = {
    "holds unread": (HoldsUnreadableError, lambda uri: HoldsUnreadableError("cut off")),
    "erasure unfinished": (
        ErasureUnfinished,
        lambda uri: ErasureUnfinished("A document delete waits", whole_namespace=True),
    ),
}


def _refused_for_the_namespace(why: str, e: pytest.ExceptionInfo[LoomServerError]) -> None:
    """`e` is a single write's answer to its removal meeting the refusal `why`: 503
    `HOLDS_UNREADABLE` worded as the write's own hold check, or the erasure's 503 worded
    as the write's own store words it, as at an address with no such document."""
    if why == "holds unread":
        assert e.value.status_code == 503 and "couldn't check legal holds" in str(e.value)
    else:
        unfinished = erasure_hold.write_refused(whole_namespace=True)
        assert (e.value.status_code, str(e.value)) == (503, str(unfinished))
        assert isinstance(e.value, ErasureUnfinished) and e.value.whole_namespace


@pytest.mark.parametrize("why", list(_NAMESPACE_WIDE))
def test_a_refusal_no_removal_of_the_namespace_passes_refuses_the_whole_batch(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """The store refuses the tombstones of heads the caller is not served for the whole
    namespace: it cannot read the target's holds, or an erasure that may reach the
    namespace is unfinished. Fails when the call answers other than a single write whose
    removal meets that refusal (503 `HOLDS_UNREADABLE` worded as the write's own hold
    check, or the erasure's refusal as raised), stores anything, or removes each head
    alone after it: no removal there could pass."""
    store = DocumentWrites(monkeypatch)
    _bulk(URI, OTHER)
    _hide(store)
    _hide(store, OTHER)
    before = dict(store.documents)
    raised, refusal = _NAMESPACE_WIDE[why]
    removed = _removing(monkeypatch, store, refused=frozenset({URI, OTHER}), refusal=refusal)
    _lacks_the_removal(monkeypatch)
    with pytest.raises(raised) as e:
        _bulk_new((URI, None), (OTHER, None))
    _refused_for_the_namespace(why, e)
    assert (store.documents, removed.commits, removed.tombstones) == (before, 1, [])


def _drafts_held(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Agent drafts on for an agent's write, and the address of each draft version the
    drafts store writes, in order. The planned publish of a draft closes nothing."""
    drafted: list[str] = []

    async def rules_for_many(org: str, namespaces: Any, **_: Any) -> dict[str, Any]:
        return {ns: review_rules_of([], "agent_drafts") for ns in namespaces}

    async def insert(rows: list[Any], **_: Any) -> None:
        drafted.extend(r.source_uri for r in rows)

    async def dry_run(*_: Any, **__: Any) -> Any:
        return drafts._DryRun()

    monkeypatch.setattr(document_rules, "rules_for_many", rules_for_many)
    monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
    monkeypatch.setattr(document_drafts, "insert", insert)
    monkeypatch.setattr(drafts, "_dry_run", dry_run)
    return drafted


DRAFTED = "docs://drafted.md"  # a document the caller is served, which its edit drafts


@pytest.mark.parametrize("why", ["none", *_NAMESPACE_WIDE])
def test_a_refusal_no_removal_of_the_namespace_passes_comes_before_any_draft_is_stored(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """Under Agent drafts an agent's batch edits a document it is served, held as its
    draft, and writes over two heads it is not served, judged as new documents and
    stored. Fails when the store's refusal of their removal for the whole namespace comes
    after the draft is stored, or when the call stores the draft or anything else then:
    the heads are removed before any draft is stored. With no refusal, the draft is held
    and the two land."""
    store = DocumentWrites(monkeypatch)
    _bulk(URI, OTHER, DRAFTED)
    hidden = {URI: _hide(store), OTHER: _hide(store, OTHER)}
    before = dict(store.documents)
    if why == "none":
        removed = _removing(monkeypatch, store)
    else:
        refusal = _NAMESPACE_WIDE[why][1]
        removed = _removing(monkeypatch, store, refused=frozenset(hidden), refusal=refusal)
    _lacks_the_removal(monkeypatch)
    drafted = _drafts_held(monkeypatch)
    if why == "none":
        out = _bulk_new((URI, None), (OTHER, None), (DRAFTED, None))
        answers = {o.source_uri: (o.outcome, o.revision) for o in out.outcomes or []}
        assert answers == {
            URI: ("published", hidden[URI].revision + 1),
            OTHER: ("published", hidden[OTHER].revision + 1),
            DRAFTED: ("draft", before[DRAFTED].revision),
        }
        assert (drafted, store.documents[DRAFTED], removed.commits) == (
            [DRAFTED],
            before[DRAFTED],
            1,
        )
        return
    with pytest.raises(_NAMESPACE_WIDE[why][0]) as e:
        _bulk_new((URI, None), (OTHER, None), (DRAFTED, None))
    _refused_for_the_namespace(why, e)
    assert (drafted, store.documents, removed.commits, removed.tombstones) == ([], before, 1, [])


@pytest.mark.parametrize("why", list(_NAMESPACE_WIDE))
def test_a_refusal_no_removal_of_the_namespace_passes_met_removing_each_head_alone(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """The store refuses the batch's one commit of the heads its caller is not served for
    OTHER's moved head, lets URI's head go alone, then refuses OTHER's alone for the whole
    namespace. Fails when the call answers other than that refusal, stores a row of an
    entry, or gives URI's head back: the call stops at the refusal, and the head removed
    before it stays removed, as after a single write that removed it."""
    store = DocumentWrites(monkeypatch)
    _bulk(URI, OTHER)
    hidden = {URI: _hide(store), OTHER: _hide(store, OTHER)}
    raised, wide = _NAMESPACE_WIDE[why]
    refusals: list[str] = []

    def refusal(uri: str) -> LoomServerError:
        refusals.append(uri)
        return HeadMoved(uri) if len(refusals) == 1 else wide(uri)

    removed = _removing(monkeypatch, store, refused=frozenset({OTHER}), refusal=refusal)
    _lacks_the_removal(monkeypatch)
    with pytest.raises(raised) as e:
        _bulk_new((URI, None), (OTHER, None))
    _refused_for_the_namespace(why, e)
    assert (refusals, removed.commits) == ([OTHER, OTHER], 3)  # together, URI, OTHER
    assert removed.of() == [(URI, hidden[URI].doc_id, hidden[URI].revision)]
    assert store.documents[URI] == removed.tombstones[0]
    assert store.documents[URI].version > hidden[URI].version
    assert store.documents[OTHER] == hidden[OTHER]


@pytest.mark.parametrize("address", ["over a hidden head", "empty"])
def test_holds_that_cannot_be_read_refuse_a_labelled_batch_whatever_it_is_over(
    monkeypatch: pytest.MonkeyPatch, address: str
) -> None:
    """The target's holds cannot be read. Fails when the call stores anything, or answers
    otherwise over a head its caller is not served than at an empty address: every call
    whose label scope leaves out rows of the target reads the holds before its checks,
    whatever its entries are over, and answers 503 `HOLDS_UNREADABLE` when it cannot."""
    store = DocumentWrites(monkeypatch)
    if address == "over a hidden head":
        _bulk(URI)
        _hide(store)
    before = dict(store.documents)
    removed = _removing(monkeypatch, store, holds_unread=True)
    _lacks_the_removal(monkeypatch)
    with pytest.raises(HoldsUnreadableError) as e:
        _bulk(URI, OTHER)
    assert e.value.status_code == 503 and "couldn't check legal holds" in e.value.message
    assert (store.documents, removed.holds_read, removed.commits) == (before, 1, 0)


@pytest.mark.parametrize("unread", [False, True], ids=["holds read", "holds unreadable"])
@pytest.mark.parametrize(
    "labelled", [False, True], ids=["org holds no labelled row", "org may hold one"]
)
def test_a_batch_whose_scope_leaves_out_no_document_reads_holds_where_labels_may_be(
    monkeypatch: pytest.MonkeyPatch, labelled: bool, unread: bool
) -> None:
    """The caller's label scope leaves out no row of the target (`LabelScope.leaves_out`),
    where the batch writes. In an org that holds no labelled row
    (`label_scope._labels_possible` answers False), where the caller reads no set of a
    shadow, no head of the target can be hidden from the caller: fails when the batch
    reads the target's holds or refuses, since a write that keeps its source tags reads
    no hold. In an org that may hold one, where the caller reads a set of the shadow, an
    address may hold a tombstone a labelled write left, which the caller is not served
    (`documents.judges_deleted_heads`): fails when the batch reads the holds other than
    once before its claims and once under them, whatever its addresses hold, or when it
    stores anything while they cannot be read instead of answering 503
    `HOLDS_UNREADABLE`."""
    store = DocumentWrites(monkeypatch)
    _bulk(URI)
    before, revision = dict(store.documents), store.documents[URI].revision
    removed = _removing(monkeypatch, store, holds_unread=unread)

    async def loader(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        if not labelled:
            return label_scope.LabelScope(targets=targets)
        return label_scope.LabelScope(
            targets=targets,
            shadows={SHADOW: (LABELLED,)},
            loaded={SHADOW: frozenset({LABELLED, UNREAD})},
        )

    async def labels_possible(org: str) -> bool:
        return labelled

    async def newest_rows(
        org: str, namespace: str, uris: list[str], *_: Any, **__: Any
    ) -> dict[str, dict[str, Any]]:
        held = store.apart.get(namespace, store.documents if namespace == NS else {})
        return {u: held[u].model_dump() for u in uris if u in held}

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    monkeypatch.setattr(documents_repo, "_newest_rows", newest_rows)
    entries = [{"source_uri": u, "content": "new text", "title": "T"} for u in (URI, OTHER)]
    call = kh.handle_knowledge_bulk_add(
        KnowledgeBulkAddInput.model_validate({"org": ORG, "namespace": NS, "entries": entries})
    )
    if labelled and unread:
        with pytest.raises(HoldsUnreadableError) as e:
            asyncio.run(call)
        assert e.value.status_code == 503 and "couldn't check legal holds" in e.value.message
        assert (store.documents, removed.holds_read, removed.commits) == (before, 1, 0)
        return
    out = asyncio.run(call)
    answered = {o.source_uri: (o.outcome, o.revision) for o in out.outcomes or []}
    assert answered == {URI: ("published", revision + 1), OTHER: ("published", 1)}
    assert store.documents[URI].content == store.documents[OTHER].content == "new text"
    assert (removed.holds_read, removed.commits) == (2 if labelled else 0, 0)


def _hold(hold_no: int, kind: str, value: str) -> Hold:
    """An active hold of the target on the `kind` target `value`, for "Matter <hold_no>"."""
    return Hold(
        org=ORG,
        namespace=NS,
        hold_no=hold_no,
        state="active",
        reason=f"Matter {hold_no}",
        targets=(Target(kind, value, f"id-{value}" if kind == "source" else ""),),
        placed_by=PERSON,
        placed_at=SET_AT,
        updated_by=PERSON,
        updated_at=SET_AT,
        released_by="",
        released_at=None,
        erased_at=None,
        version=1,
    )


def _holds_placed(
    monkeypatch: pytest.MonkeyPatch, store: DocumentWrites, holds: list[Hold], placed: str
) -> list[str]:
    """`holds`, active before the call or placed while it embeds, for a caller who is a
    namespace admin; answers each read the hold checks make, in order: of the holds, and
    of the heads' names."""
    reads: list[str] = []
    hold_on = [placed == "before the call"]
    embed_many = store.embedder.embed_many

    async def placed_while_embedding(texts: list[str]) -> list[list[float]]:
        hold_on[0] = True
        return await embed_many(texts)

    async def active_holds(org: str, namespace: str) -> list[Hold]:
        reads.append("holds")
        return holds if hold_on[0] else []

    async def presence(org: str, namespace: str, uris: Any, **_: Any) -> dict[str, Any]:
        reads.append("names")
        return {}  # the names come from the rows the write read

    async def an_admin(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(legal_holds, "_active_holds", active_holds)
    monkeypatch.setattr(legal_holds, "_presence", presence)
    monkeypatch.setattr(authz, "row_reach", an_admin)
    store.embedder.embed_many = placed_while_embedding  # type: ignore[method-assign]
    return reads


@pytest.mark.parametrize("placed", ["before the call", "while it embeds"])
def test_an_entry_over_a_held_head_its_caller_is_not_served_is_refused_as_a_single_write(
    monkeypatch: pytest.MonkeyPatch, placed: str
) -> None:
    """A hold on its address covers a head under a removal the caller, a namespace admin,
    does not hold; the call's other entry is at an empty address. The same call with that
    address empty and held is the comparison. Fails when the entry over the held head
    stores anything or answers other than a single write's `row_key_held`, or when the
    other entry's answer or the hold reads differ from the comparison's: the head decides
    its own entry alone."""

    def run(hidden: bool) -> tuple[Any, list[str], DocumentWrites]:
        store = DocumentWrites(monkeypatch)
        if hidden:
            _bulk(URI)
            _hide(store)
        _lacks_the_removal(monkeypatch)
        reads = _holds_placed(monkeypatch, store, [_hold(9, "document", URI)], placed)
        return _bulk(URI, OTHER), reads, store

    held, held_reads, store = run(hidden=True)
    head = store.documents[URI]
    empty, empty_reads, _ = run(hidden=False)
    (over_held, other), (at_empty, other_too) = held.outcomes or [], empty.outcomes or []
    assert over_held.model_dump() == _held_refusal(URI)
    assert over_held.refused.message == write_labels.DOCUMENT_ROW_KEY_HELD_TEXT
    assert "Matter 9" not in over_held.refused.message
    assert store.documents[URI] == head and [w.source_uri for w in held.written] == [OTHER]
    assert (at_empty.outcome, at_empty.revision) == ("published", 1)
    assert other.model_dump() == other_too.model_dump() and other.outcome == "published"
    assert held_reads == empty_reads


@pytest.mark.parametrize("placed", ["before the call", "while it embeds"])
def test_an_admins_refusal_names_the_holds_of_the_served_documents_alone(
    monkeypatch: pytest.MonkeyPatch, placed: str
) -> None:
    """An entry drops a source tag held by Matter 1 of a head its caller, a namespace
    admin, is served; another is over a head under a removal the caller does not hold,
    held by Matter 9. The same call with that address empty is the comparison. Fails when
    the call's refusal names the document the caller is not served or its hold (its
    address among the held ones, Matter 9's id among the hold ids or in the message), or
    when its wording or the reads of its hold checks differ from the comparison's: the
    refusal counts every entry of the request, whatever another check refused."""

    def run(hidden: bool) -> tuple[LegalHoldError, list[str], DocumentWrites]:
        store = DocumentWrites(monkeypatch)
        _bulk(URI, OTHER) if hidden else _bulk(OTHER)
        if hidden:
            _hide(store, tags=["source:wiki"])
        store.documents[OTHER] = store.documents[OTHER].model_copy(
            update={"tags": ["source:other"]}
        )
        _lacks_the_removal(monkeypatch)
        holds = [_hold(1, "source", "other"), _hold(9, "source", "wiki")]
        reads = _holds_placed(monkeypatch, store, holds, placed)
        before = dict(store.documents)
        with pytest.raises(LegalHoldError) as e:
            _bulk(URI, OTHER)
        assert store.documents == before
        return e.value, list(reads), store  # the reads of this call alone

    refused, reads, _ = run(hidden=True)
    at_empty, reads_at_empty, _ = run(hidden=False)
    assert (refused.extra["held"], refused.extra["held_count"]) == ([OTHER], 1)
    assert refused.extra["hold_ids"] == [hold_label(1)]
    assert "Matter 9" not in refused.message and hold_label(9) not in refused.message
    assert refused.message == (
        f"1 of these 2 documents is on legal hold ({hold_label(1)}), so nothing was "
        "written. Keep their source tags in the write."
    )
    assert (refused.message, refused.extra, reads) == (
        at_empty.message,
        at_empty.extra,
        reads_at_empty,
    )


# -- knowledge.bulk_delete ----------------------------------------------------------------


def _doc(
    namespace: str,
    uri: str,
    *,
    removed: str = "",
    protected_by: str = "",
    label_set: int = LABELLED,
) -> DocumentRow:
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
        label_set_id=label_set if namespace == SHADOW else 0,
        reach_removed=[removed] if removed else [],
        protected_by=protected_by,
        protected_at=SET_AT if protected_by else None,
    )


@dataclass
class Shelf:
    """Documents and their live chunk counts by (namespace, source_uri)."""

    rows: dict[tuple[str, str], DocumentRow] = field(default_factory=dict)
    chunks: dict[tuple[str, str], int] = field(default_factory=dict)
    # Each hold check: the namespace, whether it read through a label scope, the names,
    # how many documents its refusal names.
    checked: list[tuple[str, bool, Any, Any]] = field(default_factory=list)
    forgotten: list[tuple[str, dict[str, int]]] = field(default_factory=list)
    effects: list[tuple[str, str]] = field(default_factory=list)
    inserted: list[str] = field(default_factory=list)  # each commit's namespace
    # A namespace whose commit the store refuses (HeadMoved) or commits with its
    # publication owed (PublicationPending).
    refuse_in: str = ""
    pending_in: str = ""
    counted: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)  # chunk counts
    heads_read: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)  # head checks
    # Each retirement of an address's chunks, a deleted document's leftovers or orphans:
    # the namespace, the address.
    retired: list[tuple[str, str]] = field(default_factory=list)
    # The target's heads, under the Postgres authority, that ClickHouse does not hold, by
    # address: the read of the document leaves them out.
    above: dict[str, documents_repo.DocumentHead] = field(default_factory=dict)
    # Each label read of the addresses under one name, a deleted row included: the
    # namespace, the addresses (`documents._newest_rows`).
    labels_read: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    # Each commit's namespace run as private work inside a request
    # (`labels.unserved_apart`), whose chunk counts, retirements, dataset sweeps and
    # effects the lists above leave out too.
    apart: list[str] = field(default_factory=list)
    # The addresses and source names a hold of the target covers, or that its holds cannot
    # be read; a namespace an unfinished erasure may reach, whose commits the store refuses
    # (ErasureUnfinished) before it writes anything.
    held: set[str] = field(default_factory=set)
    holds_unread: bool = False
    erasing_in: str = ""
    # The addresses whose every commit the store refuses as a head moved since its read.
    moved: set[str] = field(default_factory=set)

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

    async def get_one(
        org: str, namespace: str, uri: str, *, include_superseded: bool = False, **_: Any
    ) -> DocumentRow | None:
        found = await get_many_by_uris(org, namespace, [uri], include_superseded=include_superseded)
        return found[0] if found else None

    async def mark_doc_superseded(org: str, namespace: str, uri: str, **_: Any) -> None:
        if not diagnostics.codes_only():
            s.retired.append((namespace, uri))
        s.chunks[(namespace, uri)] = 0

    async def insert_many(rows: list[Any], *, retire_older: Any = (), **_: Any) -> int:
        assert len({r["namespace"] for r in rows}) == 1, "one namespace's rows a call"
        namespace = rows[0]["namespace"]
        if namespace == s.refuse_in:
            raise HeadMoved(rows[0]["source_uri"])
        if namespace == s.erasing_in:
            raise ErasureUnfinished("A document delete waits", whole_namespace=True)
        if moved := s.moved & {r["source_uri"] for r in rows}:
            raise HeadMoved(min(moved))
        # As the store: a removal's record goes once the refusals passed, in the heads'
        # commit under the Postgres authority (the namespace stands for its connection),
        # right before the first write under the ClickHouse one.
        if pg.enabled():
            await governance_journal.commit_pending(namespace)
        else:
            await governance_journal.record_pending()
        (s.apart if diagnostics.codes_only() else s.inserted).append(namespace)
        for r in rows:
            key = (r["namespace"], r["source_uri"])
            s.rows[key] = DocumentRow(**r)
            if r["source_uri"] in retire_older:
                s.chunks[key] = 0
        if namespace == s.pending_in:
            raise PublicationPending()
        return len(rows)

    async def insert_one(row: Any, *, retire_older: bool = False, **_: Any) -> int:
        return await insert_many([row], retire_older={row["source_uri"]} if retire_older else ())

    async def count_active_by_uri(
        org: str, namespace: str, uris: list[str], *, before_version: int | None = None
    ) -> dict[str, int]:
        if not diagnostics.codes_only():
            s.counted.append((namespace, tuple(uris)))
        return {u: n for u in uris if (n := s.chunks.get((namespace, u), 0))}

    async def count_active_for_doc(org: str, namespace: str, uri: str) -> int:
        return (await count_active_by_uri(org, namespace, [uri])).get(uri, 0)

    async def held_set(org: str, namespace: str) -> Any:
        assert namespace == NS, "the target's holds cover both names"
        if s.holds_unread:
            raise HoldsUnreadable("the read was cut off")
        return SimpleNamespace(covers=lambda names, uri: bool(s.held & {uri, *names}))

    async def forget_published(org: str, namespace: str, retired: dict[str, int]) -> None:
        if not diagnostics.codes_only():
            s.forgotten.append((namespace, dict(retired)))

    async def after_delete_many(contexts: list[Any]) -> None:
        if not diagnostics.codes_only():
            s.effects.extend((c.namespace, c.source_uri) for c in contexts)

    async def after_delete(context: Any) -> Any:
        await after_delete_many([context])
        return SimpleNamespace(marks_cleared=[])

    @asynccontextmanager
    async def removal(path: str, *, namespace: str, **_: Any) -> Any:
        assert namespace == NS, "filed under the target"
        yield []

    async def assert_not_held(org: str, namespace: str, uris: list[str], **kw: Any) -> None:
        scoped = kw.get("scope") is not None
        s.checked.append((namespace, scoped, kw.get("prior_names"), kw.get("named")))

    async def heads_above(org: str, namespace: str, read: dict[str, int]) -> dict[str, Any]:
        s.heads_read.append((namespace, tuple(sorted(read))))
        held = s.above if namespace == NS else {}
        return {u: head for u, head in held.items() if u in read and head.version > read[u]}

    async def mark_docs_superseded(org: str, namespace: str, before: Any, **_: Any) -> None:
        for uri in before:
            if not diagnostics.codes_only():
                s.retired.append((namespace, uri))
            s.chunks[(namespace, uri)] = 0

    async def no_items(org: str, shadow: str, label_set: int) -> tuple[int, tuple[Any, ...]]:
        return 0, ()

    async def newest_rows(
        org: str, namespace: str, uris: list[str], *_: Any, **__: Any
    ) -> dict[str, dict[str, Any]]:
        s.labels_read.append((namespace, tuple(uris)))
        return {u: s.rows[(namespace, u)].model_dump() for u in uris if (namespace, u) in s.rows}

    monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(knowledge_repo, "mark_doc_superseded", mark_doc_superseded)
    monkeypatch.setattr(knowledge_repo, "mark_docs_superseded", mark_docs_superseded)
    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    monkeypatch.setattr(knowledge_repo, "count_active_by_uri", count_active_by_uri)
    monkeypatch.setattr(knowledge_repo, "count_active_for_doc", count_active_for_doc)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(datasets_repo, "forget_published", forget_published)
    monkeypatch.setattr(document_effects, "after_delete_many", after_delete_many)
    monkeypatch.setattr(document_effects, "after_delete", after_delete)
    monkeypatch.setattr(governance_journal, "removal", removal)
    monkeypatch.setattr(legal_holds, "assert_not_held", assert_not_held)
    monkeypatch.setattr(kh, "_heads_above", heads_above)
    monkeypatch.setattr(write_labels, "items_of_set", no_items)
    monkeypatch.setattr(documents_repo, "_newest_rows", newest_rows)
    monkeypatch.setattr(document_rules, "review_actor", lambda: AGENT)
    _rules(monkeypatch)
    return s


def _bulk_delete(*uris: str) -> Any:
    """knowledge.bulk_delete as the op's handler runs it."""
    body = KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=list(uris))
    assert knowledge_bulk_delete.handler is kh.handle_knowledge_bulk_delete_op
    return asyncio.run(kh.handle_knowledge_bulk_delete_op(body))


def _answered(*uris: str) -> Any:
    """`_bulk_delete` inside an HTTP request, so the removals of documents its caller is
    not served run as private work (`labels.unserved_apart`), which the shelf tells apart."""
    with request_work.http_owner({}), request_work.bind(request_work.RequestWork()):
        return _bulk_delete(*uris)


def _counts(out: Any) -> dict[str, int]:
    return {d.source_uri: d.chunks_tombstoned for d in out.deleted}


def test_a_bulk_delete_deletes_a_served_shadow_document_where_it_is_stored(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bulk delete reads the named namespace alone: the shadow document its
    caller is served stays live and counts nothing, while a delete of it alone deletes it.
    The target's holds are checked through the caller's label scope, and again on the
    served shadow document's own source tags, naming every document of the call; the
    shadow's commit goes first."""
    shelf.put(_doc(SHADOW, URI), chunks=2)
    shelf.put(_doc(NS, OTHER), chunks=3)
    _lacks_the_removal(monkeypatch, shadow_served=True)
    out = _bulk_delete(URI, OTHER)
    assert (_counts(out), out.total_chunks_tombstoned) == ({URI: 2, OTHER: 3}, 5)
    assert not shelf.live(SHADOW, URI) and not shelf.live(NS, OTHER)
    assert sorted(shelf.effects) == [(NS, OTHER), (SHADOW, URI)]
    assert shelf.checked == [
        (NS, True, None, None),
        (NS, True, {URI: frozenset({"wiki"})}, 2),
    ]
    assert shelf.inserted == [SHADOW, NS]


def test_a_bulk_delete_refuses_a_served_shadow_document_whose_head_clickhouse_does_not_hold(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a bulk delete deletes anything, or answers, while the served shadow
    document's head is one ClickHouse does not hold: the call is refused (409
    `head_unpublished`) before any record, retirement or tombstone, as for a target
    document."""
    shelf.put(_doc(SHADOW, URI), chunks=2)
    shelf.put(_doc(NS, OTHER), chunks=3)
    _lacks_the_removal(monkeypatch, shadow_served=True)

    async def unpublished_head(org: str, namespace: str, read: dict[str, int]) -> str | None:
        return URI if namespace == SHADOW and URI in read else None

    async def head_refusal(org: str, namespace: str, uri: str) -> Exception:
        return HeadUnpublished(uri)

    monkeypatch.setattr(kh, "unpublished_head", unpublished_head)
    monkeypatch.setattr(kh, "head_refusal", head_refusal)
    with pytest.raises(HeadUnpublished):
        _bulk_delete(URI, OTHER)
    assert shelf.live(SHADOW, URI) and shelf.live(NS, OTHER)
    assert shelf.chunks == {(SHADOW, URI): 2, (NS, OTHER): 3}
    assert (shelf.inserted, shelf.effects, shelf.forgotten) == ([], [], [])


def _sent_over(shelf: Shelf, served_in: str = NS) -> Callable[[], dict[str, Any]]:
    """A run of `_answered(URI, OTHER)` over a document its caller is served under
    `served_in` at URI and under the target at OTHER, beside what the shelf holds: the
    answer and every statement the call sends on the request that the shelf notes, the
    chunk counts, the head, hold and label reads, the commits, the retirements, the
    dataset sweeps and the effects."""
    sent: dict[str, list[Any]] = {
        "counted": shelf.counted,
        "heads_read": shelf.heads_read,
        "checked": shelf.checked,
        "inserted": shelf.inserted,
        "retired": shelf.retired,
        "labels_read": shelf.labels_read,
        "forgotten": shelf.forgotten,
        "effects": shelf.effects,
    }

    def call() -> dict[str, Any]:
        shelf.put(_doc(served_in, URI), chunks=2)
        shelf.put(_doc(NS, OTHER), chunks=3)
        seen: dict[str, Any] = {"answer": _answered(URI, OTHER).model_dump()}
        for name, log in sent.items():
            seen[name] = list(log)
            log.clear()
        return seen

    return call


@pytest.mark.parametrize(
    ("served_in", "shadow_read"),
    [(NS, True), (NS, False), (SHADOW, True)],
    ids=["served the target's", "served the target's, no shadow read", "served the shadow's"],
)
def test_a_bulk_delete_removes_a_hidden_copy_under_the_other_name_apart_from_its_answer(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, served_in: str, shadow_read: bool
) -> None:
    """The address holds a document its caller is served and, under the other name, a
    protected one it is not served: a shadow document under a label set the caller does
    not read, or a target document under a removal it does not hold. Fails when the hidden
    one stays, which its readers are served at the address once the served one went, where
    `knowledge.delete` removes it, or when the call judges it (an agent's call refused
    423), counts it, or sends the request another statement than the same call with no
    hidden document there: it goes once the call's passes went, as private work, and the
    answer and every statement the shelf notes are those of the call without it, whatever
    shadow sets the caller reads."""
    if served_in == NS:
        hidden = _doc(SHADOW, URI, label_set=UNREAD, protected_by=PERSON)
    else:
        hidden = _doc(NS, URI, removed=REMOVAL, protected_by=PERSON)
    _lacks_the_removal(monkeypatch, shadow_served=shadow_read)
    call = _sent_over(shelf, served_in)
    empty = call()
    assert empty["answer"]["deleted"] == [
        {"source_uri": URI, "chunks_tombstoned": 2},
        {"source_uri": OTHER, "chunks_tombstoned": 3},
    ]
    shelf.put(hidden, chunks=4)
    assert call() == empty
    assert not shelf.live(NS, URI) and not shelf.live(SHADOW, URI)
    assert shelf.apart == [hidden.namespace] and shelf.chunks[(hidden.namespace, URI)] == 0


@pytest.mark.parametrize("why", ["held by its source", "holds unread", "erasure unfinished"])
def test_a_bulk_delete_leaves_a_hidden_copy_no_removal_may_take_out_of_its_answer(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, why: str
) -> None:
    """The address holds a document its caller is served under the target and, in the
    shadow, one it is not served that no removal may take: a hold of the target covers its
    own source tag, the target's holds cannot be read, or an unfinished erasure may reach
    the shadow. Fails when the hidden one goes, or when it changes the answer or anything
    the call sends over the same call with no hidden document there. A failure is logged
    from no request, naming the one document still to go; a hold that keeps it is no
    failure and logs nothing."""
    caplog.set_level(logging.WARNING)
    if why == "held by its source":
        shelf.held.add("wiki")
    shelf.holds_unread = why == "holds unread"
    shelf.erasing_in = SHADOW if why == "erasure unfinished" else ""
    _lacks_the_removal(monkeypatch, shadow_served=True)
    call = _sent_over(shelf)
    empty = call()
    shelf.put(_doc(SHADOW, URI, label_set=UNREAD), chunks=4)
    assert call() == empty
    assert not shelf.live(NS, URI) and shelf.live(SHADOW, URI)
    assert (shelf.apart, shelf.chunks[(SHADOW, URI)]) == ([], 4)
    stays = [r.getMessage() for r in caplog.records if "not served stay" in r.getMessage()]
    error = {
        "holds unread": "HoldsUnreadable",
        "erasure unfinished": "ErasureUnfinished status 503",
    }
    line = "knowledge.bulk_delete: 1 document(s) the request is not served stay: "
    assert stays == ([line + error[why]] if why in error else [])


@pytest.mark.parametrize("copy", ["hidden", "older"])
def test_a_bulk_delete_whose_publication_is_owed_still_removes_the_other_names_copy(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The namespace pass commits with its publication owed (503 `PUBLICATION_PENDING`) at
    an address that holds, in the shadow, a copy its caller is not served or an older one
    it reads. Fails when that copy stays, which reads serve at the address once the
    tombstone publishes, where `knowledge.delete` removes it: the pass committed, so the
    removals after the passes run before the call answers PublicationPending."""
    shelf.pending_in = NS
    shelf.put(_doc(NS, URI).model_copy(update={"version": 6}), chunks=2)
    shelf.put(_doc(SHADOW, URI, label_set=UNREAD if copy == "hidden" else LABELLED), chunks=3)
    _lacks_the_removal(monkeypatch, shadow_served=True)
    with pytest.raises(PublicationPending):
        _answered(URI)
    assert not shelf.live(NS, URI) and not shelf.live(SHADOW, URI)
    assert shelf.chunks == {(NS, URI): 0, (SHADOW, URI): 0}
    went = ([NS], [SHADOW]) if copy == "hidden" else ([NS, SHADOW], [])
    assert (shelf.inserted, shelf.apart) == went


@pytest.mark.parametrize("copy", ["hidden", "older"])
def test_a_bulk_delete_whose_pass_is_refused_removes_nothing_after_it(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The store refuses the namespace pass (409, a head moved since its read) at an
    address that holds, in the shadow, a copy its caller is not served or an older one it
    reads. Fails when that copy goes, or anything else: the call removed nothing, so what
    follows its passes does not run, as `knowledge.delete`'s conflict leaves the address
    whole."""
    shelf.refuse_in = NS
    shelf.put(_doc(NS, URI).model_copy(update={"version": 6}), chunks=2)
    shelf.put(_doc(SHADOW, URI, label_set=UNREAD if copy == "hidden" else LABELLED), chunks=3)
    _lacks_the_removal(monkeypatch, shadow_served=True)
    with pytest.raises(HeadMoved):
        _answered(URI)
    assert shelf.live(NS, URI) and shelf.live(SHADOW, URI)
    assert shelf.chunks == {(NS, URI): 2, (SHADOW, URI): 3}
    assert (shelf.inserted, shelf.apart, shelf.effects) == ([], [], [])


@pytest.mark.parametrize("why", ["head moved", "held since"])
def test_a_bulk_delete_fails_over_an_older_copy_under_the_other_name_that_stays(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """The caller reads both documents at the address and is served the newer, under the
    target; the older one, in the shadow, goes once the passes went. Fails when the call
    answers while that copy stays, which reads serve at the address next: its head moved
    since its read (409), or a hold of the target placed after the check before the claims
    covers its source tag (423). The served document went, and the call raises."""
    if why == "head moved":
        shelf.refuse_in = SHADOW
    else:
        shelf.held.add("wiki")  # the fake checks before and under the claims pass anything
    shelf.put(_doc(NS, URI).model_copy(update={"version": 6}), chunks=2)
    shelf.put(_doc(SHADOW, URI), chunks=3)
    _lacks_the_removal(monkeypatch, shadow_served=True)

    async def moved(org: str, namespace: str, uri: str) -> HeadMoved:
        return HeadMoved(uri)

    monkeypatch.setattr(kh, "head_refusal", moved)
    with pytest.raises(HeadMoved if why == "head moved" else LegalHoldError):
        _answered(URI)
    assert not shelf.live(NS, URI) and shelf.live(SHADOW, URI)
    assert shelf.chunks == {(NS, URI): 0, (SHADOW, URI): 3}
    assert (shelf.inserted, shelf.apart) == ([NS], [])


@pytest.mark.parametrize("fault", ["none", "one refused", "an erasure after one name"])
def test_a_bulk_delete_removes_hidden_documents_one_commit_a_name(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fault: str
) -> None:
    """Hidden documents at three addresses under both names: in the shadow beside the
    target document the caller is served at URI, and under the target, under a removal the
    caller does not hold, at OTHER and THIRD, addresses served none. Fails when they do not
    go in one private commit a name, the target's first; when a refusal that names one of a
    name's documents (a head moved since its read) keeps the others of that name, rather
    than each being removed alone; when the logged count of those that stay, after an
    unfinished erasure refuses the shadow's commit once the target's went, counts one that
    went; or when any of it changes the answer or the statements of the call with none of
    them."""
    caplog.set_level(logging.WARNING)
    shelf.moved = {OTHER} if fault == "one refused" else set()
    shelf.erasing_in = SHADOW if fault == "an erasure after one name" else ""
    _lacks_the_removal(monkeypatch, shadow_served=True)

    def call() -> tuple[Any, list[str], list[tuple[str, tuple[str, ...]]]]:
        shelf.put(_doc(NS, URI), chunks=2)
        out = _answered(URI, OTHER, THIRD)
        sent = (list(shelf.inserted), list(shelf.counted))
        shelf.inserted.clear()
        shelf.counted.clear()
        return out.model_dump(), *sent

    empty = call()
    shelf.put(_doc(SHADOW, URI, label_set=UNREAD), chunks=4)
    shelf.put(_doc(NS, OTHER, removed=REMOVAL), chunks=3)
    shelf.put(_doc(NS, THIRD, removed=REMOVAL), chunks=5)
    assert call() == empty
    stays = {
        "none": set(),
        "one refused": {(NS, OTHER)},
        "an erasure after one name": {(SHADOW, URI)},
    }[fault]
    hidden = [(SHADOW, URI), (NS, OTHER), (NS, THIRD)]
    assert {key for key in hidden if shelf.live(*key)} == stays
    assert shelf.apart == ([NS] if fault == "an erasure after one name" else [NS, SHADOW])
    logged = [r.getMessage() for r in caplog.records if "not served stay" in r.getMessage()]
    line = "knowledge.bulk_delete: 1 document(s) the request is not served stay: "
    assert logged == ([line + "ErasureUnfinished status 503"] if fault.startswith("an") else [])


@pytest.mark.parametrize("served_in", [SHADOW, NS], ids=["served the shadow's", "the target's"])
def test_a_bulk_delete_removes_the_older_copy_under_the_other_name_its_caller_reads(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, served_in: str
) -> None:
    """The address holds a document under each name, both of which the caller reads, and
    it is served the newer one. Fails when the older one stays, which reads serve at the
    address next, so the call answers a delete that left a document served there, where
    `knowledge.delete` removes it. It goes once the served one went, its shadow copy's own
    source tags checked against the target's holds first, and the answer counts the served
    document's chunks alone, as `knowledge.delete`'s does."""
    other = SHADOW if served_in == NS else NS
    shelf.put(_doc(served_in, URI).model_copy(update={"version": 6}), chunks=2)
    shelf.put(_doc(other, URI), chunks=3)
    _lacks_the_removal(monkeypatch, shadow_served=True)
    out = _answered(URI)
    assert (_counts(out), out.total_chunks_tombstoned) == ({URI: 2}, 2)
    assert not shelf.live(NS, URI) and not shelf.live(SHADOW, URI)
    assert shelf.chunks == {(NS, URI): 0, (SHADOW, URI): 0}
    assert (shelf.inserted, shelf.apart) == ([served_in, other], [])
    assert shelf.checked == [(NS, True, None, None), (NS, True, {URI: frozenset({"wiki"})}, 1)]


@pytest.mark.parametrize("protected", ["the older copy", "both"])
def test_an_agents_bulk_delete_is_refused_over_a_protected_copy_under_the_other_name(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, protected: str
) -> None:
    """The caller, an agent, reads both documents at the address and is served the newer,
    in the shadow. Fails when the call deletes anything while the older copy under the
    target, which goes with the served one, is protected: removing it is a delete of it,
    so the whole call is refused 423 before anything goes, naming the address once when
    both documents are protected."""
    shelf.put(_doc(SHADOW, URI, protected_by=PERSON if protected == "both" else ""), chunks=2)
    shelf.rows[(SHADOW, URI)] = shelf.rows[(SHADOW, URI)].model_copy(update={"version": 6})
    shelf.put(_doc(NS, URI, protected_by=PERSON), chunks=3)
    _lacks_the_removal(monkeypatch, shadow_served=True)
    with pytest.raises(DocumentLockedError) as refused:
        _answered(URI)
    assert refused.value.extra["source_uris"] == [URI]
    assert shelf.live(SHADOW, URI) and shelf.live(NS, URI)
    assert (shelf.inserted, shelf.apart, shelf.effects) == ([], [], [])


@pytest.mark.parametrize("protected", [False, True], ids=["plain", "protected"])
def test_a_bulk_delete_answers_a_document_its_caller_is_not_served_as_a_missing_one(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, protected: bool
) -> None:
    """Fails when a bulk delete judges or counts a target document under a removal its
    caller does not hold: an agent's call is refused 423 naming a protected one, or the
    answer counts its chunks, where an empty address answers none. It also fails when the
    call sends the request other statements than an empty address's (its chunk count and
    its check for a head ClickHouse does not hold) or commits on the request, or leaves
    the document, which `knowledge.delete` removes: it goes once the call's pass went, as
    private work. The internal path that deletes whatever a reader may see
    (`handle_knowledge_bulk_delete`) deletes it on its own pass."""
    _lacks_the_removal(monkeypatch)
    missing = _answered(URI)
    sent = (list(shelf.counted), list(shelf.heads_read), list(shelf.inserted))
    shelf.counted.clear()
    shelf.heads_read.clear()
    shelf.inserted.clear()
    doc = _doc(NS, URI, removed=REMOVAL, protected_by=PERSON if protected else "")
    shelf.put(doc, chunks=3)
    hidden = _answered(URI)
    assert hidden.model_dump_json() == missing.model_dump_json()
    assert (shelf.counted, shelf.heads_read, shelf.inserted) == sent
    assert sent == ([(NS, (URI,))], [(NS, (URI,))], [])
    assert not shelf.live(NS, URI) and shelf.chunks[(NS, URI)] == 0 and shelf.apart == [NS]
    shelf.put(doc, chunks=3)
    body = KnowledgeBulkDeleteInput(org=ORG, namespace=NS, source_uris=[URI])
    if protected:  # the internal path judges what it deletes as its route
        with pytest.raises(DocumentLockedError):
            asyncio.run(kh.handle_knowledge_bulk_delete(body))
        return
    out = asyncio.run(kh.handle_knowledge_bulk_delete(body))
    assert _counts(out) == {URI: 3} and not shelf.live(NS, URI)


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
def test_a_bulk_delete_answers_an_address_whose_deleted_head_its_caller_is_not_served_as_empty(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """URI's head under the target is a deleted document under a removal its caller does
    not hold, with chunks below its tombstone still live, and OTHER holds a live document
    the caller is served. Fails when the call takes that head for a re-delete of its own:
    it retires and counts those chunks, writes the governance record on its own before
    the commit, and names the head's version to the dataset sweep, where the same call
    with nothing at URI does none of that. The answer, the record and the commit that
    carries it, the chunk counts and retirements, the head checks, the sweep, the commits
    and the effects match the empty address's under either authority, and the chunks
    stay."""
    monkeypatch.setattr(settings, "storage_authority", authority)
    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    monkeypatch.setattr(governance_journal, "removal", JOURNAL_REMOVAL)
    records: list[tuple[Any, Any]] = []  # each record's addresses, what carried it

    async def insert_ch(rows: list[dict[str, Any]], **_: Any) -> None:
        records.extend((json.loads(r["body"])["addresses"], list(shelf.inserted)) for r in rows)

    async def insert_pg(rows: list[dict[str, Any]], *, conn: Any) -> None:
        records.extend((json.loads(r["body"])["addresses"], conn) for r in rows)

    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    _lacks_the_removal(monkeypatch)
    sent: dict[str, list[Any]] = {
        "records": records,
        "counted": shelf.counted,
        "retired": shelf.retired,
        "heads_read": shelf.heads_read,
        "forgotten": shelf.forgotten,
        "inserted": shelf.inserted,
        "effects": shelf.effects,
    }

    def call() -> dict[str, Any]:
        shelf.put(_doc(NS, OTHER), chunks=3)
        seen: dict[str, Any] = {"answer": _bulk_delete(URI, OTHER).model_dump()}
        for name, log in sent.items():
            seen[name] = list(log)
            log.clear()
        return seen

    empty = call()
    deleted = _doc(NS, URI, removed=REMOVAL).model_copy(update={"superseded_at": SET_AT})
    shelf.put(deleted, chunks=2)
    assert call() == empty
    assert shelf.rows[(NS, URI)] == deleted and shelf.chunks[(NS, URI)] == 2


def test_a_bulk_delete_answers_and_retires_no_chunk_under_heads_its_caller_is_not_served(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority OTHER holds a live document the caller is served, and
    URI and THIRD hold no row ClickHouse has but chunks under a head it does not hold,
    each under a removal the caller does not hold: at URI a live head edited without new
    text, whose older chunks it still serves, and at THIRD a deleted head over the
    leftovers below its tombstone. Fails when the call answers or retires any of those
    chunks, which also writes the governance record on its own before OTHER's commit
    instead of in it. The answer, the record and what carried it, the chunk counts and
    retirements, the head checks, the sweep, the commits and the effects, and so the
    statements sent, match the same call's over URI and THIRD holding nothing, and their
    chunks stay."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    monkeypatch.setattr(governance_journal, "removal", JOURNAL_REMOVAL)
    records: list[tuple[Any, Any]] = []  # each record's addresses, what carried it

    async def insert_pg(rows: list[dict[str, Any]], *, conn: Any) -> None:
        records.extend((json.loads(r["body"])["addresses"], conn) for r in rows)

    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    _lacks_the_removal(monkeypatch)
    sent: dict[str, list[Any]] = {
        "records": records,
        "counted": shelf.counted,
        "retired": shelf.retired,
        "heads_read": shelf.heads_read,
        "forgotten": shelf.forgotten,
        "inserted": shelf.inserted,
        "effects": shelf.effects,
    }

    def call() -> dict[str, Any]:
        shelf.put(_doc(NS, OTHER), chunks=3)
        seen: dict[str, Any] = {"answer": _bulk_delete(URI, OTHER, THIRD).model_dump()}
        for name, log in sent.items():
            seen[name] = list(log)
            log.clear()
        return seen

    empty = call()
    named = [address_sha256(u) for u in (URI, OTHER, THIRD)]
    assert empty["records"] == [(named, NS)], "in OTHER's commit"
    shelf.chunks[(NS, URI)], shelf.chunks[(NS, THIRD)] = 2, 4
    shelf.above = {
        URI: documents_repo.DocumentHead(9, "", "-", 2, reach_removed=(REMOVAL,)),
        THIRD: documents_repo.DocumentHead(9, "", "-", 1, deleted=True, reach_removed=(REMOVAL,)),
    }
    assert call() == empty
    assert (shelf.chunks[(NS, URI)], shelf.chunks[(NS, THIRD)]) == (2, 4)


def test_a_bulk_delete_deletes_again_a_deleted_head_its_caller_is_served(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """URI's head under the target is a deleted document the caller is served, with
    chunks below its tombstone still live. Fails when the call leaves them, or counts
    them as none: a re-delete retires them up to the tombstone and answers how many."""
    _lacks_the_removal(monkeypatch)
    shelf.put(_doc(NS, URI).model_copy(update={"superseded_at": SET_AT}), chunks=2)
    out = _bulk_delete(URI)
    assert (_counts(out), out.total_chunks_tombstoned) == ({URI: 2}, 2)
    assert shelf.retired == [(NS, URI)] and shelf.chunks[(NS, URI)] == 0
    assert shelf.forgotten == [(NS, {URI: 5})]


@pytest.mark.parametrize("refused", [False, True], ids=["answered", "refused by a hold"])
@pytest.mark.parametrize("possible", [True, False], ids=["org may hold labels", "org holds none"])
def test_a_bulk_delete_holds_its_store_figures_back_where_labels_may_be(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch, possible: bool, refused: bool
) -> None:
    """The call reads each address's head under the target whatever label columns it
    carries, counted in the request, in its hold check before the claims and in its read
    under them, so the rows and bytes it reads grow with a head there, live or deleted,
    that its caller is not served. Fails when the request keeps its store figures in an
    org that may hold a labelled row, answered or refused by the hold check before the
    claims, so `Server-Timing` and the ledger row tell such a head from none, or holds
    them back in an org that holds none: the org decides, before the first read, whatever
    the reads find."""
    _lacks_the_removal(monkeypatch)

    async def labels_possible(org: str) -> bool:
        return possible

    async def held(org: str, namespace: str, uris: list[str], **kw: Any) -> None:
        raise LegalHoldError("on hold", namespace=NS, held=list(uris))

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    if refused:
        monkeypatch.setattr(legal_holds, "assert_not_held", held)
    work = request_work.RequestWork()
    with request_work.bind(work):
        if refused:
            with pytest.raises(LegalHoldError):
                _bulk_delete(URI)
        else:
            _bulk_delete(URI)
    assert work.store_parts_withheld is possible


def test_a_bulk_delete_whose_target_commit_is_refused_keeps_the_shadow_delete(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow's commit goes in and the target's is refused (HeadMoved). Fails when
    the target document goes, or the shadow one comes back: the call partly succeeded and
    answers the refusal."""
    shelf.put(_doc(SHADOW, URI), chunks=2)
    shelf.put(_doc(NS, OTHER), chunks=3)
    shelf.refuse_in = NS
    _lacks_the_removal(monkeypatch, shadow_served=True)
    with pytest.raises(HeadMoved):
        _bulk_delete(URI, OTHER)
    assert not shelf.live(SHADOW, URI) and shelf.live(NS, OTHER)
    assert shelf.chunks[(NS, OTHER)] == 3 and shelf.inserted == [SHADOW]
    assert shelf.effects == [(SHADOW, URI)]


def test_a_shadow_commit_whose_publication_is_owed_still_lets_the_target_pass_run(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow's commit is in with its publication owed (PublicationPending). Fails
    when the call answers before the target's pass: the named target document stays live,
    and a client never resends a committed write. The target document is tombstoned, and
    the call still answers PublicationPending."""
    shelf.put(_doc(SHADOW, URI), chunks=2)
    shelf.put(_doc(NS, OTHER), chunks=3)
    shelf.pending_in = SHADOW
    _lacks_the_removal(monkeypatch, shadow_served=True)
    with pytest.raises(PublicationPending):
        _bulk_delete(URI, OTHER)
    assert not shelf.live(SHADOW, URI) and not shelf.live(NS, OTHER)
    assert shelf.inserted == [SHADOW, NS] and shelf.effects == [(NS, OTHER)]


def test_an_owed_shadow_publication_then_a_refused_target_commit_answers_the_refusal(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow's commit is in with its publication owed, and the target's is refused
    (HeadMoved). Fails when the call answers PublicationPending: a committed answer tells
    the caller the target document went, and a client never resends it. The call answers
    the refusal, the shadow document gone and the target one live with its chunks."""
    shelf.put(_doc(SHADOW, URI), chunks=2)
    shelf.put(_doc(NS, OTHER), chunks=3)
    shelf.pending_in, shelf.refuse_in = SHADOW, NS
    _lacks_the_removal(monkeypatch, shadow_served=True)
    with pytest.raises(HeadMoved):
        _bulk_delete(URI, OTHER)
    assert not shelf.live(SHADOW, URI) and shelf.live(NS, OTHER)
    assert shelf.chunks[(NS, OTHER)] == 3 and shelf.inserted == [SHADOW]


def test_a_bulk_delete_that_partly_succeeds_leaves_one_record_of_every_address(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The journal's removal, under the ClickHouse authority with a journal store: the
    shadow's commit goes in and the target's is refused (HeadMoved). Fails when the call
    leaves no governance record, though it removed the shadow document (the target's
    refusal dropping the record the shadow's commit carried), more than one, one written
    after a commit, or one that names fewer addresses than the call or is filed under the
    shadow: a restore past the record would not take the shadow document out again."""
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(settings, "document_object_store", "s3")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    monkeypatch.setattr(governance_journal, "removal", JOURNAL_REMOVAL)
    records: list[tuple[dict[str, Any], list[str]]] = []  # each row, the commits before it

    async def insert_ch(rows: list[dict[str, Any]], **_: Any) -> None:
        records.extend((dict(r), list(shelf.inserted)) for r in rows)

    monkeypatch.setattr(governance_outbox, "insert_ch", insert_ch)
    shelf.put(_doc(SHADOW, URI), chunks=2)
    shelf.put(_doc(NS, OTHER), chunks=3)
    shelf.refuse_in = NS
    _lacks_the_removal(monkeypatch, shadow_served=True)
    with pytest.raises(HeadMoved):
        _bulk_delete(URI, OTHER)
    assert not shelf.live(SHADOW, URI) and shelf.live(NS, OTHER)
    [(record, before)] = records
    assert (record["kind"], record["namespace"], before) == ("knowledge.bulk_delete", NS, [])
    assert json.loads(record["body"])["addresses"] == [address_sha256(URI), address_sha256(OTHER)]


def test_under_postgres_a_partial_success_keeps_the_record_its_shadow_commit_carried(
    shelf: Shelf, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The journal's removal under the Postgres authority, whose outbox is Postgres: the
    shadow's head commit carries the record (`commit_pending`), and the target's commit
    is refused (HeadMoved) before it writes. Fails when the record goes outside the
    shadow's commit, is lost with the target's refusal, or names fewer addresses than the
    call: the shadow document went, and a restore past the record must take it out
    again."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "governance_journal_store", "")
    monkeypatch.setattr(governance_journal, "removal", JOURNAL_REMOVAL)
    records: list[tuple[dict[str, Any], Any]] = []  # each row, the commit that carried it

    async def insert_pg(rows: list[dict[str, Any]], *, conn: Any) -> None:
        records.extend((dict(r), conn) for r in rows)

    monkeypatch.setattr(governance_outbox, "insert_pg", insert_pg)
    shelf.put(_doc(SHADOW, URI), chunks=2)
    shelf.put(_doc(NS, OTHER), chunks=3)
    shelf.refuse_in = NS
    _lacks_the_removal(monkeypatch, shadow_served=True)
    with pytest.raises(HeadMoved):
        _bulk_delete(URI, OTHER)
    assert not shelf.live(SHADOW, URI) and shelf.live(NS, OTHER)
    [(record, carried_by)] = records
    assert (record["kind"], record["namespace"], carried_by) == (
        "knowledge.bulk_delete",
        NS,
        SHADOW,
    )
    assert json.loads(record["body"])["addresses"] == [address_sha256(URI), address_sha256(OTHER)]
