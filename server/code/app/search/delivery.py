"""Verify caller-reported visible source against this repository's index."""

from __future__ import annotations

import asyncio
import re
import time

from starlette.exceptions import HTTPException

from server.code.api.models_search import CodeDeliveredRange
from server.code.app.search.priors import query_names_file
from server.code.app.search.state import _SearchState
from server.code.app.stable_head import at_stable_head
from server.code.domain.focus import covered_fraction
from server.code.domain.idents import spelled_names
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo
from server.core import ch
from server.core.errors import BackendUnavailableError, LoomServerError, OverloadedError
from server.observability import degradations

_RECHECK = re.compile(
    r"\b(?:verify|check|inspect|read|review|re-?(?:read|check|visit|verify)|again|repeat|"
    r"independent(?:ly)?|confirm)\b",
    re.I,
)
_MAX_SECONDS = 0.1  # not a setting: the most a tie breaker can spend on verification
_PAGE_RESERVE_MS = 50  # not a setting: leave the last slice of the deadline for serving


def eligible(query: str, report: str) -> bool:
    """Check the original text before search trims a report."""
    return not any(
        _RECHECK.search(text) or query_names_file(text) or spelled_names(text, limit=1)[0]
        for text in (query, report)
        if text
    )


async def overlap(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    hints: list[CodeDeliveredRange],
) -> list[float] | None:
    """One batch of live file metadata for paths already in the ranked pool.
    Unchanged files can have an indexed_commit older than the published head."""
    paths = {u.path for u in ranked if 1 <= u.start_line <= u.end_line}
    candidates = [r for r in hints if r.path in paths]
    if not candidates:
        return None

    attempted = False

    async def build(head: str) -> tuple[list[float], int]:
        nonlocal attempted
        # The ranking came from one search. A new head needs a new candidate pool.
        if attempted:
            raise OverloadedError("Index changed while checking visible code ranges.")
        attempted = True
        current = [r for r in candidates if r.commit == head]
        wanted = sorted({r.path for r in current})
        rows = await repo.file_rows_for_paths(org, ns, wanted) if wanted else {}
        intervals: dict[str, set[tuple[int, int]]] = {}
        for hint in current:
            row = rows.get(hint.path)
            if (
                row
                and row.get("indexed_commit")
                and row.get("index_error") == ""
                and hint.blob_sha == row.get("blob_sha")
                and hint.end_line <= row.get("loc", 0)
            ):
                intervals.setdefault(hint.path, set()).add((hint.start_line, hint.end_line))
        fractions = [
            covered_fraction(u, intervals[u.path])
            if u.path in intervals and u.end_line <= rows[u.path]["loc"]
            else 0.0
            for u in ranked
        ]
        return fractions, sum(map(len, intervals.values()))

    budget = st.result.budget
    seconds = _MAX_SECONDS
    if budget is not None:
        seconds = min(seconds, (budget.left_ms() - _PAGE_RESERVE_MS) / 1000)
        if seconds <= 0:
            # What is left belongs to serving the page: nothing is read.
            st.work["overlap_unavailable"] = 1
            budget.drop("visible ranges skipped")
            return None
    started = time.monotonic()
    try:
        with (
            ch.stops_when_cut(),
            ch.statement_timeout(seconds),
            ch.statement_ceilings(
                max_rows_to_read=250_000,
                max_bytes_to_read=32_000_000,
                max_result_rows=128,
                max_result_bytes=256_000,
            ),
        ):
            async with asyncio.timeout(seconds):
                (fractions, count), head, kept = await at_stable_head(
                    repo, org, ns, build, what="checking visible code ranges"
                )
        if not kept or time.monotonic() - started >= seconds:
            raise TimeoutError
    except Exception as exc:
        # A failed optional check keeps the order. Refusals must reach the caller.
        if isinstance(exc, (PermissionError, HTTPException, LoomServerError)) and not isinstance(
            exc, (BackendUnavailableError, OverloadedError)
        ):
            raise
        st.work["overlap_unavailable"] = 1
        if isinstance(exc, TimeoutError) and budget is not None and seconds < _MAX_SECONDS:
            # The request's deadline set this bound: the budget working, not a fallback.
            budget.drop("visible ranges cut at the deadline")
        else:
            degradations.partial("code_index", "overlap_unavailable", exc)
        return None
    st.work["delivered_ranges"] = count
    st.work["overlap_units"] = sum(f > 0 for f in fractions)
    st.result.delivery_head = head
    return fractions
