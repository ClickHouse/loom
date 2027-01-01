"""Supporting script methods already in the ranked pool."""

from __future__ import annotations

import asyncio
import re
from typing import Any, NamedTuple

from server.code.app.search.called_helpers import _SCRIPT
from server.code.app.search.priors import _noise_path, query_names_file
from server.code.domain.deadline import Budget
from server.code.domain.extract import bounded_parse
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.extract.lang_typescript import IMPORT_EXTS
from server.code.domain.extract.lang_typescript_nodes import _grammar_for, _parser
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit, budget_units

_MAX_UNITS = 512  # not a setting: the largest ranked pool one query scans for a method
_MAX_BODY = 8192  # not a setting: bound the text parsed for one method
_MAX_READS = 8  # not a setting: cap sibling methods and implementation candidates separately
_CALL = re.compile(r"""(?<![\w.$'"])(?:(\w*)\.)?([a-zA-Z_]\w*)\s*\(([^()]*)\)""")
_LOOKUP = re.compile(
    r"(?:^|[.?!]\s+)where\b|"
    r"\b(?:where\s+\w+|find|locate|paths?|locations?|modules?|signatures?|"
    r"usages?|examples?|files|filenames?|source file|that\s+(?:calls?|uses?|invokes?)|"
    r"declar(?:ations?|e[ds]?)|defin(?:itions?|e[ds]?)|export(?:s|ed)?|"
    r"(?:which|what)\s+(?:\w+\s+){0,2}(?:files?|lines?|methods?|functions?|class(?:es)?))\b",
    re.I,
)
# A comment or a literal can contain a whole example of a call. Keep simple
# quoted keys for registrations and discard the rest of the literal.
_NON_CODE = re.compile(
    r"""//[^\n]*|/\*.*?(?:\*/|\Z)|'(?:\\.|[^'\\])*'?|"(?:\\.|[^"\\])*"?"""
    r"|`(?:\\.|[^`\\])*`?"
    # Division must not eat the opening slash of a following comment.
    r"|(?:(?<=[=(:,;!&|?\[])|(?<==>)|(?<=\breturn))[ \t]*/(?![*/])(?:\\.|[^/\\\n])+/[dgimsuvy]*",
    re.S,
)
_MEMBER = r"(?<![\w.$])this\.#?(\w+)\.(\w+)\s*\("
_RESULT = re.compile(
    r"(?:\b(?:const|let)\s+(\w+)\s*=\s*(?:[\w.]+\s*\?\s*)?|\breturn\s+)"
    r"(?:await\s+)?" + _MEMBER
)
_FIELD = re.compile(r"\bthis\.(#?\w+)\s*=\s*\w+\s*;")
_GUARD = re.compile(r"\bif\s*\(([^;{}]{1,512})\)\s*\{\s*" + _MEMBER)
_PASS = re.compile(_MEMBER + r"([^()]{1,512})\)")
_REGISTRATION = re.compile(r"""\bthis\.(\w+)\.bind\(this\)\s*,\s*['"](\w+)['"]""")
_METHOD = re.compile(r"(?:(?:public|private|protected|async|override)\s+)*(\w+|\[\w+\])\s*\(")


def _target(ranked: list[CodeUnit], query: str) -> int | None:
    # The question helpers import search.
    from server.code.app.answer_excerpts import asks_for_named_callers
    from server.code.app.search.function_question import _RESULT_QUESTION, _implementation_request

    call = _CALL.search(query)
    if not call or query.count("(") != 1 or query.count(")") != 1:
        return None
    owner, name, args = call.groups()
    # A literal argument can name a document. Only the prose describes the request.
    prose = query[: call.start()] + " " + query[call.end() :]
    if (
        not (asks_about_behavior(prose) or _RESULT_QUESTION.search(prose))
        or _LOOKUP.search(prose)
        or not _implementation_request(prose)
        or query_names_file(query)
        or asks_for_named_callers(query, name)
        or asks_for_named_callers(prose, "it")
    ):
        return None
    allowed = {name, *re.findall(r"\w+", args)}
    names, _ = spelled_names(prose, 8)
    if len(names) >= 8 or any(len(p) != 1 or p[0] not in allowed for p in names):
        return None
    matches = [
        i for i, u in enumerate(ranked) if u.symbol.rpartition("::")[2] == name and _production(u)
    ]
    if len(matches) != 1 or matches[0] > 1:
        return None
    target = matches[0]
    parts = ranked[target].symbol.split("::")
    return target if len(parts) == 3 and (not owner or owner == parts[1]) else None


def _production(u: CodeUnit) -> bool:
    return u.kind == "function" and u.path.endswith(_SCRIPT) and _production_path(u.path)


def _production_path(path: str) -> bool:
    # An imported component can compete for the binding even when its
    # source requires a different parser.
    return (
        path.endswith(IMPORT_EXTS)
        and not _noise_path(path, prose=True)
        and not is_test_unit_path(path)
    )


def _code(u: CodeUnit) -> str:
    if u.elided or u.granularity != "unit" or not 0 < len(u.body) <= _MAX_BODY:
        return ""
    lines = retained_source_lines(
        dict(content=u.body, start_line=u.start_line, end_line=u.end_line)
    )
    if not lines:
        return ""
    code = _NON_CODE.sub(
        lambda m: m[0] if m[0][0] in "'\"" and m[0][1:-1].isidentifier() else " ",
        "".join(lines),
    ).strip()
    # A continuation can start inside a block comment. Only keep an
    # unmasked slash between ordinary operands.
    if "/" in code and re.search(r"(?<![\w)\]])/|/(?![\w(\[])", re.sub(r"[ \t]+", "", code)):
        return ""
    return code


def _method(u: CodeUnit) -> str:
    code = _code(u)
    head = _METHOD.match(code)
    if not head or head[1].strip("[]") != u.symbol.rpartition("::")[2]:
        return ""
    return code


class _Call(NamedTuple):
    receiver: str
    name: str
    via: int | None = None
    key: tuple[int, str] | None = None


def _implements(u: CodeUnit, site: _Call) -> bool:
    receiver, name, _, key = site
    parts = u.symbol.split("::")
    if len(parts) == 3 and not key:
        # The file, class name and method must all agree with the receiver.
        owner = receiver[0].upper() + receiver[1:]
        return bool(
            parts[2] == name
            and re.fullmatch(re.escape(owner) + r"(?:[A-Z]\w*)?", parts[1])
            and _method(u).endswith("}")
        )
    if len(parts) != 2 or parts[1] != receiver:
        return False
    code = _code(u)
    if not (
        u.body.startswith(continuation_prefix("//"))
        or re.match(rf"(?:export\s+)?function\s+{re.escape(receiver)}\s*\(", code)
    ):
        return False
    # Factories often assign methods on the returned object. The chunk for
    # one such assignment can start well past the factory's declaration.
    matches = re.findall(
        rf"\b(\w+)\.{re.escape(name)}\s*=\s*(?:async\s+)?function(?:\s+\w+)?"
        r"\s*\(([^()]*)\)\s*\{",
        code,
    )
    if len(matches) != 1:
        return False
    obj, params = matches[0]
    if key:
        slot, value = key
        names = [p.partition(":")[0].strip() for p in params.split(",")]
        if slot >= len(names) or names[slot] != value:
            return False
    return bool(
        re.search(rf"\breturn\s+{obj}\s*;", code) or re.search(rf"\bconst\s+{obj}\s*=\s*{{}}", code)
    )


def _site(root: CodeUnit, ranked: list[CodeUnit], code: str) -> _Call | None:
    direct = list(_RESULT.finditer(code))
    if direct:
        call = direct[0]
        if len(direct) != 1 or (call[1] and not re.search(rf"\b{call[1]}\b", code[call.end() :])):
            return None
        # A callback may end before the result is computed. A return inside
        # a callback belongs to that callback.
        scopes: list[str] = []
        for token in re.findall(r"=>\s*\{|[{}]", code[: call.start()]):
            if token == "}" and scopes:
                scopes.pop()
            else:
                scopes.append(token)
        if any(s != "{" for s in scopes):
            return None
        return _Call(call[2], call[3])

    # A fluent setter can defer the call until another method on the same
    # class checks a field or passes a registered key to a factory method.
    fields = _FIELD.findall(code)
    keys = [key for name, key in _REGISTRATION.findall(code) if root.symbol.endswith("::" + name)]
    if len(fields) + len(keys) != 1 or not re.search(r"\breturn\s+this\s*;", code):
        return None
    value = (fields or keys)[0]
    siblings = [
        i
        for i, u in enumerate(ranked)
        if u is not root
        and u.path == root.path
        and u.symbol.rpartition("::")[0] == root.symbol.rpartition("::")[0]
        and len(u.body) <= _MAX_BODY
        and value in u.body
        and _production(u)
    ]
    if len(siblings) > _MAX_READS:
        return None
    sites = []
    for i in siblings:
        body = _method(ranked[i])
        if fields:
            for condition, receiver, method in _GUARD.findall(body):
                if re.search(rf"\bthis\.{re.escape(value)}\b", condition):
                    sites.append(_Call(receiver, method, i))
        else:
            for receiver, method, args in _PASS.findall(body):
                for slot, arg in enumerate(args.split(",")):
                    if arg.strip() == value:
                        sites.append(_Call(receiver, method, i, (slot, value)))
    return sites[0] if len(sites) == 1 else None


def select_script(ranked: list[CodeUnit], query: str) -> tuple[int, ...]:
    """Select one named method, one receiver implementation and any intervening guard."""
    if (
        not 2 <= len(ranked) <= _MAX_UNITS
        or not any(u.path.endswith(_SCRIPT) for u in ranked[:2])
        or len(query) > 2048
        or not query.rstrip().endswith("?")
        or "```" in query
        or any(u.namespace for u in ranked)
    ):
        return ()
    index = _target(ranked, " ".join(query.split()))
    if index is None:
        return ()
    root = ranked[index]
    code = _method(root)
    if not code.endswith("}") or re.search(r"\bfunction\b", code):
        return ()
    site = _site(root, ranked, code)
    if not site:
        return ()
    folder, separator, _ = root.path.rpartition("/")
    stem = folder + separator + site.receiver
    candidates = [
        i
        for i, u in enumerate(ranked)
        if u.path != root.path
        and u.path.rpartition(".")[0] == stem
        and u.symbol.rpartition("::")[2] in (site.name, site.receiver)
        and _production(u)
    ]
    if len(candidates) > _MAX_READS:
        return ()
    matches = [i for i in candidates if _implements(ranked[i], site)]
    if len(matches) != 1:
        return ()
    return (index, matches[0]) if site.via is None else (index, matches[0], site.via)


def _first_line(code: str, site: _Call, guard: bool) -> int | None:
    if guard:
        # A registered key needs the surrounding code that supplies its value.
        matches = [m for m in _GUARD.finditer(code) if m.group(2, 3) == (site.receiver, site.name)]
        if site.key or len(matches) != 1:
            return None
        start = matches[0].start()
        if code[code.rfind("\n", 0, start) + 1 : start].strip():
            return None
    else:
        head = re.search(
            rf"(?m)^[ \t]*\w+\.{re.escape(site.name)}\s*=\s*(?:async\s+)?function(?:\s+\w+)?"
            r"\s*\([^()]*\)\s*\{",
            code,
        )
        if not head:
            return None
        start = head.start()
    return code.count("\n", 0, start)


def _children(node: Any) -> list[Any]:
    return [c for c in node.named_children if not c.is_extra] if node else []


def _only(node: Any) -> Any:
    items = _children(node)
    return items[0] if len(items) == 1 else None


def parse_script(path: str, data: bytes) -> Any:
    """Give up on optional source when the grammar is busy or unavailable."""
    try:
        parser = _parser(_grammar_for(path))
        wait = bounded_parse.LockWait(0.025)
        if parent := bounded_parse.LOCK_WAIT.get():
            wait.deadline = min(parent.deadline, wait.deadline)
        token = bounded_parse.LOCK_WAIT.set(wait)
        try:
            return bounded_parse.parse(parser, data)
        finally:
            bounded_parse.LOCK_WAIT.reset(token)
    except (
        ImportError,
        LookupError,
        OSError,
        RuntimeError,
        ValueError,
        bounded_parse.ParseTimeout,
    ):
        return None


def _last_line(path: str, lines: list[str], first: int, guard: bool) -> int | None:
    """Let the grammar distinguish division, line comments and regular expressions."""
    prefix = "class Context {\n" if guard else ""
    data = (prefix + "".join(lines) + ("\n}" if guard else "")).encode()
    tree = parse_script(path, data)
    if tree is None:
        return None
    # Parse from the start of the chunk. An isolated suffix can turn a
    # comment or a template string into a valid-looking method assignment.
    start = len((prefix + "".join(lines[:first])).encode())
    start += len(lines[first]) - len(lines[first].lstrip(" \t"))
    stmt = tree.root_node.descendant_for_byte_range(start, start + 1)
    expected = "if_statement" if guard else "expression_statement"
    while stmt and stmt.type != expected:
        stmt = stmt.parent
    if not stmt or stmt.start_byte != start or stmt.has_error or not stmt.named_child_count:
        return None
    if guard:
        if stmt.child_by_field_name("alternative"):
            return None
        block = stmt.child_by_field_name("consequence")
        if not block or block.type != "statement_block":
            return None
        body = [c for c in block.named_children if c.type != "comment"]
        if len(body) != 1 or body[0].type != "expression_statement":
            return None
    else:
        assignment = stmt.named_child(0)
        if (
            stmt.type != "expression_statement"
            or not assignment
            or assignment.type != "assignment_expression"
        ):
            return None
        value = assignment.child_by_field_name("right")
        if not value or value.type != "function_expression":
            return None
    last, offset = stmt.end_point
    last -= int(guard)
    if last >= len(lines) or len(lines[last].rstrip(" \t\r\n").encode()) != offset:
        return None
    suffix = "}" if guard else "};"
    return int(last) if lines[last].rstrip().endswith(suffix) else None


def _source_window(unit: CodeUnit, site: _Call, *, guard: bool) -> CodeUnit | None:
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    if not lines or unit.start_line < 1:
        return None
    code = _NON_CODE.sub(lambda m: re.sub(r"[^\n]", " ", m[0]), "".join(lines))
    first = _first_line(code, site, guard)
    if first is None or (last := _last_line(unit.path, lines, first, guard)) is None:
        return None
    while guard and first and lines[first - 1].lstrip().startswith("//"):
        first -= 1
    return unit.model_copy(
        update={
            "body": "".join(lines[first : last + 1]),
            "start_line": unit.start_line + first,
            "end_line": unit.start_line + last,
            "signature": "",
            "description": "",
            "granularity": "window",
        }
    )


def fit_factory(
    page: list[CodeUnit], group: tuple[int, ...], budget: int, deadline: Budget | None = None
) -> tuple[list[CodeUnit], int] | None:
    """If the method, its caller and the guard all fit, keep that exact source."""
    lead, factory, guard = (page[i] for i in group)
    if not lead.path.endswith(_SCRIPT) or factory.symbol.count("::") != 1:
        return None
    site = _site(lead, [lead, factory, guard], _method(lead))
    if not site or site.via != 2 or not _implements(factory, site):
        return None
    trial = page.copy()
    # Keep the complete caller whenever trimming the factory alone suffices.
    for index in group[1:]:
        if deadline is not None and not deadline.left_ms():
            return None
        window = _source_window(page[index], site, guard=index == group[2])
        if not window:
            return None
        trial[index] = window
        units, tokens = budget_units(trial, budget, body_group=group)
        if len(units) == len(page) and all(units[i].body and not units[i].elided for i in group):
            return units, tokens
    return None


async def factory_page(
    page: list[CodeUnit], group: tuple[int, ...], budget: int, deadline: Budget | None
) -> tuple[list[CodeUnit], int] | None:
    if not page[group[0]].path.endswith(_SCRIPT) or page[group[1]].symbol.count("::") != 1:
        return None
    if deadline is not None and not deadline.left_ms():
        deadline.drop("script excerpt")
        return None
    try:
        async with asyncio.timeout(deadline.left_ms() / 1000 if deadline else None):
            result = await asyncio.to_thread(fit_factory, page, group, budget, deadline)
    except TimeoutError:
        if deadline:
            deadline.drop("script excerpt")
        return None
    if deadline is not None and not deadline.left_ms():
        deadline.drop("script excerpt")
        return None
    return result
