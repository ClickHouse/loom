"""The turn ops of a Loom server, as the sync engine calls them.

`ToolCallerLoom` reaches them through the server's generic op tool, so a worker beside
an account host needs no other route to Loom than the host's tool channel. `HttpLoom`
reaches them at `POST /v1/{op}` with a service account's token, for a worker an
operator runs as a service, and uploads a file under a turn's claim at
`POST /v1/knowledge.upload`, which a tool channel cannot carry. Only a fixed code leaves
a failed op: no server text, argument or answer.
"""

from __future__ import annotations

import asyncio
import re
import ssl
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any, Protocol

import httpx

from .budget import WANT_FLOOR
from .sync_types import ReaderError, ToolResult

_OPS = "knowledge.source.worker."
# The turn kinds a claim asks for: documents alone, or with a source's users and groups.
DOCUMENT_TURNS: tuple[str, ...] = ("documents",)
DOCUMENT_AND_IDENTITY_TURNS: tuple[str, ...] = ("documents", "identities")
# The longest wait the client sits out; an answer that asks for more ends the turn.
MAX_RATE_WAIT_S = 60
# How long `HttpLoom` waits for one answer: a put embeds its document before it answers.
REQUEST_TIMEOUT_S = 120.0
# How long a put_batch may take, the op's own bound: up to 500 documents' extractions and
# embedding run before it answers. `HttpLoom` waits this long for its answer, and a call
# sent again under its key waits as long for the first copy to finish.
BATCH_TIMEOUT_S = 180.0
# Not a setting: how long `HttpLoom` waits on one read or write of a file's upload, and
# for the answer to the put that names it, which extracts the file first.
ORIGINAL_TIMEOUT_S = 300.0
# The header that carries a turn's claim on an upload: never the query, which an access
# log may record.
CLAIM_HEADER = "X-Loom-Source-Claim"
# How long a keyed call whose channel failed waits before it is sent again.
RESEND_AFTER_S = 1.0
# The answer to a call sent again under its key while the first copy still runs.
_IN_PROGRESS = "IDEMPOTENT_IN_PROGRESS"
# The words a claim's `features` sends: a qualification turn of a mirrored source puts the
# access probe its `qualify` names, one may qualify a revision of a spec the worker holds
# beside the assigned one, a turn of a mirrored mail source reports each mailbox's
# members in its last commit and sends each thread with its mailbox's list once the server
# lists `mail_terms`, and the turn reads a put_batch answer that goes on past an entry
# refused for its own document. While every live process runs the member check, the
# server writes a mirrored mail source's thread of a turn whose claim listed
# `mail_members` only when its list hashes to its mailbox's latest report, when that
# listing was complete.
QUALIFY_CANARY = "qualify_canary"
QUALIFY_REVISION = "qualify_revision"
MAIL_MEMBERS = "mail_members"
BATCH_PAST_REFUSALS = "batch_past_refusals"
_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# An extension a claim upload's name keeps: its format, and nothing of the file's name.
_EXTENSION = re.compile(r"[a-z0-9]{1,16}")
_TRANSCRIPT_SUFFIX = ".transcript.json"


class LoomError(Exception):
    """An op the server did not answer. `code` is the server's error code, `UNREADABLE`
    for an answer that is not the op's, or `UNAVAILABLE` for a channel that failed."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ClaimLost(LoomError):
    """The turn is no longer the caller's: nothing more may be sent for it."""


class OpsUnavailable(LoomError):
    """The server does not serve the op."""


class RateLimited(LoomError):
    """The server asked the caller to wait longer than the client sits out, or asked
    again after one wait. `retry_after_s` is the wait it asked for, 0 when it named
    none."""

    def __init__(self, code: str, retry_after_s: int = 0) -> None:
        self.retry_after_s = retry_after_s
        super().__init__(code)


_RAISED: dict[str, type[LoomError]] = {"CLAIM_LOST": ClaimLost, "UNKNOWN_OP": OpsUnavailable}
# The answers that ask the caller to wait `retry_after_s`: the op's rate class is
# spent, the server process sheds the worker protocol to keep room for interactive
# requests, the model gateway paces the embedding call of a put, or a call sent again
# with its key reached the server while the first one still runs.
_WAIT = frozenset({"RATE_LIMITED", "SERVER_BUSY", "MODEL_CALL_DEFERRED", _IN_PROGRESS})
# The code of an HTTP refusal whose body names none: a limiter or a request cap in
# front of the server, and the transport's own check of a request body.
_UNCODED = {429: "RATE_LIMITED", 413: "PAYLOAD_TOO_LARGE", 422: "VALIDATION_FAILED"}


def answered_error(code: object) -> LoomError:
    """The error of a failure the server answered with `code`: `ClaimLost` or
    `OpsUnavailable` for theirs, else `LoomError` with the code, and UNREADABLE for a
    value that is no code."""
    if not isinstance(code, str) or not _CODE.fullmatch(code):
        return LoomError("UNREADABLE")
    return _RAISED.get(code, LoomError)(code)


def claim_upload_name(name: str) -> str:
    """The file name a claim upload's query carries: `original.<ext>`, with `name`'s
    extension lower-cased when it is 1 to 16 letters and digits (`transcript.json` for a
    transcript file's), else `original`. The server reads the format from it as from the
    real name, which only the put's body carries."""
    if name.casefold().endswith(_TRANSCRIPT_SUFFIX):
        return "original" + _TRANSCRIPT_SUFFIX
    _, dot, extension = name.rpartition(".")
    extension = extension.lower()
    return f"original.{extension}" if dot and _EXTENSION.fullmatch(extension) else "original"


def _refusal_error(refusal: dict[str, Any]) -> LoomError:
    """The `LoomError` a refused op raises when it is not sent again: `RateLimited` with
    the wait asked, or the refusal's own code's."""
    error = answered_error(refusal.get("code"))
    if error.code in _WAIT:
        wait = refusal.get("retry_after_s")
        return RateLimited(error.code, wait if type(wait) is int and wait > 0 else 0)
    return error


def _wait_asked(refusal: dict[str, Any], waited: bool) -> int:
    """The seconds a refused op asks its caller to wait before one more try. Any other
    refusal raises its `LoomError`, and so does a wait asked a second time or one
    longer than MAX_RATE_WAIT_S."""
    error = _refusal_error(refusal)
    if isinstance(error, RateLimited) and not waited and 0 < error.retry_after_s <= MAX_RATE_WAIT_S:
        return error.retry_after_s
    raise error


class LoomOps(Protocol):
    """The turn ops. `stored`, `put`, `put_batch`, `commit` and `renew` take the op's
    arguments without `org`, which is the client's, and every method answers the op's
    output, which may leave out an empty string or list. A failed op raises `LoomError`.
    `put` waits `timeout_s` at most, a wait the server asks for included, where the
    client bounds a request, its own bound for None. `put_batch` is sent with `key`, the
    idempotency key of one batch of one turn: the server answers a call sent again with
    it as it answered the first. `upload` stores the file `chunks` carries under the
    turn's `claim` of `source` and answers the upload."""

    @property
    def org(self) -> str: ...

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Sequence[str] = DOCUMENT_TURNS
    ) -> dict[str, Any]: ...

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def put(
        self, arguments: dict[str, Any], *, timeout_s: float | None = None
    ) -> dict[str, Any]: ...

    async def put_identities(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def put_batch(self, arguments: dict[str, Any], *, key: str) -> dict[str, Any]: ...

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]: ...

    async def upload(
        self,
        *,
        namespace: str,
        source: str,
        claim: str,
        filename: str,
        content_type: str,
        sha256: str,
        size: int,
        chunks: AsyncIterator[bytes],
    ) -> dict[str, Any]: ...


class _Ops(ABC):
    """The turn ops over `_send`, which sends one request. An answer that asks the
    caller to wait is waited out with `sleep` and the op is sent again, once an op. A
    keyed op whose channel failed is sent again with its key after RESEND_AFTER_S, once:
    the answer may be lost and not the write, and the server answers the key's first
    call again, or runs the op if that call never reached it. While that first call
    still runs, it is asked again, each wait twice the last, for BATCH_TIMEOUT_S in all;
    past that its answer is a wait as any other."""

    def __init__(self, org: str, sleep: Callable[[float], Awaitable[None]]) -> None:
        self._org, self._sleep = org, sleep

    @property
    def org(self) -> str:
        return self._org

    @abstractmethod
    async def _send(
        self, op: str, arguments: dict[str, Any], key: str, *, timeout_s: float | None = None
    ) -> tuple[dict[str, Any], bool]:
        """Send `op` once, with the idempotency key `key` unless it is '': its answer and
        False, or the refusal's detail and True."""

    async def _call(
        self, op: str, arguments: dict[str, Any], key: str = "", *, timeout_s: float | None = None
    ) -> dict[str, Any]:
        """Send `op`, and once more after a wait its answer asks for. Where `_send` bounds
        a request by `timeout_s`, that bounds the whole call, the wait included: the
        second request gets what the first and the wait left of it, and a wait that
        leaves none raises the refusal's `RateLimited`."""
        arguments = {"org": self._org, **arguments}
        clock = asyncio.get_running_loop().time
        waited = resent = False
        running = 0.0  # seconds waited on the key's first call
        while True:
            sent_at = clock()
            try:
                answer, refused = await self._send(op, arguments, key, timeout_s=timeout_s)
            except LoomError as e:
                if not key or resent or e.code != "UNAVAILABLE":
                    raise
                resent = True
                await self._sleep(RESEND_AFTER_S)
                continue
            if not refused:
                return answer
            if key and answer.get("code") == _IN_PROGRESS and running < BATCH_TIMEOUT_S:
                # Each ask spends a write of the namespace's rate: they double apart.
                pause = min(max(running, 1.0), BATCH_TIMEOUT_S - running)
                running += pause
                await self._sleep(pause)
                continue
            wait = _wait_asked(answer, waited)
            waited = True
            if timeout_s is not None:
                timeout_s -= clock() - sent_at + wait
                if timeout_s <= 0:
                    raise _refusal_error(answer)
            await self._sleep(wait)

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Sequence[str] = DOCUMENT_TURNS
    ) -> dict[str, Any]:
        # The source, and with it whether its reader is paced, comes with the answer: a
        # claim asks for the least share, and a server without shares ignores the field.
        # `features`: a qualification turn of a mirrored source puts the access probe it
        # names, a turn may qualify a revision of a spec this worker holds, a mirrored
        # mail source's threads carry the members this worker reports, and a batch's
        # answer may go on past an entry refused for itself; a server that does not read
        # the field names it ignored.
        arguments: dict[str, Any] = {
            "readers": readers,
            "profile_digests": digests,
            "budget_want_rps": WANT_FLOOR,
            "features": [QUALIFY_CANARY, QUALIFY_REVISION, MAIL_MEMBERS, BATCH_PAST_REFUSALS],
        }
        if tuple(kinds) != DOCUMENT_TURNS:
            # Sent only by a worker that reads users and groups: a server without
            # identity turns ignores the field.
            arguments["kinds"] = list(kinds)
        return await self._call("claim", arguments)

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("stored", arguments)

    async def put(
        self, arguments: dict[str, Any], *, timeout_s: float | None = None
    ) -> dict[str, Any]:
        return await self._call("put", arguments, timeout_s=timeout_s)

    async def put_identities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("put_identities", arguments)

    async def put_batch(self, arguments: dict[str, Any], *, key: str) -> dict[str, Any]:
        return await self._call("put_batch", arguments, key)

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("commit", arguments)

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return await self._call("renew", arguments)

    async def upload(
        self,
        *,
        namespace: str,
        source: str,
        claim: str,
        filename: str,
        content_type: str,
        sha256: str,
        size: int,
        chunks: AsyncIterator[bytes],
    ) -> dict[str, Any]:
        # A tool channel carries no file.
        raise OpsUnavailable("NO_UPLOAD")


class ToolCallerLoom(_Ops):
    """`LoomOps` over a tool channel. `call_tool` sends `{"op": ..., "arguments": ...}`
    to the server's generic op tool and answers its result, whose structured content is
    the op's answer or the error's detail. The server answers a failure it names, such
    as `MODEL_CALL_DEFERRED`, as a JSON-RPC error and not as a result: `call_tool`
    answers a JSON-RPC error whose `data` has a `code` as an error result with that
    `data` as its structured content. It raises `ReaderError` for any other failure of
    the channel. A call's idempotency key rides in its arguments as `_idempotency_key`,
    where the op tool reads it. `sleep` waits out an answer that asks the caller to
    wait, once an op."""

    def __init__(
        self,
        call_tool: Callable[[dict[str, Any]], Awaitable[ToolResult]],
        *,
        org: str,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(org, sleep)
        self._call_tool = call_tool

    async def _send(
        self, op: str, arguments: dict[str, Any], key: str, *, timeout_s: float | None = None
    ) -> tuple[dict[str, Any], bool]:
        # The channel bounds each call itself.
        if key:
            arguments = {**arguments, "_idempotency_key": key}
        try:
            result = await self._call_tool({"op": _OPS + op, "arguments": arguments})
        except ReaderError:
            raise LoomError("UNAVAILABLE") from None
        answer = result.structured
        if not isinstance(answer, dict):
            raise LoomError("UNREADABLE")
        return answer, result.is_error


class HttpLoom(_Ops):
    """`LoomOps` over `POST /v1/{op}` at `origin`. `token` reads the service account's
    token and is called before each request: the token is sent in that request's
    `Authorization` header and nowhere else. No redirect is followed, so no answer
    moves it to another address, and the process's proxy settings are not read. `tls`
    is the context that verifies the server, for a deployment with its own CA. The
    caller checks `origin`: the service's settings admit only an https origin.

    A 404 is a server without the op, a 429 whose body names no code a rate limit, a
    413 whose body names none a request over a cap, and a 422 whose body names none the
    op's refusal of its input. A call's idempotency key is sent in its
    `Idempotency-Key` header. A put_batch waits BATCH_TIMEOUT_S for its answer, any
    other op REQUEST_TIMEOUT_S; a request whose call names `timeout_s` ends by it, its
    connection, its body and its answer together. `sleep` waits out an answer that asks
    the caller to wait, once an op; an upload, whose body is a stream, is never sent
    again."""

    def __init__(
        self,
        *,
        origin: str,
        org: str,
        token: Callable[[], str],
        tls: ssl.SSLContext | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        super().__init__(org, sleep)
        self._token = token
        self._client = httpx.AsyncClient(
            base_url=origin,
            verify=tls if tls is not None else True,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            timeout=REQUEST_TIMEOUT_S,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _send(
        self, op: str, arguments: dict[str, Any], key: str, *, timeout_s: float | None = None
    ) -> tuple[dict[str, Any], bool]:
        # A bound the call names holds for the request whole, as its caller plans it; the
        # op's own bounds each wait for a connection or the next bytes.
        per_wait = timeout_s
        if per_wait is None:
            per_wait = BATCH_TIMEOUT_S if op == "put_batch" else REQUEST_TIMEOUT_S
        try:
            headers = {"Authorization": f"Bearer {self._token()}"}
            if key:
                headers["Idempotency-Key"] = key
            async with asyncio.timeout(timeout_s):
                response = await self._client.post(
                    f"/v1/{_OPS}{op}", json=arguments, headers=headers, timeout=per_wait
                )
        except (OSError, httpx.HTTPError):  # the token file, the connection or the bound
            raise LoomError("UNAVAILABLE") from None
        return _answered(response, 200)

    async def upload(
        self,
        *,
        namespace: str,
        source: str,
        claim: str,
        filename: str,
        content_type: str,
        sha256: str,
        size: int,
        chunks: AsyncIterator[bytes],
    ) -> dict[str, Any]:
        """Upload `size` bytes of `chunks` as the file `filename` under `claim`, which
        travels in a header. The query names the file only by its format
        (`claim_upload_name`). A refusal raises its `LoomError` at once, a wait asked as
        `RateLimited`; whatever `chunks` raises ends the upload short, and the server
        stores nothing of it."""
        query = {
            "org": self._org,
            "namespace": namespace,
            "filename": claim_upload_name(filename),
            "content_type": content_type,
            "sha256": sha256,
            "source": source,
        }
        try:
            headers = {
                "Authorization": f"Bearer {self._token()}",
                CLAIM_HEADER: claim,
                "Content-Length": str(size),
                "Content-Type": "application/octet-stream",
            }
            response = await self._client.post(
                "/v1/knowledge.upload",
                params=query,
                headers=headers,
                content=chunks,
                timeout=ORIGINAL_TIMEOUT_S,
            )
        except (OSError, httpx.HTTPError):  # the token file, or the connection
            raise LoomError("UNAVAILABLE") from None
        answer, refused = _answered(response, 201)
        if refused:
            # A wait asked is not sat out: the stream cannot be sent again.
            raise _refusal_error(answer)
        return answer


def _answered(response: httpx.Response, success: int) -> tuple[dict[str, Any], bool]:
    """An answer of status `success` and False, or the refusal's detail and True, as
    `_Ops._send` answers them."""
    status = response.status_code
    if status == 404:
        raise OpsUnavailable("UNKNOWN_OP")
    try:
        body = response.json()
    except ValueError:
        body = None
    if status == success:
        if not isinstance(body, dict):
            raise LoomError("UNREADABLE")
        return body, False
    detail = body.get("detail") if isinstance(body, dict) else None
    refusal = dict(detail) if isinstance(detail, dict) else {}
    if status in _UNCODED:
        refusal.setdefault("code", _UNCODED[status])
    hint = response.headers.get("Retry-After", "")
    if "retry_after_s" not in refusal and hint.isdecimal():
        refusal["retry_after_s"] = int(hint)
    return refusal, True
