"""The query spelling lookup against ClickHouse: it counts, at their latest
version, the rows the search may read that spell each word as a whole word,
in bounded reads, and its counts pick what the full counts pick wherever the
decision rule says they do (`pick_spellings`)."""

from __future__ import annotations

import asyncio
import random
import time
import uuid
from datetime import datetime
from typing import Any

import pytest

from server.memory.domain.query_spelling import MIN_ROWS, WORD_PATTERN, pick_spellings
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.memory.store import query_spellings as store
from server.memory.store.query_spellings import spelling_rows

MODEL = "fake-spelling-test"
# Sorts after every other test's org, and each case's namespace after every earlier
# case's: in a sequential run no other part spans a case's rows, so read_rows is the lookup's.
ORG = "~spelling"
# The stored vector column is quantized at Loom's standard width.
VEC = [0.1] * 3072


class _Async:
    """The async `query_all` the store calls, over the sync test client; each
    statement carries `tag` as its log_comment."""

    def __init__(self, client: Any, tag: str = "") -> None:
        self._c, self._tag = client, tag

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        settings = {"log_comment": self._tag} if self._tag else None
        return list(self._c.query(sql, parameters=params, settings=settings).named_results())


@pytest.fixture
def ns(ch_client: Any) -> Any:
    name = f"test-spelling-{time.time_ns()}-{uuid.uuid4().hex[:6]}"
    yield name
    ch_client.command(
        "DELETE FROM loom.memory_embeddings WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": ORG, "ns": name},
    )


def _insert(ch: Any, ns: str, rows: list[tuple[str, str, str, str, int]], **extra: Any) -> None:
    """rows: (memory_key, content, user_id, session_id, version); `extra` sets a column on
    every row. Both vector columns are quantized, so both carry a full-width vector."""
    cols = {
        "org": ORG,
        "namespace": ns,
        "agent": "a",
        "memory_type": "semantic",
        "scope": "private",
        "embedding_model": MODEL,
        "embedding_dim": len(VEC),
        "embedding": VEC,
        "memory_key_embedding_dim": len(VEC),
        "memory_key_embedding": VEC,
        **extra,
    }
    names = ["memory_key", "content_excerpt", "user_id", "session_id", "version", *cols]
    ch.insert(
        "loom.memory_embeddings",
        [[*row, *cols.values()] for row in rows],
        column_names=names,
    )


def _fill(
    ch: Any,
    ns: str,
    n: int,
    content: str,
    *,
    user_id: str = "u",
    agents: int = 1,
    every: int = 0,
    other: str = "",
    part_rows: int = 4096,
) -> None:
    """`n` rows of `content` (every `every`-th row `other` instead), built on the server, under
    `agents` agents named a0.. (or `a` for one), in parts of `part_rows` rows (a multiple of
    4096) whose key ranges overlap, the keys sorting as strings."""
    agent = "'a'" if agents == 1 else f"concat('a', toString(number % {agents}))"
    text = "{content:String}"
    if every:
        text = f"if(number % {every} = 0, {{other:String}}, {{content:String}})"
    ch.command(
        f"""
        INSERT INTO loom.memory_embeddings
            (org, namespace, agent, memory_key, content_excerpt, user_id, session_id, version,
             memory_type, scope, embedding_model, embedding_dim, embedding,
             memory_key_embedding_dim, memory_key_embedding)
        SELECT {{org:String}}, {{ns:String}}, {agent}, concat('f', toString(number)), {text},
               {{user:String}}, 's', 1, 'semantic', 'private', {{model:String}}, 3072,
               arrayWithConstant(3072, toBFloat16(0.1)), 3072,
               arrayWithConstant(3072, toBFloat16(0.1))
        FROM numbers({n})
        SETTINGS max_block_size = 4096, max_insert_block_size = {part_rows},
            min_insert_block_size_rows = {part_rows}, min_insert_block_size_bytes = 0
        """,
        parameters={
            "org": ORG,
            "ns": ns,
            "content": content,
            "other": other,
            "user": user_id,
            "model": MODEL,
        },
    )


def _q(ns: str, **kw: Any) -> SearchQuery:
    return SearchQuery(
        org=ORG,
        namespace=ns,
        scope="private",
        agent="*",
        embedding_model=MODEL,
        query_vec=[],
        top_k=0,
        **kw,
    )


def _counts(ch: Any, q: SearchQuery, tokens: list[str], tag: str = "") -> dict[str, int]:
    return asyncio.run(spelling_rows(_Async(ch, tag), q, tokens))


def _full_counts(ch: Any, q: SearchQuery, tokens: list[str]) -> dict[str, int]:
    """Every row's vote, as the lookup counted before it was bounded: a read of
    the whole read set at its latest version."""
    where, params = _build_where(q)
    where.append("multiSearchAnyCaseInsensitive(e.content_excerpt, {tokens:Array(String)})")
    params.update({"tokens": tokens, "word_re": WORD_PATTERN})
    rows = ch.query(
        f"""
        SELECT spelling, count() AS n
        FROM (
            SELECT arrayJoin(arrayDistinct(arrayFilter(
                       w -> lower(w) IN {{tokens:Array(String)}},
                       extractAll(e.content_excerpt, {{word_re:String}})))) AS spelling
            FROM loom.memory_embeddings AS e FINAL
            WHERE {" AND ".join(where)}
        )
        GROUP BY spelling
        """,
        parameters=params,
    ).named_results()
    return {str(r["spelling"]): int(r["n"]) for r in rows}


def _read(ch: Any, tag: str) -> list[tuple[int, str]]:
    """(read_rows, exception) of each statement tagged `tag`."""
    ch.command("SYSTEM FLUSH LOGS query_log")
    return [
        (int(r), str(e))
        for r, e in ch.query(
            "SELECT read_rows, exception FROM system.query_log "
            "WHERE log_comment = {tag:String} AND type != 'QueryStart' "
            "AND event_date >= yesterday()",
            parameters={"tag": tag},
        ).result_rows
    ]


def _same_picks(ch: Any, q: SearchQuery, tokens: list[str]) -> dict[str, str]:
    """The lookup's picks, asserted equal to the full counts' picks."""
    picks = pick_spellings(tokens, _counts(ch, q, tokens))
    assert picks == pick_spellings(tokens, _full_counts(ch, q, tokens))
    return picks


def test_a_user_pinned_read_never_sees_another_users_spelling(ch_client, ns):
    _insert(ch_client, ns, [("k2", "DataLakeCatalog bug", "u2", "s2", 1)])
    assert _counts(ch_client, _q(ns, user_id="u1"), ["datalakecatalog"]) == {}
    assert _counts(ch_client, _q(ns, user_id="u2"), ["datalakecatalog"]) == {"DataLakeCatalog": 1}


def test_a_session_pinned_read_never_sees_another_sessions_spelling(ch_client, ns):
    _insert(ch_client, ns, [("k2", "DataLakeCatalog bug", "u1", "s2", 1)])
    assert _counts(ch_client, _q(ns, session_id="s1"), ["datalakecatalog"]) == {}
    assert _counts(ch_client, _q(ns, session_ids=["s1"]), ["datalakecatalog"]) == {}
    assert _counts(ch_client, _q(ns, session_id="s2"), ["datalakecatalog"]) == {
        "DataLakeCatalog": 1
    }


def test_only_the_latest_version_votes(ch_client, ns):
    # Two inserts, so the old versions sit in their own part until a merge.
    # The newer version holds no identifier spelling, so the cased index skips
    # its granule and FINAL returns the older one. One such vote stays: under
    # MIN_ROWS it rewrites nothing. Two are checked against the newest version.
    _insert(ch_client, ns, [("k1", "DataLakeCatalog", "u", "s", 1)])
    _insert(ch_client, ns, [("k1", "datalakecatalog", "u", "s", 2)])
    # A merge of the two parts drops the stale vote first.
    q = _q(ns)
    assert _counts(ch_client, q, ["datalakecatalog"]) in ({"DataLakeCatalog": 1}, {})
    assert _same_picks(ch_client, q, ["datalakecatalog"]) == {}
    _insert(ch_client, ns, [("k2", "DataLakeCatalog", "u", "s", 1)])
    _insert(ch_client, ns, [("k2", "other words", "u", "s", 2)])
    assert _counts(ch_client, q, ["datalakecatalog"]).get("DataLakeCatalog", 0) < MIN_ROWS
    assert _same_picks(ch_client, q, ["datalakecatalog"]) == {}


def test_stale_rows_of_one_spelling_leave_the_pick_to_another(ch_client, ns):
    # The unchecked rows lead DataLake 4 to 3. Two of its keys have a newer
    # version without the word in a granule the index skips, so the current
    # rows lead DATALAKE 3 to 2.
    _insert(ch_client, ns, [(f"a{i}", "DataLake notes", "u", "s", 1) for i in range(1, 5)])
    _insert(ch_client, ns, [(f"b{i}", "DATALAKE notes", "u", "s", 1) for i in range(1, 4)])
    _insert(ch_client, ns, [(f"a{i}", "other words", "u", "s", 2) for i in (1, 2)])
    assert _same_picks(ch_client, _q(ns), ["datalake"]) == {"datalake": "DATALAKE"}


def test_a_newer_identifier_spelling_votes(ch_client, ns):
    _insert(ch_client, ns, [("k1", "datalakecatalog", "u", "s", 1)])
    _insert(ch_client, ns, [("k1", "DataLakeCatalog", "u", "s", 2)])
    assert _counts(ch_client, _q(ns), ["datalakecatalog"]) == {"DataLakeCatalog": 1}


def test_a_deleted_row_does_not_vote(ch_client, ns):
    # The status index skips a tombstone's granule (exact mode is off), so one deleted row can
    # still vote; two are checked and drop out. k2 and k3 share both inserts and a word k1 lacks,
    # so a merge drops both their votes or neither: a lone vote is never checked.
    _insert(ch_client, ns, [("k1", "DataLakeCatalog", "u", "s", 1)])
    _insert(ch_client, ns, [("k1", "DataLakeCatalog", "u", "s", 2)], status="tombstoned")
    q = _q(ns)
    assert _same_picks(ch_client, q, ["datalakecatalog"]) == {}
    keys = ("k2", "k3")
    _insert(ch_client, ns, [(k, "DataLakeTable", "u", "s", 1) for k in keys])
    _insert(ch_client, ns, [(k, "DataLakeTable", "u", "s", 2) for k in keys], status="tombstoned")
    assert _counts(ch_client, q, ["datalaketable"]) == {}
    assert _same_picks(ch_client, q, ["datalaketable"]) == {}


def test_only_whole_words_count(ch_client, ns):
    rows = [
        (f"k{i}", "datalakecatalogue datalakecatalog2 x_datalakecatalog", "u", "s", 1)
        for i in range(3)
    ]
    _insert(ch_client, ns, [*rows, ("real", "the DataLakeCatalog engine", "u", "s", 1)])
    assert _counts(ch_client, _q(ns), ["datalakecatalog"]) == {"DataLakeCatalog": 1}


def test_a_common_word_does_not_crowd_out_a_rare_one(ch_client, ns):
    common = [(f"k{i}", "kafka consumer lag", "u", "s", 1) for i in range(300)]
    rare = [(f"r{i}", "the DataLakeCatalog engine", "u", "s", 1) for i in range(5)]
    _insert(ch_client, ns, [*common, *rare])
    q = _q(ns)
    got = _counts(ch_client, q, ["kafka", "datalakecatalog"])
    # kafka has no identifier spelling, so it is not counted at all.
    assert "kafka" not in got and got["DataLakeCatalog"] >= 2
    assert _same_picks(ch_client, q, ["kafka", "datalakecatalog"]) == {
        "datalakecatalog": "DataLakeCatalog"
    }


def test_a_row_votes_once_per_spelling(ch_client, ns):
    _insert(
        ch_client,
        ns,
        [
            *[(f"k{i}", "DataLake DataLake DataLake: results", "u", "s", 1) for i in range(2)],
            *[(f"p{i}", "we read the datalake", "u", "s", 1) for i in range(3)],
        ],
    )
    q = _q(ns)
    # Two rows of DataLake: the plain read stops at 2 // LEAD + 1 uses.
    assert _counts(ch_client, q, ["datalake"]) == {"DataLake": 2, "datalake": 2}
    assert _same_picks(ch_client, q, ["datalake"]) == {}


def test_a_common_word_does_not_read_the_namespace(ch_client, ns):
    _fill(ch_client, ns, 6_000, "the kafka consumer does work")
    _insert(ch_client, ns, [(f"r{i}", "the DataLakeCatalog engine", "u", "s", 1) for i in range(5)])
    q, tag = _q(ns), f"spelling-{uuid.uuid4().hex}"
    got = _counts(ch_client, q, ["does", "datalakecatalog"], tag)
    assert "does" not in got
    assert (
        pick_spellings(["does", "datalakecatalog"], got)
        == pick_spellings(
            ["does", "datalakecatalog"], _full_counts(ch_client, q, ["does", "datalakecatalog"])
        )
        == {"datalakecatalog": "DataLakeCatalog"}
    )
    assert sum(r for r, _ in _read(ch_client, tag)) < 6_000 // 5


def test_a_common_identifier_word_reads_a_bounded_slice(ch_client, ns):
    n, every, part_rows = 36_000, 10, 12_288
    _fill(
        ch_client,
        ns,
        n,
        "the kafka consumer lag",
        every=every,
        other="the JSON parser fails",
        part_rows=part_rows,
    )
    _insert(ch_client, ns, [(f"p{i}", "open the json file", "u", "s", 1) for i in range(10)])
    q, tag = _q(ns), f"spelling-{uuid.uuid4().hex}"
    got = _counts(ch_client, q, ["json"], tag)
    # 10 plain uses need 20 current rows of JSON, and get them.
    assert got == {"JSON": 20, "json": 10}
    assert (
        pick_spellings(["json"], got)
        == pick_spellings(["json"], _full_counts(ch_client, q, ["json"]))
        == {"json": "JSON"}
    )
    # The ceiling is what a tenfold slice reads on its own, 640 rows of JSON at one row in
    # `every`, so that slice fails whatever FINAL reads ahead. The lookup reads the granules
    # holding its 64 rows and FINAL's two streams read ahead under three granules of each
    # overlapping part, well under it. The cap is pinned, not imported: a larger COUNT_CAP
    # must not raise the ceiling.
    cap = 64
    assert sum(r for r, _ in _read(ch_client, tag)) < 10 * cap * every


def test_identifier_parts_do_not_widen_the_gate(ch_client, ns):
    _fill(ch_client, ns, 6_000, "set DATA_DIR and USER_ID from Data_Lake")
    _insert(ch_client, ns, [(f"r{i}", "the DATA layer", "u", "s", 1) for i in range(3)])
    q, tag = _q(ns), f"spelling-{uuid.uuid4().hex}"
    got = _counts(ch_client, q, ["data"], tag)
    assert got == {"DATA": 2}
    assert (
        pick_spellings(["data"], got)
        == pick_spellings(["data"], _full_counts(ch_client, q, ["data"]))
        == {"data": "DATA"}
    )
    assert sum(r for r, _ in _read(ch_client, tag)) < 6_000 // 5


def test_a_word_written_outside_the_read_set_keeps_its_answer_bounded(ch_client, ns):
    # The primary key cannot narrow a user-pinned read with agent '*' over 200
    # agents, so the identifier read walks other users' granules until its
    # cap, its time bound or the end; whichever comes first, it answers.
    _fill(ch_client, ns, 6_000, "the JSON parser", user_id="other", agents=200)
    _insert(ch_client, ns, [(f"r{i}", "the JSON parser", "u", "s", 1) for i in range(3)])
    q, tag = _q(ns, user_id="u"), f"spelling-{uuid.uuid4().hex}"
    got = _counts(ch_client, q, ["json"], tag)
    assert set(got) <= {"JSON"} and got.get("JSON", 0) <= 3
    picks = pick_spellings(["json"], got)
    assert picks in ({}, pick_spellings(["json"], _full_counts(ch_client, q, ["json"])))
    assert all(not e for _, e in _read(ch_client, tag))


def test_a_plain_read_past_the_bound_keeps_the_word(ch_client, ns, monkeypatch):
    # A lower bound stands in for a namespace of 65,536+ such rows.
    monkeypatch.setattr(store, "READ_ROWS_BOUND", 2_048)
    _fill(ch_client, ns, 6_000, "open the json file", user_id="other", agents=200)
    _insert(ch_client, ns, [(f"r{i}", "the JSON parser", "u", "s", 1) for i in range(2)])
    q, tag = _q(ns, user_id="u"), f"spelling-{uuid.uuid4().hex}"
    got = _counts(ch_client, q, ["json"], tag)
    assert got == {"JSON": 2, "json": 2}
    assert pick_spellings(["json"], got) == {}
    # The full counts rewrite it; the refused read keeps it as typed.
    assert pick_spellings(["json"], _full_counts(ch_client, q, ["json"])) == {"json": "JSON"}
    refused = [r for r, e in _read(ch_client, tag) if "TOO_MANY_ROWS" in e]
    assert refused == [0]


def test_a_word_common_in_both_spellings_embeds_as_typed(ch_client, ns):
    _insert(ch_client, ns, [(f"c{i}", "the JSON parser", "u", "s", 1) for i in range(100)])
    _insert(ch_client, ns, [(f"p{i}", "a json file", "u", "s", 1) for i in range(40)])
    q = _q(ns)
    got = _counts(ch_client, q, ["json"])
    assert got == {"JSON": 64, "json": 33}
    assert pick_spellings(["json"], got) == {}
    assert _full_counts(ch_client, q, ["json"]) == {"JSON": 100, "json": 40}
    assert pick_spellings(["json"], {"JSON": 100, "json": 40}) == {"json": "JSON"}


def test_the_word_columns_hold_the_right_words(ch_client, ns):
    text = "Run DataLakeCatalog and PREWHERE, not What or data_lake DATA_DIR json2 Json"
    _insert(ch_client, ns, [("k1", text, "u", "s", 1)])
    ((cased, plain),) = ch_client.query(
        "SELECT content_excerpt_cased, content_excerpt_plain FROM loom.memory_embeddings "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": ORG, "ns": ns},
    ).result_rows
    assert set(cased.split()) == {"datalakecatalog", "prewhere"}
    assert set(plain.split()) == {"what", "json"}


@pytest.mark.parametrize("newer", ["text", "earlier_month", "bare_tombstone"])
def test_a_newer_version_in_a_skipped_granule_does_not_vote(ch_client, ns, newer):
    _insert(ch_client, ns, [(k, "the DataLakeCatalog engine", "u", "s", 1) for k in ("k2", "k3")])
    if newer == "earlier_month":
        _insert(
            ch_client,
            ns,
            [("k1", "the DataLakeCatalog engine", "u", "s", 1)],
            created_at=datetime(2020, 1, 15),
        )
    else:
        _insert(ch_client, ns, [("k1", "the DataLakeCatalog engine", "u", "s", 1)])
    _fill(ch_client, ns, 2_000, "plain filler words")
    if newer == "bare_tombstone":
        _insert(ch_client, ns, [("k1", "", "u", "s", 2)], status="tombstoned")
    else:
        _insert(ch_client, ns, [("k1", "plain words", "u", "s", 2)])
    q = _q(ns)
    assert _counts(ch_client, q, ["datalakecatalog"]) == {"DataLakeCatalog": 2}
    assert _same_picks(ch_client, q, ["datalakecatalog"]) == {"datalakecatalog": "DataLakeCatalog"}


def test_picks_match_the_full_scan_below_the_cap(ch_client, ns):
    rng = random.Random(7)
    words = ["DataLake", "datalake", "Datalake", "DATALAKE", "data_lake", "datalake2", "x"]
    rows = []
    for i in range(120):
        text = " ".join(rng.choice(words) for _ in range(rng.randrange(1, 4)))
        rows.append((f"k{i % 50}", text, "u", "s", rng.randrange(1, 4)))
    _insert(ch_client, ns, rows[:60])
    _insert(ch_client, ns, rows[60:])
    q = _q(ns)
    counts = _full_counts(ch_client, q, ["datalake"])
    assert sum(n for s, n in counts.items() if s != s.lower() and s != "Datalake") < 64
    _same_picks(ch_client, q, ["datalake"])
