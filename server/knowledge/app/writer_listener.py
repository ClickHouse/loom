"""The writer listener: where a content writer takes the writes other processes forward to
it and the handover requests of operations (docs/architecture/content-writers.md#forwarding).
Postgres mode only, with `content_writer_port` set.

Each process binds the first free port of its pod's range (`content_writer_port`, then
the next `content_writer_ports - 1`) and names `<pod ip>:<port>` in each writer lease it
takes. A request carries the listener's own secret (`content_writer_secret`), which only
the server pods hold, never a caller's or the extractor's token; one without it is
refused. A forward's (org, namespace) are the sending process's caller's, from its token.
The holder refuses a forward for a bucket it does not hold, and answers a failure it did
not expect as a server error, which the sender reads as an outcome it cannot know. The
sending side is `writer_client`.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hmac
import logging
import socket
import uuid
from collections.abc import Generator
from typing import Final

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from server.core import ch, pg
from server.core.errors import LoomServerError
from server.knowledge.app import content_writer
from server.knowledge.app.writer_client import HAND_OVER_PATH, NOT_HOLDER, WRITE_PATH
from server.knowledge.domain.content_batch import entry_from_wire
from server.knowledge.store import batch_logs
from server.settings import settings

log = logging.getLogger(__name__)


def _authorized(request: Request) -> bool:
    secret = settings.content_writer_secret
    sent = request.headers.get("authorization", "")
    return bool(secret) and hmac.compare_digest(sent.encode(), f"Bearer {secret}".encode())


def _refused(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"detail": {"code": code, "message": message}}, status_code=status)


async def _write(request: Request) -> JSONResponse:
    if not _authorized(request):
        return _refused(401, "AUTH_INVALID", "the writer listener's secret is required")
    try:
        body = await request.json()
        org, namespace, bucket = str(body["org"]), str(body["namespace"]), int(body["bucket"])
        if not content_writer.operation_holds(org, namespace, bucket) and (
            content_writer.held_bucket(org, namespace, bucket) is None
        ):
            return _refused(409, NOT_HOLDER, "this process holds no lease on the bucket")
        entries = [entry_from_wire(v) for v in body["entries"]]
        found = await content_writer.write(org, namespace, bucket, entries, sync=bool(body["sync"]))
    except LoomServerError as e:
        return JSONResponse({"detail": e.to_detail()}, status_code=e.status_code)
    except content_writer.NotHolder:
        return _refused(409, NOT_HOLDER, "this process holds no lease on the bucket")
    except Exception as e:  # noqa: BLE001 — the sender reads this answer as an outcome unknown
        log.warning("the writer listener could not write a forward: %s", type(e).__name__)
        return _refused(500, "INTERNAL_ERROR", "the namespace's writer failed")
    return JSONResponse({"results": [None if r is None else r.value for r in found]})


async def _hand_over(request: Request) -> JSONResponse:
    if not _authorized(request):
        return _refused(401, "AUTH_INVALID", "the writer listener's secret is required")
    body = await request.json()
    token = await content_writer.hand_over(
        str(body["name"]), str(body["holder"]), uuid.UUID(body["nonce"]), str(body["pod_address"])
    )
    return JSONResponse({"token": token})


def listener_app() -> Starlette:
    return Starlette(
        routes=[
            Route(WRITE_PATH, _write, methods=["POST"]),
            Route(HAND_OVER_PATH, _hand_over, methods=["POST"]),
        ]
    )


class _QuietServer(uvicorn.Server):
    """uvicorn's server without its signal handlers, which belong to the main server."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None]:
        yield


def bind(first: int, count: int) -> socket.socket:
    """The first port of `first` and the `count - 1` after it that no other process
    holds, on every address. OSError when each is held."""
    for port in range(first, first + count):
        try:
            if socket.has_dualstack_ipv6():
                return socket.create_server(("", port), family=socket.AF_INET6, dualstack_ipv6=True)
            return socket.create_server(("", port))
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
    raise OSError(errno.EADDRINUSE, f"every writer listener port from {first} is held")


def pod_ip() -> str:
    """This pod's address on its private network, as its host name resolves."""
    return socket.gethostbyname(socket.gethostname())


class Listener:
    """The running writer listener; `stop()` releases every lease, then stops it."""

    STOP_S: Final = 5.0  # not a setting: a listener with no request in flight stops at once

    def __init__(self, sock: socket.socket) -> None:
        config = uvicorn.Config(listener_app(), log_config=None, lifespan="off")
        self.server = _QuietServer(config)
        self.port = int(sock.getsockname()[1])
        self.task = asyncio.create_task(self.server.serve(sockets=[sock]), name="writer-listener")

    async def stop(self) -> None:
        await content_writer.shut_down()
        self.server.should_exit = True
        try:
            await asyncio.wait_for(self.task, self.STOP_S)
        except Exception as e:  # noqa: BLE001 — a listener that will not stop must not hold up shutdown
            log.warning("the writer listener did not stop cleanly: %s", type(e).__name__)


async def start(client: ch.CHClient) -> Listener:
    """Start this process's writer listener. Refuses (RuntimeError) without the Postgres
    authority or the listener's secret, and when the batch log's table could lose an
    acknowledged row (`batch_logs.check_replicated`)."""
    if pg.authority() != "postgres":
        raise RuntimeError("content_writer_port needs the Postgres authority")
    if not settings.content_writer_secret:
        raise RuntimeError("content_writer_port needs content_writer_secret")
    await batch_logs.check_replicated(client)
    sock = bind(settings.content_writer_port, settings.content_writer_ports)
    listener = Listener(sock)
    content_writer.set_pod_address(f"{pod_ip()}:{listener.port}")
    return listener
