"""Source in MCP search places. A named implementation can use the other matches' space."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from io import StringIO
from typing import Any

from server.code.app.answer_excerpts import asks_for_named_callers, called_names, named_targets
from server.code.app.search.priors import asks_for_implementation, query_names_file
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.definition_header import PYTHON_SUFFIXES, python_definition_header
from server.code.domain.extract.lang_reference import is_reference_path
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import QUESTION_STOPWORDS, asks_about_behavior
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import estimate_json_tokens
from server.settings import settings

PLACE_MATCHING_LINES = 2
PLACE_LINE_CHARS = 120
# The first place carries its source when no other result competes with it (it is
# the only one, or its score is this many times the second's) and the source is
# short: a body costs its lines on every later request, a missing one a read.
TOP_SOURCE_LEAD = 2.0
_QUERY_WORD = re.compile(r"\w{3,}")
# A three-letter word is common inside longer ones (`set` in `offset`, `for` in
# `format`): it matches a whole word or one part of an identifier (`set_quota`,
# `setQuota`). A longer word matches anywhere, so `symbol` finds `free_symbols`.
_CAMEL_HUMP = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_IDENTIFIER_PART = re.compile(r"[^\W_]+")
# A line the chunker wrote, not source: a continued piece's header, an elided body,
# a window's pointer to the next, after the language's comment leader if it has one.
_CHUNK_MARKER = re.compile(r"(?:\S+ )?… (?:continued |body elided )")
# Look for a branch, a transfer of control or an assignment. A declaration or
# doc comment can repeat every word in the question without showing the behavior.
_STATEMENT = re.compile(
    r"^(?:(?:if|elif|switch|unless|case|guard|except|catch|for|while|else if)\b.*[:{]"
    r"|(?:return|yield|raise|throw|await|break|continue)\b"
    r"""|(?:const |let |var )?[\w.$\[\]'"-]+ [:+\-*/&|?]?=(?!=))"""
)
# Not a setting: `code_search_places_source_max_lines` is the operator's bound on the
# source of a place. Under it, the lines kept around a statement stop at this many.
_WINDOW_LINES = 14
_RESULT_QUESTION = re.compile(r"(?:^|[.?!]\s+)(?:what|which|does|do|will|would|can)\b", re.I)
_LOOKUP = re.compile(
    r"\b(?:where|files?|paths?|locate|find|(?:define|declare|export)[ds]?|"
    r"callers?|references?|signatures?)\b",
    re.I,
)
_QUOTED_WORD = re.compile(r"""["'](\w{3,})["']""")
_QUALIFIED_CALL = re.compile(r"(?<![\w.:])(?:\w+(?:\.|::))+(\w+)\s*\(")
_TEST_CONTEXT = re.compile(r"\b(?:test|testing)\b", re.I)
_TEST_REQUEST = re.compile(
    r"\b(?:write|writing|list|show|find|locate|add|create|update|provide|generate)\s+"
    r"(?:\w+\s+){0,3}tests?\b",
    re.I,
)


def _source_lines(row: dict[str, Any]) -> tuple[list[str], int | None]:
    """The body's physical lines and the offset of the first source line, if known."""
    body, start, end = row.get("body"), row.get("start_line"), row.get("end_line")
    if not isinstance(body, str) or not body:
        return [], None
    lines = list(StringIO(body, newline="\n"))
    if (
        row.get("kind") == "file_header"
        and is_reference_path(row["path"])
        and re.fullmatch(r"… \d+ more chars elided \(reference head only\)\n", lines[-1])
    ):
        return lines[:-1], None
    if (
        not isinstance(start, int)
        or start < 1
        or not isinstance(end, int)
        or row.get("elided")
        or row.get("granularity", "unit") != "unit"
    ):
        return lines, None
    # A doc comment can add exactly as many lines as a skeleton drops.
    source = retained_source_lines({**row, "content": body})
    if source is None or (len(source) != len(lines) and row.get("kind") != "function"):
        return lines, None
    return lines, len(lines) - len(source)


def query_words(query: Any) -> list[str]:
    words = {word.lower() for word in _QUERY_WORD.findall(str(query or ""))}
    return sorted(words, key=lambda word: (-len(word), word))[
        : settings.code_search_places_query_max_words
    ]


def _hits(lines: list[str], words: list[str]) -> list[tuple[int, int, bool]]:
    """Rank by matched characters. Flag hits that include more than stop words."""
    hits = []
    for offset, line in enumerate(lines):
        text = line.strip()
        if _CHUNK_MARKER.match(text):
            continue
        low = text.lower()
        parts = set(_IDENTIFIER_PART.findall(_CAMEL_HUMP.sub(" ", text).lower()))
        matched = [word for word in words if word in (low if len(word) > 3 else parts)]
        if matched:
            hits.append(
                (-sum(map(len, matched)), offset, not QUESTION_STOPWORDS.issuperset(matched))
            )
    return sorted(hits)


def matching_lines(row: dict[str, Any], words: list[str]) -> list[str]:
    """The highest scoring matches in source order."""
    lines, prefix = _source_lines(row)
    shown = sorted(offset for _, offset, _ in _hits(lines, words)[:PLACE_MATCHING_LINES])
    return [
        (f"{row['start_line'] + i - prefix}: " if prefix is not None and i >= prefix else "")
        + lines[i].strip()[:PLACE_LINE_CHARS]
        for i in shown
    ]


def top_source(rows: list[dict[str, Any]]) -> bool:
    lines, prefix = _source_lines(rows[0])
    if prefix != 0 or len(lines) > settings.code_search_places_source_max_lines:
        return False
    if len(rows) == 1:
        return True
    lead, second = rows[0].get("score"), rows[1].get("score")
    return (
        isinstance(lead, (int, float))
        and isinstance(second, (int, float))
        and second > 0
        and lead >= TOP_SOURCE_LEAD * second
        # scores of two namespaces are not on one scale
        and rows[0].get("namespace") == rows[1].get("namespace")
    )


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
    # The setup names the method. A later request for its callers may
    # refer to it by a pronoun or simply ask to list call sites.
    intent = re.sub(
        r"\b(?:this|that|the)\s+(?:method|function|call)\b", "it", f"{rest} {request}", flags=re.I
    )
    if asks_for_named_callers(intent, "it"):
        return None
    return request, call[1]


def _named_function(symbols: list[str], query: str) -> int | None:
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
    if any(asks_for_named_callers(s, name) for s in requests or [query]):
        return None
    return matches[0]


def public_spelling(query: str) -> tuple[str, str] | None:
    """Only look up an import if its spelling could focus this question."""
    if "." not in query or "?" not in query or not settings.code_search_places_source_max_lines:
        return None
    names, _ = spelled_names(query, settings.code_search_places_query_max_words + 1)
    qualified = {parts for parts in names if len(parts) > 1}
    if len(qualified) != 1 or len(parts := qualified.pop()) != 2:
        return None
    package, name = parts
    if not all(p.isascii() and p.isidentifier() and not p.startswith("_") for p in parts):
        return None
    spelling = ".".join(parts)
    # General symbol matching drops receivers and treats several separators alike.
    if package != package.lower() or not re.search(
        rf"(?<![\w.:>]){re.escape(spelling)}(?!\w|\.\w|::|->)", query
    ):
        return None
    if _named_function([spelling], query) is None:
        return None
    return package, name


def _focus_order(
    centers: list[int], kept: dict[int, str], lines: list[str], words: list[str], cap: int
) -> list[int]:
    # A comment can name a separate branch. Grow both ranges a line at a time.
    focus = [centers[0]]
    for i, text in sorted(kept.items()):
        if text.lstrip().startswith(("# ", "//", "/*", "-- ")):
            focus.append(i)
    # Distinct options can be handled far apart in the same function.
    keys = set(words) - QUESTION_STOPWORDS
    selected = keys.intersection(_QUOTED_WORD.findall(lines[centers[0]].lower()))
    if selected:
        for i in centers[1:]:
            if (keys - selected).intersection(_QUOTED_WORD.findall(lines[i].lower())):
                focus.append(i)
                break
    order = list(focus)
    for distance in range(1, cap + 1):
        for center in focus:
            order.extend((center + distance, center - distance))
    return order


def _defaults_supplied(signature: str, query: str) -> bool:
    """Keep defaults unless one explicit call supplies them all by name."""
    if signature.lstrip().startswith("@"):
        return False
    if "=" not in signature:
        return True
    if len(signature) > 1024 or len(query) > 1024 or re.search(r"\bdefaults?\b", query, re.I):
        return False
    try:
        node = ast.parse(signature.strip() + "\n    pass").body[0]
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or node.decorator_list:
            return False
        # Count nested calls too. Only a single, simple call can replace a default.
        starts = list(re.finditer(rf"\b{re.escape(node.name)}\s*\(", query))
        if len(starts) != 1:
            return False
        text, end, _ = query[starts[0].start() :].partition(")")
        call = ast.parse(text + end, mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return False
    if not isinstance(call, ast.Call) or node.args.posonlyargs:
        return False
    args = node.args
    defaults = {a.arg for a in args.args[len(args.args) - len(args.defaults) :]}
    defaults.update(
        a.arg for a, v in zip(args.kwonlyargs, args.kw_defaults, strict=True) if v is not None
    )
    return defaults <= {kw.arg for kw in call.keywords}


def _complete_after_docstring(
    lines: list[str],
    prefix: int,
    doc: range,
    kept: dict[int, str],
    hits: list[tuple[int, int, bool]],
    cap: int,
    query: str,
) -> Iterator[list[int]]:
    """Try the executable lines together before settling for a cut branch."""
    body = {i for i in range(doc.stop, len(lines)) if lines[i].strip()}
    if body <= kept.keys() or not PLACE_MATCHING_LINES < len(body) <= cap:
        return
    if any(len(lines[i]) > PLACE_LINE_CHARS for i in body | kept.keys()):
        return
    if len(body | kept.keys()) <= cap:
        yield sorted(body | kept.keys())
    # A match can start an explanation that wraps onto a line with no match.
    visible = {i for i in kept if i in doc and lines[i].strip() not in {'"""', "'''"}}
    keep_doc = any(
        i in visible and (specific or rank < PLACE_MATCHING_LINES)
        for rank, (_, i, specific) in enumerate(hits)
    )
    required = body | visible if keep_doc else body
    signature = {i for i in kept if i < doc.start}
    if len(required | signature) <= cap:
        yield sorted(required | signature)
    if (
        signature
        and len(required) <= cap
        and _defaults_supplied("\n".join(lines[prefix : doc.start]), query)
    ):
        yield sorted(required)


def _statement_window(
    physical: list[str],
    prefix: int,
    words: list[str],
    places: list[dict[str, Any]],
    budget: int,
    target: int,
    query: str,
) -> bool:
    """Keep the source matches, then expand around the strongest matching statement."""
    place = places[target]
    # A docstring can describe the nearby branch, but a code example inside
    # it must not draw the excerpt away from the implementation.
    doc = range(0)
    header = None
    if place["path"].endswith(PYTHON_SUFFIXES):
        header = python_definition_header(physical[prefix:])
        if header:
            doc = range(prefix + header.signature, prefix + header.end)
    lines = [line.rstrip("\r\n") for line in physical]
    hits = _hits(lines, words)
    kept = {
        i: lines[i][:PLACE_LINE_CHARS] for _, i, _ in hits[:PLACE_MATCHING_LINES] if i >= prefix
    }
    centers = [
        i
        for _, i, specific in hits
        if specific
        and i > prefix
        and i not in doc
        and len(lines[i]) <= PLACE_LINE_CHARS
        and _STATEMENT.match(lines[i].lstrip())
    ]
    cap = min(_WINDOW_LINES, settings.code_search_places_source_max_lines)
    if not kept or not centers or cap <= PLACE_MATCHING_LINES:
        return False
    first = place["start_line"] - prefix
    accepted: list[str] = []
    for i in _focus_order(centers, kept, lines, words, cap):
        if i in kept or not prefix <= i < len(lines) or not lines[i].strip():
            continue
        if len(lines[i]) > PLACE_LINE_CHARS:
            continue
        kept[i] = lines[i]
        place["lines"] = [f"{first + j}: {text}" for j, text in sorted(kept.items())]
        if estimate_json_tokens(places) > budget:
            del kept[i]
            break
        accepted = place["lines"]
        if len(accepted) == cap:
            break
    if doc and header and header.closed and len(accepted) > PLACE_MATCHING_LINES:
        for selection in _complete_after_docstring(lines, prefix, doc, kept, hits, cap, query):
            place["lines"] = [f"{first + j}: {lines[j]}" for j in selection]
            if estimate_json_tokens(places) <= budget:
                return True
    place["lines"] = accepted
    return len(accepted) > PLACE_MATCHING_LINES


def _related_matches(
    rows: list[dict[str, Any]],
    places: list[dict[str, Any]],
    focused: list[dict[str, Any]],
    budget: int,
    target: int,
) -> None:
    """Keep matches mentioning the function. Sharing a field can be incidental."""
    name = bare_name(rows[target]["symbol"])
    for i in range(len(focused)):
        row, old, place = rows[i], places[i], focused[i]
        if (
            "lines" not in old
            or "lines" in place
            or row.get("kind") == "class_skeleton"
            or bare_name(row.get("symbol") or "") == name
        ):
            continue
        if not any(name in re.findall(r"\w+", line) for line in old["lines"]):
            continue
        place["lines"] = old["lines"]
        if estimate_json_tokens(focused) > budget:
            del place["lines"]
            break


def _instance_method(lines: list[str], name: str) -> bool:
    return bool(
        lines and re.match(rf"(?:async )?def {re.escape(name)}\(\s*self\b", lines[0].lstrip())
    )


def _returned_method(body: str, name: str) -> str | None:
    """Recognize a direct return or one local passed to a decoder."""
    source = list(StringIO(body, newline="\n"))
    if not _instance_method(source, name):
        return None
    header = python_definition_header(source)
    if not header:
        return None
    statements = [line.strip() for line in source[header.end :] if line.strip()]
    if not 1 <= len(statements) <= 2:
        return None
    call = re.fullmatch(r"(?:return |(\w+) = )(?:await )?self\.(\w+)\([\w., =*]*\)", statements[0])
    if not call:
        return None
    if len(statements) == 1:
        return call[2] if not call[1] else None
    if call[1] and re.fullmatch(rf"return (?:{call[1]}|\w+\({call[1]}\))", statements[1]):
        return call[2]
    return None


def _helper_source(
    rows: list[dict[str, Any]], places: list[dict[str, Any]], target: int, budget: int
) -> None:
    """A short wrapper can leave room for the method that supplies its result."""
    place = places[target]
    if "body" not in place or not place["path"].endswith(PYTHON_SUFFIXES):
        return
    owner, _, name = rows[target]["symbol"].rpartition("::")
    helper = _returned_method(place["body"], name)
    if "::" not in owner or not helper or helper == name:
        return
    symbol = f"{owner}::{helper}"
    hits = [
        i
        for i, row in enumerate(rows)
        if row.get("path") == place["path"] and unnumbered(row.get("symbol") or "") == symbol
    ]
    if len(hits) != 1 or not target < (i := hits[0]) < len(places):
        return
    if rows[i].get("kind") != "function" or rows[i].get("symbol") != symbol:
        return
    lines, prefix = _source_lines(rows[i])
    if (
        prefix != 0
        or len(lines) > settings.code_search_places_source_max_lines
        or not _instance_method(lines, helper)
        or any(_CHUNK_MARKER.match(line.strip()) for line in lines)
    ):
        return
    prior = places[i]
    places[i] = {**prior, "body": rows[i]["body"]}
    places[i].pop("lines", None)
    if estimate_json_tokens(places) > budget:
        places[i] = prior


def focus_named_function(
    rows: list[dict[str, Any]],
    places: list[dict[str, Any]],
    query: Any,
    words: list[str],
    *,
    public_import: tuple[str, str] | None = None,
) -> list[dict[str, Any]]:
    """A question about one named function can spend the page's match budget on it."""
    if (
        len(places) < 2
        or "body" in places[0]
        or not settings.code_search_places_source_max_lines
        or any(row.get("namespace") != rows[0].get("namespace") for row in rows)
        or not isinstance(query, str)
    ):
        return places
    symbols = [row.get("symbol") or "" for row in rows]
    if public_import:
        # Match on the public spelling. Keep the defining symbol in the answer.
        owner, public = public_import
        symbols = [public if symbol == owner else symbol for symbol in symbols]
    target = _named_function(symbols, query)
    if (
        target is None
        or target >= len(places)
        or rows[target].get("kind") != "function"
        or not places[target].get("lines")
    ):
        return places
    lines, prefix = _source_lines(rows[target])
    if prefix is None or any(_CHUNK_MARKER.match(line.strip()) for line in lines):
        return places
    budget = estimate_json_tokens(places)
    # Reserve possible helper matches before expanding a wrapper. Type arguments
    # and indexing can separate a name from its call parentheses.
    source = "".join(lines[prefix:])
    helpers = called_names(source, include_type_arguments=True)
    focused = [p.copy() for p in places]
    for i, item in enumerate(focused):
        if (
            i == target
            or rows[i].get("kind") != "function"
            or bare_name(rows[i].get("symbol") or "") not in helpers
        ):
            item.pop("lines", None)
    place = focused[target]
    if len(lines) - prefix <= settings.code_search_places_source_max_lines:
        place["body"] = source
        if estimate_json_tokens(focused) > budget:
            del place["body"]
    if "body" not in place and not _statement_window(
        lines, prefix, words, focused, budget, target, query
    ):
        return places
    _related_matches(rows, places, focused, budget, target)
    _helper_source(rows, focused, target, budget)
    return focused
