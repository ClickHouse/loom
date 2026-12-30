"""Follow a checked Go element conversion into its range diagnostic."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from typing import TYPE_CHECKING

from loom.file_options import (
    _body,
    _child,
    _fields,
    _imports,
    _items,
    _keyed,
    _nodes,
    _receiver,
    _text,
    go_loader,
    go_variants,
)
from loom.file_selection import _locations, _spelling

if TYPE_CHECKING:
    from tree_sitter import Node

    from loom.file_catalog import FileCatalog
    from loom.file_options import _Decl

_WIDTHS = ("8", "16", "32", "64")
_TYPES = tuple(prefix + bits for prefix in ("int", "uint") for bits in _WIDTHS)
_BUILTINS = ("make", "len", "append", "error", "string", "bool", "true", "nil")
_DECIMAL = r"-?(?:0|[1-9][0-9]{0,19})"
_OBSERVATION = re.compile(
    rf"(?:(?:my|our|the|an?) )?(?P<prior>unchanged |intact |preserved )?"
    rf"(?:list|slice|collection) of (?P<unsigned>un)?signed (?P<bits>8|16|32|64)[ -]bit"
    rf"(?: (?P<subject>[a-z]+))?"
    rf" (?(prior)received|(?:stays|remains|is) (?:unchanged|intact|preserved)"
    rf" (?:with|after (?:i|we) (?:pass|enter|supply|give|send)))"
    rf" (?P<sample>{_DECIMAL}(?:,{_DECIMAL})+)"
)
_MESSAGE = r'"[^\s"\\][^"\\\n]*"'
_CHANGE = r"(?:(?:the|a) )?(?:partial )?(?:updates?|writes?|changes?)"
_PUBLICATION = re.compile(
    rf"(?:(?:where|how|why) (?:is|are) {_CHANGE} (?:deferred|held back|delayed|blocked|prevented)"
    rf"|what (?:prevents|blocks|stops) {_CHANGE})",
    re.I,
)
_DIAGNOSTIC = r"(?:(?:item|element|entry) )?(?:error|diagnostic|message)s?"
_SYNTAX = r"(?:(?:invalid|bad) )?syntax"
_DISTINCTION = re.compile(
    rf"(?:how|why|where) (?:do|does|are|is) (?:(?:the |an? )?{_DIAGNOSTIC} "
    rf"(?:distinguish|separate) (?:overflow from {_SYNTAX}|{_SYNTAX} from overflow)"
    rf"|(?:overflow and {_SYNTAX}|{_SYNTAX} and overflow) (?:{_DIAGNOSTIC} differ"
    rf"|(?:get|produce|give|have) different {_DIAGNOSTIC}))",
    re.I,
)


def _formatter(decls: Mapping[str, _Decl], statement: Node, item: str, cause: str) -> str:
    literal = next(_nodes(statement, "composite_literal"), None)
    if not literal or _text(statement) != "return &" + _text(literal):
        return ""
    name = _child(literal, "type")
    values = _keyed(literal)
    fields = {v: k for k, v in values.items()}
    hints = set(fields) - {item, cause}
    if (
        len(values) != 3
        or len(fields) != 3
        or len(hints) != 1
        or not re.fullmatch(_MESSAGE, hint := hints.pop())
        or not (owner := decls.get(name))
        or _fields(owner)
        != {fields[item]: "string", fields[cause]: "error", fields[hint]: "string"}
        or not (method := decls.get(name + "::Error"))
        or method.row.path != owner.row.path
    ):
        return ""
    fn = method.node
    receiver, _ = _receiver(fn)
    steps = _body(fn)
    if (
        not receiver
        or _child(fn, "parameters") != "()"
        or _child(fn, "result") != "string"
        or not {'"fmt"', '"strconv"'} <= _imports(fn.parent)
        or len(steps) != 3
    ):
        return ""
    start, branch, result = steps
    detail = _child(start, "left")
    check = re.fullmatch(
        rf"(\w+), (\w+) := {receiver}\.{fields[cause]}\.\(\*strconv\.NumError\)",
        _child(branch, "initializer"),
    )
    change = _body(branch, "consequence")
    if (
        not detail.isidentifier()
        or _text(start) != f"{detail} := {receiver}.{fields[hint]}"
        or not check
        or len({receiver, detail, *check.groups(), "_"}) != 5
        or _child(branch, "condition") != f"{check[2]} && {check[1]}.Err == strconv.ErrRange"
        or _child(branch, "alternative")
        or len(change) != 1
        or not re.fullmatch(rf"{detail} = {_MESSAGE}", _text(change[0]))
        or _child(change[0], "right") == hint
        or not re.fullmatch(
            rf'return fmt\.Sprintf\("%[qs][^%"\\]*%s", {receiver}\.{fields[item]}, {detail}\)',
            _text(result),
        )
    ):
        return ""
    return method.row.path


def _failure(decls: Mapping[str, _Decl], loop: Node, parts: str, buf: str, kind: str) -> str:
    nodes = _items(loop)
    if len(nodes) != 2 or nodes[0].type != "range_clause":
        return ""
    clause = re.fullmatch(r"(\w+), (\w+) := range (\w+)", _text(nodes[0]))
    if not clause or clause[3] != parts:
        return ""
    index, item = clause[1], clause[2]
    steps = _body(loop)
    if steps and _text(steps[0]) == f"{item} = strings.TrimSpace({item})":
        steps.pop(0)
    # ParseInt and ParseUint always return a 64-bit value, even at a narrower width.
    wide = "uint64" if kind.startswith("u") else "int64"
    parser = "ParseUint" if wide == "uint64" else "ParseInt"
    width = kind.split("int")[1]
    direct = bool(steps and steps[-1].type == "if_statement")
    tail = [] if direct or not steps else [_text(steps.pop())]
    if len(steps) < 2:
        return ""
    guard, parse = steps.pop(), steps.pop()
    value = rf"{buf}\[{index}\]" if direct else r"\w+"
    call = re.fullmatch(
        rf"({value}), (\w+) (:=|=) strconv\.{parser}\({item}, (?:0|10), {width}\)", _text(parse)
    )
    if not call:
        return ""
    number, err, op = call.groups()
    declarations = [f"var {err} error"] if op == "=" else []
    if direct:
        if kind != wide or op != "=":
            return ""
    else:
        if op == "=":
            declarations.append(f"var {number} {wide}")
        if tail != [f"{buf}[{index}] = {kind}({number})"]:
            return ""
    failure = _body(guard, "consequence")
    if (
        len({index, item, number, err, buf, parts, "_"}) != 7
        or [_text(s) for s in steps] != declarations
        or _child(guard, "condition") != f"{err} != nil"
        or _child(guard, "initializer")
        or _child(guard, "alternative")
        or len(failure) != 1
    ):
        return ""
    return _formatter(decls, failure[0], item, err)


def _published(steps: list[Node], fields: dict[str, str], recv: str, buf: str, kind: str) -> bool:
    targets = [
        ("*" if v.startswith("*") else "") + f"{recv}.{k}"
        for k, v in fields.items()
        if k and v.removeprefix("*") == "[]" + kind
    ]
    if len(targets) != 1:
        return False
    target = targets[0]
    write = f"{target} = {buf}"
    if len(steps) == 1:
        return _text(steps[0]) == write
    branch, mark = steps
    flag = _child(branch, "condition").removeprefix("!" + recv + ".")
    return (
        fields.get(flag) == "bool"
        and _child(branch, "condition") == f"!{recv}.{flag}"
        and not _child(branch, "initializer")
        and [_text(s) for s in _body(branch, "consequence")] == [write]
        and " ".join(_child(branch, "alternative").split())
        == f"{{ {target} = append({target}, {buf}...) }}"
        and _text(mark) == f"{recv}.{flag} = true"
    )


def _site(decls: Mapping[str, _Decl], method: _Decl) -> tuple[str, str] | None:
    fn = method.node
    recv, name = _receiver(fn)
    if not recv or _child(fn, "result") != "error":
        return None
    steps = _body(fn)
    if len(steps) not in (5, 6) or _text(steps[-1]) != "return nil":
        return None
    split, allocate, loop = steps[:3]
    parts = re.fullmatch(r'(\w+) := strings\.Split\((\w+), ","\)', _text(split))
    scratch = re.fullmatch(r"(\w+) := make\(\[\](\w+), len\((\w+)\)\)", _text(allocate))
    if (
        not parts
        or not scratch
        or scratch[2] not in _TYPES
        or scratch[3] != parts[1]
        or len({parts[1], parts[2], scratch[1], recv, "_"}) != 5
        or _child(fn, "parameters") != f"({parts[2]} string)"
        or not {'"strings"', '"strconv"'} <= _imports(fn.parent)
        or loop.type != "for_statement"
        or not (owner := decls.get(name))
        or owner.row.path != method.row.path
        or not _published(steps[3:-1], _fields(owner), recv, scratch[1], scratch[2])
    ):
        return None
    path = _failure(decls, loop, parts[1], scratch[1], scratch[2])
    return (scratch[2], path) if path and path != method.row.path else None


def _widths(node: Node) -> set[str]:
    """Count possible writers before checking source spans or resolving the receiver."""
    text = _text(node)
    if "Parse" not in text and "for" not in text:
        return set()
    result: set[str] = set()
    # Distinguish collection writers from single-element and read-only converters.
    writer = any(_nodes(node, "for_statement")) and (
        _child(node, "result") == "error"
        or any(
            _child(write, "left").startswith("*") or "." in _child(write, "left")
            for write in _nodes(node, "assignment_statement")
        )
    )
    # A writer can delegate splitting or parsing. Its temporary slice can still
    # compete when the input is a single string.
    if writer and any(
        _child(param, "type") == "string"
        for param in _items(node.child_by_field_name("parameters"))
    ):
        for part in _nodes(node, "slice_type"):
            for typ in _items(part):
                elem = _text(typ)
                kind = {"byte": "uint8", "rune": "int32"}.get(elem, elem)
                if kind in _TYPES:
                    result.add(kind)
    if "Parse" not in text:
        return result
    for name in _nodes(node, "field_identifier", "identifier"):
        parser = _text(name)
        if parser not in ("ParseInt", "ParseUint"):
            continue
        prefix = parser[5:].lower()
        target = name.parent if name.type == "field_identifier" else name
        call = target.parent if target else None
        if (
            not call
            or call.type != "call_expression"
            or call.child_by_field_name("function") != target
        ):
            # An indirect parser value can be called with any bit width.
            result.update(prefix + bits for bits in _WIDTHS)
            continue
        if not writer:
            continue
        args = _items(call.child_by_field_name("arguments"))
        width = _text(args[2]) if len(args) == 3 else ""
        for bits in (width,) if width in _WIDTHS else _WIDTHS:
            result.add(prefix + bits)
    return result


def sites(catalog: FileCatalog, sources: Mapping[str, str]) -> dict[str, tuple[str, str] | None]:
    if (
        not 2 <= len(sources) == len(catalog._modules) <= 64
        or catalog.path_prefix
        or catalog.extension not in ("", ".go")
        or "Error" not in catalog._owners
        or not all(m.path.endswith(".go") and m.path in sources for m in catalog._modules)
        or sum(m.size_bytes or 0 for m in catalog._modules) > 256 * 1024
        or len({p.rpartition("/")[0] for p in sources}) != 1
        or not any("strconv.ErrRange" in text for text in sources.values())
    ):
        return {}
    if not any("strings.Split" in t and "strconv.Parse" in t for t in sources.values()):
        return {}
    potential: Counter[str] = Counter()
    try:
        decls = go_loader(
            catalog,
            sources,
            variants=go_variants(sources),
            builtins=(*_BUILTINS, "strconv", "strings", "fmt", *_TYPES),
            visit_declaration=lambda node: potential.update(_widths(node)),
        )()
    except (ValueError, OverflowError):
        return {}
    result: dict[str, tuple[str, str] | None] = {}
    for method in decls.values():
        if method.node.type == "method_declaration" and (site := _site(decls, method)):
            kind, path = site
            unique = potential[kind] == 1 and kind not in result
            result[kind] = (method.row.path, path) if unique else None
    return result


def _sample(report: str) -> tuple[str, str] | None:
    match = _OBSERVATION.fullmatch(report)
    if not match or (match["unsigned"] and "-" in match["sample"]):
        return None
    unsigned, bits = match["unsigned"], match["bits"]
    high = 1 << (int(bits) - int(not unsigned))
    low = 0 if unsigned else -high
    valid = [low <= int(v) < high for v in match["sample"].split(",")]
    if not all(valid[:-1]) or valid[-1]:
        return None
    return ("u" if unsigned else "") + "int" + bits, match["subject"] or ""


def _conflict(catalog: FileCatalog, reader: str, subject: str) -> bool:
    if not subject:
        return False
    terms = set(_spelling(subject, all_words=True))
    return any(
        terms.intersection(_spelling(name, all_words=True))
        and any(row.path != reader for row in rows)
        for name, rows in catalog._owners.items()
    )


def paths(
    query: str,
    actions: tuple[str, str, str],
    proofs: Mapping[str, tuple[str, str] | None],
    catalog: FileCatalog,
) -> tuple[str, ...] | None:
    """Decline unrelated actions. Once recognized, require a unique verified conversion."""
    report, left, right = actions
    if (
        not query.isascii()
        or re.search(r"\d,(?!-?\d)", query)
        or not (sample := _sample(report.lower()))
    ):
        return None
    kind, subject = sample
    for update, diagnostic, reverse in ((left, right, False), (right, left, True)):
        if _PUBLICATION.fullmatch(update) and _DISTINCTION.fullmatch(diagnostic):
            if not (pair := proofs.get(kind)) or _conflict(catalog, pair[0], subject):
                return ()
            return _locations(query, pair[::-1] if reverse else pair)
    return None
