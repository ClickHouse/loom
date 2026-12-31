"""Distinguish a trace's endpoints from the types passed through them."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_links import _terms
from loom.file_selection import _OTHER_INTENT, _locations, _ordered_anchors, _parts, _spelling

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

    from loom.file_catalog import FileCatalog, _Declaration


_HELPER = re.compile(r"\b(?:which|what) (?:\w+ ){0,2}(?:helper|callee|function|method)\b", re.I)
_ARG = re.compile(r"\b(?i:with|using|taking|given) (?:(?i:an?|the) )?([A-Z]\w*)\b")
_RESULT = re.compile(r"\b(?i:returns?|returning|yields?|yielding) (?:(?i:an?|the) )?([A-Z]\w*)\b")
_TRACE = re.compile(r"(?i:trace|follow) ([A-Z]\w*\.[a-z]\w*) ")
_OTHER = re.compile(
    r"\b(?:no|not|never|without|except|before|after|instead|unless|or|but|then|also|plus|if|when)\b"
    r"|\band (?!which |what )",
    re.I,
)


def contextual_names(query: str, anchors: tuple[str, ...]) -> bool:
    """A request for a helper cannot be answered by listing its inputs and results."""
    if len(anchors) < 2 or not _HELPER.search(query):
        return False
    roles = Counter(m[1] for role in (_ARG, _RESULT) for m in role.finditer(query))
    names = Counter(re.findall(r"\b\w+\b", query))
    return any(name in anchors and names[name] == count for name, count in roles.items())


def _parser() -> Parser | None:
    try:
        import tree_sitter_java
        from tree_sitter import Language, Parser

        return Parser(Language(tree_sitter_java.language()))
    except (ImportError, OSError, ValueError, TypeError):
        # An absent extra or incompatible grammar leaves the question to live search.
        return None


_Key = tuple[str, str, str]
_Words = frozenset[bytes]


class Route(NamedTuple):
    paths: tuple[str, str]
    saved: _Words
    restored: _Words
    predicate: _Words
    exception: _Words


class Trace(NamedTuple):
    key: _Key
    caller: set[str]
    helper: set[str]
    restore: bool
    contrast: set[str]

    def paths(
        self, routes: Mapping[_Key, Route], digest: Callable[[str], bytes]
    ) -> tuple[str, ...]:
        route = routes.get(self.key)
        if not route:
            return ()
        property_words = route.restored if self.restore else route.saved
        if self.caller and not property_words.issuperset(map(digest, self.caller)):
            return ()
        if self.helper and (
            not route.predicate or not route.predicate.issubset(map(digest, self.helper))
        ):
            return ()
        if self.contrast and route.exception.isdisjoint(map(digest, self.contrast)):
            return ()
        return route.paths


def _type(catalog: FileCatalog, name: str) -> _Declaration | None:
    rows = [
        d
        for d in catalog._owners.get(name, ())
        if d.path.endswith(".java") and d.kind in ("class", "interface", "enum", "record")
    ]
    if len(rows) != 1:
        return None
    row = rows[0]
    owner = row.path[:-5].replace("/", ".") + "::" + name
    return row if row.qualified == owner and row.tier == "treesitter" else None


def _failure(tail: str) -> set[str]:
    """A qualifier such as socket cannot identify the kind of failure."""
    if re.fullmatch(
        r"from (?:(?:an?|the) )?(?:unexpected |premature )?end"
        r"(?: of (?:file|input|stream)| (?:partway|halfway) through (?:an?|the) [a-z]+)?",
        tail,
    ):
        return {"end"}
    match = re.fullmatch(r"from (?:(?:an?|the) )?(?:[a-z]+ )?([a-z]{3,})", tail)
    return _parts(match[1]) if match else set()


def trace_request(catalog: FileCatalog, query: str) -> Trace | None:
    if len(query) > 256 or not query.isascii() or not (start := _TRACE.match(query)):
        return None
    arg = _ARG.match(query, start.end())
    helper = _HELPER.search(query)
    if (
        not arg
        or not helper
        or helper.start() < arg.end()
        or not (result := _RESULT.search(query, helper.end()))
    ):
        return None
    key = start[1], arg[1], result[1]
    caller = query[arg.end() : helper.start()]
    action = query[helper.end() : result.start()].strip()
    tail = query[result.end() :].strip(" .?")
    contrast = re.match(r"(?:distinguish(?:es)?|separates?|differentiates?) ", action, re.I)
    state = re.fullmatch(
        r"[.,] where (?:is|was) (?:the )?(?:original )?"
        r"(\w+) (restored|reinstated|reset|saved|stored|captured|recorded),? and ",
        caller,
        re.I,
    )
    failure = _failure(tail)
    if (
        _OTHER_INTENT.search(query)
        or _OTHER.search(query)
        or not re.fullmatch(
            r"(?:which|what) (?:(?:called|invoked|downstream) )?(?:helper|callee|function|method)",
            helper[0],
            re.I,
        )
        or len(_HELPER.findall(query)) != 1
        or len(_ARG.findall(query)) != 1
        or len(_RESULT.findall(query)) != 1
        or not re.fullmatch(r"[\w ,.]+\??", query)
        or bool(tail) != bool(contrast)
        or (tail and not failure)
        or (not state and caller.strip() not in {".", ",", "and", ", and"})
        or (
            action
            and not re.fullmatch(
                r"(?:handles?|detects?|checks?|recognizes?|distinguish(?:es)?|separates?|differentiates?)"
                r" (?:(?:an?|the) )?[a-z]+(?: [a-z]+)?(?: by)?",
                action,
                re.I,
            )
        )
        or (state and not _parts(state[1]))
        or not set(_ordered_anchors(query)) <= set(key)
        or not all(_type(catalog, n) for n in (start[1].split(".")[0], arg[1], result[1]))
    ):
        return None
    callers = catalog._matches(start[1])
    if (
        not callers
        or len({d.path for d in callers}) != 1
        or any(d.kind != "function" or d.tier != "treesitter" for d in callers)
    ):
        return None
    restore = bool(state and state[2].lower() in {"restored", "reinstated", "reset"})
    return Trace(key, _parts(state[1]) if state else set(), _terms(action), restore, failure)


def can_trace(catalog: FileCatalog, query: str, paths: tuple[str, ...]) -> bool:
    return bool(
        len(paths) >= 2
        and trace_request(catalog, query)
        and _locations(query, paths[:2])
        and _parser() is not None
    )


_FORWARD = re.compile(r"\breturn +([A-Z]\w*)\.(\w+)\((\w+)\);")
_CONSTANT = re.compile(r"\breturn +([A-Z]\w*)\.[A-Z][A-Z0-9_]*;")
_METHOD = re.compile(r"public static \w+ (\w+)\((\w+) (\w+)\)(?:\s+throws [\w.]+(?:, [\w.]+)*)?\s*")
_MAX_FILE = 32 * 1024
_BUDGET = 128 * 1024


def _walk(root: Node) -> Iterator[Node]:
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(node.named_children)


def _text(node: Node | None) -> str:
    return (node.text or b"").decode() if node else ""


class _Method(NamedTuple):
    name: str
    path: str
    argument: str
    callee: str
    constant: str
    evidence: tuple[str, str]


def _imports(
    root: Node, owner: _Declaration, catalog: FileCatalog, sources: Mapping[str, str]
) -> set[str]:
    packages = [n for n in root.named_children if n.type == "package_declaration"]
    if len(packages) != 1 or not (
        package := re.fullmatch(r"package ([\w.]+);", _text(packages[0]))
    ):
        return set()
    suffix = package[1].replace(".", "/") + "/" + owner.name + ".java"
    base = owner.path.removesuffix(suffix)
    if base == owner.path or (base and not base.endswith("/")):
        return set()
    verified = set()
    names = set()
    for node in root.named_children:
        if node.type != "import_declaration":
            continue
        # Wildcards and imported fields can shadow the apparent receiver.
        match = re.fullmatch(r"import ([\w.]+);", _text(node))
        if not match or (name := match[1].split(".")[-1]) in names:
            return set()
        names.add(name)
        target = _type(catalog, name)
        if (
            target
            and target.path == base + match[1].replace(".", "/") + ".java"
            and _context(match[1].rsplit(".", 1)[0], sources[target.path])
        ):
            verified.add(name)
    return verified


def _context(package: str, source: str) -> bool:
    """The imported type's first declaration must agree with its package path."""
    for token in re.finditer(r"//[^\n]*|/\*.*?\*/|package ([\w.]+);|\S", source[:4096], re.S):
        if not token[0].startswith(("//", "/*")):
            return token[1] == package and "\\u" not in source[: token.end()]
    return False


def _returns(block: Node, param: str) -> list[Node]:
    """Allow receiver operations and a single direct pass of the argument."""
    returns = []
    passed = False
    for node in _walk(block):
        if node.type in {"class_body", "lambda_expression", "method_declaration"}:
            return []
        if node.type == "return_statement":
            returns.append(node)
        if node.type != "identifier" or _text(node) != param or not (parent := node.parent):
            continue
        if parent.type == "method_invocation" and parent.child_by_field_name("object") == node:
            continue
        if parent.type == "binary_expression" and any(
            n.type == "string_literal" for n in parent.named_children
        ):
            continue
        if parent.type != "argument_list" or passed:
            return []
        passed = True
    return returns


def _statements(block: Node | None) -> list[Node]:
    return [n for n in block.named_children if not n.is_extra] if block else []


def _saved(block: Node, statement: Node, param: str) -> tuple[str, str] | None:
    """A restore needs the saved local passed to its matching setter in finally."""
    direct = _statements(block)
    final = None
    if statement not in direct:
        attempt = direct[-1]
        if attempt.type != "try_statement" or _statements(attempt.child_by_field_name("body")) != [
            statement
        ]:
            return None
        final = next((n for n in attempt.named_children if n.type == "finally_clause"), None)
    saved = re.fullmatch(rf"\w+ (\w+) = {param}\.(\w+)\(\);", _text(direct[0]))
    if not saved:
        return "", ""
    var, getter = saved.groups()
    if (
        final
        and getter.startswith("get")
        and not any(n.type in {"assignment_expression", "update_expression"} for n in _walk(block))
    ):
        cleanup = _statements(final.named_children[-1])
        if len(cleanup) == 1 and _text(cleanup[0]) == f"{param}.set{getter[3:]}({var});":
            return var, getter[3:]
    return var, ""


def _condition(block: Node, statement: Node, param: str) -> tuple[str, str] | None:
    """A return in the other branch cannot establish a positive condition."""
    consequence = statement.parent
    if (
        not consequence
        or _statements(consequence) != [statement]
        or not (guard := consequence.parent)
    ):
        return None
    if guard.type != "if_statement" or guard.child_by_field_name("consequence") != consequence:
        return None
    condition = _text(guard.child_by_field_name("condition"))
    top = _statements(block)
    if guard == top[0]:
        test = re.fullmatch(rf"\({param}\.(?:is|has|can)([A-Z]\w*)\(\)\)", condition)
        return (test[1], "") if test else None
    # A failure can give a default before reading and throw after reading.
    if len(top) != 2 or top[1].type != "try_statement":
        return None
    flag = re.fullmatch(r"boolean (\w+) = true;", _text(top[0]))
    handler = guard.parent
    if not flag or condition != f"({flag[1]})" or not handler or not (catch := handler.parent):
        return None
    if catch.type != "catch_clause" or catch.parent != top[1]:
        return None
    actions = _statements(handler)
    steps = _statements(top[1].child_by_field_name("body"))
    failure = re.fullmatch(r"([\w.]+) \w+", _text(catch.named_children[0]))
    if (
        not failure
        or len(actions) != 2
        or actions[0] != guard
        or actions[1].type != "throw_statement"
        or guard.child_by_field_name("alternative")
        or len(steps) != 3
        or not re.fullmatch(rf"(?:\w+ \w+ = )?{param}\.\w+\(\);", _text(steps[0]))
        or _text(steps[1]) != f"{flag[1]} = false;"
        or steps[2].type != "return_statement"
    ):
        return None
    exception = failure[1].rsplit(".", 1)[-1].removesuffix("Exception")
    parts = _spelling(exception)
    return flag[1], "end" if exception == "EOF" else (parts[-1] if parts else "")


def _matches_span(node: Node, row: _Declaration) -> bool:
    return (node.start_point.row + 1, node.end_point.row + 1) == (row.start, row.end)


def _methods(
    root: Node,
    owner: _Declaration,
    catalog: FileCatalog,
    sources: Mapping[str, str],
) -> Iterator[_Method]:
    classes = [
        n
        for n in root.named_children
        if n.type.endswith("_declaration")
        and n.type not in ("import_declaration", "package_declaration")
    ]
    if root.has_error or len(classes) != 1:
        return
    cls = classes[0]
    if (
        _text(cls).partition("{")[0].strip() != f"public final class {owner.name}"
        or not _matches_span(cls, owner)
        or not (body := cls.child_by_field_name("body"))
        or not (imports := _imports(root, owner, catalog, sources))
    ):
        return
    # A second use could be a local binding, a field or a nested type.
    uses = Counter(_text(n) for n in _walk(body) if n.type in {"identifier", "type_identifier"})
    methods = [n for n in body.named_children if n.type == "method_declaration"]
    counts = Counter(_text(n.child_by_field_name("name")) for n in methods)
    signatures = [(n, m) for n in methods if (m := _METHOD.fullmatch(_text(n).partition("{")[0]))]
    inputs = Counter((m[1], m[2]) for _, m in signatures)
    supported = Counter(m[1] for _, m in signatures)
    for node, header in signatures:
        name, arg, param = header.groups()
        if (
            arg not in imports
            or counts[name] != supported[name]
            or inputs[name, arg] != 1
            or not (block := node.child_by_field_name("body"))
        ):
            continue
        rows = [
            d
            for d in catalog._owners.get(name, ())
            if d.path == owner.path and d.qualified == f"{owner.qualified}.{name}"
        ]
        if (
            len(rows) != counts[name]
            or sum(
                _matches_span(node, d) and d.tier == "treesitter" and d.kind == "function"
                for d in rows
            )
            != 1
        ):
            continue
        returns = _returns(block, param)
        callee = constant = ""
        if (
            len(returns) == 1
            and (forward := _FORWARD.fullmatch(_text(returns[0])))
            and forward[3] == param
        ):
            receiver = forward[1]
            callee = f"{receiver}.{forward[2]}"
            evidence = _saved(block, returns[0], param)
        elif (
            counts[name] == 1
            and len(results := [(m[1], r) for r in returns if (m := _CONSTANT.fullmatch(_text(r)))])
            == 1
        ):
            receiver = constant = results[0][0]
            evidence = _condition(block, results[0][1], param)
        else:
            continue
        if evidence and receiver in imports and uses[receiver] == 1:
            yield _Method(f"{owner.name}.{name}", owner.path, arg, callee, constant, evidence)


def java_routes(
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> dict[_Key, Route]:
    """Join verified returns by imported type, method name and exact parameter type."""
    candidates = {
        owner.name: owner
        for path, text in sources.items()
        if len(text.encode()) <= _MAX_FILE
        and "public final class " in text
        and "public static " in text
        and "\\u" not in text
        and (owner := _type(catalog, path.rsplit("/", 1)[-1][:-5]))
        and owner.kind == "class"
        and owner.path == path
    }
    # Source spellings can rule a file out, but only the syntax tree can include it.
    targets = {name for name, row in candidates.items() if _CONSTANT.search(sources[row.path])}
    wanted = {
        n
        for name, row in candidates.items()
        for m in _FORWARD.finditer(sources[row.path])
        if m[1] in targets
        for n in (name, m[1])
    }
    if (
        not wanted
        or len(wanted) > 16
        or sum(len(sources[candidates[n].path].encode()) for n in wanted) > _BUDGET
        or not (parser := _parser())
    ):
        return {}
    methods: list[_Method] = []
    for name in sorted(wanted):
        owner = candidates[name]
        root = parser.parse(sources[owner.path].encode()).root_node
        methods.extend(_methods(root, owner, catalog, sources))
    helpers = {m.name: m for m in methods if m.constant}

    def words(name: str) -> _Words:
        return frozenset(digest(w) for w in _parts(name))

    return {
        (m.name, m.argument, h.constant): Route(
            (m.path, h.path),
            words(m.evidence[0]),
            words(m.evidence[1]),
            words(h.evidence[0]),
            words(h.evidence[1]),
        )
        for m in methods
        if (h := helpers.get(m.callee)) and m.path != h.path and m.argument == h.argument
    }
