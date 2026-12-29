"""Connect a Rust parser's rejection to the Display arm for the returned error."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import paired_locations, sentences
from loom.file_omissions import parsed_prefix
from loom.file_rust import _code, _steps, ok_value
from loom.file_selection import _locations, _ordered_anchors, _root, _spelling
from loom.file_stage_links import (
    ModuleLoader,
    _conditional,
    _items,
    _Module,
    _parser,
    _text,
    _verified,
    rust_package,
)

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog

_SEPARATORS = {
    "comma": "','",
    "semicolon": "';'",
    "colon": "':'",
    "pipe": "'|'",
    "space": "' '",
    "tab": r"'\t'",
}
_COUNT = (
    r"(?P<article>an? |the )?(?P<number>[1-9][0-9]{0,8})(?P<suffix>st|nd|rd|th)?"
    r"(?: (?:(?P<separator>[a-z]+)[- ](?:separated|delimited) )?(?P<unit>[a-z]+))?"
)
_OUTCOME = r"(?P<outcome>parse[sd]?|works?|succeeds?|accepts?|rejects?|fails?(?: to parse)?)"
_SUBJECT = r"(?:(?:(?:an?|my|our|the) )?(?:generated )?(?P<subject>[a-z]+) )?"
_ENTRY = re.compile(r"(`?)(?:crate::)?([A-Z]\w*::[a-z]\w*)\1 ")
_LIMIT = r"(?:(?:size|count|length) )?(?:limit|bound|cap|guard)"
_CHECK = re.compile(
    rf"(?:{_LIMIT}(?: check| checked| enforced)?|(?:checks?|enforces?) (?:the |this )?{_LIMIT})"
)
_MESSAGE = r"(?:diagnostic|error(?: message)?)"
_FORMAT = re.compile(
    rf"(?:{_MESSAGE} (?:formatter|formatting|formatted)|"
    rf"formats? (?:the |this )?{_MESSAGE})"
)
_COMMAND = re.compile(r"^(?:trace|follow|show(?: me)?|locate|find|identify|point (?:me|us) to) ")
_JOIN = re.compile(r",? (back to|through to|through|into|to|and) ")
_ROLE = re.compile(r"^(?:where (?:is )?)?(?:the |this |that )?(?:(?:code|function|method) that )?")
_DELIMITED = re.compile(
    r"(?:an?|the|my|our) (?P<owner>[a-z]+) (?:starting with|beginning with|with) "
    r"(?:an?|the) (?:(?:lone|single|standalone) )?(?P<token>[a-z]+) "
    r"(?:fails(?: to parse)?|is rejected) (?:when|if|after|as soon as) "
    r"(?:(?:(?:i|we) (?:add|append)|followed by) (?:an?|the) "
    r"(?P<separator>[a-z]+)(?: and another [a-z]+)?|(?:an?|the) (?P<following>[a-z]+) follows)"
)
_REJECT = re.compile(
    r"(?:(?:input|combination|sequence|pair|it) rejected|"
    r"does (?:the )?parser reject (?:the |this |that )?(?:input|combination|sequence|pair|it))"
)
_RENDER = re.compile(
    rf"(?:does (?:the )?{_MESSAGE} get |{_MESSAGE} )"
    r"(?:formatted|written|worded)(?: for the user)?"
)


class _Request(NamedTuple):
    owner: str
    unit: str
    maximum: int | None
    separator: str
    reverse: bool


def _observation(clause: str) -> tuple[str, str, int, str, bool] | None:
    entry = _ENTRY.match(clause)
    if entry:
        clause = clause[entry.end() :]
    if _ordered_anchors(clause):
        return None
    if match := re.fullmatch(
        rf"{_SUBJECT}{_OUTCOME} "
        rf"(?:(?:with|on) |(?P<add>when (?:i|we) (?:add|append|include) ))?{_COUNT}",
        clause.lower(),
    ):
        subject = match["subject"]
        # Adding N items says nothing about the total. Adding the Nth item does.
        if (entry and subject) or (match["add"] and not match["suffix"]):
            return None
    elif not entry and (match := re.fullmatch(rf"{_COUNT} {_OUTCOME}", clause.lower())):
        subject = ""
    else:
        return None
    count = int(match["number"])
    suffix = match["suffix"]
    if suffix or match["article"]:
        ending = {1: "st", 2: "nd", 3: "rd"}.get(count % 10, "th")
        if suffix != ("th" if 11 <= count % 100 <= 13 else ending):
            return None
    separator = match["separator"]
    if separator and separator not in _SEPARATORS:
        return None
    owner = "" if subject in (None, "parser", "it") else _root(subject)
    failed = match["outcome"].startswith(("fail", "reject"))
    return (
        entry[2] if entry else owner,
        _root(match["unit"] or ""),
        count,
        _SEPARATORS.get(separator, ""),
        failed,
    )


def _request(query: str) -> _Request | None:
    if (pair := paired_locations(query)) and (match := _DELIMITED.fullmatch(pair.report.lower())):
        left, right = (_ROLE.sub("", part.lower()) for part in (pair.first, pair.second))
        reverse = bool(_RENDER.fullmatch(left) and _REJECT.fullmatch(right))
        separator = _SEPARATORS.get(match["separator"] or match["following"])
        if not separator or not (reverse or _REJECT.fullmatch(left) and _RENDER.fullmatch(right)):
            return None
        return _Request(_root(match["owner"]), _root(match["token"]), None, separator, reverse)
    parts = sentences(query)
    if len(parts) < 2:
        return None
    requests = [
        p
        for p in parts
        if _COMMAND.match(p.action.lower()) or p.action.lower().startswith("where ")
    ]
    if len(requests) != 1 or any(p.asked and p is not requests[0] for p in parts):
        return None
    report = " and ".join(p.text for p in parts if p is not requests[0])
    if not re.search(r"\bpars(?:e[rsd]?|ing)\b|::", report, re.I):
        return None
    observations = re.split(r",? (?:but|yet|and|whereas|while) ", report, flags=re.I)
    if len(observations) != 2:
        return None
    owners, units, separators = set(), set(), set()
    counts = {}
    for clause in observations:
        if not (observed := _observation(clause)):
            return None
        owner, unit, count, separator, failed = observed
        if owner:
            owners.add(owner)
        if unit:
            units.add(unit)
        if separator:
            separators.add(separator)
        counts[failed] = count
    if (
        len(owners) > 1
        or len(units) != 1
        or len(separators) > 1
        or len(counts) != 2
        or counts[True] != counts[False] + 1
    ):
        return None

    if _ordered_anchors(requests[0].action):
        return None
    action = _COMMAND.sub("", requests[0].action.lower()).removeprefix("from ")
    stages = _JOIN.split(action.removeprefix("both "))
    if len(stages) != 3:
        return None
    a, link, b = stages
    if action.startswith("both ") and link != "and":
        return None
    left, right = (_ROLE.sub("", s) for s in (a, b))
    reverse = bool(_FORMAT.fullmatch(left) and _CHECK.fullmatch(right))
    if not reverse and (
        link == "back to" or not _CHECK.fullmatch(left) or not _FORMAT.fullmatch(right)
    ):
        return None
    return _Request(
        next(iter(owners), ""), units.pop(), counts[False], next(iter(separators), ""), reverse
    )


def _parsers(catalog: FileCatalog) -> list[tuple[str, str]]:
    rows = catalog._owners.get("from_str", ())
    if "fmt" not in catalog._owners or len(rows) > 32:
        return []
    return [
        (match[1], match[2])
        for row in rows
        if row.tier == "treesitter"
        and row.kind == "function"
        and (match := re.fullmatch(r"crate::(\w+)::(\w+)::from_str", row.qualified))
    ]


def _declared_entry(catalog: FileCatalog, key: str) -> bool:
    """Resolve both parts of an associated method before reading any source."""
    owner = key.partition("::")[0]
    types = catalog._owners.get(owner, ())
    methods = catalog._matches(key.replace("::", "."))
    return (
        len(types) == len(methods) == 1
        and types[0].tier == methods[0].tier == "treesitter"
        and types[0].kind == "struct"
        and types[0].qualified == "crate::" + owner
        and methods[0].kind == "function"
        and methods[0].qualified == "crate::" + key
    )


def can_diagnose(catalog: FileCatalog, query: str) -> bool:
    if not rust_package(catalog) or not (request := _request(query)):
        return False
    if "::" in request.owner:
        receiver = request.owner.partition("::")[0]
        return (
            any(owner == receiver for _, owner in _parsers(catalog))
            and _declared_entry(catalog, request.owner)
            and _parser() is not None
        )
    for _, owner in _parsers(catalog):
        names = _spelling(owner)
        # A partial name only admits the read. Its expansion needs evidence on the type.
        if (
            not request.owner
            or request.owner == _root(owner)
            or names
            and request.owner == names[-1]
            or len(names) > 1
            and request.owner.startswith(names[-1])
        ):
            return _parser() is not None
    return False


def diagnostic_paths(
    query: str, sites: Mapping[bytes, tuple[str, str] | None], digest: Callable[[str], bytes]
) -> tuple[str, ...]:
    if not sites or not (request := _request(query)):
        return ()
    owner, unit, maximum, separator, reverse = request
    pair = sites.get(digest(f"{owner} {unit} {maximum} {separator}"))
    if not pair:
        return ()
    return _locations(query, pair[::-1] if reverse else pair)


class _Failure(NamedTuple):
    field: str
    enum: str
    variant: str
    payload: bool = False


class _Boundary(NamedTuple):
    maximum: int | None
    failure: _Failure
    separator: str


def _trait(method: Node) -> str:
    impl = method.parent.parent if method.parent else None
    return _text(impl.child_by_field_name("trait")) if impl else ""


def _plain_argument(method: Node, value_type: str) -> str:
    # Removing all whitespace would turn a modifier and a binding
    # into a different identifier, e.g. "mut raw" into "mutraw".
    params = _steps(method.child_by_field_name("parameters"))
    if len(params) != 1 or params[0].type != "parameter":
        return ""
    pattern = params[0].child_by_field_name("pattern")
    if (
        not pattern
        or pattern.type != "identifier"
        or _code(params[0].child_by_field_name("type")) != value_type
        or len(_steps(params[0])) != 2
    ):
        return ""
    return _text(pattern)


def _failure(mod: _Module, error: str, guard: Node, *, token: str = "") -> _Failure | None:
    """The returned constructor must place the variant in the field read by Display."""
    body = _steps(guard.child_by_field_name("consequence"))
    if (
        len(body) != 1
        or body[0].type != "return_expression"
        or (not token and guard.child_by_field_name("alternative"))
    ):
        return None
    raised = re.fullmatch(
        rf"returnErr\({error}::(\w+)\((\w+)::(\w+)(?:\((\w+)\))?\)\)", _code(body[0])
    )
    if (
        not raised
        or (raised[4] and raised[4] != token)
        or not (constructor := mod.functions.get(f"{error}::{raised[1]}"))
    ):
        return None
    enum, variant = raised[2], raised[3]
    declaration = mod.structs.get(error)
    if (
        not declaration
        or _trait(constructor)
        or _code(constructor.child_by_field_name("return_type")) not in ("Self", error)
        or not (argument := _plain_argument(constructor, enum))
    ):
        return None
    fields = _steps(declaration.child_by_field_name("body"))
    if len(fields) != 1 or _text(fields[0].child_by_field_name("type")) != enum:
        return None
    name = _text(fields[0].child_by_field_name("name"))
    steps = _steps(constructor.child_by_field_name("body"))
    if (
        len(steps) != 1
        or steps[0].type != "struct_expression"
        or _text(steps[0].child_by_field_name("name")) not in ("Self", error)
    ):
        return None
    values = _steps(steps[0].child_by_field_name("body"))
    if len(values) != 1:
        return None
    assignment = _code(values[0])
    if assignment == f"{name}:{argument}" or assignment == name == argument:
        return _Failure(name, enum, variant, bool(raised[4]))
    return None


def _writes(value: Node | None, sink: str, binding: str = "") -> bool:
    if value and value.type == "block":
        steps = _steps(value)
        value = steps[0] if len(steps) == 1 else None
    if binding:
        if not value or value.type != "macro_invocation":
            return False
        message = re.fullmatch(
            rf'write!\(\s*{sink}\s*,\s*"([^"{{}}]*\{{\}}[^"{{}}]*)"\s*,\s*{binding}\s*,?\s*\)',
            _text(value),
        )
        return bool(message and "\\" not in message[1] and any(ch.isalpha() for ch in message[1]))
    if (
        not value
        or value.type != "call_expression"
        or _code(value.child_by_field_name("function")) != sink + ".write_str"
    ):
        return False
    args = _steps(value.child_by_field_name("arguments"))
    if len(args) != 1 or args[0].type != "string_literal":
        return False
    text = _text(args[0])[1:-1]
    # Neither a control escape nor a line continuation proves output.
    return "\\" not in text and bool(text.strip())


def _diagnostic_method(
    catalog: FileCatalog, root: _Module, mod: _Module, owner: str
) -> Node | None:
    """Display and Debug share a qualified name. Match each span to its own trait."""
    qualified = f"crate::{mod.path[4:-3]}::{owner}::fmt"
    rows = [d for d in catalog._owners.get("fmt", ()) if d.qualified == qualified]
    if not 1 <= len(rows) <= 2:
        return None
    plain = set(_items(mod.root))
    display = mod.imports.get("Display", "")
    namespace = display.partition("::")[0]
    bindings = {namespace, "Display", "Debug", "fmt", owner}
    # A self import binds the last component of the path.
    imported = mod.imports.get("self", "")
    local_name = imported.removesuffix("::").rpartition("::")[2]
    if (
        not display
        or namespace in mod.imports
        or (imported != display and local_name in bindings)
        or namespace in root.imports
        or root.imports.get("self", "").endswith(f"::{namespace}::")
        or _shadowed(root.root, {namespace}, imports=set(_items(root.root)))
        or mod.imports.get("fmt", namespace + "::") != namespace + "::"
        or _shadowed(mod.root, bindings, imports=plain)
    ):
        return None
    methods: dict[str, Node] = {}
    for impl in mod.root.named_children:
        if impl.type != "impl_item":
            continue
        receiver = _text(impl.child_by_field_name("type"))
        body = impl.child_by_field_name("body")
        if not body or receiver.removeprefix("r#") != owner:
            continue
        for fn in body.named_children:
            if fn.type != "function_item":
                continue
            name = _text(fn.child_by_field_name("name"))
            if name.removeprefix("r#") != "fmt":
                continue
            matching = [i for i, row in enumerate(rows) if _verified(fn, row, mod.path)]
            trait = _trait(fn)
            if (
                receiver != owner
                or impl not in plain
                or _conditional(body)
                or not (block := fn.child_by_field_name("body"))
                or _conditional(block)
                or fn not in _items(body)
                or trait not in ("Display", "Debug")
                or trait in methods
                or mod.imports.get(trait) != display
                or len(matching) > 1
                or (trait == "Display" and not matching)
            ):
                return None
            # Only Display renders the diagnostic. A separate Debug body
            # need not be indexed, but every listed span must be verified.
            if any(
                (other.start_point.row, other.end_point.row)
                == (fn.start_point.row, fn.end_point.row)
                for other in methods.values()
            ):
                return None
            if matching:
                rows.pop(matching[0])
            methods[trait] = fn
    return None if rows else methods.get("Display")


def display_method(mod: _Module, owner: str) -> tuple[str, list[Node]] | None:
    return _formatter(mod, mod.functions.get(owner + "::fmt"))


def _formatter(mod: _Module, method: Node | None) -> tuple[str, list[Node]] | None:
    if (
        not method
        or _trait(method) != "Display"
        or mod.imports.get("Display") not in ("core::fmt::", "std::fmt::")
        or not (
            mod.imports.get("self") == mod.imports["Display"]
            or mod.imports.get("fmt") == mod.imports["Display"].removesuffix("fmt::")
        )
        or _code(method.child_by_field_name("return_type")) != "fmt::Result"
        or not (
            params := re.fullmatch(
                r"\(\s*&\s*self\s*,\s*(\w+)\s*:\s*&\s*mut\s+fmt\s*::\s*Formatter(?:\s*<\s*'_\s*>)?\s*\)",
                _text(method.child_by_field_name("parameters")),
            )
        )
    ):
        return None
    return params[1], _steps(method.child_by_field_name("body"))


def _formats(
    catalog: FileCatalog, root: _Module, mod: _Module, error: str, failure: _Failure
) -> bool:
    field, enum, variant, payload = failure
    if variant not in mod.types.get(enum, set()) or not (
        display := _formatter(mod, _diagnostic_method(catalog, root, mod, error))
    ):
        return False
    sink, steps = display
    if (
        len(steps) != 1
        or steps[0].type != "match_expression"
        or _code(steps[0].child_by_field_name("value")).removeprefix("&") != "self." + field
    ):
        return False
    found = False
    for arm in _steps(steps[0].child_by_field_name("body")):
        if any(child.type == "attribute_item" for child in arm.named_children):
            return False
        node = arm.child_by_field_name("pattern")
        if not node or node.child_by_field_name("condition"):
            return False
        pattern = _code(node)
        # A wildcard, binding, conditional arm or alternation can consume the error first.
        if not re.fullmatch(rf"{enum}::\w+(?:\([\w,]+\))?", pattern):
            return False
        if pattern.partition("(")[0] == f"{enum}::{variant}":
            binding = ""
            if payload:
                bound = re.fullmatch(
                    rf"{enum}\s*::\s*{variant}\s*\(\s*([a-z]\w*)\s*\)", _text(node)
                )
                if not bound or bound[1] == sink or _shadowed(mod.root, {bound[1]}):
                    return False
                binding = bound[1]
            elif "(" in pattern:
                return False
            if found or not _writes(arm.child_by_field_name("value"), sink, binding):
                return False
            found = True
    return found


def _maximum(guard: Node, earlier: list[Node], counter: str, *, recursive: bool) -> int:
    """Normalize either operand order to the first count rejected by an upper bound."""
    cond = guard.child_by_field_name("condition")
    if not cond or cond.type != "binary_expression":
        return 0
    left = _code(cond.child_by_field_name("left"))
    right = _code(cond.child_by_field_name("right"))
    op = _text(cond.child_by_field_name("operator"))
    if right in (counter, counter + "+1"):
        left, right = right, left
        op = {"<": ">", "<=": ">=", "==": "=="}.get(op, "")
    if left not in (counter, counter + "+1") or not (op in (">", ">=") or recursive and op == "=="):
        return 0
    if right.isidentifier():
        constants = [
            n
            for n in earlier
            if n.type == "const_item"
            and _text(n.child_by_field_name("name")) == right
            and _text(n.child_by_field_name("type")) == "usize"
        ]
        if len(constants) != 1:
            return 0
        right = _code(constants[0].child_by_field_name("value"))
    if not re.fullmatch(r"[1-9][0-9]{0,8}(?:usize)?", right):
        return 0
    first = int(right.removesuffix("usize")) + (op == ">") - (left != counter)
    # The recursive guard runs only if another element remains. Its index starts at zero.
    return first + 1 if recursive else first - 1


def _tried(step: Node) -> str:
    if step.type == "let_declaration" and (rhs := step.child_by_field_name("value")):
        step = rhs
    return _code(step) if step.type == "try_expression" else ""


class _Split(NamedTuple):
    item: str
    tail: str
    separator: str = ""
    consumed: bool = False
    reader: Node | None = None


def _character(call: Node | None, method: str) -> str:
    """Keep the actual literal, including whitespace."""
    if (
        not call
        or call.type != "call_expression"
        or _code(call.child_by_field_name("function")) != method
    ):
        return ""
    args = _steps(call.child_by_field_name("arguments"))
    return _text(args[0]) if len(args) == 1 and args[0].type == "char_literal" else ""


def _separator(source: str, value: Node | None, method: str) -> str:
    """At end of input, split_once must yield an empty tail and find the input length."""
    if (
        not value
        or value.type != "call_expression"
        or not (call := value.child_by_field_name("function"))
    ):
        return ""
    args = _steps(value.child_by_field_name("arguments"))
    if _text(call.child_by_field_name("field")) != "unwrap_or" or len(args) != 1:
        return ""
    if method == "split_once":
        if not re.fullmatch(rf'\(\s*{source}\s*,\s*""\s*\)', _text(args[0])):
            return ""
    elif _code(args[0]) != source + ".len()":
        return ""
    return _character(call.child_by_field_name("value"), f"{source}.{method}")


def _reader_split(reader: Node, element: str, split: _Split) -> _Split | None:
    """A tuple type alone permits a reader that consumes the entire input."""
    arg = re.fullmatch(r"\((\w+):&str\)", _code(reader.child_by_field_name("parameters")))
    if not arg or reader.end_byte - reader.start_byte > 8192:
        return None
    source = arg[1]
    steps = _steps(reader.child_by_field_name("body"))
    if len(steps) != 2:
        return split if parsed_prefix(reader, source, element) else None
    binding, result = steps
    if binding.type != "let_declaration" or not (value := ok_value(result)):
        return None
    pattern = _code(binding.child_by_field_name("pattern"))
    read = binding.child_by_field_name("value")
    if pair := re.fullmatch(r"\((\w+),(\w+)\)", pattern):
        separator = _separator(source, read, "split_once")
        if separator and _code(value) == f"({pair[1]}.to_owned(),{pair[2]})":
            return split._replace(separator=separator, consumed=True)
    elif (
        pattern.isidentifier()
        and (separator := _separator(source, read, "find"))
        and _code(value) == f"({source}[..{pattern}].to_owned(),&{source}[{pattern}..])"
    ):
        return split._replace(separator=separator)
    return None


def _split(step: Node, source: str, element: str, mod: _Module) -> _Split | None:
    """Bind the next item and unconsumed tail to a split or a typed parser call."""
    if step.type != "let_declaration" or not (value := step.child_by_field_name("value")):
        return None
    pair = re.fullmatch(r"\((\w+),(?:\w+,)?(\w+)\)", _code(step.child_by_field_name("pattern")))
    if not pair or pair[1] == pair[2]:
        return None
    split = _Split(pair[1], pair[2])
    if value.type == "call_expression":
        if separator := _separator(source, value, "split_once"):
            return split._replace(separator=separator, consumed=True)
        return None
    if value.type == "match_expression":
        arms = _steps(value.child_by_field_name("body"))
        if len(arms) != 2 or not re.fullmatch(r"Ok\((\w+)\)=>\1,?", _code(arms[0])):
            return None
        failure = _steps(arms[1].child_by_field_name("value"))
        if not failure or not _code(failure[-1]).startswith("returnErr("):
            return None
        call = _code(value.child_by_field_name("value"))
    else:
        call = _tried(step).removesuffix("?")
    if (
        (read := re.fullmatch(rf"(\w+)\({source}\)", call))
        and (helper := mod.functions.get(read[1]))
        and re.fullmatch(
            rf"Result<\({element}(?:,\w+)?,&str\),\w+>",
            _code(helper.child_by_field_name("return_type")),
        )
    ):
        return split._replace(reader=helper)
    return None


def _stored(steps: list[Node], target: str, item: str, count: str, *, indexed: bool) -> bool:
    """Each success path must write one parsed item to the output."""
    if len(steps) != 1:
        return False
    write = _code(steps[0])
    if indexed:
        return write == f"unsafe{{{target}.as_mut_ptr().add({count}).write({item})}}"
    return bool(re.fullmatch(rf"{target}\.push\({item}(?:\.to_owned\(\))?\)", write))


def _advance(steps: list[Node], split: _Split) -> str:
    """Remove one retained separator, or leave a tail from split_once unchanged."""
    if split.consumed:
        return "" if steps else split.separator
    tail = split.tail
    if (
        len(steps) != 1
        or steps[0].type != "let_declaration"
        or _text(steps[0].child_by_field_name("pattern")) != tail
        or not (branch := steps[0].child_by_field_name("value"))
        or branch.type != "if_expression"
        or not (condition := branch.child_by_field_name("condition"))
        or _code(condition.child_by_field_name("pattern")) != f"Some({tail})"
        or not (
            separator := _character(condition.child_by_field_name("value"), f"{tail}.strip_prefix")
        )
        or split.separator not in ("", separator)
    ):
        return ""
    success = _steps(branch.child_by_field_name("consequence"))
    other = _steps(branch.child_by_field_name("alternative"))
    failure = _steps(other[0]) if len(other) == 1 else []
    if len(success) != 1 or not failure or not _code(failure[-1]).startswith("returnErr("):
        return ""
    if _text(success[0]) == tail:
        return separator
    trim = _character(success[0], f"{tail}.trim_start_matches")
    return separator if trim == "' '" and separator != trim else ""


class _FirstItem(NamedTuple):
    split: _Split
    target: str
    counter: str
    steps: list[Node]
    base: int


def first_item(fn: Node, ty: str, error: str, mod: _Module, *, indexed: bool) -> _FirstItem | None:
    """Verify the stored value when one item consumes the input."""
    params = re.fullmatch(
        rf"\((\w+):&str,(\w+):&mut{ty},(\w+):usize\)",
        _code(fn.child_by_field_name("parameters")),
    )
    if not params or _code(fn.child_by_field_name("return_type")) != f"Result<usize,{error}>":
        return None
    source, target, count = params.groups()
    name = _text(fn.child_by_field_name("name"))
    steps = _steps(fn.child_by_field_name("body"))
    branches = [i for i, step in enumerate(steps) if step.type == "if_expression"]
    if not branches or not (split := _split(steps[0], source, ty[4:-1], mod)):
        return None
    item, tail = split.item, split.tail
    base = branches[0]
    # An extra result between the item and tail can shadow the counter too.
    bindings = _code(steps[0].child_by_field_name("pattern"))[1:-1].split(",")
    if len({name, target, count, *bindings}) != 3 + len(bindings):
        return None
    base_case = steps[base]
    success = _steps(base_case.child_by_field_name("consequence"))
    prefix = steps[1:base]
    if indexed:
        # A raw write needs storage first and a matching length in the caller.
        if (
            prefix
            or len(success) != 3
            or not re.fullmatch(
                rf"{target}\.reserve(?:_exact)?\({count}\+1\)", _code(success.pop(0))
            )
        ):
            return None
    if (
        base_case.child_by_field_name("alternative")
        or _code(base_case.child_by_field_name("condition")) != f"{tail}.is_empty()"
        or not success
        or _code(success[-1]) != f"returnOk({count}+1)"
        or not _stored(prefix + success[:-1], target, item, count, indexed=indexed)
    ):
        return None
    return _FirstItem(split, target, count, steps, base)


def _recursive(fn: Node, ty: str, error: str, mod: _Module, *, indexed: bool) -> _Boundary | None:
    """Require a zero-based counter, a terminal success and the next call with one more."""
    if not (first := first_item(fn, ty, error, mod, indexed=indexed)):
        return None
    split, target, count, steps, base = first
    if split.reader:
        if not (parsed := _reader_split(split.reader, ty[4:-1], split)):
            return None
        split = parsed
    guards = [i for i, step in enumerate(steps) if i > base and step.type == "if_expression"]
    if len(guards) != 1 or (guard := guards[0]) + 2 >= len(steps):
        return None
    name = _text(fn.child_by_field_name("name"))
    item, tail = split.item, split.tail
    prefix = steps[1:base]
    between = [s for s in steps[base + 1 : guard] if s.type != "const_item"]
    if not (separator := _advance(between, split)):
        return None
    next_call = steps[guard + 1]
    length = _text(next_call.child_by_field_name("pattern"))
    if (
        _tried(next_call) != f"{name}({tail},{target},{count}+1)?"
        or not length.isidentifier()
        or indexed
        and length in (target, count, item)
        or _code(ok_value(steps[-1])) != length
        or not _stored(prefix + steps[guard + 2 : -1], target, item, count, indexed=indexed)
        or (maximum := _maximum(steps[guard], steps[:guard], count, recursive=True)) <= 0
        or not (failure := _failure(mod, error, steps[guard]))
    ):
        return None
    return _Boundary(maximum, failure, separator)


def _collection(owner: str, decl: Node, result: Node) -> tuple[str, str] | None:
    literal = ok_value(result)
    if (
        not literal
        or literal.type != "struct_expression"
        or _text(literal.child_by_field_name("name")) not in (owner, "Self")
    ):
        return None
    values = _steps(literal.child_by_field_name("body"))
    fields = _steps(decl.child_by_field_name("body"))
    if len(values) != 1 or len(fields) != 1 or values[0].type != "shorthand_field_initializer":
        return None
    name = _text(values[0])
    ty = _code(fields[0].child_by_field_name("type"))
    if _text(fields[0].child_by_field_name("name")) != name or not re.fullmatch(r"Vec<\w+>", ty):
        return None
    return name, ty


def from_str_input(fn: Node, mod: _Module) -> tuple[str, str] | None:
    if (
        _trait(fn) != "FromStr"
        or mod.imports.get("FromStr") not in ("core::str::", "std::str::")
        or _code(fn.child_by_field_name("return_type")) != "Result<Self,Self::Err>"
        or not (argument := _plain_argument(fn, "&str"))
    ):
        return None
    items = _steps(fn.parent)
    if len(items) != 2 or not (associated := re.fullmatch(r"typeErr=(\w+);", _code(items[0]))):
        return None
    return argument, associated[1]


def _some_bindings(condition: Node, names: tuple[str, ...]) -> bool:
    """A reference, wildcard or item path is not a fresh binding."""
    pattern = condition.child_by_field_name("pattern")
    if not pattern or pattern.type != "tuple_struct_pattern":
        return False
    items = _steps(pattern)
    if len(items) != 2 or _text(items[0]) != "Some":
        return False
    values = _steps(items[1]) if items[1].type == "tuple_pattern" else items[1:]
    return len(values) == len(names) and all(
        v.type == "identifier" and _text(v) == name and name != "_"
        for v, name in zip(values, names, strict=True)
    )


def _reads_token(reader: Node, mod: _Module) -> bool:
    """Each successful branch returns the consumed character and its unmodified suffix."""
    if (
        reader.end_byte - reader.start_byte > 2048
        or _code(reader.child_by_field_name("return_type")) != "Option<(char,&str)>"
        or not (argument := _plain_argument(reader, "&str"))
    ):
        return False
    scope = reader.child_by_field_name("body")
    if not scope:
        return False
    suffixes: set[str] = set()
    body = _steps(scope)
    while len(body) == 1 and body[0].type == "if_expression":
        branch = body[0]
        condition = branch.child_by_field_name("condition")
        if not condition or condition.type != "let_condition":
            return False
        match = re.fullmatch(
            rf"letSome\((\w+)\)={argument}\.strip_prefix\(('[^']')\)",
            _code(condition),
        )
        if (
            not match
            or not _some_bindings(condition, (match[1],))
            or _code(branch.child_by_field_name("consequence"))
            != (f"{{Some(({match[2]},{match[1]}))}}")
        ):
            return False
        suffixes.add(match[1])
        body = _steps(branch.child_by_field_name("alternative"))
        if len(body) == 1 and _code(body[0]) == "{None}":
            # A pattern named by a constant tests only that suffix.
            return not (_shadowed(scope, suffixes) or _shadowed(mod.root, suffixes))
    return False


def _trim(steps: list[Node], source: str) -> str:
    if (
        steps
        and steps[0].type == "let_declaration"
        and not steps[0].child_by_field_name("alternative")
    ):
        name = _text(steps[0].child_by_field_name("pattern"))
        value = steps[0].child_by_field_name("value")
        if name.isidentifier() and _character(value, source + ".trim_start_matches") == "' '":
            steps.pop(0)
            return name
    return source


def _shadowed(scope: Node, names: set[str], *, imports: set[Node] | None = None) -> bool:
    """Conditional imports and block items can bind names absent from the module index."""
    for item in scope.named_children:
        # A macro expansion at item scope can introduce a new binding.
        if item.type == "macro_invocation" or (
            item.type == "expression_statement"
            and any(v.type == "macro_invocation" for v in item.named_children)
        ):
            return True
        if any(
            _text(item.child_by_field_name(field)).removeprefix("r#") in names
            for field in ("name", "alias")
        ):
            return True
        if item.type == "use_declaration" and not (imports and item in imports):
            pending = [item]
            while pending:
                node = pending.pop()
                if node.type == "use_wildcard" or (
                    node.type == "identifier" and _text(node).removeprefix("r#") in names
                ):
                    return True
                pending.extend(node.named_children)
    return False


def _accepts_token(branch: Node, owner: str) -> bool:
    steps = _steps(branch.child_by_field_name("consequence"))
    if len(steps) != 1 or steps[0].type != "return_expression":
        return False
    returned = _steps(steps[0])
    return bool(
        len(returned) == 1
        and (value := ok_value(returned[0]))
        and value.type == "scoped_identifier"
        and _text(value.child_by_field_name("path")) in ("Self", owner)
    )


def _delimited(fn: Node, mod: _Module, owner: str) -> tuple[str, str, _Boundary] | None:
    """The token works alone. A separator alone suffices to reject any continuation."""
    if not (signature := from_str_input(fn, mod)):
        return None
    source, error = signature
    scope = fn.child_by_field_name("body")
    steps = _steps(scope)
    source = _trim(steps, source)
    if (
        not scope
        or not steps
        or steps[0].type != "if_expression"
        or not (condition := steps[0].child_by_field_name("condition"))
        or condition.type != "let_condition"
    ):
        return None
    matched = re.fullmatch(
        rf"letSome\(\(([a-z]\w*),([a-z]\w*)\)\)=(\w+)\({source}\)",
        _code(condition),
    )
    if not matched:
        return None
    token, tail, name = matched.groups()
    if (
        token == tail
        or not _some_bindings(condition, (token, tail))
        or name in (source, signature[0])
        or name in mod.imports
        or not (reader := mod.functions.get(name))
        or not _reads_token(reader, mod)
    ):
        return None
    branch = steps[0].child_by_field_name("consequence")
    body = _steps(branch)
    rest = _trim(body, tail)
    if (
        not branch
        or rest == token
        or not body
        or body[0].type != "if_expression"
        or _code(body[0].child_by_field_name("condition")) != rest + ".is_empty()"
        or not _accepts_token(body[0], owner)
    ):
        return None
    branches = _steps(body[0].child_by_field_name("alternative")) or body[1:]
    if not branches or branches[0].type != "if_expression":
        return None
    guard = branches[0]
    separator = _character(guard.child_by_field_name("condition"), rest + ".starts_with")
    words = _spelling(name)
    if (
        separator not in _SEPARATORS.values()
        or separator == "' '"
        or not words
        or not (failure := _failure(mod, error, guard, token=token))
        or words[-1] not in _spelling(failure.variant)
    ):
        return None
    prelude = {"Option", "Some", "None", "Result", "Ok", "Err"}
    protected = prelude | {owner, error, failure.enum}
    if (
        _shadowed(mod.root, prelude | {token, tail})
        or _shadowed(scope, protected | {name, token, tail, signature[0], source})
        or _shadowed(branch, protected | {token, tail, rest})
    ):
        return None
    return words[-1], error, _Boundary(None, failure, separator)


def _checked(fn: Node, mod: _Module, owner: str, decl: Node) -> tuple[str, str, _Boundary] | None:
    if not (signature := from_str_input(fn, mod)):
        return None
    source, error = signature
    steps = _steps(fn.child_by_field_name("body"))
    if not steps or not (collection := _collection(owner, decl, steps.pop())):
        return None
    field, ty = collection
    if not steps or source == field:
        return None
    if steps[-1].type == "if_expression":
        guard = steps.pop()
        bindings = [s for s in steps if s.type != "const_item"]
        if (
            len(bindings) != 1
            or bindings[0].type != "let_declaration"
            or _text(bindings[0].child_by_field_name("pattern")) != field
            or not (
                read := re.fullmatch(
                    rf"{source}\s*\.\s*(?:(?:lines|split_whitespace)\(\s*\)|"
                    r"split\(\s*('(?:[^']|\\t)')\s*\))"
                    rf"(?:\s*\.\s*map\(\s*\w+::\w+\s*\))?\s*\.\s*collect(?:::(?:<{ty}>|<Vec<_>>))?\(\s*\)",
                    _text(bindings[0].child_by_field_name("value")),
                )
            )
            or (maximum := _maximum(guard, steps, field + ".len()", recursive=False)) <= 0
            or not (failure := _failure(mod, error, guard))
        ):
            return None
        return field, error, _Boundary(maximum, failure, read[1] or "")
    if call := collection_call(steps, source, field, mod):
        helper, indexed = call
        if checked := _recursive(helper, ty, error, mod, indexed=indexed):
            return field, error, checked
    return None


def collection_call(
    steps: list[Node], source: str, field: str, mod: _Module
) -> tuple[Node, bool] | None:
    """The callee receives the original input, the returned vector and an initial zero."""
    indexed = steps[-1].type == "unsafe_block"
    if indexed:
        length = _text(steps[-2].child_by_field_name("pattern")) if len(steps) > 1 else ""
        if (
            not length.isidentifier()
            or _code(steps.pop()) != f"unsafe{{{field}.set_len({length})}}"
        ):
            return None
    step = steps.pop()
    call = re.fullmatch(rf"(\w+)\({source},&mut{field},(\w+)\)\?", _tried(step))
    if (
        not call
        or call[1] in mod.imports
        or call[1] in (source, field, call[2])
        or _text(step.child_by_field_name("pattern")) == field
        or not (helper := mod.functions.get(call[1]))
        or helper.end_byte - helper.start_byte > 8192
    ):
        return None
    # Trimming and a special case may precede collection. Neither can replace the output.
    if steps and re.fullmatch(
        rf"let{source}={source}\.trim(?:_start)?(?:_matches)?\((?:'[^']?')?\);", _code(steps[0])
    ):
        steps.pop(0)
    if steps and steps[0].type == "if_expression":
        branch = steps.pop(0)
        if branch.child_by_field_name("alternative") or not re.fullmatch(
            rf"letSome\([\w,()]+\)=\w+\({source}\)", _code(branch.child_by_field_name("condition"))
        ):
            return None
    needed = [f"letmut{field}=Vec::new();"]
    if call[2] != "0":
        if call[2] in (source, field) or not call[2].isidentifier():
            return None
        needed.append(f"let{call[2]}=0;")
    if sorted(map(_code, steps)) != sorted(needed):
        return None
    return helper, indexed


def _subjects(owner: str, decl: Node) -> set[str]:
    """Only the type's own leading documentation can expand an abbreviated name."""
    words = _spelling(owner)
    names = {"", _root(owner)}
    if not words:
        return names
    names.add(words[-1])
    if len(words) < 2:
        return names
    node = decl.prev_named_sibling
    first = ""
    while node and (node.type == "attribute_item" or node.child_by_field_name("outer")):
        if node.type == "line_comment":
            first = _text(node.child_by_field_name("doc"))
        node = node.prev_named_sibling
    for previous, expanded in re.findall(rf"\b([a-z]+) +({words[-1]}[a-z]+)\b", first.lower()):
        if _root(previous) == words[-2]:
            names.add(_root(expanded))
    return names


def _entrypoints(
    catalog: FileCatalog, root: _Module, mod: _Module, module: str, owner: str, error: str
) -> set[str]:
    """A public method must pass its argument unchanged to the checked FromStr."""
    decl = root.structs.get(owner)
    if (
        not decl
        or _text(decl.named_children[0]) != "pub"
        or mod.imports.get(owner) != "crate::"
        or root.imports.get(error) != f"crate::{module}::"
        or root.imports.get("FromStr") != mod.imports.get("FromStr")
    ):
        return set()
    # An inherent method, including one on an alias, can shadow the trait method.
    allowed = {
        f"crate::{module}::{ty}::from_str" for ty in root.types if mod.imports.get(ty) == "crate::"
    }
    if any(row.qualified not in allowed for row in catalog._owners["from_str"]):
        return set()
    names = set()
    for key, fn in root.functions.items():
        if (
            key.startswith(owner + "::")
            and fn.end_byte - fn.start_byte <= 1024
            and not _trait(fn)
            and re.fullmatch(
                rf"pubfn\w+\((\w+):&str\)->Result<(?:Self|{owner}),{error}>"
                rf"\{{(?:Self|{owner})::from_str\(\1\)\}}",
                _code(fn),
            )
            and _declared_entry(catalog, key)
        ):
            names.add(key)
    return names


def _rendered(
    catalog: FileCatalog,
    root: _Module,
    mod: _Module,
    module: str,
    error: str,
    failure: _Failure,
    load: ModuleLoader,
) -> tuple[str, str] | None:
    target = re.fullmatch(r"crate::(\w+)::", mod.imports.get(failure.enum, ""))
    if (
        not target
        or target[1] not in root.children
        or target[1] == module
        or not (other := load(target[1]))
        or other.imports.get(error) != f"crate::{module}::"
        or not _formats(catalog, root, other, error, failure)
    ):
        return None
    if failure.payload:
        if any(
            _shadowed(scope.root, {"write"})
            or any(
                node.type == "attribute_item" and "macro_use" in _text(node)
                for node in scope.root.named_children
            )
            for scope in (root, other)
        ):
            return None
        if not any(
            _code(v) == failure.variant + "(char)"
            for item in other.root.named_children
            if item.type == "enum_item" and _text(item.child_by_field_name("name")) == failure.enum
            for v in _steps(item.child_by_field_name("body"))
        ):
            return None
    return mod.path, other.path


def diagnostic_sites(
    catalog: FileCatalog, load: ModuleLoader | None, digest: Callable[[str], bytes]
) -> dict[bytes, tuple[str, str] | None]:
    """Resolve both directions of the imports at construction, retaining only digests and paths."""
    if not load or not (candidates := _parsers(catalog)) or not (root := load("lib")):
        return {}
    sites: dict[bytes, tuple[str, str] | None] = {}
    for module, owner in candidates:
        if (
            module not in root.children
            or not (mod := load(module))
            or not (fn := mod.functions.get(owner + "::from_str"))
            or fn.end_byte - fn.start_byte > 8192
        ):
            continue
        decl = (
            root.structs.get(owner)
            if mod.imports.get(owner) == "crate::"
            else mod.structs.get(owner)
        )
        if not decl:
            continue
        for checked in (_checked(fn, mod, owner, decl), _delimited(fn, mod, owner)):
            if not checked:
                continue
            field, error, boundary = checked
            maximum, failure, separator = boundary
            pair = _rendered(catalog, root, mod, module, error, failure, load)
            names = _subjects(owner, decl)
            delimiters: tuple[str, ...] = (separator,)
            if maximum is not None:
                names.update(_entrypoints(catalog, root, mod, module, owner, error))
                field = _root(field)
                delimiters = ("", separator) if separator in _SEPARATORS.values() else ("",)
            for name in names:
                for delimiter in delimiters:
                    key = digest(f"{name} {field} {maximum} {delimiter}")
                    sites[key] = pair if key not in sites else None
    return sites
