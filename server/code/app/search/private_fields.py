"""Complete a returned private method that fills the caller's requested fields."""

from __future__ import annotations

import re
from typing import Any

from server.code.app.risk import reserve_for
from server.code.app.search.priors import is_generated_file
from server.code.app.search.private_result import _method, _Return, _returned
from server.code.app.search.related_methods import _eligible
from server.code.app.search.resolved_method import _requests
from server.code.app.search.script_evidence import (
    _MAX_BODY,
    _MAX_UNITS,
    _NON_CODE,
    _children,
    _only,
    _production,
    parse_script,
)
from server.code.app.search.script_factories import _checked
from server.code.app.search.script_options import _Function, _parse
from server.code.app.search.state import _FIRST_PAGE, DeferredSource, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefix
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.units import CodeUnit, estimate_unit_tokens, whole_for_card


def _requested(query: str) -> set[str]:
    """Only a question about fields on one named object can select a write."""
    fields = re.findall(r"(?<![\w.])(\w+)\.(\w+)\b(?!\s*\()", _requests(query))
    if not fields or len({obj for obj, _ in fields}) != 1:
        return set()
    return {f"{obj}.{name}" for obj, name in fields}


def _example_slot(query: str, entry: CodeUnit, obj: str) -> int | None:
    """Read complete inline examples. Only calls on the same object may intervene."""
    _, owner, method = entry.symbol.split("::")
    parts = query.split("`")
    if (
        len(parts) % 2 != 1
        or "``" in query
        or "\\`" in query
        or not owner.isidentifier()
        or not method.isidentifier()
    ):
        return None
    code = []
    for i in range(1, len(parts), 2):
        snippet = parts[i].strip()
        if re.fullmatch(r"""\w+(?:\.\w+)?|\{\}|['"][^'"]*['"]""", snippet):
            continue
        if "?" in "".join(parts[:i:2]):
            return None
        code.append(snippet.removesuffix(";"))
    if not code or not all(code) or len(code) > 8:
        return None
    tree = parse_script(entry.path, ";\n".join(code).encode())
    if not tree or tree.root_node.has_error:
        return None
    steps = tree.root_node.named_children
    if len(steps) < 2 or any(s.start_point[0] != s.end_point[0] for s in steps):
        return None
    binding = re.fullmatch(rf"const (\w+) *= *new {owner}\([^()]*\);", steps[0].text.decode())
    if not binding or (receiver := binding[1]) == obj:
        return None
    if (
        len(re.findall(rf"\b{receiver}\s*=(?!=)", query)) != 1
        or len(re.findall(rf"\b{obj}\s*=(?!=)", query)) > 1
        or len(re.findall(rf"\.{method}\s*(?:\(|=)", query)) != 1
    ):
        return None
    for step in steps[1:-1]:
        text = step.text.decode()
        if re.fullmatch(rf"const {obj} *= *\{{\}};", text):
            continue
        if not re.fullmatch(rf"{receiver}\.(?!{method}\b)\w+\([^()]*\);", text) or re.search(
            rf"\b{obj}\b", text
        ):
            return None
    call = _only(steps[-1])
    if (
        steps[-1].type != "expression_statement"
        or not call
        or call.type != "call_expression"
        or call.child_by_field_name("function").text.decode() != f"{receiver}.{method}"
        or not (args := _children(call.child_by_field_name("arguments")))
        or args[-1].type != "object"
        or any(
            a.type not in {"identifier", "string", "number", "null", "true", "false"}
            for a in args[:-1]
        )
        or len(re.findall(rf"\b{obj}\b", call.text.decode())) != 1
    ):
        return None
    props = _children(args[-1])
    if any(p.type not in {"pair", "shorthand_property_identifier"} for p in props):
        return None
    return len(args) - 1 if any(p.text.decode() == obj for p in props) else None


def _pair(page: list[CodeUnit], pool: list[CodeUnit]) -> tuple[int, int] | None:
    helpers = [
        i
        for i, unit in enumerate(page)
        if unit.elided and "::#" in unit.symbol and _production(unit)
    ]
    if len(helpers) != 1:
        return None
    helper = page[helpers[0]]
    scope, _, name = helper.symbol.rpartition("::")
    if scope.count("::") != 1 or not name.startswith("#") or not name[1:].isidentifier():
        return None
    callers = [
        i
        for i, unit in enumerate(page)
        if unit is not helper
        and unit.path == helper.path
        and unit.symbol.rpartition("::")[0] == scope
        and _production(unit)
        and len(pool[i].body) <= _MAX_BODY
        and re.search(rf"\bthis\.{name}\s*\(", pool[i].body)
    ]
    if len(callers) != 1:
        return None
    entry = page[callers[0]]
    members = (entry, helper)
    names = {bare_name(u.symbol) for u in members}
    if (
        any(u.via != "both" or not u.unit_id for u in members)
        or entry.unit_id == helper.unit_id
        or not (entry.end_line < helper.start_line or helper.end_line < entry.start_line)
        or is_generated_file(helper.path)
        or sum(_production(u) and bare_name(unnumbered(u.symbol)) in names for u in pool) != 2
    ):
        return None
    # A type declaration can share the class's name. Both implementations
    # must lie inside the same indexed class range.
    owners = [
        u
        for u in pool
        if u.kind == "class_skeleton"
        and unnumbered(u.symbol) == scope
        and u.path == helper.path
        and not u.elided
        and not u.namespace
        and all(u.start_line < m.start_line <= m.end_line <= u.end_line for m in members)
    ]
    if len(owners) != 1 or any(
        u.path != helper.path
        and u.kind == "class_skeleton"
        and bare_name(unnumbered(u.symbol)) == bare_name(scope)
        for u in pool
    ):
        return None
    outline = owners[0].body.removeprefix(continuation_prefix("//"))
    if len(outline) > _MAX_BODY or not re.match(
        rf"(?:export\s+(?:default\s+)?)?class\s+{re.escape(bare_name(scope))}\b",
        _NON_CODE.sub(" ", outline).lstrip(),
    ):
        return None
    return callers[0], helpers[0]


def _parameters(method: _Function) -> list[Any]:
    """Only a simple parameter names the corresponding runtime argument."""
    params = _children(method.body.parent.child_by_field_name("parameters"))
    result = []
    names: set[bytes] = set()
    for i, param in enumerate(params):
        pattern = param.child_by_field_name("pattern") or param
        if not i and pattern.type == "this":
            continue
        if pattern.type != "identifier" or pattern.text in names:
            return []
        # A default runs before the body and can change earlier inputs.
        default = param.child_by_field_name("value")
        if default and (
            default.text in names or not re.fullmatch(rb"(?:\w+(?:\.\w+)?|\{\s*\})", default.text)
        ):
            return []
        names.add(pattern.text)
        result.append(param)
    return result


def _input(method: _Function, site: Any, obj: str) -> tuple[int, bool] | None:
    """Parameter position and whether the object was unpacked from that parameter."""
    if site.type != "identifier":
        return None
    binding = method.calls._binding(site)
    unpacked = False
    if binding and binding.type == "variable_declarator":
        pattern = binding.child_by_field_name("name")
        value = binding.child_by_field_name("value")
        if (
            binding.parent.type != "lexical_declaration"
            or binding.parent.child_by_field_name("kind").type != "const"
            or pattern.type != "object_pattern"
            or not value
            or value.type != "identifier"
            or site.text.decode() != obj
            or not any(
                p.type in {"shorthand_property_identifier_pattern", "object_assignment_pattern"}
                and p.text.decode().partition("=")[0].strip() == obj
                for p in _children(pattern)
            )
        ):
            return None
        # An earlier use can replace or delete the field, even through an
        # alias. The first use in the body must be the unpacking itself.
        refs = method.calls._occurrences(value.text)
        if not refs or any(
            method.body.start_byte < ref.start_byte < value.start_byte for ref in refs
        ):
            return None
        site = value
        binding = method.calls._binding(site)
        unpacked = True
    params = _parameters(method)
    if binding not in params or method.calls._written(site):
        return None
    return params.index(binding), unpacked


def _plain_setup(call: _Return, obj: str, recorded: set[bytes]) -> bool:
    """Report any fields set before the call. Other input transformations are unsafe."""
    if not call.arguments or any(a.type not in {"identifier", "undefined"} for a in call.arguments):
        return False
    for step in _children(call.method.body):
        if step.end_byte > call.arguments[0].start_byte:
            break
        if step.type == "lexical_declaration":
            # An options field with a default can be read into a local.
            decl = _only(step)
            if (
                not decl
                or decl.type != "variable_declarator"
                or step.child_by_field_name("kind").type != "const"
                or not (pattern := _only(decl.child_by_field_name("name")))
                or pattern.type
                not in {"object_assignment_pattern", "shorthand_property_identifier_pattern"}
                or pattern.text.decode().partition("=")[0].strip() != obj
                or not (value := decl.child_by_field_name("value"))
                or value.type != "identifier"
            ):
                return False
        elif step.type == "if_statement":
            guard = _only(step.child_by_field_name("condition"))
            if not guard or guard.type != "identifier" or guard.text.decode() != obj:
                return False
        else:
            return False
        for node in named_descendants(step):
            if node.type == "assignment_expression":
                left = node.child_by_field_name("left")
                if node.parent.type != "expression_statement" or not re.fullmatch(
                    rf"{obj}\.\w+", left.text.decode()
                ):
                    return False
                recorded.add(left.child_by_field_name("property").text)
            elif node.type not in {
                "variable_declarator",
                "object_pattern",
                "object_assignment_pattern",
                "shorthand_property_identifier_pattern",
                "ternary_expression",
                "object",
                "if_statement",
                "parenthesized_expression",
                "statement_block",
                "expression_statement",
                "binary_expression",
                "member_expression",
                "identifier",
                "property_identifier",
                "this",
                "string",
                "string_fragment",
                "number",
                "true",
                "false",
                "null",
                "undefined",
                "comment",
            }:
                return False
    return True


def _writes(
    method: _Function, fields: set[str], obj: str, call: _Return, slot: int
) -> dict[str, list[Any]]:
    """Each write must trace back to the options argument in the example."""
    writes: dict[str, list[Any]] = {field: [] for field in fields}
    for site in method.calls._occurrences(obj.encode()) or ():
        member = site.parent
        if member.type in {"assignment_expression", "augmented_assignment_expression"} and (
            member.child_by_field_name("left") == site
        ):
            return {}
        if member.type != "member_expression" or member.child_by_field_name("object") != site:
            continue
        assignment = member.parent
        if (
            assignment.type != "assignment_expression"
            or assignment.child_by_field_name("left") != member
            or (name := member.text.decode()) not in fields
        ):
            continue
        source = _input(method, site, obj)
        if not source or source[0] >= len(call.arguments):
            return {}
        arg = call.arguments[source[0]]
        # Exactly one method must unpack the named field.
        if _input(call.method, arg, obj) != (slot, not source[1]):
            return {}
        writes[name].append(assignment.parent)
    return writes if all(writes.values()) else {}


def _reads_recorded(node: Any, recorded: set[bytes]) -> bool:
    """A field set by the caller can supply the value tested by the helper."""
    if node.type in {"subscript_expression", "computed_property_name"}:
        return True
    if node.type not in {"property_identifier", "shorthand_property_identifier_pattern"}:
        return False
    if node.text not in recorded:
        return False
    member = node.parent
    # A plain assignment replaces the value without reading the old one.
    return not (
        member.type == "member_expression"
        and member.parent.type == "assignment_expression"
        and member.parent.child_by_field_name("left") == member
    )


def _setup_gaps(body: Any, rows: list[str], end: int) -> set[int]:
    """Omit blank separators and standalone options unused before the return."""
    used = {
        node.text
        for node in named_descendants(body)
        if node.start_point[0] <= end
        and node.type in {"identifier", "shorthand_property_identifier"}
    }
    skipped: set[int] = set()
    previous = body.start_point[0]
    for step in body.named_children:
        row = step.start_point[0]
        if row > end:
            break
        # A blank line inside a string or template is part of the value.
        skipped.update(i for i in range(previous + 1, row) if not rows[i - 1].strip())
        previous = step.end_point[0]
        if (
            step.type != "lexical_declaration"
            or previous != row
            or rows[row - 1].strip().encode() != step.text
        ):
            continue
        # Never drop calls, defaults with computations or inline statements.
        match = re.fullmatch(
            rb"(?:let|const)\s+\{\s*(\w+)\s*(?:=\s*this\.\w+\s*)?\}\s*=\s*\w+;?", step.text
        )
        if match and match[1] not in used:
            skipped.add(row)
    return skipped


def _guard_lines(
    unit: CodeUnit, body: Any, writes: dict[str, list[Any]], obj: str, recorded: set[bytes]
) -> tuple[int, ...]:
    """Keep the code through the unique guard writing every field."""
    if len(writes) < 2 or not any(len(sites) == 1 for sites in writes.values()):
        return ()
    guards = []
    for step in _children(body):
        if step.type != "if_statement" or step.child_by_field_name("alternative"):
            continue
        block = step.child_by_field_name("consequence")
        if block.type != "statement_block" or not (steps := _children(block)):
            continue
        if steps[-1].type != "return_statement":
            continue
        # An optional output object can be guarded by its own presence check.
        straight = set(steps[:-1])
        for child in steps[:-1]:
            if child.type != "if_statement" or child.child_by_field_name("alternative"):
                continue
            test = _only(child.child_by_field_name("condition"))
            if test and test.type == "identifier" and test.text.decode() == obj:
                straight.update(_children(child.child_by_field_name("consequence")))
        if all(straight.intersection(sites) for sites in writes.values()):
            guards.append(step)
    if len(guards) != 1:
        return ()
    rows = unit.body.split("\n")
    end = guards[0].end_point[0]
    if not 0 < end < len(rows) or rows[end - 1].strip() != "}":
        return ()
    if recorded and any(
        _reads_recorded(node, recorded)
        for node in named_descendants(body.parent)
        if node.start_point[0] <= end
    ):
        return ()
    comments = {
        n.start_point[0]
        for n in named_descendants(body)
        if n.type == "comment"
        and n.text.startswith(b"//")
        and rows[n.start_point[0] - 1].lstrip().encode().rstrip() == n.text.rstrip()
    }
    omitted = comments | _setup_gaps(body, rows, end)
    return tuple(unit.start_line + i - 1 for i in range(1, end + 1) if i not in omitted)


def _preview(unit: CodeUnit, lines: tuple[int, ...]) -> CodeUnit:
    selected = set(lines)
    rows = unit.body.split("\n")
    body = "".join(
        f"{unit.start_line + i}\t{line}" + ("\n" if i < len(rows) - 1 else "")
        for i, line in enumerate(rows)
        if unit.start_line + i in selected
    )
    return unit.model_copy(
        update={"body": body, "granularity": "preview", "next": f"code.symbol name={unit.symbol}"}
    )


async def defer_private_fields(
    st: _SearchState, ranked: list[CodeUnit], question: str, top_k: int, budget: int
) -> DeferredSource | None:
    from server.code.app.search.function_question import asks_for_behavior_source, group_subject

    page = st.result.units
    if (
        not 2 <= len(page) <= _FIRST_PAGE
        or len(page) != min(len(ranked), top_k)
        or not any(u.elided and "::#" in u.symbol for u in page)
        or len(question) > 2048
        or len(ranked) + len(st.repeated_units) > _MAX_UNITS
        or st.imported_id
        or st.supporting_ids
        or any(row.get("ambiguous_scope") for row in st.definition_rows)
    ):
        return None
    query = " ".join(question.split())
    pool = ranked + st.repeated_units
    # A runtime in the setup can look like a file. Preserve any quoted
    # path, actual file on the page or filename in the request.
    runtime = re.match(r"(?:My|Our) ([A-Z]\w*\.js) app(?:lication)?\b", query)
    prose = query
    if runtime and not any(u.path.rsplit("/", 1)[-1] == runtime[1] for u in pool):
        prose = query[runtime.end() :]
    if (
        not query.endswith("?")
        or not _eligible(st, ranked, prose, fixed=len(page))
        or not (pair := _pair(page, pool))
    ):
        return None
    caller, helper = pair
    ids = tuple(u.unit_id for i, u in enumerate(page) if u.body or i in pair)
    if not (fields := _requested(query)):
        return None
    # An inline code span normally supplies input. This one names the output.
    observed = re.sub(r"`(\w+\.\w+)`", lambda m: "the value" if m[1] in fields else m[0], query)
    if (
        not asks_for_behavior_source(observed)
        or not group_subject(query, page, ids)
        or any(len(st.ranked_symbols.get(page[i].unit_id, [])) > 1 for i in pair)
        or any(len(ranked[i].body) > _MAX_BODY for i in pair)
        or any(page[i].elided and not whole_for_card(page[i], ranked[i]) for i in pair)
        or not (entry := _method([ranked[caller]]))
        or not (source := _method([ranked[helper]]))
        or (not page[caller].elided and _method([page[caller]]) != entry)
    ):
        return None
    changes = [(page[helper], source)]
    if page[caller].elided:
        changes.append((page[caller], entry))
    room = budget + reserve_for(top_k) - st.result.tokens_returned

    def cost() -> int:
        return sum(estimate_unit_tokens(u) - estimate_unit_tokens(card) for card, u in changes)

    def select() -> tuple[int, ...]:
        obj = next(iter(fields)).partition(".")[0]
        slot = _example_slot(query, entry, obj)
        if slot is None:
            return ()
        returned = _returned(entry, bare_name(source.symbol), st)
        recorded: set[bytes] = set()
        if (
            not returned
            or not _plain_setup(returned, obj, recorded)
            or not (parsed := _parse(source, st.result.budget))
        ):
            return ()
        if not (writes := _writes(parsed, fields, obj, returned, slot)):
            return ()
        if cost() > room:
            if page[caller].elided and any(field in entry.body for field in fields):
                return ()
            hidden = recorded if page[caller].elided else set()
            if not (lines := _guard_lines(source, parsed.body, writes, obj, hidden)):
                return ()
            changes[0] = page[helper], _preview(source, lines)
            if page[caller].elided:
                changes[1] = page[caller], _preview(entry, returned.lines)
        return pair if 0 < cost() <= room else ()

    if await _checked(st, select, "private method"):
        return DeferredSource(tuple(changes), cost())
    return None
