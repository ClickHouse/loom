"""What a coding session was served, counted (`session.list`, `code.agent_sessions`) and
listed (`session.receipt`), on clickhouse-local over a namespace that holds rows its caller's
labels hide: a row carrying a removal entry the caller does not hold, and rows of the derived
shadow under a label set it does not read. A receipt names a key and counts only where the
caller is served every row of the key under both names; a key no row holds counts only for
a caller whose labels hide no row, which counts every receipt in one statement. A shadow
row of a label set the caller's scope was not built with, stored since or no longer stored,
makes the namespace one the caller's labels may hide a row of; those checks run once a
request, for every namespace at once. Under the Postgres authority the judgment waits for
ClickHouse to hold every memory row Postgres committed, a row the caller's labels hide
too, and a wait that fails, or a check of the label sets that fails there, withholds the
namespace. A label scope that cannot be read counts no
receipt it cannot judge. The cut of a session past the first page of the namespaces it was
served from follows only the namespaces past that page the caller reads where it sees a
receipt it is served."""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.auth import namespace_labels
from server.code.app import coding_session_reach, memory_sessions
from server.code.app.call_identity import OwnPrincipals
from server.code.app.coding_session_reach import SessionReach
from server.code.domain.agent_use import Window
from server.core import diagnostics, label_scope, naming, pg, request_work
from server.core.label_scope import LabelScope
from server.core.session_sql import SessionRows
from server.insights.app import session_receipt
from server.memory.app import session_memory
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from server.observability import degradations
from server.operations.base import Role
from server.tasks.app.coding_sessions import RecentSession
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS, SID = "o", "team", "s1"
# A second session, served only memories the first caller's labels hide, or no row holds.
HIDDEN_SID = "s2"
SHADOW = naming.shadow_of(NS)
# A removal entry the caller does not hold, the shadow's two label sets, and a third the
# callers' scopes were not built with.
ENTRY = "elsewhere#1:exclude"
SET_A, SET_B, SET_LATE = 7, 8, 9
NOW = datetime.now(UTC).replace(microsecond=0)

_MEMORY = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, status, "
    "version, reach_removed, label_set_id"
)
_RECEIPT = "org, namespace, kind, item_key, version, operation, request_id, actor, session_id, ts"

# Each memory row: (name, key, removed, label set).
_ROWS = (
    (NS, "k_plain", False, 0),
    (NS, "k_removed", True, 0),
    (SHADOW, "k_set_a", False, SET_A),
    (SHADOW, "k_set_b", False, SET_B),
    # A shared row, and a kept version of its key under the second set.
    (NS, "k_both", False, 0),
    (SHADOW, "k_both", False, SET_B),
)
# The keys the session was served, one answer each; `k_gone` is held by no row now.
_SERVED = ("k_plain", "k_removed", "k_set_a", "k_set_b", "k_both", "k_gone")
# The keys the second session was served.
_HIDDEN_SERVED = ("k_removed", "k_gone")

_SETS = {SHADOW: frozenset({SET_A, SET_B})}
# A caller that does not hold the entry and reads the first set alone.
HIDDEN = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}, shadows={SHADOW: (SET_A,)}, loaded=_SETS)
# A caller that holds the entry and reads the second set alone.
OTHER = LabelScope(targets=(NS,), shadows={SHADOW: (SET_B,)}, loaded=_SETS)
# Callers whose labels hide no row: one that reads both sets, and the plain filter.
EVERY = LabelScope(targets=(NS,), shadows={SHADOW: (SET_A, SET_B)}, loaded=_SETS)
PLAIN = LabelScope(targets=(NS,))
# The removals could not be read: a row carrying any entry is hidden.
UNREAD = LabelScope(
    targets=(NS,), summary_unread=True, shadows={SHADOW: (SET_A, SET_B)}, loaded=_SETS
)


class Counted(KeptCH):
    """The kept database, counting the statements the request sends to it: those of
    private work (`diagnostics.private_work`) count in no request."""

    sent = 0

    async def query_all(self, *a: Any, **kw: Any) -> Any:
        if not diagnostics.codes_only():
            self.sent += 1
        return await super().query_all(*a, **kw)


async def _world(tmp_path: Path) -> Counted:
    ch = Counted(tmp_path, ddl("memory"), ddl("read_receipts"))
    rows = ", ".join(
        f"('{ORG}', '{ns}', 'a', '-', '-', '{key}', 'semantic', 'v', 'active', 1, "
        f"{[ENTRY] if removed else []}, {label_set})"
        for ns, key, removed, label_set in _ROWS
    )
    await ch.execute(f"INSERT INTO loom.memory ({_MEMORY}) VALUES {rows}")
    at = (NOW - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    served = [(SID, key) for key in _SERVED] + [(HIDDEN_SID, key) for key in _HIDDEN_SERVED]
    receipts = ", ".join(
        f"('{ORG}', '{NS}', 'memory', '{key}', 1, 'memory.search', 'r{i}', 'bob', '{sid}', '{at}')"
        for i, (sid, key) in enumerate(served)
    )
    await ch.execute(f"INSERT INTO loom.read_receipts ({_RECEIPT}) VALUES {receipts}")
    ch.sent = 0
    return ch


def _wired(
    monkeypatch: pytest.MonkeyPatch,
    ch: KeptCH,
    scope: LabelScope | Exception,
    *,
    labelled: bool = True,
    live: frozenset[int] = frozenset({SET_A, SET_B}),
) -> None:
    """A caller that administers the namespace, whose label loader answers `scope` (or
    raises it), in an org that may hold a labelled row (`labelled`) whose shadow's live
    label sets are `live`."""
    import server.core.ch as _ch

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if isinstance(scope, Exception):
            raise scope
        return scope

    async def labels_possible(org: str) -> bool:
        return labelled

    async def live_set_ids_of(org: str, shadows: Any) -> dict[str, frozenset[int] | None]:
        LIVE_READS.append(sorted(shadows))
        return {shadow: live if shadow == SHADOW else frozenset() for shadow in shadows}

    async def row_reach(org: str, ns: str, role: Role) -> bool:
        return ns == NS

    async def others_places(org: str, asked: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    LIVE_READS.clear()
    monkeypatch.setattr(namespace_labels, "live_set_ids_of", live_set_ids_of)
    monkeypatch.setattr(coding_session_reach, "row_reach", row_reach)
    monkeypatch.setattr(coding_session_reach, "others_places", others_places)
    monkeypatch.setattr(_ch, "get_client", lambda: ch)


REACH = SessionReach(readable=(NS,), admin=(NS,), viewer_unverified=False, admin_unverified=False)
# The shadows each read of the live label sets asked for.
LIVE_READS: list[list[str]] = []


def _count() -> int:
    counts = asyncio.run(
        coding_session_reach.memories_served(
            ORG, [SID], REACH, ["ana"], since=NOW - timedelta(hours=1)
        )
    )
    return counts[SID]


def _listed() -> list[str]:
    rows = SessionRows(
        org=ORG,
        session_id=SID,
        runs=(),
        namespaces=(NS,),
        admin=(NS,),
        own_subjects=("ana",),
        since=NOW - timedelta(hours=1),
        until=NOW + timedelta(seconds=1),
    )
    return sorted(s.memory_key for s in asyncio.run(session_memory.servings(rows)).served)


# The two reads of what a session was served: the count of a page of sessions and the list
# of one session.
READS = ("count", "list")


def _served(read: str, ch: Counted) -> tuple[int | list[str], int]:
    """What `read` answers and the statements it sent."""
    ch.sent = 0
    return (_count() if read == "count" else _listed()), ch.sent


def _expected(read: str, keys: list[str]) -> int | list[str]:
    return len(keys) if read == "count" else sorted(keys)


@pytest.mark.parametrize("read", READS)
def test_a_memory_the_callers_labels_hide_is_not_served_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when a session's count or list takes the receipts of keys the caller is not
    served every row of: the row under the entry it does not hold, the row of the set it
    does not read, the key whose kept version it does not read beside the shared row it
    does, and the key no row holds now. The caller is served `k_plain` and `k_set_a`."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, HIDDEN)
    assert _served(read, ch)[0] == _expected(read, ["k_plain", "k_set_a"])


@pytest.mark.parametrize("read", READS)
def test_the_rows_a_caller_reads_are_served_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when the judgment leaves out a key the caller is served every row of, or takes
    one it is not: holding the entry and reading the second set, it is served every key but
    `k_set_a` and `k_gone`."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, OTHER)
    expected = ["k_both", "k_plain", "k_removed", "k_set_b"]
    assert _served(read, ch)[0] == _expected(read, expected)


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("scope", [EVERY, PLAIN], ids=["every_set", "plain"])
def test_a_caller_whose_labels_hide_no_row_is_served_every_receipt_in_one_statement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: LabelScope, read: str
) -> None:
    """A caller whose scope keeps every row of the namespace and its shadow is served every
    receipt, the one of a key no row holds now too, in one statement: reading both live
    sets of a shadow that holds no row of another, or, in an org that holds no labelled
    row, under the plain filter."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, scope, labelled=scope is not PLAIN)
    assert _served(read, ch) == (_expected(read, list(_SERVED)), 1)


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize(
    "live",
    [frozenset({SET_A, SET_B, SET_LATE}), frozenset({SET_A, SET_B})],
    ids=["stored_since", "no_longer_stored"],
)
def test_a_shadow_row_of_a_set_the_scope_was_not_built_with_is_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live: frozenset[int], read: str
) -> None:
    """Fails when a caller whose scope reads both sets it was built with is served every
    receipt while the shadow holds a row of a third set: one stored after the scope was
    cached, or one a user's erasure took. The key of that row, and the key no row holds,
    are left out."""
    ch = asyncio.run(_world(tmp_path))
    late = f"('{ORG}', '{SHADOW}', 'a', '-', '-', 'k_late', 'semantic', 'v', 'active', 1, [], 9)"
    at = (NOW - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    receipt = (
        f"('{ORG}', '{NS}', 'memory', 'k_late', 1, 'memory.search', 'rl', 'bob', '{SID}', '{at}')"
    )
    asyncio.run(ch.execute(f"INSERT INTO loom.memory ({_MEMORY}) VALUES {late}"))
    asyncio.run(ch.execute(f"INSERT INTO loom.read_receipts ({_RECEIPT}) VALUES {receipt}"))
    _wired(monkeypatch, ch, EVERY, live=live)
    expected = ["k_both", "k_plain", "k_removed", "k_set_a", "k_set_b"]
    assert _served(read, ch) == (_expected(read, expected), 1)


@pytest.mark.parametrize("read", READS)
def test_a_scope_whose_removals_cannot_be_read_withholds_what_carries_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when removals that could not be read let the receipt of a row carrying one
    count: every key a row with an entry, or no row, holds is withheld."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, UNREAD)
    expected = ["k_both", "k_plain", "k_set_a", "k_set_b"]
    assert _served(read, ch)[0] == _expected(read, expected)


@pytest.mark.parametrize("read", READS)
def test_a_label_scope_that_cannot_be_loaded_serves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """Fails when a label state that cannot be read still lets the count or the list answer:
    each raises, and no receipt is counted unjudged."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, namespace_labels.LabelStateUnavailable(retryable=True))
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        _served(read, ch)


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize(
    ("scope", "labelled", "held"),
    [(HIDDEN, True, True), (EVERY, True, True), (PLAIN, False, False)],
    ids=["hidden", "every_set", "unlabelled_org"],
)
def test_the_reads_hold_the_request_store_figures_back_where_a_row_may_be_hidden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    scope: LabelScope,
    labelled: bool,
    held: bool,
) -> None:
    """Fails when a read that takes the receipts of memories hidden from its caller leaves
    the request's store figures in its `Server-Timing`: held back wherever the org may hold
    a labelled row, whatever the caller reads, and kept in an org that holds none."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, scope, labelled=labelled)

    async def one() -> bool:
        with request_work.bind(request_work.RequestWork()):
            if read == "count":
                await coding_session_reach.memories_served(
                    ORG, [SID], REACH, ["ana"], since=NOW - timedelta(hours=1)
                )
            else:
                await session_memory.servings(_rows())
            return request_work.store_parts_withheld()

    assert asyncio.run(one()) is held


def _rows() -> SessionRows:
    return SessionRows(
        org=ORG,
        session_id=SID,
        runs=(),
        namespaces=(NS,),
        admin=(NS,),
        own_subjects=("ana",),
        since=NOW - timedelta(hours=1),
        until=NOW + timedelta(seconds=1),
    )


class _Admitted:
    """`pg_validation.admit_review_rows` under the Postgres authority: each wait's names
    and scope, and whether it fails. A wait under the caller's label scope, the one that
    leaves out the revisions it does not admit, fails the test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
        self.fails = fails
        self.waited: list[tuple[list[str], LabelScope | None]] = []
        monkeypatch.setattr(pg_validation, "admit_review_rows", self)
        monkeypatch.setattr(pg_validation, "published_reads", self.scoped)
        monkeypatch.setattr(pg, "enabled", lambda: True)

    async def __call__(self, org: str, namespaces: Sequence[str], **kw: Any) -> bool:
        self.waited.append((list(namespaces), kw.get("scope")))
        if self.fails:
            raise ProjectionBehindError("behind")
        return False

    def scoped(self, *a: Any, **kw: Any) -> Any:
        raise AssertionError("the judgment waits for every revision, whoever reads it")


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize("fails", [False, True], ids=["published", "behind"])
def test_under_postgres_the_judgment_waits_and_a_failed_wait_withholds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str, fails: bool
) -> None:
    """Fails when a judged read runs before ClickHouse holds every memory row Postgres
    committed in the namespace and its shadow, whoever reads it, or serves an unjudged
    receipt when that wait fails: the namespace is withheld and the answer notes why. A
    caller whose labels hide no row waits for nothing."""
    ch = asyncio.run(_world(tmp_path))
    admitted = _Admitted(monkeypatch, fails)
    _wired(monkeypatch, ch, HIDDEN)

    async def one() -> tuple[int | list[str], list[str]]:
        degradations.begin()
        answer = _count_now() if read == "count" else _listed_now()
        return await answer, degradations.current()

    answer, notes = asyncio.run(one())
    assert admitted.waited == [([NS, SHADOW], None)]
    if fails:
        assert answer == _expected(read, [])
        assert len(notes) == 1 and notes[0].startswith("session: servings_unpublished")
    else:
        assert answer == _expected(read, ["k_plain", "k_set_a"])
        assert notes == []
    admitted.waited.clear()
    _wired(monkeypatch, ch, PLAIN, labelled=False)
    asyncio.run(_count_now() if read == "count" else _listed_now())
    assert admitted.waited == []


class _Owed:
    """Under the Postgres authority, a revision of `row` (name, key, removed, label set,
    version) that Postgres committed and ClickHouse does not hold yet. A wait delivers it
    only where it waits for every revision of the names it lists, whoever reads them: a
    wait under the caller's label scope leaves a revision the scope does not admit owed
    (`pg_validation.admit`)."""

    def __init__(self, ch: KeptCH, row: tuple[str, str, bool, int, int]) -> None:
        self.ch, self.row, self.owed = ch, row, True

    async def _deliver(self, names: Sequence[str], scope: LabelScope | None) -> None:
        ns, key, removed, label_set, version = self.row
        if scope is not None or not self.owed or ns not in names:
            return
        self.owed = False
        await self.ch.execute(
            f"INSERT INTO loom.memory ({_MEMORY}) VALUES ('{ORG}', '{ns}', 'a', '-', '-', "
            f"'{key}', 'semantic', 'v', 'active', {version}, "
            f"{[ENTRY] if removed else []}, {label_set})"
        )

    @asynccontextmanager
    async def published(
        self, org: str, namespaces: Sequence[str], skip: Any = None, **kw: Any
    ) -> AsyncIterator[None]:
        await self._deliver(namespaces, kw.get("scope"))
        yield

    async def admit_review_rows(self, org: str, namespaces: Sequence[str], **kw: Any) -> bool:
        await self._deliver(namespaces, kw.get("scope"))
        return False


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize(
    "owed",
    [(SHADOW, "k_plain", False, SET_B, 1), (NS, "k_plain", True, 0, 2)],
    ids=["labelled_copy", "removal"],
)
def test_under_postgres_a_hidden_row_clickhouse_lacks_yet_hides_its_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read: str,
    owed: tuple[str, str, bool, int, int],
) -> None:
    """Fails when the judgment reads before ClickHouse holds a row Postgres committed that
    the caller's labels hide, and so serves the receipts of its key as though every row
    there were one it reads: a labelled copy of `k_plain` under the set the caller does not
    read, and a version of it carrying the entry the caller does not hold. Once the row is
    in ClickHouse the key is left out, so the wait must cover it."""
    ch = asyncio.run(_world(tmp_path))
    pending = _Owed(ch, owed)
    monkeypatch.setattr(pg_validation, "published_reads", pending.published)
    monkeypatch.setattr(pg_validation, "admit_review_rows", pending.admit_review_rows)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    _wired(monkeypatch, ch, HIDDEN)
    answer = asyncio.run(_count_now() if read == "count" else _listed_now())
    assert answer == _expected(read, ["k_set_a"])
    assert not pending.owed


async def _count_now() -> int:
    counts = await coding_session_reach.memories_served(
        ORG, [SID], REACH, ["ana"], since=NOW - timedelta(hours=1)
    )
    return counts[SID]


async def _listed_now() -> list[str]:
    return sorted(s.memory_key for s in (await session_memory.servings(_rows())).served)


class _Runs:
    """The runs of both sessions, neither of which has a code row."""

    async def recent_sessions(self, org: str, ns: Any, **kw: Any) -> list[RecentSession]:
        at = NOW - timedelta(minutes=30)
        return [
            RecentSession(sid, "codex", "human:ana", "acme/api", "main", at, at)
            for sid in (SID, HIDDEN_SID)
        ][: kw["limit"]]


class _NoCode:
    async def sessions_with_code(self, *a: Any, **kw: Any) -> set[str]:
        return set()


@pytest.mark.parametrize(
    ("scope", "labelled", "listed"),
    [(HIDDEN, True, [SID]), (PLAIN, False, [SID, HIDDEN_SID])],
    ids=["hidden", "unrestricted"],
)
def test_a_memory_only_session_whose_every_receipt_is_judged_out_is_not_listed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: LabelScope,
    labelled: bool,
    listed: list[str],
) -> None:
    """Fails when `code.agent_sessions` lists a session that used only memory and was
    served only memories its caller is not served every row of: the second session's
    receipts are of the row under the entry the caller does not hold and of a key no row
    holds. A caller whose labels hide no row lists it."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, scope, labelled=labelled)
    monkeypatch.setattr(memory_sessions, "coding_sessions", _Runs())
    monkeypatch.setattr(memory_sessions, "CodeRepo", _NoCode)
    q = memory_sessions.MemoryQuery(
        org=ORG,
        repo_ids=["r"],
        branch="",
        client="",
        window=Window(since=NOW - timedelta(hours=1), until=NOW + timedelta(seconds=1)),
        code_namespaces=[],
        code_admin=[],
        own=OwnPrincipals(subjects=["ana"], actors=["human:ana"]),
    )
    kept, _, _ = asyncio.run(memory_sessions._memory_only(q, REACH, None, None, 5))
    assert [a.session_id for a in kept] == listed


def test_the_label_set_checks_run_once_a_request_for_every_namespace_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the checks of the shadows' label sets run once a namespace, or again for
    a later read of the same request: one read of the live sets and one statement for rows
    of other sets serve every namespace the caller reads whole, and the count and the list
    that follow read neither again."""
    ch = asyncio.run(_world(tmp_path))
    names = (NS, "n2", "n3")
    scope = LabelScope(targets=names, shadows={SHADOW: (SET_A, SET_B)}, loaded=_SETS)
    _wired(monkeypatch, ch, scope)
    real = memory_repo.memory_shadows_holding_other_sets
    asked: list[list[str]] = []

    async def other_sets(org: str, sets_by_shadow: Any, **kw: Any) -> set[str]:
        asked.append(sorted(sets_by_shadow))
        return await real(org, sets_by_shadow, **kw)

    monkeypatch.setattr(memory_repo, "memory_shadows_holding_other_sets", other_sets)

    async def one() -> tuple[list[str], int, list[str]]:
        with request_work.bind(request_work.RequestWork()):
            judged = await session_memory.judged_in(ORG, scope, names)
            return judged, await _count_now(), await _listed_now()

    judged, counted, listed = asyncio.run(one())
    shadows = sorted(naming.shadow_of(ns) for ns in names)
    assert judged == []
    assert (counted, listed) == (len(_SERVED), sorted(_SERVED))
    assert LIVE_READS == [shadows]
    assert asked == [shadows]


@pytest.mark.parametrize("read", READS)
@pytest.mark.parametrize(
    "error",
    [pg.PgPoolBusyError("busy"), pg.PostgresUnavailableError("down")],
    ids=["pool_busy", "postgres_down"],
)
def test_a_postgres_failure_of_the_label_set_check_withholds_the_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str, error: Exception
) -> None:
    """Fails when a Postgres read of the shadow's label sets that fails under its authority
    fails the count or the list, or leaves the namespace unjudged: the namespace is judged,
    so the wait that follows withholds it and the answer notes why."""
    ch = asyncio.run(_world(tmp_path))
    admitted = _Admitted(monkeypatch, fails=True)
    _wired(monkeypatch, ch, EVERY)

    async def unread(org: str, shadows: Any) -> dict[str, frozenset[int] | None]:
        raise error

    monkeypatch.setattr(namespace_labels, "live_set_ids_of", unread)
    assert asyncio.run(session_memory.judged_in(ORG, EVERY, [NS])) == [NS]

    async def one() -> tuple[int | list[str], list[str]]:
        degradations.begin()
        answer = _count_now() if read == "count" else _listed_now()
        return await answer, degradations.current()

    answer, notes = asyncio.run(one())
    assert answer == _expected(read, [])
    assert admitted.waited == [([NS, SHADOW], None)]
    assert len(notes) == 1 and notes[0].startswith("session: servings_unpublished")


# A session served from more namespaces than one read lists: the first page's, each with
# one plain key, and three sorting past them, each with one key, `c_entry`'s under a removal
# entry and `c_set`'s also in its shadow under a set. The receipts are bob's.
FIRST = tuple(f"a{i:03d}" for i in range(513))
PAST = ("c_entry", "c_plain", "c_set")
CUT_SHADOW = naming.shadow_of("c_set")
CUT_SETS = {CUT_SHADOW: frozenset({SET_A})}
# Callers: one served every row, one that does not hold the entry, one that does not read
# the set.
CUT_WHOLE = LabelScope(targets=FIRST + PAST, shadows={CUT_SHADOW: (SET_A,)}, loaded=CUT_SETS)
CUT_ENTRY = LabelScope(
    targets=FIRST + PAST,
    unheld={"c_entry": (ENTRY,)},
    shadows={CUT_SHADOW: (SET_A,)},
    loaded=CUT_SETS,
)
CUT_NO_SET = LabelScope(targets=FIRST + PAST, loaded=CUT_SETS)


async def _cut_world(tmp_path: Path) -> Counted:
    ch = Counted(tmp_path, ddl("memory"), ddl("read_receipts"))
    keys = [(ns, f"k{i}") for i, ns in enumerate(FIRST)] + [(ns, "k") for ns in PAST]
    rows = [(ns, key, ns == "c_entry", 0) for ns, key in keys]
    rows.append((CUT_SHADOW, "k", False, SET_A))
    values = ", ".join(
        f"('{ORG}', '{ns}', 'a', '-', '-', '{key}', 'semantic', 'v', 'active', 1, "
        f"{[ENTRY] if removed else []}, {label_set})"
        for ns, key, removed, label_set in rows
    )
    await ch.execute(f"INSERT INTO loom.memory ({_MEMORY}) VALUES {values}")
    at = (NOW - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    receipts = ", ".join(
        f"('{ORG}', '{ns}', 'memory', '{key}', 1, 'memory.search', 'r{i}', 'bob', '{SID}', '{at}')"
        for i, (ns, key) in enumerate(keys)
    )
    await ch.execute(f"INSERT INTO loom.read_receipts ({_RECEIPT}) VALUES {receipts}")
    return ch


def _cut_wired(
    monkeypatch: pytest.MonkeyPatch,
    ch: KeptCH,
    scope: LabelScope,
    readable: Collection[str],
    admin: Collection[str],
) -> None:
    """The caller's label loader answers `scope`, in an org that may hold a labelled row,
    where only `c_set`'s shadow holds a live set; of the namespaces past the first page it
    reads `readable` and administers `admin`."""
    import server.core.ch as _ch

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope

    async def labels_possible(org: str) -> bool:
        return True

    async def live_set_ids_of(org: str, shadows: Any) -> dict[str, frozenset[int] | None]:
        return {shadow: CUT_SETS.get(shadow, frozenset()) for shadow in shadows}

    async def row_reach(org: str, ns: str, role: Role) -> bool:
        return ns in (readable if role is Role.VIEWER else admin)

    async def others_places(org: str, asked: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)
    monkeypatch.setattr(namespace_labels, "live_set_ids_of", live_set_ids_of)
    monkeypatch.setattr(coding_session_reach, "row_reach", row_reach)
    monkeypatch.setattr(coding_session_reach, "others_places", others_places)
    monkeypatch.setattr(_ch, "get_client", lambda: ch)


def _served_first(first: Sequence[str]) -> session_receipt._Firsts:
    """The first pages of a session served from `first`, one whose calls were made in
    none."""
    return session_receipt._Firsts(served=list(first))


def _first_rows(own: str) -> SessionRows:
    """The rows of the session the servings read: those of the first page, administered."""
    return SessionRows(
        org=ORG,
        session_id=SID,
        runs=(),
        namespaces=FIRST,
        admin=FIRST,
        own_subjects=(own,),
        since=NOW - timedelta(hours=1),
        until=NOW + timedelta(seconds=1),
    )


@pytest.mark.parametrize(
    ("scope", "readable", "admin", "own", "cut"),
    [
        (CUT_WHOLE, {"c_plain"}, {"c_plain"}, "ana", True),
        (CUT_WHOLE, {"c_plain"}, set(), "ana", False),
        (CUT_WHOLE, {"c_plain"}, set(), "bob", True),
        (CUT_WHOLE, set(), set(), "ana", False),
        (CUT_ENTRY, {"c_entry"}, {"c_entry"}, "ana", False),
        (CUT_NO_SET, {"c_set"}, {"c_set"}, "ana", False),
        (CUT_WHOLE, {"c_set"}, {"c_set"}, "ana", True),
    ],
    ids=[
        "administered",
        "viewed_others",
        "viewed_own",
        "unread",
        "entry",
        "shadow_set",
        "shadow_set_read",
    ],
)
def test_the_cut_past_the_first_page_follows_only_receipts_the_caller_is_served(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: LabelScope,
    readable: set[str],
    admin: set[str],
    own: str,
    cut: bool,
) -> None:
    """Fails when a namespace past the first page of those a session was served from marks
    the receipt truncated while the caller does not read it, sees only another person's
    receipt there where it only views, or sees only the receipt of a key whose row carries
    an entry it does not hold or whose shadow row is of a set it does not read; or when one
    where it is served a receipt marks no cut. The first page is read by the servings and
    checked by none of it. The page past it, and the check of the namespaces of it the
    caller reads, one statement, run as private work."""
    ch = asyncio.run(_cut_world(tmp_path))
    _cut_wired(monkeypatch, ch, scope, readable, admin)
    sent: list[tuple[str, dict[str, Any]]] = []
    real = ch.query_all

    async def query_all(sql: str, *a: Any, **kw: Any) -> Any:
        sent.append((sql, kw.get("params") or {}))
        return await real(sql, *a, **kw)

    monkeypatch.setattr(ch, "query_all", query_all)
    rows = _first_rows(own)
    assert asyncio.run(session_receipt._past_cap(rows, _served_first(FIRST), math.inf)) is cut
    assert ch.sent == 0
    assert [p["after"] for sql, p in sent if "ORDER BY ns" in sql] == [FIRST[-1]]
    checks = [p["ns"] for sql, p in sent if "SELECT 1 AS served" in sql]
    assert checks == ([sorted(readable)] if readable else [])
    # A first page with no namespace past it reads nothing more.
    sent.clear()
    assert (
        asyncio.run(session_receipt._past_cap(rows, _served_first(FIRST[:-1]), math.inf)) is False
    )
    assert sent == []


@pytest.mark.parametrize("fails", [False, True], ids=["published", "behind"])
def test_under_postgres_the_cut_waits_for_the_namespaces_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    """Fails when the judged check of the namespaces past the first page reads before
    ClickHouse holds every memory row Postgres committed in them, whoever reads it, or
    marks a cut when that wait fails: it answers no and notes why. The caller lacks an
    entry no row carries, so `c_plain` is judged, and its receipt is served once the wait
    ends."""
    ch = asyncio.run(_cut_world(tmp_path))
    admitted = _Admitted(monkeypatch, fails)
    scope = LabelScope(
        targets=FIRST + PAST,
        unheld={"c_plain": ("other#1:exclude",)},
        shadows={CUT_SHADOW: (SET_A,)},
        loaded=CUT_SETS,
    )
    _cut_wired(monkeypatch, ch, scope, {"c_plain"}, {"c_plain"})

    async def one() -> tuple[bool, list[str]]:
        degradations.begin()
        cut = await session_receipt._past_cap(_first_rows("ana"), _served_first(FIRST), math.inf)
        return cut, degradations.current()

    answer, notes = asyncio.run(one())
    assert admitted.waited == [(naming.every_key_name(["c_plain"]), None)]
    assert answer is not fails
    if fails:
        assert len(notes) == 1 and notes[0].startswith("session: servings_unpublished")
    else:
        assert notes == []
