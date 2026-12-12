"""The words ranking of session search run on clickhouse-local against the schema's table."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import bm25
from server.knowledge.store import session_lexical as S
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run
from tests.unit.session_reach_fakes import everyone

pytestmark = pytest.mark.skipif(not CLICKHOUSE, reason="clickhouse binary not installed")

COLUMNS = "(org,namespace,agent,thread_id,msg_id,role,content,user_id,is_saved)"


class _SqlClient:
    def __init__(self, insert: str) -> None:
        self.setup = [ddl("conversations"), f"INSERT INTO loom.conversations {COLUMNS} {insert}"]

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, settings: Any = None
    ) -> list[dict[str, Any]]:
        extra = "".join(f", {k}={v}" for k, v in (settings or {}).items())
        return run(
            self.setup, sql + f" SETTINGS max_memory_usage=134217728, max_threads=2{extra}", params
        )


async def _rank(ch: Any, query: str, *, df: dict[str, int], n: int, avgdl: float, window=20):
    tokens = bm25.query_tokens(query, min_len=bm25.MIN_TERM_LEN)
    f = S.TurnFilter(
        org="o",
        namespaces=["n"],
        reach=everyone("n"),
        narrow="any",
        narrow_tokens=tokens,
        saved_only=True,
    )
    scoring = S.Scoring(tokens=tokens, idfs=[bm25.idf(df[t], n) for t in tokens], avgdl=avgdl)
    return await S.rank_conversations(f, scoring, window=window, order="relevance", ch=ch)


@pytest.mark.parametrize("term", ["INC-48213", "events_raw123", "S3Bucket", "İSTANBUL", "ΣΟΣ.A"])
async def test_query_and_turn_tokenization_agree(term: str) -> None:
    ch = _SqlClient(
        f"VALUES ('o','n','a','c','m','assistant',concat(repeat('filler ',400),'{term}'),'u',true)"
    )
    tokens = bm25.query_tokens(term, min_len=bm25.MIN_TERM_LEN)
    rows = await _rank(ch, term, df=dict.fromkeys(tokens, 1), n=1, avgdl=400)
    assert [r["msg_id"] for r in rows] == ["m"] and rows[0]["lexical"] > 0


async def test_the_score_is_okapi_bm25_over_the_whole_turn() -> None:
    ch = _SqlClient(
        "VALUES ('o','n','a','c','one','assistant','needle needle spare','u',true),"
        "('o','n','a','c','two','user','needle spare spare','u',true),"
        "('o','n','a','c','none','assistant','spare spare spare','u',true),"
        "('o','n','a','c','tool','tool','needle needle needle','u',true)"
    )
    rows = await _rank(ch, "needle", df={"needle": 2}, n=3, avgdl=3)
    assert [r["msg_id"] for r in rows] == ["one", "two"]  # a tool turn is never searched
    expected = [bm25.term(tf, bm25.idf(2, 3), dl=3, avgdl=3) for tf in (2, 1)]
    assert [r["lexical"] for r in rows] == pytest.approx(expected)
    assert [r["said"] for r in rows] == ["assistant", "user"]


async def test_a_turn_two_agents_logged_is_one_row() -> None:
    ch = _SqlClient(
        "VALUES ('o','n','a','c','m','user','deploy now','u',true),"
        "('o','n','b','c','m','user','deploy now','u',true),"
        "('o','n','b','c','m','user','deploy later','u',true)"
    )
    rows = await _rank(ch, "deploy", df={"deploy": 2}, n=2, avgdl=2)
    assert len(rows) == 2 and len({r["h"] for r in rows}) == 2


async def test_long_turns_and_many_query_terms_fit_the_statement_memory_limit() -> None:
    ch = _SqlClient(
        "SELECT 'o','n','a','c',toString(number),'assistant',"
        "concat(repeat('some saved answer about deployments and events. ',2499),'needle'),"
        "'u',true FROM numbers(8)"
    )
    query = "needle " + " ".join(f"word{i}" for i in range(15))
    tokens = bm25.query_tokens(query, min_len=bm25.MIN_TERM_LEN)
    rows = await _rank(ch, query, df=dict.fromkeys(tokens, 1), n=8, avgdl=17_500, window=1)
    assert len(rows) == 1 and rows[0]["lexical"] > 0


async def test_a_phrase_matches_its_words_in_order_at_word_bounds() -> None:
    ch = _SqlClient(
        "VALUES ('o','n','a','c','in','user','the Connection\\n reset again','u',true),"
        "('o','n','a','c','apart','user','reset the connection','u',true),"
        "('o','n','a','c','inside','user','connection preset','u',true)"
    )
    f = S.TurnFilter(
        org="o",
        namespaces=["n"],
        reach=everyone("n"),
        phrase_tokens=["connection", "reset"],
        phrase_re=r"\bconnection\s+reset\b",
    )
    rows = await S.rank_conversations(f, None, window=10, order="recent", ch=ch)
    assert [r["msg_id"] for r in rows] == ["in"]


async def test_turn_numbers_count_deleted_turns_and_serve_live_ones() -> None:
    ch = _SqlClient(
        "VALUES ('o','n','a','c','m1','user','first','u',false),"
        "('o','n','b','c','m1','user','first','u',false),"
        "('o','n','a','c','m2','tool','tool output','u',false),"
        "('o','n','a','c','m3','assistant','gone','u',false),"
        "('o','n','a','c','m4','assistant','last','u',false)"
    )
    ch.setup.append(
        "ALTER TABLE loom.conversations UPDATE tombstoned_at = now() WHERE msg_id = 'm3' "
        "SETTINGS mutations_sync = 2"
    )
    keys = [("n", "c", m) for m in ("m1", "m3", "m4")]
    rows = await S.conversation_turn_numbers("o", keys, ch=ch)
    # one row per turn however many agents logged it; m3 keeps its number but is not served
    assert sorted((r["msg_id"], r["n"], r["turn_text"]) for r in rows) == [
        ("m1", 1, "first"),
        ("m4", 3, "last"),
    ]
