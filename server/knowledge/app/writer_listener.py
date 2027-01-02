"""The writer listener: where a content writer takes the writes other processes forward to
it and the handover requests of operations (docs/architecture/content-writers.md#forwarding).
Postgres mode only, with `content_writer_port` set.

Each process binds the first free port of its pod's range (`content_writer_port`, then
the next `content_writer_ports - 1`) and names `<pod ip>:<port>` in each writer lease it
takes. A request carries the listener's own secret (`content_writer_secret`), which only
the server pods hold, never a caller's or the extractor's token; one without it is
refused. A forward's (org, namespace) are the sending process's caller's, from its token.
The holder refuses a forward for a bucket it does not hold, and a body it cannot read
with 400, before its writer runs; it answers a failure it did not expect as a server error,
which the sender reads as an outcome it cannot know, and logs it at ERROR with its
traceback. Forwards carry writes and the vectors the embedder returned. The sending side is
`writer_client`.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hmac
import logging
import socket
import uuid
from collections.abc import Awaitable, Callable, Generator
from typing import Any, Final

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from server.core import ch, pg
from server.core.errors import LoomServerError
from server.knowledge.app import content_writer
from server.knowledge.app.writer_client import (
    HAND_OVER_PATH,
    NOT_HOLDER,
    VECTORS_PATH,
    WRITE_PATH,
)
from server.knowledge.domain.content_batch import (
    Embedded,
    Entry,
    entry_from_wire,
    vector_from_wire,
)
from server.knowledge.store import batch_logs
from server.settings import settings

log = logging.getLogger(__name__)


def _authorized(request: Request) -> bool:
    secret = settings.content_writer_secret
    sent = request.headers.get("authorization", "")
    return bool(secret) and hmac.compare_digest(sent.encode(), f"Bearer {secret}".encode())


def _refused(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"detail": {"code": code, "message": message}}, status_code=status)


# What the codecs raise for a body they cannot read.
_MALFORMED: Final = (AttributeError, KeyError, TypeError, ValueError)


async def _held[T](
    request: Request,
    parse: Callable[[dict[str, Any]], T],
    answer: Callable[[str, str, int, T], Awaitable[dict[str, Any]]],
) -> JSONResponse:
    """A forward to a bucket this process holds: its body read by `parse`, whole, before
    the writer runs, so a malformed one answers 400 having written nothing, and a failure
    of the writer's own is never taken for one; then answered by `answer`, from the
    bucket's (org, namespace, bucket) and what `parse` read."""
    if not _authorized(request):
        return _refused(401, "AUTH_INVALID", "the writer listener's secret is required")
    try:
        body = await request.json()
        org, namespace, bucket = str(body["org"]), str(body["namespace"]), int(body["bucket"])
        parsed = parse(body)
    except _MALFORMED as e:
        return _refused(400, "BAD_REQUEST", f"the forward's body is malformed: {type(e).__name__}")
    if not content_writer.operation_holds(org, namespace, bucket) and (
        content_writer.held_bucket(org, namespace, bucket) is None
    ):
        return _refused(409, NOT_HOLDER, "this process holds no lease on the bucket")
    try:
        return JSONResponse(await answer(org, namespace, bucket, parsed))
    except LoomServerError as e:
        return JSONResponse({"detail": e.to_detail()}, status_code=e.status_code)
    except content_writer.NotHolder:
        return _refused(409, NOT_HOLDER, "this process holds no lease on the bucket")
    except Exception:  # the sender reads this answer as an outcome unknown
        # At ERROR with the traceback, as the transport logs a local write's bug: the
        # sender's log names only its outcome_unknown.
        log.exception(
            "the writer listener could not answer a forward: org=%s ns=%s bucket=%d",
            org,
            namespace,
            bucket,
        )
        return _refused(500, "INTERNAL_ERROR", "the namespace's writer failed")


async def _write(request: Request) -> JSONResponse:
    def parse(body: dict[str, Any]) -> tuple[list[Entry], bool]:
        return [entry_from_wire(v) for v in body["entries"]], bool(body["sync"])

    async def written(
        org: str, namespace: str, bucket: int, parsed: tuple[list[Entry], bool]
    ) -> dict[str, Any]:
        entries, sync = parsed
        found = await content_writer.write(org, namespace, bucket, entries, sync=sync)
        return {"results": [None if r is None else r.value for r in found]}

    return await _held(request, parse, written)


async def _vectors(request: Request) -> JSONResponse:
    async def landed(
        org: str, namespace: str, bucket: int, vectors: list[Embedded]
    ) -> dict[str, Any]:
        return {"landed": await content_writer.take_vectors(org, namespace, bucket, vectors)}

    return await _held(request, lambda body: [vector_from_wire(v) for v in body["vectors"]], landed)


async def _hand_over(request: Request) -> JSONResponse:
    if not _authorized(request):
        return _refused(401, "AUTH_INVALID", "the writer listener's secret is required")
    body = await request.json()
    name, holder = str(body["name"]), str(body["holder"])
    nonce, address = uuid.UUID(body["nonce"]), str(body["pod_address"])
    try:
        handed = await content_writer.hand_over(name, holder, nonce, address)
    except Exception as e:  # noqa: BLE001 — the operation reads an error as no token
        log.warning("the writer listener could not hand a lease over: %s: %s", type(e).__name__, e)
        return _refused(500, "INTERNAL_ERROR", "the bucket's writer could not stop")
    if handed is None:
        return JSONResponse({"token": None})
    token, wait_s = handed
    return JSONResponse({"token": token, "wait_s": wait_s})


def listener_app() -> Starlette:
    return Starlette(
        routes=[
            Route(WRITE_PATH, _write, methods=["POST"]),
            Route(VECTORS_PATH, _vectors, methods=["POST"]),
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
            log.warning("the writer listener did not stop cleanly: %s: %s", type(e).__name__, e)


async def start(client: ch.CHClient) -> Listener:
    """Start this process's writer listener. Refuses (RuntimeError) without the Postgres
    authority or the listener's secret, and when the batch log's table could lose an
    acknowledged row (`batch_logs.check_replicated`)."""
    if not pg.enabled():
        raise RuntimeError("content_writer_port needs the Postgres authority")
    if not settings.content_writer_secret:
        raise RuntimeError("content_writer_port needs content_writer_secret")
    await batch_logs.check_replicated(client)
    sock = bind(settings.content_writer_port, settings.content_writer_ports)
    listener = Listener(sock)
    content_writer.set_pod_address(f"{pod_ip()}:{listener.port}")
    return listener
