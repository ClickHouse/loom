"""Locate a guarded selector fallback or a depth limit on a Java parent walk."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_endpoints import _BUDGET, _matches_span, _parser, _statements, _text, _type, _walk
from loom.file_fallbacks import _body, _name
from loom.file_intent import sentences, simple_report
from loom.file_selection import _OTHER_INTENT, _ordered_anchors, _root, _spelling

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog, _Declaration


_MISSING = re.compile(
    r"(?:(?:an?|the|my|our) (?:[a-z]+ in (?:an?|the) (?:[a-z]+ )?)?([a-z]+) has )?"
    r"no ([a-z]+) (?:is )?(?:marked|flagged|tagged) (?:as )?([a-z]+)"
    r"(?:,? (?:but|yet) (?:the|my|our) [a-z]+ (?:still )?"
    r"(?:includes|contains|returns|emits|produces) an? ([a-z]+))?"
)
_CHOICE = r"(?:the )?(?:fallback|default) ([a-z]+)"
_PICK = re.compile(
    rf"(?:where is {_CHOICE} (?:picked|chosen|selected)"
    rf"|which (?:method|file|branch) (?:picks|chooses|selects) {_CHOICE})"
)
_DEPTH = re.compile(
    r"(?:where is (?:the )?(?:depth )?(?:limit|cap) on|which (?:method|file|check) "
    r"(?:limits|caps)) how (?:far|high) up (?:the ([a-z]+) )?(?:the )?"
    r"([a-z]+) (?:check|lookup|search) (?:looks|goes|searches|climbs|walks)"
)
_NESTED = re.compile(r"\b(?:nest(?:s|ed|ing)?|deep(?:er|ly)?|levels?)\b")
_CONFLICT = re.compile(
    r"\b(?:no|not|never|without|neither|except|before|instead|and|or|then|also|only)\b"
)
_GETTER_ALIASES = {"error": "err", "value": "val"}


class Site(NamedTuple):
    path: str
    subjects: frozenset[bytes]
    scopes: frozenset[bytes]
    output: bytes
    acronyms: frozenset[bytes]


class Condition(NamedTuple):
    key: str
    subject: str
    scope: str = ""
    output: str = ""

    def paths(
        self, sites: Mapping[bytes, Site | None], digest: Callable[[str], bytes]
    ) -> tuple[str, ...]:
        site = sites.get(digest(self.key))
        if not site or (self.subject and digest(_root(self.subject)) not in site.subjects):
            return ()
        if self.scope and digest(_root(self.scope)) not in site.scopes:
            if (
                not self.subject
                or not self.scope.isupper()
                or digest(self.scope) not in site.acronyms
            ):
                return ()
        if self.output and digest(self.output) != site.output:
            alias = _GETTER_ALIASES.get(self.output)
            if not alias or digest(alias) != site.output:
                return ()
        return (site.path,)


def needs_condition(catalog: FileCatalog, query: str) -> bool:
    """A filename in the report cannot verify the guard in the question."""
    if len(query) > 256:
        return False
    text = query.lower()
    return (
        (
            ("how far up " in text or "how high up " in text)
            and ("limit" in text or "cap" in text)
            or "no " in text
            and ("fallback " in text or "default " in text)
            and any(word in text for word in ("marked ", "flagged ", "tagged "))
        )
        and not _ordered_anchors(query)
        and all(m.path.endswith(".java") for m in catalog._modules)
    )


def request(query: str, *, cold: bool = False) -> Condition | None:
    parts = sentences(query)
    if (
        len(parts) not in (1, 2)
        or _OTHER_INTENT.search(query)
        or (len(parts) == 2 and parts[0].asked)
        or (cold and _parser() is None)
    ):
        return None
    report = parts[0].lower if len(parts) == 2 else ""
    action = parts[-1].action.lower()
    if pick := _PICK.fullmatch(action):
        missing = _MISSING.fullmatch(report)
        if not missing or _CONFLICT.search(report.replace("no ", "", 1)):
            return None
        owner, tag, attribute, output = missing.groups()
        if tag == (pick[1] or pick[2]):
            return Condition(f"{tag}[{attribute}]", owner or "", output=output or "")
    if depth := _DEPTH.fullmatch(action):
        if report and (
            not _NESTED.search(report)
            or _CONFLICT.search(report)
            or not simple_report("the " + report)
        ):
            return None
        subject = re.sub(r"^(?:an?|the|my|our|this|that) ", "", report).partition(" ")[0]
        scope = (
            ""
            if depth[1] in (None, "tree", "hierarchy")
            else parts[-1].action[slice(*depth.span(1))]
        )
        return Condition(_root(depth[2]), subject, scope)
    return None


def _code(node: Node | None) -> str:
    """Discard comments and whitespace, preserving boundaries between adjacent names."""
    pending = [node] if node else []
    parts: list[str] = []
    while pending:
        token = pending.pop()
        if token.is_extra:
            continue
        if token.child_count:
            pending.extend(reversed(token.children))
        elif word := _text(token):
            if parts and re.fullmatch(r"[\w$]{2}", parts[-1][-1] + word[0]):
                parts.append(" ")
            parts.append(word)
    return "".join(parts)


def _guard(node: Node, condition: str) -> list[Node]:
    if (
        node.type != "if_statement"
        or node.child_by_field_name("alternative")
        or _code(node.child_by_field_name("condition")) != f"({condition})"
        or not (arm := node.child_by_field_name("consequence"))
    ):
        return []
    return _statements(arm) if arm.type == "block" else [arm]


_TRIVIA = r"(?:\s++|//[^\n]*+|/\*(?:[^*]|\*(?!/))*+\*/)*+"
_MAY_FIRST = re.compile(rf'First{_TRIVIA}\({_TRIVIA}"[a-z]+"{_TRIVIA}\){_TRIVIA};')
_MAY_BOUND = re.compile(rf"<{_TRIVIA}[1-9]\d{{0,8}}{_TRIVIA}&&")
_ADVANCE = re.compile(r"(\w+)=\1\.(?:parent|getParent)\(\);")
_BOUND = re.compile(r"\((\w+)<[1-9]\d{0,8}&&(\w+)!=null\)")


def _walk_input(method: Node) -> tuple[str, str, list[Node]] | None:
    """A sibling call can supply the subject only through this method's argument."""
    params = _statements(method.child_by_field_name("parameters"))
    steps = _body(method)
    if (
        len(params) != 1
        or params[0].type != "formal_parameter"
        or _code(method.child_by_field_name("type")) != "boolean"
        or len(steps) < 2
        or _code(steps.pop()) != "return false;"
    ):
        return None
    source = _name(params[0])
    guard = None
    if len(steps) == 1 and steps[0].type == "if_statement":
        branch = steps[0]
        guard = re.fullmatch(
            rf"\({re.escape(source)} instanceof (\w+)\)",
            _code(branch.child_by_field_name("condition")),
        )
        if branch.child_by_field_name("alternative") or not guard:
            return None
        steps = _statements(branch.child_by_field_name("consequence"))
    if len(steps) == 2:
        return source, _code(params[0].child_by_field_name("type")), steps
    if (
        len(steps) == 3
        and (decl := re.fullmatch(rf"(\w+) (\w+)=(?:\(\1\))?{re.escape(source)};", _code(steps[0])))
        and (not guard or guard[1] == decl[1])
    ):
        return decl[2], decl[1], steps[1:]
    return None


def _parent(method: Node) -> Condition | None:
    if not (start := _walk_input(method)):
        return None
    cursor, typ, (init, loop) = start
    if (
        loop.type not in ("while_statement", "do_statement")
        or not (counter := re.fullmatch(r"int (\w+)=0;", _code(init)))
        or not (bound := _BOUND.fullmatch(_code(loop.child_by_field_name("condition"))))
        or bound.groups() != (counter[1], cursor)
        or len(body := _body(loop)) != 3
        or not (step := _ADVANCE.fullmatch(_code(body[1])))
        or step[1] != cursor
        or _code(body[2]) not in (counter[1] + "++;", "++" + counter[1] + ";")
    ):
        return None
    check = _code(body[0].child_by_field_name("condition"))
    if (
        not re.fullmatch(
            rf"\({re.escape(cursor)}(?:\.\w+)*\.{re.escape(_name(method))}\(\)\)", check
        )
        or len(arm := _guard(body[0], check[1:-1])) != 1
        or _code(arm[0]) != "return true;"
    ):
        return None
    words = _spelling(_name(method))
    return Condition(words[-1], f"{cursor} {typ}", check) if words else None


_SELECT = re.compile(
    r'(?:final )?\w+ (\w+)=(\w+)\.(select|query|find)(?:All)?\("([a-z]+)\[([a-z]+)\]"\);'
)


def _fallback(steps: list[Node]) -> Condition | None:
    query, flag, loop, guard = steps
    if (
        not (match := _SELECT.fullmatch(_code(query)))
        or not (mark := re.fullmatch(r"boolean (\w+)=false;", _code(flag)))
        or loop.type != "enhanced_for_statement"
        or _code(loop.child_by_field_name("value")) != match[1]
        or len(body := _body(loop)) != 2
        or _code(body[1]) != f"{mark[1]}=true;"
        or len(other := _guard(guard, "!" + mark[1])) != 2
    ):
        return None
    _, receiver, operation, tag, attribute = match.groups()
    item = _name(loop)
    # Both arms must add the same property to the same collection.
    if (
        not re.fullmatch(
            rf'\w+ {re.escape(item)}={receiver}\.{operation}First\("{tag}"\);', _code(other[0])
        )
        or len(found := _guard(other[1], f"{item}!=null")) != 1
        or _code(found[0]) != _code(body[0])
        or not (
            write := re.fullmatch(
                r"(\w+)\.(?:add|append)\((?:[\w.]+\((?:\w+,)?)?"
                rf"{re.escape(item)}\.(\w+)\(\)\)\)?;",
                _code(body[0]),
            )
        )
        or write[1] in (item, match[1])
    ):
        return None
    getter = re.sub(r"^get(?=[A-Z])", "", write[2]).lower()
    return Condition(f"{tag}[{attribute}]", receiver, output=getter)


def _constant_guard(node: Node | None) -> bool:
    # A literal in a compound condition can make the branch or call unreachable.
    return bool(node and any(part.type in ("true", "false") for part in _walk(node)))


def _conditions(method: Node) -> Iterator[Condition]:
    if parent := _parent(method):
        yield parent
    block = method.child_by_field_name("body")
    pending = [block] if block else []
    while pending:
        node = pending.pop()
        if node.type == "block":
            steps = _statements(node)
            for i in range(len(steps) - 3):
                if steps[i].type == "local_variable_declaration" and (
                    fallback := _fallback(steps[i : i + 4])
                ):
                    yield fallback
            pending.extend(steps)
        elif node.type in ("if_statement", "enhanced_for_statement", "for_statement"):
            if not _constant_guard(node.child_by_field_name("condition")):
                pending.extend(_statements(node))


def _tested_calls(caller: Node) -> Iterator[Node]:
    """Stay inside direct returns and conditions, outside nested classes and callbacks."""
    for step in _body(caller):
        if step.type == "return_statement":
            pending = _statements(step)
        elif step.type == "if_statement":
            pending = _statements(step.child_by_field_name("condition"))
        else:
            continue
        if any(_constant_guard(expr) for expr in pending):
            continue
        while pending:
            node = pending.pop()
            if node.type == "method_invocation":
                yield node
            elif node.type in ("parenthesized_expression", "unary_expression", "binary_expression"):
                pending.extend(_statements(node))


def _verified_methods(
    catalog: FileCatalog, owner: _Declaration, methods: list[Node]
) -> dict[str, Node]:
    counts = Counter(_name(m) for m in methods)
    checked: dict[str, Node] = {}
    for method in methods:
        name = _name(method)
        if name == owner.name or counts[name] != 1:
            continue
        rows = [
            row
            for row in catalog._owners.get(name, ())
            if row.path == owner.path and row.qualified == f"{owner.qualified}.{name}"
        ]
        if (
            len(rows) == 1
            and rows[0].tier == "treesitter"
            and rows[0].kind == "function"
            and _matches_span(method, rows[0])
        ):
            checked[name] = method
    return checked


def _callers(
    catalog: FileCatalog, cls: Node, checked: Mapping[str, Node], targets: set[str]
) -> dict[str, set[str]]:
    """Read each sibling once, even when the class has several parent walks."""
    bases = {
        _text(part)
        for field in ("superclass", "interfaces")
        if (base := cls.child_by_field_name(field))
        for part in _walk(base)
        if part.type == "type_identifier"
    }
    bases.discard(_name(cls))
    # A more specific inherited overload can receive an unqualified call.
    callers: dict[str, set[str]] = {
        name: set()
        for name in targets & checked.keys()
        if not any(
            d.kind in ("method", "function")
            and d.qualified.rpartition("::")[2].rpartition(".")[0].rpartition(".")[2] in bases
            for d in catalog._owners.get(name, ())
        )
    }
    if not callers:
        return {}
    for method in checked.values():
        params = {_name(param) for param in _statements(method.child_by_field_name("parameters"))}
        for call in _tested_calls(method):
            name = _name(call)
            if (
                name in callers
                and not call.child_by_field_name("object")
                and (
                    argument := re.fullmatch(
                        r"\((\w+)\.(?:parent|getParent)(?:[A-Z]\w*)?(?:\(\))?\)",
                        _code(call.child_by_field_name("arguments")),
                    )
                )
                and argument[1] in params
            ):
                callers[name].update(_spelling(argument[1]))
    return callers


def _class_sites(
    catalog: FileCatalog,
    cls: Node,
    path: str,
    owner: _Declaration | None,
    digest: Callable[[str], bytes],
) -> Iterator[tuple[bytes, Site | None]]:
    methods = [m for m in _body(cls) if m.type == "method_declaration"]
    conditions = [(_name(m), c) for m in methods for c in _conditions(m)]
    if not conditions:
        return
    checked: dict[str, Node] = {}
    if (
        owner
        and owner.kind == "class"
        and owner.path == path
        and _name(cls) == owner.name
        and _matches_span(cls, owner)
    ):
        checked = _verified_methods(catalog, owner, methods)
    targets = {name for name, c in conditions if not c.output}
    callers = _callers(catalog, cls, checked, targets)
    # Only the class's leading documentation can name a hierarchy by acronym.
    doc = cls.prev_named_sibling
    acronyms: frozenset[bytes] = frozenset()
    if targets and doc and doc.type == "block_comment" and _text(doc).startswith("/**"):
        acronyms = frozenset(map(digest, re.findall(r"\b[A-Z]{2,}\b", _text(doc))))
    owner_words = _spelling(_name(cls))
    for name, c in conditions:
        key = digest(c.key)
        if name not in checked:
            yield key, None
            continue
        subjects = set(_spelling(c.subject))
        subjects.update(owner_words if c.output else callers.get(name, ()))
        yield (
            key,
            Site(
                path,
                frozenset(map(digest, subjects)),
                frozenset(map(digest, _spelling(c.scope))),
                digest(c.output),
                acronyms,
            ),
        )


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> dict[bytes, Site | None]:
    candidates = {
        path: source
        for path, source in sources.items()
        if _MAY_FIRST.search(source)
        and re.search(r'"[a-z]+\[[a-z]+\]"', source)
        or re.search(r"\b(?:parent|getParent)\b", source)
        and _MAY_BOUND.search(source)
    }
    if (
        not candidates
        or sum(len(s.encode()) for s in candidates.values()) > _BUDGET
        or not (parser := _parser())
    ):
        return {}
    found: dict[bytes, Site | None] = {}
    for path, source in candidates.items():
        if "\\u" in source or "\r" in source.replace("\r\n", ""):
            return {}
        root = parser.parse(source.encode()).root_node
        if root.has_error:
            return {}
        owner = _type(catalog, path.rpartition("/")[2][:-5])
        for cls in _statements(root):
            if cls.type != "class_declaration":
                continue
            for key, site in _class_sites(catalog, cls, path, owner, digest):
                found[key] = None if key in found else site
    return found
