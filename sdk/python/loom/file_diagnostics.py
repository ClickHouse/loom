"""Connect a Rust parser's count guard to the Display arm for the returned error."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, NamedTuple

from loom.file_intent import sentences
from loom.file_omissions import parsed_prefix
from loom.file_rust import _code, _steps, ok_value
from loom.file_selection import _locations, _ordered_anchors, _root, _spelling
from loom.file_stage_links import ModuleLoader, _Module, _parser, _text, rust_package

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog

_COUNT = r"([1-9][0-9]{0,8})(?: ([a-z]+))?"
_OUTCOME = r"(parse[sd]?|works?|succeeds?|accepts?|rejects?|fails?(?: to parse)?)"
_SUBJECT = r"(?:(?:(?:an?|my|our|the) )?(?:generated )?([a-z]+) )?"
_CHECK = re.compile(
    r"(?:(?:size|count|length) )?(?:limit|bound|cap|guard)(?: check| checked| enforced)?"
)
_MESSAGE = r"(?:diagnostic|error(?: message)?)"
_FORMAT = re.compile(
    rf"(?:{_MESSAGE} (?:formatter|formatting|formatted)|"
    rf"(?:(?:code|function) that )?formats? (?:the |this )?{_MESSAGE})"
)
_JOIN = re.compile(r",? (back to|through to|through|into|to|and) ")


class _Request(NamedTuple):
    owner: str
    unit: str
    maximum: int
    reverse: bool


def _observation(clause: str) -> tuple[str, str, int, bool] | None:
    if match := re.fullmatch(rf"{_SUBJECT}{_OUTCOME} (?:with )?{_COUNT}", clause):
        subject, outcome, number, unit = match.groups()
    elif match := re.fullmatch(rf"{_COUNT} {_OUTCOME}", clause):
        number, unit, outcome = match.groups()
        subject = ""
    else:
        return None
    owner = "" if subject in (None, "parser", "it") else _root(subject)
    return owner, _root(unit or ""), int(number), outcome.startswith(("fail", "reject"))


def _request(query: str) -> _Request | None:
    parts = sentences(query)
    if len(parts) < 2 or _ordered_anchors(query):
        return None
    requests = [p for p in parts if re.match(r"(?:trace|follow|show|where) ", p.action.lower())]
    if len(requests) != 1 or any(p.asked and p is not requests[0] for p in parts):
        return None
    report = " and ".join(p.lower for p in parts if p is not requests[0])
    if not re.search(r"\bpars(?:e[rsd]?|ing)\b", report):
        return None
    observations = re.split(r",? (?:but|yet|and|whereas|while) ", report)
    if len(observations) != 2:
        return None
    owners, units = set(), set()
    counts = {}
    for clause in observations:
        if not (observed := _observation(clause)):
            return None
        owner, unit, count, failed = observed
        if owner:
            owners.add(owner)
        if unit:
            units.add(unit)
        counts[failed] = count
    if len(owners) > 1 or len(units) != 1 or len(counts) != 2 or counts[True] != counts[False] + 1:
        return None

    action = requests[0].action.lower()
    stages = _JOIN.split(re.sub(r"^(?:trace|follow|show) (?:from )?", "", action))
    if len(stages) != 3:
        return None
    a, link, b = stages
    left, right = (re.sub(r"^(?:where (?:is )?)?(?:the |this |that )?", "", s) for s in (a, b))
    reverse = bool(_FORMAT.fullmatch(left) and _CHECK.fullmatch(right))
    if not reverse and (
        link == "back to" or not _CHECK.fullmatch(left) or not _FORMAT.fullmatch(right)
    ):
        return None
    return _Request(next(iter(owners), ""), units.pop(), counts[False], reverse)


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


def can_diagnose(catalog: FileCatalog, query: str) -> bool:
    if not rust_package(catalog) or not (request := _request(query)):
        return False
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
    owner, unit, maximum, reverse = request
    pair = sites.get(digest(f"{owner} {unit} {maximum}"))
    if not pair:
        return ()
    return _locations(query, pair[::-1] if reverse else pair)


class _Failure(NamedTuple):
    field: str
    enum: str
    variant: str


def _trait(method: Node) -> str:
    impl = method.parent.parent if method.parent else None
    return _text(impl.child_by_field_name("trait")) if impl else ""


def _failure(mod: _Module, error: str, guard: Node) -> _Failure | None:
    """The returned constructor must place the variant in the field read by Display."""
    body = _steps(guard.child_by_field_name("consequence"))
    if (
        len(body) != 1
        or body[0].type != "return_expression"
        or guard.child_by_field_name("alternative")
    ):
        return None
    raised = re.fullmatch(rf"returnErr\({error}::(\w+)\((\w+)::(\w+)\)\)", _code(body[0]))
    if not raised or not (constructor := mod.functions.get(f"{error}::{raised[1]}")):
        return None
    enum, variant = raised[2], raised[3]
    declaration = mod.structs.get(error)
    if (
        not declaration
        or _trait(constructor)
        or _code(constructor.child_by_field_name("return_type")) not in ("Self", error)
        or not (
            arg := re.fullmatch(
                rf"\((\w+):{enum}\)", _code(constructor.child_by_field_name("parameters"))
            )
        )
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
    if assignment == f"{name}:{arg[1]}" or assignment == name == arg[1]:
        return _Failure(name, enum, variant)
    return None


def _writes(value: Node | None, sink: str) -> bool:
    if value and value.type == "block":
        steps = _steps(value)
        value = steps[0] if len(steps) == 1 else None
    if (
        not value
        or value.type != "call_expression"
        or _code(value.child_by_field_name("function")) != sink + ".write_str"
    ):
        return False
    args = _steps(value.child_by_field_name("arguments"))
    return (
        len(args) == 1 and args[0].type == "string_literal" and bool(_text(args[0])[1:-1].strip())
    )


def _formats(mod: _Module, error: str, failure: _Failure) -> bool:
    method = mod.functions.get(error + "::fmt")
    field, enum, variant = failure
    if (
        not method
        or _trait(method) != "Display"
        or mod.imports.get("Display") not in ("core::fmt::", "std::fmt::")
        or not (
            mod.imports.get("self") == mod.imports["Display"]
            or mod.imports.get("fmt") == mod.imports["Display"].removesuffix("fmt::")
        )
        or variant not in mod.types.get(enum, set())
        or _code(method.child_by_field_name("return_type")) != "fmt::Result"
        or not (
            params := re.fullmatch(
                r"\(&self,(\w+):&mutfmt::Formatter(?:<'_>)?\)",
                _code(method.child_by_field_name("parameters")),
            )
        )
    ):
        return False
    steps = _steps(method.child_by_field_name("body"))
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
        if pattern == f"{enum}::{variant}":
            if found or not _writes(arm.child_by_field_name("value"), params[1]):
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
    # A split consumes its separator. A prefix parser leaves it to the caller.
    separator: str | None = ""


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
        return split._replace(separator=None) if parsed_prefix(reader, source, element) else None
    binding, result = steps
    if binding.type != "let_declaration" or not (value := ok_value(result)):
        return None
    pattern = _code(binding.child_by_field_name("pattern"))
    read = binding.child_by_field_name("value")
    if pair := re.fullmatch(r"\((\w+),(\w+)\)", pattern):
        if (
            _separator(source, read, "split_once")
            and _code(value) == f"({pair[1]}.to_owned(),{pair[2]})"
        ):
            return split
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
        return split if _separator(source, value, "split_once") else None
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
        return _reader_split(helper, element, split)
    return None


def _stored(steps: list[Node], target: str, item: str, count: str, *, indexed: bool) -> bool:
    """Each success path must write one parsed item to the output."""
    if len(steps) != 1:
        return False
    write = _code(steps[0])
    if indexed:
        return write == f"unsafe{{{target}.as_mut_ptr().add({count}).write({item})}}"
    return bool(re.fullmatch(rf"{target}\.push\({item}(?:\.to_owned\(\))?\)", write))


def _advance(steps: list[Node], split: _Split) -> bool:
    """Remove one retained separator, or leave a tail from split_once unchanged."""
    if split.separator == "":
        return not steps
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
        or split.separator not in (None, separator)
    ):
        return False
    success = _steps(branch.child_by_field_name("consequence"))
    other = _steps(branch.child_by_field_name("alternative"))
    failure = _steps(other[0]) if len(other) == 1 else []
    if len(success) != 1 or not failure or not _code(failure[-1]).startswith("returnErr("):
        return False
    if _text(success[0]) == tail:
        return True
    trim = _character(success[0], f"{tail}.trim_start_matches")
    return trim == "' '" and separator != trim


def _recursive(
    fn: Node, ty: str, error: str, mod: _Module, *, indexed: bool
) -> tuple[int, _Failure] | None:
    """Require a zero-based counter, a terminal success and the next call with one more."""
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
    if len(branches) != 2 or not (split := _split(steps[0], source, ty[4:-1], mod)):
        return None
    item, tail = split.item, split.tail
    base, guard = branches
    # An extra result between the item and tail can shadow the counter too.
    bindings = _code(steps[0].child_by_field_name("pattern"))[1:-1].split(",")
    if len({name, target, count, *bindings}) != 3 + len(bindings) or guard + 2 >= len(steps):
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
    between = [s for s in steps[base + 1 : guard] if s.type != "const_item"]
    if not _advance(between, split):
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
    return maximum, failure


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


def _checked(
    fn: Node, mod: _Module, owner: str, decl: Node
) -> tuple[str, int, str, _Failure] | None:
    if (
        _trait(fn) != "FromStr"
        or mod.imports.get("FromStr") not in ("core::str::", "std::str::")
        or _code(fn.child_by_field_name("return_type")) != "Result<Self,Self::Err>"
        or not (arg := re.fullmatch(r"\((\w+):&str\)", _code(fn.child_by_field_name("parameters"))))
    ):
        return None
    items = _steps(fn.parent)
    if len(items) != 2 or not (associated := re.fullmatch(r"typeErr=(\w+);", _code(items[0]))):
        return None
    error = associated[1]
    steps = _steps(fn.child_by_field_name("body"))
    if not steps or not (collection := _collection(owner, decl, steps.pop())):
        return None
    field, ty = collection
    source = arg[1]
    if not steps or source == field:
        return None
    if steps[-1].type == "if_expression":
        guard = steps.pop()
        bindings = [s for s in steps if s.type != "const_item"]
        if (
            len(bindings) != 1
            or bindings[0].type != "let_declaration"
            or _text(bindings[0].child_by_field_name("pattern")) != field
            or not re.fullmatch(
                rf"{source}\s*\.\s*(?:(?:lines|split_whitespace)\(\s*\)|split\(\s*'[^']'\s*\))"
                rf"(?:\s*\.\s*map\(\s*\w+::\w+\s*\))?\s*\.\s*collect(?:::(?:<{ty}>|<Vec<_>>))?\(\s*\)",
                _text(bindings[0].child_by_field_name("value")),
            )
            or (maximum := _maximum(guard, steps, field + ".len()", recursive=False)) <= 0
            or not (failure := _failure(mod, error, guard))
        ):
            return None
        return field, maximum, error, failure
    if checked := _fill(steps, source, field, ty, error, mod):
        return field, checked[0], error, checked[1]
    return None


def _fill(
    steps: list[Node], source: str, field: str, ty: str, error: str, mod: _Module
) -> tuple[int, _Failure] | None:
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
    return _recursive(helper, ty, error, mod, indexed=indexed)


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
    if expanded := re.search(rf"\b{words[-2]} +({words[-1]}[a-z]+)\b", first.lower()):
        names.add(_root(expanded[1]))
    return names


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
        if not decl or not (checked := _checked(fn, mod, owner, decl)):
            continue
        field, maximum, error, failure = checked
        target = re.fullmatch(r"crate::(\w+)::", mod.imports.get(failure.enum, ""))
        pair = None
        if (
            target
            and target[1] in root.children
            and target[1] != module
            and (other := load(target[1]))
            and other.imports.get(error) == f"crate::{module}::"
            and _formats(other, error, failure)
        ):
            pair = mod.path, other.path
        for name in _subjects(owner, decl):
            key = digest(f"{name} {_root(field)} {maximum}")
            sites[key] = pair if key not in sites else None
    return sites
