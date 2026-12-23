"""Readiness: each check fails under its own name and clears on the next pass once fixed;
the gauges report every check each pass; the status file carries check names, and the
log what each points at; a second replica on an embedded file waits without an event
connection, and answers once it holds the file."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from conftest import Backend, ask, eventually
from fake_loom import ABSENT, FakeLoom
from loom_chat_app import adapters, app, metrics, readiness
from loom_chat_app.adapters.base import PlatformError
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.readiness import CHECKS, Readiness
from loom_chat_app.store.base import Store, StoreUnavailable

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)


class Clock:
    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


@dataclass
class World:
    loom: FakeLoom
    platform: MemoryPlatform
    store: Store
    backend: Backend
    clock: Clock
    undo: list[Callable[[], Any]] = field(default_factory=list)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def world(fake_loom: FakeLoom, platform: MemoryPlatform, backend: Backend, clock: Clock) -> World:
    return World(fake_loom, platform, backend.store, backend, clock)


@pytest.fixture
async def make_readiness(
    make_config: Callable[..., ChatAppConfig],
    world: World,
) -> AsyncIterator[Callable[..., Readiness]]:
    clients: list[LoomClient] = []

    def make(identity: dict[str, Any] | None = None) -> Readiness:
        cfg = make_config(identity=identity)
        client = LoomClient(cfg)
        clients.append(client)
        return Readiness(cfg, client, world.store, world.platform, clock=world.clock)

    yield make
    for client in clients:
        await client.close()


class Gauges:
    """The readiness instruments' last values."""

    def __init__(self) -> None:
        self.ready: list[int] = []
        self.not_ready: dict[str, int] = {}
        self.failures: dict[str, int] = {}
        self.days: list[float] = []


@pytest.fixture
def gauges(monkeypatch: pytest.MonkeyPatch) -> Gauges:
    seen = Gauges()

    class Ready:
        def set(self, value: int, attributes: dict[str, str] | None = None) -> None:
            seen.ready.append(value)

    class NotReady:
        def set(self, value: int, attributes: dict[str, str]) -> None:
            seen.not_ready[attributes["check"]] = value

    class Failures:
        def add(self, value: int, attributes: dict[str, str]) -> None:
            check = attributes["check"]
            seen.failures[check] = seen.failures.get(check, 0) + value

    class Days:
        def set(self, value: float, attributes: dict[str, str] | None = None) -> None:
            seen.days.append(value)

    monkeypatch.setattr(metrics, "READY", Ready())
    monkeypatch.setattr(metrics, "NOT_READY", NotReady())
    monkeypatch.setattr(metrics, "READINESS_FAILURES", Failures())
    monkeypatch.setattr(metrics, "TOKEN_DAYS_LEFT", Days())
    return seen


def logged(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in capsys.readouterr().err.splitlines()]


def _who(**fields: Any) -> Callable[[World], None]:
    def apply(w: World) -> None:
        w.loom.who = fields

    return apply


def _ceiling(**entry: Any) -> Callable[[World], None]:
    def apply(w: World) -> None:
        w.loom.ceiling = [{"namespace": "handbook", "open": True, "granted": True, **entry}]

    return apply


def _attribution(w: World) -> None:
    # Attribution reads what the app reads, so it fails once a namespace is not open.
    w.loom.who = {"acting_for_mode": "attribution"}
    w.loom.ceiling = [{"namespace": "handbook", "open": False, "granted": True}]


def _health(w: World) -> None:
    w.loom.health_status = 503


def _disconnected(w: World) -> None:
    w.platform.down_s = readiness.DISCONNECTED_GRACE_S + 1


def _store_down(w: World) -> None:
    async def ping() -> None:
        raise StoreUnavailable("connection_refused")

    w.store.ping = ping  # type: ignore[method-assign]
    w.undo.append(lambda: vars(w.store).pop("ping"))


def _scope(w: World) -> None:
    w.platform.scopes = frozenset({"chat:write", "reactions:write"})
    w.platform.granted = frozenset({"chat:write"})


def _old_ask(w: World) -> None:
    w.loom.capabilities = {
        "audit_reads_required": "off",
        "ops": [{"name": "assistant.ask", "request_fields": ["question"]}],
    }


def _no_ask(w: World) -> None:
    w.loom.capabilities = {"audit_reads_required": "off", "ops": []}


def _audited(w: World) -> None:
    w.loom.capabilities = {**w.loom.capabilities, "audit_reads_required": "bots"}


@dataclass(frozen=True)
class Case:
    expected: str
    breaks: Callable[[World], None]
    identity: dict[str, Any] = field(default_factory=dict)


CASES = {
    "disconnected": Case("platform_disconnected", _disconnected),
    "health": Case("loom_not_ready", _health),
    "store": Case("store_unreachable", _store_down),
    "unauthenticated": Case("token_invalid", _who(authenticated=False)),
    "writer_bot": Case("token_not_viewer", _who(ns_roles={"handbook": "writer"})),
    "writer_token": Case("token_not_viewer", _who(wielded_roles=["writer"], ns_roles={})),
    "namespace": Case("namespace_unreachable", _who(namespaces=[])),
    "untrusted": Case("not_trusted_caller", _who(impersonated_by="")),
    "attribution": Case("acting_for_not_strict", _attribution),
    "no_grant": Case("required_grant_unsatisfiable", _ceiling(granted=False)),
    "wide_ceiling": Case(
        "ceiling_not_answer_set",
        _who(namespaces=["handbook", "payroll"], ns_roles={"handbook": "viewer"}),
    ),
    "expiring": Case("token_expiring", _who(exp=int(time.time()) + 800)),
    "scope": Case("missing_scope:reactions:write", _scope),
    "ask_fields": Case("contract_too_old", _old_ask),
    "no_ask": Case("contract_too_old", _no_ask),
    "no_ceiling_access": Case("contract_too_old", _who(ceiling_access=ABSENT)),
    "no_acting_for_mode": Case("contract_too_old", _who(acting_for_mode=ABSENT)),
    "no_own_grant": Case("contract_too_old", _who(holds_own_grant=ABSENT)),
    "audited": Case("unmapped_service_refused", _audited, {"unmapped": "service"}),
}


def _fix(w: World) -> None:
    w.loom.who = {}
    w.loom.who_error = None
    w.loom.ceiling = [{"namespace": "handbook", "open": True, "granted": True}]
    w.loom.capabilities = {
        "audit_reads_required": "off",
        "ops": [{"name": "assistant.ask", "request_fields": ["question", "turn_key"]}],
    }
    w.loom.health_status = 200
    w.platform.scopes = w.platform.granted = frozenset()
    w.platform.down_s = 0.0
    for undo in w.undo:
        undo()
    w.undo.clear()


async def test_a_replica_with_every_check_passing_is_ready(
    make_readiness: Callable[..., Readiness],
    world: World,
    gauges: Gauges,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    check = make_readiness()
    # The fake can answer in the next second, after the readiness clock stopped.
    world.loom.who = {"exp": int(world.clock.now) + 30 * 86_400}
    state = await check.check_once()
    assert (state.ready, state.failures, state.warnings) == (True, (), ())
    assert state.answer_set == ("handbook",)
    assert check.current() == state
    assert gauges.ready == [1]
    assert gauges.not_ready == dict.fromkeys(CHECKS, 0)
    assert gauges.failures == {}
    assert 29 < gauges.days[-1] <= 30
    status = json.loads((tmp_path / "ready.json").read_text())
    assert status == {
        "ready": True,
        "checked_at": world.clock.now,
        "interval_s": 60,
        "failures": [],
    }
    lines = logged(capsys)
    changed = {"event": "readiness_changed", "ready": True, "failures": [], "warnings": []}
    assert lines == [{"level": "info", **changed}]
    # Each read is one request with the pass's id; only the canary's acts for someone.
    asked = world.loom.who_asked
    assert len(asked) == 2 and asked[0]["X-Request-Id"] == asked[1]["X-Request-Id"]
    assert asked[0]["X-Request-Id"].startswith("ready-")
    canary = [a for a in asked if a["X-Loom-On-Behalf-Of"]]
    assert [a["X-Loom-On-Behalf-Of"] for a in canary] == ["canary@chat-app.invalid"]
    assert [a["ceiling_access"] for a in asked if a not in canary] == ["true"]
    # The catalogue is read from `assistant.ask`, cut to a few ops.
    [listed] = world.loom.capabilities_asked
    assert (listed["cursor"], listed["reply_chars"]) == ("assistant.as", 16_000)


@pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())
async def test_each_check_fails_by_name_and_clears_once_fixed(
    make_readiness: Callable[..., Readiness],
    world: World,
    gauges: Gauges,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case: Case,
) -> None:
    check = make_readiness(case.identity)
    assert (await check.check_once()).ready
    case.breaks(world)
    world.clock.now += 60
    failed = await check.check_once()
    names = [f.name for f in failed.failures]
    assert case.expected in names
    assert not check.current().ready
    assert gauges.ready[-1] == 0
    assert gauges.not_ready[case.expected.partition(":")[0]] == 1
    status = json.loads((tmp_path / "ready.json").read_text())
    assert (status["ready"], status["failures"]) == (False, names)
    _fix(world)
    world.clock.now += 60
    assert (await check.check_once()).ready
    assert gauges.ready[-1] == 1 and set(gauges.not_ready.values()) == {0}
    changes = [line for line in logged(capsys) if line["event"] == "readiness_changed"]
    assert [(line["level"], line["ready"]) for line in changes] == [
        ("info", True),
        ("warning", False),
        ("info", True),
    ]
    assert changes[1]["failures"] == [f.described for f in failed.failures]


@pytest.mark.parametrize(
    ("breaks", "logged_name"),
    [
        (_who(namespaces=[]), "namespace_unreachable:handbook"),
        (_old_ask, "contract_too_old:turn_key"),
        (
            _who(namespaces=["handbook", "payroll"], ns_roles={"handbook": "viewer"}),
            "ceiling_not_answer_set:payroll",
        ),
    ],
)
async def test_the_log_names_what_a_failure_points_at(
    make_readiness: Callable[..., Readiness],
    world: World,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    breaks: Callable[[World], None],
    logged_name: str,
) -> None:
    breaks(world)
    await make_readiness().check_once()
    [changed] = [line for line in logged(capsys) if line["event"] == "readiness_changed"]
    assert changed["failures"] == [logged_name]
    status = json.loads((tmp_path / "ready.json").read_text())
    assert status["failures"] == [logged_name.partition(":")[0]]


async def test_a_refused_token_fails_token_invalid(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    check = make_readiness()
    world.loom.who_error = (401, {"code": "UNAUTHENTICATED", "message": "token refused"})
    failed = await check.check_once()
    # A 401 answers token_invalid; the checks that read the whoami's fields go unread.
    described = [f.described for f in failed.failures]
    assert described[:2] == ["token_invalid", "token_not_viewer:unread"]
    world.loom.who_error = None
    assert (await check.check_once()).ready


async def test_a_read_that_failed_fails_its_checks_as_unread(
    make_readiness: Callable[..., Readiness],
    world: World,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Loom failed the app's whoami and the platform its scopes: the log tells a failed
    # read from a refused token or a missing scope.
    check = make_readiness()
    world.loom.who_error = (503, {"code": "BACKEND_UNAVAILABLE", "message": "try again"})

    async def unanswered() -> frozenset[str]:
        raise PlatformError("ratelimited", retryable=True)

    world.platform.granted_scopes = unanswered  # type: ignore[method-assign]
    failed = await check.check_once()
    assert {("token_invalid", "unread"), ("missing_scope", "unread")} <= {
        (f.check, f.detail) for f in failed.failures
    }
    [changed] = [line for line in logged(capsys) if line["event"] == "readiness_changed"]
    assert {"token_invalid:unread", "missing_scope:unread"} <= set(changed["failures"])
    status = json.loads((tmp_path / "ready.json").read_text())
    assert {"token_invalid", "missing_scope"} <= set(status["failures"])
    assert all(":" not in name for name in status["failures"])


async def test_attribution_is_ready_where_every_answer_namespace_is_open(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    check = make_readiness()
    world.loom.who = {"acting_for_mode": "attribution"}
    assert (await check.check_once()).ready
    world.loom.ceiling = [{"namespace": "handbook", "open": False, "granted": True}]
    failed = await check.check_once()
    assert [f.name for f in failed.failures] == ["acting_for_not_strict"]


async def test_an_untrusted_app_fails_only_as_untrusted(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    # Loom answers the trusted caller's whoami fields to a trusted caller only.
    check = make_readiness()
    world.loom.who = {
        "impersonated_by": "",
        "ceiling_access": ABSENT,
        "acting_for_mode": ABSENT,
        "holds_own_grant": ABSENT,
    }
    failed = await check.check_once()
    assert [f.name for f in failed.failures] == ["not_trusted_caller"]


async def test_an_untrusted_app_under_unmapped_service_fails_only_as_untrusted(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    check = make_readiness({"unmapped": "service"})
    world.loom.who = {"impersonated_by": "", "ceiling_access": ABSENT}
    failed = await check.check_once()
    assert [f.name for f in failed.failures] == ["not_trusted_caller"]


async def test_the_event_connection_may_drop_for_a_moment(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    # The adapter counts the time down; a pass reads it.
    check = make_readiness()
    world.platform.down_s = readiness.DISCONNECTED_GRACE_S
    assert (await check.check_once()).ready
    world.platform.down_s += 1
    failed = await check.check_once()
    assert [f.name for f in failed.failures] == ["platform_disconnected"]
    world.platform.down_s = 0.0
    assert (await check.check_once()).ready


async def test_a_state_older_than_two_intervals_is_stale(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    check = make_readiness()
    assert [f.name for f in check.current().failures] == ["readiness_stale"]
    await check.check_once()
    world.clock.now += 120
    assert check.current().ready
    world.clock.now += 1
    assert [f.name for f in check.current().failures] == ["readiness_stale"]


async def test_a_check_that_hangs_fails_by_name(
    make_readiness: Callable[..., Readiness],
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(readiness, "CHECK_TIMEOUT_S", 0.2)

    async def hang() -> None:
        await asyncio.sleep(5)

    world.store.ping = hang  # type: ignore[method-assign]
    check = make_readiness()
    failed = await check.check_once()
    assert [f.name for f in failed.failures] == ["store_unreachable"]


async def test_a_token_file_ending_soon_warns_once_a_day(
    make_readiness: Callable[..., Readiness],
    world: World,
    capsys: pytest.CaptureFixture[str],
) -> None:
    check = make_readiness()
    world.loom.who = {"exp": int(world.clock.now) + 3 * 86_400 + 3600}
    state = await check.check_once()
    assert state.ready and [(w.name, w.detail) for w in state.warnings] == [
        ("token_expires_in_days", "3")
    ]
    world.clock.now += 60
    await check.check_once()
    world.clock.now += 86_400
    await check.check_once()
    warned = [line for line in logged(capsys) if line["event"] == "token_expires_in_days"]
    assert warned == [
        {"level": "warning", "event": "token_expires_in_days", "days": 3},
        {"level": "warning", "event": "token_expires_in_days", "days": 2},
    ]


async def test_an_unwritable_status_file_is_logged_once(
    make_readiness: Callable[..., Readiness],
    make_config: Callable[..., ChatAppConfig],
    world: World,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = make_config()
    missing = cfg.readiness.model_copy(update={"status_file": tmp_path / "gone" / "ready.json"})
    cfg = cfg.model_copy(update={"readiness": missing})
    client = LoomClient(cfg)
    try:
        check = Readiness(cfg, client, world.store, world.platform, clock=world.clock)
        assert (await check.check_once()).ready
        assert (await check.check_once()).ready
    finally:
        await client.close()
    unwritable = [line for line in logged(capsys) if line["event"] == "status_file_unwritable"]
    assert unwritable == [
        {"level": "warning", "event": "status_file_unwritable", "error": "FileNotFoundError"}
    ]


async def test_a_previous_process_s_status_file_is_removed_at_start(
    make_config: Callable[..., ChatAppConfig],
    backend: Backend,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A restarted container keeps its status file: it must not pass the probes while
    # the new process runs its start checks.
    status = tmp_path / "ready.json"
    passed = {"ready": True, "checked_at": time.time(), "interval_s": 60, "failures": []}
    status.write_text(json.dumps(passed))
    checking = asyncio.Event()

    async def live_checks(cfg: ChatAppConfig, loom: LoomClient) -> None:
        checking.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(app, "live_checks", live_checks)
    serving = asyncio.create_task(app.main(make_config()))
    try:
        await asyncio.wait_for(checking.wait(), 5)
        assert not status.exists()
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)


async def test_a_second_replica_on_the_embedded_file_waits_without_events(
    make_config: Callable[..., ChatAppConfig],
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The backend's store is the first replica, holding the file make_config names.
    assert await world.store.take_owner()
    real_wait = readiness.stop_within

    async def quickly(stop: asyncio.Event, seconds: float) -> bool:
        return await real_wait(stop, 0.05)

    monkeypatch.setattr(app, "stop_within", quickly)
    platform = world.platform
    monkeypatch.setitem(
        adapters._REGISTERED, "testing", (lambda _cfg: platform, adapters.renderer("testing"))
    )
    platform.emit(ask(platform, "m1"))
    status = tmp_path / "ready.json"

    def failures() -> list[str]:
        return json.loads(status.read_text())["failures"] if status.exists() else []

    serving = asyncio.create_task(app.main(make_config()))
    try:
        await eventually(lambda: failures() == ["embedded_store_taken"])
        await asyncio.sleep(0.2)
        assert (platform.acks, platform._queue.qsize()) == ([], 1)
        await world.store.close()
        await eventually(lambda: len(platform.acks) == 1)
        await eventually(lambda: failures() == [])
        # The pass after the takeover passed, so the question is answered, not refused.
        await eventually(lambda: [p.payload.entry for p in platform.posts] == ["answer"])
    finally:
        serving.cancel()
        await asyncio.gather(serving, return_exceptions=True)
