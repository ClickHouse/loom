"""Choose the implementation of a named constructor within its file's ranking."""

from __future__ import annotations

import re

from server.code.app.search.priors import (
    _noise_path,
    asks_for_implementation,
    structural_kind,
)
from server.code.app.search.state import _SearchState
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.units import CodeUnit


def _owner(ranked: list[CodeUnit], query: str) -> int | None:
    """A spelled type name, or a name directly qualifying the word constructor."""
    named = set(re.findall(r"\b[A-Z]\w*\b", query))
    before = {
        name.lower()
        for name in re.findall(r"\b(\w+)(?:'s|’s)?\s+constructor\b", query, re.IGNORECASE)
    }
    selected = None
    for i, unit in enumerate(ranked):
        if unit.kind != "class_skeleton" or not unit.symbol:
            continue
        # A declaration file can give the same class a second outline.
        if unit.path.endswith((".pyi", ".d.ts", ".d.cts", ".d.mts", ".d.tsx")):
            continue
        name = unit.symbol.rpartition("::")[2]
        if name not in named and name.lower() not in before:
            continue
        if selected is not None:
            return None
        selected = i
    return selected


def _initializer(ranked: list[CodeUnit], owner: CodeUnit) -> int | None:
    if owner.path.endswith(".py"):
        suffix = "::__init__"
    elif owner.path.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")):
        suffix = "::constructor"
    else:
        return None
    target = owner.symbol + suffix
    selected = None
    for i, unit in enumerate(ranked):
        if unit.kind != "function" or unit.path != owner.path:
            continue
        if suffix == "::__init__" and unit.symbol == owner.symbol + "::__new__":
            return None
        if unit.symbol == target:
            if selected is not None:
                return None
            selected = i
    return selected


def place_constructor(
    st: _SearchState, ranked: list[CodeUnit], query: str, top_k: int
) -> list[CodeUnit]:
    """Use a named class's place for its constructor. Keep the file order and scores."""
    if not re.search(r"\bconstructor\b", query, re.IGNORECASE):
        return ranked
    if (
        not st.fusion_signals
        or st.constrained
        or st.shape == "symbol"
        or st.reranked
        or st.history_units
        or st.history_section
        or st.result.abstain
        or st.result.partial
        or structural_kind(code_tokens(query)) != "function"
        or not asks_for_implementation(query)
    ):
        return ranked
    i = _owner(ranked, query)
    if i is None or i >= top_k:
        return ranked
    owner = ranked[i]
    if owner.via != "both" or _noise_path(owner.path, prose=True) or is_ci_or_docs_path(owner.path):
        return ranked
    j = _initializer(ranked, owner)
    if j is None or j <= i:
        return ranked
    body = ranked[j]
    if body.via != "both" or body.elided or not body.body.strip():
        return ranked
    if not (0 < owner.start_line <= body.start_line < body.end_line <= owner.end_line):
        return ranked
    # The outline can span the whole class but omit the lines that set its fields.
    # Move the units with their own provenance, before the page and cursor split.
    out = ranked.copy()
    out[i] = body.model_copy(update={"score": owner.score})
    out[j] = owner.model_copy(update={"score": body.score})
    prior = st.result.score_explanation_extra
    st.result.score_explanation_extra = f"{prior}, constructor" if prior else "constructor"
    return out
