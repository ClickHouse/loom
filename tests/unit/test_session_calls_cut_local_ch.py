"""The cut of a coding session's receipt past the first page of the namespaces its calls were
made in (`session.receipt`), on clickhouse-local: the pages are read in name order, and a
namespace past the first page marks the cut only where the caller reads it and is shown a
call there, any call of one it administers or a request of its own, never by how many
namespaces it does not read."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.code.app import coding_session_reach
from server.core.session_sql import SessionRows
from server.insights.app import session_receipt
from server.insights.store import session_cost
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, SID = "o", "s1"
NOW = datetime.now(UTC).replace(microsecond=0)
# The first page: bob's requests in the session. Past it: namespaces the caller does not
# read, then one holding ana's request, one another person's, one a worker row alone, and
# one a look at the session, which is no part of it.
FIRST = tuple(f"a{i:03d}" for i in range(513))
HIDDEN = tuple(f"h{i:03d}" for i in range(520))
PAST = ("z_mine", "z_theirs", "z_worker")
# Each call past the first page: (namespace, kind, operation, subject).
_CALLS = (
    ("z_mine", "request", "memory.search", "Ana"),
    ("z_theirs", "request", "memory.search", "bob"),
    ("z_worker", "worker", "worker.extract", ""),
    ("z_look", "request", "session.receipt", "ana"),
)
_EVENT = "org, namespace, agent, user_id, session_id, operation, kind, subject, request_id, ts"


async def _world(tmp_path: Path) -> KeptCH:
    ch = KeptCH(tmp_path, ddl("agent_events"))
    at = (NOW - timedelta(minutes=30)).strftime("%Y-%m-%d %H:%M:%S")
    calls = [(ns, "request", "memory.search", "bob") for ns in (*FIRST, *HIDDEN)]
    values = ", ".join(
        f"('{ORG}', '{ns}', 'a', '-', '{SID}', '{op}', '{kind}', '{subject}', 'q{i}', '{at}')"
        for i, (ns, kind, op, subject) in enumerate([*calls, *_CALLS])
    )
    await ch.execute(f"INSERT INTO loom.agent_events ({_EVENT}) VALUES {values}")
    return ch


def _wired(
    monkeypatch: pytest.MonkeyPatch, ch: KeptCH, readable: Collection[str], admin: Collection[str]
) -> list[tuple[str, dict[str, Any]]]:
    """Of the namespaces past the first page the caller reads `readable` and administers
    `admin`; the statements sent, each with its parameters."""
    import server.core.ch as _ch

    async def row_reach(org: str, ns: str, role: Role) -> bool:
        return ns in (readable if role is Role.VIEWER else admin)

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
    return sent


def _rows(page: list[str]) -> SessionRows:
    """The rows the receipt reads: those of the first page, which ana views."""
    return SessionRows(
        org=ORG,
        session_id=SID,
        runs=(),
        namespaces=tuple(page),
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
def test_the_cut_past_the_first_page_of_calls_follows_only_calls_the_caller_is_shown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    readable: set[str],
    admin: set[str],
    cut: bool,
) -> None:
    """Fails when the namespaces past the first page of those a session's calls were made
    in mark the receipt truncated while the caller does not read them, or reads one where
    it sees only another person's request or a worker row; or when one holding a request
    of its own, or one it administers, marks no cut. The first page lists the first 513
    names in order, and the pages past it follow the last name of the one before."""
    ch = asyncio.run(_world(tmp_path))
    sent = _wired(monkeypatch, ch, readable, admin)
    rows = _rows([])
    page = asyncio.run(
        session_cost.ledger_namespaces(ORG, SID, (), since=rows.since, until=rows.until)
    )
    first = [c.namespace for c in page]
    assert first == list(FIRST)
    sent.clear()
    firsts = session_receipt._Firsts(called=first)
    rows = _rows(first)
    assert asyncio.run(session_receipt._past_cap(rows, firsts, math.inf)) is cut
    assert [p["after"] for sql, p in sent if "conn_of" in sql] == ["a512", "h512"]
    checks = [p["ns"] for sql, p in sent if "SELECT 1 AS own_call" in sql]
    assert checks == ([] if admin or not readable else [sorted(readable)])
