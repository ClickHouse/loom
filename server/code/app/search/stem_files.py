"""A source file named for a word of a prose question.

"how does zod parse a schema" does not spell `parse` as a symbol, so the
definition leg does not look it up, and the lexical leg may never retrieve
`parse.ts`. When the index has a source file whose stem is that word and the
file defines it, that file leads. A tour, a named file and an auxiliary
request keep the order they already have.
"""

from __future__ import annotations

import logging
from typing import Any

from server.code.app.search.entries import lead_units
from server.code.app.search.priors import (
    _QUERY_STOPWORDS,
    _noise_path,
    asks_for_implementation,
    is_generated_file,
    is_orientation_query,
)
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.idents import spelled_names
from server.code.domain.units import CodeUnit, unit_from_chunk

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
_MAX_KEYWORDS = 3
_MAX_FILES = 3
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
        if len(token) <= 2 or token in _QUERY_STOPWORDS or token in words:
            continue
        words.append(token)
        if len(words) == _MAX_KEYWORDS:
            break
    return words


def _file_stem(path: str) -> str:
    """The basename without its extension, in the spelling the file uses."""
    return path.rsplit("/", 1)[-1].rsplit(".", 1)[0]


def _stem(path: str) -> str:
    return _file_stem(path).lower()


def _defines(keyword: str, name: str) -> bool:
    bare = name.lstrip("_~$").lower()
    return bare == keyword or bare.endswith(keyword)


def chunk_for_keyword(keyword: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The chunk that defines `keyword` in one file, or the file's first chunk."""
    if not rows:
        return None

    def rank(row: dict[str, Any]) -> tuple[int, int, int]:
        scope = str(row.get("scope") or "")
        name = scope.rsplit("::", 1)[-1]
        kind = str(row.get("kind") or "")
        if _defines(keyword, name):
            return (2 if kind == "function" else 1, -int(row.get("start_line") or 0), 0)
        return (0, 0, 0)

    best = max(rows, key=rank)
    return best if rank(best)[0] else rows[0]


def _skipped(path: str) -> bool:
    """Tests, benchmarks and generated files stay out of the lead."""
    return _noise_path(path, prose=True) or is_generated_file(path)


def files_defining(keyword: str, listed: list[str], symbols: list[dict[str, Any]]) -> list[str]:
    """Listed paths whose stem is `keyword` and that define it, tests excluded."""
    exact = [path for path in listed if _stem(path) == keyword and not _skipped(path)]
    if not exact:
        return []
    wanted = set(exact)
    defined: set[str] = set()
    for row in symbols:
        path = str(row.get("path") or "")
        if path not in wanted or str(row.get("kind") or "") not in _KINDS:
            continue
        if _defines(keyword, str(row.get("name") or "")):
            defined.add(path)
    return [path for path in exact if path in defined]


async def lead_stem_files(
    repo: Any, org: str, ns: str, model: str, query: str, ranked: list[CodeUnit]
) -> list[CodeUnit]:
    """Prepend the source files a question names by their file stem."""
    if not ranked or not model:
        return ranked
    words = question_keywords(query)
    if not words:
        return ranked
    try:
        paths: list[str] = []
        for word in words:
            listed_rows, _total = await repo.list_files(org, ns, stem=word, limit=_LISTED)
            listed = [str(row.get("path") or "") for row in listed_rows]
            symbols: list[dict[str, Any]] = []
            for path in listed:
                if _stem(path) != word or _skipped(path):
                    continue
                # The question word is lowercase. The symbol index matches the file's spelling,
                # so `Parse.java` is looked up as `Parse`.
                symbols.extend(
                    await repo.symbols_by_name(org, ns, _file_stem(path), path=path, limit=_LISTED)
                )
            for path in files_defining(word, listed, symbols):
                if path not in paths:
                    paths.append(path)
            if len(paths) >= _MAX_FILES:
                break
        paths = paths[:_MAX_FILES]
        if not paths:
            return ranked
        rows = await repo.chunks_for_paths(org, ns, model, paths, per_path=_CHUNKS)
        by_path: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            by_path.setdefault(str(row.get("path") or ""), []).append(row)
        extra = [
            unit_from_chunk(chosen, score=0.0)
            for path in paths
            if (chosen := chunk_for_keyword(_stem(path), by_path.get(path, []))) is not None
        ]
        return lead_units(paths, extra + ranked)
    except Exception as e:  # noqa: BLE001 — a file-stem lead never fails the search
        log.debug("stem files skipped: %s", type(e).__name__)
        return ranked
