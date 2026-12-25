"""The mechanisms the fault gate covers: one row each, with what it protects, where its
code is, main's tests that already exercise it under failure, and the gate's cases that
fill what they lack.

Each row names its cases per profile, and where a mode documents a weaker guarantee than
the Postgres authority's, the bound its profile checks in its place.

`check(root)` names what is wrong with the census against a source tree: an anchor that no
longer exists, a row with no case and no reason, a profile the gate does not run or a case
its profile's timeline does not run, and a mechanism the tree has and the census lacks (an
UNLOGGED table or a `loom.*_deliveries` table in schemas/pg_migrations, a value of the
erasure ScopeType). A mechanism that is added later adds its row and its case in its own
change. Org move has no row: it has no design yet (docs/architecture/cells.md, "An org stays
in its cell").

Content shards add three triggers: every table the content-shard schema's migrations create
and no later one drops, every lease kind a content module declares in its `LEASE_KINDS`
tuple, which a content module that imports server/core/leases.py must assign, and every
worker of server/workers/registry.py whose module is a content module or imports one. A
content module is a module of server/ that imports the content directory, which every path
to a shard reads. Each needs a fault case of the content profile that lists it (cases.py),
or a row: one naming the change whose case will cover it (`owner`), or one saying why no
case is needed (`reason`). A case of the owner replaces an owner row. A mechanism the plan
gives to one owner (cases.OWNED) needs that owner's case or row, and other owners' cases
may list it too. Several passes hold no lease of their own, so the worker list is what
makes them visible.
"""

from __future__ import annotations

import ast
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from scripts.gates.testsupport.fault_gate import cases as content_cases
from scripts.gates.testsupport.fault_gate import schedule
from scripts.gates.testsupport.fault_gate.schedule import CASES, PROFILES


@dataclass(frozen=True)
class Mechanism:
    name: str
    protects: str
    # Code anchors: a path, or `path::symbol` for a name the file defines.
    code: tuple[str, ...]
    # Main's tests that already cover the mechanism under failure (paths).
    tests: tuple[str, ...]
    # Profile (schedule.PROFILES) -> the gate's cases (schedule.CASES) whose runs in that
    # profile cover it.
    cases: Mapping[str, tuple[str, ...]]
    # The Postgres tables the row stands for, as `loom.<name>`.
    tables: tuple[str, ...] = ()
    # The erasure scope type the row stands for.
    scope: str = ""
    # The weaker guarantee a mode documents for it, which that profile checks instead.
    bound: str = ""
    # The content-shard tables, lease kinds and workers the row stands for.
    shard_tables: tuple[str, ...] = ()
    leases: tuple[str, ...] = ()
    workers: tuple[str, ...] = ()
    # A row no case covers yet: the change whose case will (a key of cases.PLAN), or why the
    # mechanism needs no case.
    owner: str = ""
    reason: str = ""


_PG = ("postgres",)
_REPLICATED = ("postgres", "clickhouse")


def _on(profiles: tuple[str, ...], *cases: str) -> dict[str, tuple[str, ...]]:
    """The same cases in each of `profiles`."""
    return {p: cases for p in profiles}


_DRILLS = (
    "tests/integration/test_pg_online_index_durability.py",
    "tests/integration/test_cell_restore_durability.py",
    "tests/integration/test_cell_place_durability.py",
)
_REPLICAS = (
    "tests/integration/test_two_replica_recovery.py",
    "tests/integration/test_governance_journal_replicas.py",
)
_PROXY = (
    "tests/integration/test_ch_fault_injection.py",
    "tests/integration/test_graph_retirement_chaos.py",
    "tests/integration/test_past_time_faults.py",
)
_SAGA = (
    "server/erasure/app/saga.py::run_erasure_detached",
    "server/erasure/app/saga_steps.py",
    "server/erasure/workers/recovery.py",
    "server/erasure/store/census.py::residue_census",
)
_DELIVERY = "server/memory/app/pg_delivery.py::deliver_namespace"


def _delivery(table: str, migration: str, tests: tuple[str, ...]) -> Mechanism:
    return Mechanism(
        name=table.removeprefix("loom."),
        protects="what a Postgres commit still owes ClickHouse, sent once and fenced",
        code=(f"schemas/pg_migrations/{migration}", _DELIVERY),
        tests=tests,
        cases=_on(_PG, "F1a", "F1b", "F2", "F3", "F5", "R"),
        tables=(table,),
    )


def _saga(scope: str, tests: tuple[str, ...], *, during: bool) -> Mechanism:
    """F4 erases every scope type in the profiles that run it; `during`: the quiet
    erasures sent while a fault holds erase this one too."""
    cases: dict[str, tuple[str, ...]] = {}
    for profile in PROFILES:
        faults = schedule.erased_during(profile) if during else ()
        if "F4" in schedule.cases(profile):
            faults = ("F4", *faults)
        if faults:
            cases[profile] = (*faults, "I2")
    return Mechanism(
        name=f"erasure saga ({scope})",
        protects="no row of an erased scope stays or comes back",
        code=(*_SAGA, "server/erasure/api/erasure.py::ScopeType"),
        tests=("tests/integration/test_erasure.py", *tests),
        cases=cases,
        scope=scope,
    )


MECHANISMS: tuple[Mechanism, ...] = (
    Mechanism(
        name="memory journal",
        protects="an acknowledged memory commit is kept and published in order",
        code=("schemas/pg_migrations/042_memory_journal.sql", _DELIVERY),
        tests=("tests/integration/test_pg_journal_partitions.py", *_DRILLS),
        cases=_on(_PG, "F1a", "F1b", "F5", "I1", "R"),
        tables=("loom.memory_journal",),
    ),
    _delivery(
        "loom.memory_deliveries",
        "001_memory_authority.sql",
        ("tests/integration/test_pg_durable_publish.py", "tests/integration/test_pg_lanes.py"),
    ),
    _delivery(
        "loom.knowledge_deliveries",
        "002_knowledge_documents.sql",
        ("tests/integration/test_pg_sealed_documents.py",),
    ),
    _delivery(
        "loom.content_deliveries",
        "068_content_deliveries.sql",
        ("tests/integration/test_content_deliveries.py",),
    ),
    _delivery(
        "loom.mirror_deliveries",
        "079_mirror_deliveries.sql",
        ("tests/integration/test_pg_mirrors_pg.py",),
    ),
    _delivery(
        "loom.summary_deliveries",
        "057_summary_deliveries.sql",
        ("tests/integration/test_pg_authority.py",),
    ),
    Mechanism(
        name="vector stage",
        protects="a version's vectors reach ClickHouse, or a stub is sent and embedded again",
        code=("schemas/pg_migrations/042_memory_journal.sql", "server/memory/app/pg_delivery.py"),
        tests=("tests/integration/test_pg_delivery_barrier.py",),
        cases=_on(_PG, "F1a", "F1b", "F7", "R"),
        tables=("loom.memory_vector_stage",),
    ),
    Mechanism(
        name="publication lanes and lease",
        protects="one sender per lane; a late send is refused, a lapsed claim is sent again",
        code=(
            "server/memory/app/pg_lanes.py::Lanes",
            "server/core/pg_lease.py::PublicationPending",
            "server/core/rmt_carry.py",
        ),
        tests=("tests/integration/test_pg_lanes.py", *_PROXY),
        cases=_on(_PG, "F2", "F3", "F5", "R"),
    ),
    Mechanism(
        name="confirmed publication",
        protects="a row is served only once every replica shows it",
        code=(
            "server/core/unconfirmed.py::marker",
            "server/memory/store/visibility.py::confirm",
            "server/memory/store/visibility.py::sweep",
            "server/memory/app/pg_delivery.py::_sweep",
        ),
        tests=("tests/integration/test_pg_delivery_barrier.py", *_REPLICAS),
        cases=_on(_PG, "F2", "F3", "F8a", "I2", "R"),
        tables=("loom.memory_unconfirmed",),
    ),
    Mechanism(
        name="read barrier",
        protects="a read sees every write acknowledged before it began",
        code=("server/memory/store/pg_memory.py::barrier",),
        tests=("tests/integration/test_pg_delivery_barrier.py",),
        cases=_on(_PG, "F2", "F8a", "I1"),
    ),
    Mechanism(
        name="head validation",
        protects="a search hit is served only at its Postgres head's version",
        code=("server/memory/app/search/pg_validation.py::stale_flags",),
        tests=("tests/integration/test_pg_validation_probes.py",),
        cases=_on(_PG, "F2", "F3", "I1", "I2"),
    ),
    Mechanism(
        name="write admission",
        protects="a write's conflict check sees what was published before it",
        code=("server/memory/app/pg_admission.py::wait_confirmed",),
        tests=("tests/integration/test_pg_commit_generation.py",),
        cases=_on(_PG, "F2", "F5", "I1"),
    ),
    Mechanism(
        name="fenced leases and the election fence",
        protects="one workers holder at a time; a stale term's leader write matches nothing",
        code=(
            "server/core/leases.py",
            "server/core/election_fence.py::fence",
            "schemas/pg_migrations/045_leases.sql",
        ),
        tests=(
            "tests/integration/test_election_fence_pg.py",
            "tests/integration/test_lease_rows_pg.py",
            "tests/integration/test_lease_wave_live_ch.py",
        ),
        cases=_on(_REPLICATED, "F5", "F6"),
        tables=("loom.leases",),
        bound=(
            "ClickHouse-only holds a lease as a KeeperMap key, which has no fencing token: a"
            " statement a deposed holder sent still lands (server/core/leases.py). F6 releases"
            " the held statements after a takeover and judges the invariants, not the"
            " stale-term check"
        ),
    ),
    Mechanism(
        name="write fence",
        protects=(
            "a ClickHouse-only write never lands beneath a delete; a leased send that starts"
            " past its deadline writes nothing"
        ),
        code=(
            "server/core/lease_writes.py::fenced",
            "server/memory/app/write_fence.py",
            "server/core/ch.py::start_guard",
        ),
        tests=(
            "tests/integration/test_fence_admission_live_ch.py",
            "tests/integration/test_carry_fence_live_ch.py",
            *_PROXY,
        ),
        cases={"clickhouse": ("F2", "F5", "I1"), "lite": ("F5", "I1")},
    ),
    Mechanism(
        name="one replica per deployment",
        protects=(
            "every process reads the replica that acknowledged its writes; a replica lost and"
            " started again catches up to them"
        ),
        code=(
            "server/cli/doctor.py::_doctor_replica_consistency_check",
            "server/core/ch_writes.py::committed_insert_settings",
        ),
        tests=_REPLICAS,
        cases=_on(("clickhouse",), "F8a", "F8b", "I1", "R"),
    ),
    Mechanism(
        name="Lite engine directory",
        protects="an acknowledged write survives a crash of the one Lite process",
        code=("server/core/chdb.py::prepare",),
        tests=("tests/unit/test_chdb.py",),
        cases=_on(("lite",), "F5", "I1"),
    ),
    Mechanism(
        name="org scan slots",
        protects="an org's searches hold at most its slots; a failover empties them",
        code=("schemas/pg_migrations/043_org_scan_slots.sql", "server/core/scan_slots.py"),
        tests=("tests/integration/test_org_scan_slots_pg.py",),
        cases=_on(_PG, "F1a", "F1b"),
        tables=("loom.org_scan_slots",),
    ),
    _saga("user_id", ("tests/integration/test_erasure_memory_principals.py",), during=True),
    _saga("namespace", ("tests/integration/test_erasure_replicated_ch.py",), during=True),
    _saga("namespace_list", ("tests/integration/test_namespace_erasure_shadow.py",), during=False),
    _saga("session", ("tests/integration/test_pg_threads_pg.py",), during=True),
    _saga("speaker", ("tests/integration/test_speaker_erasure.py",), during=False),
    Mechanism(
        name="compaction",
        protects="an erased row's parts are rewritten without it",
        code=("server/erasure/store/reclaim.py", "server/erasure/workers/reclaim.py"),
        tests=("tests/integration/test_erasure_compaction_pass_ch.py",),
        cases=_on(_REPLICATED, "F4", "I2"),
    ),
    Mechanism(
        name="org deletion",
        protects="a deleted org's rows are erased after the stop wait",
        code=(
            "server/erasure/app/org_delete.py::stop_bound_s",
            "server/erasure/store/org_scope.py",
            "server/erasure/store/org_deletions.py",
        ),
        tests=("tests/integration/test_election_fence_pg.py",),
        cases=_on(_REPLICATED, "F4", "I2"),
    ),
    Mechanism(
        name="content-key retirement",
        protects="an erased content key's old wrap is deleted",
        code=("server/core/content_keys.py", "server/erasure/store/key_retirement.py"),
        tests=("tests/integration/test_pg_content_keys.py",),
        cases=_on(_PG, "F4", "I2"),
    ),
    Mechanism(
        name="router directory",
        protects="every org op goes through the router; an org is placed once",
        code=("server/router/app.py", "server/identity/app/orgs.py"),
        tests=("tests/integration/test_router_directory_pg.py",),
        cases=_on(_PG, "F1a", "F1b", "F4", "I3"),
    ),
    Mechanism(
        name="restore reconcile",
        protects="an unconfirmed failover is reconciled before Loom starts again",
        code=("server/cli/restore.py",),
        tests=("tests/integration/test_restore_reconcile.py", *_DRILLS),
        cases=_on(_PG, "F1b", "I1", "R"),
    ),
    # Content-shard workers no invariant rests on, which hold no lease of their own.
    Mechanism(
        name="content space pass",
        protects="storage: a partition's ciphertext whose key is already gone",
        code=(),
        tests=(),
        cases={},
        workers=("content_space",),
        reason="it touches only sealed rows whose keys are already gone",
    ),
    Mechanism(
        name="content metering",
        protects="per-namespace usage and byte quotas",
        code=(),
        tests=(),
        cases={},
        workers=("content_metering",),
        reason="it writes only usage counts, which it counts again each hour",
    ),
    Mechanism(
        name="content retired-version purge",
        protects="the retention of imported and deleted versions",
        code=(),
        tests=(),
        cases={},
        workers=("content_retired_purge",),
        reason=(
            "it deletes only versions past their retention that no hold keeps, so a purge"
            " killed midway leaves rows its next run deletes"
        ),
    ),
)

_UNLOGGED = re.compile(r"CREATE\s+UNLOGGED\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(loom\.\w+)", re.I)
_DELIVERIES = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(loom\.\w+_deliveries)\b", re.I
)


def unlogged_tables(root: Path) -> set[str]:
    return _tables(root, _UNLOGGED)


def delivery_tables(root: Path) -> set[str]:
    return _tables(root, _DELIVERIES)


def _tables(root: Path, pattern: re.Pattern[str]) -> set[str]:
    found: set[str] = set()
    for path in sorted((root / "schemas" / "pg_migrations").glob("*.sql")):
        found.update(pattern.findall(path.read_text()))
    return found


def scope_types(root: Path) -> set[str]:
    """The values of ScopeType in server/erasure/api/erasure.py."""
    tree = ast.parse((root / "server" / "erasure" / "api" / "erasure.py").read_text())
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "ScopeType" for t in node.targets)
            and isinstance(node.value, ast.Subscript)
        ):
            values = node.value.slice
            items = values.elts if isinstance(values, ast.Tuple) else [values]
            return {str(i.value) for i in items if isinstance(i, ast.Constant)}
    raise AssertionError("server/erasure/api/erasure.py no longer assigns ScopeType")


CONTENT_MIGRATIONS = "schemas/content_migrations"
# The content directory: a module of server/ that imports it is a content module.
CONTENT_DIRECTORY = "server.core.content_directory"
_LEASES = "server.core.leases"
# A content module that imports server/core/leases.py assigns this name a tuple of the lease
# kinds it takes, each a lease name's text before its first ':'.
LEASE_KINDS = "LEASE_KINDS"
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_SHARD_DDL = re.compile(
    r"\b(CREATE|DROP)\s+(?:OR\s+REPLACE\s+)?TABLE\s+(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"
    r"(?:(?:`[^`]+`|\{\w+\}|\w+)\.)?(?:`([^`]+)`|\"([^\"]+)\"|(\w+))",
    re.I,
)


def shard_tables(root: Path) -> set[str]:
    """The tables the content-shard schema's migrations create and no later one drops."""
    found: set[str] = set()
    for path in sorted((root / CONTENT_MIGRATIONS).glob("*.sql")):
        text = _COMMENT.sub("", path.read_text())
        for verb, *names in _SHARD_DDL.findall(text):
            name = next(n for n in names if n)
            if verb.upper() == "CREATE":
                found.add(name)
            else:
                found.discard(name)
    return found


def _module(root: Path, path: Path) -> str:
    return ".".join(path.relative_to(root).with_suffix("").parts)


def _imports(tree: ast.Module) -> set[str]:
    """The modules a module imports, each `from a import b` as both a and a.b."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def _assigned(tree: ast.Module, name: str) -> ast.expr | None:
    """The value a module assigns `name` at its top level, or None."""
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id == name:
            return value
    return None


def content_modules(root: Path) -> dict[str, tuple[Path, ast.Module]]:
    """The modules of server/ that import the content directory, by dotted name."""
    found: dict[str, tuple[Path, ast.Module]] = {}
    for path in sorted((root / "server").rglob("*.py")):
        text = path.read_text()
        # Only a module that names the directory can import it; most are not parsed.
        if "content_directory" not in text:
            continue
        tree = ast.parse(text)
        if CONTENT_DIRECTORY in _imports(tree):
            found[_module(root, path)] = (path, tree)
    return found


def lease_kinds(
    root: Path, modules: Mapping[str, tuple[Path, ast.Module]]
) -> tuple[set[str], list[str]]:
    """The lease kinds `modules` declare in LEASE_KINDS, and what is wrong with a module's
    declaration: missing where it imports server/core/leases.py, or not a tuple of kinds."""
    kinds: set[str] = set()
    problems: list[str] = []
    for path, tree in modules.values():
        where = path.relative_to(root)
        value = _assigned(tree, LEASE_KINDS)
        if value is None:
            if _LEASES in _imports(tree):
                problems.append(f"{where} imports {_LEASES} and assigns no {LEASE_KINDS}")
            continue
        try:
            declared = ast.literal_eval(value)
        except ValueError:
            declared = None
        if not isinstance(declared, tuple) or not all(
            isinstance(k, str) and k and ":" not in k for k in declared
        ):
            problems.append(f"{where}:{value.lineno}: {LEASE_KINDS} is not a tuple of lease kinds")
            continue
        kinds.update(declared)
    return kinds, problems


def workers(root: Path) -> dict[str, str]:
    """The rows of server/workers/registry.py's `_WORKERS`: worker name -> its module."""
    tree = ast.parse((root / "server" / "workers" / "registry.py").read_text())
    value = _assigned(tree, "_WORKERS")
    if value is None:
        raise AssertionError("server/workers/registry.py no longer assigns _WORKERS")
    assert isinstance(value, ast.Tuple)
    rows = [e for e in value.elts if isinstance(e, ast.Call) and len(e.args) >= 2]
    return {str(ast.literal_eval(e.args[0])): str(ast.literal_eval(e.args[1])) for e in rows}


def content_workers(root: Path, modules: Mapping[str, tuple[Path, ast.Module]]) -> set[str]:
    """The workers whose module is one of `modules` or imports one."""
    found: set[str] = set()
    for name, module in workers(root).items():
        if module in modules:
            found.add(name)
            continue
        path = root / Path(*module.split(".")).with_suffix(".py")
        if path.is_file() and _imports(ast.parse(path.read_text())) & set(modules):
            found.add(name)
    return found


def content_mechanisms(root: Path) -> tuple[set[tuple[str, str]], list[str]]:
    """The content mechanisms in the tree as (kind, name), and what is wrong with a content
    module's lease kinds."""
    modules = content_modules(root)
    kinds, problems = lease_kinds(root, modules)
    found = {("table", t) for t in shard_tables(root)}
    found |= {("lease", k) for k in kinds}
    found |= {("worker", w) for w in content_workers(root, modules)}
    return found, problems


def _content_keys(
    tables: Iterable[str], leases: Iterable[str], names: Iterable[str]
) -> list[tuple[str, str]]:
    return [
        *(("table", t) for t in tables),
        *(("lease", k) for k in leases),
        *(("worker", w) for w in names),
    ]


def check_content(
    root: Path,
    mechanisms: tuple[Mechanism, ...],
    registered: Iterable[content_cases.Case],
) -> list[str]:
    """What the content census lacks: a content mechanism with no case or row, an owner row
    that stands for no content mechanism, a row a case replaced, and an owner (the plan's
    or the one its row names) with no case covering its mechanism."""
    found, problems = content_mechanisms(root)
    by_case: dict[tuple[str, str], list[content_cases.Case]] = defaultdict(list)
    for case in registered:
        for key in _content_keys(case.tables, case.leases, case.workers):
            by_case[key].append(case)
    by_row: dict[tuple[str, str], list[Mechanism]] = defaultdict(list)
    for m in mechanisms:
        keys = _content_keys(m.shard_tables, m.leases, m.workers)
        for key in keys:
            by_row[key].append(m)
        if not m.owner:
            continue
        if m.owner not in content_cases.PLAN:
            problems.append(f"{m.name}: owner {m.owner} has no cases in the plan")
        if m.reason:
            problems.append(f"{m.name}: names both an owner and a reason")
        if not keys:
            problems.append(f"{m.name}: names an owner but no shard table, lease kind or worker")
    for key in sorted(found | set(by_case) | set(by_row)):
        what = " ".join(key)
        covering = by_case.get(key, [])
        rows = by_row.get(key, [])
        owner = content_cases.OWNED.get(key)
        for row in rows:
            if owner and row.owner != owner:
                problems.append(f"{what}: row {row.name} must name {owner}, whose case covers it")
        # Other owners' cases may list the mechanism too, beside one of its owner's.
        owners = {owner} if owner else {row.owner for row in rows if row.owner}
        if covering:
            missing = sorted(o for o in owners if all(c.owner != o for c in covering))
            problems += [f"{what}: {o} owns it and no case of {o} covers it" for o in missing]
            if not missing:
                problems += [f"{what}: covered by a case, so row {r.name} goes" for r in rows]
        elif key in found and not rows:
            problems.append(f"{what} has no fault case or census row")
    return problems


def _defines(path: Path, symbol: str) -> bool:
    text = path.read_text()
    return bool(
        re.search(rf"^(?:async\s+def|def|class)\s+{re.escape(symbol)}\b", text, re.M)
        or re.search(rf"^{re.escape(symbol)}\s*[:=]", text, re.M)
    )


def _anchor_gone(root: Path, anchor: str) -> bool:
    path, _, symbol = anchor.partition("::")
    file = root / path
    return not file.is_file() or bool(symbol) and not _defines(file, symbol)


def check(
    root: Path,
    mechanisms: tuple[Mechanism, ...] = MECHANISMS,
    registered: Iterable[content_cases.Case] | None = None,
) -> list[str]:
    """What is wrong with the census against the tree at `root`; empty when nothing.
    `registered`: the content profile's cases, cases.CASES by default."""
    problems: list[str] = []
    runs = {p: schedule.cases(p) for p in PROFILES}
    for m in mechanisms:
        if not any(m.cases.values()) and not m.reason and not m.owner:
            problems.append(f"{m.name}: no case of the gate covers it")
        for profile, cases in m.cases.items():
            if profile not in PROFILES:
                problems.append(f"{m.name}: unknown profile {profile}")
                continue
            for c in cases:
                if c not in CASES:
                    problems.append(f"{m.name}: unknown case {c}")
                elif c not in runs[profile]:
                    problems.append(f"{m.name}: {profile} does not run {c}")
        for anchor in (*m.code, *m.tests):
            if _anchor_gone(root, anchor):
                problems.append(f"{m.name}: anchor {anchor} no longer exists")
    tables = {t for m in mechanisms for t in m.tables}
    for table in sorted(unlogged_tables(root) - tables):
        problems.append(f"UNLOGGED table {table} has no row")
    for table in sorted(delivery_tables(root) - tables):
        problems.append(f"delivery table {table} has no row")
    scopes = {m.scope for m in mechanisms}
    for scope in sorted(scope_types(root) - scopes):
        problems.append(f"erasure scope type {scope} has no row")
    content = content_cases.CASES.values() if registered is None else registered
    return problems + check_content(root, mechanisms, content)
