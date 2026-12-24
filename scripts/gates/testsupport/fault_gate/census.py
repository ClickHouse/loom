"""The mechanisms the fault gate covers: one row each, with what it protects, where its
code is, main's tests that already exercise it under failure, and the gate's cases that
fill what they lack.

`check(root)` names what is wrong with the census against a source tree: an anchor that no
longer exists, a row with no case, and a mechanism the tree has and the census lacks (an
UNLOGGED table or a `loom.*_deliveries` table in schemas/pg_migrations, a value of the
erasure ScopeType). A mechanism that is added later adds its row and its case in its own
change. Org move has no row: it has no design yet (docs/architecture/cells.md, "An org
stays in its cell").
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from scripts.gates.testsupport.fault_gate.schedule import CASES


@dataclass(frozen=True)
class Mechanism:
    name: str
    protects: str
    # Code anchors: a path, or `path::symbol` for a name the file defines.
    code: tuple[str, ...]
    # Main's tests that already cover the mechanism under failure (paths).
    tests: tuple[str, ...]
    # The gate's cases (schedule.CASES) that cover it.
    cases: tuple[str, ...]
    # The Postgres tables the row stands for, as `loom.<name>`.
    tables: tuple[str, ...] = ()
    # The erasure scope type the row stands for.
    scope: str = ""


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
        cases=("F1a", "F1b", "F2", "F3", "F5", "R"),
        tables=(table,),
    )


def _saga(scope: str, tests: tuple[str, ...], cases: tuple[str, ...]) -> Mechanism:
    return Mechanism(
        name=f"erasure saga ({scope})",
        protects="no row of an erased scope stays or comes back",
        code=(*_SAGA, "server/erasure/api/erasure.py::ScopeType"),
        tests=("tests/integration/test_erasure.py", *tests),
        cases=("F4", "I2", *cases),
        scope=scope,
    )


_DURING = ("F1a", "F2", "F3", "F8a")

MECHANISMS: tuple[Mechanism, ...] = (
    Mechanism(
        name="memory journal",
        protects="an acknowledged memory commit is kept and published in order",
        code=("schemas/pg_migrations/042_memory_journal.sql", _DELIVERY),
        tests=("tests/integration/test_pg_journal_partitions.py", *_DRILLS),
        cases=("F1a", "F1b", "F5", "I1", "R"),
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
        cases=("F1a", "F1b", "F7", "R"),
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
        cases=("F2", "F3", "F5", "R"),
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
        cases=("F2", "F3", "F8a", "I2", "R"),
        tables=("loom.memory_unconfirmed",),
    ),
    Mechanism(
        name="read barrier",
        protects="a read sees every write acknowledged before it began",
        code=("server/memory/store/pg_memory.py::barrier",),
        tests=("tests/integration/test_pg_delivery_barrier.py",),
        cases=("F2", "F8a", "I1"),
    ),
    Mechanism(
        name="head validation",
        protects="a search hit is served only at its Postgres head's version",
        code=("server/memory/app/search/pg_validation.py::stale_flags",),
        tests=("tests/integration/test_pg_validation_probes.py",),
        cases=("F2", "F3", "I1", "I2"),
    ),
    Mechanism(
        name="write admission",
        protects="a write's conflict check sees what was published before it",
        code=("server/memory/app/pg_admission.py::wait_confirmed",),
        tests=("tests/integration/test_pg_commit_generation.py",),
        cases=("F2", "F5", "I1"),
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
        ),
        cases=("F5", "F6"),
        tables=("loom.leases",),
    ),
    Mechanism(
        name="org scan slots",
        protects="an org's searches hold at most its slots; a failover empties them",
        code=("schemas/pg_migrations/043_org_scan_slots.sql", "server/core/scan_slots.py"),
        tests=("tests/integration/test_org_scan_slots_pg.py",),
        cases=("F1a", "F1b"),
        tables=("loom.org_scan_slots",),
    ),
    _saga("user_id", ("tests/integration/test_erasure_memory_principals.py",), _DURING),
    _saga("namespace", ("tests/integration/test_erasure_replicated_ch.py",), _DURING),
    _saga("namespace_list", ("tests/integration/test_namespace_erasure_shadow.py",), ()),
    _saga("session", ("tests/integration/test_pg_threads_pg.py",), _DURING),
    _saga("speaker", ("tests/integration/test_speaker_erasure.py",), ()),
    Mechanism(
        name="compaction",
        protects="an erased row's parts are rewritten without it",
        code=("server/erasure/store/reclaim.py", "server/erasure/workers/reclaim.py"),
        tests=("tests/integration/test_erasure_compaction_pass_ch.py",),
        cases=("F4", "I2"),
    ),
    Mechanism(
        name="org deletion",
        protects="a deleted org's rows are erased after the stop wait",
        code=(
            "server/erasure/app/org_delete.py::stop_bound_s",
            "server/erasure/store/org_scope.py",
        ),
        tests=("tests/integration/test_election_fence_pg.py",),
        cases=("F4", "I2"),
    ),
    Mechanism(
        name="content-key retirement",
        protects="an erased content key's old wrap is deleted",
        code=("server/core/content_keys.py", "server/erasure/store/key_retirement.py"),
        tests=("tests/integration/test_pg_content_keys.py",),
        cases=("F4", "I2"),
    ),
    Mechanism(
        name="router directory",
        protects="every org op goes through the router; an org is placed once",
        code=("server/router/app.py", "server/identity/app/orgs.py"),
        tests=("tests/integration/test_router_directory_pg.py",),
        cases=("F1a", "F1b", "F4", "I3"),
    ),
    Mechanism(
        name="restore reconcile",
        protects="an unconfirmed failover is reconciled before Loom starts again",
        code=("server/cli/restore.py",),
        tests=("tests/integration/test_restore_reconcile.py", *_DRILLS),
        cases=("F1b", "I1", "R"),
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


def check(root: Path, mechanisms: tuple[Mechanism, ...] = MECHANISMS) -> list[str]:
    """What is wrong with the census against the tree at `root`; empty when nothing."""
    problems: list[str] = []
    for m in mechanisms:
        if not m.cases:
            problems.append(f"{m.name}: no case of the gate covers it")
        problems += [f"{m.name}: unknown case {c}" for c in m.cases if c not in CASES]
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
    return problems
