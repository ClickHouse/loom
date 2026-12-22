"""The governance journal's health (server/workers/governance_journal_health.py): each
reason with its repair, which names its setting or step and a docs anchor; the recovery
target by failure domain; the readiness check not required; a bench server's drainer
never keeps it alive; and doctor's check closes the Postgres pool of its own loop."""

from __future__ import annotations

import ast
import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import governance_journal_store as journal_store
from server.core import pg
from server.settings import settings
from server.workers import governance_journal_health as health_mod
from server.workers import status_store
from tests.fixtures.governance import MemoryJournalStore, genesis_pending, journal_env

ROOT = Path(__file__).resolve().parents[2]
ANCHOR = re.compile(r"docs/operations/[a-z-]+\.md#[a-z0-9-]+")


class StatusRows:
    """`loom.worker_status` rows of the drainer, as `NEWEST_PASS_SQL` reads them."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.fail = False

    def add(self, label: str, age_s: float, counts: dict[str, int] | None = None) -> None:
        self.rows.append(
            {
                "instance_label": label,
                "pass_finished": datetime.now(UTC) - timedelta(seconds=age_s),
                "detail": json.dumps(counts or {}),
            }
        )

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
        assert sql == status_store.NEWEST_PASS_SQL
        if self.fail:
            raise ConnectionError("status store down")
        mine = [
            r
            for r in self.rows
            if status_store.is_deployment_label(r["instance_label"])
            and params["worker"] == health_mod.WORKER
        ]
        if not mine:
            return {"finished": datetime(1970, 1, 1), "detail": ""}
        newest = max(mine, key=lambda r: r["pass_finished"])
        return {"finished": newest["pass_finished"], "detail": newest["detail"]}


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
    health_mod._reset_for_tests()
    return st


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
    status.add("deploy:workers", 3)
    h = _health()
    assert (h.ok, h.reason, h.recovery_target, h.status()) == (True, reason, "not_met", "warn")
    assert "governance_journal_failure_domain" in h.repair and ANCHOR.search(h.repair)


def test_an_unreachable_store_fails(store: MemoryJournalStore, status: StatusRows) -> None:
    status.add("deploy:workers", 3)
    store.down = True
    h = _health()
    assert h.reason == (
        "governance_journal_unavailable: bucket unreachable (EndpointConnectionError)"
    )
    assert (h.ok, h.status()) == (False, "fail")
    assert "credentials and network" in h.repair and ANCHOR.search(h.repair)


def test_a_bench_servers_fresh_pass_never_keeps_a_stale_drainer_alive(
    store: MemoryJournalStore, status: StatusRows
) -> None:
    status.add("bench:run-7", 1)
    status.add("deploy:workers:green", 120)
    h = _health()
    assert h.reason == "governance_journal_unavailable: no drainer pass in the last 60 s"
    assert "LOOM_BACKGROUND_WORKERS" in h.repair and ANCHOR.search(h.repair)


def test_an_unread_status_store_fails_closed(store: MemoryJournalStore, status: StatusRows) -> None:
    status.fail = True
    assert _health().reason == (
        "governance_journal_unavailable: no drainer pass in the last 60 s "
        "(the worker status store could not be read)"
    )


def test_a_row_waiting_past_a_minute_fails(store: MemoryJournalStore, status: StatusRows) -> None:
    status.add("deploy:workers", 2, {"oldest_undrained_seconds": 75})
    h = _health()
    assert h.reason == "governance_journal_unavailable: an outbox row has waited 75 s"
    assert "object lock" in h.repair and ANCHOR.search(h.repair)


def test_every_repair_names_a_setting_or_step_and_an_anchor() -> None:
    for repair in health_mod.REPAIRS.values():
        assert ANCHOR.search(repair), repair
        assert re.search(
            r"governance_journal_\w+|document_object_store|LOOM_\w+|object lock|"
            r"credentials",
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


@pytest.mark.parametrize("raises", [False, True])
def test_doctor_closes_the_postgres_pool_of_its_own_loop(
    monkeypatch: pytest.MonkeyPatch, raises: bool
) -> None:
    from server.cli import doctor

    closed: list[asyncio.AbstractEventLoop] = []
    loops: list[asyncio.AbstractEventLoop] = []

    async def close_pool() -> None:
        closed.append(asyncio.get_running_loop())

    async def health(**_: Any) -> health_mod.JournalHealth:
        loops.append(asyncio.get_running_loop())
        if raises:
            raise RuntimeError("store read failed")
        return health_mod.JournalHealth(
            store="postgres", ok=True, reason="", repair="", failure_domain="zone-b",
            genesis_appended_at=None, coverage_start=None, current_kid=None, head_seq=None,
            oldest_undrained_seconds=None, lag_seconds=None, first_covered_point=None,
            recovery_target="met", limitation=health_mod.POSTGRES_LIMITATION,
        )  # fmt: skip

    async def setup(_kind: str) -> list[tuple[str, str]]:
        return [("PASS", "append-only triggers present")]

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "close_pool", close_pool)
    monkeypatch.setattr(health_mod, "health", health)
    monkeypatch.setattr(health_mod, "store_setup", setup)
    monkeypatch.setattr(journal_store, "configured", lambda: "postgres")
    monkeypatch.setattr(doctor, "connect_declared", nothing)
    monkeypatch.setattr(doctor, "disconnect", nothing)
    name, grade, detail = doctor._doctor_governance_journal_check()
    assert name == "governance_journal"
    assert closed == loops
    if raises:
        assert grade == "FAIL" and "not checked" in detail
    else:
        assert grade == "PASS"
        assert "append-only triggers present" in detail
        assert health_mod.POSTGRES_LIMITATION in detail
