"""Source in MCP search places. A named implementation can use the other matches' space."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from io import StringIO
from textwrap import dedent
from typing import Any

from server.code.app.answer_excerpts import called_names
from server.code.app.search import go_delegation
from server.code.app.search.function_question import (
    excerpt_question,
    method_state_target,
    named_function,
)
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.definition_header import PYTHON_SUFFIXES, python_definition_header
from server.code.domain.extract.lang_reference import is_reference_path
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import QUESTION_STOPWORDS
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
_QUOTED_WORD = re.compile(r"""["'](\w{3,})["']""")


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


def public_spelling(query: str) -> tuple[str, str] | None:
    """Only look up an import if its spelling could focus this question."""
    if "." not in query or "?" not in query or not settings.code_search_places_source_max_lines:
        return None
    if not (question := excerpt_question(query)):
        return None
    names, _ = spelled_names(question, settings.code_search_places_query_max_words + 1)
    qualified = {parts for parts in names if len(parts) > 1}
    if len(qualified) != 1 or len(parts := qualified.pop()) not in (2, 3):
        return None
    if not all(p.isascii() and p.isidentifier() and not p.startswith("_") for p in parts):
        return None
    if len(parts) == 3 and not parts[1][0].isupper():
        return None
    package = parts[0]
    spelling = ".".join(parts)
    # General symbol matching drops receivers and treats several separators alike.
    if package != package.lower() or not re.search(
        rf"(?<![\w.:>]){re.escape(spelling)}(?!\w|\.\w|::|->)", question
    ):
        return None
    if named_function([spelling], question) is None:
        return None
    return package, ".".join(parts[1:])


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


def _input_names(expr: ast.expr) -> set[str]:
    """A local binding can shadow a parameter in the same expression."""
    names: set[str] = set()
    for node in ast.walk(expr):
        if isinstance(node, (ast.Lambda, ast.comprehension, ast.NamedExpr)):
            return set()
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            names.add(node.id)
    return names


def _default_inputs(body: list[ast.stmt], line: int) -> set[str]:
    """Look through branches of this function without entering a nested definition."""
    pending = list(body)
    while pending:
        node = pending.pop()
        if not isinstance(node, ast.If) or not node.lineno < line <= (node.end_lineno or 0):
            continue
        assignment = node.body[0]
        if (
            node.lineno == line - 1
            and isinstance(assignment, ast.Assign)
            and assignment.lineno == assignment.end_lineno == line
        ):
            return _input_names(assignment.value)
        pending.extend(node.body)
        pending.extend(node.orelse)
    return set()


def _python_function(source: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    if len(source) > 16384:
        return None
    try:
        tree = ast.parse(dedent(source))
    except (SyntaxError, ValueError, RecursionError):
        return None
    if len(tree.body) == 1 and isinstance(
        fn := tree.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)
    ):
        return fn
    return None


def _argument_guard(lines: list[str], prefix: int, center: int, words: list[str]) -> set[int]:
    """An omitted argument and an invalid explicit value can take different branches."""
    name, sep, _ = lines[center].strip().partition(" = ")
    if (
        not sep
        or not name.isidentifier()
        or name.lower() not in words
        or lines[center - 1].strip() != f"if {name} is None:"
        or len(lines) + sum(map(len, lines)) > 16384
        or any("\r" in line for line in lines)
        or not (fn := _python_function("\n".join(lines[prefix:])))
    ):
        return set()
    supplied = {
        a.arg
        for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
        if a.arg.lower() in words
    }
    if name not in supplied:
        return set()
    # Require a shared second input, not a distant error that happens to mention one name.
    inputs = _default_inputs(fn.body, center - prefix + 1) & (supplied - {name})
    if not inputs:
        return set()
    guards = []
    for statement in fn.body:
        if (
            isinstance(statement, ast.If)
            and statement.lineno > center - prefix + 2
            and statement.end_lineno == statement.lineno + 1
            and len(statement.body) == 1
            and isinstance(statement.body[0], ast.Raise)
            and not statement.orelse
        ):
            tested = _input_names(statement.test)
            if name in tested and inputs & tested:
                guards.append(prefix + statement.lineno - 1)
    if len(guards) != 1:
        return set()
    return {center - 1, center, guards[0], guards[0] + 1}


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
    # Reserve both branches together or leave the ordinary window alone.
    if header and (guard := _argument_guard(lines, prefix, centers[0], words)):
        pair = kept | {i: lines[i] for i in guard}
        if len(pair) <= cap and all(len(lines[i]) <= PLACE_LINE_CHARS for i in guard):
            place["lines"] = [f"{first + j}: {text}" for j, text in sorted(pair.items())]
            if estimate_json_tokens(places) <= budget:
                kept, accepted = pair, place["lines"]
    for i in _focus_order(centers, kept, lines, words, cap):
        if len(accepted) == cap:
            break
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
    if "body" not in place:
        return
    owner, _, name = rows[target]["symbol"].rpartition("::")
    go = place["path"].endswith(".go")
    if go:
        symbols = [row.get("symbol") or "" for row in rows]
        index = go_delegation.helper_index(symbols, symbols[target], place["body"])
        if index is None or index >= len(places) or rows[index].get("path") != place["path"]:
            return
        i = index
        symbol = symbols[i]
    elif place["path"].endswith(PYTHON_SUFFIXES):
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
    else:
        return
    if rows[i].get("kind") != "function" or rows[i].get("symbol") != symbol:
        return
    lines, prefix = _source_lines(rows[i])
    if (
        prefix is None
        or len(lines) - prefix > settings.code_search_places_source_max_lines
        or any(_CHUNK_MARKER.match(line.strip()) for line in lines)
    ):
        return
    body = "".join(lines[prefix:])
    if go:
        if (
            rows[i]["start_line"] <= place["end_line"]
            and rows[i]["end_line"] >= place["start_line"]
        ):
            return
        if not go_delegation.declares_method(symbol, body):
            return
    elif prefix or not _instance_method(lines, bare_name(symbol)):
        return
    prior = places[i]
    places[i] = {**prior, "body": body}
    places[i].pop("lines", None)
    if estimate_json_tokens(places) > budget:
        places[i] = prior
    elif go:
        note = f"called by {name} at line {place['start_line'] + 1}"
        reason = prior.get("reason")
        linked = {**places[i], "reason": f"{reason}, {note}" if reason else note}
        plain, places[i] = places[i], linked
        if estimate_json_tokens(places) > budget:
            places[i] = plain


def _assigned_fields(source: str) -> set[str]:
    """Use assignments in the method itself, without diving into nested scopes."""
    if not (fn := _python_function(source)):
        return set()
    return {
        target.attr
        for node in fn.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Attribute)
        and isinstance(target.value, ast.Name)
        and target.value.id == "self"
    }


def _class_method(
    rows: list[dict[str, Any]],
    places: list[dict[str, Any]],
    query: str,
) -> list[dict[str, Any]]:
    """Spend a repeated method signature on the code that changes the requested field."""
    head, method = rows[:2]
    if (
        head.get("kind") != "class_skeleton"
        or method.get("kind") != "function"
        or head.get("path") != method.get("path")
        or not method["path"].endswith(PYTHON_SUFFIXES)
        or len(places[0].get("lines", [])) != 2
        or not places[1].get("lines")
    ):
        return places
    symbols = [row.get("symbol") or "" for row in rows]
    owner, _, name = symbols[1].rpartition("::")
    if (
        not owner
        or owner != symbols[0]
        or not name.isidentifier()
        or sum(unnumbered(s) == symbols[1] for s in symbols) != 1
        or not re.match(rf"class {re.escape(bare_name(owner))}\b", places[0]["lines"][0])
    ):
        return places
    lines, prefix = _source_lines(method)
    if (
        prefix != 0
        or not _instance_method(lines, name)
        or not isinstance(start := head.get("start_line"), int)
        or not isinstance(end := head.get("end_line"), int)
        # The first chunk of a longer definition can parse by itself.
        or not start < method["start_line"] <= method["end_line"] == end
    ):
        return places
    signature = lines[0].strip()
    if (
        len(lines) > settings.code_search_places_source_max_lines
        or any(_CHUNK_MARKER.match(line.strip()) for line in lines)
        or places[0]["lines"][1] != signature
        or places[1]["lines"][0] != f"{method['start_line']}: {signature}"
        or not (fields := _assigned_fields(method["body"]))
        or method_state_target(query, [unnumbered(s) for s in symbols], fields) != 1
    ):
        return places
    budget = estimate_json_tokens(places)
    result = [p.copy() for p in places]
    result[0]["lines"] = result[0]["lines"][:1]
    del result[1]["lines"]
    result[1]["body"] = method["body"]
    # Keep helper matches. Take space from other outlines first and only
    # then from secondary matches, starting at the end of the page.
    helpers = called_names(method["body"], include_type_arguments=True)
    for skeleton in (True, False):
        for i in reversed(range(2, len(result))):
            matches = result[i].get("lines")
            if (
                not matches
                or (rows[i].get("kind") == "class_skeleton") != skeleton
                or bare_name(unnumbered(symbols[i])) in helpers
            ):
                continue
            if estimate_json_tokens(result) <= budget:
                return result
            if skeleton:
                del result[i]["lines"]
            elif len(matches) > 1:
                result[i]["lines"] = matches[:1]
    return result if estimate_json_tokens(result) <= budget else places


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
    if not (question := excerpt_question(query)):
        return _class_method(rows, places, query) if not public_import else places
    symbols = [row.get("symbol") or "" for row in rows]
    if public_import:
        # Match on the public spelling. Keep the defining symbol in the answer.
        owner, public = public_import
        symbols = [public if symbol == owner else symbol for symbol in symbols]
    target = named_function(symbols, question)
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
        lines, prefix, words, focused, budget, target, question
    ):
        return places
    _related_matches(rows, places, focused, budget, target)
    _helper_source(rows, focused, target, budget)
    return focused
