"""Private HTTP callbacks for Loom's transient reads and connection enrollment."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Literal

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import Message, Receive, Scope, Send

from .enrollment import EnrollmentGrant, EnrollmentService
from .read_service import ReadFailure, ReadService

_CACHE_HEADERS = {"Cache-Control": "no-store"}
# Loom sends exactly this body to the enrollment route, and nothing else.
_ENROLL_BODY = b"{}"
_ENROLL_BODY_SECONDS = 5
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


class _ReadRoute:
    def __init__(self, service: ReadService, operation: Literal["live", "check_access"]) -> None:
        self.service = service
        self.operation = operation

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        if (
            request.url.query
            or request.headers.get("content-length", "0") != "0"
            or "transfer-encoding" in request.headers
        ):
            await _error("invalid", 400)(scope, receive, send)
            return
        auth = request.headers.getlist("authorization")
        if len(auth) != 1 or not auth[0].startswith("Bearer "):
            await _error("denied", 403)(scope, receive, send)
            return
        result = asyncio.create_task(self._deliver(auth[0][7:], scope, receive, send))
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
            async with self.service.admitted_read(token, self.operation) as (reading, deadline):
                body = {
                    "status": "ok",
                    "request_id": str(reading.request_id),
                    "fetched_at": reading.fetched_at,
                    "content_sha256": reading.content_sha256,
                    "document": asdict(reading.document) if reading.document else None,
                }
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


async def _enroll_body(receive: Receive) -> bytes | None:
    """The request body, cut short once it is longer than Loom's, or None if the client
    leaves first."""
    body = bytearray()
    while True:
        message = await receive()
        if message["type"] != "http.request":
            return None
        body.extend(message.get("body", b""))
        if len(body) > len(_ENROLL_BODY) or not message.get("more_body", False):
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
                        body = await _enroll_body(receive)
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


def create_app(service: ReadService, enrollment: EnrollmentService | None = None) -> Starlette:
    """Serve the read routes, and the enrollment route only with an enrollment key."""
    routes = [
        Route("/v1/live", _ReadRoute(service, "live"), methods=["POST"], name="live"),
        Route(
            "/v1/check-access",
            _ReadRoute(service, "check_access"),
            methods=["POST"],
            name="check_access",
        ),
    ]
    if enrollment is not None:
        routes.append(
            Route("/v1/enroll", _EnrollRoute(enrollment), methods=["POST"], name="enroll")
        )
    return Starlette(routes=routes)
