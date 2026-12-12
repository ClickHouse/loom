"""The statements of session search (server.knowledge.store.session_lexical)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from server.knowledge.domain.session_reach import NamespaceReach, Reach
from server.knowledge.store import session_lexical as S
from tests.unit.session_reach_fakes import everyone


class Recorder:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any):
        self.calls.append((" ".join(sql.split()), dict(params or {}), kw))
        return self.rows


def _filter(**kw: Any) -> S.TurnFilter:
    return S.TurnFilter(org="o", namespaces=["ns"], reach=everyone("ns"), **kw)


def _select_list(sql: str) -> str:
    return sql.split("SELECT ", 1)[1].split(" FROM ", 1)[0]


async def test_the_ranking_narrows_through_the_text_index_and_returns_keys_only() -> None:
    ch = Recorder()
    scoring = S.Scoring(tokens=["econnreset"], idfs=[4.2], avgdl=0.4)
    await S.rank_conversations(
        _filter(narrow="any", narrow_tokens=["econnreset"], named_session=True),
        scoring,
        window=42,
        order="relevance",
        ch=ch,
    )
    [(sql, params, kw)] = ch.calls
    assert "hasAnyTokens(lowerUTF8(content), {narrow:Array(String)})" in sql
    assert "role IN ('user', 'assistant')" in sql and "tombstoned_at IS NULL" in sql
    assert "thread_id NOT IN ('', '-')" in sql
    assert "ORDER BY lexical DESC, ts DESC" in sql
    assert "LIMIT 1 BY namespace, thread_id, msg_id, h LIMIT {window:UInt32}" in sql
    # keys and the score, never the text: the page reads that for its own turns
    assert " content," not in _select_list(sql) and "content AS" not in sql
    assert params["narrow"] == ["econnreset"] and params["window"] == 42
    assert (params["toks"], params["idfs"]) == (["econnreset"], [4.2])
    assert params["avgdl"] == 1.0  # a corpus of short turns never divides by less than 1
    assert kw == {"settings": {"query_plan_direct_read_from_text_index": 0}}


async def test_the_ranking_without_statistics_lists_the_newest_unscored() -> None:
    ch = Recorder()
    await S.rank_conversations(_filter(), None, window=10, order="recent", ch=ch)
    [(sql, params, kw)] = ch.calls
    assert "toFloat32(0) AS lexical" in sql and "ORDER BY ts DESC" in sql
    assert "splitByNonAlpha" not in sql and "toks" not in params
    assert kw == {}


async def test_a_phrase_needs_all_its_tokens_and_its_pattern() -> None:
    ch = Recorder()
    f = _filter(phrase_tokens=["connection", "reset"], phrase_re=r"\bconnection\s+reset\b")
    await S.rank_conversations(f, None, window=10, order="recent", ch=ch)
    sql, params, _ = ch.calls[0]
    assert "hasAllTokens(lowerUTF8(content), {ptoks:Array(String)})" in sql
    assert "match(lowerUTF8(content), {pre:String})" in sql
    assert params["ptoks"] == ["connection", "reset"]
    # the partition count reads the index alone: no pattern, no floor
    await S.candidate_partitions(replace(f, partition_floor="202611"), ch=ch)
    sql, params, kw = ch.calls[1]
    assert "hasAllTokens(lowerUTF8(content)" in sql and "match(" not in sql
    assert "_partition_id >=" not in sql and "pfloor" not in params
    assert "GROUP BY p ORDER BY p DESC" in sql
    assert kw == {"settings": {"query_plan_direct_read_from_text_index": 1}}


async def test_the_filters_bind_their_values() -> None:
    ch = Recorder()
    since = datetime(2026, 11, 1, tzinfo=UTC)
    until = datetime(2026, 11, 30, 23, 59, 59, 999000, tzinfo=timezone(timedelta(hours=2)))
    f = _filter(
        since=since,
        until=until,
        agent="bot",
        thread_id="t-1",
        role="user",
        run_id="r",
        user_id="u",
        saved_only=True,
        partition_floor="202611",
    )
    await S.rank_conversations(f, None, window=10, order="recent", ch=ch)
    sql, params, _ = ch.calls[0]
    assert "ts >= {since:DateTime64(3, 'UTC')}" in sql
    assert "ts <= {until:DateTime64(3, 'UTC')}" in sql
    # milliseconds kept, in UTC: the driver would cut a datetime to the second
    assert (params["since"], params["until"]) == (
        "2026-11-01 00:00:00.000",
        "2026-11-30 21:59:59.999",
    )
    for column, value in [
        ("agent", "bot"),
        ("thread_id", "t-1"),
        ("role", "user"),
        ("run_id", "r"),
        ("user_id", "u"),
    ]:
        assert f"{column} = {{eq_{column}:String}}" in sql and params[f"eq_{column}"] == value
    assert "is_saved" in sql and "_partition_id >= {pfloor:String}" in sql


async def test_mine_reads_only_the_callers_writers() -> None:
    ch = Recorder()
    reach = Reach(
        me="human:me@x",
        mine=("human:me@x",),
        by_ns={
            "ns": NamespaceReach(
                "ns", everyone=True, own=False, recording=True, not_before_s=0, owner_email=""
            )
        },
    )
    await S.rank_conversations(
        S.TurnFilter(org="o", namespaces=["ns"], reach=reach, mine=True),
        None,
        window=10,
        order="recent",
        ch=ch,
    )
    sql, params, _ = ch.calls[0]
    assert "writer IN {reach_writers:Array(String)} AND writer != ''" in sql
    assert (params["reach_everyone"], params["reach_mine_ns"]) == ([], ["ns"])
    assert params["reach_writers"] == ["human:me@x"]


async def test_turn_numbers_read_the_page_sessions_once() -> None:
    ch = Recorder()
    assert await S.conversation_turn_numbers("o", [], ch=ch) == [] and ch.calls == []
    keys = [("ns", "t", "m2"), ("ns", "t", "m1"), ("ns", "t", "m1")]
    await S.conversation_turn_numbers("o", keys, ch=ch)
    sql, params, _ = ch.calls[0]
    assert params["pairs"] == [("ns", "t")]
    assert params["keys"] == [("ns", "t", "m1"), ("ns", "t", "m2")]
    # deleted turns are numbered, only live ones served
    assert "countIf(tombstoned_at IS NULL) > 0 AS live" in sql and sql.endswith("AND live")
    assert "ORDER BY first_ts, msg_id, h" in sql


async def test_thread_titles_key_by_namespace_and_thread() -> None:
    ch = Recorder([{"namespace": "ns", "thread_id": "t", "title": "Deploy"}])
    assert await S.thread_titles("o", [], ch=ch) == {}
    assert await S.thread_titles("o", [("ns", "t"), ("ns", "t")], ch=ch) == {("ns", "t"): "Deploy"}
    assert ch.calls[0][1]["pairs"] == [("ns", "t")]


@pytest.mark.parametrize("term", ["hasAnyTokens", "hasAllTokens", "match"])
def test_every_index_predicate_spells_the_indexed_expression(term: str) -> None:
    params: dict[str, Any] = {}
    terms = S.where(
        _filter(
            narrow="all" if term == "hasAllTokens" else "any",
            narrow_tokens=["a"],
            phrase_re="a" if term == "match" else "",
        ),
        params,
    )
    assert any(t.startswith(f"{term}(lowerUTF8(content),") for t in terms)
