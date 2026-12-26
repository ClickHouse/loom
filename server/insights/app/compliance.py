"""`compliance.export`: the plan of one org's evidence pack, and the pack writer the stream
route (`compliance_routes`) runs.

The plan and the route run the same checks (`prepare`): the fleet gate, the window, the
audit key, each file's size estimate against `compliance_export_max_bytes`. The plan reads
whether an export of the org runs before its counts; the route takes the org's lease after
them. The writer streams a zip of one JSON-lines file per section, each line a row as the
caller's own read answers it, then the manifest, its signed note and the central
directory, held back until the export's audit row is written: a pack cut short or left
unaudited has no signature and no central directory, and never verifies.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import zipfile
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import IO, Any, Final, Literal

from server.auth import machines
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.core import leases
from server.core.ch import get_client, set_query_tag, stops_when_cut
from server.core.datetimes import iso_utc_ms, utc_now
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.insights.api.models_compliance import (
    ComplianceExportInput,
    ComplianceExportOutput,
    SectionEstimate,
    StreamPlan,
)
from server.insights.app import audit_signing
from server.insights.app.compliance_sections import READERS, cache_scope_for_pack, role_of
from server.insights.domain.compliance import (
    COMPLIANCE_EXPORTS_MIGRATION,
    MANIFEST_SENTENCES,
    ZIP_TIME,
    PackFile,
    PackRole,
    Window,
    check_window,
    files_of,
    readable_bytes,
)
from server.observability.metrics import record_compliance_export
from server.settings import settings

KEY_TEXT: Final = "The audit key could not be opened; no pack was exported."
HISTORY_TEXT: Final = (
    "The governance journal's audit key history could not be read, or does not list the"
    " signing key yet; no pack was exported."
)
SECTION_TEXT: Final = "The {section} section could not be read; no pack was exported."
AUDIT_TEXT: Final = "The export could not be audited; no pack was exported."
LEASE_TEXT: Final = "The export lease could not be read; no pack was exported."
RUNNING_TEXT: Final = (
    "An evidence pack of org {org} is being exported; one export per org runs at a time."
    " Try again when it ends."
)
TOO_LARGE_TEXT: Final = (
    "The pack would be about {total}, over compliance_export_max_bytes ({limit}): {parts}."
    " Narrow the window or the sections."
)
# The zip's own mode bits of every entry: a regular file its owner reads and writes.
_ENTRY_MODE: Final = 0o100600


def lease_name(org: str) -> str:
    """The lease one export of `org` holds while it runs."""
    return f"compliance.export:{org}"


@dataclass(frozen=True, slots=True)
class Plan:
    org: str
    window: Window
    sections: tuple[str, ...]  # the pack's files, in their order
    read_rows: bool
    role: PackRole
    estimates: dict[str, int]
    # The key active at prepare, which the plan answers; the manifest names the key read
    # at signing, after the files.
    key_id: str
    max_bytes: int


def _too_large(total: int, limit: int, estimates: Mapping[str, int]) -> str:
    parts = ", ".join(f"{s} {readable_bytes(n)}" for s, n in estimates.items())
    return TOO_LARGE_TEXT.format(
        total=readable_bytes(total), limit=readable_bytes(limit), parts=parts
    )


def section_unavailable(section: str) -> BackendUnavailableError:
    """The refusal of a pack whose `section` could not be read, naming it."""
    error = BackendUnavailableError(
        SECTION_TEXT.format(section=section), reason="evidence_unavailable", retry_after_s=5
    )
    error.extra["section"] = section
    return error


async def check_request(input: ComplianceExportInput, *, now: datetime) -> Window:
    """The window the pack covers, or the refusals answered before anything is read: the
    fleet gate and the window's bounds."""
    if not await machines.fleet_at(get_client(), COMPLIANCE_EXPORTS_MIGRATION):
        raise OverloadedError(
            machines.ROLLOUT_INCOMPLETE, retry_after_s=30, reason="rollout_incomplete"
        )
    return check_window(
        input.since, input.until, now=now, max_days=settings.compliance_export_max_window_days
    )


async def _estimate(section: str, org: str, window: Window) -> int:
    try:
        return await READERS[section].estimate(org, window)
    except Exception as e:  # any section that cannot be read refuses the pack
        raise section_unavailable(section) from e


async def plan_window(auth: AuthInfo | None, input: ComplianceExportInput, window: Window) -> Plan:
    """The plan of the pack over `window`: the audit key, and each file's size estimate
    against `compliance_export_max_bytes`. It caches the namespaces in scope for the rest
    of the request's context (`cache_scope_for_pack`): the route's probe and stream, run
    in that context after it, read the list the plan read."""
    try:
        kid = await audit_signing.current_kid()
    except audit_signing.AuditKeyUnavailable as e:
        text = HISTORY_TEXT if isinstance(e, audit_signing.KeyNotInHistory) else KEY_TEXT
        raise BackendUnavailableError(text, reason="evidence_unavailable", retry_after_s=5) from e
    sections = files_of(input.sections, input.read_rows)
    # The plan, then the route's probe and stream, walk one list of namespaces in scope.
    cache_scope_for_pack()
    # Each estimate is its own count over the window: run side by side, and the first
    # section that cannot be read cancels the others. Sent read-only, so a count that is
    # cancelled, by that or by a cut of the request, stops in ClickHouse too.
    try:
        with stops_when_cut():
            async with asyncio.TaskGroup() as counts:
                sizes = [counts.create_task(_estimate(s, input.org, window)) for s in sections]
    except* BackendUnavailableError as refused:
        unread = refused.exceptions[0]
        raise unread from unread.__cause__  # the section's refusal, caused by its read
    estimates = {s: size.result() for s, size in zip(sections, sizes, strict=True)}
    total, limit = sum(estimates.values()), settings.compliance_export_max_bytes
    if total > limit:
        raise ValidationError(
            _too_large(total, limit, estimates),
            reason="pack_too_large",
            sections=estimates,
            max_bytes=limit,
        )
    return Plan(input.org, window, sections, input.read_rows, role_of(auth), estimates, kid, limit)


async def prepare(auth: AuthInfo | None, input: ComplianceExportInput, *, now: datetime) -> Plan:
    """The pack's plan, or the refusal the plan and the route both answer."""
    return await plan_window(auth, input, await check_request(input, now=now))


async def _export_running(org: str) -> bool:
    """Whether an export of `org` holds its lease; a lease store that cannot answer is the
    503 the stream route answers for it."""
    try:
        return await leases.has_live_holder(lease_name(org))
    except Exception as e:  # a lease nobody could read refuses the plan, as the route
        raise BackendUnavailableError(
            LEASE_TEXT, reason="evidence_unavailable", retry_after_s=5
        ) from e


async def handle_compliance_export(input: ComplianceExportInput) -> ComplianceExportOutput:
    try:
        window = await check_request(input, now=utc_now())
        # Read before the counts, so a running export is answered without them; the route
        # takes the org's lease after its own counts instead.
        if await _export_running(input.org):
            raise PreconditionFailedError(
                RUNNING_TEXT.format(org=input.org), reason="export_running"
            )
        plan = await plan_window(current_auth(), input, window)
    except LoomServerError as e:
        result = "refused" if 400 <= e.status_code < 500 else "failed"
        record_compliance_export(result, 0, 0.0)
        raise
    return ComplianceExportOutput(
        org=plan.org,
        since=plan.window.since,
        until=plan.window.until,
        role=plan.role,
        scope_statement=MANIFEST_SENTENCES[plan.role],
        sections=[SectionEstimate(section=s, bytes=n) for s, n in plan.estimates.items()],
        estimated_bytes=sum(plan.estimates.values()),
        max_bytes=plan.max_bytes,
        key_id=plan.key_id,
        # Only the fields the caller sent: a defaulted list of sections would name ones a
        # replica of an older build, which may stream the pack, does not know.
        stream=StreamPlan(
            body={
                **input.model_dump(mode="json", exclude_unset=True),
                "until": iso_utc_ms(plan.window.until),
            }
        ),
    )


PackFailure = Literal[
    "pack_too_large", "section_failed", "lease_lost", "audit_failed", "evidence_unavailable"
]


class PackAborted(Exception):
    """The pack stopped before its central directory: no manifest, or no audit row."""

    def __init__(self, reason: PackFailure, section: str = "") -> None:
        super().__init__(reason if not section else f"{reason}: {section}")
        self.reason: PackFailure = reason
        self.section = section


class _Pipe(io.RawIOBase):
    """An unseekable sink that keeps what was written until it is taken: zipfile then
    writes each entry's sizes in a data descriptor after it."""

    def __init__(self) -> None:
        super().__init__()
        self._buf = bytearray()
        self._pos = 0
        self.dropping = False  # a discarded pack: what is written goes nowhere

    def writable(self) -> bool:
        return True

    def write(self, b: Any) -> int:
        data = bytes(b)
        if not self.dropping:
            self._buf += data
        self._pos += len(data)
        return len(data)

    def tell(self) -> int:
        return self._pos

    def take(self) -> bytes:
        out, self._buf = bytes(self._buf), bytearray()
        return out


class PackSink:
    """A zip over an unseekable in-memory pipe (ZIP64, deflate, data descriptors);
    `drain()` hands the written bytes to the response and counts them against
    `max_bytes`, which the compressed bytes sent may not pass."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.sent = 0
        self._pipe = _Pipe()
        self._zip = zipfile.ZipFile(
            self._pipe, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True
        )

    def open_file(self, name: str) -> IO[bytes]:
        """A new entry, stamped `ZIP_TIME` and mode 0600."""
        info = zipfile.ZipInfo(name, date_time=ZIP_TIME)
        info.compress_type = zipfile.ZIP_DEFLATED
        info.create_system = 3  # Unix: the mode bits below are read
        info.external_attr = _ENTRY_MODE << 16
        return self._zip.open(info, "w", force_zip64=True)

    def _take(self) -> bytes:
        """The bytes written since the last take; PackAborted when sending them would
        pass `max_bytes`."""
        out = self._pipe.take()
        if self.sent + len(out) > self.max_bytes:
            raise PackAborted("pack_too_large")
        return out

    def drain(self) -> bytes:
        """The bytes written since the last drain, counted as sent."""
        return self.count(self._take())

    def count(self, data: bytes) -> bytes:
        """`data`, taken earlier, counted as sent now."""
        self.sent += len(data)
        return data

    def finish(self, manifest: bytes, note: str) -> bytes:
        """`manifest.json`, `manifest.sig` and the central directory: the pack's last
        bytes, checked against `max_bytes` and held back, not yet counted, until the
        export's audit row names the manifest."""
        with self.open_file("manifest.json") as out:
            out.write(manifest)
        with self.open_file("manifest.sig") as out:
            out.write(note.encode())
        self._zip.close()
        return self._take()

    def discard(self) -> None:
        """Close a pack that stopped without its central directory ever being sent (a
        zip closed later, as it is collected, would write one into the pipe). Its body was
        closed first, and with it any file it held open."""
        self._pipe.dropping = True
        self._zip.close()


@dataclass
class Opened:
    """A section's read as the probe left it: its first page, and the rest to come."""

    first: list[dict[str, Any]]
    rest: AsyncGenerator[list[dict[str, Any]], None] | None = None
    closed: bool = False

    async def pages(self) -> AsyncIterator[list[dict[str, Any]]]:
        yield self.first
        if self.rest is not None:
            async for page in self.rest:
                yield page

    async def aclose(self) -> None:
        """Give back what the read still holds."""
        if self.rest is not None and not self.closed:
            self.closed = True
            await self.rest.aclose()


async def open_section(section: str, plan: Plan) -> Opened:
    """The section's first page, read before anything is streamed (empty when the window
    holds none). Read-only, so a cut of the steps before the stream stops it in ClickHouse
    too."""
    pages = READERS[section].pages(plan.org, plan.window)
    try:
        with stops_when_cut():
            first = await anext(pages)
    except StopAsyncIteration:
        return Opened([], None)
    return Opened(first, pages)


def json_line(row: Mapping[str, Any]) -> bytes:
    """One row as its file holds it: sorted keys, no spaces, UTF-8, a newline. Every reader
    yields JSON values (`model_dump(mode="json")`, JSONEachRow): any other raises."""
    return (
        json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode()


async def write_pack(
    plan: Plan,
    opened: Mapping[str, Opened],
    sink: PackSink,
    files: list[PackFile],
    *,
    request_id: str = "",
) -> AsyncGenerator[bytes, None]:
    """Each section's file in the plan's order, yielded as the sink drains; each file's
    name, sha256 and size appended to `files` once it is whole. A read that fails raises
    PackAborted("section_failed") and stops the pack."""
    for section in plan.sections:
        set_query_tag(f"compliance.pack.{section} {request_id}".strip())
        digest, size = hashlib.sha256(), 0
        with sink.open_file(f"{section}.jsonl") as out:
            pages = opened[section].pages()
            while True:
                try:
                    page = await anext(pages)
                except StopAsyncIteration:
                    break
                except Exception as e:  # a failed read stops the pack unsigned
                    raise PackAborted("section_failed", section) from e
                for row in page:
                    line = json_line(row)
                    out.write(line)
                    digest.update(line)
                    size += len(line)
                if chunk := sink.drain():
                    yield chunk
        if chunk := sink.drain():
            yield chunk
        files.append(PackFile(f"{section}.jsonl", digest.hexdigest(), size))
