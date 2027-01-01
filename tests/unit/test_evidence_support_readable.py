"""memory.search's evidence support count (`evidence_support._evidence_support_count`)
counts the live links of the memories its hits name, read the way `memory.ask`'s deep pass
reads them: the newest version at each hit's identity, under the name the hit's row is
stored in, holds the id and passes the caller's label condition, and its links are read
under that name and, for a derived shadow, the target. A record hit names the memory it
cites or its writer's row, and a shared copy the memory it was promoted from. A key
repeats across writers, and `loom.memory_belief_sources` has no identity or label column,
so the links of another version at a hit's key, and their turns, add nothing to the count.
The one exception is the link table's own: it keeps one row per key and turn, so a later
link of another memory of the key to the same turn takes the hit's link away (the merge
case). A link a write retired is counted on no replica that trails the retirement.
Every statement runs on clickhouse-local."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from server.auth.context import current_auth
from server.core import ch as ch_module
from server.core import label_scope
from server.core.label_scope import LabelScope, RequestedRow
from server.identity.domain.read_scope import ReadFilters, read_filters_bound
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.search import evidence_support
from server.memory.domain.search_types import RecordParent
from tests.unit.clickhouse_local import CLICKHOUSE, RecordedCH, ddl, run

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
ERIN_NOTE = "00000000-0000-0000-0000-0000000000e2"
HOME_ELSEWHERE = "00000000-0000-0000-0000-0000000000f1"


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


def _link(
    namespace: str,
    key: str,
    memory_id: str,
    turn: int,
    *,
    tombstoned: bool = False,
    created: str = "2024-10-01 08:00:00",
) -> str:
    tomb = "'2024-10-02 08:00:00'" if tombstoned else "NULL"
    created = "'2024-10-02 08:00:00'" if tombstoned else f"'{created}'"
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
# in the shadow; and dave's kept version of his row of `note`, stored in the shadow under
# the row's identity and id with a link of its own. Beside them, a link of alice's row
# whose latest row is a tombstone, which counts for nobody.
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
TABLES = (ddl("memory"), ddl("memory_belief_sources"), ddl("memory_evidence"), ddl("shared"))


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


def _wire(key: str, **fields: str) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x",
        distance=0.2,
        similarity=0.8,
        rank_score=0.8,
        **fields,
    )


def _chunk(parent: str, user: str) -> _MemorySearchHit:
    """A conversation chunk hit of `user`'s capture, written under `parent`."""
    hit = _wire("chunk:s1:0", source="chunk", parent_memory_key=parent)
    hit._row_identity = ("a", user, "-")
    return hit


def _record(memory_id: str = "", user: str = "alice", agent: str = "a") -> _MemorySearchHit:
    """A typed record hit of `home` that cites `memory_id`, or names its writer `user`
    under `agent` ('' for a writer that named none)."""
    hit = _wire("home", source="record")
    hit._record_parent = RecordParent(memory_id, agent, user, "-")
    return hit


def _copy() -> _MemorySearchHit:
    """A hit on the `loom.shared` copy `home_copy`."""
    hit = _wire("home_copy", source="shared")
    hit._row_identity = ("_shared", "-", "-")
    return hit


def _shared(*entries: str, tombstoned: bool = False, version: int = 1) -> str:
    """The `loom.shared` row `home_copy`, promoted from `entries`."""
    tomb = "'2024-10-02 08:00:00'" if tombstoned else "NULL"
    sources = ", ".join(f"'{e}'" for e in entries)
    return (
        "INSERT INTO loom.shared (org, namespace, memory_key, value, memory_type, confidence,"
        " promoted_from, promotion_event, promoted_by, reversible_until, tombstoned_at,"
        f" version) VALUES ('o', '{NS}', 'home_copy', 'v', 'semantic', 1, [{sources}],"
        f" '{HOME}', 'explicit', '2024-11-01 00:00:00', {tomb}, {version})"
    )


class TrailingReplica:
    """Two replicas of one cluster: a plain read lands on the one that holds `behind`, which
    has not fetched the parts written after those rows, and a read at sequential consistency
    waits until the replica holds every part written before it, `caught_up`."""

    def __init__(self, behind: Sequence[str], caught_up: Sequence[str]) -> None:
        self.behind, self.caught_up = RecordedCH(*behind), RecordedCH(*caught_up)

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None, **kw: Any
    ) -> Any:
        sent = ch_module.statement_settings(sql, settings)
        sequential = sent.get("select_sequential_consistency") == 1
        return await (self.caught_up if sequential else self.behind).query_all(sql, params, **kw)


async def _count(
    monkeypatch: pytest.MonkeyPatch,
    ch: RecordedCH | TrailingReplica,
    *hits: _MemorySearchHit,
    user: str = "",
    agent: str = "",
) -> int:
    """The count `hits` give, for a search that asks for `user`'s rows and `agent`'s, if
    named."""
    monkeypatch.setattr(evidence_support, "get_client", lambda: ch)
    named = {"agent": agent} if agent else {}
    asked = MemorySearchInput(org="o", namespace=NS, query="q", user_id=user or None, **named)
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


async def test_a_page_whose_hits_name_no_memory_sends_no_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conversation chunk, keyed `chunk:<session>:<n>`, and an observation, keyed
    `observation:<attr>`, read the identity of a row but no link is stored under their
    keys: a page of them counts 0 and sends no statement, though the chunk's parent row
    has links. Fails when a statement is sent for a hit that can only count 0."""
    _labels(monkeypatch)
    observation = _wire("observation:home", source="observation")
    observation._row_identity = ("a", "alice", "-")
    ch = RecordedCH(*TABLES, *SERVED)
    assert await _count(monkeypatch, ch, observation, _chunk("home", "alice")) == 0
    assert ch.answers == []


SOURCE = f"o/{NS}/a/alice/-/home"
# The `loom.shared` versions of `home_copy`, and what a hit on it counts: its source's two
# links, for a copy demoted and promoted again too; nothing for a copy with no entry, one
# whose entry names another namespace or another organization, one deleted since, and one
# promoted from bob's row, which carries a removal the caller does not hold.
DEMOTED = (_shared(SOURCE), _shared(SOURCE, tombstoned=True, version=2))
COPIES = {
    "promoted": ((_shared(SOURCE),), 2),
    "unnamed": ((_shared(),), 0),
    "elsewhere": ((_shared("o/other/a/alice/-/home"),), 0),
    "other_org": ((_shared(f"x/{NS}/a/alice/-/home"),), 0),
    "deleted": (DEMOTED, 0),
    "promoted_again": ((*DEMOTED, _shared(SOURCE, version=3)), 2),
    "removed": ((_shared(f"o/{NS}/a/bob/-/home"),), 0),
}


@pytest.mark.parametrize("copy", sorted(COPIES))
async def test_a_shared_hit_counts_the_links_of_the_memory_it_was_promoted_from(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """A `loom.shared` copy names the memory its newest version's first `promoted_from`
    entry names, in the copy's own namespace, and counts nothing when it names none or its
    newest version is a tombstone. Fails when a copy is named by its own key, which no link
    is stored under, when its entry is followed outside the copy's organization and
    namespace or past a deletion, or when an earlier tombstone outlives a later promotion."""
    _labels(monkeypatch)
    rows, links = COPIES[copy]
    ch = RecordedCH(
        *TABLES,
        *SERVED,
        *HIDDEN,
        _memory("other", "alice", "home", HOME_ELSEWHERE),
        _link("other", "home", HOME_ELSEWHERE, 9),
        *rows,
    )
    assert await _count(monkeypatch, ch, _copy()) == links
    assert len(ch.answers) == 1


# Bob's readable row of `home` with a link of its own, beside alice's rows.
BOB = (_memory(NS, "bob", "home", BOB_HOME), _link(NS, "home", BOB_HOME, 4))
OWN = ReadFilters(scope="own_user", user_id="alice", session_id=None)


async def test_a_shared_hit_counts_its_source_only_where_the_search_reads_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy promoted from bob's row counts its link for a token that reads bob's rows,
    and nothing for a token that reads alice's rows alone or a search that asks for alice's
    rows or another agent's. Fails when the read scope or the search's own filters do not
    bind the source, which the copy names apart from its own row."""
    _labels(monkeypatch, LabelScope(targets=(NS,)))
    ch = RecordedCH(*TABLES, *SERVED, *BOB, _shared(f"o/{NS}/a/bob/-/home"))
    assert await _count(monkeypatch, ch, _copy()) == 1
    assert await _count(monkeypatch, ch, _copy(), user="alice") == 0
    assert await _count(monkeypatch, ch, _copy(), agent="b") == 0
    with read_filters_bound(current_auth(), OWN):
        assert await _count(monkeypatch, ch, _copy()) == 0


# Alice's row of `home` after its promotion, and what a hit on the copy then counts: nothing
# once it is deleted or revised under a label, since the delete and the revision each leave
# a tombstone on the namespace's version, and the revision's head is in the shadow under the
# same identity and id; its two links once it is restored; and the one link of the memory
# set again at its key after the delete, which takes a new id.
DELETED = (_memory(NS, "alice", "home", HOME, version=2, tombstoned=True),)
HOME_AGAIN = "00000000-0000-0000-0000-0000000000a4"
SOURCES = {
    "deleted": (DELETED, 0),
    "relabelled": ((*DELETED, _memory(SHADOW, "alice", "home", HOME, READ, version=3)), 0),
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


@pytest.mark.parametrize("reads", [True, False])
@pytest.mark.parametrize("source", sorted(SOURCES))
async def test_a_shared_hit_counts_its_source_only_while_the_source_s_newest_version_is_live(
    monkeypatch: pytest.MonkeyPatch, reads: bool, source: str
) -> None:
    """A copy names its source's row in the copy's namespace, and no search serves that row
    while its newest version there is a tombstone: the copy counts nothing for a reader of
    the label's set or of no set, though the source's links stay live. A later live version
    serves the row again. Fails when the copy term keeps a source whose newest version is a
    tombstone, or drops one whose newest version is live after an earlier tombstone."""
    _labels(monkeypatch, None if reads else LabelScope(targets=(NS,), unheld={NS: (REMOVED,)}))
    rows, links = SOURCES[source]
    ch = RecordedCH(*TABLES, *SERVED, *rows, _shared(SOURCE))
    assert await _count(monkeypatch, ch, _copy()) == links


async def test_a_record_hit_counts_the_memory_it_cites_only_where_the_search_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record that cites alice's memory counts its two links. One that cites bob's memory
    counts its link for a token that reads bob's rows, and nothing for a token that reads
    alice's rows alone or a search that asks for alice's rows or another agent's. Fails
    when the read scope or the search's own filters do not bind a cited memory, which the
    record names by its id alone."""
    _labels(monkeypatch, LabelScope(targets=(NS,)))
    ch = RecordedCH(*TABLES, *SERVED, *BOB)
    assert await _count(monkeypatch, ch, _record(HOME)) == 2
    assert await _count(monkeypatch, ch, _record(BOB_HOME)) == 1
    assert await _count(monkeypatch, ch, _record(BOB_HOME), user="alice") == 0
    assert await _count(monkeypatch, ch, _record(BOB_HOME), agent="b") == 0
    with read_filters_bound(current_auth(), OWN):
        assert await _count(monkeypatch, ch, _record(HOME)) == 2
        assert await _count(monkeypatch, ch, _record(BOB_HOME)) == 0


async def test_a_record_of_a_writer_that_named_no_agent_counts_that_writer_s_row_it_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record whose writer named no agent names the writer's row of its key under any
    agent: alice's counts her row's two links, and bob's counts his row's link for a token
    that reads bob's rows and nothing for a token that reads alice's rows alone or a search
    that asks for alice's rows. Fails when the read scope or the search's own filters do
    not bind such a row, which the record does not name by its whole identity."""
    _labels(monkeypatch, LabelScope(targets=(NS,)))
    ch = RecordedCH(*TABLES, *SERVED, *BOB)
    assert await _count(monkeypatch, ch, _record(user="alice", agent="")) == 2
    assert await _count(monkeypatch, ch, _record(user="bob", agent="")) == 1
    assert await _count(monkeypatch, ch, _record(user="bob", agent=""), user="alice") == 0
    with read_filters_bound(current_auth(), OWN):
        assert await _count(monkeypatch, ch, _record(user="alice", agent="")) == 2
        assert await _count(monkeypatch, ch, _record(user="bob", agent="")) == 0


@pytest.mark.parametrize("merged", [False, True])
async def test_a_turn_two_memories_of_a_key_link_counts_alike_before_and_after_a_merge(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """Alice's and bob's rows of `home` link the same turn, bob's link later: the link table
    keeps one row per key and turn, so a merge leaves bob's. Alice's hit counts the link as
    the merged table holds it, before a merge too, and bob's counts it. Fails when the
    memory is judged before a link's rows are reduced to the latest, which counts alice's
    link until a merge."""
    _labels(monkeypatch, LabelScope(targets=(NS,)))
    merge = ("OPTIMIZE TABLE loom.memory_belief_sources FINAL",) if merged else ()
    ch = RecordedCH(
        *TABLES,
        _memory(NS, "alice", "home", HOME),
        _memory(NS, "bob", "home", BOB_HOME),
        _link(NS, "home", HOME, 9),
        _link(NS, "home", BOB_HOME, 9, created="2024-10-01 09:00:00"),
        *merge,
    )
    assert await _count(monkeypatch, ch, _hit("home", "alice")) == 0
    assert await _count(monkeypatch, ch, _hit("home", "bob")) == 1


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_written_again_after_its_tombstone_counts_before_and_after_a_merge(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """A link of alice's row is tombstoned and then written again to the same turn: its
    latest row is live, and the hit counts it beside the row's two other links, as the
    merged table holds it. Fails when a link is judged by its latest tombstone rather than
    its latest row, which drops it until a merge."""
    _labels(monkeypatch)
    merge = ("OPTIMIZE TABLE loom.memory_belief_sources FINAL",) if merged else ()
    ch = RecordedCH(
        *TABLES,
        *SERVED,
        _link(NS, "home", HOME, 7, tombstoned=True),
        _link(NS, "home", HOME, 7, created="2024-10-03 08:00:00"),
        *merge,
    )
    assert await _count(monkeypatch, ch, _hit("home", "alice")) == 3


class _OneThread(RecordedCH):
    """A `RecordedCH` that reads on one thread, which meets a table's parts in the order
    they were written."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = run(self.setup, sql, params, settings={"max_threads": 1})
        self.answers.append((sql, dict(params or {}), rows))
        return rows


@pytest.mark.parametrize("merged", [False, True])
async def test_a_link_and_its_tombstone_stamped_in_one_second_count_nothing_before_and_after_a_merge(
    monkeypatch: pytest.MonkeyPatch, merged: bool
) -> None:
    """A link of alice's row and its tombstone carry the same whole-second `created_at`, in
    two parts, the tombstone written last: a merge keeps the tombstone, and the hit counts
    nothing before it too, read in the order the parts were written. Fails when a tie
    between a link's rows goes to the row the read meets first, which counts the live row
    until a merge."""
    _labels(monkeypatch)
    merge = ("OPTIMIZE TABLE loom.memory_belief_sources FINAL",) if merged else ()
    ch = _OneThread(
        *TABLES,
        _memory(NS, "alice", "home", HOME),
        _link(NS, "home", HOME, 7, created="2024-10-02 08:00:00"),
        _link(NS, "home", HOME, 7, tombstoned=True),
        *merge,
    )
    assert await _count(monkeypatch, ch, _hit("home", "alice")) == 0


# Two people keep a version of dave's row of `note`, each under a set of their own: dave's
# own is stored in the shadow under the row's identity and keeps its id, and erin's is
# filed under her own user, as every kept write over another user's version is, since one
# row key holds one version. Each version has a link of its own.
DAVE_KEPT, ERIN_KEPT = 10, 11
KEPT_PAIR = (
    _memory(NS, "dave", "note", DAVE_NOTE),
    _link(NS, "note", DAVE_NOTE, 1),
    _memory(SHADOW, "dave", "note", DAVE_NOTE, DAVE_KEPT, version=2),
    _link(SHADOW, "note", DAVE_NOTE, 2),
    _memory(SHADOW, "erin", "note", ERIN_NOTE, ERIN_KEPT),
    _link(SHADOW, "note", ERIN_NOTE, 3),
)
# What each reader's hit on the shared row, dave's kept version and erin's counts.
READERS = {
    "frank": (LabelScope(targets=(NS,)), (1, 0, 0)),
    "dave": (LabelScope(targets=(NS,), shadows={SHADOW: (DAVE_KEPT,)}), (1, 2, 0)),
    "erin": (LabelScope(targets=(NS,), shadows={SHADOW: (ERIN_KEPT,)}), (1, 0, 1)),
}


@pytest.mark.parametrize("reader", sorted(READERS))
async def test_two_people_s_kept_versions_of_one_row_count_for_their_own_readers(
    monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """A hit on the shared row counts its own link alone for every reader. Dave's kept
    version counts its link and the shared version's, an earlier version of the same
    memory, for a reader of dave's set, and erin's counts its own link for a reader of hers;
    neither counts for another reader."""
    scope, counts = READERS[reader]
    _labels(monkeypatch, scope)
    ch = RecordedCH(*TABLES, *KEPT_PAIR)
    hits = _hit("note", "dave"), _hit("note", "dave", SHADOW), _hit("note", "erin", SHADOW)
    assert tuple([await _count(monkeypatch, ch, hit) for hit in hits]) == counts


async def test_a_label_scope_that_cannot_load_raises_before_any_statement(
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


# Alice's row of `note` stored in the shadow under a set the caller does not read, linked to
# the turn its capture stored beside it, and the version a write then stored at its id under
# the set the caller reads. The write retired the link first (`apart_turns.retire_links`):
# `RETIREMENT`, its tombstone.
WIDENED = (
    _memory(SHADOW, "alice", "note", NOTE, UNREAD),
    _link(SHADOW, "note", NOTE, 3),
    _turn(SHADOW, 3),
    _memory(SHADOW, "alice", "note", NOTE, READ, version=2),
)
RETIREMENT = _link(SHADOW, "note", NOTE, 3, tombstoned=True)


async def test_a_replica_that_trails_a_link_s_retirement_counts_no_retired_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replica holds the version that admits the caller and not yet the retirement written
    before it, so a plain read there counts the retired link, whose turn the caller's labels
    never read. The count reads at sequential consistency, which waits for the retirement,
    and counts none. Fails when the count reads plainly."""
    _labels(monkeypatch)
    replicas = TrailingReplica((*TABLES, *WIDENED), (*TABLES, *WIDENED, RETIREMENT))
    hit = _hit("note", "alice", SHADOW)
    assert await _count(monkeypatch, replicas.behind, hit) == 1
    assert await _count(monkeypatch, replicas, hit) == 0
    assert len(replicas.caught_up.answers) == 1


async def test_a_count_under_targets_alone_reads_plainly(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retirement tombstones links under a derived shadow's name alone, so the count of a
    page whose hits are stored in targets reads plainly and waits for no replica. Fails when
    every count reads at sequential consistency."""
    _labels(monkeypatch)
    replicas = TrailingReplica((*TABLES, *SERVED), (*TABLES, *SERVED))
    assert await _count(monkeypatch, replicas, _hit("home", "alice")) == 2
    assert (len(replicas.behind.answers), len(replicas.caught_up.answers)) == (1, 0)
