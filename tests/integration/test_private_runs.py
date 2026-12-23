"""What a run that used a person's private note leaves behind: the run's row, its reflection
and every ledger of the team name the team's memories alone, the note's credit is filed in
the person's own namespace, and only that person reads on the run what they reported of it.

The real operations, gates and handlers, served in this process (`_in_process.served`). Runs
under both authorities (the `integration-postgres` job names the file). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core import instances
from server.core.ch import get_client
from server.memory.app import read_batch
from server.memory.store import private_notes as store
from server.memory.store import usage
from tests.integration import _in_process
from tests.integration.test_private_notes import HOME, TEAM, _Team
from tests.integration.test_private_notes import team as team  # the fixture
from tests.integration.test_private_reads import RULE, _noted, _rule

RULE_KEY, NOTE_KEY = "retry-limit", "my-note-on-retries"
# The team's memory, Ann's note, and a key nobody holds.
KEYS = [RULE_KEY, NOTE_KEY, "no-such-key"]
RUN = "run-with-a-note"


async def _begin(team: _Team, who: str = "ann", run_id: str = RUN) -> None:
    told = {"recalled_keys": KEYS}
    await team.ok(
        who, "run.begin", agent="helper", goal="Raise the limit", run_id=run_id, metadata=told
    )


async def _complete(team: _Team, who: str = "ann", run_id: str = RUN, **more: Any) -> Any:
    """Close the run with a report that names `KEYS` in every field that takes a key."""
    report = {
        "memories_used": KEYS,
        "used_versions": [7, 8, 9],
        "memories_delivered": KEYS,
        "recalled_keys": KEYS,
        "metadata": {"recalled_keys": KEYS},
        "reflection": {"lessons": ["Read the limit first"], "evidence": KEYS},
    }
    return await team.ok(who, "run.complete", run_id=run_id, status="completed", **report | more)


async def _naming(team: _Team, note: dict[str, Any], namespace: str) -> set[str]:
    """The tables with a row in `namespace` that holds the note's key or id, once every
    write landed."""
    # In a task of its own: it tags the statements of its context as the server's.
    await asyncio.create_task(read_batch._send_queued())
    await usage.drain()
    tables = (await team.held(namespace)).keys() - {"memory_current"}
    rows = await get_client().query_all(
        " UNION ALL ".join(
            f"SELECT '{t}' AS t, countIf(multiSearchAny(formatRow('JSONEachRow', *),"
            f" {{names:Array(String)}})) AS n FROM loom.{t}"
            f" WHERE org = {{org:String}} AND namespace = {{ns:String}}"
            for t in tables
        ),
        params={"org": team.org, "ns": namespace, "names": [NOTE_KEY, note["memory_id"]]},
    )
    return {str(r["t"]) for r in rows if r["n"]}


async def _runs(team: _Team, who: str) -> list[dict[str, Any]]:
    """The run as `run.get` and as `run.list` answer it to `who`."""
    got = await team.ok(who, "run.get", run_id=RUN)
    listed = await team.ok(who, "run.list")
    return [got["run"], next(r for r in listed["runs"] if r["run_id"] == RUN)]


async def test_run_row_names_team_keys_only(team: _Team, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _migration: True)
    await _rule(team)
    note = await _noted(team, memory_key=NOTE_KEY)
    await _begin(team)
    await team.ok("ann", "search.query", query=RULE, namespace_scope="this")
    for asked in ({"query": RULE}, {"mode": "startup"}):
        pack = await team.ok("ann", "context.pack", agent="helper", **asked)
        assert NOTE_KEY in pack["sections"]["private_notes"]
    out = await _complete(team)
    assert (out["used_applied"], out["private_used"], out["undelivered"]) == (1, 1, 0)

    got = await team.ok("bob", "run.get", run_id=RUN)
    assert got["run"]["memories_used"] == got["recalled_keys"] == [RULE_KEY]
    assert (got["run"]["used_versions"], got["run"]["metadata"]["recalled_keys"]) == (
        ["7"],
        [RULE_KEY],
    )
    lesson = await team.ok("bob", "memory.get", agent="helper", memory_key=out["reflection_key"])
    assert lesson["value"]["evidence"] == [RULE_KEY]

    assert await _naming(team, note, TEAM) == set()
    # The same check finds the note, its receipts and its credit where they are.
    assert {"memory", "read_receipts", "memory_usage_events"} <= await _naming(team, note, HOME)


async def test_only_the_owner_sees_the_signal_by_key(team: _Team) -> None:
    await _rule(team)
    note = await _noted(team, memory_key=NOTE_KEY)
    for run_id in (RUN, "run-of-bob"):
        await _begin(team, "ann" if run_id == RUN else "bob", run_id)
    await _complete(team, "bob", "run-of-bob", memories_used=[RULE_KEY], used_versions=[])
    said = await _complete(
        team, memories_used=[RULE_KEY], used_versions=[], memories_misled=[NOTE_KEY]
    )
    assert (said["misled_applied"], said["harm_applied"]) == (0, 0) and "private_used" not in said
    await _naming(team, note, HOME)  # the labels have landed

    for run in await _runs(team, "bob"):
        assert "private_signals" not in run and run["misled"] == []
    for run in await _runs(team, "ann"):
        (signal,) = run["private_signals"]
        assert (signal["memory_key"], signal["signal"]) == (NOTE_KEY, "misled") and signal["at"]
        assert run["misled"] == []
    listed = await team.ok("ann", "run.list", fields=["status"])
    assert all(run.keys() == {"run_id", "status"} for run in listed["runs"])
    assert "private_signals" not in (await team.ok("ann", "run.get", run_id="run-of-bob"))["run"]


async def test_key_in_both_is_the_teams(team: _Team) -> None:
    await _rule(team)
    await _noted(team, memory_key=RULE_KEY)
    await _begin(team)
    out = await _complete(team)
    assert out["used_applied"] == 1 and "private_used" not in out
    # A deleted memory's key is still the team's.
    await team.ok("bob", "memory.delete", agent="helper", memory_key=RULE_KEY)
    await _begin(team, run_id="run-after")
    out = await _complete(team, run_id="run-after")
    assert "private_used" not in out
    got = await team.ok("bob", "run.get", run_id="run-after")
    assert got["recalled_keys"] == [RULE_KEY]


async def test_a_key_that_may_be_private_is_left_out(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While Ann's home cannot be read, her report lands without the note's key, and says
    so to her."""
    await _rule(team)
    note = await _noted(team, memory_key=NOTE_KEY)
    await _begin(team)
    read = store.keys_held

    async def at_home_fails(org: str, namespace: str, keys: list[str]) -> set[str]:
        if namespace == HOME:
            raise ConnectionError("no answer")
        return await read(org, namespace, keys)

    monkeypatch.setattr(store, "keys_held", at_home_fails)
    out = await _complete(team)
    assert out["used_applied"] == 1 and "private_used" not in out
    assert any("private_notes_unread" in note for note in out["degraded"])
    await _in_process.drain()
    assert await _naming(team, note, TEAM) == set()
