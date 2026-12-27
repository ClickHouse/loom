"""A source-only pick for one well-supported implementation location."""

from __future__ import annotations

import math
import re

from server.code.app.search.preview import _OTHER_INTENT, preview_source_path
from server.code.app.search.priors import (
    _QUERY_STOPWORDS,
    asks_for_docs,
    asks_for_tests,
    query_names_file,
)
from server.code.app.search.shape import mentions_failure
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.index.question_kind import mentions_incident
from server.code.domain.units import CodeUnit

_LOCATION = re.compile(r"^(?:where (?:do|does|is|are)|which|find|locate|show(?: me)?)\s+", re.I)
_OTHER_REQUEST = re.compile(
    r"[?!;#/\x60\\]|\.\s|\d+\.\d+|\b(?:what|why|where|which|how|trace\w*|follow|"
    r"two|both|between|then|multiple|files|locations|places|functions|methods|stages|steps|"
    r"add|delete\w*|fix\w*|chang\w*|patch\w*|edit\w*|updat\w*|repair\w*|remov\w*|"
    r"replac\w*|modify|rename|refactor\w*|debug\w*|diagnos\w*|investigate|should|"
    r"regress\w*|stop\w*|unable|problem|issue|symptoms?|duplicate\w*|deadlock\w*)\b",
    re.I,
)
_COMMON = _QUERY_STOPWORDS | frozenset(
    "method function through only show type implementation ask find same "
    "but any them other classes given".split()
)
# A preview can surface files the prompt hook hides. Keep its test and
# non-source exclusions here so both definitions can reach the caller.
_HIDDEN_PATH = re.compile(
    r"(?:^|/)(?:tests?|__tests__|specs?|test[-_]?data)/"
    r"|(?:^|/)(?:g?test_[^/]+|[^/]+[_-]test|[^/]+\.(?:test|spec)|[^/]*Tests?)\.\w+$"
    r"|(?:^|/)(?:(?i:readme)|migrations/\d[^/]*\.py"
    r"|external/[^/]+/.*\.(?:c|cc|cpp|cxx|h|hpp|hxx|ipp|inl))$"
    r"|^(?:(?:extern|release)/|(?:(?:setup|fabfile|noxfile)\.py|pyproject\.toml)$)",
    re.ASCII,
)
_HEAD = 40  # not a setting: bound the text inspected before deciding on the model call
_BODY_CHARS = 2200  # not a setting: bound matching even on a large definition


def _location(query: str) -> bool:
    """Only a single English navigation question can take the length-only issue route."""
    opening = _LOCATION.match(query)
    return bool(
        opening
        and len(query) <= 512
        and query.isascii()
        and query.isprintable()
        and not _OTHER_REQUEST.search(query[opening.end() :].removesuffix("?"))
        and not mentions_incident(query)
        and not mentions_failure(query)
        and not _OTHER_INTENT.search(query)
        and not asks_for_tests(query)
        and not asks_for_docs(query)
        and not query_names_file(query)
    )


def source_picks(query: str, ranked: list[CodeUnit]) -> list[CodeUnit]:
    """Keep the fused leader's file only when its source independently supports it.

    Count distinct matching words in each body and again in its qualified
    name. Subtract log(rank) so a weak match deep in the pool needs more
    evidence. Require a margin of one word over every competing file.
    """
    if not ranked or not _location(query):
        return []
    path = ranked[0].path
    if not path or not preview_source_path(path) or _HIDDEN_PATH.search(path):
        return []
    terms = frozenset(w for w in code_tokens(query) if len(w) >= 3 and w not in _COMMON)
    if len(terms) < 4:
        return []

    candidates = []
    for rank, unit in enumerate(ranked[:_HEAD], 1):
        name = terms.intersection(code_tokens(unit.symbol[:_BODY_CHARS]))
        body = terms.intersection(code_tokens(unit.body[:_BODY_CHARS]))
        score = len(body) + len(name) - math.log(rank)
        candidates.append((score, bool(name) and len(body | name) >= 4, len(body), unit))
    candidates.sort(key=lambda row: -row[0])
    best, supported, hits, first = candidates[0]
    if (
        not supported
        or hits < 2
        or first.via != "both"
        or first.kind not in ("function", "class_skeleton")
        or first.path != ranked[0].path
        or any(best - score < 1 and unit.path != first.path for score, _, _, unit in candidates)
    ):
        return []

    # Chunks of one declaration cannot corroborate each other. Stop at the
    # first competing file rather than drawing support from weaker matches.
    for _, _, matches, other in candidates[1:]:
        if other.path != first.path:
            break
        if (
            matches >= 2
            and other.via == "both"
            and other.kind in ("function", "class_skeleton")
            and other.symbol
            and other.symbol != first.symbol
        ):
            return [first, other]
    return []
