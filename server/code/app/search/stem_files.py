"""Find indexed definitions in files named by a prose question."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from server.code.app.search.entries import _PAGE_RESERVE_MS, lead_units
from server.code.app.search.preview import preview_source_path
from server.code.app.search.priors import (
    _QUERY_STOPWORDS,
    _noise_path,
    asks_for_implementation,
    is_orientation_query,
)
from server.code.app.search.state import _SearchState
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.idents import spelled_names
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo
from server.observability import degradations

log = logging.getLogger(__name__)

# Symbol kinds a definition can have. `class_skeleton` is a chunk kind, not one of these.
_KINDS = frozenset(
    {
        "function",
        "method",
        "const",
        "class",
        "struct",
        "interface",
        "type",
        "enum",
        "trait",
        "record",
    }
)
_MAX_KEYWORDS = 3  # not a setting: bounds the alternatives in one file-name match
_MAX_FILES = 3  # not a setting: bounds the paths in one batch of definition chunks
_LISTED = 20
_CHUNKS = 40


def question_keywords(query: str) -> list[str]:
    """Content words of a question that can name a source file, in order."""
    if is_orientation_query(query) or not asks_for_implementation(query):
        return []
    if spelled_names(query, 1)[0]:
        return []
    words: list[str] = []
    for token in code_tokens(query):
        if not 3 <= len(token) <= 80 or token in _QUERY_STOPWORDS or token in words:
            continue
        words.append(token)
        if len(words) == _MAX_KEYWORDS:
            break
    return words


def _stem(path: str) -> str:
    return path.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()


def _matches(word: str, name: str) -> bool:
    return name.rsplit("::", 1)[-1].lstrip("_~$").lower() == word


def _source_file(path: str) -> bool:
    # A case-insensitive file match must still honor case-sensitive test names and globs.
    return all(
        preview_source_path(p) and not _noise_path(p, prose=True) and not is_ci_or_docs_path(p)
        for p in dict.fromkeys((path, path.lower()))
    )


async def _definitions(
    repo: CodeRepo, org: str, ns: str, model: str, words: list[str]
) -> dict[str, dict[str, Any]]:
    # The case-insensitive match belongs to this search only. Keep code.files case-sensitive.
    pattern = r"(?i)(^|/)(" + "|".join(map(re.escape, words)) + r")\.[^./]+$"
    rows, _ = await repo.list_files(org, ns, glob_re=pattern, limit=_LISTED)
    paths = [r["path"] for r in rows if _stem(r["path"]) in words and _source_file(r["path"])]
    if not paths:
        return {}
    paths.sort(key=lambda p: words.index(_stem(p)))
    outlines, _ = await repo.outline_rows_for_paths(
        org, ns, paths, kinds=tuple(sorted(_KINDS)), max_rows=400
    )
    symbols = {
        path: {
            r["symbol_id"]
            for r in outlines.get(path, [])
            if r["kind"] in _KINDS and _matches(_stem(path), r["name"])
        }
        for path in paths
    }
    selected = [path for path in paths if symbols[path]][:_MAX_FILES]
    if not selected:
        return {}
    chunks = await repo.chunks_for_paths(org, ns, model, selected, per_path=_CHUNKS)
    found = {}
    for path in selected:
        # A header or a suffix match cannot stand in for the defining chunk.
        matches = [
            row
            for row in chunks
            if row["path"] == path
            and not symbols[path].isdisjoint(row["symbol_ids"])
            and _matches(_stem(path), row["scope"])
        ]
        if matches:
            chosen = max(matches, key=lambda row: row["kind"] == "function")
            found[str(chosen["chunk_id"])] = chosen
    return found


async def stem_definitions(
    repo: CodeRepo, org: str, ns: str, st: _SearchState, query: str
) -> dict[str, dict[str, Any]]:
    """Read at most one file list, one outline batch and one chunk batch."""
    if (
        not st.model
        or st.result.abstain
        or st.result.partial
        or st.definition_rows
        or st.history_units
        or st.history_section
    ):
        return {}
    words = question_keywords(query)
    if not words:
        return {}
    budget = st.result.budget
    seconds = None if budget is None else (budget.left_ms() - _PAGE_RESERVE_MS) / 1000
    if seconds is not None and seconds <= 0:
        st.definitions_cut = "file definitions skipped"
        return {}
    bound = asyncio.timeout(seconds)
    try:
        async with bound:
            return await _definitions(repo, org, ns, st.model, words)
    except Exception as e:  # noqa: BLE001 — optional file hints must not fail the search
        if bound.expired():
            st.definitions_cut = "file definitions cut at the deadline"
        else:
            degradations.partial("code_index", "stem_lookup_dropped", e)
        log.debug("file definitions skipped: %s", e)
        return {}


def include_definitions(
    rows: dict[str, dict[str, Any]], ranked: list[CodeUnit], symbols: dict[str, list[str]]
) -> None:
    """Only new chunks need a unit and a place in the shared fan-in read."""
    for key, row in rows.items():
        if key not in symbols:
            unit = unit_from_chunk(row)
            unit.via = "definition"
            ranked.append(unit)
            symbols[key] = [str(s) for s in row["symbol_ids"]]


def lead_definitions(rows: dict[str, dict[str, Any]], ranked: list[CodeUnit]) -> list[CodeUnit]:
    """Move the original units, retaining their leg ranks, fan-in and provenance."""
    matches = {unit.unit_id: unit for unit in ranked if unit.unit_id in rows}
    lead = [matches[key] for key in rows if key in matches]
    return lead_units([u.path for u in lead], lead + [u for u in ranked if u.unit_id not in rows])
