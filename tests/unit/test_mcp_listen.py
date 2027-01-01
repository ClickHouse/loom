"""`subscriptions/listen`: a stateless client's list-changed stream.

The stream acknowledges the notices it agreed to, sends one notice per change of an
agreed list, a keep-alive comment when nothing was sent for a while, and ends with its
final result after its bound or once its token would be refused. It holds a held slot,
so a full pool refuses it 429, and of the body pool only its body's bytes, which a body
over the bound refuses 413. A session request does not have the method.

Hermetic: a fake clock and sleep drive the stream, the listings are the real ones.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import time
from collections.abc import Callable, Sequence
from typing import Any

import pytest
from fastapi.testclient import TestClient

import server.auth.revocation as rev
import server.transport.mcp as mcp
from server.auth import consent, login, scim
from server.auth.jwt import (
    RevocationUnavailable,
    TokenError,
    mint_token,
    refusal_now,
    verify_token,
)
from server.code.domain.scope import current_code_scope, set_code_scope
from server.core import admission
from server.core.hashing import sha256_value
from server.operations.base import Role
from server.operations.toolsets import resolve_toolset
from server.settings import settings
from server.transport import mcp_listen
from server.transport.mcp_config import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    LIST_TTL_MS,
    META_SERVER_INFO,
    META_SUBSCRIPTION_ID,
    METHOD_NOT_FOUND,
    SERVER_ERROR,
    SERVER_INFO,
)
from server.transport.mcp_listen import (
    KEEPALIVE_S,
    LISTEN_BODY_MAX,
    LISTEN_MAX_S,
    RECHECK_S,
    listen_frames,
    listing_digest,
    open_stream,
    token_ended,
    token_watch,
)
from server.transport.mcp_schemas import PLUGIN_SCHEMA_PROFILE, loads_on_demand, set_tool_loading
from server.transport.request_scope import HTTPApplication
from tests.unit.clock_fake import ManualClock
from tests.unit.delegation_tokens import BOT, CONSENT, delegation_token
from tests.unit.principals import principal

MODERN = "2026-07-28"
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientCapabilities": {},
}
HEADERS = {"MCP-Protocol-Version": MODERN, "Mcp-Method": "subscriptions/listen"}
_KEEPALIVE = ": keepalive\n\n"


def _listen(notifications: Any, rid: Any = "sub-1") -> dict[str, Any]:
    params = {"notifications": notifications, "_meta": META}
    return {"jsonrpc": "2.0", "id": rid, "method": "subscriptions/listen", "params": params}


class _Request:
    """The request `open_stream` reads: its body, already read, and a client that stays."""

    def __init__(self, body: dict[str, Any]) -> None:
        self.sent = json.dumps(body).encode()

    async def body(self) -> bytes:
        return self.sent

    async def is_disconnected(self) -> bool:
        return False


def _opened(request: _Request) -> Any:
    """`open_stream`'s answer to ``request`` with no token, on a connection that names no
    toolset."""
    return open_stream(
        json.loads(request.sent),
        auth=None,
        listing={"toolset": None, "schema_profile": None},
        request=request,  # type: ignore[arg-type]
        lists=mcp._list_result,
    )


def _decoded(frames: list[str]) -> list[Any]:
    return [f if f == _KEEPALIVE else json.loads(f.removeprefix("data: ")) for f in frames]


async def _no_primer(*_a: Any, **_k: Any) -> str:
    return ""


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    monkeypatch.setattr(mcp, "_initialize_instructions", _no_primer)
    app = HTTPApplication()
    mcp.attach(app)
    return TestClient(app)


class _Clock:
    """A monotonic clock that a sleep moves, running `actions` one per tick; `ended`
    holds once they have all run, or after `ticks` when given."""

    def __init__(
        self, actions: Sequence[Callable[[], None]] = (), ticks: int | None = None
    ) -> None:
        self.now = 0.0
        self.actions = list(actions)
        self.ticks = len(self.actions) if ticks is None else ticks
        self.slept = 0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.slept < len(self.actions):
            self.actions[self.slept]()
        self.slept += 1

    def ended(self) -> bool:
        return self.slept > self.ticks


async def _not_gone() -> bool:
    return False


def _frames(
    agreed: dict[str, bool],
    clock: _Clock,
    digest: Callable[[str], Any],
    ended: Callable[[], bool] | None = None,
) -> list[Any]:
    async def ends() -> bool:
        return clock.ended() if ended is None else ended()

    async def collect() -> list[str]:
        stream = listen_frames(
            "sub-1",
            agreed,
            digest=digest,
            ended=ends,
            disconnected=_not_gone,
            clock=clock,
            sleep=clock.sleep,
        )
        return [frame async for frame in stream]

    return _decoded(asyncio.run(collect()))


async def _tools_digest(name: str) -> str:
    """The digest the stream takes of a connection that names no toolset."""
    assert name == "toolsListChanged"
    listed = await mcp._list_result("tools/list", None, None, record=False)
    return sha256_value(listed["tools"])


def _notice(method: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": method,
        "params": {"_meta": {META_SUBSCRIPTION_ID: "sub-1"}},
    }


_FINAL = {
    "jsonrpc": "2.0",
    "id": "sub-1",
    "result": {
        "resultType": "complete",
        "_meta": {META_SERVER_INFO: SERVER_INFO, META_SUBSCRIPTION_ID: "sub-1"},
    },
}


# ---------------------------------------------------------------- the endpoint


def test_the_stream_acknowledges_the_notices_it_serves_and_ends_with_its_result(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_listen, "LISTEN_MAX_S", 0)
    monkeypatch.setattr(mcp_listen, "_tick_s", lambda: 0.0)
    asked = {
        "toolsListChanged": True,
        "promptsListChanged": False,
        "resourceSubscriptions": True,
        "bogus": True,
    }
    answer = client.post("/mcp", json=_listen(asked), headers=HEADERS)
    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("text/event-stream")
    assert "Mcp-Session-Id" not in answer.headers
    frames = _decoded([f"{f}\n\n" for f in answer.text.split("\n\n") if f])
    ack, final = frames
    assert ack["method"] == "notifications/subscriptions/acknowledged"
    assert ack["params"]["notifications"] == {"toolsListChanged": True}
    assert ack["params"]["_meta"] == {META_SUBSCRIPTION_ID: "sub-1"}
    assert final == _FINAL


@pytest.mark.parametrize("notifications", [None, ["toolsListChanged"], "all"])
def test_notifications_that_are_no_object_are_invalid_params(
    client: Any, notifications: Any
) -> None:
    answer = client.post("/mcp", json=_listen(notifications), headers=HEADERS)
    assert answer.status_code == 400
    assert answer.json()["error"]["code"] == INVALID_PARAMS


def test_a_session_request_has_no_listen_method(client: Any) -> None:
    request = _listen({"toolsListChanged": True}, rid=3)
    del request["params"]["_meta"]
    answer = client.post("/mcp", json=request)
    assert answer.status_code == 200
    assert answer.json()["error"]["code"] == METHOD_NOT_FOUND


def test_a_full_held_pool_refuses_the_stream_429(settings_override: Any) -> None:
    settings_override(max_in_flight_held=1)
    holder = admission.Admission()
    holder.take(admission.HELD)
    try:
        with admission.admitted(admission.Admission()):
            answer = asyncio.run(_opened(_Request(_listen({"toolsListChanged": True}))))
    finally:
        holder.release()
    assert answer.status_code == 429
    assert int(answer.headers["Retry-After"]) >= 1
    body = json.loads(answer.body)
    assert body["id"] == "sub-1"
    assert body["error"]["code"] == SERVER_ERROR
    assert body["error"]["data"]["retry_after_s"] == int(answer.headers["Retry-After"])


def test_an_open_stream_holds_its_body_bytes_not_their_parsed_size() -> None:
    request = _Request(_listen({"toolsListChanged": True}))
    pool = admission.reading()["in_use"]

    async def held() -> tuple[int, int]:
        with admission.admitted(admission.Admission()) as running:
            admission.reserve_json(request.sent)  # as the endpoint reserves before it parses
            assert running.reserved == admission.json_reservation(request.sent)
            answer = await _opened(request)
            assert answer.status_code == 200
            now = admission.reading()["in_use"]
            return now["body_bytes"] - pool["body_bytes"], now["held"] - pool["held"]

    assert asyncio.run(held()) == (len(request.sent), 1)
    assert admission.reading()["in_use"] == pool  # all given back with the answer


def test_a_listen_body_over_its_bound_is_refused_413_before_it_takes_a_slot(
    client: Any,
) -> None:
    padded = _listen({"toolsListChanged": True})
    padded["params"]["pad"] = "x" * LISTEN_BODY_MAX
    held = admission.reading()["in_use"]["held"]
    answer = client.post("/mcp", json=padded, headers=HEADERS)
    assert answer.status_code == 413
    error = answer.json()["error"]
    assert error["code"] == INVALID_REQUEST
    assert error["data"] == {"limit_bytes": LISTEN_BODY_MAX}
    assert admission.reading()["in_use"]["held"] == held


# ---------------------------------------------------------------- the frames


def test_one_notice_per_toolset_change_and_none_for_the_same_value_or_another_setting(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    monkeypatch.setattr(mcp_listen, "_tick_s", lambda: 1.0)
    settings_override(mcp_toolset="core")
    clock = _Clock(
        [
            lambda: None,
            lambda: settings_override(mcp_toolset="core"),
            lambda: settings_override(max_in_flight_held=7),
            lambda: settings_override(mcp_toolset="readonly"),
            lambda: None,
            lambda: settings_override(mcp_toolset="core"),
        ]
    )
    frames = _frames({"toolsListChanged": True}, clock, _tools_digest)
    changed = _notice("notifications/tools/list_changed")
    assert frames[1:] == [changed, changed, _FINAL]


def test_prompt_and_tool_changes_send_only_the_notice_of_the_list_that_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mcp_listen, "_tick_s", lambda: 1.0)
    values = {"promptsListChanged": "p1", "toolsListChanged": "t1"}

    async def digest(name: str) -> str:
        return values[name]

    clock = _Clock(
        [
            lambda: values.update(promptsListChanged="p2"),
            lambda: None,
            lambda: values.update(toolsListChanged="t2"),
        ]
    )
    frames = _frames(dict.fromkeys(values, True), clock, digest)
    assert frames[1:] == [
        _notice("notifications/prompts/list_changed"),
        _notice("notifications/tools/list_changed"),
        _FINAL,
    ]


def test_a_quiet_stream_sends_a_keepalive_comment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_listen, "_tick_s", lambda: 1.0)

    async def same(_name: str) -> str:
        return "same"

    frames = _frames({"toolsListChanged": True}, _Clock(ticks=2 * KEEPALIVE_S), same)
    assert frames[1:] == [_KEEPALIVE, _KEEPALIVE, _FINAL]


def test_the_stream_ends_at_its_bound() -> None:
    async def same(_name: str) -> str:
        return "same"

    clock = _Clock(ticks=10 * LISTEN_MAX_S)
    frames = _frames({}, clock, same, ended=lambda: False)
    assert frames[-1] == _FINAL
    assert clock.now == LISTEN_MAX_S
    assert frames[0]["params"]["notifications"] == {}


@pytest.mark.parametrize("refresh_s", [0, -5])
def test_a_refresh_interval_under_a_second_ticks_each_second(
    settings_override: Any, refresh_s: float
) -> None:
    """As the boot's refresh loop bounds it: a stream never loops without waiting."""
    settings_override(runtime_overrides_refresh_seconds=refresh_s)
    clock = ManualClock()

    async def same(_name: str) -> str:
        return "same"

    async def ended() -> bool:
        return clock.t >= 3

    async def collect() -> list[str]:
        stream = listen_frames(
            "sub-1",
            {"toolsListChanged": True},
            digest=same,
            ended=ended,
            disconnected=_not_gone,
            clock=clock.monotonic,
            sleep=clock.async_sleep,
        )
        return [frame async for frame in stream]

    assert _decoded(asyncio.run(collect()))[1:] == [_FINAL]
    assert clock.sleeps == [1.0, 1.0, 1.0]


def test_streams_on_one_listing_build_it_once_a_tick_and_a_private_one_by_its_headers(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    settings_override(
        runtime_overrides_refresh_seconds=10, mcp_toolset="core", mcp_schema_profile="compact"
    )
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    built: list[tuple[str | None, str | None, bool]] = []

    async def lists(_method: str, toolset: str | None, profile: str | None) -> dict[str, Any]:
        # A `coding` connection whose URL asks for `compact` lists by the repository header:
        # the code tools alone when it names a repository, every tool when not.
        private = (toolset, profile) == ("coding", "compact")
        bound = private and current_code_scope() is not None
        built.append((toolset, profile, bound))
        tools = [{"name": f"{toolset}:{profile}:{bound}"}]
        return {
            "tools": tools,
            "ttlMs": LIST_TTL_MS,
            "cacheScope": "private" if private else "public",
        }

    def digest(toolset: str | None, profile: str | None = None, repo: str = "") -> str:
        listing = {"toolset": toolset, "schema_profile": profile}

        def opened() -> contextvars.Context:
            set_code_scope(repo)  # as the request's headers set it
            return contextvars.copy_context()

        context = contextvars.copy_context().run(opened)
        return asyncio.run(listing_digest("tools/list", listing, lists, context))

    # One listing however the URL names the deployment's toolset.
    assert digest(None) == digest("core") == digest("CORE") == digest("bogus")
    assert built == [(None, None, False)]
    # The deployment's compact profile lists `coding` alike for every caller; a URL that
    # asks for `compact` lists by its headers, alike for every connection bound to a
    # repository, whichever it names, and for every connection bound to none.
    assert digest("coding") == digest("coding") != digest("coding", "compact")
    assert digest("coding", "compact") == sha256_value([{"name": "coding:compact:False"}])
    bound = digest("coding", "compact", repo="acme/web")
    assert bound == digest("coding", "compact", repo="acme/api") != digest("coding", "compact")
    assert built[1:] == [
        ("coding", None, False),
        ("coding", "compact", False),
        ("coding", "compact", True),
    ]
    clock.advance(10)
    digest("core")
    assert built[-1] == ("core", None, False) and len(built) == 5


def test_plugin_streams_share_a_digest_only_under_one_tool_loading(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """A plugin connection's `tools/list` follows `X-Loom-Tool-Loading`: two streams that
    differ only in it keep a digest each, so neither reads the other's listing as a change."""
    settings_override(runtime_overrides_refresh_seconds=10)
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    built: list[bool] = []

    async def lists(_method: str, _toolset: str | None, profile: str | None) -> dict[str, Any]:
        built.append(loads_on_demand(profile))
        tools = [{"name": f"on-demand:{built[-1]}"}]
        return {"tools": tools, "ttlMs": LIST_TTL_MS, "cacheScope": "private"}

    def digest(loading: str | None) -> str:
        listing = {"toolset": None, "schema_profile": PLUGIN_SCHEMA_PROFILE}

        def opened() -> contextvars.Context:
            set_tool_loading(loading)  # as the request's headers set it
            return contextvars.copy_context()

        context = contextvars.copy_context().run(opened)
        return asyncio.run(listing_digest("tools/list", listing, lists, context))

    on_demand, upfront = digest("on-demand"), digest(None)
    assert on_demand != upfront
    assert digest("on-demand") == on_demand and digest(None) == upfront
    assert built == [True, False]


def test_a_listing_read_across_a_toolset_change_is_not_shared_under_the_old_toolset(
    settings_override: Any,
) -> None:
    """A settings adopt between the shared-digest check and the read moves the listing a
    URL with no toolset reads; its digest is not kept under the toolset the check saw, so a
    URL that names that toolset reads its own listing."""
    settings_override(mcp_toolset="core")

    async def lists(_method: str, toolset: str | None, _profile: str | None) -> dict[str, Any]:
        if toolset is None:
            settings_override(mcp_toolset="coding")  # the adopt lands during the read
        tools = [{"name": resolve_toolset(toolset, settings.mcp_toolset)}]
        return {"tools": tools, "ttlMs": LIST_TTL_MS, "cacheScope": "public"}

    def digest(toolset: str | None) -> str:
        listing = {"toolset": toolset, "schema_profile": None}
        opened = contextvars.copy_context()
        return asyncio.run(listing_digest("tools/list", listing, lists, opened))

    assert digest(None) == sha256_value([{"name": "coding"}])
    assert digest("core") == sha256_value([{"name": "core"}])


# ---------------------------------------------------------------- the token


def test_the_stream_ends_once_its_token_would_be_refused_and_counts_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """By the checks verification runs (`jwt._check_still_held`): expired, revoked by its
    id or in its org, or unjudgeable with the revocation list unloaded (fail closed). Each
    end counts its refusal under the reason a request would get."""
    counted: list[str] = []

    def record(error: TokenError, *, transport: str) -> None:
        counted.append(error.reason)

    monkeypatch.setattr(mcp_listen, "record_auth_refusal", record)
    held = principal("viewer", token_id="tok-1", issued_at=1, expires_at=None)
    assert not token_ended(None) and not token_ended(held) and counted == []
    assert token_ended(principal("viewer", token_id="tok-1", issued_at=1, expires_at=1))
    for revoked in ("tok-1", rev.in_org_key("acme", "sa:viewer")):
        monkeypatch.setattr(rev, "_revoked_jtis", frozenset({revoked}))
        assert token_ended(held)
    monkeypatch.setattr(rev, "_revoked_jtis", frozenset())
    assert not token_ended(held)
    monkeypatch.setattr(rev, "_loaded", False)
    assert token_ended(held)
    assert counted == ["expired", "revoked", "revoked", "unavailable"]


def test_an_unread_revocation_list_is_a_delegation_tokens_own_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As at verification, so it counts in `loom.auth.delegation` too."""
    monkeypatch.setattr(rev, "_loaded", False)
    for act, own in (("sa:helper", True), ("", False)):
        refused = refusal_now(principal("viewer", token_id="tok-1", issued_at=1, act=act))
        assert isinstance(refused, RevocationUnavailable) and refused.delegation is own


def test_a_revoked_consent_ends_the_stream_with_the_reason_a_request_gets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a stream held with a revoked consent's token ends `revoked`: a request
    with it is refused `delegation_required`, the person to approve the bot again. A
    revoked or cut-off bot still ends it `revoked`."""
    held = verify_token(delegation_token())
    assert refusal_now(held) is None
    later = int(time.time()) + 60
    for revoked, cut_off, reason in (
        ({CONSENT}, {}, "delegation_required"),
        ({BOT}, {}, "revoked"),
        ({CONSENT}, {BOT: later}, "revoked"),
    ):
        monkeypatch.setattr(rev, "_revoked_jtis", frozenset(revoked))
        monkeypatch.setattr(rev, "_cut_off", cut_off)
        refused = refusal_now(held)
        assert refused is not None and refused.reason == reason


def test_an_end_users_token_is_refused_rather_than_judged_by_its_bare_subject() -> None:
    """Its revocation is keyed by its org (`<org>/user:<id>`), which the bare subject does
    not name, so it is never judged as held."""
    end_user = principal(subject="user:ana", service_account=False, token_id="tok-1")
    assert token_ended(end_user)


@pytest.mark.parametrize("role", ["org_admin", "viewer"])
def test_a_read_only_bots_token_is_judged_by_the_roles_its_claim_names(
    monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    """As verification judges it: a `read_only` bot's roles are served at viewer, while
    the org admin role is checked on the roles its claim names, so one claiming org_admin
    ends once its holder loses that role and one claiming viewer does not."""
    secret = "s3" * 16
    token = mint_token(
        "sa:triage", "acme", ["team"], [role], bot_flags={"read_only": True}, secret=secret
    )
    held = verify_token(token, secret=secret)
    assert held.roles == (Role.VIEWER,) and not token_ended(held)
    cutoff = {rev.org_admin_key("acme", "sa:triage"): int(time.time()) + 60}
    monkeypatch.setattr(rev, "_revoked_before", cutoff)
    claims_org_admin = role == "org_admin"
    assert token_ended(held) is claims_org_admin
    with pytest.raises(TokenError) if claims_org_admin else contextlib.nullcontext():
        verify_token(token, secret=secret)


def test_a_token_that_ends_mid_stream_ends_it_with_the_final_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = principal("viewer", token_id="tok-1", issued_at=1)

    async def same(_name: str) -> str:
        return "same"

    def revoke() -> None:
        monkeypatch.setattr(rev, "_revoked_jtis", frozenset({"tok-1"}))

    clock = _Clock([lambda: None, revoke], ticks=100)
    frames = _frames({"toolsListChanged": True}, clock, same, ended=lambda: token_ended(held))
    assert frames[1:] == [_FINAL] and clock.slept == 2


@pytest.mark.parametrize("refusal", ["deprovisioned", "delegation_ended", "unread"])
def test_the_stream_rereads_its_persons_state_each_recheck_and_ends_once_refused(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """Past the token, as verification judges it: a person no longer provisioned, a
    delegation no longer held, or that state unread (fail closed) ends the stream at its
    next re-read, `RECHECK_S` after the last, and counts the refusal as a request's."""
    held = principal("viewer", token_id="tok-1", issued_at=1, act="sa:helper")
    clock = ManualClock()
    reads: list[str] = []
    counted: list[tuple[str, str]] = []

    def record(error: TokenError, *, transport: str) -> None:
        counted.append((error.reason, transport))

    monkeypatch.setattr(mcp_listen, "record_auth_refusal", record)

    async def refuses_auth(auth: Any, **_kw: Any) -> bool:
        reads.append(auth.subject)
        if len(reads) > 1 and refusal == "unread":
            raise login.SignInUnavailable("the account store is down")
        return len(reads) > 1 and refusal == "deprovisioned"

    async def verify(_auth: Any) -> None:
        if len(reads) > 1 and refusal == "delegation_ended":
            raise TokenError("the bot is not active", reason="delegation_inactive")

    monkeypatch.setattr(scim, "refuses_auth", refuses_auth)
    monkeypatch.setattr(consent, "verify", verify)
    ended = token_watch(held, clock.monotonic)
    no_token = token_watch(None, clock.monotonic)

    def ends_after(seconds: float) -> bool:
        clock.advance(seconds)
        assert not asyncio.run(no_token())
        return asyncio.run(ended())

    assert not ends_after(RECHECK_S - 1) and reads == []
    assert not ends_after(1) and reads == ["sa:viewer"]  # read, and still admitted
    assert not ends_after(RECHECK_S - 1) and len(reads) == 1 and counted == []
    assert ends_after(1) and len(reads) == 2
    reason = {
        "deprovisioned": "provisioning",
        "delegation_ended": "delegation_inactive",
        "unread": "unavailable",
    }[refusal]
    assert counted == [(reason, "mcp")]
