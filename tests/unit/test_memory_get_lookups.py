"""memory.get reads the caller's own row and the same user's row under any agent at once,
and waits for the second only when the first is missing: most gets name a key another agent
wrote, so reading the fallback only after the own row missed would add a round trip to most
of them. Under the Postgres authority the fallback waits for the miss."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.app.handlers as hm
from server.core import pg
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryGetInput

_INPUT = MemoryGetInput(org="o", namespace="n", agent="claude-code", memory_key="k")
_MINE = memory_repo.Identity(
    org="o", namespace="n", agent="claude-code", user_id="-", session_id="-"
)


def _row(agent: str) -> Any:
    return SimpleNamespace(agent=agent, user_id="-", memory_key="k")


def _reads(monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> list[str]:
    """`memory_repo.get_by_key` answering each lookup by its agent (`*` for the any-agent
    form): a row, None, or an exception it raises. Returns the agents read, in order."""
    read: list[str] = []

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        read.append(identity.agent)
        answer = answers[identity.agent]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    return read


@pytest.mark.asyncio
async def test_a_get_reads_its_own_row_and_any_agents_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each read waits until both have started, so a get that read them one after the other
    would time out."""
    started: list[str] = []
    both = asyncio.Event()

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        started.append(identity.agent)
        if len(started) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 1)
        return _row("mcp") if identity.agent == "*" else None

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    row = await hm._point_lookup(_MINE, _INPUT)
    assert row.agent == "mcp" and sorted(started) == ["*", "claude-code"]


@pytest.mark.asyncio
async def test_the_own_row_wins_over_another_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    _reads(monkeypatch, {"claude-code": _row("claude-code"), "*": _row("mcp")})
    row = await hm._point_lookup(_MINE, _INPUT)
    assert row.agent == "claude-code"


@pytest.mark.asyncio
async def test_another_users_row_is_not_served(monkeypatch: pytest.MonkeyPatch) -> None:
    theirs = SimpleNamespace(agent="mcp", user_id="bob", memory_key="k")
    _reads(monkeypatch, {"claude-code": None, "*": theirs})
    assert await hm._point_lookup(_MINE, _INPUT) is None


@pytest.mark.asyncio
async def test_a_failed_any_agent_read_fails_only_a_get_whose_own_row_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    down = ConnectionError("clickhouse down")
    _reads(monkeypatch, {"claude-code": _row("claude-code"), "*": down})
    row = await hm._point_lookup(_MINE, _INPUT)
    assert row.agent == "claude-code"

    _reads(monkeypatch, {"claude-code": None, "*": down})
    with pytest.raises(ConnectionError):
        await hm._point_lookup(_MINE, _INPUT)


@pytest.mark.asyncio
async def test_a_failed_own_read_fails_the_get(monkeypatch: pytest.MonkeyPatch) -> None:
    """A get never answers with another agent's row when it could not read the caller's
    own."""
    _reads(monkeypatch, {"claude-code": ConnectionError("clickhouse down"), "*": _row("mcp")})
    with pytest.raises(ConnectionError):
        await hm._point_lookup(_MINE, _INPUT)


def _any_agent_read_held(
    monkeypatch: pytest.MonkeyPatch, own: Any, release: asyncio.Event
) -> list[str]:
    """`memory_repo.get_by_key` answering the own lookup with `own` (a row or an exception
    it raises) and the any-agent one only once `release` is set. Returns how the any-agent
    read ended."""
    ended: list[str] = []

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        if identity.agent != "*":
            await asyncio.sleep(0)  # the any-agent read has started
            if isinstance(own, Exception):
                raise own
            return own
        try:
            await release.wait()
        except asyncio.CancelledError:
            ended.append("cancelled")
            raise
        ended.append("finished")
        return _row("mcp")

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    return ended


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [_row("claude-code"), ConnectionError("clickhouse down")])
async def test_a_found_or_failed_own_read_leaves_the_any_agent_read_to_finish(
    monkeypatch: pytest.MonkeyPatch, own: Any
) -> None:
    """The get answers, or fails, without waiting for the fallback, which is not cancelled:
    a cancelled statement closes its connection and is logged as failed."""
    release = asyncio.Event()
    ended = _any_agent_read_held(monkeypatch, own, release)
    if isinstance(own, Exception):
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(hm._point_lookup(_MINE, _INPUT), 1)
    else:
        row = await asyncio.wait_for(hm._point_lookup(_MINE, _INPUT), 1)
        assert row.agent == "claude-code"
    assert ended == []
    release.set()
    for _ in range(3):
        await asyncio.sleep(0)
    assert ended == ["finished"]


@pytest.mark.asyncio
async def test_under_postgres_the_fallback_is_read_only_after_a_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    read = _reads(monkeypatch, {"claude-code": _row("claude-code"), "*": _row("mcp")})
    row = await hm._point_lookup(_MINE, _INPUT)
    assert row.agent == "claude-code" and read == ["claude-code"]

    read = _reads(monkeypatch, {"claude-code": None, "*": _row("mcp")})
    row = await hm._point_lookup(_MINE, _INPUT)
    assert row.agent == "mcp" and read == ["claude-code", "*"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identity",
    [
        _MINE,
        memory_repo.Identity(org="o", namespace="n", agent="*", user_id="-", session_id="-"),
    ],
)
async def test_a_read_without_a_fallback_sends_one_lookup(
    monkeypatch: pytest.MonkeyPatch, identity: Any
) -> None:
    """An exact read (`readable_version(exact=True)`) and a get under the `*` agent read
    one identity."""
    read = _reads(monkeypatch, {"claude-code": None, "*": None})
    await hm._point_lookup(identity, _INPUT, wide=identity.agent == "*")
    assert read == [identity.agent]


@pytest.mark.asyncio
async def test_the_lookups_read_no_usage_totals(monkeypatch: pytest.MonkeyPatch) -> None:
    """memory.get reads the totals of the row it serves, beside its other reads
    (`_with_usage_totals`), not one for each lookup that found a row."""
    asked: list[dict[str, Any]] = []

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        asked.append(kw)
        return _row("mcp") if identity.agent == "*" else None

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    row = await hm._point_lookup(_MINE, _INPUT)
    assert row.agent == "mcp"
    assert len(asked) == 2 and not any(kw.get("include_usage_totals") for kw in asked)
