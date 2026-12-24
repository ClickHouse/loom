"""Mapped live operations: each request runs one operation of a live profile, as one
tool call of the profile's protocol server or one HTTP request to its origin, for the
grant that names it.

The grant binds the request body by its digest, which is compared before anything else,
and the operation by the digest Loom approved: an operation the profile holds under
another definition is `refused: mapping_changed` and sends nothing. A tool is called
only once the server advertises it read-only under the definition the operation pins;
no other tool is ever called, whatever its hints say. An HTTP request goes to the
profile's origin alone (`upstream_http.PinnedOrigin`): each parameter is one encoded
path segment, a value that would read as a step up is refused, and no redirect is
followed.

The service keeps, indexes and logs nothing it reads: parameters, rows and the
credential leave only in the reply. It writes no log record at any level, since a
failure's text can carry a request's address and its values.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal
from urllib.parse import quote, urlencode
from uuid import UUID

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from jsonschema import Draft202012Validator

from . import budget
from ._mcp_transport import resolve_public_address
from ._syntax import canonical, loads_once, utf8_size
from .credential_store import CredentialRecord
from .direct_backend import CredentialStore, DirectBackend
from .live_profiles import LiveProfile
from .mapping import (
    PARAM,
    ColumnType,
    HttpCall,
    LiveOp,
    ToolCall,
    definition_digest,
    fill_typed,
    param_text,
)
from .mapping_read import at, found, size
from .protocol import LiveOpGrant, ReadGrantRefused, verify_live_op_grant
from .read_service import InvalidBody, ReadFailure, ReadLimits, ReadService
from .sync_types import ReaderError
from .upstream_http import PinnedOrigin, Resolver, Token, classify, is_path
from .upstream_mcp import McpSession

# Bytes of a live operation's request body: the watch route's bound.
MAX_LIVE_OP_BODY_BYTES: Final = 524_288
# The characters of the JSON an object or a list becomes in a `string` or `json` cell.
_CELL_JSON_CHARS: Final = 4096
# The longest wait a rate-limited reply names, in seconds.
_RETRY_AFTER_MAX_S: Final = 86_400
_ACCEPT: Final = {"json": "application/json", "text": "text/*"}

Scalar = str | int | float | bool | None
Status = Literal["ok", "cut_off", "refused", "rate_limited", "unavailable"]
Reason = Literal["bytes", "mapping_changed", "param_invalid", "upstream_error"]


@dataclass(frozen=True, repr=False)
class LiveOpAnswer:
    """What one live operation answers: its rows with `ok`, else the status and reason
    that say why there are none. `rate` holds the rate-limit headers of the upstream
    answer that carried the result, by the budget's allow-list."""

    request_id: UUID
    status: Status
    reason: Reason | None = None
    parameter: str | None = None
    retry_after_s: float | None = None
    columns: tuple[tuple[str, ColumnType], ...] = ()
    rows: tuple[tuple[Scalar, ...], ...] = ()
    truncated: bool = False
    rate: Mapping[str, str] = field(default_factory=dict)

    def wire(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "request_id": str(self.request_id),
            "reason": self.reason,
            "parameter": self.parameter,
            "retry_after_s": self.retry_after_s,
            "columns": [{"name": name, "type": kind} for name, kind in self.columns],
            "rows": [list(row) for row in self.rows],
            "truncated": self.truncated,
            "rate": dict(self.rate),
        }


@dataclass(frozen=True, repr=False)
class _Request:
    """What one operation sends, built from its parameters before any slot or
    credential is taken: the path and query and the JSON body of an HTTP request, or
    the arguments of a tool call."""

    target: str = ""
    body: Any = None
    arguments: dict[str, Any] = field(default_factory=dict)


class _ParamInvalid(Exception):
    def __init__(self, parameter: str | None) -> None:
        super().__init__("param_invalid")
        self.parameter = parameter


def _params(body: bytes) -> dict[str, Any]:
    """The parameters of a body `{"params": {...}}`, each key written once."""
    try:
        document = loads_once(body)
    except (ValueError, RecursionError):
        raise InvalidBody from None
    if type(document) is not dict or document.keys() != {"params"}:
        raise InvalidBody
    params = document["params"]
    if type(params) is not dict:
        raise InvalidBody
    return params


def _named(name: str) -> str | None:
    """A parameter's name as a refusal may carry it."""
    return name if len(name) <= 64 else None


def _check_params(schema: Mapping[str, Any], params: Mapping[str, Any]) -> None:
    """Refuse parameters the operation's schema does not admit, naming the first at
    fault: one it does not declare, a required one that is absent or None, or a value
    of another type or past a bound. A None value is an absent one."""
    properties: Mapping[str, Any] = schema["properties"]
    for name in sorted(params.keys() - properties.keys()):
        raise _ParamInvalid(_named(name))
    for name in schema.get("required", []):
        if params.get(name) is None:
            raise _ParamInvalid(_named(name))
    for name, value in params.items():
        if value is not None and not Draft202012Validator(properties[name]).is_valid(value):
            raise _ParamInvalid(_named(name))


def _segment(params: Mapping[str, Any], name: str) -> str:
    """A parameter as one encoded path segment. A `/` is encoded, so a value stays one
    segment; a value that is empty, or holds a `.` or `..` segment once decoded, is
    refused, since some upstreams decode `%2F` before they resolve a step up."""
    if params.get(name) is None:
        raise _ParamInvalid(_named(name))
    text = quote(param_text(params, name), safe="")
    if not text or not is_path(f"/{text}"):
        raise _ParamInvalid(_named(name))
    return text


def _request(op: LiveOp, params: Mapping[str, Any]) -> _Request:
    """What the operation sends for `params`, which met its schema."""
    call = op.call
    if isinstance(call, ToolCall):
        return _Request(arguments=fill_typed(call.arguments, params))
    path = "/" + "/".join(
        quote(part, safe="") if isinstance(part, str) else _segment(params, part[PARAM])
        for part in call.path
    )
    query = [
        (key, value if isinstance(value, str) else param_text(params, value[PARAM]))
        for key, value in call.query.items()
        if isinstance(value, str) or params.get(value[PARAM]) is not None
    ]
    target = f"{path}?{urlencode(query, quote_via=quote)}" if query else path
    if not is_path(target):
        # Each segment passed: only the whole request is past the bound of a path.
        raise _ParamInvalid(None)
    body = None if call.body is None else fill_typed(call.body, params)
    return _Request(target=target, body=body)


def _loads(text: str) -> Any:
    """`text` as JSON; `protocol` for text that is none, or that writes NaN or an
    infinity, which no reply can carry."""

    def refused(constant: str) -> Any:
        raise ValueError(constant)

    try:
        return json.loads(text, parse_constant=refused)
    except (ValueError, RecursionError):
        raise ReaderError("protocol") from None


def _value(structured: Any, texts: list[str], mode: str) -> Any:
    """The value an answer holds, read as the operation's `result` says: its structured
    content, its one text, or that text parsed as JSON."""
    if mode == "structured":
        if structured is None:
            raise ReaderError("protocol")
        return structured
    if len(texts) != 1:
        raise ReaderError("protocol")
    return texts[0] if mode == "text" else _loads(texts[0])


def _json_text(value: Any) -> str | None:
    """The compact JSON of `value`; None for a value no reply can carry."""
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (ValueError, RecursionError):
        return None
    return text if utf8_size(text) is not None else None


def _datetime(value: str) -> bool:
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _cell(value: Any, kind: ColumnType) -> Scalar:
    """`value` in a column of `kind`: kept when its JSON type is the column's, an
    object or a list as its compact JSON in a `string` or `json` column, and None for
    anything else."""
    if isinstance(value, dict | list):
        text = _json_text(value) if kind in ("string", "json") else None
        return None if text is None else text[:_CELL_JSON_CHARS]
    if isinstance(value, str):
        if utf8_size(value) is None or kind not in ("string", "json", "datetime"):
            return None
        return value if kind != "datetime" or _datetime(value) else None
    if isinstance(value, bool):
        return value if kind in ("boolean", "json") else None
    if isinstance(value, int):
        return value if kind in ("integer", "number", "json") else None
    if isinstance(value, float) and math.isfinite(value):
        return value if kind in ("number", "json") else None
    return None


def _column_value(element: Any, path: Any) -> Any:
    """The value at a column's path, None where the element holds none."""
    try:
        return found(element, path)
    except ReaderError:
        return None


def _rows(value: Any, op: LiveOp) -> tuple[list[tuple[Scalar, ...]], bool]:
    """The rows of a result: one an element of a list, else one for the value, at most
    `max_rows` of them (one for `get`), and whether more were there."""
    elements = value if isinstance(value, list) else [value]
    most = 1 if op.kind == "get" else op.max_rows
    kept = elements[:most]
    if not op.columns:
        return [(_json_text(element),) for element in kept], len(elements) > most
    rows = [
        tuple(_cell(_column_value(element, column.path), column.type) for column in op.columns)
        for element in kept
    ]
    return rows, len(elements) > most


def _encoded_size(value: Any) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    )


def _fitted(answer: LiveOpAnswer, rows: list[tuple[Scalar, ...]], limit: int) -> LiveOpAnswer:
    """`answer` with as many of `rows`, from the first, as keep its encoded reply within
    `limit` bytes; `truncated` when one was left out."""
    left = limit - _encoded_size(answer.wire())
    kept = 0
    for row in rows:
        # A row after the first is written after a comma.
        left -= _encoded_size(list(row)) + (1 if kept else 0)
        if left < 0:
            break
        kept += 1
    truncated = answer.truncated or kept < len(rows)
    return LiveOpAnswer(
        answer.request_id,
        answer.status,
        columns=answer.columns,
        rows=tuple(rows[:kept]),
        truncated=truncated,
        rate=answer.rate,
    )


def _retry_after(headers: Mapping[str, str]) -> float | None:
    """The wait a `Retry-After` header names in whole seconds, bounded; None for none."""
    value = headers.get("retry-after", "").strip()
    return float(min(int(value), _RETRY_AFTER_MAX_S)) if value.isdecimal() else None


def _bearer(value: str) -> Token:
    """The token of one call: read when the call was admitted, held in its frame."""

    async def token(_deadline: float) -> str:
        return value

    return token


def _service_token(
    record: CredentialRecord, profile: LiveProfile, worker_id: UUID, org: str
) -> str | None:
    """The token a service record sends to the profile's origin: a record written for
    this worker, the organization and the profile, owned by `service`; a `bearer` one
    for the profile's own audience, or an `anonymous` one where the profile names none."""
    binding = record.binding
    if (binding.worker_id, binding.org, binding.owner, binding.profile_digest) != (
        worker_id,
        org,
        "service",
        profile.digest,
    ):
        raise ReadFailure("denied")
    audience = profile.bearer_audience
    if record.auth == "anonymous" and audience is None:
        return None
    if record.auth == "bearer" and record.token is not None and audience is not None:
        if record.audience == audience:
            return record.token.get_secret_value()
    raise ReadFailure("denied")


class LiveOpService:
    """Runs the mapped live operations of `profiles`, a mapping by digest read on each
    call. `reads` lends its read slots, so a live operation counts against the bytes a
    worker admits at once; `limits` bounds its time. `transport` and `resolve` are what
    every upstream request is sent with and the origin's name resolved with."""

    def __init__(
        self,
        reads: ReadService,
        limits: ReadLimits,
        backend: DirectBackend,
        store: CredentialStore,
        profiles: Mapping[str, LiveProfile],
        *,
        issuer: str,
        worker_id: UUID,
        verifier: Ed25519PublicKey,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = resolve_public_address,
    ) -> None:
        self._reads, self._limits = reads, limits
        self._backend, self._store = backend, store
        self._profiles = profiles
        self._issuer, self._worker_id, self._verifier = issuer, worker_id, verifier
        self._transport, self._owns_transport = transport, transport is None
        self._resolve = resolve

    async def aclose(self) -> None:
        """Close the transport this service built. One it was given stays open."""
        if self._owns_transport and self._transport is not None:
            transport, self._transport = self._transport, None
            await transport.aclose()

    async def answer(self, token: str, body: bytes) -> LiveOpAnswer:
        """Run the operation the grant `token` names with the parameters `body` holds.
        A body whose digest is not the grant's raises `InvalidBody` before anything is
        read; a grant this worker does not serve raises `ReadFailure`."""
        try:
            grant, expires_at = verify_live_op_grant(
                token, issuer=self._issuer, worker_id=self._worker_id, key=self._verifier
            )
        except ReadGrantRefused:
            raise ReadFailure("denied") from None
        if not hmac.compare_digest(hashlib.sha256(body).hexdigest(), grant.body_sha256):
            raise InvalidBody
        binding = grant.binding
        profile = self._profiles.get(binding.profile_digest)
        if profile is None or binding.org not in profile.organizations:
            raise ReadFailure("denied")
        entry = profile.ops.get(grant.op)
        if entry is None or entry.op.credential_mode != grant.credential_mode:
            raise ReadFailure("denied")
        if not hmac.compare_digest(entry.sha256, grant.op_sha256):
            return LiveOpAnswer(grant.request_id, "refused", "mapping_changed")
        op = entry.op
        params = _params(body)
        try:
            _check_params(op.parameters, params)
            request = _request(op, params)
        except _ParamInvalid as invalid:
            return LiveOpAnswer(
                grant.request_id, "refused", "param_invalid", parameter=invalid.parameter
            )
        async with self._reads.slot(binding.org):
            deadline = asyncio.get_running_loop().time() + min(
                op.deadline_s, self._limits.timeout_seconds, expires_at - time.time()
            )
            try:
                async with asyncio.timeout_at(deadline):
                    sent = await self._credential(grant, profile)
                    return await self._run(grant, profile, op, request, sent, deadline)
            except TimeoutError:
                raise ReadFailure("timeout") from None

    async def _credential(self, grant: LiveOpGrant, profile: LiveProfile) -> str | None:
        """The token the operation is sent with, read for this call alone; None for an
        operation that sends none."""
        mode, org = grant.credential_mode, grant.binding.org
        if mode == "none":
            return None
        if mode == "service":
            connection = profile.service_records.get(org)
            if connection is None:
                raise ReadFailure("denied")
            record = await self._store.get(connection)
            return _service_token(record, profile, self._worker_id, org)
        account = grant.account
        if account is None or account.profile_digest != profile.account_profile:
            raise ReadFailure("denied")
        bearer = await self._backend.bearer_for(account)
        return None if bearer is None else bearer.token

    async def _run(
        self,
        grant: LiveOpGrant,
        profile: LiveProfile,
        op: LiveOp,
        request: _Request,
        sent: str | None,
        deadline: float,
    ) -> LiveOpAnswer:
        if self._transport is None:
            self._transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        origin = PinnedOrigin(profile.origin, self._transport, self._resolve, asyncio.sleep)
        token = None if sent is None else _bearer(sent)
        call = (
            self._tool(origin, profile, op, request, token, deadline)
            if isinstance(op.call, ToolCall)
            else self._http(origin, op, request, token, deadline)
        )
        try:
            value, rate = await call
            rows, truncated = _rows(value, op)
        except ReaderError as error:
            return _failed(grant.request_id, error)
        answer = LiveOpAnswer(
            grant.request_id,
            "ok",
            columns=tuple((c.name, c.type) for c in op.columns) or (("value", "json"),),
            truncated=truncated,
            rate=rate,
        )
        return _fitted(answer, rows, op.max_result_bytes)

    async def _tool(
        self,
        origin: PinnedOrigin,
        profile: LiveProfile,
        op: LiveOp,
        request: _Request,
        token: Token | None,
        deadline: float,
    ) -> tuple[Any, Mapping[str, str]]:
        """The operation's tool call, made only once the server advertises the tool
        read-only under the definition the operation pins; `mapping_changed` without a
        call otherwise. The one tool this calls is the operation's own."""
        call = op.call
        assert isinstance(call, ToolCall) and profile.mcp_path is not None  # parse_live_profile
        session = McpSession(
            origin,
            profile.mcp_path,
            token=token,
            limit=op.max_result_bytes,
            call_timeout_s=deadline - asyncio.get_running_loop().time(),
        )
        advertised = [tool for tool in await session.list_tools() if tool.name == call.tool]
        if (
            len(advertised) != 1
            or advertised[0].read_only is not True
            or definition_digest(advertised[0]) != call.definition_sha256
        ):
            raise ReaderError("mapping_changed")
        result = await session.call_tool(call.tool, request.arguments, deadline=deadline)
        if result.is_error:
            raise ReaderError("protocol")
        try:
            held = sum(map(size, result.texts))
            if result.structured is not None:
                held += len(canonical(result.structured))
        except (TypeError, ValueError):
            raise ReaderError("protocol") from None
        if held > op.max_result_bytes:
            raise ReaderError("too_large")
        value = _value(result.structured, result.texts, op.result)
        # The session keeps the headers of no answer but a refused one.
        return (value if op.result_path is None else at(value, op.result_path)), {}

    async def _http(
        self,
        origin: PinnedOrigin,
        op: LiveOp,
        request: _Request,
        token: Token | None,
        deadline: float,
    ) -> tuple[Any, Mapping[str, str]]:
        """The operation's one request to the profile's origin, which follows no
        redirect, and the value its answer holds with that answer's rate headers."""
        call = op.call
        assert isinstance(call, HttpCall)  # parse_live_profile
        answer = await origin.request(
            call.method,
            request.target,
            limit=op.max_result_bytes,
            deadline=deadline,
            headers={"accept": _ACCEPT[call.result], **call.headers},
            json_body=request.body,
            token=token,
        )
        if (refusal := classify(answer)) is not None:
            raise refusal
        try:
            text = answer.body.decode("utf-8")
        except UnicodeDecodeError:
            raise ReaderError("protocol") from None
        structured = _loads(text) if call.result == "json" else None
        value = _value(structured, [text], op.result)
        rate = dict(budget.observation(answer.status, answer.headers).headers)
        return (value if op.result_path is None else at(value, op.result_path)), rate


def _failed(request_id: UUID, error: ReaderError) -> LiveOpAnswer:
    """The answer to an upstream call that holds no value. A refusal of the account's
    credential or access, and the deadline, are the route's own statuses."""
    code = error.code
    if code == "rate_limited":
        observed = dict(error.observation.headers) if error.observation is not None else {}
        return LiveOpAnswer(
            request_id, "rate_limited", retry_after_s=_retry_after(observed), rate=observed
        )
    if code == "mapping_changed":
        return LiveOpAnswer(request_id, "refused", "mapping_changed")
    if code == "too_large":
        return LiveOpAnswer(request_id, "cut_off", "bytes")
    if code == "timeout":
        raise ReadFailure("timeout")
    if code == "reconnect_required":
        raise ReadFailure("reconnect")
    if code == "denied":
        raise ReadFailure("denied", upstream_access=True)
    return LiveOpAnswer(request_id, "unavailable", "upstream_error")
