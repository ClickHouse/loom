"""Locate the Python method that builds a path from an optional root and an owner field."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping
from functools import cache
from typing import TYPE_CHECKING

from loom.file_intent import WITHIN_QUESTION, location_request, simple_report
from loom.file_keyed_records import private, replacements
from loom.file_lookups import _body, _function, _params
from loom.file_scoped_pairs import directories_agree
from loom.file_selection import _OTHER_INTENT, _locations, _ordered_anchors, _separate_request
from loom.file_subjects import _direct_import, _module_path, _scope
from loom.file_validators import _attr, _bindings, _digest, _member, _name

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog
    from loom.file_links import Link

_PATH = re.compile(r"\b(?:default|automatic) ([a-z]+) (?:path|directory|folder)\b")
_BUILD = re.compile(r"\b(?:builds?|built|construct(?:s|ed)?|assembl(?:es?|ed)|creat(?:es?|ed))\b")
_BASE = re.compile(r"(?:(?:an?|the|this|that) )?(?:(?:install|installation) )?(prefix|root|base)")
_FIELD = re.compile(r"(?:the )?([a-z]+)(?:'s)? ([a-z]+)")
_SUPPLIED = re.compile(r"^(?:given|with|using|(?:when|if) there(?:'s| is)) ")
_COMBINE = re.compile(
    r"where does (?:the )?([a-z]+) (?:combine|join|merge) it with "
    r"(?:the )?([a-z]+)(?:'s)? ([a-z]+) to (?:get|build|create|construct|form) "
    r"(?:(?:the|a|its) )?"
)
_CHECKOUT = (
    r"(?:(?:our|my|the|a) )?(?:(?:source|working|development|local) )?"
    r"(?:checkout|tree|copy|build)"
)
_COMPARISON = re.compile(rf" (?:from|than|compared (?:with|to)) {_CHECKOUT}$")
_OBSERVATION = frozenset(
    "my our the a an installed local has uses shows different path folder directory".split()
)


def _root(text: str) -> tuple[str, str]:
    lead, _, last = text.rpartition(". ")
    if given := _SUPPLIED.match(last):
        if base := _BASE.fullmatch(last[given.end() :]):
            return lead, base[1]
    return text, ""


def _context(text: str, owner: str, subject: str) -> bool:
    """A report must describe this owner's path, even in a comparison."""
    if not text:
        return True
    installed = rf"(?:(?:our|my|the|an) )?installed {owner}"
    if re.fullmatch(
        rf"(?:the|my|our) {subject} (?:path|folder|directory) differs between "
        rf"(?:{_CHECKOUT} and {installed}|{installed} and {_CHECKOUT})",
        text,
    ):
        return True
    if not simple_report(text):
        return False
    # A comparison can mention a checkout. A request scoped to it cannot.
    if " different " in text:
        text = _COMPARISON.sub("", text)
    words = set(text.split())
    return (
        owner in words
        and bool(re.search(rf"\b{subject} (?:path|folder|directory)\b", text))
        and words - {owner, subject} <= _OBSERVATION
    )


def _owner(head: str, field_owner: str) -> str:
    """Resolve 'its' only when the action itself names the owner."""
    if head in ("where is", "which method", "which function", "what method", "what function"):
        return "" if field_owner == "its" else field_owner
    active = re.fullmatch(r"where does (?:the )?([a-z]+)", head)
    return active[1] if active and field_owner in ("its", active[1]) else ""


def _candidates(catalog: FileCatalog) -> list[Link]:
    found = []
    for link in catalog._links:
        caller, target = link.caller, link.target
        words = set(caller.name.split("_"))
        if (
            link.kind == "calls"
            and caller.kind in ("function", "method")
            and caller.qualified.count("::") == 2
            and words & {"auto", "default", "automatic"}
            and words & {"path", "dir", "folder", "directory"}
            and target.kind == "function"
            and catalog._owners.get(target.name) == (target,)
        ):
            found.append(link)
    return found if len(found) <= 16 else []


def _key(subject: str, base: str, field: str) -> bytes:
    return _digest(f"{subject}:{base}:{field}")


def _operands(action_text: str, path: str, supplied: str) -> tuple[str, str, str] | None:
    # Only a single, explicit root in the condition can bind "it".
    step = action_text.lower()
    if step.endswith(path) and (join := _COMBINE.fullmatch(step.removesuffix(path))):
        actor, owner, attribute = join.groups()
        if actor == "code" and action_text[: join.end(1)].endswith(" the code"):
            if owner == "its":
                return None
        elif owner not in (actor, "its"):
            return None
        else:
            owner = actor
        return (owner, supplied, attribute) if supplied else None
    action, *inputs = re.split(r" (?:from|using|with) ", step)
    if len(inputs) != 1 or path not in action or len(_BUILD.findall(action)) != 1:
        return None
    first, _, second = inputs[0].partition(" and ")
    base = _BASE.fullmatch(first)
    field = _FIELD.fullmatch(second)
    if not base or not field:
        return None
    # Active and passive questions put the operation on opposite sides of the path.
    remaining = re.sub(rf"(?:(?:the|its|a) )?{path}\b", "", action)
    head = " ".join(_BUILD.sub("", remaining).split())
    owner = _owner(head, field[1])
    if not owner or (supplied and supplied != base[1]):
        return None
    return owner, base[1], field[2]


def needs_join(catalog: FileCatalog, query: str) -> bool:
    if len(query) > 256 or not query.isprintable():
        return False
    text = " ".join(query.lower().replace("’", "'").split())
    return bool(
        text.isascii()
        and _PATH.search(text)
        and (
            re.search(r"\b(?:combine|join|merge) it with ", text)
            or (
                _BUILD.search(text)
                and re.search(r"\b(?:from|using|with) (?:[a-z]+ ){1,4}and ", text)
            )
        )
        and not _ordered_anchors(query)
        and all(m.path.endswith(".py") for m in catalog._modules)
    )


# The path is the result of the join, not another part of the report.
_JOINED = re.compile(
    rf"\b(?:combine|join|merge) {WITHIN_QUESTION}+ with {WITHIN_QUESTION}+?"
    rf" (?:to|into|for) ({WITHIN_QUESTION}+)"
)


def requested(query: str) -> bool:
    """Joining two operands to a default path needs the join check, however they are named."""
    return any(_PATH.search(goal[1]) for goal in _JOINED.finditer(query.lower()))


def paths(
    catalog: FileCatalog, query: str, evidence: Mapping[Link, bytes] | None = None
) -> tuple[str, ...] | None:
    """Check the path and its two operands before a deferred read."""
    if not needs_join(catalog, query):
        return None
    query = " ".join(query.replace("’", "'").split())
    if (
        not (loc := location_request(query))
        or not (goal := _PATH.search(loc.action.lower()))
        or _OTHER_INTENT.search(query)
        or _separate_request(query)
    ):
        return ()
    context, supplied = _root(loc.report.lower())
    if not (inputs := _operands(loc.action, goal[0], supplied)):
        return ()
    owner, root, attribute = inputs
    subject = goal[1]
    if not _context(context, owner, subject):
        return ()
    key = _key(subject, root, attribute)
    links = [
        link
        for link in _candidates(catalog)
        if link.caller.qualified.split("::")[1].lower() == owner
        and subject in link.caller.name.split("_")
    ]
    if len(links) != 1:
        return ()
    link = links[0]
    if evidence is not None and evidence.get(link) != key:
        return ()
    path = link.caller.path
    return _locations(query, (path,)) if directories_agree(catalog, query, path) else ()


def _roots(helper: ast.FunctionDef, arg: str) -> bool:
    """An absent first tuple item must leave the same fallback item available."""
    if _params(helper) != (arg,) or not arg or not (steps := _body(helper)):
        return False
    match steps[-1]:
        case ast.Return(ast.Tuple([ast.Constant(None), ast.Name(local)])):
            pass
        case _:
            return False
    writes = _bindings(helper)
    # Keep path-sensitive work bounded even on large generated helpers.
    if (
        writes[local] != 1
        or len(writes) > 128
        or sum(isinstance(n, ast.stmt) and n is not helper for n in ast.walk(helper)) > 128
    ):
        return False
    # Track the names that have a value on entry to each arm. A binding
    # inside a conditional does not establish a value on the missing path.
    prefix = steps[:-1]
    unconditional = {arg}
    pending = [(prefix, unconditional)]
    present = False
    guards: set[str] = set()
    while pending:
        body, bound = pending.pop()
        for step in body:
            match step:
                case ast.Assign([target], value):
                    targets = target.elts if isinstance(target, ast.Tuple) else [target]
                    if isinstance(value, ast.Tuple):
                        if not isinstance(target, ast.Tuple) or len(targets) != len(value.elts):
                            return False
                        values = value.elts
                    else:
                        values = [value]
                    # An alias can hide a second test of the same operand.
                    # Only track values obtained from attributes or calls.
                    if not all(_name(t) and writes[_name(t)] == 1 for t in targets) or not all(
                        not isinstance(v, ast.Name) and _path_value(v, bound, writes)
                        for v in values
                    ):
                        return False
                    bound.update(map(_name, targets))
                case ast.If(test, arm, []):
                    # Restrict comparisons to the value of a dynamic check
                    # against one literal. A chain can conceal a fixed arm.
                    match test:
                        case ast.Compare(left, [ast.Eq() | ast.NotEq()], [ast.Constant(str())]):
                            test = left
                    if not _path_value(test, bound, writes) or not any(
                        isinstance(n, ast.Name) and n.id in bound for n in ast.walk(test)
                    ):
                        return False
                    # A repeated operand can make the next guard contradictory
                    # or exhaustive, even in another arm.
                    if sum(1 for _ in ast.walk(test)) > 128:
                        return False
                    operand = ast.dump(test)
                    if operand in guards:
                        return False
                    guards.add(operand)
                    pending.append((arm, bound.copy()))
                case ast.Return(ast.Tuple([root, ast.Name(other)])) if (
                    step is body[-1]
                    and body is not prefix
                    and other == local
                    and local in bound
                    and _name(root) != local
                    and _path_value(root, bound, writes)
                ):
                    present = True
                case _:
                    return False
    return present and local in unconditional


def _path_value(value: ast.expr, bound: set[str], writes: Mapping[str, int]) -> bool:
    """Allow names and calls on the current arm, including imported modules."""
    if isinstance(value, ast.Name):
        return value.id in bound
    if not isinstance(value, (ast.Call, ast.Attribute)):
        return False
    for node in ast.walk(value):
        if isinstance(node, ast.Name):
            if writes.get(node.id) and node.id not in bound:
                return False
        elif not isinstance(node, (ast.Call, ast.Attribute, ast.Load)):
            return False
    return True


def _join(step: ast.stmt, start: str) -> list[ast.expr]:
    match step:
        case ast.Return(
            ast.Call(
                ast.Attribute(ast.Attribute(ast.Name("os"), "path"), "join"),
                [ast.Name(root), *tail],
                [],
            )
        ) if root == start:
            return tail
    return []


def _leaf(parts: list[ast.expr], subject: str) -> str:
    """A later absolute component or a second expression can replace the requested root."""
    match parts:
        case [
            *middle,
            ast.JoinedStr([ast.FormattedValue(value, -1, None), ast.Constant(str(suffix))]),
        ] if suffix in ("-" + subject, "_" + subject):
            pass
        case [*middle, value, ast.Constant(str(last))] if last == subject:
            pass
        case [*middle, ast.Constant(str(last)), value] if last == subject:
            pass
        case _:
            return ""
    if all(
        isinstance(p, ast.Constant)
        and isinstance(p.value, str)
        and re.fullmatch(r"[a-zA-Z0-9_-]+", p.value)
        for p in middle
    ):
        return _attr(value)
    return ""


def _build(fn: ast.FunctionDef, helper: ast.FunctionDef) -> bytes:
    match _body(fn):
        case [
            ast.Assign(
                [ast.Tuple([ast.Name(root), ast.Name(local)])],
                ast.Call(ast.Name(name), [arg], []),
            ),
            ast.If(ast.Compare(ast.Name(check), [ast.Is()], [ast.Constant(None)]), [fallback], []),
            normal,
        ] if (
            _params(fn) == ("self",)
            and name == helper.name
            and root == check
            and len({root, local, name, "self", "os"}) == 5
            and not any(map(private, (root, local, name)))
        ):
            pass
        case _:
            return b""
    match _join(fallback, local):
        case [ast.Constant(str(subject))] if subject in fn.name.split("_"):
            field = _leaf(_join(normal, root), subject)
            if field and _roots(helper, _attr(arg)):
                return _key(subject, root, field)
    return b""


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> dict[Link, bytes]:
    if not sources or not (links := _candidates(catalog)):
        return {}
    paths = {row.path for link in links for row in (link.caller, link.target)}
    files = set(sources)
    if (
        not all(_module_path(path, files) for path in paths)
        or sum(len(sources[p]) for p in paths) > 512 * 1024
    ):
        return {}
    try:
        for path in paths:
            if path not in trees:
                trees[path] = ast.parse(sources[path])
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return {}
    bindings = cache(_bindings)
    scope = cache(_scope)
    changed = cache(replacements)
    found = {}
    for link in links:
        a, b = link.caller, link.target
        origin, target = trees[a.path], trees[b.path]
        owner = catalog._class_owner(a.qualified.split("::")[1])
        if (
            not owner
            or owner.path != a.path
            or a.qualified != owner.qualified + "::" + a.name
            or not (member := _member(origin, owner, a, bindings=bindings))
            or not (helper := _function(catalog, target, b.path, b.name))
            or any(getattr(n, "type_params", ()) for n in (*member, helper))
            or not _direct_import(origin, link, sources)
            or not any(
                isinstance(n, ast.Import) and any(v.name == "os" and not v.asname for v in n.names)
                for n in origin.body
            )
            or any(bindings(origin)[name] != 1 for name in ("os", b.name, owner.name))
            or bindings(target)[b.name] != 1
            or bindings(origin)["*"]
            or bindings(target)["*"]
            or not scope(origin).redirected.isdisjoint(("os", a.name, b.name, owner.name))
            or b.name in scope(target).redirected
            or any(
                attr in {"join", a.name, b.name} or (obj, attr) == ("os", "path")
                for module in (origin, target)
                for obj, attr in changed(module)
            )
        ):
            continue
        if key := _build(member[1], helper):
            found[link] = key
    return found
