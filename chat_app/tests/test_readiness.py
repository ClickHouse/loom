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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import Backend, Clock, ask, eventually
from core.turns import audience_pass, passed
from fake_loom import ABSENT, FakeLoom
from loom.session_protection import SessionProtection, SessionProtectionUnavailable
from loom_chat_app import adapters, alerts, app, audience, metrics, readiness
from loom_chat_app.adapters.base import ConversationInfo, ConversationRef, PlatformError, Target
from loom_chat_app.adapters.testing import MemoryPlatform, member
from loom_chat_app.audience import GroupState
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.delegation import DelegationState
from loom_chat_app.loom_client import LoomClient
from loom_chat_app.readiness import CHECKS, Readiness
from loom_chat_app.store.base import Store, StoreUnavailable

pytestmark = pytest.mark.parametrize("backend", ["embedded"], indirect=True)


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
    return Clock(time.time())


@pytest.fixture
def world(fake_loom: FakeLoom, platform: MemoryPlatform, backend: Backend, clock: Clock) -> World:
    return World(fake_loom, platform, backend.store, backend, clock)


@pytest.fixture
async def make_readiness(
    make_config: Callable[..., ChatAppConfig],
    world: World,
) -> AsyncIterator[Callable[..., Readiness]]:
    clients: list[LoomClient] = []

    def make(
        identity: dict[str, Any] | None = None,
        audience: dict[str, Any] | None = None,
        loom: dict[str, Any] | None = None,
    ) -> Readiness:
        cfg = make_config(identity=identity, audience=audience, loom=loom)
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
        self.outside: dict[str, int] = {}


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

    class Outside:
        def set(self, value: int, attributes: dict[str, str]) -> None:
            seen.outside[attributes["group"]] = value

    monkeypatch.setattr(metrics, "READY", Ready())
    monkeypatch.setattr(metrics, "NOT_READY", NotReady())
    monkeypatch.setattr(metrics, "READINESS_FAILURES", Failures())
    monkeypatch.setattr(metrics, "TOKEN_DAYS_LEFT", Days())
    monkeypatch.setattr(metrics, "AUDIENCE_GROUP_OUTSIDE", Outside())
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


def _no_audience(w: World) -> None:
    w.loom.capabilities = {
        "audit_reads_required": "off",
        "ops": [{"name": "assistant.ask", "request_fields": ["question", "turn_key"]}],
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
        "ops": [{"name": "assistant.ask", "request_fields": ["question", "turn_key", "audience"]}],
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
    # The workspace's directory, which the pass starts reading: a read of no one fails.
    world.platform.people = {"member-1": member("member-1")}
    # Read on the pass's clock: the wall clock may have reached the next second.
    world.loom.who = {"exp": int(world.clock.now) + 30 * 86_400}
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


async def test_the_pass_keeps_the_longest_wait_for_a_slot_and_none_when_unread(
    make_readiness: Callable[..., Readiness],
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.platform.people = {"member-1": member("member-1")}
    check = make_readiness()
    monkeypatch.setattr(world.store, "slot_wait", _answers(42.5))
    assert (await check.check_once()).slot_wait_s == 42.5
    monkeypatch.setattr(world.store, "slot_wait", _answers(StoreUnavailable("down")))
    assert (await check.check_once()).slot_wait_s == 0.0


def _answers(result: object) -> Callable[[], Any]:
    async def slot_wait() -> object:
        if isinstance(result, Exception):
            raise result
        return result

    return slot_wait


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
        (_no_audience, "contract_too_old:audience"),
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


async def test_a_namespace_set_needs_a_loom_that_reads_it(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    world.loom.who = {"namespaces": ["handbook", "eng"], "ns_roles": {"handbook": "viewer"}}
    world.loom.ceiling = [
        {"namespace": ns, "open": True, "granted": True} for ns in ("handbook", "eng")
    ]
    failed = await make_readiness(loom={"namespaces": ["eng"]}).check_once()
    assert [f.described for f in failed.failures] == ["contract_too_old:namespaces"]
    served = ["question", "turn_key", "audience", "namespaces"]
    world.loom.capabilities["ops"] = [{"name": "assistant.ask", "request_fields": served}]
    assert (await make_readiness(loom={"namespaces": ["eng"]}).check_once()).ready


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
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    # The bound also limits the pass's reads of Loom, so it keeps its real value: a
    # shorter one fails them too on a slow machine.
    async def hang() -> None:
        await asyncio.sleep(12 * readiness.CHECK_TIMEOUT_S)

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


OWNER = {"owner_contact": "owner-1"}
MAP = {"map": {"channel-2": "group:eng"}}
MAP_ALERT = ("owner_audience_map_public", {"conversation": "channel-2"})
NOT_REGISTERED = (
    403,
    {"code": "AUTH_INSUFFICIENT", "message": "refused", "reason": "group_not_registered"},
)
UNCHECKED_ALERT = (
    "owner_audience_group_unchecked",
    {"group": "group:staff", "reason": "group_not_registered"},
)
INCOMPLETE_ALERT = ("owner_audience_group_incomplete", {"count": "1", "group": "group:staff"})


def owner_posts(platform: MemoryPlatform) -> list[tuple[str, dict[str, str]]]:
    return [
        (p.payload.entry, dict(p.payload.vars))
        for p in platform.posts
        if p.target == Target.dm("owner-1")
    ]


async def test_a_public_conversation_the_map_lists_warns_and_alerts_the_owner_once(
    make_readiness: Callable[..., Readiness], world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    world.platform.conversations["channel-2"] = ConversationInfo("public", external=False)
    check = make_readiness(OWNER, MAP)
    await audience_pass(check)
    state = await check.check_once()
    assert state.ready
    assert [(w.name, w.detail) for w in state.warnings] == [("audience_map_public", "channel-2")]
    # The pass posts nothing itself: the loop sends the alerts after it.
    assert owner_posts(world.platform) == []
    await check.alert_owner()
    await passed(check)
    assert owner_posts(world.platform) == [MAP_ALERT]
    warned = [line for line in logged(capsys) if line["event"] == "audience_map_public"]
    assert warned == [{"level": "warning", "event": "audience_map_public", "detail": "channel-2"}]
    # Fixed, the warning clears; public again a period later, the owner hears again.
    world.platform.conversations["channel-2"] = ConversationInfo("private", external=False)
    world.backend.clock.advance(3600)
    await audience_pass(check)
    assert (await passed(check)).warnings == ()
    world.platform.conversations["channel-2"] = ConversationInfo("public", external=False)
    world.backend.clock.advance(3600)
    await audience_pass(check)
    await passed(check)
    assert owner_posts(world.platform) == [MAP_ALERT, MAP_ALERT]


async def test_every_replica_warns_and_alerts_from_the_map_one_replica_read(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    world.platform.conversations["channel-2"] = ConversationInfo("public", external=False)
    first = make_readiness(OWNER, MAP)
    await audience_pass(first)
    await passed(first)
    # A second replica starting: it has read nothing, the period's lease is the first's,
    # and it keeps the first's alert, so neither sends another.
    second = make_readiness(OWNER, MAP)
    state = await passed(second)
    assert [(w.name, w.detail) for w in state.warnings] == [("audience_map_public", "channel-2")]
    await audience_pass(second)
    assert world.platform.lookups["conversation"] == 1
    for _ in range(2):
        await passed(second)
        await passed(first)
    assert owner_posts(world.platform) == [MAP_ALERT]
    # A conversation that cannot be read keeps what it was last found.
    world.platform.conversation_error = PlatformError("ratelimited", retryable=True)
    world.backend.clock.advance(3600)
    await audience_pass(second)
    await passed(first)
    assert [w.name for w in (await passed(second)).warnings] == ["audience_map_public"]
    assert owner_posts(world.platform) == [MAP_ALERT]


async def test_a_group_missing_full_members_warns_and_alerts_the_owner_once_counted(
    make_readiness: Callable[..., Readiness], world: World, fake_loom: FakeLoom
) -> None:
    world.platform.people = {"ana": member("ana"), "bo": member("bo")}
    fake_loom.members["group:staff"] = {"ana@example.com"}
    check = make_readiness(OWNER, {"workspace": "group:staff"})
    # Never counted, the group counts as incomplete for the answers, and tells no one.
    state = await passed(check)
    assert (state.warnings, state.groups) == ((), {"group:staff": GroupState(1, checked=False)})
    await audience_pass(check)
    state = await passed(check)
    assert state.groups == {"group:staff": GroupState(1)}
    assert [(w.name, w.detail) for w in state.warnings] == [
        ("audience_group_incomplete", "group:staff=1")
    ]
    await passed(check)
    assert owner_posts(world.platform) == [INCOMPLETE_ALERT]


async def test_a_group_whose_count_failed_warns_and_alerts_the_owner_once(
    make_readiness: Callable[..., Readiness], world: World, fake_loom: FakeLoom
) -> None:
    world.platform.people = {"ana": member("ana")}
    fake_loom.members_error = NOT_REGISTERED
    check = make_readiness(OWNER, {"private": "group:staff"})
    await audience_pass(check)
    state = await passed(check)
    assert [(w.name, w.detail) for w in state.warnings] == [
        ("audience_group_incomplete", "group:staff=unchecked")
    ]
    await passed(check)
    assert owner_posts(world.platform) == [UNCHECKED_ALERT]
    # Counted once the bot is registered: the alert names the count from then on.
    fake_loom.members_error = None
    await audience_pass(check)
    state = await passed(check)
    assert [(w.name, w.detail) for w in state.warnings] == [
        ("audience_group_incomplete", "group:staff=1")
    ]
    assert owner_posts(world.platform) == [UNCHECKED_ALERT, INCOMPLETE_ALERT]


async def test_a_count_that_fails_after_one_stood_warns_and_the_group_falls_back_later(
    make_readiness: Callable[..., Readiness], world: World, fake_loom: FakeLoom, gauges: Gauges
) -> None:
    world.platform.people = {"ana": member("ana")}
    fake_loom.members["group:staff"] = {"ana@example.com"}
    check = make_readiness(OWNER, {"private": "group:staff"})
    await audience_pass(check)
    assert (await passed(check)).warnings == ()
    assert gauges.outside == {"group:staff": 0}
    fake_loom.members_error = NOT_REGISTERED
    world.backend.clock.advance(3601)  # the period's lease ends
    world.clock.now += 3600
    await audience_pass(check)
    state = await passed(check)
    # The count stands for the answers, and the owner hears that counting fails.
    assert state.groups == {"group:staff": GroupState(0, failed="group_not_registered")}
    assert [(w.name, w.detail) for w in state.warnings] == [
        ("audience_group_incomplete", "group:staff=unchecked")
    ]
    assert owner_posts(world.platform) == [UNCHECKED_ALERT]
    # Past two periods after the count, with every count since failing, the group falls
    # back.
    world.clock.now += 3601
    state = await passed(check)
    assert state.groups == {
        "group:staff": GroupState(1, checked=False, failed="group_not_registered")
    }
    # The gauge holds the count the answers use, not the last count that succeeded.
    assert gauges.outside == {"group:staff": 1}
    assert owner_posts(world.platform) == [UNCHECKED_ALERT]


async def test_a_group_unchecked_for_a_while_is_not_alerted_incomplete_again(
    make_readiness: Callable[..., Readiness], world: World, fake_loom: FakeLoom
) -> None:
    world.platform.people = {"ana": member("ana"), "bo": member("bo")}
    fake_loom.members["group:staff"] = {"ana@example.com"}
    check = make_readiness(OWNER, {"private": "group:staff"})
    await audience_pass(check)
    await passed(check)
    # Every count fails for two periods, then one finds the same person outside: only a
    # count that finds no one outside clears the first alert.
    fake_loom.members_error = NOT_REGISTERED
    world.backend.clock.advance(3601)
    world.clock.now += 2 * 3600 + 1
    await audience_pass(check)
    assert not (await passed(check)).groups["group:staff"].checked
    fake_loom.members_error = None
    await audience_pass(check)
    assert (await passed(check)).groups == {"group:staff": GroupState(1)}
    assert owner_posts(world.platform) == [INCOMPLETE_ALERT, UNCHECKED_ALERT]


async def test_a_long_map_read_never_delays_a_count_nor_lets_it_go_overdue(
    make_readiness: Callable[..., Readiness],
    world: World,
    fake_loom: FakeLoom,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.platform.people = {"ana": member("ana"), "bo": member("bo")}
    fake_loom.members["group:staff"] = {"ana@example.com"}
    reading = asyncio.Event()

    async def endless(ref: ConversationRef) -> ConversationInfo:
        reading.set()
        await asyncio.Event().wait()
        raise AssertionError("the map's read never ends")

    real_wait = readiness.stop_within

    async def quickly(stop: asyncio.Event, seconds: float) -> bool:
        return await real_wait(stop, 0.01)

    monkeypatch.setattr(world.platform, "conversation", endless)
    monkeypatch.setattr(readiness, "stop_within", quickly)

    async def counted_now() -> bool:
        stored = json.loads(await world.store.meta_get("group_check:group:staff") or "{}")
        return stored.get("checked_at") == datetime.fromtimestamp(world.clock.now, UTC).isoformat()

    check = make_readiness(OWNER, {"private": "group:staff", "group_check_s": 600, **MAP})
    stop = asyncio.Event()
    running = asyncio.create_task(check.run(stop))
    try:
        for _ in range(3):
            # Each period's count lands while the map's read still runs.
            await eventually(counted_now)
            await eventually(lambda: check.current().groups == {"group:staff": GroupState(1)})
            await eventually(lambda: owner_posts(world.platform) == [INCOMPLETE_ALERT])
            world.backend.clock.advance(601)  # the period's lease ends
            world.clock.now += 600
    finally:
        stop.set()
        await running
    assert reading.is_set()
    assert len(fake_loom.members_asked) == 3 * 3
    assert owner_posts(world.platform) == [INCOMPLETE_ALERT]


async def test_a_replica_whose_map_lacks_an_entry_leaves_its_alert_to_the_others(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    world.platform.conversations["channel-2"] = ConversationInfo("public", external=False)
    first = make_readiness(OWNER, MAP)
    await audience_pass(first)
    await passed(first)
    # A replica of the next config, without the entry, beside it during a rolling change,
    # reads the next period's map: the entry stays as the first found it.
    second = make_readiness(OWNER, {"map": {"channel-3": "group:eng"}})
    world.backend.clock.advance(3601)  # the period's lease ends
    await audience_pass(second)
    for _ in range(2):
        assert (await passed(second)).warnings == ()
        state = await passed(first)
        assert [(w.name, w.detail) for w in state.warnings] == [
            ("audience_map_public", "channel-2")
        ]
    assert owner_posts(world.platform) == [MAP_ALERT]
    # A replica whose map lists nothing reads none and takes no lease.
    assert "audience_map" not in make_readiness(OWNER, {}).audience_jobs()
    # A claim no config of its own names goes once a day old: an entry back after leaving
    # every config alerts again.
    world.backend.clock.advance(alerts.STALE_CLAIM_S)
    await passed(second)
    await passed(first)
    assert owner_posts(world.platform) == [MAP_ALERT, MAP_ALERT]


async def test_an_entry_listed_again_after_leaving_every_config_is_not_named_public_from_before(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    world.platform.conversations["channel-2"] = ConversationInfo("public", external=False)
    first = make_readiness(OWNER, MAP)
    await audience_pass(first)
    await passed(first)
    assert owner_posts(world.platform) == [MAP_ALERT]
    # The owner removes the entry from every config and makes the conversation private;
    # the replicas read the rest of the map the next period.
    world.platform.conversations["channel-2"] = ConversationInfo("private", external=False)
    rest = make_readiness(OWNER, {"map": {"channel-3": "group:eng"}})
    world.backend.clock.advance(3601)
    world.clock.now += 3601
    await audience_pass(rest)
    await passed(rest)
    # Listed again two periods after a read last listed it, while the rest's lease
    # stands: no warning and no alert until a read finds it public.
    world.clock.now += 3600
    again = make_readiness(OWNER, MAP)
    assert (await passed(again)).warnings == ()
    assert owner_posts(world.platform) == [MAP_ALERT]


async def test_a_readiness_pass_starts_the_directory_s_read(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    check = make_readiness()
    await check.check_once()
    await asyncio.sleep(0)
    assert world.platform.lookups["people"] == 1
    await check.check_once()
    await asyncio.sleep(0)
    assert world.platform.lookups["people"] == 1


@pytest.mark.parametrize(
    ("cls", "job"),
    [(audience.MapCheck, "run"), (audience.GroupCheck, "run"), (Readiness, "alert_owner")],
    ids=["map_read", "group_count", "owner_alerts"],
)
async def test_a_stopped_loop_waits_for_its_background_work_to_end(
    make_readiness: Callable[..., Readiness],
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    cls: type,
    job: str,
) -> None:
    check = make_readiness(OWNER, {"private": "group:staff", **MAP})
    started, ended = asyncio.Event(), asyncio.Event()

    async def long_pass(*args: Any, **kwargs: Any) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    monkeypatch.setattr(cls, job, long_pass)
    stop = asyncio.Event()
    running = asyncio.create_task(check.run(stop))
    await started.wait()
    stop.set()
    await running
    assert ended.is_set()


@pytest.mark.parametrize(
    ("cls", "job", "kind"),
    [
        (audience.MapCheck, "run", "audience_map"),
        (audience.GroupCheck, "run", "group_count:group:staff"),
        (Readiness, "alert_owner", "owner_alerts"),
    ],
    ids=["map_read", "group_count", "owner_alerts"],
)
async def test_a_background_job_that_fails_is_logged_and_runs_again_after_the_next_pass(
    make_readiness: Callable[..., Readiness],
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cls: type,
    job: str,
    kind: str,
) -> None:
    check = make_readiness(OWNER, {"private": "group:staff", **MAP})
    runs = 0

    async def unavailable(*args: Any, **kwargs: Any) -> None:
        nonlocal runs
        runs += 1
        raise StoreUnavailable("connection_refused")

    real_wait = readiness.stop_within

    async def quickly(stop: asyncio.Event, seconds: float) -> bool:
        return await real_wait(stop, 0.01)

    monkeypatch.setattr(cls, job, unavailable)
    monkeypatch.setattr(readiness, "stop_within", quickly)
    stop = asyncio.Event()
    running = asyncio.create_task(check.run(stop))
    try:
        await eventually(lambda: runs >= 2)
    finally:
        stop.set()
        await running
    failed = [line for line in logged(capsys) if line["event"] == "background_job_failed"]
    assert failed[:2] == 2 * [
        {
            "level": "warning",
            "event": "background_job_failed",
            "kind": kind,
            "error": "StoreUnavailable",
        }
    ]


async def test_a_public_workspace_audience_warns(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    state = await make_readiness(None, {"workspace": "public"}).check_once()
    assert state.ready and [w.name for w in state.warnings] == ["audience_workspace_public"]


@pytest.fixture
def warning_gauge(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """`loom.chat_app.readiness_warnings` by warning, as the last pass set it."""
    seen: dict[str, int] = {}

    class Warnings:
        def set(self, value: int, attributes: dict[str, str]) -> None:
            seen[attributes["warning"]] = value

    monkeypatch.setattr(metrics, "READINESS_WARNINGS", Warnings())
    return seen


@pytest.fixture
async def delegating(delegation_config: ChatAppConfig, world: World) -> AsyncIterator[Readiness]:
    """Readiness of a replica configured for consented delegation, on the bot's key."""
    world.platform.people = {"member-1": member("member-1")}
    client = LoomClient(delegation_config)
    yield Readiness(delegation_config, client, world.store, world.platform, clock=world.clock)
    await client.close()


REGISTRATIONS = {
    "server_too_old": {"delegation": ABSENT},
    "unread": {"delegation": {"registered": False, "deployment_enabled": True, "unread": True}},
    "disabled": {"delegation": {"registered": False, "deployment_enabled": False, "unread": False}},
    "not_registered": {
        "delegation": {
            "registered": False,
            "deployment_enabled": True,
            "redirect_uris": [],
            "unread": False,
        }
    },
    "return_url_not_registered": {
        "delegation": {
            "registered": True,
            "deployment_enabled": True,
            "redirect_uris": ["https://chat.example.com/other/callback"],
            "unread": False,
        }
    },
}


@pytest.mark.parametrize(("detail", "who"), REGISTRATIONS.items(), ids=REGISTRATIONS.keys())
async def test_delegation_loom_will_not_honour_warns_with_why_and_the_replica_stays_ready(
    delegating: Readiness,
    world: World,
    warning_gauge: dict[str, int],
    detail: str,
    who: dict[str, Any],
) -> None:
    world.loom.who = who
    state = await delegating.check_once()
    assert state.ready
    assert state.delegation == DelegationState(False, detail)  # type: ignore[arg-type]
    assert [(w.name, w.detail) for w in state.warnings] == [("delegation_unregistered", detail)]
    assert warning_gauge["delegation_unregistered"] == 1
    # The app's own whoami asks for the registration; the canary's does not.
    own = [a for a in world.loom.who_asked if not a["X-Loom-On-Behalf-Of"]]
    assert {a["delegation"] for a in own} == {"true"}
    world.loom.who = {}
    cleared = await delegating.check_once()
    assert (cleared.delegation, cleared.warnings) == (DelegationState(True, ""), ())
    assert warning_gauge["delegation_unregistered"] == 0


async def test_a_replica_whose_config_leaves_delegation_off_is_not_ready_for_it_and_not_warned(
    make_readiness: Callable[..., Readiness], world: World
) -> None:
    world.platform.people = {"member-1": member("member-1")}
    state = await make_readiness().check_once()
    assert (state.ready, state.warnings) == (True, ())
    assert state.delegation == DelegationState(False, "not_configured")
    assert {a["delegation"] for a in world.loom.who_asked} == {"false"}


async def test_a_capsule_that_could_not_be_made_warns_every_pass_and_is_logged_once_a_day(
    make_config: Callable[..., ChatAppConfig],
    world: World,
    warning_gauge: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def refused(*, base: object = None) -> SessionProtection:
        raise SessionProtectionUnavailable()

    monkeypatch.setattr(SessionProtection, "create", refused)
    world.platform.people = {"member-1": member("member-1")}
    cfg = make_config()
    client = LoomClient(cfg)
    try:
        assert not client.capsule_ready
        check = Readiness(cfg, client, world.store, world.platform, clock=world.clock)
        directory = str(cfg.loom.session_protection_dir)
        for _ in range(3):
            state = await check.check_once()
            assert state.ready
            assert [(w.name, w.detail) for w in state.warnings] == [
                ("session_protection_unavailable", directory)
            ]
            assert warning_gauge["session_protection_unavailable"] == 1
            world.clock.now += 60
        world.clock.now += 86_400
        await check.check_once()
    finally:
        await client.close()
    lines = logged(capsys)
    made = [line for line in lines if line["event"] == "session_protection_unavailable"]
    warned = {"level": "warning", "event": "session_protection_unavailable", "detail": directory}
    # One error when the client could not make it, then the warning once in each UTC day.
    assert made == [
        {
            "level": "error",
            "event": "session_protection_unavailable",
            "error": "SessionProtectionUnavailable",
        },
        warned,
        warned,
    ]


async def test_a_capsule_made_at_start_warns_nothing(
    make_readiness: Callable[..., Readiness], world: World, warning_gauge: dict[str, int]
) -> None:
    world.platform.people = {"member-1": member("member-1")}
    state = await make_readiness().check_once()
    assert state.warnings == () and warning_gauge["session_protection_unavailable"] == 0
