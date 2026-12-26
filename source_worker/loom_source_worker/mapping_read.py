"""How the mapped reader reads a result through a mapping: its paths, its dates, the
revision that carries a listed link, the answers its matchers and error states name,
and which transport runs a mapping. The request an HTTP call sends, and the content,
the bound and the value of an answer, are the same for a live operation of a live
profile.

A path is a version 1 list of object keys or a version 2 JSON path (`jsonpath`). A key
list keeps the reader's rules of version 1. A JSON path reaches nothing through an
absent member or a null, and a member of another type where the path goes on refuses
with `protocol`: no value is guessed.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import abc
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal
from urllib.parse import quote, urlencode

import httpx

from . import jsonpath
from ._syntax import canonical, folded_revision, utf8_size
from .jsonpath import Star
from .mapping import PARAM, PLACEHOLDER, DateFormat, HttpCall, Mapping, Matcher, PathSpec
from .sync_types import ReaderCode, ReaderError, ToolResult
from .upstream_http import Answer, charset

EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
# The `Accept` header of an HTTP call, by the result it reads.
_ACCEPT: Final = {"json": "application/json", "text": "text/*"}
_DIGITS: Final = re.compile(r"[0-9]{1,20}")


def size(text: str) -> int:
    """The text's bytes; a string that is not UTF-8 text is refused."""
    if (found := utf8_size(text)) is None:
        raise ReaderError("protocol")
    return found


def utc(value: str) -> datetime:
    """A time written with its offset, in UTC."""
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        raise ReaderError("protocol") from None


def _reached(value: Any, path: str) -> list[Any]:
    """What a JSON path without `[*]` reaches: one value, or none."""
    segments = jsonpath.parse(path)
    try:
        if Star in segments:
            raise TypeError("a path to many values where one is read")
        return jsonpath.select(value, segments)
    except TypeError:
        raise ReaderError("protocol") from None


def at(value: Any, path: PathSpec) -> Any:
    """The value a result must hold at `path`; `protocol` when it holds none."""
    if isinstance(path, str):
        reached = _reached(value, path)
        if not reached or reached[0] is None:
            raise ReaderError("protocol")
        return reached[0]
    for key in path:
        if not isinstance(value, dict) or key not in value:
            raise ReaderError("protocol")
        value = value[key]
    return value


def found(value: Any, path: PathSpec | None) -> Any:
    """The value at a path that may be absent: None when the path is unmapped, or its
    value absent or null. Each member above a key list's last key must be there."""
    if path is None:
        return None
    if isinstance(path, str):
        reached = _reached(value, path)
        return reached[0] if reached else None
    parent = at(value, path[:-1])
    if not isinstance(parent, dict):
        raise ReaderError("protocol")
    return parent.get(path[-1])


def optional(value: Any, path: PathSpec | None) -> str:
    """The string at a path that may be absent: empty when `found` finds none. A value
    of another type, or one that is not UTF-8 text, refuses."""
    text = found(value, path)
    if text is None:
        return ""
    if not isinstance(text, str):
        raise ReaderError("protocol")
    size(text)
    return text


def next_cursor(value: Any, path: PathSpec | None) -> str:
    """The next page's cursor: as `optional`, and empty too when a member above a key
    list's last key is absent or null. A server may leave out the whole member that
    holds its cursor on a listing's last page."""
    if isinstance(path, str):
        return optional(value, path)
    for key in (path or ())[:-1]:
        if not isinstance(value, dict):
            raise ReaderError("protocol")
        value = value.get(key)
        if value is None:
            return ""
    return optional(value, path and path[-1:])


def _members(value: Any, path: PathSpec) -> list[Any] | None:
    """The members of the list a path names: the list it reaches, or the values a JSON
    path reaches through its `[*]`. None when that list is absent or null; `protocol`
    when the value there is no list."""
    if isinstance(path, tuple):
        listed = at(value, path)
        if not isinstance(listed, list):
            raise ReaderError("protocol")
        return listed
    segments = jsonpath.parse(path)
    head = segments.index(Star) if Star in segments else len(segments)
    try:
        listed = jsonpath.one(value, segments[:head])
        if listed is None:
            return None
        if not isinstance(listed, list):
            raise TypeError("no list")
        return listed if head == len(segments) else jsonpath.select(listed, segments[head:])
    except TypeError:
        raise ReaderError("protocol") from None


def every(value: Any, path: PathSpec | None) -> tuple[str, ...]:
    """The tags at an optional path: none when the path is unmapped or reaches no list
    of UTF-8 strings. No value there refuses the document."""
    if path is None:
        return ()
    try:
        if isinstance(path, str):
            value = _members(value, path)
        else:
            for key in path:
                value = value.get(key) if isinstance(value, dict) else None
        if not isinstance(value, list):
            return ()
        for tag in value:
            if not isinstance(tag, str):
                return ()
            size(tag)
    except ReaderError:
        return ()
    return tuple(value)


def strings(value: Any, path: PathSpec | None) -> tuple[str, ...]:
    """The list of strings at an access path; none when the path is unmapped. A list
    missing there, or one that is not of UTF-8 strings, refuses the document."""
    if path is None:
        return ()
    listed = _members(value, path)
    if listed is None or not all(isinstance(one, str) for one in listed):
        raise ReaderError("protocol")
    for one in listed:
        size(one)
    return tuple(listed)


def date_of(raw: Any, fmt: DateFormat) -> str:
    """A date as the mapping writes it, as a document carries it: '' when it is absent,
    null, empty, 0 or the epoch instant. `iso8601`: the string as sent, when it has an
    offset. `epoch_s`, `epoch_ms`: a whole number, or a string of digits, as ISO 8601 in
    UTC with `Z`. Anything else refuses with `protocol`."""
    if raw is None or raw == "" or (type(raw) is int and raw == 0):
        return ""
    if fmt == "iso8601":
        if not isinstance(raw, str):
            raise ReaderError("protocol")
        return "" if utc(raw) == EPOCH else raw
    if isinstance(raw, str) and _DIGITS.fullmatch(raw):
        raw = int(raw)
    if type(raw) is not int or raw < 0:
        raise ReaderError("protocol")
    seconds, milliseconds = divmod(raw, 1000) if fmt == "epoch_ms" else (raw, 0)
    try:
        when = EPOCH + timedelta(seconds=seconds, milliseconds=milliseconds)
    except OverflowError:
        raise ReaderError("protocol") from None
    if when == EPOCH:
        return ""
    spec = "milliseconds" if milliseconds else "seconds"
    return when.isoformat(timespec=spec).replace("+00:00", "Z")


def date_at(value: Any, path: PathSpec | None, fmt: DateFormat) -> str:
    """The date at a path that may be absent, as `date_of` reads it."""
    return date_of(found(value, path), fmt)


def written(stamp: str, fmt: DateFormat) -> str | int:
    """A UTC time with its offset, as a mapping in `fmt` writes a date: as it is for
    `iso8601`, else its epoch seconds or milliseconds as a JSON number, the type a
    tool's input schema declares for an epoch filter."""
    if fmt == "iso8601":
        return stamp
    seconds = int(utc(stamp).timestamp())
    return seconds * 1000 if fmt == "epoch_ms" else seconds


def effective_revision(base: str, link: str) -> str:
    """`base` with the listed link folded in, so a document whose link moved has another
    revision: `base~<16 hex of the link's SHA-256>`. `base` alone when either is empty;
    `base` is replaced by its own SHA-256 when the result would pass the bound on a
    revision."""
    if not base or not link:
        return base
    return folded_revision(base, "~" + hashlib.sha256(link.encode()).hexdigest()[:16])


def fields_profile(m: Mapping) -> frozenset[str]:
    """The fields of a document the mapping fills from its upstream, of `title`, `link`,
    `modified_at`, `created_at`, `author`, `tags` and `access`."""
    fetch = m.fetch
    listed = m.listing or fetch  # without a listing, the fetch reads every field
    mapped = {
        "title": (fetch.title_path, fetch.title_regex, listed.title_path),
        "link": (fetch.link_path, fetch.link_template, listed.link_path),
        "modified_at": (fetch.modified_path, listed.modified_path),
        "created_at": (fetch.created_path, listed.created_path),
        "author": (fetch.author_path, listed.author_path),
        "tags": (fetch.tags_path,),
        "access": fetch.access_paths(),
    }
    return frozenset(name for name, paths in mapped.items() if any(p is not None for p in paths))


def placeholder_text(value: Any) -> str:
    """A placeholder's value as a request writes it: a string as it is, a number or a
    boolean as JSON writes it."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool | int | float):
        return json.dumps(value)
    raise ReaderError("protocol")


def request_target(call: HttpCall, values: abc.Mapping[str, Any], marker: str = PLACEHOLDER) -> str:
    """The path and query of `call` with its placeholders, `{marker: name}`, filled:
    each path part one encoded segment. A path part with no value refuses; a query key
    with none is left out, and so is one whose value is "" but for a live operation's
    `$param` (`mapping.fill`)."""
    parts: list[str] = []
    for part in call.path:
        value = part if isinstance(part, str) else values.get(part.get(marker, ""))
        if value is None or value == "":
            raise ReaderError("protocol")
        parts.append(quote(placeholder_text(value), safe=""))
    query = []
    for key, part in call.query.items():
        value = part if isinstance(part, str) else values.get(part.get(marker, ""))
        if value is not None and (value != "" or marker == PARAM):
            query.append((key, placeholder_text(value)))
    path = "/" + "/".join(parts)
    return f"{path}?{urlencode(query, quote_via=quote)}" if query else path


def request_headers(call: HttpCall) -> httpx.Headers:
    """The headers `call` sends: the `Accept` of the result it reads, which the
    mapping's own headers replace in any spelling."""
    headers = httpx.Headers({"accept": _ACCEPT[call.result]})
    headers.update(call.headers)
    return headers


def sized(result: ToolResult, most: int) -> ToolResult:
    """`result`, refused `too_large` when its texts and structured content pass `most`
    bytes."""
    try:
        total = sum(map(size, result.texts))
        if result.structured is not None:
            total += len(canonical(result.structured))
    except (TypeError, ValueError):
        raise ReaderError("protocol") from None
    if total > most:
        raise ReaderError("too_large")
    return result


def answer_content(answer: Answer, result: Literal["json", "text"]) -> tuple[Any, str]:
    """A successful HTTP answer's structured content and its one text, as `result_value`
    reads them: for a `json` call the body parsed as JSON, None for a body that is no
    JSON, and the body as UTF-8; for a `text` call no structured content and the body in
    the character set it declares (`upstream_http.charset`, which refuses one it does
    not decode). Bytes that do not decode are replaced."""
    if result == "text":
        return None, answer.body.decode(charset(answer.headers), "replace")
    try:
        structured = json.loads(answer.body)
    except (ValueError, RecursionError):
        structured = None
    return structured, answer.body.decode("utf-8", "replace")


def result_value(structured: Any, texts: Sequence[str], mode: str) -> Any:
    """The value an answer holds, read as `mode` says: its structured content, its one
    text, or that text parsed as JSON."""
    if mode == "structured":
        if structured is None:
            raise ReaderError("protocol")
        return structured
    if len(texts) != 1:
        raise ReaderError("protocol")
    if mode == "text":
        return texts[0]
    try:
        return json.loads(texts[0])
    except (ValueError, RecursionError):
        raise ReaderError("protocol") from None


def transport(m: Mapping) -> Literal["tool", "http"] | None:
    """How every call of `m` reaches its upstream: `tool` when each calls a protocol
    tool, `http` when each is an HTTP request; None for a mapping that mixes the two,
    which no reader runs."""
    kinds = {isinstance(call, HttpCall) for call in m.calls()}
    if len(kinds) != 1:
        return None
    return "http" if kinds.pop() else "tool"


def matches(matcher: Matcher | None, *, is_error: bool, texts: Sequence[str]) -> bool:
    """Whether an answer is the one `matcher` names: its error flag equals the
    matcher's, and its one text starts with the matcher's prefix."""
    return (
        matcher is not None
        and is_error == matcher.is_error
        and len(texts) == 1
        and texts[0].startswith(matcher.text_prefix)
    )


# The code a matched error state ends the turn with.
_STATE_CODES: Final[abc.Mapping[str, ReaderCode]] = {
    "needs_reconnect": "reconnect_required",
    "rate_limited": "rate_limited",
    "upstream_disabled": "upstream_disabled",
}


def error_state(m: Mapping, *, is_error: bool, texts: Sequence[str]) -> ReaderError | None:
    """The error that ends the turn in the first of the mapping's error states an answer
    matches, None when it matches none. `upstream_disabled` carries the mapping's own
    `action`, never the upstream's text; a matched rate limit carries no observation, so
    the turn's share keeps its own pace."""
    for state in m.error_states:
        if matches(state.matcher, is_error=is_error, texts=texts):
            return ReaderError(_STATE_CODES[state.state], detail=state.action)
    return None
