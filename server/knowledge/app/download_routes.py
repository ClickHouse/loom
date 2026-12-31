"""``GET /v1/knowledge.download``: a document's original file, or its stored
text, as raw bytes (not a JSON envelope), so the browser's ``<a download>``
has a plain URL.

Only a person reads the passages the original hid: anyone else downloads the text
without them (`hidden_text.served`, the count in ``X-Loom-Hidden-Omitted``) and is
refused an original that holds them. A reader whose access does not include a field
class downloads the text with the class's values masked, and is refused an original
whose item holds one (`field_masking`)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, ExitStack, contextmanager
from functools import partial
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from server.auth import agents, reach
from server.auth.authz import check_acted_for, check_authorized
from server.auth.bearer import missing_bearer, verify_bearer_header
from server.auth.context import set_current_auth
from server.auth.gateway import effective_auth, personal_namespace
from server.auth.jwt import AuthInfo
from server.auth.single_user import bind_http_peer
from server.core import label_scope, per_item_scope, ratelimit, request_work, tenant_slots
from server.core.ch import sequential_reads
from server.core.content_disposition import content_disposition
from server.core.errors import AudienceRequiredError, AuthInsufficientError
from server.core.principals import subject_in
from server.identity.app.per_item_facts import request_facts
from server.identity.app.restricted_access import note_platform_access, note_restricted_access
from server.identity.domain.read_scope import pinned_user
from server.knowledge.app import copy_freshness, document_rules, field_masking, hidden_reads
from server.knowledge.domain import hidden_text, mark_notes
from server.knowledge.domain.documents import text_download_filename
from server.knowledge.store import documents as documents_repo
from server.memory.domain import review_policy
from server.observability import budget
from server.observability.metrics import record_auth_refusal
from server.operations.base import Role
from server.settings import settings

download_router = APIRouter()


@download_router.get("/v1/knowledge.download")
async def knowledge_download(
    request: Request,
    org: str,
    namespace: str,
    source_uri: str,
    inline: bool = False,
) -> Response:
    """Stream a document's original uploaded file, or its stored text.

    GET-shaped (not POST/JSON like the ops) so the browser's <a download> has a
    plain URL and gets raw bytes, not a JSON envelope. Auth: bearer + VIEWER on
    (org, namespace) via the same check_authorized the ops use; an admitted
    read of a restricted namespace leaves its audit row, as an op's does.

    A document with no preserved blob (added through
    `knowledge.add`/`upsert` with `content` only) downloads as Markdown built
    from `loom.documents.content` — the same column `knowledge.get` serves.
    `X-Loom-Download-Source: blob|text` says which path answered.

    A caller that is not a person gets that text without the passages the
    original hid (`X-Loom-Hidden-Omitted: <n>` when any were left out) and a 403
    `include_hidden_person_only` for an original that holds hidden text.

    An audience (the `X-Loom-Audience` header or the token's `aud_principal`) narrows
    the download as it does a content op: a namespace the audience does not read answers
    as one the caller cannot read, a document mirrored under one person's access as no
    document, and a served download echoes the audience in `X-Loom-Audience`. A
    document's end user records who wrote it, as on `knowledge.get`, and cuts nothing. A
    token pinned to one user's rows is refused 403 `audience_user_rows` under any
    audience but `user:<the person it reads as>`, spelled as the request names that
    person (the token's subject, or `X-Loom-On-Behalf-Of`), and one that reads as no
    person (an end user's, a service account's pinned with `--read-user-id`, a caller
    acting for a person by attribution) under every audience, as on every content read.
    """
    # The HTTP transport's rule: a present bearer is verified whether or not
    # the deployment requires one; a missing one is a 401 only when auth is on.
    auth = await verify_bearer_header(
        request.headers.get("Authorization"),
        acts_for_end_users=True,
        serves_delegation=True,
        audience="route",
    )
    if auth is None and settings.auth_actually_required():
        raise missing_bearer()
    # The reach covers the gate and the read of the document.
    with ExitStack() as scope:
        # knowledge.get's org and credential buckets, once per download, before anything
        # is read; the org's held slot until the stream ends.
        cls = str(getattr(auth, "traffic_class", "") or "") if auth is not None else ""
        charge = ratelimit.charge_route(
            "knowledge.get",
            auth,
            traffic_class=cls,
            bot=agents.bot_of(auth),
            person_read=partial(agents.person_read, "knowledge.get", auth, cls),
        )
        with ratelimit.charged(charge):
            token_org = ratelimit.caller_org(auth)
            tenant_slots.hold_until_answered(token_org)
            with _gate_refusals():
                if auth is not None:
                    auth = effective_auth(auth, request.headers.get("X-Loom-On-Behalf-Of") or "")
                set_current_auth(auth)  # the reader (the audit row's token), as an op binds it
                # The peer, as the HTTP op transport binds it: whether the single user reads.
                bind_http_peer(request.client.host if request.client else "")
                namespace = personal_namespace(auth, org, namespace)
                await check_acted_for(auth, org)  # what the op gate checks before it authorizes
            # Outside the gate's refusals: an audience refusal keeps its status and reason.
            bound = await _reach(request, auth, org)
            scope.enter_context(reach.bound(bound))
            request_work.ensure()  # where the gate keeps a platform grant's admission
            with _gate_refusals():
                await check_authorized(auth, Role.VIEWER, org=org, namespace=namespace)
            if not token_org:
                tenant_slots.hold_until_answered(org)  # a wildcard-org token's, once authorized
            ratelimit.admit_route(
                "knowledge.get",
                namespace,
                org=token_org or org,
                actor=subject_in(auth, org) if auth is not None else None,
                label="knowledge.download",
                traffic_class=cls,
                org_tier=not ratelimit.org_charged(),
                # The identity the call runs as now, acting-for included, as the op gate
                # reads it.
                person_read=partial(agents.person_read, "knowledge.get", auth, cls),
            )
            await budget.admit_bot_of(auth, token_org or org)  # its daily cost, as an op's
            await note_restricted_access(
                auth, op="knowledge.download", org=org, namespace=namespace, transport="http"
            )
            await note_platform_access(auth, op="knowledge.download", transport="http")
            ratelimit.keep_charge()

        from server.knowledge.app import source_downloads

        # The per-item scope of a read, from the facts the op endpoint resolves
        # `knowledge.get`'s from: a mirrored copy is served under its own access list.
        facts = request_facts(
            "knowledge.download",
            auth,
            transport="http",
            sdk=request.headers.get("X-Loom-SDK"),
            read=request.headers.get("X-Loom-Read"),
        )
        per_item = per_item_scope.resolve(per_item_scope.CensusClass.READ, None, facts)
        with source_downloads.download_request(org, namespace), per_item_scope.bound(per_item):
            answer = await _download(org, namespace, source_uri, inline=inline)
        reach.note_served()  # counted `served` in `loom.read.audience`, as an op's answer
    if echo := bound.audience.echo():
        answer.headers[reach.AUDIENCE_HEADER] = echo
    return answer


@contextmanager
def _gate_refusals() -> Iterator[None]:
    """The download gate's refusals as the op endpoint answers them: a `ValueError` 400
    `VALIDATION_FAILED`, a `PermissionError` 403 `AUTH_INSUFFICIENT`, each with its text."""
    try:
        yield
    except ValueError as e:
        raise HTTPException(
            status_code=400, detail={"code": "VALIDATION_FAILED", "message": str(e)}
        ) from e
    except PermissionError as e:
        raise HTTPException(
            status_code=403, detail={"code": "AUTH_INSUFFICIENT", "message": str(e)}
        ) from e


async def _reach(request: Request, auth: AuthInfo | None, org: str) -> reach.Reach:
    """The download's reach: the audience the `X-Loom-Audience` header or the token's
    claim names. A token pinned to one user's rows is served only under
    `user:<the person it reads as>`, spelled as the request names that person, and one
    that reads as no person under no audience, as on every content read: any other is
    refused `audience_user_rows` before it is looked up (`reach.resolve`). An
    `audience_bound` refusal, a public client reading for another person
    (`audience_not_permitted`) and a bot's missing audience (`audience_required`) are
    counted in `loom.auth.refusals`, as the op endpoint counts them."""
    header = request.headers.get(reach.AUDIENCE_HEADER)
    try:
        return await reach.resolve(
            auth, org, field=None, header=header, content=True, pinned=bool(pinned_user(auth))
        )
    except (AuthInsufficientError, AudienceRequiredError) as e:
        if e.extra.get("reason") != "audience_user_rows":
            record_auth_refusal(e, transport="http")
        raise


async def _download(org: str, namespace: str, source_uri: str, *, inline: bool) -> Response:
    # served: hidden_text.served
    from server.knowledge.app import source_access, source_documents, source_downloads

    plan = await source_access.prepare(org, [namespace])
    person = review_policy.is_person(document_rules.review_actor())
    # The document is read counted whatever label columns it carries and judged after, so
    # the request's store figures are held back by the target's scope and the org first.
    scope = await documents_repo.judged_scope(org, namespace)
    # A withheld document is not read: the download answers as for an address that
    # holds nothing.
    doc = (
        None
        if await copy_freshness.hidden(org, namespace, source_uri)
        else await documents_repo.get_one(org, namespace, source_uri)
    )
    if doc is not None and not label_scope.admits(doc, scope):
        doc = None
    if doc is None and plan.marked:
        checked = await source_documents.get(plan, namespace, source_uri)
        if checked is not None:
            # Read here, while the request's access is bound: the bytes are sent after.
            masking = await field_masking.item_masking(
                org, (checked.row.namespace, checked.row.source_uri)
            )
            return source_downloads.CheckedDownload(
                plan, checked, source_uri, inline=inline, person=person, masking=masking
            )
    if doc is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "NOT_FOUND",
                "message": "no document at this source_uri in the namespace",
            },
        )
    masking = await field_masking.item_masking(org, (doc.namespace, doc.source_uri))
    if not doc.blob_path:
        # Text-only document: the stored text is the document, so serve it.
        text, omitted, title = doc.content, 0, doc.title
        if not person:
            served = hidden_reads.served(
                doc.content, doc.hidden_json, doc.hidden_visible, op="knowledge.download"
            )
            text, omitted = served.text, served.omitted
        if masking is not None:
            text, title = masking.text(text), masking.text(title)
            masking.record("download")
        answer = _download_response(
            text.encode("utf-8"),
            filename=text_download_filename(title, doc.source_uri),
            content_type="text/markdown",
            inline=inline,
            source="text",
        )
        if omitted:
            answer.headers["X-Loom-Hidden-Omitted"] = str(omitted)
        return answer
    if not person and hidden_text.holds_hidden_text(doc.hidden_json, doc.hidden_visible):
        # The original's bytes hold the hidden passages; its text leaves them out.
        raise AuthInsufficientError(
            mark_notes.refusal_text("download_hidden"), reason="include_hidden_person_only"
        )
    if masking is not None and masking.value_classes:
        raise field_masking.original_refused(masking)
    response = await _original_response(org, namespace, doc, inline=inline)
    if response is None:
        # An upload through another replica may not have reached this one yet.
        with sequential_reads():
            response = await _original_response(org, namespace, doc, inline=inline)
    if response is None:
        raise HTTPException(
            status_code=410,
            detail={
                "code": "BLOB_GONE",
                "message": "the document row references an original that is no longer stored",
            },
        )
    return response


# An original up to this size is read whole (and a ClickHouse connection freed)
# before the answer is sent; a larger one streams, from ClickHouse under
# `ch.STREAM_SLOTS` or from the bucket.
_BUFFER_MAX_BYTES = 4 * 1024 * 1024


async def _original_response(
    org: str, namespace: str, doc: documents_repo.DocumentRow, *, inline: bool
) -> Response | None:
    """The answer carrying `doc`'s original, or None when no row or object holds it whole."""
    from server.knowledge.store import blobs

    sha = doc.blob_path
    stored = await blobs.locate(org, namespace, sha)
    if stored is None:
        return None
    size = stored.size
    filename = doc.original_filename or doc.source_uri or "document.bin"
    content_type = doc.blob_content_type or "application/octet-stream"
    if size <= _BUFFER_MAX_BYTES:
        data = await blobs.read(org, namespace, sha, stored=stored)
        if data is None:  # missing or short of its size
            return None  # the route reads once more, then answers 410
        return _download_response(
            data, filename=filename, content_type=content_type, inline=inline, source="blob"
        )
    return await _blob_response(
        blobs.stream(org, namespace, sha, stored=stored),
        size,
        filename=filename,
        content_type=content_type,
        inline=inline,
    )


# Types a browser renders without running script. Anything else (HTML, SVG,
# XML, PDF, unknown) is never served inline: an uploaded file is attacker-chosen
# bytes with an attacker-chosen label, on the dashboard's own origin.
_TEXT_TYPES = frozenset({"text/plain", "text/markdown", "text/csv", "application/json"})
# A binary type is previewed only when the bytes start the way that format
# does, so HTML labelled image/png is not rendered as anything.
_BINARY_MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
}
# Opening the URL on its own (not through the dashboard) still runs no script.
_DOWNLOAD_CSP = "sandbox; default-src 'none'; frame-ancestors 'none'"


def _base_type(content_type: str) -> str:
    return content_type.split(";")[0].strip().lower()


def preview_type(content_type: str, data: bytes) -> str | None:
    """The Content-Type an inline preview is served with, or None when the
    file must download instead. Text kinds are all served as plain text."""
    base = _base_type(content_type)
    if base in _TEXT_TYPES:
        return "text/plain; charset=utf-8"
    magic = _BINARY_MAGIC.get(base)
    if magic and data.startswith(magic):
        if base == "image/webp" and data[8:12] != b"WEBP":
            return None
        return base
    return None


def _headers(
    head: bytes, size: int, *, filename: str, content_type: str, inline: bool, source: str
) -> tuple[str, dict[str, str]]:
    """The media type and headers of a `knowledge.download` answer whose body
    starts with `head`.

    `inline=true` previews only the passive types `preview_type` allows;
    anything else is an attachment of `application/octet-stream`. A plain
    download keeps its type only when it is one of those passive types. The
    file name is reduced to printable ASCII without quotes or backslashes
    (`content_disposition`) so it cannot break out of the header.
    """
    passive = preview_type(content_type, head)
    if inline and passive:
        disposition, media_type = "inline", passive
    elif passive:
        disposition, media_type = "attachment", _base_type(content_type)
    else:
        disposition, media_type = "attachment", "application/octet-stream"
    return media_type, {
        "Content-Disposition": content_disposition(disposition, filename),
        "Content-Length": str(size),
        # no-store: the row can be repointed at new bytes.
        "Cache-Control": "no-store",
        "X-Loom-Download-Source": source,
        # Pinned here too: a download is never sniffed into another type, whatever the
        # middleware sends.
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": _DOWNLOAD_CSP,
    }


def _download_response(
    data: bytes, *, filename: str, content_type: str, inline: bool, source: str
) -> Response:
    """A buffered answer: a small original, or the stored text of a document
    without one."""
    media_type, headers = _headers(
        data,
        len(data),
        filename=filename,
        content_type=content_type,
        inline=inline,
        source=source,
    )
    return Response(content=data, media_type=media_type, headers=headers)


# Bytes read before the headers are chosen: enough for every magic in _BINARY_MAGIC.
_HEAD_BYTES = 12


async def _blob_response(
    opened: AbstractAsyncContextManager[AsyncIterator[bytes]],
    size: int,
    *,
    filename: str,
    content_type: str,
    inline: bool,
) -> StreamingResponse | None:
    """Stream an original from ClickHouse or the bucket without holding it in
    memory. The first chunks are read before the answer starts, so a failed
    read is a plain error, a row or object deleted since its size was read is
    None, and the preview type sees the file's opening bytes; the stream closes
    when the body is sent or the client goes away."""
    stack = AsyncExitStack()
    try:
        chunks = await stack.enter_async_context(opened)
        head = b""
        async for chunk in chunks:
            head += chunk
            if len(head) >= _HEAD_BYTES:
                break
    except BaseException:
        await stack.aclose()
        raise
    if not head:
        await stack.aclose()
        return None

    async def body() -> AsyncIterator[bytes]:
        async with stack:
            if head:
                yield head
            async for chunk in chunks:
                yield chunk

    media_type, headers = _headers(
        head, size, filename=filename, content_type=content_type, inline=inline, source="blob"
    )
    return StreamingResponse(body(), media_type=media_type, headers=headers)


def attach(app: Any) -> None:
    app.include_router(download_router)
