"""memory.search's evidence support count (`evidence_support._evidence_support_count`)
counts the live links of the memories its hits name, read the way `memory.ask`'s deep pass
reads them: the newest version at each hit's identity, under the name the hit's row is
stored in, holds the id and passes the caller's label condition, and its links are read
under that name and, for a derived shadow, the target. A key repeats across writers, and
`loom.memory_belief_sources` has no identity or label column, so the links of another
version at a hit's key, and their turns, change no count. Every statement runs on
clickhouse-local."""

from __future__ import annotations

import pytest

from server.auth.context import current_auth
from server.core import label_scope
from server.core.label_scope import LabelScope, RequestedRow
from server.identity.domain.read_scope import ReadFilters, read_filters_bound
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.search import evidence_support
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NS = "ns"
SHADOW = "ns~derived"
# The label set the caller reads in the shadow, another capture's set it does not read,
# and another person's kept set.
READ, UNREAD, KEPT = 7, 8, 9
# A removal entry the caller does not hold.
REMOVED = "finance#0:default_label"

HOME = "00000000-0000-0000-0000-0000000000a1"
NOTE = "00000000-0000-0000-0000-0000000000a2"
HOME_LABELLED = "00000000-0000-0000-0000-0000000000a3"
BOB_HOME = "00000000-0000-0000-0000-0000000000b1"
CAROL_NOTE = "00000000-0000-0000-0000-0000000000c1"
DAVE_NOTE = "00000000-0000-0000-0000-0000000000d1"
RELABELLED = "00000000-0000-0000-0000-0000000000e1"


def _turn_id(n: int) -> str:
    return f"00000000-0000-0000-0000-0000000001{n:02d}"


def _memory(
    namespace: str,
    user: str,
    key: str,
    memory_id: str,
    label: int = 0,
    *,
    removed: str = "",
    version: int = 1,
    tombstoned: bool = False,
) -> str:
    """One version of `user`'s row of `key`, with label set `label` and the removal
    entry `removed`."""
    tomb = "'2024-10-02 08:00:00'" if tombstoned else "NULL"
    removals = f"['{removed}']" if removed else "[]"
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, memory_id, source_class, content_sha256, actor,"
        " label_set_id, reach_removed, tombstoned_at) VALUES"
        f" ('o', '{namespace}', 'a', '{user}', '-', '{key}', 'semantic', 'v', {version},"
        f" '{memory_id}', 'extracted', '{'b' * 64}', 'human:{user}@x.io', {label},"
        f" {removals}, {tomb})"
    )


def _link(namespace: str, key: str, memory_id: str, turn: int, *, tombstoned: bool = False) -> str:
    tomb = "'2024-10-02 08:00:00'" if tombstoned else "NULL"
    created = "'2024-10-02 08:00:00'" if tombstoned else "'2024-10-01 08:00:00'"
    return (
        "INSERT INTO loom.memory_belief_sources (org, namespace, memory_key, memory_id,"
        " evidence_id, support_type, char_start, char_end, created_at, tombstoned_at) VALUES"
        f" ('o', '{namespace}', '{key}', '{memory_id}', '{_turn_id(turn)}', 'extracted_from',"
        f" 0, 10, {created}, {tomb})"
    )


def _turn(namespace: str, turn: int) -> str:
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, role, content,"
        " content_sha256, observed_at, source_class) VALUES"
        f" ('{_turn_id(turn)}', 'o', '{namespace}', 'a', 'user', 'turn {turn}', '',"
        " '2024-10-01 08:00:00', 'extracted')"
    )


# The rows of the caller's two hits: alice's row of `home` in the namespace, linked to two
# turns, and her labelled row of `note` in the shadow, linked to a turn stored beside it.
SERVED = (
    _memory(NS, "alice", "home", HOME),
    _link(NS, "home", HOME, 1),
    _link(NS, "home", HOME, 2),
    _turn(NS, 1),
    _turn(NS, 2),
    _memory(SHADOW, "alice", "note", NOTE, READ),
    _link(SHADOW, "note", NOTE, 3),
    _turn(SHADOW, 3),
)
# The rows at the hits' keys the caller is not served, each with its own links and turns:
# bob's row of `home` that carries a removal the caller does not hold; carol's labelled
# row of `note` under a set the caller does not read, whose turn its capture stored apart
# in the shadow; and erin's kept version of dave's shared row of `note`, stored in the
# shadow under dave's identity and id with a link of its own. Beside them, a link of
# alice's row whose latest row is a tombstone, which counts for nobody.
HIDDEN = (
    _memory(NS, "bob", "home", BOB_HOME, removed=REMOVED),
    _link(NS, "home", BOB_HOME, 4),
    _turn(NS, 4),
    _memory(SHADOW, "carol", "note", CAROL_NOTE, UNREAD),
    _link(SHADOW, "note", CAROL_NOTE, 5),
    _turn(SHADOW, 5),
    _memory(NS, "dave", "note", DAVE_NOTE),
    _memory(SHADOW, "dave", "note", DAVE_NOTE, KEPT, version=2),
    _link(SHADOW, "note", DAVE_NOTE, 6),
    _turn(SHADOW, 6),
    _link(NS, "home", HOME, 7),
    _link(NS, "home", HOME, 7, tombstoned=True),
)
TABLES = (ddl("memory"), ddl("memory_belief_sources"), ddl("memory_evidence"))


def _labels(monkeypatch: pytest.MonkeyPatch, scope: LabelScope | None = None) -> None:
    """The caller reads the shadow's set `READ` and holds no `REMOVED`."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if scope is not None:
            return scope
        return LabelScope(targets=targets, unheld={NS: (REMOVED,)}, shadows={SHADOW: (READ,)})

    monkeypatch.setattr(label_scope, "_loader", loader)


def _hit(key: str, user: str, stored: str = NS) -> _MemorySearchHit:
    """A hit on `user`'s row of `key` stored under `stored`."""
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
    )
    hit._row_identity = ("a", user, "-")
    if stored != NS:
        hit._row_namespace = stored
    return hit


async def _count(monkeypatch: pytest.MonkeyPatch, ch: RecordedCH, *hits: _MemorySearchHit) -> int:
    monkeypatch.setattr(evidence_support, "get_client", lambda: ch)
    asked = MemorySearchInput(org="o", namespace=NS, query="q")
    return await evidence_support._evidence_support_count(asked, list(hits))


async def test_rows_at_a_hit_s_key_the_caller_is_not_served_change_no_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hits' keys also hold a row carrying a removal the caller does not hold, a
    labelled row under a set it does not read whose turn sits apart in the shadow, and
    another person's kept version, each with links of its own. The count is the one a
    namespace without them gives, in one statement. Fails when the count reads every link
    stored at a hit's namespace and key."""
    _labels(monkeypatch)
    hits = _hit("home", "alice"), _hit("note", "alice", SHADOW)
    alone = RecordedCH(*TABLES, *SERVED)
    beside = RecordedCH(*TABLES, *SERVED, *HIDDEN)
    assert await _count(monkeypatch, alone, *hits) == 3
    assert await _count(monkeypatch, beside, *hits) == 3
    assert len(alone.answers) == len(beside.answers) == 1


async def test_another_user_s_row_of_a_hit_s_key_counts_nothing_for_a_narrowed_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token that reads only alice's rows is served her row of `home`; bob's row of the
    key, which it cannot read, and its link change no count. Fails when the count reads
    every link stored at a hit's namespace and key, whatever user's row it is of."""
    _labels(monkeypatch, LabelScope(targets=(NS,)))
    alone = RecordedCH(*TABLES, *SERVED)
    beside = RecordedCH(
        *TABLES, *SERVED, _memory(NS, "bob", "home", BOB_HOME), _link(NS, "home", BOB_HOME, 4)
    )
    own = ReadFilters(scope="own_user", user_id="alice", session_id=None)
    with read_filters_bound(current_auth(), own):
        assert await _count(monkeypatch, alone, _hit("home", "alice")) == 2
        assert await _count(monkeypatch, beside, _hit("home", "alice")) == 2


async def test_a_namespace_hit_counts_no_link_of_its_identity_s_labelled_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Alice's row of `home` in the namespace and her labelled row of it in the shadow share
    an identity and a key, and the caller reads both: a hit on the namespace row counts its
    own links alone, and a hit on the labelled row its own."""
    _labels(monkeypatch)
    ch = RecordedCH(
        *TABLES,
        *SERVED,
        _memory(SHADOW, "alice", "home", HOME_LABELLED, READ),
        _link(SHADOW, "home", HOME_LABELLED, 8),
    )
    assert await _count(monkeypatch, ch, _hit("home", "alice")) == 2
    assert await _count(monkeypatch, ch, _hit("home", "alice", SHADOW)) == 1


# An open publication request of alice's labelled row naming the caller, which a read of
# the live heads lets in (`label_scope.REQUESTED_TABLES`) and no search serves.
REQUEST = RequestedRow(NOTE, READ, "b" * 64, NS)
ALICE = "human:alice@x.io"
# The caller's labels: the shadow's set read on any row, the same beside the request, read
# on the rows the caller wrote alone, read on the rows another writer wrote alone, and no
# set of the shadow.
FORMS = {
    "reading": (LabelScope(targets=(NS,), shadows={SHADOW: (READ,)}), 1),
    "requested": (
        LabelScope(targets=(NS,), shadows={SHADOW: (READ,)}, requested={SHADOW: (REQUEST,)}),
        1,
    ),
    "own": (LabelScope(targets=(NS,), own_only={SHADOW: frozenset({READ})}, own_actor=ALICE), 1),
    "others": (
        LabelScope(targets=(NS,), own_only={SHADOW: frozenset({READ})}, own_actor="human:x@x.io"),
        0,
    ),
    "none": (LabelScope(targets=(NS,)), 0),
}


@pytest.mark.parametrize("form", sorted(FORMS))
async def test_a_labelled_hit_counts_its_links_for_a_reader_of_its_set_alone(
    monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    """Alice's labelled row counts its link for a caller whose labels read its set, on any
    row or on the rows the caller wrote alone, as the search legs serve it, and for no other
    caller. Fails under `own` when the condition is rendered for no table, which tells no
    row the caller wrote from another's, and under `requested` when it renders the version
    an open publication request lets in, which a read that groups versions cannot name."""
    scope, links = FORMS[form]
    _labels(monkeypatch, scope)
    ch = RecordedCH(*TABLES, *SERVED, *HIDDEN)
    assert await _count(monkeypatch, ch, _hit("note", "alice", SHADOW)) == links


@pytest.mark.parametrize("reads", [True, False])
async def test_a_memory_revised_under_a_label_counts_the_links_it_kept_in_the_namespace(
    monkeypatch: pytest.MonkeyPatch, reads: bool
) -> None:
    """A memory id is one logical row across a target and its shadow: the labelled head a
    revision stored in the shadow counts the link its earlier version keeps in the
    namespace, for a reader of the head's set, and counts nothing for any other reader.
    Bob's row of the same key, which the caller reads, adds nothing to it."""
    _labels(monkeypatch, None if reads else LabelScope(targets=(NS,)))
    ch = RecordedCH(
        *TABLES,
        _memory(NS, "alice", "home", RELABELLED),
        _memory(NS, "alice", "home", RELABELLED, version=2, tombstoned=True),
        _memory(SHADOW, "alice", "home", RELABELLED, READ, version=3),
        _link(NS, "home", RELABELLED, 1),
        _memory(NS, "bob", "home", BOB_HOME),
        _link(NS, "home", BOB_HOME, 2),
    )
    assert await _count(monkeypatch, ch, _hit("home", "alice", SHADOW)) == (1 if reads else 0)


async def test_a_label_scope_that_cannot_load_counts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The callers note `evidence_support_unread` for a count that raises and calibrate on
    no support: a scope that cannot load sends no statement."""

    async def down(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise TimeoutError("label state unread")

    monkeypatch.setattr(label_scope, "_loader", down)
    ch = RecordedCH(*TABLES, *SERVED)
    with pytest.raises(TimeoutError):
        await _count(monkeypatch, ch, _hit("home", "alice"))
    assert ch.answers == []
