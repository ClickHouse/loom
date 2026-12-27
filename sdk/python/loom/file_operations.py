"""Locate two requested operations at opposite ends of a direct Go call."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences
from loom.file_links import Link
from loom.file_options import (
    GoLoader,
    _body,
    _child,
    _escapes,
    _items,
    _keyed,
    _nodes,
    _parser,
    _rebound,
    _receiver,
    _stays_live,
    _stores,
    _text,
    go_package,
)
from loom.file_selection import _OTHER_INTENT, _locations, _ordered_anchors, _spelling

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog
    from loom.file_options import _Decl

_Terms = Callable[[str], Iterator[bytes]]
_ASK = re.compile(r"(?:(?:show|find|locate) (?:me )?)?where (.+?),? and (?:where|how) (.+)")
_STORE = re.compile(r"is (?:an? |the )?([a-z]+) (?:attached|stored|added|registered|appended)")
_CHECK = re.compile(
    r"([a-z]+)ing (?:the |an? )?([a-z]+) (?:checks|validates|compares) "
    r"(?:the )?([a-z]+(?: [a-z]+)?)"
)
_RESULT = re.compile(r"(?:(?:is|are) (.+?)|(.+?) (?:is|are)) ([a-z]+ed)(?: for it)?")
_OTHER = re.compile(
    r"\b(?:where|how|why|who|which|what|or|not|no|never|without|except|unless|instead|"
    r"before|after|if|when|while|only|always|also|then)\b|n't\b"
)


class _Request(NamedTuple):
    entry: str
    stored: bool
    item: str
    context: str
    effect: str
    fields: str


def _request(query: str) -> _Request | None:
    parts = sentences(query)
    if (
        not 1 <= len(parts) <= 2
        or _ordered_anchors(query)
        or _OTHER_INTENT.search(query)
        or re.search(r"[^a-zA-Z’' ,.?]|\b[A-Z]{2,}\b", query)
    ):
        return None
    report = parts[0].lower if len(parts) == 2 else ""
    mentioned = set(re.findall("[a-z]+", report))
    ask = _ASK.fullmatch(parts[-1].action.lower())
    if (
        not ask
        or (report and parts[0].asked)
        or _OTHER.search(" ".join((report, *ask.groups())))
        or not (result := _RESULT.fullmatch(ask[2]))
    ):
        return None
    subject = re.sub(r"^(?:the |an? |its )?", "", result[1] or result[2])
    if ownership := re.match(r"([a-z]+)'s ", subject):
        if ownership[1] not in mentioned:
            return None
        subject = subject[ownership.end() :]
    if not re.fullmatch(r"[a-z]+(?: [a-z]+| and [a-z]+(?: [a-z]+s)?)?", subject):
        return None
    effect = re.sub("ied$", "y", result[3])
    if store := _STORE.fullmatch(ask[1]):
        owner = re.match(r"(?:the|an?) ([a-z]{4,}) ", report)
        if owner:
            item = store[1]
            if item == "child" and "parent" in mentioned:
                item = "it"
            return _Request(owner[1], True, item, report, effect, subject)
    if check := _CHECK.fullmatch(ask[1]):
        if report and not {check[2], check[3].split()[0]} <= mentioned:
            return None
        return _Request(check[1], False, check[2], check[3], effect, subject)
    return None


def _candidate(link: Link, request: _Request) -> bool:
    words = _spelling(link.caller.name)
    return bool(
        link.kind == "calls"
        and words
        and (
            link.caller.name.lower() == request.entry
            if request.stored
            else words[0].removesuffix("e") == request.entry
        )
    )


def _bounded(catalog: FileCatalog) -> bool:
    return (
        0 < len(catalog._links) <= 128
        and go_package(catalog)
        and any(
            link.kind == "calls"
            and link.caller.qualified.count("::") == 2
            and link.target.qualified.count("::") == 1
            for link in catalog._links
        )
    )


def can_pair_operations(catalog: FileCatalog, query: str) -> bool:
    return bool(
        _bounded(catalog)
        and (req := _request(query))
        and any(
            _candidate(link, req) and _locations(query, (link.caller.path, link.target.path))
            for link in catalog._links
        )
        and _parser() is not None
    )


class Operation(NamedTuple):
    link: Link
    stored: bool
    items: frozenset[bytes]
    inputs: frozenset[bytes]
    action: frozenset[bytes]
    fields: frozenset[bytes]
    copies: tuple[frozenset[bytes], ...]

    def supports(self, req: _Request, terms: _Terms) -> bool:
        if self.stored != req.stored or self.action != frozenset(terms(req.effect)):
            return False
        item = set(terms(req.item))
        if not (self.stored and req.item == "it") and not (item and item <= self.items):
            return False
        context = set(terms(req.context))
        if self.stored:
            if not self.inputs <= context:
                return False
        elif not context & self.inputs or context - self.inputs - self.fields:
            return False
        if not self.stored:
            detail = set(terms(req.fields))
            return bool(detail and detail <= self.fields)
        # Keep a qualifier with the field it describes. A different copy
        # in the same function cannot supply a missing part of the name.
        matches = []
        for noun in req.fields.split(" and "):
            words = set(terms(noun))
            sites = {idx for idx, field in enumerate(self.copies) if words and words <= field}
            if len(sites) != 1:
                return False
            matches.append(sites.pop())
        return len(matches) == len(set(matches))


def _field_terms(path: str, terms: _Terms) -> frozenset[bytes]:
    # A regular expression describes a pattern, even when the leaf omits the type.
    owner, _, leaf = path.rpartition(".")
    if any(w in {"regexp", "regex"} for w in _spelling(owner)):
        return frozenset(terms(leaf + " pattern"))
    return frozenset(terms(leaf))


def operation_paths(query: str, sites: tuple[Operation, ...], terms: _Terms) -> tuple[str, ...]:
    if not (req := _request(query)):
        return ()
    matches = {
        site.link for site in sites if _candidate(site.link, req) and site.supports(req, terms)
    }
    if len(matches) != 1:
        return ()
    link = matches.pop()
    return _locations(query, (link.caller.path, link.target.path))


def _stored(fn: Node, helper: str, decls: dict[str, _Decl]) -> Iterator[tuple[str, str]]:
    """Bind the returned object, its forwarded field and the receiver storing it."""
    recv, owner = _receiver(fn)
    steps = _body(fn)
    if len(steps) != 3 or steps[0].type != "short_var_declaration" or owner not in decls:
        return
    name = _child(steps[0], "left")
    values = _items(steps[0].child_by_field_name("right"))
    if (
        not name.isidentifier()
        or len(values) != 1
        or _text(steps[-1]) != "return " + name
        or not _stores(decls, steps[1], decls[owner], recv, name)
    ):
        return
    literal = values[0].child_by_field_name("operand")
    fields = _keyed(literal)
    if (
        literal
        and _child(fn, "result") == "*" + _child(literal, "type")
        and any(value == f"{helper}({recv}.{key})" for key, value in fields.items())
    ):
        for key, value in fields.items():
            if value == f"{recv}.{key}":
                yield name + " " + _child(literal, "type"), key


def _checked(fn: Node, helper: str) -> Iterator[tuple[str, str]]:
    """Look just past the error check or its enclosing presence check."""
    recv, _ = _receiver(fn)
    if (
        _child(fn, "result") != "error"
        or re.search(r"\b(?:goto|panic|true|false)\b", _text(fn))
        or any(n.type == "return_statement" for n in _body(fn)[:-1])
    ):
        return
    for branch in _nodes(fn, "if_statement"):
        match = re.fullmatch(
            rf"(\w+) :?= {helper}\((\w+)(?:\.\w+)*, {recv}\.(\w+(?:\.\w+)*)\)",
            _child(branch, "initializer"),
        )
        body = _body(branch, "consequence")
        if (
            not match
            or _child(branch, "condition") != match[1] + " != nil"
            or len(body) != 1
            or _text(body[0]) != "return " + match[1]
            or branch.child_by_field_name("alternative")
        ):
            continue
        following = branch.next_named_sibling
        if not following:
            block = branch.parent.parent if branch.parent else None
            guard = block.parent if block else None
            if (
                not guard
                or _body(guard, "consequence") != [branch]
                or _child(guard, "condition")
                != recv + "." + match[3].rpartition(".")[0] + " != nil"
                or guard.child_by_field_name("alternative")
            ):
                continue
            following = guard.next_named_sibling
        if not following or following.type not in ("assignment_statement", "if_statement"):
            continue
        if _rebound(following, match[2], recv):
            continue
        for write in _nodes(following, "assignment_statement"):
            field = _child(write, "left")
            if field.startswith(recv + ".") and _child(write, "right") == match[2]:
                yield field.rsplit(".", 1)[-1], match[3]


def _diagnostic(fn: Node, check: Node) -> str:
    """Only the error from comparing both inputs can name the failure."""
    params = _items(fn.child_by_field_name("parameters"))
    inputs = {_text(n) for p in params for n in p.children_by_field_name("name")}
    if len(inputs) != 2 or _rebound(fn, "fmt"):
        return ""
    while check.type == "for_statement":
        loop = re.fullmatch(r"_, (\w+) := range (\w+)", _text(_items(check)[0]))
        if not loop or loop[2] not in inputs or len(_body(check)) != 1:
            return ""
        inputs.remove(loop[2])
        inputs.add(loop[1])
        check = _body(check)[0]
    body = _body(check, "consequence")
    condition = check.child_by_field_name("condition")
    if (
        len(inputs) != 2
        or len(body) != 1
        or not condition
        or _child(condition, "operator") not in ("==", "!=", "<", "<=", ">", ">=")
        or {_child(condition, "left"), _child(condition, "right")}
        not in (inputs, {f"len({name})" for name in inputs})
    ):
        return ""
    error = re.fullmatch(r'return fmt\.Errorf\("([^"\\]+)"(?:, \w+)*\)', _text(body[0]))
    return error[1] if error else ""


def _effect(fn: Node) -> tuple[str, str] | None:
    """Check the actual operands of the named operation on the returned value."""
    steps = _body(fn)
    if len(steps) < 2 or not _stays_live(steps[:-1]):
        return None
    if _child(fn, "result") == "error" and len(steps) == 2 and _text(steps[-1]) == "return nil":
        return "report", _diagnostic(fn, steps[0])
    verbs = _spelling(_child(fn, "name"))
    src, dest = _child(steps[0], "right"), _child(steps[0], "left")
    if (
        not verbs
        or steps[0].type != "short_var_declaration"
        or not dest.isidentifier()
        or not src.isidentifier()
        or _child(fn, "parameters") != f"({src} {_child(fn, 'result')})"
        or _text(steps[-1]) != "return " + dest
        or _rebound(fn, verbs[0])
    ):
        return None
    fields: list[str] = []
    siblings = {_text(node) for node in _nodes(fn, "field_identifier")}
    for init, step in pairwise(steps[1:-1]):
        # After a copy, only independent fields may change before the return.
        if fields and _escapes([step], dest, siblings):
            return None
        field = re.fullmatch(rf"{dest}\.(\w+(?:\.\w+)*)", _child(init, "left"))
        if not field or not _child(init, "right").startswith("make([]"):
            continue
        target, source = dest + "." + field[1], src + "." + field[1]
        if _text(step) != f"{verbs[0]}({target}, {source})":
            if step.type != "for_statement" or len(_body(step)) != 1:
                continue
            loop = re.fullmatch(rf"_, (\w+) := range {re.escape(source)}", _text(_items(step)[0]))
            prefix = re.escape(f"{target} = append({target}, ")
            if not loop or not re.fullmatch(
                rf"{prefix}{verbs[0]}[A-Z]\w*\({loop[1]}\)\)", _text(_body(step)[0])
            ):
                continue
        siblings.discard(field[1].partition(".")[0])
        fields.append(field[1])
    return (verbs[0], " ".join(fields)) if fields else None


def operation_sites(catalog: FileCatalog, load: GoLoader, terms: _Terms) -> tuple[Operation, ...]:
    if not _bounded(catalog):
        return ()
    decls = load()
    result = []
    budget = 65536
    for link in catalog._links:
        caller = decls.get(link.caller.qualified.partition("::")[2])
        helper = decls.get(link.target.name)
        if (
            link.kind != "calls"
            or not caller
            or caller.row is not link.caller
            or not helper
            or helper.row is not link.target
            or not _receiver(caller.node)[0]
        ):
            continue
        budget -= caller.node.descendant_count + helper.node.descendant_count
        if budget < 0:
            return ()
        if (
            _rebound(caller.node, link.target.name)
            or any(next(_nodes(n, "func_literal"), None) for n in (caller.node, helper.node))
            or not (effect := _effect(helper.node))
        ):
            continue
        action, fields = effect
        targets = frozenset(terms(fields))
        if not targets:
            continue
        for stored, entries in (
            (True, _stored(caller.node, link.target.name, decls)),
            (False, _checked(caller.node, link.target.name)),
        ):
            for name, context in entries:
                inputs = frozenset(terms(context))
                if inputs:
                    result.append(
                        Operation(
                            link,
                            stored,
                            frozenset(terms(name)),
                            inputs,
                            frozenset(terms(action)),
                            targets,
                            tuple(_field_terms(f, terms) for f in fields.split()) if stored else (),
                        )
                    )
    return tuple(result)
