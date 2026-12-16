"""The ready-session scan takes the sessions with the fewest pending observations first,
run on clickhouse-local: a session that writes faster than a pass distils never holds
every slot, so a finished short session is not left waiting behind it."""

from __future__ import annotations

from typing import Any

import pytest

from server.llm import customer
from server.memory.workers import observe_extract
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


class _LocalCH:
    def __init__(self, *setup: str) -> None:
        self.setup = list(setup)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        return run(self.setup, sql, params)


def _observations(session: str, n: int, at: str) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        "memory_key, memory_type, tags, created_at) SELECT 'o', 'ns', 'a', '-', "
        f"'{session}', generateUUIDv4(), concat('obs:{session}:', toString(number)), "
        f"'episodic', ['observation', 'crystallize:ready'], {at} FROM numbers({n})"
    )


@pytest.mark.asyncio
async def test_a_short_finished_session_goes_before_one_still_writing(monkeypatch) -> None:
    async def no_switched_off_orgs() -> set[str]:
        return set()

    monkeypatch.setattr(customer, "switched_off_orgs", no_switched_off_orgs)
    ch = _LocalCH(
        ddl("memory"),
        _observations("busy", 50, "now()"),
        _observations("quiet", 3, "now() - INTERVAL 1 DAY"),
    )
    cfg = observe_extract.ObserveExtractConfig(max_sessions_per_pass=1)
    got = await observe_extract.find_ready_sessions(cfg, ch=ch, refused=[])
    assert [s["session_id"] for s in got] == ["quiet"]
