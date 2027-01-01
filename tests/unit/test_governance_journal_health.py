"""The governance journal's health (server/workers/governance_journal_health.py): each
reason with its repair, which names its setting or step and a docs anchor; a fault the
store shows, by its own read or the drainer's, never read as an outage; the recovery
target by failure domain; the readiness check not required; a bench server's drainer
never keeps it alive; and doctor's check closes the Postgres pool of its own loop."""

from __future__ import annotations

import ast
import asyncio
import json
import re
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import backup_points, object_store, pg
from server.core import governance_journal_store as journal_store
from server.settings import settings
from server.workers import governance_journal_health as health_mod
from server.workers import status_store
from tests.fixtures.governance import JournalPg, MemoryJournalStore, genesis_pending, journal_env
from tests.unit import clickhouse_local

ROOT = Path(__file__).resolve().parents[2]
ANCHOR = re.compile(r"docs/operations/[a-z-]+\.md#[a-z0-9-]+")


class StatusRows:
    """`loom.worker_status` rows of the drainer, as `NEWEST_PASS_SQL` reads them."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.fail = False
        self.windows: list[int] = []  # each read's `within_s`

    def add(
        self, label: str, age_s: float, counts: dict[str, int] | None = None, **outcome: int
    ) -> None:
        """A pass's row; `counts` are the public counts it declared (a drainer pass of the
        lease holder declares `configured`), `outcome` what else its detail holds."""
        detail = {"configured": 1, **(counts or {})} if counts is not None else {}
        self.rows.append(
            {
                "instance_label": label,
                "pass_finished": datetime.now(UTC) - timedelta(seconds=age_s),
                "detail": json.dumps(detail | outcome),
            }
        )

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        assert sql == status_store.NEWEST_PASS_SQL
        if self.fail:
            raise ConnectionError("status store down")
        self.windows.append(params["within_s"])
        now = datetime.now(UTC)
        mine = [
            r
            for r in self.rows
            if status_store.is_deployment_label(r["instance_label"])
            and params["worker"] == health_mod.WORKER
            and (now - r["pass_finished"]).total_seconds() <= params["within_s"]
            and (not params["counted"] or params["counted"] in json.loads(r["detail"]))
        ]
        if not mine:
            return {"finished": datetime(1970, 1, 1), "last_detail": ""}
        newest = max(mine, key=lambda r: r["pass_finished"])
        return {"finished": newest["pass_finished"], "last_detail": newest["detail"]}


@pytest.fixture
def status(monkeypatch: pytest.MonkeyPatch) -> StatusRows:
    rows = StatusRows()
    monkeypatch.setattr(status_store, "_client", lambda: rows)
    return rows


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> MemoryJournalStore:
    ring = journal_env(monkeypatch)
    st = MemoryJournalStore()
    asyncio.run(st.append([genesis_pending(ring)]))
    monkeypatch.setattr(journal_store, "configured", lambda: "bucket")
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **k: st)
    monkeypatch.setattr(settings, "governance_journal_failure_domain", "zone-b")
    monkeypatch.setattr(backup_points, "first_completed", _no_point)
    health_mod._reset_for_tests()
    return st


async def _no_point(*_: Any, **__: Any) -> datetime | None:
    return None


def _health() -> health_mod.JournalHealth:
    return asyncio.run(health_mod.health())


def test_no_store_does_not_meet_the_recovery_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(journal_store, "configured", lambda: "")
    h = _health()
    assert (h.ok, h.reason, h.recovery_target, h.status()) == (
        False,
        "recovery target not met: no governance journal store",
        "not_met",
        "warn",
    )
    assert "governance_journal_store" in h.repair and ANCHOR.search(h.repair)


def test_a_draining_store_in_its_own_domain_is_met(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    status.add("deploy:workers", 3, {"head_seq": 1, "oldest_undrained_seconds": 2})
    h = _health()
    assert (h.ok, h.reason, h.recovery_target, h.status()) == (True, "", "met", "ok")
    assert h.head_seq == 1 and h.current_kid == "ak-1"
    assert h.coverage_start == datetime(2026, 3, 1, 9, 58, tzinfo=UTC)
    assert h.detail().startswith("journal on the document bucket, genesis ")
    assert "failure domain zone-b; first covered restore point: none yet" in h.detail()


def _pass_row(label: str, age_s: int, detail: str) -> str:
    return (
        f"(generateUUIDv4(), '{health_mod.WORKER}', '{label}', "
        f"now64(3) - INTERVAL {age_s + 1} SECOND, now64(3) - INTERVAL {age_s} SECOND, 'ok', "
        f"'{detail}', 1)"
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_healthy_drainer_pass_meets_the_check_on_clickhouse(
    store: MemoryJournalStore, tmp_path: Path
) -> None:
    """Fails when `NEWEST_PASS_SQL` does not run on ClickHouse, such as an aggregate aliased
    to a column its WHERE reads (code 184): every check would answer an unread status store
    while the drainer appends."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("worker_status"))
    rows = (
        _pass_row(
            "deploy:workers", 3, '{"configured":1,"head_seq":1,"oldest_undrained_seconds":2}'
        ),
        # Newer, and left out: a pass that stood aside for the lease, and a bench server's.
        _pass_row("deploy:workers-2", 1, '{"lease_held_elsewhere":1}'),
        _pass_row("bench:run", 1, '{"configured":1,"store_fault":1}'),
    )
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.worker_status (pass_id, worker, instance_label, pass_started, "
            "pass_finished, status, detail, version) VALUES " + ", ".join(rows)
        )
    )
    h = asyncio.run(health_mod.health(ch=ch))
    assert (h.ok, h.reason, h.head_seq, h.oldest_undrained_seconds) == (True, "", 1, 2)


def test_the_first_covered_point_is_the_first_governance_backup_after_coverage(
    store: MemoryJournalStore, status: StatusRows, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[tuple[str, datetime]] = []

    async def first(group: str, *, after: datetime, ch: Any = None) -> datetime | None:
        asked.append((group, after))
        return datetime(2026, 3, 1, 10, 30)

    monkeypatch.setattr(backup_points, "first_completed", first)
    status.add("deploy:workers", 3)
    h = _health()
    assert asked == [("governance", datetime(2026, 3, 1, 9, 58))]
    assert h.first_covered_point == datetime(2026, 3, 1, 10, 30, tzinfo=UTC)
    assert "first covered restore point: 2026-03-01T10:30Z" in h.detail()


def test_an_unread_backup_record_reads_as_no_covered_point(
    store: MemoryJournalStore, status: StatusRows, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any, **__: Any) -> datetime | None:
        raise ConnectionError("clickhouse down")

    monkeypatch.setattr(backup_points, "first_completed", down)
    status.add("deploy:workers", 3, {"oldest_undrained_seconds": 0})
    h = _health()
    assert (h.ok, h.first_covered_point) == (True, None)


@pytest.mark.parametrize(
    ("domain", "reason"),
    [("", health_mod.NO_DOMAIN), ("ClickHouse", health_mod.SHARED_DOMAIN)],
)
def test_an_undeclared_or_shared_failure_domain_warns_with_its_reason(
    store: MemoryJournalStore,
    status: StatusRows,
    monkeypatch: pytest.MonkeyPatch,
    domain: str,
    reason: str,
) -> None:
    monkeypatch.setattr(settings, "governance_journal_failure_domain", domain)
    status.add("deploy:workers", 3, {"oldest_undrained_seconds": 0})
    h = _health()
    assert (h.ok, h.reason, h.recovery_target, h.status()) == (True, reason, "not_met", "warn")
    assert "governance_journal_failure_domain" in h.repair and ANCHOR.search(h.repair)


def test_an_unreachable_store_fails_and_shows_the_drainers_counts(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    """Fails when the answer for an unreachable store leaves out the outbox wait the
    drainer's failed passes still measure, which the alert fires on."""
    status.add("deploy:workers", 3, {"oldest_undrained_seconds": 75})
    store.down = True
    h = _health()
    assert h.reason == (
        "governance_journal_unavailable: bucket unreachable (EndpointConnectionError)"
    )
    assert (h.ok, h.reachable, h.status()) == (False, False, "fail")
    assert h.oldest_undrained_seconds == 75
    assert "credentials and network" in h.repair and ANCHOR.search(h.repair)


def test_a_bench_servers_fresh_pass_never_keeps_a_stale_drainer_alive(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    status.add("bench:run-7", 1, {})
    status.add("deploy:workers:green", 120, {})
    h = _health()
    assert h.reason == "governance_journal_unavailable: no drainer pass in the last 60 s"
    assert "LOOM_BACKGROUND_WORKERS" in h.repair and ANCHOR.search(h.repair)


def test_the_check_reads_only_the_drainers_recent_passes(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    """Fails when the read has no time bound: every readiness evaluation would scan each
    pass the table keeps, about one per process every 5 s for 30 days."""
    status.add("deploy:workers", 3, {"oldest_undrained_seconds": 0})
    assert _health().ok
    assert status.windows == [600]
    assert (
        "pass_started >= now64(3) - toIntervalSecond({within_s:UInt32})"
        in status_store.NEWEST_PASS_SQL
    )


def test_a_pass_that_stood_aside_for_the_lease_never_keeps_a_stuck_holder_alive(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    """Fails when the check reads the newest pass of any process: a second process that
    found the lease held passes every 5 s and declares no counts, while the holder is
    stuck."""
    status.add("deploy:workers:blue", 120, {"oldest_undrained_seconds": 0})
    status.add("deploy:workers:green", 1, lease_held_elsewhere=1)
    h = _health()
    assert h.reason == "governance_journal_unavailable: no drainer pass in the last 60 s"


def test_an_audit_key_with_no_private_part_names_its_cause(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    status.add("deploy:workers", 2, {"audit_key_gone": 1, "oldest_undrained_seconds": 30})
    h = _health()
    assert (h.ok, h.reason, h.status()) == (False, health_mod.KEY_GONE, "fail")
    assert "loom.audit_keys" in h.repair and ANCHOR.search(h.repair)


def test_an_unread_status_store_fails_closed(store: MemoryJournalStore, status: StatusRows) -> None:
    status.fail = True
    assert _health().reason == (
        "governance_journal_unavailable: no drainer pass in the last 60 s "
        "(the worker status store could not be read)"
    )


def test_a_head_row_moved_off_the_last_record_is_named_as_a_fault_of_a_store_that_answered(
    monkeypatch: pytest.MonkeyPatch, status: StatusRows
) -> None:
    """Fails when a fault the store shows reads as an unreachable store: its repair would
    send an operator to the network, and `loom doctor` would leave out the setup of a store
    that answered. Fails too when the answer leaves out the genesis, which the fault does
    not touch, or the outbox wait the drainer's failed passes measure."""
    ring = journal_env(monkeypatch)
    db = JournalPg()
    db.install(monkeypatch)
    asyncio.run(journal_store.PostgresStore().append([genesis_pending(ring, store="postgres")]))
    db.head |= {"seq": 0, "record_hash": bytes(32)}
    reader = journal_store.PostgresStore(read_only=True)
    monkeypatch.setattr(journal_store, "configured", lambda: "postgres")
    monkeypatch.setattr(journal_store, "open_store", lambda *a, **k: reader)
    monkeypatch.setattr(settings, "governance_journal_failure_domain", "zone-b")
    health_mod._reset_for_tests()
    status.add("deploy:workers", 3, {"store_fault": 1, "oldest_undrained_seconds": 75})
    h = _health()
    assert h.reason == (
        "governance_journal_unavailable: loom.governance_journal_head does not name the "
        "journal's last record (1)"
    )
    assert (h.ok, h.reachable, h.status()) == (False, True, "fail")
    assert h.repair == health_mod.REPAIRS["fault"]
    assert h.genesis_appended_at is not None and h.current_kid == "ak-1"
    assert h.oldest_undrained_seconds == 75
    assert "no genesis yet" not in h.detail()


def test_a_fault_the_drainer_met_is_named_before_the_wait_it_causes(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    """Fails when a bucket object that does not follow the one before, which only the
    drainer's take-over and append read, surfaces as a waiting row whose repair sends an
    operator to the drainer's last error instead of the export that names the fault."""
    status.add("deploy:workers", 2, {"store_fault": 1, "oldest_undrained_seconds": 75})
    h = _health()
    assert (h.ok, h.reachable, h.reason, h.status()) == (
        False,
        True,
        health_mod.STORE_FAULT,
        "fail",
    )
    assert "loom governance-journal export" in h.repair and ANCHOR.search(h.repair)


def test_a_row_waiting_past_a_minute_fails(store: MemoryJournalStore, status: StatusRows) -> None:
    status.add("deploy:workers", 2, {"oldest_undrained_seconds": 75})
    h = _health()
    assert h.reason == "governance_journal_unavailable: an outbox row has waited 75 s"
    assert "/v1/admin/workers.status" in h.repair and ANCHOR.search(h.repair)


def test_a_drainer_whose_passes_all_raise_is_named_by_the_wait(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    """Fails when a drainer that holds the lease and raises every pass (a malformed outbox
    row) reads as one that does not run: its repair would send an operator to the workers
    process and the lease, while the rows wait behind the failure."""
    status.add("deploy:workers", 120, {"oldest_undrained_seconds": 0})
    for age_s in (12, 7, 2):
        status.add("deploy:workers", age_s, {"undrained": 1, "oldest_undrained_seconds": 95})
    h = _health()
    assert h.reason == "governance_journal_unavailable: an outbox row has waited 95 s"
    assert h.repair == health_mod.REPAIRS["waiting"]


def test_a_store_that_answers_reads_and_refuses_every_append_fails_at_once(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    """Fails when a drainer pass the store refused passes the check while no outbox row has
    waited a minute: on a bucket without object lock the check's own read answers, and
    every append is refused."""
    status.add("deploy:workers", 2, {"store_failed": 1, "oldest_undrained_seconds": 0})
    h = _health()
    assert (h.ok, h.reachable, h.reason, h.status()) == (
        False,
        True,
        health_mod.STORE_FAILED,
        "fail",
    )
    assert "object lock" in h.repair and ANCHOR.search(h.repair)


def test_a_pass_that_could_not_read_the_outbox_never_meets_the_check(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    """Fails when a pass whose outbox read failed reads as no row waiting: with the outbox's
    store down and the journal store up, the check would pass while nothing drains. A pass
    waiting for the genesis reads no outbox and meets it."""
    status.add("deploy:workers", 2, {})
    h = _health()
    assert (h.ok, h.reason, h.status()) == (False, health_mod.UNMEASURED, "fail")
    assert "/v1/admin/workers.status" in h.repair and ANCHOR.search(h.repair)

    status.add("deploy:workers", 1, {"genesis_waiting": 1})
    assert _health().ok


def test_every_repair_names_a_setting_or_step_and_an_anchor() -> None:
    for repair in health_mod.REPAIRS.values():
        assert ANCHOR.search(repair), repair
        assert re.search(
            r"governance_journal_\w+|document_object_store|LOOM_\w+|object lock|"
            r"credentials|loom\.audit_keys|loom governance-journal export|"
            r"/v1/admin/workers\.status",
            repair,
        ), repair
    pages = {
        "backup-and-recovery.md": "governance-journal-store",
        "alerts.md": "loomgovernancejournalfailing",
    }
    for page, anchor in pages.items():
        text = (ROOT / "docs" / "operations" / page).read_text(encoding="utf-8")
        heading = {
            "governance-journal-store": "## Governance journal store",
            "loomgovernancejournalfailing": "## LoomGovernanceJournalFailing",
        }[anchor]
        assert heading in text, page


def test_readiness_registers_the_check_as_not_required() -> None:
    tree = ast.parse((ROOT / "server" / "boot.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", "") == "register"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "governance_journal"
    ]
    assert len(calls) == 1
    keywords = {k.arg: ast.literal_eval(k.value) for k in calls[0].keywords}
    assert keywords == {"required": False, "ttl_s": 15.0}


class DoctorClient:
    """The doctor's client as a stand-in whose close takes `close_s` and counts its ends.
    Its connect is patched out, and `_ch.disconnect` runs as it is."""

    def __init__(self, close_s: float = 0.0) -> None:
        self.close_s, self.closes = close_s, 0

    async def disconnect(self) -> None:
        await asyncio.sleep(self.close_s)
        self.closes += 1


def doctor_client(monkeypatch: pytest.MonkeyPatch, close_s: float = 0.0) -> DoctorClient:
    from server.cli import doctor
    from server.core import ch as ch_module

    async def connect(*_: Any, **__: Any) -> None:
        return None

    client = DoctorClient(close_s)
    monkeypatch.setattr(doctor, "connect_declared", connect)
    monkeypatch.setattr(ch_module, "get_client", lambda: client)
    return client


@pytest.mark.parametrize("raises", [False, True])
def test_doctor_closes_the_postgres_pool_of_its_own_loop(
    monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    """The read's close closes the pool once, on the read's loop. Fails with the pool
    closed twice."""
    from server.cli import doctor

    closed: list[asyncio.AbstractEventLoop] = []
    loops: list[asyncio.AbstractEventLoop] = []

    async def close_pool() -> None:
        closed.append(asyncio.get_running_loop())

    async def health(**_: Any) -> health_mod.JournalHealth:
        loops.append(asyncio.get_running_loop())
        if raises:
            raise RuntimeError("store read failed")
        return _journal_health(limitation=health_mod.POSTGRES_LIMITATION)

    async def setup(_kind: str) -> list[tuple[str, str]]:
        return [("PASS", "append-only triggers present")]

    monkeypatch.setattr(pg, "close_pool", close_pool)
    monkeypatch.setattr(health_mod, "health", health)
    monkeypatch.setattr(health_mod, "store_setup", setup)
    monkeypatch.setattr(journal_store, "configured", lambda: "postgres")
    client = doctor_client(monkeypatch)
    name, grade, detail = doctor._doctor_governance_journal_check()
    assert name == "governance_journal"
    assert closed == loops
    assert client.closes == 1
    if raises:
        assert grade == "FAIL" and "not checked" in detail
    else:
        assert grade == "PASS"
        assert "append-only triggers present" in detail
        assert health_mod.POSTGRES_LIMITATION in detail


@pytest.mark.parametrize(("client_s", "pool_s"), [(1.0, 0.0), (0.0, 1.0)])
def test_doctor_closes_the_pool_when_a_close_runs_past_the_bound(
    monkeypatch: pytest.MonkeyPatch, client_s: float, pool_s: float
) -> None:
    """The journal answers at once under a 0.5 s bound, then the client's close or the
    pool's takes a second: the line is the journal's, and both closes run to their end
    once, the pool's on the read's loop. Fails with ('FAIL', 'not checked: TimeoutError')
    and the slow close cut."""
    from server.cli import doctor

    closed: list[asyncio.AbstractEventLoop] = []
    loops: list[asyncio.AbstractEventLoop] = []

    async def close_pool() -> None:
        await asyncio.sleep(pool_s)
        closed.append(asyncio.get_running_loop())

    async def health(**_: Any) -> health_mod.JournalHealth:
        loops.append(asyncio.get_running_loop())
        return _journal_health()

    async def setup(_kind: str) -> list[tuple[str, str]]:
        return [("PASS", "append-only triggers present")]

    monkeypatch.setattr(pg, "close_pool", close_pool)
    monkeypatch.setattr(health_mod, "health", health)
    monkeypatch.setattr(health_mod, "store_setup", setup)
    monkeypatch.setattr(journal_store, "configured", lambda: "postgres")
    client = doctor_client(monkeypatch, client_s)
    monkeypatch.setattr(doctor, "_GOVERNANCE_JOURNAL_READ_S", 0.5)
    name, grade, detail = doctor._doctor_governance_journal_check()
    assert (name, grade) == ("governance_journal", "PASS")
    assert "append-only triggers present" in detail
    assert client.closes == 1
    assert closed == loops


def _journal_health(**over: Any) -> health_mod.JournalHealth:
    values: dict[str, Any] = {
        "store": "postgres",
        "reachable": True,
        "ok": True,
        "reason": "",
        "repair": "",
        "failure_domain": "zone-b",
        "genesis_appended_at": None,
        "coverage_start": None,
        "current_kid": None,
        "head_seq": None,
        "oldest_undrained_seconds": None,
        "lag_seconds": None,
        "first_covered_point": None,
        "recovery_target": "met",
        "limitation": "",
    }
    return health_mod.JournalHealth(**(values | over))


@pytest.mark.parametrize(
    ("h", "setup", "grade", "expected"),
    [
        # Before the workers run, as before go-live: the setup is read all the same.
        (
            {"ok": False, "reason": health_mod.NO_PASS},
            [("PASS", "append-only triggers present")],
            "FAIL",
            "append-only triggers present",
        ),
        (
            {"ok": True},
            RuntimeError("trigger read failed"),
            "FAIL",
            "the journal store's setup was not read (RuntimeError)",
        ),
        (
            {"ok": False, "reachable": False, "reason": "governance_journal_unavailable: x"},
            AssertionError("an unreachable store's setup is not read"),
            "FAIL",
            "governance_journal_unavailable: x",
        ),
    ],
    ids=["no-drainer-pass", "setup-fails", "unreachable"],
)
def test_doctor_reads_the_setup_whenever_the_store_answered(
    monkeypatch: pytest.MonkeyPatch,
    h: dict[str, Any],
    setup: Any,
    grade: str,
    expected: str,
) -> None:
    from server.cli import doctor

    async def health(**_: Any) -> health_mod.JournalHealth:
        return _journal_health(**h)

    async def store_setup(_kind: str) -> list[tuple[str, str]]:
        if isinstance(setup, Exception):
            raise setup
        return list(setup)

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(health_mod, "health", health)
    monkeypatch.setattr(health_mod, "store_setup", store_setup)
    monkeypatch.setattr(journal_store, "configured", lambda: "bucket")
    monkeypatch.setattr(doctor, "connect_declared", nothing)
    monkeypatch.setattr(doctor, "disconnect", nothing)
    _, got, detail = doctor._doctor_governance_journal_check()
    assert got == grade
    assert expected in detail
    assert h.get("reachable", True) or "setup" not in detail


class SetupPg:
    """`pg.fetch` and `pg.fetchrow` answering the doctor's trigger and privilege reads."""

    def __init__(self, *, owned: bool, lacking: Collection[tuple[str, str]] = ()) -> None:
        self.owned, self.lacking = owned, lacking

    async def fetch(self, sql: str, *_: Any) -> list[dict[str, Any]]:
        assert sql == health_mod.PG_TRIGGERS
        return [{"tgname": t} for t in health_mod._TRIGGERS]

    async def fetchrow(self, sql: str, *_: Any) -> dict[str, Any]:
        assert sql == health_mod.PG_PRIVILEGES
        held = {f"p{i}": need not in self.lacking for i, need in enumerate(health_mod.PG_NEEDED)}
        return {"owned": self.owned, **held}


@pytest.mark.parametrize(
    ("owned", "lacking", "grade", "text"),
    [
        (True, set(), "WARN", "the server's role owns loom.governance_journal"),
        (
            False,
            {("loom.governance_journal", "INSERT")},
            "FAIL",
            "the server's role lacks INSERT on loom.governance_journal",
        ),
        (False, set(), "PASS", "loom.governance_journal is owned by another role"),
    ],
    ids=["owned", "given-away-without-grants", "given-away-with-grants"],
)
def test_postgres_setup_checks_the_owner_and_the_grants_the_drain_needs(
    monkeypatch: pytest.MonkeyPatch,
    owned: bool,
    lacking: set[tuple[str, str]],
    grade: str,
    text: str,
) -> None:
    """Fails when the table given to another role, as the operations page says, is checked
    without the grants: the drain's insert would then fail with no reason named."""
    fake = SetupPg(owned=owned, lacking=lacking)
    monkeypatch.setattr(pg, "fetch", fake.fetch)
    monkeypatch.setattr(pg, "fetchrow", fake.fetchrow)
    lines = asyncio.run(health_mod.store_setup("postgres"))
    assert lines[0] == ("PASS", "append-only triggers present")
    assert lines[1][0] == grade and lines[1][1].startswith(text), lines[1]
    assert grade == "PASS" or ANCHOR.search(lines[1][1])


@pytest.mark.parametrize(
    ("rules", "grade", "text"),
    [
        (object_store.BucketRules(True, None), "PASS", "versioning enabled"),
        (object_store.BucketRules(True, None, error="AccessDenied"), "PASS", "versioning enabled"),
        (
            object_store.BucketRules(False, None, error="AccessDenied"),
            "WARN",
            "the bucket's versioning was not read (AccessDenied)",
        ),
        (object_store.BucketRules(False, None), "FAIL", "versioning is not enabled"),
    ],
    ids=["no-lifecycle-rule", "lifecycle-unread", "versioning-unread", "not-versioned"],
)
def test_bucket_setup_grades_what_the_journal_needs_and_not_the_lifecycle(
    store: MemoryJournalStore,
    monkeypatch: pytest.MonkeyPatch,
    rules: object_store.BucketRules,
    grade: str,
    text: str,
) -> None:
    """Fails when the journal's lines grade the noncurrent-version lifecycle, which the
    `document_bucket_lifecycle` line grades already, or read a bucket's replicas."""
    asked: list[bool] = []

    def bucket_rules(_bucket: str, _prefix: str, *, replicas: bool = True) -> Any:
        asked.append(replicas)
        return rules

    monkeypatch.setattr(object_store, "object_lock", lambda _b: {"ObjectLockEnabled": "Enabled"})
    monkeypatch.setattr(object_store, "bucket_rules", bucket_rules)
    lines = asyncio.run(health_mod.store_setup("bucket"))
    assert lines[0] == ("PASS", "object lock enabled, no default retention")
    assert lines[1][0] == grade and lines[1][1].startswith(text), lines[1]
    assert lines[2] == ("PASS", "the bucket refuses a second create-if-absent write")
    assert asked == [False]
    assert not any("lifecycle" in line for _, line in lines)
