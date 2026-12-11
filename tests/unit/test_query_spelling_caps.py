"""The spelling lookup's caps and bounds never make a rewrite full counts
reject: under COUNT_CAP the capped counts decide as full ones, at the cap a
word is rewritten or kept as typed, and a stopped or refused read only keeps."""

from __future__ import annotations

import asyncio
import random
import re
from collections import Counter
from typing import Any

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.memory.domain.query_spelling import (
    COUNT_CAP,
    MIN_ROWS,
    MIN_WORD_LEN,
    is_identifier_case,
    pick_spellings,
    plain_cap,
)
from server.memory.domain.search_types import SearchQuery
from server.memory.store.query_spellings import spelling_rows

TOK = "json"
SPELLINGS = ["json", "Json", "JSON", "JSon", "jSON"]
REFUSED = Exception("Code: 158. DB::Exception: too many rows. (TOO_MANY_ROWS)")


class CorpusCH:
    """Answers the store's statements over `rows` (each row: its spellings of
    TOK), honouring each statement's LIMIT. `stop_at` cuts the identifier read
    short, as its time bound does; `refuse_plain` refuses the plain read."""

    def __init__(self, rows: list[set[str]], stop_at: int | None = None, refuse_plain=False):
        self.rows, self.stop_at, self.refuse_plain = rows, stop_at, refuse_plain

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "content_excerpt_cased" in sql:
            limit = int(re.search(r"LIMIT (\d+)\)", sql).group(1))
            if self.stop_at is not None:
                limit = min(limit, self.stop_at)
            hits = [
                (i, sorted(s for s in row if is_identifier_case(s)))
                for i, row in enumerate(self.rows)
            ]
            return [
                {
                    "tok": 0,
                    **dict.fromkeys(("agent", "user_id", "session_id", "scope"), "-"),
                    "embedding_model": "m",
                    "memory_key": f"k{i}",
                    "version": 1,
                    "spellings": cased,
                }
                for i, cased in hits
                if cased
            ][:limit]
        if "content_excerpt_plain" in sql:
            if self.refuse_plain:
                raise REFUSED
            limit = int(re.search(r"LIMIT (\d+)", sql).group(1))
            uses = [s for row in self.rows for s in sorted(row) if s in (TOK, TOK.capitalize())]
            return [{"spelling": s, "n": n} for s, n in Counter(uses[:limit]).items()]
        return []  # no key has a newer version


def _full(rows: list[set[str]]) -> dict[str, int]:
    return dict(Counter(s for row in rows for s in row))


def _capped(ch: CorpusCH) -> dict[str, int]:
    q = SearchQuery(
        org="o",
        namespace="n",
        scope="private",
        agent="*",
        embedding_model="m",
        query_vec=[],
        top_k=0,
    )
    return asyncio.run(spelling_rows(ch, q, [TOK]))


def _corpus(rng: random.Random, cased_rows: int) -> list[set[str]]:
    """`cased_rows` rows with an identifier spelling, some with a second one
    or a plain one beside it, and a random number of plain rows."""
    rows: list[set[str]] = []
    for _ in range(cased_rows):
        row = {rng.choice(SPELLINGS[2:])}
        if rng.random() < 0.2:
            row.add(rng.choice(SPELLINGS))
        rows.append(row)
    rows += [{rng.choice(SPELLINGS[:2])} for _ in range(rng.choice([0, 1, 3, 20, 40, 200]))]
    rng.shuffle(rows)
    return rows


def _seeds() -> range:
    return range(300)


def test_capped_counts_decide_as_full_counts_below_the_cap():
    for seed in _seeds():
        rng = random.Random(seed)
        rows = _corpus(rng, rng.randrange(0, COUNT_CAP))
        assert pick_spellings([TOK], _capped(CorpusCH(rows))) == pick_spellings(
            [TOK], _full(rows)
        ), seed


def test_at_the_cap_a_word_is_rewritten_or_kept_as_typed():
    for seed in _seeds():
        rng = random.Random(seed)
        rows = _corpus(rng, rng.randrange(COUNT_CAP, 3 * COUNT_CAP))
        counts = _capped(CorpusCH(rows))
        cased = {s: n for s, n in counts.items() if is_identifier_case(s)}
        best, n = max(cased.items(), key=lambda kv: (kv[1], kv[0]))
        full = _full(rows)
        plain = full.get(TOK, 0) + full.get(TOK.capitalize(), 0)
        picked = pick_spellings([TOK], counts)
        if n >= MIN_ROWS and plain < plain_cap(n):
            assert picked == {TOK: best}, seed
        if picked:
            assert pick_spellings([TOK], full), seed


@pytest.mark.parametrize("refuse_plain", [False, True])
def test_a_stopped_read_only_keeps(refuse_plain):
    for seed in _seeds():
        rng = random.Random(seed)
        rows = _corpus(rng, rng.randrange(0, 3 * COUNT_CAP))
        ch = CorpusCH(rows, stop_at=rng.randrange(0, COUNT_CAP), refuse_plain=refuse_plain)
        picked = pick_spellings([TOK], _capped(ch))
        if picked:
            assert pick_spellings([TOK], _full(rows)), seed
            assert not refuse_plain, seed


def test_the_word_columns_use_min_word_len():
    sql = (MIGRATIONS_DIR / "185_memory_spelling_word_indexes.sql").read_text()
    lengths = re.findall(r"\[A-Za-z\]\{(\d+),\}", sql)
    assert lengths and {int(n) for n in lengths} == {MIN_WORD_LEN}
