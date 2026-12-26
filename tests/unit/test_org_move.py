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
from server.core import (
    ch,
    governance_journal,
    instances,
    org_move,
    org_registry,
    pg,
    replicas,
)
from server.core.errors import (
    BackendTimeoutError,
    BackendUnavailableError,
    GovernanceOutboxUnavailable,
    OrgMovingError,
    WrongCellError,
)
from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR, REPO_ROOT
from server.core.schema import journal, migrate
from server.router import routing
from server.settings import settings
from tests.unit import clickhouse_local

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
    with org_move.counted({"x"}, linger_s=30) as start:
        assert org_move.in_flight() == frozenset()  # counted from its start
        start()
        assert org_move.in_flight() == {"x"}
    assert org_move.in_flight() == frozenset()
    with pytest.raises(TimeoutError), org_move.counted({"y", "z"}, linger_s=30) as start:
        start()
        raise TimeoutError
    assert org_move.in_flight() == {"y", "z"}
    now[0] += 30
    assert org_move.in_flight() == frozenset()
    # Refused before its start: nothing was sent, so nothing lingers.
    with pytest.raises(OrgMovingError), org_move.counted({"w"}, linger_s=30):
        raise OrgMovingError("w", "moving")
    assert org_move.in_flight() == frozenset()


_DONE = {"done": 1, "done_where_active": 1}


class _Client:
    """A ClickHouse client whose `execute` sends `attempts` attempts, checking each as the
    client's retry ladder does, and records what each attempt saw; `query_all` answers
    a waited mutation's reads with `polls` in turn, then with `then` (one entry, done)."""

    def __init__(
        self,
        attempts: int = 1,
        polls: tuple[list[dict[str, Any]], ...] = (),
        then: list[dict[str, Any]] | None = None,
    ) -> None:
        self.attempts = attempts
        self.then = [_DONE] if then is None else then
        self.calls: list[tuple[str, Any, Any]] = []
        self.seen: list[tuple[frozenset[str], float]] = []
        self.polls = list(polls)
        self.reads: list[tuple[dict[str, Any], frozenset[str]]] = []
        self.queries: list[str] = []

    async def execute(
        self, sql: str, params: Any = None, *, settings: Any = None, form_params: bool = False
    ) -> int:
        self.calls.append((sql, params, settings))
        for _ in range(self.attempts):
            ch._check_attempt()
            self.seen.append((org_move.in_flight(), ch.statement_timeout_var.get()))
        return 0

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        assert "system.databases" in sql
        return {}  # the cluster read: the connected server alone

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.queries.append(sql)
        self.reads.append((params, org_move.in_flight()))
        return self.polls.pop(0) if self.polls else self.then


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
    sql = "DELETE FROM loom.code_answers WHERE org = 'x'"
    await ch.mutate_org(["x"], sql, settings={"lightweight_deletes_sync": 0}, client=client)  # type: ignore[arg-type]
    assert on_a_cell == [frozenset({"x"})] * 2  # the retry is checked again
    assert client.seen == [(frozenset({"x"}), 60.0)] * 2
    assert client.calls[0][2] == {
        "mutations_sync": 0,
        "lightweight_deletes_sync": 0,
        "max_execution_time": 60.0,
        "lock_acquire_timeout": 60.0,
    }
    assert client.reads == []  # asked for no wait: nothing is waited for
    assert org_move.in_flight() == frozenset()
    await ch.mutate_org(None, "ALTER TABLE loom.code_answers DELETE WHERE 1", client=client)  # type: ignore[arg-type]
    assert on_a_cell[-1] == {org_move.ANY_ORG} and client.reads == []


@pytest.mark.parametrize(
    ("sql", "asked", "table"),
    [
        ("ALTER TABLE loom.a UPDATE b = 1 WHERE 1 SETTINGS mutations_sync = 2", None, "loom.a"),
        ("ALTER TABLE loom.a DELETE WHERE 1", {"mutations_sync": 1}, "loom.a"),
        ("ALTER TABLE loom.a DELETE WHERE 1", None, ""),
        # An `ALTER` waits by `mutations_sync` alone.
        ("ALTER TABLE loom.a DELETE WHERE 1", {"lightweight_deletes_sync": 2}, ""),
        # A `DELETE FROM` waits by `lightweight_deletes_sync`, 2 when unset.
        ("DELETE FROM loom.a WHERE 1", None, "loom.a"),
        ("DELETE FROM loom.a WHERE 1", {"mutations_sync": 0}, "loom.a"),
        ("DELETE FROM loom.a WHERE 1", {"lightweight_deletes_sync": 0}, ""),
        # Its own SETTINGS win over the sent ones.
        ("DELETE FROM loom.a WHERE 1 SETTINGS lightweight_deletes_sync = 0", None, ""),
        (
            "DELETE FROM loom.a WHERE 1 SETTINGS lightweight_deletes_sync = 0",
            {"lightweight_deletes_sync": 2},
            "",
        ),
        ("UPDATE loom.a SET b = 1 WHERE 1", None, ""),
    ],
)
def test_a_mutation_is_waited_for_as_clickhouse_reads_its_sync_setting(
    sql: str, asked: dict[str, Any] | None, table: str
) -> None:
    assert ch._waited_table(sql, asked) == table


@pytest.mark.asyncio
async def test_a_waited_mutation_is_registered_under_the_write_limit_then_waited_for(
    on_a_cell: list[frozenset[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync mutation is sent with no wait under the write limit, the bound a move's
    window counts, then waited for outside the count until every replica has run it."""
    monkeypatch.setattr(ch, "_MUTATION_POLL_S", 0)
    waits = (
        ("ALTER TABLE loom.memory UPDATE a = 1 WHERE 1 SETTINGS mutations_sync = 2", None),
        ("DELETE FROM loom.sources WHERE 1", {"lightweight_deletes_sync": 2}),
        ("DELETE FROM loom.sources WHERE 1", None),
    )
    for sql, asked in waits:
        client = _Client(polls=([{"done": 0}],))
        await ch.mutate_org(["x"], sql, settings=asked, client=client)  # type: ignore[arg-type]
        ((statement, params, sent),) = client.calls
        tag = params[ch._TAG_PARAM]
        assert "sync = 2" not in statement and "{loom_mutation_tag:String}" in statement
        assert (sent["mutations_sync"], sent["lightweight_deletes_sync"]) == (0, 0)
        assert sent["lock_acquire_timeout"] == sent["max_execution_time"] == 60.0
        assert client.seen == [(frozenset({"x"}), 60.0)]
        # Two reads of system.mutations by the tag, neither counted in flight.
        assert [(read["tag"], counted) for read, counted in client.reads] == [
            (tag, frozenset())
        ] * 2
    tagged = ch._tagged("ALTER TABLE t DELETE WHERE a IN (SELECT 1 SETTINGS b = 1)")
    assert tagged.endswith("{loom_mutation_tag:String})\n")  # not inside the subquery


@pytest.mark.asyncio
async def test_a_waited_mutation_keeps_its_class_bound_and_reports_a_failure(
    on_a_cell: list[frozenset[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ch, "_MUTATION_POLL_S", 0)
    sql = "ALTER TABLE loom.memory DELETE WHERE 1 SETTINGS mutations_sync = 2"
    failing = _Client(polls=([_DONE, {"done": 0, "failure": "Code: 241"}],))
    with pytest.raises(BackendUnavailableError, match="Code: 241"):
        await ch.mutate_org(["x"], sql, client=failing)  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 0.05)
    late = _Client(then=[{"done": 0}])
    with pytest.raises(BackendTimeoutError):
        await ch.mutate_org(["x"], sql, client=late)  # type: ignore[arg-type]
    # A class with no bound (0) waits as long as the mutation runs.
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 0)
    slow = _Client(polls=([{"done": 0}],) * 5)
    await ch.mutate_org(["x"], sql, client=slow)  # type: ignore[arg-type]
    assert len(slow.reads) == 6 and slow.calls[0][2]["max_execution_time"] == 60.0
    await ch.mutate_org(
        ["x"],
        "ALTER TABLE loom.skills DELETE WHERE 1 SETTINGS mutations_sync = 0",
        client=slow,  # type: ignore[arg-type]
    )
    assert len(slow.reads) == 6  # asked for no wait


@pytest.mark.asyncio
async def test_a_resent_mutation_is_waited_for_on_each_entry_and_a_killed_one_fails(
    on_a_cell: list[frozenset[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resent attempt registers a second entry under the tag: done once both are. A
    mutation not listed yet is waited for, and one no longer listed once a new one shows
    (`replicas.FIRST_SEEN_S`) was killed."""
    monkeypatch.setattr(ch, "_MUTATION_POLL_S", 0)
    sql = "ALTER TABLE loom.memory DELETE WHERE 1 SETTINGS mutations_sync = 2"
    resent = _Client(polls=([], [_DONE, {"done": 0}]), then=[_DONE, _DONE])
    await ch.mutate_org(["x"], sql, client=resent)  # type: ignore[arg-type]
    assert len(resent.reads) == 3 and "GROUP BY mutation_id" in resent.queries[0]
    monkeypatch.setattr(replicas, "FIRST_SEEN_S", 0)
    killed = _Client(then=[])
    with pytest.raises(BackendUnavailableError, match="no longer listed"):
        await ch.mutate_org(["x"], sql, client=killed)  # type: ignore[arg-type]
    assert len(killed.reads) == 1


@pytest.mark.asyncio
async def test_a_removal_is_done_on_every_active_replica(
    on_a_cell: list[frozenset[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Inside `quorum_writes()`, as a removal with a replica down: the read leaves out a
    replica that does not answer, and every active replica's entry done is enough."""
    monkeypatch.setattr(ch, "_MUTATION_POLL_S", 0)

    async def _cluster(_: Any) -> str:
        return "loom"

    monkeypatch.setattr(replicas, "cluster", _cluster)
    sql = "DELETE FROM loom.sources WHERE 1"
    active_only = {"done": 0, "done_where_active": 1}
    with ch.quorum_writes():
        removal = _Client(then=[active_only])
        await ch.mutate_org(["x"], sql, client=removal)  # type: ignore[arg-type]
    assert len(removal.reads) == 1
    assert removal.queries[0].endswith("SETTINGS skip_unavailable_shards = 1")
    other = _Client(polls=([active_only],))
    await ch.mutate_org(["x"], sql, client=other)  # type: ignore[arg-type]
    assert len(other.reads) == 2  # outside the scope every server must list it done
    assert other.queries[0].endswith("SETTINGS skip_unavailable_shards = 0")


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_wait_reads_one_row_per_entry_the_tag_names() -> None:
    """Two sends of one tagged mutation list two entries, each read as its own row."""
    tag = "loom-mutation:abc"
    sent = ch._tagged("ALTER TABLE loom.t DELETE WHERE org = 'x' SETTINGS mutations_sync = 0")
    sent = sent.replace(f"{{{ch._TAG_PARAM}:String}}", f"'{tag}'")
    setup = ["CREATE TABLE loom.t (org String) ENGINE = MergeTree ORDER BY org", sent, sent]
    query, params = replicas.read("", ch._MUTATION_DONE, {"db": "loom", "t": "t", "tag": tag})
    rows = clickhouse_local.run(setup, query, params)
    assert [(r["done"], r["done_where_active"], r["failure"]) for r in rows] == [(1, 1, "")] * 2
    assert clickhouse_local.run(setup, query, {**params, "tag": "loom-mutation:other"}) == []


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
    assert org_move.in_flight() == frozenset()  # never sent, so not held in flight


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


# Modules that send a ClickHouse mutation through `execute`, each with why. Every other
# module sends them through `ch.mutate_org`. Statements with `$1`-style placeholders, and
# the modules named `pg_*` or `*_pg` and the router's, are Postgres and are not read.
_POSTGRES = "Postgres statements the scan cannot tell by their placeholders"
_NO_ORG = "tables with no org column"
_OPERATOR = "an operator command, not a request or worker path"
_ERASURE = (
    "erasure steps: from `moving` the fence refuses an erasure's first write, its ledger"
    " row, and the drain waits until every erasure of the org has completed"
)
_CLEARED = (
    "one delete of every row of a table no path reads under the Postgres authority, which"
    " every cell runs"
)
_COORD = "a cell's own budget rows, which a move never copies"
_INVENTORY = (
    "mutations of org rows not yet sent through `mutate_org`: no move starts until a build"
    " sends them through it (`org_move.MUTATIONS_MIGRATION`)"
)
_RAW_MUTATIONS = {
    "server/auth/claims.py": _NO_ORG,
    "server/auth/keyring.py": _NO_ORG,
    "server/cli/authority_mover.py": _OPERATOR,
    "server/cli/authority_switch.py": _OPERATOR,
    "server/cli/cell_control.py": _OPERATOR,
    "server/code/store/coverage_watches.py": _CLEARED,
    "server/core/audit_keys.py": _NO_ORG,
    "server/core/control_state.py": _NO_ORG,
    "server/core/governance_replay.py": _POSTGRES,
    "server/core/instances.py": _NO_ORG,
    "server/core/leases.py": _NO_ORG,
    "server/core/org_registry.py": _POSTGRES,
    "server/core/upstream_budget.py": _COORD,
    "server/erasure/store/mutations.py": _ERASURE,
    "server/erasure/store/steps_lineage.py": _ERASURE,
    "server/erasure/store/steps_living_documents.py": _ERASURE,
    "server/erasure/store/steps_memory.py": _ERASURE,
    "server/identity/store/instance_transfers.py": _NO_ORG,
    "server/identity/store/org_replica.py": _POSTGRES,
    "server/insights/store/provider_participants.py": _NO_ORG,
    "server/knowledge/store/ingestions.py": _CLEARED,
    "server/memory/store/webhooks.py": _CLEARED,
    "server/code/store/index/answers.py": _INVENTORY,
    "server/code/store/index/base.py": _INVENTORY,
    "server/code/store/index/paths_staging.py": _INVENTORY,
    "server/code/store/index/prefix_twin.py": _INVENTORY,
    "server/core/authority_copy.py": _INVENTORY,
    "server/core/tombstone_purge.py": _INVENTORY,
    "server/identity/store/ontology_refs.py": _INVENTORY,
    "server/insights/store/audit_markers.py": _INVENTORY,
    "server/knowledge/app/state_restore.py": _INVENTORY,
    "server/knowledge/app/state_retention.py": _INVENTORY,
    "server/knowledge/store/blobs.py": _INVENTORY,
    "server/knowledge/store/catalog.py": _INVENTORY,
    "server/knowledge/store/chunk_terms.py": _INVENTORY,
    "server/knowledge/store/chunk_vector_clear.py": _INVENTORY,
    "server/knowledge/store/conversation_batches.py": _INVENTORY,
    "server/knowledge/store/discussion_turns.py": _INVENTORY,
    "server/knowledge/store/document_drafts.py": _INVENTORY,
    "server/knowledge/store/document_purge.py": _INVENTORY,
    "server/knowledge/store/document_removals.py": _INVENTORY,
    "server/knowledge/store/gaps.py": _INVENTORY,
    "server/knowledge/store/held_items.py": _INVENTORY,
    "server/knowledge/store/item_links.py": _INVENTORY,
    "server/knowledge/store/legal_holds.py": _INVENTORY,
    "server/knowledge/store/link_checks.py": _INVENTORY,
    "server/knowledge/store/reports.py": _INVENTORY,
    "server/knowledge/store/restore.py": _INVENTORY,
    "server/knowledge/store/retired_purge.py": _INVENTORY,
    "server/knowledge/store/source_controls.py": _INVENTORY,
    "server/knowledge/store/source_rules.py": _INVENTORY,
    "server/knowledge/store/source_unread.py": _INVENTORY,
    "server/knowledge/store/vector_centroids.py": _INVENTORY,
    "server/knowledge/store/vector_copy.py": _INVENTORY,
    "server/memory/app/blacklist_guard.py": _INVENTORY,
    "server/memory/app/entity_communities.py": _INVENTORY,
    "server/memory/app/extraction_queue.py": _INVENTORY,
    "server/memory/app/facts.py": _INVENTORY,
    "server/memory/app/projection_failures.py": _INVENTORY,
    "server/memory/app/projections.py": _INVENTORY,
    "server/memory/app/reembed.py": _INVENTORY,
    "server/memory/store/blacklist.py": _INVENTORY,
    "server/memory/store/change_requests.py": _INVENTORY,
    "server/memory/store/code_links.py": _INVENTORY,
    "server/memory/store/conflicts.py": _INVENTORY,
    "server/memory/store/decision_reviews.py": _INVENTORY,
    "server/memory/store/decision_sources.py": _INVENTORY,
    "server/memory/store/edge_row_links.py": _INVENTORY,
    "server/memory/store/entity_pairs.py": _INVENTORY,
    "server/memory/store/entity_records.py": _INVENTORY,
    "server/memory/store/entity_repair.py": _INVENTORY,
    "server/memory/store/instructions.py": _INVENTORY,
    "server/memory/store/learnings.py": _INVENTORY,
    "server/memory/store/lifecycle.py": _INVENTORY,
    "server/memory/store/read_receipts.py": _INVENTORY,
    "server/memory/store/record_rewrites.py": _INVENTORY,
    "server/memory/store/refusals.py": _INVENTORY,
    "server/memory/store/term_freq.py": _INVENTORY,
    "server/tasks/store/inbox_notices.py": _INVENTORY,
    "server/tasks/store/reminders.py": _INVENTORY,
    "server/tasks/store/repo.py": _INVENTORY,
    "server/tasks/store/runs.py": _INVENTORY,
    "server/tracker/store/github_feed.py": _INVENTORY,
}
_MUTATION = re.compile(
    r"^\s*(?:ALTER\s+TABLE\s+\S+\s+(?:UPDATE|DELETE)\b|DELETE\s+FROM\b|UPDATE\s+\S+\s+SET\b)",
    re.IGNORECASE,
)
_PG_PLACEHOLDER = re.compile(r"\$\d")


# The string methods whose result starts as the string they are called on does.
_STR_METHODS = frozenset({"format", "replace", "strip", "lstrip", "rstrip"})
_Bound = dict[str, list[ast.expr]]
_Returns = dict[str, list[list[ast.expr]]]
_Def = ast.FunctionDef | ast.AsyncFunctionDef


def _any_of(node: ast.expr) -> ast.expr:
    """A node read as any element of `node`."""
    return ast.Subscript(value=node, slice=ast.Constant(0), ctx=ast.Load())


def _bind(bound: _Bound, target: ast.expr, value: ast.expr, returns: _Returns) -> None:
    """Bind `target` to `value`: each name of a tuple target to its element of a tuple
    value, or of each tuple the module's function it calls returns (`returns`)."""
    if isinstance(target, ast.Name):
        bound.setdefault(target.id, []).append(value)
    elif isinstance(target, ast.Tuple):
        tuples: list[list[ast.expr]] = []
        if isinstance(value, ast.Tuple):
            tuples = [value.elts]
        elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            tuples = returns.get(value.func.id, [])
        for elts in tuples:
            for t, v in zip(target.elts, elts, strict=False):
                _bind(bound, t, v, returns)


def _bindings(nodes: list[ast.stmt], returns: _Returns) -> _Bound:
    """Each value a name is bound to in `nodes`, by an assignment or as a `for` loop's
    target, which is any element of what the loop walks."""
    bound: _Bound = {}
    for node in (n for top in nodes for n in ast.walk(top)):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                _bind(bound, target, node.value, returns)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            _bind(bound, node.target, node.value, returns)
        elif isinstance(node, ast.For | ast.AsyncFor):
            _bind(bound, node.target, _any_of(node.iter), returns)
    return bound


def _elements(node: ast.expr, scope: list[_Bound], seen: frozenset[str]) -> list[ast.expr]:
    """The elements of a tuple, list or set, or a dict's values, read through names."""
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        return list(node.elts)
    if isinstance(node, ast.Dict):
        return [v for v in node.values if v is not None]
    if isinstance(node, ast.Name) and node.id not in seen:
        values = next((b[node.id] for b in scope if node.id in b), [])
        return [e for v in values for e in _elements(v, scope, seen | {node.id})]
    return []


def _texts(node: ast.expr, scope: list[_Bound], seen: frozenset[str] = frozenset()) -> list[str]:
    """The literal texts a statement argument may start with, its formatted parts left out:
    a name read as each value it is bound to in its function, else in the module (`scope`),
    and a subscript as any element of what it reads."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        return ["".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Mod):
        return _texts(node.left, scope, seen)
    if isinstance(node, ast.IfExp):
        return _texts(node.body, scope, seen) + _texts(node.orelse, scope, seen)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return _texts(node.func.value, scope, seen) if node.func.attr in _STR_METHODS else []
    if isinstance(node, ast.Name) and node.id not in seen:
        values = next((b[node.id] for b in scope if node.id in b), [])
        return [t for v in values for t in _texts(v, scope, seen | {node.id})]
    if isinstance(node, ast.Subscript):
        return [t for e in _elements(node.value, scope, seen) for t in _texts(e, scope, seen)]
    return []


def _raw_mutations(path: Path) -> list[int]:
    """The lines of `path` that pass a ClickHouse mutation to `execute` itself."""
    tree = ast.parse(path.read_text())
    defs = [n for n in tree.body if isinstance(n, _Def)]
    classes = [n for n in tree.body if isinstance(n, ast.ClassDef)]
    methods = [m for c in classes for m in c.body if isinstance(m, _Def)]
    rest = [n for n in tree.body if not isinstance(n, _Def | ast.ClassDef)]
    module = _bindings(rest, {})
    # Each tuple a function of the module returns, each element as the texts it may be in
    # the function.
    returns: _Returns = {}
    for f in defs:
        scope = [_bindings([f], {}), module]
        tuples = [n.value for n in ast.walk(f) if isinstance(n, ast.Return)]
        returns[f.name] = [
            [
                _any_of(ast.List([ast.Constant(t) for t in _texts(e, scope)], ast.Load()))
                for e in r.elts
            ]
            for r in tuples
            if isinstance(r, ast.Tuple)
        ]
    units = [(f, [_bindings([f], returns), module]) for f in [*defs, *methods]]
    lines = []
    for unit, scope in [*units, *((n, [module]) for n in rest)]:
        for node in ast.walk(unit):
            if not isinstance(node, ast.Call) or getattr(node.func, "attr", "") != "execute":
                continue
            args = [*node.args, *(k.value for k in node.keywords if k.arg == "sql")]
            texts = _texts(args[0], scope) if args else []
            if any(_MUTATION.match(t) and not _PG_PLACEHOLDER.search(t) for t in texts):
                lines.append(node.lineno)
    return lines


def test_every_mutation_goes_through_mutate_org_or_says_why_not() -> None:
    raw: dict[str, list[int]] = {}
    for path in sorted((_ROOT / "server").rglob("*.py")):
        name = path.relative_to(_ROOT).as_posix()
        if path.name.startswith("pg_") or path.stem.endswith("_pg") or "/router/" in name:
            continue
        if lines := _raw_mutations(path):
            raw[name] = lines
    assert {m: lines for m, lines in raw.items() if m not in _RAW_MUTATIONS} == {}
    assert sorted(set(_RAW_MUTATIONS) - set(raw)) == []  # a listed module that no longer does


def test_no_move_starts_while_a_module_sends_its_own_mutations_of_org_rows() -> None:
    """A move waits for `MUTATIONS_MIGRATION` beside the reader marker: unset while the
    census leaves a module's mutations of org rows outside `mutate_org`, and a marker file
    above the reader marker once none is left."""
    left = sorted(m for m, why in _RAW_MUTATIONS.items() if why == _INVENTORY)
    marker = org_move.MUTATIONS_MIGRATION
    if left:
        assert marker is None, left
    else:
        assert marker is not None and marker > org_move.READER_MIGRATION
        assert len(list(MIGRATIONS_DIR.glob(f"{marker}_*.sql"))) == 1


def test_the_mutation_scan_reads_literals_names_loops_and_tuples(tmp_path: Path) -> None:
    module = tmp_path / "planted.py"
    module.write_text(
        "_SQL = 'ALTER TABLE loom.a DELETE WHERE 1'\n"
        "_BY = {'b': f'DELETE FROM loom.b WHERE {_SQL}'}\n"
        "_ALL = ('SELECT 1', 'DELETE FROM loom.e WHERE 1')\n"
        "def pair(t):\n"
        "    read = 'SELECT 2'\n"
        "    delete = f'DELETE FROM {t} WHERE 1'\n"
        "    return read, delete\n"
        "async def f(ch, t):\n"
        "    await ch.execute(f'DELETE FROM {t} WHERE org = 1')\n"
        "    await ch.execute(_SQL)\n"
        "    await ch.execute(_BY[t])\n"
        "    await ch.execute('DELETE FROM loom.c WHERE org = $1')\n"
        "    await ch.execute('SELECT 1')\n"
        "    await ch.mutate_org(['o'], 'DELETE FROM loom.d WHERE 1')\n"
        "    for sql in _ALL:\n"
        "        await ch.execute(sql, {})\n"
        "    read, delete = pair(t)\n"
        "    await ch.execute(read)\n"
        "    await ch.execute(delete)\n"
        "    await ch.execute(_SQL.replace('a', t))\n"
        "    sql = 'SELECT 3'\n"
        "class Repo:\n"
        "    async def g(self):\n"
        "        sql = 'UPDATE loom.f SET a = 1 WHERE 1'\n"
        "        await self.ch.execute(sql=sql)\n"
    )
    assert sorted(_raw_mutations(module)) == [9, 10, 11, 16, 19, 20, 25]


def test_call_classes() -> None:
    assert tenancy.call_class("/v1/memory.search") == "read"
    assert tenancy.call_class("/v1/memory.set") == "write"
    assert tenancy.call_class("/v1/memory.import") == "batch"
    assert tenancy.call_class("/v1/knowledge.source.worker.put") == "batch"
    assert tenancy.call_class("/v1/grants.revoke") == "narrows"
    assert tenancy.call_class("/oauth/revoke") == "narrows"
    assert tenancy.call_class("/healthz", "GET") == "read"
    assert tenancy.call_class("/v1/not.an.op") == "write"
    assert tenancy.call_class("/scim/v2/Groups/g1", "PATCH") == "narrows"
    assert tenancy.call_class("/scim/v2/Groups/g1", "DELETE") == "narrows"
    assert tenancy.call_class("/scim/v2/Users/u1", "DELETE") == "write"  # writes scim_users
    from server.operations.registry import OPERATIONS_BY_NAME

    # Every revocation op is an op of this build (`/v1/admin/` and `/v1/me/` are routes).
    ops = {p.removeprefix("/v1/") for p in tenancy.REVOCATIONS if p.startswith("/v1/")}
    assert {o for o in ops if not o.startswith(("admin/", "me/"))} <= set(OPERATIONS_BY_NAME)


# The tables whose narrowing writes the store's fence passes while an org is `moving`, each
# with the revocation calls that write them, and the revocation calls that write no table
# the fence judges (org-less Postgres tables or ClickHouse). A call "METHOD /prefix" is a
# SCIM route.
_SCIM_GROUPS = {"PATCH /scim/v2/Groups/", "DELETE /scim/v2/Groups/"}
_GRANT_CHANGES = {"/v1/grants.revoke", "/v1/admin/sso.unlink", *_SCIM_GROUPS}
_NARROWING_WRITERS = {
    "service_accounts": {"/v1/me/service_accounts.revoke"},
    "org_scim_tokens": {"/v1/org.scim.revoke"},
    "machine_identities": {"/v1/admin/bots.disable"},
    "org_model_calls": {"/v1/org.set_model_calls"},
    "namespace_grants": {"/v1/grants.revoke", *_SCIM_GROUPS},
    "principal_groups": _SCIM_GROUPS,
    "principal_group_members": _SCIM_GROUPS,
    "sso_links": {"/v1/admin/sso.unlink"},
    "cache_generations": _GRANT_CHANGES,
    "scope_generations": _GRANT_CHANGES,
    "governance_outbox": {
        *_GRANT_CHANGES,
        "/v1/admin/bots.disable",
        "/v1/me/service_accounts.revoke",
    },
}
_NARROWING_UNFENCED = {
    "/oauth/revoke",
    "/v1/admin/revoke_subject",
    "/v1/delegation.revoke",
    "/v1/delegation.admin_consent.revoke",
}


def test_the_fences_narrowing_writes_and_the_revocation_calls_agree() -> None:
    """Fails when the fence passes a narrowing write no revocation call makes, or when a
    revocation call is classed otherwise than `narrows`, so the gate would refuse a call
    whose writes the fence passes, or admit one no list names."""
    text = (PG_MIGRATIONS_DIR / "174_org_move.sql").read_text()
    narrowing = text.split("-- The narrowing writes", 1)[1].split("ELSE false", 1)[0]
    assert set(re.findall(r"WHEN '(\w+)'", narrowing)) == set(_NARROWING_WRITERS)
    calls = set().union(*_NARROWING_WRITERS.values()) | _NARROWING_UNFENCED
    for call in calls:
        method, _, path = call.rpartition(" ")
        assert tenancy.call_class(path + ("x" if path.endswith("/") else ""), method or "POST") == (
            "narrows"
        ), call
    named = set(tenancy.REVOCATIONS) | {f"{m} {p}" for m, p in tenancy.SCIM_REVOCATIONS}
    assert named == calls


def test_a_listed_org_is_attributable_while_the_cell_serves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states = {"d": "draining", "m": "moving", "s": "sealed", "o": "moved", "i": "incoming"}
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(org_registry, "retired", lambda _org: False)
    monkeypatch.setattr(
        org_registry,
        "listing",
        lambda org: org_move.Listing(states[org], "eu-2", "") if org in states else None,
    )
    assert [org for org in states if tenancy.attributable(org)] == ["d", "m"]
    assert not tenancy.attributable("never-read")  # neither listed nor seen held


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
    refused = await client._insert_by_org("loom.memory_usage_events", rows, token, frozenset())
    assert refused == {"x"}
    assert sent == [
        (["x", "y"], token),
        (["x"], {"insert_deduplication_token": "t1:x"}),
        (["y"], {"insert_deduplication_token": "t1:y"}),
    ]
    # One org's batch names that org; another error is raised as it came.
    sent.clear()
    assert await client._insert_by_org("t", [{"org": "x"}], None, frozenset()) == {"x"}
    assert len(sent) == 1

    async def _other(*_: Any) -> None:
        raise Exception("Code: 469. DB::Exception: Constraint `c_kind` is violated.")

    monkeypatch.setattr(ch.CHClient, "_insert_batch", _other)
    with pytest.raises(Exception, match="c_kind"):
        await client._insert_by_org("t", rows, None, frozenset())


@pytest.mark.asyncio
async def test_an_insert_a_move_refuses_marks_the_rows_that_landed_and_answers_org_moving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import retention_stamps, rmt_carry, unconfirmed

    marked: list[list[dict[str, Any]]] = []

    async def _passes(_sql: Any, _table: Any, extra: Any) -> Any:
        return extra

    async def _no_schema(*_: Any, **__: Any) -> None:
        return None

    async def _unstamped(*_: Any) -> None:
        return None

    async def _mark(_table: str, rows: list[dict[str, Any]]) -> None:
        marked.append(list(rows))

    async def _refuse_x(*_: Any) -> set[str]:
        return {"x"}

    monkeypatch.setattr(ch, "_guard_statement", _passes)
    monkeypatch.setattr(ch.CHClient, "_guard_schema", _no_schema)
    monkeypatch.setattr(retention_stamps, "stamp_rows", _unstamped)
    monkeypatch.setattr(rmt_carry, "carries", lambda _t: False)
    monkeypatch.setattr(unconfirmed, "mark_direct", _mark)
    monkeypatch.setattr(ch.CHClient, "_insert_by_org", _refuse_x)
    client = object.__new__(ch.CHClient)
    rows = [{"org": "x", "n": 1}, {"org": "y", "n": 2}]
    with pytest.raises(ch.OrgRowsRefused) as refused:
        await client.insert("loom.memory_usage_events", rows)
    assert refused.value.orgs == ["x"] and refused.value.code == "ORG_MOVING"
    assert marked == [[{"org": "y", "n": 2}]]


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
        "".join(_texts(node, []))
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
    sql = (PG_MIGRATIONS_DIR / "174_org_move.sql").read_text()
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
