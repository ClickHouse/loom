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
  and any value but 2 ends it. The turn then checks the table contract before its first
  read (`table_kit`): a user that holds any grant but a reader's, itself or through a
  role, ends it `tool_not_allowed`, and so does an access column on a namespace
  profile's table; a mapped column that is missing, not granted to the user or of a
  type the contract does not admit, or a column the field profile keeps that is missing
  or not granted to the user, ends it `mapping_changed`, and a row whose `updated_at` is
  ahead of the table server's clock `protocol`. A full listing that starts a walk first
  checks that no two rows share an id.
- After that read, the session sends `SHOW GRANTS` and `SHOW GRANTS FINAL` and fixed
  reads of `system.enabled_roles` and `system.columns`; every other statement is a
  `SELECT` built from the profile's names alone. Each has a time limit and bounds on its
  result that throw. A value is a parameter the ClickHouse server parses, never a part
  of the statement.
- The password is read from its file at each turn and sent in a header.

A row marked deleted, or marked private while the profile does not allow private rows,
is reported gone and never read.

A profile declares the table contract it holds to (`table_contract`): `contract: 1`, who
reads the copies (`access`) and how a row's document goes (`deletion_mode`). A
`per_document` source is assigned mirrored, with a bound on a list's age no longer than
the profile's `permission_lag_s`: its listing's revision carries the time each row's
list was read, so a list read again is sent again, and a row whose list is older than
the shorter of the two, or was never read, is sent to nobody, its body not read when the
listing already showed it. A `column` table retires a copy only for a row it marks
deleted, or private while the profile does not allow private rows. A `snapshot` table
also retires the copy of a row no longer in it, after a listing that one call read whole
while the count of the scope's rows stayed the one it named: a row added or removed
while it was read leaves the listing incomplete, and the next full listing tries again.

A row's `body_format`, when the profile maps one, says what its body is: `text`,
`markdown` or `html`, which is sent as Markdown. A row that names any other format is
counted against that row alone.

A row's `links`, when the profile maps them, are a JSON array of link objects as text,
and its `facets` a map of field names to their values: both are sent with the copy, which
the server checks. A `links` text that is no JSON array, or longer than LINKS_TEXT_BYTES,
is sent as no link and counted `links_invalid`, and so is each link object JSON cannot
send; a facet value the put cannot keep is counted `facets_invalid`.

A profile with `fields` reads a row as a record of the columns its keep paths name, and
no other, through the field profile (`field_profile`): the copy's title, link, tags and
text are the record's columns of those names after the profile, the text its rendering
when the body column is not kept. A row whose kept columns take more than
MAX_TEXT_BYTES together as JSON, as ClickHouse's `toJSONString` writes them, refuses with
`too_large`, and one the profile cannot be applied to with `profile_refused`. The row's
id, times and revision are the listing's, read whatever the profile keeps.

A profile with a `thread` block (`shape: issue_thread`) reads each row as an issue
thread and sends it as one record the server composes (`issue_thread`): the title, body,
link, author and creation time are the document's columns, and the block maps the
number, the state, the labels, the author's email, and the comments and field changes,
each a JSON array of the record's objects as text, the changes kept only for its
`event_fields`. The body, comments and changes take at most MAX_TEXT_BYTES together. A
comments or changes value that is no JSON array of objects is that row's defect,
`shape_column_invalid`, and a row with no creation time or date
`shape_record_incomplete`.

A `thread` block with `shape: email_thread` reads each row as an email thread
(`email_thread`): the body column holds its messages, a JSON array of the record's
message objects as text, at most MAX_TEXT_BYTES, and the block maps the mailbox it was
read from and, optionally, the upstream's conversation id. Of each message's headers
only those that mark automated mail are sent. A messages value that is no JSON array of
objects is that row's defect, `shape_column_invalid`, and a row with no message or no
mailbox `shape_record_incomplete`. The copy's title is the title column's, else the
thread's subject.

A profile with `body_format: object` reads a manifest: each row names a file in an
S3-compatible store (`object_uri`) with its media type, size and SHA-256, and the copy is
that file, which the turn uploads under its claim and puts (`objects`). Such a row has no
body. A row whose object is outside the buckets and prefixes the profile's `objects`
block allows is refused `object_outside` with no request, and one whose object columns
the contract refuses `protocol`. Without a `revision` column, a row is revised by its
object's SHA-256, so an unchanged object is never read again.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import ipaddress
import itertools
import json
import logging
import re
import socket
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
from collections.abc import Set as AbstractSet
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal, NamedTuple
from urllib.parse import urlencode

import httpx
from pydantic import Field, StringConstraints, ValidationError, model_validator

from .. import budget, email_thread, issue_thread
from .._mcp_transport import AddressResolutionError, _is_public, resolve_public_address
from .._startup import Strict, read_token
from .._syntax import (
    ProfileRefused,
    canonical,
    loads_once,
    put_link,
    utf8_size,
    visible_ascii,
)
from ..field_profile import FieldCounts, FieldsSpec, NonFinite, TooLarge, Unappliable, render
from ..issue_thread import DEFAULT_EVENT_FIELDS, EVENT_FIELDS_MAX, EventField, Shape
from ..objects import (
    ObjectReader,
    ObjectRef,
    ObjectsConfig,
    allowed,
    parse_object_uri,
)
from ..sync_binding import SyncBinding
from ..sync_types import (
    Listed,
    ObjectMismatch,
    ObjectMissing,
    ObjectRefused,
    OriginalRow,
    Page,
    ReaderError,
    SourceReader,
    SyncDocument,
    Withheld,
)
from ..upstream_http import REQUEST_TIMEOUT_S, Address, Resolver, SiteTransport, loop_time
from .grants import ENABLED_ROLES
from .html_text import to_markdown
from .table_contract import (
    ACCESS_COLUMNS,
    OBJECT_COLUMNS,
    access_of,
    answered_ms,
    content_revision,
    declared_refusal,
    iso_time,
    refusal_in,
    revision_with_access,
    row_mime,
    withheld_at,
)
from .table_kit import (
    CLOCK_SKEW_S,
    KIT_CODES,
    Finding,
    KitResult,
    answered_count,
    judge_access_columns,
    judge_clock,
    judge_columns,
    judge_endpoint,
    judge_freshness,
    judge_grants,
    judge_object_rows,
    judge_readonly,
    judge_snapshot,
    judge_unique,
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
# The put's bound on a partition, in characters: a longer one is cut.
MAX_PARTITION_CHARS = 128
# The put's bounds on the tags of one upload, and the prefixes of the tags it sets itself.
MAX_TAGS = 32
MAX_TAG_CHARS = 64
RESERVED_TAG_PREFIXES = ("source:", "source-id:", "source-kind:")
# The ids one `still_held` statement names at most, under the 1,000 fields of a URL a
# ClickHouse server reads by default, and the characters of URL query their parameters,
# or a sample statement's, take at most, as `_send` encodes them: the HTTP client refuses
# a query over 65,536, and the item's parameter and the statement's limits take less
# than the rest.
HELD_IDS = 500
HELD_QUERY_CHARS = 32 * 1024
# The longest `links` text a row's links are read from, in bytes.
LINKS_TEXT_BYTES = 65_536
# The put's bounds on one upload's links, on its facet fields, on a field's values and on
# the characters of a field's name and of a value: the rest are counted. The server's
# unit tests hold them equal to the put's (`test_worker_put_bounds_parity.py`).
PUT_LINKS_MAX = 200
PUT_FACETS_MAX = 32
PUT_FACET_VALUES_MAX = 50
PUT_FACET_NAME_CHARS_MAX = 64
PUT_FACET_VALUE_CHARS_MAX = 256
# The rows a grant statement, and the columns statement, may answer.
GRANT_ROWS = 1000
COLUMN_ROWS = 10_000
# An object row's bounds: the largest object, the longest media type and file name in
# characters, and the people a recording names, at most, in at most this many bytes of
# JSON; a name and an email take the put's bounds.
MAX_OBJECT_BYTES = 2**41
MAX_MEDIA_TYPE_CHARS = 255
MAX_FILENAME_CHARS = 255
MAX_PARTICIPANTS = 1000
MAX_PARTICIPANTS_BYTES = 1_000_000
MAX_NAME_CHARS, MAX_EMAIL_CHARS = 200, 320
_MEDIA_TYPE = re.compile(r"^[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
# What `table-check` reads of a profile's objects: the newest rows by default, and at most
# MAX_SAMPLE_ROWS, each object read whole while the bytes read stay within a bound.
SAMPLE_ROWS = 20
MAX_SAMPLE_ROWS = 10_000
SAMPLE_BYTES = 1024**3
# The sampled rows one statement reads at most: their participants, each at most
# MAX_PARTICIPANTS_BYTES, take at most half of MAX_RESULT_BYTES.
SAMPLE_BATCH_ROWS = 32
# How each way an object differs from its row reads in `table-check`'s detail line.
_DIFFERS = {"size": "size differs", "sha256": "sha256 differs", "encoding": "served encoded"}

# The last millisecond a `DateTime64(3)` holds, 2299-12-31 23:59:59.999: a walk starts
# below it.
_TOP_MS = 10_413_791_999_999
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
    of a row moves forward, and `container` and `partition` are strings. A profile of
    objects maps no `body`, and the object columns in its place."""

    id: _Name
    title: _Name
    body: _Name | None = None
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
    # The partition of the row inside its source, such as a region: the absent share is
    # judged per partition.
    partition: _Name | None = None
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
    # The row's declared links, a JSON array of objects with `relation`, `target` and
    # optional `attributes`, as text; and its facets, a map of field names to values.
    links: _Name | None = None
    facets: _Name | None = None
    # What a row produced from Loom reads declares it came from: an array of the
    # namespaces it read, empty for content from outside Loom, and a string naming the
    # run whose recorded reads it derives from. A source assigned `derived` refuses a row
    # that declares neither.
    labels: _Name | None = None
    derived_from_run: _Name | None = None
    # An object row's file: `s3://<bucket>/<key>` (a string), its media type (a string),
    # its size (an unsigned integer) and its SHA-256 (a string of hex digits); and for a
    # recording, a link to it (a string), when it started (a time) and who took part (a
    # string of a JSON array of `{"name", "email"}`).
    object_uri: _Name | None = None
    media_type: _Name | None = None
    size_bytes: _Name | None = None
    content_sha256: _Name | None = None
    recording_link: _Name | None = None
    started_at: _Name | None = None
    participants: _Name | None = None


class _ShapeColumns(Strict):
    """What a profile's `thread` block of either shape holds: the columns its rows' records
    read besides the document's own, each read as `thread_<key>`, and the media type of
    the records."""

    # The keys of the block that name no column.
    _settings: ClassVar[frozenset[str]] = frozenset({"shape"})
    media_type: ClassVar[str]

    def mapped(self) -> dict[str, str]:
        """Each mapped column by the name a statement reads it as (`thread_<key>`)."""
        found = self.model_dump(exclude_none=True, exclude=set(self._settings))
        return {f"thread_{key}": column for key, column in found.items()}


class _ThreadColumns(_ShapeColumns):
    """A profile's `thread` block: each row is an issue thread (`shape: issue_thread`),
    sent as one record the server composes (`issue_thread`), with these columns besides
    the document's own, each read as `thread_<key>`: the issue's number, state and
    author's email (strings), its labels (an array of strings), and its comments and
    field changes, each a JSON array of the record's objects as text. `event_fields`
    names the fields whose changes the record carries; the others never leave the
    worker."""

    _settings: ClassVar[frozenset[str]] = frozenset({"shape", "event_fields"})
    media_type: ClassVar[str] = issue_thread.MEDIA_TYPE

    shape: Shape
    number: _Name | None = None
    state: _Name | None = None
    labels: _Name | None = None
    author_email: _Name | None = None
    comments: _Name | None = None
    events: _Name | None = None
    event_fields: Annotated[tuple[EventField, ...], Field(max_length=EVENT_FIELDS_MAX)] = (
        DEFAULT_EVENT_FIELDS
    )


class _EmailThreadColumns(_ShapeColumns):
    """A profile's `thread` block for email threads (`shape: email_thread`): each row is
    one, sent as one record the server composes (`email_thread`), its messages the body
    column's, with these columns besides the document's own, each read as
    `thread_<key>`: the mailbox it was read from and the upstream's conversation id
    (strings)."""

    media_type: ClassVar[str] = email_thread.MEDIA_TYPE

    shape: email_thread.Shape
    mailbox: _Name
    conversation_id: _Name | None = None


class _Config(Strict):
    """A table profile's own keys."""

    # The table contract the profile holds to.
    contract: Literal[1]
    # `namespace`: every reader of the source's namespace reads every copy.
    # `per_document`: each row's own access list says who reads its copy.
    access: Literal["namespace", "per_document"]
    # `column`: a row's document goes only when the table marks the row deleted, or
    # private while the profile does not allow private rows.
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
    # `object`: each row names a file in the store `objects` describes.
    body_format: Literal["text", "markdown", "object"] = "text"
    objects: ObjectsConfig | None = None
    allow_private: bool = False
    allow_private_address: bool = False
    page_rows: Annotated[int, Field(ge=1, le=10_000)] = 1000
    # The columns of a row that may leave the worker, and how they are redacted.
    fields: FieldsSpec | None = None
    # Each row is an issue or an email thread, by the block's `shape`, sent as one record
    # with these columns.
    thread: Annotated[_ThreadColumns | _EmailThreadColumns, Field(discriminator="shape")] | None = (
        None
    )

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
    def _shaped(self) -> _Config:
        """A profile of threads maps the issue's body, or the email thread's messages, and
        reads it as it is: as text, with no body format column, no objects and no field
        profile, as the record is the server's to compose."""
        if self.thread is None:
            return self
        if self.columns.body is None:
            raise ProfileRefused(
                "a thread maps a body column", "$.columns.body", code="shape_columns_missing"
            )
        if self.body_format != "text" or self.columns.body_format is not None or self.fields:
            raise ValueError(
                "a thread reads the body as it is: body_format text, no body_format column "
                "and no fields"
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
        columns = self.columns
        mapped = [name for name in OBJECT_COLUMNS if getattr(columns, name) is not None]
        if self.body_format != "object":
            if columns.body is None or self.objects is not None or mapped:
                raise ValueError(
                    "a table profile of text maps a body column, and no objects block or "
                    "object column"
                )
            return self
        if (
            self.objects is None
            or not {"object_uri", "media_type", "size_bytes", "content_sha256"} <= set(mapped)
            or columns.body is not None
            or columns.body_format is not None
            or columns.links is not None
            or columns.facets is not None
            or self.fields is not None
        ):
            raise ValueError(
                "body_format object maps object_uri, media_type, size_bytes and "
                "content_sha256 with an objects block, and no body, body_format, links or "
                "facets column and no fields"
            )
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
        partition = (
            [f"toString({column(columns.partition)}) AS partition"] if columns.partition else []
        )
        within = f"{column(columns.container)} = {{item:String}}" if columns.container else ""
        inside = f" AND {within}" if within else ""
        key, at = column(columns.id), column(columns.updated_at)
        # A per-document row's list, each column mapped (`_Config._held_to`).
        acl: tuple[str, ...] = ()
        if config.access == "per_document":
            acl = tuple(getattr(columns, name) for name in ACCESS_COLUMNS)
        # When the row's list was read: the listing's revision carries it.
        acl_at = [f"{milliseconds(acl[-1])} AS acl_at"] if acl else []
        # A profile of objects maps its file's SHA-256, which revises a row without a
        # revision column (`_revision`).
        sha256 = (
            [f"lower(toString({column(columns.content_sha256)})) AS content_sha256"]
            if columns.content_sha256
            else []
        )
        # The row's date when the profile maps one: the time its upload carries, which the
        # item floor judges a listed row by. Without one, the upload carries `at`.
        dated = [f"{milliseconds(columns.date)} AS date"] if columns.date else []
        listed = [
            f"{key} AS id",
            f"{milliseconds(columns.updated_at)} AS at",
            *dated,
            *revision,
            *partition,
            *marks,
            *acl_at,
            *sha256,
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
        # The scope's count, the listing's estimate: a snapshot listing reads it with its
        # walk's first page, as a scalar of that statement, and again after its last page;
        # a column listing reads it alone, before its first page.
        self.first_page = page(*walk, counted=True)
        self.end_count = f"SELECT count() AS total {scope} FORMAT JSON"
        # The newest row of the item of each id the absence check asks about, with its
        # marks: the text before the ids' parameters and after them.
        held = ", ".join([f"{key} AS id", *marks])
        self._held = (
            f"SELECT {held} FROM {table} WHERE {key} IN (",
            f"){inside} ORDER BY {at} DESC LIMIT 1 BY {key} FORMAT JSON",
        )
        title, link = f"{column(columns.title)} AS title", f"{column(columns.link)} AS link"
        tags = [f"{column(columns.tags)} AS tags"] if columns.tags else []
        self.kept: tuple[str, ...] = ()
        over = ""
        if config.body_format == "object":
            # No body: the row's file and what describes it.
            content = [title, link, *tags, *sha256, *_object_columns(columns, column, milliseconds)]
        elif config.fields is None:
            assert columns.body is not None  # mapped on every profile of text (`_Config`)
            body = column(columns.body)
            thread = config.thread
            # A thread's comments and changes are its text too: the bound is on all three,
            # each NULL read as '', so a NULL body still bounds the other two.
            texts = [body]
            if isinstance(thread, _ThreadColumns):
                named = (columns.body, thread.comments, thread.events)
                texts = [f"ifNull({column(c)}, '')" for c in named if c]
            over = f"{' + '.join(f'length({t})' for t in texts)} > {{text_bytes:UInt64}}"
            content = [
                title,
                f"if({over}, '', {body}) AS body",
                link,
                *tags,
                *([f"{column(columns.links)} AS links"] if columns.links else []),
                *([f"{column(columns.facets)} AS facets"] if columns.facets else []),
            ]
            for name, mapped in (thread.mapped() if thread is not None else {}).items():
                value = column(mapped)
                if name in ("thread_comments", "thread_events"):
                    value = f"if({over}, '', {value})"
                content.append(f"{value} AS {name}")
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
            *([f"{over} AS too_large"] if over else []),
            f"{milliseconds(columns.updated_at)} AS at",
            f"{milliseconds(columns.date or columns.updated_at)} AS date",
            *revision,
            *partition,
            *content,
            *marks,
            *access,
            *described,
        ]
        # The newest row of the key: a table that is not read `FINAL` may hold a row twice.
        one = f"FROM {table} WHERE {key} = {{id:String}}{inside} ORDER BY {at} DESC LIMIT 1"
        self.body = f"SELECT {', '.join(read)} {one} FORMAT JSON"
        # The newest row of the item of each id `table-check` samples, as `body` reads
        # one, with its id: the text before the ids' parameters and after them.
        sampled = ", ".join([f"{key} AS id", *read])
        self._bodies = (
            f"SELECT {sampled} FROM {table} WHERE {key} IN (",
            f"){inside} ORDER BY {at} DESC LIMIT 1 BY {key} FORMAT JSON",
        )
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
        # The contract's checks (`table_kit`): the user's grants and its roles', the
        # table's columns, the newest time and the ids of the rows a listing names, as
        # it reads them, and, for a per-document table, its rows' access check times.
        where = f" WHERE {within}" if within else ""
        self.grants = "SHOW GRANTS FORMAT JSON"
        self.grants_final = "SHOW GRANTS FINAL FORMAT JSON"
        self.roles = f"{ENABLED_ROLES} FORMAT JSON"
        self.columns = (
            "SELECT name, type FROM system.columns "
            "WHERE database = {db:String} AND table = {t:String} FORMAT JSON"
        )
        # Over the rows a listing names: a row with no id or one past the bound is never
        # listed, so it neither moves a listing's time past the clock nor names a
        # document twice.
        self.clock = (
            f"SELECT max({at}) <= now64(3) + toIntervalSecond({{skew:UInt32}}) AS ok "
            f"{scope} FORMAT JSON"
        )
        self.unique = f"SELECT count() AS n, uniqExact(sipHash128({key})) AS u {scope} FORMAT JSON"
        self.freshness = ""
        if acl:
            checked = column(acl[-1])
            self.freshness = (
                f"SELECT countIf({checked} IS NULL) AS missing, "
                f"countIf({checked} < now64(3) - toIntervalSecond({{lag:UInt32}})) AS stale "
                f"FROM {table}{where} FORMAT JSON"
            )

    def held(self, count: int) -> str:
        """The statement that answers, for each of `count` ids, the parameters
        `{id_0:String}` on, the newest row of the item that holds it, with its marks."""
        return _with_ids(self._held, count)

    def bodies(self, count: int) -> str:
        """The statement that answers, for each of `count` ids, the parameters
        `{id_0:String}` on, the newest row of the item that holds it as `body` reads it,
        with its id."""
        return _with_ids(self._bodies, count)


def _with_ids(around: tuple[str, str], count: int) -> str:
    """The statement whose text before its ids and after them `around` holds, naming
    the parameters of `count` ids, `{id_0:String}` on."""
    start, end = around
    return start + ", ".join(f"{{id_{n}:String}}" for n in range(count)) + end


def _id_batches(ids: Iterable[str], most: int) -> Iterator[list[str]]:
    """`ids` in order, in batches of one statement each: at most `most` ids, whose
    parameters take at most HELD_QUERY_CHARS of the URL."""
    batch: list[str] = []
    size = 0
    for one in ids:
        # The parameter as `_send` encodes it, under the longest name, with its "&".
        chars = len(urlencode([_parameter(f"id_{most}", one)])) + 1
        if batch and (len(batch) == most or size + chars > HELD_QUERY_CHARS):
            yield batch
            batch, size = [], 0
        batch.append(one)
        size += chars
    if batch:
        yield batch


def _object_columns(
    columns: _Columns, column: Callable[[str], str], milliseconds: Callable[[str], str]
) -> list[str]:
    """What an object row's read answers of its file but its SHA-256: each text as text,
    the media type lower-cased, the size as text, a time as its milliseconds, and the
    participants only when they fit MAX_PARTICIPANTS_BYTES, with whether they did not."""
    uri, media_type, size = columns.object_uri, columns.media_type, columns.size_bytes
    # Each mapped on every profile of objects (`_Config`).
    assert uri is not None and media_type is not None and size is not None
    read = [
        f"toString({column(uri)}) AS object_uri",
        f"lower(toString({column(media_type)})) AS media_type",
        f"toString({column(size)}) AS size_bytes",
    ]
    if columns.recording_link:
        read.append(f"toString({column(columns.recording_link)}) AS recording_link")
    if columns.started_at:
        read.append(f"{milliseconds(columns.started_at)} AS started_at")
    if columns.participants:
        people = column(columns.participants)
        over = f"length({people}) > {{participants_bytes:UInt32}}"
        read += [f"{over} AS participants_too_large", f"if({over}, '', {people}) AS participants"]
    return read


async def _any_address(host: str) -> Address | None:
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


# A check of the session's start that a turn runs before its first read, and what it
# found: `table_kit`'s findings, from the statements of one step.
_Step = Callable[[httpx.URL], Awaitable[list[Finding]]]
# The checks after whose failure `table-check` runs no other: a later one would run as
# a user no turn reads with.
_STOPS = frozenset({"connect", "readonly", "grants"})


class _Session:
    """The statements of one turn, one at a time. Before the first, the password file is
    read, the origin's name is resolved to the one address the turn asks, and the table
    contract's checks run (`table_kit`): the session's `readonly` setting, the user's
    grants, the mapped and kept columns and the newest row's time. `scope` holds the
    statements' item, empty for a table without a container column. A failure raises
    `ReaderError`, and `kit` holds what the checks found once they ran."""

    def __init__(
        self,
        origin: str,
        config: _Config,
        statements: _Statements,
        transport: httpx.AsyncBaseTransport,
        resolve: Resolver,
        scope: Mapping[str, str],
    ) -> None:
        self._url = httpx.URL(origin)
        self._config, self._statements = config, statements
        self._transport, self._resolve = transport, resolve
        self.scope = dict(scope)
        self._pinned: httpx.URL | None = None
        self._password = ""
        self.kit: KitResult | None = None

    async def rows(
        self, statement: str, values: dict[str, str], *, most: int, deadline: float
    ) -> list[dict[str, Any]]:
        """The rows `statement` answers, at most `most`, with `values` as its
        parameters. `deadline` is on the running loop's clock, and nothing is sent
        once it has passed."""
        async with self._answering(deadline):
            if self._pinned is None:
                self._pinned = await self._start()
            return await self._send(self._pinned, statement, values, most)

    @contextlib.asynccontextmanager
    async def _answering(self, deadline: float) -> AsyncIterator[None]:
        """What a step of the session raises on failure: `ReaderError`, `timeout` once
        `deadline` has passed."""
        if loop_time() >= deadline:
            raise ReaderError("timeout")
        try:
            async with asyncio.timeout_at(deadline):
                yield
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
        shown to meet the contract: the first check that fails raises its code."""
        pinned = await self._connect()
        for _check, step in self._steps():
            for found in await step(pinned):
                if found.status == "FAIL":
                    raise self.refused(found)
        self.kit = KitResult(passed=True)
        return pinned

    def refused(self, found: Finding) -> ReaderError:
        """The error the failed check `found` ends the turn with, once `kit` holds it."""
        self.kit = KitResult.failed(found)
        return ReaderError(KIT_CODES[found.check])

    async def inspect(self, *, deadline: float) -> list[Finding]:
        """What `table-check` prints of the session's start: each check's finding, a
        check whose statement failed a FAIL that names the failure's code. A FAIL of
        `_STOPS` ends the checks; otherwise the session is pinned, and the statements
        sent after it run on the address the checks ran on."""
        try:
            async with self._answering(deadline):
                pinned = await self._connect()
        except ReaderError as e:
            return [Finding("connect", "FAIL", e.code)]
        findings: list[Finding] = []
        for check, step in self._steps():
            try:
                async with self._answering(deadline):
                    findings += await step(pinned)
            except ReaderError as e:
                findings.append(Finding(check, "FAIL", e.code))
            if any(f.status == "FAIL" and f.check in _STOPS for f in findings):
                return findings
        self._pinned = pinned
        return findings

    async def _connect(self) -> httpx.URL:
        """The origin at the one address this turn asks, with the password read."""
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
        return self._url.copy_with(host=str(address))

    def _steps(self) -> tuple[tuple[str, _Step], ...]:
        """The checks of the session's start in order, each by the check its statement's
        failure is reported as."""
        return (
            ("connect", self._readonly),
            ("grants", self._grants),
            ("columns", self._columns),
            ("clock", self._clock),
        )

    async def _readonly(self, pinned: httpx.URL) -> list[Finding]:
        # Sent without a statement's limits: a session at 1 may set none, and it has
        # to answer this to be refused for what it is. 0 is a user that can write.
        found = await self._send(
            pinned,
            "SELECT toString(getSetting('readonly')) AS readonly FORMAT JSON",
            {},
            1,
            bounded=False,
        )
        answered = Finding("connect", "PASS", f"{self._url.host} answers")
        return [answered, judge_readonly(found)]

    async def _grants(self, pinned: httpx.URL) -> list[Finding]:
        s = self._statements
        direct = await self._send(pinned, s.grants, {}, GRANT_ROWS)
        final = await self._send(pinned, s.grants_final, {}, GRANT_ROWS)
        roles = await self._send(pinned, s.roles, {}, GRANT_ROWS)
        return [judge_grants(direct, final, roles)]

    async def _columns(self, pinned: httpx.URL) -> list[Finding]:
        config = self._config
        values = {"db": config.database, "t": config.table}
        found = await self._send(pinned, self._statements.columns, values, COLUMN_ROWS)
        described = {
            row["name"]: row["type"]
            for row in found
            if isinstance(row.get("name"), str) and isinstance(row.get("type"), str)
        }
        mapped = config.columns.model_dump(exclude_none=True)
        if (thread := config.thread) is not None:
            mapped |= thread.mapped()
        if config.access == "namespace":
            # Mapped only under `acl_columns: ignore`, and read by no statement: a change
            # to one changes nothing a turn reads.
            mapped = {k: v for k, v in mapped.items() if k not in ACCESS_COLUMNS}
        return [
            *judge_columns(mapped, described, self._statements.kept),
            judge_access_columns(config.access, config.acl_columns, described),
        ]

    async def _clock(self, pinned: httpx.URL) -> list[Finding]:
        values = {"skew": str(CLOCK_SKEW_S), "id_bytes": str(MAX_ID_BYTES), **self.scope}
        return [judge_clock(await self._send(pinned, self._statements.clock, values, 1))]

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


def _sendable(entry: dict[str, Any]) -> bool:
    """Whether a link object can ride a put: JSON has no NaN or infinity, which a
    `links` text may spell, and UTF-8 cannot write half of a surrogate pair, which a
    `\\ud800` escape reads as."""
    try:
        canonical(entry)
    except (ValueError, RecursionError):  # UnicodeEncodeError is a ValueError
        return False
    return True


def entry_links(value: object) -> tuple[tuple[dict[str, Any], ...], int]:
    """A row's `links` text as the link objects a put carries, at most PUT_LINKS_MAX,
    and how many were counted invalid: an element that is no object or that JSON cannot
    send, one past the bound, or 1 for a text that is no JSON array, is no UTF-8 or is
    longer than LINKS_TEXT_BYTES. NULL and '' are no links. The server checks each
    object."""
    if value is None or value == "":
        return (), 0
    if not isinstance(value, str) or (size := utf8_size(value)) is None or size > LINKS_TEXT_BYTES:
        return (), 1
    try:
        found = json.loads(value)
    except (ValueError, RecursionError):
        return (), 1
    if not isinstance(found, list):
        return (), 1
    sent = (entry for entry in found if isinstance(entry, dict) and _sendable(entry))
    kept = tuple(itertools.islice(sent, PUT_LINKS_MAX))
    return kept, len(found) - len(kept)


def _keepable(value: object, most: int) -> bool:
    """Whether a facet name or value is text the put can keep: UTF-8, of at most `most`
    characters."""
    return isinstance(value, str) and len(value) <= most and utf8_size(value) is not None


def entry_facets(value: object) -> tuple[dict[str, tuple[str, ...]], int]:
    """A row's `facets` map as a put carries it, and how many values were counted
    invalid. It keeps at most PUT_FACETS_MAX fields and PUT_FACET_VALUES_MAX distinct
    values a field, each name and value UTF-8 within the put's length; a value named
    twice is sent once, as the put keeps it, and a field with no value to send is left
    out, as the put leaves it. Counted: each value left out, every value of a field left
    out (at least 1 a field), and 1 for a value that is no map. NULL is no facet. The
    server checks each value."""
    if value is None:
        return {}, 0
    if not isinstance(value, dict):
        return {}, 1
    kept: dict[str, tuple[str, ...]] = {}
    invalid = 0
    for name, values in value.items():
        if not isinstance(values, list):
            invalid += 1
        elif len(kept) == PUT_FACETS_MAX or not _keepable(name, PUT_FACET_NAME_CHARS_MAX):
            invalid += max(1, len(values))
        else:
            texts = [one for one in values if _keepable(one, PUT_FACET_VALUE_CHARS_MAX)]
            distinct = tuple(dict.fromkeys(texts))
            invalid += len(values) - len(texts) + max(0, len(distinct) - PUT_FACET_VALUES_MAX)
            if distinct:
                kept[name] = distinct[:PUT_FACET_VALUES_MAX]
    return kept, invalid


def _hidden(config: _Config, row: dict[str, Any]) -> bool:
    """Whether the row is gone for a source of `config`: marked deleted, or marked
    private while the profile does not allow private rows. A mapped private mark that is
    NULL names no audience, so it reads as private."""
    return bool(row.get("deleted")) or (row.get("private", 0) != 0 and not config.allow_private)


def _partition(row: dict[str, Any]) -> str:
    """The row's partition, cut at MAX_PARTITION_CHARS characters; '' for none, a NULL,
    and text that is no UTF-8."""
    partition = _text(row, "partition")[:MAX_PARTITION_CHARS]
    return partition if utf8_size(partition) is not None else ""


def _revision(row: dict[str, Any], at: int) -> str:
    """What names the row's content: its `revision` column, else its object's SHA-256
    on a profile of objects, and its time when neither is there or each is empty or
    NULL."""
    return _text(row, "revision") or _text(row, "content_sha256") or str(at)


def _participants(row: dict[str, Any]) -> tuple[tuple[str, str], ...] | None:
    """The people an object row names, as (name, email) with '' for no email; () for a
    NULL or an empty value; None for a value over MAX_PARTICIPANTS_BYTES, or that is no
    JSON array of at most MAX_PARTICIPANTS objects of a `name` of 1 to MAX_NAME_CHARS
    characters and an optional `email` of at most MAX_EMAIL_CHARS, each written once."""
    if row.get("participants_too_large"):
        return None
    text = _text(row, "participants")
    if not text:
        return ()
    try:
        found = loads_once(text)
    except (ValueError, RecursionError):  # a key written twice is a ValueError too
        return None
    if not isinstance(found, list) or len(found) > MAX_PARTICIPANTS:
        return None
    people: list[tuple[str, str]] = []
    for person in found:
        if not isinstance(person, dict) or not {"name"} <= person.keys() <= {"name", "email"}:
            return None
        name, email = person["name"], person.get("email", "")
        if (
            not isinstance(name, str)
            or not isinstance(email, str)
            or not 0 < len(name) <= MAX_NAME_CHARS
            or len(email) > MAX_EMAIL_CHARS
            or utf8_size(name) is None
            or utf8_size(email) is None
        ):
            return None
        people.append((name, email))
    return tuple(people)


def _objects(value: object) -> list[dict[str, Any]]:
    """A thread column's comments, changes or messages: the objects of its JSON array,
    none for NULL or '', each link the record may not carry (`issue_thread.record_link`)
    sent as none. Text that is no JSON array of objects refuses with
    `shape_column_invalid`; a link of another type is left for the server's format to
    refuse."""
    if value is None or value == "":
        return []
    try:
        found = loads_once(value) if isinstance(value, str) else None
    except (ValueError, RecursionError):
        found = None
    if not isinstance(found, list) or not all(isinstance(one, dict) for one in found):
        raise ReaderError("shape_column_invalid")
    return [
        {**one, "url": issue_thread.record_link(url)}
        if isinstance(url := one.get("url"), str)
        else one
        for one in found
    ]


def _email_thread_record(row: dict[str, Any], messages: str) -> tuple[str, str]:
    """The email thread's record a row holds, as the put's text, and its mailbox: the
    messages its body column holds (`messages`), each with only the headers that mark
    automated mail, the mailbox and conversation id its thread columns name. A row with
    no message or no mailbox refuses with `shape_record_incomplete`, a messages value
    as `_objects` does."""
    found = _objects(messages)
    mailbox = _text(row, "thread_mailbox")
    if not found or not mailbox.strip():
        raise ReaderError("shape_record_incomplete")
    kept = [
        {**one, "headers": email_thread.kept_headers(one["headers"])} if "headers" in one else one
        for one in found
    ]
    record = email_thread.record(mailbox, _text(row, "thread_conversation_id"), kept)
    try:
        text = email_thread.text_of(record)
    except ValueError:  # a number JSON cannot spell
        raise ReaderError("shape_column_invalid") from None
    if (utf8_size(text) or 0) > MAX_TEXT_BYTES:
        raise ReaderError("too_large")
    return text, record["mailbox"]


def _thread_record(
    row: dict[str, Any],
    thread: _ThreadColumns,
    title: str,
    body: str,
    link: str,
    author: str,
    opened: str,
) -> str:
    """The issue thread's record a row holds, as the put's text: its title, body, link,
    author and opening (`opened`) from the document's columns, the rest from the thread
    columns, its changes those to `thread.event_fields`. A row with no time it was opened
    refuses with `shape_record_incomplete`, a labels value that is no array of strings
    with `protocol`, and a comments or changes column as `_objects` does."""
    if not opened:
        raise ReaderError("shape_record_incomplete")
    labels = row.get("thread_labels") or []
    if not isinstance(labels, list) or not all(isinstance(one, str) for one in labels):
        raise ReaderError("protocol")
    record = {
        "number": _text(row, "thread_number"),
        "title": title,
        "state": _text(row, "thread_state"),
        "labels": labels,
        "author": issue_thread.person(author, _text(row, "thread_author_email"), False),
        "opened_at": opened,
        "url": link,
        "body": body,
        "comments": _objects(row.get("thread_comments")),
        "events": issue_thread.kept_events(_objects(row.get("thread_events")), thread.event_fields),
    }
    try:
        text = issue_thread.text_of(record)
    except ValueError:  # a number JSON cannot spell
        raise ReaderError("shape_column_invalid") from None
    if (utf8_size(text) or 0) > MAX_TEXT_BYTES:
        raise ReaderError("too_large")
    return text


class _InvalidColumn(ReaderError):
    """An object column whose value the contract refuses: the row's defect (`protocol`),
    which `table-check` names."""

    def __init__(self, column: str) -> None:
        super().__init__("protocol")
        self.column = column


def _object_of(row: dict[str, Any]) -> OriginalRow:
    """The file an object row names, as the row states it; `_InvalidColumn` for the first
    of its object columns whose value the contract refuses."""
    ref = parse_object_uri(_text(row, "object_uri"))
    if ref is None:
        raise _InvalidColumn("object_uri")
    # The statement lower-cases the media type and the SHA-256 (`_Statements`).
    media_type = _text(row, "media_type")
    if len(media_type) > MAX_MEDIA_TYPE_CHARS or not _MEDIA_TYPE.fullmatch(media_type):
        raise _InvalidColumn("media_type")
    size = answered_count(row.get("size_bytes"))
    if size is None or not 0 < size <= MAX_OBJECT_BYTES:
        raise _InvalidColumn("size_bytes")
    sha256 = _text(row, "content_sha256")
    if not _SHA256.fullmatch(sha256):
        raise _InvalidColumn("content_sha256")
    recording_link = put_link(_text(row, "recording_link"))
    # Half of a surrogate pair is no text the put can carry (`TableReader.fetch`).
    if utf8_size(recording_link) is None:
        raise _InvalidColumn("recording_link")
    participants = _participants(row)
    if participants is None:
        raise _InvalidColumn("participants")
    return OriginalRow(
        bucket=ref.bucket,
        key=ref.key,
        # The key's last segment, never empty; its end holds the extension that names
        # the file's format.
        filename=ref.key.rsplit("/", 1)[-1][-MAX_FILENAME_CHARS:],
        media_type=media_type,
        size_bytes=size,
        content_sha256=sha256,
        started_at=iso_time(answered_ms(row.get("started_at"))),
        recording_link=recording_link,
        participants=participants,
    )


class _Read(NamedTuple):
    """One page of a leg: the rows it lists and the time and id of each, the ids it
    reports gone, the time and id of every row it passed in order, the last of them (the
    cursor it started from when it passed none), and whether it ended the leg."""

    items: list[Listed]
    places: list[tuple[int, str]]
    gone: list[str]
    passed: list[tuple[int, str]]
    last: tuple[int, str]
    ended: bool
    # The scope's rows, read with a counted page; None for another page.
    total: int | None = None


class TableReader:
    """One turn of one table source. What it listed is its evidence. `lag_s` is the age
    up to which a per-document row's list is sent, None for a namespace source, and
    `wall` reads seconds since 1970, which that age is measured on. `objects` reads the
    files a profile of objects names, None for a profile of text."""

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
        objects: ObjectReader | None = None,
    ) -> None:
        self._config, self._statements, self._session = config, statements, session
        self._objects = objects
        # Each row of a profile of objects names a file (`sync_types.OriginalReader`).
        self.reads_files = objects is not None
        self._item = session.scope
        # The source as a log line names it: its namespace and name.
        self._source = f"{binding.namespace}/{binding.name}"
        self._pages_per_call = pages_per_call
        # A column table marks each row it removes, and may drop a row it keeps no
        # longer: a copy is retired only for a row marked deleted, or private while the
        # profile does not allow private rows (`_hidden`).
        self.absence_retires = config.deletion_mode == "snapshot"
        self._lag_s, self._wall = lag_s, wall
        # A per-document row's revision names when its list was read (`_listed_revision`).
        self.revision_carries_access = lag_s is not None
        # The per-document rows this turn listed with no list, or one older than the lag,
        # and why: nothing of such a row is sent, so its fetch reads no body. Its copy is
        # never at the listed revision, so it is fetched on every turn until its list is
        # read again within the lag.
        self._withheld: dict[str, Withheld] = {}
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
        # The media type of the thread records its rows build (`sync_types.ReadsThreads`).
        self.thread_type = config.thread.media_type if config.thread is not None else ""

    @property
    def kit(self) -> KitResult | None:
        """What the contract's checks found this turn; None before they ran."""
        return self._session.kit

    def contract_summary(self) -> dict[str, Any]:
        """The table contract the profile declares, what it does with the table's access
        columns (`acl_columns`) and what this turn's checks found, as each commit of the
        turn reports them (`sync_types.ReportsContract`)."""
        config, kit = self._config, self.kit
        return {
            "contract": config.contract,
            "kind": "table",
            "access": config.access,
            "deletion_mode": config.deletion_mode,
            "permission_lag_s": config.permission_lag_s,
            "acl_columns": config.acl_columns,
            "kit": None if kit is None else dataclasses.asdict(kit),
        }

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

    async def _refuse_repeated_ids(self, deadline: float) -> None:
        """End the turn when two current rows a listing names share an id (`unique_id`):
        it would name the document twice, and its copy would follow either."""
        values = {"id_bytes": str(MAX_ID_BYTES), **self._item}
        found = await self._session.rows(self._statements.unique, values, most=1, deadline=deadline)
        judged = judge_unique(found)
        if judged.status == "FAIL":
            log.warning("table source ids repeat: source=%r", self._source)
            raise self._session.refused(judged)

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
        are left. A call that starts a walk counts the scope's rows before or with its
        first page (`_row_count`), and each of its pages carries that count as the
        listing's estimate."""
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
        # A call that starts a walk counts the scope's rows: a snapshot table's with the
        # walk's first page, and the rows it names; a column table's on its own before it.
        counted = started and self._config.deletion_mode == "snapshot"
        total: int | None = None
        seen = 0
        await self._refuse_stale(deadline)
        if full and started:
            # A full listing that starts a walk alone: the count reads every row of the
            # scope.
            await self._refuse_repeated_ids(deadline)
        if started and not counted:
            total = await self._row_count(deadline)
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
                    if counted:
                        total = read.total
                items = self._resumable(read, _Cursor(up, None), walk=True)
                down = None if read.ended else read.last
                cursor = _Cursor(up, down, walked=started and read.ended)
            else:
                at, key = cursor.up
                start = (at, key) if key else (max(0, at - LOOKBACK_MS), "")
                read = await self._page(start, walk=False, deadline=deadline)
                items = self._resumable(read, cursor, walk=False)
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
            yield Page(
                items,
                read.gone,
                _encode(cursor),
                complete,
                more=not final,
                total_estimate=total,
                leg=legs[leg],
            )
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
        total = (answered_count(found[0].get("total")) if found else 0) if counted else None
        items: list[Listed] = []
        places: list[tuple[int, str]] = []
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
                # The table's order is not the leg's (the columns check refuses a time
                # finer than a millisecond): no listing would name this row.
                raise ReaderError("protocol")
            last = at, key
            passed.append(last)
            if last in skip:
                continue
            if _hidden(self._config, row):
                gone.append(key)
            else:
                # A revision that is no UTF-8 names nothing: the row is listed without
                # one, so the engine fetches it and the fetch refuses it.
                revision = self._listed_revision(row, at)
                if utf8_size(revision) is None:
                    revision = ""
                when = answered_ms(row.get("date")) if "date" in row else at
                items.append(
                    Listed(key, revision, iso_time(when), "", "", partition=_partition(row))
                )
                places.append(last)
                if self._lag_s is not None:
                    self._withhold(key, answered_ms(row.get("acl_at")))
        ended = len(found) < self._config.page_rows
        if not ended and last == after:
            # A page of rows the cursor does not pass: the leg would not end.
            raise ReaderError("protocol")
        return _Read(items, places, gone, passed, last, ended, total)

    def _resumable(self, read: _Read, cursor: _Cursor, *, walk: bool) -> list[Listed]:
        """The rows `read` lists, each with the checkpoint after it when this reader reads
        files, so a turn that gives a file up resumes the listing there: `cursor` with
        the walk going on below a row of the walk, or with the listing by change going on
        above a row of that listing."""
        if self._objects is None:
            return read.items
        return [
            replace(
                item,
                checkpoint=_encode(
                    replace(cursor, down=place, walked=False) if walk else replace(cursor, up=place)
                ),
            )
            for item, place in zip(read.items, read.places, strict=True)
        ]

    async def _scope_rows(self, deadline: float) -> int | None:
        """The rows of the scope now; None for an answer that names no count."""
        values = {"id_bytes": str(MAX_ID_BYTES), **self._item}
        found = await self._session.rows(
            self._statements.end_count, values, most=1, deadline=deadline
        )
        return answered_count(found[0].get("total")) if len(found) == 1 else None

    async def _row_count(self, deadline: float) -> int | None:
        """The scope's rows now, as a column listing's estimate before its first page and
        a snapshot listing's end count after its last: a count the table's ClickHouse
        does not answer in time, or at all, or answers with no number, reads None, is
        logged, and the listing goes on."""
        code = "protocol"
        try:
            if (count := await self._scope_rows(deadline)) is not None:
                return count
        except ReaderError as error:
            if error.code not in ("timeout", "upstream_unavailable"):
                raise
            code = error.code
        log.warning("table row count unread: source=%r code=%s", self._source, code)
        return None

    async def _snapshot_held(self, total: int | None, seen: int, deadline: float) -> bool:
        """Whether the scope still holds the rows the walk's first page counted after
        the call's last page, and the call named that many: a row added or removed while
        it was read would make its absence say nothing about the table. A row added
        above the walk's first row and another removed below its cursor change neither,
        and the call then named the table as it ended. A count that was not read says
        nothing either way, and the listing ends incomplete: after a first page that
        named no count, no end count is sent."""
        if total is None:
            log.warning("table row count unread: source=%r code=protocol", self._source)
            return False
        ended = await self._row_count(deadline)
        if ended is None:
            return False
        if ended == total == seen:
            return True
        log.warning(
            "table snapshot changed during its listing: source=%r total=%s ended=%s seen=%d",
            self._source,
            total,
            ended,
            seen,
        )
        return False

    def content_revision(self, revision: str) -> str:
        """The part of a listed revision that names the row's content, without when a
        per-document row's list was read (`sync_types.RevisionCarriesAccess`)."""
        return revision if self._lag_s is None else content_revision(revision)

    def _listed_revision(self, row: dict[str, Any], at: int) -> str:
        """What names the row's content (`_revision`), with when a per-document row's
        list was read."""
        revision = _revision(row, at)
        if self._lag_s is None or utf8_size(revision) is None:
            # A revision that is no UTF-8 names nothing, with the time or without it.
            return revision
        return revision_with_access(revision, answered_ms(row.get("acl_at")))

    def _withhold(self, key: str, checked: int | None) -> None:
        """Note the listed row `key` when its list, read at `checked`, keeps it from being
        sent (`withheld_at`)."""
        assert self._lag_s is not None  # only a per-document reader withholds
        now_ms = int(self._wall() * 1000)
        if (why := withheld_at(checked, now_ms=now_ms, lag_s=self._lag_s)) is not None:
            self._withheld[key] = why
        else:
            self._withheld.pop(key, None)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        if (withheld := self._withheld.get(document_id)) is not None:
            # Its list was missing or too old at the listing: one read since changes the
            # row's listed revision, so the next listing names it again.
            raise ReaderError(withheld)
        values = {"id": document_id, **self._item}
        if self._objects is None:
            values["text_bytes"] = str(MAX_TEXT_BYTES)
        else:
            values["participants_bytes"] = str(MAX_PARTICIPANTS_BYTES)
        found = await self._session.rows(self._statements.body, values, most=1, deadline=deadline)
        # A row that left the item, or that is now marked deleted or private, is no
        # document; `removed` is the call that reports it gone.
        if not found or _hidden(self._config, found[0]):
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
        original = None
        if self._objects is None:
            content, body_format = self._content(row)
            body = content.get("body")
        else:
            # A row of objects has no body: the copy is its file.
            original = self._original(row)
            content, body_format, body = row, "", ""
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
        link = put_link(_text(content, "link"))
        revision = self._listed_revision(row, updated)
        tags, left_out = kept_tags(content.get("tags"))
        author = _text(content, "author")
        links, links_invalid = entry_links(content.get("links"))
        facets, facets_invalid = entry_facets(content.get("facets"))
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
        created = iso_time(answered_ms(row.get("created_at")))
        modified = iso_time(answered_ms(row.get("date")))
        dropped: tuple[tuple[str, int], ...]
        mailbox = ""
        if isinstance(thread := self._config.thread, _EmailThreadColumns):
            text, mailbox = _email_thread_record(row, body)
            # The server titles a copy with no title from the thread's subject.
            mime_type, dropped, title = email_thread.MEDIA_TYPE, (), _text(content, "title")
        elif thread is not None:
            opened = created or modified
            record = _thread_record(
                row, thread, _text(content, "title"), body, link, author, opened
            )
            # The server titles the copy from the record: its number and title.
            text, mime_type, dropped, title = record, issue_thread.MEDIA_TYPE, (), ""
        else:
            text, mime_type, dropped = (
                self._sent(body, body_format) if original is None else ("", "", ())
            )
        return SyncDocument(
            id=document_id,
            title=title,
            text=text,
            link=link,
            revision=revision,
            modified_at=modified,
            tags=tags,
            mime_type=mime_type,
            access=access,
            created_at=created,
            author=author,
            fields_digest=self.fields_digest,
            entry_links=links,
            entry_facets=facets,
            links_invalid=links_invalid,
            facets_invalid=facets_invalid,
            labels=labels,
            derived_from_run=run,
            dropped=dropped,
            original=original,
            mailbox=mailbox,
            partition=_partition(row),
        )

    def _original(self, row: dict[str, Any]) -> OriginalRow:
        """The file an object row names (`_object_of`). A value the contract refuses is
        the row's defect (`protocol`); an object outside the buckets and prefixes the
        profile allows is refused `object_outside`, before any request."""
        objects = self._config.objects
        assert objects is not None  # set on every profile of objects (`_Config._admitted`)
        original = _object_of(row)
        if not allowed(objects, ObjectRef(original.bucket, original.key)):
            log.info(
                "table source refused an object outside the profile's buckets: source=%r",
                self._source,
            )
            raise ReaderError("object_outside")
        return original

    def open_original(
        self, original: OriginalRow, *, deadline: float
    ) -> AbstractAsyncContextManager[AsyncIterator[bytes]]:
        """The bytes of the file a row of this source named, read from the store with
        the profile's credential (`sync_types.OriginalReader`)."""
        assert self._objects is not None  # only a row of a profile of objects names a file
        return self._objects.open(original, deadline=deadline)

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

    def _sent(self, body: str, body_format: str) -> tuple[str, str, tuple[tuple[str, int], ...]]:
        """The text a body of `body_format` is sent as, its media type, and the elements
        the conversion of HTML left out (`Converted.dropped`): HTML as Markdown, refused
        `too_large` when that passes MAX_TEXT_BYTES. A format the contract does not name
        is this row's defect, logged once a turn by its length."""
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
        if body_format != "html":
            return body, mime_type, ()
        converted = to_markdown(body)
        if (utf8_size(converted.text) or 0) > MAX_TEXT_BYTES:
            raise ReaderError("too_large")
        return converted.text, mime_type, converted.dropped

    def _content(self, row: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """The row's title, body, link, tags, author, links and facets, and the body's
        format: the row's own, else the profile's. Through a profile they are the
        profiled record's columns of those names, the body its rendering, which is text,
        when the body column is not in it as text."""
        body_format = _text(row, "body_format") or self._config.body_format
        if self._profile is None:
            return row, body_format
        record = {name: row.get(f"kept_{n}") for n, name in enumerate(self._statements.kept)}
        try:
            profiled = self._profile.apply(record, self.field_counts)
        except Unappliable:
            raise ReaderError("profile_refused") from None
        columns = self._config.columns
        assert columns.body is not None  # mapped on every profile of text (`_Config`)
        content = {
            "title": profiled.get(columns.title),
            "link": profiled.get(columns.link),
            "tags": profiled.get(columns.tags) if columns.tags else None,
            "body": profiled.get(columns.body),
            "author": profiled.get(columns.author) if columns.author else None,
            "links": profiled.get(columns.links) if columns.links else None,
            "facets": profiled.get(columns.facets) if columns.facets else None,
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
        return "gone" if _hidden(self._config, found[0]) else "present"

    def held_batches(self, document_ids: list[str]) -> Iterator[list[str]]:
        """`document_ids` in order, in batches of one `still_held` statement each: at
        most HELD_IDS ids, whose parameters take at most HELD_QUERY_CHARS of the URL. A
        short id costs little, so a large deletion asks about hundreds a statement."""
        return _id_batches(document_ids, HELD_IDS)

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
        held = {_text(row, "id") for row in found if not _hidden(self._config, row)}
        return held & set(document_ids)


@dataclass(frozen=True)
class ObjectSample:
    """The rows whose objects `table-check` reads whole: the `rows` newest current rows,
    or the rows `ids` names, while the bytes read stay within `max_bytes`."""

    rows: int = SAMPLE_ROWS
    ids: tuple[str, ...] = ()
    max_bytes: int = SAMPLE_BYTES


def _sampled(
    config: _Config, objects: ObjectsConfig, row: dict[str, Any] | None
) -> OriginalRow | str:
    """The file a row `table-check` samples names, or why the row fails before its
    object is read: no current row, a column the turn refuses or a file outside the
    buckets."""
    if row is None or _hidden(config, row):
        return "no current row"
    try:
        original = _object_of(row)
    except _InvalidColumn as e:
        return f"invalid {e.column}"
    if not allowed(objects, ObjectRef(original.bucket, original.key)):
        return "outside the buckets"
    return original


async def _differs(reader: ObjectReader, original: OriginalRow, deadline: float) -> tuple[str, int]:
    """How the object `original` names differs from its row, read whole as a turn reads
    it, '' for one that matches it, and the bytes the read took. A read `deadline` cut
    raises `timeout`: the check's time ran out, not the row's."""
    read = 0
    try:
        async with reader.open(original, deadline=deadline) as body:
            async for chunk in body:
                read += len(chunk)
    except ObjectMismatch as e:
        # A SHA-256 is compared at the row's last byte, whose chunk is held back.
        return _DIFFERS[e.what], original.size_bytes if e.what == "sha256" else read
    except ObjectMissing:
        return "missing", read
    except ObjectRefused:
        return "refused by the bucket", read
    except ReaderError as e:
        if e.code == "timeout" and loop_time() >= deadline:
            raise
        return e.code, read
    return "", read


class TableSource:
    """The reader class of a table profile: `{"reader": "table", "origin": ...}` and the
    keys of `_Config`. A profile without an origin, with a credential file, with a
    name that is no plain identifier or with a key or value outside `_Config` raises
    `ValueError`, and one that breaks the table contract `ProfileRefused` with the
    rule's code.

    `transport` and `resolve` are what the statements are sent with and the origin's
    name resolved with, `object_transport` and `object_resolve` the same for the reads
    of a profile's objects, `pages_per_call` is the pages one call lists and `wall`
    reads the seconds since 1970 a row's list is aged on and an object's read is signed
    at. The worker passes none, so every profile gets a transport that reads no proxy
    setting (one for each host of its objects), the resolver its `allow_private_address`
    asks for, PAGES_PER_CALL and the system clock; a test passes its own. `paced` is
    taken as `ReaderClass` asks and never read: a statement waits for no delay after the
    one before it."""

    def __init__(
        self,
        profile: Profile,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver | None = None,
        paced: bool = True,
        pages_per_call: int = PAGES_PER_CALL,
        wall: Callable[[], float] = time.time,
        object_transport: httpx.AsyncBaseTransport | None = None,
        object_resolve: Resolver | None = None,
    ) -> None:
        upstream = profile.upstream
        if upstream is None or upstream.sends_credential:
            raise ValueError("a table profile names an origin and no credential")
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
        self._transport = SiteTransport(transport)
        self._resolve = resolve or (
            _any_address if self._config.allow_private_address else resolve_public_address
        )
        self._pages_per_call = pages_per_call
        self._wall = wall
        objects = self._config.objects
        self._object_transport = object_transport
        self._object_resolve = object_resolve or (
            _any_address
            if objects is not None and objects.allow_private_address
            else resolve_public_address
        )
        # The transports this class built for the hosts of its objects, by host.
        self._host_transports: dict[str, httpx.AsyncBaseTransport] = {}

    async def aclose(self) -> None:
        """Close the transports this class built. One it was given stays open."""
        await self._transport.aclose()
        built, self._host_transports = self._host_transports, {}
        for transport in built.values():
            await transport.aclose()

    def _transport_of(self, host: str) -> httpx.AsyncBaseTransport:
        """The transport of the object reads at `host`: the one a test gave, else one of
        the host's own, so a connection made for one host's name is never reused for
        another's at the same address."""
        if self._object_transport is not None:
            return self._object_transport
        if host not in self._host_transports:
            self._host_transports[host] = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        return self._host_transports[host]

    def _signed_at(self) -> datetime:
        return datetime.fromtimestamp(self._wall(), UTC)

    def _session(self, item: str) -> _Session:
        """A session whose statements read `item`, sent with the transport this class
        builds on the first turn or check: `--check` opens nothing."""
        scope = {"item": item} if self._config.columns.container else {}
        return _Session(
            self._origin,
            self._config,
            self._statements,
            self._transport.get(),
            self._resolve,
            scope,
        )

    def reader(self, binding: SyncBinding) -> SourceReader:
        config = self._config
        if (
            binding.namespace not in config.namespaces
            or binding.selection != "listed"
            or len(binding.items) != 1
            or binding.items[0] not in self.items
        ):
            # The profile was approved for other namespaces or other items.
            raise ReaderError("tool_not_allowed")
        lag_s = self._served_lag_s(binding)
        objects = None
        if config.objects is not None:
            objects = ObjectReader(
                config.objects, self._transport_of, self._object_resolve, self._signed_at
            )
        return TableReader(
            config,
            self._statements,
            self._session(binding.items[0]),
            binding,
            lag_s=lag_s,
            wall=self._wall,
            pages_per_call=self._pages_per_call,
            objects=objects,
        )

    def declared(self) -> str:
        """The table contract the profile declares, in one line."""
        config = self._config
        lag = f", permission_lag_s {config.permission_lag_s}" if config.permission_lag_s else ""
        return (
            f"table contract {config.contract}, access {config.access}, deletion_mode "
            f"{config.deletion_mode}{lag}"
        )

    @property
    def reads_objects(self) -> bool:
        """Whether the profile reads a manifest of objects (`body_format: object`)."""
        return self._config.objects is not None

    @property
    def items(self) -> tuple[str, ...]:
        """The items a source of this profile may read: WHOLE_TABLE alone without a
        container column."""
        return self._config.items if self._config.columns.container else (WHOLE_TABLE,)

    async def check(self, item: str, *, deadline: float, sample: ObjectSample) -> list[Finding]:
        """`table-check`'s findings over `item`, one of `items`: the checks a turn runs
        before its first read (`_Session.inspect`), then the id check, a snapshot
        table's count check, a per-document table's access freshness and a manifest's
        objects (`_check_objects`, over `sample`). A check whose statement fails is a FAIL
        that names the failure's code, and a failed connection, `readonly` or grant check
        runs no further one."""
        config, statements = self._config, self._statements
        session = self._session(item)
        findings = await session.inspect(deadline=deadline)
        if any(found.status == "FAIL" and found.check in _STOPS for found in findings):
            return findings

        scope, bound = session.scope, {"id_bytes": str(MAX_ID_BYTES)}

        async def rows(statement: str, values: dict[str, str], most: int) -> list[dict[str, Any]]:
            return await session.rows(statement, {**values, **scope}, most=most, deadline=deadline)

        async def unique() -> Finding:
            return judge_unique(await rows(statements.unique, bound, 1))

        async def snapshot() -> Finding:
            # A snapshot listing's first statement, the walk's first page from the top,
            # for one row: each row carries the count it reads as a scalar.
            first = {"at": _stamp(_TOP_MS), "id": "", "page_rows": "1", **bound}
            listed = await rows(statements.first_page, first, 1)
            counted = await rows(statements.end_count, bound, 1)
            total = answered_count(listed[0].get("total")) if listed else 0
            return judge_snapshot(
                total, answered_count(counted[0].get("total")) if len(counted) == 1 else None
            )

        async def freshness() -> Finding:
            lag_s = config.permission_lag_s or 0
            return judge_freshness(await rows(statements.freshness, {"lag": str(lag_s)}, 1), lag_s)

        steps = [("unique_id", unique)]
        if config.deletion_mode == "snapshot":
            steps.append(("snapshot_count", snapshot))
        if statements.freshness:
            steps.append(("access_freshness", freshness))
        for check, step in steps:
            try:
                findings.append(await step())
            except ReaderError as e:
                findings.append(Finding(check, "FAIL", e.code))
        if config.objects is not None:
            findings += await self._check_objects(session, config.objects, sample, deadline)
        return findings

    async def _check_objects(
        self, session: _Session, objects: ObjectsConfig, sample: ObjectSample, deadline: float
    ) -> list[Finding]:
        """`object_endpoint`, then `object_rows` once it passed, through the reader a turn
        reads the objects with: a row this passes is one a turn can read."""
        reader = ObjectReader(objects, self._transport_of, self._object_resolve, self._signed_at)
        refused = await reader.refused_hosts(deadline=deadline)
        endpoint = judge_endpoint(reader.hosts, refused, credential_read=reader.load_credential())
        if endpoint.status == "FAIL":
            return [endpoint]
        try:
            rows = await self._object_rows(session, reader, objects, sample, deadline)
        except ReaderError as e:
            rows = Finding("object_rows", "FAIL", e.code)
        return [endpoint, rows]

    async def _object_rows(
        self,
        session: _Session,
        reader: ObjectReader,
        objects: ObjectsConfig,
        sample: ObjectSample,
        deadline: float,
    ) -> Finding:
        """`object_rows`: each row of `sample` read as a turn reads it, newest first and
        SAMPLE_BATCH_ROWS rows a statement, and its object read whole and checked against
        it while the bytes read stay within the sample's bound; a row whose stated size
        would pass it is not read, and a read refused at its answer's head reads no byte.
        Once `deadline` has passed, the rows judged by then are reported and the rest
        counted late. A statement that fails otherwise raises its `ReaderError`."""
        ids = sample.ids or await self._newest(session, sample.rows, deadline)
        values = {"participants_bytes": str(MAX_PARTICIPANTS_BYTES), **session.scope}
        failed: list[tuple[str, str]] = []
        matched = unread = spent = 0
        try:
            for batch in _id_batches(ids, SAMPLE_BATCH_ROWS):
                asked = {f"id_{n}": one for n, one in enumerate(batch)}
                found = await session.rows(
                    self._statements.bodies(len(batch)),
                    {**values, **asked},
                    most=len(batch),
                    deadline=deadline,
                )
                newest = {_text(row, "id"): row for row in found}
                for document_id in batch:
                    original = _sampled(self._config, objects, newest.get(document_id))
                    if isinstance(original, str):
                        failed.append((document_id, original))
                    elif spent + original.size_bytes > sample.max_bytes:
                        unread += 1
                    else:
                        differs, read = await _differs(reader, original, deadline)
                        spent += read
                        if differs:
                            failed.append((document_id, differs))
                        else:
                            matched += 1
        except ReaderError as e:
            if e.code != "timeout" or loop_time() < deadline:
                raise
        late = len(ids) - matched - len(failed) - unread
        return judge_object_rows(matched, failed, unread, spent, sample.max_bytes, late=late)

    async def _newest(self, session: _Session, rows: int, deadline: float) -> list[str]:
        """The ids of the `rows` newest current rows, fewer when the scope holds fewer:
        the walk read a page at a time, as a turn reads it, until `rows` ids whose newest
        row, the first the walk names, is not gone for the source (`_hidden`)."""
        page_rows = self._config.page_rows
        values = {"page_rows": str(page_rows), "id_bytes": str(MAX_ID_BYTES), **session.scope}
        at, key = _TOP_MS, ""
        named: set[str] = set()
        current: list[str] = []
        while True:
            listed = await session.rows(
                self._statements.walk,
                {**values, "at": _stamp(at), "id": key},
                most=page_rows,
                deadline=deadline,
            )
            for row in listed:
                document_id = _text(row, "id")
                if document_id in named:
                    continue  # an older row of an id the walk named
                named.add(document_id)
                if not _hidden(self._config, row):
                    current.append(document_id)
                    if len(current) == rows:
                        return current
            if len(listed) < page_rows:
                return current
            last_at, last_key = answered_ms(listed[-1].get("at")), _key(listed[-1])
            if last_at is None or last_key is None:
                # The walk's cursor cannot pass the row (`_page`).
                raise ReaderError("upstream_unavailable")
            at, key = last_at, last_key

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
