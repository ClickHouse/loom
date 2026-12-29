"""An HTTPS stand-in for the `notion` kind's upstream, which the documents load test's
observed and recheck arms serve from the bench process: the deployment reaches it at the
kind's own host through a hosts entry and a certificate authority it trusts
(docs/benchmarks/running.md), so the server's client code runs unchanged.

It answers, from an observed workload (`documents_scale_observed.ObservedWorkload`), the
requests the server sends for an observed source:

- `POST /v1/search`: under a presenter's credential the pages that presenter lists, under the
  source's own credential every page, a hundred a request, the latest edit first, and never a
  data source;
- `GET /v1/pages/{id}`: the page, after the item's page-read time, when the credential is the
  source's own or its presenter lists the item, else 404;
- `GET /v1/blocks/{id}/children`: the item's text as paragraph blocks;
- `POST /v1/oauth/token`: a refresh of a credential the workload names, answered with that
  credential as both tokens, so a rotation keeps each presenter's credential; 400 otherwise;
- `GET /v1/users/me`: a bot of the bench workspace.

Every answer carries the header `MARKER`, and `served` counts the requests by route and
credential, so the arms can tell the deployment's requests reached it. It also keeps the
seconds it spent rendering search pages (`busy_s`) and the most requests it held at once
(`peak`), so an arm can tell when the upstream, not the server, set a pass's pace.
"""

from __future__ import annotations

import asyncio
import functools
import json
import socket
import threading
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Final

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

if TYPE_CHECKING:
    from bench.documents_scale_observed import ObservedWorkload

MARKER: Final = "Bench-Upstream"  # every answer carries it, with the workload's seed
PAGE_SIZE: Final = 100  # results per search answer: the most the upstream hands out
HOST: Final = "api.notion.com"  # the host the server's client sends to
# Every page's last edit is this far back, an item a second earlier than the one before, so
# the search's latest-edit-first order is the items' order, and a listing's second round,
# which reads back to its own start less a settle margin, stops at its first page.
EDITED_BASE: Final = 1_767_225_600  # 2026-01-01T00:00:00Z
START_S: Final = 10.0  # how long the server thread may take to start listening

Sleep = Callable[[float], Awaitable[None]]


def bind_address(bind: str) -> tuple[str, int]:
    """`bind` (`host:port`, no host for every address) as the socket's address; ValueError
    when it names no port from 1 to 65535."""
    host, _, port = bind.rpartition(":")
    if not port.isdecimal() or not 0 < int(port) < 65_536:
        raise ValueError(f"{bind!r} is not host:port with a port from 1 to 65535")
    return host.strip("[]") or "0.0.0.0", int(port)


def page_id(item: int) -> str:
    """The page id of `item`, in the upstream's dashed form."""
    return str(uuid.UUID(int=item))


def page_url(item: int) -> str:
    """The page's link, which the server stores as the copy's address."""
    return f"https://www.notion.so/{uuid.UUID(int=item).hex}"


def item_of(address: str) -> int | None:
    """The item a page link or a page id names, with or without the `#<source id>` a
    mirrored copy's stored address ends with; None for any other text."""
    try:
        return uuid.UUID(address.partition("#")[0].rstrip("/").rsplit("/", 1)[-1]).int
    except ValueError:
        return None


def _edited(item: int) -> str:
    stamp = time.gmtime(EDITED_BASE - item)
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", stamp)


def _rich(text: str) -> list[dict[str, Any]]:
    return [
        {
            "type": "text",
            "text": {"content": text, "link": None},
            "plain_text": text,
            "annotations": {},
            "href": None,
        }
    ]


def page_of(item: int, title: str) -> dict[str, Any]:
    """The page object of `item`, with the fields the server's address and listing read."""
    edited = _edited(item)
    return {
        "object": "page",
        "id": page_id(item),
        "url": page_url(item),
        "created_time": edited,
        "last_edited_time": edited,
        "in_trash": False,
        "archived": False,
        "parent": {"type": "workspace", "workspace": True},
        "properties": {"title": {"id": "title", "type": "title", "title": _rich(title)}},
    }


def _not_found() -> JSONResponse:
    return JSONResponse(
        {"object": "error", "status": 404, "code": "object_not_found", "message": "not found"},
        status_code=404,
    )


class NotionUpstream:
    """The stand-in upstream of `workload`, whose item `i` holds `text(i)` and is titled
    `title(i)`, the first line of its text, which a listing page renders without the body
    (default: taken from the text). `workload` may be replaced while it serves
    (`ObservedWorkload.with_changes`). `sleep` waits out a page read's time; a test passes
    its own clock."""

    def __init__(
        self,
        workload: ObservedWorkload,
        text: Callable[[int], str],
        *,
        title: Callable[[int], str] | None = None,
        integration_token: str,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self.workload = workload
        self.text = text
        # Cached: a listing page names items other presenters' pages named before.
        self.title = functools.cache(title or (lambda item: text(item).split("\n", 1)[0]))
        self.integration_token = integration_token
        self.sleep = sleep
        # Requests by (route, credential): a route of `ROUTES`, and the bearer credential or,
        # for the token endpoint, the refresh token it presented.
        self.served: Counter[tuple[str, str]] = Counter()
        # Requests by route under any presenter's credential, which the arms poll while a
        # pass runs: kept apart so a read never walks every credential `served` names.
        self._presenter_served: Counter[str] = Counter()
        self._lock = threading.Lock()
        self._rendering_s = 0.0
        self._in_flight = 0
        self._peak = 0
        self.workspace = str(uuid.UUID(int=workload.seed, version=4))

    def busy_s(self) -> float:
        """Seconds spent rendering search pages so far."""
        with self._lock:
            return self._rendering_s

    def peak(self) -> int:
        """The most requests held at once since the last call, which starts the next
        count."""
        with self._lock:
            peak, self._peak = self._peak, self._in_flight
        return peak

    def count(self, route: str, credential: str) -> int:
        """Requests to `route` under `credential` so far."""
        with self._lock:
            return self.served[(route, credential)]

    def presenter_requests(self, route: str) -> int:
        """Requests to `route` under any presenter's credential so far."""
        with self._lock:
            return self._presenter_served[route]

    def _seen(self, route: str, credential: str) -> None:
        presenter = self.workload.presenter_of(credential) is not None
        with self._lock:
            self.served[(route, credential)] += 1
            self._presenter_served[route] += presenter

    def _reader(self, credential: str) -> int | None | bool:
        """Whose listing a credential reads: a presenter, None for the source's own (every
        item), or False for one the workload does not name."""
        if credential == self.integration_token:
            return None
        p = self.workload.presenter_of(credential)
        return False if p is None else p

    def app(self) -> FastAPI:
        app = FastAPI()

        @app.middleware("http")
        async def marked(request: Request, call_next: Any) -> Response:
            with self._lock:
                self._in_flight += 1
                self._peak = max(self._peak, self._in_flight)
            try:
                response: Response = await call_next(request)
            finally:
                with self._lock:
                    self._in_flight -= 1
            response.headers[MARKER] = str(self.workload.seed)
            return response

        def bearer(request: Request) -> str:
            return request.headers.get("authorization", "").removeprefix("Bearer ").strip()

        @app.post("/v1/search")
        async def search(request: Request) -> Response:
            credential = bearer(request)
            self._seen("search", credential)
            reader = self._reader(credential)
            if reader is False:
                return JSONResponse({"object": "error", "status": 401}, status_code=401)
            body = json.loads(await request.body() or b"{}")
            started = time.perf_counter()
            wanted = (body.get("filter") or {}).get("value", "page")
            cursor = str(body.get("start_cursor") or "")
            after = int(cursor) if cursor.isdecimal() else -1
            # One past the page tells whether another follows; the workspace holds no data
            # source.
            found = (
                self.workload.listing_page(reader, after, PAGE_SIZE + 1) if wanted == "page" else []
            )
            items, more = found[:PAGE_SIZE], len(found) > PAGE_SIZE
            response = JSONResponse(
                {
                    "object": "list",
                    "results": [page_of(i, self.title(i)) for i in items],
                    "has_more": more,
                    "next_cursor": str(items[-1]) if more else None,
                    "type": "page_or_data_source",
                }
            )
            with self._lock:
                self._rendering_s += time.perf_counter() - started
            return response

        @app.get("/v1/pages/{object_id}")
        async def page(object_id: str, request: Request) -> Response:
            credential = bearer(request)
            self._seen("page", credential)
            item = self._opened(object_id, credential)
            if item is None:
                return _not_found()
            await self.sleep(self.workload.latency_ms(item) / 1000)
            return JSONResponse(page_of(item, self.title(item)))

        @app.get("/v1/blocks/{object_id}/children")
        async def blocks(object_id: str, request: Request) -> Response:
            credential = bearer(request)
            self._seen("blocks", credential)
            item = self._opened(object_id, credential)
            if item is None:
                return _not_found()
            paragraphs = [p for p in self.text(item).split("\n") if p]
            return JSONResponse(
                {
                    "object": "list",
                    "results": [
                        {
                            "object": "block",
                            "id": str(uuid.uuid5(uuid.UUID(int=item), str(n))),
                            "type": "paragraph",
                            "has_children": False,
                            "paragraph": {"rich_text": _rich(text)},
                        }
                        for n, text in enumerate(paragraphs)
                    ],
                    "has_more": False,
                    "next_cursor": None,
                }
            )

        @app.post("/v1/oauth/token")
        async def token(request: Request) -> Response:
            body = json.loads(await request.body() or b"{}")
            refresh = str(body.get("refresh_token") or "")
            self._seen("token", refresh)
            if body.get("grant_type") != "refresh_token" or self._reader(refresh) is False:
                return JSONResponse({"error": "invalid_grant"}, status_code=400)
            return JSONResponse(
                {"access_token": refresh, "refresh_token": refresh, "token_type": "bearer"}
            )

        @app.get("/v1/users/me")
        async def me(request: Request) -> Response:
            self._seen("me", bearer(request))
            return JSONResponse(
                {
                    "object": "user",
                    "id": str(uuid.UUID(int=self.workload.seed + 1, version=4)),
                    "type": "bot",
                    "bot": {"workspace_id": self.workspace, "workspace_name": "Bench"},
                }
            )

        return app

    def _opened(self, object_id: str, credential: str) -> int | None:
        """The item `object_id` names when `credential` opens it, else None."""
        item = item_of(object_id)
        if item is None or not 0 <= item < self.workload.items:
            return None
        reader = self._reader(credential)
        if reader is None:
            return item
        if reader is False or not self.workload.lists(reader, item):
            return None
        return item

    @contextmanager
    def serving(self, bind: str, certfile: str, keyfile: str) -> Iterator[NotionUpstream]:
        """Serve over HTTPS on `bind` (`bind_address`) with the certificate for `HOST` and
        its key for the block. The socket is bound here, before the server thread starts,
        so a bind error (a port below 1024 for a plain user, an address in use) raises
        `OSError` at once."""
        sock = socket.create_server(bind_address(bind))
        config = uvicorn.Config(
            self.app(),
            ssl_certfile=certfile,
            ssl_keyfile=keyfile,
            log_level="warning",
            access_log=False,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + START_S
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise OSError(f"the upstream did not start listening on {bind}")
                time.sleep(0.05)
            yield self
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            sock.close()


__all__ = [
    "HOST",
    "MARKER",
    "PAGE_SIZE",
    "NotionUpstream",
    "bind_address",
    "item_of",
    "page_id",
    "page_of",
    "page_url",
]
