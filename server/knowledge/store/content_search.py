"""The statements of a content search on its shards
(docs/architecture/content-shards.md#a-content-search): each shard's one candidate
statement, the completion of the lexical candidates from `chunk_terms`, and the final page's
head check with its segments. Each runs on the shard's search service through the shard's
client (`ch.ContentShardClient`), which sends it as a decision under sequential consistency,
and starts with its marker.

The candidate statement holds both legs over every slice of the scope on its shard: the
vector leg's code scan (`vector_codes.leg_parts`) and the lexical leg's postings reads, each
filtered while it scans by the caller's bitmaps, which the statement computes once, with
each namespace's `placement` row and the bitmaps' counts of its rows. It reads no table by
key but its postings ranges and the small keyed reads of the bitmaps and `placement`: the
statement sends `ch.SHARD_KEYED_READ` for them, and its code scan's subquery sets the
server's defaults again in its own `SETTINGS` (`ch.SHARD_SCAN_READ`), so the scan reads long
ranges in few requests. Completion, the head check and the segments are reads by key and
send `ch.SHARD_KEYED_READ`. The candidate statement carries the query's words and vector,
so it runs with `LOG_TEXT_CUT`.

With the glossary leg's names (docs/architecture/content-shards.md#the-glossary-leg), the
lexical leg counts each name's occurrences as the term's words and returns at most `room`
passages the names alone found, beside its best `keep` others.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final
from uuid import UUID

from server.core import bm25, ch, ch_params
from server.core.ch_errors import NOTHING_TO_KILL_CODE, error_code
from server.core.content_placement import Placed
from server.core.label_scope import LabelScope, namespaces_sql
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
from server.insights.domain.analysis import LOG_TEXT_CUT
from server.knowledge.domain import content_glossary
from server.knowledge.domain.access_groups import AccessScope
from server.knowledge.domain.content_glossary import Synonyms
from server.knowledge.domain.content_postings import Hit, TermRead
from server.knowledge.domain.content_search import ChunkKey
from server.knowledge.domain.vector_lists import Candidate, Slice
from server.knowledge.store import access_groups as group_store
from server.knowledge.store import vector_codes
from server.knowledge.store.content_postings import DOC_KEY8
from server.knowledge.store.vector_codes import LegQuery
from server.settings import settings

CANDIDATES: Final = "/* content:search_candidates */"
COMPLETION: Final = "/* content:search_completion */"
PAGE: Final = "/* content:search_page */"
SEGMENTS: Final = "/* content:search_segments */"

# The rows of the candidate statement, by its `kind` column.
_VECTOR, _LEXICAL, _PLACED, _COUNTED = 0, 1, 2, 3

# Every arm of the candidate statement's union selects these, in this order.
_COLUMNS = (
    "kind",
    "ns_id",
    "model",
    "doc_key_hex",
    "doc_key8",
    "content_version",
    "chunk",
    "code",
    "bm25",
    "group_index",
    "hidden",
    "hidden_passage",
    "generation",
    "state",
    "cell",
    "org",
    "namespace",
    "readable",
    "rows",
    "named",
)
_TYPES = (
    "UInt8",
    "UInt64",
    "String",
    "String",
    "UInt64",
    "UInt64",
    "UInt32",
    "Int64",
    "Float64",
    "UInt32",
    "UInt8",
    "UInt64",
    "UInt64",
    "String",
    "UInt16",
    "String",
    "String",
    "UInt64",
    "UInt64",
    "UInt8",
)


def _arm(values: Mapping[str, str]) -> str:
    """One arm's select list: each column's value from `values`, the type's zero else."""
    zero = {"String": "''"}
    parts = []
    for name, kind in zip(_COLUMNS, _TYPES, strict=True):
        value = values.get(name, zero.get(kind, "0"))
        parts.append(f"CAST({value} AS {kind}) AS {name}")
    return ", ".join(parts)


def _settings(values: Mapping[str, int]) -> str:
    return ", ".join(f"{name} = {value}" for name, value in values.items())


def lexical_sql(
    params: dict[str, Any],
    ns_ids: Sequence[int],
    reads: Sequence[TermRead],
    idfs: Mapping[int, float],
    avgdl: float,
    keep: int,
    *,
    synonyms: Synonyms | None = None,
    room: int = 0,
) -> str:
    """The lexical leg over `ns_ids` of one shard: the planner's read of each term in each
    of them, one key range, or a read's `limit` best postings, each posting kept only when
    its namespace's bitmap in the statement (`_r<i>`, in `ns_ids` order) holds its group
    index, scored by BM25 with the scope's statistics, the best `keep` chunk versions a
    group index. A chunk under two group indexes after a permission change is two rows with
    one score. With the glossary leg's `synonyms` (`_glossary_sql`), the best `room` that
    the names alone found come apart. Values bound in `params`."""
    params.update(
        x_ns=list(ns_ids),
        x_terms=list(idfs),
        x_idfs=[float(v) for v in idfs.values()],
        x_avgdl=float(avgdl) or 1.0,
        x_keep=keep,
    )
    columns = (
        "ns_id, doc_key8, content_version, chunk, group_index, hidden, hidden_passage, "
        "term, term_count, chunk_length"
    )
    where = (
        "org_id = {org_id:UInt64} AND ns_id IN {x_ns:Array(UInt64)} "
        f"AND {vector_codes.readable_term(ns_ids)}"
    )
    ranges: list[str] = []
    capped: list[str] = []
    for i, r in enumerate(reads):
        params[f"xt{i}"] = r.term
        head = f"term = {{xt{i}:UInt64}}"
        if r.limit is not None:
            params[f"xc{i}"] = r.limit
            capped.append(
                f"SELECT {columns} FROM postings WHERE {where} AND {head} "
                f"ORDER BY level, doc_key8 LIMIT {{xc{i}:UInt32}}"
            )
        elif r.level is None:
            ranges.append(f"({head})")
        elif r.key is None:
            params[f"xl{i}"] = r.level
            ranges.append(f"({head} AND level <= {{xl{i}:UInt16}})")
        else:
            params[f"xl{i}"], params[f"xk{i}"] = r.level, r.key
            ranges.append(
                f"({head} AND (level < {{xl{i}:UInt16}} OR (level = {{xl{i}:UInt16}} "
                f"AND doc_key8 < {{xk{i}:UInt64}})))"
            )
    read = [f"SELECT {columns} FROM postings WHERE {where} AND ({' OR '.join(ranges) or '0'})"]
    read += capped
    union = " UNION ALL ".join(f"({q})" for q in read)
    if synonyms is not None:
        return _glossary_sql(params, union, {r.term for r in reads}, synonyms, room)
    idf = "transform(term, {x_terms:Array(UInt64)}, {x_idfs:Array(Float64)}, toFloat64(0))"
    score = bm25.bm25_term_sql("term_count", idf, dl="chunk_length", avgdl="{x_avgdl:Float64}")
    return (
        "SELECT ns_id, doc_key8, content_version, chunk, group_index, "
        f"any(hidden) AS hidden, any(hidden_passage) AS hidden_passage, sum({score}) AS score "
        f"FROM ({union}) "
        "GROUP BY ns_id, doc_key8, content_version, chunk, group_index "
        "ORDER BY score DESC, ns_id, doc_key8, content_version, chunk, group_index "
        "LIMIT {x_keep:UInt32}"
    )


_LEXICAL_KEY = "ns_id, doc_key8, content_version, chunk, group_index"


def _glossary_sql(
    params: dict[str, Any], union: str, read: Collection[int], leg: Synonyms, room: int
) -> str:
    """The lexical leg's scoring with the glossary leg's names over the postings `union`
    reads, the terms of `read` (`content_glossary`): each chunk version adds its names'
    occurrences to each of the term's words. One that holds none of the query's own terms
    was found by the names alone (`named`) and is kept only when it holds every read word
    of a sought name. The best `keep` of the others and the best `room` (at least 1) of
    those come back, each kept in one bounded sorted array, so the rows are scored once and
    never sorted whole. Values bound in `params`."""
    params.update(
        x_words=list(leg.words),
        x_names=content_glossary.statement_names(leg.names, read),
        x_sought=content_glossary.statement_names(leg.sought_terms(), read),
        x_plain=list(leg.plain),
        x_room=room,
    )
    grouped = (
        f"SELECT {_LEXICAL_KEY}, any(hidden) AS hidden, any(hidden_passage) AS hidden_passage, "
        "any(chunk_length) AS dl, groupArray(term) AS ts, groupArray(term_count) AS tfs "
        f"FROM ({union}) GROUP BY {_LEXICAL_KEY}"
    )
    counted = (
        f"SELECT {_LEXICAL_KEY}, hidden, hidden_passage, dl, ts, tfs, "
        "arraySum(n -> arrayMin(w -> tfs[indexOf(ts, w)], n), "
        "{x_names:Array(Array(UInt64))}) AS occ, "
        "NOT hasAny(ts, {x_plain:Array(UInt64)}) AS named, "
        "arrayExists(n -> hasAll(ts, n), {x_sought:Array(Array(UInt64))}) AS holds_sought "
        f"FROM ({grouped})"
    )
    tf = "(tfs[indexOf(ts, t)] + if(has({x_words:Array(UInt64)}, t), occ, 0))"
    term = bm25.bm25_term_sql(tf, "idf", dl="dl", avgdl="{x_avgdl:Float64}")
    scored = (
        f"SELECT {_LEXICAL_KEY}, hidden, hidden_passage, named, "
        f"arraySum((t, idf) -> {term}, {{x_terms:Array(UInt64)}}, {{x_idfs:Array(Float64)}}) "
        f"AS score FROM ({counted}) WHERE NOT named OR holds_sought"
    )
    # Ascending by the negated score, then the key: best first, equal scores by key.
    row = f"(-score, {_LEXICAL_KEY}, hidden, hidden_passage, named)"
    best = (
        f"SELECT arrayJoin(arrayConcat(groupArraySortedIf({{x_keep:UInt32}})({row}, NOT named), "
        f"groupArraySortedIf({{x_room:UInt32}})({row}, named))) AS r "
        f"FROM ({scored}) WHERE score > 0"
    )
    return (
        "SELECT r.2 AS ns_id, r.3 AS doc_key8, r.4 AS content_version, r.5 AS chunk, "
        "r.6 AS group_index, r.7 AS hidden, r.8 AS hidden_passage, -r.1 AS score, "
        f"r.9 AS named FROM ({best}) ORDER BY score DESC, {_LEXICAL_KEY}"
    )


def candidate_sql(
    org_id: int,
    ns_ids: Sequence[int],
    slices: Sequence[Slice],
    queries: Mapping[str, LegQuery],
    scope: AccessScope,
    reads: Sequence[TermRead],
    idfs: Mapping[int, float],
    avgdl: float,
    *,
    keep: int,
    lexical: int,
    coarse: int,
    shown: Collection[UUID] = (),
    after: Candidate | None = None,
    synonyms: Synonyms | None = None,
    room: int = 0,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """The candidate statement of one shard over the scope's namespaces `ns_ids` there: the
    caller's readable bitmap of each, computed once; the vector leg over `slices` (none: the
    leg is lost), its best `keep` code rows past `after` when given; the lexical leg's
    `reads`, its best `lexical` chunk versions and, with the glossary leg's `synonyms`, its
    best `room` the names alone found (no reads, or `after` given: none); each namespace's
    `placement` row; and the bitmaps' counts of each namespace's rows and of the caller's
    readable ones. A follow-up below a shard's bound (`after`) reads the vector leg alone.
    Its text, its values and the settings it runs with beside the candidate settings
    (`vector_codes.LegParts.settings`)."""
    params: dict[str, Any] = {"org_id": org_id}
    items = vector_codes.readable_sql(params, scope, ns_ids, shown=shown)
    arms: list[str] = []
    run_with: dict[str, Any] = {}
    if slices:
        parts = vector_codes.leg_parts(
            org_id, slices, queries, readable=ns_ids, keep=keep, coarse=coarse, after=after
        )
        params.update(parts.params)
        items += parts.items
        run_with = parts.settings
        vector = _arm(
            {
                "kind": str(_VECTOR),
                "ns_id": "ns_id",
                "model": "model",
                "doc_key_hex": "doc_key_hex",
                "content_version": "content_version",
                "chunk": "chunk",
                "code": "score",
            }
        )
        # The codes are scanned, not read by key: their subquery reads with the server's
        # defaults whatever the statement's keyed-read settings say.
        arms.append(f"SELECT {vector} FROM ({parts.scan} SETTINGS {_settings(ch.SHARD_SCAN_READ)})")
    if reads and after is None:
        found = lexical_sql(
            params, ns_ids, reads, idfs, avgdl, lexical, synonyms=synonyms, room=room
        )
        values = {
            "kind": str(_LEXICAL),
            "ns_id": "ns_id",
            "doc_key8": "doc_key8",
            "content_version": "content_version",
            "chunk": "chunk",
            "bm25": "score",
            "group_index": "group_index",
            "hidden": "hidden",
            "hidden_passage": "hidden_passage",
        }
        if synonyms is not None:
            values["named"] = "named"
        arms.append(f"SELECT {_arm(values)} FROM ({found})")
    placed = {
        "kind": str(_PLACED),
        "ns_id": "ns_id",
        "generation": "generation",
        "state": "toString(state)",
        "cell": "cell",
        "org": "org",
        "namespace": "namespace",
    }
    counts = vector_codes.counts_sql(params, scope, ns_ids, shown)
    arms.append(
        f"SELECT {_arm(placed)} FROM placement FINAL "
        "WHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)}"
    )
    counted = {"kind": str(_COUNTED), "ns_id": "ns_id", "readable": "readable", "rows": "rows"}
    arms.append(f"SELECT {_arm(counted)} FROM ({counts})")
    union = " UNION ALL ".join(arms)
    return f"{CANDIDATES} WITH {', '.join(items)} SELECT * FROM ({union})", params, run_with


@dataclass
class ShardAnswer:
    """What one shard's candidate statement returned: its vector candidates, best code
    score first, its lexical candidates, best first, each namespace's `placement` row, and
    the bitmaps' counts of each namespace's (readable, all) code rows."""

    shard: int
    vector: list[Candidate] = field(default_factory=list)
    lexical: list[Hit] = field(default_factory=list)
    placed: dict[int, Placed] = field(default_factory=dict)
    counted: dict[int, tuple[int, int]] = field(default_factory=dict)


def answer(shard: int, org_id: int, rows: Sequence[Mapping[str, Any]]) -> ShardAnswer:
    """The rows of a candidate statement of org `org_id` sent to `shard`, by kind, each in
    the order the statement ranked it."""
    out = ShardAnswer(shard)
    vector = sorted(
        (r for r in rows if int(r["kind"]) == _VECTOR),
        key=lambda r: (
            -int(r["code"]),
            int(r["ns_id"]),
            str(r["doc_key_hex"]),
            int(r["content_version"]),
            int(r["chunk"]),
        ),
    )
    out.vector = [
        Candidate(
            shard,
            int(r["ns_id"]),
            str(r["model"]),
            bytes.fromhex(str(r["doc_key_hex"])),
            int(r["content_version"]),
            int(r["chunk"]),
            int(r["code"]),
        )
        for r in vector
    ]
    lexical = sorted(
        (r for r in rows if int(r["kind"]) == _LEXICAL),
        key=lambda r: (
            -float(r["bm25"]),
            int(r["ns_id"]),
            int(r["doc_key8"]),
            int(r["content_version"]),
            int(r["chunk"]),
            int(r["group_index"]),
        ),
    )
    out.lexical = [
        Hit(
            int(r["ns_id"]),
            int(r["doc_key8"]),
            int(r["content_version"]),
            int(r["chunk"]),
            int(r["group_index"]),
            int(r["hidden"]),
            int(r["hidden_passage"]),
            float(r["bm25"]),
            int(r["named"]),
        )
        for r in lexical
    ]
    for r in rows:
        kind, ns = int(r["kind"]), int(r["ns_id"])
        if kind == _PLACED:
            out.placed[ns] = Placed(
                org_id,
                ns,
                int(r["generation"]),
                str(r["state"]),
                int(r["cell"]),
                str(r["org"]),
                str(r["namespace"]),
            )
        elif kind == _COUNTED:
            out.counted[ns] = (int(r["readable"]), int(r["rows"]))
    return out


def candidate_settings(*, threads: int, min_rows: int, query_id: str) -> dict[str, Any]:
    """The candidate statement's settings: the keyed reads for its postings ranges, its
    threads, the rows below which ClickHouse reads a range on one thread (0: the server's),
    the query log's text cut, and the query id a hedge cancels it by."""
    out: dict[str, Any] = {**ch.SHARD_KEYED_READ, **LOG_TEXT_CUT, "max_threads": threads}
    if min_rows > 0:
        out["merge_tree_min_rows_for_concurrent_read"] = min_rows
    if query_id:
        out["query_id"] = query_id
    return out


async def candidates(
    client: ch.ContentShardClient,
    shard: int,
    org_id: int,
    sql: str,
    params: Mapping[str, Any],
    settings: Mapping[str, Any],
) -> ShardAnswer:
    """Run a statement `candidate_sql` built for org `org_id` on `shard`'s client."""
    rows = await client.query_all(sql, dict(params), settings=dict(settings))
    return answer(shard, org_id, rows)


def _keyed(query_id: str) -> dict[str, Any]:
    """A keyed read's settings, under `query_id` when given."""
    out: dict[str, Any] = dict(ch.SHARD_KEYED_READ)
    if query_id:
        out["query_id"] = query_id
    return out


_KILL = "KILL QUERY{on} WHERE query_id = {{qid:String}} ASYNC"
# NO_ELEMENTS_IN_CONFIG: a server with no Keeper refuses `ON CLUSTER` with it.
_NO_KEEPER: Final = 139
# A server that cannot send a statement across a cluster: it lists no cluster of that name,
# or it has no Keeper for distributed DDL. Either is one server, not a replicated service.
_ONE_SERVER: Final = frozenset({CLUSTER_DOESNT_EXIST, _NO_KEEPER})


async def cancel(client: ch.ContentShardClient, query_id: str) -> None:
    """Ask every replica of the service, the cluster `ch_cluster` names, to stop the
    statement of `query_id`, not waiting for it to stop: a hedge and the statement it raced
    may run on different replicas. A server that cannot (`_ONE_SERVER`), or a `ch_cluster`
    of '', stops it on the server alone, where a statement already ended is done too; any
    other failure raises."""
    cluster = settings.ch_cluster
    params = {"qid": query_id}
    if cluster:
        try:
            await client.execute(_KILL.format(on=f" ON CLUSTER '{cluster}'"), params)
            return
        except Exception as e:
            if error_code(e) not in _ONE_SERVER:
                raise
    try:
        await client.execute(_KILL.format(on=""), params)
    except Exception as e:
        if error_code(e) != NOTHING_TO_KILL_CODE:
            raise


# -- completion ---------------------------------------------------------------------------


def completion_sql(org_id: int, hits: Sequence[Hit]) -> tuple[str, dict[str, Any]]:
    """The `chunk_terms` rows of `hits`, lexical candidates of one shard: by the table's
    key's lead, each candidate's content version, which names one version of one document,
    then by its namespace, chunk and posting key, the first 8 bytes of its document key
    read big-endian. A posting holds no whole document key, so the read takes each
    candidate document's rows, and keeps its chunk's."""
    keys = sorted({(h.ns_id, h.content_version, h.chunk, h.doc_key8) for h in hits})
    term, bound = ch_params.one_of(
        f"(ns_id, content_version, chunk, {DOC_KEY8.format('doc_key')})",
        keys,
        "ck",
        of="Tuple(UInt64, UInt64, UInt32, UInt64)",
    )
    params = {
        **bound,
        "org_id": org_id,
        "versions": sorted({k[1] for k in keys}),
        "ns": sorted({k[0] for k in keys}),
    }
    sql = (
        f"{COMPLETION} SELECT ns_id, hex(doc_key) AS doc_key_hex, content_version, chunk, "
        "terms, tfs, chunk_length FROM chunk_terms "
        "WHERE content_version IN {versions:Array(UInt64)} AND org_id = {org_id:UInt64} "
        f"AND ns_id IN {{ns:Array(UInt64)}} AND ({term}) "
        "LIMIT 1 BY ns_id, doc_key, content_version, chunk"
    )
    return sql, params


async def completion(
    client: ch.ContentShardClient, org_id: int, hits: Sequence[Hit], query_id: str = ""
) -> list[dict[str, Any]]:
    """The `chunk_terms` rows of `hits` (`completion_sql`), by key, under `query_id` when
    given."""
    if not hits:
        return []
    sql, params = completion_sql(org_id, hits)
    return await client.query_all(sql, params, settings=_keyed(query_id))


# -- the page -----------------------------------------------------------------------------


@dataclass(frozen=True)
class PageKey:
    """A candidate the page checks: its chunk version, its chunk's `hidden` flag and
    passage, and whether the page reads its segments (one of the page's, not its margin)."""

    key: ChunkKey
    hidden: bool
    hidden_passage: int
    wanted: bool


@dataclass(frozen=True)
class HeadCheck:
    """What the page's head check applies beyond the access scope: main's label scope (None
    reads every label, for a caller main's gate already narrowed), whether the request
    shows hidden passages, and whether it reads shared documents alone."""

    labels: LabelScope | None = None
    include_hidden: bool = False
    shared_only: bool = False


# The head columns the page reads, each its newest head row's for the version.
_HEAD_COLUMNS = (
    "state",
    "namespace",
    "access_group",
    "source_uri",
    "source_id",
    "title",
    "tags",
    "user_id",
    "hidden_visible",
    "label_set_id",
    "reach_removed",
    "key_no",
    "wrapped_key",
    "access_checked_at",
)
_KEYS = ("org_id", "ns_id", "doc_key", "content_version")
_CANDIDATE_TYPE = "Array(Tuple(UInt64, FixedString(16), UInt64, UInt32, UInt8, UInt64, UInt8))"
# A segment as the page returns it, inside its candidate's row.
_SEGMENT = (
    "tuple(chunk, window_start, window_end, chunk_count, base64Encode(enc), hidden, "
    "toString(hidden_reason), hidden_passage)"
)


def _candidates(params: dict[str, Any], keys: Sequence[PageKey]) -> str:
    params["pc"] = [
        (k.key[0], k.key[1], k.key[2], k.key[3], int(k.hidden), k.hidden_passage, int(k.wanted))
        for k in keys
    ]
    return (
        "c AS (SELECT tupleElement(t, 1) AS ns_id, tupleElement(t, 2) AS doc_key, "
        "tupleElement(t, 3) AS content_version, tupleElement(t, 4) AS chunk, "
        "tupleElement(t, 5) AS hidden, tupleElement(t, 6) AS hidden_passage, "
        f"tupleElement(t, 7) AS wanted FROM (SELECT arrayJoin({{pc:{_CANDIDATE_TYPE}}}) AS t))"
    )


def _segments(params: dict[str, Any], org_id: int, keys: Sequence[PageKey]) -> list[str]:
    """The `WITH` items that read the segments of the candidates of `keys` the page reads
    (`wanted`), by `segments`' key: each document version's segments in one scan (`docs`),
    and for each candidate its own segment and those its window reaches into (`segs`), one
    row a candidate, none for one whose segment is gone."""
    wanted = [k.key for k in keys if k.wanted]
    params["sd"] = sorted({(version, org_id, ns, doc) for ns, doc, version, _ in wanted})
    params["sn"] = sorted({ns for ns, _, _, _ in wanted})
    first = "arrayFirst(x -> tupleElement(x, 1) = w.chunk, d.rows)"
    window = (
        "arrayFilter(x -> tupleElement(x, 1) >= w.chunk AND (tupleElement(x, 1) = w.chunk "
        f"OR tupleElement(x, 2) < tupleElement({first}, 3)), d.rows)"
    )
    return [
        f"docs AS (SELECT ns_id, doc_key, content_version, groupArray({_SEGMENT}) AS rows "
        "FROM (SELECT ns_id, doc_key, content_version, chunk, window_start, window_end, "
        "chunk_count, enc, hidden, hidden_reason, hidden_passage FROM segments "
        "WHERE org_id = {org_id:UInt64} "
        "AND ns_id IN {sn:Array(UInt64)} AND (content_version, org_id, ns_id, doc_key) "
        "IN {sd:Array(Tuple(UInt64, UInt64, UInt64, FixedString(16)))} "
        "LIMIT 1 BY ns_id, doc_key, content_version, chunk) "
        "GROUP BY ns_id, doc_key, content_version)",
        "segs AS (SELECT w.ns_id AS ns_id, w.doc_key AS doc_key, "
        "w.content_version AS content_version, w.chunk AS chunk, "
        f"arraySort(x -> tupleElement(x, 1), {window}) AS segments FROM c AS w "
        "INNER JOIN docs AS d ON d.ns_id = w.ns_id AND d.doc_key = w.doc_key "
        "AND d.content_version = w.content_version "
        "WHERE w.wanted = 1 AND arrayExists(x -> tupleElement(x, 1) = w.chunk, d.rows))",
    ]


def head_terms(
    params: dict[str, Any],
    scope: AccessScope,
    check: HeadCheck,
    *,
    org_id: int,
    shown: Collection[UUID] = (),
    fetch: bool = False,
) -> list[str]:
    """The head check's terms over the newest head rows `h` of a statement, beyond their
    state and their chunks' hidden rule: the group passes the caller's access (fetch-only
    rows count for a `fetch` by address), main's label scope reads the head, no withholding
    term of the request matches it and, for `shared_only`, it is shared. Values bound in
    `params`."""
    terms = [
        group_store.access_sql(
            params,
            scope,
            org_id=org_id,
            groups="SELECT access_group FROM h",
            fetch=fetch,
            shown=shown,
        )
    ]
    if check.labels is not None:
        terms.append(namespaces_sql(check.labels, params, alias="h"))
    withheld = group_store.withheld_sql(params, scope)
    if withheld:
        terms.append(withheld)
    if check.shared_only:
        terms.append("h.user_id = '-'")
    return terms


def page_sql(
    org_id: int,
    keys: Sequence[PageKey],
    scope: AccessScope,
    check: HeadCheck,
    *,
    shown: Collection[UUID] = (),
) -> tuple[str, dict[str, Any]]:
    """The page's head check of `keys`, candidates of one shard, and the segments of those
    it passes that the page reads: each candidate's version's newest head row, read by the
    head's key with the key columns in PREWHERE, passes when its state is `live`, its chunk
    is not hidden or its passage is one the head shows (any, with `include_hidden`), main's
    label scope reads it, its group passes the access term, no withholding term matches it,
    and, for `shared_only`, it is shared. Its namespace is the token's: the scope names no
    other. One row a passing candidate, with its head's columns and its segments (empty for
    the margin's). Each table is read once: the heads in a scalar subquery, which a
    statement runs once where a `WITH` subquery runs at each reference, and the segments by
    the page's keys, whose refused candidates the last join drops."""
    params: dict[str, Any] = {
        "org_id": org_id,
        "ns": sorted({k.key[0] for k in keys}),
        "pk": sorted({(k.key[0], k.key[1], k.key[2]) for k in keys}),
    }
    columns = (*_KEYS, *_HEAD_COLUMNS)
    newest = ", ".join(f"argMax({c}, head_version) AS {c}" for c in _HEAD_COLUMNS)
    read = (
        f"(SELECT groupArray(tuple({', '.join(columns)})) FROM (SELECT {', '.join(_KEYS)}, "
        f"{newest} FROM heads PREWHERE org_id = {{org_id:UInt64}} "
        "AND ns_id IN {ns:Array(UInt64)} AND (ns_id, doc_key, content_version) "
        "IN {pk:Array(Tuple(UInt64, FixedString(16), UInt64))} "
        f"GROUP BY {', '.join(_KEYS)})) AS _heads"
    )
    named = ", ".join(f"tupleElement(t, {i}) AS {c}" for i, c in enumerate(columns, start=1))
    heads = f"h AS (SELECT {named} FROM (SELECT arrayJoin(_heads) AS t))"
    terms = ["h.state = 'live'", *head_terms(params, scope, check, org_id=org_id, shown=shown)]
    if not check.include_hidden:
        terms.append("(c.hidden = 0 OR has(h.hidden_visible, c.hidden_passage))")
    head = ", ".join(f"h.{c} AS {c}" for c in _HEAD_COLUMNS)
    passed = (
        "passed AS (SELECT c.ns_id AS ns_id, c.doc_key AS doc_key, "
        f"c.content_version AS content_version, c.chunk AS chunk, {head} FROM c "
        "INNER JOIN h ON h.ns_id = c.ns_id AND h.doc_key = c.doc_key "
        f"AND h.content_version = c.content_version WHERE {' AND '.join(terms)})"
    )
    items = [read, _candidates(params, keys), heads, passed, *_segments(params, org_id, keys)]
    sql = (
        f"{PAGE} WITH {', '.join(items)} SELECT p.ns_id AS ns_id, hex(p.doc_key) AS doc_key_hex, "
        "p.content_version AS content_version, p.chunk AS chunk, "
        + ", ".join(f"p.{c} AS {c}" for c in _HEAD_COLUMNS if c != "wrapped_key")
        + ", hex(p.wrapped_key) AS wrapped_key, g.segments AS segments FROM passed AS p "
        "LEFT JOIN segs AS g ON g.ns_id = p.ns_id AND g.doc_key = p.doc_key "
        "AND g.content_version = p.content_version AND g.chunk = p.chunk"
    )
    return sql, params


def segments_sql(org_id: int, keys: Sequence[PageKey]) -> tuple[str, dict[str, Any]]:
    """The segments of `keys`, candidates of one shard the page's head check passed, and
    those their windows reach into: one row a candidate, by `segments`' key."""
    params: dict[str, Any] = {"org_id": org_id}
    items = [_candidates(params, keys), *_segments(params, org_id, keys)]
    sql = (
        f"{SEGMENTS} WITH {', '.join(items)} SELECT ns_id, hex(doc_key) AS doc_key_hex, "
        "content_version, chunk, segments FROM segs"
    )
    return sql, params


async def page(
    client: ch.ContentShardClient, sql: str, params: Mapping[str, Any], query_id: str = ""
) -> list[dict[str, Any]]:
    """Run a statement `page_sql` or `segments_sql` built, by key, under `query_id` when
    given."""
    return await client.query_all(sql, dict(params), settings=_keyed(query_id))


__all__ = [
    "CANDIDATES",
    "COMPLETION",
    "PAGE",
    "SEGMENTS",
    "HeadCheck",
    "PageKey",
    "ShardAnswer",
    "answer",
    "cancel",
    "candidate_settings",
    "candidate_sql",
    "candidates",
    "completion",
    "completion_sql",
    "head_terms",
    "lexical_sql",
    "page",
    "page_sql",
    "segments_sql",
]
