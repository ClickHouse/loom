"""Check explicitly requested classes against live method previews."""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple

from loom.file_intent import (
    IDENTIFIER_PART,
    ClassRole,
    class_role,
    class_roles,
    sentences,
    simple_report,
)
from loom.file_scoped_pairs import (
    OTHER_CLASS_TARGET,
    ObservationSite,
    directories_agree,
    indexed_class,
    indexed_method,
    restricted_location,
    unscoped_report,
)
from loom.file_selection import (
    _EXCLUSION,
    _OTHER_INTENT,
    _OTHER_OWNER,
    _locations,
    _ordered_anchors,
    _python_body,
    _python_method_owner,
    _python_names,
    _python_stub,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_scoped_pairs import Method

_Terms = Callable[[str], Iterator[bytes]]
_Leads = Callable[[str, str], bool]


class _Member(NamedTuple):
    method: _Declaration
    action: str
    details: frozenset[bytes]
    direct: bool
    exact: bool

    def supported(self, methods: tuple[Method, ...], leads: _Leads | None) -> bool:
        if self.exact:
            return True
        if not leads:
            return False
        for site in methods:
            if site.declaration is not self.method:
                continue
            # An explicit action needs all its objects. For a description,
            # require independent evidence in the method name and body.
            if self.direct:
                if not self.details <= site.identifiers:
                    return False
            elif self.details.isdisjoint(site.identifiers):
                return False
            return leads(self.method.path, self.action)
        return False


class Members(NamedTuple):
    matches: tuple[_Member, ...]

    def paths(
        self, methods: tuple[Method, ...] = (), leads: _Leads | None = None
    ) -> tuple[str, ...]:
        if not all(m.supported(methods, leads) for m in self.matches):
            return ()
        return tuple(m.method.path for m in self.matches)


def preview_method(
    catalog: FileCatalog, rows: Mapping[str, Mapping[str, Any]], name: str
) -> tuple[_Declaration, bool, list[ast.stmt] | None] | None:
    cls = indexed_class(catalog, name)
    if not cls or not (row := rows.get(cls.path)) or row.get("via") != "both":
        return None
    names = _python_names(row)
    if not names or names[0] != name or row.get("kind") not in ("function", "method"):
        return None
    method = indexed_method(cls, names[1], catalog._owners.get(names[1], ()))
    if (
        not method
        or method.qualified != row["symbol"]
        or method.start != row["start_line"]
        or method.end != row["end_line"]
    ):
        return None
    numbered = row["body"].removesuffix("\n").split("\n")
    lines = [line.partition("\t")[2] for line in numbered]
    if numbered[0].partition("\t")[0] != str(method.start) or lines[0].lstrip().startswith("@"):
        return None
    complete = len(lines) == method.end - method.start + 1
    body = _python_body(lines)
    if body is None:
        if complete:
            return None
    elif _python_stub(body, complete=complete):
        return None
    return method, complete, body


def _match(
    catalog: FileCatalog, rows: Mapping[str, Mapping[str, Any]], role: ClassRole, terms: _Terms
) -> _Member | None:
    name, action = role
    if OTHER_CLASS_TARGET.search(action) or _ordered_anchors(action):
        return None
    if any(word in catalog._owners for word in re.findall(r"\b[A-Z]\w*\b", action)):
        return None
    checked = preview_method(catalog, rows, name)
    if not checked:
        return None
    method, complete, body = checked
    # Use the full action vocabulary. Dropping "get" from get_stored_receipt
    # would turn a read into an exact match for "store the receipt".
    ordered = tuple(terms(re.sub(r"\b(?:an?|the) ", "", action)))
    label = tuple(terms(method.name))
    words = frozenset(ordered)
    if len(words) < 2 or words.isdisjoint(label):
        return None
    details = words.difference(label)
    exact = complete and ordered == label
    direct = ordered[0] == label[0]
    if not exact:
        if (not details and ordered != label) or (
            not direct and (len(label) < 2 or ordered[0] in label)
        ):
            return None
        # A partial preview match needs a method with a branch.
        if complete and not any(
            isinstance(node, ast.If)
            for statement in body or ()
            if not isinstance(statement, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(statement)
        ):
            return None
    return _Member(method, action, details, direct, exact)


def method_roles(query: str, preview: Mapping[str, Any]) -> tuple[ClassRole, ...] | None:
    """A file-level match cannot override a conflict in a requested method."""
    roles: tuple[ClassRole, ...] | None = class_roles(query)
    if not roles:
        parts = sentences(query)
        if (
            len(parts) != 2
            or parts[0].asked
            or len(_ordered_anchors(query)) < 2
            or not unscoped_report(parts[0].text)
            or not (role := class_role(parts[1].action))
            or _ordered_anchors(role.action)
        ):
            return None
        roles = (role,)
    owners = {_python_method_owner(row) for row in preview["results"]}
    return roles if all(role.name in owners for role in roles) else None


def requested_members(
    catalog: FileCatalog,
    query: str,
    roles: tuple[ClassRole, ...],
    files: Mapping[str, str],
    preview: Mapping[str, Any],
    terms: _Terms,
) -> Members | None:
    if _OTHER_INTENT.search(query) or _OTHER_OWNER.search(query) or _EXCLUSION.search(query):
        return None
    if files.keys() - {m.path for m in catalog._modules}:
        return None
    rows = {r["path"]: r for r in preview["results"] if r["path"] in files}
    matches = []
    for role in roles:
        member = _match(catalog, rows, role, terms)
        if not member or (
            len(roles) == 1
            and (
                not member.exact
                or not directories_agree(catalog, sentences(query)[0].text, member.method.path)
            )
        ):
            return None
        matches.append(member)
    matches.sort(key=lambda m: tuple(files).index(m.method.path))
    if not _locations(query, tuple(m.method.path for m in matches)):
        return None
    return Members(tuple(matches))


_REVISION = re.compile(
    r"\b(?:checked out|check out|snapshots?|builds?|releases?|worktrees?|commits?|branch(?:es)?|"
    r"revisions?|versions?|checkouts?|forks?|refs?|tags?|heads?|repositories|repos?)\b",
    re.I,
)
_REQUEST = re.compile(
    r"\b(?:compared|comparing|comparison|across|sources?|targets?|implementations?|must|"
    r"should|needs?|needed|wanted|"
    r"require[ds]?|requested|please|include[ds]?|shown|listed|both|instead|via|"
    r"tagged|besides|else|namespaces?|first|nor|rather|also|not|never|avoid|"
    r"plus|including|or|another|asked|expected|except)\b",
    re.I,
)


_COMPARISON = re.compile(
    r"\b(?:vs|versus|against|alongside|relative to|side[ -]by[ -]side(?: with)?|"
    r"compared (?:to|with)|"
    r"in (?:parallel|contrast) with|as opposed to|next to|together with)\b",
    re.I,
)


_RUN_NAME = re.compile(
    r"(?:main|master|trunk|stable|head|develop|v\d+(?:[.-]\w+)*|[0-9a-f]{7,40})", re.I
)
_SAW = r"(?:got|saw|noticed|observed|received)"


def comparing_runs(query: str) -> bool:
    """One checkout cannot establish which of two runs exposed an issue."""
    if not query.startswith(("I ", "We ")):
        return False
    report = query.partition(".")[0].partition(" ")[2]
    if report.startswith("checked out "):
        return True
    verb, _, rest = report.partition(" ")
    if verb not in {"tried", "tested", "ran", "compared", "switched", "used"}:
        return False
    # Keep the activity separate from what the user saw. A tag or
    # checkout can also describe a product feature or an input.
    activity = re.split(rf" (?:and|but|then) (?:I |we )?{_SAW} ", rest)[0]
    if verb == "switched" and _RUN_NAME.fullmatch(activity.removeprefix("to ")):
        return True
    # A revision noun can modify product language like "checkout
    # flow". Match a revision as the head of the noun phrase.
    qualifier = (
        r"\b(?:two|both|several|other|another|different|older|newer|earlier|"
        r"previous|latest|alternate|separate|multiple|main|stable|old|new) "
    )
    checked = 0
    for marker in _REVISION.finditer(activity):
        before, after = activity[: marker.start()], activity[marker.end() :]
        if (
            after
            and not re.match(
                r" (?:with|and|on|of|from|in|using|at|for|to|or|by|but|before|after|[a-z]+ly$)\b",
                after,
            )
            and not _COMPARISON.match(after.lstrip())
        ):
            continue
        if re.search(qualifier + "$", before, re.I):
            return True
        # A product can have tags. The verb in "compared two shipping
        # tags" is no evidence that the user tested different revisions.
        if marker[0].lower() in {"tag", "tags"}:
            if verb in ("switched", "compared") and (
                not before or re.search(r"\b(?:a|the|to|and|with) $", before, re.I)
            ):
                return True
            continue
        if verb in ("switched", "compared"):
            return True
        if re.search(
            qualifier + r"(?:and )?(?!(?:in|on|for|with|to|by|or|and|at) )[a-z-]+ $",
            before,
            re.I,
        ):
            return True
        checked += 1
    if checked > 1:
        return True
    # A branch name must be an operand of the comparison. In "the
    # main form against the other form", main modifies an input.
    operands = _COMPARISON.split(activity)
    if verb == "compared":
        operands = [part for side in operands for part in re.split(r" (?:with|to|and) ", side)]
    if len(operands) < 2:
        return False
    return any(
        _RUN_NAME.fullmatch(part.strip())
        or re.fullmatch(r"(?:(?:a|the|this|that) )?(?:commit|revision|worktree)", part.strip())
        for side in operands
        for part in side.split(" and ")
    )


def _observation(text: str) -> bool:
    # Accept a single action and its observation. An earlier action
    # can change the checkout before the operation being described.
    clauses = re.split(r"\b(?:and|but|then|so|while|before|after)\b|,", text, flags=re.I)
    if (
        not re.match(
            r"(?:I|We) (?:got|saw|gave|sent|ran|found|made|had|set|put|submitted|passed|"
            r"uploaded|provided|tried|used|entered|posted|supplied|called|tested|received) ",
            text,
        )
        or len(clauses) > 2
    ):
        return False
    if len(clauses) == 2 and not re.match(rf"(?:I |we )?{_SAW} ", clauses[1].strip()):
        return False
    # An article distinguishes the noun from an instruction to list names.
    report = re.sub(r"\ba list of (?:file (?=names?\b))?", "a collection of ", text)
    report = re.sub(rf" and (?={_SAW} )", " and I ", report)
    # A mode describes the run. Leave any other location constraint intact.
    scope = re.sub(r"\bin [a-z]+ mode$", "mode", report)
    return (
        simple_report(report)
        and not _REQUEST.search(report)
        and not _REVISION.search(report)
        and not _COMPARISON.search(report)
        and not restricted_location(scope)
    )


_Words = frozenset[bytes]
_Call = tuple[_Words, tuple[_Words, ...]]


_QUALIFIERS = frozenset(
    (
        "of for by from to into in at on with without as per about after before and or "
        "if when unless except exclude excluding skip ignore not no non only all "
        "has is can should have was had contains needs supports uses count num number "
        "size len length total n max min sum average avg"
    ).split()
)


def _noun(name: bytes, words: Callable[[str], _Words], *, operation: bool = False) -> _Words:
    # A field may carry one qualifier (customer_names), a call also
    # has a verb. A count or a predicate describes a different value.
    text = name.decode()
    parts = IDENTIFIER_PART.findall(text)
    if not parts or len(parts) > (3 if operation else 2) or not text.endswith(parts[-1]):
        return frozenset()
    if not _QUALIFIERS.isdisjoint(map(str.lower, parts[:-1])):
        return frozenset()
    field = words(parts[-1])
    if len(parts) != (3 if operation else 2):
        return field
    # Keep the qualified spelling in order alongside its final noun.
    return field | frozenset(first + last for first in words(parts[-2]) for last in field)


def _leaf(node: Node | None, words: Callable[[str], _Words], *, operation: bool = False) -> _Words:
    """A dotted expression passes its last member, not its owner."""
    if node and node.type == "attribute":
        node = node.child_by_field_name("attribute")
    if node and node.type == "identifier" and node.text:
        name = node.text
        # Installing a collection names what it holds. Keep a suffix
        # such as "logging" or "suppression" as part of the operation.
        if operation and name.startswith(b"attach_"):
            name = re.sub(rb"_(?:multi)?(?:dict|set|list|map)$", b"", name)
        return _noun(name, words, operation=operation)
    return frozenset()


def _arguments(call: Node, words: Callable[[str], _Words]) -> Iterator[_Words]:
    """A simple interpolation passes its expression, not the surrounding prose."""
    args = call.child_by_field_name("arguments")
    if not args or args.named_child_count != 1:
        return
    arg = args.named_children[0]
    if arg.type == "keyword_argument":
        label = arg.child_by_field_name("name")
        value = arg.child_by_field_name("value")
        if not label or label.text not in {b"value", b"item", b"object"} or not value:
            return
        arg = value
    if direct := _leaf(arg, words):
        yield direct
    parts = arg.named_children if arg.type == "concatenated_string" else [arg]
    for part in parts:
        if part.type != "string":
            continue
        for child in part.named_children:
            if child.type == "interpolation" and (
                field := _leaf(child.child_by_field_name("expression"), words)
            ):
                yield field


def _destination(
    guard: Node, stmt: Node, receiver: Node | None, words: Callable[[str], _Words]
) -> _Words:
    # A list can build the message assigned immediately after the branch.
    if (
        receiver
        and receiver.type == "identifier"
        and not stmt.next_named_sibling
        and (after := guard.next_named_sibling)
        and after.type == "expression_statement"
        and after.end_byte - after.start_byte <= 256
        and (
            joined := re.fullmatch(
                rb"""self\.(\w+)\s*=\s*(?:""|'')\.join\((\w+)\)""", after.text or b""
            )
        )
        and receiver.text == joined[2]
    ):
        return _noun(joined[1], words)
    if (
        receiver
        and receiver.type == "attribute"
        and (owner := receiver.child_by_field_name("object"))
        and owner.text == b"self"
    ):
        return _leaf(receiver, words)
    return frozenset()


def observation_sites(
    guard: Node, test: _Words, calls: dict[Node, _Call], words: Callable[[str], _Words]
) -> Iterator[ObservationSite]:
    """Record each assigned field or call in the guarded block separately."""
    block = guard.child_by_field_name("consequence")
    if not block or not test:
        return
    for stmt in block.named_children:
        if stmt.type in {
            "comment",
            "import_statement",
            "import_from_statement",
            "assert_statement",
        }:
            continue
        if stmt.type != "expression_statement" or not (expr := stmt.named_child(0)):
            return
        if expr.type == "assignment":
            target = expr.child_by_field_name("left")
            if (
                target
                and expr.child_by_field_name("right")
                and target.type == "attribute"
                and (obj := target.child_by_field_name("object"))
                and obj.text == b"self"
                and (field := _leaf(target, words))
            ):
                yield ObservationSite(test, frozenset(), field, frozenset(), ())
        elif expr in calls and (fn := expr.child_by_field_name("function")):
            receiver = fn.child_by_field_name("object")
            yield ObservationSite(
                test,
                calls[expr][0],
                _leaf(fn, words, operation=True),
                _destination(guard, stmt, receiver, words),
                tuple(_arguments(expr, words)),
            )


class _Observation(NamedTuple):
    method: _Declaration
    action: frozenset[bytes]
    context: frozenset[bytes]
    verbs: frozenset[bytes]
    argument: bool = False
    destination: _Words = frozenset()
    named: bool = False

    def supported(self, site: Method) -> bool:
        if site.declaration is not self.method:
            return False
        # The report must describe a condition and the question must add
        # a detail from the body. A class name alone supports neither.
        observed = self.context & site.body
        for call in site.observations:
            if not (observed - self.action) & call.test:
                continue
            # An empty operation verb identifies a direct assignment.
            if not self.verbs:
                if not call.verb and len(observed) >= 2 and self.action <= call.operation:
                    return True
                continue
            if self.verbs.isdisjoint(call.verb):
                continue
            # Name an option in the call itself or pass a reported object
            # to the operation. A different call cannot supply the object.
            if self.argument:
                if call.operation != call.verb and not self.action <= call.operation:
                    continue
                if self.destination and self.destination.isdisjoint(call.receiver):
                    continue
                if any(self.action <= arg for arg in call.arguments):
                    return True
            elif len(observed) >= 2 and self.action <= call.operation:
                return True
        return False


class Observations(NamedTuple):
    checks: tuple[_Observation, ...]

    def agrees(self, paths: tuple[str, ...]) -> bool:
        return not any(check.verbs and not check.named for check in self.checks) and paths == tuple(
            check.method.path for check in self.checks
        )

    def paths(self, methods: tuple[Method, ...]) -> tuple[str, ...]:
        if not all(any(check.supported(site) for site in methods) for check in self.checks):
            return ()
        return tuple(check.method.path for check in self.checks)


def _check_action(
    method: _Declaration, action: str, context: frozenset[bytes], terms: _Terms
) -> _Observation | None:
    verb, _, details = action.partition(" ")
    # A decision can name an outcome, or the value of a specific field.
    # Keep the object separate from the decision verb and generic "value".
    if verb in ("decide", "choose", "determine"):
        predicate = ""
        if details.startswith("to "):
            prefix = re.match(r"to (?:use|choose|select|set|enable|apply) (?:for )?", details)
            if not prefix:
                return None
            predicate = prefix[0].split()[1]
            details = details[prefix.end() :]
        details = re.sub(r"^(?:the |an? )?(?:missing |special |default )?", "", details)
        details = details.removesuffix(" value")
        # A complement such as "the label for the order" names a
        # different object. Never use the last word as a substitute.
        if not re.fullmatch(r"[a-z]+(?: [a-z]+)?", details) or re.search(
            r"\b(?:of|for|by|to|with|like|as|if|per|than|when|about|after|before|into|through)\b",
            details,
        ):
            return None
        # Even a repeated qualifier belongs to the object. Its presence
        # in the report or the guard cannot qualify another operation.
        parts = tuple(terms(details))
        if len(parts) != len(details.split()):
            return None
        noun = frozenset({b"".join(parts)})
        # A decision about what to use can be an assignment. Other
        # explicit actions need a call that names the operation.
        if predicate in ("", "use"):
            return _Observation(method, noun, context, frozenset())
        verbs = frozenset(terms("enable attach" if predicate == "enable" else predicate))
        return _Observation(method, noun, context, verbs)
    # A demonstrative refers to objects already described in the report.
    direct = re.fullmatch(r"(?:these|those|that) ([a-z]+)(?: to its ([a-z]+))?", details)
    if not direct:
        return None
    objects = frozenset(terms(direct[1]))
    verbs = frozenset(terms("add append" if verb == "add" else verb))
    if verbs and objects and objects <= context:
        dest = direct[2]
        if not dest:
            # "Load that region" may name load_region itself. The
            # earlier behavior check still needs this exact method.
            label = tuple(terms(method.name))
            named = (
                len(label) >= 2
                and label[:1] == tuple(terms(verb))
                and label[-1:] == tuple(terms(direct[1]))
                and context.issuperset(label[1:-1])
            )
            return _Observation(method, objects, context, verbs, argument=True, named=named)
        destination = frozenset(terms("msg message" if dest == "message" else dest))
        if destination:
            return _Observation(
                method, objects, context, verbs, argument=True, destination=destination
            )
    return None


def reported_field(
    method: _Declaration, action: str, context: _Words, terms: _Terms
) -> _Words | None:
    """A field decision needs its own test. Other behavior can still match."""
    check = _check_action(method, action, context, terms)
    if check:
        # An explicit operation needs positive evidence from a guarded call.
        if check.named:
            return frozenset()
        return None if check.verbs else check.action
    if action.partition(" ")[0] in ("decide", "choose", "determine"):
        return None
    return frozenset()


def tested_fields(guard: Node, words: Callable[[str], _Words]) -> _Words:
    """A branch must test and return the field. A separate log statement
    or a value passed to a predicate cannot establish this decision.
    """
    condition = guard.child_by_field_name("condition")
    block = guard.child_by_field_name("consequence")
    if not condition or not block:
        return frozenset()
    steps = [statement for statement in block.named_children if statement.type != "comment"]
    if not steps or steps[-1].type != "return_statement":
        return frozenset()
    if any(s.type != "expression_statement" for s in steps[:-1]):
        return frozenset()
    # A bare return has no operand. A tuple has more than one.
    value = steps[-1]
    while value.type in {"return_statement", "parenthesized_expression"}:
        operands = [n for n in value.named_children if n.type != "comment"]
        if len(operands) != 1:
            return frozenset()
        value = operands[0]
    field = _leaf(value, words)
    if not field:
        return frozenset()
    found: set[bytes] = set()
    pending = [condition]
    while pending:
        node = pending.pop()
        if node.type in {
            "boolean_operator",
            "not_operator",
            "comparison_operator",
            "parenthesized_expression",
        }:
            pending.extend(node.named_children)
        elif node.type in {"attribute", "identifier"}:
            found.update(field.intersection(_leaf(node, words)))
    return frozenset(found)


def observed_methods(
    catalog: FileCatalog,
    query: str,
    files: Mapping[str, str],
    preview: Mapping[str, Any],
    terms: _Terms,
) -> Observations | None:
    parts = sentences(query)
    if (
        len(parts) != 2
        or parts[0].asked
        or not parts[1].asked
        or "  " in query
        or not _observation(parts[0].text)
        or _OTHER_INTENT.search(query)
        or _OTHER_OWNER.search(query)
        or _EXCLUSION.search(query)
        or files.keys() - {m.path for m in catalog._modules}
    ):
        return None
    report = parts[0].text
    # A subordinate infinitive is the object of "decide", not a new request.
    ask = parts[1].text.replace(" decide what to ", " decide to ")
    if (
        not ask.lower().startswith("where does ")
        or restricted_location(ask)
        or _REQUEST.search(ask)
        or OTHER_CLASS_TARGET.search(ask)
        or re.search(
            r"\b(?:in|using|if|when|before|after|during|by|with|whose|for both)\b", ask, re.I
        )
    ):
        return None
    roles: tuple[ClassRole, ...] | None = class_roles(ask)
    if not roles:
        if not (role := class_role(ask)):
            return None
        roles = (role,)
    names = {role.name for role in roles}
    mentioned = {w for w in parts[0].words if w[:1].isupper() and w in catalog._owners}
    if (
        len(names | mentioned) != 2
        or any(not indexed_class(catalog, n) for n in mentioned)
        or set(_ordered_anchors(report)) - names - mentioned
    ):
        return None
    rows = {r["path"]: r for r in preview["results"] if r["path"] in files}
    checks = []
    # A class name in the report does not describe a runtime condition.
    context = frozenset(terms(" ".join(w for w in parts[0].words if w not in mentioned)))
    for role in roles:
        if not re.fullmatch("[a-z]+(?: [a-z]+)+", role.action):
            return None
        checked = preview_method(catalog, rows, role.name)
        if not checked:
            return None
        observed = _check_action(checked[0], role.action, context, terms)
        if not observed:
            return None
        checks.append(observed)
    checks.sort(key=lambda m: tuple(files).index(m.method.path))
    paths = tuple(m.method.path for m in checks)
    if not _locations(query, paths) or not directories_agree(catalog, query, *paths):
        return None
    return Observations(tuple(checks))
