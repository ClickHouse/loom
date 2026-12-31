"""The statements of session search (server.knowledge.store.session_lexical)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from server.core import label_scope
from server.core.naming import shadow_name_sql
from server.knowledge.domain.session_reach import NamespaceReach, Reach, delete_verdict
from server.knowledge.store import session_lexical as S
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, ddl_less_vector_codec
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
    assert (params["reach_everyone"], params["reach_mine_ns"]) == ([], ["ns", "ns~derived"])
    assert params["reach_writers"] == ["human:me@x"]


async def test_turn_numbers_read_the_page_sessions_once() -> None:
    ch = Recorder()
    assert await S.conversation_turn_numbers("o", [], ch=ch) == [] and ch.calls == []
    keys = [("ns", "t", "m2"), ("ns", "t", "m1"), ("ns", "t", "m1")]
    await S.conversation_turn_numbers("o", keys, ch=ch)
    sql, params, _ = ch.calls[0]
    # the session under both names, read by the primary key; the page's turns as served
    assert params["pairs"] == [("ns", "t"), ("ns~derived", "t")]
    assert "(namespace, thread_id) IN {pairs:Array(Tuple(String, String))}" in sql
    assert params["keys"] == [("ns", "t", "m1"), ("ns", "t", "m2")]
    assert params["held"] == [
        ("ns", "t", "m1"),
        ("ns", "t", "m2"),
        ("ns~derived", "t", "m1"),
        ("ns~derived", "t", "m2"),
    ]
    # deleted turns, and turns the label scope leaves out, are numbered; only live ones
    # it admits are served
    live = "countIf(tombstoned_at IS NULL AND (namespace = {ls_t0:String})) > 0 AS live"
    assert live in sql and sql.endswith("AND live")
    assert "namespace IN {lk_n:Array(String)}" in sql and params["lk_n"] == ["ns"]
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


async def test_the_evidence_ranking_reads_kept_messages_once_each() -> None:
    ch = Recorder()
    scoring = S.Scoring(tokens=["budget"], idfs=[2.0], avgdl=9.0)
    f = _filter(
        narrow="any",
        narrow_tokens=["budget"],
        named_session=True,
        exclude_thread="now",
        repo="2b36",
        since=datetime(2026, 11, 1),
    )
    await S.rank_evidence(f, scoring, window=7, order="relevance", counted=["budget"], ch=ch)
    [(sql, params, kw)] = ch.calls
    assert "FROM loom.memory_evidence" in sql and "FINAL" not in sql
    assert "hasAnyTokens(content_lc, {narrow:Array(String)})" in sql
    assert "source_type = 'message'" in sql and "session_id NOT IN ('', '-')" in sql
    assert "session_id != {not_session:String}" in sql and params["not_session"] == "now"
    assert "JSONExtractString(metadata, 'repo') = {repo:String}" in sql and params["repo"] == "2b36"
    # a naive datetime is UTC, on the evidence's own time column
    assert "observed_at >= {since:DateTime64(3, 'UTC')}" in sql
    assert params["since"] == "2026-11-01 00:00:00.000"
    assert "ORDER BY lexical DESC, observed_at DESC" in sql
    assert "LIMIT 1 BY namespace, session_id, role, content_sha256" in sql
    assert f"{S._MATCHED} AS matched" in sql and "has(words" not in sql
    assert " content," not in _select_list(sql)
    assert kw == {"settings": {"query_plan_direct_read_from_text_index": 0}}


async def test_the_partition_count_reads_the_table_it_caps() -> None:
    ch = Recorder()
    await S.candidate_partitions(
        _filter(narrow="all", narrow_tokens=["a"]), table=S.EVIDENCE, ch=ch
    )
    sql, _, _ = ch.calls[0]
    assert "FROM loom.memory_evidence" in sql and "hasAllTokens(content_lc," in sql


# Each session of the pairs (ns, s) and (ns, t) under both names of its namespace: the
# shadow holds its turns drawn from per-item reads.
_BOTH_NAMES = [("ns", "s"), ("ns", "t"), ("ns~derived", "s"), ("ns~derived", "t")]


async def test_sessions_with_conversations_reads_each_pair_once() -> None:
    ch = Recorder(
        [{"namespace": "ns", "thread_id": "t"}, {"namespace": "ns~derived", "thread_id": "s"}]
    )
    assert await S.sessions_with_conversations("o", [], ch=ch) == set() and ch.calls == []
    got = await S.sessions_with_conversations("o", [("ns", "t"), ("ns", "s"), ("ns", "t")], ch=ch)
    # a session whose only turns the shadow holds is recorded in its namespace
    assert got == {("ns", "t"), ("ns", "s")}
    sql, params, _ = ch.calls[0]
    # deleted rows count too: a session is served from its recording or not at all
    assert "tombstoned_at" not in sql and params["pairs"] == _BOTH_NAMES


async def test_evidence_turn_numbers_count_each_turn_by_its_first_copy() -> None:
    ch = Recorder()
    assert await S.evidence_turn_numbers("o", [], ch=ch) == [] and ch.calls == []
    await S.evidence_turn_numbers(
        "o", [("ns", "s", "user", "ab"), ("ns", "s", "user", "ab")], ch=ch
    )
    sql, params, _ = ch.calls[0]
    assert params["pairs"] == [("ns", "s")] and params["keys"] == [("ns", "s", "user", "ab")]
    assert (
        "ORDER BY created_at, idx, evidence_id LIMIT 1 BY namespace, session_id, role, content_sha256"
        in sql
    )
    # only the page's turns carry their text through the numbering
    on_page = "(namespace, session_id, toString(role), toString(content_sha256)) IN {keys:"
    assert (
        f"if({on_page}Array(Tuple(String, String, String, String))}}, content, '') AS turn_text"
        in sql
    )


async def test_the_evidence_page_collapses_copies_before_it_cuts() -> None:
    ch = Recorder()
    cursor = (datetime(2026, 11, 2), "0f0e0d0c-0000-0000-0000-000000000001")
    await S.evidence_page(
        _filter(), None, counted=[], order="recent", limit=21, cursor=cursor, ch=ch
    )
    sql, params, _ = ch.calls[0]
    inner, outer = sql.split("LIMIT 1 BY namespace, session_id, role, content_sha256")
    assert "ORDER BY created_at, evidence_id" in inner
    assert "WHERE (observed_at, evidence_id) < ({cur_ts:DateTime}, {cur_id:UUID})" in outer
    assert "ORDER BY observed_at DESC, evidence_id DESC" in outer
    assert "AS eid" in sql and "AS observed" in sql and "AS evidence_id" not in sql
    assert (params["lim"], params["off"]) == (21, 0)
    # a relevance page is cut by offset, never by the keyset
    await S.evidence_page(
        _filter(), None, counted=[], order="relevance", limit=5, offset=10, cursor=cursor, ch=ch
    )
    sql, params, _ = ch.calls[1]
    assert "cur_ts" not in params and params["off"] == 10
    assert "ORDER BY lexical DESC, observed_at DESC, evidence_id DESC" in sql


async def test_the_evidence_count_counts_each_turn_once() -> None:
    ch = Recorder([{"n": 4}])
    assert await S.evidence_count(_filter(role="user"), ch=ch) == 4
    sql, params, _ = ch.calls[0]
    assert "uniqExact(namespace, session_id, role, content_sha256) AS n" in sql
    assert params["eq_role"] == "user"


async def test_the_evidence_reads_inside_the_reach_and_its_retention_window() -> None:
    ch = Recorder()
    reach = Reach(
        me="human:me@x",
        mine=("human:me@x",),
        by_ns={
            "ns": NamespaceReach(
                "ns", everyone=False, own=False, recording=False, not_before_s=1, owner_email=""
            )
        },
    )
    f = S.TurnFilter(org="o", namespaces=["ns"], reach=reach)
    await S.evidence_count(f, ch=ch)
    sql, params, _ = ch.calls[0]
    assert "writer IN {reach_writers:Array(String)} AND writer != ''" in sql
    assert params["reach_mine_ns"] == ["ns", "ns~derived"] and params["reach_floor_ns"] == ["ns"]
    # the retention window is on the evidence's own time column
    assert "toUnixTimestamp(observed_at) >= transform(toString(namespace)" in sql


async def test_session_writers_read_every_row_of_the_session() -> None:
    ch = Recorder(
        [
            {"namespace": "ns", "session_id": "t", "writer": "human:a", "apart": 0},
            {"namespace": "ns~derived", "session_id": "t", "writer": "human:b", "apart": 0},
            {"namespace": "ns~derived", "session_id": "t", "writer": "human:c", "apart": 1},
        ]
    )
    assert await S.session_writers("o", [], ch=ch) == S.SessionWriters({}, {})
    assert ch.calls == []
    got = await S.session_writers("o", [("ns", "t"), ("ns", "s"), ("ns", "t")], ch=ch)
    # a shadow turn the statement admits counts its writer with the session's, and the
    # writer of an evidence turn there is answered apart
    assert got.writers == {("ns", "t"): {"human:a", "human:b"}}
    assert got.apart == {("ns", "t"): {"human:c"}}
    sql, params, _ = ch.calls[0]
    # deleted rows count too: a writer deletes only a session that was all theirs
    assert "tombstoned_at" not in sql and params["pairs"] == _BOTH_NAMES
    assert "FROM loom.conversations" in sql and "FROM loom.memory_evidence" in sql
    assert "FROM loom.conversation_embeddings" in sql
    # a recorded shadow row counts only where the request's label condition admits it, and
    # an evidence turn there, which carries no label, is marked apart
    assert sql.count(f"(NOT {shadow_name_sql()} OR (namespace = {{ls_t0:String}}))") == 2
    assert sql.count("0 AS apart") == 2 and f"{shadow_name_sql()} AS apart" in sql


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_session_writers_against_the_schema() -> None:
    ch = LocalCH(
        ddl("conversations"),
        # the writers read never touches the vector; without its codec the table
        # needs no setting that differs by ClickHouse version
        ddl("conversation_embeddings").replace(" CODEC(Quantized('rabitq', 3072, 0))", ""),
        ddl("memory_evidence"),
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        " writer, tombstoned_at) VALUES"
        " ('o', 'ns', 'a', 't', 'm1', 'user', 'human:a', NULL),"
        " ('o', 'ns', 'b', 't', 'm2', 'user', 'human:b', now()),"
        " ('o', 'ns', 'a', 'u', 'm1', 'user', 'human:a', NULL),"
        " ('x', 'ns', 'a', 't', 'm3', 'user', 'human:x', NULL)",
        # the other writer's turn of `u` expired by retention; its embedding is left
        "INSERT INTO loom.conversation_embeddings (org, namespace, agent, thread_id, msg_id,"
        " role, embedding_model, writer, embedding)"
        " SELECT org, 'ns', 'c', 'u', 'm9', 'user', 'model', writer, arrayWithConstant(3072, 0.)"
        " FROM values('org String, writer String', ('o', 'human:c'), ('x', 'human:x'))",
        "INSERT INTO loom.memory_evidence (org, namespace, session_id, writer) VALUES"
        " ('o', 'ns', 't', ''), ('o', 'ns', 'v', 'human:a')",
    )
    asked = [("ns", "t"), ("ns", "u"), ("ns", "v"), ("ns", "w")]
    found = await S.session_writers("o", asked, ch=ch)
    assert found.apart == {}
    got = found.writers
    # a deleted turn, an embedding whose turn expired and an unrecorded kept turn are
    # writers too; another org's are not
    assert got == {
        ("ns", "t"): {"human:a", "human:b", ""},
        ("ns", "u"): {"human:a", "human:c"},
        ("ns", "v"): {"human:a"},
    }
    # so human:a wrote only part of `u`
    assert delete_verdict(got[("ns", "u")], ("human:a",), admin=False) == "part"


def _reads_sets(monkeypatch: pytest.MonkeyPatch, *sets: int) -> None:
    """The request reads `ns` and the label sets `sets` of its derived shadow."""

    async def load(org: str, targets: tuple[str, ...] | None) -> label_scope.LabelScope:
        held = {"ns~derived": sets} if sets else {}
        return label_scope.LabelScope(targets=targets, shadows=held)

    monkeypatch.setattr(label_scope, "_loader", load)


# One thread of `ns`: two turns of the namespace and, in its derived shadow, a turn kept for
# x (label set 9) and a turn labelled for its items' readers (label set 7).
_THREAD = (
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content,"
    " ts, writer, label_set_id) VALUES"
    " ('o', 'ns', 'a', 't', 'm0', 'user', 'opening', '2026-01-01 10:00:00', 'human:w', 0),"
    " ('o', 'ns~derived', 'a', 't', 'm1', 'user', 'kept', '2026-01-01 10:01:00', 'human:x', 9),"
    " ('o', 'ns', 'a', 't', 'm2', 'user', 'later', '2026-01-01 10:02:00', 'human:w', 0),"
    " ('o', 'ns~derived', 'a', 't', 'm3', 'assistant', 'labelled', '2026-01-01 10:03:00',"
    " 'human:x', 7)"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
@pytest.mark.parametrize(
    ("sets", "window", "refs"),
    [
        ((), ["opening", "later"], {"m2": 2}),
        ((7,), ["opening", "later", "labelled"], {"m2": 2, "m3": 3}),
        ((7, 9), ["opening", "kept", "later", "labelled"], {"m2": 3, "m3": 4}),
    ],
)
async def test_a_reader_numbers_the_shadow_turns_it_reads_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
    sets: tuple[int, ...],
    window: list[str],
    refs: dict[str, int],
) -> None:
    """Fails when a shadow turn the reader's label condition leaves out keeps a number: the
    reader's window would count it and their refs after it skip one. The shadow's turns the
    reader reads are numbered with the namespace's, and a ref names the namespace."""
    _reads_sets(monkeypatch, *sets)
    ch = LocalCH(ddl("conversations"), _THREAD)
    rows = await S.conversation_window("o", "ns", "t", range(1, 6), ch=ch)
    assert [(r["n"], r["turn_text"]) for r in rows] == list(enumerate(window, 1))
    assert {r["total"] for r in rows} == {len(window)}
    keys = [("ns", "t", "m2"), ("ns", "t", "m3")]
    numbered = await S.conversation_turn_numbers("o", keys, ch=ch)
    assert {r["msg_id"]: r["n"] for r in numbered} == refs
    assert {r["namespace"] for r in numbered} == {"ns"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_session_writers_count_the_shadow_turns_the_reader_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the writer of a shadow turn the caller cannot read counts toward who may
    delete the session: the verdict would tell the caller that turn exists."""
    ch = LocalCH(
        ddl("conversations"),
        ddl_less_vector_codec("conversation_embeddings"),
        ddl("memory_evidence"),
        _THREAD,
        "INSERT INTO loom.conversation_embeddings (org, namespace, agent, thread_id, msg_id,"
        " role, embedding_model, writer, label_set_id, embedding) VALUES"
        " ('o', 'ns~derived', 'a', 't', 'm1', 'user', 'model', 'human:x', 9, [])",
    )
    _reads_sets(monkeypatch)
    hidden = (await S.session_writers("o", [("ns", "t")], ch=ch)).writers
    assert hidden == {("ns", "t"): {"human:w"}}
    assert delete_verdict(hidden[("ns", "t")], ("human:w",), admin=False) == "allowed"
    _reads_sets(monkeypatch, 7, 9)
    read = (await S.session_writers("o", [("ns", "t")], ch=ch)).writers
    assert read == {("ns", "t"): {"human:w", "human:x"}}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_a_session_of_another_readers_shadow_turns_alone_has_no_conversation_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the presence checks judge a shadow row by its name alone: a session whose
    only rows are another reader's turns there would read as recorded for a reader of some
    other label set, so its evidence hits would be left out while the conversation search
    shows that reader none of its turns, and the session would drop out of their search;
    and a ref read of its kept turns would go to the recording, which numbers none of
    those turns for that reader, and come back empty."""
    ch = LocalCH(
        ddl("conversations"),
        ddl("memory_evidence"),
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        " content, writer, label_set_id) VALUES"
        " ('o', 'ns~derived', 'a', 's', 'm1', 'user', 'kept', 'human:x', 9)",
        "INSERT INTO loom.memory_evidence (org, namespace, agent, session_id, source_type,"
        " role, content) VALUES ('o', 'ns', 'a', 's', 'message', 'user', 'kept')",
    )
    _reads_sets(monkeypatch, 7)
    assert await S.sessions_with_conversations("o", [("ns", "s")], ch=ch) == set()
    assert await S.session_source("o", ["ns"], "s", ch=ch) == {("ns", "evidence")}
    _reads_sets(monkeypatch, 9)
    assert await S.sessions_with_conversations("o", [("ns", "s")], ch=ch) == {("ns", "s")}
    assert await S.session_source("o", ["ns"], "s", ch=ch) == {
        ("ns", "conversation"),
        ("ns", "evidence"),
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
@pytest.mark.parametrize(
    ("session", "mine", "admin", "verdict"),
    [
        ("t", ("human:w",), False, "allowed"),
        ("t", ("human:x",), False, "part"),
        ("s", ("human:x",), False, "allowed"),
        ("s", (), True, "allowed"),
        ("s", ("human:w",), False, "none"),
    ],
)
async def test_the_evidence_turns_a_capture_stored_apart_count_for_their_writer_and_an_admin(
    monkeypatch: pytest.MonkeyPatch,
    session: str,
    mine: tuple[str, ...],
    admin: bool,
    verdict: str,
) -> None:
    """Fails when an evidence turn a capture drawn from per-item reads stored in the derived
    shadow, which carries no label, counts toward who may delete the session for a caller
    who did not write it, or tells a reader the session holds evidence turns: a caller who
    wrote every turn they read would be refused for one they cannot read, and a reader of
    any label set of the shadow would learn that it holds turns another label keeps. Fails
    too when it counts for nobody: a session of such turns alone, `s`, would be missing for
    its own writer and for an admin."""
    ch = LocalCH(
        ddl("conversations"),
        ddl_less_vector_codec("conversation_embeddings"),
        ddl("memory_evidence"),
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        " content, writer) VALUES ('o', 'ns', 'a', 't', 'm0', 'user', 'opening', 'human:w')",
        "INSERT INTO loom.memory_evidence (org, namespace, agent, session_id, source_type,"
        " role, content, writer) VALUES"
        " ('o', 'ns~derived', 'a', 't', 'message', 'user', 'stored apart', 'human:x'),"
        " ('o', 'ns~derived', 'a', 's', 'message', 'user', 'stored apart', 'human:x')",
    )
    _reads_sets(monkeypatch, 7)
    found = await S.session_writers("o", [("ns", "t"), ("ns", "s")], ch=ch)
    assert found.writers == {("ns", "t"): {"human:w"}}
    assert found.apart == {("ns", "t"): {"human:x"}, ("ns", "s"): {"human:x"}}
    key = ("ns", session)
    got = delete_verdict(found.writers.get(key, set()), mine, admin=admin, apart=found.apart[key])
    assert got == verdict
    assert await S.session_source("o", ["ns"], "t", ch=ch) == {("ns", "conversation")}
    assert await S.session_source("o", ["ns"], "s", ch=ch) == set()


# Under the Postgres authority, one msg_id of thread `t` held twice in the shadow of `ns`: a
# turn kept for x (label set 9) and r's turn (label set 7), whose key's one head is x's save.
_TWO_COPIES = (
    "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role, content,"
    " ts, user_id, writer, label_set_id) VALUES"
    " ('o', 'ns~derived', 'a', 't', 'm1', 'user', 'kept', '2026-01-01 10:00:00', 'x',"
    " 'human:x', 9),"
    " ('o', 'ns~derived', 'a', 't', 'm1', 'user', 'labelled', '2026-01-01 10:01:00', 'r',"
    " 'human:r', 7)"
)
_X_SAVED = (
    "INSERT INTO loom.conversation_states (org, namespace, thread_id, agent, msg_id, user_id,"
    " is_saved, saved_at, ts, version) VALUES ('o', 'ns~derived', 't', 'a', 'm1', 'x', true,"
    " '2026-01-01 10:05:00', '2026-01-01 10:00:00', 1)"
)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
@pytest.mark.parametrize(
    ("sets", "saved_only", "user_id", "found"),
    [
        ((7,), True, None, []),
        ((9,), True, None, ["human:x"]),
        ((7, 9), True, None, ["human:x"]),
        ((7, 9), False, "x", ["human:x"]),
        ((7, 9), False, "r", ["human:r"]),
    ],
)
async def test_under_postgres_a_search_shows_no_save_of_another_readers_copy(
    monkeypatch: pytest.MonkeyPatch,
    sets: tuple[int, ...],
    saved_only: bool,
    user_id: str | None,
    found: list[str],
) -> None:
    """Fails when the saved-only or the user predicate of a session search reads a shadow
    key's head on every copy of the key: once x saves their kept copy, r's saved-only
    search would find r's unsaved copy, which tells r that another reader saved that turn,
    and a search narrowed to x would count r's copy as x's."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    _reads_sets(monkeypatch, *sets)
    ch = LocalCH(ddl("conversations"), ddl("conversation_states"), _TWO_COPIES, _X_SAVED)
    f = await S.load_label(_filter(saved_only=saved_only, user_id=user_id))
    rows = await S.rank_conversations(f, None, window=10, order="recent", ch=ch)
    assert [r["writer"] for r in rows] == found
