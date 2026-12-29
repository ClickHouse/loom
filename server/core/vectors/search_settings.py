"""The `SETTINGS` fragment every vector-ranked read carries, for every plane (memory,
code, knowledge, tracker): the concurrent-read threshold, and the codes-first read where it
applies."""

from __future__ import annotations

import struct


def codes_first_applies(
    *,
    table: str,
    quantized: bool | None = None,
    column: str = "embedding",
) -> bool:
    """Whether a vector-ranked read of `table`.`column` reads codes first.

    `quantized`: None = the deployment default (`vector_search_quantized_codes`);
    False keeps the codes flag out of this statement whatever the deployment says
    (the main fact leg while its table carries patch parts); True still needs the
    deployment switch: a cell that holds codes-first off reads full precision.

    `table` / `column`: the vector the statement ranks on.
    The deployment default also requires that column to carry a
    `Quantized(...)` codec and the table to be free of patch parts
    (`vector_codes_state.codes_apply`) — the two conditions under which the
    flag reads less, not the same or more."""
    from server.settings import settings

    if not settings.vector_search_quantized_codes:
        return False
    if quantized is None:
        from server.core.vectors.codes_state import codes_apply

        return codes_apply(table, column)
    return quantized


def vector_search_settings(
    *,
    limit: int,
    table: str,
    fetch_multiplier: float | None = None,
    quantized: bool | None = None,
    column: str = "embedding",
) -> str:
    """The `SETTINGS ...` fragment for a vector-ranked read, or "" when it sends none.

    A scan reads no vector-similarity index. It sends the concurrent-read threshold and,
    where it applies, the codes-first read:
    - `merge_tree_min_rows_for_concurrent_read`, from
      `vector_scan_concurrent_read_min_rows` while that is above 0: below the
      engine's default of 163,840 rows ClickHouse reads a range on one thread, so a
      scope's whole scan of fewer rows ran on one core. The statement returns the same
      rows, except among rows tied on distance at its LIMIT: which of those it keeps
      depends on how the threads split the read, as on a scope past that default.
    - The codes-first read where it applies (`codes_first_applies`, which takes
      `quantized`, `table` and `column`): `vector_search_use_quantized_codes = 1`
      with its shortlist size, `vector_search_index_fetch_multiplier`.
    Callers append this to a query that already ends in `ORDER BY <bare
    cosineDistance(col, ref)> ASC LIMIT n` — see the note below on why that shape is
    not negotiable. A caller that branches on the codes-first read asks
    `codes_first_applies`, never whether this fragment is empty.

    `limit`: the statement's LIMIT. `fetch_multiplier`: the shortlist is LIMIT x this, and
    at least `vector_search_quantized_min_shortlist` rows (`shortlist_multiplier`); None
    reads the multiplier of the column's vector class (`classes.codes_first_multiplier`).
    """
    from server.settings import settings

    parts = []
    rows = int(settings.vector_scan_concurrent_read_min_rows)
    if rows > 0:
        parts.append(f"merge_tree_min_rows_for_concurrent_read = {rows}")
    if codes_first_applies(quantized=quantized, table=table, column=column):
        if fetch_multiplier is None:
            # A leg whose top hits need another shortlist passes its own multiplier.
            from server.core.vectors.index.classes import class_of, codes_first_multiplier

            fetch_multiplier = codes_first_multiplier(class_of(table, column))
        # With a `Quantized(...)` codec on the column this turns the scan into codes-first +
        # full-precision rescore of LIMIT x multiplier candidates; without a codec it is a
        # no-op (measured 95 vs 96 ms, identical rows).
        multiplier = shortlist_multiplier(limit, fetch_multiplier)
        parts.append(f"vector_search_index_fetch_multiplier = {multiplier}")
        parts.append("vector_search_use_quantized_codes = 1")
    return f"SETTINGS {', '.join(parts)}" if parts else ""


def shortlist_multiplier(limit: int, fetch_multiplier: float) -> float:
    """The `vector_search_index_fetch_multiplier` a codes-first read of `limit` rows sends
    at this deployment's `vector_search_quantized_min_shortlist` (`shortlist_multiplier_at`)."""
    from server.settings import settings

    return shortlist_multiplier_at(
        limit, fetch_multiplier, settings.vector_search_quantized_min_shortlist
    )


def shortlist_multiplier_at(limit: int, fetch_multiplier: float, floor: int) -> float:
    """The `vector_search_index_fetch_multiplier` a codes-first read of `limit` rows sends
    under a shortlist floor of `floor` rows: `fetch_multiplier`, raised so that the
    shortlist ClickHouse rescores, LIMIT x this, holds at least `floor` rows. A short LIMIT
    at a small multiplier rescores too few rows to keep the exact top hits."""
    rows = max(limit, 1)
    # ClickHouse holds the multiplier as a Float32 and truncates LIMIT x it
    (held,) = struct.unpack("f", struct.pack("f", fetch_multiplier))
    if rows * held >= floor:
        return fetch_multiplier
    # half a row over the floor survives that rounding; ClickHouse refuses a multiplier
    # above 1000
    return min((floor + 0.5) / rows, 1000.0)


# Why every vector-ranked query in this codebase orders by a BARE distance
# expression, ASC, as the ONLY sort key — and reconstructs similarity in
# Python instead of in SQL.
# CH's vector-search optimizations (both the `vector_similarity` index path and
# the newer `Quantized(...)` two-stage codec path) pattern-match a rigid query
# plan: LimitStep -> SortingStep -> ExpressionStep -> [FilterStep] ->
# ReadFromMergeTree. They bail out when
#   - the sort has more than one key          (`ORDER BY d ASC, ts DESC`)
#   - the sort key is not a bare distance call (`1.0 - cosineDistance(...)`)
#   - the direction is DESC for cosineDistance/L2Distance
#   - anything else sits between LIMIT and the read: `LIMIT n BY x`, a window
#     function, a GROUP BY, a subquery boundary
# so a query written any other way is permanently brute-force no matter what
# index or codec the table carries. `1.0 - cosineDistance(...) AS sim ... ORDER
# BY sim DESC` fails on two counts at once.
