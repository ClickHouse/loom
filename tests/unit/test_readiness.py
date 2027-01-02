"""Readiness (`/v1/health/ready`), liveness, the SIGTERM drain and the boot
warm-up: what a load balancer reads to route around a replica."""

from __future__ import annotations

import asyncio
import signal
import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

import server.boot as boot
from server import health
from server.core import readiness
from server.core.readiness import CheckResult
from server.settings import settings
from tests.unit.clock_fake import ManualClock


@pytest.fixture(autouse=True)
def _clean_registry():
    readiness._reset_for_tests()
    yield
    readiness._reset_for_tests()


def _client() -> TestClient:
    app = FastAPI()
    health.attach(app)
    return TestClient(app)


def test_live_answers_without_clickhouse(monkeypatch) -> None:
    def _no_ch():
        raise AssertionError("liveness must not touch ClickHouse")

    monkeypatch.setattr("server.core.ch.get_client", _no_ch)
    r = _client().get("/v1/health/live")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_ready_is_503_with_the_failing_check_and_200_when_all_pass() -> None:
    state = {"ok": False}
    readiness.register("keyring", lambda: readiness.result(state["ok"], "keyring not loaded"))
    readiness.register("gate", lambda: CheckResult(False, "closed"), required=False)
    r = _client().get("/v1/health/ready")
    assert r.status_code == 503
    body = r.json()
    assert body["failing"] == ["keyring"]
    assert body["checks"]["keyring"] == {"ok": False, "reason": "keyring not loaded"}
    assert body["checks"]["gate"]["required"] is False
    state["ok"] = True
    assert _client().get("/v1/health/ready").status_code == 200


def test_draining_makes_the_process_unready() -> None:
    readiness.begin_drain()
    r = _client().get("/v1/health/ready")
    assert r.status_code == 503 and r.json()["failing"] == ["draining"]


@pytest.mark.asyncio
async def test_a_raising_or_hanging_check_fails_instead_of_erroring(monkeypatch) -> None:
    monkeypatch.setattr(settings, "readiness_check_timeout_s", 0.05)

    def _boom() -> CheckResult:
        raise RuntimeError("Code: 60. Unknown table loom.grants (ch-internal-7:9440)")

    async def _hang() -> CheckResult:
        await asyncio.sleep(5)
        return CheckResult(True)

    readiness.register("boom", _boom)
    readiness.register("hang", _hang)
    state = await readiness.evaluate()
    assert not state.ready and sorted(state.failing) == ["boom", "hang"]
    # `/v1/health/ready` answers without a token: the kind, not the driver's text.
    assert state.checks["boom"].reason == "RuntimeError"


async def test_a_raising_check_is_logged_by_name_once_a_minute(caplog) -> None:
    """Probes poll readiness without a token: the text is logged, named, not per poll."""

    def _boom() -> CheckResult:
        raise RuntimeError("Code: 60. Unknown table loom.grants (ch-internal-7:9440)")

    readiness.register("grants", _boom)
    with caplog.at_level("WARNING", logger="server.core.readiness"):
        for _ in range(3):
            await readiness.evaluate()
    lines = [r.getMessage() for r in caplog.records if "failed" in r.getMessage()]
    assert len(lines) == 1 and "grants" in lines[0]


@pytest.mark.asyncio
async def test_a_cached_check_runs_once_per_ttl() -> None:
    calls: list[int] = []

    async def _ping() -> CheckResult:
        calls.append(1)
        return CheckResult(True)

    readiness.register("clickhouse", _ping, ttl_s=60)
    await asyncio.gather(*(readiness.evaluate() for _ in range(5)))
    assert len(calls) == 1


async def test_a_startup_gate_is_unready_until_it_passes_and_is_read_again_after_its_ttl(
    monkeypatch,
) -> None:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(readiness, "time", clock)
    answers = [CheckResult(False, "SELECT 1 did not answer 1"), CheckResult(True)]
    calls: list[float] = []

    async def _gate() -> CheckResult:
        calls.append(clock.t)
        return answers.pop(0)

    readiness.register("clickhouse", _gate, ttl_s=2.0, startup=True)
    state = await readiness.evaluate()
    assert state.failing == ["clickhouse"]
    assert state.checks["clickhouse"].reason == "SELECT 1 did not answer 1"
    clock.advance(1)
    assert not (await readiness.evaluate()).ready  # the cached failure, within the TTL
    clock.advance(1)
    assert (await readiness.evaluate()).ready
    assert calls == [1000.0, 1002.0]


async def test_a_passed_startup_gate_is_never_run_again(monkeypatch, caplog) -> None:
    monkeypatch.setattr(settings, "readiness_check_timeout_s", 0.05)
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(readiness, "time", clock)
    calls: list[str] = []

    async def _ping() -> CheckResult:
        calls.append("ping")
        if len(calls) == 1:
            return CheckResult(True)
        if len(calls) == 2:
            raise RuntimeError("Network Error: Server disconnected")
        await asyncio.sleep(5)
        return CheckResult(True)

    readiness.register("clickhouse", _ping, ttl_s=2.0, startup=True)
    readiness.register("migrations", lambda: CheckResult(False, "pending: 200_x.sql"), startup=True)
    readiness.register("keyring", lambda: CheckResult(True))
    with caplog.at_level("INFO", logger="server.core.readiness"):
        await readiness.evaluate()
    for _ in range(3):
        clock.advance(10)
        state = await readiness.evaluate()
        assert state.failing == ["migrations"]
    assert calls == ["ping"]
    assert [r.getMessage() for r in caplog.records] == ["readiness: startup gate clickhouse passed"]
    checks = state.as_dict()["checks"]
    assert checks["clickhouse"] == {"ok": True, "startup_gate": True}
    assert checks["migrations"] == {
        "ok": False,
        "reason": "pending: 200_x.sql",
        "startup_gate": True,
    }
    assert checks["keyring"] == {"ok": True}
    assert readiness.Readiness({}, frozenset()).as_dict()["checks"] == {}
    plain = readiness.Readiness({"keyring": CheckResult(True)}, frozenset({"keyring"}))
    assert plain.as_dict()["checks"] == {"keyring": {"ok": True}}


async def test_checks_that_are_no_startup_gate_still_fail_a_started_process(monkeypatch) -> None:
    from server.auth import revocation

    readiness.register("clickhouse", lambda: CheckResult(True), ttl_s=2.0, startup=True)
    await readiness.run_startup_gates()
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "jwt_revocation_max_stale_seconds", 600)
    age = {"s": 10.0}
    readiness.register(
        "revocation", lambda: revocation.token_state_ready(True, age["s"], "revocation")
    )
    drift = {"ok": True}
    readiness.register("config_drift", lambda: readiness.result(drift["ok"], "drifted"))
    assert (await readiness.evaluate()).ready
    age["s"] = 601.0
    assert (await readiness.evaluate()).failing == ["revocation"]
    age["s"] = 10.0
    drift["ok"] = False
    assert (await readiness.evaluate()).failing == ["config_drift"]
    drift["ok"] = True
    readiness.begin_drain()
    assert (await readiness.evaluate()).failing == ["draining"]


async def test_run_startup_gates_runs_only_the_gates_not_yet_passed() -> None:
    calls: list[str] = []
    up = {"ledger": False}

    def _check(name: str, ok: Any) -> Any:
        def check() -> CheckResult:
            calls.append(name)
            return readiness.result(ok(), "not yet")

        return check

    readiness.register("clickhouse", _check("clickhouse", lambda: True), startup=True)
    readiness.register("migrations", _check("migrations", lambda: up["ledger"]), startup=True)
    readiness.register("keyring", _check("keyring", lambda: True))
    await readiness.run_startup_gates()
    assert sorted(calls) == ["clickhouse", "migrations"]
    await readiness.run_startup_gates()
    assert sorted(calls) == ["clickhouse", "migrations", "migrations"]
    up["ledger"] = True
    assert (await readiness.evaluate()).ready  # a later probe passes the gate it saw fail
    calls.clear()
    await readiness.run_startup_gates()
    assert calls == []


def _registered_migrations_gate(monkeypatch, reads: list[dict[str, Any]]) -> Any:
    """The boot's `migrations` gate, with `schema_status` answering `reads` in turn."""
    from server.core.schema import status

    ttls: list[float | None] = []

    async def _status(*, ttl_s: float | None = None, now: float | None = None) -> dict[str, Any]:
        ttls.append(ttl_s)
        return reads.pop(0)

    monkeypatch.setattr(status, "schema_status", _status)
    monkeypatch.setattr(boot, "SKIPPED_PENDING_MIGRATIONS", ())
    monkeypatch.setattr(boot, "SKIPPED_PG_MIGRATIONS", ())
    monkeypatch.setattr(settings, "ready_requires_mirrors", False)
    boot.register_readiness_checks(object())
    entry = readiness._CHECKS["migrations"]
    monkeypatch.setattr(readiness, "_CHECKS", {"migrations": replace(entry, ttl_s=0.0)})
    return ttls


async def test_the_migrations_gate_passes_only_on_a_ledger_read_that_succeeded(
    monkeypatch,
) -> None:
    unreadable = {"pending": None, "ledger_only": None, "applied": None, "error": "DatabaseError"}
    ttls = _registered_migrations_gate(monkeypatch, [unreadable, {"pending": []}])

    state = await readiness.evaluate()
    assert state.failing == ["migrations"]
    assert state.checks["migrations"].reason == "migrations ledger unreadable: DatabaseError"
    assert (await readiness.evaluate()).ready
    assert ttls == [0, 0]  # a fresh read each time, never the minute's cached answer


async def test_a_boot_whose_pending_read_failed_stays_unready_while_clickhouse_fails(
    monkeypatch,
) -> None:
    def _ch_down() -> list[str]:
        raise RuntimeError("Network Error: Server disconnected")

    boot.run_boot_migrations_if_enabled(lambda _: 0, enabled=False, pending=_ch_down)
    assert boot.SKIPPED_PENDING_MIGRATIONS == ()
    unreadable = {"pending": None, "error": "OperationalError"}
    _registered_migrations_gate(monkeypatch, [unreadable, unreadable])

    for _ in range(2):
        state = await readiness.evaluate()
        assert state.checks["migrations"].reason == "migrations ledger unreadable: OperationalError"


async def test_the_migrations_gate_fails_on_skipped_files_and_postgres_drift(monkeypatch) -> None:
    from server.core import pg_profile
    from server.core.schema.pg_migrate import MigrationDrift

    _registered_migrations_gate(monkeypatch, [{"pending": []}] * 3)
    monkeypatch.setattr(boot, "SKIPPED_PENDING_MIGRATIONS", ("200_x.sql",))
    state = await readiness.evaluate()
    assert state.checks["migrations"].reason == "pending: 200_x.sql"

    monkeypatch.setattr(boot, "SKIPPED_PENDING_MIGRATIONS", ())
    monkeypatch.setattr(boot, "SKIPPED_PG_MIGRATIONS", (f"pg:{pg_profile.LEDGER_UNREADABLE}",))
    pg_answers: list[Any] = [[pg_profile.LEDGER_UNREADABLE], MigrationDrift("002_x.sql"), []]

    async def _pending_files() -> list[str]:
        answer = pg_answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(pg_profile, "pending_files", _pending_files)
    state = await readiness.evaluate()
    assert state.checks["migrations"].reason == f"pending: pg:{pg_profile.LEDGER_UNREADABLE}"
    state = await readiness.evaluate()
    assert state.checks["migrations"].reason == "MigrationDrift"
    assert (await readiness.evaluate()).ready and boot.SKIPPED_PG_MIGRATIONS == ()


class _Driver:
    """A ClickHouse driver that answers `SELECT 1` until `down`, then drops every socket."""

    down = False

    async def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        from clickhouse_connect.driver.exceptions import OperationalError

        if _Driver.down:
            raise OperationalError("Network Error: Server disconnected")
        return SimpleNamespace(column_names=("one",), result_rows=[(1,)])

    async def close(self) -> None:
        return None


async def test_a_started_replica_stays_ready_while_its_requests_answer_503(monkeypatch) -> None:
    """Once its gates passed, a ClickHouse outage leaves the replica in rotation: its
    requests answer the retryable 503 BACKEND_UNAVAILABLE, and /v1/health still says
    ClickHouse is down."""
    import httpx

    import server.core.ch as ch_mod
    from server.core.errors import register_exception_handler
    from server.core.schema import status

    monkeypatch.setattr(_Driver, "down", False)
    ch = ch_mod.CHClient()
    ch._client = _Driver()

    async def _connect() -> None:
        ch._client = _Driver()

    async def _current(**_: Any) -> dict[str, Any]:
        return {"pending": []}

    monkeypatch.setattr(ch, "connect", _connect)
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(status, "schema_status", _current)
    monkeypatch.setattr(boot, "SKIPPED_PENDING_MIGRATIONS", ())
    monkeypatch.setattr(boot, "SKIPPED_PG_MIGRATIONS", ())
    boot.register_readiness_checks(ch)
    gates = {n: e for n, e in readiness._CHECKS.items() if e.startup}
    monkeypatch.setattr(readiness, "_CHECKS", gates)
    await readiness.run_startup_gates()
    monkeypatch.setattr(_Driver, "down", True)

    app = FastAPI()
    health.attach(app)
    register_exception_handler(app)

    @app.post("/v1/memory.count")
    async def _count() -> dict[str, Any]:
        return {"rows": await ch.query_all("SELECT count() FROM loom.memories")}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://loom") as client:
        ready = await client.get("/v1/health/ready")
        assert ready.status_code == 200, ready.json()
        whole = await client.get("/v1/health")
        assert whole.status_code == 503 and whole.json()["ch_ok"] is False
        op = await client.post("/v1/memory.count")
    assert op.status_code == 503 and op.headers["Retry-After"] == "1"
    assert op.json()["detail"]["code"] == "BACKEND_UNAVAILABLE"


class _PointReads:
    """A ClickHouse client that records each point read with the statement bound and the
    query tag it ran under, then answers `answer` or raises it."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.reads: list[tuple[str, dict[str, Any] | None, float]] = []
        self.tags: list[str] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        from server.core.ch import current_query_tag, statement_timeout_var

        self.reads.append((sql, params, statement_timeout_var.get()))
        self.tags.append(current_query_tag())
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def _registered_keeper_check(monkeypatch, ch: Any) -> Any:
    """The boot's `keeper` check reading `ch`, the only check registered."""
    monkeypatch.setattr(settings, "ready_requires_mirrors", False)
    boot.register_readiness_checks(ch)
    entry = readiness._CHECKS["keeper"]
    monkeypatch.setattr(readiness, "_CHECKS", {"keeper": entry})
    return entry


def test_a_lost_keeper_is_reported_and_keeps_the_replica_in_rotation(monkeypatch) -> None:
    """Every replica shares the Keeper: a required check would take them all out of
    rotation at once, so its loss is named and never listed in `failing`."""
    from server.core import leases

    monkeypatch.setattr(settings, "readiness_check_timeout_s", 1.5)
    ch = _PointReads(RuntimeError("Code: 999. Coordination error: Connection loss (keeper-0:9181)"))
    entry = _registered_keeper_check(monkeypatch, ch)
    assert (entry.required, entry.startup, entry.ttl_s) == (False, False, 5.0)

    answer = _client().get("/v1/health/ready")

    assert answer.status_code == 200
    assert answer.json() == {
        "ready": True,
        "failing": [],
        "checks": {
            "draining": {"ok": True},
            # Answered without a token: the error's kind, never the driver's text.
            "keeper": {"ok": False, "reason": "RuntimeError", "required": False},
        },
    }
    # One KeeperMap point read of a fixed key, under a readiness check's bound, tagged
    # as the check's own in the query log.
    assert ch.reads == [(leases.LOCK_HOLDER, {"name": boot.KEEPER_PROBE_KEY}, 1.5)]
    assert ch.tags == ["readiness.keeper"]


@pytest.mark.asyncio
async def test_a_reported_check_holds_no_probe_once_it_has_answered(monkeypatch) -> None:
    """A reported check cannot make the process unready, so it must not make a probe late
    either: a prober that gives up sooner than the check's bound would count every replica
    failed at once. Fails when a probe waits for the read of a lapsed answer, when two
    reads run at once, or when the answer the read brings is not the next probe's."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(readiness, "time", clock)
    monkeypatch.setattr(settings, "readiness_check_timeout_s", 600.0)  # the parked read is not cut
    release = asyncio.Event()
    calls = 0

    async def check() -> CheckResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            return CheckResult(True)
        await release.wait()  # a read that does not answer
        return CheckResult(False, "lost")

    readiness.register("keeper", check, required=False, ttl_s=5.0)
    assert (await readiness.evaluate()).checks["keeper"] == CheckResult(True)

    clock.advance(6.0)  # the answer lapsed
    for _ in range(3):  # each probe answers at once, with the last answer
        answer = await asyncio.wait_for(readiness.evaluate(), timeout=30.0)
        assert answer.ready and answer.checks["keeper"] == CheckResult(True)
    await asyncio.sleep(0)
    assert calls == 2  # one read behind the probes

    read = readiness._reads.running(readiness._CHECKS["keeper"])
    assert read is not None
    release.set()
    await read
    assert (await readiness.evaluate()).checks["keeper"] == CheckResult(False, "lost")
    assert calls == 2  # inside its TTL again: no third read


@pytest.mark.asyncio
async def test_a_reported_answer_far_past_its_ttl_is_not_shown(monkeypatch) -> None:
    """A process nothing probed for a while answers its next probe with a read, as its
    first probe did: the last answer could be an hour old. Fails when a probe shows an
    answer older than its TTL plus the lag, or waits for one inside the lag."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(readiness, "time", clock)
    answers = [CheckResult(True), CheckResult(False, "lost"), CheckResult(True)]

    async def check() -> CheckResult:
        return answers.pop(0)

    readiness.register("keeper", check, required=False, ttl_s=5.0)
    assert (await readiness.evaluate()).checks["keeper"] == CheckResult(True)

    clock.advance(5.0 + readiness.REPORTED_LAG_S)  # past the lag: the read's own answer
    assert (await readiness.evaluate()).checks["keeper"] == CheckResult(False, "lost")

    clock.advance(5.0 + readiness.REPORTED_LAG_S - 0.5)  # inside it: the last answer
    assert (await readiness.evaluate()).checks["keeper"] == CheckResult(False, "lost")
    for _ in range(10):  # until the read behind that probe has answered
        if not answers:
            break
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert (await readiness.evaluate()).checks["keeper"] == CheckResult(True)
    assert answers == []


async def _turns(until: Any) -> None:
    """Loop turns until `until()` holds, then the few more a second waiter needs."""
    for _ in range(50):
        if until():
            break
        await asyncio.sleep(0)
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_first_probes_share_one_read_and_one_that_gives_up_leaves_it(monkeypatch) -> None:
    """The first probes of a process wait for one read between them, and a probe that
    stops waiting leaves that read to the others. Fails when each probe starts its own
    read, or when a probe that is cancelled takes the read down with it."""
    monkeypatch.setattr(settings, "readiness_check_timeout_s", 600.0)  # the parked read is not cut
    release = asyncio.Event()
    calls = 0

    async def check() -> CheckResult:
        nonlocal calls
        calls += 1
        await release.wait()
        return CheckResult(True)

    readiness.register("keeper", check, required=False, ttl_s=5.0)
    gives_up = asyncio.create_task(readiness.evaluate())
    stays = asyncio.create_task(readiness.evaluate())
    await _turns(lambda: calls)
    assert calls == 1 and not gives_up.done() and not stays.done()

    gives_up.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gives_up
    release.set()
    answer = await asyncio.wait_for(stays, timeout=30.0)
    assert answer.checks["keeper"] == CheckResult(True)
    assert calls == 1


@pytest.mark.asyncio
async def test_a_check_registered_again_does_not_join_the_earlier_ones_read(monkeypatch) -> None:
    """A read belongs to the registration that started it. Fails when the first probe of
    a check registered under the same name waits for the earlier check's read and shows
    its answer."""
    monkeypatch.setattr(settings, "readiness_check_timeout_s", 600.0)  # the parked read is not cut
    release = asyncio.Event()
    parked = False

    async def earlier() -> CheckResult:
        nonlocal parked
        parked = True
        await release.wait()
        return CheckResult(False, "earlier")

    async def later() -> CheckResult:
        return CheckResult(True)

    readiness.register("keeper", earlier, required=False, ttl_s=5.0)
    first = asyncio.create_task(readiness.evaluate())
    await _turns(lambda: parked)
    readiness.register("keeper", later, required=False, ttl_s=5.0)

    answer = await asyncio.wait_for(readiness.evaluate(), timeout=30.0)
    assert answer.checks["keeper"] == CheckResult(True)
    release.set()
    assert (await first).checks["keeper"] == CheckResult(False, "earlier")


def test_the_lite_health_reads_outlast_a_checks_bound(monkeypatch) -> None:
    """Loom Lite's launcher and SDK read the health routes of a server whose answer may
    take a check's bound. Fails when one of them gives up at or under the default bound:
    a store that answers slowly would then read as no server."""
    import urllib.request

    from loom import lite as sdk_lite

    from server.cli import lite

    waits: list[float] = []

    def launcher_get(url: str, *, timeout: float) -> tuple[int, None]:
        waits.append(timeout)
        return 200, None

    def sdk_open(url: str, *, timeout: float) -> Any:
        waits.append(timeout)
        raise OSError("nothing answers")

    monkeypatch.setattr(lite, "_http_get_json", launcher_get)
    monkeypatch.setattr(urllib.request, "urlopen", sdk_open)
    lite._running("http://127.0.0.1:9")
    lite._readiness("http://127.0.0.1:9")
    sdk_lite._get("http://127.0.0.1:9/v1/health")

    bound = type(settings).model_fields["readiness_check_timeout_s"].default
    assert len(waits) == 3 and all(wait > bound for wait in waits)


@pytest.mark.asyncio
async def test_a_checks_read_carries_its_own_tag_and_no_probes_request() -> None:
    """Every check's statements are tagged `readiness.<name>` in the query log, whichever
    probe or op started the read, and a reported check's read is every probe's: it runs
    with no probe's context. Fails when a reported read inherits its starter's context, or
    a check runs under its caller's tag."""
    from contextvars import ContextVar

    from server.core.ch import current_query_tag, query_tag

    request: ContextVar[str] = ContextVar("probing_request", default="")
    seen: dict[str, tuple[str, str]] = {}

    def checked(name: str) -> Any:
        async def check() -> CheckResult:
            seen[name] = (current_query_tag(), request.get())
            return CheckResult(True)

        return check

    readiness.register("governance_journal", checked("reported"), required=False, ttl_s=15.0)
    readiness.register("revocation", checked("required"))
    request.set("req-1")
    with query_tag("ops.incidents req-1"):
        await readiness.evaluate()

    assert seen == {
        "reported": ("readiness.governance_journal", ""),
        "required": ("readiness.revocation", "req-1"),
    }


@pytest.mark.asyncio
async def test_a_required_check_with_a_ttl_is_still_waited_for(monkeypatch) -> None:
    """Only a reported check is read behind the probe: a required one decides the answer,
    so a probe that finds its answer lapsed waits for the read."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(readiness, "time", clock)
    answers = [CheckResult(True), CheckResult(False, "down")]

    async def check() -> CheckResult:
        return answers.pop(0)

    readiness.register("token_state", check, ttl_s=5.0)
    assert (await readiness.evaluate()).ready
    clock.advance(6.0)
    assert (await readiness.evaluate()).failing == ["token_state"]


@pytest.mark.parametrize("row", [None, {"holder": "replica-1", "stale": 0}])
async def test_a_keeper_that_answers_passes_with_or_without_the_key(monkeypatch, row: Any) -> None:
    """The check asks whether the Keeper answers, not who holds the key it reads."""
    entry = _registered_keeper_check(monkeypatch, _PointReads(row))
    assert await readiness._run(entry) == CheckResult(True)


def test_the_app_serves_the_probes_ahead_of_the_dashboard() -> None:
    """The dashboard catch-all attaches last; the probes are API routes."""
    from server.main import app

    r = TestClient(app).get("/v1/health/ready")
    assert r.headers["content-type"].startswith("application/json")
    assert "ready" in r.json()
    assert TestClient(app).get("/v1/health/live").json() == {"status": "ok"}


def test_the_model_gate_lets_the_probes_through() -> None:
    from server.transport.model_maintenance import _control_request

    for path in ("/v1/health/live", "/v1/health/ready"):
        assert _control_request({"path": path, "method": "GET"})


def test_boot_registers_every_check(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ready_requires_mirrors", False)
    boot.register_readiness_checks(object())
    assert set(readiness.names()) == {
        "clickhouse",
        "migrations",
        "clickhouse_floor",
        "revocation",
        "keyring",
        "sealing_root",
        "label_scope",
        "grant_watermark",
        "capacity_class",
        "tracker_registry",
        "code_registry",
        "code_audience_config",
        "runtime_overrides",
        "calibration",
        "config_drift",
        "sandbox",
        "model_work_gate",
        "governance_journal",
        "restore_recovery_target",
        "keeper",
    }
    # The two ClickHouse reads and the sealing configuration gate startup; no Postgres
    # check is registered.
    gates = {name for name, entry in readiness._CHECKS.items() if entry.startup}
    assert gates == {"clickhouse", "migrations", "sealing_root"}
    monkeypatch.setattr(settings, "ready_requires_mirrors", True)
    boot.register_readiness_checks(object())
    assert "mirrors" in readiness.names()


def test_the_assistant_check_is_registered_only_where_one_is_configured(monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ready_requires_mirrors", False)
    monkeypatch.setattr(settings, "assistant_enabled", False)
    monkeypatch.setattr(readiness, "_CHECKS", {})
    boot.register_readiness_checks(object())
    assert not {"assistant", "assistant_provider"} & set(readiness.names())
    monkeypatch.setattr(settings, "assistant_enabled", True)
    boot.register_readiness_checks(object())
    # Reported, never required: a deployment whose assistant is down still serves.
    for name in ("assistant", "assistant_provider"):
        assert readiness._CHECKS[name].required is False


def test_the_capacity_class_is_reported_never_required_and_listed_as_a_warn_incident(
    monkeypatch,
) -> None:
    from server.core import capacity_class
    from server.insights.app import capacity_class as capacity_class_app
    from server.insights.app import incidents
    from server.insights.store import ops as ops_store

    monkeypatch.setattr(settings, "ready_requires_mirrors", False)
    monkeypatch.setattr(readiness, "_CHECKS", {})
    boot.register_readiness_checks(object())
    entry = readiness._CHECKS["capacity_class"]
    assert (entry.required, entry.ttl_s, entry.startup) == (False, 300.0, False)

    async def reading(**_kw: Any) -> capacity_class.Observed:
        return capacity_class.Observed(vectors=8_500_000, documents=0, namespaces=0)

    monkeypatch.setattr(ops_store, "capacity_class_reading", reading)
    monkeypatch.setattr(capacity_class_app, "get_client", lambda: object())
    monkeypatch.setattr(settings, "capacity_class", "10m")
    monkeypatch.setattr(readiness, "_CHECKS", {"capacity_class": entry})
    [incident] = asyncio.run(incidents._readiness())
    assert (incident.kind, incident.subject, incident.severity) == (
        "readiness",
        "capacity_class",
        "warn",
    )
    assert incident.detail.startswith("capacity class 10m: past 80% of its vectors bound")
    # Within its bound the check passes, and nothing is listed.
    monkeypatch.setattr(settings, "capacity_class", "100m")
    monkeypatch.setattr(readiness, "_CHECKS", {"capacity_class": replace(entry, ttl_s=0.0)})
    assert asyncio.run(incidents._readiness()) == []


def test_the_capacity_class_check_reads_nothing_with_no_class_declared(monkeypatch) -> None:
    from server.insights.app import capacity_class as capacity_class_app

    def unread() -> Any:
        raise AssertionError("no class declared: nothing to read")

    monkeypatch.setattr(capacity_class_app, "get_client", unread)
    monkeypatch.setattr(settings, "capacity_class", "")
    assert asyncio.run(capacity_class_app.readiness_check()) == readiness.result(True, "")


def test_a_stale_grant_watermark_is_reported_but_not_required(monkeypatch) -> None:
    import time

    from server.core import grant_cache

    grant_cache.clear()
    assert not grant_cache.readiness_check().ok
    monkeypatch.setattr(grant_cache, "_polled_at", time.monotonic())
    assert grant_cache.readiness_check().ok


def test_token_state_needs_a_loaded_fresh_snapshot(monkeypatch) -> None:
    from server.auth.revocation import token_state_error, token_state_fresh, token_state_ready
    from server.settings import settings

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "jwt_revocation_max_stale_seconds", 600)
    assert not token_state_ready(False, float("inf"), "keyring").ok
    assert "old" in token_state_ready(True, 900.0, "keyring").reason
    assert token_state_ready(True, 10.0, "keyring").ok
    # A snapshot exactly jwt_revocation_max_stale_seconds old is still fresh.
    assert token_state_fresh(True, 600.0)
    assert token_state_error(True, 600.0, "keyring") == ""
    assert token_state_ready(True, 600.0, "keyring").ok
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert token_state_ready(False, float("inf"), "keyring").ok


def test_a_keyring_of_another_root_is_unready_outside_a_deployment(monkeypatch) -> None:
    import dataclasses

    from server.auth import keyring
    from server.settings import settings

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(settings, "deployment", False)
    keyring._reset_for_tests(loaded=True)
    try:
        assert keyring.readiness_check().ok
        monkeypatch.setattr(keyring, "_view", dataclasses.replace(keyring._view, root_row="other"))
        assert "LOOM_JWT_SECRET" in keyring.readiness_check().reason
    finally:
        keyring._reset_for_tests(loaded=True)


def test_keyring_reports_its_age() -> None:
    from server.auth import keyring

    keyring._reset_for_tests(loaded=False)
    assert keyring.snapshot_age_seconds() == float("inf")
    keyring._reset_for_tests(loaded=True)
    assert keyring.snapshot_age_seconds() < 5


def test_sandbox_check_only_when_required(monkeypatch) -> None:
    from server.code.app.index import sandbox
    from server.settings import settings

    monkeypatch.setattr(settings, "code_sandbox_required", False)
    assert sandbox.readiness_check().ok
    monkeypatch.setattr(settings, "code_sandbox_required", True)
    monkeypatch.setattr(sandbox, "layout_refusal", lambda: "")
    monkeypatch.setattr(sandbox, "_available", None)
    assert sandbox.readiness_check().reason == "sandbox probe not finished"
    monkeypatch.setattr(sandbox, "_available", False)
    assert not sandbox.readiness_check().ok
    monkeypatch.setattr(sandbox, "_available", True)
    assert sandbox.readiness_check().ok


def test_drift_makes_the_process_unready(monkeypatch) -> None:
    from server.core import deployment_config

    monkeypatch.setattr(deployment_config, "drift", lambda: ["LOOM_EMBEDDING_MODEL differs"])
    assert deployment_config.readiness_check().reason == "LOOM_EMBEDDING_MODEL differs"
    monkeypatch.setattr(deployment_config, "drift", lambda: [])
    assert deployment_config.readiness_check().ok


def test_mirrors_wait_for_clones_and_not_for_failures(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from server.code.app.index import mirrors
    from server.code.domain.index import repos
    from server.settings import settings

    def _entry(name: str) -> SimpleNamespace:
        return SimpleNamespace(
            git_dir=str(tmp_path / f"{name}.git"),
            label=name,
            git_remote="",
            source="config",
            namespace=name,
        )

    entries = [_entry("here"), _entry("queued"), _entry("broken")]
    (tmp_path / "here.git").mkdir()
    monkeypatch.setattr(settings, "git_history", "local")
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(mirrors, "_QUEUED", {entries[1].git_dir})
    monkeypatch.setattr(mirrors, "_LISTED", asyncio.Event())
    mirrors._LISTED.set()
    monkeypatch.setattr(
        mirrors,
        "job_state",
        lambda d: ("failed", "auth refused") if d == entries[2].git_dir else ("", ""),
    )
    status = mirrors.mirror_status()
    assert status["ready"] == 1 and status["failed"] == {"auth refused": 1}
    # `/v1/health/ready` answers without a token: no count, no entry's label.
    assert asyncio.run(mirrors.readiness_check()).reason == "a mirror is cloning on this host"
    monkeypatch.setattr(mirrors, "_QUEUED", set())
    assert asyncio.run(mirrors.readiness_check()).ok


def test_mirrors_are_unready_until_the_warm_up_has_listed_its_clones(monkeypatch) -> None:
    from server.code.app.index import mirrors
    from server.code.domain.index import repos
    from server.settings import settings

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "git_history", "local")
    monkeypatch.setattr(settings, "code_mirror_warmup", True)
    monkeypatch.setattr(repos, "configured_repos", lambda: [])
    monkeypatch.setattr(mirrors, "_LISTED", asyncio.Event())
    got = asyncio.run(mirrors.readiness_check())
    assert not got.ok and "warm-up" in got.reason
    mirrors._LISTED.set()
    assert asyncio.run(mirrors.readiness_check()).ok
    mirrors._LISTED.clear()
    monkeypatch.setattr(settings, "code_mirror_warmup", False)  # nothing queues at boot
    assert asyncio.run(mirrors.readiness_check()).ok


def test_health_walks_the_mirrors_only_when_asked(monkeypatch) -> None:
    from server.code.app.index import mirrors
    from server.settings import settings

    async def _down() -> tuple[bool, str]:
        return False, "down"

    walked: list[int] = []
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(health, "_ping_clickhouse", _down)
    monkeypatch.setattr(mirrors, "mirror_status", lambda: walked.append(1) or {"ready": 0})
    # With auth off the block is served as counted (test_health_error_text).
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert "mirrors" not in _client().get("/v1/health").json() and not walked
    assert _client().get("/v1/health?include=mirrors").json()["mirrors"] == {"ready": 0}


@pytest.mark.asyncio
async def test_boot_waits_for_the_first_loads(monkeypatch) -> None:
    """The first tracker, override and bundle loads land before startup completes."""
    from server.core import runtime_overrides
    from server.tracker.app import registry_sources

    boot._WARM.clear()
    monkeypatch.setattr(boot, "_OVERRIDES_ADOPTED", False)
    loaded: list[str] = []

    async def _refresh(*, force=False, ch=None):
        await asyncio.sleep(0.05)
        loaded.append("tracker")
        return []

    async def _load(*, ch=None):
        await asyncio.sleep(0.05)
        loaded.append("overrides")
        return {}

    monkeypatch.setattr(registry_sources, "refresh_db_sources", _refresh)
    monkeypatch.setattr(runtime_overrides, "load", _load)
    monkeypatch.setattr("server.core.ratelimit.get_limiter", lambda: _Adopt())
    monkeypatch.setattr("server.observability.budgets.get_overrides", lambda: _Adopt())
    monkeypatch.setattr("server.tracker.app.contract.warm_at_boot", _noop)

    async def _publish(assets_dir, *, published_by="", ch=None):
        await asyncio.sleep(0.05)
        loaded.append("assets")
        return 0

    monkeypatch.setattr("server.storage.frontend_assets.publish", _publish)
    tasks = [boot.start_tracker_sources_refresher(object()), boot.start_runtime_overrides()]
    boot.publish_frontend_assets(object())
    try:
        names = ("tracker_registry", "runtime_overrides", "frontend_assets")
        late = await boot.await_warm_up(2.0, names)
        assert late == [] and sorted(loaded) == ["assets", "overrides", "tracker"]
        assert boot._OVERRIDES_ADOPTED
    finally:
        for t in tasks:
            t.cancel()
        boot.cancel_boot_tasks()


@pytest.mark.asyncio
async def test_warm_up_is_bounded() -> None:
    boot._WARM.clear()
    assert await boot.await_warm_up(0.05, ("tracker_registry",)) == ["tracker_registry"]


class _Adopt:
    def adopt(self, _snapshot) -> None:
        return None


async def _noop() -> None:
    return None


@pytest.mark.asyncio
async def test_a_failing_rerank_entry_check_leaves_the_first_adopt_in_place(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the startup line about rerank entries with no endpoint, failing, keeps
    the first adopt from counting or stops the overrides loop."""
    from server.core import runtime_overrides

    boot._WARM.clear()
    monkeypatch.setattr(boot, "_OVERRIDES_ADOPTED", False)

    async def _load(*, ch: Any = None) -> dict[str, Any]:
        return {}

    def _unreadable(_values: Any) -> list[str]:
        raise ValueError("unreadable")

    monkeypatch.setattr(runtime_overrides, "load", _load)
    monkeypatch.setattr("server.core.ratelimit.get_limiter", lambda: _Adopt())
    monkeypatch.setattr("server.observability.budgets.get_overrides", lambda: _Adopt())
    monkeypatch.setattr("server.settings.rerank_unmatched", _unreadable)
    task = boot.start_runtime_overrides()
    try:
        assert await boot.await_warm_up(2.0, ("runtime_overrides",)) == []
        for _ in range(100):
            if "rerank endpoint entries not checked" in caplog.text:
                break
            await asyncio.sleep(0.01)
        assert "rerank endpoint entries not checked" in caplog.text
        assert boot._OVERRIDES_ADOPTED and not task.done()
    finally:
        task.cancel()
        boot.cancel_boot_tasks()


def test_a_rerank_default_naming_no_endpoint_is_logged_as_reranking_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the startup line calls a default that names no endpoint an unused entry:
    it is used, and reranks nothing."""
    monkeypatch.setattr(settings, "rerank_endpoints_json", "{}")
    monkeypatch.setattr(settings, "rerank_endpoint_tokens_json", "{}")
    monkeypatch.setattr(settings, "rerank_endpoint_options_json", "{}")
    monkeypatch.setattr(settings, "code_search_rerank_default", "")
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "ghost")
    with caplog.at_level("WARNING", logger="server.boot"):
        boot._log_rerank_unmatched()
    assert [r.getMessage() for r in caplog.records] == [
        "LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT: 'ghost' names no endpoint of "
        "LOOM_RERANK_ENDPOINTS_JSON, so it reranks nothing"
    ]


@pytest.mark.asyncio
async def test_sigterm_turns_unready_and_stops_uvicorn_after_the_delay(monkeypatch) -> None:
    """The first SIGTERM drains; uvicorn's handler runs after the delay."""
    from server.settings import settings

    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signals need the main thread")
    monkeypatch.setattr(settings, "shutdown_ready_delay_s", 1.0)
    got: list[int] = []

    class _Server(uvicorn.Server):
        def handle_exit(self, sig, frame) -> None:
            got.append(sig)

    old = signal.signal(signal.SIGTERM, _Server(uvicorn.Config(app=_noop)).handle_exit)
    try:
        assert boot.install_drain_on_sigterm()
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(0.02)
        assert readiness.draining() and got == []
        await asyncio.sleep(1.5)
        assert got == [signal.SIGTERM]
    finally:
        signal.signal(signal.SIGTERM, old)


def test_not_installed_over_a_foreign_handler() -> None:
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signals need the main thread")
    old = signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        assert not asyncio.run(_install())
    finally:
        signal.signal(signal.SIGTERM, old)


async def _install() -> bool:
    return boot.install_drain_on_sigterm()


@pytest.mark.asyncio
async def test_installed_over_the_handler_of_the_installed_uvicorn() -> None:
    """The handler uvicorn's own Server puts on SIGTERM while it serves."""
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signals need the main thread")
    with uvicorn.Server(uvicorn.Config(app=_noop)).capture_signals():
        assert boot.install_drain_on_sigterm()
        assert signal.getsignal(signal.SIGTERM).__name__ == "_handler"


@pytest.mark.asyncio
async def test_usage_labels_drain_with_a_waited_insert(monkeypatch) -> None:
    """The shutdown drain lands buffered labels, and waits for the insert."""
    import inspect

    from server.core.ch_writes import async_insert_settings
    from server.memory.store import usage

    seen: list[dict] = []

    class _CH:
        async def insert(self, table, rows, *, settings=None, **_):
            seen.append(settings)

    usage._reset_for_tests()
    usage._USAGE_BUFFER.append({"memory_id": "m", "actor": ""})
    monkeypatch.setattr(usage, "_default_client", lambda: _CH())
    await usage.drain()
    assert seen == [async_insert_settings(background=True)]
    assert "_usage.drain(wait_s=" in inspect.getsource(boot.drain_writes)
    usage._reset_for_tests()


@pytest.mark.asyncio
async def test_shutdown_drains_share_a_budget_before_retirement(monkeypatch) -> None:
    import inspect
    from types import SimpleNamespace

    from server import main
    from server.core import instances
    from server.insights.app.provider_barrier import SHUTDOWN_RETIRE_S

    clock = [100.0]
    calls = []
    wait_timeouts = []
    ch, lease, supervisor, emitter = object(), object(), object(), object()

    async def stop(client):
        assert client is ch
        calls.append("stop")
        clock[0] += 3.0

    async def drains(actual_lease, actual_supervisor, actual_emitter):
        assert (actual_lease, actual_supervisor, actual_emitter) == (lease, supervisor, emitter)
        calls.append("drains")
        clock[0] += 2.0

    async def wait(tasks, **kwargs):
        wait_timeouts.append(kwargs["timeout"])
        return await asyncio.wait(tasks, **kwargs)

    async def leave(client, *, budget_s):
        assert client is ch
        calls.append("retire")
        assert budget_s == SHUTDOWN_RETIRE_S + 5.0

    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(main, "asyncio", SimpleNamespace(wait=wait))
    monkeypatch.setattr(instances, "stop", stop)
    monkeypatch.setattr(main, "_shutdown_drains", drains)
    monkeypatch.setattr(boot, "leave_deployment", leave)
    monkeypatch.setattr(instances, "SHUTDOWN_DRAIN_BUDGET_S", 10.0)

    await main._shut_down(ch, lease, supervisor, emitter)

    assert calls == ["stop", "drains", "retire"]
    assert wait_timeouts == [7.0]
    life = inspect.getsource(main.lifespan)
    assert "await _shut_down(" in life and "ch.disconnect()" not in life


def test_the_lifespan_waits_for_warm_up_within_its_setting() -> None:
    import inspect

    from server import main

    src = inspect.getsource(main.lifespan)
    assert "settings.boot_warmup_timeout_s" in src and '"frontend_assets"' in src


def test_the_lifespan_runs_the_startup_gates_after_the_warm_up() -> None:
    """Each uvicorn process of a pod evaluates its own gates before its first probe."""
    import inspect

    from server import main

    src = inspect.getsource(main.lifespan)
    assert "await _readiness.run_startup_gates()" in src
    assert src.index("await boot.await_warm_up(") < src.index("run_startup_gates()")


def test_the_lifespan_starts_the_mirror_warm_up_itself() -> None:
    import inspect

    from server import main

    assert "boot.start_mirror_loops()" in inspect.getsource(main.lifespan)
    assert "start_warmup()" in inspect.getsource(boot.start_mirror_loops)
    assert "start_warmup" not in inspect.getsource(boot.start_tracker_sources_refresher)


def test_the_code_registry_check_fails_until_the_first_read(monkeypatch) -> None:
    from server.code.app.index import repo_registry
    from server.code.domain.index import repos
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "_registry_loaded", False)
    assert repo_registry.readiness_check() == readiness.CheckResult(
        False, "the self-service repository registry is not read"
    )
    monkeypatch.setattr(repos, "_registry_loaded", True)
    assert repo_registry.readiness_check().ok
