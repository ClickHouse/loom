"""The mapped reader's HTTP transport: each call of a mapping is one request to the
profile's origin, `{"reader": "http_mapped", "origin": ..., "mapping": {...}}`, which
the profile's credential reaches alone.

A request is the one the mapping pins: its method, its path parts and query keys, its
fixed headers and its body, with only the mapping's placeholders filled in. A POST goes
only where the mapping marks it a read. An answer keeps its class: a rate limit and an
outage end the turn, and a denial or a missing document costs that document
(`upstream_http.classify`). The error states of the mapping are matched first, against
the answer's status of 400 or more as its error flag and its body as its one text.

A mapping's `api_version` is read from the answer header it names on every answer that
carries it, or from its JSON path in the first success of its binding in a turn whose
body is JSON, where a version that is missing reads as none; before anything else of the
answer. A `request_header` asks every request for that version.
"""

from __future__ import annotations

import json
import re
from collections import abc
from typing import Any, Final
from urllib.parse import quote, urlencode, urljoin

import httpx

from ..mapping import PLACEHOLDER, Call, HttpCall, Mapping, fill
from ..mapping_read import found, transport
from ..sync_types import ReaderError
from ..upstream_http import Answer, PinnedOrigin, Token, classify
from .mapped import MappedSite, Reply, check_version

_ACCEPT: Final = {"json": "application/json", "text": "text/*"}
# One `<target>; parameters` entry of a `Link` header, and its relation types.
_LINK: Final = re.compile(r"<([^>]*)>([^<]*)")
_REL: Final = re.compile(r";\s*rel\s*=\s*(?:\"([^\"]*)\"|([^\s;,]+))", re.IGNORECASE)


def _text(value: Any) -> str:
    """A placeholder's value as a request writes it: a string as it is, a number or a
    boolean as JSON writes it."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool | int | float):
        return json.dumps(value)
    raise ReaderError("protocol")


def _target(call: HttpCall, values: abc.Mapping[str, Any], marker: str) -> str:
    """The path and query of `call` with its placeholders filled. A path part with no
    value refuses; a query key with none is left out."""
    parts: list[str] = []
    for part in call.path:
        value = part if isinstance(part, str) else values.get(part.get(marker, ""))
        if value is None or value == "":
            raise ReaderError("protocol")
        parts.append(quote(_text(value), safe=""))
    query = []
    for key, part in call.query.items():
        value = part if isinstance(part, str) else values.get(part.get(marker, ""))
        if value is not None and value != "":
            query.append((key, _text(value)))
    path = "/" + "/".join(parts)
    return f"{path}?{urlencode(query, quote_via=quote)}" if query else path


def _next_link(headers: httpx.Headers) -> str:
    """The target of the `Link` header's `next` relation, '' for none."""
    for value in headers.get_list("link"):
        for target, parameters in _LINK.findall(value):
            for quoted, bare in _REL.findall(parameters):
                if "next" in (quoted or bare).lower().split():
                    return str(target)
    return ""


class HttpBinder:
    """`Binder` over `origin` for one turn: a call of the mapping is the request it pins,
    with `token` as its bearer token. A mapping with a tool call is refused with
    `ValueError`."""

    # Each call is one request, which the reader spaces and ends.
    spaces_requests = False

    def __init__(self, mapping: Mapping, origin: PinnedOrigin, *, token: Token | None) -> None:
        if transport(mapping) != "http":
            raise ValueError("the http_mapped reader makes HTTP requests only")
        self._mapping, self._origin, self._token = mapping, origin, token
        version = mapping.api_version
        self._asked = (
            {version.request_header: version.value}
            if version is not None and version.request_header
            else {}
        )
        # The call whose first success with a JSON body reports the version, until it
        # is read this turn.
        self._reports: Call | None = None
        if version is not None and version.binding == "fetch":
            self._reports = mapping.fetch.call()
        elif version is not None and version.binding == "list" and mapping.listing is not None:
            self._reports = mapping.listing.call()

    def _check_version(self, call: Call, answer: Answer, structured: Any) -> None:
        """Refuse an answer that reports another API version than the mapping's."""
        version = self._mapping.api_version
        if version is None:
            return
        if version.header is not None:
            reported = answer.headers.get(version.header)
            if reported is not None:
                check_version(version.value, reported)
        elif (
            self._reports is not None
            and call == self._reports
            and 200 <= answer.status < 300
            and structured is not None
        ):
            # An error answer reports no version: a missing document is no other API.
            self._reports = None
            try:
                reported = found(structured, version.path)
            except ReaderError:
                reported = None
            check_version(version.value, reported)

    async def verify(self, deadline: float) -> None:
        """Nothing to ask: a request's method and path are pinned in the digest."""

    async def call(
        self,
        call: Call,
        values: abc.Mapping[str, Any],
        deadline: float,
        *,
        marker: str = PLACEHOLDER,
        at: str = "",
    ) -> Reply:
        # The walk names only the mapping's requests, and the budget admits a POST only
        # where the mapping marks it a read: anything else is a defect, refused.
        if not isinstance(call, HttpCall) or (call.method == "POST" and not call.read_post):
            raise ReaderError("tool_not_allowed")
        target = _target(call, values, marker)
        if at:
            # A next page the upstream named: a page of the origin, never another.
            target = self._origin.path_of(urljoin(self._origin.origin + target, at)) or ""
            if not target:
                raise ReaderError("protocol")
        # The mapping's own headers replace the default `accept` in any spelling.
        headers = httpx.Headers({"accept": _ACCEPT[call.result]})
        headers.update(call.headers)
        headers.update(self._asked)
        answer = await self._origin.request(
            call.method,
            target,
            limit=self._mapping.limits.max_result_bytes,
            deadline=deadline,
            headers=headers,
            json_body=None if call.body is None else fill(call.body, values, marker),
            token=self._token,
            every_status=True,
        )
        structured = None
        if call.result == "json" and 200 <= answer.status < 300 and not answer.cut:
            try:
                structured = json.loads(answer.body)
            except (ValueError, RecursionError):
                structured = None
        self._check_version(call, answer, structured)
        return Reply(
            structured,
            [answer.body.decode("utf-8", "replace")],
            answer.status >= 400,
            classify(answer),
            _next_link(answer.headers),
        )


class HttpSite(MappedSite):
    """The reader class of a mapped profile over HTTP: `origin`, an optional
    `credential_file` or `credential` block, and the `mapping`, each of whose calls is a
    request to the origin (`MappedSite`)."""

    kind = "http"

    def binder(self, origin: PinnedOrigin, token: Token | None) -> HttpBinder:
        return HttpBinder(self.mapping, origin, token=token)
