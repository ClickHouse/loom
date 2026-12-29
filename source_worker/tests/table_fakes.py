"""A scripted ClickHouse for the tests of the table reader. It is the reader's transport
and its resolver, so no test sends a request: it answers the reader's statements from
the rows it holds, by the parameters each request carries."""

from __future__ import annotations

import ipaddress
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from loom_source_worker.field_profile import FieldsSpec
from loom_source_worker.readers.table import MAX_ID_BYTES, SAMPLE_BATCH_ROWS, TableSource
from loom_source_worker.readers.table_contract import ACCESS_COLUMNS
from loom_source_worker.service_backend import Profile, parse_profile
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import SourceReader

ORIGIN = "https://clickhouse.example.com:8443"
# The address the origin's name resolves to: a public one that no test connects to.
PIN = ipaddress.IPv6Address("2600::20")
BINDING = SyncBinding(
    org="acme",
    namespace="team",
    name="wiki",
    source_id="source-1",
    reader="table",
    profile_digest="d" * 64,
    ref="docs",
    generation=1,
    selection="listed",
    changed_since=True,
    items=("*",),
)
# The columns every scripted profile maps, and the optional ones a test may add.
COLUMNS = {
    "id": "item_id",
    "title": "title",
    "body": "body",
    "link": "link",
    "updated_at": "changed_at",
}
OPTIONAL = {
    "date": "updated_at",
    "revision": "content_sha256",
    "tags": "tags",
    "deleted": "deleted",
    "private": "is_private",
    "fresh_until": "fresh_until",
    "container": "repository",
    "partition": "region",
    "acl_emails": "acl_emails",
    "acl_groups": "acl_groups",
    "acl_domains": "acl_domains",
    "acl_anyone": "acl_anyone",
    "acl_checked_at": "acl_checked_at",
    "author": "author",
    "created_at": "created_at",
    "body_format": "body_format",
    "links": "links",
    "facets": "facets",
    "labels": "read_from",
    "derived_from_run": "run_id",
    "recording_link": "recording_link",
    "started_at": "started_at",
    "participants": "participants",
}
# The columns a profile of objects maps in place of `body`.
OBJECT_COLUMNS = {
    "object_uri": "object_uri",
    "media_type": "media_type",
    "size_bytes": "size_bytes",
    "content_sha256": "object_sha256",
}
# The type of the column each logical name maps, as `system.columns` answers it.
TYPES = {
    "id": "String",
    "title": "String",
    "body": "String",
    "link": "String",
    "updated_at": "DateTime64(3, 'UTC')",
    "date": "DateTime64(3)",
    "revision": "String",
    "tags": "Array(LowCardinality(String))",
    "deleted": "UInt8",
    "private": "Nullable(UInt8)",
    "fresh_until": "DateTime64(3)",
    "container": "LowCardinality(String)",
    "partition": "LowCardinality(Nullable(String))",
    "acl_emails": "Array(String)",
    "acl_groups": "Array(String)",
    "acl_domains": "Array(String)",
    "acl_anyone": "UInt8",
    "acl_checked_at": "Nullable(DateTime64(3))",
    "author": "String",
    "created_at": "Nullable(DateTime64(3))",
    "body_format": "String",
    "links": "String",
    "facets": "Map(String, Array(String))",
    "labels": "Array(String)",
    "derived_from_run": "String",
    "object_uri": "String",
    "media_type": "LowCardinality(String)",
    "size_bytes": "UInt64",
    "content_sha256": "FixedString(64)",
    "recording_link": "Nullable(String)",
    "started_at": "Nullable(DateTime64(3, 'UTC'))",
    "participants": "String",
}
# The type of each column a profile's `thread` block maps, by its key there.
THREAD_TYPES = {
    "number": "String",
    "state": "LowCardinality(String)",
    "labels": "Array(String)",
    "author_email": "Nullable(String)",
    "comments": "String",
    "events": "Nullable(String)",
    "mailbox": "LowCardinality(String)",
    "conversation_id": "Nullable(String)",
}
# The statements of the contract's checks, which `Table.kinds` leaves out by default,
# and those of them that read the server's own tables, so name no item of the profile.
KIT = ("grants", "grants_final", "roles", "columns", "clock", "unique", "freshness")
SYSTEM = ("grants", "grants_final", "roles", "columns")
# What a reader's user holds by default: SELECT on the table alone.
READ_GRANT = "GRANT SELECT ON feed.documents TO reader"
# A column a field profile keeps, as the body statement reads it: `name` AS kept_<n>.
_KEPT = re.compile(r"`(\w+)`\)? AS (kept_\d+)")
# 2026-01-05T00:00:00Z in milliseconds: the time of the first scripted row.
START_MS = 1_767_571_200_000
_UNESCAPES = {
    "\\\\": "\\",
    "\\t": "\t",
    "\\n": "\n",
    "\\r": "\r",
    "\\0": "\0",
    "\\b": "\b",
    "\\f": "\f",
}


def secret(path: Path, text: str) -> Path:
    """Write `text` to `path` as a secret file an operator mounts."""
    fresh = path.with_suffix(".next")
    fresh.write_text(text)
    fresh.chmod(0o400)
    fresh.replace(path)
    return path


def document(password_file: Path, *optional: str, **keys: Any) -> dict[str, Any]:
    """A table profile's JSON: the required columns, the `optional` ones, and `keys`
    over the rest. It holds to contract 1 as a namespace snapshot table."""
    return {
        "reader": "table",
        "contract": 1,
        "access": "namespace",
        "deletion_mode": "snapshot",
        "origin": ORIGIN,
        "database": "feed",
        "table": "documents",
        "user": "reader",
        "password_file": str(password_file),
        "namespaces": ["team"],
        "columns": {**COLUMNS, **{name: OPTIONAL[name] for name in optional}},
        **keys,
    }


def profile(password_file: Path, *optional: str, **keys: Any) -> Profile:
    return parse_profile(json.dumps(document(password_file, *optional, **keys)).encode())


def described(held: Profile) -> dict[str, str]:
    """The table's columns as `system.columns` answers them: each column `held` maps,
    of the type TYPES or THREAD_TYPES names for it, and each other column its field
    profile keeps, as a string."""
    columns = {column: TYPES[logical] for logical, column in held.config["columns"].items()}
    thread = held.config.get("thread") or {}
    columns |= {column: THREAD_TYPES[key] for key, column in thread.items() if key in THREAD_TYPES}
    fields = held.config.get("fields")
    if fields is not None:
        kept = FieldsSpec.model_validate_json(json.dumps(fields)).profile.columns()
        columns |= {name: "String" for name in kept if name not in columns}
    return columns


def object_document(
    password_file: Path, objects: dict[str, Any], *optional: str, **keys: Any
) -> dict[str, Any]:
    """A table profile's JSON that reads a manifest of the store `objects` describes: the
    required columns but `body`, the object columns, the `optional` ones, and `keys`."""
    held = document(password_file, *optional, body_format="object", objects=objects, **keys)
    columns = {name: value for name, value in held["columns"].items() if name != "body"}
    return {**held, "columns": {**columns, **OBJECT_COLUMNS}}


def object_profile(
    password_file: Path, objects: dict[str, Any], *optional: str, **keys: Any
) -> Profile:
    held = object_document(password_file, objects, *optional, **keys)
    return parse_profile(json.dumps(held).encode())


@dataclass
class Row:
    """One row of the scripted table. `at` and `date` are milliseconds since 1970. A
    value a test sets to None is a NULL of a Nullable column."""

    id: str
    at: int
    body: str | None = "text"
    title: str | None = ""
    link: str | None = ""
    date: int | None = START_MS
    revision: str | None = ""
    tags: list[Any] = field(default_factory=list)
    deleted: int = 0
    private: int | None = 0
    container: str = ""
    partition: str | None = ""
    # The row's access list, and when it was read upstream in milliseconds since 1970.
    acl_emails: list[Any] | None = field(default_factory=list)
    acl_groups: list[Any] | None = field(default_factory=list)
    acl_domains: list[Any] | None = field(default_factory=list)
    acl_anyone: int | None = 0
    acl_checked_at: int | None = None
    author: str | None = None
    created_at: int | None = None
    body_format: str | None = None
    # The row's declared links as JSON text, and its facets.
    links: str | None = None
    facets: dict[str, Any] | None = None
    # The namespaces the row declares it was produced from, and the run it derives from.
    labels: list[Any] = field(default_factory=list)
    run: str | None = ""
    # The row's other columns, by name: only a field profile reads them.
    extra: dict[str, Any] = field(default_factory=dict)
    # A manifest row's object: its `s3://` address, media type, size and SHA-256 as the
    # table holds them, and a recording's link, start in milliseconds since 1970 and
    # participants as JSON text.
    object_uri: str | None = None
    media_type: str | None = None
    size_bytes: int | str | None = None
    object_sha256: str | None = None
    recording_link: str | None = None
    started_at: int | None = None
    participants: str | None = None
    # A thread's columns, by their key in a profile's `thread` block.
    thread: dict[str, Any] = field(default_factory=dict)


def _json_size(values: list[Any]) -> int:
    """The bytes of the JSON ClickHouse's `toJSONString` writes for a tuple of the kept
    columns' `values`: compact, UTF-8 as it is, and a slash escaped. Half of a surrogate
    pair counts the three bytes the table holds."""
    written = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return len(written.replace("/", "\\/").encode("utf-8", "surrogatepass"))


def _default(value: Any) -> Any:
    """`defaultValueOfArgumentType` of a value: its type's empty value, NULL for a NULL."""
    return None if value is None else type(value)()


def _unescaped(value: str) -> str:
    out, at = [], 0
    while at < len(value):
        pair = value[at : at + 2]
        if pair in _UNESCAPES:
            out.append(_UNESCAPES[pair])
            at += 2
        else:
            out.append(value[at])
            at += 1
    return "".join(out)


class Table(httpx.AsyncBaseTransport):
    """The table's ClickHouse: its rows, and what its session and its feed say."""

    def __init__(self, rows: list[Row] | None = None) -> None:
        self.rows = list(rows or [])
        # The session's `readonly` setting.
        self.readonly = "2"
        # Whether the newest `fresh_until` has passed.
        self.stale = False
        # Whether a connection to the origin fails.
        self.down = False
        # An answer sent in place of the n-th statement of a kind, counted from 1, and
        # what changes the table just before the n-th statement of a kind is answered.
        self.instead: dict[tuple[str, int], httpx.Response] = {}
        self.before: dict[tuple[str, int], Callable[[], None]] = {}
        self.requests: list[httpx.Request] = []
        # Every statement that was sent: its kind, its text and its parameters.
        self.sent: list[tuple[str, str, dict[str, str]]] = []
        self.resolved: list[str] = []
        # What `SHOW GRANTS` and `SHOW GRANTS FINAL` answer, one line a grant, and the
        # session's enabled roles.
        self.grants = [READ_GRANT]
        self.grants_final = [READ_GRANT]
        self.roles: list[dict[str, Any]] = []
        # The table's columns by name; None for those of the profile a source was last
        # built from (`described`), or of every column a scripted profile maps but the
        # access columns before any.
        self.described: dict[str, str] | None = None
        self._profiled: dict[str, str] = {
            column: TYPES[logical]
            for logical, column in {**COLUMNS, **OPTIONAL}.items()
            if logical not in ACCESS_COLUMNS
        }
        # The table server's clock in milliseconds, which the clock check and access
        # freshness read; None for that of a table whose rows were written by the time
        # it is read (`_now`).
        self.now_ms: int | None = None

    def kinds(self, *, kit: bool = False) -> list[str]:
        """The kinds of statements sent, the contract checks' only with `kit`."""
        return [kind for kind, _, _ in self.sent if kit or kind not in KIT]

    def of(self, kind: str) -> list[dict[str, str]]:
        """The parameters of each statement of `kind`, in order."""
        return [values for sent, _, values in self.sent if sent == kind]

    def statements(self, kind: str) -> list[str]:
        """The text of each statement of `kind`, in order."""
        return [text for sent, text, _ in self.sent if sent == kind]

    def asked(self, kind: str) -> list[httpx.Request]:
        """The request of each statement of `kind`, in order."""
        return [asked for asked in self.requests if self._kind(asked.content.decode()) == kind]

    async def resolve(self, host: str) -> ipaddress.IPv6Address:
        self.resolved.append(host)
        return PIN

    @staticmethod
    def _kind(statement: str) -> str:
        if "getSetting('readonly')" in statement:
            return "readonly"
        if statement.startswith("SHOW GRANTS FINAL"):
            return "grants_final"
        if statement.startswith("SHOW GRANTS"):
            return "grants"
        if "system.enabled_roles" in statement:
            return "roles"
        if "system.columns" in statement:
            return "columns"
        if " AS ok FROM " in statement:
            return "clock"
        if "uniqExact(" in statement:
            return "unique"
        if " AS missing, " in statement:
            return "freshness"
        if statement.startswith("SELECT count() AS total "):
            return "count"
        if " AS stale" in statement:
            return "stale"
        if " AS object_uri" in statement:
            return "objects" if " LIMIT 1 BY " in statement else "object"
        if " AS too_large" in statement:
            return "body"
        if "1 AS found" in statement:
            return "marks"
        if " LIMIT 1 BY " in statement:
            return "held"
        assert "LIMIT {page_rows:UInt32}" in statement, statement
        return "walk" if "DESC LIMIT" in statement else "listing"

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("connection refused")
        statement = request.content.decode()
        values = {
            name.removeprefix("param_"): _unescaped(value)
            for name, value in request.url.params.items()
            if name.startswith("param_")
        }
        kind = self._kind(statement)
        self.sent.append((kind, statement, values))
        number = self.kinds(kit=True).count(kind)
        change = self.before.pop((kind, number), None)
        if change is not None:
            change()
        instead = self.instead.pop((kind, number), None)
        if instead is not None:
            return instead
        rows = getattr(self, "_" + kind)(statement, values)
        # Escaped as ASCII: half of a surrogate pair in a row reads back as ClickHouse's
        # answer of its bytes does (`json.loads` with `surrogatepass`).
        answer = json.dumps({"meta": [], "data": rows, "rows": len(rows)})
        return httpx.Response(200, content=answer.encode())

    def _readonly(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        return [{"readonly": self.readonly}]

    def _grants(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        return [{"GRANTS FOR reader": line} for line in self.grants]

    def _grants_final(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        return [{"GRANTS FOR reader": line} for line in self.grants_final]

    def _roles(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        return list(self.roles)

    def _columns(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        assert values == {"db": "feed", "t": "documents"}, values
        held = self._profiled if self.described is None else self.described
        return [{"name": name, "type": kind} for name, kind in held.items()]

    def _clock(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        assert values["skew"] == "300", values
        # `max` of no row is the time's default, 1970; a listing names none before it.
        newest = max((row.at for row in self._inside(values) if row.at >= 0), default=0)
        return [{"ok": int(newest <= self._now() + int(values["skew"]) * 1000)}]

    def _unique(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        # The rows from 1970 on, as a listing bounds them.
        inside = [row for row in self._inside(values) if row.at >= 0]
        return [{"n": str(len(inside)), "u": str(len({row.id for row in inside}))}]

    def _freshness(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        oldest = self._now() - int(values["lag"]) * 1000
        checked = [row.acl_checked_at for row in self._inside(values)]
        stale = sum(at is not None and at < oldest for at in checked)
        return [{"missing": str(checked.count(None)), "stale": str(stale)}]

    def _now(self) -> int:
        """The clock a test set, else the newest time of a row a listing may name, or
        START_MS when that is earlier."""
        if self.now_ms is not None:
            return self.now_ms
        named = self._inside({"id_bytes": str(MAX_ID_BYTES)})
        return max([START_MS, *(row.at for row in named)])

    def _stale(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        return [{"stale": int(self.stale), "newest": "2026-01-04 23:00:00.000"}]

    def _inside(self, values: dict[str, str]) -> list[Row]:
        """The rows of the item `values` names, of an id of 1 to `id_bytes` bytes when
        the statement bounds the ids it reads."""
        rows = [row for row in self.rows if "item" not in values or row.container == values["item"]]
        if "id_bytes" in values:
            most = int(values["id_bytes"])
            rows = [row for row in rows if 0 < len(row.id.encode("utf-8", "surrogatepass")) <= most]
        return rows

    @staticmethod
    def _marks_of(statement: str, row: Row) -> dict[str, Any]:
        marks: dict[str, Any] = {}
        if " AS revision" in statement:
            marks["revision"] = row.revision
        if " AS deleted" in statement:
            marks["deleted"] = row.deleted
        if " AS private" in statement:
            marks["private"] = row.private
        if " AS partition" in statement:
            marks["partition"] = row.partition
        return marks

    @staticmethod
    def _ms(value: int | None) -> str | None:
        return None if value is None else str(value)

    def _count(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        # The rows from 1970 on, as a listing bounds them; ClickHouse writes a UInt64 as
        # text.
        return [{"total": str(sum(row.at >= 0 for row in self._inside(values)))}]

    def _listing(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        return self._page(statement, values, newest_first=False)

    def _walk(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        return self._page(statement, values, newest_first=True)

    def _page(
        self, statement: str, values: dict[str, str], *, newest_first: bool
    ) -> list[dict[str, Any]]:
        """The rows after the cursor by `(at, id)`, or before it newest first; with the
        walk's lower bound, none before 1970."""
        seconds, _, fraction = values["at"].partition(".")
        cursor = (int(seconds) * 1000 + int(fraction), values["id"])
        since = 0 if ">= toDateTime64(0, 3)" in statement else -(10**15)
        found = sorted(
            (
                row
                for row in self._inside(values)
                if ((row.at, row.id) < cursor if newest_first else (row.at, row.id) > cursor)
                and row.at >= since
            ),
            key=lambda row: (row.at, row.id),
            reverse=newest_first,
        )
        listed = []
        for row in found[: int(values["page_rows"])]:
            answer = {"id": row.id, "at": str(row.at), **self._marks_of(statement, row)}
            if " AS date" in statement:
                answer["date"] = self._ms(row.date)
            if " AS acl_at" in statement:
                answer["acl_at"] = self._ms(row.acl_checked_at)
            if " AS content_sha256" in statement:
                answer["content_sha256"] = self._lower(row.object_sha256)
            if " AS total" in statement:
                answer.update(self._count(statement, values)[0])
            listed.append(answer)
        return listed

    def _one(self, values: dict[str, str]) -> Row | None:
        found = [row for row in self._inside(values) if row.id == values["id"]]
        return max(found, key=lambda row: row.at) if found else None

    def _body(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        row = self._one(values)
        if row is None:
            return []
        bound = int(values["text_bytes"])
        date = row.date if ".`updated_at`" in statement else row.at
        answer = {
            "at": str(row.at),
            "date": None if date is None else str(date),
            **self._marks_of(statement, row),
        }
        if " AS acl_emails" in statement:
            answer.update(
                acl_emails=row.acl_emails,
                acl_groups=row.acl_groups,
                acl_domains=row.acl_domains,
                acl_anyone=None if row.acl_anyone is None else int(row.acl_anyone != 0),
                acl_at=self._ms(row.acl_checked_at),
            )
        if " AS created_at" in statement:
            answer["created_at"] = self._ms(row.created_at)
        if " AS body_format" in statement:
            answer["body_format"] = row.body_format
        if " AS author" in statement:
            answer["author"] = row.author
        if " AS labels" in statement:
            answer["labels"] = row.labels
        if " AS derived_from_run" in statement:
            answer["derived_from_run"] = row.run
        if " AS kept_" in statement:
            named = {COLUMNS["id"]: row.id, "title": row.title, "body": row.body, "link": row.link}
            named = {**named, "tags": row.tags, "author": row.author, **row.extra}
            named.update(links=row.links, facets=row.facets)
            kept = [(name, named[name], alias) for name, alias in _KEPT.findall(statement)]
            assert "length(toJSONString(tuple(" in statement, statement
            too_large = _json_size([value for _, value, _ in kept]) > bound
            answer["too_large"] = int(too_large)
            answer.update({alias: _default(v) if too_large else v for _, v, alias in kept})
            return [answer]
        # `length` counts the bytes the table holds, half of a surrogate pair's three too;
        # an issue thread's comments and changes count with its body, which a statement
        # that reads a NULL as '' counts empty.
        held = None if row.body is None else row.body.encode("utf-8", "surrogatepass")
        nulls_empty = f"ifNull(`feed`.`documents`.`{COLUMNS['body']}`, '')" in statement
        if held is None and nulls_empty:
            held = b""
        threaded = {key: row.thread.get(key) for key in re.findall(r" AS thread_(\w+)", statement)}
        texts = [threaded.get(key) or "" for key in ("comments", "events")]
        too_large = held is not None and len(held) + len("".join(texts).encode()) > bound
        body = "" if too_large else row.body
        answer["too_large"] = int(too_large)
        answer.update(title=row.title, body=body, link=row.link)
        for key, value in threaded.items():
            blank = too_large and key in ("comments", "events")
            answer["thread_" + key] = "" if blank else value
        if " AS tags" in statement:
            answer["tags"] = row.tags
        if " AS links" in statement:
            answer["links"] = row.links
        if " AS facets" in statement:
            answer["facets"] = row.facets
        return [answer]

    @staticmethod
    def _lower(value: str | None) -> str | None:
        return None if value is None else value.lower()

    def _object(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        """A manifest row's read: its times, marks, access and description as a body
        read answers them, and its object's columns in place of the body."""
        row = self._one(values)
        if row is None:
            return []
        assert "text_bytes" not in values and " AS body" not in statement, statement
        date = row.date if ".`updated_at`" in statement else row.at
        answer: dict[str, Any] = {
            "at": str(row.at),
            "date": None if date is None else str(date),
            "title": row.title,
            "link": row.link,
            "object_uri": row.object_uri,
            "media_type": self._lower(row.media_type),
            "size_bytes": None if row.size_bytes is None else str(row.size_bytes),
            "content_sha256": self._lower(row.object_sha256),
            **self._marks_of(statement, row),
        }
        if " AS tags" in statement:
            answer["tags"] = row.tags
        if " AS recording_link" in statement:
            answer["recording_link"] = row.recording_link
        if " AS started_at" in statement:
            answer["started_at"] = self._ms(row.started_at)
        if " AS participants" in statement:
            held = row.participants
            over = held is not None and len(held.encode()) > int(values["participants_bytes"])
            answer["participants_too_large"] = None if held is None else int(over)
            answer["participants"] = "" if over else held
        if " AS acl_emails" in statement:
            answer.update(
                acl_emails=row.acl_emails,
                acl_groups=row.acl_groups,
                acl_domains=row.acl_domains,
                acl_anyone=None if row.acl_anyone is None else int(row.acl_anyone != 0),
                acl_at=self._ms(row.acl_checked_at),
            )
        if " AS created_at" in statement:
            answer["created_at"] = self._ms(row.created_at)
        if " AS author" in statement:
            answer["author"] = row.author
        if " AS labels" in statement:
            answer["labels"] = row.labels
        if " AS derived_from_run" in statement:
            answer["derived_from_run"] = row.run
        return [answer]

    def _objects(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        """The newest row of the item of each asked id, `id_<n>`, as a manifest row's read
        answers it, with its id."""
        asked = {name: value for name, value in values.items() if name.startswith("id_")}
        assert all(f"{{{name}:String}}" in statement for name in asked), statement
        assert len(asked) <= SAMPLE_BATCH_ROWS, asked
        return [
            {"id": key, **answer}
            for key in sorted(set(asked.values()))
            for answer in self._object(statement, {**values, "id": key})
        ]

    def _marks(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        row = self._one(values)
        return [] if row is None else [{"found": 1, **self._marks_of(statement, row)}]

    def _held(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        """The newest row of the item of each asked id, `id_<n>`, with its marks."""
        asked = {name: value for name, value in values.items() if name.startswith("id_")}
        assert all(f"{{{name}:String}}" in statement for name in asked), statement
        rows = (self._one({**values, "id": key}) for key in sorted(set(asked.values())))
        return [{"id": row.id, **self._marks_of(statement, row)} for row in rows if row]

    def source(self, held: Profile, **options: Any) -> TableSource:
        """The reader class of `held` over this table, whose columns are now those
        `held` maps unless the test set `described`."""
        self._profiled = described(held)
        return TableSource(held, **{"transport": self, "resolve": self.resolve, **options})

    def reader(self, held: Profile, binding: SyncBinding = BINDING, **options: Any) -> SourceReader:
        """One turn's reader."""
        return self.source(held, **options).reader(binding)
