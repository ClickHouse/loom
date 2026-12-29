"""Use executable branches to check a single behavior reported in prose."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from functools import cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple

from loom import (
    file_class_questions,
    file_composition,
    file_paired_inputs,
    file_passages,
    file_preview_owners,
    file_reported_owner,
    file_scoped_pairs,
)
from loom.file_absence import absent_keys
from loom.file_callbacks import shared_snapshot, snapshot_question
from loom.file_filters import filter_key, filter_owners
from loom.file_intent import _COMMAND, class_subject, sentences
from loom.file_overloads import overload_key
from loom.file_selection import (
    _EXCLUSION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _locations,
    _ordered_anchors,
)

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link

_Terms = Callable[[str], Iterator[bytes]]
_Words = frozenset[bytes]
_METHODS = {
    "method_declaration",
    "method_definition",
    "function_declaration",
    "function_definition",
}
# "When a parcel arrives" can be a condition. "When does it arrive"
# asks for a separate answer that one matching branch cannot establish.
_QUESTION = re.compile(
    rf"\b(?:where|why|how|what|which|who|when\s+(?:{file_passages.AUXILIARY}|"
    r"is|are|am|was|were|has|have|had))\b",
    re.I,
)
_OTHER = re.compile(
    r"\b(?:not|no|never|only|after|before|except|unless|another file|elsewhere|"
    r"declarations?|definitions?|implements?|defines?|instead|caller|callee|references?)\b|n['’]t\b",
    re.I,
)


class Behavior(NamedTuple):
    paths: frozenset[str]
    report: _Words
    ask: _Words
    snapshot: bool = False
    snapshot_only: bool = False
    method: _Declaration | None = None
    field: _Words = frozenset()


class _Branch(NamedTuple):
    path: str
    name: _Words
    words: _Words
    conditions: tuple[_Words, ...]
    compounds: tuple[_Words, ...]
    method: _Declaration | None
    tested: tuple[tuple[_Words, _Words], ...]


class _Snapshot(NamedTuple):
    path: str
    owner: _Words
    collection: _Words
    action: _Words


Branch = _Branch | _Snapshot


def _observation(query: str, terms: _Terms) -> tuple[_Words, _Words, bool] | None:
    parts = sentences(query)
    if len(parts) < 2 or not re.fullmatch(r"[A-Za-z. ,?'’-]+", query):
        return None
    action = parts[-1].action
    # Preserving both outputs does not exclude a location.
    prose = re.sub(
        r"\bwithout (?:losing|dropping|discarding) (?:either|any|both) \w+\??$",
        "",
        query,
        flags=re.I,
    )
    if (
        not re.match(r"(?:where|what|which) ", action, re.I)
        or len(_QUESTION.findall(query)) != 1
        or re.search(r"(?:\b(?:and|or|plus|then|also)\b|,)\s*when\b", action, re.I)
        or any(
            p.asked
            or _COMMAND.match(p.action)
            or re.match(r"(?:check|review|list|compare|inspect) ", p.action, re.I)
            for p in parts[:-1]
        )
        or re.search(r"\b(?:and|then) [a-z]+s (?:a|the|another) ", action, re.I)
        or _EXCLUSION.search(prose)
        or _OTHER.search(query)
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _ordered_anchors(query)
        or re.search(r"\b[A-Z]{2,}\b", query)
    ):
        return None
    report = frozenset(terms(" ".join(p.text for p in parts[:-1])))
    ask = frozenset(terms(action))
    if (
        min(len(report), len(ask)) < 3
        or len(report | ask) < 7
        or not report - ask
        or not ask - report
    ):
        return None
    return report, ask, snapshot_question(" ".join(p.text for p in parts[:-1]), action)


def behavior_request(
    catalog: FileCatalog,
    query: str,
    files: Mapping[str, str],
    preview: Mapping[str, Any],
    terms: _Terms,
) -> Behavior | None:
    if not (request := _observation(query, terms)):
        return None
    # A search across the checkout can also return data alongside the code.
    # An unexamined source file could contain a competing implementation.
    paths = files.keys() & {m.path for m in catalog._modules}
    if len(paths) < 2 or any(
        row["path"] in files
        and row["path"] not in paths
        and (row.get("kind") != "other" or row["symbol"] or not row["path"].endswith(".json"))
        for row in preview["results"]
    ):
        return None
    candidates = frozenset(
        row["path"]
        for row in preview["results"]
        if row["path"] in paths and row.get("via") == "both"
    )
    if len(candidates) < 2 or not _available(catalog):
        return None
    # A named Python class restricts the match even if its method
    # is missing from the preview or the report mentions joint inputs.
    method = None
    field: _Words = frozenset()
    role = class_subject(sentences(query)[-1].action)
    if role and any(
        d.kind == "class" and d.path.endswith(".py") for d in catalog._owners.get(role.name, ())
    ):
        rows = {r["path"]: r for r in preview["results"] if r["path"] in files}
        checked = file_preview_owners.preview_method(catalog, rows, role.name)
        if not checked:
            return None
        method = checked[0]
        target = file_preview_owners.reported_field(method, role.action, request[0], terms)
        if target is None:
            return None
        field = target
    words = request[0] | request[1]
    if any(len(words.intersection(terms(name))) >= 2 for name in catalog._owners):
        return Behavior(candidates, *request, method=method, field=field)
    # A nested reader and its collection need not have their own declarations.
    # In that case only a verified snapshot can resolve this lookup.
    if (
        request[2]
        and all(p.endswith(".ts") for p in paths)
        and any(request[1].intersection(terms(name)) for name in catalog._owners)
    ):
        return Behavior(candidates, *request, snapshot_only=True)
    return None


def _available(catalog: FileCatalog) -> Parser | None:
    extensions = {m.path.rpartition(".")[2] for m in catalog._modules}
    if len(extensions) != 1:
        return None
    remaining = 1024 * 1024
    for module in catalog._modules:
        if module.size_bytes is None or module.size_bytes > remaining:
            return None
        remaining -= module.size_bytes
    return _parser("." + extensions.pop())


def _parser(extension: str) -> Parser | None:
    try:
        from tree_sitter import Language, Parser

        if extension == ".py":
            import tree_sitter_python

            grammar = tree_sitter_python.language()
        elif extension == ".ts":
            import tree_sitter_typescript

            grammar = tree_sitter_typescript.language_typescript()
        elif extension == ".go":
            import tree_sitter_go

            grammar = tree_sitter_go.language()
        elif extension == ".java":
            import tree_sitter_java

            grammar = tree_sitter_java.language()
        else:
            return None
        return Parser(Language(grammar))
    except (ImportError, OSError, ValueError, TypeError):
        # Missing optional grammars leave the search preview unchanged.
        return None


def _methods(root: Node) -> Iterator[Node]:
    pending = [root]
    while pending:
        node = pending.pop()
        if node.type in _METHODS:
            if not node.has_error and node.child_by_field_name("body"):
                yield node
        else:
            pending.extend(node.named_children)


class _MethodActions:
    """Gather action evidence during the same walk that collects method identifiers."""

    def __init__(self, name: str, words: Callable[[str], _Words]) -> None:
        self.verbs = set(words(file_scoped_pairs.leading(name)))
        self.splits: list[file_scoped_pairs.Split] = []
        self.rejections: list[file_scoped_pairs.Rejection] = []
        self.invocations: dict[Node, tuple[_Words, tuple[_Words, ...]]] = {}
        self.reordered: list[file_scoped_pairs.MappingKey] = []
        self.condition_operands: list[_Words] = []

    def observe(self, node: Node, words: Callable[[str], _Words], *, condition: bool) -> None:
        if (
            condition
            and node.type in {"attribute", "identifier"}
            and (not node.parent or node.parent.type != "attribute")
        ):
            self.condition_operands.append(file_class_questions.operand(node, words))
        if node.type == "raise_statement" and (check := file_scoped_pairs.rejection(node, words)):
            self.rejections.append(check)
        elif node.type == "assignment":
            if pair := file_scoped_pairs.split(node, words):
                self.splits.append(pair)
            self.reordered.extend(file_class_questions.reinserted_keys(node, words))
        elif node.type == "call" and (action := file_scoped_pairs.call(node)):
            verb = words(action)
            self.verbs.update(verb)
            if verb and (objects := file_class_questions.call_objects(node, words)):
                self.invocations[node] = (verb, objects)


def _branch(
    path: str,
    fn: Node,
    name: str,
    words: Callable[[str], _Words],
    method: _Declaration | None,
    scoped: list[file_scoped_pairs.Method],
) -> Branch | None:
    """Only identifiers in code can supply evidence. Keep each predicate separate."""
    body = fn.child_by_field_name("body")
    if not body:
        return None
    operation = words(name)
    actions = _MethodActions(name, words) if method else None
    identifiers: set[bytes] = set()
    conditions: list[set[bytes]] = []
    guards: list[Node] = []
    compounds: set[_Words] = {operation} if len(operation) >= 2 else set()
    compares = False
    pending: list[tuple[Node, set[bytes] | None]] = [(body, None)]
    while pending:
        node, guard = pending.pop()
        if node.type in _METHODS or node.type in (
            "class_definition",
            "class_body",
            "function_expression",
            "generator_function",
            "generator_function_declaration",
            "func_literal",
            "arrow_function",
            "lambda",
            "lambda_expression",
            "type",
            "type_annotation",
            "type_identifier",
            "type_arguments",
            "type_parameters",
            "interface_declaration",
            "type_alias_declaration",
            "comment",
            "line_comment",
            "block_comment",
            "string",
            "template_string",
            "string_literal",
            "class_declaration",
        ):
            continue
        if node.type == "comparison_operator" and any(
            child.type == "==" for child in node.children
        ):
            compares = True
        if actions:
            actions.observe(node, words, condition=guard is not None)
        if node.type.endswith("identifier"):
            parts = words((node.text or b"").decode())
            identifiers.update(parts)
            if guard is not None:
                guard.update(parts)
            if len(parts) >= 2:
                compounds.add(parts)
            continue
        condition = node.child_by_field_name("condition") if node.type == "if_statement" else None
        if condition:
            conditions.append(set())
            if method:
                guards.append(node)
        for child in node.named_children:
            pending.append((child, conditions[-1] if child == condition else guard))
    predicates = tuple(frozenset(c) for c in conditions)
    if method and actions and (conditions or identifiers):
        scoped.append(
            file_scoped_pairs.Method(
                method,
                operation,
                frozenset(actions.verbs),
                frozenset(identifiers),
                tuple(actions.splits),
                tuple(actions.rejections),
                conditions=predicates,
                inputs=frozenset(
                    key for branch in guards if (key := file_paired_inputs.guarded(branch, name))
                ),
                returned=file_reported_owner.returned(body, words),
                reinserted_keys=tuple(actions.reordered),
                key_domains=tuple(
                    pair
                    for guard in guards
                    if (pair := file_class_questions.key_domain(guard, words))
                ),
                condition_operands=tuple(actions.condition_operands),
                invocations=tuple(actions.invocations.values()),
                observations=tuple(
                    call
                    for i, branch in enumerate(guards)
                    for call in file_preview_owners.observation_sites(
                        branch, predicates[i], actions.invocations, words
                    )
                ),
                choices=tuple(
                    (predicates[i], *op)
                    for i, branch in enumerate(guards)
                    if (
                        op := file_class_questions.guarded_action(
                            branch, words, actions.invocations
                        )
                    )
                ),
            )
        )
    checks = tuple(c for c in predicates if len(c) >= 2)
    if not checks or not compounds:
        return None
    identifiers.update(operation)
    if compares and name == "__eq__" and (owner := _enclosing_type(fn)):
        # The class owns this operator. A bare equality in another method
        # is not an implementation of the type's equality protocol.
        operation = words("equality")
        identifiers.update(operation | words("compare"))
        compounds.add(words(owner) | operation)
    # Keep the observed input and the tested field on the same branch.
    tested = tuple(
        (predicates[i], fields)
        for i, guard in enumerate(guards)
        if len(predicates[i]) >= 2 and (fields := file_preview_owners.tested_fields(guard, words))
    )
    return _Branch(
        path, operation, frozenset(identifiers), checks, tuple(compounds), method, tested
    )


def _enclosing_type(fn: Node) -> str:
    block = fn.parent
    owner = block.parent if block and block.type == "block" else None
    if owner and owner.type == "class_definition" and (name := owner.child_by_field_name("name")):
        return (name.text or b"").decode()
    return ""


class BranchIndex(NamedTuple):
    preview: tuple[Branch, ...]
    defaults: Mapping[bytes, str]
    after_reset: frozenset[tuple[str, bytes, bytes, bytes]] = frozenset()
    overloads: frozenset[tuple[str, bytes]] = frozenset()
    filters: frozenset[tuple[str, bytes]] = frozenset()
    scoped: tuple[file_scoped_pairs.Method, ...] = ()
    direct: tuple[file_scoped_pairs.Method, ...] = ()
    composition: file_composition.Site | None = None


def _branch_roots(
    parser: Parser,
    sources: Mapping[str, str],
    conditional: set[str],
    calls: tuple[Link, ...],
    roots: dict[str, Node],
) -> Iterator[tuple[str, Node]]:
    """Reuse each parse and keep both ends of a composition only within the syntax budget."""
    endpoints = {d.path for edge in calls for d in (edge.caller, edge.target)}
    remaining = 65_536
    for path, text in sources.items():
        if path not in conditional and path not in endpoints:
            continue
        root = parser.parse(text.encode()).root_node
        if path in endpoints:
            remaining -= root.descendant_count
            if root.has_error or root.descendant_count > 30_000 or remaining < 0:
                endpoints.clear()
                roots.clear()
            else:
                roots[path] = root
        if path in conditional:
            yield path, root


def branches(
    catalog: FileCatalog, sources: Mapping[str, str], terms: _Terms, digest: Callable[[str], bytes]
) -> BranchIndex:
    """Bound syntax work separately from the source catalog. Retain only path and term digests."""
    parser = _available(catalog)
    defaults: dict[bytes, str] = {}
    if not parser:
        return BranchIndex((), MappingProxyType(defaults))
    targets = {
        (d.path, d.start, d.end, d.name)
        for rows in catalog._owners.values()
        for d in rows
        if d.kind in ("method", "function")
    }
    memo: dict[str, _Words] = {}

    def words(spelling: str) -> _Words:
        if spelling in memo:
            return memo[spelling]
        result = frozenset(terms(spelling))
        if len(memo) < 4096:
            memo[spelling] = result
        return result

    result: list[Branch] = []
    scoped: list[file_scoped_pairs.Method] = []
    callbacks: set[tuple[str, bytes, bytes, bytes]] = set()
    overloads: set[tuple[str, bytes]] = set()
    filters: set[tuple[str, bytes]] = set()
    eligible = {path for path, *_ in targets}
    calls = file_composition.calls(catalog)
    roots: dict[str, Node] = {}
    # Only directly owned Python methods can supply evidence without a branch.
    classes = {
        d.path
        for rows in catalog._owners.values()
        for d in rows
        if d.kind == "class" and d.path.endswith(".py")
    }
    conditional_files = {p for p in eligible if p in classes or "if" in sources.get(p, "")}
    for path, root in _branch_roots(parser, sources, conditional_files, calls, roots):
        # Filter sites in this file share one module scope.
        owners = cache(filter_owners)
        for fn in _methods(root):
            conditional = b"if" in (fn.text or b"")
            if not conditional and path not in classes:
                continue
            name = fn.child_by_field_name("name")
            if not name or not name.text:
                continue
            label = name.text.decode()
            if (path, fn.start_point.row + 1, fn.end_point.row + 1, label) not in targets:
                continue
            if path.endswith(".go"):
                for key in absent_keys(fn):
                    defaults[key] = "" if key in defaults else path
            method = (
                file_scoped_pairs.direct_method(catalog, fn, label, path)
                if path.endswith(".py")
                else None
            )
            if not conditional and not method:
                continue
            if site := _branch(path, fn, label, words, method, scoped):
                result.append(site)
            if not path.endswith(".ts"):
                continue
            if overload := overload_key(fn, label):
                overloads.add((path, overload))
            if kept := filter_key(fn, label, owners):
                filters.add((path, kept))
            if snapshot := shared_snapshot(fn):
                result.append(
                    _Snapshot(path, words(label), words(snapshot.collection), words(snapshot.event))
                )
                if snapshot.reset:
                    callbacks.add(
                        (path, digest(label), digest(snapshot.reset), digest(snapshot.callback))
                    )
    return BranchIndex(
        tuple(result),
        MappingProxyType(defaults),
        frozenset(callbacks),
        frozenset(overloads),
        frozenset(filters),
        tuple(m for m in scoped if m.conditions),
        tuple(scoped),
        file_composition.site(calls, roots, digest),
    )


def _supports(site: Branch, request: Behavior) -> bool:
    if isinstance(site, _Snapshot):
        return (
            request.snapshot
            and len(site.collection & request.ask) >= 2
            and bool((site.owner - site.collection) & request.ask)
            and bool((site.action - site.collection - site.owner) & request.ask)
        )
    if request.snapshot_only:
        return False
    report, ask = request.report, request.ask
    only_report, only_ask = report - ask, ask - report
    if site.words.isdisjoint(only_report) or site.words.isdisjoint(only_ask):
        return False
    words = report | ask
    if len(site.words & words) < 4 or not any(len(c & words) >= 2 for c in site.conditions):
        return False
    # When just one word distinguishes the request, the operation itself must own it.
    if len(ask & site.words) < 2 and site.name.isdisjoint(only_ask):
        return False
    evidence: set[bytes] = set()
    for compound in site.compounds:
        if len(compound & words) >= 2:
            if compound & only_report and compound & only_ask:
                return True
            evidence.update(compound & words)
    return len(evidence) >= 3


def behavior_paths(query: str, request: Behavior, sites: tuple[Branch, ...]) -> tuple[str, ...]:
    matched = [site for site in sites if _supports(site, request)]
    if request.method and not any(
        isinstance(site, _Branch)
        and site.method is request.method
        and (
            not request.field
            or any(
                request.field <= fields and (request.report - request.ask) & test
                for test, fields in site.tested
            )
        )
        for site in matched
    ):
        return ()
    choices = {site.path for site in matched}
    if len(choices) == 1 and choices <= request.paths:
        return _locations(query, tuple(choices))
    return ()
