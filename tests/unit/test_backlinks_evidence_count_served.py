"""The evidence count of `memory.backlinks` counts the live links of the key's memories the
caller is served, as `memory.evidence` lists a memory's links: the newest version at each
identity, under the name it is stored in, is live and passes the caller's label condition,
and its links are read under that name and, for a derived shadow, the target. A key is
served once one of its rows is, and `loom.memory_belief_sources` has no identity or label
column, so a read of the key's links alone would count the links of its rows the caller is
not served. Every statement on the link table runs on clickhouse-local."""

from __future__ import annotations

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope, RequestedRow
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl

# The evidence count `memory.backlinks` answers for `home`, its key served.
from tests.unit.test_source_links_latest_row import _backlinks as _count

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS = "ns"
SHADOW = "ns~derived"
# The label set the caller reads in the shadow, a set it does not read, and another
# person's kept set.
READ, UNREAD, KEPT = 7, 8, 9
# A removal entry the caller does not hold.
REMOVED = "finance#0:default_label"
# The writer of alice's rows.
ALICE_ACTOR = "human:alice@x.io"

ALICE = "00000000-0000-0000-0000-0000000000a1"
BOB = "00000000-0000-0000-0000-0000000000b1"
CAROL = "00000000-0000-0000-0000-0000000000c1"
DAVE = "00000000-0000-0000-0000-0000000000d1"
ERIN = "00000000-0000-0000-0000-0000000000e1"


def _turn_id(n: int) -> str:
    return f"00000000-0000-0000-0000-0000000001{n:02d}"


def _memory(
    namespace: str,
    user: str,
    memory_id: str,
    label: int = 0,
    *,
    removed: str = "",
    version: int = 1,
    tombstoned: bool = False,
) -> str:
    """One version of `user`'s row of `home`, with label set `label` and the removal entry
    `removed`."""
    tomb = "'2024-10-02 08:00:00'" if tombstoned else "NULL"
    removals = f"['{removed}']" if removed else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, source_class, content_sha256, actor,"
        " label_set_id, reach_removed, tombstoned_at) VALUES"
        f" ('o', '{namespace}', 'a', '{user}', '-', 'home', 'semantic', 'v', {version},"
        f" '{memory_id}', 'extracted', '{'b' * 64}', 'human:{user}@x.io', {label},"
        f" {removals}, {tomb})"
    )


def _link(namespace: str, memory_id: str, turn: int) -> str:
    """A live link of the memory `memory_id` of `home` to the turn `turn`, stored under
    `namespace`."""
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end, created_at, tombstoned_at) VALUES"
        f" ('o', '{namespace}', 'home', '{memory_id}', '{_turn_id(turn)}', 'extracted_from',"
        " 0, 10, '2024-10-01 08:00:00', NULL)"
    )


TABLES = (ddl("memory"), ddl("memory_belief_sources"))
# Alice's row of `home`, which the caller is served, linked to two turns.
SERVED = (_memory(NS, "alice", ALICE), _link(NS, ALICE, 1), _link(NS, ALICE, 2))
# The rows of `home` the caller is not served, each with a link of its own: bob's row,
# which carries a removal the caller does not hold; carol's labelled row under a set it
# does not read, linked in the shadow; dave's kept version of his row, stored in the
# shadow under the row's identity and id, with a link of its own there; and erin's row,
# revised under a set the caller does not read, which leaves a tombstone on the
# namespace's version and the head in the shadow under the same identity and id, the link
# of its earlier version kept in the namespace.
HIDDEN = (
    _memory(NS, "bob", BOB, removed=REMOVED),
    _link(NS, BOB, 4),
    _memory(SHADOW, "carol", CAROL, UNREAD),
    _link(SHADOW, CAROL, 5),
    _memory(NS, "dave", DAVE),
    _memory(SHADOW, "dave", DAVE, KEPT, version=2),
    _link(SHADOW, DAVE, 6),
    _memory(NS, "erin", ERIN),
    _memory(NS, "erin", ERIN, version=2, tombstoned=True),
    _memory(SHADOW, "erin", ERIN, UNREAD, version=3),
    _link(NS, ERIN, 7),
)


def _labels(monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None = None) -> None:
    """The caller reads the shadow's set `READ` and holds no `REMOVED`, or reads `scope`."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if scope is not None:
            return scope
        return LabelScope(targets=targets, unheld={NS: (REMOVED,)}, shadows={SHADOW: (READ,)})

    monkeypatch.setattr(label_scope, "_loader", loader)


async def test_rows_of_the_key_the_caller_is_not_served_change_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Beside alice's row, the key holds a row carrying a removal the caller does not hold,
    a labelled row under a set it does not read, another person's kept version and a row
    revised under a set it does not read, each with a link of its own. The count is the one
    a key without them gives, in one statement. Fails when the count reads every link of
    the key, which counts bob's link and the one erin's revised row kept in the
    namespace."""
    _labels(monkeypatch)
    alone = RecordedCH(*TABLES, *SERVED)
    beside = RecordedCH(*TABLES, *SERVED, *HIDDEN)
    assert await _count(monkeypatch, alone) == 2
    assert await _count(monkeypatch, beside) == 2
    assert len(alone.answers) == len(beside.answers) == 1


@pytest.mark.parametrize("reads", [True, False])
async def test_a_labelled_memory_counts_its_links_for_a_reader_of_its_set_alone(
    monkeypatch: pytest.MonkeyPatch, reads: bool
) -> None:
    """Alice's row was revised under a label: the head is in the shadow under the row's
    identity and id, linked to two turns there, and the links of her earlier version stay in
    the namespace, to one of those turns and to another. A reader of the head's set counts
    the three turns, the one linked under both names once, beside bob's readable row; any
    other reader counts bob's link alone. Fails when the count reads the namespace's links alone,
    or counts a link once per name it is stored under."""
    _labels(monkeypatch, None if reads else LabelScope(targets=(NS,)))
    ch = RecordedCH(
        *TABLES,
        _memory(NS, "alice", ALICE),
        _memory(NS, "alice", ALICE, version=2, tombstoned=True),
        _memory(SHADOW, "alice", ALICE, READ, version=3),
        _link(NS, ALICE, 1),
        _link(NS, ALICE, 2),
        _link(SHADOW, ALICE, 2),
        _link(SHADOW, ALICE, 3),
        _memory(NS, "bob", BOB),
        _link(NS, BOB, 4),
    )
    assert await _count(monkeypatch, ch) == (4 if reads else 1)


async def test_a_deleted_memory_counts_no_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """A delete leaves the memory's links as they were: alice's deleted row counts none of
    them, as `memory.evidence` lists none, and bob's live row counts its own."""
    _labels(monkeypatch)
    ch = RecordedCH(
        *TABLES,
        *SERVED,
        _memory(NS, "alice", ALICE, version=2, tombstoned=True),
        _memory(NS, "bob", BOB),
        _link(NS, BOB, 4),
    )
    assert await _count(monkeypatch, ch) == 1


# Alice's labelled row of `home` in the shadow, under the set `READ`, linked to a turn there,
# beside bob's row in the namespace, which every caller reads, linked to a turn of its own.
LABELLED = (
    _memory(SHADOW, "alice", ALICE, READ),
    _link(SHADOW, ALICE, 3),
    _memory(NS, "bob", BOB),
    _link(NS, BOB, 4),
)
# An open publication request of alice's labelled row naming the caller, which a read of the
# live heads lets in (`label_scope.REQUESTED_TABLES`) and no search or count serves.
REQUEST = RequestedRow(ALICE, READ, "b" * 64, NS)
# The caller's labels and what the key counts under them: the shadow's set read on any row,
# read on the rows the caller wrote alone, read on the rows another writer wrote alone, an
# open request alone, and no set of the shadow.
FORMS = {
    "reading": (LabelScope(targets=(NS,), shadows={SHADOW: (READ,)}), 2),
    "own": (
        LabelScope(targets=(NS,), own_only={SHADOW: frozenset({READ})}, own_actor=ALICE_ACTOR),
        2,
    ),
    "others": (
        LabelScope(targets=(NS,), own_only={SHADOW: frozenset({READ})}, own_actor="human:x@x.io"),
        1,
    ),
    "requested": (LabelScope(targets=(NS,), requested={SHADOW: (REQUEST,)}), 1),
    "none": (LabelScope(targets=(NS,)), 1),
}


@pytest.mark.parametrize("form", sorted(FORMS))
async def test_a_labelled_memory_counts_for_a_caller_its_set_admits_alone(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """Alice's labelled row counts its link for a caller whose labels read its set, on any
    row or on the rows the caller wrote alone, as the search legs serve it, and for no
    other caller, an open publication request naming the caller included. Fails under `own`
    when the condition tells no row the caller wrote from another's, and under `requested`
    when it lets in the version an open request names, which a read that groups versions
    cannot name."""
    scope, links = FORMS[form]
    _labels(monkeypatch, scope)
    assert await _count(monkeypatch, RecordedCH(*TABLES, *LABELLED)) == links


@pytest.mark.parametrize("owner", [True, False])
async def test_a_kept_version_counts_its_links_for_its_owner_alone(
    monkeypatch: pytest.MonkeyPatch, owner: bool
) -> None:
    """Dave's kept version of his row is stored in the shadow under the row's identity and
    id, under a kept set of his person, with a link of its own there; the shared version in
    the namespace has its own link. Dave, who reads his kept set, counts both turns; another
    caller counts the shared version's turn alone. Fails when the count reads the
    namespace's links alone, which leaves out the kept version's turn for dave, or reads
    the shadow's links by key, which counts it for everyone."""
    _labels(
        monkeypatch,
        LabelScope(targets=(NS,), shadows={SHADOW: (KEPT,)} if owner else {}),
    )
    ch = RecordedCH(
        *TABLES,
        _memory(NS, "dave", DAVE),
        _link(NS, DAVE, 8),
        _memory(SHADOW, "dave", DAVE, KEPT, version=2),
        _link(SHADOW, DAVE, 6),
    )
    assert await _count(monkeypatch, ch) == (2 if owner else 1)
