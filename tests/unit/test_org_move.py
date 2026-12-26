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


class _Client:
    """A ClickHouse client whose `execute` sends `attempts` attempts, checking each as the
    client's retry ladder does, and records what each attempt saw; `query_one` answers
    a waited mutation's reads with `polls` in turn, then with `then` (done)."""

    def __init__(
        self,
        attempts: int = 1,
        polls: tuple[dict[str, Any], ...] = (),
        then: dict[str, Any] | None = None,
    ) -> None:
        self.attempts = attempts
        self.then = then or {"done": 1}
        self.calls: list[tuple[str, Any, Any]] = []
        self.seen: list[tuple[frozenset[str], float]] = []
        self.polls = list(polls)
        self.reads: list[tuple[dict[str, Any], frozenset[str]]] = []

    async def execute(
        self, sql: str, params: Any = None, *, settings: Any = None, form_params: bool = False
    ) -> int:
        self.calls.append((sql, params, settings))
        for _ in range(self.attempts):
            ch._check_attempt()
            self.seen.append((org_move.in_flight(), ch.statement_timeout_var.get()))
        return 0

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        if "system.databases" in sql:
            return {}  # the cluster read: the connected server alone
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
    await ch.mutate_org(["x"], "DELETE FROM loom.code_answers WHERE org = 'x'", client=client)  # type: ignore[arg-type]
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
    await ch.mutate_org(None, "DELETE FROM loom.code_answers WHERE 1", client=client)  # type: ignore[arg-type]
    assert on_a_cell[-1] == {org_move.ANY_ORG}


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
    )
    for sql, asked in waits:
        client = _Client(polls=({"done": 0},))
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
    failing = _Client(polls=({"done": 0, "failure": "Code: 241"},))
    with pytest.raises(BackendUnavailableError, match="Code: 241"):
        await ch.mutate_org(["x"], sql, client=failing)  # type: ignore[arg-type]
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 0.05)
    late = _Client(then={"done": 0})
    with pytest.raises(BackendTimeoutError):
        await ch.mutate_org(["x"], sql, client=late)  # type: ignore[arg-type]
    # A class with no bound (0) waits as long as the mutation runs.
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 0)
    slow = _Client(polls=({"done": 0},) * 5)
    await ch.mutate_org(["x"], sql, client=slow)  # type: ignore[arg-type]
    assert len(slow.reads) == 6 and slow.calls[0][2]["max_execution_time"] == 60.0
    await ch.mutate_org(
        ["x"],
        "ALTER TABLE loom.skills DELETE WHERE 1 SETTINGS mutations_sync = 0",
        client=slow,  # type: ignore[arg-type]
    )
    assert len(slow.reads) == 6  # asked for no wait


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
_INVENTORY = (
    "mutations of org rows that move onto `mutate_org` with the copy engine's table"
    " inventory, which classes each table a move fences"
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
    "server/core/instances.py": _NO_ORG,
    "server/core/leases.py": _NO_ORG,
    "server/core/org_registry.py": _POSTGRES,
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
    "server/core/authority_copy.py": _INVENTORY,
    "server/core/tombstone_purge.py": _INVENTORY,
    "server/identity/store/ontology_refs.py": _INVENTORY,
    "server/insights/store/audit_markers.py": _INVENTORY,
    "server/knowledge/app/state_restore.py": _INVENTORY,
    "server/knowledge/app/state_retention.py": _INVENTORY,
    "server/knowledge/store/blobs.py": _INVENTORY,
    "server/knowledge/store/catalog.py": _INVENTORY,
    "server/knowledge/store/chunk_terms.py": _INVENTORY,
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


def _leading_text(node: ast.expr, named: dict[str, ast.expr]) -> str:
    """The literal text a statement argument starts with, its formatted parts left out,
    reading a module-level constant (`named`) by its name."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _leading_text(node.left, named)
    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "format":
        return _leading_text(node.func.value, named)  # type: ignore[attr-defined]
    if isinstance(node, ast.Name) and node.id in named:
        return _leading_text(named[node.id], named)
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        table = named.get(node.value.id)
        texts = (
            [_leading_text(v, named) for v in table.values] if isinstance(table, ast.Dict) else []
        )
        return next((t for t in texts if _MUTATION.match(t)), "")
    return ""


def _raw_mutations(path: Path) -> list[int]:
    """The lines of `path` that pass a ClickHouse mutation to `execute` itself."""
    tree = ast.parse(path.read_text())
    named: dict[str, ast.expr] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name):
            named[target.id] = value
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or getattr(node.func, "attr", "") != "execute":
            continue
        args = [*node.args, *(k.value for k in node.keywords if k.arg == "sql")]
        text = _leading_text(args[0], named) if args else ""
        if _MUTATION.match(text) and not _PG_PLACEHOLDER.search(text):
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


def test_the_mutation_scan_reads_literals_constants_and_tables(tmp_path: Path) -> None:
    module = tmp_path / "planted.py"
    module.write_text(
        "_SQL = 'ALTER TABLE loom.a DELETE WHERE 1'\n"
        "_BY = {'b': f'DELETE FROM loom.b WHERE {_SQL}'}\n"
        "async def f(ch, t):\n"
        "    await ch.execute(f'DELETE FROM {t} WHERE org = 1')\n"
        "    await ch.execute(_SQL)\n"
        "    await ch.execute(_BY[t])\n"
        "    await ch.execute('DELETE FROM loom.c WHERE org = $1')\n"
        "    await ch.execute('SELECT 1')\n"
        "    await ch.mutate_org(['o'], 'DELETE FROM loom.d WHERE 1')\n"
    )
    assert _raw_mutations(module) == [4, 5, 6]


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
        _leading_text(node, {})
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
