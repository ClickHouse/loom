"""The statements of a content search on its shards
(docs/architecture/content-shards.md#a-content-search): each shard's one candidate
statement, the completion of the lexical candidates from `chunk_terms`, and the final page's
head check with its segments. Each runs on the shard's search service through the shard's
client (`ch.ContentShardClient`), which sends it as a decision under sequential consistency,
and starts with its marker.

The candidate statement holds both legs over every slice of the scope on its shard: the
vector leg's code scan (`vector_codes.leg_parts`) and the lexical leg's postings reads, each
filtered while it scans by the caller's bitmaps, which the statement computes once, with
each namespace's `placement` row and the bitmaps' counts of its rows. An unfiltered one
reads no table by key but its postings ranges and the small keyed reads of the bitmaps and
`placement`: the statement sends `ch.SHARD_KEYED_READ` for them, and its code scan's
subquery sets the server's defaults again in its own `SETTINGS` (`ch.SHARD_SCAN_READ`), so
the scan reads long ranges in few requests. Completion, the head check and the segments are
reads by key and send `ch.SHARD_KEYED_READ`. The candidate statement carries the query's
words and vector, so it runs with `LOG_TEXT_CUT`.

With the glossary leg's names (docs/architecture/content-shards.md#the-glossary-leg), the
lexical leg counts each name's occurrences as the term's words and returns at most `room`
passages the names alone found, beside its best `keep` others.

A filtered search first narrows each shard
(docs/architecture/content-shards.md#filters-and-orders): `kept_sql` finds the documents
that pass through the heads' key and skip indexes, a scan with `ch.SHARD_SCAN_READ` that
fails past `FILTER_SCAN_ROWS` rows. When it finds at most `FILTER_EXACT_KEYS`, `exact_sql`
checks their heads by key, and the candidate statement reads their chunks by key: their
vectors (`vector_codes.exact_parts`), their `chunk_terms` rows (`_exact_rows`) and their
segments. Otherwise `sampled_sql` reads a window of each namespace's heads in key order, and
each leg reads its plan widened by the share that passed. When the scan found every passing
document, at most `FILTER_SCAN_KEYS`, each scan of the plan keeps their keys alone before
its limit (`_bind_passing`); when it found more, or was refused, each leg reads the heads of
the documents it found by key and keeps those that pass (`_passed_codes`, `_passed_chunks`,
which read the lexical rows' keys from `segments`).
"""

from __future__ import annotations

import heapq
import itertools
import math
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from server.core import bm25, ch, ch_params
from server.core.ch_errors import NOTHING_TO_KILL_CODE, TOO_MANY_ROWS_CODE, error_code
from server.core.content_placement import Placed
from server.core.datetimes import to_naive_utc
from server.core.label_scope import LabelScope, namespaces_sql
from server.core.schema.preflight import CLUSTER_DOESNT_EXIST
from server.core.tag_sql import TagFilter, tag_where
from server.insights.domain.analysis import LOG_TEXT_CUT
from server.knowledge.domain import content_glossary
from server.knowledge.domain.access_groups import PRINCIPAL_NAMESPACE, AccessScope
from server.knowledge.domain.content_glossary import Synonyms
from server.knowledge.domain.content_postings import Hit, PairRead, TermRead, doc_key8
from server.knowledge.domain.content_search import ChunkKey
from server.knowledge.domain.date_range import DateRange
from server.knowledge.domain.vector_lists import Candidate, Rescored, Slice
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
_VECTOR, _LEXICAL, _PLACED, _COUNTED, _SCORED = 0, 1, 2, 3, 4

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


# A read cut at a level, as `_runs` orders a term's: its level, its key and its namespace.
_Cut = tuple[int, int, int]


def _runs(cut: Mapping[int, list[_Cut]], ranges: int) -> list[tuple[int, list[_Cut]]]:
    """The reads cut at a level of each term (`cut`) as runs of one term, a range each, in
    (term, level, key) order: a run a term to start, then the run whose reads would read the
    most levels past their own cut-off is split where its two parts read the fewest, until
    there are `ranges` runs or each holds one read. A query of more cut terms than `ranges`
    keeps a run a term."""
    done: list[tuple[int, list[_Cut]]] = []
    split: list[tuple[float, int, list[_Cut]]] = []

    def add(term: int, run: list[_Cut]) -> None:
        if len(run) == 1:
            done.append((term, run))
        else:
            heapq.heappush(split, (-_past(run), term, run))

    for term, found in sorted(cut.items()):
        add(term, sorted(found))
    while split and len(done) + len(split) < ranges:
        _, term, run = heapq.heappop(split)
        i = _split_at(run)
        add(term, run[:i])
        add(term, run[i:])
    return sorted(done + [(term, run) for _, term, run in split])


def _end(read: _Cut) -> float:
    """Where a cut read ends, in levels: its level and the share of the level below its key,
    since posting keys are uniform hashes. Reads cut in one level end apart too."""
    level, key, _ = read
    return level + key / 2**64


def _past(run: Sequence[_Cut]) -> float:
    """The levels the reads of `run` read past their own cut-off when it reads to its last."""
    last = _end(run[-1])
    return sum(last - _end(read) for read in run)


def _split_at(run: Sequence[_Cut]) -> int:
    """Where `run` splits so that its two parts read the fewest levels past their own."""
    levels = [_end(read) for read in run]
    sums = list(itertools.accumulate(levels, initial=0.0))

    def past(a: int, b: int) -> float:
        return (b - a) * levels[b - 1] - (sums[b] - sums[a])

    return min(range(1, len(run)), key=lambda i: past(0, i) + past(i, len(run)))


_OR = " OR "


def _group_range(g: int) -> str:
    """The condition of the words read whole in the `g`th set of namespaces."""
    return f"(term IN _wt[{g}] AND ns_id IN _wn[{g}])"


def _run_range(j: int, shared: bool) -> str:
    """The condition of the `j`th run of cut reads, which reads each namespace to its own
    cut-off when several share it."""
    own = ""
    if shared:
        own = (
            f" AND (level, doc_key8) < (transform(ns_id, _un[{j}], _ul[{j}], toUInt16(0)), "
            f"transform(ns_id, _un[{j}], _uk[{j}], toUInt64(0)))"
        )
    return (
        f"(term = _ut[{j}] AND ns_id IN _un[{j}] AND (level < _ul[{j}][-1] "
        f"OR level = _ul[{j}][-1] AND doc_key8 < _uk[{j}][-1]){own})"
    )


# -- a search's filters --------------------------------------------------------------------

KEPT: Final = "/* content:search_kept */"
EXACT: Final = "/* content:search_exact */"
SAMPLED: Final = "/* content:search_sampled */"

# A shard scores a filtered search's passing documents exactly, each chunk of them read by
# key, when its filter's scan finds at most this many
# (docs/architecture/content-shards.md#filters-and-orders). Sized by the narrowing's cost
# beside the embeds, inside the search's 600 ms budget: on a test server of 4 cores over
# 10^6 heads, the scan and the head check took 36 ms for 30 documents, 158 ms for 300 and
# 427 ms for 1,000, each document a granule of heads read twice. At 256 documents the exact
# candidate statement then took a median of 140 ms over 70,403 rows.
FILTER_EXACT_KEYS: Final = 256  # not a setting: sized by the measured narrowing
# The head rows the filter's scan reads at most, through the heads' key and skip indexes:
# each passing document's granule of 256 rows, since the key orders documents by a hash, and
# the granules a bloom filter passes in error, measured over 10^6 heads at 0.11% of the
# scope's granules for each value the filter names. Past it, the shard samples the share
# that passes and reads the widened plan instead.
FILTER_SCAN_ROWS: Final = 262_144  # not a setting: bounds the read, not the answer
# The passing documents whose keys each scan of a search's plan keeps alone, a granule of
# heads each in the filter's scan; a scan that finds one more keeps a sample instead.
FILTER_SCAN_KEYS: Final = FILTER_SCAN_ROWS // 256
# The documents of each namespace a shard judges, the first in key order, a hash of the
# address, so a uniform sample, to measure the share a broad filter passes.
FILTER_SAMPLE: Final = 1_024  # not a setting: the sample's size


@dataclass(frozen=True)
class SearchFilter:
    """knowledge.search's filters on a passage's document, each over its newest head as
    main applies it to a chunk's row (`search._uncarried_filters`, `_carried_filters`).
    `dated` reads `dated_at`, or the creation time of a document of one of `created_kinds`
    that records one; `created` leaves out a document that records no creation. A filter
    with no term is false: it keeps every document."""

    tags: TagFilter | None = None
    prefixes: tuple[str, ...] = ()
    sessions: tuple[str, ...] = ()
    classes: tuple[str, ...] = ()
    formats: tuple[str, ...] = ()
    written_since: datetime | None = None
    dated: DateRange | None = None
    created: DateRange | None = None
    created_kinds: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(filter_terms({}, self))


def filter_terms(params: dict[str, Any], kept: SearchFilter, alias: str = "h") -> list[str]:
    """The terms over the head rows `alias` that pass `kept`, values bound in `params`. A
    plain column is compared as it is stored, so its skip index serves the term."""
    terms: list[str] = []
    if kept.tags is not None:
        terms.append(tag_where(kept.tags, params, column=f"{alias}.tags"))
    prefixes = [p for p in kept.prefixes if p]
    if prefixes:
        params["f_prefixes"] = prefixes
        terms.append(
            f"arrayExists(p -> startsWith({alias}.source_uri, p), {{f_prefixes:Array(String)}})"
        )
    for name, column, values in (
        ("f_sessions", "session_id", kept.sessions),
        ("f_classes", "source_class", kept.classes),
        ("f_formats", "format", kept.formats),
    ):
        if values:
            params[name] = list(values)
            terms.append(f"{alias}.{column} IN {{{name}:Array(String)}}")
    if kept.written_since is not None:
        params["f_written"] = to_naive_utc(kept.written_since).replace(microsecond=0)
        terms.append(f"{alias}.ingested_at >= {{f_written:DateTime}}")
    created = f"{alias}.created_at"
    dated = f"{alias}.dated_at"
    if kept.created_kinds and kept.dated is not None:
        params["f_created_kinds"] = list(kept.created_kinds)
        dated = (
            f"if({alias}.source_kind IN {{f_created_kinds:Array(String)}} "
            f"AND {created} IS NOT NULL, assumeNotNull({created}), {alias}.dated_at)"
        )
        if kept.dated.since is not None:
            # As main's: a document of these kinds changed last no earlier than its
            # creation, so its date passes the lower bound too.
            terms += _window_terms(
                params, "f_changed", f"{alias}.dated_at", DateRange(kept.dated.since)
            )
    if kept.dated is not None:
        terms += _window_terms(params, "f_dated", dated, kept.dated)
    if kept.created is not None:
        terms.append(f"{created} IS NOT NULL")
        terms += _window_terms(params, "f_created", created, kept.created)
    return terms


def _window_terms(params: dict[str, Any], name: str, column: str, window: DateRange) -> list[str]:
    """The terms that keep `column` inside `window`, both bounds inclusive."""
    terms = []
    if window.since is not None:
        params[f"{name}_since"] = window.since
        terms.append(f"{column} >= {{{name}_since:DateTime}}")
    if window.until is not None:
        params[f"{name}_until"] = window.until
        terms.append(f"{column} <= {{{name}_until:DateTime}}")
    return terms


# A document's newest head row's order, the columns named by their table: an alias of the
# same name would stand for the column inside the other aggregates.
_NEWEST = "(heads.content_version, heads.head_version)"
# The columns of a document's newest landed head a filter judges it by.
_FILTER_COLUMNS: Final = (
    "state",
    "tags",
    "source_uri",
    "session_id",
    "source_class",
    "format",
    "ingested_at",
    "dated_at",
    "created_at",
    "source_kind",
)


def _newest_of(columns: Sequence[str]) -> str:
    return ", ".join(f"argMax({c}, {_NEWEST}) AS {c}" for c in columns)


def kept_sql(
    org_id: int,
    ns_ids: Sequence[int],
    filters: SearchFilter,
    *,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """The filter's scan on one shard: the first `FILTER_SCAN_KEYS` + 1 documents of
    `ns_ids` (of a namespace spread over shards, those the shard owns) with a live head row
    that passes `filters`, found through the heads' key and skip indexes. It takes no term
    of the caller's access, and it is a statement of its own, so the row bound of
    `kept_settings` counts its scan alone."""
    params: dict[str, Any] = {"org_id": org_id, "ns": list(ns_ids)}
    params["k_limit"] = FILTER_SCAN_KEYS + 1
    mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
    rows = ["heads.state = 'live'", *filter_terms(params, filters, alias="heads")]
    sql = (
        f"{KEPT} SELECT DISTINCT ns_id, hex(doc_key) AS doc_key_hex FROM heads "
        f"PREWHERE org_id = {{org_id:UInt64}} AND ns_id IN {{ns:Array(UInt64)}}{mine} "
        f"WHERE {' AND '.join(rows)} LIMIT {{k_limit:UInt32}}"
    )
    return sql, params


def kept_settings(query_id: str = "") -> dict[str, Any]:
    """The settings of `kept_sql`: a scan's, failing (TOO_MANY_ROWS) before it reads when
    the indexes leave more than `FILTER_SCAN_ROWS` rows to read."""
    out: dict[str, Any] = {**ch.SHARD_SCAN_READ, "max_rows_to_read": FILTER_SCAN_ROWS}
    out["read_overflow_mode"] = "throw"
    if query_id:
        out["query_id"] = query_id
    return out


def exact_sql(
    org_id: int,
    keys: Sequence[tuple[int, bytes]],
    scope: AccessScope,
    check: HeadCheck,
    *,
    shown: Collection[UUID] = (),
) -> tuple[str, dict[str, Any]]:
    """Of the documents `keys` (ns_id, doc_key) the filter's scan found on one shard, those
    whose newest landed head is live and passes the page's head check, filters included,
    each with its version. The legs then score these alone, so no chunk the page would
    refuse takes a candidate's place. The heads are read by key once, into a scalar, which
    a statement runs once where a `WITH` subquery runs at each reference."""
    term, bound = ch_params.one_of(
        "(ns_id, doc_key)", sorted(keys), "xd", of="Tuple(UInt64, FixedString(16))"
    )
    params: dict[str, Any] = {"org_id": org_id, "ns": sorted({ns for ns, _ in keys}), **bound}
    columns = (*_KEYS, *_HEAD_COLUMNS)
    read = (
        f"(SELECT groupArray(tuple({', '.join(columns)})) FROM (SELECT org_id, ns_id, doc_key, "
        f"argMax(content_version, {_NEWEST}) AS content_version, {_newest_of(_HEAD_COLUMNS)} "
        "FROM heads PREWHERE org_id = {org_id:UInt64} AND ns_id IN {ns:Array(UInt64)} "
        f"AND ({term}) WHERE heads.state != 'withdrawn' GROUP BY org_id, ns_id, doc_key)) "
        "AS _heads"
    )
    named = ", ".join(f"tupleElement(t, {i}) AS {c}" for i, c in enumerate(columns, start=1))
    terms = ["h.state = 'live'", *head_terms(params, scope, check, org_id=org_id, shown=shown)]
    sql = (
        f"{EXACT} WITH {read}, h AS (SELECT {named} FROM (SELECT arrayJoin(_heads) AS t)) "
        f"SELECT ns_id, hex(doc_key) AS doc_key_hex, content_version FROM h "
        f"WHERE {' AND '.join(terms)}"
    )
    return sql, params


def sampled_sql(
    org_id: int,
    ns_ids: Sequence[int],
    filters: SearchFilter,
    *,
    owned: Mapping[int, tuple[int, int]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Of the first `FILTER_SAMPLE` documents of each namespace of `ns_ids` on one shard in
    key order (of one spread over shards, of those the shard owns), how many have a live
    newest landed head (`sampled`) and how many of those pass `filters` (`passing`), a row
    a namespace. Each namespace's window is a read of its own, grouped in key order
    (`_sample_settings`), so it stops once its window is read."""
    params: dict[str, Any] = {"org_id": org_id, "k_sample": FILTER_SAMPLE}
    mine = vector_codes.owned_term(params, owned or {}, DOC_KEY8.format("doc_key"))
    newest = f"argMax(tuple({', '.join(_FILTER_COLUMNS)}), {_NEWEST}) AS t"
    windows = []
    for i, ns in enumerate(ns_ids):
        params[f"k_ns{i}"] = ns
        windows.append(
            f"(SELECT ns_id, {newest} FROM heads PREWHERE org_id = {{org_id:UInt64}} "
            f"AND ns_id = {{k_ns{i}:UInt64}}{mine} WHERE heads.state != 'withdrawn' "
            "GROUP BY org_id, ns_id, doc_key ORDER BY org_id, ns_id, doc_key "
            "LIMIT {k_sample:UInt32})"
        )
    named = ", ".join(f"t.{i} AS {c}" for i, c in enumerate(_FILTER_COLUMNS, start=1))
    passing = " AND ".join(["h.state = 'live'", *filter_terms(params, filters)])
    sql = (
        f"{SAMPLED} SELECT ns_id, countIf(h.state = 'live') AS sampled, "
        f"countIf({passing}) AS passing FROM (SELECT ns_id, {named} "
        f"FROM ({' UNION ALL '.join(windows)})) AS h GROUP BY ns_id"
    )
    return sql, params


def _sample_settings(query_id: str) -> dict[str, Any]:
    """The settings of `sampled_sql`: a keyed read's, each window grouped in key order and
    read in blocks of a sample, so it stops a block or so past its window."""
    return {
        **_keyed(query_id),
        "optimize_aggregation_in_order": 1,
        "max_block_size": FILTER_SAMPLE,
        "read_in_order_use_buffering": 0,
    }


@dataclass(frozen=True)
class Narrowed:
    """How one shard's candidate statement takes a search's `filters`: with `exact`, the
    (ns_id, doc_key, content_version) of each document that passes there, at most
    `FILTER_EXACT_KEYS`, whose chunks both legs score by key; with none, each namespace's
    share of a sample that passes (`shares`), by which its plan widens. With `passing`,
    the (ns_id, doc_key) of each document with a live head row that passes, at most
    `FILTER_SCAN_KEYS`, which each scan of the plan keeps alone; with none either, whether
    the filter's scan was refused (`unscanned`) rather than finding too many documents."""

    filters: SearchFilter
    exact: tuple[tuple[int, bytes, int], ...] | None = None
    passing: tuple[tuple[int, bytes], ...] | None = None
    shares: Mapping[int, float] = field(default_factory=dict)
    unscanned: bool = False

    @property
    def sampled(self) -> bool:
        """Whether each leg keeps a sample of the documents that pass: those of the rows
        its widened plan ranks first, not every one of the rows it reads."""
        return self.exact is None and self.passing is None

    @property
    def widen(self) -> int:
        """How many times over each leg of the shard reads its plan's best: by the smallest
        share of its namespaces, at most `knowledge_content_lexical_widen_max` times."""
        share = min(self.shares.values(), default=1.0)
        most = int(settings.knowledge_content_lexical_widen_max)
        return min(math.ceil(1 / share), most)


async def narrowed(
    client: ch.ContentShardClient,
    org_id: int,
    ns_ids: Sequence[int],
    scope: AccessScope,
    check: HeadCheck,
    *,
    owned: Mapping[int, tuple[int, int]] | None = None,
    shown: Collection[UUID] = (),
    query_id: str = "",
) -> Narrowed:
    """How one shard's candidate statement takes the filters of `check`. When the filter's
    scan (`kept_sql`) finds at most `FILTER_EXACT_KEYS` documents, those of them that pass
    the head check are exact (`exact_sql`). When it finds more, each namespace's share of
    the sample `sampled_sql` reads that passes, at least one document of it, and the
    documents it found are `passing` when they are at most `FILTER_SCAN_KEYS`; it is
    `unscanned` when its indexes leave more than `FILTER_SCAN_ROWS` rows to read. The path
    is chosen on the filter's documents, readable or not, as a term's statistics are
    counted."""
    filters = check.filters
    if not filters:
        raise ValueError("only a filtered search is narrowed")
    sql, params = kept_sql(org_id, ns_ids, filters, owned=owned)
    try:
        found = await client.query_all(sql, params, settings=kept_settings(query_id))
    except Exception as e:
        if error_code(e) != TOO_MANY_ROWS_CODE:
            raise
        found = None
    keys = [(int(r["ns_id"]), bytes.fromhex(str(r["doc_key_hex"]))) for r in found or ()]
    # Whether the scan found every document that passes, short of its limit.
    every = found is not None and len(keys) <= FILTER_SCAN_KEYS
    if every and len(keys) <= FILTER_EXACT_KEYS:
        rows = []
        if keys:
            sql, params = exact_sql(org_id, keys, scope, check, shown=shown)
            rows = await client.query_all(sql, params, settings=_keyed(query_id))
        exact = tuple(
            (int(r["ns_id"]), bytes.fromhex(str(r["doc_key_hex"])), int(r["content_version"]))
            for r in rows
        )
        return Narrowed(filters, exact=exact)
    sql, params = sampled_sql(org_id, ns_ids, filters, owned=owned)
    sample = await client.query_all(sql, params, settings=_sample_settings(query_id))
    shares = {
        int(r["ns_id"]): max(int(r["passing"]), 1) / max(int(r["sampled"]), 1) for r in sample
    }
    passing = tuple(keys) if every else None
    return Narrowed(filters, passing=passing, shares=shares, unscanned=found is None)


def _passing(params: dict[str, Any], name: str, keys: str, filters: SearchFilter) -> str:
    """The `WITH` item `name`: the (ns_id, doc_key) of each document `keys` selects by key
    whose newest landed head is live and passes `filters`."""
    terms = ["h.state = 'live'", *filter_terms(params, filters)]
    return (
        f"{name} AS (SELECT ns_id, doc_key FROM (SELECT ns_id, doc_key, "
        f"{_newest_of(_FILTER_COLUMNS)} FROM heads PREWHERE org_id = {{org_id:UInt64}} "
        f"AND (ns_id, doc_key) IN ({keys}) WHERE heads.state != 'withdrawn' "
        f"GROUP BY ns_id, doc_key) AS h WHERE {' AND '.join(terms)})"
    )


@dataclass(frozen=True)
class _Exact:
    """A filter's exact documents as a candidate statement binds them (`_bind_exact`): the
    term that holds for their (ns_id, doc_key, content_version) and the one that holds for
    their (ns_id, doc_key8); their versions are `xk_versions`."""

    keys: str
    keys8: str


@dataclass(frozen=True)
class _Passing:
    """A filter's passing documents as a candidate statement binds them (`_bind_passing`):
    the term that holds for their (ns_id, doc_key), which the code scan keeps, and the one
    that holds for their (ns_id, doc_key8), which the postings and pair reads keep."""

    keys: str
    keys8: str


def _bind_passing(params: dict[str, Any], keys: Collection[tuple[int, bytes]]) -> _Passing:
    term, bound = ch_params.one_of(
        "(ns_id, doc_key)", sorted(keys), "xp", of="Tuple(UInt64, FixedString(16))"
    )
    term8, bound8 = ch_params.one_of(
        "(ns_id, doc_key8)",
        sorted({(ns, doc_key8(doc)) for ns, doc in keys}),
        "xp8",
        of="Tuple(UInt64, UInt64)",
    )
    params.update(bound, **bound8)
    return _Passing(term, term8)


def _bind_exact(params: dict[str, Any], keys: Collection[tuple[int, bytes, int]]) -> _Exact:
    term, bound = ch_params.one_of(
        "(ns_id, doc_key, content_version)",
        sorted(keys),
        "xk",
        of="Tuple(UInt64, FixedString(16), UInt64)",
    )
    term8, bound8 = ch_params.one_of(
        "(ns_id, doc_key8)",
        sorted({(ns, doc_key8(doc)) for ns, doc, _ in keys}),
        "xk8",
        of="Tuple(UInt64, UInt64)",
    )
    params.update(bound, **bound8, xk_versions=sorted({cv for _, _, cv in keys}))
    return _Exact(term, term8)


# A term's id as `chunk_terms` holds it: the low 32 bits of the posting's.
_LOW_BITS: Final = 0xFFFFFFFF


def _exact_rows(params: dict[str, Any], exact: _Exact, terms: Sequence[int]) -> str:
    """The rows of `terms` in the chunks of a filter's `exact` documents, in the columns
    every read of the lexical leg returns: each chunk's `chunk_terms` row read by key, its
    terms matched by the low 32 bits of their ids, with its `hidden` flag and passage from
    its segment. The documents passed the caller's access on their heads, so no bitmap is
    read and the group index is 0."""
    params.update(x_exact_low=[t & _LOW_BITS for t in terms], x_exact_full=list(terms))
    by_key = (
        "content_version IN {xk_versions:Array(UInt64)} AND org_id = {org_id:UInt64} "
        f"AND {exact.keys}"
    )
    one = "LIMIT 1 BY ns_id, doc_key, content_version, chunk"
    chunks = (
        "SELECT ns_id, doc_key, content_version, chunk, chunk_length, low, tf FROM "
        "(SELECT ns_id, doc_key, content_version, chunk, terms, tfs, chunk_length "
        f"FROM chunk_terms WHERE {by_key} {one}) ARRAY JOIN terms AS low, tfs AS tf "
        "WHERE has({x_exact_low:Array(UInt32)}, low)"
    )
    marks = (
        "SELECT ns_id, doc_key, content_version, chunk, hidden, hidden_passage FROM segments "
        f"WHERE {by_key} {one}"
    )
    return (
        f"SELECT c.ns_id AS ns_id, {DOC_KEY8.format('c.doc_key')} AS doc_key8, "
        "c.content_version AS content_version, c.chunk AS chunk, toUInt32(0) AS group_index, "
        "s.hidden AS hidden, s.hidden_passage AS hidden_passage, "
        "transform(c.low, {x_exact_low:Array(UInt32)}, {x_exact_full:Array(UInt64)}, "
        "toUInt64(0)) AS term, c.tf AS term_count, c.chunk_length AS chunk_length "
        f"FROM ({chunks}) AS c INNER JOIN ({marks}) AS s ON s.ns_id = c.ns_id "
        "AND s.doc_key = c.doc_key AND s.content_version = c.content_version "
        "AND s.chunk = c.chunk"
    )


# The columns every read of the lexical leg returns.
_READ_COLUMNS = (
    "ns_id, doc_key8, content_version, chunk, group_index, hidden, hidden_passage, "
    "term, term_count, chunk_length"
)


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
    owned: Mapping[int, tuple[int, int]] | None = None,
    pair_reads: Sequence[PairRead] = (),
    rarer_idfs: Mapping[int, float] | None = None,
    n: int = 0,
    pair_chunks: Mapping[int, int] | None = None,
    exact: _Exact | None = None,
    keys8: str = "",
) -> str:
    """The lexical leg over `ns_ids` of one shard: its best `keep` chunk versions a group
    index by BM25, of the rows the planner's `reads` find in `postings` and its
    `pair_reads` in `pair_postings` (`_pair_rows`) that the caller's bitmaps (`_r<i>`, in
    `ns_ids` order) read, in the key ranges the shard owns (`owned`). A chunk under two
    group indexes after a permission change is two rows with one score. With the glossary
    leg's `synonyms`, the best `room` the names alone found come apart (`_glossary_sql`).

    With `keys8`, a term over (ns_id, doc_key8), each postings and pair read keeps the rows
    it holds for before its limit. With a filter's `exact` documents, the leg reads their
    `chunk_terms` rows by key for every word of `idfs`, with no cut (`_exact_rows`), in
    place of the postings. How the reads become ranges:
    docs/architecture/content-shards.md#the-lexical-leg. Values bound in `params`."""
    on_shard = set(ns_ids)
    shard_reads = [r for r in reads if r.ns_id in on_shard]
    # A word that reads no postings here scores nothing, but for the words a definition's
    # names add their occurrences to.
    scored = {r.term for r in shard_reads} | set(synonyms.words if synonyms else ())
    if exact is not None:
        scored = set(idfs) | set(synonyms.words if synonyms else ())
    params.update(
        x_terms=[t for t in idfs if t in scored],
        x_idfs=[float(v) for t, v in idfs.items() if t in scored],
        x_avgdl=float(avgdl) or 1.0,
        x_keep=keep,
    )
    mine = vector_codes.owned_term(params, owned or {}, "doc_key8")
    if keys8:
        mine += f" AND {keys8}"
    if exact is not None:
        union = f"({_exact_rows(params, exact, sorted(scored))})"
    else:
        union = _postings_rows(params, ns_ids, shard_reads, mine)
    idf = "transform(term, {x_terms:Array(UInt64)}, {x_idfs:Array(Float64)}, toFloat64(0))"
    paired = [r for r in pair_reads if r.ns_id in on_shard]
    if paired:
        # Each row carries its IDF, and whether it is a pair's.
        rows = _pair_rows(
            params,
            ns_ids,
            paired,
            rarer_idfs=rarer_idfs or {},
            n=n,
            pair_chunks=pair_chunks or {},
            owned=owned or {},
            keys8=keys8,
        )
        union = f"(SELECT *, {idf} AS idf, 0 AS pair FROM ({union})) UNION ALL ({rows})"
        idf = "idf"
    if synonyms is not None:
        terms = scored if exact is not None else {r.term for r in shard_reads}
        return _glossary_sql(params, union, terms, synonyms, room, {r.term for r in paired})
    score = bm25.bm25_term_sql("term_count", idf, dl="chunk_length", avgdl="{x_avgdl:Float64}")
    return (
        "SELECT ns_id, doc_key8, content_version, chunk, group_index, "
        f"any(hidden) AS hidden, any(hidden_passage) AS hidden_passage, sum({score}) AS score "
        f"FROM ({union}) "
        "GROUP BY ns_id, doc_key8, content_version, chunk, group_index "
        "ORDER BY score DESC, ns_id, doc_key8, content_version, chunk, group_index "
        "LIMIT {x_keep:UInt32}"
    )


def _postings_rows(
    params: dict[str, Any], ns_ids: Sequence[int], shard_reads: Sequence[TermRead], mine: str
) -> str:
    """The postings rows the planner's reads of one shard find that the caller reads, of
    the documents the term `mine` keeps: each term read whole, to its cut, or to its limit."""
    where = f"org_id = {{org_id:UInt64}} AND {vector_codes.readable_term(ns_ids)}{mine}"
    whole: dict[int, list[int]] = {}
    cut: dict[int, list[_Cut]] = {}
    limited: dict[tuple[int, int], int] = {}
    for r in shard_reads:
        if r.limit is not None:
            limited[r.ns_id, r.term] = r.limit
        elif r.level is None:
            whole.setdefault(r.term, []).append(r.ns_id)
        else:
            cut.setdefault(r.term, []).append((r.level, r.key, r.ns_id))
    # The words read whole in the same namespaces are one condition, so the statement grows
    # with the sets of namespaces, a few, not with the words.
    groups: dict[tuple[int, ...], list[int]] = {}
    for term, namespaces in sorted(whole.items()):
        groups.setdefault(tuple(sorted(namespaces)), []).append(term)
    params.update(x_whole_terms=list(groups.values()), x_whole_ns=[list(g) for g in groups])
    ranges = [_group_range(g) for g in range(1, len(groups) + 1)]
    # The server's planning time grows with the ranges: past the setting, cut reads share.
    runs = _runs(cut, settings.knowledge_content_lexical_cut_ranges)
    params.update(
        x_run_term=[term for term, _ in runs],
        x_run_ns=[[ns for _, _, ns in run] for _, run in runs],
        x_run_level=[[lv for lv, _, _ in run] for _, run in runs],
        x_run_key=[[key for _, key, _ in run] for _, run in runs],
    )
    ranges += [_run_range(j, len(run) > 1) for j, (_, run) in enumerate(runs, 1)]
    read = [
        "WITH {x_whole_terms:Array(Array(UInt64))} AS _wt, "
        "{x_whole_ns:Array(Array(UInt64))} AS _wn, "
        "{x_run_term:Array(UInt64)} AS _ut, {x_run_ns:Array(Array(UInt64))} AS _un, "
        "{x_run_level:Array(Array(UInt16))} AS _ul, {x_run_key:Array(Array(UInt64))} AS _uk "
        f"SELECT {_READ_COLUMNS} FROM postings "
        f"WHERE {where} AND ({_OR.join(ranges) or '0'})"
    ]
    if limited:
        # One branch for them all, its bitmap check over their namespaces alone: a check
        # over every namespace of the shard takes much of the server's parse limits.
        params.update(x_limited=sorted(limited), x_limit=max(limited.values()))
        readable = vector_codes.readable_term(ns_ids, {ns for ns, _ in limited})
        read.append(
            f"SELECT {_READ_COLUMNS} FROM postings WHERE org_id = {{org_id:UInt64}} "
            f"AND {readable}{mine} AND (ns_id, term) IN {{x_limited:Array(Tuple(UInt64, UInt64))}} "
            "ORDER BY level, doc_key8 LIMIT {x_limit:UInt32} BY ns_id, term"
        )
    return " UNION ALL ".join(f"({q})" for q in read)


# A pair read reads `pair_postings` in (level, key) order a granule at a time
# (`019_pair_postings.sql`), so it stops a few granules past its limit in each part, the
# blocks in flight when it is reached, where one scan of several keys reads each pair's list
# to its end.
_PAIR_READ = "max_block_size = 256, read_in_order_use_buffering = 0"


def _pair_rows(
    params: dict[str, Any],
    ns_ids: Sequence[int],
    reads: Sequence[PairRead],
    *,
    rarer_idfs: Mapping[int, float],
    n: int,
    pair_chunks: Mapping[int, int],
    owned: Mapping[int, tuple[int, int]],
    keys8: str = "",
) -> str:
    """The rows the pair `reads` of one shard find that the caller reads, each with its
    pair's IDF and marked as a pair's. Each read is its own scan of one (namespace, pair)
    to its limit, in the key range the shard owns (`owned`). The IDF comes from the rows
    the shard read of the pair, the scope's `n` and the pair's `pair_chunks`, bounded by
    the rarer word's (`rarer_idfs`) (docs/architecture/content-shards.md#the-lexical-leg).
    With `keys8`, a term over a filter's documents' (ns_id, doc_key8), each scan reads
    theirs alone before its limit; those rows count no pair's frequency, so the IDF is the
    rarer word's bound. Values bound in `params`."""
    at = {ns: i for i, ns in enumerate(ns_ids)}
    terms = sorted({r.term for r in reads})
    params.update(
        x_pair_terms=terms,
        x_pair_limits=[r.limit for r in reads],
        x_pair_ns=sorted({r.ns_id for r in reads}),
        x_rarer_terms=list(rarer_idfs),
        x_rarer_idfs=[float(v) for v in rarer_idfs.values()],
        x_n=n,
        x_pair_chunks=[pair_chunks.get(t, 0) for t in terms],
        r_wide=PRINCIPAL_NAMESPACE,
    )
    scans = []
    for j, r in enumerate(reads, 1):
        i, k = at[r.ns_id], terms.index(r.term) + 1
        # The keys the shard owns of a namespace spread over shards, in the scan's bounds,
        # so its limit counts them alone and the key index skips the rest of each level.
        mine = ""
        if r.ns_id in owned:
            params[f"x_own_lo{i}"], params[f"x_own_hi{i}"] = owned[r.ns_id]
            mine = f" AND doc_key8 BETWEEN {{x_own_lo{i}:UInt64}} AND {{x_own_hi{i}:UInt64}}"
        if keys8:
            mine += f" AND {keys8}"
        scans.append(
            f"(SELECT *, _pl[{j}] AS lim, bitmapContains(_r{i}, group_index) AS readable "
            f"FROM pair_postings WHERE org_id = {{org_id:UInt64}} AND ns_id = {{rn{i}:UInt64}} "
            f"AND term = _pt[{k}]{mine} ORDER BY level, doc_key8 LIMIT _pl[{j}])"
        )
    # N counts the visible chunks of each namespace's namespace-wide groups alone.
    wide = (
        "SELECT ns_id, arrayJoin(bitmapToArray(groupBitmapMergeState(groups))) "
        "FROM access_principal_groups WHERE org_id = {org_id:UInt64} "
        "AND ns_id IN {x_pair_ns:Array(UInt64)} AND principal = {r_wide:FixedString(16)} "
        "GROUP BY ns_id"
    )
    marked = (
        "SELECT *, count() OVER (PARTITION BY ns_id, term) >= lim AS reached, "
        f"hidden = 0 AND (ns_id, group_index) IN ({wide}) AS counted "
        f"FROM ({' UNION ALL '.join(scans)})"
    )
    tallied = (
        "SELECT *, countIf(counted) OVER (PARTITION BY term) AS found, "
        "max(reached) OVER (PARTITION BY term) AS cut, "
        f"_pc[indexOf(_pt, term)] AS pair_chunks FROM ({marked})"
    )
    # Read whole, the count against the shard's chunks of the namespaces that read the pair;
    # cut, or counting no fewer rows than the statistics count those chunks, the rarer
    # word's bound, never below the count.
    bound = (
        "transform(term, {x_rarer_terms:Array(UInt64)}, {x_rarer_idfs:Array(Float64)}, "
        "toFloat64(0))"
    )
    bounded = f"least({bound}, {bm25.idf_sql('found', '{x_n:UInt64}')})"
    idf = f"if(cut OR found >= pair_chunks, {bounded}, {bm25.idf_sql('found', 'pair_chunks')})"
    if keys8:
        idf = bounded
    return (
        "WITH {x_pair_terms:Array(UInt64)} AS _pt, {x_pair_limits:Array(UInt32)} AS _pl, "
        "{x_pair_chunks:Array(UInt64)} AS _pc "
        f"SELECT {_READ_COLUMNS}, {idf} AS idf, 1 AS pair FROM ({tallied}) "
        f"WHERE readable SETTINGS {_PAIR_READ}"
    )


_LEXICAL_KEY = "ns_id, doc_key8, content_version, chunk, group_index"


def _glossary_sql(
    params: dict[str, Any],
    union: str,
    read: Collection[int],
    leg: Synonyms,
    room: int,
    pair_terms: Collection[int] = (),
) -> str:
    """The lexical leg's scoring with the glossary leg's names over the postings `union`
    reads, the terms of `read` (`content_glossary`): each chunk version adds its names'
    occurrences to each of the term's words. One that holds none of the query's own terms
    and none of its pairs read (`pair_terms`) was found by the names alone (`named`) and is
    kept only when it holds every read word of a sought name. A pair row adds its own
    weight, with the IDF its row carries (`_pair_rows`). The best `keep` of the others and
    the best `room` (at least 1) of those come back, each kept in one bounded sorted array,
    so the rows are scored once and never sorted whole. Values bound in `params`."""
    # A query term the shard reads no posting of is in no row: `x_plain` holds those read.
    params.update(
        x_words=list(leg.words),
        x_names=content_glossary.statement_names(leg.names, read),
        x_sought=content_glossary.statement_names(leg.sought_terms(), read),
        x_plain=[*(t for t in leg.plain if t in read), *sorted(pair_terms)],
        x_room=room,
    )
    # The pair rows' weights, summed apart and added to the words' score.
    pair_sum = pair_column = pair_added = ""
    if pair_terms:
        weight = bm25.bm25_term_sql(
            "term_count", "idf", dl="chunk_length", avgdl="{x_avgdl:Float64}"
        )
        pair_sum, pair_column, pair_added = (
            f", sumIf({weight}, pair) AS paired",
            ", paired",
            " + paired",
        )
    grouped = (
        f"SELECT {_LEXICAL_KEY}, any(hidden) AS hidden, any(hidden_passage) AS hidden_passage, "
        f"any(chunk_length) AS dl, groupArray(term) AS ts, groupArray(term_count) AS tfs{pair_sum} "
        f"FROM ({union}) GROUP BY {_LEXICAL_KEY}"
    )
    counted = (
        f"SELECT {_LEXICAL_KEY}, hidden, hidden_passage, dl, ts, tfs{pair_column}, "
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
        f"arraySum((t, idf) -> {term}, {{x_terms:Array(UInt64)}}, {{x_idfs:Array(Float64)}})"
        f"{pair_added} AS score FROM ({counted}) WHERE NOT named OR holds_sought"
    )
    # Ascending by the negated score, then the key: best first, equal scores by key.
    carried = [*_LEXICAL_KEY.split(", "), "hidden", "hidden_passage", "named"]
    row = f"(-score, {', '.join(carried)})"
    best = (
        f"SELECT arrayJoin(arrayConcat(groupArraySortedIf({{x_keep:UInt32}})({row}, NOT named), "
        f"groupArraySortedIf({{x_room:UInt32}})({row}, named))) AS r "
        f"FROM ({scored}) WHERE score > 0"
    )
    columns = ", ".join(f"r.{i} AS {c}" for i, c in enumerate(carried, start=2))
    return f"SELECT {columns}, -r.1 AS score FROM ({best}) ORDER BY score DESC, {_LEXICAL_KEY}"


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
    org_lists: Sequence[int] | None = None,
    owned: Mapping[int, tuple[int, int]] | None = None,
    pair_reads: Sequence[PairRead] = (),
    rarer_idfs: Mapping[int, float] | None = None,
    n: int = 0,
    pair_chunks: Mapping[int, int] | None = None,
    narrowed: Narrowed | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any]]:
    """The candidate statement of one shard over the scope's namespaces `ns_ids` there, its
    values, and the settings it runs with beside the candidate settings
    (`vector_codes.LegParts.settings`). It computes the caller's readable bitmap of each
    namespace once and returns the vector leg's best `keep` code rows over `slices`
    (`vector_codes.leg_parts`; no slices, no leg), the lexical leg's best `lexical` chunk
    versions (`lexical_sql`), each namespace's `placement` row, and the bitmaps' counts.
    Both legs keep the documents the shard owns (`owned`) alone. A follow-up past a
    shard's bound (`after`) reads the vector leg alone.

    With a search's filters (`narrowed`): a shard that found their `exact` documents scores
    those by key, their heads already checked, so its legs read no bitmap and no plan; one
    that found every `passing` document keeps their keys alone in each scan of the plan,
    before its limit; otherwise each leg reads its plan `widen` times over and keeps the
    rows of documents whose newest head passes."""
    params: dict[str, Any] = {"org_id": org_id}
    items = vector_codes.readable_sql(params, scope, ns_ids, shown=shown)
    sampled = narrowed is not None and narrowed.sampled
    widen = narrowed.widen if narrowed is not None and sampled else 1
    exact = None
    # The (ns_id, doc_key) and (ns_id, doc_key8) terms each scan keeps, with every passing
    # document found.
    docs = keys8 = ""
    if narrowed is not None and narrowed.exact is not None:
        exact = _bind_exact(params, narrowed.exact)
        keys8 = exact.keys8
    elif narrowed is not None and narrowed.passing is not None:
        passing = _bind_passing(params, narrowed.passing)
        docs, keys8 = passing.keys, passing.keys8
    arms: list[str] = []
    run_with: dict[str, Any] = {}
    if slices and exact is not None:
        if after is None:
            leg = vector_codes.exact_parts(
                org_id, slices, queries, exact.keys, keep=settings.content_rescore_limit
            )
            params.update(leg.params)
            run_with = leg.settings
            arms.append(f"SELECT {_arm(_SCORED_ARM)} FROM ({leg.sql})")
    elif slices:
        parts = vector_codes.leg_parts(
            org_id,
            slices,
            queries,
            readable=ns_ids,
            keep=keep * widen,
            coarse=coarse,
            after=after,
            org_lists=org_lists,
            owned=owned,
            docs=docs,
        )
        params.update(parts.params)
        items += parts.items
        run_with = parts.settings
        # The codes are scanned, not read by key: their subquery reads with the server's
        # defaults whatever the statement's keyed-read settings say.
        scan = f"{parts.scan} SETTINGS {_settings(ch.SHARD_SCAN_READ)}"
        if narrowed is not None and sampled:
            scan = _passed_codes(params, items, scan, narrowed.filters, keep)
        arms.append(f"SELECT {_arm(_VECTOR_ARM)} FROM ({scan})")
    # A filter's exact documents read every query word, one the plan's df-share cap left
    # unread too.
    if (reads or (exact is not None and idfs)) and after is None:
        found = lexical_sql(
            params,
            ns_ids,
            reads,
            idfs,
            avgdl,
            lexical * widen,
            synonyms=synonyms,
            room=room * widen,
            owned=owned,
            pair_reads=pair_reads,
            rarer_idfs=rarer_idfs,
            n=n,
            pair_chunks=pair_chunks,
            exact=exact,
            keys8=keys8,
        )
        if narrowed is not None and sampled:
            found = _passed_chunks(
                params,
                items,
                found,
                narrowed.filters,
                keep=lexical,
                room=room,
                named=synonyms is not None,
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


_VECTOR_ARM: Final = {
    "kind": str(_VECTOR),
    "ns_id": "ns_id",
    "model": "model",
    "doc_key_hex": "doc_key_hex",
    "content_version": "content_version",
    "chunk": "chunk",
    "code": "score",
}
_SCORED_ARM: Final = {
    "kind": str(_SCORED),
    "ns_id": "ns_id",
    "model": "model",
    "doc_key_hex": "doc_key_hex",
    "content_version": "content_version",
    "chunk": "chunk",
    "bm25": "score",
    "hidden": "hidden",
    "hidden_passage": "hidden_passage",
}


def _passed_codes(
    params: dict[str, Any], items: list[str], scan: str, filters: SearchFilter, keep: int
) -> str:
    """The best `keep` rows of the code `scan` whose documents pass `filters`: the scan's
    rows held once in the scalar `_vw`, and their documents' newest heads read by key."""
    params["x_vkeep"] = keep
    items.append(
        "(SELECT groupArray((ns_id, model, doc_key_hex, content_version, chunk, score)) "
        f"FROM ({scan})) AS _vw"
    )
    keys = "SELECT DISTINCT r.1, toFixedString(unhex(r.3), 16) FROM (SELECT arrayJoin(_vw) AS r)"
    items.append(_passing(params, "vpass", keys, filters))
    return (
        "SELECT r.1 AS ns_id, r.2 AS model, r.3 AS doc_key_hex, r.4 AS content_version, "
        "r.5 AS chunk, r.6 AS score FROM (SELECT arrayJoin(_vw) AS r) "
        "WHERE (r.1, r.3) IN (SELECT ns_id, hex(doc_key) FROM vpass) "
        "ORDER BY score DESC, ns_id, doc_key_hex, content_version, chunk "
        "LIMIT {x_vkeep:UInt32}"
    )


def _passed_chunks(
    params: dict[str, Any],
    items: list[str],
    found: str,
    filters: SearchFilter,
    *,
    keep: int,
    room: int,
    named: bool,
) -> str:
    """The lexical leg's rows `found` whose documents pass `filters`, its best `keep` and,
    when its rows carry `named` (the glossary leg's), its best `room` the names alone
    found: the rows held once in the scalar `_lw`, their documents' keys read from
    `segments` by version, and their newest heads by key."""
    params.update(x_lkeep=keep, x_lroom=room)
    columns = [*_LEXICAL_KEY.split(", "), "hidden", "hidden_passage", "score", "named"]
    held = ", ".join([*columns[:-1], "named" if named else "toUInt8(0)"])
    items.append(f"(SELECT groupArray(({held})) FROM ({found})) AS _lw")
    rows = "(SELECT arrayJoin(_lw) AS r)"
    keys = (
        "SELECT ns_id, doc_key FROM segments WHERE content_version IN "
        f"(SELECT r.3 FROM {rows}) AND org_id = {{org_id:UInt64}} "
        f"AND (ns_id, {DOC_KEY8.format('doc_key')}, content_version) IN "
        f"(SELECT r.1, r.2, r.3 FROM {rows})"
    )
    items.append(_passing(params, "lpass", keys, filters))
    picked = ", ".join(f"r.{i} AS {c}" for i, c in enumerate(columns, start=1))
    return (
        f"SELECT {picked} FROM {rows} WHERE (r.1, r.2) IN "
        f"(SELECT ns_id, {DOC_KEY8.format('doc_key')} FROM lpass) "
        f"QUALIFY row_number() OVER (PARTITION BY named ORDER BY score DESC, {_LEXICAL_KEY}) "
        "<= if(named = 1, {x_lroom:UInt32}, {x_lkeep:UInt32}) "
        f"ORDER BY score DESC, {_LEXICAL_KEY}"
    )


@dataclass
class ShardAnswer:
    """What one shard's candidate statement returned: its vector candidates, best code
    score first, those of a filter's exact documents already rescored (`scored`), best
    first, its lexical candidates, best first, each namespace's `placement` row, and the
    bitmaps' counts of each namespace's (readable, all) code rows."""

    shard: int
    vector: list[Candidate] = field(default_factory=list)
    lexical: list[Hit] = field(default_factory=list)
    placed: dict[int, Placed] = field(default_factory=dict)
    counted: dict[int, tuple[int, int]] = field(default_factory=dict)
    scored: list[Rescored] = field(default_factory=list)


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
    for r in rows:
        if int(r["kind"]) == _SCORED:
            c = Candidate(
                shard,
                int(r["ns_id"]),
                str(r["model"]),
                bytes.fromhex(str(r["doc_key_hex"])),
                int(r["content_version"]),
                int(r["chunk"]),
                0,
            )
            scored = Rescored(c, float(r["bm25"]), bool(r["hidden"]), int(r["hidden_passage"]))
            out.scored.append(scored)
    out.scored.sort(key=lambda r: (-r.score, r.candidate.key))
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


# What a shard's candidate statement may reach of ClickHouse's defaults, measured on the
# statement built: 90% of `max_query_size`, 262,144 bytes of text, and 900 of
# `http_max_fields`, 1,000 form fields, a bound value or a setting each. Each value stays
# within `ch_params.FIELD_BYTES`, as every bound list does.
# not a setting: the server's defaults set them
_TEXT_BYTES = 235_929
_FIELDS = 900


@dataclass(frozen=True)
class Sizes:
    """What ClickHouse limits of a statement it is sent, or what a part of one adds to it:
    the bytes of its text, its form fields (a bound value or a setting each) and the bytes
    of each value as the client renders it (`ch_params.rendered_width`), by name."""

    text: int
    fields: int
    values: Mapping[str, int]

    def plus(self, part: Sizes) -> Sizes:
        """These sizes with `part`'s added."""
        values = dict(self.values)
        for name, width in part.values.items():
            values[name] = values.get(name, 0) + width
        return Sizes(self.text + part.text, self.fields + part.fields, values)

    def less(self, part: Sizes) -> Sizes:
        """These sizes with `part`'s taken away."""
        negated = {name: -width for name, width in part.values.items()}
        return self.plus(Sizes(-part.text, -part.fields, negated))

    def shares(self) -> dict[str, float]:
        """The share of each limit ClickHouse enforces on what it is sent, by name: the text
        (`text`), the values and settings (`fields`) and the widest value (`value`). A
        statement passes one whose share is past 1. The nodes of its syntax tree are the
        plan's to count (`content_postings.STATEMENT_NODES`)."""
        return {
            "text": self.text / _TEXT_BYTES,
            "fields": self.fields / _FIELDS,
            "value": max(self.values.values(), default=0) / ch_params.FIELD_BYTES,
        }

    def passed(self) -> str:
        """The first limit a statement of these sizes passes, by name, '' for none."""
        return next((limit for limit, share in self.shares().items() if share > 1), "")


def statement_sizes(sql: str, params: Mapping[str, Any], sent: Mapping[str, Any]) -> Sizes:
    """The sizes of a candidate statement `sql` with `params`, sent with the settings
    `sent`."""
    values = {name: ch_params.rendered_width(value) for name, value in params.items()}
    return Sizes(len(sql.encode()), len(params) + len(sent), values)


# The values of the lexical leg that grow with the words it reads (`lexical_sql`).
_GROWING = (
    "x_terms",
    "x_idfs",
    "x_plain",
    "x_whole_terms",
    "x_whole_ns",
    "x_run_term",
    "x_run_ns",
    "x_run_level",
    "x_run_key",
    "x_limited",
)


def words_part(ns_ids: Sequence[int], params: Mapping[str, Any], measured: Sizes) -> Sizes:
    """What the words the lexical leg reads add to a shard's candidate statement built over
    the namespaces `ns_ids` there with `params`, whose sizes are `measured`, as `WordSizes`
    counts it: the values that grow with the words, the conditions of their ranges, and the
    bitmap check and the two fields of the reads to a limit. The rest of the statement is
    the same with fewer words, or no larger."""
    conditions = [
        *map(_group_range, range(1, len(params["x_whole_terms"]) + 1)),
        *(_run_range(j, len(run) > 1) for j, run in enumerate(params["x_run_ns"], 1)),
    ]
    text = len(_OR.join(conditions) or "0")
    limited = params.get("x_limited")
    if limited:
        text += len(vector_codes.readable_term(ns_ids, {ns for ns, _ in limited}))
    values = {name: measured.values[name] for name in _GROWING if name in params}
    return Sizes(text, 2 if limited else 0, values)


@dataclass(frozen=True)
class WordPart:
    """What one word's reads on a shard add to its candidate statement on their own: the
    bytes of the elements they add to each value, the namespaces it is read whole in and the
    bytes that set adds as a new one, its cut reads, and the namespaces it is read to a
    limit in."""

    values: Mapping[str, int]
    whole: tuple[int, ...]
    whole_bytes: int
    cut: int
    limited: frozenset[int]


@dataclass(frozen=True)
class WordCounts:
    """What the words taken so far, and the definition's words the statement scores, add to
    a shard's candidate statement, as `WordSizes` counts them: the bytes of the elements
    they add to each value, the sets of namespaces a word is read whole in, the words with
    cut reads and those reads, the words cut in several namespaces, the widest term cut, and
    the namespaces read to a limit and the bytes of their bitmap check."""

    values: Counter[str]
    groups: frozenset[tuple[int, ...]] = frozenset()
    cut_words: int = 0
    cut_reads: int = 0
    shared: int = 0
    widest: int = 0
    limited: frozenset[int] = frozenset()
    limited_text: int = 0


class WordSizes:
    """What the words the lexical leg reads add to a shard's candidate statement over the
    namespaces `ns_ids` there, scoring with `idfs` and the glossary leg's `synonyms`, as
    `words_part` counts the statement `lexical_sql` builds, or more (`sizes`): each word's
    part is counted once (`part`) and the words are taken one by one (`grown`) from a
    statement that reads none (`bare`). What the statement's shape leaves open until it is
    built is counted at its most: short of the setting's ranges, as many ranges of cut reads
    as the reads can fill count as read by several namespaces, and as the last ones, and
    each range a term's reads are split into past its first as holding the widest term."""

    def __init__(
        self, ns_ids: Sequence[int], idfs: Mapping[int, float], synonyms: Synonyms | None
    ) -> None:
        self._ns_ids = list(ns_ids)
        self._on = frozenset(ns_ids)
        self._idfs = idfs
        self._plain = None if synonyms is None else frozenset(synonyms.plain)
        words = () if synonyms is None else synonyms.words
        # A definition's words are scored whatever the statement reads.
        self._scored = frozenset(t for t in words if t in idfs)
        self._ranges = settings.knowledge_content_lexical_cut_ranges

    def bare(self) -> WordCounts:
        """A statement's counts with no word read: the definition's words it scores."""
        width = ch_params.rendered_width
        values: Counter[str] = Counter()
        for t in self._scored:
            values["x_terms"] += width(t)
            values["x_idfs"] += width(float(self._idfs[t]))
        return WordCounts(values)

    def part(self, reads: Iterable[TermRead]) -> WordPart | None:
        """What one word's `reads` add on their own, as `lexical_sql` sorts them: None when
        none is of a namespace here."""
        mine = [r for r in reads if r.ns_id in self._on]
        if not mine:
            return None
        term, width = mine[0].term, ch_params.rendered_width
        values: Counter[str] = Counter()
        if term not in self._scored and term in self._idfs:
            values["x_terms"] = width(term)
            values["x_idfs"] = width(float(self._idfs[term]))
        if self._plain is not None and term in self._plain:
            values["x_plain"] = width(term)
        limited = [r for r in mine if r.limit is not None]
        whole = tuple(sorted(r.ns_id for r in mine if r.limit is None and r.level is None))
        cut = [r for r in mine if r.limit is None and r.level is not None]
        if whole:
            values["x_whole_terms"] = width(term)
        if cut:
            values["x_run_term"] = width(term)
            values["x_run_ns"] = sum(width(r.ns_id) for r in cut)
            values["x_run_level"] = sum(width(r.level) for r in cut)
            values["x_run_key"] = sum(width(r.key) for r in cut)
        if limited:
            values["x_limited"] = sum(width((r.ns_id, r.term)) for r in limited)
        # A new set of namespaces is one more array of them, and one more of its words.
        whole_bytes = 2 + sum(map(width, whole))
        return WordPart(values, whole, whole_bytes, len(cut), frozenset(r.ns_id for r in limited))

    def grown(self, counts: WordCounts, part: WordPart | None) -> WordCounts:
        """`counts` with the word of `part` too."""
        if part is None:
            return counts
        values = counts.values + Counter(part.values)
        groups = counts.groups
        if part.whole and part.whole not in groups:
            groups = groups | {part.whole}
            values["x_whole_terms"] += 2
            values["x_whole_ns"] += part.whole_bytes
        limited, limited_text = counts.limited, counts.limited_text
        # The bitmap check is rendered only when its namespaces grow, not for every word.
        if not part.limited <= limited:
            limited = limited | part.limited
            limited_text = len(vector_codes.readable_term(self._ns_ids, limited))
        return WordCounts(
            values=values,
            groups=groups,
            cut_words=counts.cut_words + (part.cut > 0),
            cut_reads=counts.cut_reads + part.cut,
            shared=counts.shared + (part.cut > 1),
            widest=max(counts.widest, part.values.get("x_run_term", 0)),
            limited=limited,
            limited_text=limited_text,
        )

    def sizes(self, counts: WordCounts) -> Sizes:
        """What `counts` adds to the statement, no less than `words_part` counts of it."""
        # Past the setting's ranges a term is one range; short of them its reads are split
        # until there are as many ranges as the setting or each holds one read (`_runs`),
        # and no more ranges hold several reads than there are reads past one a range.
        runs = max(counts.cut_words, min(self._ranges, counts.cut_reads))
        shared = counts.shared
        if counts.cut_words < self._ranges:
            shared = min(runs, counts.cut_reads - runs)
        v = counts.values
        values = {
            "x_terms": _list_bytes(v["x_terms"]),
            "x_idfs": _list_bytes(v["x_idfs"]),
            "x_whole_terms": _list_bytes(v["x_whole_terms"]),
            "x_whole_ns": _list_bytes(v["x_whole_ns"]),
            "x_run_term": _list_bytes(v["x_run_term"] + (runs - counts.cut_words) * counts.widest),
        }
        # Each range's reads are one array of each.
        for name in ("x_run_ns", "x_run_level", "x_run_key"):
            values[name] = _list_bytes(v[name] + 2 * runs)
        if self._plain is not None:
            values["x_plain"] = _list_bytes(v["x_plain"])
        if counts.limited:
            values["x_limited"] = _list_bytes(v["x_limited"])
        text = _ranges_bytes(len(counts.groups), runs, shared) + counts.limited_text
        return Sizes(text, 2 if counts.limited else 0, values)


def _list_bytes(elements: int) -> int:
    """The bytes `ch_params.rendered_width` counts of a list value whose elements take
    `elements` bytes in it: theirs and its brackets, or an empty list's."""
    return elements + 2 if elements else 4


def _ranges_bytes(groups: int, runs: int, shared: int) -> int:
    """The bytes of the ranges' conditions of the postings read with `groups` sets of
    namespaces whose words are read whole and `runs` ranges of cut reads, the last `shared`
    of them several reads' (`lexical_sql`)."""
    count = groups + runs
    if not count:
        return len("0")
    return (
        _indexed_bytes(1, groups, _group_range)
        + _indexed_bytes(1, runs - shared, lambda j: _run_range(j, False))
        + _indexed_bytes(runs - shared + 1, runs, lambda j: _run_range(j, True))
        + len(_OR) * (count - 1)
    )


def _indexed_bytes(first: int, last: int, condition: Callable[[int], str]) -> int:
    """The bytes of `condition(j)` for each `j` from `first` to `last`: its length changes
    with the digits of `j` alone."""
    total = 0
    while first <= last:
        top = min(last, 10 ** len(str(first)) - 1)
        total += (top - first + 1) * len(condition(first))
        first = top + 1
    return total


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
    shows hidden passages, whether it reads shared documents alone, and a search's
    filters (`SearchFilter`), which its candidates passed on the head they were read at."""

    labels: LabelScope | None = None
    include_hidden: bool = False
    shared_only: bool = False
    filters: SearchFilter | None = None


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
    "source_class",
    "revision",
    "session_id",
    "format",
    "ingested_at",
    "dated_at",
    "created_at",
    "source_kind",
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
    if check.filters:
        terms += filter_terms(params, check.filters)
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
    "EXACT",
    "FILTER_EXACT_KEYS",
    "FILTER_SAMPLE",
    "FILTER_SCAN_KEYS",
    "FILTER_SCAN_ROWS",
    "KEPT",
    "PAGE",
    "SAMPLED",
    "SEGMENTS",
    "HeadCheck",
    "Narrowed",
    "PageKey",
    "SearchFilter",
    "ShardAnswer",
    "Sizes",
    "WordCounts",
    "WordPart",
    "WordSizes",
    "answer",
    "cancel",
    "candidate_settings",
    "candidate_sql",
    "candidates",
    "completion",
    "completion_sql",
    "exact_sql",
    "head_terms",
    "lexical_sql",
    "narrowed",
    "page",
    "page_sql",
    "segments_sql",
    "statement_sizes",
    "words_part",
]
