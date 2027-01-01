"""A scripted S3-compatible store for the tests of the object reader. It is the reader's
transport and its resolver, so no test sends a request: it answers each signed GET from
the objects it holds, and keeps every request."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from loom_source_worker.sync_types import OriginalRow

ENDPOINT = "https://objects.example.com"
# The address the endpoint's name resolves to: a public one that no test connects to.
PIN = ipaddress.IPv6Address("2600::30")
KEY_ID = "AKIDEXAMPLEACME"
SECRET = "acme-secret/acme+secret"
# How far a stalled GET moves the running loop's clock before the store answers it: past
# any deadline a test gives a read.
STALL_S = 86_400


def credential(path: Path, **keys: Any) -> Path:
    """Write a credential file an operator mounts: the fake's key and `keys` over it."""
    fresh = path.with_suffix(".next")
    fresh.write_text(json.dumps({"access_key_id": KEY_ID, "secret_access_key": SECRET, **keys}))
    fresh.chmod(0o400)
    fresh.replace(path)
    return path


def objects_block(key_file: Path, **keys: Any) -> dict[str, Any]:
    """A profile's `objects` block over this store: `team-recordings` under `calls/` and
    `talks/`, and `keys` over the rest."""
    return {
        "endpoint": ENDPOINT,
        "region": "region-1",
        "buckets": [{"bucket": "team-recordings", "prefixes": ["calls/", "talks/"]}],
        "credential_file": str(key_file),
        **keys,
    }


def original(key: str, data: bytes, *, bucket: str = "team-recordings", **keys: Any) -> OriginalRow:
    """The row of an object holding `data`, as a row states it."""
    return OriginalRow(
        bucket=bucket,
        key=key,
        filename=key.rsplit("/", 1)[-1],
        media_type=keys.pop("media_type", "audio/mp4"),
        size_bytes=keys.pop("size_bytes", len(data)),
        content_sha256=keys.pop("content_sha256", hashlib.sha256(data).hexdigest()),
        **keys,
    )


def _ahead(loop: asyncio.AbstractEventLoop, seconds: float) -> None:
    """Move `loop`'s clock `seconds` ahead, as if it had waited them: each timer due by
    then fires at the loop's next turn. The loop keeps the moved clock until it closes, so
    only a loop of the test's own, such as one `asyncio.run` makes, may be moved."""
    clock = loop.time
    loop.time = lambda: clock() + seconds  # type: ignore[method-assign]


class _Body(httpx.AsyncByteStream):
    """A body sent `chunk` bytes at a time, counting what was read of it."""

    def __init__(self, data: bytes, chunk: int, store: Bucket) -> None:
        self._data, self._chunk, self._store = data, chunk, store

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for start in range(0, len(self._data), self._chunk):
            piece = self._data[start : start + self._chunk]
            self._store.read += len(piece)
            yield piece


class Bucket(httpx.AsyncBaseTransport):
    """The store: its objects by bucket and key, the answers it sends in their place,
    and every request and resolution."""

    def __init__(self, *, virtual: bool = False) -> None:
        self.virtual = virtual
        self.objects: dict[tuple[str, str], bytes] = {}
        # An answer sent in place of an object's, by bucket and key.
        self.instead: dict[tuple[str, str], httpx.Response] = {}
        # A `Content-Length` sent in place of the body's own, by bucket and key.
        self.lengths: dict[tuple[str, str], str] = {}
        # The objects whose GET is answered only STALL_S later on the loop's clock, by
        # bucket and key, and the seconds every GET waits before it is answered, a round
        # trip to the store.
        self.stalled: set[tuple[str, str]] = set()
        self.round_trip_s = 0.0
        # The bytes one chunk of a body holds, and the bytes of bodies that were read.
        self.chunk = 64 * 1024
        self.read = 0
        self.address: ipaddress.IPv4Address | ipaddress.IPv6Address = PIN
        self.requests: list[httpx.Request] = []
        self.resolved: list[str] = []

    def put(self, key: str, data: bytes, *, bucket: str = "team-recordings") -> OriginalRow:
        """Hold `data` at `key` and answer the row that names it."""
        self.objects[bucket, key] = data
        return original(key, data, bucket=bucket)

    async def resolve(self, host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
        self.resolved.append(host)
        return self.address

    def _named(self, request: httpx.Request) -> tuple[str, str]:
        path = unquote(request.url.raw_path.decode("ascii"))
        if self.virtual:
            host = request.headers["host"]
            return host.partition(".")[0], path.removeprefix("/")
        bucket, _, key = path.removeprefix("/").partition("/")
        return bucket, key

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=")
        named = self._named(request)
        if named in self.stalled:
            # The clock moves at once, so a deadline before then passes however fast the
            # runner is; a GET no deadline cuts is answered a minute later.
            _ahead(asyncio.get_running_loop(), STALL_S)
            await asyncio.sleep(60)
        if self.round_trip_s:
            await asyncio.sleep(self.round_trip_s)
        if named in self.instead:
            return self.instead[named]
        data = self.objects.get(named)
        if data is None:
            return httpx.Response(404, content=b"<Error><Code>NoSuchKey</Code></Error>")
        length = self.lengths.get(named, str(len(data)))
        return httpx.Response(
            200, headers={"content-length": length}, stream=_Body(data, self.chunk, self)
        )
