"""Private HTTP callbacks for Loom's transient reads, an account's listing, search and
capability report, a source's watch, a mapped live operation, connection enrollment and
a person's own authorization."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict
from typing import Any, Literal

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send

from .authorization import AuthorizationService
from .enrollment import AuthorizationOperation, EnrollmentGrant, EnrollmentService
from .live_ops import MAX_LIVE_OP_BODY_BYTES, LiveOpService
from .read_service import MAX_WATCH_BODY_BYTES, InvalidBody, ReadFailure, ReadService

_CACHE_HEADERS = {"Cache-Control": "no-store"}
# Loom sends exactly this body to the enrollment route, and nothing else.
_ENROLL_BODY = b"{}"
_ENROLL_BODY_SECONDS = 5
# How long a request whose body carries data takes to send it.
_BODY_SECONDS = 5
_STATUSES = {
    "denied": 403,
    "reconnect": 409,
    "overloaded": 429,
    "timeout": 504,
    "unavailable": 503,
    "unsupported": 422,
}


async def _disconnect(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


def _error(code: str, status: int) -> JSONResponse:
    return JSONResponse({"status": code}, status, headers=_CACHE_HEADERS)


def _read_error(error: ReadFailure) -> JSONResponse:
    """A read's refusal; the upstream's own access denial names its reason, so Loom can tell
    it from a refusal of the grant or the binding."""
    if error.upstream_access:
        body = {"status": "denied", "reason": "upstream_access"}
        return JSONResponse(body, _STATUSES["denied"], headers=_CACHE_HEADERS)
    return _error(error.code, _STATUSES[error.code])


def _bodyless_grant(request: Request) -> str | JSONResponse:
    """The grant of a request that takes no query string and no body, or its refusal."""
    if (
        request.url.query
        or request.headers.get("content-length", "0") != "0"
        or "transfer-encoding" in request.headers
    ):
        return _error("invalid", 400)
    auth = request.headers.getlist("authorization")
    if len(auth) != 1 or not auth[0].startswith("Bearer "):
        return _error("denied", 403)
    return auth[0][7:]


_Answer = AbstractAsyncContextManager[tuple[dict[str, Any], float]]


def _read_answer(
    service: ReadService, operation: Literal["live", "check_access"]
) -> Callable[[str], _Answer]:
    @asynccontextmanager
    async def answer(token: str) -> AsyncIterator[tuple[dict[str, Any], float]]:
        async with service.admitted_read(token, operation) as (reading, deadline):
            body = {
                "status": "ok",
                "request_id": str(reading.request_id),
                "fetched_at": reading.fetched_at,
                "content_sha256": reading.content_sha256,
                "document": asdict(reading.document) if reading.document else None,
            }
            yield body, deadline

    return answer


def _listing_answer(service: ReadService) -> Callable[[str], _Answer]:
    @asynccontextmanager
    async def answer(token: str) -> AsyncIterator[tuple[dict[str, Any], float]]:
        async with service.admitted_listing(token) as (result, deadline):
            listing = result.listing
            # Ids and titles only: nothing else of the upstream's reply leaves the worker.
            body = {
                "status": "ok",
                "request_id": str(result.request_id),
                "items": [{"id": identity, "title": title} for identity, title in listing.items],
                "next_cursor": listing.next_cursor,
                "complete": listing.complete,
            }
            yield body, deadline

    return answer


def _capabilities_answer(service: ReadService) -> Callable[[str], _Answer]:
    @asynccontextmanager
    async def answer(token: str) -> AsyncIterator[tuple[dict[str, Any], float]]:
        async with service.admitted_capabilities(token) as (result, deadline):
            body = {
                "status": "ok",
                "request_id": str(result.request_id),
                "capabilities": result.report.model_dump(),
            }
            yield body, deadline

    return answer


class _ReadRoute:
    """One bodiless route that answers a grant. It holds the grant's slot until the
    answer is delivered and cancels the upstream request when Loom disconnects."""

    def __init__(self, answer: Callable[[str], _Answer]) -> None:
        self.answer = answer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        grant = _bodyless_grant(request)
        if not isinstance(grant, str):
            await grant(scope, receive, send)
            return
        result = asyncio.create_task(self._deliver(grant, scope, receive, send))
        disconnect = asyncio.create_task(_disconnect(request))
        try:
            await asyncio.wait((result, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if result.done():
                result.result()
        finally:
            for task in (result, disconnect):
                if not task.done():
                    task.cancel()
            await asyncio.gather(result, disconnect, return_exceptions=True)

    async def _deliver(self, token: str, scope: Scope, receive: Receive, send: Send) -> None:
        started = False

        async def emit(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            async with self.answer(token) as (body, deadline):
                response = JSONResponse(body, headers=_CACHE_HEADERS)
                if asyncio.get_running_loop().time() >= deadline:
                    raise ReadFailure("timeout")
                await response(scope, receive, emit)
        except ReadFailure as error:
            if not started:
                await _read_error(error)(scope, receive, send)
        except Exception:  # noqa: BLE001 — adapter failure text can expose credential or document data
            if not started:
                await _error("unavailable", 503)(scope, receive, send)


async def _body(receive: Receive, maximum: int) -> bytes | None:
    """The request body, cut short once it is longer than `maximum`, or None if the
    client leaves first."""
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None
        body.extend(message.get("body", b""))
        if len(body) > maximum or not message.get("more_body", False):
            return bytes(body)


class _EnrollRoute:
    def __init__(self, service: EnrollmentService) -> None:
        self.service = service

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        headers = request.headers
        if (
            request.url.query
            or headers.getlist("content-length") != [str(len(_ENROLL_BODY))]
            or headers.getlist("content-type") != ["application/json"]
            or "transfer-encoding" in headers
            or "content-encoding" in headers
        ):
            await _error("invalid", 400)(scope, receive, send)
            return
        auth = headers.getlist("authorization")
        if len(auth) != 1 or not auth[0].startswith("Bearer "):
            await _error("denied", 403)(scope, receive, send)
            return
        try:
            async with self.service.admitted(auth[0][7:]) as grant:
                try:
                    async with asyncio.timeout(_ENROLL_BODY_SECONDS):
                        body = await _body(receive, len(_ENROLL_BODY))
                except TimeoutError:
                    body = b""
                if body is None:
                    return
                if body != _ENROLL_BODY:
                    await _error("invalid", 400)(scope, receive, send)
                    return
                await self._answer(grant, request, scope, receive, send)
        except ReadFailure as error:
            await _error(error.code, _STATUSES[error.code])(scope, receive, send)

    async def _answer(
        self, grant: EnrollmentGrant, request: Request, scope: Scope, receive: Receive, send: Send
    ) -> None:
        result = asyncio.create_task(self.service.statement(grant))
        disconnect = asyncio.create_task(_disconnect(request))
        try:
            await asyncio.wait((result, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if not result.done():
                return
            try:
                response = JSONResponse({"statement": result.result()}, headers=_CACHE_HEADERS)
            except ReadFailure as error:
                response = _error(error.code, _STATUSES[error.code])
            except Exception:  # noqa: BLE001 — backend failure text can expose credential data
                response = _error("unavailable", 503)
            await response(scope, receive, send)
        finally:
            for task in (result, disconnect):
                if not task.done():
                    task.cancel()
            await asyncio.gather(result, disconnect, return_exceptions=True)


def _body_length(headers: list[str], minimum: int, maximum: int) -> bool:
    """Whether a request states one content length from `minimum` to `maximum`."""
    return (
        len(headers) == 1
        and headers[0].isascii()
        and headers[0].isdecimal()
        and len(headers[0]) <= len(str(maximum))
        and minimum <= int(headers[0]) <= maximum
    )


async def _signed_body(
    request: Request, receive: Receive, minimum: int, maximum: int
) -> tuple[str, bytes] | JSONResponse | None:
    """The grant and the JSON body of a request whose body carries data the grant signs
    by its digest, or the refusal of a request of another shape: a query string,
    another content length, type or encoding, no single bearer grant, or a body not sent
    within `_BODY_SECONDS`. None when the caller leaves before its body is read."""
    headers = request.headers
    if (
        request.url.query
        or not _body_length(headers.getlist("content-length"), minimum, maximum)
        or headers.getlist("content-type") != ["application/json"]
        or "transfer-encoding" in headers
        or "content-encoding" in headers
    ):
        return _error("invalid", 400)
    auth = headers.getlist("authorization")
    if len(auth) != 1 or not auth[0].startswith("Bearer "):
        return _error("denied", 403)
    try:
        async with asyncio.timeout(_BODY_SECONDS):
            body = await _body(receive, maximum)
    except TimeoutError:
        return _error("invalid", 400)
    return None if body is None else (auth[0][7:], body)


class _WatchRoute:
    """Watch the resources one source names and answer what its server said changed.
    Its body carries data: the ids, whose digest the grant signs. The call runs to its
    own deadline when the caller leaves, because the upstream session it uses is shared
    by every source of the connection."""

    def __init__(self, service: ReadService) -> None:
        self.service = service

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = await self._answer(Request(scope, receive), receive)
        if response is not None:
            await response(scope, receive, send)

    async def _answer(self, request: Request, receive: Receive) -> JSONResponse | None:
        signed = await _signed_body(request, receive, 2, MAX_WATCH_BODY_BYTES)
        if not isinstance(signed, tuple):
            return signed
        token, body = signed
        try:
            result = await self.service.admitted_watch(token, body)
        except InvalidBody:
            return _error("invalid", 400)
        except ReadFailure as error:
            return _error(error.code, _STATUSES[error.code])
        except Exception:  # noqa: BLE001 — adapter failure text can expose credential data
            return _error("unavailable", 503)
        watched = result.watched
        answer = {
            "status": "ok",
            "request_id": str(result.request_id),
            "watching": watched.watching,
            "resumed": watched.resumed,
            "changed": list(watched.changed),
            "list_changed": watched.list_changed,
        }
        return JSONResponse(answer, headers=_CACHE_HEADERS)


class _LiveOpRoute:
    """Run one mapped live operation of a live profile for its grant. The body carries
    the operation's parameters, whose digest the grant signs. The 200 body holds the
    rows, or why there are none: a changed operation, a refused parameter, an answer
    past its bytes, a rate limit, or an upstream that failed or redirected. The
    worker's own refusals keep the route's statuses, and so do the upstream's 403 and
    401 to the account, as 403 `denied` and 409 `reconnect`, and the call's deadline,
    which the grant's life bounds, as 504 `timeout`."""

    def __init__(self, service: LiveOpService) -> None:
        self.service = service

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = await self._answer(Request(scope, receive), receive)
        if response is not None:
            await response(scope, receive, send)

    async def _answer(self, request: Request, receive: Receive) -> JSONResponse | None:
        signed = await _signed_body(request, receive, 1, MAX_LIVE_OP_BODY_BYTES)
        if not isinstance(signed, tuple):
            return signed
        token, body = signed
        try:
            answer = await self.service.answer(token, body)
            return JSONResponse(answer.wire(), headers=_CACHE_HEADERS)
        except InvalidBody:
            return _error("invalid", 400)
        except ReadFailure as error:
            return _read_error(error)
        except Exception:  # noqa: BLE001 — adapter failure text can expose credential data
            return _error("unavailable", 503)


class _AuthorizeRoute:
    """Start, finish or revoke a person's authorization. Everything it needs is inside
    the signed grant, so the request has no body and no query string."""

    def __init__(self, service: AuthorizationService, operation: AuthorizationOperation) -> None:
        self.service = service
        self.operation = operation

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        token = _bodyless_grant(Request(scope, receive))
        if not isinstance(token, str):
            await token(scope, receive, send)
            return
        response: JSONResponse
        try:
            async with self.service.admitted(token, self.operation) as grant:
                if self.operation == "authorize_start":
                    response = JSONResponse(self.service.start(grant), headers=_CACHE_HEADERS)
                elif self.operation == "authorize_finish":
                    # A finish runs to its answer, which the grant's expiry bounds, even
                    # when the caller has left: its code is spent either way.
                    answer = await self.service.finish(grant)
                    response = JSONResponse(answer, headers=_CACHE_HEADERS)
                else:
                    # A revocation runs to its answer too: Loom stopped reading before
                    # it asked, and a caller that left asks again.
                    revoked = await self.service.revoke(grant)
                    response = JSONResponse(revoked, headers=_CACHE_HEADERS)
        except ReadFailure as error:
            response = _error(error.code, _STATUSES[error.code])
        except Exception:  # noqa: BLE001 — failure text can expose the code, the verifier or a token
            response = _error("unavailable", 503)
        await response(scope, receive, send)


def create_app(
    service: ReadService,
    enrollment: EnrollmentService | None = None,
    authorization: AuthorizationService | None = None,
    live: LiveOpService | None = None,
) -> Starlette:
    """Serve the read routes, the listing route, the capabilities route and the watch
    route, the enrollment route only with an enrollment key, the three authorization
    routes only when a profile carries an authorization block, and the live operation
    route only for a worker that runs live profiles."""
    routes = [
        Route("/v1/live", _ReadRoute(_read_answer(service, "live")), methods=["POST"], name="live"),
        Route(
            "/v1/check-access",
            _ReadRoute(_read_answer(service, "check_access")),
            methods=["POST"],
            name="check_access",
        ),
        # One route serves a listing and a search: the grant names which.
        Route("/v1/list", _ReadRoute(_listing_answer(service)), methods=["POST"], name="list"),
        Route(
            "/v1/capabilities",
            _ReadRoute(_capabilities_answer(service)),
            methods=["POST"],
            name="capabilities",
        ),
        Route("/v1/watch", _WatchRoute(service), methods=["POST"], name="watch"),
    ]
    if enrollment is not None:
        routes.append(
            Route("/v1/enroll", _EnrollRoute(enrollment), methods=["POST"], name="enroll")
        )
    if authorization is not None:
        operations: tuple[tuple[str, AuthorizationOperation], ...] = (
            ("/v1/authorize/start", "authorize_start"),
            ("/v1/authorize/finish", "authorize_finish"),
            ("/v1/authorize/revoke", "authorize_revoke"),
        )
        routes.extend(
            Route(path, _AuthorizeRoute(authorization, operation), methods=["POST"], name=operation)
            for path, operation in operations
        )
    if live is not None:
        routes.append(Route("/v1/live-op", _LiveOpRoute(live), methods=["POST"], name="live_op"))
    return Starlette(routes=routes)
