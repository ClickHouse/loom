"""The memory.get op on ClickHouse reads the caller's own row and the same user's row under any
agent at once, and waits for the second only when the first is missing; under the Postgres
authority, for an in-process get and for `readable_version` it reads the second only after
the miss."""

from __future__ import annotations

import asyncio
import gc
from types import SimpleNamespace
from typing import Any

import pytest

import server.memory.app.handlers as hm
from server.core import ch, pg
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryGetInput, MemoryGetOutput

_INPUT = MemoryGetInput(org="o", namespace="n", agent="claude-code", memory_key="k")
_MINE = memory_repo.Identity(
    org="o", namespace="n", agent="claude-code", user_id="-", session_id="-"
)


def _row(agent: str) -> Any:
    return SimpleNamespace(agent=agent, user_id="-", memory_key="k")


async def _served_agent(input: MemoryGetInput = _INPUT) -> str | None:
    """The agent of the row memory.get's lookup serves the caller; None for none."""
    row = await hm._point_lookup(_MINE, input, beside=True)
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
        await asyncio.wait_for(both.wait(), 10)
        return _row("mcp") if identity.agent == "*" else None

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    served = await _served_agent()
    assert (served, sorted(started)) == ("mcp", ["*", "claude-code"])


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
        served = await _served_agent()
    assert served is None
    assert sequential == {"claude-code": True, "*": True}


@pytest.mark.asyncio
async def test_both_lookups_stay_in_the_callers_cut_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a miss the any-agent lookup is the get's own read, so ClickHouse stops it with the
    get when the caller cuts it (`ch.stops_when_cut`); a task outside the block would run on."""
    readonly: dict[str, Any] = {}

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        readonly[identity.agent] = ch.statement_settings("SELECT 1", cls="read").get("readonly")
        return None

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    with ch.stops_when_cut():
        served = await _served_agent()
    assert served is None
    assert readonly == {"claude-code": 2, "*": 2}


@pytest.mark.asyncio
async def test_a_get_cut_during_its_own_read_cancels_the_any_agent_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, cancelled = asyncio.Event(), []

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        if identity.agent == "*":
            started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(identity.agent)
            raise

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    get = asyncio.create_task(_served_agent())
    await asyncio.wait_for(started.wait(), 10)
    get.cancel()
    with pytest.raises(asyncio.CancelledError):
        await get
    await asyncio.sleep(0)  # the cancellation is delivered on the read's next step
    assert sorted(cancelled) == ["*", "claude-code"]


@pytest.mark.asyncio
async def test_the_own_row_wins_over_another_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    _reads(monkeypatch, {"claude-code": _row("claude-code"), "*": _row("mcp")})
    served = await _served_agent()
    assert served == "claude-code"


@pytest.mark.asyncio
async def test_another_users_row_is_not_served(monkeypatch: pytest.MonkeyPatch) -> None:
    theirs = SimpleNamespace(agent="mcp", user_id="bob", memory_key="k")
    _reads(monkeypatch, {"claude-code": None, "*": theirs})
    served = await _served_agent()
    assert served is None


@pytest.mark.asyncio
async def test_a_failed_any_agent_read_fails_only_a_get_whose_own_row_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    down = ConnectionError("clickhouse down")
    _reads(monkeypatch, {"claude-code": _row("claude-code"), "*": down})
    served = await _served_agent()
    assert served == "claude-code"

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

    def __init__(self, own: Any) -> None:
        self.own = own
        self.release, self.finished = asyncio.Event(), asyncio.Event()

    async def get_by_key(self, identity: Any, key: str, **kw: Any) -> Any:
        if identity.agent == "*":
            await self.release.wait()
            self.finished.set()
            return _row("mcp")
        await asyncio.sleep(0)  # the any-agent read has started
        if isinstance(self.own, Exception):
            raise self.own
        return self.own

    async def finish(self) -> None:
        """Release the any-agent read and wait until it has run to its end."""
        self.release.set()
        await asyncio.wait_for(self.finished.wait(), 10)


@pytest.mark.asyncio
async def test_a_found_own_row_answers_without_waiting_for_the_any_agent_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fallback is not cancelled either: a cancelled statement closes its connection and
    is logged as failed."""
    held = _HeldAnyAgentRead(_row("claude-code"))
    monkeypatch.setattr(memory_repo, "get_by_key", held.get_by_key)
    served = await asyncio.wait_for(_served_agent(), 10)
    assert served == "claude-code"
    assert not held.finished.is_set()
    await held.finish()


@pytest.mark.asyncio
async def test_a_failed_own_read_fails_without_waiting_for_the_any_agent_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _HeldAnyAgentRead(ConnectionError("clickhouse down"))
    monkeypatch.setattr(memory_repo, "get_by_key", held.get_by_key)
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(_served_agent(), 10)
    assert not held.finished.is_set()
    await held.finish()


@pytest.mark.asyncio
async def test_an_any_agent_read_that_fails_after_the_answer_leaves_no_unretrieved_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The leftover's error is taken when it ends (`retrieve_task`), not reported as an
    exception nobody retrieved."""
    release = asyncio.Event()

    async def get_by_key(identity: Any, key: str, **kw: Any) -> Any:
        if identity.agent == "*":
            await release.wait()
            raise ConnectionError("the any-agent read failed")
        await asyncio.sleep(0)  # the any-agent read has started
        return _row("claude-code")

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    unretrieved: list[dict[str, Any]] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    gc.collect()  # what earlier tests left is reported before the handler is set
    loop.set_exception_handler(lambda _, context: unretrieved.append(context))
    try:
        served = await _served_agent()
        [leftover] = [
            t for t in asyncio.all_tasks() if t.get_name() == "memory.get any-agent lookup"
        ]
        release.set()
        await asyncio.wait([leftover])  # its done callbacks, `retrieve_task` first, have run
        del leftover
        gc.collect()  # a task whose error nobody retrieved reports it when collected
    finally:
        loop.set_exception_handler(previous)
    assert served == "claude-code"
    assert not [c for c in unretrieved if "the any-agent read failed" in str(c.get("exception"))]


@pytest.mark.asyncio
async def test_under_postgres_the_fallback_is_read_only_after_a_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    read = _reads(monkeypatch, {"claude-code": _row("claude-code"), "*": _row("mcp")})
    served = await _served_agent()
    assert (served, read) == ("claude-code", ["claude-code"])

    read = _reads(monkeypatch, {"claude-code": None, "*": _row("mcp")})
    served = await _served_agent()
    assert (served, read) == ("mcp", ["claude-code", "*"])


@pytest.mark.asyncio
async def test_only_the_op_reads_the_fallback_beside_the_own_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler that reads a row in process, such as a procedure's read-modify-write or
    `memory.profile`, keeps the order of a lookup after a miss."""
    besides: list[bool] = []

    async def get(input: MemoryGetInput, *, beside: bool = False) -> MemoryGetOutput:
        besides.append(beside)
        return MemoryGetOutput(found=True, unchanged=True)

    monkeypatch.setattr(hm, "_handle_memory_get", get)
    await hm.handle_memory_get(_INPUT)
    await hm.handle_memory_get_op(_INPUT)
    assert besides == [False, True]


@pytest.mark.asyncio
async def test_readable_version_reads_the_fallback_only_after_a_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its callers bound the reads they run at once and wait for each
    (`report_refs.READS_AT_ONCE`), which a read left running would break."""
    own = SimpleNamespace(
        agent="claude-code",
        user_id="-",
        session_id="-",
        memory_key="k",
        version=3,
        value="v",
        status="active",
        requires_review=False,
        source_trace="",
    )
    read = _reads(monkeypatch, {"claude-code": own, "*": _row("mcp")})
    readable = await hm.readable_version(_INPUT)
    assert readable is not None and readable.version == 3
    assert read == ["claude-code"]

    read = _reads(monkeypatch, {"claude-code": None, "*": None})
    assert await hm.readable_version(_INPUT) is None
    assert read == ["claude-code", "*"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identity", "wide"),
    [
        (_MINE, False),
        (
            memory_repo.Identity(org="o", namespace="n", agent="*", user_id="-", session_id="-"),
            True,
        ),
    ],
    ids=["exact", "any_agent"],
)
async def test_a_read_without_a_fallback_sends_one_lookup(
    monkeypatch: pytest.MonkeyPatch, identity: Any, wide: bool
) -> None:
    """An exact read (`readable_version(exact=True)`) and a get under the `*` agent read
    one identity."""
    read = _reads(monkeypatch, {"claude-code": None, "*": None})
    await hm._point_lookup(identity, _INPUT, wide=wide, beside=True)
    assert read == [identity.agent]
