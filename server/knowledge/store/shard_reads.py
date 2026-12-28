"""The statements of a content namespace's reads by address on its shards
(docs/architecture/content-shards.md#get-list-and-grep): `knowledge.get`'s one statement,
which reads the document's head rows by key, checks the newest and reads the served
version's segments; `knowledge.list`'s one statement a shard, a window of heads in key
order from its cursor; and grep's postings statement, which narrows by the matcher's
terms, and its text statement, a page of documents' heads checked with their segments.

Each runs on the shard's search service through the shard's client
(`ch.ContentShardClient`), which sends it as a decision under sequential consistency. Each
joins the shard's `placement` row of every namespace it reads, so a namespace that moved or
is restoring answers so even where it holds no row; reads by key or key range with
`ch.SHARD_KEYED_READ`; and starts with its marker. The head check is the page's
(`content_search.head_terms`). No predicate reads a sealed column: the process opens the
segments and cuts what a read does not serve. ClickHouse-only and Loom Lite never call
this module.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from server.core import ch, content_directory, content_placement
from server.core.content_directory import Entry
from server.core.content_placement import Verdict
from server.core.errors import BackendUnavailableError
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.domain.content_postings import full_keys
from server.knowledge.store import vector_codes
from server.knowledge.store.content_search import HeadCheck, Placed, head_terms

GET: Final = "/* content:get */"
LIST: Final = "/* content:list */"
GREP_TERMS: Final = "/* content:grep_terms */"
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
)
# The states a history read serves a version in: never an erased or withdrawn one.
_KEPT_STATES: Final = ("live", "superseded", "deleted")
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
        "SELECT p.*, d.* FROM (SELECT ns_id AS placed_ns, generation AS placed_generation, "
        "toString(state) AS placed_state FROM placement FINAL WHERE org_id = {org_id:UInt64} "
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
        out.placed[int(r["placed_ns"])] = Placed(
            int(r["placed_generation"]), str(r["placed_state"])
        )
        if int(r["found"]):
            out.rows.append(dict(r))
    return out


def _keyed(query_id: str = "", **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {**ch.SHARD_KEYED_READ, **extra}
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
    """A read of some namespaces on their shards: the namespaces read, the rows of each
    shard of theirs, and the namespaces left out (restoring), named in coverage."""

    entries: dict[str, Entry]
    rows: dict[int, list[dict[str, Any]]]
    left_out: tuple[str, ...] = ()

    def all_rows(self) -> list[dict[str, Any]]:
        return [r for shard in sorted(self.rows) for r in self.rows[shard]]

    def refuse_left_out(self) -> None:
        """Refuse a read that cannot answer without a namespace it left out."""
        if self.left_out:
            raise BackendUnavailableError(
                "this namespace is being restored: retry once the restore ends",
                reason="namespace_restoring",
                retry_after_s=30,
            )


def verdict(entry: Entry, found: Placed | None) -> Verdict:
    """What a read of `entry` does with its shard's `placement` row as a statement read it
    (`content_placement.verdict`)."""
    row = None
    if found is not None:
        row = content_placement.Placed(
            entry.org_id, entry.ns_id, found.generation, found.state, 0, "", ""
        )
    return content_placement.verdict(entry, row)


async def read_shards(
    org: str,
    namespaces: Sequence[str],
    statement: Callable[[int, Sequence[Entry]], Awaitable[ShardRows]],
    *,
    shards: Callable[[Entry], Collection[int]] | None = None,
) -> Read:
    """Resolve `namespaces` of `org`, the token's org, and send `statement(shard, entries)`
    to each shard holding one of them (of `shards(entry)` when given), all at once, each a
    statement that reads the shard's `placement` rows of its entries beside its own rows. A
    namespace its rows place is read; a restoring one is left out; a moved one, or a
    dropping one on the first pass, reads the directory again once, and a second move
    refuses (503 `namespace_moved`). A dropping id found twice, or a namespace never
    written, answers empty, as `content_placement.served` decides."""
    for attempt in range(2):
        resolution = await content_directory.resolve(org, namespaces)
        by_shard: dict[int, list[Entry]] = {}
        for e in resolution.placed.values():
            for shard in sorted(shards(e) if shards is not None else e.shard_ids()):
                by_shard.setdefault(shard, []).append(e)
        sent = sorted(by_shard.items())
        answers = await asyncio.gather(*(statement(shard, es) for shard, es in sent))
        read: set[str] = set()
        left_out = set(resolution.left_out)
        moved = False
        for (_, es), answer in zip(sent, answers, strict=True):
            for e in es:
                found = verdict(e, answer.placed.get(e.ns_id))
                if found is Verdict.READ:
                    read.add(e.namespace)
                elif found is Verdict.LEFT_OUT:
                    left_out.add(e.namespace)
                elif found is Verdict.MOVED or (found is Verdict.DROPPING and attempt == 0):
                    moved = True
        if not moved:
            # A namespace spread over shards is read only where none of them leaves it out.
            entries = {n: e for n, e in resolution.placed.items() if n in read - left_out}
            ids = {e.ns_id for e in entries.values()}
            rows = {
                shard: [r for r in answer.rows if int(r["ns_id"]) in ids]
                for (shard, _), answer in zip(sent, answers, strict=True)
            }
            return Read(entries, rows, tuple(sorted(left_out)))
        content_directory.forget(org)
    raise BackendUnavailableError(
        "a namespace moved during the read; retry", reason="namespace_moved", retry_after_s=1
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


def _picked(params: dict[str, Any], pick: Pick) -> str:
    """The `WITH` item `pick`: the served version's newest head row, of the versions `v`."""
    params["g_kept"] = list(_KEPT_STATES)
    kept = "toString(state) IN {g_kept:Array(String)}"
    if pick.revision is not None:
        params["g_revision"] = pick.revision
        return (
            f"pick AS (SELECT * FROM v WHERE revision = {{g_revision:UInt64}} AND {kept} "
            "ORDER BY content_version DESC LIMIT 1)"
        )
    if pick.known_as_of is not None:
        params["g_at"] = pick.known_as_of
        live_then = (
            "SELECT content_version FROM heads PREWHERE org_id = {org_id:UInt64} "
            "AND ns_id = {g_ns:UInt64} AND doc_key = {g_doc:FixedString(16)} "
            "WHERE ins_time <= {g_at:DateTime64(3)} GROUP BY content_version "
            "HAVING argMax(state, head_version) = 'live' ORDER BY content_version DESC LIMIT 1"
        )
        return f"pick AS (SELECT * FROM v WHERE content_version IN ({live_then}) AND {kept})"
    params["g_states"] = ["live", "deleted"] if pick.deleted else ["live"]
    return (
        "pick AS (SELECT * FROM v WHERE content_version IN (SELECT content_version FROM h) "
        "AND toString(state) IN {g_states:Array(String)})"
    )


def get_sql(
    org_id: int,
    ns_id: int,
    doc_key: bytes,
    scope: AccessScope,
    check: HeadCheck,
    pick: Pick,
) -> tuple[str, dict[str, Any]]:
    """`knowledge.get` of one document on its shard: each of its versions' newest head row
    by the head's key; the served version (`pick`), and the newest head, which decides
    access whatever version is served: it is not erased or withdrawn, and passes the head
    check as a fetch by address (`head_terms`), its `hidden_visible` the passages shown;
    then every segment of the served version, by `segments`' key. One row a segment, beside
    the served version's head columns and the newest head's `hidden_visible` (`visible`);
    none when the check refuses or the version holds no segment."""
    params: dict[str, Any] = {"org_id": org_id, "ns": [ns_id], "g_ns": ns_id, "g_doc": doc_key}
    versions = (
        f"v AS (SELECT org_id, ns_id, doc_key, content_version, {_newest('head_version')} "
        "FROM heads PREWHERE org_id = {org_id:UInt64} AND ns_id = {g_ns:UInt64} "
        "AND doc_key = {g_doc:FixedString(16)} GROUP BY org_id, ns_id, doc_key, content_version)"
    )
    terms = [
        "h.state NOT IN ('erased', 'withdrawn')",
        *head_terms(params, scope, check, org_id=org_id, fetch=True),
    ]
    checked = (
        "ok AS (SELECT pick.ns_id AS ns_id, pick.doc_key AS doc_key, "
        f"pick.content_version AS content_version, {_columns('pick')}, "
        f"h.hidden_visible AS visible FROM pick CROSS JOIN h WHERE {' AND '.join(terms)})"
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
        _picked(params, pick),
        checked,
    ]
    data = (
        f"WITH {', '.join(items)} SELECT 1 AS found, ok.*, hex(ok.doc_key) AS doc_key_hex, "
        f"{_SEGMENT} FROM ok "
        f"INNER JOIN ({segments}) AS s ON s.content_version = ok.content_version"
    )
    return f"{GET} {placed(data)}", params


def get_settings(query_id: str = "") -> dict[str, Any]:
    return _keyed(query_id)


# -- knowledge.list -----------------------------------------------------------------------


@dataclass(frozen=True)
class ListFilter:
    """What a list keeps beyond the head check: deleted documents too
    (`include_superseded`), addresses under one of `prefixes`, and heads carrying one of
    `tags`."""

    deleted: bool = False
    prefixes: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()


def _window(after: tuple[int, bytes] | None, *, inclusive: bool = False) -> str:
    """The `WITH` item `h`: the newest head row of each document of `ns` in key order past
    `after` (from it, `inclusive`), the first `{window}` of them."""
    past = ""
    if after is not None:
        past = (
            f" AND (ns_id, doc_key) {'>=' if inclusive else '>'} "
            "({w_ns:UInt64}, {w_doc:FixedString(16)})"
        )
    return (
        "h AS (SELECT org_id, ns_id, doc_key, "
        f"{_newest(NEWEST)} FROM heads "
        f"PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{past} "
        "GROUP BY org_id, ns_id, doc_key ORDER BY ns_id, doc_key LIMIT {window:UInt32})"
    )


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
    shown: Collection[UUID] = (),
) -> tuple[str, dict[str, Any]]:
    """`knowledge.list` of `ns_ids` on one shard: the newest head of each of the `window`
    documents past `after` (ns_id, doc_key) in key order, each passing when it is live (or
    deleted, for `keep.deleted`), passes the head check (`head_terms`) and `keep`'s terms.
    One row each of the first `limit` passing heads, and one of the window's last head
    (`last`), passing or not, with `scanned`, the heads the window read: a short window
    ends the namespace's heads."""
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns": list(ns_ids),
        "window": window,
        "limit": limit,
        "l_states": ["live", "deleted"] if keep.deleted else ["live"],
    }
    if after is not None:
        params["w_ns"], params["w_doc"] = after
    terms = [
        "toString(h.state) IN {l_states:Array(String)}",
        *head_terms(params, scope, check, org_id=org_id, shown=shown),
    ]
    if keep.prefixes:
        params["l_prefixes"] = list(keep.prefixes)
        terms.append("arrayExists(p -> startsWith(h.source_uri, p), {l_prefixes:Array(String)})")
    if keep.tags:
        params["l_tags"] = list(keep.tags)
        terms.append("hasAny(h.tags, {l_tags:Array(String)})")
    ordered = "ORDER BY ns_id, doc_key"
    seen = (
        f"SELECT *, sum(passed) OVER ({ordered} ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) "
        f"AS rank, row_number() OVER ({ordered}) = count() OVER () AS last, "
        f"count() OVER () AS scanned FROM (SELECT h.*, toUInt8({' AND '.join(terms)}) AS passed "
        "FROM h)"
    )
    data = (
        f"WITH {_window(after)} SELECT 1 AS found, ns_id, hex(doc_key) AS doc_key_hex, "
        f"content_version, {_columns('w')}, passed, rank, last, scanned FROM ({seen}) AS w "
        "WHERE (passed = 1 AND rank <= {limit:UInt32}) OR last"
    )
    return f"{LIST} {placed(data)}", params


def list_settings(query_id: str = "") -> dict[str, Any]:
    """A list's settings: the keyed reads, and the window's grouping in key order, which
    stops once the window is read."""
    return _keyed(query_id, optimize_aggregation_in_order=1)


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
) -> tuple[str, dict[str, Any]]:
    """Grep's narrowing on one shard: the documents of `ns_ids` from `start` (ns_id,
    posting key; past it unless `inclusive`) whose postings of one version hold every term
    of one of `branches`, each posting of a group the caller's bitmaps admit
    (`vector_codes.readable_sql`), the first `limit` by key. It reads the postings by their
    key's term ranges; one row a (document, version), `doc_key8` its posting key."""
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns": list(ns_ids),
        "limit": limit,
        "t_terms": sorted({t for b in branches for t in b}),
    }
    for i, b in enumerate(branches):
        params[f"t_b{i}"] = sorted(b)
    readable = vector_codes.readable_sql(params, scope, ns_ids, org_id=org_id)
    past = ""
    if start is not None:
        params["t_ns"], params["t_key"] = start
        op = ">=" if inclusive else ">"
        past = f" AND (ns_id, doc_key8) {op} ({{t_ns:UInt64}}, {{t_key:UInt64}})"
    held = " OR ".join(
        f"hasAll(groupUniqArray(term), {{t_b{i}:Array(UInt64)}})" for i in range(len(branches))
    )
    data = (
        f"WITH {', '.join(readable)} SELECT 1 AS found, ns_id, doc_key8, content_version "
        "FROM postings PREWHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
        f"AND term IN {{t_terms:Array(UInt64)}} WHERE {vector_codes.readable_term(ns_ids)}"
        f"{past} GROUP BY ns_id, doc_key8, content_version HAVING {held} "
        "ORDER BY ns_id, doc_key8, content_version LIMIT {limit:UInt32}"
    )
    return f"{GREP_TERMS} {placed(data)}", params


def _documents(params: dict[str, Any], docs: Sequence[tuple[int, int]]) -> str:
    """The `WITH` item `h`: the newest head row of each document of `docs`, (ns_id, posting
    key) pairs, each read as its key range."""
    ranges = []
    for i, (ns_id, key8) in enumerate(docs):
        params[f"d_ns{i}"] = ns_id
        params[f"d_lo{i}"], params[f"d_hi{i}"] = full_keys(key8)
        ranges.append(
            f"(ns_id = {{d_ns{i}:UInt64}} AND doc_key BETWEEN {{d_lo{i}:FixedString(16)}} "
            f"AND {{d_hi{i}:FixedString(16)}})"
        )
    return (
        "h AS (SELECT org_id, ns_id, doc_key, "
        f"{_newest(NEWEST)} FROM heads "
        f"PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}} "
        f"AND ({' OR '.join(ranges)}) GROUP BY org_id, ns_id, doc_key)"
    )


def grep_sql(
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
    """Grep's text on one shard: the newest head of each document of `docs`, (ns_id,
    posting key) pairs its narrowing found, or else of the `window` documents of `ns_ids`
    from `start` (ns_id, doc_key; past it unless `inclusive`) in key order; each passes
    when it is live and passes the head check (`head_terms`), and the passing ones'
    segments are read by `segments`' key. One row a segment of a passing document beside
    its head columns, and one of the last document read (`last`), passing or not, with
    `scanned`, the documents read: a short window ends the namespaces' documents."""
    params: dict[str, Any] = {"org_id": org_id, "ns": list(ns_ids), "window": window}
    if docs:
        heads = _documents(params, docs)
    else:
        if start is not None:
            params["w_ns"], params["w_doc"] = start
        heads = _window(start, inclusive=inclusive)
    terms = ["h.state = 'live'", *head_terms(params, scope, check, org_id=org_id)]
    checked = (
        f"ok AS (SELECT h.*, toUInt8({' AND '.join(terms)}) AS passed, "
        "tuple(ns_id, doc_key) = max(tuple(ns_id, doc_key)) OVER () AS last, "
        "count() OVER () AS scanned FROM h)"
    )
    segments = (
        f"SELECT {_SEGMENT_COLUMNS} FROM segments WHERE content_version IN "
        "(SELECT content_version FROM ok WHERE passed = 1) AND org_id = {org_id:UInt64} "
        "AND ns_id IN {ns:Array(UInt64)} AND (ns_id, doc_key, content_version) IN "
        "(SELECT ns_id, doc_key, content_version FROM ok WHERE passed = 1) "
        "LIMIT 1 BY ns_id, doc_key, content_version, chunk"
    )
    data = (
        f"WITH {heads}, {checked} SELECT 1 AS found, "
        "ok.ns_id AS ns_id, hex(ok.doc_key) AS doc_key_hex, "
        f"ok.content_version AS content_version, {_columns('ok')}, ok.passed AS passed, "
        f"ok.last AS last, ok.scanned AS scanned, {_SEGMENT} FROM ok LEFT JOIN ({segments}) "
        "AS s ON s.ns_id = ok.ns_id AND s.doc_key = ok.doc_key "
        "AND s.content_version = ok.content_version WHERE ok.passed = 1 OR ok.last"
    )
    return f"{GREP} {placed(data)}", params


def grep_settings(query_id: str = "") -> dict[str, Any]:
    """Grep's settings: the keyed reads, and a window's grouping in key order, as a list's."""
    return _keyed(query_id, optimize_aggregation_in_order=1)


__all__ = [
    "GET",
    "GREP",
    "GREP_TERMS",
    "HEAD_COLUMNS",
    "LIST",
    "NEWEST",
    "ListFilter",
    "Pick",
    "Read",
    "ShardRows",
    "get_settings",
    "get_sql",
    "grep_settings",
    "grep_sql",
    "grep_terms_sql",
    "list_settings",
    "list_sql",
    "placed",
    "read_shards",
    "run",
    "split",
    "verdict",
]
