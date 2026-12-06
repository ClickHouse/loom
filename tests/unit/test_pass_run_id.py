"""The id of a curator pass's run row: its shape in Python (`is_pass_run_id`), the same
shape in the SQL predicate that keeps pass rows out of the reads that count an agent's
work (`NOT_A_PASS`), and those reads run on clickhouse-local against the real
`loom.agent_runs`."""

from __future__ import annotations

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.tasks.domain.session_runs import is_pass_run_id, session_run_id
from server.tasks.store import runs as runs_store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

PASS = "cur-1234567890"
# Ids that are not a pass's, each one edit away from the shape or a server-made id.
NOT_PASSES = [
    "cur-123",
    "cur-12345678901",
    "CUR-1234567890",
    "cur-123456789",
    "cur-123456789a",
    "cur-" + "\u0663" * 10,  # ten Arabic-Indic digits, which `\d` takes
    "cur_1234567890",
    "xcur-1234567890",
    " " + PASS,
    PASS + " ",
    PASS + "\n",
    session_run_id("o", "sa:a", "s"),
    "r-of-an-agent",
    "",
]


def test_the_pass_id_shape_is_exact() -> None:
    """`cur-` and ten digits, nothing else. A looser shape would refuse an agent's own
    run id (`cur-123`), and a shape that took a session's id would refuse a caller's
    `run.complete` and `run.grade` on its MCP session's run."""
    assert is_pass_run_id(PASS)
    assert is_pass_run_id("cur-0000000000")
    assert [v for v in NOT_PASSES if is_pass_run_id(v)] == []


@needs_clickhouse
def test_the_predicate_drops_the_ids_is_pass_run_id_accepts() -> None:
    """`NOT_A_PASS` and `is_pass_run_id` are one rule in two engines: an id the handlers
    refuse and the reads keep, or the reverse, is a pass a caller can grade or an
    agent's run no report counts."""
    values = [PASS, *NOT_PASSES]
    (row,) = run(
        [],
        "SELECT arrayMap(run_id -> NOT ("
        + runs_store.NOT_A_PASS
        + "), {values:Array(String)}) AS dropped",
        {"values": values},
    )
    dropped = [bool(d) for d in row["dropped"]]
    assert dropped == [is_pass_run_id(v) for v in values]
    assert dropped[0] and not any(dropped[1:])


def _run_row(run_id: str, started_at: str) -> str:
    return (
        "INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status,"
        f" started_at, version) VALUES ('o', 'n', 'a', '{run_id}', 'g', 'completed',"
        f" '{started_at}', 1)"
    )


def _ledger() -> LocalCH:
    """A namespace with an agent's closed run and a newer curator pass."""
    return LocalCH(
        ddl("agent_runs"),
        _run_row("r-of-an-agent", "2026-01-01 00:00:00.000"),
        _run_row(PASS, "2026-01-02 00:00:00.000"),
    )


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_tally_counts_no_pass() -> None:
    """A pass counted here is a run `namespace.inventory` reports that no agent made,
    dated by the pass's start."""
    count, latest = await runs_store.run_tally(_ledger(), "o", "n", scope=WHOLE_NAMESPACE)
    assert count == 1
    assert str(latest).startswith("2026-01-01")


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_newest_run_heads_hold_no_pass() -> None:
    heads = await runs_store.recent_run_heads(_ledger(), "o", "n", where=[], params={}, limit=10)
    assert [h["run_id"] for h in heads] == ["r-of-an-agent"]


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_ungraded_page_holds_no_pass_and_the_plain_page_serves_it() -> None:
    """The predicate is on the ungraded filter only: `run.list` without it still serves
    a pass to whoever may read the namespace's runs."""
    ch = _ledger()
    ungraded = ["grade = ''", runs_store.NOT_A_PASS]

    async def page(where: list[str]) -> list[str]:
        rows = await runs_store.list_runs(
            ch, "o", "n", where=where, params={}, limit=10, offset=0, order_by="started_desc"
        )
        return [str(r["run_id"]) for r in rows]

    assert await page(ungraded) == ["r-of-an-agent"]
    assert await runs_store.count_runs(ch, "o", "n", where=ungraded, params={}) == 1
    assert await page([]) == [PASS, "r-of-an-agent"]
