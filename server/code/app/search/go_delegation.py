"""A short Go method can forward the whole decision to another method in its file."""

from __future__ import annotations

import re
from collections.abc import Sequence

from server.code.app.search.priors import _noise_path
from server.code.app.search.state import _FIRST_PAGE, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit
from server.settings import settings

# Only a single return on the declared receiver. Exclude nested calls, comments,
# quoted literals and closures. A selector in an argument is common.
_FORWARD = re.compile(
    r"func \((?P<receiver>[^\W\d]\w*) \*?(?P<owner>[^\W\d]\w*)\) (?P<name>[^\W\d]\w*)"
    r"\([\w., *\[\]]*\) \*?[\w.]+ \{\r?\n"
    r"[ \t]+return (?P=receiver)\.(?P<helper>[^\W\d]\w*)\([\w., ]*\)\r?\n\}\r?\n?"
)
_METHOD = re.compile(r"func \([^\W\d]\w* \*?([^\W\d]\w*)\) ([^\W\d]\w*)\(")


def helper_index(symbols: list[str], symbol: str, source: str) -> int | None:
    """Require unique declarations for both ends of a direct call on the receiver."""
    owner, _, name = symbol.rpartition("::")
    if (
        "::" not in owner
        or not (m := _FORWARD.fullmatch(source))
        or m["owner"] != owner.rpartition("::")[2]
        or m["name"] != name
        or m["helper"] == name
    ):
        return None
    helper = f"{owner}::{m['helper']}"
    names = [unnumbered(s) for s in symbols]
    if names.count(symbol) != 1 or names.count(helper) != 1:
        return None
    index = names.index(helper)
    return index if symbols[index] == helper else None


def declares_method(symbol: str, source: str) -> bool:
    match = _METHOD.match(source)
    return bool(
        match and symbol.endswith(f"::{match[1]}::{match[2]}") and source.rstrip().endswith("\n}")
    )


def _source(unit: CodeUnit) -> str:
    if (
        unit.kind != "function"
        or unit.elided
        or unit.granularity != "unit"
        or unit.start_line < 1
        or unit.end_line - unit.start_line >= settings.code_search_places_source_max_lines
    ):
        return ""
    lines = retained_source_lines(
        dict(start_line=unit.start_line, end_line=unit.end_line, content=unit.body)
    )
    return "".join(lines or ())


def place_forwarded(
    st: _SearchState, ranked: list[CodeUnit], query: str, duplicates: Sequence[CodeUnit] = ()
) -> list[CodeUnit]:
    """Give a helper a spare method slot before the page and its continuation split."""
    if (
        len(ranked) <= _FIRST_PAGE
        or not (first := ranked[0]).path.endswith(".go")
        or first.via != "both"
        or first.end_line != first.start_line + 2
        or not st.fusion_signals
        or st.constrained
        or st.shape == "symbol"
        or st.reranked
        or st.history_units
        or st.history_section
        or st.result.abstain
        or st.result.partial
        or _noise_path(first.path, prose=True)
        or any(u.namespace for u in ranked)
    ):
        return ranked
    symbols = [u.symbol for u in ranked]
    wrapper = _source(first)
    j = helper_index(symbols, first.symbol, wrapper)
    if j is None or not _FIRST_PAGE <= j < _POOL_KEEP:
        return ranked
    # The shared question parser uses the answer helpers, which import search.
    from server.code.app.search.function_question import named_function

    impl = ranked[j]
    body = _source(impl)
    if (
        impl.path != first.path
        # A deeper retry can restore a second copy of either method.
        or any(u.namespace or u.symbol in (first.symbol, impl.symbol) for u in duplicates)
        or (impl.start_line <= first.end_line and impl.end_line >= first.start_line)
        or not declares_method(impl.symbol, body)
        or named_function(symbols, query) != 0
    ):
        return ranked
    owner = first.symbol.rpartition("::")[0]
    # Keep methods named in the question, passed as callbacks or used by
    # the helper. A bare Go method name can also look like an English word.
    mentioned = set(re.findall(r"\w+", f"{query}\n{wrapper}\n{body}"))
    for i in range(_FIRST_PAGE - 1, 0, -1):
        other = ranked[i]
        if (
            other.path == first.path
            and other.kind == "function"
            and other.symbol.rpartition("::")[0] == owner
            and bare_name(unnumbered(other.symbol)) not in mentioned
        ):
            # Keep each file in its original position. Both methods retain their
            # identifiers, source spans and retrieval ranks in the cursor pool.
            out = ranked.copy()
            out[i] = impl.model_copy(update={"score": other.score})
            out[j] = other.model_copy(update={"score": impl.score})
            st.body_group = (first.unit_id, impl.unit_id)
            prior = st.result.score_explanation_extra
            st.result.score_explanation_extra = f"{prior}, forwarded" if prior else "forwarded"
            return out
    return ranked
