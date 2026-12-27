"""Locate an HTTP response header at a checked write in a Go handler."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from http import HTTPMethod
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import location_request
from loom.file_options import GoLoader, _body, _child, _items, _parser, _text, go_package
from loom.file_selection import (
    _OTHER_INTENT,
    _locations,
    _ordered_anchors,
    _parts,
    _root,
    _separate_request,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog
    from loom.file_options import _Decl

_NAME = re.compile(r"\b[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)+\b")
_WRITE = re.compile(r"\b(?:(?:emit|send|add|set|write)s?|emitted|sent|added|written)\b", re.I)
_COLLECT = re.compile(r"\b(?:collect|gather|combine|merge|aggregate|join)s?\b", re.I)
_METHOD = re.compile(r"\b(?:" + "|".join(HTTPMethod) + r")\b", re.I)
_CONDITION = re.compile(r"\b(?:if|when|once|after)\b([^.,?]*)", re.I)
_ENABLED = re.compile(
    r"(?:(?:we |you |I )?(?:add|register|enable) @|@ (?:is |gets )?(?:added|registered|enabled))",
    re.I,
)
_OTHER = re.compile(
    r"\b(?:or|not|never|no|unless|instead|before|remove|delete|disable|ignore|caller|calls?|"
    r"read|parse|validate|request header|always|unconditionally)\b",
    re.I,
)


def _request_side(prose: str) -> bool:
    # A method can qualify the requests that receive a response. Any other
    # request or client reference may instead name a write to Request.Header.
    rest = re.sub(
        r"\b(?:on|for) " + _METHOD.pattern + r" requests?(?=[?.]?$)", "", prose, flags=re.I
    )
    return bool(
        re.search(r"\b(?:requests?|clients?|outgoing|incoming|outbound|upstream)\b", rest, re.I)
    )


def response_header(query: str, catalog: FileCatalog) -> bool:
    """A filename cannot establish which handler sets a literal header."""
    return bool(
        len(query) <= 256
        and "-" in query
        and re.search(r"\bheader\b", query, re.I)
        and (name := _NAME.search(query))
        and (not name[0].islower() or re.search(r"\b(?:http|responses?)\b", query, re.I))
        and _WRITE.search(prose := _NAME.sub("field", query))
        and not _request_side(prose)
        and go_package(catalog)
    )


class _Request(NamedTuple):
    name: str
    request_method: str
    enabled_method: str
    item: str
    group: str


def _request(query: str) -> _Request | None:
    names = {name.lower() for name in _NAME.findall(query)}
    prose = _NAME.sub("field", query)
    ask = location_request(prose)
    if (
        len(names) != 1
        or not ask
        or not (write := _WRITE.search(ask.action))
        or not re.search(r"\b(?:header|field)\b", ask.action, re.I)
        or _ordered_anchors(prose)
        or _separate_request(prose)
        or _OTHER_INTENT.search(prose)
        or _OTHER.search(prose)
        or not re.fullmatch(r"[a-zA-Z .,?]+", prose)
    ):
        return None
    conditions = _CONDITION.findall(prose)
    target = re.search(r"\b(?:for|on) ", ask.action[write.end() :], re.I)
    request_method = enabled_method = ""
    if conditions:
        # Only the observed response in the report may name a different method.
        report = re.sub(_METHOD.pattern + r" responses?\b", "", ask.report, count=1, flags=re.I)
        methods = _METHOD.findall(report + " " + ask.action)
        if (
            target
            or len(conditions) != 1
            or len(methods) != 1
            or not _ENABLED.fullmatch(_METHOD.sub("@", conditions[0].strip()))
        ):
            return None
        enabled_method = methods[0].upper()
    elif (methods := _METHOD.findall(prose)) or target:
        if len(methods) != 1 or not re.search(
            r"\b(?:for|on) @(?: (?:requests?|responses?))?$", _METHOD.sub("@", ask.action), re.I
        ):
            return None
        request_method = methods[0].upper()
    elif re.search(r"\bwhether\b", prose, re.I):
        return None
    item = group = ""
    if collect := _COLLECT.search(ask.action):
        source = re.match(
            r" (?:all |the )?([a-z]+) (?:from|across|over) (?:the )?([a-z]+)\b",
            ask.action[collect.end() :],
            re.I,
        )
        if not source:
            return None
        item, group = map(_root, source.groups())
    if len(re.findall(r"\band\b", ask.action, re.I)) > (1 if item else 0):
        return None
    return _Request(names.pop(), request_method, enabled_method, item, group)


def can_emit(query: str) -> bool:
    return bool(_request(query) and _parser() is not None)


class HeaderSite(NamedTuple):
    path: str
    request_method: bytes
    enabled_method: bytes
    items: frozenset[bytes]
    groups: frozenset[bytes]


def header_paths(
    query: str, sites: Mapping[bytes, HeaderSite], digest: Callable[[str], bytes]
) -> tuple[str, ...]:
    if not (ask := _request(query)) or not (site := sites.get(digest(ask.name))):
        return ()
    if ask.request_method and digest(ask.request_method) != site.request_method:
        return ()
    if ask.enabled_method and digest(ask.enabled_method) != site.enabled_method:
        return ()
    if ask.item and (digest(ask.item) not in site.items or digest(ask.group) not in site.groups):
        return ()
    return _locations(query, (site.path,))


def _nodes(node: Node, *kinds: str) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type in kinds:
            yield current
        stack.extend(_items(current))


def _rebound(scope: Node | None, *names: str) -> bool:
    """Decline if a local declaration or assignment could change a tracked binding."""
    if not scope:
        return True
    for ident in _nodes(scope, "identifier", "type_identifier"):
        if _text(ident) not in names or not (parent := ident.parent):
            continue
        if ident in parent.children_by_field_name("name"):
            return True
        if parent.type == "expression_list" and (statement := parent.parent):
            if parent in (
                statement.child_by_field_name("left"),
                statement.child_by_field_name("alias"),
            ):
                return True
    return False


def _appended(steps: list[Node], entry: str, result: str) -> str:
    """Require the appended value to be the loop element, its field, or its getter result."""
    while steps:
        *before, last = steps
        if any(
            s.type not in ("var_declaration", "short_var_declaration", "if_statement")
            for s in before
        ):
            return ""
        if last.type != "if_statement":
            break
        if last.child_by_field_name("initializer"):
            return ""
        steps = _body(last, "consequence")
    else:
        return ""
    if last.type != "assignment_statement" or _child(last, "left") != result:
        return ""
    append = re.fullmatch(rf"append\({result}, (\w+(?:\.\w+)*)(?:\.\.\.)?\)", _child(last, "right"))
    if not append:
        return ""
    value = append[1]
    if value.partition(".")[0] == entry:
        return value
    for step in before:
        if step.type == "short_var_declaration" and _child(step, "left").split(",")[0] == value:
            source = _child(step, "right")
            return source if re.fullmatch(rf"{entry}\.\w+\(\)", source) else ""
    return ""


def _collector(helper: Node) -> tuple[set[str], set[str]] | None:
    """Find the ranged collection that feeds the returned slice."""
    steps = _body(helper)
    if (
        len(steps) != 3
        or steps[1].type != "for_statement"
        or not (initial := re.fullmatch(r"var (\w+) \[\]string", _text(steps[0])))
        or not re.fullmatch(rf"return {initial[1]}(?:, nil)?", _text(steps[2]))
    ):
        return None
    loop = steps[1]
    clause = _items(loop)[0]
    result = initial[1]
    if (
        clause.type != "range_clause"
        or not (entry := re.fullmatch(r"_, (\w+)", _child(clause, "left")))
        or _rebound(loop.child_by_field_name("body"), entry[1])
        or len(re.findall(rf"\b{result}\b", _text(loop))) != 2
        or not (source := _appended(_body(loop), entry[1], result))
    ):
        return None
    return _parts(source.rpartition(".")[2]), _parts(_child(clause, "right").rpartition(".")[2])


def _collection(
    body: list[Node],
    branch: Node,
    tested: str,
    value: str,
    owner: _Decl,
    decls: Mapping[str, _Decl],
) -> tuple[set[str], set[str]] | None:
    """The checked element and the emitted list must come from the same call."""
    if len(body) < 2 or body[0].type != "short_var_declaration":
        return None
    binding = re.fullmatch(r"(\w+)(?:, (\w+))?", _child(body[0], "left"))
    call = re.fullmatch(r"(\w+)\([^()]*\)", _child(body[0], "right"))
    if (
        not binding
        or not call
        or not (helper := decls.get(call[1]))
        or helper.row.path != owner.row.path
        # A parameter or local in any enclosing function can hide the package function.
        or _rebound(owner.node, call[1], "strings")
    ):
        return None
    values, err = binding.groups()
    step = body[1]
    if err:
        checked = _body(step, "consequence")
        if (
            step.child_by_field_name("initializer")
            or _child(step, "condition") != f"{err} == nil"
            or len(checked) != 1
        ):
            return None
        step = checked[0]
    if step.type != "for_statement" or _body(step) != [branch]:
        return None
    clause = _items(step)[0]
    if (
        clause.type != "range_clause"
        or _child(clause, "left") != f"_, {tested}"
        or _child(clause, "right") != values
        or not re.fullmatch(rf'strings\.Join\({values}, "[^"]*"\)', value)
        or not (origin := _collector(helper.node))
    ):
        return None
    items, groups = origin
    if items.intersection(("method", "verb")):
        items.update(("method", "verb"))
    return items, groups


def _site(
    decl: _Decl,
    call: Node,
    writer: str,
    value: str,
    imports: set[str],
    decls: Mapping[str, _Decl],
    digest: Callable[[str], bytes],
) -> HeaderSite | None:
    statement = call.parent
    if not statement or statement.type != "expression_statement":
        return None
    node = statement.parent
    branch = None
    while node and node != decl.node and node.type != "func_literal":
        if node.type == "if_statement" and branch is None:
            branch = node
        node = node.parent
    if not node:
        return None
    params = {
        _child(p, "name"): _child(p, "type") for p in _items(node.child_by_field_name("parameters"))
    }
    if params.get(writer) != "http.ResponseWriter" or _rebound(
        node.child_by_field_name("body"), writer
    ):
        return None
    body = _body(node)
    request_method = enabled_method = ""
    items: set[str] = set()
    groups: set[str] = set()
    if branch and _body(branch, "consequence") == [statement]:
        check = re.fullmatch(
            r'(\w+(?:\.Method)?) == (?:http\.Method([A-Z][a-z]+)|"([A-Z]+)")',
            _child(branch, "condition"),
        )
        if (
            check
            and not branch.child_by_field_name("initializer")
            and not (check[2] and _rebound(decl.node, "http"))
        ):
            tested = check[1]
            if (
                tested.endswith(".Method")
                and params.get(tested[:-7]) == "*http.Request"
                # Even a call before this branch can change the request through a pointer.
                and body[:1] == [branch]
            ):
                request_method = (check[2] or check[3]).upper()
            elif '"strings"' in imports and (
                collected := _collection(body, branch, tested, value, decl, decls)
            ):
                items, groups = collected
                enabled_method = (check[2] or check[3]).upper()
    return HeaderSite(
        decl.row.path,
        digest(request_method),
        digest(enabled_method),
        frozenset(map(digest, items)),
        frozenset(map(digest, groups)),
    )


def _writes(node: Node) -> Iterator[tuple[str, Node, str, str]]:
    for call in _nodes(node, "call_expression"):
        writer = re.fullmatch(r"(\w+)\.Header\(\)\.(?:Set|Add)", _child(call, "function"))
        if not writer:
            continue
        args = _items(call.child_by_field_name("arguments"))
        if len(args) != 2 or args[0].type not in (
            "interpreted_string_literal",
            "raw_string_literal",
        ):
            continue
        name = _text(args[0])[1:-1].lower()
        if _NAME.fullmatch(name):
            yield name, call, writer[1], _text(args[1])


def header_sites(
    catalog: FileCatalog, scripts: Mapping[str, str], load: GoLoader, digest: Callable[[str], bytes]
) -> dict[bytes, HeaderSite]:
    """Count real writes even in functions whose indexed span cannot verify an answer."""
    if not scripts or not go_package(catalog):
        return {}
    candidates = {
        path
        for path, source in scripts.items()
        if "Header().Set" in source or "Header().Add" in source
    }
    if not candidates:
        return {}
    decls = load()
    owners = {d.node: d for d in decls.values() if d.row.path in candidates}
    roots = {d.row.path: d.node.parent for d in owners.values()}
    if roots.keys() != candidates:
        return {}
    sites: dict[bytes, HeaderSite | None] = {}
    for root in roots.values():
        imports = {
            _text(spec)
            for child in _items(root)
            if child.type == "import_declaration"
            for spec in _nodes(child, "import_spec")
        }
        for node in _items(root):
            if "Header" not in _text(node):
                continue
            for name, call, writer, value in _writes(node):
                key = digest(name)
                # An aliased import still competes with a writer we can verify.
                if key in sites or '"net/http"' not in imports or not (decl := owners.get(node)):
                    sites[key] = None
                else:
                    sites[key] = _site(decl, call, writer, value, imports, decls, digest)
    return {key: site for key, site in sites.items() if site}
