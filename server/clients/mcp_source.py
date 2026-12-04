"""Bounded reads from an explicitly configured remote MCP source.

The caller owns connection authorization and secret storage. No remote hint grants
permission to call a tool, import a document, or share its contents.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, ExitStack
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit

import anyio
import httpx
from jsonschema import Draft202012Validator, SchemaError
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from pydantic import AnyUrl, Field, field_validator, model_validator
from referencing import Registry
from referencing.exceptions import Unresolvable

from server.core.diagnostics import private_work
from server.core.webhooks import pinned_target, tls

ErrorCode = Literal[
    "config", "unsupported", "denied", "protocol", "schema", "limit", "timeout", "closed"
]


class MCPSourceError(Exception):
    """Only a fixed code may cross the client boundary."""

    def __init__(self, code: ErrorCode) -> None:
        self.code = code
        super().__init__("MCP source " + code)


def _error_code(error: BaseException) -> ErrorCode:
    if isinstance(error, MCPSourceError):
        return error.code
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(error, McpError) and error.error.code == httpx.codes.REQUEST_TIMEOUT:
        return "timeout"
    if isinstance(error, BaseExceptionGroup):
        codes = {_error_code(child) for child in error.exceptions}
        priorities: tuple[ErrorCode, ...] = (
            "denied",
            "limit",
            "timeout",
            "schema",
            "unsupported",
            "closed",
        )
        for code in priorities:
            if code in codes:
                return code
    return "protocol"


def _guard_state(deadline: float, failure: ErrorCode | None, *, active: bool = True) -> None:
    if failure is not None:
        raise MCPSourceError(failure)
    if not active:
        raise MCPSourceError("closed")
    if asyncio.get_running_loop().time() >= deadline:
        raise MCPSourceError("timeout")


def _check_response(method: str, response: httpx.Response, body: bytes) -> None:
    status = response.status_code
    if response.is_redirect or status in {401, 403}:
        raise MCPSourceError("denied")
    if status == 405 and method in {"GET", "DELETE"}:
        return
    if method == "DELETE":
        # A server that already ended the session answers 404.
        if status not in {200, 204, 404}:
            raise MCPSourceError("protocol")
        return
    if method == "POST" and status in {200, 202}:
        message = types.JSONRPCMessage.model_validate_json(body).root
        if not isinstance(message, types.JSONRPCRequest):
            if status != 202:
                raise MCPSourceError("protocol")
            return
    if status != 200:
        raise MCPSourceError("protocol")
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    allowed = (
        {"text/event-stream"} if method == "GET" else {"application/json", "text/event-stream"}
    )
    if media not in allowed:
        raise MCPSourceError("protocol")


def _resource_uri(identity: str) -> AnyUrl:
    uri = AnyUrl(_string(identity))
    if str(uri) != identity or uri.username is not None or uri.password is not None:
        raise MCPSourceError("unsupported")
    return uri


def _check_row_uri(row: Any) -> None:
    # Check the spelling before the SDK converts the URI to AnyUrl.
    if isinstance(row, dict) and isinstance(row.get("uri"), str):
        _resource_uri(row["uri"])


def _check_resource_uris(rows: Any) -> Any:
    if isinstance(rows, list):
        for row in rows:
            _check_row_uri(row)
    return rows


class _ListResourcesResult(types.ListResourcesResult):
    # Rows whose URI the SDK would respell cannot be read, so they leave the page
    # and the page cannot claim to be complete.
    skipped_resources: int = Field(default=0, exclude=True)

    @model_validator(mode="before")
    @classmethod
    def _skip_respelled_uris(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        data = {key: value for key, value in data.items() if key != "skipped_resources"}
        rows = data.get("resources")
        if isinstance(rows, list):
            kept = []
            for row in rows:
                try:
                    _check_row_uri(row)
                except (MCPSourceError, ValueError):
                    continue
                kept.append(row)
            data["resources"], data["skipped_resources"] = kept, len(rows) - len(kept)
        return data


class _ReadResourceResult(types.ReadResourceResult):
    _check_uris = field_validator("contents", mode="before")(_check_resource_uris)


@dataclass(frozen=True)
class MCPLimits:
    timeout_seconds: float = 30
    request_seconds: float = 10
    max_pages: int = 8
    max_results: int = 100
    max_content_bytes: int = 1_000_000
    max_wire_bytes: int = 4_000_000
    max_requests: int = 64

    def __post_init__(self) -> None:
        for value, ceiling in ((self.timeout_seconds, 120), (self.request_seconds, 30)):
            if (
                type(value) not in (int, float)
                or not math.isfinite(value)
                or not 0 < value <= ceiling
            ):
                raise MCPSourceError("config")
        for value, ceiling in (
            (self.max_pages, 32),
            (self.max_results, 1000),
            (self.max_content_bytes, 4_000_000),
            (self.max_wire_bytes, 16_000_000),
            (self.max_requests, 256),
        ):
            if type(value) is not int or not 0 < value <= ceiling:
                raise MCPSourceError("config")


@dataclass(frozen=True, repr=False)
class MCPBearer:
    token: str
    audience: str


@dataclass(frozen=True, repr=False)
class MCPToolMapping:
    name: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]
    argument_name: str
    fixed_arguments: dict[str, Any] = field(default_factory=dict)
    items_path: tuple[str, ...] = ()
    id_path: tuple[str, ...] = ("id",)
    title_path: tuple[str, ...] | None = ("title",)
    text_path: tuple[str, ...] | None = ("text",)
    uri_path: tuple[str, ...] | None = ("uri",)
    revision_path: tuple[str, ...] | None = None
    cursor_argument: str | None = None
    next_cursor_path: tuple[str, ...] | None = None


@dataclass(frozen=True, repr=False)
class MCPSourceConfig:
    endpoint: str
    bearer_audience: str | None = None
    approved_tools: tuple[str, ...] = ()
    search: MCPToolMapping | None = None
    read: MCPToolMapping | None = None
    limits: MCPLimits = field(default_factory=MCPLimits)
    approved_resource_ids: tuple[str, ...] = ()


@dataclass(frozen=True, repr=False)
class MCPEvidence:
    resource_id: str
    uri: str
    title: str
    text: str = ""
    mime_type: str = "text/plain"
    revision: str | None = None
    receipt: MCPReadReceipt | None = None


@dataclass(frozen=True, repr=False)
class MCPReadReceipt:
    operation: Literal["resources/read", "tools/call"]
    requested_id: str
    content_sha256: str
    config_sha256: str


@dataclass(frozen=True, repr=False)
class MCPPage:
    items: tuple[MCPEvidence, ...]
    next_cursor: str | None
    complete: bool


@dataclass(frozen=True)
class MCPDiscovery:
    resources: bool
    tools: tuple[str, ...]


def _canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=True, allow_nan=False, separators=(",", ":"), sort_keys=True
        ).encode()
    except (ValueError, TypeError, RecursionError):
        raise MCPSourceError("schema") from None


def _json(value: Any, maximum: int) -> None:
    """Refuse a value that is not JSON or whose UTF-8 encoding exceeds `maximum` bytes."""
    try:
        size = len(
            json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        )
    except (ValueError, TypeError, RecursionError):
        raise MCPSourceError("schema") from None
    if size > maximum:
        raise MCPSourceError("limit")


def _string(value: Any, maximum: int = 2048) -> str:
    if not isinstance(value, str) or not value:
        raise MCPSourceError("schema")
    try:
        size = len(value.encode())
    except UnicodeEncodeError:
        raise MCPSourceError("schema") from None
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise MCPSourceError("schema")
    if size > maximum:
        raise MCPSourceError("limit")
    return value


def _endpoint_url(url: str) -> httpx.URL:
    try:
        _string(url)
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or "\\" in url
            or "%" in url
            or any(c.isspace() for c in url)
            or parts.port == 0
            or any(p in (".", "..") for p in parts.path.split("/"))
        ):
            raise MCPSourceError("config")
        # HTTPX must authorize the same ASCII hostname that it sends on the wire.
        return httpx.URL(url)
    except (httpx.InvalidURL, ValueError, UnicodeError):
        raise MCPSourceError("config") from None


def _origin(url: str) -> tuple[str, str, int]:
    endpoint = _endpoint_url(url)
    return endpoint.scheme, endpoint.raw_host.decode("ascii"), endpoint.port or 443


# This subset has no references, regular expressions or combinatorial validators.
# Size bounds are optional: every value is also capped by its byte budget.
_SCHEMA_KEYS = frozenset({"type", "enum", "const", "title", "description", "default"})
_SCHEMA_DIALECTS = frozenset(
    {"https://json-schema.org/draft/2020-12/schema", "http://json-schema.org/draft-07/schema#"}
)
_SCHEMA_TYPE_KEYS = {
    "object": {"properties", "required", "additionalProperties"},
    "array": {"items", "maxItems", "minItems"},
    "string": {"maxLength", "minLength"},
    "integer": {"minimum", "maximum"},
    "number": {"minimum", "maximum"},
    "boolean": set(),
    "null": set(),
}


def _schema(schema: dict[str, Any]) -> None:
    _json(schema, 16_384)
    remaining = 256

    def visit(node: Any, depth: int) -> None:
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > 8 or not isinstance(node, dict):
            raise MCPSourceError("schema")
        kind = node.get("type")
        if not isinstance(kind, str) or kind not in _SCHEMA_TYPE_KEYS:
            raise MCPSourceError("schema")
        if set(node) - (_SCHEMA_KEYS | _SCHEMA_TYPE_KEYS[kind]):
            raise MCPSourceError("schema")
        if node["type"] == "object":
            if not isinstance(node.get("additionalProperties", False), bool):
                raise MCPSourceError("schema")
            properties = node.get("properties", {})
            if not isinstance(properties, dict) or len(properties) > 32:
                raise MCPSourceError("schema")
            for name, child in properties.items():
                _string(name, 128)
                visit(child, depth + 1)
        if node["type"] == "array":
            if "maxItems" in node and (
                type(node["maxItems"]) is not int or not 0 <= node["maxItems"] <= 1000
            ):
                raise MCPSourceError("schema")
            visit(node.get("items"), depth + 1)
        if node["type"] == "string":
            if "maxLength" in node and (
                type(node["maxLength"]) is not int or not 0 <= node["maxLength"] <= 4_000_000
            ):
                raise MCPSourceError("schema")
        if "enum" in node and (not isinstance(node["enum"], list) or len(node["enum"]) > 32):
            raise MCPSourceError("schema")

    if not isinstance(schema, dict):
        raise MCPSourceError("schema")
    # A top-level dialect annotation is accepted; validation always uses 2020-12.
    body = {key: value for key, value in schema.items() if key != "$schema"}
    if "$schema" in schema and schema["$schema"] not in _SCHEMA_DIALECTS:
        raise MCPSourceError("schema")
    visit(body, 0)
    try:
        Draft202012Validator.check_schema(body)
    except (SchemaError, ValueError, TypeError, RecursionError):
        raise MCPSourceError("schema") from None


def _validate(schema: dict[str, Any], value: Any, maximum: int) -> None:
    _json(value, maximum)
    schema = {key: rule for key, rule in schema.items() if key != "$schema"}
    try:
        # An explicit empty registry never retrieves external schema resources.
        valid = Draft202012Validator(schema, registry=Registry()).is_valid(value)
    except Unresolvable:
        raise MCPSourceError("schema") from None
    if not valid:
        raise MCPSourceError("schema")


_MISSING_CURSOR = object()


def _path(
    value: Any, path: tuple[str, ...] | None, default: Any = "", *, optional: bool = False
) -> Any:
    if path is None:
        return default
    for key in path:
        if not isinstance(value, dict):
            raise MCPSourceError("schema")
        if key not in value:
            if optional:
                return default
            raise MCPSourceError("schema")
        value = value[key]
    return value


class _LimitedStream(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream, owner: _PinnedTransport) -> None:
        self.stream, self.owner = stream, owner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        try:
            async with asyncio.timeout_at(self.owner.deadline):
                self.owner._check_state()
                async for chunk in self.stream:
                    self.owner.received += len(chunk)
                    if self.owner.received > self.owner.limits.max_wire_bytes:
                        raise MCPSourceError("limit")
                    await self.owner._authorize()
                    yield chunk
        except Exception as error:  # noqa: BLE001 — only fixed diagnostics cross the transport boundary
            self.owner.failure = self.owner.failure or _error_code(error)
            raise MCPSourceError(self.owner.failure) from None

    async def aclose(self) -> None:
        # The SDK cancels its task group before joining HTTP stream finalizers.
        with anyio.CancelScope(shield=True):
            try:
                await self.stream.aclose()
            except Exception as error:  # noqa: BLE001 — the SDK must not log private finalizer errors
                self.owner.failure = self.owner.failure or _error_code(error)
                raise MCPSourceError(self.owner.failure) from None


class _PinnedTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        config: MCPSourceConfig,
        credential: MCPBearer | None,
        deadline: float,
        validate_access: Callable[[], Awaitable[None]],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        guard_tool_dispatch: Callable[[], None] | None = None,
    ) -> None:
        self.guard_tool_dispatch = guard_tool_dispatch
        self.endpoint = _endpoint_url(config.endpoint)
        self.credential, self.deadline, self.limits = credential, deadline, config.limits
        self.validate_access = validate_access
        self.inner = (
            transport
            if transport is not None
            else httpx.AsyncHTTPTransport(verify=tls(), retries=0, trust_env=False)
        )
        self.received, self.requests = 0, 0
        self.target: tuple[str, str, str] | None = None
        self.pin_lock = asyncio.Lock()
        self.failure: ErrorCode | None = None

    def _check_state(self) -> None:
        _guard_state(self.deadline, self.failure)

    async def _authorize(self) -> None:
        self._check_state()
        await self.validate_access()
        self._check_state()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._handle(request)
        except Exception as error:  # noqa: BLE001 — HTTP exceptions may contain upstream credentials
            self.failure = self.failure or _error_code(error)
            raise MCPSourceError(self.failure) from None

    def _check_tool_dispatch(self, method: str, body: bytes) -> None:
        if method == "POST" and body and self.guard_tool_dispatch is not None:
            message = types.JSONRPCMessage.model_validate_json(body).root
            if isinstance(message, types.JSONRPCRequest) and message.method == "tools/call":
                self.guard_tool_dispatch()

    async def _validated_response(
        self, method: str, response: httpx.Response, body: bytes
    ) -> httpx.Response:
        _check_response(method, response, body)
        # Reject compression so the wire budget bounds decoded protocol bytes.
        if response.headers.get("content-encoding", "identity") != "identity":
            raise MCPSourceError("protocol")
        if not isinstance(response.stream, httpx.AsyncByteStream):
            raise MCPSourceError("protocol")
        response.stream = _LimitedStream(response.stream, self)
        if method == "POST" and response.status_code == 202:
            async for chunk in response.stream:
                if chunk:
                    raise MCPSourceError("protocol")
            return httpx.Response(202, headers=response.headers, content=b"")
        return response

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        response: httpx.Response | None = None
        handed_off = False
        try:
            async with asyncio.timeout_at(self.deadline):
                self._check_state()
                if request.url != self.endpoint or request.method not in {"POST", "GET", "DELETE"}:
                    raise MCPSourceError("denied")
                # The closing DELETE ends the session, so it is outside the request
                # budget; the session deadline still bounds it.
                if request.method != "DELETE":
                    self.requests += 1
                    if self.requests > self.limits.max_requests:
                        raise MCPSourceError("limit")
                await self._authorize()
                if self.target is None:
                    async with self.pin_lock:
                        if self.target is None:
                            refusal, pinned, host, sni = await pinned_target(
                                str(self.endpoint), schemes=("https",)
                            )
                            if (
                                refusal
                                or host != self.endpoint.netloc.decode("ascii")
                                or sni != self.endpoint.raw_host.decode("ascii")
                            ):
                                raise MCPSourceError("denied")
                            self.target = pinned, host, sni
                pinned, host, sni = self.target
                # Construct an allowlist of protocol headers, never propagate inbound headers.
                headers = {
                    key: value
                    for key, value in request.headers.items()
                    if key
                    in {
                        "accept",
                        "content-type",
                        "mcp-session-id",
                        "mcp-protocol-version",
                        "last-event-id",
                        "mcp-method",
                        "mcp-name",
                    }
                }
                if any(len(v) > 2048 for v in headers.values()):
                    raise MCPSourceError("limit")
                headers.update({"host": host, "accept-encoding": "identity"})
                if self.credential is not None:
                    headers["authorization"] = "Bearer " + self.credential.token
                body = await request.aread()
                if len(body) > 32_768:
                    raise MCPSourceError("limit")
                timeout = dict(request.extensions.get("timeout", {}))
                if request.method == "GET":
                    # Only the server-to-client stream may stay quiet between requests;
                    # the session deadline ends it.
                    timeout["read"] = self.limits.timeout_seconds
                outgoing = httpx.Request(
                    request.method,
                    pinned,
                    headers=headers,
                    content=body,
                    extensions={"timeout": timeout, "sni_hostname": sni},
                )
                await self._authorize()
                self._check_tool_dispatch(request.method, body)
                response = await self.inner.handle_async_request(outgoing)
                await self._authorize()
                validated = await self._validated_response(request.method, response, body)
                handed_off = validated is response
                return validated
        except Exception as error:  # noqa: BLE001 — poison the session before awaiting private failure cleanup
            self.failure = self.failure or _error_code(error)
            raise MCPSourceError(self.failure) from None
        finally:
            if response is not None and not handed_off:
                # Leave the deadline scope before joining an unclaimed response's finalizer.
                with anyio.CancelScope(shield=True):
                    await response.aclose()

    async def aclose(self) -> None:
        await self.inner.aclose()


def _string_property(schema: dict[str, Any], name: str) -> bool:
    child = schema.get("properties", {}).get(name)
    return child is not None and child["type"] == "string"


def _validate_tool_mapping(mapping: MCPToolMapping) -> None:
    _string(mapping.name, 128)
    _string(mapping.argument_name, 128)
    _schema(mapping.input_schema)
    _schema(mapping.output_schema)
    if mapping.input_schema["type"] != "object" or mapping.output_schema["type"] != "object":
        raise MCPSourceError("config")
    if not isinstance(mapping.fixed_arguments, dict):
        raise MCPSourceError("config")
    # Every call sends a string argument, and the first page sends no cursor.
    if not _string_property(mapping.input_schema, mapping.argument_name):
        raise MCPSourceError("config")
    if mapping.cursor_argument is not None:
        _string(mapping.cursor_argument, 128)
        if not _string_property(
            mapping.input_schema, mapping.cursor_argument
        ) or mapping.cursor_argument in mapping.input_schema.get("required", []):
            raise MCPSourceError("config")
    # A cursor argument is only sent with a cursor the response path issued.
    if (mapping.cursor_argument is None) != (mapping.next_cursor_path is None):
        raise MCPSourceError("config")
    _json(mapping.fixed_arguments, 16_384)
    properties = mapping.input_schema.get("properties", {})
    if not set(mapping.fixed_arguments) <= set(properties) or not set(
        mapping.input_schema.get("required", [])
    ) <= {*mapping.fixed_arguments, mapping.argument_name}:
        raise MCPSourceError("config")
    for name, fixed in mapping.fixed_arguments.items():
        _validate(properties[name], fixed, 16_384)
    if mapping.argument_name in mapping.fixed_arguments or (
        mapping.cursor_argument is not None
        and (
            mapping.cursor_argument == mapping.argument_name
            or mapping.cursor_argument in mapping.fixed_arguments
        )
    ):
        raise MCPSourceError("config")
    for path in (
        mapping.items_path,
        mapping.id_path,
        mapping.title_path,
        mapping.text_path,
        mapping.uri_path,
        mapping.revision_path,
        mapping.next_cursor_path,
    ):
        if path is not None:
            if not isinstance(path, tuple) or len(path) > 8:
                raise MCPSourceError("config")
            for part in path:
                _string(part, 128)


def _schema_at(schema: dict[str, Any], path: tuple[str, ...]) -> dict[str, Any] | None:
    """The schema node at `path`, or None when the schema does not describe it. A path
    through a node that is not an object, or to a key a closed object leaves out, can
    never match a value."""
    node = schema
    for key in path:
        if node["type"] != "object":
            raise MCPSourceError("config")
        child = node.get("properties", {}).get(key)
        if child is None:
            if node.get("additionalProperties") is False:
                raise MCPSourceError("config")
            return None
        node = child
    return node


def _check_selectors(mapping: MCPToolMapping, *, rows: bool) -> None:
    """Refuses a mapping whose output schema pins a selector to a value evidence cannot
    use: a search's rows to a non-array, an id, text, URI or cursor to a non-string, or a
    revision to anything but a string or null. A title is not checked: a title evidence cannot
    use is replaced by the identity. Setup checks types and keys only: values, and any part
    the schema leaves undescribed, are checked on each reply."""
    document = _schema_at(mapping.output_schema, mapping.items_path)
    if document is not None and rows:
        if document["type"] != "array":
            raise MCPSourceError("config")
        document = document["items"]
    strings = [mapping.id_path, mapping.text_path, mapping.uri_path]
    targets: list[tuple[dict[str, Any] | None, tuple[str, ...], tuple[str, ...]]] = [
        (document, path, ("string",)) for path in strings if path is not None
    ]
    if mapping.revision_path is not None:
        targets.append((document, mapping.revision_path, ("string", "null")))
    if mapping.next_cursor_path is not None:
        # A cursor mapping whose schema can never issue a cursor never paginates.
        targets.append((mapping.output_schema, mapping.next_cursor_path, ("string",)))
    for base, path, kinds in targets:
        node = None if base is None else _schema_at(base, path)
        if node is not None and node["type"] not in kinds:
            raise MCPSourceError("config")


def _checked_configuration(
    config: MCPSourceConfig, credential: MCPBearer | None
) -> tuple[frozenset[str], str]:
    """The selected ids and configuration fingerprint. Any refusal raises `config`, since
    it is the operator's configuration, never the remote server."""
    try:
        origin = _origin(config.endpoint)
        if credential is None:
            if config.bearer_audience is not None:
                raise MCPSourceError("config")
        elif (
            config.bearer_audience is None
            or origin != _origin(config.bearer_audience)
            or credential.audience != config.bearer_audience
            or not isinstance(credential.token, str)
            or not 0 < len(credential.token) <= 8192
            or any(not 33 <= ord(c) <= 126 for c in credential.token)
        ):
            raise MCPSourceError("config")
        if len(config.approved_tools) > 2 or len(set(config.approved_tools)) != len(
            config.approved_tools
        ):
            raise MCPSourceError("config")
        mappings = [m for m in (config.search, config.read) if m is not None]
        if set(config.approved_tools) != {m.name for m in mappings}:
            raise MCPSourceError("config")
        read = config.read
        # A read makes one call and keeps its whole response, so it takes no cursor.
        if (
            read is not None
            and (
                not read.text_path
                or read.cursor_argument is not None
                or read.next_cursor_path is not None
            )
        ) or (config.search is not None and not config.search.items_path):
            raise MCPSourceError("config")
        # One tool has one advertised schema, so both mappings of a shared tool must
        # pin the same one.
        search = config.search
        if (
            search is not None
            and read is not None
            and search.name == read.name
            and _canonical_json((search.input_schema, search.output_schema))
            != _canonical_json((read.input_schema, read.output_schema))
        ):
            raise MCPSourceError("config")
        for mapping in mappings:
            _validate_tool_mapping(mapping)
        if search is not None:
            _check_selectors(search, rows=True)
        if read is not None:
            _check_selectors(read, rows=False)
        if len(config.approved_resource_ids) > config.limits.max_results:
            raise MCPSourceError("config")
        selected = frozenset(_string(identity) for identity in config.approved_resource_ids)
        if read is None:
            # Resource reads send each selected id as a URI, so it must keep its spelling.
            for identity in selected:
                try:
                    _resource_uri(identity)
                except ValueError:
                    raise MCPSourceError("config") from None
        else:
            # A mapped read sends each selected id as its argument, as `_tool` builds it.
            for identity in selected:
                arguments = {**read.fixed_arguments, read.argument_name: _string(identity, 4096)}
                _validate(read.input_schema, arguments, 32_768)
        # Every part of the configuration is bounded above, so its hash needs no cap.
        fingerprint = hashlib.sha256(_canonical_json(asdict(config))).hexdigest()
    except MCPSourceError:
        raise MCPSourceError("config") from None
    return selected, fingerprint


_T = TypeVar("_T")


class MCPSourceClient:
    """One owner-authorized, bounded session; resources and tools yield evidence."""

    def __init__(
        self,
        config: MCPSourceConfig,
        credential: MCPBearer | None,
        *,
        validate_access: Callable[[], Awaitable[None]],
        _transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = copy.deepcopy(config)
        self._test_transport = _transport
        self.credential = credential
        self.validate_access = validate_access
        self._selected_ids, self._config_sha256 = _checked_configuration(self._config, credential)
        self._privacy: ExitStack | None = None
        self._owner_task: asyncio.Task[None] | None = None
        self._ready: asyncio.Future[None] | None = None
        self._closing = False
        self._draining = False
        self._owner_failure: ErrorCode | None = None
        self._session: ClientSession | None = None
        self._transport: _PinnedTransport | None = None
        self._operation_failure: ErrorCode | None = None
        self._deadline = 0.0
        self._discovery: MCPDiscovery | None = None
        self._tools_supported = False
        self._tool_catalog_generation = 0
        self._tool_dispatch_lock = asyncio.Lock()
        self._tool_dispatch_generation: int | None = None
        self._pages, self._results = 0, 0
        # Each listing or search from its first page is a run. A cursor continues the
        # run that issued it last and can be used once; a run that issues one cursor
        # twice is looping. A new run may get the same cursors a server issued before.
        self._cursor_runs: dict[tuple[tuple[str, str], str], int] = {}
        self._run_cursors: list[set[str]] = []
        self._partial_runs: set[int] = set()
        self._resource_titles: dict[str, str] = {}

    def __repr__(self) -> str:
        return "MCPSourceClient(<redacted>)"

    @property
    def config(self) -> MCPSourceConfig:
        return copy.deepcopy(self._config)

    @property
    def config_sha256(self) -> str:
        return self._config_sha256

    def _with_receipt(
        self, evidence: MCPEvidence, operation: Literal["resources/read", "tools/call"]
    ) -> MCPEvidence:
        receipt = MCPReadReceipt(
            operation,
            evidence.resource_id,
            hashlib.sha256(evidence.text.encode()).hexdigest(),
            self.config_sha256,
        )
        return replace(evidence, receipt=receipt)

    def _check_state(self, *, require_session: bool = False) -> None:
        owner = self._owner_task
        # The lifecycle owner may perform SDK session termination during cleanup.
        lifecycle = not require_session and asyncio.current_task() is owner
        failure = self._operation_failure or (None if lifecycle else self._owner_failure)
        if failure is None and self._transport is not None:
            failure = self._transport.failure
        active = (
            owner is not None
            and not owner.done()
            and (not self._closing or lifecycle)
            and (not require_session or self._session is not None)
        )
        _guard_state(self._deadline, failure, active=active)

    async def _authorize(self) -> None:
        self._check_state()
        await self.validate_access()
        self._check_state()

    async def _transport_authorize(self) -> None:
        try:
            await self._authorize()
        except MCPSourceError as error:
            if (
                error.code == "closed"
                and self._closing
                and asyncio.current_task() is not self._owner_task
            ):
                # Pending SDK notifications stop without poisoning expected shutdown.
                raise asyncio.CancelledError from None
            raise

    async def __aenter__(self) -> MCPSourceClient:
        if self._owner_task is not None or self._deadline:
            raise MCPSourceError("closed")
        self._privacy = ExitStack()
        self._privacy.enter_context(private_work())
        loop = asyncio.get_running_loop()
        self._deadline = loop.time() + self._config.limits.timeout_seconds
        self._ready = loop.create_future()
        self._owner_task = asyncio.create_task(self._serve_session())
        try:
            await self._ready
            self._check_state(require_session=True)
            return self
        except asyncio.CancelledError:
            try:
                await self._close()
            except asyncio.CancelledError:
                pass
            finally:
                self._leave_private()
            raise
        except Exception as error:  # noqa: BLE001 — only fixed initialization failures reach callers
            try:
                await self._close()
            finally:
                self._leave_private()
            raise MCPSourceError(self._owner_failure or _error_code(error)) from None

    async def _serve_session(self) -> None:
        # SDK AnyIO scopes are entered and exited by this one lifecycle owner.
        with private_work():
            try:
                async with AsyncExitStack() as stack:
                    try:
                        async with asyncio.timeout_at(self._deadline):
                            await self._initialize(stack)
                            assert self._ready is not None
                            if not self._ready.done():
                                self._ready.set_result(None)
                            await asyncio.Future[None]()
                    except Exception as error:
                        self._owner_failure = self._lifecycle_failure(error)
                        raise
                    finally:
                        self._draining = True
            except (
                Exception,  # noqa: BLE001 — SDK lifecycle failures must remain fixed codes
                asyncio.CancelledError,
            ) as error:
                self._owner_failure = self._owner_failure or self._lifecycle_failure(error)
                if self._ready is not None and not self._ready.done():
                    self._ready.set_exception(MCPSourceError(self._owner_failure or "closed"))
            finally:
                self._session = None

    def _lifecycle_failure(self, error: BaseException) -> ErrorCode | None:
        if self._transport is not None and self._transport.failure is not None:
            return self._transport.failure
        if self._closing and isinstance(error, asyncio.CancelledError):
            return None
        return _error_code(error)

    async def _initialize(self, stack: AsyncExitStack) -> None:
        await self._authorize()
        transport = _PinnedTransport(
            self._config,
            self.credential,
            self._deadline,
            self._transport_authorize,
            transport=self._test_transport,
            guard_tool_dispatch=self._check_tool_generation,
        )
        self._transport = transport
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=transport,
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(self._config.limits.request_seconds),
            )
        )
        get_session_id: Callable[[], str | None] | None = None
        protocol_version: str | None = None

        async def terminate() -> None:
            if get_session_id is None or (session_id := get_session_id()) is None:
                return
            headers = {"mcp-session-id": session_id}
            if protocol_version is not None:
                headers["mcp-protocol-version"] = protocol_version
            await client.delete(self._config.endpoint, headers=headers)

        stack.push_async_callback(terminate)
        dispatch_stack = await stack.enter_async_context(AsyncExitStack())
        read, write, get_session_id = await dispatch_stack.enter_async_context(
            streamable_http_client(
                self._config.endpoint, http_client=client, terminate_on_close=False
            )
        )
        self._session = await dispatch_stack.enter_async_context(
            ClientSession(
                read,
                write,
                read_timeout_seconds=timedelta(seconds=self._config.limits.request_seconds),
                message_handler=self._message_handler,
            )
        )
        result = await self._session.initialize()
        protocol_version = str(result.protocolVersion)
        self._discovery = MCPDiscovery(result.capabilities.resources is not None, ())
        self._tools_supported = result.capabilities.tools is not None
        await self._authorize()

    async def _close(self) -> None:
        owner = self._owner_task
        if owner is None:
            return
        if not self._closing:
            self._closing = True
            # A deadline can start unwinding the SDK and HTTP pool before the caller joins.
            if not self._draining:
                owner.cancel()
        interrupted: asyncio.CancelledError | None = None
        while not owner.done():
            try:
                await asyncio.shield(owner)
            except asyncio.CancelledError as error:
                interrupted = interrupted or error
        if not owner.cancelled():
            owner.result()
        if interrupted is not None:
            raise interrupted

    def _leave_private(self) -> None:
        privacy, self._privacy = self._privacy, None
        if privacy is not None:
            privacy.close()

    async def __aexit__(self, exc_type: Any, error: BaseException | None, traceback: Any) -> None:
        try:
            await self._close()
            failure = self._owner_failure
            if error is None and failure is not None and self._operation_failure is None:
                raise MCPSourceError(failure)
        finally:
            self._leave_private()

    async def _message_handler(self, message: Any) -> None:
        if isinstance(message, Exception):
            assert self._transport is not None
            self._transport.failure = self._transport.failure or _error_code(message)
        elif isinstance(message, types.ServerNotification) and isinstance(
            message.root, types.ToolListChangedNotification
        ):
            self._tool_catalog_generation += 1

    async def _run(
        self, action: Callable[[ClientSession], Awaitable[_T]], *, pins_tools: bool = False
    ) -> _T:
        with private_work():
            return await self._execute(action, pins_tools=pins_tools)

    async def _execute(
        self, action: Callable[[ClientSession], Awaitable[_T]], *, pins_tools: bool
    ) -> _T:
        generation = self._tool_catalog_generation
        try:
            self._check_state(require_session=True)
            async with asyncio.timeout_at(self._deadline):
                await self._authorize()
                self._check_state(require_session=True)
                assert self._session is not None
                result = await action(self._session)
                await self._authorize()
                self._check_state(require_session=True)
                if pins_tools and generation != self._tool_catalog_generation:
                    raise MCPSourceError("schema")
                return result
        except (
            Exception,  # Terminal refusals must drain owned HTTP work before returning.
            asyncio.CancelledError,
        ) as error:
            if isinstance(error, asyncio.CancelledError):
                code: ErrorCode = (
                    self._owner_failure
                    or (self._transport.failure if self._transport else None)
                    or "closed"
                )
            elif isinstance(error, MCPSourceError):
                code = error.code
            else:
                code = (self._transport.failure if self._transport else None) or _error_code(error)
            code = self._operation_failure or code
            self._operation_failure = code
            try:
                await self._close()
            except asyncio.CancelledError:
                if not isinstance(error, asyncio.CancelledError):
                    raise
            if isinstance(error, asyncio.CancelledError):
                raise
            raise MCPSourceError(code) from None

    async def discover(self) -> MCPDiscovery:
        async def action(session: ClientSession) -> MCPDiscovery:
            approved = set(self._config.approved_tools)
            found: set[str] = set()
            cursor: str | None = None
            seen: set[str] = set()
            if approved:
                if not self._tools_supported:
                    raise MCPSourceError("unsupported")
                generation = self._tool_catalog_generation
                for _ in range(self._config.limits.max_pages):
                    result = await session.list_tools(
                        params=types.PaginatedRequestParams(cursor=cursor)
                    )
                    if generation != self._tool_catalog_generation:
                        raise MCPSourceError("schema")
                    if len(result.tools) > self._config.limits.max_results:
                        raise MCPSourceError("limit")
                    for tool in result.tools:
                        if tool.name in seen:
                            raise MCPSourceError("schema")
                        seen.add(tool.name)
                        if tool.name not in approved:
                            continue
                        for mapping in (self._config.search, self._config.read):
                            if mapping is not None and mapping.name == tool.name:
                                if _canonical_json(
                                    (tool.inputSchema, tool.outputSchema)
                                ) != _canonical_json((mapping.input_schema, mapping.output_schema)):
                                    raise MCPSourceError("schema")
                        found.add(tool.name)
                    if len(seen) > self._config.limits.max_results:
                        raise MCPSourceError("limit")
                    cursor = result.nextCursor
                    if cursor is None:
                        break
                    _string(cursor)
                else:
                    raise MCPSourceError("limit")
                if found != approved:
                    raise MCPSourceError("unsupported")
            assert self._discovery is not None
            self._discovery = MCPDiscovery(self._discovery.resources, tuple(sorted(found)))
            return self._discovery

        return await self._run(action, pins_tools=bool(self._config.approved_tools))

    def _page_start(self, cursor: str | None, scope: tuple[str, str]) -> int:
        """The run this page belongs to."""
        if cursor is None:
            run = len(self._run_cursors)
            self._run_cursors.append(set())
        else:
            _string(cursor)
            found = self._cursor_runs.pop((scope, cursor), None)
            if found is None:
                raise MCPSourceError("denied")
            run = found
        self._pages += 1
        if self._pages > self._config.limits.max_pages:
            raise MCPSourceError("limit")
        return run

    def _page(
        self,
        items: list[MCPEvidence],
        cursor: str | None,
        scope: tuple[str, str],
        run: int,
        *,
        complete: bool,
    ) -> MCPPage:
        self._results += len(items)
        if self._results > self._config.limits.max_results:
            raise MCPSourceError("limit")
        if cursor is not None:
            _string(cursor)
            if cursor in self._run_cursors[run]:
                raise MCPSourceError("protocol")
            self._run_cursors[run].add(cursor)
            # A cursor another run still holds is taken over with that run's partial state.
            if self._cursor_runs.get((scope, cursor)) in self._partial_runs:
                self._partial_runs.add(run)
            self._cursor_runs[scope, cursor] = run
        return MCPPage(
            tuple(items), cursor, complete and run not in self._partial_runs and cursor is None
        )

    async def list_resources(self, cursor: str | None = None) -> MCPPage:
        async def action(session: ClientSession) -> MCPPage:
            if self._discovery is None or not self._discovery.resources:
                raise MCPSourceError("unsupported")
            run = self._page_start(cursor, ("resources", ""))
            result = await session.send_request(
                types.ClientRequest(
                    types.ListResourcesRequest(params=types.PaginatedRequestParams(cursor=cursor))
                ),
                _ListResourcesResult,
            )
            items = []
            for resource in result.resources:
                identity = _string(str(resource.uri))
                try:
                    title = _string(resource.title or resource.name)
                except MCPSourceError:
                    # A title Loom cannot show is replaced by the identity, not ending the page.
                    title = identity
                items.append(MCPEvidence(identity, identity, title))
                self._resource_titles[identity] = title
            # A row left out of any page of a listing leaves the rest of that run partial.
            if result.skipped_resources:
                self._partial_runs.add(run)
            return self._page(items, result.nextCursor, ("resources", ""), run, complete=True)

        return await self._run(action)

    def _check_tool_generation(self) -> None:
        if self._tool_dispatch_generation != self._tool_catalog_generation:
            raise MCPSourceError("schema")

    async def _tool(
        self, session: ClientSession, mapping: MCPToolMapping, value: str, cursor: str | None = None
    ) -> Any:
        generation = self._tool_catalog_generation
        discovery = await self.discover()
        if generation != self._tool_catalog_generation or mapping.name not in discovery.tools:
            raise MCPSourceError("schema")
        arguments = dict(mapping.fixed_arguments)
        arguments[mapping.argument_name] = _string(value, 4096)
        if cursor is not None:
            # The mapping check pairs a cursor argument with a cursor path, so only a
            # mapping that issues cursors receives one.
            assert mapping.cursor_argument is not None
            arguments[mapping.cursor_argument] = cursor
        _validate(mapping.input_schema, arguments, 32_768)
        async with self._tool_dispatch_lock:
            self._check_state(require_session=True)
            self._tool_dispatch_generation = generation
            try:
                self._check_tool_generation()
                # Not `call_tool`, which validates the whole output on the event loop
                # before any size check.
                result = await session.send_request(
                    types.ClientRequest(
                        types.CallToolRequest(
                            params=types.CallToolRequestParams(
                                name=mapping.name, arguments=arguments
                            )
                        )
                    ),
                    types.CallToolResult,
                )
            finally:
                self._tool_dispatch_generation = None
        if generation != self._tool_catalog_generation:
            raise MCPSourceError("schema")
        if result.isError or result.structuredContent is None:
            raise MCPSourceError("protocol")
        # The size check runs first; validating megabytes then takes seconds, so it runs
        # off the event loop.
        await asyncio.to_thread(
            _validate,
            mapping.output_schema,
            result.structuredContent,
            self._config.limits.max_content_bytes,
        )
        return result.structuredContent

    def _evidence(self, value: Any, mapping: MCPToolMapping) -> MCPEvidence:
        identity = _string(_path(value, mapping.id_path))
        try:
            title = _string(_path(value, mapping.title_path, identity))
        except MCPSourceError:
            # A title Loom cannot show is replaced by the identity, as in a listing.
            title = identity
        text = _path(value, mapping.text_path)
        if not isinstance(text, str):
            raise MCPSourceError("schema")
        if len(text.encode()) > self._config.limits.max_content_bytes:
            raise MCPSourceError("limit")
        uri = _string(_path(value, mapping.uri_path, identity))
        try:
            citation = urlsplit(uri)
            if citation.username is not None or citation.password is not None:
                raise MCPSourceError("schema")
        except ValueError:
            raise MCPSourceError("schema") from None
        revision = _path(value, mapping.revision_path, None)
        if revision is not None:
            revision = _string(revision)
        return MCPEvidence(identity, uri, title, text, revision=revision)

    async def search(self, query: str, cursor: str | None = None) -> MCPPage:
        async def action(session: ClientSession) -> MCPPage:
            mapping = self._config.search
            if mapping is None:
                raise MCPSourceError("unsupported")
            run = self._page_start(cursor, ("search", query))
            result = await self._tool(session, mapping, query, cursor)
            rows = _path(result, mapping.items_path)
            if not isinstance(rows, list):
                raise MCPSourceError("schema")
            items = [self._evidence(row, mapping) for row in rows]
            next_cursor = _path(result, mapping.next_cursor_path, _MISSING_CURSOR, optional=True)
            return self._page(
                items,
                None if next_cursor is _MISSING_CURSOR else _string(next_cursor),
                ("search", query),
                run,
                # Without a cursor mapping a page cannot show that it is the last.
                complete=mapping.next_cursor_path is not None,
            )

        return await self._run(action, pins_tools=self._config.search is not None)

    async def read(self, resource_id: str) -> MCPEvidence:
        async def action(session: ClientSession) -> MCPEvidence:
            identity = _string(resource_id)
            if identity not in self._selected_ids:
                raise MCPSourceError("denied")
            if self._config.read is not None:
                result = await self._tool(session, self._config.read, identity)
                evidence = self._evidence(
                    _path(result, self._config.read.items_path), self._config.read
                )
                if evidence.resource_id != identity:
                    raise MCPSourceError("protocol")
                return self._with_receipt(evidence, "tools/call")
            if self._discovery is None or not self._discovery.resources:
                raise MCPSourceError("unsupported")
            result = await session.send_request(
                types.ClientRequest(
                    types.ReadResourceRequest(
                        params=types.ReadResourceRequestParams(uri=_resource_uri(identity))
                    )
                ),
                _ReadResourceResult,
            )
            if not result.contents or len(result.contents) > self._config.limits.max_results:
                raise MCPSourceError("limit")
            texts: list[str] = []
            size = 0
            mime_type = result.contents[0].mimeType or "text/plain"
            for content in result.contents:
                if (
                    not isinstance(content, types.TextResourceContents)
                    or str(content.uri) != identity
                ):
                    raise MCPSourceError("unsupported")
                if (content.mimeType or "text/plain") != mime_type:
                    raise MCPSourceError("unsupported")
                size += len(content.text.encode()) + bool(texts)
                if size > self._config.limits.max_content_bytes:
                    raise MCPSourceError("limit")
                texts.append(content.text)
            return self._with_receipt(
                MCPEvidence(
                    identity,
                    identity,
                    self._resource_titles.get(identity, identity),
                    "\n".join(texts),
                    _string(mime_type, 128),
                ),
                "resources/read",
            )

        return await self._run(action, pins_tools=self._config.read is not None)
