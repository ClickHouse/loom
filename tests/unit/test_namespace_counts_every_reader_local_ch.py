"""The per-namespace figures computed once with no caller and shown to every reader of the
namespace, on clickhouse-local: the health summary `context.pack` renders
(`namespace_health`) and the live-row count a breadth policy divides by
(`history_policy._count_rows`). Each counts in the label scope of no principal
(`namespace_labels.unattended_loader`), the rows every reader of the namespace reads: a row
carrying a removal entry whose rule lapsed counts for none, nor, while the removals cannot
be read, one carrying any entry. With sign-in off every caller reads every row, and every
row counts."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.identity.app import history_policy
from server.identity.app import namespace_audit as na
from server.memory.app import namespace_health as nh
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "team"
# A removal entry whose rule lapsed, which no principal holds.
ENTRY = "elsewhere#1:exclude"

_MEMORY = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, status, "
    "version, reach_removed"
)
# Each live row: (key, value, removed). Two values are JSON strings that hold JSON.
_ROWS = (
    ("k_double", '"[1,2]"', False),
    ("k_double_removed", '"[3,4]"', True),
    ("k_text", "plain words here", False),
)

# The scope of no principal: the lapsed entry is held by none.
UNATTENDED = LabelScope(targets=(NS,), unheld={NS: (ENTRY,)})
# The removals could not be read: a row carrying any entry is hidden.
UNREAD = LabelScope(targets=(NS,), summary_unread=True, removals_unverified=True)
# The org holds more removals than one read keeps: a row carrying any entry is hidden on
# every read, so the count is the same each time.
PAST_BOUND = LabelScope(targets=(NS,), summary_unread=True)


async def _world(tmp_path: Path) -> KeptCH:
    ch = KeptCH(
        tmp_path,
        ddl("memory"),
        # No row here carries a vector, which the quantized codec refuses.
        ddl_less_vector_codec("memory_embeddings"),
        ddl("agent_events"),
        ddl("agent_events_private"),
    )
    rows = ", ".join(
        f"('{ORG}', '{NS}', 'a', '-', '-', '{key}', 'semantic', '{value}', 'active', 1, "
        f"{[ENTRY] if removed else []})"
        for key, value, removed in _ROWS
    )
    await ch.execute(f"INSERT INTO loom.memory ({_MEMORY}) VALUES {rows}")
    return ch


def _wired(monkeypatch: pytest.MonkeyPatch, ch: KeptCH, signed_in: bool, scope: LabelScope) -> None:
    """A deployment with sign-in on or off whose scope of no principal is `scope`; with no
    caller bound, the request's loader reads the plain filter, as `request_scope` does."""
    import server.core.ch as _ch

    async def plain(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets)

    def principal_loader(principals: Any) -> Any:
        assert tuple(principals) == ()

        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return scope

        return load

    monkeypatch.setattr(label_scope, "_loader", plain)
    monkeypatch.setattr(namespace_labels, "principal_loader", principal_loader)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: signed_in)
    monkeypatch.setattr(na, "get_client", lambda: ch)
    monkeypatch.setattr(_ch, "get_client", lambda: ch)


def _double_encoded() -> tuple[int, float]:
    body, _ = asyncio.run(nh._compute(ORG, NS, 7 * 86400))
    found = next(f for f in body["findings"] if f["code"] == "double_encoded_values")
    return found["count"], found["share"]


def _stored() -> bool:
    """Whether the body `_compute` answers is whole, so stored for every process."""
    _, whole = asyncio.run(nh._compute(ORG, NS, 7 * 86400))
    return whole


def _namespace_rows(ch: KeptCH) -> int:
    return asyncio.run(history_policy._count_rows(ORG, NS, ch))


@pytest.mark.parametrize(
    "scope", [UNATTENDED, UNREAD, PAST_BOUND], ids=["lapsed", "removals_unread", "past_bound"]
)
def test_the_health_summary_counts_only_rows_every_reader_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: LabelScope
) -> None:
    """Fails when the summary every reader of the namespace is shown counts the row under a
    removal entry some reader does not hold: 2 double-encoded values of 3 live rows. Every
    reader reads 1 of 2."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, True, scope)
    assert _double_encoded() == (1, 0.5)


def test_without_sign_in_the_health_summary_counts_every_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With sign-in off every caller reads every row, so every row counts."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, False, UNATTENDED)
    count, share = _double_encoded()
    assert (count, round(share, 4)) == (2, 0.6667)


@pytest.mark.parametrize(
    ("scope", "stored"),
    [(UNATTENDED, True), (UNREAD, False), (PAST_BOUND, True)],
    ids=["lapsed", "removals_unread", "past_bound"],
)
def test_a_summary_counted_while_the_removals_could_not_be_read_is_not_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: LabelScope, stored: bool
) -> None:
    """A read of the removals that failed hides every row that carries one for this turn
    alone: that body serves the process that counted it and is not stored for every
    process. One counted past the bound on removals, which hides the same rows on every
    turn, and one counted with the removals read, are stored."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, True, scope)
    assert _stored() is stored


@pytest.mark.parametrize("scope", [UNATTENDED, UNREAD], ids=["lapsed", "removals_unread"])
def test_the_live_row_count_a_breadth_policy_shows_counts_only_rows_every_reader_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: LabelScope
) -> None:
    """Fails when the count a breadth leaf serves as `namespace_rows` takes the row under a
    removal entry some reader does not hold."""
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, True, scope)
    assert _namespace_rows(ch) == 2


def test_without_sign_in_the_live_row_count_counts_every_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = asyncio.run(_world(tmp_path))
    _wired(monkeypatch, ch, False, UNATTENDED)
    assert _namespace_rows(ch) == 3
