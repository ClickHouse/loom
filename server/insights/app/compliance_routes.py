"""``POST /v1/compliance/pack``: the evidence pack `compliance.export` plans, streamed as a
zip. Nothing is stored but the export's row of ids, sizes and the manifest's digest, and
its governance record of the same ids and digest.

One export per org runs at a time, under the org's lease, renewed once the steps before
the stream end and while the response streams, and given back once the export's done row
is written, before the response ends. Every section is read for its first page before
the first byte is sent, so a section that cannot be read refuses the pack whole; of the
read summary only the scope is checked then, and a monthly statement of it that fails as
its file is written leaves an incomplete pack.
The manifest names the audit key read at signing, after the files. The export's
`compliance.export` governance record goes to the outbox, and the `compliance.exported`
audit row naming the manifest is written, before the manifest, its signature and the
central directory leave the server: a pack whose record or row was not written holds no
signature and never verifies.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Request
from fastapi.responses import Response, StreamingResponse
from starlette.requests import ClientDisconnect

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.core import governance_journal, leases, shielded, tenant_pool
from server.core.content_disposition import content_disposition
from server.core.datetimes import iso_utc_ms, utc_now
from server.core.errors import (
    BackendUnavailableError,
    GovernanceOutboxUnavailable,
    LoomServerError,
    PreconditionFailedError,
)
from server.core.logging_config import log_value
from server.core.request_ids import bind_request, request_id_from
from server.insights.api.models_compliance import PACK_PATH, CompliancePackBody
from server.insights.app import audit_signing
from server.insights.app import compliance as pack
from server.insights.app.admin_routes import admit_org, require_org_admin
from server.insights.domain.compliance import Manifest, PackFile, manifest_bytes, note_body
from server.insights.store import compliance as store
from server.memory.app.provenance import writer_actor
from server.memory.domain.trust import fold_principal
from server.observability import audit
from server.observability.metrics import record_compliance_export

log = logging.getLogger(__name__)

router = APIRouter()

EXPORT_LEASE_TTL_S: Final = 120.0  # not a setting: renewed every ttl/6 while streaming
# not a setting: the steps before the stream, inside the TTL; the lease is renewed after them
PREPARE_TIMEOUT_S: Final = 60.0
TIMEOUT_TEXT: Final = "The pack could not be prepared in time; no pack was exported."
LEASE_LOST_TEXT: Final = "The export lease was lost before the stream; no pack was exported."


@dataclass
class _Hold:
    """What one admitted export holds until its response ends: the org's lease, the
    sections' open reads and the export's row."""

    lease: leases.Lease
    plan: pack.Plan
    opened: dict[str, pack.Opened]
    export_id: str
    actor: str
    request_id: str
    created_at: datetime
    started: float  # time.monotonic() of the request
    sink: pack.PackSink
    files: list[PackFile] = field(default_factory=list)
    finished: bool = False

    def row(self, state: str, **values: Any) -> dict[str, Any]:
        return store.row(
            self.plan.org,
            self.export_id,
            # Case-folded, as a user erasure spells the user's principals.
            actor=fold_principal(self.actor),
            window=self.plan.window,
            sections=self.plan.sections,
            state=state,
            created_at=self.created_at,
            **values,
        )

    def subject(self) -> dict[str, Any]:
        return {
            "export_id": self.export_id,
            "since": iso_utc_ms(self.plan.window.since),
            "until": iso_utc_ms(self.plan.window.until),
            "sections": list(self.plan.sections),
        }

    async def close_reads(self) -> None:
        for opened in self.opened.values():
            try:
                await opened.aclose()
            except Exception as e:  # noqa: BLE001 — a read's cleanup never hides the outcome
                log.debug("compliance pack: a section read did not close: %s", e)

    async def fail(self, error: BaseException | None) -> None:
        """Record a pack that did not reach its end: the row `failed` with the reason, the
        `compliance.export_failed` audit row and the metric. A response that returned
        without its end (`None`, an ASGI server that cancels the body when its client
        leaves) or whose send failed is a client that left; a cancel of the request, such
        as a server shutting down, `cancelled`."""
        if isinstance(error, pack.PackAborted):
            reason: str = error.reason
        elif isinstance(error, leases.LeaseLost):
            reason = "lease_lost"
        elif isinstance(error, asyncio.CancelledError):
            reason = "cancelled"
        elif error is None or isinstance(error, ClientDisconnect | OSError):
            reason = "client_gone"
        else:
            reason = "stream_failed"
            log.error("compliance pack %s: the stream failed", self.export_id, exc_info=error)
        await self.abandon(reason)
        self.record("failed")

    async def abandon(self, reason: str) -> None:
        """The pack dropped, the reads closed, the row written `failed` with `reason`, and
        the `compliance.export_failed` audit row (`audit.emit`, which never raises)."""
        self.sink.discard()
        await self.close_reads()
        try:
            await store.insert([self.row("failed", bytes_=self.sink.sent, error=reason)])
        except Exception as e:  # noqa: BLE001 — the audit row below still records the failure
            log.warning("compliance pack %s: failed row not written: %s", self.export_id, e)
        await audit.emit(
            "compliance.export_failed",
            org=self.plan.org,
            namespace="-",
            actor=self.actor,
            subject={**self.subject(), "reason": reason, "bytes": self.sink.sent},
            request_id=self.request_id,
        )

    def record(self, result: str) -> None:
        seconds = time.monotonic() - self.started
        record_compliance_export(result, self.sink.sent, seconds)
        log.info(
            "compliance pack %s: %s, %d bytes, %.1f s",
            log_value(self.plan.org),
            result,
            self.sink.sent,
            seconds,
        )


class _PackStream(StreamingResponse):
    """A streamed pack whose lease and row are settled however the response ends: its
    `__call__` runs in the request's task, so the lease is renewed only while a response
    is being sent, and a client that leaves before the first chunk, which never starts the
    body, still releases it."""

    def __init__(self, body: AsyncGenerator[bytes, None], hold: _Hold, disposition: str) -> None:
        super().__init__(
            body,
            media_type="application/zip",
            headers={
                "Content-Disposition": disposition,
                "Cache-Control": "no-store",
                "X-Request-Id": hold.request_id,
                # The zip is compressed already: no middleware buffers it to compress again.
                "Content-Encoding": "identity",
            },
        )
        self.hold = hold
        self.pack_body = body

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        error: BaseException | None = None
        try:
            async with self.hold.lease.renewed():  # a loss cancels this task: LeaseLost
                await super().__call__(scope, receive, send)
        except BaseException as e:  # a cut stream still records its failure
            error = e
            raise
        finally:
            if not self.hold.finished:
                await shielded.to_its_end(self._settle(error), name="compliance.pack.fail")

    async def _settle(self, error: BaseException | None) -> None:
        # A body stopped at a chunk is inside a file: closed first, the file closes with
        # it, so the pack is then discarded whole.
        await self.pack_body.aclose()
        await self.hold.fail(error)


def _unsigned(e: Exception) -> pack.PackAborted:
    """The pack's end when its key does not sign: `evidence_unavailable`, which a retry
    can pass, while the journal's key history cannot be read or does not list the key yet;
    `audit_failed` for any other failure."""
    unlisted = isinstance(e, audit_signing.KeyNotInHistory)
    return pack.PackAborted("evidence_unavailable" if unlisted else "audit_failed")


async def _signing_key() -> tuple[str, tuple[tuple[str, str], ...]]:
    """The key signing now and the key history (`audit_signing`), read when the files are
    whole: a rotation during the stream then names the key that signs, and with a journal
    store a key its history does not list yet ends the pack `evidence_unavailable`."""
    try:
        kid = await audit_signing.current_kid()
        history = tuple((e.kid, e.vkey) for e in await audit_signing.history())
    except Exception as e:  # a key that does not open leaves the pack unsigned
        raise _unsigned(e) from e
    return kid, history


def _export_change(hold: _Hold, manifest_sha256: str, key_id: str) -> governance_journal.Change:
    """The export's `compliance.export` record: the manifest's digest pins every file of
    the pack. It is written before the manifest, so a pack whose record the outbox
    refused has none; a pack that fails after it keeps it, and the export row's state
    (`done` or `failed`) says whether the pack completed."""
    return governance_journal.evidence_change(
        "compliance.export",
        hold.export_id,
        org=hold.plan.org,
        filed_on="org",
        body={**hold.subject(), "manifest_sha256": manifest_sha256, "key_id": key_id},
        actor=hold.actor,
    )


async def _body(hold: _Hold) -> AsyncGenerator[bytes, None]:
    plan, sink = hold.plan, hold.sink
    files = pack.write_pack(plan, hold.opened, sink, hold.files, request_id=hold.request_id)
    async with aclosing(files):
        async for chunk in files:
            yield chunk
    kid, history = await _signing_key()
    manifest = manifest_bytes(
        Manifest(
            org=plan.org,
            window=plan.window,
            role=plan.role,
            sections=plan.sections,
            read_rows=plan.read_rows,
            files=tuple(hold.files),
            key_id=kid,
            key_history=history,
            created_at=utc_now(),
        )
    )
    msha = hashlib.sha256(manifest).hexdigest()
    try:
        note, _ = await audit_signing.sign(note_body(msha), kid=kid)
    except Exception as e:  # a key that does not sign leaves the pack unsigned
        raise _unsigned(e) from e
    try:
        await governance_journal.record(_export_change(hold, msha, kid))
    except GovernanceOutboxUnavailable as e:  # a pack the journal cannot hold never verifies
        raise pack.PackAborted("evidence_unavailable") from e
    # The manifest, its signature and the central directory leave the server only once the
    # audit row names them: a stream cut after the row over-reports, never under.
    tail = sink.finish(manifest, note)
    try:
        await audit.emit_strict(
            "compliance.exported",
            org=plan.org,
            namespace="-",
            actor=hold.actor,
            subject={
                **hold.subject(),
                "manifest_sha256": msha,
                "bytes": sink.sent + len(tail),
                "key_id": kid,
            },
            request_id=hold.request_id,
        )
    except Exception as e:  # an unaudited pack never gets its signature
        raise pack.PackAborted("audit_failed") from e
    yield sink.count(tail)
    hold.finished = True
    hold.record("ok")
    try:
        await store.insert([hold.row("done", bytes_=sink.sent, manifest_sha256=msha, key_id=kid)])
    except Exception as e:  # noqa: BLE001 — the audit row is the export's record
        log.warning("compliance pack %s: done row not written: %s", hold.export_id, e)
    # Given back before the response's last message, so a client that read the pack to its
    # end finds the org free for its next export; the stream's own release is then a no-op.
    await hold.lease.release()


async def _take(org: str) -> leases.Lease:
    try:
        lease = await leases.take(pack.lease_name(org), ttl_s=EXPORT_LEASE_TTL_S, raise_busy=True)
    except leases.LeaseBusy as e:
        raise PreconditionFailedError(
            pack.RUNNING_TEXT.format(org=org), reason="export_running"
        ) from e
    except leases.LeaseUnavailable as e:
        raise BackendUnavailableError(
            pack.LEASE_TEXT, reason="evidence_unavailable", retry_after_s=5
        ) from e
    assert lease is not None  # raise_busy: a busy lease raised
    return lease


async def _open(
    plan: pack.Plan,
    lease: leases.Lease,
    request_id: str,
    started: float,
    deadline: asyncio.Timeout,
) -> _Hold:
    """Steps after the lease: the org's abandoned exports failed, every section's first
    page read, the export's row and its `compliance.export` audit row written, and the
    lease renewed. Once the row says `running`, whatever stops the steps writes it `failed`
    with the `compliance.export_failed` audit row before it is raised: a refusal with its
    reason, a cancel with `prepare_timeout` when `deadline` sent it, else `cancelled`."""
    await store.fail_running(plan.org, reason="abandoned")
    opened: dict[str, pack.Opened] = {}
    try:
        for section in plan.sections:
            try:
                opened[section] = await pack.open_section(section, plan)
            except Exception as e:  # any section that cannot be read refuses the pack
                raise pack.section_unavailable(section) from e
        hold = _Hold(
            lease=lease,
            plan=plan,
            opened=opened,
            export_id=str(uuid.uuid4()),
            actor=writer_actor(),
            request_id=request_id,
            created_at=utc_now(),
            started=started,
            sink=pack.PackSink(plan.max_bytes),
        )
        await store.insert([hold.row("running")])
    except BaseException:
        for read in opened.values():
            await read.aclose()
        raise

    async def abandon(reason: str) -> None:
        await shielded.to_its_end(hold.abandon(reason), name="compliance.pack.abandon")

    async def step[T](awaited: Awaitable[T]) -> T:
        """`awaited`; a cancel writes the export `failed` before it is raised."""
        try:
            return await awaited
        except asyncio.CancelledError:
            await abandon("prepare_timeout" if deadline.expired() else "cancelled")
            raise

    try:
        await step(
            audit.emit_strict(
                "compliance.export",
                org=plan.org,
                namespace="-",
                actor=hold.actor,
                subject={**hold.subject(), "read_rows": plan.read_rows, "role": plan.role},
                request_id=request_id,
            )
        )
    except Exception as e:  # an export that cannot be audited is refused
        await abandon("audit_failed")
        raise BackendUnavailableError(
            pack.AUDIT_TEXT, reason="evidence_unavailable", retry_after_s=5
        ) from e
    # The steps since the take ran on the lease's first half-TTL: renewed here, the
    # stream's renewal starts from a whole one.
    try:
        ours = await step(lease.renew())
    except Exception as e:  # noqa: BLE001 — a lease nobody could confirm is not held
        log.warning("compliance pack %s: lease not renewed: %s", hold.export_id, e)
        ours = False
    if not ours:
        await abandon("lease_lost")
        raise BackendUnavailableError(
            LEASE_LOST_TEXT, reason="evidence_unavailable", retry_after_s=5
        )
    return hold


def _disposition(plan: pack.Plan) -> str:
    since, until = plan.window.since, plan.window.until
    return content_disposition(
        "attachment", f"evidence-{plan.org}-{since:%Y%m%d}-{until:%Y%m%d}.zip"
    )


@router.post(PACK_PATH)
async def compliance_pack(
    request: Request,
    input: CompliancePackBody,
    info: Annotated[AuthInfo | None, Depends(require_org_admin)],
) -> Response:
    """Stream one org's evidence pack, the zip `compliance.export` plans: an org admin of
    the org, or a platform admin. The body is the plan's `stream.body`."""
    started = time.monotonic()
    request_id = request_id_from(request.headers.get("X-Request-Id"))
    await admit_org(info, input.org, "export the evidence pack of")
    # The pack works for one org and holds no tenant slot: its ClickHouse and Postgres
    # units, the month streams of its body among them, count against that org.
    tenant_pool.set_key(input.org)
    set_current_auth(info)
    bind_request("compliance.pack", request_id)
    try:
        async with asyncio.timeout(PREPARE_TIMEOUT_S) as deadline:
            plan = await pack.prepare(info, input, now=utc_now())
            disposition = _disposition(plan)
            lease = await _take(input.org)
            try:
                hold = await _open(plan, lease, request_id, started, deadline)
            except BaseException:
                await lease.release()
                raise
    except TimeoutError as e:
        record_compliance_export("failed", 0, time.monotonic() - started)
        raise BackendUnavailableError(
            TIMEOUT_TEXT, reason="evidence_unavailable", retry_after_s=5
        ) from e
    except LoomServerError as e:
        result = "refused" if 400 <= e.status_code < 500 else "failed"
        record_compliance_export(result, 0, time.monotonic() - started)
        raise
    return _PackStream(_body(hold), hold, disposition)


def attach(app: Any) -> None:
    app.include_router(router)
