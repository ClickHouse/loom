"""Choose the implementation of a named constructor within its file's ranking."""

from __future__ import annotations

import re

from server.code.app.search.priors import (
    _QUERY_STOPWORDS,
    _noise_path,
    asks_for_implementation,
    structural_kind,
)
from server.code.app.search.state import _POOL_KEEP, _SearchState
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.idents import embedded_idents
from server.code.domain.index.package_entries import is_ci_or_docs_path
from server.code.domain.units import CodeUnit


def _names(prefix: str, suffix: str) -> set[str]:
    """An argument to the named constructor cannot stand in for a missing owner."""
    # Only bare names have the same spelling here and in the outline. A
    # qualified reference needs a symbol lookup, even if its leaf is familiar.
    if prefix.endswith((".", ":")):
        return set()
    before = re.search(r"\b([\w.:]+)[`'\"]?(?:['’]s)?\s+$", prefix)
    after = re.match(
        r"\s+(?:of|for|in|on|from|within|inside)\s+(?:the\s+)?[`'\"]?(\w+(?:[.:]+\w+)*)",
        suffix,
        re.I,
    )
    left = before[1].lower() if before else ""
    if left and left not in _QUERY_STOPWORDS:
        if after and after[1].lower() != left:
            return set()
        return {left}
    if after:
        return {after[1].lower()}
    if left not in {"the", "its"}:
        return set()
    # Only an earlier mention can identify the owner of "its constructor".
    return {name.lower() for name in re.findall(r"(?<![.:])\b_*[A-Z]\w*\b", prefix)}


def _owner(ranked: list[CodeUnit], prefix: str, suffix: str) -> int | None:
    names = _names(prefix, suffix)
    spelled = set(re.findall(r"\b_*[A-Z]\w*\b", f"{prefix} {suffix}"))
    selected = None
    for i, unit in enumerate(ranked):
        if unit.kind != "class_skeleton" or not unit.symbol:
            continue
        # A declaration file can give the same class a second outline.
        if unit.path.endswith((".pyi", ".d.ts", ".d.cts", ".d.mts", ".d.tsx")):
            continue
        name = unit.symbol.rpartition("::")[2]
        if name.lower() not in names:
            if name in spelled:
                return None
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
        if unit.path != owner.path:
            continue
        # The window deduplicates by path and symbol, even when a factory
        # and a class share a name. Neither position can have a second claim.
        if unit is not owner and unit.symbol == owner.symbol:
            return None
        if suffix == "::__init__" and unit.symbol == owner.symbol + "::__new__":
            return None
        if unit.symbol == target:
            if selected is not None or unit.kind != "function":
                return None
            selected = i
    return selected


def place_constructor(
    st: _SearchState, ranked: list[CodeUnit], query: str, top_k: int
) -> list[CodeUnit]:
    """Use a named class's place for its constructor. Keep the file order and scores."""
    parts = re.split(r"\bconstructor\b", query, maxsplit=2, flags=re.IGNORECASE)
    if len(parts) != 2:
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
    i = _owner(ranked, parts[0], parts[1])
    if i is None or i >= _POOL_KEEP:
        return ranked
    owner = ranked[i]
    if owner.via != "both" or _noise_path(owner.path, prose=True) or is_ci_or_docs_path(owner.path):
        return ranked
    j = _initializer(ranked, owner)
    if j is None or j <= i:
        return ranked
    body = ranked[j]
    # A second named method such as Base::__init__ can make the file
    # diversity pass treat this spelling as a request for one file.
    if body.symbol.rpartition("::")[2] in embedded_idents(query):
        return ranked
    if (
        body.via != "both"
        or body.elided
        or not body.body.strip()
        or body.body.startswith(continuation_prefixes())
    ):
        return ranked
    if not (0 < owner.start_line <= body.start_line < body.end_line <= owner.end_line):
        return ranked
    if i >= top_k:
        # A wider retry will place the constructor and skip method grouping.
        st.constructor_pending = True
        return ranked
    # The outline can span the whole class but omit the lines that set its fields.
    # Move the units with their own provenance, before the page and cursor split.
    out = ranked.copy()
    out[i] = body.model_copy(update={"score": owner.score})
    out[j] = owner.model_copy(update={"score": body.score})
    prior = st.result.score_explanation_extra
    st.result.score_explanation_extra = f"{prior}, constructor" if prior else "constructor"
    return out
