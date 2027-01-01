"""`memory.backlinks`' `evidence_count` counts the distinct turns named by the live links of
the live memories at the key the caller is served: of each identity of the key, under the
namespace and each shadow set the caller reads, the memory of its newest version while the
caller's label condition admits that version and it is no tombstone. A shadow memory's
links are read under the shadow and under the target, where the earlier versions of a
memory revised under a label keep theirs. `loom.memory_belief_sources` has no identity or
label column, so a link of another row of the key that the caller is not served adds
nothing, and neither does a link a write retired, on a replica that trails the retirement.
The other reads of the answer are stubbed; the count runs on clickhouse-local."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope, RequestedRow
from server.memory.api.models_temporal import MemoryBacklinksInput
from server.memory.app import curation as cur
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH
from tests.unit.test_evidence_support_readable import (
    ALICE,
    BOB_HOME,
    CAROL_NOTE,
    DAVE_NOTE,
    ERIN_NOTE,
    HOME,
    HOME_LABELLED,
    KEPT,
    NS,
    READ,
    RELABELLED,
    REMOVED,
    SHADOW,
    TABLES,
    UNREAD,
    TrailingReplica,
    _link,
    _memory,
    _turn,
)

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

HOME_AGAIN = "00000000-0000-0000-0000-0000000000a4"


def _labels(monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None = None) -> None:
    """The caller reads the shadow's set `READ` and holds no `REMOVED`, unless `scope`."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if scope is not None:
            return scope
        return LabelScope(targets=targets, unheld={NS: (REMOVED,)}, shadows={SHADOW: (READ,)})

    monkeypatch.setattr(label_scope, "_loader", loader)


async def _nothing(*_: Any, **__: Any) -> list[Any]:
    return []


async def _served(*_: Any, **__: Any) -> set[str]:
    return set()


async def _none(*_: Any, **__: Any) -> int:
    return 0


async def _withheld(*_: Any, **__: Any) -> bool:
    return True


async def _evidence_count(monkeypatch: pytest.MonkeyPatch, ch: RecordedCH | TrailingReplica) -> int:
    """`evidence_count` of `memory.backlinks` of `home`, a key the caller is served, with
    every read but the count answering nothing."""
    from server.memory.app import graph_support
    from server.memory.store import summary_pages

    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(cur, "unserved_ends", _served)
    monkeypatch.setattr(cur, "key_versions", _nothing)
    monkeypatch.setattr(cur, "dependents_total", _none)
    monkeypatch.setattr(cur.operator_edges_repo, "key_links", _nothing)
    monkeypatch.setattr(summary_pages, "verified_summary_page", _nothing)
    monkeypatch.setattr(graph_support, "withheld", _withheld)
    out = await cur.handle_memory_backlinks(
        MemoryBacklinksInput(org="o", namespace=NS, agent="a", memory_key="home")
    )
    return out.evidence_count


# Alice's row of `home` in the namespace, linked to two turns, and her labelled row of it in
# the shadow, linked to a turn stored beside it.
ALICE_ROWS = (
    _memory(NS, "alice", "home", HOME),
    _link(NS, "home", HOME, 1),
    _link(NS, "home", HOME, 2),
    _turn(NS, 1),
    _turn(NS, 2),
    _memory(SHADOW, "alice", "home", HOME_LABELLED, READ),
    _link(SHADOW, "home", HOME_LABELLED, 3),
    _turn(SHADOW, 3),
)
# The rows of `home` the caller is not served, each with a link of its own: bob's row, which
# carries a removal the caller does not hold; carol's labelled row under a set the caller does
# not read, whose turn its capture stored apart in the shadow; and dave's kept version of his
# row, stored in the shadow under the row's identity and id. Beside them, a link of alice's
# row whose latest row is a tombstone.
HIDDEN = (
    _memory(NS, "bob", "home", BOB_HOME, removed=REMOVED),
    _link(NS, "home", BOB_HOME, 4),
    _turn(NS, 4),
    _memory(SHADOW, "carol", "home", CAROL_NOTE, UNREAD),
    _link(SHADOW, "home", CAROL_NOTE, 5),
    _turn(SHADOW, 5),
    _memory(NS, "dave", "home", DAVE_NOTE),
    _memory(SHADOW, "dave", "home", DAVE_NOTE, KEPT, version=2),
    _link(SHADOW, "home", DAVE_NOTE, 6),
    _turn(SHADOW, 6),
    _link(NS, "home", HOME, 7),
    _link(NS, "home", HOME, 7, tombstoned=True),
)


async def test_rows_of_the_key_the_caller_is_not_served_change_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key also holds a row carrying a removal the caller does not hold, a labelled row
    under a set it does not read and another person's kept version, each with a link. The
    count is the one a namespace without them gives, alice's three links, in one statement.
    Fails when the count reads every link stored at the namespace and key, which counts
    bob's link and none of the shadow's."""
    _labels(monkeypatch)
    alone = RecordedCH(*TABLES, *ALICE_ROWS)
    beside = RecordedCH(*TABLES, *ALICE_ROWS, *HIDDEN)
    counts = await _evidence_count(monkeypatch, alone), await _evidence_count(monkeypatch, beside)
    assert counts == (3, 3)
    assert len(alone.answers) == len(beside.answers) == 1


# An open publication request of alice's labelled row naming the caller, which a read of the
# live heads lets in and no read that groups versions can name.
REQUEST = RequestedRow(HOME_LABELLED, READ, "b" * 64, NS)
# The caller's labels, and the links of `home` it is served: the shadow's set read on any
# row, the same beside the request, read on the rows the caller wrote alone, read on the rows
# another writer wrote alone, the request alone, and no set of the shadow.
FORMS = {
    "reading": (LabelScope(targets=(NS,), shadows={SHADOW: (READ,)}), 3),
    "requested": (
        LabelScope(targets=(NS,), shadows={SHADOW: (READ,)}, requested={SHADOW: (REQUEST,)}),
        3,
    ),
    "own": (LabelScope(targets=(NS,), own_only={SHADOW: frozenset({READ})}, own_actor=ALICE), 3),
    "others": (
        LabelScope(targets=(NS,), own_only={SHADOW: frozenset({READ})}, own_actor="human:x@x.io"),
        2,
    ),
    "requested_alone": (LabelScope(targets=(NS,), requested={SHADOW: (REQUEST,)}), 2),
    "none": (LabelScope(targets=(NS,)), 2),
}


@pytest.mark.parametrize("form", sorted(FORMS))
async def test_a_labelled_row_of_the_key_counts_for_a_reader_of_its_set_alone(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """Alice's labelled row of `home` counts its link for a caller whose labels read its
    set, on any row or on the rows the caller wrote alone, and for no other caller,
    including one an open publication request of the row names; her namespace row counts
    its two for every caller. Fails when the count reads the namespace's links alone, which
    never counts the labelled row's, or admits the version an open request names."""
    scope, links = FORMS[form]
    _labels(monkeypatch, scope)
    assert await _evidence_count(monkeypatch, RecordedCH(*TABLES, *ALICE_ROWS)) == links


@pytest.mark.parametrize("reads", [True, False])
async def test_a_memory_revised_under_a_label_counts_for_a_reader_of_the_revision_alone(
    monkeypatch: pytest.MonkeyPatch, reads: bool
) -> None:
    """A revision under a label leaves a tombstone on the namespace's version and the head
    in the shadow under the same identity and id. For a reader of the head's set the memory
    counts the link its earlier version keeps in the namespace and the head's own; for any
    other reader it counts nothing, as a deleted memory does. Bob's readable row of the key
    counts its link for both. Fails when the count reads the namespace's links alone, which
    counts the earlier version's link for every reader and the head's for none."""
    _labels(monkeypatch, None if reads else LabelScope(targets=(NS,)))
    ch = RecordedCH(
        *TABLES,
        _memory(NS, "alice", "home", RELABELLED),
        _memory(NS, "alice", "home", RELABELLED, version=2, tombstoned=True),
        _memory(SHADOW, "alice", "home", RELABELLED, READ, version=3),
        _link(NS, "home", RELABELLED, 1),
        _link(SHADOW, "home", RELABELLED, 2),
        _memory(NS, "bob", "home", BOB_HOME),
        _link(NS, "home", BOB_HOME, 3),
    )
    assert await _evidence_count(monkeypatch, ch) == (3 if reads else 1)


@pytest.mark.parametrize("reads", [True, False])
async def test_a_turn_linked_under_both_names_counts_once(
    monkeypatch: pytest.MonkeyPatch, reads: bool
) -> None:
    """Alice's memory was revised under a label: its earlier version links two turns in the
    namespace, and the head links one of them again in the shadow, and a third. For a
    reader of the head's set the key counts the three turns and bob's, the one linked under
    both names once, as `memory.evidence` lists it once; any other reader counts bob's
    alone. Fails when the count counts a link once per name it is stored under, which
    reads five turns where four are."""
    _labels(monkeypatch, None if reads else LabelScope(targets=(NS,)))
    ch = RecordedCH(
        *TABLES,
        _memory(NS, "alice", "home", RELABELLED),
        _memory(NS, "alice", "home", RELABELLED, version=2, tombstoned=True),
        _memory(SHADOW, "alice", "home", RELABELLED, READ, version=3),
        _link(NS, "home", RELABELLED, 1),
        _link(NS, "home", RELABELLED, 2),
        _link(SHADOW, "home", RELABELLED, 2),
        _link(SHADOW, "home", RELABELLED, 3),
        _memory(NS, "bob", "home", BOB_HOME),
        _link(NS, "home", BOB_HOME, 4),
    )
    assert await _evidence_count(monkeypatch, ch) == (4 if reads else 1)


@pytest.mark.parametrize("reads", [True, False])
async def test_a_turn_two_memories_link_under_one_name_each_counts_once(
    monkeypatch: pytest.MonkeyPatch, reads: bool
) -> None:
    """Alice's row of `home` in the namespace and her labelled row of it in the shadow are
    two memories, and each links the same turn under its own name. A reader of the
    labelled row's set counts that turn once, since the field counts distinct evidence
    items; a reader of no set counts it once through the namespace row. Fails when the
    count counts a link once per name it is stored under, or once per memory and turn,
    either of which reads 2 for a reader of the set."""
    _labels(monkeypatch, None if reads else LabelScope(targets=(NS,)))
    ch = RecordedCH(
        *TABLES,
        _memory(NS, "alice", "home", HOME),
        _link(NS, "home", HOME, 1),
        _memory(SHADOW, "alice", "home", HOME_LABELLED, READ),
        _link(SHADOW, "home", HOME_LABELLED, 1),
    )
    assert await _evidence_count(monkeypatch, ch) == 1


# Alice's row of `home` and its two links, and what the key then counts: nothing once the
# row is deleted, since a delete leaves its links live; its two links once it is restored;
# and the one link of the memory set again at the identity after the delete, which takes a
# new id.
LINKED = (
    _memory(NS, "alice", "home", HOME),
    _link(NS, "home", HOME, 1),
    _link(NS, "home", HOME, 2),
)
DELETED = (*LINKED, _memory(NS, "alice", "home", HOME, version=2, tombstoned=True))
STATES = {
    "live": (LINKED, 2),
    "deleted": (DELETED, 0),
    "restored": ((*DELETED, _memory(NS, "alice", "home", HOME, version=3)), 2),
    "set_again": (
        (
            *DELETED,
            _memory(NS, "alice", "home", HOME_AGAIN, version=3),
            _link(NS, "home", HOME_AGAIN, 8),
        ),
        1,
    ),
}


@pytest.mark.parametrize("state", sorted(STATES))
async def test_the_key_counts_the_links_of_its_live_memories(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """A memory counts while the newest version at its identity is live: a deleted memory
    counts nothing, a restored one counts its links again, and after the key is set again
    only the new memory's links count. Fails when the count reads every live link stored at
    the key, whatever memory it names and whether that memory is live."""
    _labels(monkeypatch)
    rows, links = STATES[state]
    assert await _evidence_count(monkeypatch, RecordedCH(*TABLES, *rows)) == links


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_written_again_after_its_tombstone_counts_before_and_after_a_merge(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """A link of alice's row is tombstoned and then written again to the same turn in a later
    second: its latest row is live, and the key counts it beside the row's two other links,
    as the merged table holds it. Fails when a link is judged by its latest tombstone rather
    than its latest row, which drops it until a merge."""
    _labels(monkeypatch)
    merge = ("OPTIMIZE TABLE loom.memory_belief_sources FINAL",) if merged else ()
    ch = RecordedCH(
        *TABLES,
        *LINKED,
        _link(NS, "home", HOME, 7, tombstoned=True),
        _link(NS, "home", HOME, 7, created="2024-10-03 08:00:00"),
        *merge,
    )
    assert await _evidence_count(monkeypatch, ch) == 3


# Two people keep a version of dave's row of `home`, each under a set of their own: dave's
# own is stored in the shadow under the row's identity and keeps its id, and erin's is filed
# under her own user. Each version has a link of its own.
DAVE_KEPT, ERIN_KEPT = 10, 11
KEPT_PAIR = (
    _memory(NS, "dave", "home", DAVE_NOTE),
    _link(NS, "home", DAVE_NOTE, 1),
    _memory(SHADOW, "dave", "home", DAVE_NOTE, DAVE_KEPT, version=2),
    _link(SHADOW, "home", DAVE_NOTE, 2),
    _memory(SHADOW, "erin", "home", ERIN_NOTE, ERIN_KEPT),
    _link(SHADOW, "home", ERIN_NOTE, 3),
)
# What the key counts for a reader of neither set, of dave's and of erin's.
READERS = {
    "frank": (LabelScope(targets=(NS,)), 1),
    "dave": (LabelScope(targets=(NS,), shadows={SHADOW: (DAVE_KEPT,)}), 2),
    "erin": (LabelScope(targets=(NS,), shadows={SHADOW: (ERIN_KEPT,)}), 2),
}


@pytest.mark.parametrize("reader", sorted(READERS))
async def test_a_kept_version_of_the_key_counts_for_its_own_reader_alone(
    monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """The shared row counts its link for every reader, and each kept version its own link
    for a reader of its set alone. Fails when the count reads the namespace's links alone."""
    scope, links = READERS[reader]
    _labels(monkeypatch, scope)
    assert await _evidence_count(monkeypatch, RecordedCH(*TABLES, *KEPT_PAIR)) == links


async def test_a_label_scope_that_cannot_load_refuses_the_count_before_any_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The count reads under the caller's label scope: one that cannot load fails the call
    before the count sends its statement, as every other read of the key under that scope
    does. Fails when the count is read with no label scope."""

    async def down(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise TimeoutError("label state unread")

    monkeypatch.setattr(label_scope, "_loader", down)
    ch = RecordedCH(*TABLES, *ALICE_ROWS)
    with pytest.raises(TimeoutError):
        await _evidence_count(monkeypatch, ch)
    assert ch.answers == []


# Alice's row of `home` stored in the shadow under a set the caller does not read, linked to
# the turn its capture stored beside it, and the version a write then stored at its id under
# the set the caller reads, after it retired the link (`apart_turns.retire_links`).
WIDENED = (
    _memory(SHADOW, "alice", "home", HOME_LABELLED, UNREAD),
    _link(SHADOW, "home", HOME_LABELLED, 3),
    _turn(SHADOW, 3),
    _memory(SHADOW, "alice", "home", HOME_LABELLED, READ, version=2),
)
RETIREMENT = _link(SHADOW, "home", HOME_LABELLED, 3, tombstoned=True)


async def test_a_replica_that_trails_a_link_s_retirement_counts_no_retired_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replica holds the version that admits the caller and not yet the retirement written
    before it, so a plain read there counts the retired link's turn, which the caller's
    labels never read. The count reads at sequential consistency, which waits for the
    retirement, and counts none. Fails when the count reads plainly."""
    _labels(monkeypatch)
    replicas = TrailingReplica((*TABLES, *WIDENED), (*TABLES, *WIDENED, RETIREMENT))
    assert await _evidence_count(monkeypatch, replicas.behind) == 1
    assert await _evidence_count(monkeypatch, replicas) == 0
    assert len(replicas.caught_up.answers) == 1


async def test_a_caller_that_reads_no_shadow_counts_plainly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A retirement tombstones links under a derived shadow's name alone, so the count of a
    caller whose labels read no set of the shadow reads the target's links plainly and
    waits for no replica. Fails when every count reads at sequential consistency."""
    _labels(monkeypatch, LabelScope(targets=(NS,)))
    replicas = TrailingReplica((*TABLES, *ALICE_ROWS), (*TABLES, *ALICE_ROWS))
    assert await _evidence_count(monkeypatch, replicas) == 2
    assert (len(replicas.behind.answers), len(replicas.caught_up.answers)) == (1, 0)
