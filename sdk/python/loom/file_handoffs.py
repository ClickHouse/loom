"""Corroborate both parts of a location request inside a single cross-file call."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom import (
    file_call_defaults,
    file_call_values,
    file_conflicts,
    file_encoded_fields,
    file_flow_roles,
    file_keyed_records,
    file_local_calls,
    file_result_uses,
    file_version_aliases,
)
from loom.file_intent import paired_locations
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _locations, _ordered_anchors
from loom.file_tail import Retained, TailIndex, tail_request

if TYPE_CHECKING:
    from loom.file_catalog import FileCatalog
    from loom.file_links import Link

_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]
_OTHER = re.compile(
    r"\b(?:not|no|never|without|unless|instead|or|except|only|neither|nor|excluding|"
    r"caller|callee|declaration|implementation|defines?|defined|references?|tests?|"
    r"before|after|then|another|else)\b|n['’]t\b",
    re.I,
)


_ACTION = re.compile(
    r"(?:what|which (?:helper|lookup|code|method|function|file|module)) ([a-z]+s)\b",
    re.I,
)


class _Actions(NamedTuple):
    initials: frozenset[str]
    verbs: _Words
    objects: tuple[_Words, ...]


class _Request(NamedTuple):
    report: _Words
    context: frozenset[str]
    first: _Words
    second: _Words
    left: _Actions
    right: _Actions


def _actions(step: str, terms: _Terms) -> _Actions | None:
    # When the actor precedes the operation, require a determiner to
    # distinguish a multiword subject from the object.
    main, *extra = re.split(r" and ", step, flags=re.I)
    action = _ACTION.match(main) or re.match(
        r"(?:where|how) does (?:a|an|the) (?:[a-z]+ ){1,3}?([a-z]+) (?:a|an|the|its|their) ",
        main,
        re.I,
    )
    if not action or not (required := set(terms(action[1]))):
        return None
    objects = [frozenset(terms(main[action.end() :]))]
    for clause in extra:
        verb = re.match(r"([a-z]+s) ", clause, re.I)
        if not verb or not (operation := set(terms(verb[1]))):
            return None
        required.update(operation)
        objects.append(frozenset(terms(clause[verb.end() :])))
    initials = frozenset(w.lower() for w in re.findall(r"\b[A-Z]{2,}\b", step))
    return _Actions(initials, frozenset(required), tuple(objects))


def _request(query: str, terms: _Terms) -> _Request | None:
    pair = paired_locations(query)
    if (
        not pair
        or _EXCLUSION.search(query)
        or any(_OTHER.search(step) for step in pair[1:])
        or re.search(
            r"\b(?:not|cannot|never|no|or|except|without|unless|excluding)\b|n['’]t\b", query, re.I
        )
        or _OTHER_INTENT.search(query)
        or re.search(r"\b[A-Z]{2,}\b", pair.report)
        or _ordered_anchors(query)
        or not re.fullmatch(r"[A-Za-z ,.'?-]+", query)
    ):
        return None
    left, right = (frozenset(terms(txt)) for txt in pair[1:])
    report = frozenset(terms(pair.report))
    if min(len(left), len(right)) < 2 or not left - right or not right - left:
        return None
    a, b = _actions(pair.first, terms), _actions(pair.second, terms)
    context = frozenset(re.findall(r"[a-z]+", pair.report.lower()))
    return _Request(report, context, left, right, a, b) if a and b else None


def _covers(name: str, initials: frozenset[str]) -> bool:
    # Initials must match complete identifier components before stemming.
    if not initials:
        return True
    pieces = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", name)
    return initials <= set(re.findall("[a-z0-9]+", pieces.lower()))


def _default_candidate(catalog: FileCatalog, link: Link) -> bool:
    return (
        link.kind == "calls"
        and link.target.kind == "function"
        and link.caller.kind in ("method", "function")
        and link.target.path.endswith(".py")
        and link.caller.path.endswith(".py")
        and len(catalog._owners[link.target.name]) == 1
    )


def can_pair(catalog: FileCatalog, query: str, terms: _Terms) -> bool:
    if (catalog._links or catalog._links_omitted) and file_call_defaults.request(query):
        return any(
            _default_candidate(catalog, e)
            for e in catalog._links or file_local_calls.probes(catalog)
        )
    if catalog._links and file_conflicts.matches(catalog, query):
        return True
    if catalog._links and (choice := tail_request(query)):
        return len(catalog._owners.get(choice.caller or choice.owner, ())) == 1 and any(
            choice.candidate(link) for link in catalog._links
        )
    if (catalog._links or catalog._links_omitted) and (
        flow := file_result_uses.request(query, terms)
    ):
        if catalog._links_omitted and isinstance(flow, file_version_aliases.Request):
            return any(
                file_local_calls.probes(
                    catalog,
                    unique=False,
                    scope="function",
                    caller_ok=lambda row: row.name.strip("_") == flow.caller,
                    target_name=lambda name: name.strip("_") == flow.target,
                )
            )
        if catalog._links_omitted and isinstance(
            flow, (file_result_uses.Request, file_result_uses.Encoding)
        ):
            return any(
                file_local_calls.probes(
                    catalog,
                    scope="method" if isinstance(flow, file_result_uses.Encoding) else "either",
                    target_name=lambda name: flow.names(name, terms),
                )
            )
        return any(
            file_result_uses.candidate(link, flow, terms)
            for link in catalog._links
            or file_local_calls.probes(
                catalog,
                scope="method"
                if isinstance(flow, (file_flow_roles.Request, file_keyed_records.Request))
                else "either",
            )
        )
    if not catalog._links or not (req := _request(query, terms)):
        return False
    words = req.report | req.first | req.second
    initials = req.left.initials | req.right.initials
    return any(
        link.kind == "calls"
        and link.caller.path.endswith(".py")
        and (names := set(terms(link.caller.name + " " + link.target.name)))
        and not words.isdisjoint(names)
        and (not initials or _covers(link.caller.name + " " + link.target.name, initials))
        for link in catalog._links
    )


class _Span(NamedTuple):
    path: str
    declaration: str
    names: _Words
    code: _Words
    text: _Words


class Handoff(NamedTuple):
    caller: _Span
    target: _Span
    retained: Retained | None = None
    conflicts: tuple[bytes, ...] = ()


class _Result(NamedTuple):
    caller: _Span
    target: _Span
    use: file_result_uses.Evidence
    link: Link


def _body(
    node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    if not isinstance(node, ast.ClassDef):
        return node
    # Calling a class does not run its other methods or their error paths.
    constructors = [
        child
        for child in node.body
        if isinstance(child, ast.FunctionDef) and child.name == "__init__"
    ]
    return constructors[0] if len(constructors) == 1 else None


def _rejects_multiple(node: ast.If) -> bool:
    # A diagnostic can describe an ambiguous result without using that word.
    match node.test:
        case ast.Compare(
            left=ast.Call(func=ast.Name(id="len"), args=[ast.Name()], keywords=[]),
            ops=[ast.Gt()],
            comparators=[ast.Constant(value=1)],
        ):
            return any(isinstance(step, ast.Raise) for step in node.body)
    return False


def _inspect(
    node: ast.FunctionDef | ast.AsyncFunctionDef, terms: _Terms
) -> tuple[_Words, set[str]]:
    """Keep source words and call names local to catalog construction."""
    code = []
    calls = set()
    pending: list[ast.AST] = list(node.body)
    while pending:
        part = pending.pop()
        if isinstance(part, (ast.Lambda, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return frozenset(), set()
        if isinstance(part, ast.Name):
            code.append(part.id)
            continue
        if isinstance(part, ast.Attribute):
            code.append(part.attr)
            pending.append(part.value)
            continue
        if isinstance(part, ast.Constant) or not part._fields:
            continue
        pending.extend(ast.iter_child_nodes(part))
        if isinstance(part, ast.Call) and isinstance(part.func, (ast.Attribute, ast.Name)):
            code.append("request call")
            calls.add(part.func.attr if isinstance(part.func, ast.Attribute) else part.func.id)
        elif isinstance(part, ast.If) and _rejects_multiple(part):
            code.append("ambiguity ambiguous")
        elif isinstance(part, ast.Raise):
            code.append("raise reject error")
            if any(
                isinstance(z, ast.Constant)
                and isinstance(z.value, str)
                and re.search(r"\bplease ", z.value, re.I)
                for z in ast.walk(part)
            ):
                code.append("ask")
    return frozenset(terms(" ".join(code))), calls


class Calls(NamedTuple):
    handoffs: tuple[Handoff, ...] = ()
    verified: tuple[_Result, ...] = ()
    defaults: tuple[tuple[file_call_defaults.Default, tuple[str, str]], ...] = ()
    routes: tuple[file_call_values.Route, ...] = ()


def handoffs(
    catalog: FileCatalog,
    sources: Mapping[str, str],
    trees: dict[str, ast.Module],
    terms: _Terms,
    local_calls: tuple[Link, ...] = (),
) -> Calls:
    """Bound total parse work and overlapping spans separately, without retaining syntax trees."""
    if not sources or not (catalog._links or local_calls):
        return Calls()
    links = [e for e in catalog._links or local_calls if e.kind == "calls"]
    endpoints = {
        (d.path, d.start, d.end, d.name): d for link in links for d in (link.caller, link.target)
    }
    paths = {k[0] for k in endpoints}
    if not paths <= sources.keys() or sum(len(sources[p]) for p in paths) > 1024 * 1024:
        return Calls()
    spans = {}
    tails = TailIndex(catalog)
    conflicts = file_conflicts.ConflictIndex(catalog)
    returns = file_result_uses.ResultIndex(catalog, sources, terms, trees)
    budget = 384 * 1024
    for path in sorted(paths):
        try:
            tree = file_local_calls.source_tree(path, sources, trees)
        except (ValueError, SyntaxError, OverflowError, RecursionError):
            return Calls()
        conflicts.scope(path, tree)
        lines = sources[path].split("\n")
        declarations: list[tuple[ast.stmt, ast.ClassDef | None]] = [(n, None) for n in tree.body]
        for node, owner in declarations:
            if isinstance(node, ast.ClassDef):
                declarations.extend((child, node) for child in node.body)
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if node.end_lineno is None:
                continue
            key = (path, node.lineno, node.end_lineno, node.name)
            if key not in endpoints or not (body := _body(node)):
                continue
            snippet = "\n".join(lines[body.lineno - 1 : body.end_lineno])
            budget -= len(snippet)
            if budget < 0:
                return Calls()
            code, calls = _inspect(body, terms)
            if isinstance(node, ast.FunctionDef):
                returns.record(endpoints[key], node, tree, owner)
                if calls:
                    tails.record(endpoints[key], node, tree, owner)
                    conflicts.record(endpoints[key], node, tree, owner)
            spans[key] = (
                _Span(
                    path,
                    endpoints[key].name,
                    frozenset(terms(node.name)),
                    code,
                    frozenset(terms(snippet)),
                ),
                calls,
            )
    result = []
    verified = []
    defaults = []
    routes = tuple(r for link in links if catalog._links and (r := returns.value_route(link)))
    for link in links:
        a, b = link.caller, link.target
        if _default_candidate(catalog, link) and (default := returns.default(link)):
            defaults.append((default, (b.path, a.path)))
        origin = spans.get((a.path, a.start, a.end, a.name))
        target = spans.get((b.path, b.start, b.end, b.name))
        if origin and target and b.name in origin[1]:
            if (use := returns.use(link)) is not None:
                verified.append(_Result(origin[0], target[0], use, link))
            # A word match, conflict or slice always needs a server link.
            if catalog._links:
                result.append(
                    Handoff(origin[0], target[0], tails.field(a, b), conflicts.keys(a, b))
                )
    return Calls(tuple(result), tuple(verified), tuple(defaults), routes)


def result_link(request: file_result_uses.Request, evidence: Calls, terms: _Terms) -> Link | None:
    matches = [
        row.link
        for row in evidence.verified
        if isinstance(row.use, file_result_uses.Use)
        and request.names(row.target.declaration, terms)
        and (not request.owner or row.link.caller.qualified.split("::")[1:-1] == [request.owner])
        and request.matches(row.use)
    ]
    return matches[0] if len(matches) == 1 else None


def _supports(a: _Span, b: _Span, req: _Request) -> bool:
    left, right = req.first, req.second
    first = left & a.text
    second = right & b.text
    if min(len(first), len(second)) < 2 or not first - right or not second - left:
        return False
    # The body must support each request, even if the name or a comment looks right.
    if a.code.isdisjoint(left - right) or b.code.isdisjoint(right - left):
        return False
    for span, actions in ((a, req.left), (b, req.right)):
        if not _covers(span.declaration, actions.initials):
            return False
        if actions.verbs - (span.code | span.names) or any(
            (span.text | span.code).isdisjoint(obj) for obj in actions.objects
        ):
            return False
    if len(first | second) < 6 or (a.names | b.names).isdisjoint(req.report | left | right):
        return False
    if not req.report or len(req.report & (a.text | b.text)) >= min(2, len(req.report)):
        return True
    # A module can supply the report subject when a step also names the
    # other declaration through an acronym. A directory name cannot.
    for module, other in ((a, req.right), (b, req.left)):
        stem = module.path.rsplit("/", 1)[-1][:-3].strip("_").lower()
        if other.initials and len(stem) >= 3 and stem in req.context:
            return True
    return False


def pair_paths(query: str, evidence: Calls, terms: _Terms) -> tuple[str, ...]:
    links = evidence.handoffs
    if evidence.defaults and (wanted := file_call_defaults.request(query)):
        defaults = {paths for fact, paths in evidence.defaults if wanted.matches(fact)}
        return _locations(wanted.locations, defaults.pop()) if len(defaults) == 1 else ()
    if links and (example := file_conflicts.request(query)):
        key = file_conflicts.expected(example)
        order = {(e.caller.path, e.target.path) for e in links if key in e.conflicts}
        if len(order) != 1:
            return ()
        pair = order.pop()
        return _locations(query, pair[::-1] if example.reverse else pair)
    if links and (trail := tail_request(query)):
        matched = [
            (e.caller.path, e.target.path)
            for e in links
            if trail.matches(e.caller.declaration, e.retained)
        ]
        return _locations(query, matched[0]) if len(matched) == 1 else ()
    if (links or evidence.verified) and (flow := file_result_uses.request(query, terms)):
        if isinstance(flow, file_result_uses.Request):
            if link := result_link(flow, evidence, terms):
                return _locations(query, (link.target.path, link.caller.path))
            return ()
        if isinstance(flow, file_encoded_fields.Field):
            choices = {(e.target.path, e.caller.path) for e in evidence.verified if e.use is flow}
            return _locations(query, choices.pop()) if len(choices) == 1 else ()

        if isinstance(flow, file_version_aliases.Request):
            choices = {
                (e.target.path, e.caller.path)
                for e in evidence.verified
                if isinstance(e.use, file_version_aliases.Aliases)
                and flow.names(e.caller.declaration, e.target.declaration)
                and flow.key in e.use.values
            }
            if len(choices) != 1:
                return ()
            paths = choices.pop()
            return _locations(query, paths[::-1] if flow.reverse else paths)
        if isinstance(flow, file_flow_roles.Request):
            choices = {
                (e.target.path, e.caller.path)
                for e in evidence.verified
                if isinstance(e.use, file_flow_roles.Use) and flow.matches(e.use)
            }
            return _locations(query, choices.pop()) if len(choices) == 1 else ()
        if isinstance(flow, file_keyed_records.Request):
            pairs = {
                (e.target.path, e.caller.path)
                for e in evidence.verified
                if isinstance(e.use, file_keyed_records.Records) and flow.matches(e.use)
            }
            return _locations(flow.query, pairs.pop()) if len(pairs) == 1 else ()
        matches = {
            (e.target.path, e.caller.path)
            for e in evidence.verified
            if isinstance(e.use, file_result_uses.Use)
            and flow.names(e.target.declaration, terms)
            and flow.matches(e.use)
        }
        return _locations(query, matches.pop()) if len(matches) == 1 else ()
    if not links or not (req := _request(query, terms)):
        return ()
    choices = {
        (a.path, b.path)
        for e in links
        for a, b in ((e.caller, e.target), (e.target, e.caller))
        if _supports(a, b, req)
    }
    return _locations(query, choices.pop()) if len(choices) == 1 else ()
