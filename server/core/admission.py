"""Process admission: how many requests, held calls and request-body bytes one server
process takes at once, in five pools that `server.transport.body_limit` applies to every
request. What each pool counts and how a refusal answers:
docs/architecture/failure-and-recovery.md#process-admission.
"""

from __future__ import annotations

import contextvars
import json
import random
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from server.core.errors import LoomServerError
from server.settings import settings

MIB = 1024 * 1024
# A parsed JSON body holds the cached wire bytes, the Python objects and the validated
# model at once. Measured with tracemalloc (tests/unit/test_admission.py): about 6x the wire
# for 200-byte values and over 100x for a list of empty models, which cost up to about 270
# bytes per JSON value beyond 3x the wire.
JSON_BYTE_FACTOR = 3  # not a setting: measured
JSON_VALUE_BYTES = 320  # not a setting: measured
# An upload's peak memory over its size against a ClickHouse server, measured on the
# process's resident high-water mark (tests/integration/test_upload_peak_memory.py): the
# bytes read and the copy that holds them, then the ClickHouse client's block and its
# compressed copy beside them, about 4.0x. 5 leaves a quarter of headroom for a different
# client block size or allocator.
UPLOAD_PEAK_FACTOR = 5  # not a setting: measured
# On chDB the engine runs in the server's own process, so its copy of the block and its
# part writes are this process's memory too; the same test pins it on chDB.
CHDB_UPLOAD_PEAK_FACTOR = 5  # not a setting: measured
# A body with no Content-Length reserves as it arrives, a step at a time.
STEP_BYTES = MIB

# The routes whose answer streams for as long as the caller holds it.
STREAM_PATHS = frozenset(
    {"/v1/task/watch", "/v1/assistant/chat/completions", "/v1/knowledge.download"}
)
UPLOAD_PATH = "/v1/knowledge.upload"

REQUESTS = "requests"
HELD = "held"
BODY_BYTES = "body_bytes"
UPLOAD_BYTES = "upload_bytes"
UPLOADS = "uploads"
TOO_LARGE = "too_large"
POOLS = (REQUESTS, HELD, BODY_BYTES, UPLOAD_BYTES, UPLOADS)
REASONS = (*POOLS, TOO_LARGE)

_IN_USE: dict[str, int] = dict.fromkeys(POOLS, 0)
_REFUSED: dict[str, int] = dict.fromkeys(REASONS, 0)


class ServerBusyError(LoomServerError):
    """429 — this server process is at one of its in-flight limits (requests, held
    calls, body bytes, upload bytes or uploads, named in `reason`). Nothing ran: resend
    after `retry_after_s`, which every SDK does as for any 429."""

    code = "SERVER_BUSY"
    status_code = 429

    def __init__(self, reason: str) -> None:
        super().__init__(
            f"this server is at its limit of in-flight {reason.replace('_', ' ')}; retry shortly",
            reason=reason,
            # Jittered, so callers refused together do not all come back together.
            retry_after_s=random.randint(1, 3),
        )


class PayloadTooLargeError(LoomServerError):
    """413 — the request body needs more memory than this server process admits for all
    bodies at once (`limit_bytes`); no retry would admit it. Send it in parts."""

    code = "PAYLOAD_TOO_LARGE"
    status_code = 413

    def __init__(self, needed: int, limit: int) -> None:
        super().__init__(
            f"the request body needs {needed} bytes in memory once parsed, over this "
            f"server's limit of {limit}; send it in parts",
            limit_bytes=limit,
        )


def limit(pool: str) -> int:
    """The size of `pool` in this process; 0 is no limit."""
    if pool == REQUESTS:
        return settings.max_in_flight_requests
    if pool == HELD:
        return settings.max_in_flight_held
    if pool == BODY_BYTES:
        return settings.max_in_flight_body_bytes
    if pool == UPLOADS:
        return settings.max_in_flight_uploads
    return settings.max_in_flight_upload_bytes or upload_factor() * (
        settings.knowledge_upload_max_bytes
    )


def upload_factor() -> int:
    """An upload's peak memory over its size on this deployment's storage."""
    return CHDB_UPLOAD_PEAK_FACTOR if settings.storage == "chdb" else UPLOAD_PEAK_FACTOR


def _room(pool: str, n: int) -> bool:
    size = limit(pool)
    return size <= 0 or _IN_USE[pool] + n <= size


def _refuse(reason: str) -> ServerBusyError:
    _REFUSED[reason] += 1
    return ServerBusyError(reason)


def _take(pool: str, n: int) -> None:
    if not _room(pool, n):
        raise _refuse(pool)
    _IN_USE[pool] += n


def reading() -> dict[str, dict[str, int]]:
    """What each pool holds now and how many requests each refused since the start."""
    return {"in_use": dict(_IN_USE), "refused_total": dict(_REFUSED)}


class Admission:
    """One request's share of the pools, given back by `release`."""

    def __init__(self, *, upload: bool = False, nested: bool = False) -> None:
        self.upload = upload
        # Inside an admitted request: takes nothing, refuses nothing.
        self.nested = nested
        self.slot = ""  # REQUESTS, HELD or none
        self.reserved = 0
        self.counted_upload = False

    def take(self, slot: str) -> None:
        """A request or held slot; ServerBusyError when the pool is full."""
        if self.nested:
            return
        _take(slot, 1)
        self.slot = slot

    def hold(self) -> bool:
        """Move a request slot to the held pool when it has room; when it has none the
        call keeps its request slot. True when it moved."""
        if self.slot != REQUESTS or not _room(HELD, 1):
            return False
        _IN_USE[HELD] += 1
        _IN_USE[REQUESTS] -= 1
        self.slot = HELD
        return True

    def unhold(self) -> None:
        """Move a held slot back to the request pool when it has room; when it has none
        the call keeps its held slot."""
        if self.slot != HELD or not _room(REQUESTS, 1):
            return
        _IN_USE[REQUESTS] += 1
        _IN_USE[HELD] -= 1
        self.slot = REQUESTS

    def release_slot(self) -> None:
        if self.slot:
            _IN_USE[self.slot] -= 1
            self.slot = ""

    def reserve(self, total: int) -> None:
        """Hold `total` bytes of the request's pool in all: 413 PAYLOAD_TOO_LARGE when
        that is more than the whole pool, ServerBusyError when the pool cannot take it
        now. It only grows the reservation; `settle` sets it once the size is known."""
        if self.nested or total <= self.reserved:
            return
        pool = self._byte_pool()
        size = limit(pool)
        if size > 0 and total > size:
            _REFUSED[TOO_LARGE] += 1
            raise PayloadTooLargeError(total, size)
        if self.upload and not self.counted_upload:
            _take(UPLOADS, 1)
            self.counted_upload = True
        _take(pool, total - self.reserved)
        self.reserved = total

    def settle(self, total: int) -> None:
        """Hold exactly `total` bytes, once the body's size is known: gives back what a
        reservation in steps took beyond it."""
        if self.nested:
            return
        if total > self.reserved:
            self.reserve(total)
            return
        _IN_USE[self._byte_pool()] -= self.reserved - total
        self.reserved = total

    def _byte_pool(self) -> str:
        return UPLOAD_BYTES if self.upload else BODY_BYTES

    def release(self) -> None:
        self.release_slot()
        if self.reserved:
            _IN_USE[self._byte_pool()] -= self.reserved
            self.reserved = 0
        if self.counted_upload:
            _IN_USE[UPLOADS] -= 1
            self.counted_upload = False


_CURRENT: contextvars.ContextVar[Admission | None] = contextvars.ContextVar(
    "loom_admission", default=None
)


def current() -> Admission | None:
    return _CURRENT.get()


@contextmanager
def admitted(admission: Admission) -> Iterator[Admission]:
    """`admission` as the running request's for the block, released however it ends."""
    token = _CURRENT.set(admission)
    try:
        yield admission
    finally:
        _CURRENT.reset(token)
        admission.release()


def json_reservation(body: bytes) -> int:
    """The memory a JSON body holds once parsed and validated, at most. Each value or key
    follows a `,`, `[`, `{` or `:`; bytes inside strings only raise the count."""
    values = body.count(b",") + body.count(b"[") + body.count(b"{") + body.count(b":") + 1
    return JSON_BYTE_FACTOR * len(body) + JSON_VALUE_BYTES * values


def reserve_json(body: bytes) -> None:
    """Reserve a read JSON body's parsed size before it is parsed (`Admission.reserve`)."""
    running = current()
    if running is not None:
        running.reserve(json_reservation(body))


def parse_json(body: bytes) -> Any:
    """`json.loads`, with a body nested too deeply to parse refused as not JSON."""
    try:
        return json.loads(body)
    except RecursionError as e:
        raise ValueError("the body nests too deeply to parse") from e


async def json_body(request: Any) -> Any:
    """`await request.json()`, with the parsed size reserved first. Raises ValueError
    for a body that is not JSON."""
    body = await request.body()
    reserve_json(body)
    return parse_json(body)


def hold_long_poll(op: Any, payload: Any) -> None:
    """Move a validated long-poll (an op whose input waits `wait_seconds` above 0) to the
    held pool."""
    running = current()
    if (
        running is not None
        and "wait_seconds" in op.input_model.model_fields
        and getattr(payload, "wait_seconds", 0) > 0
    ):
        running.hold()


@contextmanager
def entry() -> Iterator[None]:
    """One JSON-RPC entry of a `POST /mcp`: a request slot for its own run, given back
    when it ends (ServerBusyError when the pool is full). Each entry starts with none, so
    a long-poll that moved to the held pool moves only itself."""
    running = current()
    if running is None or running.nested:
        yield
        return
    running.take(REQUESTS)
    try:
        yield
    finally:
        running.release_slot()
