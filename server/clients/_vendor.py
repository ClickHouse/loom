"""What the knowledge-source clients share: their errors, the mapping from an HTTP
answer to one, a JSON request, a bearer GET, a token exchange, the scopes its answer
grants and a size-capped body read.

Errors carry the HTTP status and the error body's numeric `code` when it names one,
never the body's text, which can name documents, people or the vendor's own hosts. A rate
limit raises `RateLimited`, a refused credential `CredentialRefused`, an id the
credential cannot see `NotFound`, a body over the caller's size bound or an export over
the vendor's own `TooLarge`, a request that got no answer `Unreachable`, a redirect
`Redirected`, and any other failure `VendorError`. A streamed download (`stream_capped`)
follows its redirects itself, each on the caller's own hosts. An answer that is no success
is never read as data. Nothing here retries: the sync worker's next pass is the retry.

A 403 that says the upstream's admin turned its API off raises `CredentialRefused` as any
other 403 does, and is also noted for the scope a sync turn or a check opened
(`watching`): the turn then stops with no retry, and the check names the API, never the
credential (`disabled`). A request to an API only some items need is sent outside that
scope (`unwatched`), so its answer refuses that item alone.

Every request but a token exchange draws from the upstream budget of the scope its
entry point opened before it is sent, and reports its answer's rate-limit headers
(`server.clients.upstream_draw`); a refused draw is `RateLimited`.

Each helper takes the `httpx.AsyncClient` to send with, so a client module keeps
its own `get_client` name and a test replaces it there.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from server.clients import upstream_draw
from server.clients._checked_access import CheckedAccess, Credential
from server.clients._http import SPAN_URL
from server.core.capped_body import read_capped
from server.core.upstream_budget import Declared
from server.settings import settings


class VendorError(RuntimeError):
    """`status` is the HTTP status the vendor answered, 0 when it gave none (a
    network error, a body that is not JSON, a bound passed here); a client that retries a
    body that is not JSON keeps the answered status on it (`github_issues.NotJson`).
    `error_code` is the integer `code` an error body names at its top level (Zoom's error
    codes), None when it names none."""

    def __init__(self, message: str, *, status: int = 0, error_code: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code

    @property
    def refused(self) -> bool:
        """The vendor refused this request (a 4xx), as opposed to failing to answer."""
        return 400 <= self.status < 500

    @property
    def failure_dependency(self) -> str | None:
        """`upstream` for a 5xx, so a background pass holds rather than charge the item;
        None for an answer about the request, or one that could not be used (a body that
        is not JSON, a bound passed here). No answer at all is `Unreachable`'s."""
        return "upstream" if self.status >= 500 else None


class RateLimited(VendorError):
    pass


class Unreachable(VendorError):
    """No answer came back (a network error): a later try may pass."""

    @property
    def failure_dependency(self) -> str | None:
        return "upstream"  # the vendor did not answer


class CredentialRefused(VendorError):
    pass


class NotFound(VendorError):
    pass


class TooLarge(VendorError):
    failure_dependency = None  # the item's own size, with or without a status


class Redirected(VendorError):
    """The vendor answered a redirect, and no request went to the address it names.
    `location` is that address in absolute form; the message never holds it."""

    def __init__(self, message: str, *, status: int, location: str) -> None:
        super().__init__(message, status=status)
        self.location = location


# The reasons (`error_reasons`) an error body gives a 403 that is a rate limit, not a
# refusal; compared lower-cased.
_RATE_LIMIT_REASONS = {
    "ratelimitexceeded",
    "userratelimitexceeded",
    "dailylimitexceeded",
    "quotaexceeded",
    "rate_limit_exceeded",
    "resource_exhausted",
}


# The reason a 403 gives an export past the store's own size limit: the file is too
# large, the credential is not refused.
_TOO_LARGE_REASONS = {"exportsizelimitexceeded"}

# The reasons (lower-cased, `error_reasons`) an upstream answers a 403 with when its admin
# turned the API off for the project or account: `accessNotConfigured` in `errors[]`,
# `SERVICE_DISABLED` in an ErrorInfo entry of `details`. No rate-limit reason:
# `_rate_limited` reads a 403 first.
_DISABLED_REASONS = frozenset({"accessnotconfigured", "service_disabled"})
# The `@type` of the `error.details` entry that carries a machine-readable `reason`, where
# an API that answers in the canonical error model puts it: its `status` is only the
# canonical code (`PERMISSION_DENIED`).
_ERROR_INFO = "type.googleapis.com/google.rpc.ErrorInfo"


# The reason of the first disabled answer noted in the scope `watching` opened, one of
# `_DISABLED_REASONS`; None outside one. A list, so the tasks a turn or a probe starts
# note into the scope they were started in.
_SIGNAL: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "loom_upstream_disabled", default=None
)


@contextmanager
def watching() -> Iterator[None]:
    """A scope whose upstream answers that an API is turned off are noted (`disabled`):
    one sync turn, one check or one probe of a request."""
    token = _SIGNAL.set([])
    try:
        yield
    finally:
        _SIGNAL.reset(token)


@contextmanager
def unwatched() -> Iterator[None]:
    """A request to an API that only some items need, inside a watched scope: its answer
    that the API is off refuses that item alone, as any other 403 does, and is not noted."""
    token = _SIGNAL.set(None)
    try:
        yield
    finally:
        _SIGNAL.reset(token)


def note_disabled(reason: str) -> None:
    """Note the reason of a disabled answer in the current scope, unless one was;
    nothing outside `watching`."""
    if (noted := _SIGNAL.get()) is not None and not noted:
        noted.append(reason)


def disabled() -> str | None:
    """The reason of the first disabled answer noted in the current scope, lower-cased;
    None when none was."""
    noted = _SIGNAL.get()
    return noted[0] if noted else None


def error_reasons(error: Any) -> set[str]:
    """The lower-cased reasons an error body's `error` gives: each `errors[].reason`, the
    `reason` of each ErrorInfo entry of `details`, and `status`; or an OAuth token
    endpoint's `error` string itself."""
    if isinstance(error, str):
        return {error.lower()} if error else set()
    if not isinstance(error, dict):
        return set()
    errors, details = error.get("errors"), error.get("details")
    entries = [e for e in errors if isinstance(e, dict)] if isinstance(errors, list) else []
    if isinstance(details, list):
        entries += [d for d in details if isinstance(d, dict) and d.get("@type") == _ERROR_INFO]
    reasons = [e.get("reason") for e in entries] + [error.get("status")]
    return {r.lower() for r in reasons if isinstance(r, str) and r}


def _error_reasons(resp: httpx.Response) -> set[str]:
    """`error_reasons` of an error body; none when it is no JSON object."""
    try:
        return error_reasons(resp.json().get("error"))
    except (ValueError, AttributeError):
        return set()


def _rate_limited(resp: httpx.Response) -> bool:
    """A 429, or a 403 whose error reason is a rate limit rather than a refusal."""
    return resp.status_code == 429 or (
        resp.status_code == 403 and bool(_error_reasons(resp) & _RATE_LIMIT_REASONS)
    )


async def draw(what: str, documented: Declared | None = None) -> None:
    """One call from the scope's upstream budget; RateLimited when it refuses."""
    try:
        await upstream_draw.draw(documented=documented)
    except upstream_draw.BudgetDenied as e:
        raise RateLimited(f"{what}: rate_limited", status=429) from e


async def observe(
    resp: httpx.Response, headers: httpx.Headers, documented: Declared | None = None
) -> None:
    """Report an answer to the budget; a 403 that is a rate limit counts as a 429."""
    status = 429 if _rate_limited(resp) else resp.status_code
    await upstream_draw.observed(status, headers, documented=documented)


def body_code(body: object) -> int | None:
    """The integer top-level `code` of a JSON body; None when it names none."""
    code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


def _error_code(resp: httpx.Response) -> int | None:
    try:
        return body_code(resp.json())
    except (ValueError, RecursionError):
        return None


def raise_for_status(resp: httpx.Response, what: str) -> None:
    """The error an answer of 400 or more stands for, with its body's `code`; nothing for
    a success."""
    status = resp.status_code
    if status < 400:
        return
    error_code = _error_code(resp)
    if _rate_limited(resp):
        raise RateLimited(f"{what}: rate_limited", status=status, error_code=error_code)
    if status == 403:
        reasons = _error_reasons(resp)
        if reasons & _TOO_LARGE_REASONS:
            raise TooLarge(f"{what}: export_too_large", status=status, error_code=error_code)
        if hit := reasons & _DISABLED_REASONS:
            note_disabled(min(hit))
    if status in (401, 403):
        raise CredentialRefused(f"{what}: http_{status}", status=status, error_code=error_code)
    if status == 404:
        raise NotFound(f"{what}: http_404", status=404, error_code=error_code)
    raise VendorError(f"{what}: http_{status}", status=status, error_code=error_code)


def raise_unless_success(resp: httpx.Response, what: str) -> None:
    """The error any answer that is no success stands for: `raise_for_status`'s for 400
    or more, `Redirected` for a redirect, VendorError for any other."""
    raise_for_status(resp, what)
    if resp.is_success:
        return
    message = f"{what}: http_{resp.status_code}"
    if resp.has_redirect_location:
        location = str(resp.url.join(resp.headers["Location"]))
        raise Redirected(message, status=resp.status_code, location=location)
    raise VendorError(message, status=resp.status_code)


def json_object(body: bytes, what: str) -> dict[str, Any]:
    """A body, which must be a JSON object."""
    try:
        data = json.loads(body)
    except ValueError:
        raise VendorError(f"{what}: body is not JSON") from None
    if not isinstance(data, dict):
        raise VendorError(f"{what}: body is not an object")
    return data


async def request_json(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    what: str,
    *,
    checked: CheckedAccess | None = None,
    max_bytes: int | None = None,
    documented: Declared | None = None,
    **kw: Any,
) -> dict[str, Any]:
    """One request (`kw` goes to `client.request`) and its JSON object answer, drawn at
    the upstream's `documented` rate unless the source declares one."""
    await draw(what, documented)
    oversized = False
    try:
        if checked is None:
            resp = await client.request(method, url, **kw)
            headers = resp.headers
        else:
            async with asyncio.timeout_at(checked.deadline):
                request_headers = dict(kw.pop("headers", {}) or {})
                request_headers["Authorization"] = await checked.authorization(url)
                async with client.stream(
                    method, url, headers=request_headers, follow_redirects=False, **kw
                ) as resp:
                    body = await read_capped(
                        resp,
                        min(max_bytes, settings.knowledge_source_sync_max_file_bytes)
                        if max_bytes is not None
                        else settings.knowledge_source_sync_max_file_bytes,
                    )
                    headers = resp.headers
                await checked.check()
            oversized = body is None
            resp = httpx.Response(resp.status_code, content=body or b"")
    except httpx.RequestError as e:
        raise Unreachable(f"{what}: {type(e).__name__}") from e
    await observe(resp, headers, documented)
    if oversized:
        raise TooLarge(f"{what}: body exceeds the source size bound")
    raise_unless_success(resp, what)
    return json_object(resp.content, what)


async def bearer_get(
    client: httpx.AsyncClient,
    url: str,
    token: Credential,
    what: str,
    *,
    params: dict[str, Any] | None = None,
    span_url: str | None = None,
) -> dict[str, Any]:
    """A GET with `token` as the bearer credential, and its JSON object answer. Its trace
    span records `span_url` in place of the URL sent when one is given (`SPAN_URL`)."""
    checked = token if isinstance(token, CheckedAccess) else None
    headers = {} if checked is not None else {"Authorization": f"Bearer {token}"}
    return await request_json(
        client,
        "GET",
        url,
        what,
        headers=headers,
        params=params,
        checked=checked,
        extensions={SPAN_URL: span_url} if span_url else None,
    )


async def exchange_token(
    client: httpx.AsyncClient, url: str, what: str, **kw: Any
) -> dict[str, Any]:
    """A token endpoint's answer to a POST (`kw` goes to `client.post`), which holds
    an `access_token`. An identity provider's token endpoint is no source's upstream:
    it draws nothing."""
    try:
        resp = await client.post(url, **kw)
    except httpx.RequestError as e:
        raise Unreachable(f"{what}: {type(e).__name__}") from e
    # A token endpoint answers an unknown or revoked credential with a 400 too.
    if resp.status_code == 400:
        raise CredentialRefused(f"{what}: http_400", status=400)
    raise_unless_success(resp, what)
    answer = json_object(resp.content, what)
    token = answer.get("access_token")
    if not isinstance(token, str) or not token:
        raise VendorError(f"{what}: no access_token in the answer")
    return answer


def granted_scopes(stated: Any) -> frozenset[str] | None:
    """The scopes a token answer's `scope` grants: a string split at whitespace (RFC 6749
    section 3.3), or a list or tuple of strings; None for anything else."""
    if isinstance(stated, str):
        return frozenset(stated.split())
    if isinstance(stated, (list, tuple)) and all(isinstance(s, str) for s in stated):
        return frozenset(stated)
    return None


async def get_capped(
    client: httpx.AsyncClient,
    url: str,
    token: Credential | None,
    what: str,
    *,
    max_bytes: int,
    params: dict[str, Any] | None = None,
) -> bytes:
    """The body of a GET with `token` as the bearer credential (None sends no
    `Authorization`), read up to `max_bytes`; TooLarge past it."""
    await draw(what)
    if isinstance(token, CheckedAccess):
        try:
            async with asyncio.timeout_at(token.deadline):
                headers = {"Authorization": await token.authorization(url)}
                async with client.stream(
                    "GET", url, headers=headers, params=params, follow_redirects=False
                ) as resp:
                    body = await read_capped(resp, max_bytes)
                    answered = resp.headers
                await token.check()
            checked = httpx.Response(resp.status_code, content=body or b"")
            await observe(checked, answered)
            if body is None:
                raise TooLarge(f"{what}: over {max_bytes} bytes")
            raise_unless_success(checked, what)
            return body
        except httpx.RequestError as e:
            raise Unreachable(f"{what}: {type(e).__name__}") from e
    headers = {} if token is None else {"Authorization": f"Bearer {token}"}
    try:
        async with client.stream("GET", url, headers=headers, params=params) as resp:
            if resp.status_code >= 400:
                await resp.aread()  # the error body tells a rate limit from a refusal
            await observe(resp, resp.headers)
            raise_unless_success(resp, what)
            body = await read_capped(resp, max_bytes)
    except httpx.RequestError as e:
        raise Unreachable(f"{what}: {type(e).__name__}") from e
    if body is None:
        raise TooLarge(f"{what}: over {max_bytes} bytes")
    return body


# Redirects a streamed download follows, at most.
STREAM_MAX_HOPS = 5  # not a setting: a store's download takes one or two


@dataclass(frozen=True, slots=True)
class CappedStream:
    """A streamed GET's answer: `size`, the Content-Length when the store sent one, its
    media type, and its body as chunks (`chunks`), cut at the caller's bound."""

    size: int | None
    media_type: str
    _resp: httpx.Response
    _max_bytes: int
    _what: str
    _checked: CheckedAccess | None

    async def chunks(self) -> AsyncIterator[bytes]:
        """The body, chunk by chunk: TooLarge on the chunk that passes the bound, with no
        more read, Unreachable when the connection fails. A CheckedAccess token is checked
        again once the body ends."""
        read = 0
        try:
            async for chunk in self._resp.aiter_bytes():
                read += len(chunk)
                if read > self._max_bytes:
                    raise TooLarge(f"{self._what}: over {self._max_bytes} bytes")
                yield chunk
        except httpx.RequestError as e:
            raise Unreachable(f"{self._what}: {type(e).__name__}") from e
        if self._checked is not None:
            await self._checked.check()


def _url_origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    return parts.scheme, (parts.hostname or "").lower(), parts.port


@asynccontextmanager
async def stream_capped(
    client: httpx.AsyncClient,
    url: str,
    token: Credential,
    what: str,
    *,
    max_bytes: int,
    allowed: Callable[[str], bool],
    params: dict[str, Any] | None = None,
) -> AsyncIterator[CappedStream]:
    """A GET's body as chunks, with `token` as the bearer credential, cut at `max_bytes`:
    TooLarge before any chunk when the Content-Length passes it, else on the chunk that
    does. Redirects are followed here, at most STREAM_MAX_HOPS: each hop's URL must pass
    `allowed` (the store's own hosts) or no request goes to it, and the bearer goes only
    to the first request's origin. A CheckedAccess token authorizes those requests and is
    checked again once the body ends; the caller's deadline bounds the body, not the
    token's. The first request draws from the scope's budget and reports its answer once,
    as `get_capped` does; a redirect hop draws nothing. RateLimited, CredentialRefused,
    NotFound and Unreachable as `get_capped` raises them."""
    checked = token if isinstance(token, CheckedAccess) else None
    origin = _url_origin(url)
    await draw(what)
    target, sent = url, params
    for hop in range(STREAM_MAX_HOPS + 1):
        if not allowed(target):
            raise VendorError(f"{what}: a redirect off the store's hosts")
        headers = {"Accept-Encoding": "identity"}
        if _url_origin(target) == origin:
            headers["Authorization"] = (
                await checked.authorization(target.partition("?")[0])
                if checked is not None
                else f"Bearer {token}"
            )
        request = client.build_request("GET", target, params=sent, headers=headers)
        try:
            if checked is not None:
                async with asyncio.timeout_at(checked.deadline):
                    resp = await client.send(request, stream=True, follow_redirects=False)
            else:
                resp = await client.send(request, stream=True, follow_redirects=False)
        except httpx.RequestError as e:
            raise Unreachable(f"{what}: {type(e).__name__}") from e
        try:
            if resp.status_code >= 400:
                await resp.aread()  # the error body tells a rate limit from a refusal
            if hop == 0:
                await observe(resp, resp.headers)
            if resp.has_redirect_location:
                target, sent = str(resp.url.join(resp.headers["Location"])), None
                continue
            raise_unless_success(resp, what)
            length = resp.headers.get("content-length", "")
            size = int(length) if length.isdigit() else None
            if size is not None and size > max_bytes:
                raise TooLarge(f"{what}: over {max_bytes} bytes")
            media_type = resp.headers.get("content-type", "")
            yield CappedStream(size, media_type, resp, max_bytes, what, checked)
            return
        finally:
            await resp.aclose()
    raise VendorError(f"{what}: more than {STREAM_MAX_HOPS} redirects")
