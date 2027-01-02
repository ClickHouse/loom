"""Where a coding session's rows lie for the caller of `session.receipt` (`session_pages`), on
clickhouse-local: the namespaces its calls were made in, and those its runs lie in, are read
page by page in name order, past those the caller does not read, and the runs among those it
reaches; past the bound a namespace marks the cut only where the caller reads it and is
shown a row there, any of one it administers or a request of its own, never by how many it
does not read. A token that lists what it reads has every page read among those names."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.code.app import coding_session_reach, session_walk
from server.code.app.call_identity import OwnPrincipals
from server.core.session_sql import SessionRows
from server.insights.app import session_pages
from server.operations.base import Role
from server.tasks.app import coding_sessions
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, SID = "o", "s1"
NOW = datetime.now(UTC).replace(microsecond=0)
# The namespaces the caller reads within the bound: bob's requests in the session. Past
# them: namespaces the caller does not read, then one holding ana's request, one another
# person's, one a worker row alone, and one a look at the session, which is no part of it.
FIRST = tuple(f"a{i:03d}" for i in range(512))
HIDDEN = tuple(f"h{i:03d}" for i in range(520))
PAST = ("z_mine", "z_theirs", "z_worker")
# Each call past the bound: (namespace, kind, operation, subject).
_CALLS = (
    ("z_mine", "request", "memory.search", "Ana"),
    ("z_theirs", "request", "memory.search", "bob"),
    ("z_worker", "worker", "worker.extract", ""),
    ("z_look", "request", "session.receipt", "ana"),
)
_EVENT = "org, namespace, agent, user_id, session_id, operation, kind, subject, request_id, ts"
_RUN = "org, namespace, agent, session_id, run_id, goal, started_at, version"


async def _world(tmp_path: Path) -> KeptCH:
    ch = KeptCH(tmp_path, ddl("agent_events"), ddl("read_receipts"), ddl("agent_runs"))
    at = (NOW - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    calls = [(ns, "request", "memory.search", "bob") for ns in (*FIRST, *HIDDEN)]
    values = ", ".join(
        f"('{ORG}', '{ns}', 'a', '-', '{SID}', '{op}', '{kind}', '{subject}', 'q{i}', '{at}')"
        for i, (ns, kind, op, subject) in enumerate([*calls, *_CALLS])
    )
    await ch.execute(f"INSERT INTO loom.agent_events ({_EVENT}) VALUES {values}")
    # The runs begun in the session: 256 in `r_team`, three in `r_hidden`, one in `r_zz`;
    # one in `r_team` a later begin moved to another session, and a connection's implicit
    # run, which is no run of the session.
    runs = [("r_team", f"t{i:03d}", SID, 1) for i in range(256)]
    runs += [("r_hidden", f"h{i}", SID, 1) for i in range(3)]
    runs += [("r_zz", "z0", SID, 1), ("r_team", "t999", SID, 1)]
    runs += [("r_team", "mcp-" + "a" * 40, SID, 1)]
    begun = (NOW - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    for batch in (runs, [("r_team", "t999", "s2", 2)]):
        values = ", ".join(
            f"('{ORG}', '{ns}', 'a', '{sid}', '{run}', 'g', '{begun}', {version})"
            for ns, run, sid, version in batch
        )
        # apart, so that the insert does not merge the moved run's two rows
        await ch.execute(f"INSERT INTO loom.agent_runs ({_RUN}) VALUES {values}")
    return ch


def _wired(
    monkeypatch: pytest.MonkeyPatch, ch: KeptCH, readable: Collection[str], admin: Collection[str]
) -> list[tuple[str, dict[str, Any]]]:
    """The caller reads `FIRST` and `readable` and administers `admin`; the statements
    sent, each with its parameters."""
    import server.core.ch as _ch

    async def row_reach(org: str, ns: str, role: Role) -> bool:
        return ns in ({*FIRST, *readable} if role is Role.VIEWER else admin)

    async def others_places(org: str, asked: Any) -> frozenset[str]:
        return frozenset()

    sent: list[tuple[str, dict[str, Any]]] = []
    real = ch.query_all

    async def query_all(sql: str, *a: Any, **kw: Any) -> Any:
        sent.append((sql, kw.get("params") or {}))
        return await real(sql, *a, **kw)

    monkeypatch.setattr(coding_session_reach, "row_reach", row_reach)
    monkeypatch.setattr(coding_session_reach, "others_places", others_places)
    monkeypatch.setattr(ch, "query_all", query_all)
    monkeypatch.setattr(_ch, "get_client", lambda: ch)
    monkeypatch.setattr(coding_sessions, "get_client", lambda: ch)
    return sent


def _base() -> SessionRows:
    """What the walks of the namespaces read with: the session, no run, ana's window."""
    return SessionRows(
        org=ORG,
        session_id=SID,
        runs=(),
        namespaces=(),
        admin=(),
        own_subjects=("ana",),
        since=NOW - timedelta(hours=1),
        until=NOW + timedelta(seconds=1),
    )


@pytest.mark.parametrize(
    ("readable", "admin", "cut"),
    [
        (set(), set(), False),
        ({"z_mine"}, set(), True),
        ({"z_theirs"}, set(), False),
        ({"z_worker"}, set(), False),
        ({"z_worker"}, {"z_worker"}, True),
        ({"z_look"}, {"z_look"}, False),
    ],
    ids=["hidden", "own_request", "theirs", "worker", "administered", "look"],
)
def test_the_cut_past_the_bound_of_calls_follows_only_calls_the_caller_is_shown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    readable: set[str],
    admin: set[str],
    cut: bool,
) -> None:
    """Fails when the namespaces past the bound of those a session's calls were made in
    mark the receipt truncated while the caller does not read them, or reads one where it
    sees only another person's request or a worker row; or when one holding a request of
    its own, or one it administers, marks no cut. Each page lists 513 names in order past
    the last name of the one before, and the namespaces the caller reads within the bound
    are kept."""
    ch = asyncio.run(_world(tmp_path))
    sent = _wired(monkeypatch, ch, readable, admin)

    async def walk() -> tuple[session_walk.Walked[Any], session_walk.Walked[str]]:
        reach = session_walk.Reach(ORG)
        stop_at = time.monotonic() + 60
        return await session_pages.namespaces_walks(reach, _base(), None, stop_at, cut=False)

    called, served = asyncio.run(walk())
    assert ([c.namespace for c in called.kept], called.cut) == (list(FIRST), cut)
    assert (served.kept, served.cut, served.failed) == ([], False, None)
    assert [p["after"] for sql, p in sent if "conn_of" in sql] == ["", "h000", "h513"]
    checks = [p["ns"] for sql, p in sent if "SELECT 1 AS own_call" in sql]
    assert checks == ([] if admin or not readable else [sorted(readable)])


async def _ana() -> OwnPrincipals:
    return OwnPrincipals(subjects=["ana"], actors=["human:ana"])


def _runs(among: Sequence[str] | None) -> session_walk.Walked[Any]:
    async def walk() -> session_walk.Walked[Any]:
        reach = session_walk.Reach(ORG)
        own = asyncio.ensure_future(_ana())
        window = (NOW - timedelta(hours=24), NOW + timedelta(seconds=1))
        stop_at = time.monotonic() + 60
        return await session_pages.runs_walk(reach, SID, among, stop_at, window=window, own=own)

    return asyncio.run(walk())


def test_the_runs_are_read_among_the_namespaces_the_caller_reaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the runs of a session are read outside the namespaces the caller reaches,
    or a run it does not reach counts toward the bound or the cut. The namespaces the runs
    lie in are read in name order past the cursor, each with its earliest start, among the
    names a token lists where it lists them; the runs are read among those the caller
    reaches, 257 in `(namespace, run_id)` order, where a run a later begin moved to another
    session and a connection's implicit run are none of them. Past the 256 kept, the
    namespaces of the runs left mark the cut only where the receipt would show a run: one
    the caller administers, with no statement, or one where it holds a request of its own
    in the session, one that names only a run of the session there included."""
    ch = asyncio.run(_world(tmp_path))
    sent = _wired(monkeypatch, ch, set(), set())
    team = [f"t{i:03d}" for i in range(256)]

    def pages() -> list[str]:
        return [p["after"] for sql, p in sent if "AS began" in sql]

    def runs_read() -> list[list[str]]:
        return [p["ns"] for sql, p in sent if "LIMIT 1 BY" in sql]

    def checks() -> list[list[str]]:
        return [p["ns"] for sql, p in sent if "SELECT 1 AS own_call" in sql]

    walked = _runs(None)
    assert ([r.run_id for r in walked.kept], walked.cut) == ([], False)
    assert pages() == [""] and runs_read() == [] and checks() == []
    found = asyncio.run(coding_sessions.run_namespaces_of_session(ORG, SID, after="r_hidden"))
    begun = (NOW - timedelta(hours=1)).replace(tzinfo=UTC)
    assert [(n.namespace, n.began) for n in found] == [("r_team", begun), ("r_zz", begun)]
    # The runs of one namespace the caller reads: the moved run is listed past the bound.
    sent = _wired(monkeypatch, ch, {"r_team"}, set())
    walked = _runs(None)
    assert ([r.run_id for r in walked.kept], walked.cut) == (team, False)
    assert runs_read() == [["r_team"]] and checks() == [["r_team"]]
    sent = _wired(monkeypatch, ch, {"r_team", "r_zz"}, set())
    walked = _runs(None)
    assert ([r.run_id for r in walked.kept], walked.cut) == (team, False)
    assert checks() == [["r_team", "r_zz"]]
    sent = _wired(monkeypatch, ch, {"r_team", "r_zz"}, {"r_zz"})
    walked = _runs(None)
    assert ([r.run_id for r in walked.kept], walked.cut) == (team, True)
    assert checks() == []
    # A run past the namespaces the caller does not read is kept, with no cut.
    sent = _wired(monkeypatch, ch, {"r_zz"}, set())
    walked = _runs(None)
    assert ([(r.namespace, r.run_id) for r in walked.kept], walked.cut) == ([("r_zz", "z0")], False)
    # Among the names a token lists, a run outside them is never read.
    sent = _wired(monkeypatch, ch, {"r_team", "r_zz"}, set())
    walked = _runs(["r_team"])
    assert ([r.run_id for r in walked.kept], walked.cut) == (team, False)
    assert runs_read() == [["r_team"]] and checks() == [["r_team"]]
    # A request of ana's own that names only a run of the session past the bound.
    at = (NOW - timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
    asyncio.run(
        ch.execute(
            f"INSERT INTO loom.agent_events ({_EVENT}, run_id) VALUES"
            f" ('{ORG}', 'r_zz', 'a', '-', '-', 'memory.search', 'request', 'ana', 'qz',"
            f" '{at}', 'z0')"
        )
    )
    sent = _wired(monkeypatch, ch, {"r_team", "r_zz"}, set())
    walked = _runs(None)
    assert ([r.run_id for r in walked.kept], walked.cut) == (team, True)
    assert checks() == [["r_team", "r_zz"]]


def test_the_pages_of_calls_are_read_among_the_names_a_token_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a token that lists the namespaces it reads has a page of calls read
    outside them: a namespace it does not list is never walked."""
    ch = asyncio.run(_world(tmp_path))
    sent = _wired(monkeypatch, ch, {"z_mine"}, set())

    async def walk(among: list[str]) -> session_walk.Walked[Any]:
        reach = session_walk.Reach(ORG)
        stop_at = time.monotonic() + 60
        return (await session_pages.namespaces_walks(reach, _base(), among, stop_at, cut=False))[0]

    called = asyncio.run(walk(["a000", "z_mine"]))
    assert ([c.namespace for c in called.kept], called.cut) == (["a000", "z_mine"], False)
    assert [p["after"] for sql, p in sent if "conn_of" in sql] == [""]
    # A list longer than one form field is bound in as many parameters, and reads the same.
    sent.clear()
    padded = ["a000", "z_mine", *(f"pad-{i:05d}-{'x' * 24}" for i in range(4000))]
    called = asyncio.run(walk(padded))
    assert ([c.namespace for c in called.kept], called.cut) == (["a000", "z_mine"], False)
    ((sql, params),) = [(sql, p) for sql, p in sent if "conn_of" in sql]
    assert "{among_1:Array(String)}" in sql and "among_1" in params
