"""``POST /v1/knowledge.upload``: a file's raw bytes, verified and stored, and
the scoped `upload_id` that `knowledge.ingest` names.

The body is the file itself (no JSON, no base64), read in chunks up to
`knowledge_upload_max_bytes`; a larger body is refused before anything is
stored. When the caller sends `sha256`, the bytes must hash to it. The format
comes from the file name and media type (`format_of`), never from reading the
bytes: a legacy Office name is refused here, and content that is another format
than its name is refused by the extractor when the job runs (`format_mismatch`).
The original is stored as any other (`loom.document_blobs`, or the bucket) and
the upload row holds it from the originals sweep until it expires.

The route bounds its own body (the request-body cap passes it through) and is
admitted as an op is: once the token is verified it draws `knowledge.add`'s org and
credential buckets and holds one of the org's in-flight slots until it has stored the
file; after authorization it draws the namespace's bucket, then leaves the audit row and
registers the namespace as `knowledge.ingest`'s transport would (`maybe_autoregister`).

A source worker uploads an original under its turn's claim: `source` names the source and
the `X-Loom-Source-Claim` header carries the claim, never the query, which an access log
records. The claim must be the caller's current turn of the source (409 CLAIM_LOST, as
the turn ops answer, whatever the reason), every live process must take originals (503
`rollout_incomplete`), and the body is bounded by
knowledge_source_worker_max_original_bytes. The file is stored where the source's copies
live (`worker_originals.original_home`: a mirrored source's mirror, whose name the answer
never shows), by an upload row written as the sync's, and only while the turn still holds
its lease. Its row names the file `original` and the suffix its format was read from
(`original.pdf`), or `original` alone, the name the worker sends in the query too: the
object's own name goes only in the put's `filename`. A source worker's put in the same
place that names its `upload_id`, which is answered to the uploader alone, reads it
(`knowledge.source.worker.put`).
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any, NamedTuple

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from server.auth import agents, machines, reach
from server.auth.authz import check_acted_for, check_authorized
from server.auth.bearer import missing_bearer, verify_request_bearer
from server.auth.context import set_current_auth
from server.auth.gateway import effective_auth, personal_namespace
from server.auth.single_user import bind_http_peer
from server.core import ratelimit, request_work, tenant_slots
from server.core.document_formats import (
    TRANSCRIPT_JSON_SUFFIX,
    extension_of,
    format_of,
    names_of,
)
from server.core.naming import WILDCARD_REFUSED
from server.core.principals import subject_in
from server.identity.app.namespace_autoregister import NewNameRefused, maybe_autoregister
from server.identity.app.restricted_access import note_platform_access, note_restricted_access
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, normalize_name
from server.knowledge.domain.worker_originals import CLAIM_HEADER, WORKER_ORIGINALS_MIGRATION
from server.observability import budget
from server.operations.base import Role
from server.settings import settings

upload_router = APIRouter()

# not a setting: the digits of the largest size a signed 64-bit count holds: a declared
# size of more is past any limit
_CONTENT_LENGTH_DIGITS = 19


def _refuse(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


async def _read_body(request: Request, limit: int) -> bytes:
    """The request body, refused with 413 as soon as it passes `limit` or declares a
    size past it, and with 400 when it ends before the `Content-Length` it declared."""
    header = request.headers.get("content-length") or ""
    # `str.isdigit` passes digits `int` refuses and sets no length.
    digits = header.isascii() and header.isdigit()
    if digits and len(header) > _CONTENT_LENGTH_DIGITS:
        raise _refuse(413, "PAYLOAD_TOO_LARGE", f"the file is over {limit} bytes")
    declared = int(header) if digits else None
    if declared is not None and declared > limit:
        raise _refuse(413, "PAYLOAD_TOO_LARGE", f"the file is over {limit} bytes")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            raise _refuse(413, "PAYLOAD_TOO_LARGE", f"the file is over {limit} bytes")
    if declared is not None and len(body) != declared:
        raise _refuse(400, "VALIDATION_FAILED", "the body ended before its Content-Length")
    # One copy: the ClickHouse client writes only `bytes` into a String column.
    # The org's in-flight slot bounds how many uploads hold one at a time.
    return bytes(body)


def _bucket_org(auth: Any, org: str) -> str:
    """The org a call draws its limits from: the verified token's, else the
    request's (a wildcard-org service account), as for an op."""
    token_org = getattr(auth, "org", None)
    return str(token_org) if token_org and token_org != "*" else org


def _class(auth: Any) -> str:
    """The upload's traffic class: its token's claim (an upload has no JSON body to hint
    one)."""
    return str(getattr(auth, "traffic_class", "") or "")


def _admit(auth: Any, org: str, namespace: str) -> None:
    """`knowledge.add`'s namespace bucket, as the transports draw it for an op; the org's
    too for a wildcard-org token, whose early charge could not draw it."""
    ratelimit.admit_route(
        "knowledge.add",
        namespace,
        org=_bucket_org(auth, org),
        actor=subject_in(auth, org) if auth is not None else None,
        label="knowledge.upload",
        traffic_class=_class(auth),
        org_tier=not ratelimit.org_charged(),
    )


def _bind_reach(slots: ExitStack, auth: Any, org: str) -> None:
    """Bind, for the rest of the upload, whom its rows name (`writer_actor` reads the
    reach's org) and the request's work, where the gate keeps a platform grant's
    admission."""
    slots.enter_context(reach.bound(reach.for_token(auth, org)))
    request_work.ensure()


async def _note_access(auth: Any, org: str, namespace: str) -> None:
    """The audit rows an admitted op leaves: a restricted namespace's, and one for each
    namespace a platform grant admitted the caller on."""
    await note_restricted_access(
        auth, op="knowledge.upload", org=org, namespace=namespace, transport="http"
    )
    await note_platform_access(auth, op="knowledge.upload", transport="http")


@upload_router.post("/v1/knowledge.upload")
async def knowledge_upload(
    request: Request,
    org: str,
    namespace: str,
    filename: str,
    content_type: str = "",
    sha256: str = "",
    source: str = "",
) -> Any:
    """Store one file for `knowledge.ingest`, or with `source` and the claim header a source
    worker's original for its put. Auth: bearer + WRITER on (org, namespace), as the ops
    check it; an admitted upload to a restricted namespace leaves the audit row an op
    leaves. Answers the upload's id, sha256, size, detected format and expiry."""
    # The header sent, even empty, makes a claim upload, as the body's admission reads it
    # (`body_limit`): an empty claim is proved, and lost, like any other.
    claim = request.headers.get(CLAIM_HEADER)
    if bool(source) != (claim is not None):
        raise _refuse(400, "VALIDATION_FAILED", f"source and the {CLAIM_HEADER} header go together")
    if claim is not None and request.headers.get("X-Loom-On-Behalf-Of"):
        raise _refuse(400, "VALIDATION_FAILED", "an upload under a claim acts for no one")
    auth = await verify_request_bearer(request, acts_for_end_users=True, serves_delegation=True)
    if auth is None and settings.auth_actually_required():
        raise missing_bearer()
    name = filename.strip().replace("\\", "/").rsplit("/", 1)[-1]
    if not name:
        raise _refuse(400, "VALIDATION_FAILED", "filename is required")
    # Named from the file name and media type, never by reading the bytes: the
    # server parses no original. One whose content is another format is refused
    # by the extractor at ingest (`format_mismatch`).
    try:
        fmt = format_of(name, content_type)
    except ValueError as e:
        raise _refuse(415, "UNSUPPORTED_FILE", str(e)) from e
    charge = ratelimit.charge_route(
        "knowledge.add", auth, traffic_class=_class(auth), bot=agents.bot_of(auth)
    )
    with ExitStack() as slots:
        slots.enter_context(ratelimit.charged(charge))
        token_org = ratelimit.caller_org(auth)
        if token_org:
            slots.enter_context(tenant_slots.hold(token_org))
        try:
            if auth is not None:
                auth = effective_auth(auth, request.headers.get("X-Loom-On-Behalf-Of") or "")
            set_current_auth(auth)  # the upload's author, as an op's transport binds it
            # And its peer, so a single user's upload and `knowledge.ingest` from this
            # machine name the same actor (`document_rules.review_actor`).
            bind_http_peer(request.client.host if request.client else "")
            namespace = personal_namespace(auth, org, namespace)
            await check_acted_for(auth, org)  # what the op gate checks before it authorizes
            _bind_reach(slots, auth, org)
            await check_authorized(auth, Role.WRITER, org=org, namespace=namespace)
        except ValueError as e:
            raise _refuse(400, "VALIDATION_FAILED", str(e)) from e
        except PermissionError as e:
            raise _refuse(403, "AUTH_INSUFFICIENT", str(e)) from e
        if namespace == "*":
            raise _refuse(422, "VALIDATION_FAILED", WILDCARD_REFUSED)
        claimed = await _claimed(org, namespace, source, claim) if claim is not None else None
        if not token_org:
            # A wildcard-org token's slot is the org it is authorized in.
            slots.enter_context(tenant_slots.hold(org))
        _admit(auth, org, namespace)
        await budget.admit_bot_of(auth, _bucket_org(auth, org))  # its daily cost, as an op's
        await _note_access(auth, org, namespace)
        # Register before the upload's own rows can make a fresh name read as in use.
        from server.knowledge.api.ops_knowledge import knowledge_ingest

        try:
            await maybe_autoregister(knowledge_ingest, org=org, namespace=namespace, auth=auth)
        except NewNameRefused as e:
            raise _refuse(422, e.code, e.message) from e
        ratelimit.keep_charge()
        return await _store(request, org, namespace, name, fmt, content_type, sha256, claimed)


class _Claimed(NamedTuple):
    """A claim upload's proved turn: where its file is stored, and the guard its storage
    writes run in (the turn proved again, after the body arrived)."""

    home: str
    guard: Callable[[], contextlib.AbstractAsyncContextManager[None]]


async def _claimed(org: str, namespace: str, source: str, claim: str) -> _Claimed:
    """The caller's current turn of `source` in `namespace` (CLAIM_LOST for any other
    caller, claim or source, alike), once every live process takes originals (503
    `rollout_incomplete`)."""
    from server.knowledge.app import source_worker_turns, worker_originals

    turn = await source_worker_turns.current(org, namespace, normalize_name(source), claim)
    await machines.require_fleet_cached(WORKER_ORIGINALS_MIGRATION)
    home = await worker_originals.original_home(turn)
    return _Claimed(home, functools.partial(source_worker_turns.commit_guard, turn))


async def _store(
    request: Request,
    org: str,
    namespace: str,
    name: str,
    fmt: str,
    content_type: str,
    sha256: str,
    claimed: _Claimed | None = None,
) -> JSONResponse:
    """Read, check and store the file; answers the upload, naming the request's namespace.
    A claim upload (`claimed`) is bounded by knowledge_source_worker_max_original_bytes,
    stored where the turn's copies live, written as the sync's under a name that holds
    its format alone (`_format_name`), and stored only once the turn is proved again after
    the body arrived."""
    from server.core import pg
    from server.knowledge.app import document_rules
    from server.knowledge.app.writes import authorship_of
    from server.knowledge.store import blobs, ingestions, pg_uploads

    limit = settings.knowledge_upload_max_bytes
    if claimed is not None:
        limit = settings.knowledge_source_worker_max_original_bytes
    data = await _read_body(request, limit)
    if not data:
        raise _refuse(400, "VALIDATION_FAILED", "the file is empty")
    digest = hashlib.sha256(data).hexdigest()
    if sha256 and sha256.lower() != digest:
        raise _refuse(422, "CHECKSUM_MISMATCH", "the bytes do not hash to the sha256 sent")
    if claimed is not None:
        # A service account names no end user: the row is the sync's, as the copy is.
        author = authorship_of(
            agent="", session_id="", source_class="imported", actor=SYNC_WORKER_ACTOR
        )
        name = _format_name(name, fmt)
    else:
        author = authorship_of(
            agent="", session_id="", source_class=None, actor=document_rules.review_actor()
        )
    home = claimed.home if claimed is not None else namespace
    row = ingestions.upload_row(
        org=org,
        namespace=home,
        sha256=digest,
        size=len(data),
        filename=name,
        content_type=content_type.strip(),
        fmt=fmt,
        author=author,
        ttl_s=settings.knowledge_upload_ttl_seconds,
    )
    # Refused before the bytes are stored, so a refused upload writes nothing.
    if pg.enabled() and not pg_uploads.storable(row):
        raise _refuse(
            422,
            "VALIDATION_FAILED",
            "the file name, media type or author holds a NUL or a lone surrogate",
        )
    async with claimed.guard() if claimed is not None else contextlib.nullcontext():
        await blobs.put(org, home, data, uploader=author["user_id"])
        if pg.enabled():
            await pg_uploads.insert(row)
        else:
            await ingestions.insert_upload(row)
    return JSONResponse(
        {
            "upload_id": row["upload_id"],
            "namespace": namespace,
            "sha256": digest,
            "size": len(data),
            "filename": name,
            "format": fmt,
            "expires_at": row["expires_at"].isoformat() + "Z",
        },
        status_code=201,
    )


def _format_name(name: str, fmt: str) -> str:
    """`original` and the suffix of `name` its format `fmt` was read from (`original.pdf`,
    `original.transcript.json`), else `original` alone: a claim upload's row holds none of
    the object's own name, which the put carries."""
    if name.casefold().endswith(TRANSCRIPT_JSON_SUFFIX):
        ext = TRANSCRIPT_JSON_SUFFIX.removeprefix(".")
    else:
        ext = extension_of(name)
    return f"original.{ext}" if ext in names_of(fmt)[0] else "original"


def attach(app: Any) -> None:
    app.include_router(upload_router)
