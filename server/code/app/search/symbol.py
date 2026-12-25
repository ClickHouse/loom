"""Route 1, a symbol-shaped query: the exact symbol-table read, the upper-case
retry, the file-table read of a path, the absent-identifier probe and the identifier
scope; and the fuzzy-symbol vote the hybrid route counts in its route agreement."""

from __future__ import annotations

import asyncio
import logging
from itertools import zip_longest
from typing import Any

from server.code.api.models_navigation import OUTLINE_DEFAULT_KINDS
from server.code.app.search.shape import _IDENTIFIER_RE, is_code_word, names_symbol
from server.code.app.search.state import CodeSearchResult
from server.code.app.search.window import _exclude
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.resolve import (
    definitions_at_head,
    definitions_at_lines,
    parse_file,
    symbol_body,
)
from server.code.domain.search_scope import SearchScope
from server.code.domain.units import (
    CodeUnit,
    _card_of,
    budget_units,
    unit_from_chunk,
    unit_from_symbol,
)
from server.code.store.index import CodeRepo, collapse_outline_rows, is_noise_path
from server.code.store.index.symbols import AFTER_DEFINITIONS, ENCLOSING_KINDS
from server.observability import degradations
from server.settings import settings

logger = logging.getLogger(__name__)


async def _symbol_shaped_route(
    repo: Any,
    org: str,
    ns: str,
    model: str,
    query: str,
    path_prefix: str,
    result: CodeSearchResult,
    work: dict[str, Any],
    *,
    exclude_unit_ids: list[str] | None,
    top_k: int,
    token_budget: int,
    bodies: str,
    pattern_max_files: int | None,
) -> SearchScope | bool | None:
    """Route 1, a symbol-shaped query: the exact symbol-table and file-table reads first
    (zero embeddings); on a miss, the absent-identifier probe, then the identifier scoping.
    Returns None when `result` is final (answered exactly, or abstained), a
    `SearchScope` when the hybrid legs should run confined to the identifier's chunks,
    False to run them as before."""
    result.route = "symbol_exact"
    limit = top_k + len(exclude_unit_ids or ())
    units, matched = await _exact_units(
        repo, org, ns, model, query.strip(), path_prefix, limit, work
    )
    if exclude_unit_ids:
        units = _exclude(units, exclude_unit_ids, work)
    if units:
        for u in units:
            u.via = "symbol"
        selected = units[:top_k]
        with code_span("search.bodies", route="symbol_exact"):
            if bodies == "auto":
                await _fill_symbol_bodies(repo, org, ns, model, selected)
            else:
                selected = [_card_of(unit) for unit in selected]
            result.units, result.tokens_returned = budget_units(
                selected, token_budget, bodies=bodies
            )
        result.retrieval_risk = "low"
        result.retrieval_confidence = 0.95
        result.route_agreement = 1.0
        result.score_explanation = f"{matched}; embeddings not consulted"
        return None
    absent, probed_files = await _absent_identifier(
        repo, org, ns, model, query, path_prefix, result, work
    )
    if absent:
        return None  # no chunk mentions it
    # The identifier IS mentioned but is no symbol — the hybrid legs are scoped to the
    # chunks that contain it (an unscoped run ranks by its sub-words, `logical` +
    # `error`, and serves include blocks); past the pattern cap that would be a
    # namespace-wide content scan per leg, so the answer is the count and the ops that
    # fit.
    scoped = await _scope_to_identifier(
        repo,
        org,
        ns,
        model,
        query,
        path_prefix,
        result,
        work,
        pattern_max_files,
        probed_files=probed_files,
    )
    if scoped is None and result.abstain:
        return None
    if scoped is not None:
        result.constrained = True
        return scoped
    return False


async def _exact_units(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    token: str,
    path_prefix: str,
    limit: int,
    work: dict[str, Any],
) -> tuple[list[CodeUnit], str]:
    """(the units `token` names, how it names them): by its spelling in the symbol table,
    by that in upper case, then by a path in the file table. A heading or a test's
    statement spelled like a file (`## values.yaml`) answers only when no file has the
    name."""
    file = parse_file(token)
    mentions: list[CodeUnit] = []
    if names_symbol(token):
        work["symbol_queries"] += 1
        with code_span("search.symbol_leg") as sp:
            rows = await _symbol_rows(repo, org, ns, token)
            span_attrs(sp, results=len(rows))
        units = [unit_from_symbol(r) for r in rows]
        if file and all(r["kind"] in AFTER_DEFINITIONS for r in rows):
            mentions = units
        elif units:
            return units, "exact symbol-table match"
    # An all-lower-case identifier is the way a person types a constant
    # (`logical_error` for `LOGICAL_ERROR`); one more keyed symbol read on the
    # upper-case spelling serves the definition exactly instead of scoping the
    # hybrid legs to 1,500 mentioning files.
    if folded := _case_folded_symbol_spelling(token):
        work["symbol_queries"] += 1
        with code_span("search.symbol_leg", spelling=folded) as sp:
            rows = await _symbol_rows(repo, org, ns, folded)
            span_attrs(sp, results=len(rows))
        if rows:
            units = [unit_from_symbol(r) for r in rows]
            return units, f"exact symbol-table match on the upper-case spelling {folded!r}"
    if file:
        work["path_queries"] = 1
        with code_span("search.path_leg") as sp:
            units = await _path_route(repo, org, ns, model, *file, path_prefix, limit)
            span_attrs(sp, results=len(units))
        if units:
            return units, "file-table match on the path"
    return mentions, "exact symbol-table match"


async def _path_route(
    repo: CodeRepo,
    org: str,
    ns: str,
    model: str,
    path: str,
    line: int,
    path_prefix: str,
    limit: int,
) -> list[CodeUnit]:
    """At most `limit` units of the live files `path` names under `path_prefix`: a file's
    definitions as code.outline lists them, or the chunks of a file that defines nothing (a
    document, a configuration). `line` serves the innermost one around it in each file, a
    container the outline leaves out (an interface, an enum) included; without one, the
    files take turns in source order. A path that is a file's whole path names that file
    alone; of the files it ends, those outside tests and vendored code come first, then the
    shallowest."""

    def around(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return definitions_at_lines(rows, [line])[line][:1] if line else []

    named = await repo.live_paths_named(org, ns, path, prefix=path_prefix)
    files = (
        [path]
        if path in named
        else sorted(named, key=lambda p: (is_noise_path(p), p.count("/"), p))[:limit]
    )
    kinds = (*OUTLINE_DEFAULT_KINDS, *ENCLOSING_KINDS) if line else OUTLINE_DEFAULT_KINDS
    rows = await definitions_at_head(repo, org, ns, files, kinds=kinds)
    parts: list[list[dict[str, Any]]] = []
    for p in files:
        defined = collapse_outline_rows([r for r in rows if r["path"] == p])
        outline = [r for r in defined if r["kind"] in OUTLINE_DEFAULT_KINDS]
        parts.append(around(defined) or outline)
    bare = [p for p, part in zip(files, parts, strict=True) if not part]
    chunks = await repo.live_chunks_for_paths(org, ns, bare, model)
    parts = [
        part or sorted(chunks[p], key=lambda r: (int(r["start_line"]), str(r["chunk_id"])))
        for p, part in zip(files, parts, strict=True)
    ]
    # a line that no part holds is read as the path alone
    found = [r for part in parts for r in around(part)] or [
        r for turn in zip_longest(*parts) for r in turn if r
    ]
    return [unit_from_symbol(r) if "symbol_id" in r else unit_from_chunk(r) for r in found[:limit]]


async def _fill_symbol_bodies(
    repo: CodeRepo, org: str, ns: str, model: str, units: list[CodeUnit]
) -> None:
    """Exact matches use the same complete retained source as code.symbol."""

    async def fill(unit: CodeUnit) -> None:
        try:
            unit.body = await symbol_body(repo, org, ns, unit.model_dump(), model=model)
        except Exception as error:  # noqa: BLE001 — a source read cannot discard a resolved definition
            degradations.partial("code_index", "symbol_body_unread", error)
            logger.warning("code.search symbol source unavailable: %s", error)
        if not unit.body:
            unit.elided = True
            unit.granularity = "card"
            unit.next = (
                f"Read {unit.path} offset={unit.start_line} "
                f"limit={max(1, unit.end_line - unit.start_line + 1)}"
            )

    await asyncio.gather(*(fill(unit) for unit in units if not unit.body))


def _case_folded_symbol_spelling(query: str) -> str:
    """The upper-case spelling to retry an exact symbol read with when the query is a
    bare all-lower-case identifier (`logical_error` → `LOGICAL_ERROR`); '' when the
    query is qualified, a file pointer or mixed case. Only that
    shape is folded: a lower-case word is how people type a SHOUTING constant, while
    `fooBar` or `Foo::bar` already names a spelling."""
    q = query.strip()
    if not q or not _IDENTIFIER_RE.match(q) or not q.islower():
        return ""
    return q.upper()


async def _scope_to_identifier(
    repo: Any,
    org: str,
    ns: str,
    model: str,
    query: str,
    path_prefix: str,
    result: CodeSearchResult,
    work: dict[str, Any],
    pattern_max_files: int | None,
    *,
    probed_files: int | None,
) -> SearchScope | None:
    """After a symbol-table miss on a mentioned identifier: the `SearchScope` that
    confines the hybrid legs to the chunks containing the literal (case-insensitive when
    the query is all lower case — `logical_error` means `LOGICAL_ERROR`), or None. None
    with `result.abstain` set when the identifier appears in more files than the pattern
    cap admits: the hybrid pool would be the whole namespace and the ranking its
    sub-words, so the caller gets the count and a pointer to `code.grep` / a path filter
    / a qualified name instead. `probed_files` is the absent-identifier probe's
    case-sensitive count."""
    probe = _identifier_probe(query)
    if not probe:
        return None
    cap = int(
        settings.code_search_pattern_max_files if pattern_max_files is None else pattern_max_files
    )
    scope = SearchScope(pattern=probe, case_sensitive=not probe.islower())
    present = int(probed_files or 0)
    if not scope.case_sensitive:
        # the probe counted the query's own spelling and the scope admits any case:
        # the scope's own count
        with code_span("search.identifier_scope_count") as sp:
            present = await repo.scope_file_count(org, ns, model, scope, path_prefix=path_prefix)
            span_attrs(sp, results=present)
        work["identifier_scope_files"] = present
    if not present:
        return None
    if present > cap:
        result.route = "symbol_miss_hybrid"
        result.abstain = True
        result.abstain_code = "pattern_too_broad"
        result.abstain_reason = (
            f"{probe!r} is not a symbol and appears in {present} files (cap {cap}): a ranked "
            "list of everything that mentions it would be noise — use code.grep for the "
            "sites, add path_prefix, or search the qualified name that defines it"
        )
        result.retrieval_risk = "abstain"
        result.retrieval_confidence = 0.0
        result.score_explanation = (
            f"symbol table miss; identifier in {present} files, over the pattern cap"
        )
        return None
    result.route = "symbol_miss_scoped"
    result.matched_files = present
    return scope


async def _absent_identifier(
    repo: Any,
    org: str,
    ns: str,
    model: str,
    query: str,
    path_prefix: str,
    result: CodeSearchResult,
    work: dict[str, Any],
) -> tuple[bool, int | None]:
    """After a symbol-table miss, one content pre-count (the constrained search's
    pattern read) settles whether the literal identifier appears in any chunk. Absent,
    the hybrid legs would only serve the chunks its sub-words resemble
    (`_FooService_Bar_Handler` → the hand-written `FooService` handler), so the result
    is filled as an abstain and (True, 0) returned; present, (False, the file count);
    a query with no identifier to probe, (False, None)."""
    result.route = "symbol_miss_hybrid"
    probe = _identifier_probe(query)
    if not probe:
        return False, None
    work["identifier_probe_queries"] = 1
    with code_span("search.identifier_probe") as sp:
        present = await repo.scope_file_count(
            org,
            ns,
            model,
            SearchScope(pattern=probe, case_sensitive=True),
            path_prefix=path_prefix,
        )
        span_attrs(sp, results=present)
    work["identifier_probe_files"] = present
    if present:
        return False, present
    result.route = "identifier_absent"
    result.abstain = True
    result.abstain_code = "identifier_absent"
    result.abstain_reason = (
        f"no indexed file mentions the identifier {probe!r}: it is not defined, called or "
        "named anywhere in this namespace — check the spelling, the branch, or a generated "
        "file the index refuses"
    )
    result.retrieval_risk = "abstain"
    result.retrieval_confidence = 0.0
    result.score_explanation = "symbol table miss; identifier absent from every chunk"
    return True, 0


def _identifier_probe(query: str) -> str:
    """The literal a symbol-shaped query asks about, for the absent-identifier probe:
    the last component of a qualified spelling (`Foo::bar`, `pkg.getName`,
    `a.b.c::Recv.Name` → the bare member), trailing call parentheses dropped; '' when
    what is left is not one identifier, or can be the ending of a file (`src/app.py`,
    `app.py`), which would match most of a repository."""
    q = query.strip()
    if q.endswith("()"):
        q = q[:-2]
    tail = q.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
    if "/" in q or ("." in q and "::" not in q and not is_code_word(tail)):
        return ""
    return tail if _IDENTIFIER_RE.match(tail) else ""


async def _fuzzy_symbol_vote(
    repo: Any, org: str, ns: str, query: str, work: dict[str, Any]
) -> bool:
    """The fuzzy-symbol leg: votes in route agreement only, never ranks. It needs the
    query alone, so it runs beside the other legs rather than after the slowest one (its
    positionCaseInsensitive scan of code_symbols reads ~111 MiB, 77-170 ms). A failed
    vote is no vote, never a failed search."""
    bare = query.strip().split()[-1] if query.strip() else ""
    if not (bare and len(bare) >= 4 and _IDENTIFIER_RE.match(bare)):
        return False
    work["symbol_queries"] += 1
    with code_span("search.symbol_leg", route="fuzzy_vote") as sp:
        try:
            hit = bool(await repo.symbols_fuzzy(org, ns, bare, limit=1))
        except Exception as e:  # noqa: BLE001 — a vote, never a gate
            degradations.partial("code_index", "symbol_vote_dropped", e)
            logger.warning("code.search fuzzy-symbol vote failed: %s", e)
            hit = False
        span_attrs(sp, results=int(hit))
    return hit


async def _symbol_rows(repo: CodeRepo, org: str, ns: str, name: str) -> list[dict[str, Any]]:
    return (await repo.symbols_by_name(org, ns, name))[:10]
