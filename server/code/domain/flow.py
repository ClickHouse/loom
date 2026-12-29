"""A directed call needs an indexed binding and a call in the caller's own body."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from server.code.domain.anchor import bare_name
from server.code.domain.declaration import Declarations, _name_node
from server.code.domain.dispatch_selection import selection
from server.code.domain.extract.edges_treesitter import _CALL_NODE_BY_LANG, _call_name, _is_call
from server.code.domain.extract.tree_walk import named_descendants
from server.code.domain.symbol_body import retained_source_lines

Row = dict[str, Any]
# Bounds on one flow trace. Past MAX_HOPS, MAX_NODES or MAX_EDGES the trace stops and
# names the limit in `stop`. MAX_NODES also floors the row limit of a peer lookup
# (`_Read.lookup_peers`), and a lookup that reaches that limit pairs none of its files
# and sets no `stop`.
MAX_HOPS = 6  # not a setting: a bound on one trace's path length, the same everywhere
MAX_NODES = 512  # not a setting: the same bound, in symbol IDs read
MAX_EDGES = 2048  # not a setting: the same bound, in edge rows read
MAX_SITES = 8  # not a setting: the most frontier, sibling and boundary entries one answer lists

_FUNCTIONS = {
    "function_definition",
    "function_declaration",
    "generator_function",
    "generator_function_declaration",
    "constructor_declaration",
    "compact_constructor_declaration",
    "method_definition",
    "method_declaration",
    "function_item",
    "function_expression",
    "lambda",
    "lambda_expression",
    "arrow_function",
    "func_literal",
    "closure_expression",
}


@dataclass
class Facts:
    lines: dict[int, str] = field(default_factory=dict)
    calls: set[tuple[int, str]] = field(default_factory=set)
    sites: dict[tuple[int, str], list[tuple[int, int]]] = field(default_factory=dict)
    boundaries: list[Row] = field(default_factory=list)
    parsed: bool = False


def _body(root: Any, name: str) -> Any:
    """A slice with several declarations on one line must still identify one owner."""
    matches = []
    for node in named_descendants(root):
        if node.type not in _FUNCTIONS:
            continue
        token = _name_node(node)
        if token is None and node.parent.type == "variable_declarator":
            token = _name_node(node.parent)
        if token is not None and token.text.decode() == name:
            matches.append(node.child_by_field_name("body"))
    return matches[0] if len(matches) == 1 else None


def _literal(node: Any) -> str:
    if node is None or node.type not in {"string", "string_literal", "interpreted_string_literal"}:
        return ""
    text = str(node.text.decode())
    if 2 <= len(text) <= 130 and text[0] in {"'", '"'} and text[-1] == text[0]:
        # Escapes and multiline delimiters need language-specific decoding.
        value = text[1:-1]
        if "\\" not in value and text[0] not in value and value.isprintable():
            return value
    return ""


def _literal_argument(node: Any, position: int) -> str:
    args = node.child_by_field_name("arguments")
    if args is None:
        return ""
    for arg in args.named_children:
        if arg.is_extra:  # Comments take no argument slot.
            continue
        if arg.type in {
            "list_splat",
            "dictionary_splat",
            "spread_element",
            "keyword_argument",
            "parameter_pack_expansion",
        }:
            break
        if position == 0:
            return _literal(arg)
        position -= 1
    return ""


def _boundary(node: Any, name: str, lang: str) -> tuple[str, str]:
    fn = node.child_by_field_name("function")
    # Java method invocations have a name and arguments but no function field.
    if name in {"getMethod", "getDeclaredMethod"} and (fn is not None or lang == "java"):
        return "reflection", _literal_argument(node, 0)
    if fn is None:
        return "", ""
    if name == "getattr" or fn.text == b"Reflect.get":
        return "reflection", _literal_argument(node, 1)
    if name in {"__import__", "import_module"} or fn.type == "import":
        return "dynamic_import", _literal_argument(node, 0)
    if fn.type in {"subscript", "subscript_expression", "index_expression"}:
        # Even a trailing comma makes a Python subscript a tuple.
        if lang == "python" and any(c.type == "," for c in fn.children):
            return "keyed_dispatch", ""
        key = fn.child_by_field_name("subscript") or fn.child_by_field_name("index")
        # Go also parses generic calls such as F[T](a, b) as indexed calls.
        # A literal key is never a type. The edge must still bind the operand.
        if (
            lang == "go"
            and name
            and key is not None
            and key.type in {"identifier", "selector_expression"}
        ):
            return "", ""
        return "keyed_dispatch", _literal(key)
    if _is_call(fn, _CALL_NODE_BY_LANG.get(lang), lang) or fn.type in {
        "pointer_expression",
        "parenthesized_expression",
    }:
        return "computed_call", ""
    return "", ""


def inspect_body(row: Row, text: str) -> Facts:
    """Walk call expressions only. Exclude declarations nested in the requested function."""
    lines = retained_source_lines({**row, "content": text})
    if not lines or "".join(lines) != text:
        return Facts()
    start = int(row["start_line"])
    facts = Facts(lines=dict(enumerate(lines, start)))
    source = text.encode()
    prefix = b""
    parsed = Declarations.parse(row["path"], source)
    if (
        parsed
        and parsed.root.has_error
        and parsed.grammar in {"java", "javascript", "typescript", "tsx"}
    ):
        # Isolated methods and constructors can need class scope. Keep the first line fixed.
        prefix = b"class Owner {"
        parsed = Declarations.parse(row["path"], prefix + source + b"\n}")
    if parsed is None or parsed.root.has_error:
        return facts
    body = _body(parsed.root, bare_name(row["qualified_name"]))
    if body is None:
        return facts
    facts.parsed = True
    lang = "typescript" if parsed.grammar == "tsx" else parsed.grammar
    call_node = _CALL_NODE_BY_LANG.get(lang)
    calls: dict[tuple[int, str], list[tuple[int, int]]] = defaultdict(list)
    # Include references in nested bodies that could share the indexed line.
    mentioned = Counter(
        (start + n.start_point[0], n.text.decode())
        for n in named_descendants(parsed.root)
        if n.type.endswith("identifier") and not n.named_child_count
    )
    pending = [body]
    while pending:
        node = pending.pop()
        if node.type in _FUNCTIONS:
            continue
        pending.extend(reversed(node.named_children))
        line = start + node.start_point[0]
        if not _is_call(node, call_node, lang):
            continue
        name = bare_name(_call_name(node, parsed.source))
        form, key = _boundary(node, name, lang)
        if form:
            extra = (
                selection(body, node, start)
                if lang == "python" and form == "keyed_dispatch" and key
                else {}
            )
            facts.boundaries.append(
                dict(
                    path=row["path"],
                    line=line,
                    form=form,
                    key=key,
                    snippet=facts.lines[line].rstrip("\r\n")[:200],
                    **extra,
                )
            )
        elif name:
            calls[line, name].append((node.start_byte - len(prefix), node.end_byte - len(prefix)))
    for site, spans in calls.items():
        if len(spans) == mentioned[site] <= 32:
            facts.sites[site] = sorted(spans)
            if len(spans) == 1:
                facts.calls.add(site)
    return facts


def call_groups(
    facts: Facts | None, key: tuple[int, str], rows: list[Row]
) -> list[tuple[list[Row], bool]]:
    """A body slice lacks a file offset. Match every range under one translation."""
    if not facts or key not in facts.sites:
        return [(rows, False)]
    expected = facts.sites[key]
    by_span: dict[tuple[int, int], list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        ranges = row.get("site_ranges")
        if not ranges:
            if key in facts.calls:
                continue
            return [(rows, False)]
        if len(ranges) > 32:
            return [(rows, False)]
        for a, b in ranges:
            by_span[a, b].append(index)
    if not by_span:
        return [(rows, True)]
    actual = sorted(by_span)
    offset = actual[0][0] - expected[0][0]
    first = next(iter(facts.lines))
    if offset < first - 1 or (first == 1 and offset != 0):
        return [(rows, False)]
    if actual != [(a + offset, b + offset) for a, b in expected]:
        return [(rows, False)]
    if key in facts.calls:
        return [(rows, True)]
    # Repeated calls can select the same binding. Visit that target only once.
    groups = dict.fromkeys(tuple(by_span[span]) for span in actual)
    return [([rows[i] for i in indices], True) for indices in groups]


@dataclass
class Walk:
    """A layer at a time, with reverse paths stored in caller-to-callee order."""

    start: str
    end: str
    front: list[set[str]] = field(init=False)
    paths: list[dict[str, list[Row]]] = field(init=False)
    depths: list[int] = field(default_factory=lambda: [0, 0])
    chain: list[Row] = field(default_factory=list)
    leaves: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.front = [{self.start}, {self.end}]
        self.paths = [{self.start: []}, {self.end: []}]

    def side(self) -> int:
        # Finish the forward scan on a miss. Otherwise an empty reverse
        # frontier can hide every reachable dispatch site.
        return int(sum(self.depths) < MAX_HOPS and 0 < len(self.front[1]) < len(self.front[0]))

    def advance(self, side: int, hops: list[Row]) -> None:
        paths = self.paths[side]
        following: set[str] = set()
        expanded: set[str] = set()
        for hop in hops:
            source, target = hop["caller"], hop["callee"]
            if side:
                source, target = target, source
            if source not in self.front[side]:
                continue
            if target not in paths:
                paths[target] = [hop, *paths[source]] if side else [*paths[source], hop]
                following.add(target)
            # A shared new callee advances both callers. A back edge advances neither.
            if target in following:
                expanded.add(source)
        if not side:
            self.leaves.update(self.front[0] - expanded)
        self.front[side] = following
        self.depths[side] += 1
        meetings = following.intersection(self.paths[1 - side])
        if meetings:
            a, b = self.paths
            meet = min(meetings, key=lambda n: (len(a[n]) + len(b[n]), n))
            if len(a[meet]) + len(b[meet]) <= MAX_HOPS:
                self.chain = a[meet] + b[meet]
