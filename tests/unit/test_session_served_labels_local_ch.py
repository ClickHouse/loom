"""What a coding session was served, counted (`session.list`, `code.agent_sessions`) and
listed (`session.receipt`), on clickhouse-local over a namespace that holds rows its caller's
labels hide: a row carrying a removal entry the caller does not hold, and rows of the derived
shadow under a label set it does not read. A receipt names a key and counts only where the
caller is served every row of the key under both names; a key no row holds counts for a
caller whose labels may hide a row. A caller whose labels hide no row counts every receipt,
in the one statement it took before. A label scope that cannot be read counts no receipt it
cannot judge."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.auth import namespace_labels
from server.code.app import coding_session_reach
from server.code.app.coding_session_reach import SessionReach
from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.core.session_sql import SessionRows
from server.memory.app import session_memory
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS, SID = "o", "team", "s1"
SHADOW = naming.shadow_of(NS)
# A removal entry the caller does not hold, and the shadow's two label sets.
ENTRY = "elsewhere#1:exclude"
SET_A, SET_B = 7, 8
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
    """The kept database, counting the statements sent to it."""

    sent = 0

    async def query_all(self, *a: Any, **kw: Any) -> Any:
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
    receipts = ", ".join(
        f"('{ORG}', '{NS}', 'memory', '{key}', 1, 'memory.search', 'r{i}', 'bob', '{SID}', '{at}')"
        for i, key in enumerate(_SERVED)
    )
    await ch.execute(f"INSERT INTO loom.read_receipts ({_RECEIPT}) VALUES {receipts}")
    ch.sent = 0
    return ch


def _wired(monkeypatch: pytest.MonkeyPatch, ch: KeptCH, scope: LabelScope | Exception) -> None:
    """A caller that administers the namespace, whose label loader answers `scope` (or
    raises it)."""
    import server.core.ch as _ch

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if isinstance(scope, Exception):
            raise scope
        return scope

    async def row_reach(org: str, ns: str, role: Role) -> bool:
        return ns == NS

    async def others_places(org: str, asked: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(coding_session_reach, "row_reach", row_reach)
    monkeypatch.setattr(coding_session_reach, "others_places", others_places)
    monkeypatch.setattr(_ch, "get_client", lambda: ch)


def _count() -> int:
    reach = SessionReach(
        readable=(NS,), admin=(NS,), viewer_unverified=False, admin_unverified=False
    )
    counts = asyncio.run(
        coding_session_reach.memories_served(
            ORG, [SID], reach, ["ana"], since=NOW - timedelta(hours=1)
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
    served, _ = asyncio.run(session_memory.servings(rows))
    return sorted(s.memory_key for s in served)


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
    receipt, the one of a key no row holds now too, in the one statement each read took."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, scope)
    assert _served(read, ch) == (_expected(read, list(_SERVED)), 1)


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
