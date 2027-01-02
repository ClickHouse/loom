"""Keep a named function with the same-file helper whose result it returns."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from server.code.app.search import script_bindings
from server.code.app.search.called_helpers import _SCRIPT, _script_definition, _source, _target
from server.code.app.search.connectivity import _leaf
from server.code.app.search.go_evidence import _declaration
from server.code.app.search.priors import _noise_path
from server.code.app.search.public_import import _definition
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.extract.lang_rust import module_scope_rust
from server.code.domain.flow import call_groups, inspect_body
from server.code.domain.units import CodeUnit, budget_units


async def bound_return(
    org: str,
    ns: str,
    head: str,
    files: dict[str, dict[str, Any]],
    units: list[CodeUnit],
    line: int,
) -> bool:
    """A later import or assignment can replace a function despite a unique call edge."""
    root, helper = units
    if root.path.endswith(_SCRIPT):
        return await script_bindings.verified(org, ns, head, files, units, [line], direct=True)
    if not root.path.endswith(".py"):
        return True
    sources = await script_bindings.verified_sources(org, ns, head, files, [root.path])
    if not (text := script_bindings.matching_text(sources, units)):
        return False
    return await asyncio.to_thread(
        _definition, helper, text[root.path], _leaf(helper.symbol), companions=(root,)
    )


def returned_helper(
    st: _SearchState, ranked: list[CodeUnit], query: str, names: set[str]
) -> tuple[int, int] | None:
    from server.code.app.answer_excerpts import called_names

    if len(names) != 1 or (start := _target(st, ranked, query)) is None:
        return None
    root = ranked[start]
    if (
        st.definition_rows[0].get("ambiguous_scope")
        or st.ranked_symbols.get(root.unit_id) != st.definition_rows[0]["symbol_ids"]
        or root.via != "both"
        or _leaf(root.symbol) not in names
        or not root.path.endswith((".py", ".go", ".rs", *_SCRIPT))
        or _noise_path(root.path, prose=True)
        or not (lines := _source(root))
    ):
        return None
    source = "".join(lines)
    calls = called_names(source)
    matches = [
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if i != start and u.path == root.path and _leaf(u.symbol) in calls
    ]
    if len(matches) != 1 or (end := matches[0]) < _FIRST_PAGE:
        return None
    helper = ranked[end]
    owner, _, name = helper.symbol.rpartition("::")
    if (
        not name.isidentifier()
        or owner != root.symbol.rpartition("::")[0]
        # A bare Rust call cannot select an associated method on the caller's type.
        or (root.path.endswith(".rs") and owner != module_scope_rust(root.path))
        or (not root.path.endswith(".rs") and "::" in owner)
        # A Go function variable can be replaced during package initialization.
        or (root.path.endswith(".go") and not (_declaration(root) and _declaration(helper)))
        or helper.via != "both"
        or not (definition := _source(helper))
        # An exported property does not introduce a binding for a bare call.
        or (root.path.endswith(_SCRIPT) and not _script_definition(helper, definition))
        or (root.start_line <= helper.end_line and helper.start_line <= root.end_line)
        or re.search(rf"\b{re.escape(name)}\b", query)
    ):
        return None
    # Avoid a graph read for ordinary uses of a function. Only the parser
    # can tell whether this text is in the caller's own return expression.
    prefix = r"(?:\breturn[ \t]+|\{\s*)" if root.path.endswith(".rs") else r"\breturn[ \t]+"
    if not re.search(rf"{prefix}{re.escape(name)}\s*\(", source):
        return None
    # A constant or another helper can still supply part of the result.
    last = ranked[_FIRST_PAGE - 1]
    if _leaf(last.symbol) in re.findall(r"\w+", source + "\n" + helper.body):
        return None
    # The cursor can retry with a different page size and token budget.
    # Compare both forms of the last slot at its original score.
    replacement = helper.model_copy(update={"score": last.score})
    for mode in ("auto", "none"):
        if budget_units([replacement], 0, bodies=mode)[1] > budget_units([last], 0, bodies=mode)[1]:
            return None
    return start, end


def matches_return(root: CodeUnit, helper: CodeUnit, edges: list[dict[str, Any]]) -> bool:
    """Use the parser's call range so an argument, a comment or a nested body cannot qualify."""
    if not edges or any(e["confidence"] != 1 or e["line"] != edges[0]["line"] for e in edges):
        return False
    source = "".join(_source(root))
    facts = inspect_body(
        dict(
            path=root.path,
            qualified_name=root.symbol,
            start_line=root.start_line,
            end_line=root.end_line,
        ),
        source,
    )
    site = edges[0]["line"], _leaf(helper.symbol)
    if (
        facts.boundaries
        or facts.calls != {site}
        or len(facts.sites) != 1
        or not all(ok for _, ok in call_groups(facts, site, edges))
    ):
        return False
    start, end = facts.sites[site][0]
    data = source.encode()
    before, after = data[:start], data[end:].strip()
    if not data[start:end].startswith(site[1].encode()):
        return False
    if root.path.endswith(".rs") and before.rstrip().endswith(b"{") and after == b"}":
        return True
    return bool(re.search(rb"\breturn[ \t]+\Z", before) and re.fullmatch(rb";?[\s}]*", after))
