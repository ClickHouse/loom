"""Evidence packs built in-process for the unit tests: a plan over fake section pages, run
through the stream route's own body (`compliance_routes._body`) with the audit row and the
export row captured instead of written."""

from __future__ import annotations

import struct
import zlib
from collections.abc import AsyncIterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.insights.app import compliance as pack
from server.insights.app import compliance_routes as routes
from server.insights.domain.compliance import PackRole, Window

SINCE = datetime(2026, 1, 1, tzinfo=UTC)
UNTIL = datetime(2026, 2, 1, tzinfo=UTC)
Pages = Mapping[str, Sequence[list[dict[str, Any]]]]


def plan_of(
    sections: Sequence[str],
    *,
    org: str = "acme",
    role: PackRole = "org_admin",
    read_rows: bool = False,
    max_bytes: int = 1 << 30,
) -> pack.Plan:
    return pack.Plan(
        org,
        Window(SINCE, UNTIL),
        tuple(sections),
        read_rows,
        role,
        {s: 0 for s in sections},
        "ak-test0",
        max_bytes,
    )


async def _rest(pages: Sequence[list[dict[str, Any]]]) -> AsyncIterator[list[dict[str, Any]]]:
    for page in pages:
        if isinstance(page, Exception):
            raise page
        yield page


def opened_of(pages: Pages) -> dict[str, pack.Opened]:
    """Each section's pages as the probe leaves them: the first read, the rest to come. A
    page that is an exception raises when it is reached."""
    return {s: pack.Opened(list(p[0]) if p else [], _rest(list(p[1:]))) for s, p in pages.items()}


class Captured:
    def __init__(self) -> None:
        self.audit: list[tuple[str, dict[str, Any]]] = []
        self.rows: list[dict[str, Any]] = []


def capture(monkeypatch: pytest.MonkeyPatch, *, audit_fails: bool = False) -> Captured:
    """The audit rows and export rows the route writes, kept here."""
    got = Captured()

    async def emit_strict(event_type: str, **kw: Any) -> str:
        if audit_fails:
            raise RuntimeError("audit store down")
        got.audit.append((event_type, kw["subject"]))
        return "h"

    async def emit(event_type: str, **kw: Any) -> str:
        got.audit.append((event_type, kw["subject"]))
        return "h"

    async def insert(rows: Sequence[dict[str, Any]], *, ch: Any = None) -> None:
        got.rows.extend(rows)

    monkeypatch.setattr(routes.audit, "emit_strict", emit_strict)
    monkeypatch.setattr(routes.audit, "emit", emit)
    monkeypatch.setattr(routes.store, "insert", insert)
    return got


class BodyLease:
    """The org's lease as the body sees it: given back once the done row is written."""

    released = False

    async def release(self) -> None:
        self.released = True


def hold_of(plan: pack.Plan, pages: Pages) -> routes._Hold:
    return routes._Hold(
        lease=BodyLease(),  # type: ignore[arg-type]  # the body only releases it
        plan=plan,
        opened=opened_of(pages),
        export_id="e-1",
        actor="human:ana@example.com",
        request_id="r-1",
        created_at=SINCE,
        started=0.0,
        sink=pack.PackSink(plan.max_bytes),
    )


async def stream(hold: routes._Hold) -> tuple[bytes, BaseException | None]:
    """The bytes the route's body yields, and the error that stopped it (None at its end)."""
    out = bytearray()
    try:
        async for chunk in routes._body(hold):
            out += chunk
    except Exception as e:  # noqa: BLE001 — the caller asserts on the error
        hold.sink.discard()  # as the route's failure path does
        return bytes(out), e
    return bytes(out), None


async def pack_bytes(plan: pack.Plan, pages: Pages) -> bytes:
    """A whole pack of `pages`; raises when the body stopped."""
    data, error = await stream(hold_of(plan, pages))
    if error is not None:
        raise error
    return data


def local_entries(data: bytes) -> dict[str, bytes]:
    """Each whole entry a pack's local headers hold, read in order with no central
    directory, as a zip repair tool rebuilds one: its name and its bytes. Every entry is
    deflated with a ZIP64 data descriptor after it."""
    entries: dict[str, bytes] = {}
    at = 0
    while data.startswith(b"PK\x03\x04", at):
        name_len, extra_len = struct.unpack_from("<HH", data, at + 26)
        name = data[at + 30 : at + 30 + name_len].decode()
        at += 30 + name_len + extra_len
        inflate = zlib.decompressobj(-zlib.MAX_WBITS)
        body = inflate.decompress(data[at:])
        if not inflate.eof:
            break  # cut inside the entry
        entries[name] = body
        # The data descriptor: its signature, the CRC-32 and both sizes in 8 bytes each.
        at = len(data) - len(inflate.unused_data) + 24
    return entries
