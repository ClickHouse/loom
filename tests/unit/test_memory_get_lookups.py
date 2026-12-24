"""memory.get on ClickHouse reads the caller's own row and the same user's row under any agent
at once, and waits for the second only when the first is missing; under the Postgres
authority it reads the second only after the miss."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.app.handlers as hm
from server.core import ch, pg
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryGetInput

_INPUT = MemoryGetInput(org="o", namespace="n", agent="claude-code", memory_key="k")
_MINE = memory_repo.Identity(
    org="o", namespace="n", agent="claude-code", user_id="-", session_id="-"
)


def _row(agent: str) -> Any:
    return SimpleNamespace(agent=agent, user_id="-", memory_key="k")


async def _served_agent() -> str | None:
    """The agent of the row `_point_lookup` serves the caller; None for none."""
    row = await hm._point_lookup(_MINE, _INPUT)
    return None if row is None else row.agent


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
    assert (await _served_agent(), sorted(started)) == ("mcp", ["*", "claude-code"])


@pytest.mark.asyncio
async def test_both_lookups_read_the_callers_own_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The any-agent lookup runs in a task of its own and still reads with sequential
    consistency, as a get right after a set under another agent must see it."""
    sequential: dict[str, bool] = {}

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        sequential[identity.agent] = ch.sequential_reads_active()
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    with ch.own_write_reads():
        assert await _served_agent() is None
    assert sequential == {"claude-code": True, "*": True}


@pytest.mark.asyncio
async def test_the_own_row_wins_over_another_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    _reads(monkeypatch, {"claude-code": _row("claude-code"), "*": _row("mcp")})
    assert await _served_agent() == "claude-code"


@pytest.mark.asyncio
async def test_another_users_row_is_not_served(monkeypatch: pytest.MonkeyPatch) -> None:
    theirs = SimpleNamespace(agent="mcp", user_id="bob", memory_key="k")
    _reads(monkeypatch, {"claude-code": None, "*": theirs})
    assert await _served_agent() is None


@pytest.mark.asyncio
async def test_a_failed_any_agent_read_fails_only_a_get_whose_own_row_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    down = ConnectionError("clickhouse down")
    _reads(monkeypatch, {"claude-code": _row("claude-code"), "*": down})
    assert await _served_agent() == "claude-code"

    _reads(monkeypatch, {"claude-code": None, "*": down})
    with pytest.raises(ConnectionError):
        await _served_agent()


@pytest.mark.asyncio
async def test_a_failed_own_read_fails_the_get(monkeypatch: pytest.MonkeyPatch) -> None:
    """A get never answers with another agent's row when it could not read the caller's
    own."""
    _reads(monkeypatch, {"claude-code": ConnectionError("clickhouse down"), "*": _row("mcp")})
    with pytest.raises(ConnectionError):
        await _served_agent()


class _HeldAnyAgentRead:
    """`memory_repo.get_by_key` answering the own lookup with `own` (a row or an exception
    it raises) and the any-agent one only once `release` is set, then setting `finished`."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, own: Any) -> None:
        self.own = own
        self.release, self.finished = asyncio.Event(), asyncio.Event()
        monkeypatch.setattr(memory_repo, "get_by_key", self.get_by_key)

    async def get_by_key(self, identity: Any, key: str, **kw: Any) -> Any:
        if identity.agent == "*":
            await self.release.wait()
            self.finished.set()
            return _row("mcp")
        await asyncio.sleep(0)  # the any-agent read has started
        if isinstance(self.own, Exception):
            raise self.own
        return self.own

    async def finishes_once_released(self) -> bool:
        """Whether the any-agent read was still running, and then ran to its end."""
        running = not self.finished.is_set()
        self.release.set()
        await asyncio.wait_for(self.finished.wait(), 1)
        return running


@pytest.mark.asyncio
async def test_a_found_own_row_answers_without_waiting_for_the_any_agent_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fallback is not cancelled either: a cancelled statement closes its connection and
    is logged as failed."""
    held = _HeldAnyAgentRead(monkeypatch, _row("claude-code"))
    assert await asyncio.wait_for(_served_agent(), 1) == "claude-code"
    assert await held.finishes_once_released()


@pytest.mark.asyncio
async def test_a_failed_own_read_fails_without_waiting_for_the_any_agent_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _HeldAnyAgentRead(monkeypatch, ConnectionError("clickhouse down"))
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(_served_agent(), 1)
    assert await held.finishes_once_released()


@pytest.mark.asyncio
async def test_under_postgres_the_fallback_is_read_only_after_a_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    read = _reads(monkeypatch, {"claude-code": _row("claude-code"), "*": _row("mcp")})
    assert (await _served_agent(), read) == ("claude-code", ["claude-code"])

    read = _reads(monkeypatch, {"claude-code": None, "*": _row("mcp")})
    assert (await _served_agent(), read) == ("mcp", ["claude-code", "*"])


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
