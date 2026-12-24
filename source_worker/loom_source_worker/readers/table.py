"""A reader that keeps a copy of the documents a team holds in a ClickHouse table of its
own: one row a document, read over ClickHouse's HTTP interface.

The profile names the origin, the table, the columns and what the reader may serve, and
the rules below hold for every statement; no claim, setting or variable relaxes one:

- A binding is served only for a namespace the profile names and, with a `container`
  column, for one item the profile names; any other is refused before any request.
- Only the profile's origin is asked: its name is resolved once a turn, every statement
  of the turn goes to that one address, and no redirect is followed. The address is
  public unless the profile allows a private one, and the origin is https unless the
  address is this machine's.
- The session is read-only: a turn starts by reading the session's `readonly` setting,
  and any value but 2 ends it.
- Every statement after that one is a `SELECT` built from the profile's names alone,
  with a time limit and bounds on its result that throw. A value is a parameter the
  ClickHouse server parses, never a part of the statement.
- The password is read from its file at each turn and sent in a header.

A row marked deleted, or marked private while the profile does not allow private rows,
is reported gone and never read.

A profile declares the table contract it holds to (`table_contract`): `contract: 1`, who
reads the copies (`access`) and how a row's document goes (`deletion_mode`). A
`per_document` source is assigned mirrored, with a bound on a list's age no longer than
the profile's `permission_lag_s`: its listing's revision carries the time each row's
list was read, so a list read again is sent again, and a row whose list is older than
the shorter of the two, or was never read, is sent to nobody. A `column` table retires
a copy only for a row it marks deleted. A `snapshot` table also retires the copy of a
row no longer in it, after a listing that one call read whole while the count of the
scope's rows stayed the one it named: a row added or removed while it was read leaves
the listing incomplete, and the next full listing tries again.

A row's `body_format`, when the profile maps one, says what its body is: `text`,
`markdown` or `html`, which is sent as Markdown. A row that names any other format is
counted against that row alone.

A profile with `fields` reads a row as a record of the columns its keep paths name, and
no other, through the field profile (`field_profile`): the copy's title, link, tags and
text are the record's columns of those names after the profile, the text its rendering
when the body column is not kept. A row whose kept columns take more than
MAX_TEXT_BYTES together as JSON, as ClickHouse's `toJSONString` writes them, refuses with
`too_large`, and one the profile cannot be applied to with `profile_refused`. The row's
id, times and revision are the listing's, read whatever the profile keeps.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import re
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, NamedTuple
from urllib.parse import urlencode, urlsplit

import httpx
from pydantic import Field, StringConstraints, ValidationError, model_validator

from .. import budget
from .._mcp_transport import AddressResolutionError, _is_public, resolve_public_address
from .._startup import Strict, read_token
from .._syntax import ProfileRefused, utf8_size, visible_ascii
from ..field_profile import FieldCounts, FieldsSpec, NonFinite, TooLarge, Unappliable, render
from ..sync_binding import SyncBinding
from ..sync_types import Listed, Page, ReaderError, SourceReader, SyncDocument
from .html_text import to_markdown
from .table_contract import (
    ACCESS_COLUMNS,
    access_of,
    answered_ms,
    declared_refusal,
    iso_time,
    refusal_in,
    revision_with_access,
    row_mime,
)

if TYPE_CHECKING:
    from ..service_backend import Profile

log = logging.getLogger(__name__)

# The item of a source over a table without a `container` column: the whole table.
WHOLE_TABLE = "*"
# How far before the newest row it named a listing by change starts, in milliseconds:
# a row written slightly out of order is inside the next listing.
LOOKBACK_MS = 60_000
# The bytes of a checkpoint a commit takes.
CHECKPOINT_BYTES = 4096
# The pages one call lists; the next turn goes on from the checkpoint.
PAGES_PER_CALL = 1000
# The seconds one statement may run at the table's ClickHouse.
STATEMENT_SECONDS = 30
# The bytes of one statement's result at the table's ClickHouse, and of its answer here.
MAX_RESULT_BYTES = 64 * 1024 * 1024
# The bytes of text a copy may have: a longer body is not read.
MAX_TEXT_BYTES = 4_000_000
# The longest id a copy is stored under, in bytes: a row with a longer one is not listed.
MAX_ID_BYTES = 2048
# The put's bounds on the tags of one upload, and the prefixes of the tags it sets itself.
MAX_TAGS = 32
MAX_TAG_CHARS = 64
RESERVED_TAG_PREFIXES = ("source:", "source-id:", "source-kind:")
# How long a statement waits for a connection, and for the next bytes of an answer.
REQUEST_TIMEOUT_S = 30.0
# The ids one `still_held` statement names at most, under the 1,000 fields of a URL a
# ClickHouse server reads by default, and the characters of URL query their parameters
# take at most, as `_send` encodes them: the HTTP client refuses a query over 65,536,
# and the item's parameter and the statement's limits take less than the rest.
HELD_IDS = 500
HELD_QUERY_CHARS = 32 * 1024

# The last millisecond a `DateTime64(3)` holds, 2299-12-31 23:59:59.999: a walk starts
# below it.
_TOP_MS = 10_413_791_999_999
_Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str], Awaitable[_Address | None]]
# A database, table or column name: it is written into a statement, so it is a plain
# identifier and nothing else.
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_Name = Annotated[str, StringConstraints(pattern=_NAME.pattern)]
_Label = Annotated[str, StringConstraints(min_length=1, max_length=MAX_ID_BYTES)]
# What a parameter's text escapes: ClickHouse reads it as an escaped value.
_ESCAPES = str.maketrans(
    {"\\": "\\\\", "\t": "\\t", "\n": "\\n", "\r": "\\r", "\0": "\\0", "\b": "\\b", "\f": "\\f"}
)


class _Columns(Strict):
    """The table's columns by what they hold. `id`, `title`, `body` and `link` are
    strings, `updated_at` is a time of at most millisecond precision that every write
    of a row moves forward, and `container` is a string."""

    id: _Name
    title: _Name
    body: _Name
    link: _Name
    updated_at: _Name
    # The document's own date; `updated_at` without one.
    date: _Name | None = None
    # What names the row's content; `updated_at` without one.
    revision: _Name | None = None
    # An array of strings.
    tags: _Name | None = None
    # Not 0 for a row that is gone, and for a row only a restricted audience may read;
    # a NULL `private` reads as private.
    deleted: _Name | None = None
    private: _Name | None = None
    # A time: once the newest one has passed, the table is stale.
    fresh_until: _Name | None = None
    # What splits the table into the items of its sources.
    container: _Name | None = None
    # A per-document row's access list: arrays of strings of the addresses, upstream
    # groups and mail domains that may read it, whether anyone signed in may (a number,
    # not 0 for yes), and when the list was read upstream (a time; NULL for never).
    acl_emails: _Name | None = None
    acl_groups: _Name | None = None
    acl_domains: _Name | None = None
    acl_anyone: _Name | None = None
    acl_checked_at: _Name | None = None
    # Who wrote the document, as a display name, and when it was created upstream.
    author: _Name | None = None
    created_at: _Name | None = None
    # What the row's body is: `text`, `markdown` or `html`; the profile's `body_format`
    # for an empty or NULL one.
    body_format: _Name | None = None
    # What a row produced from Loom reads declares it came from: an array of the
    # namespaces it read, empty for content from outside Loom, and a string naming the
    # run whose recorded reads it derives from. A source assigned `derived` refuses a row
    # that declares neither.
    labels: _Name | None = None
    derived_from_run: _Name | None = None


class _Config(Strict):
    """A table profile's own keys."""

    # The table contract the profile holds to.
    contract: Literal[1]
    # `namespace`: every reader of the source's namespace reads every copy.
    # `per_document`: each row's own access list says who reads its copy.
    access: Literal["namespace", "per_document"]
    # `column`: a row's document goes only when its `deleted` column marks it.
    # `snapshot`: a row no longer in the table loses its copy too.
    deletion_mode: Literal["column", "snapshot"]
    # With `per_document`: the seconds after a row's list was read upstream that the row
    # is sent with it; an older list sends nothing.
    permission_lag_s: Annotated[int, Field(ge=60, le=604_800)] | None = None
    # With `namespace`: `ignore` reads none of the access columns the profile maps.
    acl_columns: Literal["use", "ignore"] = "use"
    database: _Name
    table: _Name
    final: bool = False
    user: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    password_file: str
    # The one namespace a source of this profile may be assigned in.
    namespaces: tuple[_Label]
    # The values of `container` a source of this profile may read, one a source.
    items: Annotated[tuple[_Label, ...], Field(max_length=1000)] = ()
    columns: _Columns
    body_format: Literal["text", "markdown"] = "text"
    allow_private: bool = False
    allow_private_address: bool = False
    page_rows: Annotated[int, Field(ge=1, le=10_000)] = 1000
    # The columns of a row that may leave the worker, and how they are redacted.
    fields: FieldsSpec | None = None

    @model_validator(mode="after")
    def _held_to(self) -> _Config:
        """The columns and keys each mode needs, and none it would not read: the digest
        an administrator approves says what the reader does."""
        columns = self.columns
        if self.deletion_mode == "column" and columns.deleted is None:
            raise ProfileRefused(
                "deletion_mode column maps a deleted column",
                "$.columns.deleted",
                code="deleted_column_missing",
            )
        mapped = [name for name in ACCESS_COLUMNS if getattr(columns, name) is not None]
        if self.access == "per_document":
            if len(mapped) < len(ACCESS_COLUMNS):
                raise ProfileRefused(
                    "access per_document maps acl_emails, acl_groups, acl_domains, acl_anyone "
                    "and acl_checked_at",
                    code="acl_columns_missing",
                )
            if self.permission_lag_s is None:
                raise ProfileRefused(
                    "access per_document sets permission_lag_s",
                    "$.permission_lag_s",
                    code="permission_lag_missing",
                )
            if self.acl_columns == "ignore":
                raise ProfileRefused(
                    "access per_document reads its access columns; remove acl_columns: ignore",
                    "$.acl_columns",
                    code="acl_columns_ignored",
                )
            return self
        if mapped and self.acl_columns != "ignore":
            raise ProfileRefused(
                "access namespace maps access columns; remove them or set acl_columns: ignore",
                code="acl_columns_present",
            )
        if self.permission_lag_s is not None:
            raise ProfileRefused(
                "access namespace sends no access list; remove permission_lag_s",
                "$.permission_lag_s",
                code="permission_lag_present",
            )
        return self

    @model_validator(mode="after")
    def _admitted(self) -> _Config:
        if not Path(self.password_file).is_absolute() or not visible_ascii(self.user, 256):
            raise ValueError("a table profile names a user and an absolute password file")
        if bool(self.items) != (self.columns.container is not None):
            raise ValueError("a table profile names its items with a container column only")
        if self.fields is not None and not all(
            _NAME.fullmatch(name) for name in self.fields.profile.columns()
        ):
            # Each is written into the statement.
            raise ValueError("a table profile keeps columns by their names")
        return self


class _Statements:
    """The statements of a profile, built once from its names. A column is written
    with its database and table, so a name the profile maps never reads as one of a
    statement's own aliases. Each statement ends in `FORMAT JSON`, whose answer parses
    only when it was written to its end."""

    def __init__(self, config: _Config) -> None:
        columns = config.columns
        source = f"`{config.database}`.`{config.table}`"
        table = source + (" FINAL" if config.final else "")

        def column(name: str) -> str:
            return f"{source}.`{name}`"

        def milliseconds(name: str) -> str:
            # The text of a time's milliseconds since 1970, whatever the time zone of
            # the column or of the server.
            return f"toString(toUnixTimestamp64Milli(toDateTime64({column(name)}, 3)))"

        marks = [
            f"{column(mapped)} != 0 AS {name}"
            for name, mapped in (("deleted", columns.deleted), ("private", columns.private))
            if mapped is not None
        ]
        revision = [f"toString({column(columns.revision)}) AS revision"] if columns.revision else []
        within = f"{column(columns.container)} = {{item:String}}" if columns.container else ""
        inside = f" AND {within}" if within else ""
        key, at, body = column(columns.id), column(columns.updated_at), column(columns.body)
        # A per-document row's list, each column mapped (`_Config._held_to`).
        acl: tuple[str, ...] = ()
        if config.access == "per_document":
            acl = tuple(getattr(columns, name) for name in ACCESS_COLUMNS)
        # When the row's list was read: the listing's revision carries it.
        acl_at = [f"{milliseconds(acl[-1])} AS acl_at"] if acl else []
        listed = [
            f"{key} AS id",
            f"{milliseconds(columns.updated_at)} AS at",
            *revision,
            *marks,
            *acl_at,
        ]
        # A time before 1970 has no milliseconds since it, so no cursor could pass it.
        since_1970 = f" AND {at} >= toDateTime64(0, 3)"
        # The rows a listing names, as it bounds them.
        scope = (
            f"FROM {table} WHERE length({key}) BETWEEN 1 AND {{id_bytes:UInt32}}"
            f"{since_1970}{inside}"
        )

        def page(past: str, order: str, since: str = "", *, counted: bool = False) -> str:
            selected = [*listed, f"(SELECT count() {scope}) AS total"] if counted else listed
            return (
                f"SELECT {', '.join(selected)} FROM {table} "
                f"WHERE ({at}, {key}) {past} ({{at:DateTime64(3)}}, {{id:String}}){since}{inside} "
                f"AND length({key}) BETWEEN 1 AND {{id_bytes:UInt32}} "
                f"ORDER BY {order} LIMIT {{page_rows:UInt32}} FORMAT JSON"
            )

        # The listing by change: the rows after the cursor, oldest first. Its cursor
        # starts at 1970 or later, so it never reaches a row before it.
        self.listing = page(">", f"{at}, {key}")
        # The walk: the rows before the cursor and from 1970 on, newest first.
        walk = ("<", f"{at} DESC, {key} DESC", since_1970)
        self.walk = page(*walk)
        # A snapshot listing reads the scope's count with its walk's first page, as a
        # scalar of that statement, and again after its last page.
        self.first_page = page(*walk, counted=True)
        self.end_count = f"SELECT count() AS total {scope} FORMAT JSON"
        # The newest row of the item of each id the absence check asks about, with its
        # marks: the text before the ids' parameters and after them.
        held = ", ".join([f"{key} AS id", *marks])
        self._held = (
            f"SELECT {held} FROM {table} WHERE {key} IN (",
            f"){inside} ORDER BY {at} DESC LIMIT 1 BY {key} FORMAT JSON",
        )
        if config.fields is None:
            self.kept: tuple[str, ...] = ()
            over = f"length({body}) > {{text_bytes:UInt64}}"
            content = [
                f"{column(columns.title)} AS title",
                f"if({over}, '', {body}) AS body",
                f"{column(columns.link)} AS link",
                *([f"{column(columns.tags)} AS tags"] if columns.tags else []),
            ]
        else:
            # A profile's record: each column it keeps, the n-th as `kept_<n>`; no other
            # content column is read. A row whose kept columns, written as JSON together,
            # pass the text bound is read with each at its type's default. The answer
            # writes the same JSON with the indentation of nested values added, so it
            # passes MAX_RESULT_BYTES, sixteen times the bound, only for a value nested
            # more than twenty levels deep; `byteSize` bounds no answer, as an enum's
            # name or an empty tuple takes more JSON than memory. The body is one of them
            # when kept, and one not kept is no copy's text, whatever its length.
            self.kept = config.fields.profile.columns()
            kept = [column(name) for name in self.kept]
            over = f"length(toJSONString(tuple({', '.join(kept)}))) > {{text_bytes:UInt64}}"
            content = [
                f"if({over}, defaultValueOfArgumentType({value}), {value}) AS kept_{n}"
                for n, value in enumerate(kept)
            ]
        access = list(acl_at)
        if acl:
            emails, groups, domains, anyone, _ = (column(name) for name in acl)
            access += [
                f"{emails} AS acl_emails",
                f"{groups} AS acl_groups",
                f"{domains} AS acl_domains",
                f"{anyone} != 0 AS acl_anyone",
            ]
        # A creation time is read as any time of the row is; the author, a person's name,
        # only as a content column, so a field profile reads it only when it keeps it.
        described = [
            *([f"{milliseconds(columns.created_at)} AS created_at"] if columns.created_at else []),
            *([f"{column(columns.body_format)} AS body_format"] if columns.body_format else []),
            *(
                [f"{column(columns.author)} AS author"]
                if columns.author and config.fields is None
                else []
            ),
            *([f"{column(columns.labels)} AS labels"] if columns.labels else []),
            *(
                [f"{column(columns.derived_from_run)} AS derived_from_run"]
                if columns.derived_from_run
                else []
            ),
        ]
        read = [
            f"{over} AS too_large",
            f"{milliseconds(columns.updated_at)} AS at",
            f"{milliseconds(columns.date or columns.updated_at)} AS date",
            *revision,
            *content,
            *marks,
            *access,
            *described,
        ]
        # The newest row of the key: a table that is not read `FINAL` may hold a row twice.
        one = f"FROM {table} WHERE {key} = {{id:String}}{inside} ORDER BY {at} DESC LIMIT 1"
        self.body = f"SELECT {', '.join(read)} {one} FORMAT JSON"
        self.marks = f"SELECT {', '.join(['1 AS found', *marks])} {one} FORMAT JSON"
        self.stale = ""
        if columns.fresh_until:
            fresh = column(columns.fresh_until)
            self.stale = (
                f"SELECT count() > 0 AND max({fresh}) < now() AS stale, "
                f"toString(max({fresh})) AS newest FROM {table}"
                + (f" WHERE {within}" if within else "")
                + " FORMAT JSON"
            )

    def held(self, count: int) -> str:
        """The statement that answers, for each of `count` ids, the parameters
        `{id_0:String}` on, the newest row of the item that holds it, with its marks."""
        start, end = self._held
        return start + ", ".join(f"{{id_{n}:String}}" for n in range(count)) + end


async def _any_address(host: str) -> _Address | None:
    """The first address of `host`, public or not: the resolver of a profile that
    allows a private address."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    try:
        return ipaddress.ip_address(found[0][4][0]) if found else None
    except ValueError:
        return None


class _Session:
    """The statements of one turn, one at a time. Before the first, the password file
    is read, the origin's name is resolved to the one address the turn asks, and the
    session's `readonly` setting is read. A failure raises `ReaderError`."""

    def __init__(
        self,
        origin: str,
        config: _Config,
        transport: httpx.AsyncBaseTransport,
        resolve: Resolver,
    ) -> None:
        self._url = httpx.URL(origin)
        self._config, self._transport, self._resolve = config, transport, resolve
        self._pinned: httpx.URL | None = None
        self._password = ""

    async def rows(
        self, statement: str, values: dict[str, str], *, most: int, deadline: float
    ) -> list[dict[str, Any]]:
        """The rows `statement` answers, at most `most`, with `values` as its
        parameters. `deadline` is on the running loop's clock, and nothing is sent
        once it has passed."""
        if asyncio.get_running_loop().time() >= deadline:
            raise ReaderError("timeout")
        try:
            async with asyncio.timeout_at(deadline):
                if self._pinned is None:
                    self._pinned = await self._start()
                return await self._send(self._pinned, statement, values, most)
        except (TimeoutError, httpx.TimeoutException):
            raise ReaderError("timeout") from None
        except AddressResolutionError as error:
            code: Literal["timeout", "upstream_unavailable"] = (
                "timeout" if error.code == "timeout" else "upstream_unavailable"
            )
            raise ReaderError(code) from None
        except (httpx.HTTPError, OSError):
            raise ReaderError("upstream_unavailable") from None

    async def _start(self) -> httpx.URL:
        """The origin at the one address this turn asks, once the session there was
        shown to be read-only."""
        try:
            self._password = read_token(Path(self._config.password_file))
        except OSError:
            raise ReaderError("reconnect_required") from None
        address = await self._resolve(self._url.host)
        # A name with no address, an address inside a private network the profile does
        # not allow, and a plain-text origin that is not this machine are no origin to ask.
        if (
            address is None
            or not (self._config.allow_private_address or _is_public(address))
            or not (self._url.scheme == "https" or address.is_loopback)
        ):
            raise ReaderError("upstream_unavailable")
        pinned = self._url.copy_with(host=str(address))
        # Sent without a statement's limits: a session at 1 may set none, and it has
        # to answer this to be refused for what it is.
        found = await self._send(
            pinned,
            "SELECT toString(getSetting('readonly')) AS readonly FORMAT JSON",
            {},
            1,
            bounded=False,
        )
        # 0 is a user that can write; 1 is one that cannot set a statement's limits.
        if [row.get("readonly") for row in found] != ["2"]:
            raise ReaderError("tool_not_allowed")
        return pinned

    async def _send(
        self,
        pinned: httpx.URL,
        statement: str,
        values: dict[str, str],
        most: int,
        *,
        bounded: bool = True,
    ) -> list[dict[str, Any]]:
        limits = {
            "max_execution_time": str(STATEMENT_SECONDS),
            "timeout_overflow_mode": "throw",
            "max_result_rows": str(most),
            "max_result_bytes": str(MAX_RESULT_BYTES),
            "result_overflow_mode": "throw",
        }
        query = {
            **(limits if bounded else {}),
            **dict(_parameter(name, value) for name, value in values.items()),
        }
        request = httpx.Request(
            "POST",
            pinned,
            params=query,
            content=statement.encode(),
            headers={
                "host": self._url.netloc.decode("ascii"),
                "x-clickhouse-user": self._config.user,
                "x-clickhouse-key": self._password,
                "content-type": "text/plain; charset=utf-8",
                "accept-encoding": "identity",
            },
            extensions={
                "timeout": dict.fromkeys(("connect", "read", "write", "pool"), REQUEST_TIMEOUT_S),
                "sni_hostname": self._url.host,
            },
        )
        response = await self._transport.handle_async_request(request)
        try:
            status, headers = response.status_code, response.headers
            if status == 429 or (status == 503 and "retry-after" in headers):
                raise ReaderError("rate_limited", observation=budget.observation(status, headers))
            if (
                status != 200
                or headers.get("content-encoding", "identity").strip().lower() != "identity"
                or not isinstance(response.stream, httpx.AsyncByteStream)
            ):
                # A refusal and a redirect carry no rows, and neither is followed.
                raise ReaderError("upstream_unavailable")
            body = bytearray()
            async for chunk in response.stream:
                body += chunk
                if len(body) > MAX_RESULT_BYTES:
                    raise ReaderError("upstream_unavailable")
        finally:
            await response.aclose()
        return _rows(bytes(body))


def _parameter(name: str, value: str) -> tuple[str, str]:
    """A statement's parameter as the request's query carries it: its name, and its value
    escaped as ClickHouse reads it."""
    return f"param_{name}", value.translate(_ESCAPES)


def _rows(body: bytes) -> list[dict[str, Any]]:
    """The rows of a `FORMAT JSON` answer. One that was cut, that an exception ended or
    that names another count of rows than it holds parses to no rows at all."""
    try:
        answer = json.loads(body)
    except (ValueError, RecursionError):
        raise ReaderError("upstream_unavailable") from None
    rows = answer.get("data") if isinstance(answer, dict) else None
    if (
        not isinstance(rows, list)
        or "exception" in answer
        or answer.get("rows") != len(rows)
        or not all(isinstance(row, dict) for row in rows)
    ):
        raise ReaderError("upstream_unavailable")
    return rows


@dataclass(frozen=True)
class _Cursor:
    """Where the next call goes on. `up` is the listing by change, oldest first: the row
    it stopped after, the walk's first row until it starts, or, with an empty id, the
    newest time it named, LOOKBACK_MS before which the next one starts. `down` is the
    walk, newest first: the row it stopped after, or None when no walk is open.
    `walked` is true from the end of a walk a call started until the listing by change
    after it ends, which a call's page bound may leave to the next call: a full call
    goes on with that listing and walks no more."""

    up: tuple[int, str]
    down: tuple[int, str] | None
    walked: bool = False


# A call that starts a walk: it lists by change only after the walk's first page named
# the table's newest row.
_WALK = _Cursor(up=(0, ""), down=(_TOP_MS, ""))
# A call's legs: the walk, newest first, and the listing by change, oldest first.
_Leg = Literal["walk", "changes"]


def _encode(cursor: _Cursor) -> str:
    """The checkpoint of `cursor`: `{"v": 2, "up": [ms, id], "down": [ms, id] | null,
    "walked": bool}`. Each id is written in base64, four characters for three bytes
    whatever it holds; as a JSON string, a quote doubles and a control character grows
    sixfold. One id of MAX_ID_BYTES fits the CHECKPOINT_BYTES a commit takes, and two do
    not: then the listing by change keeps only its time, and the next one starts
    LOOKBACK_MS before it, which lists the rows it had left and some it had listed."""
    down = None if cursor.down is None else _written(cursor.down)

    def text(up: tuple[int, str]) -> str:
        data = {"v": 2, "up": _written(up), "down": down, "walked": cursor.walked}
        return json.dumps(data, separators=(",", ":"))

    held = text(cursor.up)
    return held if len(held) <= CHECKPOINT_BYTES else text((cursor.up[0], ""))


def _written(position: tuple[int, str]) -> list[int | str]:
    """A position as a checkpoint holds it: its time, and its id in base64."""
    at, key = position
    return [at, base64.b64encode(key.encode()).decode("ascii")]


def _decode(checkpoint: str | None) -> _Cursor | None:
    """The cursor a checkpoint holds; None for one this reader did not write, an
    earlier version's included, which starts a walk: a listing it may always make."""
    try:
        data = (
            json.loads(checkpoint) if checkpoint and len(checkpoint) <= CHECKPOINT_BYTES else None
        )
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or set(data) != {"v", "up", "down", "walked"} or data["v"] != 2:
        return None
    up, down, walked = _position(data["up"]), _position(data["down"]), data["walked"]
    if up is None or (down is None and data["down"] is not None) or type(walked) is not bool:
        return None
    return _Cursor(up, down, walked)


def _position(value: object) -> tuple[int, str] | None:
    """The position a checkpoint's `[ms, id in base64]` holds; None for anything else."""
    if not isinstance(value, list) or len(value) != 2:
        return None
    at, held = value
    if type(at) is not int or not 0 <= at < 10**15 or not isinstance(held, str):
        return None
    try:
        return at, base64.b64decode(held, validate=True).decode()
    except ValueError:
        return None


def _stamp(at: int) -> str:
    """Milliseconds since 1970 as a parameter of type `DateTime64(3)`: seconds and a
    fraction, which reads the same in every time zone."""
    return f"{at // 1000}.{at % 1000:03d}"


def _text(row: dict[str, Any], name: str) -> str:
    """A string of a row; '' for a NULL and for a value of another type."""
    value = row.get(name)
    return value if isinstance(value, str) else ""


def _key(row: dict[str, Any]) -> str | None:
    """The id a listing answered; None for one a checkpoint cannot hold: no string,
    an empty one, or text that is no UTF-8 (half of a surrogate pair)."""
    key = _text(row, "id")
    return key if key and utf8_size(key) is not None else None


def _link(link: str) -> str:
    """The link when a copy may store it, by the put's rule: https, with a host and no
    user name, and no backslash, space or control character."""
    if "\\" in link or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in link):
        return ""
    try:
        parsed = urlsplit(link)
        kept = parsed.scheme == "https" and parsed.hostname and parsed.username is None
    except ValueError:
        return ""
    return link if kept else ""


def kept_tags(values: object) -> tuple[tuple[str, ...], int]:
    """The tags of a row an upload may carry, each once and in the row's order, and
    how many were left out: a tag that is no string, is empty or over the put's
    length, starts with a prefix the put sets itself, or comes after the put's count."""
    found = values if isinstance(values, list) else []
    tags = list(dict.fromkeys(tag for tag in found if isinstance(tag, str)))
    kept = [
        tag
        for tag in tags
        if 0 < len(tag) <= MAX_TAG_CHARS and not tag.casefold().startswith(RESERVED_TAG_PREFIXES)
    ][:MAX_TAGS]
    strings = sum(isinstance(tag, str) for tag in found)
    return tuple(kept), len(found) - strings + len(tags) - len(kept)


def _revision(row: dict[str, Any], at: int) -> str:
    """What names the row's content: its `revision` column, and its time when the
    profile maps none or the row's is empty or NULL."""
    return _text(row, "revision") or str(at)


def _count(value: object) -> int | None:
    """A `count()` a statement answered: a UInt64, which JSON writes as text by default;
    None for anything else."""
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return value if type(value) is int and value >= 0 else None


class _Read(NamedTuple):
    """One page of a leg: the rows it lists, the ids it reports gone, the time and id of
    every row it passed in order, the last of them (the cursor it started from when it
    passed none), and whether it ended the leg."""

    items: list[Listed]
    gone: list[str]
    passed: list[tuple[int, str]]
    last: tuple[int, str]
    ended: bool
    # The scope's rows, read with a counted page; None for another page.
    total: int | None = None


class TableReader:
    """One turn of one table source. What it listed is its evidence. `lag_s` is the age
    up to which a per-document row's list is sent, None for a namespace source, and
    `wall` reads seconds since 1970, which that age is measured on."""

    # A database answers no rate limit for the turn to learn from: the turn paces it
    # only to a rate a namespace admin declared for the source.
    budgeted: ClassVar[bool] = False

    def __init__(
        self,
        config: _Config,
        statements: _Statements,
        session: _Session,
        binding: SyncBinding,
        *,
        lag_s: int | None,
        wall: Callable[[], float],
        pages_per_call: int = PAGES_PER_CALL,
    ) -> None:
        self._config, self._statements, self._session = config, statements, session
        self._item = {"item": binding.items[0]} if config.columns.container else {}
        # The source as a log line names it: its namespace and name.
        self._source = f"{binding.namespace}/{binding.name}"
        self._pages_per_call = pages_per_call
        # A column table marks each row it removes, and may drop a row it keeps no
        # longer: a copy is retired only for a row marked deleted.
        self.absence_retires = config.deletion_mode == "snapshot"
        self._lag_s, self._wall = lag_s, wall
        # A per-document row's revision names when its list was read (`_listed_revision`).
        self.revision_carries_access = lag_s is not None
        # Whether a row with a body format the contract does not name was logged.
        self._format_logged = False
        # Whether this reader's listing read a page: without one, nothing shows that
        # the table still answers for the item.
        self._readable = False
        self._profile = config.fields.profile if config.fields is not None else None
        # The profile each row is read through, '' for none, and what it did over the
        # turn's fetches (`sync_types.Profiled`).
        self.fields_digest = self._profile.digest if self._profile is not None else ""
        self.field_counts = FieldCounts()

    def _hidden(self, row: dict[str, Any]) -> bool:
        """Whether the row is gone for this source: marked deleted, or marked private
        while the profile does not allow private rows. A mapped private mark that is
        NULL names no audience, so it reads as private."""
        return bool(row.get("deleted")) or (
            row.get("private", 0) != 0 and not self._config.allow_private
        )

    async def _refuse_stale(self, deadline: float) -> None:
        """End the turn when the newest `fresh_until` of the item's rows has passed, by
        the clock of the table's ClickHouse: what feeds the table has stopped, so its
        rows show nothing about the documents now."""
        if not self._statements.stale:
            return
        found = await self._session.rows(
            self._statements.stale, self._item, most=1, deadline=deadline
        )
        if len(found) != 1 or found[0].get("stale"):
            newest = found[0].get("newest") if found else None
            log.warning(
                "table source is stale: source=%r fresh_until=%s",
                self._source,
                newest if isinstance(newest, str) else "",
            )
            raise ReaderError("upstream_unavailable")

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        """The table's rows in two legs, a `Page` per statement of `page_rows`. The walk
        lists every row newest first, by `(updated_at, id)`. The listing by change lists
        oldest first the rows written since the walk began: it starts after the walk's
        first row, and later LOOKBACK_MS before the newest row it named, so a row edited
        after the walk passed it is listed at its new revision.

        A call starts a walk when its checkpoint holds none this reader wrote, or when
        it is `full` and neither a walk nor the listing by change after one is open. It
        lists by change once the walk ended. Any other call lists by change, then goes
        on with an open walk, leaving out the rows the listing by change named below the
        walk's cursor. Each position a call stops at is its checkpoint, so a call that
        goes on from one lists what the call that stopped there would have, on a table
        nobody wrote in between. Only the last page of a call that started the walk,
        ended it and then listed by change to the end is complete, and of a snapshot
        table only while the scope held the rows it named (`_snapshot_held`). That call
        named every row the table held while it ran, but for one an edit moved past the
        walk's cursor to a time no later than the walk's first row, so the absence check
        asks the table about each copy it did not name (`still_held`). One call lists
        PAGES_PER_CALL pages at most and leaves `more` true on its last page when rows
        are left."""
        cursor = _decode(checkpoint)
        legs: tuple[_Leg, ...]
        if cursor is None or (full and cursor.down is None and not cursor.walked):
            cursor, legs, started = _WALK, ("walk", "changes"), True
        else:
            legs = ("changes", "walk") if cursor.down is not None else ("changes",)
            started = False
        # Whether the walk's next page is its first, whose first row is the table's
        # newest: the listing by change starts after it.
        first = started
        # The rows a listing by change named below the open walk's cursor, by time and
        # id, which its LOOKBACK_MS reaches when the walk is within it of the newest
        # row: the walk leaves them out, so a call names a row twice only when it
        # moved. Like the engine's record of the ids a turn listed, it holds no more
        # than the rows one call reads.
        named: set[tuple[int, str]] = set()
        # A snapshot table's call that starts a walk counts the scope's rows with the
        # walk's first page, and the rows it names.
        counted = started and self._config.deletion_mode == "snapshot"
        total: int | None = None
        seen = 0
        await self._refuse_stale(deadline)
        leg = 0
        for _ in range(self._pages_per_call):
            if legs[leg] == "walk":
                assert cursor.down is not None  # a call walks only while a walk is open
                read = await self._page(
                    cursor.down,
                    walk=True,
                    skip=named,
                    counted=counted and first,
                    deadline=deadline,
                )
                up = cursor.up
                if first:
                    up, first = (read.passed[0] if read.passed else (0, "")), False
                    total = read.total
                down = None if read.ended else read.last
                cursor = _Cursor(up, down, walked=started and read.ended)
            else:
                at, key = cursor.up
                start = (at, key) if key else (max(0, at - LOOKBACK_MS), "")
                read = await self._page(start, walk=False, skip=named, deadline=deadline)
                if cursor.down is not None:
                    # The walk this listing goes on with reads them again.
                    named.update(row for row in read.passed if row < cursor.down)
                # A listing that ended keeps the newest time any listing named.
                up = (max(at, read.last[0]), "") if read.ended else read.last
                cursor = replace(cursor, up=up, walked=cursor.walked and not read.ended)
            seen += len(read.items) + len(read.gone)
            final = read.ended and leg == len(legs) - 1
            complete = started and final
            if complete and counted:
                complete = await self._snapshot_held(total, seen, deadline)
            yield Page(read.items, read.gone, _encode(cursor), complete, more=not final)
            if final:
                return
            if read.ended:
                leg += 1

    async def _page(
        self,
        after: tuple[int, str],
        *,
        walk: bool,
        skip: AbstractSet[tuple[int, str]] = frozenset(),
        counted: bool = False,
        deadline: float,
    ) -> _Read:
        """One page of the walk, or of the listing by change, from the row `after`. A row
        in `skip` is passed and not listed. A `counted` walk page also reads the count of
        the scope's rows."""
        values = {
            "at": _stamp(after[0]),
            "id": after[1],
            "id_bytes": str(MAX_ID_BYTES),
            "page_rows": str(self._config.page_rows),
            **self._item,
        }
        statement = self._statements.walk if walk else self._statements.listing
        if counted:
            statement = self._statements.first_page
        found = await self._session.rows(
            statement, values, most=self._config.page_rows, deadline=deadline
        )
        self._readable = True
        total = (_count(found[0].get("total")) if found else 0) if counted else None
        items: list[Listed] = []
        gone: list[str] = []
        passed: list[tuple[int, str]] = []
        last = after
        for row in found:
            at, key = answered_ms(row.get("at")), _key(row)
            if at is None or key is None:
                # The statement answers a time and an id for every row: without them
                # the cursor cannot pass the row.
                raise ReaderError("upstream_unavailable")
            if (at, key) == last:
                continue  # a second row of one key
            out_of_order = ((at, key) > last) if walk else ((at, key) < last)
            if out_of_order:
                # The table's order is not the leg's, as with a time column finer than
                # a millisecond: no listing would name this row.
                raise ReaderError("protocol")
            last = at, key
            passed.append(last)
            if last in skip:
                continue
            if self._hidden(row):
                gone.append(key)
            else:
                # A revision that is no UTF-8 names nothing: the row is listed without
                # one, so the engine fetches it and the fetch refuses it.
                revision = self._listed_revision(row, at)
                if utf8_size(revision) is None:
                    revision = ""
                items.append(Listed(key, revision, iso_time(at), "", ""))
        ended = len(found) < self._config.page_rows
        if not ended and last == after:
            # A page of rows the cursor does not pass: the leg would not end.
            raise ReaderError("protocol")
        return _Read(items, gone, passed, last, ended, total)

    async def _snapshot_held(self, total: int | None, seen: int, deadline: float) -> bool:
        """Whether the scope still holds the rows the walk's first page counted after
        the call's last page, and the call named that many: a row added or removed while
        it was read would make its absence say nothing about the table. A row added
        above the walk's first row and another removed below its cursor change neither,
        and the call then named the table as it ended."""
        values = {"id_bytes": str(MAX_ID_BYTES), **self._item}
        found = await self._session.rows(
            self._statements.end_count, values, most=1, deadline=deadline
        )
        ended = _count(found[0].get("total")) if len(found) == 1 else None
        if total is not None and ended == total == seen:
            return True
        log.warning(
            "table snapshot changed during its listing: source=%r total=%s ended=%s seen=%d",
            self._source,
            total,
            ended,
            seen,
        )
        return False

    def _listed_revision(self, row: dict[str, Any], at: int) -> str:
        """What names the row's content (`_revision`), with when a per-document row's
        list was read."""
        revision = _revision(row, at)
        if self._lag_s is None or utf8_size(revision) is None:
            # A revision that is no UTF-8 names nothing, with the time or without it.
            return revision
        return revision_with_access(revision, answered_ms(row.get("acl_at")))

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        values = {"id": document_id, "text_bytes": str(MAX_TEXT_BYTES), **self._item}
        found = await self._session.rows(self._statements.body, values, most=1, deadline=deadline)
        # A row that left the item, or that is now marked deleted or private, is no
        # document; `removed` is the call that reports it gone.
        if not found or self._hidden(found[0]):
            raise ReaderError("protocol")
        row = found[0]
        access = None
        if self._lag_s is not None:
            # Nothing of a row whose list is missing or too old is sent: its copy keeps
            # the list it holds, which the server stops serving once that one is too old.
            read = access_of(row, now_ms=int(self._wall() * 1000), lag_s=self._lag_s)
            if isinstance(read, str):
                raise ReaderError(read)
            access = read
        if row.get("too_large"):
            raise ReaderError("too_large")
        updated = answered_ms(row.get("at"))
        content, body_format = self._content(row)
        body = content.get("body")
        if not isinstance(body, str) or updated is None:
            # A NULL body is this row's defect: the engine counts `protocol` against
            # the one document, and the rows listed after it are still read. A NULL
            # title, link, date or revision reads as none.
            raise ReaderError("protocol")
        # The statement bounds the body, or a profile's kept columns together as JSON,
        # by MAX_TEXT_BYTES, and `render` bounds a rendering, each by the bytes the table
        # holds. Half of a surrogate pair, which an answer carries as those bytes, is no
        # text: in the body or any other value the document keeps it is this row's
        # defect, as a NULL body is.
        title = _text(content, "title") or document_id
        link = _link(_text(content, "link"))
        revision = self._listed_revision(row, updated)
        tags, left_out = kept_tags(content.get("tags"))
        author = _text(content, "author")
        labels = self._labels(row)
        run = _text(row, "derived_from_run")
        declared = (*(labels or ()), run)
        if any(
            utf8_size(value) is None
            for value in (body, title, link, revision, author, *tags, *declared)
        ):
            raise ReaderError("protocol")
        if left_out:
            log.info("table source left out tags: source=%r tags=%d", self._source, left_out)
        text, mime_type = self._sent(body, body_format)
        return SyncDocument(
            id=document_id,
            title=title,
            text=text,
            link=link,
            revision=revision,
            modified_at=iso_time(answered_ms(row.get("date"))),
            tags=tags,
            mime_type=mime_type,
            access=access,
            created_at=iso_time(answered_ms(row.get("created_at"))),
            author=author,
            fields_digest=self.fields_digest,
            labels=labels,
            derived_from_run=run,
        )

    def _labels(self, row: dict[str, Any]) -> tuple[str, ...] | None:
        """The namespaces a row declares it was produced from; None for a profile that
        maps no `labels` column. A value that is not an array of strings is this row's
        defect."""
        if self._config.columns.labels is None:
            return None
        value = row.get("labels")
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ReaderError("protocol")
        return tuple(value)

    def _sent(self, body: str, body_format: str) -> tuple[str, str]:
        """The text a body of `body_format` is sent as, and its media type: HTML as
        Markdown, refused `too_large` when that passes MAX_TEXT_BYTES. A format the
        contract does not name is this row's defect, logged once a turn by its length."""
        mime_type = row_mime(body_format)
        if mime_type is None:
            if not self._format_logged:
                self._format_logged = True
                log.warning(
                    "table source row names an unknown body format: source=%r length=%d",
                    self._source,
                    len(body_format),
                )
            raise ReaderError("protocol")
        if body_format == "html":
            body = to_markdown(body).text
            if (utf8_size(body) or 0) > MAX_TEXT_BYTES:
                raise ReaderError("too_large")
        return body, mime_type

    def _content(self, row: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """The row's title, body, link, tags and author, and the body's format: the
        row's own, else the profile's. Through a profile they are the profiled record's
        columns of those names, the body its rendering, which is text, when the body
        column is not in it as text."""
        body_format = _text(row, "body_format") or self._config.body_format
        if self._profile is None:
            return row, body_format
        record = {name: row.get(f"kept_{n}") for n, name in enumerate(self._statements.kept)}
        try:
            profiled = self._profile.apply(record, self.field_counts)
        except Unappliable:
            raise ReaderError("profile_refused") from None
        columns = self._config.columns
        content = {
            "title": profiled.get(columns.title),
            "link": profiled.get(columns.link),
            "tags": profiled.get(columns.tags) if columns.tags else None,
            "body": profiled.get(columns.body),
            "author": profiled.get(columns.author) if columns.author else None,
        }
        if not isinstance(content["body"], str):
            try:
                content["body"] = render(profiled, MAX_TEXT_BYTES)
            except TooLarge:
                raise ReaderError("too_large") from None
            except NonFinite:
                raise ReaderError("protocol") from None
            body_format = "text"
        return content, body_format

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """Whether the table still serves the row to this source. `gone` needs a row
        the table marks deleted or private and a listing this reader read before it; a
        row that is absent is `unknown`. The server's rate limit raises `rate_limited`,
        which ends the turn as at any step; every other failure is `unknown`."""
        if not self._readable:
            return "unknown"
        try:
            found = await self._session.rows(
                self._statements.marks, {"id": document_id, **self._item}, most=1, deadline=deadline
            )
        except ReaderError as e:
            if e.code == "rate_limited":
                raise
            return "unknown"
        if not found:
            return "unknown"
        return "gone" if self._hidden(found[0]) else "present"

    def held_batches(self, document_ids: list[str]) -> Iterator[list[str]]:
        """`document_ids` in order, in batches of one `still_held` statement each: at
        most HELD_IDS ids, whose parameters take at most HELD_QUERY_CHARS of the URL. A
        short id costs little, so a large deletion asks about hundreds a statement."""
        batch: list[str] = []
        size = 0
        for one in document_ids:
            # The parameter as `_send` encodes it, under the longest name, with its "&".
            chars = len(urlencode([_parameter(f"id_{HELD_IDS}", one)])) + 1
            if batch and (len(batch) == HELD_IDS or size + chars > HELD_QUERY_CHARS):
                yield batch
                batch, size = [], 0
            batch.append(one)
            size += chars
        if batch:
            yield batch

    async def still_held(self, document_ids: list[str], *, deadline: float) -> set[str]:
        """The ids of `document_ids` whose newest row of the item this source may read,
        in one statement of a batch `held_batches` cut: the absence check reports none
        of them absent. A row marked deleted, or private while the profile does not allow
        private rows, is gone (`_hidden`), so the copy of one an edit marked and moved
        past the walk is retired too. A failure raises `ReaderError`."""
        values = {f"id_{n}": one for n, one in enumerate(document_ids)}
        found = await self._session.rows(
            self._statements.held(len(document_ids)),
            {**values, **self._item},
            most=len(document_ids),
            deadline=deadline,
        )
        return {_text(row, "id") for row in found if not self._hidden(row)} & set(document_ids)


class TableSource:
    """The reader class of a table profile: `{"reader": "table", "origin": ...}` and the
    keys of `_Config`. A profile without an origin, with a credential file, with a
    name that is no plain identifier or with a key or value outside `_Config` raises
    `ValueError`, and one that breaks the table contract `ProfileRefused` with the
    rule's code.

    `transport` and `resolve` are what the statements are sent with and the origin's
    name resolved with, `pages_per_call` is the pages one call lists and `wall` reads
    the seconds since 1970 a row's list is aged on. The worker passes none, so every
    profile gets a transport that reads no proxy setting, the resolver its
    `allow_private_address` asks for, PAGES_PER_CALL and the system clock; a test
    passes its own. `sleep` is taken as `ReaderClass` asks and never called: a
    statement waits for no delay after the one before it."""

    def __init__(
        self,
        profile: Profile,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        pages_per_call: int = PAGES_PER_CALL,
        wall: Callable[[], float] = time.time,
    ) -> None:
        upstream = profile.upstream
        if upstream is None or upstream.sends_credential:
            raise ValueError("a table profile names an origin and no credential file")
        refused = declared_refusal(profile.config)
        if refused is not None:
            raise refused
        try:
            self._config = _Config.model_validate_json(json.dumps(dict(profile.config)))
        except ValidationError as e:
            refused = refusal_in(e)
            if refused is None:
                raise
            raise refused from None
        self._statements = _Statements(self._config)
        self._origin = upstream.origin
        self._transport = transport
        self._resolve = resolve or (
            _any_address if self._config.allow_private_address else resolve_public_address
        )
        # Whether the transport is this class's to build and to close.
        self._owns_transport = transport is None
        self._pages_per_call = pages_per_call
        self._wall = wall

    async def aclose(self) -> None:
        """Close the transport this class built. One it was given stays open."""
        if self._owns_transport and self._transport is not None:
            transport, self._transport = self._transport, None
            await transport.aclose()

    def reader(self, binding: SyncBinding) -> SourceReader:
        config = self._config
        allowed = config.items if config.columns.container else (WHOLE_TABLE,)
        if (
            binding.namespace not in config.namespaces
            or binding.selection != "listed"
            or len(binding.items) != 1
            or binding.items[0] not in allowed
        ):
            # The profile was approved for other namespaces or other items.
            raise ReaderError("tool_not_allowed")
        lag_s = self._served_lag_s(binding)
        if self._transport is None:
            # Built on the first turn: `--check` opens nothing.
            self._transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        session = _Session(self._origin, config, self._transport, self._resolve)
        return TableReader(
            config,
            self._statements,
            session,
            binding,
            lag_s=lag_s,
            wall=self._wall,
            pages_per_call=self._pages_per_call,
        )

    def _served_lag_s(self, binding: SyncBinding) -> int | None:
        """The age up to which a row's list is sent, None for a namespace source:
        the assignment's bound, else the profile's lag. A per-document profile is served
        only to a mirrored assignment, whose bound is no longer than the profile's lag,
        and a namespace profile to no mirrored one: each refusal is `tool_not_allowed`."""
        config = self._config
        source = f"{binding.namespace}/{binding.name}"
        per_document = config.access == "per_document"
        if per_document != (binding.access == "mirrored"):
            log.warning(
                "table source access mode differs from its assignment: "
                "source=%r profile=%s assigned=%s",
                source,
                config.access,
                binding.access,
            )
            raise ReaderError("tool_not_allowed")
        if not per_document:
            return None
        lag_s = config.permission_lag_s
        assert lag_s is not None  # set for every per-document profile (`_Config._held_to`)
        bound = binding.permission_lag_bound_s
        if bound > lag_s:
            log.warning(
                "table source bound above the profile's permission lag: source=%r bound=%d lag=%d",
                source,
                bound,
                lag_s,
            )
            raise ReaderError("tool_not_allowed")
        return bound or lag_s
