"""Every call one parsed file writes, bound or not, and a lane's call edges: what a pull
request's post-image needs beside the edges `edges_treesitter` binds.

The extractor drops a call it cannot bind and its language's noise names. The overlay looks
for the index's rows in the new text (`overlay_merge`), so it lists every call, each with
the caller the extractor would give it. This module reads private helpers of the stamped
extractor and writes no row, so it is outside the stamp.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from typing import Any

from server.code.domain.extract.edges_treesitter import (
    _CALL_NODE_BY_LANG,
    CallMiss,
    Edge,
    _call_name,
    _caller_spans,
    _class_locator,
    _is_call,
)
from server.code.domain.extract.lane_units import (
    LANE_UNIT_LANGS,
    _enclosing_by_line,
    bind_lane_sites,
    lane_module,
)
from server.code.domain.extract.lang_shell_islands import drop_program_misses
from server.code.domain.extract.lang_typescript_imports import drop_external_misses
from server.code.domain.extract.name_scope import drop_test_local_shell_defs, gate_name_table
from server.code.domain.extract.spans import last_span_at
from server.code.domain.extract.treesitter import ParsedFile, Symbol
from server.code.domain.index.overlay_merge import CallSite, norm

NameTable = dict[str, list[tuple[str, str, str]]]


def lists_calls(lang: str) -> bool:
    """Whether every call of a `lang` file can be listed: a language whose grammar marks its
    calls, or a lane with a rule for them."""
    return lang in _CALL_NODE_BY_LANG or bool(_call_kinds(lang))


def _call_kinds(lang: str) -> frozenset[str]:
    """The site kinds of a lane that are calls; none for a language that is no lane."""
    if lang not in LANE_UNIT_LANGS:
        return frozenset()
    rules = lane_module(lang).SITE_RULES
    return frozenset(kind for kind, rule in rules.items() if rule.edge_kind == "calls")


def sites_of(pf: ParsedFile) -> tuple[CallSite, ...] | None:
    """Every call in the file by line, noise names included, or None when they cannot be
    listed. The caller is the innermost function around it, else the class, else the file by
    its path."""
    if not lists_calls(pf.lang):
        return None
    if pf.lang in LANE_UNIT_LANGS:
        return _lane_sites(pf)
    if pf.tree is None:
        return None
    call_node = _CALL_NODE_BY_LANG[pf.lang]
    functions = [s for s in pf.symbols if s.kind in ("function", "test") and s.has_body]
    function_at = last_span_at(_caller_spans(pf, functions))
    class_at = _class_locator(pf)
    sites: list[CallSite] = []
    stack = [pf.tree.root_node]
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        if not _is_call(node, call_node, pf.lang):
            continue
        name = _call_name(node, pf.source).split("::")[-1].split(".")[-1]
        if name:
            line = node.start_point[0] + 1
            sites.append(_site(pf, function_at(line) or class_at(line), name, line))
    return tuple(sorted(sites, key=lambda s: s.line))


def _lane_sites(pf: ParsedFile) -> tuple[CallSite, ...]:
    kinds = _call_kinds(pf.lang)
    found = [s for s in lane_module(pf.lang).reference_sites(pf) if s[2] in kinds]
    around = _enclosing_by_line(pf, {s[0] for s in found if len(s) == 3})
    sites = []
    for site in found:
        if len(site) == 3:
            caller = around.get(site[0])
        else:  # its tree names the symbol it is read in
            caller = pf.symbols[site[3]] if site[3] >= 0 else None
        sites.append(_site(pf, caller, site[1], site[0]))
    return tuple(sorted(sites, key=lambda s: s.line))


def _site(pf: ParsedFile, caller: Symbol | None, name: str, line: int) -> CallSite:
    # interned: a cached file holds thousands of sites of a few names
    owner = caller.qualified_name if caller else pf.path
    return CallSite(caller=owner, name=sys.intern(name), line=line)


def lane_names(pf: ParsedFile) -> set[str]:
    """The names a lane's sites can bind to anywhere in the repository; none for a language
    that is no lane, whose names `collect_call_names` lists."""
    if pf.lang not in LANE_UNIT_LANGS:
        return set()
    lane = lane_module(pf.lang)
    rules = lane.SITE_RULES
    return {s[1] for s in lane.reference_sites(pf) if s[2] in rules and rules[s[2]].allow_repo_wide}


def lane_call_edges(pf: ParsedFile, table: NameTable) -> list[Edge]:
    """A lane's edges, bound as the ingest binds them; none for a language that is no lane."""
    if pf.lang not in LANE_UNIT_LANGS:
        return []
    lane = lane_module(pf.lang)
    return bind_lane_sites(pf, lane, lane.reference_sites(pf), table, set(pf.includes))


def gated_names(pf: ParsedFile, table: NameTable) -> NameTable:
    """The definitions the ingest lets a call in this file bind to."""
    table = gate_name_table(table, pf.lang)
    return drop_test_local_shell_defs(table, pf.path) if pf.lang == "shell" else table


def declined_sites(pf: ParsedFile, misses: list[CallMiss]) -> tuple[CallSite, ...]:
    """The calls the extractor declined, without those the ingest records none for: a shell
    program, a name imported from a library."""
    kept: Iterable[Any] = misses
    if pf.lang == "shell":
        kept = drop_program_misses(misses)
    elif pf.lang in ("typescript", "javascript"):
        kept = drop_external_misses(pf, misses, set(pf.includes))
    return tuple(
        CallSite(
            caller=norm(m.from_qualified_name),
            name=m.callee_name,
            line=m.line,
            text=m.call_text,
            disposition=m.disposition,
            candidates=m.candidates,
        )
        for m in kept
    )
