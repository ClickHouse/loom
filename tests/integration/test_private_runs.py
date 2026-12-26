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
from server.memory.app import private_notes, read_batch
from server.memory.store import private_notes as store
from server.memory.store import usage, usage_credit
from server.tasks.app import run as run_ops
from tests.integration import _in_process
from tests.integration.test_private_notes import HOME, TEAM, _Team
from tests.integration.test_private_notes import team as team  # the fixture
from tests.integration.test_private_reads import RULE, _noted, _rule, _served
from tests.integration.test_private_reads import unhurried as unhurried  # the fixture

pytestmark = pytest.mark.usefixtures("unhurried")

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
    """The tables with a row in `namespace` that holds the note's key or id."""
    return await tables_holding(team, namespace, NOTE_KEY, note["memory_id"])


async def tables_holding(team: _Team, namespace: str, *texts: str) -> set[str]:
    """The tables with a row in `namespace` that holds one of `texts` in any column, in any
    case, once every write landed."""
    # In a task of its own: it tags the statements of its context as the server's.
    await asyncio.create_task(read_batch._send_queued())
    await usage.drain()
    tables = (await team.held(namespace)).keys() - {"memory_current"}
    rows = await get_client().query_all(
        " UNION ALL ".join(
            f"SELECT '{t}' AS t, countIf(multiSearchAnyCaseInsensitive(formatRow('JSONEachRow', *),"
            f" {{texts:Array(String)}})) AS n FROM loom.{t}"
            f" WHERE org = {{org:String}} AND namespace = {{ns:String}}"
            for t in tables
        ),
        params={"org": team.org, "ns": namespace, "texts": list(texts)},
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


async def test_only_the_owner_sees_the_signal_by_key(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _rule(team)
    await _noted(team, memory_key=NOTE_KEY)
    for run_id in (RUN, "run-of-bob"):
        await _begin(team, "ann" if run_id == RUN else "bob", run_id)
    await _complete(team, "bob", "run-of-bob", memories_used=[RULE_KEY], used_versions=[])
    said = await _complete(
        team, memories_used=[RULE_KEY], used_versions=[], memories_misled=[NOTE_KEY]
    )
    assert (said["misled_applied"], said["harm_applied"]) == (0, 0) and "private_used" not in said

    served = _served(monkeypatch)
    for run in await _runs(team, "bob"):
        assert "private_signals" not in run and run["misled"] == []
    for run in await _runs(team, "ann"):
        (signal,) = run["private_signals"]
        assert (signal["memory_key"], signal["signal"]) == (NOTE_KEY, "misled") and signal["at"]
        assert run["misled"] == []
    # Two answers each: a run that read Ann's has read her home.
    assert [HOME in namespaces for namespaces in served] == [False, False, True, True]
    listed = await team.ok("ann", "run.list", fields=["status"])
    assert all(run.keys() == {"run_id", "status"} for run in listed["runs"])
    assert "private_signals" not in (await team.ok("ann", "run.get", run_id="run-of-bob"))["run"]


async def test_a_report_sent_again_counts_a_note_once(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The labels have landed when the call answers, also from a store that takes longer
    than a private read may."""
    note = await _noted(team, memory_key=NOTE_KEY)
    await _begin(team)
    read = usage_credit.reported_kinds

    async def slowly(*args: Any, **more: Any) -> dict[str, set[str]]:
        await asyncio.sleep(1.0)
        return await read(*args, **more)

    assert private_notes.beside.__kwdefaults__
    monkeypatch.setitem(private_notes.beside.__kwdefaults__, "seconds", 1.0)
    monkeypatch.setattr(usage_credit, "reported_kinds", slowly)
    assert (await _complete(team))["private_used"] == 1
    assert "private_used" not in await _complete(team)
    await usage.drain()
    row = await get_client().query_one(
        "SELECT sum(event_count) AS n FROM loom.memory_usage_events WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_id = {id:UUID} AND event_type = 'used'",
        params={"org": team.org, "ns": HOME, "id": note["memory_id"]},
    )
    assert row is not None and int(row["n"]) == 1


async def test_labels_the_store_refused_are_told_and_land_later(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed insert keeps the note's labels in the process: the answer counts the note and
    says they are pending, and they land without the report being sent again."""
    await _noted(team, memory_key=NOTE_KEY)
    await _begin(team)
    ch = get_client()
    insert = ch.insert

    async def refused(table: str, *args: Any, **more: Any) -> Any:
        if table == "loom.memory_usage_events":
            raise ConnectionError("no answer")
        return await insert(table, *args, **more)

    with monkeypatch.context() as down:
        down.setattr(ch, "insert", refused)
        out = await _complete(team)
    assert out["private_used"] == 1
    assert "run.complete: private_labels_pending" in out["degraded"]
    assert not any("private_notes_unread" in told for told in out["degraded"])

    await usage.drain()
    for run in await _runs(team, "ann"):
        assert [(s["memory_key"], s["signal"]) for s in run["private_signals"]] == [
            (NOTE_KEY, "used")
        ]
    assert "private_used" not in await _complete(team)


async def test_a_report_cut_with_labels_unsent_is_not_to_be_sent_again(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound passes while the store takes a label it then refuses: the process holds the
    label, so the answer says that it is pending beside what was cut."""
    await _noted(team, memory_key=NOTE_KEY)
    await _begin(team)
    ch = get_client()
    insert = ch.insert

    async def refused_late(table: str, *args: Any, **more: Any) -> Any:
        if table == "loom.memory_usage_events":
            await asyncio.sleep(2.5)
            raise ConnectionError("no answer")
        return await insert(table, *args, **more)

    with monkeypatch.context() as down:
        down.setattr(ch, "insert", refused_late)
        down.setattr(usage, "_USAGE_BUFFER_MAX", 1)
        down.setattr(run_ops, "_PRIVATE_WRITE_S", 2.0)
        out = await _complete(team)
    assert "run.complete: private_labels_pending" in out["degraded"]
    assert any("private_notes_unread" in told for told in out["degraded"])
    # The flush loop may have taken the label to the refusing store once more: the first
    # wait then ends with the label held again, and the second lands it.
    assert await usage.labels_landed(10) or await usage.labels_landed(10)
    assert "private_used" not in await _complete(team)


async def test_a_retraction_takes_the_credit_of_the_callers_notes_too(team: _Team) -> None:
    await _rule(team)
    await _noted(team, memory_key=NOTE_KEY)
    await _begin(team)
    await _complete(team)
    # Bob runs the namespace: he reaches every label there, and none of Ann's home.
    for who, dry_run, notes in (("bob", True, None), ("ann", True, 1), ("ann", False, 1)):
        back = await team.ok(who, "run.retract_credit", run_id=RUN, dry_run=dry_run)
        assert (back["used_retracted"], back.get("private_retracted")) == (1, notes)
    for run in await _runs(team, "ann"):
        assert "private_signals" not in run
    again = await team.ok("ann", "run.retract_credit", run_id=RUN)
    assert again["used_retracted"] == 0 and "private_retracted" not in again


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
