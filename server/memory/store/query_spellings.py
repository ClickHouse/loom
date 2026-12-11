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

from collections import Counter
from typing import Any

from server.core.ch_errors import error_code
from server.memory.domain.query_spelling import (
    CASED_READ_S,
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

# TOO_MANY_ROWS: a read refused at its max_rows_to_read.
_ROW_BOUND_CODE = 158
_KEY = ("agent", "user_id", "session_id", "scope", "embedding_model", "memory_key")
Row = dict[str, Any]
Key = tuple[str, ...]
_KEYS_TYPE = "Array(Tuple(String, String, String, String, String, String))"
# The identifier read stops at its time bound and answers what it found: a
# lower bound on each count, which can only keep a word as typed. A row bound
# cannot do that here: Loom's ClickHouse profile pins read_overflow_mode to
# 'throw', which refuses a word common in identifier case before it reads.
_CASED_BOUND = f"max_execution_time = {CASED_READ_S}, timeout_overflow_mode = 'break'"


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
      When the best spelling reaches MIN_ROWS, only it is kept, counted over
      the keys checked to have no newer version (as many as the decision
      needs). Below MIN_ROWS a stale vote can stay; it rewrites nothing.
    - Plain spellings (the word in lowercase or with a leading capital), for a
      word whose best spelling reaches MIN_ROWS: at most plain_cap(n) uses,
      unchecked, since a stale plain vote can only keep the word as typed.

    A read refused at its row bound keeps its word as typed: a refused plain
    read answers plain_cap(n), a refused version check drops the word's
    identifier spellings. Any other error is raised."""
    if not tokens:
        return {}
    cased = await _cased_rows(ch, q, tokens)
    out: dict[str, int] = {}
    best: dict[str, tuple[str, int]] = {}
    for tok in tokens:
        counts = Counter(s for row in cased.get(tok, []) for s in row["spellings"])
        if not counts:
            continue
        spelling, n = max(counts.items(), key=lambda kv: (kv[1], kv[0]))
        if n < MIN_ROWS:
            out.update(counts)
        else:
            best[tok] = (spelling, n)
    if not best:
        return out
    # One statement per word, sharing one bound, so a word whose plain read
    # is refused keeps only itself as typed.
    plain_bound = READ_ROWS_BOUND // len(best)
    key_bound = KEY_ROWS_BOUND // len(best)
    for tok, (spelling, n) in best.items():
        cap = plain_cap(n)
        plain = await _plain_counts(ch, q, tok, cap, plain_bound)
        out.update(plain)
        used = sum(plain.values())
        if used >= cap:
            out[spelling] = n  # the plain uses keep the word as typed whatever n is
            continue
        rows = [r for r in cased[tok] if spelling in r["spellings"]]
        current = await _current_votes(ch, q, rows, max(MIN_ROWS, LEAD * used), key_bound)
        if current:
            out[spelling] = current
    return out


async def _cased_rows(ch: Any, q: SearchQuery, tokens: list[str]) -> dict[str, list[Row]]:
    """token -> up to COUNT_CAP rows holding an identifier spelling of it:
    each row's key, version and those spellings. The read stops at its time
    bound and answers what it found by then."""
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
        {_excerpt_settings(_CASED_BOUND)}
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
