"""The writer listener: where a content writer takes the writes other processes forward to
it and the handover requests of operations (docs/architecture/content-writers.md#forwarding).
Postgres mode only, with `content_writer_port` set.

Each process binds the first free port of its pod's range (`content_writer_port`, then
the next `content_writer_ports - 1`) and names `<pod ip>:<port>` in each writer lease it
takes. A request carries the listener's own secret (`content_writer_secret`), which only
the server pods hold, never a caller's or the extractor's token; one without it is
refused. A forward's (org, namespace) are the sending process's caller's, from its token.
The holder refuses a forward for a bucket it does not hold.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hmac
import logging
import socket
import uuid
from collections.abc import Generator, Sequence
from typing import Any, Final

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from server.core import ch, pg, rmt_carry
from server.core.errors import (
    BackendUnavailableError,
    ErasureRunningError,
    HoldsUnreadableError,
    LegalHoldError,
    LoomServerError,
    NotFoundError,
)
from server.core.leases import RowLease
from server.knowledge.app import content_writer
from server.knowledge.domain.content_batch import Entry, Refusal, entry_from_wire, entry_to_wire
from server.knowledge.store import batch_logs
from server.settings import settings

log = logging.getLogger(__name__)

# The leases this module takes (the fault gate's census reads it): none. It passes the
# writer leases content_writer holds to a successor.
LEASE_KINDS: tuple[str, ...] = ()

WRITE_PATH: Final = "/content-writer/write"
HAND_OVER_PATH: Final = "/content-writer/hand-over"
NOT_HOLDER: Final = "NOT_HOLDER"
# The errors a holder's answer names that a forward raises as they are; any other is
# raised as BackendUnavailableError with its message.
_ERRORS: Final = {
    c.code: c for c in (ErasureRunningError, HoldsUnreadableError, LegalHoldError, NotFoundError)
}


def _authorized(request: Request) -> bool:
    secret = settings.content_writer_secret
    sent = request.headers.get("authorization", "")
    return bool(secret) and hmac.compare_digest(sent.encode(), f"Bearer {secret}".encode())


def _headers() -> dict[str, str]:
    return {"authorization": f"Bearer {settings.content_writer_secret}"}


def _refused(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"detail": {"code": code, "message": message}}, status_code=status)


async def _write(request: Request) -> JSONResponse:
    if not _authorized(request):
        return _refused(401, "AUTH_INVALID", "the writer listener's secret is required")
    body = await request.json()
    org, namespace, bucket = str(body["org"]), str(body["namespace"]), int(body["bucket"])
    if not content_writer.operation_holds(org, namespace, bucket) and (
        content_writer.held_bucket(org, namespace, bucket) is None
    ):
        return _refused(409, NOT_HOLDER, "this process holds no lease on the bucket")
    try:
        entries = [entry_from_wire(v) for v in body["entries"]]
        found = await content_writer.write(org, namespace, bucket, entries, sync=bool(body["sync"]))
    except LoomServerError as e:
        return JSONResponse({"detail": e.to_detail()}, status_code=e.status_code)
    except content_writer.NotHolder:
        return _refused(409, NOT_HOLDER, "this process holds no lease on the bucket")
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


def _error(status: int, detail: dict[str, Any]) -> LoomServerError:
    """The error a holder answered, as the forward raises it."""
    code, message = str(detail.get("code", "")), str(detail.get("message", ""))
    reason = detail.get("reason")
    if reason == "writer_starting" or code == NOT_HOLDER:
        return content_writer.WriterStarting(float(detail.get("retry_after_s") or 1))
    if reason == "outcome_unknown":
        return content_writer.OutcomeUnknown()
    if code in _ERRORS:
        return _ERRORS[code](message)
    retry = detail.get("retry_after_s")
    return BackendUnavailableError(
        message or f"the namespace's writer answered {status}",
        operation="content_writer",
        reason=str(reason or ""),
        retry_after_s=int(retry) if retry is not None else 1,
    )


def _timeout_s() -> float:
    """A forwarded batch's bound: its writer's start wait and the longest its inserts run."""
    return float(settings.content_writer_start_wait_seconds) + 2 * rmt_carry.send_bound_s()


async def forward(
    address: str, org: str, namespace: str, bucket: int, entries: Sequence[Entry], *, sync: bool
) -> list[Refusal | None]:
    """`entries` written by the holder at `address`: each one's refusal, or None for
    written. A holder that cannot be reached answers WriterStarting, since its lease
    expires and the next write takes it; one that took the request and did not answer,
    OutcomeUnknown."""
    body = {
        "org": org,
        "namespace": namespace,
        "bucket": bucket,
        "sync": sync,
        "entries": [entry_to_wire(e) for e in entries],
    }
    try:
        async with httpx.AsyncClient(timeout=_timeout_s()) as client:
            answer = await client.post(
                f"http://{address}{WRITE_PATH}", json=body, headers=_headers()
            )
    except httpx.ConnectError:
        raise content_writer.WriterStarting(settings.content_writer_lease_ttl_seconds) from None
    except httpx.HTTPError:
        raise content_writer.OutcomeUnknown() from None
    if answer.status_code != 200:
        raise _error(answer.status_code, answer.json().get("detail") or {})
    return [None if r is None else Refusal(r) for r in answer.json()["results"]]


async def ask_hand_over(address: str, lease: RowLease, own_address: str) -> int | None:
    """Ask the holder at `address` to hand its lease to `lease`: the token it drew, None
    when it did not answer within the TTL or no longer holds it."""
    body = {
        "name": lease.name,
        "holder": lease.holder,
        "nonce": str(lease.nonce),
        "pod_address": own_address,
    }
    try:
        async with httpx.AsyncClient(timeout=float(lease.ttl_s)) as client:
            answer = await client.post(
                f"http://{address}{HAND_OVER_PATH}", json=body, headers=_headers()
            )
    except httpx.HTTPError:
        return None
    if answer.status_code != 200:
        return None
    token = answer.json().get("token")
    return None if token is None else int(token)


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
