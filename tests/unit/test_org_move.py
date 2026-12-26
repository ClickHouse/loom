"""What a cell's processes read of an org's move between cells (server/core/org_move.py,
docs/architecture/cells.md, "Moving an org"): the reader marker, the mutation helper
`ch.mutate_org` and its census, the in-flight count, the call classes the tenancy check
judges by, the answers `ORG_MOVING` and `WRONG_CELL`, the batch split on a move's
constraint, the census of `loom.tenancy` readers, the move tables' keys and the router's
`retired` cells. The listing itself and the acknowledgement it holds back are tested with
the registry (tests/unit/test_org_registry.py)."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from server.auth import tenancy
from server.core import ch, governance_journal, instances, org_move, org_registry, pg
from server.core.errors import (
    BackendUnavailableError,
    GovernanceOutboxUnavailable,
    OrgMovingError,
    WrongCellError,
)
from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR, REPO_ROOT
from server.core.schema import journal, migrate
from server.router import routing
from server.settings import settings

_ROOT = Path(REPO_ROOT)


def test_the_reader_migration_is_the_marker_file() -> None:
    (marker,) = MIGRATIONS_DIR.glob(f"{org_move.READER_MIGRATION}_*.sql")
    assert marker.name == f"{org_move.READER_MIGRATION}_org_move_readers.sql"
    assert not [line for line in marker.read_text().splitlines() if not line.startswith("--")]
    client = MagicMock()
    migrate._apply_file(client, marker, dry=False)
    assert journal.split_statements(marker.read_text()) == [] and not client.mock_calls
    assert instances.schema_version() >= org_move.READER_MIGRATION


def test_a_counted_call_lingers_only_when_it_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]
    monkeypatch.setattr(org_move, "_now", lambda: now[0])
    with org_move.counted({"x"}, linger_s=30):
        assert org_move.in_flight() == {"x"}
    assert org_move.in_flight() == frozenset()
    with pytest.raises(TimeoutError), org_move.counted({"y", "z"}, linger_s=30):
        raise TimeoutError
    assert org_move.in_flight() == {"y", "z"}
    now[0] += 30
    assert org_move.in_flight() == frozenset()


class _Client:
    """A ClickHouse client whose `execute` sends `attempts` attempts, checking each as the
    client's retry ladder does, and records what each attempt saw."""

    def __init__(self, attempts: int = 1) -> None:
        self.attempts = attempts
        self.calls: list[tuple[str, Any, Any]] = []
        self.seen: list[tuple[frozenset[str], float]] = []

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> int:
        self.calls.append((sql, params, settings))
        for _ in range(self.attempts):
            ch._check_attempt()
            self.seen.append((org_move.in_flight(), ch.statement_timeout_var.get()))
        return 0


@pytest.mark.asyncio
async def test_off_a_cell_mutate_org_is_exactly_execute(monkeypatch: pytest.MonkeyPatch) -> None:
    def _unread(*_: Any) -> None:
        raise AssertionError("off a cell nothing is checked")

    monkeypatch.setattr(org_registry, "check_mutation", _unread)
    monkeypatch.setattr(org_registry, "check_mutation_read", _unread)
    for cell, enabled in (("", True), ("eu-1", False), ("", False)):
        monkeypatch.setattr(settings, "cell", cell)
        monkeypatch.setattr(pg, "enabled", lambda enabled=enabled: enabled)
        client = _Client()
        sql = "ALTER TABLE loom.skills DELETE WHERE org = {org:String}"
        await ch.mutate_org(["x"], sql, {"org": "x"}, settings={"a": 1}, client=client)  # type: ignore[arg-type]
        assert client.calls == [(sql, {"org": "x"}, {"a": 1})]
        assert client.seen == [(frozenset(), 0.0)]  # not counted, no bound of its own


@pytest.fixture
def on_a_cell(monkeypatch: pytest.MonkeyPatch) -> list[frozenset[str]]:
    """A cell's server process that holds the registry; returns the orgs each attempt's
    check was asked about."""
    checked: list[frozenset[str]] = []
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(settings, "ch_timeout_write_s", 60.0)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(org_registry, "_holds", True)
    monkeypatch.setattr(org_registry, "check_mutation", lambda orgs: checked.append(orgs))
    return checked


@pytest.mark.asyncio
async def test_on_a_cell_each_attempt_is_checked_and_counted(
    on_a_cell: list[frozenset[str]],
) -> None:
    client = _Client(attempts=2)
    await ch.mutate_org(["x"], "DELETE FROM loom.code_answers WHERE org = 'x'", client=client)  # type: ignore[arg-type]
    assert on_a_cell == [frozenset({"x"})] * 2  # the retry is checked again
    assert client.seen == [(frozenset({"x"}), 60.0)] * 2
    assert org_move.in_flight() == frozenset()
    await ch.mutate_org(None, "DELETE FROM loom.code_answers WHERE 1", client=client)  # type: ignore[arg-type]
    assert on_a_cell[-1] == {org_move.ANY_ORG}


@pytest.mark.asyncio
async def test_a_mutation_that_waits_keeps_its_class_bound(
    on_a_cell: list[frozenset[str]],
) -> None:
    """A sync mutation waits until it has run: the write bound would end a large one."""
    client = _Client()
    waits = (
        ("ALTER TABLE loom.memory UPDATE a = 1 WHERE 1 SETTINGS mutations_sync = 2", None),
        ("DELETE FROM loom.sources WHERE 1", {"lightweight_deletes_sync": 2}),
    )
    for sql, sent in waits:
        await ch.mutate_org(["x"], sql, settings=sent, client=client)  # type: ignore[arg-type]
    assert [bound for _, bound in client.seen] == [float(settings.ch_timeout_ddl_s)] * 2
    await ch.mutate_org(
        ["x"],
        "ALTER TABLE loom.skills DELETE WHERE 1 SETTINGS mutations_sync = 0",
        client=client,  # type: ignore[arg-type]
    )
    assert client.seen[-1][1] == 60.0


@pytest.mark.asyncio
async def test_a_refused_attempt_is_not_sent(
    on_a_cell: list[frozenset[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    def _refuse(orgs: frozenset[str]) -> None:
        raise OrgMovingError("x", "moving")

    monkeypatch.setattr(org_registry, "check_mutation", _refuse)
    client = _Client()
    with pytest.raises(OrgMovingError):
        await ch.mutate_org(["x"], "DELETE FROM loom.code_answers WHERE 1", client=client)  # type: ignore[arg-type]
    assert client.seen == []


@pytest.mark.asyncio
async def test_a_process_with_no_map_reads_the_rows_before_it_mutates(
    on_a_cell: list[frozenset[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    read: list[frozenset[str]] = []

    async def _read(orgs: frozenset[str]) -> None:
        read.append(orgs)

    monkeypatch.setattr(org_registry, "_holds", False)
    monkeypatch.setattr(org_registry, "check_mutation_read", _read)
    client = _Client(attempts=2)
    await ch.mutate_org(["x"], "DELETE FROM loom.code_answers WHERE 1", client=client)  # type: ignore[arg-type]
    assert read == [{"x"}] and on_a_cell == []
    assert client.seen == [(frozenset({"x"}), 60.0)] * 2


# The modules that mutate an org's ClickHouse rows on a request or worker path: each sends
# them through `ch.mutate_org`, never through `execute` itself.
_MUTATING_MODULES = (
    "server/knowledge/store/sources.py",
    "server/knowledge/store/connected_accounts.py",
    "server/knowledge/store/datasets.py",
    "server/identity/store/skills.py",
    "server/memory/store/redaction.py",
    "server/erasure/store/retention_restamp.py",
)
_MUTATION = re.compile(
    r"^\s*(?:ALTER\s+TABLE\s+\S+\s+(?:UPDATE|DELETE)\b|DELETE\s+FROM\b|UPDATE\s+\S+\s+SET\b)",
    re.IGNORECASE,
)


def _leading_text(node: ast.expr) -> str:
    """The literal text a statement argument starts with, its formatted parts left out."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _leading_text(node.left)
    return ""


def test_every_named_mutation_goes_through_mutate_org() -> None:
    raw: list[str] = []
    routed = 0
    for path in _MUTATING_MODULES:
        tree = ast.parse((_ROOT / path).read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            args = [*node.args, *(k.value for k in node.keywords if k.arg == "sql")]
            if name == "execute" and args and _MUTATION.match(_leading_text(args[0])):
                raw.append(f"{path}:{node.lineno}")
            if name == "mutate_org":
                routed += 1
    assert raw == []
    assert routed >= len(_MUTATING_MODULES)


def test_call_classes() -> None:
    assert tenancy.call_class("/v1/memory.search") == "read"
    assert tenancy.call_class("/v1/memory.set") == "write"
    assert tenancy.call_class("/v1/memory.import") == "batch"
    assert tenancy.call_class("/v1/knowledge.source.worker.put") == "batch"
    assert tenancy.call_class("/v1/grants.revoke") == "narrows"
    assert tenancy.call_class("/oauth/revoke") == "narrows"
    assert tenancy.call_class("/healthz", "GET") == "read"
    assert tenancy.call_class("/v1/not.an.op") == "write"
    from server.operations.registry import OPERATIONS_BY_NAME

    # Every revocation path is a route of this build.
    ops = [p.removeprefix("/v1/") for p in tenancy.REVOCATIONS if p.startswith("/v1/")]
    assert {"grants.revoke", "delegation.revoke"} <= {o for o in ops if o in OPERATIONS_BY_NAME}


class _PgError(Exception):
    def __init__(self, sqlstate: str, detail: str) -> None:
        super().__init__("refused")
        self.sqlstate, self.detail = sqlstate, detail


def test_the_fences_refusal_answers_503_org_moving() -> None:
    detail = '{"org": "acme", "state": "sealed", "peer_cell": "eu-2", "peer_host": ""}'
    with pytest.raises(OrgMovingError) as refused:
        pg._raise_if_unavailable(_PgError("LT002", detail))
    e = refused.value
    assert (e.code, e.status_code, e.headers()) == ("ORG_MOVING", 503, {"Retry-After": "5"})
    assert e.to_detail()["org"] == "acme" and e.to_detail()["state"] == "sealed"
    with pytest.raises(OrgMovingError):
        pg._raise_if_org_moving(_PgError("LT002", "not json"))
    pg._raise_if_org_moving(_PgError("23505", detail))  # another error: not this answer


def test_wrong_cell_names_the_peer_host_and_why() -> None:
    moved = WrongCellError("acme", cell="eu-2", host="eu-2.example", reason="moved")
    assert moved.to_detail() == {
        "code": "WRONG_CELL",
        "message": moved.message,
        "org": "acme",
        "cell": "eu-2",
        "host": "eu-2.example",
        "reason": "moved",
    }
    assert "eu-2.example" in moved.message
    placed = WrongCellError("acme", cell="eu-2").to_detail()
    assert (placed["host"], placed["reason"]) == ("", "")


@pytest.mark.asyncio
async def test_a_restrictive_record_the_fence_refuses_answers_org_moving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _refused(*_: Any, **__: Any) -> None:
        raise _PgError("LT002", '{"org": "acme", "state": "sealed"}')

    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "postgres")
    monkeypatch.setattr(governance_journal.outbox, "insert_pg", _refused)

    def change(effect: str) -> governance_journal.Change:
        return governance_journal.Change(
            kind="memory.delete",
            effect=effect,  # type: ignore[arg-type]
            org="acme",
            namespace="ns",
            filed_on="namespace",
            body={"ids": ["m1"]},
        )

    with pytest.raises(_PgError):
        await governance_journal.record(change("restrictive"))
    with pytest.raises(GovernanceOutboxUnavailable):
        await governance_journal.record(change("widening"))


def _refusal() -> Exception:
    return Exception(
        "Code: 469. DB::Exception: Constraint `loom_out_m1` for table loom.memory_usage_events "
        "is violated. (VIOLATED_CONSTRAINT)"
    )


@pytest.mark.asyncio
async def test_a_batch_a_move_refuses_is_sent_again_split_by_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[list[str], Any]] = []

    async def _batch(self: Any, table: str, rows: list[dict[str, Any]], s: Any, _r: Any) -> None:
        orgs = sorted({r["org"] for r in rows})
        sent.append((orgs, s))
        if "x" in orgs:
            raise _refusal()

    monkeypatch.setattr(ch.CHClient, "_insert_batch", _batch)
    client = object.__new__(ch.CHClient)
    rows = [{"org": "x", "n": 1}, {"org": "y", "n": 2}, {"org": "x", "n": 3}]
    token = {"insert_deduplication_token": "t1"}
    with pytest.raises(ch.OrgRowsRefused) as refused:
        await client._insert_by_org("loom.memory_usage_events", rows, token, frozenset())
    assert refused.value.orgs == ["x"] and refused.value.status_code == 503
    assert sent == [
        (["x", "y"], token),
        (["x"], {"insert_deduplication_token": "t1:x"}),
        (["y"], {"insert_deduplication_token": "t1:y"}),
    ]
    # One org's batch, or another error, is raised as it came.
    sent.clear()
    with pytest.raises(Exception, match="loom_out_m1"):
        await client._insert_by_org("t", [{"org": "x"}], None, frozenset())
    assert len(sent) == 1

    async def _other(*_: Any) -> None:
        raise Exception("Code: 469. DB::Exception: Constraint `c_kind` is violated.")

    monkeypatch.setattr(ch.CHClient, "_insert_batch", _other)
    with pytest.raises(Exception, match="c_kind"):
        await client._insert_by_org("t", rows, None, frozenset())


# Every statement that reads `loom.tenancy` and names no state, with why it counts every
# row: a row that is not `held` is an org a move lists, which no other reader may count as
# held. Keyed by file and a fragment of the statement.
_STATELESS_READERS = {
    ("server/core/org_registry.py", "max(change_seq)"): "the cursor: the largest seq of any row",
    ("server/core/cell.py", "AS tenancy"): "whether the cell holds any row: a prepared cell",
    ("server/core/cell.py", "AS has_tenancy"): "whether the cell holds any row: a prepared cell",
    ("server/cli/cell_control.py", "SELECT EXISTS(SELECT 1 FROM loom.tenancy)"): (
        "whether the cell holds any row: a prepared cell"
    ),
    ("server/cli/cell_prepare.py", "count(*)"): "how many rows the cell holds: a prepared cell",
    ("server/cli/cell_move_apply.py", "SELECT change_seq"): (
        "the seq of the org's last change before a run, which C1's readers must have read"
    ),
    ("server/cli/cell_restore_pg.py", "org <> ALL"): (
        "a restore compares every row with the directory's placements"
    ),
    ("schemas/pg_migrations/011_tenancy_triggers.sql", "has_tenancy :="): (
        "whether the cell holds any row: a prepared cell"
    ),
    ("schemas/pg_migrations/011_tenancy_triggers.sql", "t.org = NEW.org"): (
        "an org with a row in any state passes the unheld trigger; the fence judges its state"
    ),
}
_TENANCY_READ = re.compile(r"\b(?:FROM|JOIN)\s+loom\.tenancy\b(?!_)")


def _statements(path: Path) -> list[str]:
    """The SQL statements of a migration, or the string literals of a module (adjacent
    literals joined, an f-string's formatted parts left out)."""
    text = path.read_text()
    if path.suffix == ".sql":
        return text.split(";")
    return [
        _leading_text(node)
        for node in ast.walk(ast.parse(text))
        if isinstance(node, (ast.Constant, ast.JoinedStr))
    ]


def test_every_tenancy_reader_names_a_state_or_why_not() -> None:
    files = sorted((_ROOT / "server").rglob("*.py")) + sorted(PG_MIGRATIONS_DIR.glob("*.sql"))
    unexplained: list[str] = []
    used: set[tuple[str, str]] = set()
    for path in files:
        rel = str(path.relative_to(_ROOT))
        for statement in _statements(path):
            if not _TENANCY_READ.search(statement) or re.search(r"\bstate\b", statement):
                continue
            keys = [k for k in _STATELESS_READERS if k[0] == rel and k[1] in statement]
            if not keys:
                unexplained.append(f"{rel}: {' '.join(statement.split())[:120]}")
            used.update(keys)
    assert unexplained == []
    assert used == set(_STATELESS_READERS)  # a listed reader that is gone leaves the list


def test_the_held_reads_count_only_held_rows() -> None:
    assert "state = 'held'" in tenancy._HOLDS
    assert "state = 'held'" in tenancy._HELD


_MOVE_TABLES = ("cell_move_dirty", "cell_move_claimed", "cell_move_objects", "cell_move_units")


def test_every_text_key_column_of_the_move_tables_is_collated_c() -> None:
    sql = (PG_MIGRATIONS_DIR / "171_org_move.sql").read_text()
    for table in _MOVE_TABLES:
        m = re.search(rf"CREATE TABLE IF NOT EXISTS loom\.{table} \((.*?)\n\);", sql, re.DOTALL)
        assert m, table
        body = m.group(1)
        key = re.search(r"PRIMARY KEY \(([^)]*)\)", body)
        assert key, table
        columns = {
            c.group(1): c.group(2)
            for c in re.finditer(r"^\s*(\w+)\s+([^,\n]+)", body, re.MULTILINE)
            if c.group(1) != "PRIMARY"
        }
        for name in (n.strip() for n in key.group(1).split(",")):
            declared = columns[name]
            if declared.startswith("text"):
                assert declared.startswith('text COLLATE "C"'), (table, name, declared)


def _cells(*rows: tuple[str, str, list[str]]) -> list[dict[str, Any]]:
    return [
        {
            "cell": name,
            "host": f"{name}.example",
            "state": state,
            "is_first": name == "eu-1",
            "issuers": issuers,
            "upstream_url": f"http://{name}.internal:7777",
        }
        for name, state, issuers in rows
    ]


def test_the_router_routes_nothing_to_a_retired_cell() -> None:
    table = routing.build(
        _cells(
            ("eu-1", "serving", ["https://eu-1.example"]),
            ("eu-2", routing.RETIRED, ["https://eu-2.example"]),
        ),
        [],
        shared_host="eu-1.example",
        passthrough="",
    )
    assert "eu-2" not in table.by_cell and "eu-2.example" not in table.by_host
    assert "https://eu-2.example" not in table.by_issuer
    decided = routing.decide(table, host="eu-2.example", path="/v1/memory.search")
    assert decided.status == 421
    assert routing.decide(table, host="eu-1.example", path="/v1/memory.search").upstream


def test_a_retired_cells_name_is_not_registered_again() -> None:
    from server.router import directory

    reg = MagicMock(cell="eu-2", is_first=False)
    assert "retired" in directory._rerun_refusal({"state": routing.RETIRED}, reg)


def test_a_mutation_check_with_a_shut_gate_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import cell

    monkeypatch.setattr(cell, "gate_reason", lambda: "no read yet")
    with pytest.raises(BackendUnavailableError, match="no read yet"):
        org_registry.check_mutation({"x"})
