"""A bot's use as the bots listing shows it (`server/identity/store/bot_use.py`): one
statement per org over the ordinary ledger's last day, which counts no row of a
namespace hidden from the reader nor of a collection it cannot read, nor a labelled call
the request is not served, before any sum, and counts a call's verdict row in the cost
but not as a request; a hidden list longer than
one form field is bound in several parameters; a ledger that cannot be read answers None,
and no bot reads nothing."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth.context import collections_where
from server.core import request_work
from server.core.ch_params import FIELD_BYTES
from server.core.event_source import ROW_LABELS
from server.core.principals import COLLECTION_PREFIX
from server.identity.store import bot_use
from server.observability.store import event_reads
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

COLLECTION = f"{COLLECTION_PREFIX}research"
EVERY_COLLECTION: dict[str, Any] = {"scope": "", "scope_params": {}}


def _readable(*collections: str) -> dict[str, Any]:
    scope, scope_params = collections_where(list(collections))
    return {"scope": scope, "scope_params": scope_params}


async def test_the_statement_cuts_the_hidden_namespaces_and_collections() -> None:
    ch = RecordingCH().on("FROM loom.agent_events", [{"bot": "b1", "requests": 3, "cost_usd": 0.5}])
    use = await bot_use.use_in_view(
        "acme", ["b1", "b2"], hidden=["vault"], **_readable(COLLECTION), ch=ch
    )
    assert use == {"b1": {"requests": 3, "cost_usd": 0.5}}
    [statement] = ch.statements("FROM loom.agent_events")
    assert "countIf(kind = 'request') AS requests" in statement.sql
    assert "namespace NOT IN {use_hidden:Array(String)}" in statement.sql
    assert "startsWith(namespace, {col_prefix:String})" in statement.sql
    assert "GROUP BY bot" in statement.sql and "LIMIT {n:UInt32}" in statement.sql
    # Outside a request no label is served, so no labelled row is counted.
    assert "sipHash64(row_labels) IN {ledger_labels:Array(UInt64)}" in statement.sql
    assert statement.params == {
        "col_prefix": COLLECTION_PREFIX,
        "col_readable": [COLLECTION],
        "org": "acme",
        "bots": ["b1", "b2"],
        "window_s": bot_use.WINDOW_S,
        "use_hidden": ["vault"],
        "ledger_labels": [],
        "n": 2,
    }


async def test_a_reader_of_every_collection_sends_no_collection_term() -> None:
    ch = RecordingCH().on("FROM loom.agent_events", [])
    assert await bot_use.use_in_view("acme", ["b1"], hidden=[], **EVERY_COLLECTION, ch=ch) == {}
    [statement] = ch.statements("FROM loom.agent_events")
    assert "col_prefix" not in statement.sql and "col_prefix" not in statement.params
    assert statement.params["use_hidden"] == []


async def test_a_hidden_list_past_one_form_field_is_bound_in_several_parameters() -> None:
    ch = RecordingCH().on("FROM loom.agent_events", [])
    hidden = [f"repo-{i:05d}-{'x' * 40}" for i in range(FIELD_BYTES // 40)]
    await bot_use.use_in_view("acme", ["b1"], hidden=hidden, **EVERY_COLLECTION, ch=ch)
    [statement] = ch.statements("FROM loom.agent_events")
    bound = [name for name in statement.params if name.startswith("use_hidden")]
    assert len(bound) > 1
    assert [ns for name in bound for ns in statement.params[name]] == hidden
    assert all(f"namespace NOT IN {{{name}:Array(String)}}" in statement.sql for name in bound)


async def test_no_bot_reads_nothing() -> None:
    ch = RecordingCH()
    assert await bot_use.use_in_view("acme", [], hidden=[], **EVERY_COLLECTION, ch=ch) == {}
    assert ch.calls == []


async def test_a_ledger_that_cannot_be_read_answers_none_and_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def fails(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("the ledger is away")

    ch = RecordingCH().on("FROM loom.agent_events", fails)
    with caplog.at_level("WARNING", logger=bot_use.__name__):
        unread = await bot_use.use_in_view("acme", ["b1"], hidden=[], **EVERY_COLLECTION, ch=ch)
        assert unread is None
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
        # An ask's deferred judge: its cost is the bot's spend, but it is no request.
        "INSERT INTO loom.agent_events (ts, org, namespace, agent, operation, kind, bot, "
        "upstream_cost_usd) VALUES (now64(3), 'acme', 'team', 'a', 'memory.ask.consistency', "
        "'verdict', 'b2', 0.5)",
    )
    use = await bot_use.use_in_view("acme", ["b1", "b2"], hidden=["vault"], **_readable(), ch=ch)
    assert use == {
        "b1": {"requests": 2, "cost_usd": 0.5},
        "b2": {"requests": 1, "cost_usd": 1.5},
    }


# What a call filed in `team` through a row held in its derived shadow carries.
LABELS = json.dumps({"row_labels": [{"namespace": "team~derived"}]}, sort_keys=True)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("served", [False, True], ids=["hidden", "served"])
async def test_a_labelled_call_counts_only_for_a_reader_its_row_is_served_to(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, served: bool
) -> None:
    """Fails when a bot's requests or cost count a call filed in a namespace the reader
    sees through a row the reader is not served: the ledger serves such a row's
    participation and cost only to a reader served its row. A reader served it counts it."""

    async def judge(org: str, labels: list[str], *, capped: bool) -> list[str]:
        return labels if served else []

    monkeypatch.setattr(event_reads, "_judge", judge)
    ch = KeptCH(
        tmp_path,
        ddl("agent_events"),
        ddl("agent_events_private"),
        *(
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, operation, kind, bot, "
            f"upstream_cost_usd, {ROW_LABELS}) VALUES (now64(3) - toIntervalSecond(60), "
            f"'acme', 'team', 'a', 'memory.get_by_id', 'request', 'b1', {cost}, '{labels}')"
            for cost, labels in (("0.25", ""), ("9", LABELS))
        ),
    )
    with request_work.bind(request_work.RequestWork()):
        use = await bot_use.use_in_view("acme", ["b1"], hidden=[], **_readable(), ch=ch)
    assert use == {
        "b1": {"requests": 2, "cost_usd": 9.25} if served else {"requests": 1, "cost_usd": 0.25}
    }
