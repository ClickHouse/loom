"""A bot's use as the bots listing shows it (`server/identity/store/bot_use.py`): one
statement per org over the ordinary ledger's last day, which counts no row of a
namespace hidden from the reader nor of a collection it cannot read, before any sum; a
ledger that cannot be read answers None, and no bot reads nothing."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.principals import COLLECTION_PREFIX
from server.identity.store import bot_use
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

COLLECTION = f"{COLLECTION_PREFIX}research"


async def test_the_statement_cuts_the_hidden_namespaces_and_collections() -> None:
    ch = RecordingCH().on("FROM loom.agent_events", [{"bot": "b1", "requests": 3, "cost_usd": 0.5}])
    use = await bot_use.use_in_view(
        "acme", ["b1", "b2"], hidden=["vault"], readable=[COLLECTION], ch=ch
    )
    assert use == {"b1": {"requests": 3, "cost_usd": 0.5}}
    [statement] = ch.statements("FROM loom.agent_events")
    assert "NOT has({use_hidden:Array(String)}, namespace)" in statement.sql
    assert "startsWith(namespace, {col_prefix:String})" in statement.sql
    assert "GROUP BY bot" in statement.sql and "LIMIT {n:UInt32}" in statement.sql
    assert statement.params == {
        "org": "acme",
        "bots": ["b1", "b2"],
        "window_s": bot_use.WINDOW_S,
        "use_hidden": ["vault"],
        "n": 2,
        "col_prefix": COLLECTION_PREFIX,
        "col_readable": [COLLECTION],
    }


async def test_a_reader_of_every_collection_sends_no_collection_term() -> None:
    ch = RecordingCH().on("FROM loom.agent_events", [])
    assert await bot_use.use_in_view("acme", ["b1"], hidden=[], readable=None, ch=ch) == {}
    [statement] = ch.statements("FROM loom.agent_events")
    assert "col_prefix" not in statement.sql and "col_prefix" not in statement.params
    assert statement.params["use_hidden"] == []


async def test_no_bot_reads_nothing() -> None:
    ch = RecordingCH()
    assert await bot_use.use_in_view("acme", [], hidden=[], readable=None, ch=ch) == {}
    assert ch.calls == []


async def test_a_ledger_that_cannot_be_read_answers_none_and_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fails(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("the ledger is away")

    ch = RecordingCH().on("FROM loom.agent_events", fails)
    with caplog.at_level("WARNING", logger=bot_use.__name__):
        assert await bot_use.use_in_view("acme", ["b1"], hidden=[], readable=None, ch=ch) is None
    assert "ConnectionError" in caplog.text and "the ledger is away" not in caplog.text


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_use_counts_only_the_rows_the_reader_sees(tmp_path: Any) -> None:
    rows = [
        # (namespace, bot, cost, seconds ago)
        ("team", "b1", "0.25", 60),
        ("team", "b1", "0.25", 120),
        ("vault", "b1", "9", 60),
        (COLLECTION, "b1", "9", 60),
        ("team", "b1", "9", 2 * bot_use.WINDOW_S),
        ("team", "b2", "1", 60),
        ("team", "b3", "1", 60),
    ]
    ch = KeptCH(
        tmp_path,
        ddl("agent_events"),
        *(
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, operation, kind, bot, "
            f"upstream_cost_usd) VALUES (now64(3) - toIntervalSecond({ago}), 'acme', '{ns}', "
            f"'a', 'memory.get', 'request', '{bot}', {cost})"
            for ns, bot, cost, ago in rows
        ),
        "INSERT INTO loom.agent_events (ts, org, namespace, agent, operation, kind, bot) "
        "VALUES (now64(3), 'globex', 'team', 'a', 'memory.get', 'request', 'b1')",
    )
    use = await bot_use.use_in_view("acme", ["b1", "b2"], hidden=["vault"], readable=[], ch=ch)
    assert use == {
        "b1": {"requests": 2, "cost_usd": 0.5},
        "b2": {"requests": 1, "cost_usd": 1.0},
    }
