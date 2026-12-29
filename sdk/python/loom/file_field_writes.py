"""Locate a Go helper moving a field and the writer that reuses its key."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import IDENTIFIER_PART, paired_locations, sentences, simple_report
from loom.file_options import (
    _body,
    _child,
    _fields,
    _items,
    _nodes,
    _parser,
    _rebound,
    _receiver,
    _text,
    go_loader,
    go_variants,
)
from loom.file_selection import _OTHER_INTENT, _locations, _ordered_anchors

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog
    from loom.file_links import Link
    from loom.file_options import _Decl

_UNIT = r"(?:log|record|output|event|message)"
_OUTPUT = re.compile(rf"\b(?P<format>[a-z]+) (?P<unit>{_UNIT})s?\b")
_WRITER = re.compile(r"([A-Za-z]+?)(?:Writer|Formatter|Renderer|Encoder|Serializer)")
_CUSTOM = r"(?:custom|extra|user|user-provided|supplied|provided|existing|original)"
_STANDARD = r"(?:built[- ]in|standard|reserved|default|actual)"
_GROUP = re.compile(
    rf"where (?:is the (?:grouping|nesting) (?:applied|done)|are (?:the )?{_CUSTOM} fields "
    r"(?:grouped|nested)(?: under (?:one|a|the)(?: separate| single)? key)?)"
)
_MOVE = re.compile(
    rf"where (?:are (?:the )?(?:collisions|clashes|conflicts) with (?:the )?{_STANDARD} "
    rf"([a-z]+)(?: field)?|is (?:the )?{_CUSTOM} (?:([a-z]+) )?(?:field|value)) "
    r"(?:renamed|moved(?: aside)?|prefixed|relocated)"
)
_WRITE = re.compile(
    rf"where is (?:the )?(?:{_STANDARD} )?(?:(?P<unit>{_UNIT}) )?"
    r"(?P<field>(?!field\b)[a-z]+)(?: field)? (?:stored|written|set|added)"
    r"(?: under (?:(?:the|its) (?:configured|chosen|custom)|(?P<same>that|the same)) (?:name|key))?"
)
_EXCLUDE = re.compile(
    r"\b(?:no|not|never|neither|without|except|unless|or|instead|before|after|only|exclude|"
    r"skip|ignore|always|while|if|when|why|how|which|what|who|find|show|trace)\b"
)


class _Request(NamedTuple):
    format: str
    field: str
    grouped: bool
    move_first: bool


_FORMAT = re.compile(r"(?:in|for) (?:the |our |my )?" + _OUTPUT.pattern + r",? ")
_CONFLICT = r"(?:collides|clashes|conflicts)"
_COLLISION = re.compile(
    rf"(?:in|for) (?:the |our |my )?(?:flat )?{_OUTPUT.pattern},? "
    rf"(?:a|an|the|our|my) {_CUSTOM} field {_CONFLICT} "
    rf"with (?:the |our |my )?(?:configured|chosen|{_STANDARD}) (?P<field>[a-z]+) (?:key|name)"
)


def _observation(sentence: str) -> bool:
    """Accept an observation about the fields before the two requests."""
    subject = _FORMAT.sub("", sentence, count=1) if _FORMAT.match(sentence) else sentence
    subject = re.sub(
        r"^((?:grouping|nesting) (?:the )?" + _CUSTOM + r" fields)\b", r"the \1", subject
    )
    return simple_report(re.sub(r"\bthe name\b", "the key", subject))


def _request(query: str) -> _Request | None:
    parts = sentences(query)
    collision = _COLLISION.fullmatch(parts[0].lower) if len(parts) == 2 else None
    if (
        not parts
        or any(s.asked or (not collision and not _observation(s.lower)) for s in parts[:-1])
        or _OTHER_INTENT.search(query)
        or _ordered_anchors(query)
        or not re.fullmatch(r"[a-zA-Z ,.?-]+", query)
        or _EXCLUDE.search(query.lower())
    ):
        return None
    text = query.lower()
    # A field such as "message" also looks like an output noun. Only the
    # introduction names the format when both requests refer to its key.
    formats = {collision["format"]} if collision else {m["format"] for m in _OUTPUT.finditer(text)}
    if len(formats) != 1 or not re.search(rf"\b{_CUSTOM} (?:[a-z]+ )?fields?\b", text):
        return None
    report = " ".join(s.lower for s in parts[:-1])
    question = parts[-1].lower
    if intro := _FORMAT.match(question):
        if collision:
            return None
        question = question[intro.end() :]
    if not (pair := paired_locations(question)):
        return None
    for move, other in ((pair.first, pair.second), (pair.second, pair.first)):
        if not (action := _MOVE.fullmatch(move)):
            continue
        write = _WRITE.fullmatch(other)
        if write:
            if write["unit"] and (not collision or write["unit"] != collision["unit"]):
                continue
            if write["same"] and not collision:
                continue
        elif collision or not _GROUP.fullmatch(other):
            continue
        # A field mentioned in the report cannot override a different request.
        names = set(re.findall(rf"\b{_STANDARD} ([a-z]+)\b", report))
        names.update(re.findall(rf"\b{_CUSTOM} ([a-z]+) field\b", report))
        names.update(name for name in action.groups() if name)
        if collision:
            names.add(collision["field"])
        if write:
            names.add(write["field"])
        if len(names) == 1:
            return _Request(formats.pop(), names.pop(), not write, move == pair.first)
    return None


def requested(catalog: FileCatalog, query: str) -> bool:
    """Two locations for a collision need the same key, even when names match."""
    text = query.lower()
    return bool(
        len(text) <= 256
        and "field" in text
        and _OUTPUT.search(text)
        and len(re.findall(r"\bwhere\b", text)) == 2
        and (_MOVE.search(text) or re.search(rf"\b{_CONFLICT}\b", text))
        and any(m.path.endswith(".go") for m in catalog._modules)
    )


def _candidates(catalog: FileCatalog) -> Iterator[tuple[Link, str]]:
    if (
        not 1 <= len(catalog._links) <= 256
        or len(catalog._modules) > 32
        or sum(m.size_bytes or 0 for m in catalog._modules) > 128 * 1024
    ):
        return
    for link in catalog._links:
        caller, target = link.caller, link.target
        package, _, method = caller.qualified.partition("::")
        owner, _, name = method.partition("::")
        if (
            link.kind == "calls"
            and caller.kind == target.kind == "function"
            and caller.path.endswith(".go")
            and target.path.endswith(".go")
            and caller.path.rpartition("/")[0] == target.path.rpartition("/")[0]
            and name == caller.name
            and target.qualified == package + "::" + target.name
            and (match := _WRITER.fullmatch(owner))
        ):
            yield link, match[1].lower()


def can_locate(catalog: FileCatalog, query: str) -> bool:
    return bool(
        catalog._links
        and "field" in query.lower()
        and (request := _request(query))
        and len(candidates := list(_candidates(catalog))) <= 32
        and any(fmt == request.format for _, fmt in candidates)
        and _parser() is not None
    )


class Site(NamedTuple):
    writer: str
    helper: str
    grouped: bool


def paths(
    query: str, sites: Mapping[bytes, Site | None], digest: Callable[[str], bytes]
) -> tuple[str, ...]:
    request = _request(query)
    if not request or not (site := sites.get(digest(request.format + ":" + request.field))):
        return ()
    if request.grouped and not site.grouped:
        return ()
    pair = site.writer, site.helper
    return _locations(query, pair[::-1] if request.move_first else pair)


def _lookup(branch: Node, source: str, key: str) -> str:
    """A comma-ok lookup guards use of the corresponding value."""
    read = branch.child_by_field_name("initializer")
    if (
        branch.type != "if_statement"
        or branch.child_by_field_name("alternative")
        or not read
        or read.type != "short_var_declaration"
        or _child(read, "right") != f"{source}[{key}]"
        or not (pair := re.fullmatch(r"(\w+),\s*(\w+)", _child(read, "left")))
        or _child(branch, "condition") != pair[2]
        or len({source, key, *pair.groups(), "_", "delete"}) != 6
    ):
        return ""
    return pair[1]


def _resolves(fn: Node) -> bool:
    """Require a configurable name, with the input key as the fallback."""
    steps = _body(fn)
    receiver = re.fullmatch(r"\((\w+) \w+\)", _child(fn, "receiver"))
    param = re.fullmatch(r"\((\w+) \w+\)", _child(fn, "parameters"))
    if not receiver or not param or len(steps) != 2 or _child(fn, "result") != "string":
        return False
    key = param[1]
    value = _lookup(steps[0], receiver[1], key)
    return bool(
        value
        and list(map(_text, _body(steps[0], "consequence"))) == ["return " + value]
        and _text(steps[1]) in (f"return {key}", f"return string({key})")
    )


def _move(resolve: Node, check: Node, data: str, names: str) -> tuple[str, str] | None:
    key = _child(resolve, "left")
    if (
        resolve.type != "short_var_declaration"
        or not key.isidentifier()
        or key == names
        or not (call := re.fullmatch(rf"{names}\.(\w+)\((\w+)\)", _child(resolve, "right")))
        or not (value := _lookup(check, data, key))
        or len(body := _body(check, "consequence")) != 2
    ):
        return None
    copy, remove = body
    if (
        _child(copy, "operator") != "="
        or not re.fullmatch(rf'{data}\["[^"\\]+"\s*\+\s*{key}\]', _child(copy, "left"))
        or _child(copy, "right") != value
        or not re.fullmatch(rf"delete\({data},\s*{key}\)", _text(remove))
    ):
        return None
    return call[1], call[2]


def _moves(fn: Node, data: str, names: str, guard: str | None) -> set[tuple[str, str]]:
    """Only unconditional moves count. Check optional siblings for competing writes."""
    steps = _body(fn)
    if not 2 <= len(steps) <= 32:
        return set()
    required = len(steps)
    if guard and _child(steps[-1], "condition") == guard:
        branch = steps.pop()
        if branch.child_by_field_name("initializer") or branch.child_by_field_name("alternative"):
            return set()
        required -= 1
        steps.extend(_body(branch, "consequence"))
    if len(steps) > 32 or len(steps) % 2 or required % 2:
        return set()
    resolved = []
    for i in range(0, len(steps), 2):
        move = _move(steps[i], steps[i + 1], data, names)
        if not move or move in resolved:
            return set()
        resolved.append(move)
    return set(resolved[: required // 2])


def _fresh(step: Node, typ: str) -> str:
    if step.type != "short_var_declaration" or not re.fullmatch(
        rf"make\({typ}(?:,\s*(?:\w+|len\(\w+\.\w+\))(?:\s*\+\s*\w+)?)?\)", _child(step, "right")
    ):
        return ""
    return _child(step, "left")


def _copied(loop: Node, data: str, row: str) -> str:
    """Every arm must copy the same key and a value from this iteration."""
    if loop.type != "for_statement" or len(body := _body(loop)) != 1:
        return ""
    clause = _items(loop)[0]
    binding = re.fullmatch(rf"(\w+),\s*(\w+) := range {row}\.(\w+)", _text(clause))
    if not binding or len({binding[1], binding[2], data, row, "_"}) != 5:
        return ""
    key, value, field = binding.groups()
    step = body[0]
    copy = rf"{data}\[{key}\]\s*=\s*{value}"
    if step.type == "assignment_statement":
        return field if re.fullmatch(copy, _text(step)) else ""
    cases = _items(step)[2:]
    if (
        step.type != "type_switch_statement"
        or _child(step, "value") != value
        or _child(step, "alias") != value
        or step.child_by_field_name("initializer")
        or sum(c.type == "default_case" for c in cases) != 1
    ):
        return ""
    for case in cases:
        suffix = r"(?:\.\w+\(\))?" if case.type == "type_case" else ""
        if (
            not (children := _items(case))
            or children[-1].type != "statement_list"
            or len(actions := _items(children[-1])) != 1
            or not re.fullmatch(copy + suffix, _text(actions[0]))
        ):
            return ""
    return field


def _group(
    step: Node, recv: str, data: str, typ: str, source: str, fields: Mapping[str, str]
) -> bool:
    if (
        step.type != "if_statement"
        or step.child_by_field_name("initializer")
        or step.child_by_field_name("alternative")
        or not (
            guard := re.fullmatch(
                rf'{recv}\.(\w+) != ""(?: && len\({re.escape(source)}\) > 0)?',
                _child(step, "condition"),
            )
        )
        or fields.get(guard[1]) != "string"
        or len(body := _body(step, "consequence")) != 3
        or not (outer := _fresh(body[0], typ))
        or not outer.isidentifier()
        or outer in (data, recv, "_")
    ):
        return False
    return (
        _child(body[1], "operator") == "="
        and _child(body[1], "left") == f"{outer}[{recv}.{guard[1]}]"
        and _child(body[1], "right") == data
        and _text(body[2]) == f"{data} = {outer}"
    )


def _local(step: Node, data: str) -> bool:
    """Allow unrelated local preparation, without an alias or an exit."""
    return bool(
        step.type == "short_var_declaration"
        and _child(step, "left").isidentifier()
        and re.fullmatch(r"\w+(?:\.\w+)?(?: != nil)?", _child(step, "right"))
        and all(_text(n) != data for n in _nodes(step, "identifier"))
    )


def _input(
    steps: list[Node], recv: str, data: str, typ: str, row: str, writer: _Decl, record: _Decl
) -> bool | None:
    copied = ""
    grouped = False
    pending = iter(steps)
    for step in pending:
        if _local(step, data):
            continue
        if not copied and _fresh(step, typ) == data and (loop := next(pending, None)):
            copied = _copied(loop, data, row)
            if not copied or _fields(record).get(copied) != typ:
                return None
        elif (
            copied
            and not grouped
            and _group(step, recv, data, typ, row + "." + copied, _fields(writer))
        ):
            grouped = True
        else:
            return None
    return grouped if copied else None


def _aliases(record: _Decl, field: str) -> Iterator[str]:
    """An explicit description on this input field may name its role."""
    fields = _fields(record)
    if field not in fields:
        return
    yield field.lower()
    struct = _items(record.node)[0].child_by_field_name("type")
    for member in _items(_items(struct)[0]):
        if _child(member, "name") != field:
            continue
        comment = member.prev_named_sibling
        while (
            comment
            and comment.type == "comment"
            and comment.end_point.row + 1 == member.start_point.row
            and comment.start_point.column == member.start_point.column
        ):
            member, comment = comment, comment.prev_named_sibling
        if (alias := re.match(rf"// {field} is (?:the|an?) ([a-z]+) of ", _text(member))) and alias[
            1
        ] not in {name.lower() for name in fields}:
            yield alias[1]
        return


def _new_record(fn: Node, owner: str) -> bool:
    """A pointer result alone could be nil or point to an unrelated record."""
    body = _body(fn)
    if (
        _child(fn, "parameters") != "()"
        or _child(fn, "result") != "*" + owner
        or len(body) != 1
        or body[0].type != "return_statement"
        or len(parts := _items(body[0])) != 1
        or len(values := _items(parts[0])) != 1
        or _child(values[0], "operator") != "&"
        or not (value := values[0].child_by_field_name("operand"))
    ):
        return False
    return value.type == "composite_literal" and _child(value, "type") == owner


def _parameter_keys(record: _Decl, decls: Mapping[str, _Decl], keys: set[str]) -> dict[str, str]:
    """Tie a shorter key to a typed parameter assigned to one field of this record."""
    fields = _fields(record)
    names = {field.lower() for field in fields}
    wanted: dict[str, str] = {}
    for key in keys:
        words = IDENTIFIER_PART.findall(key)
        if not words or not key.endswith(words[-1]) or len(words[-1]) < 3:
            continue
        word = words[-1].lower()
        if word in names:
            continue
        if word in wanted:
            return {}
        wanted[word] = key
    if not wanted:
        return {}
    found: dict[str, str] = {}
    budget = 8192
    owner = record.row.name
    for name, method in decls.items():
        if not name.startswith(owner + "::"):
            continue
        fn = method.node
        budget -= fn.descendant_count
        if budget < 0:
            return {}
        recv, typ = _receiver(fn)
        params = {
            _child(p, "name"): _child(p, "type")
            for p in _items(fn.child_by_field_name("parameters"))
            if len(p.children_by_field_name("name")) == 1 and _child(p, "name") in wanted
        }
        body = fn.child_by_field_name("body")
        if not params or typ != owner or recv == "_" or not body:
            continue
        uses = Counter(_text(ref) for ref in _nodes(body, "identifier"))
        copy = ""
        for step in _body(fn):
            if (
                step.type not in ("short_var_declaration", "assignment_statement", "if_statement")
                or _rebound(step, recv, copy, *params)
                or any(_nodes(step, "return_statement", "goto_statement"))
            ):
                break
            left, right = _child(step, "left"), _child(step, "right")
            if (
                step.type == "short_var_declaration"
                and left.isidentifier()
                and left != "_"
                and (call := re.fullmatch(rf"{recv}\.(\w+)\(\)", right))
                and (clone := decls.get(owner + "::" + call[1]))
                and _new_record(clone.node, owner)
            ):
                copy = left
                continue
            if _child(step, "operator") != "=" or right not in params:
                continue
            obj, _, field = left.partition(".")
            if obj in (recv, copy) and fields.get(field) == params[right]:
                key = wanted[right]
                letters = iter(field.lower())
                if (
                    uses[right] != 1
                    or not field.lower().startswith(right[0])
                    or not all(c in letters for c in right)
                ):
                    field = ""
                found[key] = field if found.get(key, field) == field else ""
    return found


def _writes(
    steps: list[Node],
    data: str,
    names: str,
    row: str,
    moves: set[tuple[str, str]],
    string_fields: set[str],
    parameter_keys: Mapping[str, str],
) -> Iterator[str]:
    """Stop at the first statement that might replace the map or its keys."""
    seen = set()
    formats: set[str] = set()
    for step in steps:
        if _local(step, data):
            if _child(step, "right") not in string_fields:
                break
            formats.add(_child(step, "left"))
            continue
        optional = step.type == "if_statement"
        if optional:
            if (
                step.child_by_field_name("initializer")
                or step.child_by_field_name("alternative")
                or not re.fullmatch(r'!?\w+(?:\.\w+)?(?: (?:==|!=) "")?', _child(step, "condition"))
                or len(inner := _body(step, "consequence")) != 1
            ):
                break
            step = inner[0]
        if _child(step, "operator") != "=":
            break
        left, right = _child(step, "left"), _child(step, "right")
        if optional and left in formats and right.isidentifier() and right != data:
            continue
        write = re.fullmatch(rf"{data}\[{re.escape(names)}\.(\w+)\((\w+)\)\]", left)
        value = re.fullmatch(rf"{row}\.(\w+)(?:\.\w+\((\w*)\))?", right)
        if not write or not value or write[2] in seen or (write[1], write[2]) not in moves:
            break
        # Do not follow an intervening call that can receive the writer
        # or the map through an argument. Permit a local string format.
        if value[2] and value[2] not in formats:
            break
        seen.add(write[2])
        if optional or value[2]:
            continue
        if write[2].endswith(value[1]) or (
            right == f"{row}.{value[1]}" and parameter_keys.get(write[2]) == value[1]
        ):
            yield value[1]


def _fields_written(
    caller: Node, helper: Node, decls: Mapping[str, _Decl]
) -> Iterator[tuple[str, bool]]:
    recv, owner = _receiver(caller)
    param = re.fullmatch(r"\((\w+) \*?(\w+)\)", _child(caller, "parameters"))
    params = re.fullmatch(
        r"\((\w+) (\w+),\s*(\w+) (\w+)(?:,\s*(\w+) bool)?\)", _child(helper, "parameters")
    )
    name = _child(helper, "name")
    if (
        not recv
        or not (writer := decls.get(owner))
        or not param
        or not (record := decls.get(param[2]))
        or not params
        or _rebound(caller, name)
        or _rebound(caller.child_by_field_name("body"), recv, param[1])
    ):
        return
    steps = _body(caller)
    calls = [
        (i, call)
        for i, step in enumerate(steps)
        if step.type == "expression_statement"
        for call in _items(step)
        if _child(call, "function") == name
    ]
    if len(calls) != 1:
        return
    at, call = calls[0]
    args = _items(call.child_by_field_name("arguments"))
    if (
        len(args) != (3 if params[5] else 2)
        or not (data := _text(args[0])).isidentifier()
        or data in (recv, param[1], "_")
        or not (config := re.fullmatch(rf"{recv}\.(\w+)", _text(args[1])))
        or _fields(writer).get(config[1]) != params[4]
        or (params[5] and not _text(args[2]).isidentifier())
    ):
        return
    grouped = _input(steps[:at], recv, data, params[2], param[1], writer, record)
    if grouped is None or not (moves := _moves(helper, params[1], params[3], params[5])):
        return
    keys = {k for _, k in moves}
    if _rebound(caller, *keys) or _rebound(helper, *keys):
        return
    if len(methods := {m for m, _ in moves}) != 1:
        return
    resolver = decls.get(params[4] + "::" + methods.pop())
    if not resolver or not _resolves(resolver.node):
        return
    string_fields = {f"{recv}.{n}" for n, t in _fields(writer).items() if t == "string"}
    parameter_keys = _parameter_keys(record, decls, keys)
    for field in _writes(
        steps[at + 1 :], data, _text(args[1]), param[1], moves, string_fields, parameter_keys
    ):
        for alias in _aliases(record, field):
            yield alias, grouped


def sites(
    catalog: FileCatalog, sources: Mapping[str, str], digest: Callable[[str], bytes]
) -> dict[bytes, Site | None]:
    """Check each linked package separately. A second matching call rules out the pair."""
    result: dict[bytes, Site | None] = {}
    calls = list(_candidates(catalog))
    if not calls or len(calls) > 32:
        return {}
    packages: dict[str, dict[str, _Decl]] = {}
    budget = 65536
    for link, fmt in calls:
        directory = link.caller.path.rpartition("/")[0]
        if directory not in packages:
            package = {p: s for p, s in sources.items() if p.rpartition("/")[0] == directory}
            packages[directory] = go_loader(
                catalog,
                package,
                variants=go_variants(package),
                builtins=("make", "len", "delete", "string"),
            )()
        decls = packages[directory]
        caller = decls.get(link.caller.qualified.partition("::")[2])
        helper = decls.get(link.target.name)
        if (
            not caller
            or not helper
            or caller.row is not link.caller
            or helper.row is not link.target
        ):
            continue
        budget -= caller.node.descendant_count + helper.node.descendant_count
        if budget < 0:
            return {}
        for field, grouped in _fields_written(caller.node, helper.node, decls):
            key = digest(fmt + ":" + field)
            result[key] = None if key in result else Site(caller.row.path, helper.row.path, grouped)
    return result
