"""The consent callback: the one route the chat app serves, on a port of its own.

A person who approved the app on Loom's consent page returns here with a code and the
state the app signed when it issued the link (`delegation.sign_state`). The callback
checks the state, redeems the code with the PKCE verifier stored for that person and
member, which stores the person's grant under the member, and answers a static page of
one sentence. It reads nothing else and serves nothing else: every other method or path
is 404. The query string, the code, the state and the grant are never logged: the access
log is off, and the app logs the outcome word, and for a failure the error class.
"""

from __future__ import annotations

import contextlib
import html
import socket
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import parse_qs

import loom
import uvicorn
from loom.errors import AuthInvalid, BackendUnavailable

from loom_chat_app import logs
from loom_chat_app.config import ChatAppConfig, ConfigError
from loom_chat_app.delegation import open_state, person_grants, state_key
from loom_chat_app.store.base import Store

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

Outcome = Literal["granted", "expired", "not_given", "unreachable", "unavailable"]

# The status and the one sentence of each outcome's page; `{sources_word}` is the sources
# command's word (`ui.commands.sources`), the way to a fresh link. The page never says
# "connected": the app keeps that word for a person's own account on a source.
_PAGES: dict[Outcome, tuple[int, str]] = {
    "granted": (
        200,
        "Done. The app can now read as you in your direct messages with it. "
        "You can close this tab and ask again.",
    ),
    "expired": (
        400,
        'This link has expired. Send "{sources_word}" to the app in a direct message for a '
        "new link.",
    ),
    "not_given": (400, "Permission was not given. The app still cannot read as you."),
    "unreachable": (503, "Loom is not reachable; try the link again in a minute."),
    "unavailable": (503, "The app could not finish this; try the link again in a minute."),
}
_TEMPLATE = (
    '<!doctype html>\n<html lang="en">\n<head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width, initial-scale=1">'
    "<title>Loom chat app</title></head>\n<body><p>{sentence}</p></body>\n</html>\n"
)
# A page that runs nothing, is never framed, cached or sent on as a referrer.
_HEADERS = [
    (b"cache-control", b"no-store"),
    (b"referrer-policy", b"no-referrer"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
]
# The longest query a callback reads: a code and a state take well under a kilobyte.
_QUERY_MAX = 4096


def page_text(cfg: ChatAppConfig, outcome: Outcome) -> str:
    """The one sentence of the page for `outcome`, with the configured sources word."""
    return _PAGES[outcome][1].replace("{sources_word}", cfg.ui.commands.sources)


def app(cfg: ChatAppConfig, store: Store, agent: loom.Agent) -> ASGIApp:
    """The callback: `GET {delegation.callback.path}?code=...&state=...`, redeemed on the
    bot's `agent`, its grant written to `store`. `ConfigError` when the state key cannot
    be read or is too short."""
    path = cfg.delegation.callback.path
    key_file, return_url = cfg.delegation.state_key_file, cfg.delegation.return_url
    if key_file is None or return_url is None:
        raise ValueError("the callback needs delegation.state_key_file and return_url")
    # Read again at each request, so a rotated key is picked up; a key no state could be
    # opened with stops the replica here, not at the first consent.
    try:
        state_key(key_file)
    except OSError as e:
        detail = f"the file cannot be read ({type(e).__name__})"
        raise ConfigError("unreadable", "delegation.state_key_file", detail) from None
    except ValueError as e:
        raise ConfigError("invalid_value", "delegation.state_key_file", str(e)) from None

    async def redeem(query: bytes) -> tuple[Outcome, str]:
        """The outcome, and the class of the error behind a failure ('' for none)."""
        if len(query) > _QUERY_MAX:
            return "expired", ""
        params = parse_qs(query.decode("latin-1"))

        def first(name: str) -> str:
            return params.get(name, [""])[0]

        try:
            claims = open_state(state_key(key_file), first("state"), datetime.now(UTC))
            if claims is None:
                return "expired", ""
            code = first("code")
            if not code or "error" in params:
                return "not_given", ""
            async with person_grants(
                store,
                agent,
                claims.person,
                return_url=return_url,
                platform=claims.platform,
                workspace=claims.workspace,
                requester=claims.requester,
            ) as client:
                await client.redeem(code, person=claims.person)
        except AuthInvalid:
            # No verifier is stored for the person, or the code was used or ran out.
            return "expired", ""
        except BackendUnavailable as e:
            return "unreachable", type(e).__name__
        except Exception as e:  # noqa: BLE001 — a store or key fault answers a page; a trace could carry the code
            return "unavailable", type(e).__name__
        return "granted", ""

    async def callback(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        if scope["method"] != "GET" or scope["path"] != path:
            await _answer(send, 404, "Not found.")
            return
        outcome, error = await redeem(scope["query_string"])
        if error:
            logs.warning("delegation_callback", outcome=outcome, error=error)
        else:
            logs.info("delegation_callback", outcome=outcome)
        await _answer(send, _PAGES[outcome][0], page_text(cfg, outcome))

    return callback


async def _answer(send: Send, status: int, sentence: str) -> None:
    body = _TEMPLATE.format(sentence=html.escape(sentence)).encode()
    headers = [
        (b"content-type", b"text/html; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
        *_HEADERS,
    ]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


class _Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # The app's own signal handlers stop the process; uvicorn's would replace them.
        yield


class CallbackServer:
    """The callback served by uvicorn on `delegation.callback.port`, beside the app's
    loops, on the process's store. The state key is checked and the socket bound when
    the server is built, so a bad key or a port in use stops the replica before it
    serves."""

    def __init__(self, cfg: ChatAppConfig, store: Store, agent: loom.Agent) -> None:
        served = app(cfg, store, agent)
        self._socket = socket.create_server(("", cfg.delegation.callback.port))
        config = uvicorn.Config(
            served,
            http="h11",
            ws="none",
            lifespan="off",
            access_log=False,
            log_config=None,
            log_level="critical",
            server_header=False,
            proxy_headers=False,
            timeout_graceful_shutdown=cfg.store.shutdown_grace_s,
        )
        self._server = _Server(config)

    async def run(self) -> None:
        """Serve until `stop`, then let the requests in flight end within the grace."""
        try:
            await self._server.serve(sockets=[self._socket])
        finally:
            self._socket.close()

    def stop(self) -> None:
        self._server.should_exit = True
