"""Find a reusable collection that a Python function filters for each caller."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import WITHIN_QUESTION, cached_filter, sentences, simple_report
from loom.file_lookups import _body, _function
from loom.file_selection import _ordered_anchors, _separate_request
from loom.file_validators import _bindings, _digest

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog

_Terms = Callable[[str], Iterator[bytes]]
_COLLECTIONS = {"list", "collection", "results", "data", "items"}


class Site(NamedTuple):
    path: str
    subject: tuple[bytes, ...]
    facet: bytes


class Request(NamedTuple):
    subjects: frozenset[tuple[bytes, ...]]
    facet: bytes

    def paths(self, sites: tuple[Site, ...]) -> tuple[str, ...]:
        paths = {s.path for s in sites if s.subject in self.subjects and s.facet == self.facet}
        return tuple(paths) if len(paths) == 1 else ()


def _subject(report: str, facet: str) -> tuple[str, ...]:
    # A counted plural can describe the readers of the collection. Keep
    # its nouns in the check for a separate request.
    text = re.sub(
        r"^(?:two|three|several|multiple) ((?:[a-z]+ ){0,2}[a-z]+s) (?:read|access|view|fetch) ",
        r"The \1 use ",
        report,
        flags=re.I,
    )
    if not simple_report(text):
        return ()
    words = report.lower().split()
    plural = facet[:-1] + "ies" if re.search("[^aeiou]y$", facet) else facet + "s"
    hits = [i for i, word in enumerate(words) if word in {facet, plural}]
    if len(hits) != 1:
        return ()
    i = hits[0]
    # The collection follows "tags of" and precedes "by tag".
    after = words[i + 1 : i + 2] == ["of"]
    before = i > 0 and words[i - 1] == "by"
    if before == after:
        return ()
    if before:
        if i < 4 or not re.fullmatch(
            r"(?:displays?|lists?|shows?|groups?|reads?|views?|fetch(?:es)?|access(?:es)?)",
            words[i - 4],
        ):
            return ()
        start, end = i - 3, i + 1
    else:
        start, end = i + 2, i + 4
    if end < len(words) and words[end] not in {"during", "in", "on", "while", "for"}:
        return ()
    return tuple(words[start : start + 2])


def request(query: str, terms: _Terms) -> Request | None:
    """Bind the collection and the filter independently, even for an unnamed list."""
    if len(query) > 256 or "filter" not in query.lower() or "before" not in query.lower():
        return None
    parts = sentences(query)
    if not 1 <= len(parts) <= 2 or _ordered_anchors(query) or _separate_request(query):
        return None
    action = cached_filter(parts[-1].action)
    if not action or len(tuple(terms(action[1]))) != 1:
        return None
    facet = action[1]
    if len(parts) == 1:
        if not re.fullmatch(r"[a-z]+ [a-z]+", action[0]):
            return None
        subject = tuple(action[0].split())
    else:
        report = parts[0]
        if (
            action[0] not in _COLLECTIONS
            or report.asked
            or not re.fullmatch("[A-Za-z ]+", report.text)
            or report.has("and", "or", "not", "never", "no", "only", "also", "then")
        ):
            return None
        subject = _subject(report.text, facet)
    if (
        len(subject) != 2
        or subject[0] == subject[1]
        or facet in subject
        or not all(tuple(terms(w)) for w in subject)
    ):
        return None
    # A collection can take a participle as its modifier. Keep the noun
    # and filter parameter exact. Stemming both can equate state and stats.
    modifier, noun = subject
    variants = {modifier}
    if len(modifier) >= 3 and not modifier.endswith(("ed", "ing", "s")):
        variants.add(modifier + ("d" if modifier.endswith("e") else "ed"))
    return Request(frozenset((_digest(v), _digest(noun)) for v in variants), _digest(facet))


_KEPT_THEN_FILTERED = re.compile(
    rf"\bwhere (?:is|are) {WITHIN_QUESTION}+ "
    r"(?:(?:cached|stored|saved|kept|retained)|for (?:later )?reuse)\b"
    rf"{WITHIN_QUESTION}* (?:before|after) {WITHIN_QUESTION}*"
    r"\b(?:filter (?:runs|is applied|[a-z]+s (?:the )?(?:results?|output|list|collection))|"
    r"filtering (?:[\w ]+ )?by)\b",
    re.I,
)


def requested(query: str) -> bool:
    """The order of a save and a filter that acts identifies the request, whatever either names."""
    return _KEPT_THEN_FILTERED.search(query) is not None


def _refill(expr: ast.expr) -> str:
    """A miss must load the whole entry, with an empty collection as the default."""
    match expr:
        case ast.Call(
            ast.Attribute(ast.Name(source), "get" | "pop"), [ast.Constant(str()), ast.List([])], []
        ):
            return source
        case ast.IfExp(
            ast.Compare(ast.Constant(str() as key), [ast.In()], [ast.Name(source)]),
            ast.Call(ast.Attribute(ast.Name(mapping), "pop" | "get"), [ast.Constant(lookup)], [])
            | ast.Subscript(ast.Name(mapping), ast.Constant(lookup)),
            ast.List([]),
        ):
            return source if source == mapping and key == lookup else ""
    return ""


def _filters(expr: ast.expr, value: str, option: str) -> bool:
    match expr:
        case ast.Call(
            ast.Name("list"),
            [ast.Call(ast.Name("filter"), [ast.Lambda(args, test), ast.Name(data)], [])],
            [],
        ):
            if (
                len(args.args) != 1
                or args.defaults
                or args.vararg
                or args.kwarg
                or args.kwonlyargs
                or args.posonlyargs
            ):
                return False
            target = args.args[0].arg
        case ast.ListComp(
            ast.Name(item), [ast.comprehension(ast.Name(target), ast.Name(data), [test], 0)]
        ) if item == target:
            pass
        case _:
            return False
    match test:
        case ast.Compare(
            ast.Subscript(ast.Name(entry), ast.Constant(0)), [ast.In()], [ast.Name(keys)]
        ):
            return entry == target and data == value and keys == option and target != option
    return False


def _cache_filter(fn: ast.FunctionDef, module: Mapping[str, int]) -> str:
    """Follow the same local from the cache read through the miss and filtered return."""
    match _body(fn):
        case [
            ast.Assign([ast.Name(value)], ast.Attribute(ast.Name(owner), field)),
            ast.If(
                ast.Compare(ast.Name(check), [ast.Is()], [ast.Constant(None)]),
                [
                    ast.Assign([ast.Name(loaded)], refill),
                    ast.Assign([ast.Attribute(ast.Name(dest), attr)], ast.Name(saved)),
                ],
                [],
            ),
            ast.If(ast.Name(option), [ast.Assign([ast.Name(result)], filtered)], []),
            *tail,
            ast.Return(ast.Name(output)),
        ] if (
            value == check == loaded == saved == result == output
            and (owner, field) == (dest, attr)
            and len({owner, option, value}) == 3
        ):
            pass
        case _:
            return ""
    if fn.decorator_list:
        return ""
    args = [arg.arg for arg in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)]
    if (
        option not in args
        or _refill(refill) in {"", value, option}
        or not _filters(filtered, value, option)
    ):
        return ""
    if tail:
        match tail:
            case [
                ast.If(
                    ast.UnaryOp(ast.Not(), ast.Name(flag)),
                    [
                        ast.Return(
                            ast.ListComp(
                                ast.Subscript(ast.Name(item), ast.Constant(1)),
                                [ast.comprehension(ast.Name(target), ast.Name(source), [], 0)],
                            )
                        )
                    ],
                    [],
                )
            ] if source == value and target == item and flag in args and flag != option:
                pass
            case _:
                return ""
    # The matched body binds only the collection locally. A cache field
    # such as state.list leaves the builtin in scope.
    args.extend(arg.arg for arg in (fn.args.vararg, fn.args.kwarg) if arg)
    if value in args or len(set(args)) != len(args):
        return ""
    if isinstance(filtered, ast.Call) and any(
        name == value or name in args or module.get(name) for name in ("filter", "list")
    ):
        return ""
    return option


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], trees: dict[str, ast.Module]
) -> tuple[Site, ...]:
    """Keep only hashed collection and parameter names from indexed functions."""
    found = []
    budget = 512 * 1024
    for path, source in sources.items():
        if not all(word in source for word in ("_filter", "None", "return")):
            continue
        budget -= len(source)
        if budget < 0:
            return ()
        try:
            if path not in trees:
                trees[path] = ast.parse(source)
        except (SyntaxError, ValueError, RecursionError, OverflowError):
            return ()
        tree = trees[path]
        names = _bindings(tree, namespace_only=True)
        if names["*"]:
            continue
        for fn in tree.body:
            if not isinstance(fn, ast.FunctionDef) or not (option := _cache_filter(fn, names)):
                continue
            if names[fn.name] != 1 or _function(catalog, tree, path, fn.name) is not fn:
                continue
            if not (role := re.fullmatch(r"([a-z]+)_filter", option)):
                continue
            name = re.sub(r"^(?:get|read|fetch|load|list)_", "", fn.name)
            if not re.fullmatch(r"[a-z]+_[a-z]+", name):
                continue
            subject = tuple(map(_digest, name.split("_")))
            found.append(Site(path, subject, _digest(role[1])))
    return tuple(found)
