"""Locate a field comparison required by an imported TypeScript type guard."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences
from loom.file_selection import _EXCLUSION, _OTHER_INTENT, _locations, _ordered_anchors
from loom.file_stage_links import _text

if TYPE_CHECKING:
    from tree_sitter import Node, Parser

    from loom.file_catalog import FileCatalog, _Declaration
    from loom.file_links import Link


_FIELD = r"(?:null|string|boolean|number) [a-z]+"
_INPUT = re.compile(rf"(?:an? |the )?((?:[a-z]+ ){{0,2}}[a-z]+)(?: with (?:an? )?({_FIELD}))?")
_OUTCOME = re.compile(r"(accepts|allows|rejects|blocks) (?:the )?([a-z]+)")
_CHECK = r"(?:[Ww]hich|[Ww]hat) ([a-z]+) (?:guard|check|comparison) "


def _request(query: str) -> tuple[str, str, str, str] | None:
    parts = sentences(query)
    if not parts or len(parts) > 2 or _OTHER_INTENT.search(query) or _EXCLUSION.search(query):
        return None
    anchors = _ordered_anchors(query)
    if len(anchors) != 1 or not anchors[0].isidentifier():
        return None
    name = anchors[0]
    action = parts[-1].action
    if len(parts) == 1:
        ask = re.fullmatch(_CHECK + rf"does {name} use", action) or re.fullmatch(
            rf"[Ww]here does {name} (?:check|validate|verify) (?:the )?([a-z]+)", action
        )
        return (name, ask[1], "", "") if ask else None

    report = re.fullmatch(
        rf"(?:I|[Ww]e) (?:gave|passed|sent|supplied) {name} ([a-z ]+?)"
        rf"(?:,? both with (?:an? )?({_FIELD}))?",
        parts[0].text,
    )
    question = re.match(_CHECK, action)
    if not report or parts[0].asked or not question:
        return None
    field = question[1]
    inputs: dict[str, str] = {}
    values = report[1].split(" and ")
    if len(values) != 2:
        return None
    for value in values:
        item = _INPUT.fullmatch(value)
        if not item or re.search(
            r"\b(?:not|never|without|with|no|or|and|null|string|boolean|number)\b", item[1]
        ):
            return None
        inputs[item[1].split()[-1]] = item[2] or ""
    if len(inputs) != 2:
        return None
    # Join each claim to its input, irrespective of the order of the two clauses.
    outcomes: dict[bool, str] = {}
    for clause in re.split(" (?:and|but) ", action[question.end() :]):
        result = _OUTCOME.fullmatch(clause)
        if not result or result[2] not in inputs:
            return None
        outcomes[result[1] in ("accepts", "allows")] = inputs.pop(result[2])
    if len(outcomes) != 2 or not outcomes[True].endswith(" " + field):
        return None
    if outcomes[False] and (
        outcomes[False] == outcomes[True] or not outcomes[False].endswith(" " + field)
    ):
        return None
    return name, field, outcomes[True].split()[0], report[2] or ""


def _parser() -> Parser | None:
    try:
        import tree_sitter_typescript
        from tree_sitter import Language, Parser

        return Parser(Language(tree_sitter_typescript.language_typescript()))
    except (ImportError, OSError, TypeError, ValueError, AttributeError):
        return None


def _links(catalog: FileCatalog) -> list[Link]:
    calls = [e for e in catalog._links if e.kind == "calls" and e.caller.path.endswith(".ts")]
    count = Counter(e.caller for e in calls)

    def unique(d: _Declaration) -> bool:
        return (
            d.kind == "function"
            and d.name != "Object"
            and d.path.endswith(".ts")
            and not d.path.endswith(".d.ts")
            and d.qualified == d.path[:-3].replace("/", ".") + "::" + d.name
            and len(catalog._owners[d.name]) == 1
            and d.name + "#2" not in catalog._owners
            and re.fullmatch(r"[A-Za-z_]\w*", d.name) is not None
        )

    return [
        e
        for e in calls
        if count[e.caller] == 1
        and unique(e.caller)
        and unique(e.target)
        and e.caller.path.rpartition("/")[0] == e.target.path.rpartition("/")[0]
    ]


def can_check_predicate(query: str, catalog: FileCatalog) -> bool:
    return bool(
        catalog._links
        and (req := _request(query))
        and any(e.caller.name == req[0] for e in _links(catalog))
        and _parser()
    )


def predicate_paths(
    query: str, sites: Mapping[bytes, str], digest: Callable[[str], bytes]
) -> tuple[str, ...]:
    if not (request := _request(query)):
        return ()
    path = sites.get(digest(" ".join(request)))
    return _locations(query, (path,)) if path else ()


class _Guard(NamedTuple):
    default: bool
    imports: list[Node]
    param: str
    steps: list[Node]
    result: Node


def _nodes(node: Node) -> list[Node]:
    return [n for n in node.named_children if not n.is_extra]


def _unwrap(node: Node) -> Node:
    while node.type == "parenthesized_expression":
        node = _nodes(node)[0]
    return node


def _guard(root: Node, d: _Declaration) -> _Guard | None:
    if root.has_error or root.descendant_count > 2048:
        return None
    items = _nodes(root)
    if not items or items[-1].type != "export_statement":
        return None
    *imports, export = items
    if any(n.type != "import_statement" for n in imports):
        return None
    fn = export.child_by_field_name("declaration")
    if (
        not fn
        or fn.type != "function_declaration"
        or fn.children[0].type != "function"
        or (fn.start_point.row + 1, fn.end_point.row + 1) != (d.start, d.end)
        or _text(fn.child_by_field_name("name")) != d.name
    ):
        return None
    params = fn.child_by_field_name("parameters")
    annotation = fn.child_by_field_name("return_type")
    body = fn.child_by_field_name("body")
    if (
        not params
        or not annotation
        or not body
        or len(_nodes(params)) != 1
        or annotation.type != "type_predicate_annotation"
    ):
        return None
    arg = _nodes(params)[0]
    param = _text(arg.child_by_field_name("pattern"))
    statements = _nodes(body)
    if (
        not re.fullmatch(r"[a-zA-Z_]\w*", param)
        or param == "Object"
        or arg.child_by_field_name("value")
        or param != _text(_nodes(annotation)[0].child_by_field_name("name"))
        or not statements
        or statements[-1].type != "return_statement"
        or not (returned := _nodes(statements[-1]))
    ):
        return None
    runtime = [i for i in imports if i.children[1].type != "type"]
    return _Guard(
        any(c.type == "default" for c in export.children),
        runtime,
        param,
        statements[:-1],
        _unwrap(returned[0]),
    )


def _comparison(test: Node, param: str) -> tuple[str, str] | None:
    if test.type != "binary_expression" or _text(test.child_by_field_name("operator")) != "===":
        return None
    left, right = _nodes(test)
    if left.type == "unary_expression" and _text(left.child_by_field_name("operator")) == "typeof":
        literal = re.fullmatch(r"""['"](string|boolean|number)['"]""", _text(right))
        if not literal:
            return None
        left, kind = _nodes(left)[0], literal[1]
    elif right.type == "null":
        kind = "null"
    elif right.type in ("string", "number", "true", "false"):
        # The field locates this check, but the type alone cannot establish equality.
        kind = ""
    else:
        return None
    if left.type == "member_expression" and len(_nodes(left)) == 2:
        owner, key = _nodes(left)
        owner = _unwrap(owner)
        if owner.type == "as_expression":
            owner = _nodes(owner)[0]
        field = _text(key)
        # Reading a property named prototype does not inspect the prototype chain.
        if _text(owner) == param and field != "prototype" and re.fullmatch("[a-z]+", field):
            return field, kind
    if kind == "null" and _code(left) == f"Object.getPrototypeOf({param})":
        return "prototype", kind
    return None


def _code(node: Node) -> str:
    return re.sub(r"\s+", "", _text(node))


def _delegates(guard: _Guard, target: _Declaration, default: bool) -> str | None:
    if guard.steps or len(guard.imports) != 1 or guard.param == target.name:
        return None
    module = target.path.rsplit("/", 1)[-1][:-3]
    if not re.fullmatch(r"[\w-]+", module):
        return None
    binding = target.name if default else rf"\{{\s*{target.name}\s*\}}"
    if not re.fullmatch(
        rf"""import\s+{binding}\s+from\s+['"]\./{module}['"];?""", _text(guard.imports[0])
    ):
        return None

    # Only positive conjunctions require the imported guard to succeed.
    result = guard.result
    extra = []
    while (
        result.type == "binary_expression" and _text(result.child_by_field_name("operator")) == "&&"
    ):
        result, term = _nodes(result)
        result = _unwrap(result)
        extra.append(_unwrap(term))
    if result.type != "call_expression" or _code(result) != f"{target.name}({guard.param})":
        return None
    if not extra:
        return ""
    if len(extra) > 2 or not (shared := _comparison(extra[0], guard.param)) or not shared[1]:
        return None
    if len(extra) == 2 and not re.fullmatch(
        rf"""['"]{shared[0]}['"]\s+in\s+{guard.param}""", _text(extra[1])
    ):
        return None
    return shared[1] + " " + shared[0]


def _checked(guard: _Guard) -> tuple[str, str] | None:
    if guard.imports:
        return None
    param, steps, result = guard.param, guard.steps, guard.result
    if steps and steps[0].type == "if_statement":
        reject = (
            rf"""if\s*\(\s*typeof\s+{param}\s*!==\s*['"]object['"]"""
            rf"\s*\|\|\s*{param}\s*===\s*null\s*\)\s*return\s+false;?"
        )
        if not re.fullmatch(reject, _text(steps[0])):
            return None
        steps = steps[1:]
    if not steps:
        return _comparison(result, param)
    # A prototype walk can also accept the root. Check both the traversal
    # and the original parameter in the return, so a comparison on the cursor cannot match.
    if (
        len(steps) != 2
        or steps[0].type != "lexical_declaration"
        or steps[1].type != "while_statement"
    ):
        return None
    start = re.fullmatch(rf"let(\w+)={param};?", _code(steps[0]))
    if not start or (cursor := start[1]) in (param, "Object"):
        return None
    advance = f"Object.getPrototypeOf({cursor})"
    if _code(steps[1]) not in (
        f"while({advance}!==null){{{cursor}={advance}}}",
        f"while({advance}!==null){{{cursor}={advance};}}",
    ):
        return None
    if _text(result.child_by_field_name("operator")) != "||":
        return None
    first, second = _nodes(result)
    for direct, other in ((first, second), (second, first)):
        if (
            _code(direct) == f"Object.getPrototypeOf({param})===null"
            and _code(other) == f"Object.getPrototypeOf({param})==={cursor}"
        ):
            return "prototype", "null"
    return None


def predicate_sites(
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> dict[bytes, str]:
    links = _links(catalog)
    if not links or not (parser := _parser()):
        return {}
    # Parse each small candidate module once, even for a widely used guard.
    rows = {d for edge in links for d in (edge.caller, edge.target)}
    counts = Counter(d.path for d in rows)
    guards = {
        d: _guard(parser.parse(sources[d.path].encode()).root_node, d)
        for d in rows
        if counts[d.path] == 1 and len(sources[d.path]) <= 16_384
    }
    sites = {}
    for e in links:
        caller, target = guards.get(e.caller), guards.get(e.target)
        if not caller or not target or not (checked := _checked(target)):
            continue
        shared = _delegates(caller, e.target, target.default)
        field, kind = checked
        if shared is None or shared.endswith(" " + field):
            continue
        if shared:
            sites[digest(" ".join((e.caller.name, shared.split()[1], "", "")))] = e.caller.path
        for value, context in (("", ""), (kind, ""), (kind, shared)):
            sites[digest(" ".join((e.caller.name, field, value, context)))] = e.target.path
    return sites
