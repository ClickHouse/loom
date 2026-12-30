"""A reader that judges a derived shadow's (`<ns>~derived`) rows takes the request's label
scope of the shadow's target, under which a shadow's row is kept only where the scope reads
its label set and the target's removals leave it in (`label_scope.admits`). The loader reads
no label set of a reserved name and keys no removal by it, so a scope taken over the
shadow's own name kept every row the shadow holds. The document readers that judge a
shadow's heads by address (`documents.label_hidden`, `revision_heads`, `known_uris`,
`admitted_heads`) answer a head of a set the caller does not read as missing, and no read
of the server hands a builder of the request's scope a name it built as a shadow's."""

from __future__ import annotations

import ast
import re
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming, pg
from server.core.label_scope import LabelScope
from server.knowledge.store import documents as documents_repo

ORG, NS = "acme", "docs"
SHADOW = naming.shadow_of(NS)
SHARED, HIDDEN = 8, 7  # the shadow's set the scope reads, and one it does not
CUT = "hr#0:grant"  # a removal entry of the target the caller does not hold
# A head of the set the caller reads; one of a set it does not; one of the set it reads
# that carries the removal it does not hold.
READ, UNREAD, REMOVED = "kb://read.md", "kb://unread.md", "kb://removed.md"
URIS = [READ, UNREAD, REMOVED]

_PLAIN_COLUMNS = re.compile(r"^\s*SELECT\s+([\w\s,]+?)\s+FROM\b", re.IGNORECASE | re.DOTALL)


def _row(uri: str, label: int, removed: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": SHADOW,
        "source_uri": uri,
        "title": "Plan",
        "tags": [],
        "metadata": "{}",
        "content": "text",
        "version": 2,
        "revision": 2,
        "superseded_at": None,
        "label_set_id": label,
        "input_namespaces": ["hr#0"],
        "reach_removed": list(removed),
    }


ROWS = {
    READ: _row(READ, SHARED),
    UNREAD: _row(UNREAD, HIDDEN),
    REMOVED: _row(REMOVED, SHARED, (CUT,)),
}


class _CH:
    """The shadow's `loom.documents` rows by address, each answered with the columns its
    statement selects where it selects plain columns."""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        assert "FROM loom.documents FINAL" in sql, sql
        if params["ns"] != SHADOW:
            return []
        found = [dict(ROWS[u]) for u in params["uris"] if u in ROWS]
        plain = _PLAIN_COLUMNS.match(sql)
        if plain is not None:
            names = [c.strip() for c in plain.group(1).split(",")]
            found = [{c: r[c] for c in names} for r in found]
        elif "text_bytes" in sql:  # a head read without its text (`revision_heads`)
            for row in found:
                row["text_bytes"] = len(row["content"])
                row["deleted"] = row["superseded_at"] is not None
        return found


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, ...] | None]]:
    """A loader that builds what the platform's does: over the target, the shadow's set
    `SHARED` readable and the removal `CUT` not held; over the shadow's own name, which is
    reserved, no set and no removal. The targets of every call it answers."""
    calls: list[tuple[str, ...] | None] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        calls.append(targets)
        if targets is not None and NS in targets:
            return LabelScope(
                targets=targets,
                unheld={NS: (CUT,)},
                shadows={SHADOW: (SHARED,)},
                loaded={SHADOW: frozenset({SHARED, HIDDEN})},
            )
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(documents_repo, "_default_client", _CH)
    yield calls


def test_a_shadow_is_left_out_beyond_its_name_unless_it_is_a_target() -> None:
    """Fails when a scope over the target reads as leaving out no row of its shadow: a read
    that skips the label columns there keeps every row of every set."""
    assert LabelScope(targets=(NS,)).leaves_out(SHADOW)
    assert LabelScope(targets=None).leaves_out(SHADOW)
    assert not LabelScope(targets=(NS,)).leaves_out(NS)
    # The plain filter of a write names the shadow as a target and reads every row of it.
    assert not label_scope.every_row(NS, SHADOW).leaves_out(SHADOW)


async def _hidden() -> set[str]:
    return set(URIS) - await documents_repo.label_hidden(ORG, SHADOW, URIS)


async def _revision_heads() -> set[str]:
    return set(await documents_repo.revision_heads(ORG, SHADOW, URIS))


async def _known() -> set[str]:
    return await documents_repo.known_uris(ORG, SHADOW, URIS)


async def _admitted() -> set[str]:
    return set(await documents_repo.admitted_heads(ORG, SHADOW, URIS))


_READERS: dict[str, Callable[[], Awaitable[set[str]]]] = {
    "label_hidden": _hidden,
    "revision_heads": _revision_heads,
    "known_uris": _known,
    "admitted_heads": _admitted,
}


@pytest.mark.parametrize("reader", list(_READERS))
async def test_a_shadow_head_the_caller_may_not_read_answers_as_missing(
    asked: list[tuple[str, ...] | None], reader: str
) -> None:
    """Fails when a reader of a shadow's heads by address keeps a head whose label set the
    request does not read, or one carrying a removal of the target it does not hold: each
    is judged under the scope of the shadow's target, never of its own name."""
    assert await _READERS[reader]() == {READ}
    assert asked and all(t == (NS,) for t in asked)


@pytest.mark.parametrize("reader", list(_READERS))
async def test_a_capped_shadows_head_is_judged_by_its_entries(
    monkeypatch: pytest.MonkeyPatch, asked: list[tuple[str, ...] | None], reader: str
) -> None:
    """Fails when a reader of a shadow's heads reads a head without its entries: a capped
    shadow's set the loader did not read is judged by them (`label_scope._shadow_admits`),
    so a head of such a set whose entries the request holds is served, and one of a set
    whose entries it does not hold is not."""
    capped = LabelScope(
        targets=(NS,),
        unheld={NS: (CUT,)},
        shadows={SHADOW: ()},
        capped=frozenset({SHADOW}),
        admit=label_scope.AdmitContext(frozenset({"hr#0"})),
    )

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append(targets)
        return capped

    held, other = label_scope.label_identity(["hr#0"], 0), label_scope.label_identity(["ops#0"], 0)
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setitem(ROWS, READ, _row(READ, held))
    monkeypatch.setitem(ROWS, UNREAD, {**_row(UNREAD, other), "input_namespaces": ["ops#0"]})
    monkeypatch.setitem(ROWS, REMOVED, _row(REMOVED, held, (CUT,)))
    assert await _READERS[reader]() == {READ}
    assert asked and all(t == (NS,) for t in asked)


# The calls that take the request's label scope of the names they are given, by the
# keyword and the position of the argument that names them: `label_scope.scope` and the
# conditions built of it, and the keyed judges that take the scope of the namespace a row
# was read from. `where_stored` takes its names' targets itself.
_TAKES_SCOPE: dict[tuple[str, str], tuple[str, int | None]] = {
    ("label_scope", "scope"): ("targets", 1),
    ("namespace_labels", "shared_scope"): ("targets", 1),
    ("label_scope", "where"): ("targets", None),
    ("label_scope", "terms"): ("targets", None),
    ("label_scope", "filled"): ("targets", None),
    ("label_scope", "where_pg"): ("targets", None),
    ("label_scope", "admits_row"): ("namespace", 1),
    ("label_scope", "kept_rows"): ("namespace", 1),
    ("label_scope", "hides"): ("namespace", 1),
}
# What builds a shadow's name, or names that hold one.
_SHADOW_NAMES = frozenset({"shadow_of", "key_names", "every_key_name", "under_every_key_name"})
# The calls whose answer holds the names they are given.
_KEEPS_NAMES = frozenset({"sorted", "list", "set", "tuple", "frozenset"})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _called(node: ast.AST) -> str:
    """The name a call calls, its attribute's for a dotted one; '' for no call."""
    if not isinstance(node, ast.Call):
        return ""
    func = node.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _holds_shadow(expr: ast.AST, shadows: set[str]) -> bool:
    """Whether `expr` is a shadow's name, or names that hold one, outside a `target_of`
    call: a call that builds one, a name bound to one (`shadows`), a collection, a sort or
    a comprehension of them. What any other call answers is no name."""
    if isinstance(expr, ast.Call):
        called = _called(expr)
        if called in _SHADOW_NAMES:
            return True
        return called in _KEEPS_NAMES and any(_holds_shadow(a, shadows) for a in expr.args)
    if isinstance(expr, ast.Name):
        return expr.id in shadows
    if isinstance(expr, (ast.List, ast.Set, ast.Tuple)):
        return any(_holds_shadow(e, shadows) for e in expr.elts)
    if isinstance(expr, ast.Starred):
        return _holds_shadow(expr.value, shadows)
    if isinstance(expr, ast.IfExp):
        return _holds_shadow(expr.body, shadows) or _holds_shadow(expr.orelse, shadows)
    if isinstance(expr, ast.BinOp):
        return _holds_shadow(expr.left, shadows) or _holds_shadow(expr.right, shadows)
    if isinstance(expr, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        # The names a comprehension draws from one: judged by what it builds of them.
        local = set(shadows)
        for gen in expr.generators:
            if _holds_shadow(gen.iter, local):
                local |= _names(gen.target)
        return _holds_shadow(expr.elt, local)
    return False


def _names(target: ast.AST) -> set[str]:
    """The plain names an assignment or a loop binds: not an attribute or an item."""
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*(_names(e) for e in target.elts))
    if isinstance(target, ast.Starred):
        return _names(target.value)
    return set()


def _bound(target: ast.AST, value: ast.AST, shadows: set[str]) -> set[str]:
    """The names `target = value` binds to a shadow's name: of a target and its shadow
    unpacked (`key_names`), the second alone."""
    if (
        isinstance(target, (ast.Tuple, ast.List))
        and len(target.elts) == 2
        and _called(value) == "key_names"
    ):
        return _names(target.elts[1])
    return _names(target) if _holds_shadow(value, shadows) else set()


def _bound_shadows(fn: ast.AST) -> set[str]:
    """The names `fn`'s own body binds to a shadow's name: by assignment, a loop or a
    comprehension over a value that holds one, until no more are found."""
    shadows: set[str] = set()
    while True:
        found = set(shadows)
        for node in _own_nodes(fn):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    found |= _bound(target, node.value, shadows)
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                found |= _bound(node.target, node.value, shadows)
            elif isinstance(node, (ast.For, ast.AsyncFor)) and _holds_shadow(node.iter, shadows):
                found |= _names(node.target)
        if found == shadows:
            return shadows
        shadows = found


def _own_nodes(fn: ast.AST) -> list[ast.AST]:
    """The nodes of `fn`'s body, not of a function nested in it."""
    out: list[ast.AST] = []
    todo = list(ast.iter_child_nodes(fn))
    while todo:
        node = todo.pop()
        if isinstance(node, (*_FUNCTIONS, ast.Lambda)):
            continue
        out.append(node)
        todo.extend(ast.iter_child_nodes(node))
    return out


def _bare_shadow_scopes(source: str, name: str) -> list[str]:
    """`name:line` of each call of `source` that hands a builder of the request's scope a
    name built as a shadow's (`_TAKES_SCOPE`)."""
    found = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, _FUNCTIONS):
            continue
        shadows = _bound_shadows(fn)
        for call in _own_nodes(fn):
            if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                continue
            owner = call.func.value
            key = (getattr(owner, "id", ""), call.func.attr)
            if key not in _TAKES_SCOPE:
                continue
            keyword, position = _TAKES_SCOPE[key]
            args = [k.value for k in call.keywords if k.arg == keyword]
            if position is not None and len(call.args) > position:
                args.append(call.args[position])
            if any(_holds_shadow(a, shadows) for a in args):
                found.append(f"{name}:{call.lineno}")
    return sorted(found, key=lambda hit: int(hit.rsplit(":", 1)[1]))


def test_the_census_finds_a_scope_taken_over_a_shadows_own_name() -> None:
    """Fails when the census below finds no call that hands a scope builder a shadow's
    name, so it would pass whatever the server holds."""
    source = """
async def bare(org, ns, row):
    shadow = naming.shadow_of(ns)
    names = [n for n in naming.key_names(ns)]
    await label_scope.scope(org, [shadow])
    await label_scope.where({}, org=org, targets=names)
    await label_scope.admits_row(org, naming.shadow_of(ns), row)
    await label_scope.kept_rows(org, shadow if row else ns, [row])
    await label_scope.scope(org, [naming.target_of(shadow)])
    await label_scope.scope(org, {naming.target_of(n) for n in names})
    target, other = naming.key_names(ns)
    row.where = shadow
    await label_scope.scope(org, [target, row.where])
"""
    assert _bare_shadow_scopes(source, "f") == ["f:5", "f:6", "f:7", "f:8"]


def test_no_read_takes_a_scope_over_a_shadows_own_name() -> None:
    """Fails when a function of the server hands a builder of the request's scope a name it
    built as a shadow's: the scope holds none of the shadow's label sets and keeps every
    row there. A read takes the scope of the shadow's target (`naming.target_of`), and a
    write that decides on every row of a shadow takes `label_scope.every_row`."""
    root = Path(__file__).resolve().parents[2]
    found = [
        hit
        for path in sorted((root / "server").rglob("*.py"))
        for hit in _bare_shadow_scopes(path.read_text(), str(path.relative_to(root)))
    ]
    assert found == []
