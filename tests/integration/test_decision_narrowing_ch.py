"""A narrowing on the real schema: the unreviewed decision mined from the source's
documents retires in the collection; the one a person pinned, which two documents of the
source state, leaves the collection as one decision of the mirror per document, each at
the collection decision's key under its document's copy: one keeps its memory id, the
other is a new decision, each pinned, its record scoped to the address its document's
copy takes in the mirror, whose list governs who reads it, and holding that document's
edge: a person that list names reads it as a precedent of the collection, and a reader of
the collection no list names reads none of its versions; a decision of another source
stays. A decision that moves whole takes along every row its memory id or key names (a
change request, a code link, event and instruction references, belief sources, its folded
rows) and a writer's own edit, deletes the reinforcement row an older build folds into
without copying it, and a link another decision holds to it names it in the mirror. A
version another source supports stays in the collection's decision, and the mirror's copy
of the version that leaves, said later, revises it; parts with no version in common each
become a new decision and the collection's is purged, a version the extractor retired
before the narrowing being no writer's edit to keep; a part of two versions is copied
oldest first; a version no source can state again leaves with its item; an unreviewed
decision another source supports retires when an item of the source wrote its words, a
version the other source keeps live or a later one only the item supports, and the other
source's document is asked to be mined again, which states the decision again from that
document's words alone. The decision that keeps its id leaves without the proposal and
the edge another document of the source gave it; a copy cut off after its first version
goes on from it; a version another source states again is queued under the change, and
its row ends `moved` past the change's cap or its deadline, or, once stated again, lists
the decision `returned` to the person who confirmed it; a new decision of the whole
collection with a narrowed one's category and scenario keeps the key it derives, which no
mirror holds.

A defect these fail on: a kept decision left readable to the whole collection, a part
moved under the wrong scope or with another document's edge or proposal, a moved
decision the reader its document's copy lists cannot read, a copy that loses the pin a
person made or a version, a cut-off copy that blocks every later run, a moved decision
under a new id, a mirror holding a key of the whole collection, a row of a moved decision
or a link to it lost, a writer's edit left readable to the whole collection, a decision
of another source moved or retired, a version another source supports taken from the
collection, a version left in the collection that only an item gave its words or whose
re-derivation ended unwritten, an unreviewed decision left holding an item's words or
gone from the collection with no mining asked to state it again, a returned decision its
confirmer is not told of, a decision left `edited` for a version the extractor retired,
or a collection key that depends on what a mirror holds.
Documents, mining, reads and the re-derivation worker run in-process with the fleet gates
open. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import request_work
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now, utc_now
from server.core.naming import shadow_of
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.addresses import decision_address
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, stored_uri
from server.knowledge.store import decision_mining as mining_rows
from server.knowledge.store import sources
from server.memory.api.models_decision import DecisionPrecedentsInput, DecisionRow, ReturnedOut
from server.memory.app import (
    decision_current,
    decision_lineage_links,
    decision_mirror,
    decision_moves,
    decision_narrowing,
    decision_review,
    labels,
    reinforcement,
)
from server.memory.app.decision import handle_decision_precedents
from server.memory.app.provenance import acting_as
from server.memory.domain import decision_rederive as rd
from server.memory.domain.decision_lineage_links import ScopeLink
from server.memory.domain.decision_scope import under_origin
from server.memory.domain.labels import LabelSet
from server.memory.domain.lineage import EXTRACTOR_AGENT, extractor_key
from server.memory.domain.protection import RefusedChange
from server.memory.store import change_requests, decision_proposals, decision_sources
from server.memory.store import decision_rederivations as rederivations
from server.memory.store.decision_rederivations import Rederivation
from server.operations.base import Role
from tests.integration import _decision_moves as dm
from tests.integration import _lineage as lineage
from tests.integration import _mirrored_copy
from tests.integration import _rederive as rx
from tests.integration import _reviews as rv
from tests.integration import _versions as v
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


# A page of OTHER that states a decision's versions too, and one item of SOURCE.
WIDE = "wiki/retries.md"
ITEM = "items/retries.md"
# What the kept decision of `_decision_moves.narrowing_world` says, and the text of each
# copy of its documents in the mirror.
KEPT = "We settle the retries plan."
COPY_TEXT = "Retry notes for the storage team."


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, the fake model chosen on
    purpose, every live server past the lineage, scope and re-derivation marks, a change's
    cap of versions stated again at 1000, the re-derivation worker's pass reading this org
    alone (`_rederive.opened`), and this process's writes running as a fleet that runs the
    link writers, so a split joins its decisions."""
    from server.knowledge.app import item_links_write

    async def opened() -> bool:
        return True

    dm.open_gates(monkeypatch)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    await get_client().connect()
    org = unique_org("dcnarrow")
    rx.opened(monkeypatch, org)
    return org


async def test_a_narrowing_moves_a_kept_decision_by_document_and_retires_the_unreviewed(
    org: str,
) -> None:
    w = await dm.narrowing_world(org)
    counts, listed = await decision_narrowing.preview(org, dm.COLLECTION, dm.SOURCE)
    assert (counts.move, counts.retire) == (1, 1)
    assert [a.memory_key for a in listed] == [w.kept]
    (affected,) = listed
    assert affected.moving and (affected.staying, affected.rederive) == ((), ())

    out = await dm.narrow(org)
    assert (out.retired, out.moved, out.split, out.left) == ([w.unreviewed], [w.kept], [], {})

    # The collection keeps no row of the kept decision; the unreviewed one is withdrawn
    # there, and the other source's decision stays live.
    left = await lineage.rows(org, dm.COLLECTION)
    assert set(left) == {w.unreviewed, w.other}
    assert left[w.unreviewed]["tombstoned_at"] is not None
    assert left[w.other]["tombstoned_at"] is None
    assert {e["state"] for e in await lineage.edges(org, memory_key=w.other)} == {"live"}

    # The mirror holds one pinned decision per document, at the kept decision's key under
    # its document's copy there, scoped to that copy and holding that document's edge: one
    # keeps the kept decision's id, the other is a copy under a new one.
    held = await lineage.rows(org, dm.STORE)
    assert set(held) == {under_origin(w.kept, dm.copy_of(i)) for i in w.items}
    (kept,) = [k for k, r in held.items() if r["memory_id"] == w.ids[w.kept]]
    (copy,) = set(held) - {kept}
    assert held[kept]["pinned"] and held[copy]["pinned"]
    scoped: dict[str, str] = {}
    for key in (kept, copy):
        records = await dm.records(org, dm.STORE, key)
        assert records
        (scope,) = {str(r["record"]["scope"]) for r in records.values()}
        assert {decision_mirror.governing_item(r["record"]) for r in records.values()} == {scope}
        live = [
            e
            for e in await lineage.edges(org, memory_key=key, namespace=dm.STORE)
            if e["state"] == "live"
        ]
        assert [(dm.copy_of(e["source_uri"]), e["memory_id"]) for e in live] == [
            (scope, str(held[key]["memory_id"]))
        ]
        assert key == under_origin(w.kept, scope)
        scoped[key] = scope
    # Each is read through its document's copy in the mirror, which holds its list.
    assert sorted(scoped.values()) == sorted(dm.copy_of(i) for i in w.items)
    _counts, found = await decision_moves.narrowing_preview(org, dm.COLLECTION, dm.SOURCE)
    assert found == {}


async def test_a_moved_decision_is_read_through_its_document_s_list_alone(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    w = await dm.narrowing_world(org)
    listed = dict(zip(w.items, ("reader-one", "reader-two"), strict=True))
    mirror, src = await _listed_copies(org, listed)
    out = await dm.narrow(org, mirror=mirror, source_id=src.source_id)
    assert (out.moved, out.left) == ([w.kept], {})
    by_copy: dict[str, str] = {}
    for key in await lineage.rows(org, mirror):
        records = await dm.records(org, mirror, key)
        (scope,) = {str(r["record"]["scope"]) for r in records.values()}
        by_copy[scope] = key

    # Each person a document's list names reads, as a precedent of the collection, the
    # decision moved with that document, admitted through the list of the copy the source
    # stores; a reader of the collection neither list names reads none of its versions,
    # from the mirror or from the collection. A mirrored copy is served where the server
    # requires sign-in.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    moved = set(by_copy.values())
    for item, reader in listed.items():
        (found,) = [p for p in await _precedents(org, reader) if p.memory_key in moved]
        assert found.memory_key == by_copy[stored_uri(src, item)]
        assert (found.namespace, found.access) == (dm.COLLECTION, decision_mirror.PER_ITEM)
    unlisted = await _precedents(org, "outsider")
    assert not [p for p in unlisted if p.memory_key in moved or "retries" in p.outcome]


async def _listed_copies(org: str, listed: Mapping[str, str]) -> tuple[str, KnowledgeSource]:
    """SOURCE registered as a mirrored source of COLLECTION, with a live mirror that holds
    the copy of each document of `listed` where the source stores it (`stored_uri`), under
    a list that names that document's reader alone, as the switch's sync sends them: the
    mirror and the source."""
    (first, reader), *rest = listed.items()
    copy = await _mirrored_copy.install(
        org, dm.COLLECTION, COPY_TEXT, AccessList(owner=reader), name=dm.SOURCE, public_uri=first
    )
    src = await sources.get_source(org, dm.COLLECTION, dm.SOURCE)
    assert src is not None and copy.uri == stored_uri(src, first)
    for item, reader in rest:
        await _mirrored_copy.document(
            org,
            copy.mirror,
            stored_uri(src, item),
            COPY_TEXT,
            title=item,
            access_json=to_json(AccessList(owner=reader)),
            tags=(f"source-id:{src.source_id}",),
        )
    return copy.mirror, src


async def _precedents(org: str, subject: str) -> list[DecisionRow]:
    """What `decision.precedents` answers `subject`, a person who reads COLLECTION, for
    the kept decision's words: run in a task of its own with its own request bag, as the
    transport runs a request, so its read of the mirror is this request's alone."""

    async def call() -> list[DecisionRow]:
        set_current_auth(
            AuthInfo(
                subject=subject,
                org=org,
                namespaces=(dm.COLLECTION,),
                roles=(Role.VIEWER,),
                is_service_account=False,
                session_id=uuid.uuid4().hex,
            )
        )
        with request_work.bind(request_work.RequestWork()):
            out = await handle_decision_precedents(
                DecisionPrecedentsInput(org=org, namespace=dm.COLLECTION, query=KEPT, top_k=25)
            )
        return out.precedents

    return await asyncio.create_task(call())


@pytest.mark.parametrize(
    "said",
    [
        [("We retry three times.", [(dm.SOURCE, ITEM), (dm.OTHER, WIDE)])],
        [
            ("We retry three times.", [(dm.OTHER, WIDE)]),
            ("We retry five times.", [(dm.SOURCE, ITEM)]),
        ],
    ],
    ids=["a version both state", "a later version only the item states"],
)
async def test_an_unreviewed_decision_another_source_supports_retires_when_an_item_wrote_it(
    org: str, said: list[tuple[str, list[tuple[str, str]]]]
) -> None:
    # WIDE's words state the decision the fake model mines from them, under its key.
    await lineage.add(org, dm.COLLECTION, WIDE, v.doc(v.THREE))
    key, _ids = await dm.versioned(org, v.SECTION, said, pinned=False)
    assert key == v.key()
    counts, listed = await decision_narrowing.preview(org, dm.COLLECTION, dm.SOURCE)
    assert (counts.move, counts.retire, listed) == (0, 1, [])
    mined = await _mined_rows(org, [WIDE, ITEM])

    # Nobody reviewed it and ITEM wrote words of it, a version WIDE keeps live or one only
    # ITEM supports: it retires, every edge dropped, WIDE's too, so the collection keeps
    # none of ITEM's words; nothing goes to the mirror, which mines ITEM's copy again.
    # WIDE's mining row turns pending, asking for the key, so its next mining states the
    # decision again from WIDE's words; ITEM's row is left as it is.
    out = await dm.narrow(org)
    assert (out.retired, out.moved, out.split, out.left) == ([key], [], [], {})
    assert (await lineage.rows(org, dm.COLLECTION))[key]["tombstoned_at"] is not None
    assert await _live(org, key) == []
    assert await lineage.rows(org, dm.STORE) == {}
    after = await mining_rows.rows_of(org, list(mined))
    assert {r.source_uri: (r.state, r.compare_keys) for r in after.values()} == {
        WIDE: ("pending", (key,)),
        ITEM: ("mined", ()),
    }

    # That mining, run here as the mining worker runs an asked row, states the decision
    # again in the collection from WIDE's words alone: WIDE's is its one live edge, and
    # it holds none of ITEM's words.
    await lineage.extract(org, dm.COLLECTION, WIDE, compare_again=(key,))
    await v.edges_settled(org)
    assert (await lineage.rows(org, dm.COLLECTION))[key]["tombstoned_at"] is None
    assert await _live(org, key) == [(dm.COLLECTION, WIDE)]
    stated = str((await v.head(org, dm.COLLECTION, key)).value)
    assert "three times with backoff" in stated and "We retry" not in stated


async def test_a_repeat_after_the_copy_reuses_it(org: str, monkeypatch: pytest.MonkeyPatch) -> None:
    w = await dm.narrowing_world(org)
    move = decision_narrowing.decision_moves.move

    async def busy(*_args: Any, **_kwargs: Any) -> Any:
        return decision_narrowing.decision_moves.Moved(w.kept, "busy")

    monkeypatch.setattr(decision_narrowing.decision_moves, "move", busy)
    out = await dm.narrow(org)
    assert (out.moved, out.left) == ([], {w.kept: "busy"})
    copies = set(await lineage.rows(org, dm.STORE))
    assert len(copies) == 1

    monkeypatch.setattr(decision_narrowing.decision_moves, "move", move)
    again = await dm.narrow(org)
    assert (again.moved, again.left) == ([w.kept], {})
    held = set(await lineage.rows(org, dm.STORE))
    assert held == {under_origin(w.kept, dm.copy_of(i)) for i in w.items} and copies < held


async def _memory_id(org: str, key: str) -> str:
    return str((await lineage.rows(org, dm.COLLECTION))[key]["memory_id"])


async def _mined_rows(org: str, uris: list[str]) -> list[tuple[str, str, str]]:
    """A mining row of each document of COLLECTION at `uris`, mined at its revision, each
    under a source of its own; their keys."""
    now = utc_now()
    rows = [
        mining_rows.MiningRow(
            namespace=dm.COLLECTION,
            source_id=str(uuid.uuid4()),
            doc_namespace=dm.COLLECTION,
            source_uri=uri,
            revision="r1",
            origin="document",
            said_at=now,
            ripe_at=now,
            state="mined",
            mined_revision="r1",
            mined_at=now,
            version=1,
        )
        for uri in uris
    ]
    await mining_rows.write(org, rows)
    return [r.key for r in rows]


async def _live(org: str, key: str) -> list[tuple[str, str]]:
    """(namespace, document) of each live edge of the decision `key`, in either store."""
    return [
        (str(e["namespace"]), str(e["source_uri"]))
        for e in await lineage.edges(org, memory_key=key)
        if e["state"] == "live"
    ]


async def test_a_version_another_source_supports_stays_and_the_copy_said_later_revises_it(
    org: str,
) -> None:
    item = "items/retries.md"
    key, (first, _second) = await dm.versioned(
        org,
        "retries",
        [
            ("We retry three times.", [(dm.OTHER, "wiki/retries.md")]),
            ("We retry five times.", [(dm.SOURCE, item)]),
        ],
    )
    memory_id = await _memory_id(org, key)
    out = await dm.narrow(org)
    assert (out.moved, out.split, out.left) == ([], [key], {})

    # The collection's decision keeps its id and the version the other source supports;
    # the version only the item supports leaves it, with the item's edge.
    held = await lineage.rows(org, dm.COLLECTION)
    assert str(held[key]["memory_id"]) == memory_id and held[key]["tombstoned_at"] is None

    async def purged() -> bool | None:
        return True if set(await dm.records(org, dm.COLLECTION, key)) == {first} else None

    assert await eventually(purged, max_wait=30, description="the moved version purged")
    assert await _live(org, key) == [(dm.COLLECTION, "wiki/retries.md")]

    # The mirror's copy holds the version that left, scoped to its item and pinned, and,
    # said later, revises the collection's decision.
    copies = await lineage.rows(org, dm.STORE)
    (copy,) = set(copies)
    assert copies[copy]["pinned"]
    records = await dm.records(org, dm.STORE, copy)
    assert [str(r["record"]["scope"]) for r in records.values()] == [dm.copy_of(item)]
    assert "five times" in v.statement(records[v.active(records)])
    links = await v.links_of(org, dm.STORE, copy)
    assert (decision_address(dm.STORE, copy), decision_address(dm.COLLECTION, key)) in links.get(
        "revises", []
    )


async def test_parts_with_no_version_in_common_are_new_decisions_and_the_decision_is_purged(
    org: str,
) -> None:
    first, second = "items/retries.md", "items/retries-notes.md"
    key, _ids = await dm.versioned(
        org,
        "retries",
        [
            ("We retry three times.", [(dm.SOURCE, first)]),
            ("We retry five times.", [(dm.SOURCE, second)]),
        ],
    )
    memory_id = await _memory_id(org, key)
    out = await dm.narrow(org)
    assert (out.moved, out.split, out.left) == ([key], [], {})

    # Neither part holds every version, so neither keeps the decision's id: the
    # collection's is purged, and each part is a pinned decision of the mirror holding its
    # own version, scoped to its item.
    assert key not in await lineage.rows(org, dm.COLLECTION)
    held = await lineage.rows(org, dm.STORE)
    assert len(held) == 2 and key not in held
    assert memory_id not in {str(r["memory_id"]) for r in held.values()}
    assert all(r["pinned"] for r in held.values())
    said: dict[str, str] = {}
    for copy in held:
        records = await dm.records(org, dm.STORE, copy)
        (scope,) = {str(r["record"]["scope"]) for r in records.values()}
        (rec,) = records.values()
        said[scope] = v.statement(rec)
    assert sorted(said) == sorted([dm.copy_of(first), dm.copy_of(second)])
    assert "three times" in said[dm.copy_of(first)]
    assert "five times" in said[dm.copy_of(second)]


async def test_a_version_the_extractor_retired_is_no_writers_edit(org: str) -> None:
    first, second = "items/retries.md", "items/retries-notes.md"
    key, ids = await dm.versioned(
        org,
        "retries",
        [
            ("We retry three times.", [(dm.SOURCE, first)]),
            ("We retry four times.", [(dm.OTHER, WIDE)]),
            ("We retry five times.", [(dm.SOURCE, second)]),
        ],
    )
    # WIDE stopped stating its version: the extractor retires it, the decision being
    # pinned, its row left as it is, then drops WIDE's edge. The version's record stays,
    # tombstoned, and its memory version keeps its text.
    with acting_as(SYNC_WORKER_ACTOR):
        await decision_current.retire_versions(
            org, dm.COLLECTION, key, [ids[1]], move_row=False, row=None
        )
    named = extractor_key(dm.COLLECTION, key)
    edges = (await decision_sources.edges_of_decisions(org, [named]))[named]
    await decision_sources.drop_edges(org, [e for e in edges if e.source_uri == WIDE], wait=True)

    # The retired version is no writer's edit for the narrowing to keep: neither part
    # holds the other's version, so each is a decision of the mirror and the collection's
    # is purged, never left `edited`.
    out = await dm.narrow(org)
    assert (out.moved, out.split, out.left) == ([key], [], {})
    assert key not in await lineage.rows(org, dm.COLLECTION)
    held = await lineage.rows(org, dm.STORE)
    assert len(held) == 2 and key not in held


async def test_a_part_of_two_versions_is_copied_oldest_first_and_the_first_item_keeps_the_id(
    org: str,
) -> None:
    first, second = "items/retries.md", "items/retries-notes.md"
    both = [(dm.SOURCE, first), (dm.SOURCE, second)]
    key, _ids = await dm.versioned(
        org, "retries", [("We retry three times.", both), ("We retry five times.", both)]
    )
    memory_id = await _memory_id(org, key)
    out = await dm.narrow(org)
    assert (out.moved, out.split, out.left) == ([key], [], {})

    # The item that said the decision first keeps its id, at the key under its copy; the
    # other item's copy holds both versions at the key under its own, the later one
    # current, each pinned.
    held = await lineage.rows(org, dm.STORE)
    at, copy = (under_origin(key, dm.copy_of(item)) for item in (first, second))
    assert set(held) == {at, copy}
    assert str(held[at]["memory_id"]) == memory_id
    assert held[at]["pinned"] and held[copy]["pinned"]
    kept = await dm.records(org, dm.STORE, at)
    assert {str(r["record"]["scope"]) for r in kept.values()} == {dm.copy_of(first)}
    copied = await dm.records(org, dm.STORE, copy)
    assert len(copied) == 2
    assert {str(r["record"]["scope"]) for r in copied.values()} == {dm.copy_of(second)}
    assert "five times" in v.statement(copied[v.active(copied)])
    assert sorted(await _live(org, at)) == [(dm.STORE, first)]
    assert sorted(await _live(org, copy)) == [(dm.STORE, second)]


async def test_a_version_no_source_can_state_again_leaves_with_its_item(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import decision_rederive

    async def none_told(_org: str, refs: Any, _names: Any) -> dict[Any, bool]:
        return dict.fromkeys(refs, False)

    monkeypatch.setattr(decision_rederive, "_told", none_told)
    item, wide = ITEM, WIDE
    key, (only,) = await dm.versioned(
        org, "retries", [("We retry three times.", [(dm.SOURCE, item), (dm.OTHER, wide)])]
    )
    memory_id = await _memory_id(org, key)
    _counts, (affected,) = await decision_narrowing.preview(org, dm.COLLECTION, dm.SOURCE)
    assert (affected.moving, affected.rederive) == ((), (only,))

    # No person of the other source was told a model reads it, so the version is not
    # stated again from its words: it leaves with the item, which holds every version and
    # so keeps the decision's id, at the key under its copy; the other source's edge is
    # dropped, for the collection's next mining to place its document again.
    out = await dm.narrow(org)
    assert (out.moved, out.split, out.left) == ([key], [], {})
    assert key not in await lineage.rows(org, dm.COLLECTION)
    held = await lineage.rows(org, dm.STORE)
    at = under_origin(key, dm.copy_of(item))
    assert set(held) == {at} and str(held[at]["memory_id"]) == memory_id
    assert await _live(org, at) == [(dm.STORE, item)]


async def test_the_decision_that_keeps_its_id_leaves_without_what_another_document_gave_it(
    org: str,
) -> None:
    draft = "items/retries-draft.md"
    key, _ids = await dm.versioned(org, "retries", [("We retry three times.", [(dm.SOURCE, ITEM)])])
    memory_id = await _memory_id(org, key)
    await dm.proposed(org, key, draft)
    assert (await decision_proposals.stored_of(org, dm.COLLECTION, [key])).get(key)

    # The draft states no version, so the item's part holds every version and keeps the
    # decision's id: the draft's proposal and its edge are dropped before the move, so the
    # readers of ITEM read neither.
    out = await dm.narrow(org)
    assert (out.moved, out.split, out.left) == ([key], [], {})
    held = await lineage.rows(org, dm.STORE)
    at = under_origin(key, dm.copy_of(ITEM))
    assert set(held) == {at} and str(held[at]["memory_id"]) == memory_id
    edges = await lineage.edges(org, memory_key=at, namespace=dm.STORE)
    assert [str(e["source_uri"]) for e in edges if e["state"] != "deleted"] == [ITEM]
    assert not (await decision_proposals.stored_of(org, dm.STORE, [at])).get(at)


# The tables a decision that moves whole carries by its memory id or key besides its
# versions, records, edges and reviews: one row each, written by `_named_rows`.
_NAMED = (
    "memory_change_requests",
    "memory_code_links",
    "memory_event_refs",
    "memory_instruction_refs",
    "memory_belief_sources",
    "memory_folds",
)
# The table a move deletes the decision's rows from at the source and copies none of:
# the reinforcement row an older build folds into (`decision_moves.MOVE_TABLES`).
_DROPPED = ("memory_reinforcement",)


# The label of what the asker of `_named_rows` read: a namespace the decision's readers
# may not read.
_ASKED_LABEL = LabelSet(("finance#0",), (), "bot", "agent")


async def _named_rows(org: str, key: str, memory_id: str) -> None:
    """The row `memory.suggest_change` files for a writer on the decision `key` of
    COLLECTION, with `_ASKED_LABEL` recorded first as that op records it, and a code link,
    an event and an instruction reference, a belief source, the folded row the usage fold
    writes and the reinforcement row an older build writes for the decision, each under
    `memory_id`."""
    asked = "human:ana@example.com"
    change = RefusedChange(
        org=org,
        namespace=dm.COLLECTION,
        memory_id=memory_id,
        memory_key=key,
        version=1,
        action="text",
        value="We retry twice.",
    )
    await labels.record_write(org, dm.COLLECTION, _ASKED_LABEL, actor=asked)
    await change_requests.put(
        [
            change_requests.ask_row(
                change,
                fingerprint="f" * 64,
                requester=asked,
                identity={"agent": EXTRACTOR_AGENT, "user_id": "-", "session_id": "-"},
                reason="Twice is enough.",
                base_sha256="",
                asked_by=asked,
                asked_agent="",
                asked_session="",
                now=naive_utc_now(),
                label=_ASKED_LABEL,
            )
        ]
    )
    base = {"org": org, "namespace": dm.COLLECTION, "memory_id": memory_id, "memory_key": key}
    own = {"agent": EXTRACTOR_AGENT, "user_id": "-", "session_id": "-"}
    ch = get_client()
    code = {"code_namespace": "code", "path": "retry.py", "qualified_name": "retry"}
    await ch.insert("loom.memory_code_links", [base | code | {"version": 1}])
    event = {"code_namespace": "code", "ref": "12", "inputs_hash": "h"}
    await ch.insert(
        "loom.memory_event_refs",
        [base | own | event | {"written_at": naive_utc_now(), "version": 1}],
    )
    await ch.insert(
        "loom.memory_instruction_refs", [base | own | {"repo_id": "repo-1", "version": 1}]
    )
    await ch.insert("loom.memory_belief_sources", [base | {"evidence_id": str(uuid.uuid4())}])
    folded = reinforcement.build_reinforcement_row(
        org=org,
        namespace=dm.COLLECTION,
        agent=EXTRACTOR_AGENT,
        user_id="-",
        memory_key=key,
        memory_id=memory_id,
        reinforcement_count=3,
    )
    await reinforcement.insert_reinforcement_rows([folded], ch=ch)
    await ch.insert("loom.memory_reinforcement", [base | {"agent": EXTRACTOR_AGENT}])


async def _named_at(org: str, namespace: str, memory_id: str) -> dict[str, list[str]]:
    """table -> the keys its rows of `memory_id` in `namespace` name, of each table of
    `_NAMED` and `_DROPPED` that holds one."""
    out: dict[str, list[str]] = {}
    for table in (*_NAMED, *_DROPPED):
        rows = await get_client().query_all(
            f"SELECT memory_key FROM loom.{table} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND toString(memory_id) = {id:String}",
            {"org": org, "ns": namespace, "id": memory_id},
        )
        if rows:
            out[table] = sorted(str(r["memory_key"]) for r in rows)
    return out


async def test_a_decision_that_moves_whole_keeps_its_rows_and_the_links_to_it(org: str) -> None:
    key, _ids = await dm.versioned(org, "retries", [("We retry three times.", [(dm.SOURCE, ITEM)])])
    memory_id = await _memory_id(org, key)
    await _named_rows(org, key, memory_id)
    # Another source's decision, which stays, restates this one.
    holder, _ = await dm.versioned(org, "quotas", [("We cap quotas.", [(dm.OTHER, WIDE)])])
    held = decision_lineage_links.Held(org, dm.COLLECTION, holder, await _memory_id(org, holder))
    await held.send(add=[ScopeLink("restates", decision_address(dm.COLLECTION, key))])

    # ITEM's part holds every version, so the decision moves whole, at the key under
    # ITEM's copy: every row its id names goes with it, renamed to that key, except the
    # reinforcement row an older build writes, which the purge deletes; none is left in
    # the collection, and the holder's link names it in the mirror.
    out = await dm.narrow(org)
    assert (out.moved, out.split, out.left) == ([key], [], {})
    at = under_origin(key, dm.copy_of(ITEM))
    assert set(await lineage.rows(org, dm.STORE)) == {at}
    assert await _named_at(org, dm.STORE, memory_id) == {t: [at] for t in _NAMED}
    assert await _named_at(org, dm.COLLECTION, memory_id) == {}
    # The ask's label set is held under the store's shadow, where an erasure finds it.
    carried = await labels.items_of_set(org, shadow_of(dm.STORE), _ASKED_LABEL.label_set_id)
    assert carried == (0, ())
    restates = (await v.links_of(org, dm.COLLECTION, holder)).get("restates", [])
    owner = decision_address(dm.COLLECTION, holder)
    assert (owner, decision_address(dm.STORE, at)) in restates
    assert (owner, decision_address(dm.COLLECTION, key)) not in restates


async def test_a_writers_own_edit_moves_with_the_decision_and_leaves_the_collection(
    org: str,
) -> None:
    key, _ids = await dm.versioned(org, "retries", [("We retry three times.", [(dm.SOURCE, ITEM)])])
    memory_id = await _memory_id(org, key)
    await lineage.freeze(org, dm.COLLECTION, key, memory_id, "edited")
    edited = str((await v.head(org, dm.COLLECTION, key)).value)
    assert "Kept for an hour." in edited

    # The edit is the decision's head, and ITEM's part holds every version: the decision
    # moves whole, the edit with it, read through ITEM's copy alone; the collection keeps
    # no row or version of it.
    out = await dm.narrow(org)
    assert (out.moved, out.split, out.left) == ([key], [], {})
    assert key not in await lineage.rows(org, dm.COLLECTION)
    versions = await get_client().query_one(
        "SELECT count() AS n FROM loom.memory_versions WHERE org = {org:String}"
        " AND namespace = {ns:String} AND toString(memory_id) = {id:String}",
        {"org": org, "ns": dm.COLLECTION, "id": memory_id},
    )
    assert int((versions or {}).get("n") or 0) == 0
    at = under_origin(key, dm.copy_of(ITEM))
    held = await lineage.rows(org, dm.STORE)
    assert set(held) == {at} and str(held[at]["memory_id"]) == memory_id
    assert str((await v.head(org, dm.STORE, at)).value) == edited
    records = await dm.records(org, dm.STORE, at)
    assert {str(r["record"]["scope"]) for r in records.values()} == {dm.copy_of(ITEM)}


async def test_a_copy_cut_off_after_its_first_version_goes_on_from_it(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = "items/retries-notes.md"
    both = [(dm.SOURCE, ITEM), (dm.SOURCE, second)]
    key, _ids = await dm.versioned(
        org, "retries", [("We retry three times.", both), ("We retry five times.", both)]
    )
    copy_version = decision_narrowing.copy_version
    calls = 0

    async def cut_off(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("the run stopped")
        return await copy_version(*args, **kwargs)

    # The run stops after the second item's copy holds its first version, before its
    # edges: the collection's decision is left as it was.
    monkeypatch.setattr(decision_narrowing, "copy_version", cut_off)
    out = await dm.narrow(org)
    assert (out.moved, out.left) == ([], {key: "failed"})
    (copy,) = set(await lineage.rows(org, dm.STORE))
    assert len(await dm.records(org, dm.STORE, copy)) == 1
    assert await _live(org, copy) == []
    assert key in await lineage.rows(org, dm.COLLECTION)

    # The next run writes the version the copy lacks over it, then its edge, naming both.
    monkeypatch.setattr(decision_narrowing, "copy_version", copy_version)
    again = await dm.narrow(org)
    assert (again.moved, again.left) == ([key], {})
    assert set(await lineage.rows(org, dm.STORE)) == {under_origin(key, dm.copy_of(ITEM)), copy}
    copied = await dm.records(org, dm.STORE, copy)
    assert len(copied) == 2
    assert "five times" in v.statement(copied[v.active(copied)])
    (edge,) = [
        e
        for e in await lineage.edges(org, memory_key=copy, namespace=dm.STORE)
        if e["state"] == "live"
    ]
    assert (edge["source_uri"], sorted(edge["record_ids"])) == (second, sorted(copied))


async def _restated_by_wide(org: str) -> tuple[str, str, str]:
    """A decision a person pinned whose first version WIDE states, and whose second, said
    later, ITEM states and WIDE states too: (its key, first, second)."""
    key, (first, second) = await dm.versioned(
        org,
        "retries",
        [
            ("We retry three times.", [(dm.OTHER, WIDE)]),
            ("We retry five times.", [(dm.SOURCE, ITEM), (dm.OTHER, WIDE)]),
        ],
    )
    return key, first, second


async def _rows(org: str, key: str) -> list[Rederivation]:
    """The decision's re-derivation rows in the collection."""
    return await rederivations.of_key(org, (dm.COLLECTION, EXTRACTOR_AGENT, "-", "-", key))


async def _only(org: str, key: str, record_id: str) -> None:
    """Return once the collection's decision holds the version `record_id` alone."""

    async def purged() -> bool | None:
        return True if set(await dm.records(org, dm.COLLECTION, key)) == {record_id} else None

    assert await eventually(purged, max_wait=30, description="the moved version purged")


async def _copied_words(org: str) -> str:
    """What the mirror's one copy states, pinned and scoped to ITEM's copy there."""
    copies = await lineage.rows(org, dm.STORE)
    (copy,) = set(copies)
    assert copies[copy]["pinned"]
    records = await dm.records(org, dm.STORE, copy)
    assert {str(r["record"]["scope"]) for r in records.values()} == {dm.copy_of(ITEM)}
    return v.statement(records[v.active(records)])


async def test_a_version_past_the_change_s_cap_moves_and_its_row_ends_moved(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_decision_rederive_max_per_removal", 0)
    key, first, second = await _restated_by_wide(org)
    out = await dm.narrow(org)
    assert (out.split, out.left) == ([key], {})

    # The change has no room to state the second version again from WIDE's words: it
    # leaves the collection's decision, its copy in the mirror, and its row ends `moved`.
    (row,) = await _rows(org, key)
    assert (row.record_id, row.state, row.reason, row.on_fail) == (
        second,
        rd.MOVED,
        rd.REMOVAL_CAP,
        rd.ON_FAIL_MOVE,
    )
    await _only(org, key, first)
    assert "five times" in await _copied_words(org)


async def test_a_version_not_stated_again_by_its_deadline_moves_and_its_row_ends_moved(
    org: str,
) -> None:
    key, first, second = await _restated_by_wide(org)
    out = await dm.narrow(org)
    assert (out.split, out.left) == ([key], {})

    # The second version stays, stripped, queued to be stated again from WIDE's words,
    # and the mirror holds its copy.
    (row,) = await _rows(org, key)
    assert (row.record_id, row.state, row.on_fail, row.released) == (
        second,
        rd.PENDING,
        rd.ON_FAIL_MOVE,
        True,
    )
    assert row.sources == ((dm.COLLECTION, WIDE),)
    assert set(await dm.records(org, dm.COLLECTION, key)) == {first, second}
    assert "five times" in await _copied_words(org)

    # The deadline passes before a try: the pass purges the version from the collection
    # and ends its row `moved`.
    await rederivations.write(org, [row.moved(due_at=utc_now() - timedelta(seconds=1))])
    result = await rx.run_pass()
    assert (result.purged, result.errors) == (1, [])
    (row,) = await _rows(org, key)
    assert (row.state, row.reason) == (rd.MOVED, rd.DEADLINE)
    await _only(org, key, first)


async def test_a_confirmed_version_stated_again_is_returned_to_its_confirmer(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rv.open_fleet(monkeypatch)
    model = rx.scripted(monkeypatch)
    await lineage.add(org, dm.COLLECTION, WIDE, v.doc(v.FIVE))
    key, _first, second = await _restated_by_wide(org)
    memory_id = await _memory_id(org, key)
    await rv.review(org, dm.COLLECTION, memory_id, "confirm")

    # The confirmed second version stays, queued, and its confirmed text leaves for the
    # mirror with the confirmation; the worker states it again from WIDE's words.
    out = await dm.narrow(org)
    assert (out.split, out.left) == ([key], {})
    assert "five times" in await _copied_words(org)
    (copied,) = (await lineage.rows(org, dm.STORE)).values()
    _version, reviews = await decision_review.reviewed_state(
        org, dm.STORE, str(copied["memory_id"])
    )
    assert reviews >= 1
    result = await rx.run_pass()
    assert (result.done, result.errors, model.restated) == (1, [], 1)
    (row,) = await _rows(org, key)
    assert (row.record_id, row.state) == (second, rd.DONE)
    records = await dm.records(org, dm.COLLECTION, key)
    assert records[v.active(records)]["record"]["outcome"] == rx.RESTATED

    # The text its confirmer stood behind changed: the queue lists the decision
    # `returned`, naming who confirmed it, to that person and to another writer.
    for subject, by_you in ((rv.WRITER, True), ("bo@acme.com", False)):
        rows, _counts = await rv.queue(org, dm.COLLECTION, subject=subject)
        (listed,) = [r for r in rows if r.memory_id == memory_id]
        assert listed.kind == "returned", listed.kinds
        assert listed.returned == ReturnedOut(confirmed_by=f"human:{rv.WRITER}", by_you=by_you)


async def test_a_new_decision_of_the_collection_keeps_its_key_beside_a_narrowed_one(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import mirrors
    from server.memory.app import decision_gates

    w = await dm.narrowing_world(org)
    out = await dm.narrow(org)
    assert out.moved == [w.kept]

    async def every_mirror(_org: str, namespace: str) -> list[str]:
        return [dm.STORE] if namespace == dm.COLLECTION else []

    # A decision of the whole collection with the narrowed one's category and scenario
    # derives the key the narrowed one had in the collection, which no mirror holds: it is
    # stored under it, so the key a writer is answered says nothing of the mirror. The
    # mirrors are asked for only once every replica reads a scoped key.
    monkeypatch.setattr(mirrors, "every_mirror", every_mirror)
    monkeypatch.setattr(decision_gates, "scope_ready", AsyncMock(return_value=True))
    again = await lineage.record_as_extractor(
        org, dm.COLLECTION, f"knowledge:{dm.COLLECTION}/{WIDE}#retries", "retries", "Retry."
    )
    assert again == w.kept
    held, moved = await lineage.rows(org, dm.COLLECTION), await lineage.rows(org, dm.STORE)
    assert set(moved) == {under_origin(w.kept, dm.copy_of(i)) for i in w.items}
    assert w.ids[w.kept] in {str(r["memory_id"]) for r in moved.values()}
    ids = {w.ids[w.kept], *(str(r["memory_id"]) for r in moved.values())}
    assert str(held[again]["memory_id"]) not in ids
