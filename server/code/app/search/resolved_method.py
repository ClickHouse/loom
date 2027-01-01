"""Fit a resolved method before spending the page on its own type outline."""

from __future__ import annotations

import re

from server.code.app.search.definitions import _MAX_NAMES
from server.code.app.search.preview_delegation import MAX_BODY_CHARS
from server.code.app.search.priors import _noise_path, asks_for_implementation
from server.code.app.search.related_methods import _eligible
from server.code.app.search.rust_evidence import _scope_matches
from server.code.app.search.state import _FIRST_PAGE, _SearchState
from server.code.domain.anchor import bare_name
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.idents import spelled_names
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.units import CodeUnit, budget_units


def _qualified(method: CodeUnit, query: str) -> bool:
    """Require an explicit owner, including when the question omits parentheses."""
    parts, _ = spelled_names(query, _MAX_NAMES + 1)
    name = bare_name(method.symbol)
    if len(parts) > _MAX_NAMES or not name.isidentifier():
        return False
    paths = [p for p in parts if len(p) > 1]
    if len(paths) != 1 or paths[0][-1] != name:
        return False
    path = paths[0]
    actual = tuple(re.split(r"\.|::", method.symbol))
    if actual[-len(path) :] == path:
        return True
    # The root crate's external name is not indexed. Accept it only
    # when the remaining path, including any inline modules, matches.
    return (
        method.path.endswith(".rs")
        and actual[0] == "crate"
        and path[1:] == actual[1:]
        and _scope_matches(list(path[:-2]), method)
    )


def _requests(query: str) -> str:
    return " ".join(s for s in re.split(r"(?<=[.?!])\s+", query) if s.endswith("?"))


def _subject(query: str, page: list[CodeUnit]) -> bool:
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    method = page[1]
    if (
        not query.endswith("?")
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
        or not _qualified(method, query)
    ):
        return False
    # A method named in the setup need not be the subject of the question.
    request = _requests(query)
    parts, _ = spelled_names(request, _MAX_NAMES)
    target = bare_name(method.symbol)
    if not re.search(rf"\b{re.escape(target)}\b", request) and not re.search(
        r"\b(?:it|(?:this|that) (?:method|call))\b", request, re.I
    ):
        return False
    owner = re.escape(bare_name(page[0].symbol))
    if re.search(rf"\b{owner}\b(?!\s*(?:\.|::){re.escape(target)}\b)", request) or re.search(
        r"\b(?:attributes?|properties|fields?|members?|methods?|functions?|"
        r"constructors?|classes|class|traits?|types?|interfaces?|subclasses)\b",
        request,
        re.I,
    ):
        return False
    # In a result question, 'do I get' does not refer to a method called get.
    subject = re.sub(r"\b(?:do|did|will|would) (?:I|we|you) get\b(?!\s*\()", "", query, flags=re.I)
    # The outline may be the only source of another member or its default.
    members = set(re.findall(r"\b(?:def|fn|const|type|class)\s+(\w+)", page[0].body))
    members.update(re.findall(r"(?m)^[ \t]*(\w+)[ \t]*(?::(?!:)|=(?!=|>))", page[0].body))
    others = members - {target, bare_name(page[0].symbol)}
    return (
        all(p[-1] == target for p in parts)
        and called_names(query) <= {target}
        and not others.intersection(re.findall(r"\b\w+\b", subject))
        and group_subject(_requests(subject), page, (method.unit_id,))
    )


def fit_resolved_method(
    st: _SearchState, ranked: list[CodeUnit], question: str, token_budget: int
) -> tuple[list[CodeUnit], int] | None:
    served = st.result.units
    if (
        not 2 <= len(served) <= _FIRST_PAGE
        or served[0].kind != "class_skeleton"
        or not served[0].body
        or not served[1].elided
        or len(st.definition_rows) != 1
        or st.definition_rows[0].get("ambiguous_scope")
    ):
        return None
    query = " ".join(question.split())
    outline, method = ranked[:2]
    if (
        len(query) > MAX_BODY_CHARS
        or len(outline.body) > MAX_BODY_CHARS
        or method.kind != "function"
        or not method.path.endswith((".py", ".rs"))
        or method.path != outline.path
        or not outline.symbol
        or method.symbol.rpartition("::")[0] != outline.symbol
        or not method.unit_id
        or method.unit_id != str(st.definition_rows[0].get("chunk_id"))
        or not 0 < len(method.body) <= MAX_BODY_CHARS
        or method.elided
        or method.granularity != "unit"
        or method.body.startswith(continuation_prefixes())
        or _noise_path(method.path, prose=True)
        or is_test_unit_path(method.path)
        or not _eligible(st, ranked, query)
        or not _subject(query, served)
    ):
        return None
    # Keep the rest of the page exactly as delivered. Spare space from
    # the outline need not pay for unrelated bodies that missed the cut.
    units, cost = budget_units([outline, method, *served[2:]], token_budget, preferred_body=1)
    if len(units) == len(served) and units[1].body and units[2:] == served[2:]:
        return units, cost
    return None
