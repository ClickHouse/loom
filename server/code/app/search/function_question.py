"""Recognize a behavior question with one named function in a set of results."""

from __future__ import annotations

import re

from server.code.app.answer_excerpts import asks_for_named_callers, called_names, named_targets
from server.code.app.search.priors import asks_for_implementation, query_names_file
from server.code.domain.anchor import bare_name
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import asks_about_behavior
from server.settings import settings

_RESULT_QUESTION = re.compile(r"(?:^|[.?!]\s+)(?:what|which|does|do|will|would|can)\b", re.I)
_LOOKUP = re.compile(
    r"\b(?:where|files?|paths?|locate|find|(?:define|declare|export)[ds]?|"
    r"callers?|references?|signatures?)\b",
    re.I,
)
_QUALIFIED_CALL = re.compile(r"(?<![\w.:])(?:\w+(?:\.|::))+(\w+)\s*\(")
_TEST_CONTEXT = re.compile(r"\b(?:test|testing)\b", re.I)
_TEST_REQUEST = re.compile(
    r"\b(?:write|writing|list|show|find|locate|add|create|update|provide|generate)\s+"
    r"(?:\w+\s+){0,3}tests?\b",
    re.I,
)


def _asks_for_its_callers(text: str) -> bool:
    # The setup can name the method while a later request uses a pronoun.
    intent = re.sub(r"\b(?:this|that|the)\s+(?:method|function|call)\b", "it", text, flags=re.I)
    return asks_for_named_callers(intent, "it")


def _test_scenario(query: str) -> tuple[str, str] | None:
    """A test can supply the inputs to a later question about a method."""
    parts = re.split(r"(?<=[.?!])\s+", query.strip())
    boundary = next((i for i, part in enumerate(parts) if "?" in part), 0)
    if not boundary or not parts[-1].endswith("?"):
        return None
    setup, request = " ".join(parts[:boundary]), " ".join(parts[boundary:])
    call = _QUALIFIED_CALL.search(setup)
    # Infer the target from setup only when the question leaves it implicit.
    # An explicit target may be absent from the returned page.
    if not call or called_names(_QUALIFIED_CALL.sub(" ", query, count=1)):
        return None
    if any(spelled_names(s, 1)[0] for s in parts[boundary:] if s.endswith("?")):
        return None
    # A class name like TestConnection can itself imply test intent. Keep
    # file names, docs requests and other explicit targets in the guard.
    rest = _TEST_CONTEXT.sub("", _QUALIFIED_CALL.sub("(", setup))
    if (
        not re.search(r"\b(?:my|our|I|we)\b", setup, re.I)
        or not _TEST_CONTEXT.search(setup)
        or _TEST_REQUEST.search(setup)
        or query_names_file(setup)
        or re.search(r"\b(?:assert(?:s|ed|ing)?|assertions?)\b", request, re.I)
        or not asks_for_implementation(rest)
        or _LOOKUP.search(re.sub(r"\b\w+\s*=(?!=)", "", rest))
        or not asks_for_implementation(request)
        or _LOOKUP.search(request)
    ):
        return None
    if _asks_for_its_callers(f"{rest} {request}"):
        return None
    return request, call[1]


def named_function(symbols: list[str], query: str) -> int | None:
    # A selector after a parenthesized Go pointer type can name another
    # target, e.g. (*Queue).Reset(q). The name scanner skips that selector.
    if re.search(r"\(\s*\*\s*(?:\w+\.)?\w+\s*\)\s*\.", query):
        return None
    question, tested = query, ""
    if not asks_for_implementation(query):
        if not (scenario := _test_scenario(query)):
            return None
        question, tested = scenario
    if not asks_about_behavior(question) and (
        not _RESULT_QUESTION.search(question.rpartition("?")[0]) or _LOOKUP.search(question)
    ):
        return None
    names = named_targets(
        query, symbols, require_all_within=settings.code_search_places_query_max_words
    )
    matches = [
        i
        for i, symbol in enumerate(symbols)
        if (owners := names.get(bare_name(symbol))) is not None and (not owners or symbol in owners)
    ]
    if len(matches) != 1:
        return None
    name = bare_name(symbols[matches[0]])
    if tested and (tested != name or not names[name]):
        return None
    # "My client calls f. What will it return?" describes the inputs.
    requests = [
        s
        for s in re.split(r"(?<=[.?!])\s+", question.strip())
        if s.endswith("?") or _LOOKUP.search(s)
    ]
    for request in requests or [query]:
        if asks_for_named_callers(request, name):
            return None
        # In "When does f use it?" the pronoun can refer to an input.
        if not re.search(rf"\b{re.escape(name)}\b", request) and _asks_for_its_callers(request):
            return None
    return matches[0]
