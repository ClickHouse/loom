"""The consent callback: a signed state and a code redeem the person's grant into the
store under the member who asked; anything else is refused with no call to Loom, and
nothing it reads reaches a log."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

import httpx
import loom
import pytest
from conftest import RETURN_URL
from fake_loom import FakeLoom
from loom_chat_app import callback
from loom_chat_app.config import ChatAppConfig
from loom_chat_app.delegation import sign_state, state_key
from loom_chat_app.store.base import Store

PLATFORM, WORKSPACE, MEMBER = "testing", "workspace-1", "U1"
ALICE = "alice@example.com"
PATH = "/delegation/callback"
DONE = "Done. The app can now read as you"
EXPIRED = "This link has expired."
NOT_GIVEN = "Permission was not given. The app still cannot read as you."


def signed(cfg: ChatAppConfig, *, at: datetime | None = None, key: bytes | None = None) -> str:
    assert cfg.delegation.state_key_file is not None
    return sign_state(
        key or state_key(cfg.delegation.state_key_file),
        ALICE,
        PLATFORM,
        WORKSPACE,
        MEMBER,
        at or datetime.now(UTC),
    )


async def stored(store: Store) -> dict[str, str]:
    asked = (f"grant:{ALICE}", f"verifier:{ALICE}")
    return await store.grant_get(PLATFORM, WORKSPACE, MEMBER, asked)


@pytest.fixture
async def pending(store: Store) -> None:
    """The verifier of the consent link the app sent the member for Alice."""
    values = {f"verifier:{ALICE}": "verifier-1"}
    await store.grant_put(PLATFORM, WORKSPACE, MEMBER, values, (), datetime.now(UTC))


@pytest.fixture
async def browser(
    delegation_config: ChatAppConfig, store: Store, bot: loom.Agent
) -> AsyncIterator[httpx.AsyncClient]:
    app = callback.app(delegation_config, store, bot)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://chat.example.com") as c:
        yield c


@pytest.mark.usefixtures("pending")
async def test_a_signed_state_and_a_code_store_the_grant_under_the_member(
    browser: httpx.AsyncClient,
    delegation_config: ChatAppConfig,
    store: Store,
    fake_loom: FakeLoom,
) -> None:
    query = urlencode({"code": "code-1", "state": signed(delegation_config)})
    r = await browser.get(f"{PATH}?{query}")
    assert r.status_code == 200
    assert DONE in r.text and "connected" not in r.text.lower()
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    [form] = fake_loom.token_forms
    assert (form["grant_type"], form["code"], form["code_verifier"]) == (
        "authorization_code",
        "code-1",
        "verifier-1",
    )
    assert (form["redirect_uri"], form["client_id"]) == (RETURN_URL, "chat-bot")
    # The grant is stored for the state's member; the verifier is spent.
    assert await stored(store) == {f"grant:{ALICE}": "grant-1"}


@pytest.mark.usefixtures("pending")
@pytest.mark.parametrize(
    ("query", "status", "page"),
    [
        ({"code": "code-1", "state": "forged"}, 400, EXPIRED),
        ({"code": "code-1"}, 400, EXPIRED),
        ({"state": "<signed>"}, 400, NOT_GIVEN),
        ({"error": "access_denied", "state": "<signed>"}, 400, NOT_GIVEN),
        ({"code": "code-1", "state": "<expired>"}, 400, EXPIRED),
        ({"code": "code-1", "state": "<other key>"}, 400, EXPIRED),
    ],
)
async def test_a_bad_state_or_no_code_is_refused_without_calling_loom(
    browser: httpx.AsyncClient,
    delegation_config: ChatAppConfig,
    store: Store,
    fake_loom: FakeLoom,
    query: dict[str, str],
    status: int,
    page: str,
) -> None:
    states = {
        "<signed>": signed(delegation_config),
        "<expired>": signed(delegation_config, at=datetime.now(UTC) - timedelta(hours=2)),
        "<other key>": signed(delegation_config, key=b"o" * 32),
    }
    sent = {name: states.get(value, value) for name, value in query.items()}
    r = await browser.get(f"{PATH}?{urlencode(sent)}")
    assert (r.status_code, fake_loom.token_forms) == (status, [])
    assert page in r.text and "connected" not in r.text.lower()
    assert await stored(store) == {f"verifier:{ALICE}": "verifier-1"}


@pytest.mark.parametrize(
    ("method", "path"), [("POST", PATH), ("HEAD", PATH), ("GET", "/"), ("GET", PATH + "/x")]
)
async def test_any_other_method_or_path_is_not_found(
    browser: httpx.AsyncClient,
    delegation_config: ChatAppConfig,
    fake_loom: FakeLoom,
    method: str,
    path: str,
) -> None:
    query = urlencode({"code": "code-1", "state": signed(delegation_config)})
    r = await browser.request(method, f"{path}?{query}")
    assert (r.status_code, fake_loom.token_forms) == (404, [])


@pytest.mark.usefixtures("pending")
@pytest.mark.parametrize(
    ("error", "status", "page"),
    [
        ((400, {"error": "invalid_grant"}), 400, EXPIRED),
        ((503, {}), 503, "Loom is not reachable; try the link again in a minute."),
    ],
)
async def test_a_failed_redemption_keeps_the_verifier(
    browser: httpx.AsyncClient,
    delegation_config: ChatAppConfig,
    store: Store,
    fake_loom: FakeLoom,
    error: tuple[int, dict[str, str]],
    status: int,
    page: str,
) -> None:
    fake_loom.redeem_error = error
    query = urlencode({"code": "code-1", "state": signed(delegation_config)})
    r = await browser.get(f"{PATH}?{query}")
    assert r.status_code == status and page in r.text
    assert len(fake_loom.token_forms) == 1
    assert await stored(store) == {f"verifier:{ALICE}": "verifier-1"}


async def test_a_link_with_no_stored_verifier_has_expired(
    browser: httpx.AsyncClient, delegation_config: ChatAppConfig, fake_loom: FakeLoom
) -> None:
    query = urlencode({"code": "code-1", "state": signed(delegation_config)})
    r = await browser.get(f"{PATH}?{query}")
    assert (r.status_code, fake_loom.token_forms) == (400, [])
    assert EXPIRED in r.text


@pytest.mark.usefixtures("pending")
async def test_no_log_holds_the_code_the_state_or_the_grant(
    browser: httpx.AsyncClient,
    delegation_config: ChatAppConfig,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state = signed(delegation_config)
    caplog.set_level(logging.DEBUG)
    for code in ("code-secret-1", "code-secret-2"):
        await browser.get(f"{PATH}?{urlencode({'code': code, 'state': state})}")
    # Every record but the test browser's own line for each request it sent.
    records = [
        record.getMessage()
        for record in caplog.records
        if not record.getMessage().startswith(f"HTTP Request: GET {browser.base_url}")
    ]
    logged = "\n".join(records) + capsys.readouterr().err
    assert '"event": "delegation_callback", "outcome": "granted"' in logged
    assert '"outcome": "expired"' in logged  # the verifier was spent by the first
    for secret in ("code-secret", state, "grant-1", "verifier-1", ALICE):
        assert secret not in logged


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
@pytest.mark.usefixtures("pending")
async def test_the_server_answers_on_its_port_without_naming_itself(
    delegation_config: ChatAppConfig, store: Store, bot: loom.Agent, fake_loom: FakeLoom
) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    delegation = delegation_config.delegation.model_copy(
        update={"callback": delegation_config.delegation.callback.model_copy(update={"port": port})}
    )
    cfg = delegation_config.model_copy(update={"delegation": delegation})
    server = callback.CallbackServer(cfg, store, bot)
    served = asyncio.create_task(server.run())
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            # A query over the bound is read no further.
            r = await c.get(PATH, params={"code": "c" * 5000, "state": signed(cfg)})
            assert (r.status_code, fake_loom.token_forms) == (400, [])
            r = await c.get(PATH, params={"code": "code-1", "state": signed(cfg)})
            assert r.status_code == 200 and DONE in r.text
            assert "server" not in r.headers
    finally:
        server.stop()
        await asyncio.wait_for(served, 10)
    assert await stored(store) == {f"grant:{ALICE}": "grant-1"}
