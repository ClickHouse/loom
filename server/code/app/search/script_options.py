"""Calls that process options named in a JavaScript or TypeScript question."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, NamedTuple

from server.code.app.search.priors import is_generated_file
from server.code.app.search.ranked_python import adjacent_source
from server.code.app.search.script_evidence import (
    _CALL,
    _LOOKUP,
    _MAX_BODY,
    _MAX_READS,
    _NON_CODE,
    _code,
    _only,
    _production,
    parse_script,
)
from server.code.app.search.state import _FIRST_PAGE
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.deadline import Budget
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_typescript_nodes import _grammar_for
from server.code.domain.extract.treesitter import ParsedFile
from server.code.domain.extract.ts_call_sites import _FUNCTIONS, ScriptCalls
from server.code.domain.idents import EMBEDDED_IDENT_RE
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.symbol_body import retained_source_lines
from server.code.domain.units import CodeUnit

_OPTION_KEY = re.compile(
    r"""([,{])\s*(['"]?)([a-z]\w*)\2\s*:\s*"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)?"""
)
_RECEIVER_FIELD = re.compile(r"(?<![.\w$])([a-zA-Z_$][\w$]*)\.([a-z]\w*)")
_MEMBER_READ = re.compile(r"\.([a-z]\w*)")
_MEMBER_WRITE = re.compile(
    r"\.([a-z]\w*)\s*(?:\+\+|--|(?:\?\?|\|\||&&|\*\*|<<|>>>?|[-+*/%&|^])?=(?![=>]))"
    r"|(?:\+\+|--|\bdelete\b)\s*[\w$]+\.([a-z]\w*)"
)
_FUNCTION_HEAD = re.compile(
    r"^(?:export\s+(?:default\s+)?)?(?:(?:(?:const|let|var)\s+[\w$]+|module\.exports)\s*=\s*)?"
    r"(?:async\s+)?(?:function(?:\s+[\w$]+)?\s*\([^(){}]*\)|(?:[\w$]+|\([^(){}]*\))\s*=>)\s*"
)
_INNER_BLOCK = re.compile(r"(\b(?:if|for|while)\s*\([^{}()]*\)\s*)?\{([^{}]*)\}")
_DIRECT_CALL = re.compile(r"(?:^|[;(=,:]|\b(?:return|await)\b)\s*([a-zA-Z_$][\w$]*)(?=\s*\()")
_CONDITION = re.compile(r"\bif\s*\(((?:[^();{}\n]|\([^();{}\n]*\))*)\)")
_OPTIONS_TABLE = re.compile(
    r"\s*(?:export\s+)?(?:const|let|var)\s+\w+\s*"
    r"(?::\s*[\w$]+(?:\.[\w$]+)*(?:<[^;={}]{1,256}>)?\s*)?=\s*\{"
)


def _option_names(text: str) -> set[str]:
    return {match[3] for match in _OPTION_KEY.finditer(text)}


def _table_fields(unit: CodeUnit) -> set[str]:
    # An outline can omit lines from the original declaration. Its
    # documentation and string literals can also contain example keys.
    if unit.elided or not 0 < len(unit.body) <= _MAX_BODY:
        return set()
    code = _NON_CODE.sub(
        lambda m: m[0] if m[0][0] in "'\"" and m[0][1:-1].isidentifier() else " ",
        unit.body,
    )
    return _option_names(code) if _OPTIONS_TABLE.match(code) else set()


def _table_scope(lead: CodeUnit, unit: CodeUnit, mentioned: Counter[str], request: str) -> bool:
    owner, _, method = unit.symbol.rpartition("::")
    table = bare_name(lead.symbol)
    if table not in mentioned:
        return owner == lead.symbol.rpartition("::")[0]
    # Naming the table preserves its declaration unless the question calls its own method.
    if owner != lead.symbol or mentioned[table] != 1 or request.count("(") != 1:
        return False
    call = _CALL.search(request)
    return bool(call and call[1] == table and call[2] == method and "{" in call[3])


def _parameters(signature: str) -> list[str]:
    signature = signature.strip().removesuffix("=>").strip()
    params = (
        signature.partition("(")[2].removesuffix(")")
        if "(" in signature
        else signature.rpartition("=")[2]
    )
    args = [s.strip() for s in params.split(",")]
    return args if all(re.fullmatch(r"[a-zA-Z_$][\w$]*", s) for s in args) else []


def _incoming_parameter(signature: str, arity: int) -> str:
    args = _parameters(signature)
    return args[-1] if len(args) == arity else ""


def _checks_table(unit: CodeUnit, names: set[str]) -> bool:
    """A repeated property alone can belong to an unrelated input."""
    code = _code(unit)
    head = _FUNCTION_HEAD.match(code) or re.match(r"[\w$]+\s*\([^(){}]*\)\s*(?=\{)", code)
    if not head or not (arg := _incoming_parameter(head[0], 1)):
        return False
    body = code[head.end() :]
    if re.search(rf"(?<![\w$.]){re.escape(arg)}\s*=(?!=)|\bfunction\s*[\w$]*\s*\(|=>", body):
        return False
    reads = {field for owner, field in _RECEIVER_FIELD.findall(body) if owner == arg}
    return len(names & reads) >= 2 and any(
        owner == arg and field in names
        for test in _CONDITION.findall(body)
        for owner, field in _RECEIVER_FIELD.findall(test)
    )


def _direct_calls(pieces: list[CodeUnit], *, required: str, arity: int) -> set[str]:
    if not pieces or len({u.symbol for u in pieces}) != 1:
        return set()
    first, *rest = sorted(pieces, key=lambda u: u.start_line)
    if first.body.startswith(continuation_prefixes()):
        return set()
    if rest:
        source = adjacent_source(first, rest)
        if not source or len(source) > _MAX_BODY:
            return set()
        first = first.model_copy(update={"body": source, "end_line": rest[-1].end_line})
    code = _code(first)
    if not (head := _FUNCTION_HEAD.match(code)):
        return set()
    body = code[head.end() :].removesuffix(";").rstrip()
    # The options object must reach the check. A sibling can receive a
    # different object even in a straight sequence of calls.
    if not (arg := _incoming_parameter(head[0], arity)):
        return set()
    argument = re.escape(arg)
    straight = re.split(
        r"\b(?:if|else|switch|try|for|while|do|throw)\b|[?{}]|&&|\|\||=>",
        body.removeprefix("{"),
        maxsplit=1,
    )[0]
    callsite = re.search(rf"(?<![\w$.]){re.escape(required)}\s*\(\s*{argument}\s*\)", straight)
    if not callsite or re.search(rf"(?<![\w$]){argument}\s*=(?!=|>)", straight[: callsite.start()]):
        return set()
    # A parameter or local binding can shadow the file's helper.
    names = Counter(re.findall(r"[\w$]+", code))
    if not body.startswith("{"):
        call = re.match(r"([a-zA-Z_$][\w$]*)\s*\(", body)
        return {call[1]} if call and names[call[1]] == 1 else set()
    if not body.endswith("}"):
        return set()
    # Only simple branches and loops share the caller's scope. A returned
    # object or callback can contain calls that run later.
    body = body[1:-1]
    for _ in range(8):
        body, count = _INNER_BLOCK.subn(lambda m: f";{m[2]};" if m[1] else " ", body)
        if not count:
            break
    if "=>" in body or "{" in body or "}" in body:
        return set()
    calls = Counter(_DIRECT_CALL.findall(body))
    return {name for name, count in calls.items() if count == names[name]}


def _imported_reader(
    query: str, stem: str, named: list[CodeUnit], exports: list[CodeUnit]
) -> list[CodeUnit] | None:
    """Do not infer an import from a local spelling or the absence of a reader."""
    imports = re.findall(r"\b(?:imports?|require)\b", query, re.I)
    if not imports:
        return None
    if len(imports) != 1:
        return []
    binding = re.search(
        rf"""\bimport\s+(?:\{{\s*([\w$]+)\s*\}}|([\w$]+))\s+from\s+['"]"""
        rf"""(?:[./\w-]+/)?{re.escape(stem)}(?:\.[cm]?[jt]sx?)?['"]""",
        query,
    )
    if not binding:
        return []
    if binding[1]:
        if named and all(bare_name(unnumbered(u.symbol)) == binding[1] for u in named):
            first = min(named, key=lambda u: u.start_line)
            if re.match(r"export\s+(?!default\b)", _code(first)):
                return named
        return []
    return exports if binding[2] == stem and not named else []


def _checks_named_call(
    scored: list[tuple[CodeUnit, float]],
    unit: CodeUnit,
    requested: set[str],
    query: str,
    fields: set[str],
) -> bool:
    """A sibling can use the same options for a different operation."""
    scope, _, check = unnumbered(unit.symbol).rpartition("::")
    named, exports = [], []
    sibling = False
    for other, _ in scored:
        if other.kind != "function" or other is unit:
            continue
        owner, _, name = unnumbered(other.symbol).rpartition("::")
        if other.path != unit.path:
            # A different module may import only the table. A namesake
            # here does not establish which implementation was called.
            if bare_name(unnumbered(other.symbol)) in requested:
                return False
            continue
        if owner != scope:
            if name in requested:
                return False
            continue
        if name == check and other.symbol != unit.symbol:
            # The spelling of a call does not distinguish two declarations.
            return False
        if name in requested:
            named.append(other)
        elif name == "default" or re.match(
            r"(?:export\s+default\b|module\.exports\s*=)", other.body.lstrip()
        ):
            exports.append(other)
        elif name != check:
            sibling = True
    stem = unit.path.rpartition("/")[2].rsplit(".", 1)[0]
    imported = _imported_reader(query, stem, named, exports)
    if imported == []:
        return False
    if not named and not exports:
        # A separate export can rename a local function without leaving
        # an indexed declaration. Do not infer the route from a sibling.
        return check in requested or (
            not sibling and not re.match(r"(?:export\b|(?:module\.)?exports\b)", _code(unit))
        )
    # Bind a literal in the only or final argument to the same parameter.
    # Nested calls, multiple invocations and defaults can change that binding.
    targets = {bare_name(unnumbered(u.symbol)) for u in named} or {stem}
    if not targets.intersection(requested):
        return False
    invocations = [m[3] for m in _CALL.finditer(query) if m[2] in targets]
    arity = 1
    if invocations:
        args = re.fullmatch(r"\s*(?:([\w$]+|\{[^{}]*\})\s*,\s*)?(\{[^{}]*\})\s*", invocations[0])
        if len(invocations) != 1 or not args or not fields <= _option_names(args[2]):
            return False
        arity += bool(args[1])
    elif "(" in query:
        return False
    if imported or not named:
        return check in _direct_calls(imported or exports, required=check, arity=arity)
    if check in _direct_calls(named, required=check, arity=arity):
        return True
    # Separate export statements may not be indexed. A wrapper alone
    # cannot disambiguate a reader with the requested signature. Require
    # a matching module and a worker with additional positional inputs.
    first = min(named, key=lambda u: u.start_line)
    if (
        stem not in targets
        or not (source := _code(first))
        or re.match(r"(?:export\b|(?:module\.)?exports\b)", source)
        or not (header := _FUNCTION_HEAD.match(source))
        or len(_parameters(header[0])) <= arity
    ):
        return False
    calls = _direct_calls(exports, required=check, arity=arity)
    return check in calls and all(bare_name(unnumbered(u.symbol)) in calls for u in named)


def _checks_again(lead: CodeUnit, unit: CodeUnit, names: set[str]) -> bool:
    """A later condition can concern a different object with the same property."""
    prefix = _code(lead)
    if any(key in names for pair in _MEMBER_WRITE.findall(prefix) for key in pair):
        return False
    if any(
        key in names for test in _CONDITION.findall(prefix) for key in _MEMBER_READ.findall(test)
    ):
        return False
    fields = set(_RECEIVER_FIELD.findall(prefix))
    code = _code(unit)
    reads = Counter(_RECEIVER_FIELD.findall(code))
    return any(
        pair in fields and pair[1] in names and reads[pair] >= 2
        for test in _CONDITION.findall(code)
        for pair in _RECEIVER_FIELD.findall(test)
    )


def prefer_option_checks(
    scored: list[tuple[CodeUnit, float]], leaders: dict[str, int], query: str
) -> None:
    """A close match that checks supplied options can earn the file's coherence lift."""
    from server.code.app.answer_excerpts import called_names
    from server.code.app.search.function_question import asks_for_behavior_source

    if len(query) > 2048 or not query.rstrip().endswith("?") or "}" not in query:
        return
    names = _option_names(query)
    if not 1 <= len(names) <= 8 or not asks_for_behavior_source(query):
        return
    # A key or a quoted value can itself say "default".
    request = _OPTION_KEY.sub(r"\1", query)
    if re.search(r"\bdefaults?\b", request, re.I):
        return
    mentioned = Counter(re.findall(r"[a-zA-Z_$][\w$]*", request))
    # A follow-up can set another field outside the object literal.
    supplied = names.union(re.findall(r"\b([a-z]\w*)\s*:", request))
    # A call inside an option supplies the value, not the requested operation.
    outside = re.sub(r"\{[^{}]*\}", " ", request)
    targets = called_names(outside) | (set(re.findall(r"[a-zA-Z_$][\w$]*", outside)) - supplied)
    choices: dict[str, list[int]] = {}
    tables: dict[str, set[str]] = {}
    reads = 0
    for i, (unit, score) in enumerate(scored):
        lead, best = scored[leaders[unit.path]]
        if (
            unit is lead
            or score < 0.85 * best
            or unit.via != "both"
            or unit.namespace
            or lead.namespace
            or not _production(unit)
            or is_generated_file(unit.path)
        ):
            continue
        if lead.kind == "class_skeleton":
            if lead.path not in tables:
                fields = _table_fields(lead)
                # The declaration can be the only evidence for an omitted field.
                requested = (fields - supplied) & mentioned.keys()
                tables[lead.path] = set() if requested else names.intersection(fields)
            shared = tables[lead.path]
            if len(shared) < 2 or not _table_scope(lead, unit, mentioned, request):
                continue
        elif (
            lead.kind == "function"
            and lead.symbol == unit.symbol
            and lead.end_line + 1 == unit.start_line
            and unit.body.startswith(continuation_prefixes())
        ):
            # An earlier exit can depend on a local assigned from a supplied
            # option, even if the condition never mentions the option again.
            prefix = _code(lead)
            if not prefix or re.search(r"\b(?:throw|return)\b", prefix):
                continue
            shared = names.intersection(_MEMBER_READ.findall(prefix))
        else:
            continue
        if not shared or not any(name in unit.body for name in shared):
            continue
        reads += 1
        if reads > _MAX_READS:
            return
        if lead.kind == "class_skeleton":
            checked = _checks_table(unit, shared)
        else:
            checked = _checks_again(lead, unit, shared)
        if checked:
            choices.setdefault(unit.path, []).append(i)
    for path, candidates in choices.items():
        if len(candidates) != 1:
            continue
        index = candidates[0]
        if path not in tables or _checks_named_call(
            scored, scored[index][0], targets, query, tables[path]
        ):
            leaders[path] = index


def option_fields(root: CodeUnit, query: str) -> set[str]:
    """Recognize behavior questions about several fields, without an explicit call."""
    from server.code.app.search import function_question as question

    if (
        not _production(root)
        or root.via != "both"
        or root.elided
        or root.namespace
        or is_generated_file(root.path)
        or len(root.body) > _MAX_BODY
        or len(query) > 2048
        or not query.endswith("?")
        or "(" in query
        or ")" in query
        or "```" in query
        or "~~~" in query
    ):
        return set()
    # A URL supplied as a value can contain words such as "example".
    prose = re.sub(r"""(['"])https?://[^'"\s]+\1""", " ", query)
    names = {n for n in EMBEDDED_IDENT_RE.findall(prose) if n[0].islower() and "::" not in n}
    if (
        not 2 <= len(names) <= 8
        or _LOOKUP.search(prose)
        or re.search(r"\b(?:headings?|sections?|anchors?|chapters?)\b", prose, re.I)
        or not (asks_about_behavior(prose) or question._RESULT_QUESTION.search(prose))
        or not question._implementation_request(query)
    ):
        return set()
    return names


def uses_options(root: CodeUnit, query: str, headings: set[str]) -> bool:
    names = option_fields(root, query)
    if not headings <= names or root.body.startswith(continuation_prefixes()):
        return False
    # File decay must be independent of parser availability. Only simple
    # arguments in the retained source can identify an option heading.
    body = _code(root).partition("{" if root.symbol.count("::") == 2 else "=>")[2]
    # A parenthesized list in a callback or a signature declares parameters.
    # Count only arguments of a call statement or an assigned call result.
    calls = re.findall(
        r"(?:^|[;{}=])\s*(?:await\s+)?[A-Za-z_$][\w$]*\s*\(([^(){};]*)\)\s*(?=[;}])", body
    )
    passed = {
        match[1]
        for arguments in calls
        for arg in arguments.split(",")
        if (match := re.fullmatch(r"(?:[#\w$]+\??\.)*(\w+)", arg.strip())) and match[1] in names
    }
    return len(passed) >= 2 and headings <= passed


def _runtime_field(node: Any, body: Any) -> bool:
    # A type query can contain the same member expression as a value read.
    # Keep object literal keys, which describe the result at runtime.
    for _ in range(48):
        if node == body:
            return True
        if (
            not node
            or node.type.endswith(("_type", "_signature"))
            or node.type
            in {
                "ambient_declaration",
                "interface_declaration",
                "type_alias_declaration",
                "type_annotation",
                "type_arguments",
                "type_parameters",
                "type_predicate",
                "type_query",
            }
        ):
            return False
        node = node.parent
    return False


class _Function(NamedTuple):
    body: Any
    calls: ScriptCalls
    exported: bool

    def reads(self, fields: set[str]) -> set[str]:
        return {
            word
            for word in fields
            for node in self.calls._occurrences(word.encode()) or []
            if self.body.start_byte <= node.start_byte < self.body.end_byte
            and node.type in {"identifier", "property_identifier", "shorthand_property_identifier"}
            and _runtime_field(node, self.body)
        }

    def arguments(self, name: str) -> list[Any]:
        """A declaration, write or parameter with this spelling can shadow the helper."""
        arguments = []
        for site in self.calls._occurrences(name.encode()) or []:
            callee = site
            if name.startswith("#"):
                callee = site.parent
                if (
                    callee.type != "member_expression"
                    or callee.child_by_field_name("object").type != "this"
                ):
                    return []
            call = callee.parent
            if call.type != "call_expression" or call.child_by_field_name("function") != callee:
                return []
            scope = call
            while scope and scope != self.body:
                if scope.type in _FUNCTIONS or scope.type == "class_body":
                    return []
                scope = scope.parent
            if not scope or not (args := call.child_by_field_name("arguments")):
                return []
            arguments.append(args)
        return arguments


def _parse(unit: CodeUnit, deadline: Budget | None, *, entry: bool = False) -> _Function | None:
    if (
        (deadline and not deadline.left_ms())
        or unit.elided
        or unit.granularity != "unit"
        or unit.start_line < 1
        or not 0 < len(unit.body) <= _MAX_BODY
        or unit.body.startswith(continuation_prefixes())
    ):
        return None
    lines = retained_source_lines(
        dict(content=unit.body, start_line=unit.start_line, end_line=unit.end_line)
    )
    if not lines:
        return None
    code = "".join(lines)
    if "\\u" in code or re.search(r"\b(?:eval|with)\s*\(", code):
        return None
    method = unit.symbol.count("::") == 2
    data = ("class Context {\n" + code + "\n}" if method else code).encode()
    tree = parse_script(unit.path, data)
    if not tree or tree.root_node.has_error or not (node := _only(tree.root_node)):
        return None
    exported = node.type == "export_statement"
    if exported:
        node = node.child_by_field_name("declaration")
    if not node:
        return None
    if method:
        fn = _only(node.child_by_field_name("body"))
        if (
            not fn
            or fn.type != "method_definition"
            or any(c.type in {"static", "get", "set"} for c in fn.children)
        ):
            return None
        name = fn.child_by_field_name("name")
    elif entry and node.type == "function_declaration":
        fn = node
        name = fn.child_by_field_name("name")
    else:
        # A const binding cannot be reassigned by another chunk in the file.
        kind = node.child_by_field_name("kind")
        decl = _only(node)
        if not kind or kind.type != "const" or not decl or decl.type != "variable_declarator":
            return None
        name = decl.child_by_field_name("name")
        fn = decl.child_by_field_name("value")
        if not fn or fn.type != "arrow_function":
            return None
    if (
        not name
        or name.text != bare_name(unit.symbol).encode()
        or not (body := fn.child_by_field_name("body"))
    ):
        return None
    file = ParsedFile(path=unit.path, lang=_grammar_for(unit.path), tree=tree, source=data)
    calls = ScriptCalls(file)
    if entry and calls._occurrences(name.text) != [name]:
        return None
    return _Function(body, calls, exported)


def _passed(args: Any) -> set[str]:
    names = set()
    for arg in args.named_children:
        if arg.type == "member_expression":
            arg = arg.child_by_field_name("property")
        if arg and arg.type in {"identifier", "property_identifier"}:
            names.add(arg.text.decode())
    return names


def _direct(
    root: CodeUnit, candidates: dict[int, CodeUnit], fields: set[str], deadline: Budget | None
) -> tuple[int, ...]:
    helpers = {
        i: u
        for i, u in candidates.items()
        if u.path == root.path
        and u.symbol.rpartition("::")[0] == root.symbol.partition("::")[0]
        and bare_name(u.symbol) in root.body
    }
    if not helpers or not (caller := _parse(root, deadline)):
        return ()
    selected = {}
    for i, unit in helpers.items():
        calls = caller.arguments(bare_name(unit.symbol))
        if len(calls) != 1 or not (passed := _passed(calls[0]) & fields):
            continue
        if (fn := _parse(unit, deadline)) and (used := fn.reads(fields)) & passed:
            selected[i] = used
    if (
        not 1 <= len(selected) <= 2
        or len({field for names in selected.values() for field in names}) < 2
    ):
        return ()
    # A constructor can be much larger than the two helpers deciding the
    # result. The first card is pinned even when only the helpers fit.
    return (0, *selected) if len(selected) == 1 else tuple(selected)


def _literal_source(
    ranked: list[CodeUnit],
    method: CodeUnit,
    caller: _Function,
    query: str,
    deadline: Budget | None,
) -> tuple[int, ...]:
    """Keep a called export already on the page when it contains the requested keys."""
    keys = set(re.findall(r"\b[A-Za-z]\w*(?:-\w+)+\b", query))
    if not 2 <= len(keys) <= 8:
        return ()
    matches = []
    for i, unit in enumerate(ranked[:_FIRST_PAGE]):
        name = bare_name(unit.symbol)
        if (
            unit.via != "both"
            or not _production(unit)
            or is_generated_file(unit.path)
            or unit.symbol.count("::") != 1
            or unit.path == method.path
            or unit.path.rpartition("/")[0] != method.path.rpartition("/")[0]
            or not name.isidentifier()
            or not caller.arguments(name)
            or not all(k in unit.body for k in keys)
            or any(
                other is not unit and bare_name(unnumbered(other.symbol)) == name
                for other in ranked
            )
        ):
            continue
        fn = _parse(unit, deadline)
        if (
            fn
            and fn.exported
            and all(
                any(
                    node.type == "string_fragment"
                    and node.parent.type == "string"
                    and _runtime_field(node, fn.body)
                    for node in fn.calls._occurrences(k.encode()) or []
                )
                for k in keys
            )
        ):
            matches.append(i)
    return tuple(matches) if len(matches) == 1 else ()


def _private(
    ranked: list[CodeUnit],
    candidates: dict[int, CodeUnit],
    fields: set[str],
    query: str,
    deadline: Budget | None,
) -> tuple[int, ...]:
    """Follow this.#method only within the same class and file."""
    for root in ranked[:2]:
        if (
            root.symbol.count("::") != 2
            or not _production(root)
            or root.via != "both"
            or is_generated_file(root.path)
        ):
            continue
        owner = root.symbol.rpartition("::")[0]
        helpers = {
            i: unit
            for i, unit in candidates.items()
            if unit.path == root.path
            and unit.symbol.startswith(owner + "::#")
            and (unit.end_line < root.start_line or unit.start_line > root.end_line)
        }
        if len(helpers) != 2 or not (caller := _parse(root, deadline)):
            continue
        direct = [i for i, u in helpers.items() if caller.arguments(bare_name(u.symbol))]
        if len(direct) != 1:
            continue
        (first,) = direct
        (second,) = helpers.keys() - {first}
        one, two = ranked[first], ranked[second]
        head = _parse(one, deadline)
        if not head or not head.arguments(bare_name(two.symbol)):
            continue
        tail = _parse(two, deadline)
        if not tail:
            continue
        left, right = head.reads(fields), tail.reads(fields)
        if left - right and right - left:
            return first, second, *_literal_source(ranked, one, head, query, deadline)
    return ()


def select_options(
    ranked: list[CodeUnit],
    duplicates: list[CodeUnit],
    fields: set[str],
    query: str,
    deadline: Budget | None,
) -> tuple[int, ...]:
    from server.code.app.search.function_question import group_subject

    counts = Counter((u.path, unnumbered(u.symbol)) for u in [*ranked, *duplicates])
    root = ranked[0]
    if (
        any(counts[u.path, u.symbol] != 1 for u in ranked[:2] if u.kind == "function")
        or any(u.kind == "function" and bare_name(unnumbered(u.symbol)) in fields for u in ranked)
        or any(u.namespace for u in duplicates)
    ):
        return ()
    candidates = {
        i: u
        for i, u in enumerate(ranked[1:], 1)
        if u.path in {root.path, ranked[1].path}
        and u.via == "both"
        and _production(u)
        and not is_generated_file(u.path)
        and len(u.body) <= _MAX_BODY
        and counts[u.path, u.symbol] == 1
        and (u.path != root.path or u.end_line < root.start_line or u.start_line > root.end_line)
        and any(name in u.body for name in fields)
    }
    if len(candidates) > _MAX_READS:
        return ()
    selected = _direct(root, candidates, fields, deadline) or _private(
        ranked, candidates, fields, query, deadline
    )
    for i, j in zip(selected, selected[1:], strict=False):
        one, two = ranked[i], ranked[j]
        if one.path == two.path and not (
            one.end_line < two.start_line or two.end_line < one.start_line
        ):
            return ()
    if selected and group_subject(
        query, ranked[:_FIRST_PAGE], tuple(ranked[i].unit_id for i in selected)
    ):
        return selected
    return ()
