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

The service keeps, indexes and logs nothing it reads: parameters and rows leave only in
the reply, and a credential only in the upstream request. The one thing it holds past a
call is the token it mints from a profile's `credential` block, in this process's memory
until its refresh (`client_credentials.TokenSource`). It writes no log record at any
level, since a failure's text can carry a request's address and its values.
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
from urllib.parse import quote
from uuid import UUID

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import budget
from ._mcp_transport import resolve_public_address
from ._syntax import loads_once, utf8_size
from .client_credentials import ClientCredentials, TokenSource
from .credential_store import CredentialRecord
from .direct_backend import CredentialStore, DirectBackend
from .live_profiles import LiveOpEntry, LiveProfile
from .mapping import (
    PARAM,
    ColumnType,
    HttpCall,
    LiveOp,
    PathSpec,
    ToolCall,
    definition_digest,
    fill_typed,
)
from .mapping_read import (
    at,
    found,
    placeholder_text,
    request_headers,
    request_target,
    result_value,
    sized,
)
from .protocol import LiveOpGrant, ReadGrantRefused, verify_live_op_grant
from .read_service import (
    MAX_ADMITTED_WIRE_BYTES,
    InvalidBody,
    ReadFailure,
    ReadLimits,
    ReadService,
)
from .sync_types import ReaderError
from .upstream_http import (
    PinnedOrigin,
    Resolver,
    SiteTransport,
    Spacing,
    Token,
    classify,
    is_path,
)
from .upstream_mcp import McpSession

# Bytes of a live operation's request body: the watch route's bound.
MAX_LIVE_OP_BODY_BYTES: Final = 524_288
# The characters of the JSON text a declared column's cell holds: any value in a `json`
# column, an object or a list in a `string` one. Longer text leaves the cell null and
# the reply `truncated`.
_CELL_JSON_CHARS: Final = 4096
# The longest wait a rate-limited reply names, in seconds.
_RETRY_AFTER_MAX_S: Final = 86_400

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


def _check_params(entry: LiveOpEntry, params: Mapping[str, Any]) -> None:
    """Refuse parameters the operation's schema does not admit, naming the first at
    fault: one it does not declare, a required one that is absent or None, or a value
    of another type or past a bound. A None value is an absent one."""
    validators = entry.validators
    unknown = sorted(params.keys() - validators.keys())
    if unknown:
        raise _ParamInvalid(_named(unknown[0]))
    for name in entry.op.parameters.get("required", []):
        if params.get(name) is None:
            raise _ParamInvalid(_named(name))
    for name, value in params.items():
        if value is None:
            continue
        # NaN passes `minimum` and `maximum`, and no JSON writes it.
        finite = not isinstance(value, float) or math.isfinite(value)
        if not finite or not validators[name].is_valid(value):
            raise _ParamInvalid(_named(name))


def _check_segment(params: Mapping[str, Any], name: str) -> None:
    """Refuse a path parameter that is not one segment once encoded: an absent or empty
    one, or one that holds a `.` or `..` segment once decoded, since some upstreams
    decode `%2F` before they resolve a step up. A `/` is encoded, so it stays inside."""
    value = params.get(name)
    if value is None or value == "":
        raise _ParamInvalid(_named(name))
    if not is_path("/" + quote(placeholder_text(value), safe="")):
        raise _ParamInvalid(_named(name))


def _request(op: LiveOp, params: Mapping[str, Any]) -> _Request:
    """What the operation sends for `params`, which met its schema: each parameter goes
    in as it was sent, and only an absent or None one is left out."""
    call = op.call
    if isinstance(call, ToolCall):
        return _Request(arguments=fill_typed(call.arguments, params))
    for part in call.path:
        if not isinstance(part, str):
            _check_segment(params, part[PARAM])
    target = request_target(call, params, PARAM, keep_empty=True)
    if not is_path(target):
        # Each segment passed: only the whole request is past the bound of a path.
        raise _ParamInvalid(None)
    body = None if call.body is None else fill_typed(call.body, params)
    return _Request(target=target, body=body)


def _json(text: str) -> Any:
    """`text` as JSON, None for text that is none."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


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


class _Cut:
    """A cell whose JSON text is past its bound."""


_CUT: Final = _Cut()


def _json_cell(value: Any, bound: int | None) -> str | _Cut | None:
    """`value` as a `json` cell: its compact JSON text, whatever its type, so a string
    and the object its text spells stay apart. None for no value, a JSON null included,
    or one no reply can carry, and `_CUT` for text past `bound` characters."""
    if value is None:
        return None
    text = _json_text(value)
    return _CUT if text is not None and bound is not None and len(text) > bound else text


def _cell(value: Any, kind: ColumnType) -> Scalar | _Cut:
    """`value` in a declared column of `kind`. A `json` cell is its value's JSON text,
    and a `string` cell holds a string as it is and an object or a list as its JSON
    text, each within `_CELL_JSON_CHARS`. Any other cell keeps a value of its column's
    JSON type, and None stands for a value of another type."""
    if kind == "json" or (kind == "string" and isinstance(value, dict | list)):
        return _json_cell(value, _CELL_JSON_CHARS)
    if isinstance(value, str):
        if utf8_size(value) is None or kind not in ("string", "datetime"):
            return None
        return value if kind == "string" or _datetime(value) else None
    if isinstance(value, bool):
        return value if kind == "boolean" else None
    if isinstance(value, int):
        return value if kind in ("integer", "number") else None
    if isinstance(value, float) and math.isfinite(value):
        return value if kind == "number" else None
    return None


def _column_value(element: Any, path: PathSpec) -> Any:
    """The value at a column's path, None where the element holds none."""
    try:
        return found(element, path)
    except ReaderError:
        return None


def _rows(value: Any, op: LiveOp) -> tuple[list[tuple[Scalar, ...]], bool]:
    """The rows of a result: one an element of a list, else one for the value, at most
    `max_rows` of them (one for `get`), and whether more were there or a cell's JSON
    text was past its bound. With no columns, a row's one `json` cell holds the whole
    element, bounded only by the reply's bytes."""
    elements = value if isinstance(value, list) else [value]
    most = 1 if op.kind == "get" else op.max_rows
    truncated = len(elements) > most
    rows: list[tuple[Scalar, ...]] = []
    for element in elements[:most]:
        cells = (
            [_cell(_column_value(element, column.path), column.type) for column in op.columns]
            if op.columns
            else [_json_cell(element, None)]
        )
        if any(isinstance(cell, _Cut) for cell in cells):
            truncated = True
        rows.append(tuple(None if isinstance(cell, _Cut) else cell for cell in cells))
    return rows, truncated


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


def _fixed_token(value: str) -> Token:
    """The token of one call: read when the call was admitted, held in its frame. It is
    the answer after a 401 too, so a refused call is not sent again."""

    async def token(deadline: float, refused: str = "", /) -> str:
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
    call. `reads` lends its read slots, and an operation reads at most a slot's share of
    `MAX_ADMITTED_WIRE_BYTES`: an HTTP request its `max_result_bytes`, and a tool call
    the share itself, its tool listing included. `limits` bounds its time. `transport`
    and `resolve` are what every upstream request and token mint is sent with and the
    origin's and the token endpoint's names resolved with."""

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
        self._wire_bytes = MAX_ADMITTED_WIRE_BYTES // limits.concurrent
        self._backend, self._store = backend, store
        self._profiles = profiles
        self._issuer, self._worker_id, self._verifier = issuer, worker_id, verifier
        self._transport = SiteTransport(transport)
        self._resolve = resolve
        # The token source of each profile with a credential block, by digest: built at
        # its first call, then shared by every call of the process.
        self._tokens: dict[str, TokenSource] = {}

    async def aclose(self) -> None:
        """Close the transport this service built. One it was given stays open."""
        await self._transport.aclose()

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
            _check_params(entry, params)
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
                    credential = await self._credential(grant, profile)
                    return await self._run(grant, profile, op, request, credential, deadline)
            except TimeoutError:
                raise ReadFailure("timeout") from None

    async def _credential(
        self, grant: LiveOpGrant, profile: LiveProfile
    ) -> Token | Mapping[str, str] | None:
        """The token the operation is sent with, or the headers it sends in place of
        one; None for an operation that sends none. A record or an account is read for
        this call alone. A `service` operation of a profile with a credential block
        reads no record: it is sent with the profile's token source, which mints a token
        at the first request, again at the token's refresh time, and once more when the
        origin answers 401 to it. One of a profile with service headers is sent with
        those headers alone (`_service_headers`)."""
        mode, org = grant.credential_mode, grant.binding.org
        if mode == "none":
            return None
        if mode == "service" and profile.credential is not None:
            return self._token_source(profile.digest, profile.credential)
        if mode == "service" and profile.service_headers:
            return await self._service_headers(profile, org)
        if mode == "service":
            connection = profile.service_records.get(org)
            if connection is None:
                raise ReadFailure("denied")
            record = await self._store.get(connection)
            sent = _service_token(record, profile, self._worker_id, org)
        else:
            account = grant.account
            if account is None or account.profile_digest != profile.account_profile:
                raise ReadFailure("denied")
            bearer = await self._backend.bearer_for(account)
            sent = None if bearer is None else bearer.token
        return None if sent is None else _fixed_token(sent)

    async def _service_headers(self, profile: LiveProfile, org: str) -> dict[str, str]:
        """Each service header of the profile with the token of the record it names for
        `org`, read through the service record rules (`_service_token`). Every record is
        read before anything is sent, so a missing, refused or expired one sends
        nothing."""
        headers: dict[str, str] = {}
        for name, records in profile.service_headers.items():
            connection = records.get(org)
            if connection is None:
                raise ReadFailure("denied")
            record = await self._store.get(connection)
            token = _service_token(record, profile, self._worker_id, org)
            # Never None: the profile names a bearer audience, for which `_service_token`
            # refuses an `anonymous` record.
            if token is None:
                raise ReadFailure("denied")
            headers[name] = token
        return headers

    def _token_source(self, digest: str, credential: ClientCredentials) -> TokenSource:
        """The process's one token source of the profile `digest` names, whose digest
        covers its credential block."""
        tokens = self._tokens.get(digest)
        if tokens is None:
            tokens = TokenSource(credential, transport=self._transport.get(), resolve=self._resolve)
            self._tokens[digest] = tokens
        return tokens

    async def _run(
        self,
        grant: LiveOpGrant,
        profile: LiveProfile,
        op: LiveOp,
        request: _Request,
        credential: Token | Mapping[str, str] | None,
        deadline: float,
    ) -> LiveOpAnswer:
        origin = PinnedOrigin(profile.origin, self._transport.get(), self._resolve, asyncio.sleep)
        # Service headers go in place of a bearer token, never beside one.
        headers = credential if isinstance(credential, Mapping) else None
        token = None if isinstance(credential, Mapping) else credential
        call = (
            self._tool(origin, profile, op, request, token, headers, deadline)
            if isinstance(op.call, ToolCall)
            else self._http(origin, op, request, token, headers, deadline)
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
        headers: Mapping[str, str] | None,
        deadline: float,
    ) -> tuple[Any, Mapping[str, str]]:
        """The operation's tool call, made only once the server advertises the tool
        read-only under the definition the operation pins; `mapping_changed` without a
        call otherwise. The one tool this calls is the operation's own. The server's own
        refusal keeps its code, so its 403 is the account's `denied`."""
        call = op.call
        assert isinstance(call, ToolCall) and profile.mcp_path is not None  # parse_live_profile
        session = McpSession(
            origin,
            profile.mcp_path,
            token=token,
            credential_headers=headers,
            limit=op.max_result_bytes,
            # One call, which the read slot bounds: no pace, and each request ends by
            # the call's deadline, at most `deadline_s` away.
            spacing=Spacing(),
            keep_refusals=True,
            wire_bytes=self._wire_bytes,
        )
        advertised = [
            tool for tool in await session.list_tools(deadline=deadline) if tool.name == call.tool
        ]
        if (
            len(advertised) != 1
            or advertised[0].read_only is not True
            or definition_digest(advertised[0]) != call.definition_sha256
        ):
            raise ReaderError("mapping_changed")
        result = await session.call_tool(call.tool, request.arguments, deadline=deadline)
        if result.is_error:
            raise ReaderError("protocol")
        sized(result, op.max_result_bytes)
        value = result_value(result.structured, result.texts, op.result)
        # The session keeps the headers of no answer but a refused one.
        return (value if op.result_path is None else at(value, op.result_path)), {}

    async def _http(
        self,
        origin: PinnedOrigin,
        op: LiveOp,
        request: _Request,
        token: Token | None,
        headers: Mapping[str, str] | None,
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
            headers=request_headers(call),
            json_body=request.body,
            token=token,
            credential_headers=headers,
        )
        if (refusal := classify(answer)) is not None:
            raise refusal
        try:
            text = answer.body.decode("utf-8")
        except UnicodeDecodeError:
            raise ReaderError("protocol") from None
        structured = _json(text) if call.result == "json" else None
        value = result_value(structured, [text], op.result)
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
