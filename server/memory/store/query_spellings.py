"""How the rows a search may read spell a set of lowercase words.

Each read is bounded: a word common in the namespace costs a capped slice of
its rows, never a scan. A word's rows are found through the text indexes on
`content_excerpt_cased` (its identifier spellings) and `content_excerpt_plain`
(its plain ones). The substring test is the only PREWHERE condition, so a part
written before those columns existed computes them only for the rows that
hold the word. Exact mode is off under FINAL: a key's newest version may sit
in a granule the index skipped, so the votes that can rewrite a word are
checked against each key's latest version instead."""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import Any

from server.core.ch_errors import error_code
from server.memory.domain.query_spelling import (
    CASED_READ_SHARE,
    COUNT_CAP,
    KEY_ROWS_BOUND,
    LEAD,
    MIN_ROWS,
    READ_ROWS_BOUND,
    WORD_PATTERN,
    plain_cap,
)
from server.memory.domain.search_sql import _build_where
from server.memory.domain.search_types import SearchQuery
from server.settings import settings

# TOO_MANY_ROWS: a read refused at its max_rows_to_read.
_ROW_BOUND_CODE = 158
_KEY = ("agent", "user_id", "session_id", "scope", "embedding_model", "memory_key")
Row = dict[str, Any]
Key = tuple[str, ...]
_KEYS_TYPE = "Array(Tuple(String, String, String, String, String, String))"


def _excerpt_settings(bound: str) -> str:
    """FINAL with the text index and without exact mode's re-reads of every
    overlapping part; the direct-read shortcut hands back an empty block under
    FINAL (code 10). One granule per block on two threads, so a LIMIT stops
    the read within a few granules of where it is met. `bound` stops the
    read."""
    return f"""SETTINGS
        use_skip_indexes_if_final = 1,
        use_skip_indexes_if_final_exact_mode = 0,
        query_plan_direct_read_from_text_index = 0,
        max_threads = 2,
        max_block_size = 256,
        {bound}"""


async def spelling_rows(ch: Any, q: SearchQuery, tokens: list[str]) -> dict[str, int]:
    """spelling -> rows that use it, for each word in `tokens`, over the rows
    `q`'s fact leg may read; a row counts once per spelling. Only
    `pick_spellings` reads it, and the counts are what it needs, not full:

    - Identifier spellings: at most COUNT_CAP rows per word, at their latest
      version under FINAL, and fewer when the read stops at its time bound.
      When the best spelling reaches MIN_ROWS, the rows of every spelling
      that could lead are checked to have no newer version, so the best of
      the checked counts is the one the full counts pick. Below MIN_ROWS a
      stale vote can stay; it rewrites nothing.
    - Plain spellings (the word in lowercase or with a leading capital), for a
      word whose best spelling reaches MIN_ROWS: at most plain_cap(n) uses,
      unchecked, since a stale plain vote can only keep the word as typed.

    A read refused at its row bound keeps its word as typed: a refused plain
    read answers plain_cap(n), a refused version check drops the word's
    identifier spellings. Any other error is raised."""
    if not tokens:
        return {}
    cased = await _cased_rows(ch, q, tokens, _cased_read_s())
    out: dict[str, int] = {}
    candidates = []
    for tok in tokens:
        counts = _counts(cased.get(tok, []))
        if counts and max(counts.values()) >= MIN_ROWS:
            candidates.append(tok)
        else:
            out.update(counts)
    if not candidates:
        return out
    # One plain read and its version checks per word, the words side by side.
    # The words share each bound, so a word whose read is refused keeps only
    # itself as typed.
    plain_bound = READ_ROWS_BOUND // len(candidates)
    key_bound = KEY_ROWS_BOUND // len(candidates)
    for counts in await asyncio.gather(
        *(_word_counts(ch, q, tok, cased[tok], plain_bound, key_bound) for tok in candidates)
    ):
        out.update(counts)
    return out


def _cased_read_s() -> float:
    """The identifier read's share of the lookup's deadline, so the plain
    reads and version checks after it still fit when an operator lowers it."""
    return round(settings.memory_search_spelling_lookup_timeout_s * CASED_READ_SHARE, 3)


async def _word_counts(
    ch: Any, q: SearchQuery, tok: str, rows: list[Row], plain_bound: int, key_bound: int
) -> dict[str, int]:
    """The counts of one word whose best identifier spelling in `rows` reaches
    MIN_ROWS: its plain uses, then its identifier spellings checked as far as
    the decision needs."""
    counts = _counts(rows)
    spelling, n = max(counts.items(), key=_rank)
    cap = plain_cap(n)
    out = await _plain_counts(ch, q, tok, cap, plain_bound)
    used = sum(out.values())
    if used >= cap:
        out[spelling] = n  # the plain uses keep the word as typed whatever n is
        return out
    current = await _current_counts(ch, q, rows, max(MIN_ROWS, LEAD * used), key_bound)
    if current is not None:
        out.update(current)
    return out


async def _current_counts(
    ch: Any, q: SearchQuery, rows: list[Row], need: int, bound: int
) -> dict[str, int] | None:
    """spelling -> how many of `rows` that use it are their key's latest
    version. The best spelling's first `need` rows are checked; when that does
    not settle which spelling leads with `need` or more, so are the other rows
    of the leader and of every spelling that could still overtake it. The
    answer's best is then the full checked counts' best, whenever either
    reaches `need`. None when a check is refused at `bound`: the votes stay
    unchecked and rewrite nothing."""
    spelling, _ = max(_counts(rows).items(), key=_rank)
    mine = [r for r in rows if spelling in r["spellings"]]
    batch = mine[:need]
    left = mine[need:] + [r for r in rows if spelling not in r["spellings"]]
    current: list[Row] = []
    while batch:
        try:
            newest = await _newest_versions(ch, q, batch, bound)
        except Exception as e:
            if error_code(e) != _ROW_BOUND_CODE:
                raise
            return None
        current += [r for r in batch if newest.get(_key(r), 0) <= int(r["version"])]
        counts = _counts(current)
        lead, n = max(counts.items(), key=_rank, default=("", 0))
        # The spellings whose unchecked rows could take them to the leader's
        # count, or to `need` while the leader is short of it.
        floor = max(need, n)
        reach = {s for s, more in _counts(left).items() if counts.get(s, 0) + more >= floor}
        if not reach - {lead} and (n >= need or lead not in reach):
            break
        reach.add(lead)  # a rival is checked against the leader's full count
        batch = [r for r in left if reach.intersection(r["spellings"])]
        left = [r for r in left if not reach.intersection(r["spellings"])]
    return _counts(current)


def _counts(rows: list[Row]) -> dict[str, int]:
    return dict(Counter(s for row in rows for s in row["spellings"]))


def _rank(item: tuple[str, int]) -> tuple[int, str]:
    """pick_spellings' order: the most rows, then the greatest spelling."""
    return item[1], item[0]


async def _cased_rows(
    ch: Any, q: SearchQuery, tokens: list[str], seconds: float
) -> dict[str, list[Row]]:
    """token -> up to COUNT_CAP rows holding an identifier spelling of it:
    each row's key, version and those spellings. The read stops after
    `seconds` and answers what it found by then: a lower bound on each count.
    A row bound cannot do that here: Loom's ClickHouse profile pins
    read_overflow_mode to 'throw', which refuses a word common in identifier
    case before it reads."""
    where, params = _build_where(q)
    params["word_re"] = WORD_PATTERN
    parts = []
    for i, tok in enumerate(tokens):
        params[f"t{i}"] = tok
        parts.append(
            f"""(
            SELECT {i} AS tok, e.agent AS agent, e.user_id AS user_id,
                   e.session_id AS session_id, e.scope AS scope,
                   e.embedding_model AS embedding_model, e.memory_key AS memory_key,
                   e.version AS version,
                   arrayDistinct(arrayFilter(
                       w -> lower(w) = {{t{i}:String}}
                            AND substring(w, 2) != lower(substring(w, 2)),
                       extractAll(e.content_excerpt, {{word_re:String}}))) AS spellings
            FROM loom.memory_embeddings AS e FINAL
            PREWHERE multiSearchAnyCaseInsensitive(e.content_excerpt, [{{t{i}:String}}])
            WHERE {" AND ".join(where)}
              AND hasAnyTokens(e.content_excerpt_cased, [{{t{i}:String}}])
              AND notEmpty(spellings)
            LIMIT {COUNT_CAP})"""
        )
    rows = await ch.query_all(
        f"""
        SELECT * FROM ({" UNION ALL ".join(parts)})
        {_excerpt_settings(f"max_execution_time = {seconds}, timeout_overflow_mode = 'break'")}
        """,
        params=params,
    )
    out: dict[str, list[Row]] = {}
    for r in rows:
        out.setdefault(tokens[int(r["tok"])], []).append(r)
    return out


async def _plain_counts(ch: Any, q: SearchQuery, tok: str, cap: int, bound: int) -> dict[str, int]:
    """`tok` and its capitalised form -> rows using each, stopped at `cap`
    uses in all. A count under `cap` is the full count; a read refused at
    `bound` answers `cap`, which keeps the word as typed."""
    where, params = _build_where(q)
    params.update(t=tok, T=tok.capitalize(), word_re=WORD_PATTERN)
    try:
        rows = await ch.query_all(
            f"""
            SELECT spelling, count() AS n
            FROM (
                SELECT arrayJoin(arrayDistinct(arrayFilter(
                           w -> w IN ({{t:String}}, {{T:String}}),
                           extractAll(e.content_excerpt, {{word_re:String}})))) AS spelling
                FROM loom.memory_embeddings AS e FINAL
                PREWHERE multiSearchAnyCaseInsensitive(e.content_excerpt, [{{t:String}}])
                WHERE {" AND ".join(where)}
                  AND hasAnyTokens(e.content_excerpt_plain, [{{t:String}}])
                LIMIT {cap}
            )
            GROUP BY spelling
            {_excerpt_settings(f"max_rows_to_read = {bound}, read_overflow_mode = 'throw'")}
            """,
            params=params,
        )
    except Exception as e:
        if error_code(e) != _ROW_BOUND_CODE:
            raise
        return {tok: cap}
    return {str(r["spelling"]): int(r["n"]) for r in rows}


async def _current_votes(
    ch: Any, q: SearchQuery, rows: list[Row], need: int, bound: int
) -> int | None:
    """How many of `rows` are their key's latest version, checking the first
    `need` rows and, when some of them are stale, the rest. None when a check
    is refused at `bound`: the votes stay unchecked and rewrite nothing."""
    current = 0
    for batch in (rows[:need], rows[need:]):
        if not batch or current >= need:
            break
        try:
            newest = await _newest_versions(ch, q, batch, bound)
        except Exception as e:
            if error_code(e) != _ROW_BOUND_CODE:
                raise
            return None
        current += sum(1 for r in batch if newest.get(_key(r), 0) <= int(r["version"]))
    return current


async def _newest_versions(ch: Any, q: SearchQuery, rows: list[Row], bound: int) -> dict[Key, int]:
    """key -> its newest version, for the keys of `rows` that have one above
    the oldest of theirs. Key columns and version only: no FINAL, no text."""
    rows_out = await ch.query_all(
        f"""
        SELECT agent, user_id, session_id, scope, embedding_model, memory_key,
               max(version) AS newest
        FROM loom.memory_embeddings
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (agent, user_id, session_id, scope, embedding_model, memory_key)
              IN {{keys:{_KEYS_TYPE}}}
          AND version > {{min_version:UInt64}}
        GROUP BY agent, user_id, session_id, scope, embedding_model, memory_key
        SETTINGS max_rows_to_read = {bound}, read_overflow_mode = 'throw'
        """,
        params={
            "org": q.org,
            "ns": q.namespace,
            "keys": [_key(r) for r in rows],
            "min_version": min(int(r["version"]) for r in rows),
        },
    )
    return {_key(r): int(r["newest"]) for r in rows_out}


def _key(row: Row) -> Key:
    return tuple(str(row[c]) for c in _KEY)
