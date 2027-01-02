"""Connect Python syntax to operations declared on a ranked receiver."""

from __future__ import annotations

import ast
import re
from typing import NamedTuple

from server.code.api.models_search import SEARCH_MAX_RESULTS
from server.code.app.search import called_helpers
from server.code.app.search import connectivity as graph
from server.code.app.search.priors import asks_for_implementation, is_generated_file
from server.code.app.search.python_bindings import binding_counts, writes_attribute
from server.code.app.search.python_operations import _methods, _names_owner
from server.code.app.search.ranked_python import production_source, source_lines
from server.code.app.search.receiver_methods import (
    _Function,
    _method,
    _outline_class,
    _outline_source,
    _replaced,
)
from server.code.app.search.related_methods import _eligible, _outline_declaration, _place
from server.code.app.search.state import _FIRST_PAGE, _POOL, _POOL_KEEP, _SearchState
from server.code.domain.anchor import bare_name, unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.index.state import IndexState
from server.code.domain.symbol_body import python_function
from server.code.domain.units import CodeUnit, unit_from_chunk
from server.code.store.index import CodeRepo

_BINARY = {
    ast.BitXor: "__xor__",
    ast.BitOr: "__or__",
    ast.BitAnd: "__and__",
    ast.Sub: "__sub__",
    ast.Add: "__add__",
}
_LOOKUP = {"__getattribute__", "__getattr__", "__setattr__", "__delattr__"}


class _Usage(NamedTuple):
    protocol: str
    method: str
    subject: str


def _asked(text: str, match: re.Match[str]) -> bool:
    """A setup step must bind a result that the question refers to."""
    # The operation must start with the receiver. An earlier operator
    # could make a different value the left operand.
    if re.search(
        r"(?:[-+*/%&|^~@<>()\[\]{}.:!]|==|\b(?:and|or|not|in|is))\s*$", text[: match.start()]
    ):
        return False
    tail = text[match.end() :]
    if re.split(r"(?<=[.?!])\s+", tail, maxsplit=1)[0].endswith("?"):
        return True
    result = re.search(r"(?<![\w.])(\w+)\s*=\s*$", text[: match.start()])
    if not result or re.search(rf"\b{result[1]}\s*=(?!=)", tail):
        return False
    return any(
        sentence.endswith("?") and re.search(rf"\b{result[1]}\b", sentence)
        for sentence in re.split(r"(?<=[.?!])\s+", tail)
    )


def _operation(text: str, name: str) -> str:
    # A literal on the right cannot override the operation through a
    # user-defined subclass's reflected method.
    binary = re.search(
        rf"(?<![\w.]){name}\s*[\^|&+-]\s*(?:\[[^\[\]]*\]|\{{[^{{}}]*\}})"
        r"(?=[.,;?](?:\s|$)| (?:and|then|before) )",
        text,
    )
    member = re.search(
        rf"(?<![\w.])(?:''|-?\d+)\s+(?:not\s+)?in\s+{name}(?=[?.,;](?:\s|$)| (?:and|then|before) )",
        text,
    )
    if not (expr := binary or member) or not _asked(text, expr):
        return ""
    try:
        node = ast.parse(expr[0], mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return ""
    match node:
        case ast.Compare(ops=[ast.In() | ast.NotIn()], comparators=[ast.Name(id=target)]) if (
            target == name
        ):
            return "__contains__"
        case ast.BinOp(
            left=ast.Name(id=target), op=op, right=ast.List() | ast.Set() | ast.Dict()
        ) if target == name:
            return _BINARY.get(type(op), "")
    return ""


def _method_call(text: str, name: str) -> str:
    call = re.search(
        rf"(?<![\w.]){name}\.([a-z_]\w*)\s*\([^()]*\)"
        r"(?=[.,;?](?:\s|$)| (?:and|then|before|return|give|yield)\b)",
        text,
    )
    if not call or not _asked(text, call):
        return ""
    try:
        node = ast.parse(call[0], mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        return ""
    return call[1] if isinstance(node, ast.Call) else ""


def _example(text: str, name: str, owner: str) -> bool:
    """Only a whole inline expression or a single assignment can supply a use."""
    if not re.search(rf"\b{name}\b", text):
        return True
    try:
        body = ast.parse(text.strip()).body
    except (SyntaxError, ValueError, RecursionError):
        return False
    match body:
        case [ast.Assign(targets=[ast.Name(id=var)], value=ast.Call(func=ast.Name(id=target)))]:
            return var == name and target == owner
        case [ast.Assign(targets=[ast.Name()], value=value)] | [ast.Expr(value=value)]:
            match value:
                case (
                    ast.Compare(ops=[ast.In() | ast.NotIn()], comparators=[ast.Name(id=receiver)])
                    | ast.BinOp(left=ast.Name(id=receiver))
                    | ast.Call(func=ast.Attribute(value=ast.Name(id=receiver)))
                ):
                    return receiver == name
    return False


def _usage(query: str, owner: str) -> _Usage | None:
    from server.code.app.search.function_question import _QUOTED_INPUT, asks_for_behavior_source

    if (
        query.count("\x60") % 2
        or "\x60\x60" in query
        or "#" in query
        or re.search(r"\b(?:setattr|delattr|exec|eval)\s*\(", query)
        or not asks_for_implementation(query)
        or not asks_for_behavior_source(query)
    ):
        return None
    # Preserve inline expressions but remove string contents before
    # counting bindings or looking for calls.
    pieces = [_QUOTED_INPUT.sub("''", s) for s in query.split("\x60")]
    text = "".join(pieces)
    bindings = list(
        re.finditer(
            rf"(?<![\w.])([a-z_]\w*)\s*=\s*{owner}\([^()]*\)"
            r"(?=[.;](?:\s|$)| (?:from|with|using) )",
            text,
        )
    )
    if len(bindings) != 1 or len(re.findall(rf"\b{owner}\b", text)) != 1:
        return None
    name = bindings[0][1]
    if re.search(r"[,*=(\[]\s*$", text[: bindings[0].start()]) or any(
        not _example(s, name, owner) for s in pieces[1::2]
    ):
        return None
    try:
        tree = ast.parse(bindings[0][0])
    except (SyntaxError, ValueError, RecursionError):
        return None
    match tree.body:
        case [
            ast.Assign(targets=[ast.Name(id=receiver)], value=ast.Call(func=ast.Name(id=target)))
        ] if receiver == name and target == owner:
            pass
        case _:
            return None
    rest = text[bindings[0].end() :]
    # Apart from the two operations, allow an identity question on the
    # original object. Any extra use could rebind or replace the target.
    uses = re.sub(rf"\bsame object as {name}\?$", "", rest)
    if (
        len(re.findall(rf"\b{name}\b", uses)) != 2
        or re.search(rf"\b{name}\b", text[: bindings[0].start()])
        or not (operation := _operation(rest, name))
        or not (method := _method_call(rest, name))
    ):
        return None
    # "What index would a.find(x) return?" asks for a number, while
    # a.index(x) asks for a distinct method.
    subject = re.sub(
        rf"\b(?i:what index) (?=(?:would|does|will) {name}\.{method}\()", "What position ", query
    )
    return _Usage(operation, method, subject)


def _outline(root: CodeUnit, hidden: list[CodeUnit]) -> tuple[ast.ClassDef, int, int] | None:
    parts = sorted(
        [root, *(u for u in hidden if u.path == root.path and u.symbol == root.symbol)],
        key=lambda u: u.start_line,
    )
    if len(parts) > 4 or any(
        u.kind != "class_skeleton"
        or not u.unit_id
        or u.namespace
        or u.elided
        or u.granularity != "unit"
        or not 0 < u.start_line <= u.end_line
        or not 0 < len(u.body) <= 8192
        for u in parts
    ):
        return None
    source = _outline_source(parts[0])
    owner = bare_name(root.symbol)
    if not owner.isidentifier() or not re.match(rf"class {owner}(?:\([\w., ]*\))?:", source):
        return None
    header = source.partition("\n")[0].strip()[:160]
    end = parts[0].end_line
    for u in parts[1:]:
        marker, _, tail = u.body.partition("\n")
        if u.start_line != end + 1 or marker not in {p + header for p in continuation_prefixes()}:
            return None
        source += "\n" + tail
        end = u.end_line
    cls = _outline_class(source, owner)
    return (cls, parts[0].start_line, end) if cls else None


def _allocates_self(unit: CodeUnit) -> bool:
    if not (lines := source_lines(unit)):
        return False
    fn = python_function("".join(lines))
    if (
        not isinstance(fn, ast.FunctionDef)
        or fn.name != "__new__"
        or fn.decorator_list
        or not (args := fn.args.posonlyargs or fn.args.args)
    ):
        return False
    match fn.body:
        case [
            ast.Return(
                value=ast.Call(
                    func=ast.Attribute(value=ast.Name(id="object"), attr="__new__"),
                    args=[ast.Name(id=var)],
                    keywords=[],
                )
            )
        ]:
            return var == args[0].arg
    return False


def _target(cls: ast.ClassDef, protocol: str, outline: CodeUnit) -> str:
    # An operator can reuse an ordinary method. Its definition must
    # precede the assignment and the reader needs to see the alias.
    seen = set()
    for stmt in cls.body:
        match stmt:
            case ast.FunctionDef(name=name):
                seen.add(name)
            case ast.Assign(targets=[ast.Name(id=alias)], value=ast.Name(id=ref)) if (
                alias == protocol
            ):
                if ref in seen and re.search(rf"(?m)^    {protocol} *= *{ref} *$", outline.body):
                    return ref
                return ""
    return protocol if protocol in seen else ""


def _bases(cls: ast.ClassDef, units: list[CodeUnit], before: int) -> bool:
    """Resolve collection mixins to their imports in the same file."""
    if cls.keywords or any(not isinstance(b, ast.Name) for b in cls.bases):
        return False
    names = {b.id for b in cls.bases if isinstance(b, ast.Name)}
    if len(names) != len(cls.bases):
        return False
    unresolved = names - {"object"}
    if not unresolved:
        return True
    for unit in units:
        if (
            unit.kind not in {"file_header", "other"}
            or unit.start_line >= before
            or not any(n in unit.body for n in names)
        ):
            continue
        if unit.elided or len(unit.body) > 4096:
            return False
        try:
            nodes = ast.parse(unit.body).body
        except (SyntaxError, ValueError, RecursionError):
            return False
        for node in nodes:
            if (
                isinstance(node, ast.ImportFrom)
                and not node.level
                and node.module == "collections.abc"
            ):
                if any(a.asname in names for a in node.names):
                    return False
                unresolved.difference_update(a.name for a in node.names if not a.asname)
            elif names & binding_counts(ast.walk(node)).keys():
                return False
    return not unresolved


class _Owner(NamedTuple):
    cls: ast.ClassDef
    first: int
    last: int


def _owners(
    owner: _Owner, symbol: str, units: list[CodeUnit], checked: set[str]
) -> dict[str, _Owner]:
    cls, start, _ = owner
    if _bases(cls, units, start):
        return {symbol: owner}
    # A local base cannot supply the allocator or initializer when
    # the subclass defines and verifies both. It can still intercept reads.
    if (
        len(cls.bases) != 1
        or not isinstance(cls.bases[0], ast.Name)
        or cls.bases[0].id == cls.name
        or cls.keywords
        or not {"__init__", "__new__"} <= checked
    ):
        return {}
    scope = symbol.rpartition("::")[0] + "::" + cls.bases[0].id
    parts = [u for u in units if unnumbered(u.symbol) == scope]
    if not parts or any(u.symbol != scope or u.end_line >= start for u in parts):
        return {}
    info = _outline(parts[0], parts[1:])
    if not info:
        return {}
    parent, line, _ = info
    if not _bases(parent, units, line) or _LOOKUP & binding_counts(ast.walk(parent)).keys():
        return {}
    return {symbol: owner, scope: _Owner(*info)}


def _consistent(owners: dict[str, _Owner], units: list[CodeUnit], names: set[str]) -> bool:
    declarations = {
        owner.cls.name: {
            u.start_line: _outline_source(u).partition("\n")[0].strip()
            for u in units
            if u.symbol == symbol and u.start_line == owner.first
        }
        for symbol, owner in owners.items()
    }
    for u in units:
        # A list of cross references in the module docstring is prose.
        if (
            u.kind == "other"
            and not u.elided
            and len(u.body) <= 4096
            and all(
                re.fullmatch(r"[*-] :\w+:\x60[\w.]+\x60", line.strip())
                for line in u.body.splitlines()
            )
        ):
            continue
        if _replaced(u, declarations, names | _LOOKUP):
            return False
    return True


def _dependencies(
    fn: _Function, owners: set[str], *, builtin_uses: frozenset[ast.Name] | None = None
) -> set[str] | None:
    """An indirect operation can call another method and change the receiver."""
    receiver = (fn.args.posonlyargs or fn.args.args)[0].arg
    reads = set()
    parents = {child: node for node in ast.walk(fn) for child in ast.iter_child_nodes(node)}
    for node, parent in parents.items():
        if not isinstance(node, ast.Name) or not isinstance(node.ctx, ast.Load):
            continue
        if node.id in owners or node.id == "super":
            return None
        if node.id != receiver:
            continue
        match parent:
            case ast.Attribute(value=value, attr=name) if value is node:
                # A store or deletion can invoke a descriptor on the class.
                reads.add(name)
            case _ if builtin_uses is not None:
                # A constructor helper can return the receiver to an unknown call or shadow
                # a built-in. Accept only the exact uses its caller verified.
                if node not in builtin_uses:
                    return None
            case ast.Return():
                pass
            case ast.Call(
                func=ast.Name(id="hasattr"), args=[obj, ast.Constant(value=str(name))]
            ) if obj is node:
                reads.add(name)
            case ast.Call(
                func=ast.Attribute(value=ast.Name(id="object"), attr="__new__"), args=[arg]
            ) if arg is node and receiver == "cls":
                pass
            case _:
                # Passing the receiver to a call, aliasing it or indexing
                # it can reach code outside the explicit method chain.
                return None
    return reads


def _bindings(cls: ast.ClassDef) -> dict[str, str | None]:
    """Resolve simple method aliases. An unverified class binding can be a descriptor."""
    counts = binding_counts(ast.walk(cls))
    targets: dict[str, str | None] = dict.fromkeys(counts)
    for stmt in cls.body:
        match stmt:
            case ast.FunctionDef(name=key) if counts[key] == 1:
                targets[key] = key
            case ast.Assign(targets=[ast.Name(id=key)], value=ast.Name(id=value)) if (
                counts[key] == 1
            ):
                targets[key] = targets.get(value)
            case ast.Assign(targets=[ast.Name(id=key)], value=ast.Constant()) if counts[key] == 1:
                targets[key] = ""
    return targets


def _helpers(
    ranked: list[CodeUnit],
    hidden: list[CodeUnit],
    owners: dict[str, _Owner],
    methods: dict[str, int],
    indices: tuple[int, ...],
    names: set[str],
    needed: dict[str, int | None],
) -> bool:
    # Resolve each read against the subclass first, including reads by
    # inherited helpers. A missing inherited body cannot be verified locally.
    root = next(iter(owners))
    members = {scope: methods if scope == root else _methods(ranked, scope) for scope in owners}
    bindings = {
        key: (scope, target)
        for scope in reversed(owners)
        for key, target in _bindings(owners[scope].cls).items()
    }
    classes = {owner.cls.name for owner in owners.values()}
    pending = set(indices)
    used: set[str] = set()
    chain = []
    if "__init__" in methods:
        pending.add(methods["__init__"])
    seen: set[int] = set()
    while pending:
        if len(seen) >= 12:
            return False
        i = pending.pop()
        seen.add(i)
        fn = _method(ranked[i], for_writes=i not in indices and i != methods.get("__init__"))
        if not isinstance(fn, ast.FunctionDef):
            return False
        chain.append(fn)
        reads = _dependencies(fn, classes)
        if reads is None:
            return False
        for key in reads & bindings.keys():
            scope, target = bindings[key]
            if target is None:
                return False
            used.add(key)
            if not target:
                continue
            if bindings[target][0] != scope or target in names | {"__new__", "__init__"}:
                return False
            used.add(target)
            if target not in members[scope]:
                if scope != root:
                    return False
                needed[target] = None
                continue
            helper = members[scope][target]
            if (
                not owners[scope].first
                < ranked[helper].start_line
                <= ranked[helper].end_line
                <= owners[scope].last
            ):
                return False
            if helper not in seen:
                pending.add(helper)
    # A helper can be replaced through its alias before a later call.
    protected = names | _LOOKUP | used
    if any(writes_attribute(ast.walk(fn), protected) for fn in chain):
        return False
    names.update(used)
    for i in seen:
        needed[bare_name(ranked[i].symbol)] = i
    checked = {unnumbered(ranked[i].symbol) for i in seen}
    return not any(u.path == ranked[0].path and unnumbered(u.symbol) in checked for u in hidden)


def _members(
    ranked: list[CodeUnit],
    hidden: list[CodeUnit],
    outline: CodeUnit,
    usage: _Usage,
    needed: dict[str, int | None],
) -> tuple[int, ...]:
    info = _outline(outline, hidden)
    if not info or not (methods := _methods(ranked, outline.symbol)):
        return ()
    cls, start, end = info
    counts = binding_counts(ast.walk(cls))
    if counts.keys() & _LOOKUP:
        return ()
    target = _target(cls, usage.protocol, outline)
    if (
        not target
        or target == usage.method
        or (target != usage.protocol and usage.protocol in methods)
    ):
        return ()
    names = {target, usage.method, usage.protocol}
    checked = {target, usage.method}
    for constructor in ("__new__", "__init__"):
        if constructor in counts or constructor in methods:
            checked.add(constructor)
    headers = {
        stmt.name
        for stmt in cls.body
        if isinstance(stmt, ast.FunctionDef) and not stmt.decorator_list
    }
    if (
        not checked <= headers & methods.keys()
        or any(counts[name] != 1 for name in names | checked)
        or writes_attribute(ast.walk(cls), names)
    ):
        return ()
    symbols = {f"{outline.symbol}::{name}" for name in names | checked}
    if any(u.path == outline.path and unnumbered(u.symbol) in symbols for u in hidden):
        return ()
    for name in checked:
        index = methods[name]
        u = ranked[index]
        if not start < u.start_line <= u.end_line <= end:
            return ()
        if name == "__new__":
            if not _allocates_self(u):
                return ()
            needed[name] = index
    indices = (methods[usage.method], methods[target])
    if any(index >= _POOL_KEEP or ranked[index].via != "both" for index in indices):
        return ()
    units = [u for u in (*ranked, *hidden) if u.path == outline.path]
    owners = _owners(_Owner(*info), outline.symbol, units, checked)
    if (
        not owners
        or not _helpers(ranked, hidden, owners, methods, indices, names, needed)
        or not _consistent(owners, units, names)
    ):
        return ()
    return indices


async def _read_helper(
    repo: CodeRepo, org: str, ns: str, st: _SearchState, anchors: list[CodeUnit], name: str
) -> list[CodeUnit]:
    """Read one absent helper alongside the selected methods to check their version."""
    root = anchors[0]
    owner = root.symbol.rpartition("::")[0]
    target = f"{owner}::{name}"
    if (
        (st.scope is not None and st.scope.constrained)
        or "called_helpers_ms" in st.work
        or not graph._eligible(org, ns, "", "")(root.path)
        or any(len(st.ranked_symbols.get(u.unit_id, [])) != 1 for u in anchors)
    ):
        return []

    async def build(pin: IndexState) -> tuple[list[CodeUnit], frozenset[str]]:
        rows = await repo.function_chunks_in_files(
            org,
            ns,
            st.model,
            [root.path],
            [name, *(bare_name(u.symbol) for u in anchors)],
            limit=17,
            scope=st.scope,
        )
        if len(rows) > 16:
            return [], frozenset()
        related = {target, *(u.symbol for u in anchors)}
        relevant = [
            row for row in rows if row["path"] == root.path and unnumbered(row["scope"]) in related
        ]
        match = {r["scope"]: r for r in relevant}
        if len(relevant) != len(related) or match.keys() != related:
            return [], frozenset()
        for old in anchors:
            row = match[old.symbol]
            now = unit_from_chunk(row)
            if row["symbol_ids"] != st.ranked_symbols[old.unit_id] or (
                now.unit_id,
                now.start_line,
                now.end_line,
                now.body,
            ) != (old.unit_id, old.start_line, old.end_line, old.body):
                raise graph._Gap("stale seed")
        extra = unit_from_chunk(match[target])
        if (
            len(match[target]["symbol_ids"]) != 1
            or not match[target]["symbol_ids"][0]
            or extra.kind != "function"
            or not extra.unit_id
            or not 0 < extra.start_line <= extra.end_line
        ):
            return [], frozenset()
        return [extra], frozenset()

    try:
        helpers, _ = await graph.bounded_walk(repo, org, ns, st, build, metric="called_helpers")
    except graph._Gap as exc:
        called_helpers.note_gap(st, exc)
        return []
    return helpers


async def place_python_protocols(
    repo: CodeRepo,
    org: str,
    ns: str,
    st: _SearchState,
    ranked: list[CodeUnit],
    query: str,
    hidden: list[CodeUnit],
) -> list[CodeUnit]:
    from server.code.app.search.function_question import group_subject

    if (
        not ranked
        or len(ranked) + len(hidden) > 3 * _POOL
        or any(u.namespace for u in hidden)
        or st.result.path_prefix
        or len(st.definition_rows) != 1
        or not query.endswith("?")
        or "=" not in query
        or len(query) > 2048
    ):
        return ranked
    head = ranked[0]
    if (
        head.kind not in {"function", "class_skeleton"}
        or head.symbol.count("::") != (2 if head.kind == "function" else 1)
        or not head.path.endswith(".py")
        or not production_source(head, methods=True)
        or is_generated_file(head.path)
        or st.imported_id
        or st.supporting_ids
        or (st.result.budget is not None and not st.result.budget.allows(1))
    ):
        return ranked
    query = " ".join(query.split())
    parts = _outline_declaration(head, hidden)
    if not _eligible(st, ranked, query, fixed=_FIRST_PAGE, outline_parts=parts):
        return ranked
    module, sep, detail = head.symbol.partition("::")
    owner = detail.partition("::")[0]
    if not sep or not owner.isidentifier() or not (usage := _usage(query, owner)):
        return ranked
    outlines = [
        i for i, u in enumerate(ranked) if u.symbol == f"{module}::{owner}" and u.path == head.path
    ]
    if (
        len(outlines) != 1
        or outlines[0] >= _FIRST_PAGE
        or not _names_owner(ranked, hidden, module, owner, query)
    ):
        return ranked
    idx = outlines[0]
    outline = ranked[idx]
    resolved = str(st.definition_rows[0]["chunk_id"])
    needed: dict[str, int | None] = {}
    if resolved not in (outline.unit_id, *parts) or not (
        selected := _members(ranked, hidden, outline, usage, needed)
    ):
        return ranked
    if (
        (st.result.budget is not None and not st.result.budget.left_ms())
        or 0 not in (idx, *selected)
        or not group_subject(
            usage.subject, ranked[:_FIRST_PAGE], tuple(ranked[i].unit_id for i in selected)
        )
    ):
        return ranked
    missing = [name for name, i in needed.items() if i is None]
    if missing:
        if len(missing) != 1:
            return ranked
        anchors = [ranked[i] for i in needed.values() if i is not None]
        helpers = await _read_helper(repo, org, ns, st, anchors, missing[0])
        if not helpers or any(u.unit_id == helpers[0].unit_id for u in (*ranked, *hidden)):
            return ranked
        # Verification never adds the helper to the result or moves a cursor.
        needed[missing[0]] = len(ranked)
        verified: dict[str, int | None] = {}
        if (
            _members([*ranked, *helpers], hidden, outline, usage, verified) != selected
            or verified != needed
            or (st.result.budget is not None and not st.result.budget.left_ms())
        ):
            return ranked
    mentions = set(re.findall(r"\b\w+\b", usage.subject))
    reserved = tuple(
        i
        for i, u in enumerate(ranked[:_POOL_KEEP])
        if (i not in selected or i < _FIRST_PAGE)
        and (i == idx or bare_name(unnumbered(u.symbol)) in mentions)
    )
    # A keyword argument retains its slot without asking for the body of
    # an unrelated function of that name.
    names = set(re.findall(r"\b\w+\b(?!\s*=(?!=))", usage.subject))
    named = tuple(
        i
        for i in (*reserved, *selected)
        if i == idx or bare_name(unnumbered(ranked[i].symbol)) in names
    )
    # A larger preceding card could push an affordable named body off
    # the end of a short page even if its position stayed the same.
    fixed = max(i + 1 for i in (*named, selected[0]) if i < _FIRST_PAGE)
    placed = _place(
        st,
        ranked,
        usage.subject,
        hidden,
        selected,
        priority=(idx, *selected),
        reserved=reserved,
        fixed=fixed,
    )
    if placed is not ranked:
        if usage.subject != query:
            st.group_question = usage.subject
        st.direct_sources = (
            ranked,
            frozenset(ranked[i].unit_id for i in named if i < SEARCH_MAX_RESULTS),
        )
    return placed
