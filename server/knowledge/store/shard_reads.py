"""The statements of a content namespace's reads by address on its shards
(docs/architecture/content-shards.md#get-list-and-grep), and `read_shards`, which sends one
to each shard holding the namespaces read and checks each namespace's placement there.

Each statement reads by key or key range on the shard's search service, beside the shard's
`placement` row of every namespace it reads, and passes over `withdrawn` head rows, which
close a batch that did not land (`content_batch.current`), all with `ch.SHARD_KEYED_READ`.
A list in a time order first reads a window of the namespace's newest head rows, a scan of
the time column that sets `ch.SHARD_SCAN_READ` in its own subquery. ClickHouse-only and Loom
Lite never call this module.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Any, Final

from server.core import ch, content_directory, content_placement, past_time
from server.core.content_directory import Entry, Resolution
from server.core.content_placement import Placed, Verdict
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.errors import BackendUnavailableError, ErasureRunningError, NamespaceRestoring
from server.core.label_scope import LabelScope, namespaces_sql
from server.core.tag_sql import TagFilter, tag_where
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.domain.content_postings import full_keys
from server.knowledge.domain.date_range import DateRange
from server.knowledge.store import vector_codes
from server.knowledge.store.content_postings import DOC_KEY8
from server.knowledge.store.content_search import HeadCheck, head_terms
from server.knowledge.store.document_marks import cause_term

GET: Final = "/* content:get */"
LIST: Final = "/* content:list */"
LIST_ORDERED: Final = "/* content:list_ordered */"
LIST_STALE: Final = "/* content:list_stale */"
GREP_TERMS: Final = "/* content:grep_terms */"
GREP_SIZES: Final = "/* content:grep_sizes */"
GREP: Final = "/* content:grep */"

# The columns of a head row a read answers, each its newest row's.
HEAD_COLUMNS: Final = (
    "state",
    "namespace",
    "access_group",
    "source_uri",
    "source_id",
    "source_link",
    "title",
    "tags",
    "user_id",
    "agent",
    "session_id",
    "revision",
    "content_sha256",
    "source_class",
    "author_kind",
    "actor",
    "hidden_visible",
    "label_set_id",
    "reach_removed",
    "key_no",
    "wrapped_key",
    "access_checked_at",
    "ins_time",
    "protected_by",
    "ingested_at",
    "dated_at",
    "created_at",
    "source_kind",
    "format",
    "deleted_at",
)
# The states a history read serves a version in: never an erased or withdrawn one.
KEPT_STATES: Final = ("live", "superseded", "deleted")
# A head row of a batch that landed: a `withdrawn` one names no state.
_LANDED: Final = "heads.state != 'withdrawn'"
# A segment's columns as a read returns them, beside its document's head columns.
_SEGMENT = (
    "s.chunk AS chunk, s.chunk_count AS chunk_count, s.window_start AS window_start, "
    "s.window_end AS window_end, base64Encode(s.enc) AS enc, s.hidden AS hidden, "
    "toString(s.hidden_reason) AS hidden_reason, s.hidden_passage AS hidden_passage"
)
_SEGMENT_COLUMNS = (
    "ns_id, doc_key, content_version, chunk, chunk_count, window_start, window_end, enc, "
    "hidden, hidden_reason, hidden_passage"
)


# A document's newest head row's order, the columns named by their table: an alias of the
# same name would stand for the column inside the other aggregates.
NEWEST: Final = "(heads.content_version, heads.head_version)"


def _newest(order: str) -> str:
    """Each head column as its newest row by `order` holds it."""
    columns = ", ".join(f"argMax({c}, {order}) AS {c}" for c in HEAD_COLUMNS)
    if order == "head_version":
        return columns
    return f"argMax(content_version, {order}) AS content_version, {columns}"


def _columns(alias: str) -> str:
    """The head columns a read returns, under `alias`, the wrapped key as hex."""
    out = [f"{alias}.{c} AS {c}" for c in HEAD_COLUMNS if c not in ("wrapped_key", "state")]
    out += [f"toString({alias}.state) AS state", f"hex({alias}.wrapped_key) AS wrapped_key"]
    return ", ".join(out)


def placed(data: str) -> str:
    """`data`'s rows beside the `placement` row of their namespace, for each namespace of
    `ns` the shard holds a row of, and that row alone (`found` 0) for a namespace `data`
    returns nothing of."""
    return (
        "SELECT p.*, d.* FROM (SELECT org_id AS placed_org_id, ns_id AS placed_ns, "
        "generation AS placed_generation, toString(state) AS placed_state, cell AS placed_cell, "
        "org AS placed_org, namespace AS placed_namespace FROM placement FINAL "
        "WHERE org_id = {org_id:UInt64} "
        f"AND ns_id IN {{ns:Array(UInt64)}}) AS p LEFT JOIN ({data}) AS d "
        "ON d.ns_id = p.placed_ns SETTINGS join_use_nulls = 0"
    )


@dataclass
class ShardRows:
    """What a read's statement on one shard returned: each namespace's `placement` row,
    and the read's own rows."""

    placed: dict[int, Placed] = field(default_factory=dict)
    rows: list[dict[str, Any]] = field(default_factory=list)


def split(rows: Sequence[Mapping[str, Any]]) -> ShardRows:
    """The rows of a statement `placed` built, by kind."""
    out = ShardRows()
    for r in rows:
        ns = int(r["placed_ns"])
        out.placed[ns] = Placed(
            int(r["placed_org_id"]),
            ns,
            int(r["placed_generation"]),
            str(r["placed_state"]),
            int(r["placed_cell"]),
            str(r["placed_org"]),
            str(r["placed_namespace"]),
        )
        if int(r["found"]):
            out.rows.append(dict(r))
    return out


def keyed(
    query_id: str = "", *, in_order: bool = False, seconds: float | None = None
) -> dict[str, Any]:
    """A read's settings: the keyed reads; with `in_order`, a window's grouping in key
    order, which stops once the window is read; with `seconds`, the time past which the
    statement fails (TIMEOUT_EXCEEDED)."""
    out: dict[str, Any] = dict(ch.SHARD_KEYED_READ)
    if in_order:
        out["optimize_aggregation_in_order"] = 1
    if seconds is not None:
        out["max_execution_time"] = max(seconds, 0.001)  # 0 is no limit
    if query_id:
        out["query_id"] = query_id
    return out


async def run(
    client: ch.ContentShardClient,
    sql: str,
    params: Mapping[str, Any],
    settings: Mapping[str, Any],
) -> ShardRows:
    """Run a statement this module built on a shard's client."""
    return split(await client.query_all(sql, dict(params), settings=dict(settings)))


@dataclass
class Read:
    """A read of some namespaces on their shards: the namespaces read, each shard's rows as
    its statement returned them (with those of namespaces not read), and the namespaces
    left out, named in coverage, `dropping` those an erasure is dropping."""

    entries: dict[str, Entry]
    answers: dict[int, list[dict[str, Any]]]
    left_out: tuple[str, ...] = ()
    dropping: tuple[str, ...] = ()

    def rows(self, shard: int) -> list[dict[str, Any]]:
        """`shard`'s rows of the namespaces read."""
        ids = {e.ns_id for e in self.entries.values()}
        return [r for r in self.answers.get(shard, ()) if int(r["ns_id"]) in ids]

    def all_rows(self) -> list[dict[str, Any]]:
        return [r for shard in sorted(self.answers) for r in self.rows(shard)]

    def refuse_left_out(self) -> None:
        """Refuse a read that cannot answer without a namespace it left out, as its writer
        refuses it."""
        if self.dropping:
            raise ErasureRunningError(
                "an erasure of this namespace is running: retry once it finishes (erasure.status)"
            )
        if self.left_out:
            raise NamespaceRestoring()


async def read_shards(
    org: str,
    first: Resolution,
    statement: Callable[[int, Sequence[Entry]], Awaitable[ShardRows]],
    *,
    shards: Callable[[Entry], Collection[int]] | None = None,
) -> Read:
    """Send `statement(shard, entries)` to each shard holding one of `first`'s namespaces of
    `org` (of `shards(entry)` when given), all at once, and judge each namespace by the
    `placement` rows they return (`content_placement.verdict`): a placed one is read and a
    restoring one left out; a moved one, or one the shard is dropping, resolves the
    namespaces again once, and a second move refuses (503 `namespace_moved`)."""
    resolution = first
    for attempt in range(2):
        if attempt:
            content_directory.forget(org)
            again = await content_directory.resolve(org, sorted(first.placed))
            # The scope's terms name the namespaces' ids: one created again under a new id
            # is another namespace, and answers empty.
            same = {n: e for n, e in again.placed.items() if e.ns_id == first.placed[n].ns_id}
            resolution = Resolution(same, again.left_out, again.dropping)
        by_shard: dict[int, list[Entry]] = {}
        for e in resolution.placed.values():
            for shard in sorted(shards(e) if shards is not None else e.shard_ids()):
                by_shard.setdefault(shard, []).append(e)
        sent = sorted(by_shard.items())
        answers = await asyncio.gather(*(statement(shard, es) for shard, es in sent))
        read: set[str] = set()
        left_out = {*first.left_out, *resolution.left_out}
        moved = False
        for (_, es), answer in zip(sent, answers, strict=True):
            for e in es:
                found = content_placement.verdict(e, answer.placed.get(e.ns_id))
                if found is Verdict.READ:
                    read.add(e.namespace)
                elif found is Verdict.LEFT_OUT:
                    left_out.add(e.namespace)
                elif found is Verdict.MOVED or (found is Verdict.DROPPING and attempt == 0):
                    moved = True
        if not moved:
            # A namespace spread over shards is read only where none of them leaves it out.
            entries = {n: e for n, e in resolution.placed.items() if n in read - left_out}
            rows = {shard: answer.rows for (shard, _), answer in zip(sent, answers, strict=True)}
            dropping = sorted({*first.dropping, *resolution.dropping})
            return Read(entries, rows, tuple(sorted(left_out)), tuple(dropping))
    raise BackendUnavailableError(
        "a namespace moved during the read; retry", reason="namespace_moved", retry_after_s=1
    )


def past_key(
    params: dict[str, Any], key: str, after: tuple[int, Any] | None, *, inclusive: bool
) -> str:
    """The term (ns_id, `key`) past `after` (from it, `inclusive`), values bound in
    `params`, spelled as single-column bounds, which the primary key's index reads."""
    if after is None:
        return ""
    params["p_ns"], params["p_key"] = after
    kind = "FixedString(16)" if key == "doc_key" else "UInt64"
    op = ">=" if inclusive else ">"
    return (
        f" AND (ns_id > {{p_ns:UInt64}} OR (ns_id = {{p_ns:UInt64}} AND {key} {op} "
        f"{{p_key:{kind}}}))"
    )


def _newest_read(keys: str, tail: str = "", extra: Sequence[str] = ()) -> str:
    """The newest landed head row of each document of `ns` whose heads the key term `keys`
    selects, with the columns `HEAD_COLUMNS` and `extra` name, as a subquery."""
    more = "".join(f", argMax({c}, {NEWEST}) AS {c}" for c in extra)
    return (
        f"(SELECT org_id, ns_id, doc_key, {_newest(NEWEST)}{more} FROM heads "
        f"PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{keys} "
        f"WHERE {_LANDED} GROUP BY org_id, ns_id, doc_key{tail})"
    )


def newest_heads(keys: str, tail: str = "", *, extra: Sequence[str] = ()) -> str:
    """The `WITH` item `h`: the newest landed head row of each document of `ns` whose heads
    the key term `keys` selects, with the columns `HEAD_COLUMNS` and `extra` name."""
    return f"h AS {_newest_read(keys, tail, extra)}"


# The order of a window of documents: the heads' key, so that grouping in key order stops
# once the window is read.
_WINDOW: Final = " ORDER BY org_id, ns_id, doc_key LIMIT {window:UInt32}"


def held_heads(keys: str, tail: str = "") -> str:
    """`newest_heads` read once: the `WITH` items `_held`, a scalar that holds them, which a
    statement runs once, and `h` over it, where each reference of a `WITH` subquery would
    read the heads again."""
    columns = ("org_id", "ns_id", "doc_key", "content_version", *HEAD_COLUMNS)
    read = _newest_read(keys, tail)
    named = ", ".join(f"tupleElement(t, {i}) AS {c}" for i, c in enumerate(columns, start=1))
    return (
        f"(SELECT groupArray(tuple({', '.join(columns)})) FROM {read}) AS _held, "
        f"h AS (SELECT {named} FROM (SELECT arrayJoin(_held) AS t))"
    )


# -- knowledge.get ------------------------------------------------------------------------


@dataclass(frozen=True)
class Pick:
    """Which version of a document a get serves: the current one (`deleted`: a deleted
    one too, `include_superseded`), the newest one of `revision`, or the one live at
    `known_as_of`. A history read serves a superseded or deleted version, never an erased
    or withdrawn one."""

    revision: int | None = None
    known_as_of: datetime | None = None
    deleted: bool = False


def _picked(params: dict[str, Any], pick: Pick) -> list[str]:
    """The `WITH` items that end in `pick`, the served version's newest head row of the
    versions `v`."""
    params["g_kept"] = list(KEPT_STATES)
    kept = "toString(state) IN {g_kept:Array(String)}"
    if pick.revision is not None:
        params["g_revision"] = pick.revision
        return [
            f"pick AS (SELECT * FROM v WHERE revision = {{g_revision:UInt64}} AND {kept} "
            "ORDER BY content_version DESC LIMIT 1)"
        ]
    if pick.known_as_of is not None:
        # A version's `content_version` is its writer's clock in nanoseconds, which merges
        # keep: the version live at T is the newest one written by T, unless its newest head
        # row deleted it by T. Merges keep only each version's newest head row, so a restore
        # hides the deletion before it, and a metadata change of a deleted head dates the
        # deletion at that change.
        params["g_at"] = as_aware_utc(pick.known_as_of)
        params["g_at_ns"] = past_time.record_bound_ns(pick.known_as_of)
        return [
            "at AS (SELECT * FROM v WHERE content_version <= {g_at_ns:UInt64} "
            "ORDER BY content_version DESC LIMIT 1)",
            f"pick AS (SELECT * FROM at WHERE {kept} "
            "AND NOT (state = 'deleted' AND ins_time <= {g_at:DateTime64(3)}))",
        ]
    params["g_states"] = ["live", "deleted"] if pick.deleted else ["live"]
    return [
        "pick AS (SELECT * FROM v WHERE content_version IN (SELECT content_version FROM h) "
        "AND toString(state) IN {g_states:Array(String)})"
    ]


def get_sql(
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    scope: AccessScope,
    check: HeadCheck,
    pick: Pick,
) -> tuple[str, dict[str, Any]]:
    """`knowledge.get` of one document on its shard: one row a segment of the served version
    (`pick`), with its head's columns and the newest head's `hidden_visible` (`visible`),
    group (`newest_group`) and check time (`newest_checked_at`). The newest head decides
    access whatever version is served, as a fetch by address (`head_terms`); none when it
    refuses, the document has no head (erased or taken back), or no segment is held."""
    params: dict[str, Any] = {"org_id": org_id, "ns": [ns_id], "g_ns": ns_id, "g_doc": doc_key}
    versions = (
        f"v AS (SELECT org_id, ns_id, doc_key, content_version, {_newest('head_version')} "
        "FROM heads PREWHERE org_id = {org_id:UInt64} AND ns_id = {g_ns:UInt64} "
        f"AND doc_key = {{g_doc:FixedString(16)}} WHERE {_LANDED} "
        "GROUP BY org_id, ns_id, doc_key, content_version)"
    )
    terms = [
        "h.state NOT IN ('erased', 'taken_back')",
        *head_terms(params, scope, check, org_id=org_id, fetch=True),
    ]
    checked = (
        "ok AS (SELECT pick.ns_id AS ns_id, pick.doc_key AS doc_key, "
        f"pick.content_version AS content_version, {_columns('pick')}, "
        "h.hidden_visible AS visible, h.access_group AS newest_group, "
        "h.access_checked_at AS newest_checked_at "
        f"FROM pick CROSS JOIN h WHERE {' AND '.join(terms)})"
    )
    segments = (
        f"SELECT {_SEGMENT_COLUMNS} FROM segments "
        "WHERE content_version IN (SELECT content_version FROM ok) AND org_id = {org_id:UInt64} "
        "AND ns_id = {g_ns:UInt64} AND doc_key = {g_doc:FixedString(16)} "
        "LIMIT 1 BY content_version, chunk"
    )
    items = [
        versions,
        "h AS (SELECT * FROM v ORDER BY content_version DESC LIMIT 1)",
        *_picked(params, pick),
        checked,
    ]
    data = (
        f"WITH {', '.join(items)} SELECT 1 AS found, ok.* EXCEPT (doc_key), "
        "hex(ok.doc_key) AS doc_key_hex, "
        f"{_SEGMENT} FROM ok "
        f"INNER JOIN ({segments}) AS s ON s.content_version = ok.content_version"
    )
    return f"{GET} {placed(data)}", params


# -- knowledge.list -----------------------------------------------------------------------


# The mark a mirrored copy's tags carry: a list of deleted documents leaves copies out.
_COPY_TAG: Final = "source-id:"


@dataclass(frozen=True)
class ListFilter:
    """What a list keeps beyond the head check, each as main's list keeps it: deleted
    documents too (`deleted`); addresses under one of `prefixes`; heads whose tags pass
    `tags` (`tag_sql.list_tag_filter`) and that carry none of `tags_none` as written; heads
    dated inside `dated`; with `protected`, the heads a person protected one by one or
    under one of its prefixes ('' covers the namespace); and with `deleted_since`, the
    deleted heads alone, deleted since then, no mirrored copy among them."""

    deleted: bool = False
    prefixes: tuple[str, ...] = ()
    tags: TagFilter | None = None
    tags_none: tuple[str, ...] = ()
    dated: DateRange | None = None
    protected: tuple[str, ...] | None = None
    deleted_since: datetime | None = None

    @property
    def narrows(self) -> bool:
        """Whether it keeps documents by their own fields, as main's stale list keeps them
        through its documents term (`list_living.Selection.documents_term`)."""
        return (
            self.tags is not None
            or bool(self.tags_none)
            or self.dated is not None
            or self.protected is not None
        )


def _state_terms(params: dict[str, Any], keep: ListFilter) -> list[str]:
    """The terms over the newest heads `h` that keep the states a list lists."""
    if keep.deleted_since is None:
        params["l_states"] = ["live", "deleted"] if keep.deleted else ["live"]
        return ["toString(h.state) IN {l_states:Array(String)}"]
    params["l_deleted_since"] = to_naive_utc(keep.deleted_since).replace(microsecond=0)
    params["l_copy"] = _COPY_TAG
    return [
        "h.state = 'deleted'",
        "h.deleted_at >= {l_deleted_since:DateTime}",
        "NOT arrayExists(t -> startsWith(t, {l_copy:String}), h.tags)",
    ]


def _list_terms(
    params: dict[str, Any],
    scope: AccessScope,
    check: HeadCheck,
    keep: ListFilter,
    org_id: int,
    *,
    states: bool = True,
) -> list[str]:
    """The terms over the newest heads `h` a list passes (but their state's, without
    `states`), values bound in `params`."""
    terms = _state_terms(params, keep) if states else []
    terms += head_terms(params, scope, check, org_id=org_id)
    prefixes = [p for p in keep.prefixes if p]
    if prefixes:
        params["l_prefixes"] = prefixes
        terms.append("arrayExists(p -> startsWith(h.source_uri, p), {l_prefixes:Array(String)})")
    if keep.tags is not None:
        terms.append(tag_where(keep.tags, params, column="h.tags"))
    left_out = [t for t in keep.tags_none if t]
    if left_out:
        params["l_tags_none"] = left_out
        terms.append("NOT hasAny(h.tags, {l_tags_none:Array(String)})")
    if keep.dated is not None and keep.dated.since is not None:
        params["l_dated_since"] = keep.dated.since
        terms.append("h.dated_at >= {l_dated_since:DateTime}")
    if keep.dated is not None and keep.dated.until is not None:
        params["l_dated_until"] = keep.dated.until
        terms.append("h.dated_at <= {l_dated_until:DateTime}")
    if keep.protected is not None:
        params["l_protected"] = list(keep.protected)
        terms.append(
            "(h.protected_by != '' OR "
            "arrayExists(p -> startsWith(h.source_uri, p), {l_protected:Array(String)}))"
        )
    return terms


def _chunk_counts(versions: str) -> str:
    """Each version's chunk count of the versions `versions` selects (ns_id, doc_key,
    content_version): its first segment's count, by `segments`' key."""
    return (
        "SELECT ns_id, doc_key, content_version, max(chunk_count) AS chunk_count FROM segments "
        f"WHERE content_version IN (SELECT content_version FROM {versions}) "
        "AND org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} AND chunk = 0 "
        "GROUP BY ns_id, doc_key, content_version"
    )


# A listed head's chunk count: a deleted one counts none, as main's delete supersedes its
# chunks.
_CHUNK_COUNT: Final = "if(w.state = 'live', c.chunk_count, 0) AS chunk_count"


def list_sql(
    org_id: int,
    ns_ids: Sequence[int],
    scope: AccessScope,
    check: HeadCheck,
    keep: ListFilter,
    *,
    after: tuple[int, bytes] | None,
    limit: int,
    window: int,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """`knowledge.list` of `ns_ids` on one shard: the newest heads of the `window` documents
    past `after` (ns_id, doc_key) in key order, of those the shard owns of a namespace of
    `owned` (`vector_codes.owned_term`), each passing when it passes `_list_terms`. One row
    each of the first `limit` passing heads, and one of the window's last head (`last`),
    passing or not, with `scanned`, the heads the window read, and `chunk_count`, the
    chunks of a live head's version (its first segment's count; 0 for a version with no
    text or a deleted head)."""
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns": list(ns_ids),
        "window": window,
        "limit": limit,
    }
    terms = _list_terms(params, scope, check, keep, org_id)
    mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
    window_heads = held_heads(past_key(params, "doc_key", after, inclusive=False) + mine, _WINDOW)
    ordered = "ORDER BY ns_id, doc_key"
    seen = (
        f"SELECT *, sum(passed) OVER ({ordered} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) "
        f"AS rank, row_number() OVER ({ordered}) = count() OVER () AS last, "
        f"count() OVER () AS scanned FROM (SELECT h.*, toUInt8({' AND '.join(terms)}) AS passed "
        "FROM h)"
    )
    data = (
        f"WITH {window_heads} SELECT 1 AS found, w.ns_id AS ns_id, "
        "hex(w.doc_key) AS doc_key_hex, w.content_version AS content_version, "
        f"{_columns('w')}, passed, rank, last, scanned, {_CHUNK_COUNT} "
        f"FROM ({seen}) AS w LEFT JOIN ({_chunk_counts('h')}) AS c ON c.ns_id = w.ns_id "
        "AND c.doc_key = w.doc_key AND c.content_version = w.content_version "
        "WHERE (passed = 1 AND rank <= {limit:UInt32}) OR last"
    )
    return f"{LIST} {placed(data)}", params


# The head column each time order of a list sorts by, newest first, to the second as main's
# columns hold it; a row answers it as `listed_at`.
ORDER_TIMES: Final[Mapping[str, str]] = MappingProxyType(
    {"ingested": "ingested_at", "recent": "dated_at", "deleted": "deleted_at"}
)


def list_ordered_sql(
    org_id: int,
    ns_ids: Sequence[int],
    scope: AccessScope,
    check: HeadCheck,
    keep: ListFilter,
    *,
    order: str,
    after: tuple[datetime, str] | None,
    limit: int,
    window: int,
    owned: Mapping[int, tuple[int, int]] | None = None,
    sealed: bool = False,
) -> tuple[str, dict[str, Any]]:
    """`knowledge.list` of `ns_ids` on one shard newest first by `order`'s time
    (`ORDER_TIMES`), equal times by address descending, as main orders a list. It reads the
    `window` newest head rows past `after`, then the newest head of each document they name
    by key, and judges a document in the window that holds its newest head's place. Every
    row carries the window's last place (`edge_at`, `edge_uri`) and its rows (`scanned`);
    `sealed` reads `enc` for the page's documents alone."""
    at = ORDER_TIMES[order]
    params: dict[str, Any] = {"org_id": org_id, "ns": list(ns_ids), "limit": limit}
    params["window"] = window
    terms = _list_terms(params, scope, check, keep, org_id)
    past = ""
    if after is not None:
        params["l_at"] = to_naive_utc(after[0]).replace(microsecond=0)
        params["l_uri"] = after[1]
        past = f" AND ({at}, source_uri) < ({{l_at:DateTime}}, {{l_uri:String}})"
        terms.append(f"(h.{at}, h.source_uri) < ({{l_at:DateTime}}, {{l_uri:String}})")
    if keep.deleted_since is not None:
        past += " AND deleted_at >= {l_deleted_since:DateTime}"
    mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
    scan = ", ".join(f"{k} = {v}" for k, v in ch.SHARD_SCAN_READ.items())
    rows = (
        "(SELECT groupArray((ns_id, doc_key, listed_at, source_uri)) FROM (SELECT ns_id, "
        f"doc_key, {at} AS listed_at, source_uri FROM heads PREWHERE org_id = {{org_id:UInt64}} "
        f"AND ns_id IN {{ns:Array(UInt64)}}{mine} WHERE {_LANDED}{past} "
        f"ORDER BY listed_at DESC, source_uri DESC LIMIT {{window:UInt32}} SETTINGS {scan})) "
        "AS _r"
    )
    named = " AND (ns_id, doc_key) IN (SELECT x.1, x.2 FROM (SELECT arrayJoin(_r) AS x))"
    edge = "arraySort(arrayMap(x -> (x.3, x.4), _r))[1] AS _edge"
    terms.append(f"(h.{at}, h.source_uri) >= _edge")
    columns = ("ns_id", "doc_key", "content_version", *HEAD_COLUMNS, "listed_at")
    page = (
        f"(SELECT groupArray(tuple({', '.join(columns)})) FROM (SELECT *, {at} AS listed_at "
        f"FROM h WHERE {' AND '.join(terms)} ORDER BY listed_at DESC, source_uri DESC "
        "LIMIT {limit:UInt32})) AS _page"
    )
    fields = ", ".join(f"t.{i} AS {c}" for i, c in enumerate(columns, start=1))
    items = [
        rows,
        held_heads(named + mine),
        edge,
        page,
        f"w AS (SELECT {fields}, 1 AS listed FROM (SELECT arrayJoin(_page) AS t))",
    ]
    enc = joined_enc = ""
    if sealed:
        items.append(
            f"e AS (SELECT ns_id, doc_key, argMax(enc, {NEWEST}) AS enc FROM heads "
            "PREWHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
            f"AND (ns_id, doc_key) IN (SELECT ns_id, doc_key FROM w) WHERE {_LANDED} "
            "GROUP BY ns_id, doc_key)"
        )
        enc = ", e.enc AS enc"
        joined_enc = " LEFT JOIN e ON e.ns_id = w.ns_id AND e.doc_key = w.doc_key"
    edges = (
        "SELECT arrayJoin({ns:Array(UInt64)}) AS ns_id, _edge.1 AS edge_at, "
        "_edge.2 AS edge_uri, length(_r) AS scanned"
    )
    data = (
        f"WITH {', '.join(items)} SELECT 1 AS found, n.ns_id AS ns_id, n.edge_at AS edge_at, "
        "n.edge_uri AS edge_uri, n.scanned AS scanned, w.listed AS listed, "
        "hex(w.doc_key) AS doc_key_hex, w.content_version AS content_version, "
        f"{_columns('w')}{enc}, w.listed_at AS listed_at, {_CHUNK_COUNT} FROM ({edges}) AS n "
        f"LEFT JOIN w ON w.ns_id = n.ns_id LEFT JOIN ({_chunk_counts('w')}) AS c "
        "ON c.ns_id = w.ns_id AND c.doc_key = w.doc_key "
        f"AND c.content_version = w.content_version{joined_enc}"
    )
    return f"{LIST_ORDERED} {placed(data)}", params


def served_open_term(
    scope: LabelScope,
    shadows: Sequence[str],
    params: dict[str, Any],
    *,
    within: str,
    rows: str = "",
) -> str:
    """`document_marks.served_open_term` on a shard: the condition that keeps an open row of
    one of the derived shadows `shadows` only when its episode's newest version is one
    `scope` admits and not withheld; '' for no shadow, and a target's rows are kept.
    `within`, ' AND …' over the episodes' own columns, bounds the episodes read; `rows` is
    the alias of the open rows, if any. Values bound in `params`."""
    if not shadows:
        return ""
    params["so_sh"] = sorted(shadows)
    names = namespaces_sql(scope, params, prefix="so", shadows_only=True)
    t = f"{rows}." if rows else ""
    return (
        f"({t}namespace NOT IN {{so_sh:Array(String)}} OR ({t}ns_id, {t}doc_key, {t}cause, "
        f"{t}mark_id) IN (SELECT ns_id, doc_key, cause, mark_id FROM document_marks FINAL "
        "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
        f"AND namespace IN {{so_sh:Array(String)}}{within} AND {names} AND withheld = 0))"
    )


class StalePlaces(Enum):
    """Which marked documents take a stale list's places (`list_stale_sql`)."""

    LISTED = "listed"  # only a document the list lists
    FOUND = "found"  # a document whose newest landed head is live or deleted
    UNFOUND = "unfound"  # those, and a marked address with no document


# A stale list's place, as its page collects it: the marked document's key, its newest
# landed head's columns and its place in the order, then whether the list lists it.
_STALE_PLACE: Final = (
    "ns_id",
    "doc_key",
    "content_version",
    *HEAD_COLUMNS,
    "sorts_last",
    "since",
)
_STALE_COLUMNS: Final = (*_STALE_PLACE, "listed")
# The columns of a stale place that its marks hold: the address, which a place with no
# document keeps, and the place in the order. Every other column is its head's.
_FROM_MARKS: Final = {
    "ns_id": "m.ns_id",
    "doc_key": "m.doc_key",
    "namespace": "m.namespace",
    "source_uri": "m.source_uri",
    "sorts_last": "m.m_last",
    "since": "m.m_since",
}
# A marked address with no document: no landed head, or one taken back.
_NO_DOCUMENT: Final = "(h.landed = 0 OR h.state NOT IN ('live', 'deleted', 'erased'))"


def list_stale_sql(
    org_id: int,
    ns_ids: Sequence[int],
    scope: AccessScope,
    check: HeadCheck,
    keep: ListFilter,
    *,
    after: tuple[bool, datetime, str, str] | None,
    limit: int,
    cause: str = "",
    places: StalePlaces = StalePlaces.FOUND,
    shadow: tuple[str, LabelScope] | None = None,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """`document_marks.stale_page` of `ns_ids` on one shard, as `knowledge.list` pages it in
    the `stale_since` order: the documents with an open mark (of `cause` when set) past the
    keyset `after` (sorts last, since, namespace, source_uri), in that order, at most
    `limit`, of those the shard owns of a namespace of `owned`. A document takes a place
    when its newest landed head is live or deleted and passes the caller's head check and
    the list's prefixes (under `StalePlaces.LISTED`, when the list lists it), and under
    `StalePlaces.UNFOUND` a marked address with no document under the prefixes takes one
    too. `listed` says whether the list lists it, as main's list serves a row only for an
    address with a live row: a place not listed keeps the page short. With `shadow`, a
    derived shadow's name and the label scope the list reads it under, an open row counts
    only where that scope admits its episode (`served_open_term`). The page's places are
    collected once, in a scalar subquery, so each table's aggregation runs once."""
    params: dict[str, Any] = {"org_id": org_id, "ns": list(ns_ids), "limit": limit}
    states = _state_terms(params, keep)
    reach = _list_terms(params, scope, check, keep, org_id, states=False)
    kept = states if places is StalePlaces.LISTED else ["h.state IN ('live', 'deleted')"]
    place = " AND ".join(["h.landed = 1", *kept, *reach])
    if places is StalePlaces.UNFOUND:
        lost = [_NO_DOCUMENT]
        if any(keep.prefixes):
            lost.append("arrayExists(p -> startsWith(m.source_uri, p), {l_prefixes:Array(String)})")
        place = f"({place}) OR ({' AND '.join(lost)})"
    mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
    marks = (
        "org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} AND tombstoned_at IS NULL"
        f"{cause_term(params, cause)}{mine}"
    )
    marked = f"SELECT ns_id, doc_key FROM document_open_marks WHERE {marks}"
    served = ""
    if shadow is not None:
        name, labels = shadow
        within = f" AND (ns_id, doc_key) IN ({marked})"
        served = " AND " + served_open_term(labels, [name], params, within=within)
    past = ""
    if after is not None:
        last, since, namespace, uri = after
        params |= {
            "c_last": int(last),
            "c_since": to_naive_utc(since),
            "c_ns": namespace,
            "c_uri": uri,
        }
        past = (
            " HAVING (m_last, m_since, namespace, source_uri) > ({c_last:UInt8}, "
            "{c_since:DateTime64(3)}, {c_ns:String}, {c_uri:String})"
        )
    picked = ", ".join(f"{_FROM_MARKS.get(c, f'h.{c}')} AS {c}" for c in _STALE_PLACE)
    page = f"""(SELECT groupArray(tuple({", ".join(_STALE_COLUMNS)})) FROM (
    SELECT {picked}, toUInt8(h.landed = 1 AND {" AND ".join(states)}) AS listed
    FROM m LEFT JOIN (SELECT *, 1 AS landed FROM h) AS h ON h.ns_id = m.ns_id
        AND h.doc_key = m.doc_key AND h.source_uri = m.source_uri
    WHERE {place}
    ORDER BY sorts_last, since, namespace, source_uri LIMIT {{limit:UInt32}}
)) AS _page"""
    fields = ", ".join(f"t.{i} AS {c}" for i, c in enumerate(_STALE_COLUMNS, start=1))
    data = f"""
WITH {newest_heads(f" AND (ns_id, doc_key) IN ({marked})" + mine)},
m AS (
    SELECT ns_id, doc_key, namespace, source_uri, min(sorts_last) AS m_last,
        min(ifNull(oldest_alarm_at, opened_at)) AS m_since
    FROM document_open_marks FINAL WHERE {marks}{served}
    GROUP BY ns_id, doc_key, namespace, source_uri{past}
),
{page},
w AS (SELECT {fields} FROM (SELECT arrayJoin(_page) AS t))
SELECT 1 AS found, w.ns_id AS ns_id, hex(w.doc_key) AS doc_key_hex,
    w.content_version AS content_version, {_columns("w")}, w.sorts_last AS sorts_last,
    w.since AS since, w.listed AS listed, {_CHUNK_COUNT}
FROM w LEFT JOIN ({_chunk_counts("w")}) AS c ON c.ns_id = w.ns_id AND c.doc_key = w.doc_key
    AND c.content_version = w.content_version
"""
    return f"{LIST_STALE} {placed(data)}", params


# -- knowledge.grep -----------------------------------------------------------------------


def grep_terms_sql(
    org_id: int,
    ns_ids: Sequence[int],
    scope: AccessScope,
    branches: Sequence[Collection[int]],
    *,
    start: tuple[int, int] | None,
    inclusive: bool,
    limit: int,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Grep's narrowing on one shard: the documents of `ns_ids` from `start` (ns_id,
    posting key; past it unless `inclusive`), of those the shard owns of a namespace of
    `owned` (`vector_codes.owned_term`), whose readable postings
    (`vector_codes.readable_sql`) of one version hold every term of one of `branches`, the
    first `limit` by key, one row a (document, version). It reads the terms' postings by
    key; the postings key holds the term and level before the posting key, so the bound on
    `start` prunes only within each term and level's range."""
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns": list(ns_ids),
        "limit": limit,
        "t_terms": sorted({t for b in branches for t in b}),
    }
    for i, b in enumerate(branches):
        params[f"t_b{i}"] = sorted(b)
    readable = vector_codes.readable_sql(params, scope, ns_ids)
    held = " OR ".join(
        f"hasAll(groupUniqArray(term), {{t_b{i}:Array(UInt64)}})" for i in range(len(branches))
    )
    past = past_key(params, "doc_key8", start, inclusive=inclusive)
    past += vector_codes.owned_term(params, owned or {}, "doc_key8")
    data = (
        f"WITH {', '.join(readable)} SELECT 1 AS found, ns_id, doc_key8, content_version "
        "FROM postings PREWHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
        f"AND term IN {{t_terms:Array(UInt64)}}{past} "
        f"WHERE {vector_codes.readable_term(ns_ids)} "
        f"GROUP BY ns_id, doc_key8, content_version HAVING {held} "
        "ORDER BY ns_id, doc_key8, content_version LIMIT {limit:UInt32}"
    )
    return f"{GREP_TERMS} {placed(data)}", params


def _ranges(params: dict[str, Any], docs: Sequence[tuple[int, int]]) -> str:
    """The key term of `docs`, (ns_id, posting key) pairs, each read as its key range."""
    ranges = []
    for i, (ns_id, key8) in enumerate(docs):
        params[f"d_ns{i}"] = ns_id
        params[f"d_lo{i}"], params[f"d_hi{i}"] = full_keys(key8)
        ranges.append(
            f"(ns_id = {{d_ns{i}:UInt64}} AND doc_key BETWEEN {{d_lo{i}:FixedString(16)}} "
            f"AND {{d_hi{i}:FixedString(16)}})"
        )
    return f" AND ({' OR '.join(ranges)})"


def grep_sizes_sql(
    org_id: int,
    ns_ids: Sequence[int],
    scope: AccessScope,
    check: HeadCheck,
    *,
    docs: Sequence[tuple[int, int]] = (),
    start: tuple[int, bytes] | None = None,
    inclusive: bool = True,
    window: int = 0,
) -> tuple[str, dict[str, Any]]:
    """Grep's page on one shard, before its text: the newest heads of `docs`, (ns_id,
    posting key) pairs its narrowing found, or else of the `window` documents of `ns_ids`,
    in key order from `start` (ns_id, doc_key; past it unless `inclusive`), each passing
    when it is live and passes the head check, and each passing one's `size`: its version's
    text length in characters, its last segment's end, read from `segments`' key and plain
    `text_end` alone. One row a passing head, and one of the last head read (`last`),
    passing or not, with `read`, the heads read."""
    params: dict[str, Any] = {"org_id": org_id, "ns": list(ns_ids), "window": window}
    past = past_key(params, "doc_key", start, inclusive=inclusive)
    if docs:
        heads = held_heads(f"{_ranges(params, docs)}{past}")
    else:
        heads = held_heads(past, _WINDOW)
    terms = ["h.state = 'live'", *head_terms(params, scope, check, org_id=org_id)]
    version = "(content_version, org_id, ns_id, doc_key)"
    items = [
        heads,
        f"ok AS (SELECT h.*, toUInt8({' AND '.join(terms)}) AS passed FROM h)",
        "sizes AS (SELECT ns_id, doc_key, content_version, max(text_end) AS size FROM segments "
        f"WHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}} AND {version} IN "
        f"(SELECT {version[1:-1]} FROM ok WHERE passed = 1) "
        "GROUP BY ns_id, doc_key, content_version)",
        "w AS (SELECT ok.ns_id AS ns_id, ok.doc_key AS doc_key, ok.passed AS passed, "
        "s.size AS size, tuple(ok.ns_id, ok.doc_key) = max(tuple(ok.ns_id, ok.doc_key)) OVER () "
        "AS last, count() OVER () AS read FROM ok LEFT JOIN sizes AS s ON s.ns_id = ok.ns_id "
        "AND s.doc_key = ok.doc_key AND s.content_version = ok.content_version)",
    ]
    data = (
        f"WITH {', '.join(items)} SELECT 1 AS found, ns_id, hex(doc_key) AS doc_key_hex, "
        "passed, size, last, read FROM w WHERE passed = 1 OR last"
    )
    return f"{GREP_SIZES} {placed(data)}", params


def grep_sql(
    org_id: int,
    ns_ids: Sequence[int],
    scope: AccessScope,
    check: HeadCheck,
    doc_keys: Sequence[tuple[int, bytes]],
) -> tuple[str, dict[str, Any]]:
    """Grep's text on one shard: the segments of `doc_keys`, (ns_id, doc_key) pairs its
    sizes statement kept, whose newest heads are live and pass the head check, read again
    here. One row a segment beside its head's columns."""
    params: dict[str, Any] = {"org_id": org_id, "ns": list(ns_ids), "g_docs": list(doc_keys)}
    keys = " AND (ns_id, doc_key) IN {g_docs:Array(Tuple(UInt64, FixedString(16)))}"
    terms = ["h.state = 'live'", *head_terms(params, scope, check, org_id=org_id)]
    version = "(content_version, org_id, ns_id, doc_key)"
    segments = (
        f"SELECT {_SEGMENT_COLUMNS} FROM segments WHERE org_id = {{org_id:UInt64}} "
        f"AND ns_id IN {{ns:Array(UInt64)}} AND {version} IN (SELECT {version[1:-1]} FROM ok) "
        "LIMIT 1 BY ns_id, doc_key, content_version, chunk"
    )
    data = (
        f"WITH {held_heads(keys)}, ok AS (SELECT * FROM h WHERE {' AND '.join(terms)}) "
        "SELECT 1 AS found, k.ns_id AS ns_id, hex(k.doc_key) AS doc_key_hex, "
        f"k.content_version AS content_version, {_columns('k')}, {_SEGMENT} FROM ok AS k "
        f"INNER JOIN ({segments}) AS s ON s.ns_id = k.ns_id AND s.doc_key = k.doc_key "
        "AND s.content_version = k.content_version"
    )
    return f"{GREP} {placed(data)}", params


__all__ = [
    "GET",
    "GREP",
    "GREP_SIZES",
    "GREP_TERMS",
    "HEAD_COLUMNS",
    "KEPT_STATES",
    "LIST",
    "LIST_ORDERED",
    "LIST_STALE",
    "NEWEST",
    "ORDER_TIMES",
    "ListFilter",
    "Pick",
    "Read",
    "ShardRows",
    "StalePlaces",
    "get_sql",
    "grep_sizes_sql",
    "grep_sql",
    "grep_terms_sql",
    "held_heads",
    "keyed",
    "list_ordered_sql",
    "list_stale_sql",
    "list_sql",
    "newest_heads",
    "past_key",
    "placed",
    "read_shards",
    "run",
    "served_open_term",
    "split",
]
