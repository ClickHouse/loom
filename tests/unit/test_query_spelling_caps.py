"""The spelling lookup's caps and bounds against full counts of the latest
versions: under COUNT_CAP the capped counts pick what full ones pick, stale
votes included; at the cap a word is rewritten or kept as typed; and a
stopped or refused read never makes a rewrite full counts reject, though a
stopped one may pick another identifier spelling when two compete."""

from __future__ import annotations

import asyncio
import random
import re
from collections import Counter
from typing import Any

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.memory.domain.query_spelling import (
    MIN_ROWS,
    MIN_WORD_LEN,
    pick_spellings,
    plain_cap,
)
from server.memory.domain.search_types import SearchQuery
from server.memory.store.query_spellings import spelling_rows
from server.settings import settings

COUNT_CAP = settings.memory_search_spelling_count_cap

TOK = "json"
SPELLINGS = ["json", "Json", "JSON", "JSon", "jSON"]
REFUSED = Exception("Code: 158. DB::Exception: too many rows. (TOO_MANY_ROWS)")


def _cased(row: set[str]) -> list[str]:
    return sorted(s for s in row if any(c.isupper() for c in s[1:]))


class CorpusCH:
    """Answers the store's statements over `rows` (each row: its spellings of
    TOK), honouring each statement's LIMIT. A row in `stale` is a superseded
    version whose newer one lacks the word: FINAL with exact mode off still
    returns it, and the version check reports the newer one. `stop_at` cuts
    the identifier read short, as its time bound does; `refuse_plain` refuses
    the plain read."""

    def __init__(
        self,
        rows: list[set[str]],
        stale: set[int] | None = None,
        stop_at: int | None = None,
        refuse_plain: bool = False,
    ):
        self.rows, self.stale = rows, stale or set()
        self.stop_at, self.refuse_plain = stop_at, refuse_plain

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "content_excerpt_cased" in sql:
            limit = params["cased_limit"]
            if self.stop_at is not None:
                limit = min(limit, self.stop_at)
            return [
                {
                    "tok": 0,
                    **dict.fromkeys(("agent", "user_id", "session_id", "scope"), "-"),
                    "embedding_model": "m",
                    "memory_key": f"k{i}",
                    "version": 1,
                    "spellings": _cased(row),
                }
                for i, row in enumerate(self.rows)
                if _cased(row)
            ][:limit]
        if "content_excerpt_plain" in sql:
            if self.refuse_plain:
                raise REFUSED
            limit = int(re.search(r"LIMIT (\d+)", sql).group(1))
            uses = [s for row in self.rows for s in sorted(row) if s in (TOK, TOK.capitalize())]
            return [{"spelling": s, "n": n} for s, n in Counter(uses[:limit]).items()]
        wanted = {k[-1] for k in params["keys"]}
        return [
            {
                "agent": "-",
                "user_id": "-",
                "session_id": "-",
                "scope": "-",
                "embedding_model": "m",
                "memory_key": f"k{i}",
                "newest": 2,
            }
            for i in sorted(self.stale)
            if f"k{i}" in wanted
        ]


def _full(rows: list[set[str]], stale: set[int] = frozenset()) -> dict[str, int]:
    return dict(Counter(s for i, row in enumerate(rows) if i not in stale for s in row))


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


def _corpus(rng: random.Random, cased_rows: int) -> tuple[list[set[str]], set[int]]:
    """`cased_rows` rows with an identifier spelling, some with a second one
    or a plain one beside it, some of them stale, and a random number of plain
    rows. A stale row holds identifier spellings only: a stale plain vote is
    left unchecked, and it can only keep a word as typed."""
    rows: list[tuple[set[str], bool]] = []
    stale_share = rng.choice([0.0, 0.2, 0.5])
    for _ in range(cased_rows):
        row = {rng.choice(SPELLINGS[2:])}
        if rng.random() < 0.2:
            row.add(rng.choice(SPELLINGS))
        rows.append((row, not row & set(SPELLINGS[:2]) and rng.random() < stale_share))
    rows += [({rng.choice(SPELLINGS[:2])}, False) for _ in range(rng.choice([0, 1, 3, 20, 40]))]
    rng.shuffle(rows)
    return [row for row, _ in rows], {i for i, (_, stale) in enumerate(rows) if stale}


def _seeds() -> range:
    return range(300)


def test_capped_counts_pick_as_full_counts_below_the_cap():
    for seed in _seeds():
        rng = random.Random(seed)
        rows, stale = _corpus(rng, rng.randrange(0, COUNT_CAP))
        assert pick_spellings([TOK], _capped(CorpusCH(rows, stale))) == pick_spellings(
            [TOK], _full(rows, stale)
        ), seed


def test_a_lower_cap_leaves_a_word_as_typed_when_its_lead_is_below_two_to_one(monkeypatch):
    ch = CorpusCH([{"JSON"}] * 6 + [{"json"}] * 2)
    assert pick_spellings([TOK], _capped(ch)) == {TOK: "JSON"}

    monkeypatch.setattr(settings, "memory_search_spelling_count_cap", 3)
    assert pick_spellings([TOK], _capped(ch)) == {}


def test_two_spellings_with_stale_rows_pick_as_full_counts():
    # Four JSon rows, two of them stale, against three current JSON rows:
    # the full counts pick JSON, 3 to 2.
    rows = [{"JSon"}] * 4 + [{"JSON"}] * 3
    for stale in ({0, 1}, {2, 3}, set()):
        want = pick_spellings([TOK], _full(rows, stale))
        assert pick_spellings([TOK], _capped(CorpusCH(rows, stale))) == want
    assert pick_spellings([TOK], _full(rows, {0, 1})) == {TOK: "JSON"}


def test_at_the_cap_a_word_is_rewritten_or_kept_as_typed():
    for seed in _seeds():
        rng = random.Random(seed)
        rows, stale = _corpus(rng, rng.randrange(COUNT_CAP, 3 * COUNT_CAP))
        counts = _capped(CorpusCH(rows, stale))
        full = _full(rows, stale)
        picked = pick_spellings([TOK], counts)
        cased = {s: n for s, n in counts.items() if _cased({s})}
        best, n = max(cased.items(), key=lambda kv: (kv[1], kv[0]), default=("", 0))
        plain = full.get(TOK, 0) + full.get(TOK.capitalize(), 0)
        if n >= MIN_ROWS and plain < plain_cap(n):
            assert picked == {TOK: best}, seed
        if picked:
            assert pick_spellings([TOK], full), seed


@pytest.mark.parametrize("refuse_plain", [False, True])
def test_a_stopped_read_rewrites_only_what_full_counts_rewrite(refuse_plain):
    for seed in _seeds():
        rng = random.Random(seed)
        rows, stale = _corpus(rng, rng.randrange(0, 3 * COUNT_CAP))
        ch = CorpusCH(rows, stale, stop_at=rng.randrange(0, COUNT_CAP), refuse_plain=refuse_plain)
        picked = pick_spellings([TOK], _capped(ch))
        if picked:
            assert pick_spellings([TOK], _full(rows, stale)), seed
            assert not refuse_plain, seed


def test_the_word_columns_use_min_word_len():
    sql = (MIGRATIONS_DIR / "185_memory_spelling_word_indexes.sql").read_text()
    lengths = re.findall(r"\[A-Za-z\]\{(\d+),\}", sql)
    assert lengths and {int(n) for n in lengths} == {MIN_WORD_LEN}
