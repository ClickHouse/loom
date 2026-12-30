"""memory.recall — the raw turns, by text and by time."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth.context import current_auth
from server.core.cursors import decode_cursor
from server.identity.domain.read_scope import ReadFilters, read_filters_bound
from server.knowledge.app import bm25 as kb
from server.knowledge.app import evidence_recall
from server.knowledge.store import session_lexical
from server.memory.api.models_temporal import MemoryRecallInput
from server.memory.app import ask_when_evidence as awe
from server.memory.app import recall as h
from server.memory.domain import recall as svc
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, SentCH, ddl
from tests.unit.session_reach_fakes import no_directory_rows, read_for_a_group, reader_of


@pytest.fixture(autouse=True)
def _no_namespace_directory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Session reach reads the namespace directory; these tests have none."""
    from server.knowledge.store import conversations as conversation_repo

    monkeypatch.setattr(conversation_repo, "session_reach_rows", no_directory_rows)


def test_query_tokens_drop_stop_words_dedupe_and_cap() -> None:
    assert svc.query_tokens("What did I say about the Chicago trip?") == ["say", "chicago", "trip"]
    assert svc.query_tokens("the the a of") == []
    assert svc.query_tokens("Six Flags six flags SIX") == ["six", "flags"]
    assert len(svc.query_tokens(" ".join(f"tok{i}" for i in range(80)))) == svc.MAX_QUERY_TOKENS
    # A single character is not a token; "x1" is.
    assert svc.query_tokens("x x1 y") == ["x1"]


def test_resolve_order_auto_follows_the_query() -> None:
    assert svc.resolve_order("auto", ["chicago"]) == "relevance"
    assert svc.resolve_order("auto", []) == "recent"
    assert svc.resolve_order("recent", ["chicago"]) == "recent"


def test_page_rows_splits_limit_plus_one() -> None:
    rows = [{"i": i} for i in range(21)]
    page, more = svc.page_rows(rows, 20)
    assert len(page) == 20 and more is True
    page, more = svc.page_rows(rows[:5], 20)
    assert len(page) == 5 and more is False


class _CH:
    """The ClickHouse client the evidence statements read: the count statement answers
    `total`, the page statement `rows`."""

    def __init__(self, rows: list[dict[str, Any]], total: int) -> None:
        self.rows, self.total = rows, total
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_kw: Any):
        self.calls.append((sql, params or {}))
        return [{"n": self.total}] if "uniqExact" in sql else self.rows


def _turn(i: int, ts: str, content: str, said: str = "user") -> dict[str, Any]:
    return {
        "eid": f"00000000-0000-0000-0000-{i:012d}",
        "session_id": "s1",
        "said": said,
        "actor": "",
        "observed": ts,
        "content": content,
        "matched": 2,
    }


def _inp(**kw: Any) -> MemoryRecallInput:
    data: dict[str, Any] = {"org": "o", "namespace": "n", "agent": "*"}
    data.update(kw)
    return MemoryRecallInput(**data)


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    client = _CH([], 0)
    monkeypatch.setattr(session_lexical, "_default_client", lambda: client)

    async def stats(*_a: Any, tokens: list[str], **_k: Any) -> kb.SessionStats:
        return kb.SessionStats(n=100, avgdl=12.0, df={t: 3 for t in tokens})

    monkeypatch.setattr(kb, "session_stats", stats)
    monkeypatch.setattr(evidence_recall, "get_client", lambda: None)
    return client


@pytest.mark.asyncio
async def test_recall_refuses_an_unscoped_read(ch: _CH) -> None:
    # "id" is a token of 2 characters: the evidence index holds none that short
    for query in ("the of and", "id"):
        with pytest.raises(HTTPException) as ei:
            await h.handle_memory_recall(_inp(query=query))
        assert ei.value.status_code == 400
        assert ei.value.detail["code"] == "RECALL_REQUIRES_FILTER"
    assert ch.calls == []


@pytest.mark.asyncio
async def test_recall_pages_newest_first_with_a_cursor_and_reports_totals(ch: _CH) -> None:
    ch.rows = [_turn(i, f"2024-01-{24 - i:02d} 10:00:00", f"turn {i} six flags") for i in range(3)]
    ch.total = 124
    out = await h.handle_memory_recall(_inp(query="six flags", order="recent", top_k=2))
    assert out.order == "recent"
    assert out.returned == 2 and out.total_matched == 124 and out.has_more is True
    assert out.next_cursor and out.next_offset == -1
    assert out.turns[0].content == "turn 0 six flags" and out.turns[0].matched_tokens == 2
    assert out.turns[0].role == "user"
    assert out.query_tokens == ["six", "flags"]
    page_sql, page_params = ch.calls[0]
    assert page_params["org"] == "o" and page_params["nss"] == ["n"] and page_params["lim"] == 3
    # each turn once, however many extraction windows kept it, counted the same way
    assert "LIMIT 1 BY namespace, session_id, role, content_sha256" in page_sql
    assert "uniqExact(namespace, session_id, role, content_sha256)" in ch.calls[1][0]
    # a recent page is not scored
    assert "toFloat32(0) AS lexical" in page_sql and "ORDER BY observed_at DESC" in page_sql

    # The cursor decodes to the last row shown and feeds the next page.
    ts, eid = decode_cursor(out.next_cursor)
    assert ts == datetime(2024, 1, 23, 10, 0) and eid.endswith("000000000001")
    await h.handle_memory_recall(
        _inp(query="six flags", order="recent", top_k=2, cursor=out.next_cursor)
    )
    sql, params = ch.calls[-2]
    assert "(observed_at, evidence_id) < ({cur_ts:DateTime}, {cur_id:UUID})" in sql
    assert params["cur_ts"] == ts


@pytest.mark.asyncio
async def test_recall_relevance_ranks_by_bm25_pages_by_offset_and_truncates(ch: _CH) -> None:
    ch.rows = [_turn(1, "2024-01-24 10:00:00", "x" * 1000), _turn(2, "2024-01-23 10:00:00", "y")]
    ch.total = 2
    out = await h.handle_memory_recall(_inp(query="anything here", top_k=1, max_chars=100))
    assert out.order == "relevance"
    assert out.has_more is True and out.next_offset == 1 and out.next_cursor == ""
    assert out.turns[0].truncated is True and len(out.turns[0].content) == 100
    assert out.tokens_returned == 25
    sql, params = ch.calls[0]
    assert "ORDER BY lexical DESC, observed_at DESC" in sql
    assert params["toks"] == ["anything"] and params["off"] == 0
    assert "hasAllTokens(content_lc, {narrow:Array(String)})" in sql


@pytest.mark.asyncio
async def test_recall_any_match_and_filters_reach_the_statements(ch: _CH) -> None:
    await h.handle_memory_recall(
        _inp(
            query="six flags",
            match="any",
            agent="bot",
            role="assistant",
            thread="s9",
            since=datetime(2024, 1, 1),
            until=datetime(2024, 2, 1),
            offset=40,
        )
    )
    (page_sql, page), (count_sql, count) = ch.calls
    for sql in (page_sql, count_sql):
        assert "hasAnyTokens(content_lc, {narrow:Array(String)})" in sql
        assert "source_type = 'message'" in sql
    assert page["off"] == 40
    for params in (page, count):
        assert params["eq_agent"] == "bot" and params["eq_role"] == "assistant"
        assert params["eq_session_id"] == "s9"
        assert params["since"] == "2024-01-01 00:00:00.000"


@pytest.mark.asyncio
async def test_recall_time_window_without_a_query_is_newest_first(ch: _CH) -> None:
    out = await h.handle_memory_recall(
        _inp(since=datetime(2024, 1, 1), until=datetime(2024, 1, 2), thread="s1", role="user")
    )
    assert out.order == "recent" and out.returned == 0 and out.has_more is False
    sql, params = ch.calls[0]
    assert "hasAllTokens" not in sql and "hasAnyTokens" not in sql
    assert params["eq_session_id"] == "s1" and params["eq_role"] == "user"
    assert "toUInt32(0) AS matched" in sql


@pytest.mark.asyncio
async def test_recall_rejects_a_foreign_cursor(ch: _CH) -> None:
    with pytest.raises(HTTPException) as ei:
        await h.handle_memory_recall(
            _inp(query="six flags", order="recent", cursor="not-a-cursor!")
        )
    assert ei.value.detail["code"] == "BAD_CURSOR"


@pytest.mark.asyncio
async def test_each_turn_names_the_class_its_copy_was_kept_under(ch: _CH) -> None:
    classes = ["imported", "external", "", "unknown", "extracted"]
    ch.rows = [
        {**_turn(i, f"2024-01-{24 - i:02d} 10:00:00", f"turn {i} six flags"), "source_class": c}
        for i, c in enumerate(classes)
    ]
    ch.total = len(classes)
    out = await h.handle_memory_recall(_inp(query="six flags", order="recent", top_k=5))
    # A copied turn names its class; a turn kept with no class reads as copied; a turn
    # Loom extracted itself names none.
    assert [t.source_class for t in out.turns] == [
        "imported",
        "external",
        "imported",
        "imported",
        "",
    ]
    page_sql = ch.calls[0][0]
    assert "source_class" in page_sql


# ---- the turns a read for an audience serves, on clickhouse-local ------------

ORG, TEAM = "acme", "team"
MINE = "the rollout moved to Tuesday"
THEIRS = "the rollout review is on Friday"
ONE_USERS = "the rollout reminder is for one user"
needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _kept(turn: int, content: str, *, writer: str, user: str = "-") -> str:
    """Turn `turn` of `team`, a user turn that `writer` wrote yesterday in a session of
    its own, stored for `user` (`-`: for no one user)."""
    return (
        "INSERT INTO loom.memory_evidence (evidence_id, org, namespace, agent, user_id,"
        " session_id, role, content, content_sha256, observed_at, created_at, writer) VALUES"
        f" ('00000000-0000-0000-0000-{turn:012x}', '{ORG}', '{TEAM}', 'a', '{user}', 's{turn}',"
        f" 'user', '{content}', lower(hex(SHA256('{content}'))),"
        f" now() - toIntervalDay(1) + {turn}, now(), '{writer}')"
    )


def _kept_turns(monkeypatch: pytest.MonkeyPatch, me: str) -> None:
    """The recall's statements run on a table that holds the caller's turn, another
    writer's, and a turn the caller wrote that is stored for one user."""
    table = SentCH(
        ddl("memory_evidence"),
        _kept(1, MINE, writer=me),
        _kept(2, THEIRS, writer="process:sa:o"),
        _kept(3, ONE_USERS, writer=me, user="u1"),
    )
    monkeypatch.setattr(session_lexical, "_default_client", lambda: table)


def _served(recording: bool, *, audience: bool) -> list[str]:
    """The turns of `_kept_turns` a read is served, in the order of their text: for the
    caller alone, the turns it wrote and, where the namespace records conversations,
    every writer's; for an audience, no turn where it does not, and where it does every
    turn but the one stored for one user."""
    if audience:
        return [MINE, THEIRS] if recording else []
    return [MINE, ONE_USERS, THEIRS] if recording else [MINE, ONE_USERS]


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("recording", [False, True], ids=["own_sessions", "every_session"])
async def test_recall_for_an_audience_reads_turns_only_where_every_session_is_read(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, recording: bool
) -> None:
    """The recall's statements run on the table. Read for an audience that narrows it, a
    turn of the caller's own session is not served in a namespace that is not the
    caller's own and does not record conversations, where only a session's writers read
    it. Where the namespace records conversations every reader reads every session, so
    the caller's turn and another writer's are both served, and the turn stored for one
    user is not: the read holds the rows of no one user. Read for the caller alone, its
    own turns are served in both. Fails when a read for an audience reaches the caller's
    own sessions, or serves a turn stored for one user."""
    asked = _inp(org=ORG, namespace=TEAM, query="rollout", match="any")
    with reader_of(monkeypatch, ORG, TEAM, recording=recording) as me:
        _kept_turns(monkeypatch, me)
        alone = await h.handle_memory_recall(asked)
        with read_for_a_group(ORG):
            for_a_group = await h.handle_memory_recall(asked)
    assert sorted(t.content for t in alone.turns) == _served(recording, audience=False)
    assert sorted(t.content for t in for_a_group.turns) == _served(recording, audience=True)
    assert for_a_group.total_matched == len(for_a_group.turns)


@needs_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("recording", [False, True], ids=["own_sessions", "every_session"])
async def test_the_asks_dated_turns_for_an_audience_are_read_only_where_every_session_is_read(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, recording: bool
) -> None:
    """The dated turns `memory.ask` reads through the recall, its statements run on the
    table. Read for an audience that narrows it, they hold the caller's own turn only
    where the namespace records conversations, never a turn stored for one user, and
    the turns left out are no degradation of the answer. Fails when an ask for an
    audience reads the caller's own sessions, or a turn stored for one user."""

    async def dated() -> list[str]:
        turns = await awe.fetch_dated_turns(
            org=ORG,
            namespace=TEAM,
            agent="a",
            user_id="-",
            question="When did the rollout move?",
            top_k=5,
            held_out=True,
            session_id=None,
            session_ids=[],
        )
        return sorted(t.content for t in turns)

    with reader_of(monkeypatch, ORG, TEAM, recording=recording) as me:
        _kept_turns(monkeypatch, me)
        alone = await dated()
        with read_for_a_group(ORG), degradations.unit():
            for_a_group = await dated()
            noted = degradations.current()
    assert alone == _served(recording, audience=False)
    assert for_a_group == _served(recording, audience=True)
    assert noted == []


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_asks_dated_turns_stay_inside_the_requests_session(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dated turns `memory.ask` reads through the recall, its statements run on the
    table, in a namespace where every reader reads every session. The recall the ask
    makes names only the user, so with no scope bound for the request it reads the user's
    turns of every session. For a request whose read scope is `own_session` it reads the
    turns of the request's session alone. Fails when the recall reads without the
    request's read scope."""

    async def dated() -> list[str]:
        turns = await awe.fetch_dated_turns(
            org=ORG,
            namespace=TEAM,
            agent="a",
            user_id="u1",
            question="When did the rollout move?",
            top_k=5,
            held_out=True,
            session_id=None,
            session_ids=[],
        )
        return sorted(t.content for t in turns)

    with reader_of(monkeypatch, ORG, TEAM, recording=True) as me:
        # Two turns stored for the user `u1`, in the sessions `s3` and `s4`.
        in_s3, in_s4 = ONE_USERS, MINE
        table = SentCH(
            ddl("memory_evidence"),
            _kept(3, in_s3, writer=me, user="u1"),
            _kept(4, in_s4, writer=me, user="u1"),
        )
        monkeypatch.setattr(session_lexical, "_default_client", lambda: table)
        every_session = await dated()
        in_session = ReadFilters(scope="own_session", user_id="u1", session_id="s3")
        with read_filters_bound(current_auth(), in_session):
            one_session = await dated()
    assert every_session == sorted([in_s3, in_s4])
    assert one_session == [in_s3]
