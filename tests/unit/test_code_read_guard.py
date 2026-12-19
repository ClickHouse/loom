"""A code read in process is gated on publication. A module outside `server/code/` and
`server/transport/` that reads a namespace's code rows calls `require_published`
(`server.code.app.common`) in the same function as each read, or the function is in
`_ALLOWED` with the reason it need not. A new caller that reads a namespace's code rows
cannot reopen the gap the transport gate (`gates.refuse_unpublished`) leaves for reads
that do not pass it, in the forms the scanner reads.

What the scanner reads, per function (the innermost `def`; module-level code is
`<module>`):
1. a use of a `handle_code_*` name imported from `server.code`, absolute or relative,
   aliased or not; an attribute named `handle_code_*`;
2. an `import *` from `server.code`, which names nothing and so is always a site;
3. a plane read that is not a handler: `discover_candidates`, and `search.search`;
4. an attribute named like a row-reading method of the `CodeIndexReads` protocol
   (`server/code/app/reads.py`): every method of it except the state and ledger reads
   named in `_NOT_ROWS`.
A function is guarded when it calls `require_published`; the scanner does not check the
order of the call and the read, or that the call names the namespace the read uses.

What it does not read: `getattr(obj, "handle_code_symbol")`, a dispatch through
`OPERATIONS_BY_NAME[...]` or any other table, a handler reached through a name the module
builds at run time, and a read through a `CodeRepo` method that is not in the protocol.
The census in the PR's description covers those by hand."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_READS = _ROOT / "server" / "code" / "app" / "reads.py"
_GATE = "require_published"
_PLANE = "server.code"
_HANDLER_PREFIX = "handle_code_"
# Plane reads that are not `handle_code_*` handlers: a bare name, imported or reached by
# module attribute, and `module.attr` pairs.
_PLANE_NAMES = frozenset({"discover_candidates"})
_PLANE_ATTRS = frozenset({("search", "search")})
# `CodeIndexReads` methods that do not read the rows a build from a base copies
# (`seed_copy.seed_tables`), each with the reason; every other method of the protocol is
# a row read.
_NOT_ROWS: dict[str, str] = {
    "get_state": "code_index_state, which a copy does not carry",
    "set_state": "a state write",
    "all_state": "code_index_state, which a copy does not carry",
    "all_state_many": "code_index_state, which a copy does not carry",
    "state_values_for_keys": "code_index_state, which a copy does not carry",
    "items_by_number": "the issue and PR items (code_gh_items), not copied",
    "prs_by_number": "the merged-PR ledger (code_pr_history), not copied",
    "merge_commits_of": "the merged-PR ledger (code_pr_history), not copied",
    "pr_churn_touching": "the merged-PR ledger (code_pr_history), not copied",
}
# Where the transport gate or the code plane's own handlers already stand in front of
# the read: no module outside them is excused by its place.
_INSIDE = ("server/code/", "server/transport/")
# "module (repo-relative):function" -> why that function reads code rows without
# `require_published` in it. `<module>` is module-level code.
_ALLOWED: dict[str, str] = {
    "server/memory/app/code_grounding.py:_inject_code_context._symbol": (
        "reads only the target `_authorized_code_target` returned, which calls "
        "`require_published` before `_inject_code_context` runs"
    ),
    "server/memory/app/code_grounding.py:_inject_code_context._search": (
        "reads only the target `_authorized_code_target` returned, which calls "
        "`require_published` before `_inject_code_context` runs"
    ),
    "server/memory/app/decision_extract.py:_discover_code": (
        "`discover_candidates` reads the namespace's `git_head` itself and answers 'no "
        "published commit' without one, which a seeding namespace is (prose_candidates)"
    ),
    "server/tracker/app/test_signal.py:churn_leg": (
        "`_code_namespace_authorized` runs first; its refusal (`_unpublished_refusal`, "
        "which calls `require_published`) returns before the read"
    ),
    "server/tracker/app/test_signal.py:smell_leg": (
        "`_code_namespace_authorized` runs first; its refusal (`_unpublished_refusal`, "
        "which calls `require_published`) returns before the read"
    ),
}
_FIXTURE_MODULE = "server.memory.app.fixture"


def protocol_methods(reads_source: str) -> frozenset[str]:
    """The method names of the `CodeIndexReads` protocol in `reads_source`."""
    tree = ast.parse(reads_source)
    (proto,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "CodeIndexReads"]
    return frozenset(
        n.name for n in proto.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    )


def row_reads(reads_source: str, not_rows: dict[str, str] = _NOT_ROWS) -> frozenset[str]:
    """The protocol's row-reading methods: all of them but the ones named in `not_rows`."""
    return protocol_methods(reads_source) - not_rows.keys()


_ROW_READS = row_reads(_READS.read_text(encoding="utf-8"))


def _scoped(node: ast.AST, scope: str = "<module>") -> Iterator[tuple[str, ast.AST]]:
    """Every node below `node` with the innermost function (or class) it sits in."""
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            inner = child.name if scope == "<module>" else f"{scope}.{child.name}"
            yield inner, child
            yield from _scoped(child, inner)
        else:
            yield scope, child
            yield from _scoped(child, scope)


def _in_plane(name: str) -> bool:
    return name == _PLANE or name.startswith(_PLANE + ".")


def _absolute(node: ast.ImportFrom, module: str, package: bool) -> str:
    """The dotted module an `ImportFrom` names, a relative one resolved against `module`."""
    if not node.level:
        return node.module or ""
    here = module.split(".") if package else module.split(".")[:-1]
    keep = here[: max(0, len(here) - (node.level - 1))]
    return ".".join([*keep, *([node.module] if node.module else [])])


def _imported(node: ast.ImportFrom, module: str, package: bool) -> tuple[dict[str, str], bool]:
    """The plane reads `node` binds (local name -> name), and whether it is a star import
    from the plane."""
    src = _absolute(node, module, package)
    bound: dict[str, str] = {}
    star = False
    for a in node.names:
        if not (_in_plane(src) or _in_plane(f"{src}.{a.name}")):
            continue
        if a.name == "*":
            star = True
        elif a.name.startswith(_HANDLER_PREFIX) or a.name in _PLANE_NAMES:
            bound[a.asname or a.name] = a.name
    return bound, star


def _is_gate_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    return (isinstance(f, ast.Name) and f.id == _GATE) or (
        isinstance(f, ast.Attribute) and f.attr == _GATE
    )


def _attribute_site(node: ast.Attribute) -> str:
    if node.attr.startswith(_HANDLER_PREFIX) or node.attr in _PLANE_NAMES:
        return node.attr
    if node.attr in _ROW_READS:
        return node.attr
    if isinstance(node.value, ast.Name) and (node.value.id, node.attr) in _PLANE_ATTRS:
        return f"{node.value.id}.{node.attr}"
    return ""


def unguarded_sites(
    source: str, module: str = _FIXTURE_MODULE, *, package: bool = False
) -> dict[str, list[str]]:
    """function -> the code reads in it, for each function of `source` (module `module`)
    that reads and does not call `require_published`."""
    nodes = list(_scoped(ast.parse(source)))
    bound: dict[str, str] = {}
    for _, node in nodes:
        if isinstance(node, ast.ImportFrom):
            bound |= _imported(node, module, package)[0]
    sites: dict[str, list[str]] = {}
    gated = {scope for scope, node in nodes if _is_gate_call(node)}
    for scope, node in nodes:
        what = ""
        if isinstance(node, ast.ImportFrom) and _imported(node, module, package)[1]:
            what = "import *"
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in bound:
            what = bound[node.id]
        elif isinstance(node, ast.Attribute):
            what = _attribute_site(node)
        if what and scope not in gated:
            sites.setdefault(scope, []).append(f"{what}:{node.lineno}")
    return sites


def unguarded(source: str, module: str = _FIXTURE_MODULE) -> bool:
    return bool(unguarded_sites(source, module))


def _module_of(rel: str) -> tuple[str, bool]:
    parts = rel.removesuffix(".py").split("/")
    return (".".join(parts[:-1]), True) if parts[-1] == "__init__" else (".".join(parts), False)


def _outside_modules() -> list[Path]:
    return [
        p
        for p in sorted((_ROOT / "server").rglob("*.py"))
        if not p.relative_to(_ROOT).as_posix().startswith(_INSIDE)
    ]


def _tree_sites() -> dict[str, list[str]]:
    """ "module:function" -> its reads, for every unguarded function outside the plane."""
    out: dict[str, list[str]] = {}
    for p in _outside_modules():
        rel = p.relative_to(_ROOT).as_posix()
        module, package = _module_of(rel)
        for scope, sites in unguarded_sites(
            p.read_text(encoding="utf-8"), module, package=package
        ).items():
            out[f"{rel}:{scope}"] = sites
    return out


def test_every_in_process_code_read_outside_the_plane_checks_publication() -> None:
    offenders = {k: v for k, v in _tree_sites().items() if k not in _ALLOWED}
    assert offenders == {}, (
        "these functions read a namespace's code rows without `require_published` "
        "(`server.code.app.common`) in them; call it before the read, or list "
        f"'module:function' in _ALLOWED with the reason it need not: {offenders}"
    )


def test_an_allowed_function_exists_reads_code_rows_and_says_why() -> None:
    sites = _tree_sites()
    for key, why in _ALLOWED.items():
        rel = key.split(":", 1)[0]
        assert (_ROOT / rel).is_file(), f"{key} is allowed but its module is gone"
        assert why.strip(), f"{key} is allowed with no reason"
        assert key in sites, f"{key} is allowed but reads no code row, or is guarded"


def test_the_row_reads_are_the_protocols_less_the_named_state_reads() -> None:
    methods = protocol_methods(_READS.read_text(encoding="utf-8"))
    assert _NOT_ROWS.keys() <= methods, "a _NOT_ROWS name is not a CodeIndexReads method"
    assert all(why.strip() for why in _NOT_ROWS.values())
    assert _ROW_READS == frozenset({"chunks_for_paths", "paths_by_stem", "sources_of_tests"})


def test_a_new_protocol_method_is_a_row_read_until_it_is_named_as_not() -> None:
    fake = (
        "class CodeIndexReads(Protocol):\n"
        "    async def get_state(self): ...\n"
        "    async def new_rows(self): ...\n"
    )
    assert row_reads(fake) == {"new_rows"}
    assert row_reads(fake, {"get_state": "state", "new_rows": "why"}) == frozenset()


_GATED = "    await require_published('o', ['n'])\n"
_FORMS = [
    ("from server.code.app.symbol import handle_code_symbol\n", "handle_code_symbol(i)"),
    ("from server.code.app.symbol import handle_code_symbol as h\n", "h(i)"),
    ("from ...code.app.symbol import handle_code_symbol\n", "handle_code_symbol(i)"),
    ("from ...code.app import symbol\n", "symbol.handle_code_symbol(i)"),
    ("from server.code.app.search.handler import handle_code_search\n", "handle_code_search(i)"),
    ("", "symbol.handle_code_symbol(i)"),
    (
        "from server.code.app.prose_candidates import discover_candidates\n",
        "discover_candidates(o)",
    ),
    ("", "prose_candidates.discover_candidates(o, n, q)"),
    ("", "search.search(repo, o, n)"),
    ("", "repo.chunks_for_paths('o', 'n', 'm', [])"),
    ("", "repo.paths_by_stem('o', 'n', [])"),
    ("", "repo.sources_of_tests('o', 'n', [])"),
]


def _module(imports: str, read: str, *, gated: bool) -> str:
    return f"{imports}\nasync def f(repo, i, o, n, q):\n{_GATED if gated else ''}    return await {read}\n"


@pytest.mark.parametrize(("imports", "read"), _FORMS)
def test_the_guard_fails_a_function_that_reads_without_the_helper(imports: str, read: str) -> None:
    assert list(unguarded_sites(_module(imports, read, gated=False))) == ["f"]
    assert not unguarded(_module(imports, read, gated=True))


def test_a_star_import_from_the_plane_is_a_site_no_function_can_guard() -> None:
    source = "from server.code.app.symbol import *\n" + _module(
        "", "repo.prs_by_number(1)", gated=True
    )
    assert list(unguarded_sites(source)) == ["<module>"]
    assert list(unguarded_sites("from ...code.app.symbol import *\n")) == ["<module>"]
    assert not unguarded("from server.memory.app.helpers import *\n")


def test_the_gate_is_checked_per_function_not_per_module() -> None:
    source = (
        "async def guarded(repo):\n"
        "    await require_published('o', ['a'])\n"
        "    return await repo.chunks_for_paths('o', 'a', 'm', [])\n"
        "async def other(repo):\n"
        "    return await repo.paths_by_stem('o', 'b', [])\n"
        "async def inner_gate(repo):\n"
        "    async def read():\n"
        "        return await repo.sources_of_tests('o', 'c', [])\n"
        "    await require_published('o', ['c'])\n"
        "    return await read()\n"
    )
    assert sorted(unguarded_sites(source)) == ["inner_gate.read", "other"]
    # an import or a mention of the helper is not a call
    mention = "from server.code.app.common import require_published\n" + _module(
        "", "repo.chunks_for_paths('o', 'n', 'm', [])", gated=False
    )
    assert list(unguarded_sites(mention)) == ["f"]
    methods = (
        "class C:\n    async def a(self, r):\n        return await r.paths_by_stem('o', 'n', [])\n"
    )
    assert list(unguarded_sites(methods)) == ["C.a"]


@pytest.mark.parametrize(
    "source",
    [
        "from server.code.app.reads import code_index\n",
        "async def f(repo):\n    return await repo.prs_by_number('o', 'n', [1])\n",
        "async def f(repo):\n    return await repo.get_state('o', 'n', 'k')\n",
        "def handle_code_symbol():\n    pass\n",
        # a relative import that lands outside the plane is no plane read
        "from .helpers import handle_code_symbol\nasync def f(i):\n    return await handle_code_symbol(i)\n",
        "from server.memory.app.x import discover_candidates\nasync def f():\n    discover_candidates()\n",
        "import re\ndef f(s):\n    return re.search('a', s)\n",
    ],
)
def test_the_guard_leaves_a_module_that_reads_no_copied_row(source: str) -> None:
    assert not unguarded(source)


def test_the_forms_the_scanner_does_not_read_are_named_in_its_docstring() -> None:
    doc = __doc__ or ""
    assert "getattr" in doc and "OPERATIONS_BY_NAME" in doc
    assert not unguarded(
        'async def f(m, i):\n    return await getattr(m, "handle_code_symbol")(i)\n'
    )
