"""Every derivation leg is registered and labels what it writes as its rule says
(`server.workers.derivation_census.DERIVATION_LEGS`). A walk from each leg's function
through the server functions it calls, at most `DEPTH` calls deep, must reach what its
rule names (`MARKS`) before any write into a labelled or dependent table: a statement that
inserts into one (`_insert_sites`), in the function, in a function nested in it or held in
a module constant it names, or a call of a write entry (`WRITES`): the label computation
for `labels`, after the mirror guard for `skips_mirror_documents`; a carry of the stored
label columns for `carries`; the filter that leaves labelled rows out for `skips_shadow`;
and a `no_content` leg reaches no write. A mark or a write entry is a function where it is
defined, which a call matches once resolved through its module's imports, never by its
name alone. A leg of any other rule reaches no label computation, so each leg's rule says
how it labels. A leg named for a worker takes a rule the worker's census rule allows, and
every `union` and `skips_shadow` worker of the census has a leg. A walk from each worker's
pass, `WORKER_DEPTH` calls deep, finds a write only for a worker the census does not call
`no_content`, and every insert under a workers package is in a leg's walk or is a carry
the census lists.

A defect this fails on: a worker or a step that writes rows built from stored rows without
computing their label, which readers outside those rows' label are then served.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, NamedTuple

import pytest

from server.workers import registry
from server.workers.derivation_census import (
    DERIVATION_CENSUS,
    DERIVATION_LEGS,
    DerivationLeg,
    DerivationRule,
    LegRule,
)
from tests.unit._insert_sites import (
    CONTENT_SITES,
    CONTENT_TABLES,
    ROOT,
    Site,
    may_insert,
    sites,
    statements,
)

# The calls a walk follows from a leg's function, at most.
DEPTH: Final = 6
# From a worker's pass, which loops over orgs, sources and items before it reaches a leg:
# one call past the deepest write a pass reaches (the source sync's, eleven calls down).
WORKER_DEPTH: Final = 12

# A function: (module, name).
Fn = tuple[str, str]
# Where a node starts in its module: (line, column).
Position = tuple[int, int]

_LABELS: Final = "server.memory.app.labels"
# The label computation: of a request's write, of a copy as its writer's write, and of a
# leg's, which answers no request.
COMPUTATION: Final[frozenset[Fn]] = frozenset(
    {(_LABELS, "label_for_write"), (_LABELS, "label_for_copy"), (_LABELS, "derive_label")}
)
MIRROR_GUARD: Final[Fn] = ("server.core.naming", "is_mirror_name")
# The entries a write of a content row goes through, each storing what its caller gives
# it with the label its caller computed or carried: a call of one is a write where it is
# made, so a leg's write is seen within `DEPTH`.
WRITES: Final[frozenset[Fn]] = frozenset(
    {
        ("server.memory.store.inserts", "insert_memory_versions"),
        ("server.memory.app.write", "handle_memory_set"),
        ("server.memory.app.kind_records", "set_kind_row"),
        ("server.memory.app.records", "write_record"),
        ("server.memory.app.decision", "handle_decision_record"),
    }
)
# A call the walk cannot resolve is a write when it bears a write entry's name: a missed
# write would pass a leg unlabelled. It is never a mark, which only a resolved call is.
_WRITE_NAMES: Final = frozenset(name for _, name in WRITES)
# What a leg reaches before any write, by its rule: functions, each where it is defined.
MARKS: Final[Mapping[LegRule, frozenset[Fn]]] = {
    "labels": COMPUTATION,
    "skips_mirror_documents": COMPUTATION,
    # The removals (`removals_of`) or the whole label (`joined`) of the rows it was built
    # from.
    "carries": frozenset(
        {
            ("server.memory.domain.labels", "removals_of"),
            ("server.memory.domain.labels", "joined"),
        }
    ),
    # Each leaves out a source row that carries a label or a removal.
    "skips_shadow": frozenset(
        {
            (_LABELS, "derive_from"),
            ("server.memory.store.summary_sources", "verified_summary_batch"),
        }
    ),
    "no_content": frozenset(),
}
# The leg rules a worker's census rule allows its leg: a `union` worker labels what it
# derives, or carries its sources' labels.
CENSUS_LEG_RULES: Final[Mapping[DerivationRule, frozenset[LegRule]]] = {
    "union": frozenset({"labels", "carries"}),
    "skips_shadow": frozenset({"skips_shadow"}),
}


class _Call(NamedTuple):
    """A call in a server function, as a walk reads it: where it starts, the name it calls
    (`f`, or the `f` of `m.f`), the name it is called on (`m`; '' for `f()`, None for any
    other receiver) and whether it is a dry run (`_dry_run`)."""

    at: Position
    name: str
    receiver: str | None
    dry_run: bool


@dataclass(frozen=True, slots=True)
class _Module:
    """One server module: its file, the calls of each top-level function in the order
    they run, each name an import anywhere in it binds (to the module and the name it
    holds there, None for a module bound itself), and where each function first inserts
    into a content table. Its syntax tree is not kept."""

    rel: str
    functions: Mapping[str, tuple[_Call, ...]]
    imports: Mapping[str, tuple[str, str | None]]
    inserts: Mapping[str, Position]


def _inserts(tree: ast.Module, rel: str) -> dict[str, Position]:
    """Where each top-level function of the module `tree` (at `rel`) first inserts into a
    content table: a statement in its body or in a function nested in it, or where it
    names a module constant that holds one, or that is built from one or from a call of a
    function that inserts."""
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
    assigns = [
        (n, n.value)
        for n in tree.body
        if isinstance(n, ast.Assign | ast.AnnAssign) and n.value is not None
    ]
    out: dict[str, Position] = {}
    held: set[str] = set()

    def charge(name: str, at: Position) -> None:
        out[name] = min(at, out.get(name, at))

    for node, _ in statements(tree, rel, CONTENT_TABLES):
        at = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        top = next(n for n in tree.body if n.lineno <= at[0] <= (n.end_lineno or n.lineno))
        if isinstance(top, ast.FunctionDef | ast.AsyncFunctionDef):
            charge(top.name, at)
        else:
            held |= _assigned(top)
    while held:
        for fn in functions:
            for n in ast.walk(fn):
                if isinstance(n, ast.Name) and n.id in held:
                    charge(fn.name, (n.lineno, n.col_offset))
        known = held | out.keys()
        grown = {
            name
            for a, value in assigns
            if any(isinstance(n, ast.Name) and n.id in known for n in ast.walk(value))
            for name in _assigned(a) - held
        }
        if not grown:
            break
        held |= grown
    return out


def _assigned(node: ast.stmt) -> set[str]:
    """The names a module-level assignment binds; none for another statement."""
    targets = (
        node.targets
        if isinstance(node, ast.Assign)
        else [node.target]
        if isinstance(node, ast.AnnAssign)
        else []
    )
    return {t.id for t in targets if isinstance(t, ast.Name)}


def _absolute(package: str, module: str | None, level: int) -> str:
    """The module an import names, a relative one resolved from `package`."""
    if not level:
        return module or ""
    parts = package.split(".")[: len(package.split(".")) - level + 1]
    return ".".join([*parts, *([module] if module else [])])


class CallGraph:
    """The server modules under `root`, and the server function each call in them names:
    `f()` for a function its module defines or imports by name (through re-exports), and
    `m.f()` for one of a module it imports. A method call is not followed."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._modules: dict[str, _Module | None] = {}
        self._calls: dict[Fn, tuple[tuple[_Call, Fn | None], ...]] = {}

    def module(self, name: str) -> _Module | None:
        if name not in self._modules:
            self._modules[name] = self._load(name)
        return self._modules[name]

    def _load(self, name: str) -> _Module | None:
        if name.partition(".")[0] != "server":
            return None
        base = self.root / name.replace(".", "/")
        path = base.with_suffix(".py")
        if not path.is_file():
            path = base / "__init__.py"
            if not path.is_file():
                return None
        rel = str(path.relative_to(self.root))
        source = path.read_text()
        tree = ast.parse(source)
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        imports: dict[str, tuple[str, str | None]] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                held = _absolute(package, node.module, node.level)
                imports.update({a.asname or a.name: (held, a.name) for a in node.names})
            elif isinstance(node, ast.Import):
                imports.update({a.asname: (a.name, None) for a in node.names if a.asname})
        # A module that never names `dry_run` makes no dry run.
        dry_runs = "dry_run" in source
        functions = {
            n.name: _calls_of(n, dry_runs)
            for n in tree.body
            if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        inserts = _inserts(tree, rel) if may_insert(source, imports.values(), self.root) else {}
        return _Module(rel, functions, imports, inserts)

    def function(self, module: str, name: str, hops: int = 4) -> Fn | None:
        """`name` as `module` binds it: a function it defines, or one it imports from
        another server module; None for anything else."""
        m = self.module(module)
        if m is None:
            return None
        if name in m.functions:
            return module, name
        source, held = m.imports.get(name, ("", None))
        return self.function(source, held, hops - 1) if held and hops else None

    def callee(self, module: str, call: _Call) -> Fn | None:
        """The server function `call`, made in `module`, names; None for another call."""
        if call.receiver == "":
            return self.function(module, call.name)
        if call.receiver is None:
            return None
        m = self.module(module)
        source, held = m.imports.get(call.receiver, ("", None)) if m else ("", None)
        target = f"{source}.{held}" if held else source
        return self.function(target, call.name) if self.module(target) else None

    def calls(self, fn: Fn) -> tuple[tuple[_Call, Fn | None], ...]:
        """The calls in `fn`, a function of a server module, in the order they run, each
        with the server function it names (`callee`): resolved once, as every walk enters
        the same functions."""
        if fn not in self._calls:
            module = self.module(fn[0])
            assert module is not None
            self._calls[fn] = tuple((c, self.callee(fn[0], c)) for c in module.functions[fn[1]])
        return self._calls[fn]


def _calls_of(fn: ast.FunctionDef | ast.AsyncFunctionDef, dry_runs: bool) -> tuple[_Call, ...]:
    """The calls in `fn`, nested functions included, in the order they run; `dry_runs`:
    whether its module names `dry_run`, without which no call is a dry run."""
    calls = (_call(n, dry_runs) for n in ast.walk(fn) if isinstance(n, ast.Call))
    return tuple(sorted(calls, key=lambda c: c.at))


def _call(node: ast.Call, dry_runs: bool) -> _Call:
    func = node.func
    at, dry = (node.lineno, node.col_offset), dry_runs and _dry_run(node)
    if isinstance(func, ast.Name):
        return _Call(at, func.id, "", dry)
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
        return _Call(at, func.attr, func.value.id, dry)
    return _Call(at, getattr(func, "attr", ""), None, dry)


def _dry_run(call: ast.Call) -> bool:
    """Whether a write entry is called as a dry run, which writes nothing: `dry_run=True`,
    or an input copied with `{"dry_run": True}`."""

    def true(node: ast.expr | None) -> bool:
        return isinstance(node, ast.Constant) and node.value is True

    return any(
        (isinstance(n, ast.keyword) and n.arg == "dry_run" and true(n.value))
        or (
            isinstance(n, ast.Dict)
            and any(
                isinstance(k, ast.Constant) and k.value == "dry_run" and true(v)
                for k, v in zip(n.keys, n.values, strict=True)
            )
        )
        for n in ast.walk(call)
    )


@dataclass(slots=True)
class Reach:
    """What a walk from a leg's function found: each function it calls, at the place of
    its first call in the walk; each insert into a content table, whether a mark came
    before it; and the most calls left with which it entered each function."""

    first: dict[Fn, int] = field(default_factory=dict)
    inserts: list[tuple[Site, bool]] = field(default_factory=list)
    depth: dict[Fn, int] = field(default_factory=dict)

    def reached(self, fns: Collection[Fn]) -> int | None:
        """The place of the first call of any of `fns`; None for none."""
        return min((self.first[f] for f in fns if f in self.first), default=None)


def walk(graph: CallGraph, start: Fn, marks: Collection[Fn], depth: int = DEPTH) -> Reach:
    """The calls reached from `start` in the order they run within each function, a callee
    before the calls after it. A function is entered again when a call reaches it with
    more calls left than it was entered with, so a write below one first reached at the
    limit is still found by a shorter path. A call of a write entry (`WRITES`) is a write
    where it is made, unless it is a dry run, and is not entered."""
    out = Reach()

    def visit(fn: Fn, depth: int, marked: bool) -> bool:
        out.depth[fn] = depth
        module = graph.module(fn[0])
        assert module is not None
        insert = module.inserts.get(fn[1])
        for call, target in graph.calls(fn):
            if insert is not None and call.at > insert:
                out.inserts.append(((module.rel, fn[1]), marked))
                insert = None
            if target is not None:
                out.first.setdefault(target, len(out.first))
            if target in marks:
                marked = True
            elif target in WRITES or (target is None and call.name in _WRITE_NAMES):
                if not call.dry_run:
                    out.inserts.append(((module.rel, fn[1]), marked))
            elif target is not None and depth - 1 > out.depth.get(target, -1):
                marked = visit(target, depth - 1, marked)
        if insert is not None:
            out.inserts.append(((module.rel, fn[1]), marked))
        return marked

    visit(start, depth, False)
    return out


def _names(fns: Collection[Fn]) -> str:
    return ", ".join(sorted(".".join(f) for f in fns))


def problems(graph: CallGraph, leg: DerivationLeg) -> list[str]:
    """What a walk of `leg` finds against its rule; none for a leg that labels as its rule
    says."""
    if graph.function(leg.module, leg.function) != (leg.module, leg.function):
        return [f"{leg.name}: {leg.module} defines no function {leg.function}"]
    marks = MARKS[leg.rule]
    reach = walk(graph, (leg.module, leg.function), marks)
    out = [] if leg.reason.strip() else [f"{leg.name}: no reason"]
    if marks and reach.reached(marks) is None:
        out.append(f"{leg.name}: reaches none of {_names(marks)}")
    computed = reach.reached(COMPUTATION)
    if computed is not None and leg.rule not in ("labels", "skips_mirror_documents"):
        out.append(f"{leg.name}: reaches the label computation, so its rule is labels")
    guard = reach.first.get(MIRROR_GUARD)
    if leg.rule == "skips_mirror_documents" and (
        guard is None or (computed is not None and guard > computed)
    ):
        out.append(f"{leg.name}: leaves no mirror's document out before its label")
    # A function entered again records its writes again.
    out += [
        f"{leg.name}: {rel} {fn} writes a content row before {leg.rule} holds"
        for (rel, fn), marked in dict.fromkeys(reach.inserts)
        if not marked
    ]
    return out


@pytest.fixture(scope="module")
def graph() -> CallGraph:
    """The server tree's call graph, built once for the walks over it, which parse about
    1,200 modules, and dropped after the module's last test."""
    return CallGraph(ROOT)


@pytest.mark.slow
def test_every_leg_labels_as_its_rule_says(graph: CallGraph) -> None:
    assert [p for leg in DERIVATION_LEGS for p in problems(graph, leg)] == []


def test_each_leg_is_named_once() -> None:
    names = [leg.name for leg in DERIVATION_LEGS]
    assert len(names) == len(set(names))


def test_every_worker_that_derives_rows_has_a_leg() -> None:
    deriving = {w for w, (rule, _) in DERIVATION_CENSUS.items() if rule in CENSUS_LEG_RULES}
    assert sorted(deriving - {leg.name for leg in DERIVATION_LEGS}) == []


def test_a_workers_leg_takes_a_rule_its_census_rule_allows() -> None:
    """Fails when a worker's leg and its census row disagree on how it labels: a leg
    registered for a worker the census calls `no_content`, or a `skips_shadow` worker
    whose leg computes labels."""
    wrong = [
        f"{leg.name}: {leg.rule}, but the census says {DERIVATION_CENSUS[leg.name][0]}"
        for leg in DERIVATION_LEGS
        if leg.name in DERIVATION_CENSUS
        and leg.rule not in CENSUS_LEG_RULES.get(DERIVATION_CENSUS[leg.name][0], ())
    ]
    assert wrong == []


def writes_content(graph: CallGraph, start: Fn) -> bool:
    """Whether a walk from `start`, `WORKER_DEPTH` calls deep, reaches a write of a content
    row."""
    return bool(walk(graph, start, (), WORKER_DEPTH).inserts)


@pytest.mark.slow
def test_a_worker_whose_pass_writes_content_rows_is_not_no_content(graph: CallGraph) -> None:
    """Fails on a worker the census calls `no_content` whose pass reaches a write of a
    labelled or dependent row, in its own package or in a module it calls: a step that
    derives rows needs a rule that says how they are labelled."""
    writing = []
    for w in registry._WORKERS:
        start = graph.function(w.module, w.pass_attr)
        assert start is not None, f"{w.name}: {w.module} defines no {w.pass_attr}"
        if DERIVATION_CENSUS[w.name][0] == "no_content" and writes_content(graph, start):
            writing.append(w.name)
    assert writing == []


def test_the_mining_leg_labels_each_decision() -> None:
    [leg] = [leg for leg in DERIVATION_LEGS if leg.function == "extract_document"]
    assert leg.module == "server.memory.app.decision_extract"
    assert leg.rule in {"labels", "skips_mirror_documents"}


@pytest.mark.slow
def test_every_insert_under_a_workers_package_is_in_a_leg_or_a_carry(graph: CallGraph) -> None:
    entered = set()
    for leg in DERIVATION_LEGS:
        entered |= walk(graph, (leg.module, leg.function), MARKS[leg.rule]).depth.keys()
    in_legs = {(graph.module(m).rel, f) for m, f in entered}  # type: ignore[union-attr]
    found: set[Site] = set()
    for path in sorted({*ROOT.glob("server/workers/*.py"), *ROOT.glob("server/*/workers/*.py")}):
        found |= sites(path.read_text(), str(path.relative_to(ROOT)), CONTENT_TABLES)[0]
    carries = {site for site, why in CONTENT_SITES.items() if why.startswith("carry:")}
    assert sorted(found - in_legs - carries) == []


# --- The walk on synthetic legs ----------------------------------------------------------

_HELPER = """
from server.memory.app import labels


async def label_of(org, target, rows):
    return await labels.derive_label(org, target, rows)
"""


# The modules a synthetic leg calls into, each defining what the walk resolves a mark or a
# write entry to.
_STUBS: Final = {
    "memory/app/labels.py": """
async def label_for_write(ctx, write): ...
async def derive_label(org, target, sources): ...
def derive_from(worker, rows, *, gated): ...
""",
    "memory/domain/labels.py": "def removals_of(rows): ...\ndef joined(*labels): ...\n",
    "memory/app/write.py": "async def handle_memory_set(write, *, dry_run=False): ...\n",
    "core/naming.py": "def is_mirror_name(namespace): ...\n",
    # A function that bears a mark's name and carries no label column.
    "knowledge/domain/hidden_text.py": "def removals_of(prior, content): ...\n",
}


def _synthetic(tmp_path: Path, source: str) -> CallGraph:
    """A tree holding the leg module `server.synthetic.leg`, its helper
    `server.synthetic.helper` and the modules it calls into (`_STUBS`)."""
    for rel, text in {**_STUBS, "synthetic/helper.py": _HELPER, "synthetic/leg.py": source}.items():
        path = tmp_path / "server" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return CallGraph(tmp_path)


def _leg(rule: LegRule) -> DerivationLeg:
    return DerivationLeg("synthetic", "server.synthetic.leg", "derive", rule, "a fixture")


_UNLABELLED = """
async def derive(ch, rows):
    await ch.insert("loom.memory", [summary(rows)])
"""


def _unmarked(rule: LegRule) -> str:
    return f"synthetic: server/synthetic/leg.py derive writes a content row before {rule} holds"


def test_a_leg_that_writes_memory_without_the_label_fails(tmp_path: Path) -> None:
    graph = _synthetic(tmp_path, _UNLABELLED)
    assert problems(graph, _leg("labels")) == [
        f"synthetic: reaches none of {_names(COMPUTATION)}",
        _unmarked("labels"),
    ]
    assert problems(graph, _leg("no_content")) == [_unmarked("no_content")]


@pytest.mark.parametrize(
    "source",
    [
        # An insert in a function the leg's function nests, run as the gather pattern runs it.
        """
async def derive(ch, rows):
    async def one(row):
        await ch.insert("loom.memory", [row])

    await gather(*(one(r) for r in rows))
""",
        # A statement held in a module constant, and in one built from it.
        """
_COPY = "INSERT INTO loom.memory SELECT * FROM loom.memory WHERE org = {org:String}"
_COPY_ONE = f"{_COPY} AND memory_key = {{key:String}}"


async def derive(ch, org, key):
    await ch.command(_COPY_ONE, {"org": org, "key": key})
""",
        # A write entry, which stores the row its caller gives it.
        """
from server.memory.app.write import handle_memory_set


async def derive(rows):
    await handle_memory_set(summary(rows))
""",
    ],
    ids=["nested", "constant", "entry"],
)
def test_a_write_the_leg_reaches_another_way_is_seen(tmp_path: Path, source: str) -> None:
    """Fails when the walk misses a write of a leg's function that sits in a closure, in a
    module constant it runs or behind a write entry: such a leg would pass unlabelled."""
    graph = _synthetic(tmp_path, source)
    assert _unmarked("labels") in problems(graph, _leg("labels"))
    assert writes_content(graph, ("server.synthetic.leg", "derive"))


def test_a_module_is_searched_for_inserts_only_where_it_may_hold_one(tmp_path: Path) -> None:
    """Fails when the walk skips the insert search in a module where it would find one: a
    module whose text names no insert may still run a statement it imports as a constant
    of another server module."""
    statements = tmp_path / "server" / "synthetic" / "statements.py"
    statements.parent.mkdir(parents=True)
    statements.write_text(
        'NEXT = "INSERT INTO loom.memory SELECT * FROM loom.memory"\n'
        'READ = "SELECT * FROM loom.memory"\n\n\n'
        "def joined(kind, key):\n"
        "    return kind + key\n"
    )
    module = "server.synthetic.statements"

    def may(source: str, name: str | None) -> bool:
        return may_insert(source, [(module, name)], tmp_path)

    assert not may("rows = await read(ch)\n", None)
    assert may_insert("await ch.insert(table, rows)\n", [], tmp_path)
    assert may("await conn.fetchval(NEXT)\n", "NEXT")
    assert not may("await conn.fetch(READ)\n", "READ")
    assert not may("joined(kind, key)\n", "joined")


def test_a_dry_run_of_a_write_entry_writes_nothing(tmp_path: Path) -> None:
    source = """
from server.memory.app.write import handle_memory_set


async def derive(write):
    await handle_memory_set(write.model_copy(update={"dry_run": True}))
    await handle_memory_set(write, dry_run=True)
"""
    graph = _synthetic(tmp_path, source)
    assert problems(graph, _leg("no_content")) == []
    assert not writes_content(graph, ("server.synthetic.leg", "derive"))


def test_a_leg_labelled_through_a_helper_before_its_insert_passes(tmp_path: Path) -> None:
    source = """
from server.synthetic.helper import label_of


async def derive(ch, org, target, rows):
    label = await label_of(org, target, rows)
    await ch.insert("loom.memory", [summary(rows, label)])
"""
    assert problems(_synthetic(tmp_path, source), _leg("labels")) == []


def test_a_label_computed_after_the_insert_fails(tmp_path: Path) -> None:
    source = """
from server.synthetic import helper


async def derive(ch, org, target, rows):
    await ch.insert("loom.memory", [summary(rows)])
    await helper.label_of(org, target, rows)
"""
    assert problems(_synthetic(tmp_path, source), _leg("labels")) == [_unmarked("labels")]


def test_a_mirror_skip_needs_its_guard_before_the_label(tmp_path: Path) -> None:
    labelled = """
from server.core import naming
from server.synthetic.helper import label_of


async def derive(org, namespace, rows):
    {guard}
    return await label_of(org, namespace, rows)
"""
    unguarded = _synthetic(tmp_path, labelled.format(guard="pass"))
    assert problems(unguarded, _leg("skips_mirror_documents")) == [
        "synthetic: leaves no mirror's document out before its label"
    ]
    guarded = labelled.format(guard="if naming.is_mirror_name(namespace): return None")
    assert problems(_synthetic(tmp_path / "g", guarded), _leg("skips_mirror_documents")) == []


@pytest.mark.parametrize("rule", ["carries", "skips_shadow", "no_content"])
def test_a_leg_that_computes_a_label_is_registered_labels(tmp_path: Path, rule: LegRule) -> None:
    source = """
from server.memory.app import labels
from server.memory.domain.labels import removals_of


async def derive(org, target, rows):
    rows = labels.derive_from("w", rows, gated=True)
    return removals_of(rows), await labels.derive_label(org, target, rows)
"""
    assert "synthetic: reaches the label computation, so its rule is labels" in problems(
        _synthetic(tmp_path, source), _leg(rule)
    )


@pytest.mark.parametrize(
    ("module", "found"),
    [
        ("server.memory.domain.labels", []),
        (
            "server.knowledge.domain.hidden_text",
            [f"synthetic: reaches none of {_names(MARKS['carries'])}", _unmarked("carries")],
        ),
    ],
)
def test_a_carry_is_the_label_modules_function_not_its_namesake(
    tmp_path: Path, module: str, found: list[str]
) -> None:
    """Fails when a mark is matched by its name alone: a carries leg that calls another
    module's `removals_of` would pass while it carries no label column."""
    source = f"""
from {module} import removals_of


async def derive(ch, rows):
    removals = removals_of(rows)
    await ch.insert("loom.memory", [summary(rows, removals)])
"""
    assert problems(_synthetic(tmp_path, source), _leg("carries")) == found


def test_a_write_below_a_function_first_reached_at_the_limit_is_seen(tmp_path: Path) -> None:
    """Fails when a function first entered with no calls left is not entered again from a
    shorter path: the write below it would never be seen, whatever the order of the calls
    that reach it."""
    source = """
async def derive(ch, rows):
    await far(ch, rows)
    await store(ch, rows)


async def far(ch, rows):
    await store(ch, rows)


async def store(ch, rows):
    await insert_rows(ch, rows)


async def insert_rows(ch, rows):
    await ch.insert("loom.memory", rows)
"""
    graph = _synthetic(tmp_path, source)
    # derive -> far -> store reaches `store` with no calls left; derive -> store with one.
    reach = walk(graph, ("server.synthetic.leg", "derive"), (), depth=2)
    assert reach.inserts == [(("server/synthetic/leg.py", "insert_rows"), False)]
    assert reach.depth[("server.synthetic.leg", "store")] == 1
