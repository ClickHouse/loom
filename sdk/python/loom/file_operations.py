"""Locate two requested operations at opposite ends of a direct Go call."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from itertools import pairwise
from typing import TYPE_CHECKING, NamedTuple

from loom import file_passages
from loom.file_intent import LocationPair, paired_locations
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
_NOUN = r"[a-z]+(?: [a-z]+)?"
_OWNER = r"(?:an?|the) ([a-z]+)"
_READ = r"(?:can (?:still )?)?(?:look up|access|see|find|resolve)"
_LOOKUP = re.compile(
    rf"(?:i|we) {_READ} {_OWNER}'s ({_NOUN}) (?:from|through|via|in) (?:the|its) parent"
)
_PARENT = re.compile(rf"the parent {_READ} {_OWNER}'s ({_NOUN})")
_SHARES = re.compile(rf"{_OWNER} shares (?:the |its |an? )?({_NOUN}) with (?:its|the) parent")
_POSSESSIVE = re.compile(rf"{_OWNER} (?:uses|shares) (?:the |its )?(parent|source)'s ({_NOUN})")
_SAME = re.compile(rf"{_OWNER} uses the same ({_NOUN})(?: as (?:its|the) (parent|source))?")
_STORE = re.compile(r"is (?:an? |the )?([a-z]+) (?:attached|stored|added|registered|appended)")
_LINK = re.compile(
    r"is (?:the|that|this) (?:link|connection|association) (?:set up|established|made|created)"
)
_CREATION = re.compile(
    rf" (?:when|as) (?:{_OWNER} is (?:created|built|initialized)"
    rf"|(?:i|we|you) (?:create|build|initialize) {_OWNER})$"
)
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
    active: bool = False


_ORDERED = re.compile(
    r"(?:(?:i|we) )?(?:set|registered|configured|added) (?:the )?([a-z]+) before (?:the )?([a-z]+)"
    r"(?: and (?:reused|repeated) (the same (?:name|variable)|\{[a-z_]\w*\})"
    r"(?: in both (?:templates|patterns|fields))?)?"
)
_ACTIVE = re.compile(
    r"(?:does (?:the )?(?:code|helper|function|method|check) )?"
    r"(?:compare (?:the )?([a-z]+) and )?reports? (?:an? |the )?([a-z]+(?: [a-z]+)?)"
)
_COMPARE = re.compile(
    r"(?:does )?([a-z]+)ing (?:an? |the )?([a-z]+) "
    r"(?:(?:trigger|run|perform)s? (?:the |a )?(?:check|comparison) against|"
    r"compare[s]? (?:with|against)|checks?|validates?) (?:the )?([a-z]+)"
)


def _comparison(pair: LocationPair) -> _Request | None:
    """Keep which input is new separate from the field checked against it."""
    first, second = (
        re.sub(r"^(?:where|which (?:file|function|method|module)) ", "", x.lower())
        for x in pair[1:]
    )
    if not (effect := _ACTIVE.fullmatch(second)) or not (check := _COMPARE.fullmatch(first)):
        return None
    action, added, existing = check.groups()
    if added == existing:
        return None
    if pair.report:
        order = _ORDERED.fullmatch(pair.report.lower())
        if not order or order.groups()[:2] != (existing, added):
            return None
        if order[3] and effect[2].split()[0] != "duplicate":
            return None
    compared, diagnostic = effect.groups()
    if compared:
        diagnostic += " " + compared
    return _Request(action, False, added, existing, "report", diagnostic, True)


def _forwarded(report: str, fields: str) -> tuple[str, str, str] | None:
    """A lookup from the parent and a shared field describe the same link."""
    shared, contrast, own = report.partition(" but has its own ")
    if contrast and own.removeprefix("list of ") not in fields.split(" and "):
        return None
    if use := _POSSESSIVE.fullmatch(shared):
        return use[1], use[2], use[3]
    if same := _SAME.fullmatch(shared):
        return same[1], same[3] or "", same[2]
    for pattern in (_SHARES, _LOOKUP, _PARENT):
        if match := pattern.fullmatch(shared):
            return match[1], "parent", match[2]
    return None


def _request(query: str) -> _Request | None:
    if (
        not (pair := paired_locations(query))
        or _ordered_anchors(query)
        or _OTHER_INTENT.search(query)
    ):
        return None
    if match := _comparison(pair):
        return match
    report, first, second = (part.lower() for part in pair)
    if re.search(r"[^a-zA-Z’' ,.?]|\b[A-Z]{2,}\b", query) or not first.startswith("where "):
        return None
    first = first.removeprefix("where ")
    creation = _CREATION.search(first)
    if creation:
        first = first[: creation.start()]
    second = re.sub(r"^how |^where ", "", second)
    if second.endswith(" copied over"):
        second = second.removesuffix(" over")
    if _OTHER.search(" ".join((report, first, second))) or not (
        result := _RESULT.fullmatch(second)
    ):
        return None
    subject = re.sub(r"^(?:the |an? |its )?", "", result[1] or result[2])
    ownership = re.match(r"([a-z]+)'s ", subject)
    if ownership:
        subject = subject[ownership.end() :]
    if not re.fullmatch(rf"{_NOUN}(?: and {_NOUN})?", subject):
        return None
    effect = re.sub("ied$", "y", result[3])
    if (store := _STORE.fullmatch(first)) or (creation and _LINK.fullmatch(first)):
        if not (shared := _forwarded(report, subject)):
            return None
        entry, source, field = shared
        if ownership and ownership[1] != source:
            return None
        if creation and (creation[1] or creation[2]) != entry:
            return None
        item = store[1] if store else "it"
        if item == "child" and source == "parent":
            item = "it"
        return _Request(entry, True, item, field, effect, subject)
    if not creation and (check := _CHECK.fullmatch(first)):
        mentioned = set(re.findall("[a-z]+", report))
        if ownership and ownership[1] not in mentioned:
            return None
        if report and not {check[2], check[3].split()[0]} <= mentioned:
            return None
        return _Request(check[1], False, check[2], check[3], effect, subject)
    return None


_INHERITED = re.compile(rf"\b(?:shares|uses the same)\b|\b{_READ} {_OWNER}'s ")
_ATTACHED = re.compile(
    r"\bis .*\b(?:attached|stored|added|registered|appended|set up|established|made|created)\b"
)
# The field that is copied belongs to the item that was attached.
_COPIED = re.compile(rf"\b(?:its|their|{_OWNER}['’]s) .*\b(?:copied|cloned|duplicated)\b")


def requested(catalog: FileCatalog, query: str) -> bool:
    """An inherited field, its link and a copy form one request, whoever owns the field."""
    # Only a Go call can answer it. The same words describe ordinary sharing elsewhere.
    if not any(m.path.endswith(".go") for m in catalog._modules):
        return False
    if _request(query):
        return True
    if not (parts := file_passages.actions(query) or paired_locations(query)):
        return False
    report, first, second = (part.lower() for part in parts)
    return bool(_INHERITED.search(report) and _ATTACHED.search(first) and _COPIED.search(second))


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
    independent: bool

    def supports(self, req: _Request, terms: _Terms) -> bool:
        if req.active and not self.independent:
            return False
        if self.stored != req.stored or self.action != frozenset(terms(req.effect)):
            return False
        item = set(terms(req.item))
        if not (self.stored and req.item == "it") and not (item and item <= self.items):
            return False
        context = set(terms(req.context))
        if self.stored:
            if self.inputs != context or any(not list(terms(w)) for w in req.context.split()):
                return False
        elif not context & self.inputs or context - self.inputs - self.fields:
            return False
        if not self.stored:
            if req.active and any(not list(terms(word)) for word in req.fields.split()):
                return False
            detail = set(terms(req.fields))
            return bool(detail and detail <= self.fields)
        # Keep a qualifier with the field it describes. A different copy
        # in the same function cannot supply a missing part of the name.
        matches = []
        for noun in req.fields.split(" and "):
            if any(not list(terms(w)) for w in noun.split()):
                return False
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


def _from_parameters(fn: Node, call: Node, params: set[str], old: str) -> bool:
    """A local alias of the stored value cannot supply the incoming value."""
    args = call.child_by_field_name("arguments")
    if not args or not _child(call, "function").isidentifier():
        return False
    used = set()
    for name in _nodes(args, "identifier"):
        parent = name.parent
        if not parent:
            return False
        # A keyed struct literal has field names as well as argument values.
        if (
            parent.type == "literal_element"
            and parent.parent
            and parent.parent.child_by_field_name("key") == parent
        ):
            continue
        if _text(name) in params:
            used.add(_text(name))
        elif (
            _text(name) != old.partition(".")[0]
            or parent.type != "selector_expression"
            or old == _text(parent)
            or old.startswith(_text(parent) + ".")
        ):
            return False
    if not used:
        return False
    for step in _body(fn):
        if step.end_byte > call.start_byte:
            break
        for param in used:
            if _rebound(step, param) and not _preserves(step, param):
                return False
    return True


def _preserves(step: Node, name: str) -> bool:
    """A prefix on a string parameter leaves its original input in the comparison."""
    found = False
    for write in _nodes(
        step, "var_spec", "range_clause", "assignment_statement", "short_var_declaration"
    ):
        if not _rebound(write, name):
            continue
        value = _items(write.child_by_field_name("right"))
        if (
            write.type != "assignment_statement"
            or _child(write, "left") != name
            or len(value) != 1
            or _child(value[0], "operator") != "+"
            or _child(value[0], "right") != name
        ):
            return False
        found = True
    return found


def _separate(fn: Node, check: Node, new: str, old: str) -> bool:
    """An ordered comparison needs two distinct inputs at the call."""
    receiver = old.partition(".")[0]
    if new == receiver:
        return False
    declared = {
        _text(name)
        for param in _items(fn.child_by_field_name("parameters"))
        for name in param.children_by_field_name("name")
    }
    # A new value can be a parameter or the result of a single independent call.
    for step in _body(fn):
        if step.start_byte > check.start_byte:
            break
        if _rebound(step, receiver):
            return False
        if not _rebound(step, new):
            continue
        values = _items(step.child_by_field_name("right"))
        if (
            new in declared
            or step.type != "short_var_declaration"
            or step.end_byte >= check.start_byte
            or new not in {_text(lhs) for lhs in _items(step.child_by_field_name("left"))}
            or len(values) != 1
            or values[0].type != "call_expression"
            or not _from_parameters(fn, values[0], declared, old)
        ):
            return False
        declared.add(new)
    return new in declared and not _overwritten(fn, check, new, old)


def _overwritten(fn: Node, check: Node, new: str, old: str) -> bool:
    # A write in the other arm of the same if cannot reach this comparison.
    node = check
    while (scope := node.parent) and scope != fn:
        if scope.type == "statement_list":
            for before in _items(scope):
                if before == node:
                    break
                if _writes_input(before, new, old):
                    return True
        elif scope.type == "if_statement" and (init := scope.child_by_field_name("initializer")):
            if _writes_input(init, new, old):
                return True
        node = scope
    return False


def _write_paths(step: Node) -> Iterator[str]:
    """Follow only the storage operand. A size or index expression is a read."""
    for write in _nodes(step, "assignment_statement", "call_expression"):
        if write.type == "call_expression":
            if _child(write, "function") not in ("clear", "copy", "delete", "append"):
                continue
            targets = _items(write.child_by_field_name("arguments"))[:1]
        else:
            targets = _items(write.child_by_field_name("left"))
        for target in targets:
            fields = []
            while target.type in (
                "selector_expression",
                "parenthesized_expression",
                "slice_expression",
                "index_expression",
            ):
                if target.type == "selector_expression":
                    fields.append(_child(target, "field"))
                target = _items(target)[0]
            if target.type == "identifier":
                yield ".".join((_text(target), *reversed(fields)))


def _writes_input(step: Node, new: str, old: str) -> bool:
    return any(
        dest in (new, old) or old.startswith(dest + ".") or dest.startswith((old + ".", new + "."))
        for dest in _write_paths(step)
    )


def _checked(fn: Node, helper: str) -> Iterator[tuple[str, str, bool]]:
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
        independent = _separate(fn, branch, match[2], recv + "." + match[3])
        for write in _nodes(following, "assignment_statement"):
            field = _child(write, "left")
            if field.startswith(recv + ".") and _child(write, "right") == match[2]:
                yield field.rsplit(".", 1)[-1], match[3], independent


def _diagnostic(fn: Node, check: Node, terms: _Terms) -> str:
    """Only the error from comparing both inputs can name the failure."""
    params = _items(fn.child_by_field_name("parameters"))
    inputs = {_text(n) for p in params for n in p.children_by_field_name("name")}
    if len(inputs) != 2 or _rebound(fn, "fmt"):
        return ""
    collections = inputs.copy()
    while check.type == "for_statement":
        loop = re.fullmatch(r"_, (\w+) := range (\w+)", _text(_items(check)[0]))
        if (
            not loop
            or loop[2] not in collections
            or loop[1] in inputs
            or loop[1] == "_"
            or len(_body(check)) != 1
        ):
            return ""
        collections.remove(loop[2])
        inputs.remove(loop[2])
        inputs.add(loop[1])
        check = _body(check)[0]
    body = _body(check, "consequence")
    condition = check.child_by_field_name("condition")
    if (
        len(inputs) != 2
        or len(body) != 1
        or not condition
        or ((init := check.child_by_field_name("initializer")) and _rebound(init, *inputs, "fmt"))
        or _child(condition, "operator") not in ("==", "!=", "<", "<=", ">", ">=")
        or {_child(condition, "left"), _child(condition, "right")}
        not in (inputs, {f"len({name})" for name in inputs})
    ):
        return ""
    error = re.fullmatch(r'return fmt\.Errorf\("([^"\\]+)"(?:, \w+)*\)', _text(body[0]))
    if not error:
        return ""
    message = error[1]
    if not set(terms("duplicate")).isdisjoint(terms(message)):
        if (
            _child(condition, "operator") != "=="
            or _child(condition, "left") not in inputs
            or not {"not", "never", "no", "non", "without"}.isdisjoint(
                _spelling(message, all_words=True)
            )
        ):
            return ""
        # An equality check on two elements can report a duplicate name.
        # Comparing only the lengths of their collections cannot.
        if not collections and re.search(r"\b(?:variable|identifier)\b", message, re.I):
            message += " name"
    return message


def _allocated(init: Node, source: str, *, appending: bool) -> bool:
    """An append loop starts empty. A direct copy needs room for every element."""
    values = _items(init.child_by_field_name("right"))
    if len(values) != 1 or _child(values[0], "function") != "make":
        return False
    args = _items(values[0].child_by_field_name("arguments"))
    size = f"len({source})"
    return (
        len(args) in (2, 3)
        and args[0].type == "slice_type"
        and _text(args[1]) == ("0" if appending else size)
        and (len(args) == 2 or _text(args[2]) == size)
    )


def _effect(fn: Node, terms: _Terms) -> tuple[str, str] | None:
    """Check the actual operands of the named operation on the returned value."""
    steps = _body(fn)
    if len(steps) < 2 or not _stays_live(steps[:-1]):
        return None
    if _child(fn, "result") == "error" and len(steps) == 2 and _text(steps[-1]) == "return nil":
        return "report", _diagnostic(fn, steps[0], terms)
    verbs = _spelling(_child(fn, "name"))
    src, dest = _child(steps[0], "right"), _child(steps[0], "left")
    result = _child(fn, "result")
    if (
        not verbs
        or steps[0].type != "short_var_declaration"
        or not dest.isidentifier()
        or not src.isidentifier()
        # Assigning a pointer would overwrite the input at the first allocation.
        or not result.isidentifier()
        or _child(fn, "parameters") != f"({src} {result})"
        or _text(steps[-1]) != "return " + dest
        or _rebound(fn, verbs[0], "make", "len")
    ):
        return None
    # The struct copy shares each slice with the input until its own allocation.
    first_write: dict[str, Node] = {}
    for step in steps[1:-1]:
        if _rebound(step, src) or next(_nodes(step, "return_statement", "defer_statement"), None):
            return None
        for path in _write_paths(step):
            if path in (src, dest) or path.startswith(src + "."):
                return None
            if path.startswith(dest + "."):
                first_write.setdefault(path, step)
    fields: list[str] = []
    siblings = {_text(node) for node in _nodes(fn, "field_identifier")}
    for init, step in pairwise(steps[1:-1]):
        # After a copy, only independent fields may change before the return.
        if fields and _escapes([step], dest, siblings):
            return None
        field = re.fullmatch(rf"{dest}\.(\w+(?:\.\w+)*)", _child(init, "left"))
        if not field:
            continue
        target, source = dest + "." + field[1], src + "." + field[1]
        if first_write.get(target) != init or not _allocated(
            init, source, appending=step.type == "for_statement"
        ):
            continue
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
            or not (effect := _effect(helper.node, terms))
        ):
            continue
        action, fields = effect
        targets = frozenset(terms(fields))
        if not targets:
            continue
        for stored, entries in (
            (True, ((a, b, False) for a, b in _stored(caller.node, link.target.name, decls))),
            (False, _checked(caller.node, link.target.name)),
        ):
            for name, context, independent in entries:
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
                            independent,
                        )
                    )
    return tuple(result)
