"""A multi-branch repository's recomputed lexical statistics: the read a member's lexical
leg scores with (`SearchMixin.term_stats`).

The store keeps one generation of statistics per recompute in `loom.code_store_term_df`
(migration 234), counting only the chunks an eligible member names. A member has no
statistics rows of its own.
"""

from __future__ import annotations

from typing import Any

TERM_DF_TABLE = "loom.code_store_term_df"


async def store_term_stats(
    ch: Any, org: str, store: str, tokens: list[str]
) -> tuple[dict[str, int], int, float] | None:
    """(df per token, N, avgdl) from the store's newest whole generation of statistics
    (the newest generation with a `''` row); None before the first recompute."""
    rows = await ch.query_all(
        f"""
        SELECT term, df, avgdl
        FROM {TERM_DF_TABLE}
        WHERE org = {{org:String}} AND namespace = {{store:String}}
          AND term IN {{terms:Array(String)}}
          AND generation = (
            SELECT max(generation) FROM {TERM_DF_TABLE}
            WHERE org = {{org:String}} AND namespace = {{store:String}} AND term = '')
        """,
        {"org": org, "store": store, "terms": ["", *tokens]},
    )
    totals = next((r for r in rows if r["term"] == ""), None)
    if totals is None:
        return None
    return (
        {str(r["term"]): int(r["df"]) for r in rows if r["term"] != ""},
        int(totals["df"]),
        float(totals["avgdl"] or 0.0),
    )
