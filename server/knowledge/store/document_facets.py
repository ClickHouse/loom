"""`loom.document_facets`: an item's typed field values, one row per (item, field, value),
keyed for filters and counts; `loom.document_facet_items` holds the same rows keyed by
item, written by its materialized view only (docs/architecture/links.md#tables-and-keys).
A search's facet counts, and the share of a facets dataset's items holding each field,
read the field-keyed table, with the access-list groups of the mirrored copies its count
set may hold.

Every write goes to `document_facets`: a direct write to the item-keyed table would
count its rows twice. The reads by item (a derive's owned-set diff, a fetch's facets, a
search page's hit facets) go to `document_facet_items`, one keyed read for many items; a
fetch that explains its facets, or whose answer leaves part of the text out, also reads
the item's derivation record.

A facet row copies its item head's label set and removals, so a facet count read through
`label_scope.where` leaves out the items a reader may not read.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import aclosing
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.ch import STOPS_WHEN_CUT, decision_settings, sequential_reads
from server.core.ch_stream import stream_rows
from server.core.datetimes import to_naive_utc
from server.core.field_classes import MASKED
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.facet_counts import MIRROR_SID_SQL, item_key_sql
from server.knowledge.domain.facets import FacetKey, FacetValue, LiveFacet, explain_text
from server.knowledge.domain.item_links import (
    DERIVATION_TABLE,
    EPOCH,
    FACET_ITEMS_TABLE,
    FACET_TABLE,
    ItemRef,
    Writer,
)
from server.knowledge.store.source_candidates import coarse_filter

# Every column of loom.document_facets, in schema order.
COLUMNS: Final = (
    "org",
    "namespace",
    "field",
    "value",
    "source_uri",
    "value_type",
    "value_number",
    "value_time",
    "value_version",
    "source_name",
    "rule_id",
    "revision",
    "explain",
    "removed",
    "removed_at",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "version",
    "label_set_id",
    "reach_removed",
)


def facet_row(item: ItemRef, writer: Writer, v: FacetValue, *, version: int) -> dict[str, Any]:
    """One version of the value `v` of `item`, at its revision, with `writer`'s identity
    tuple, `actor` and `source_class`, and the item head's label columns."""
    return {
        "org": item.org,
        "namespace": item.namespace,
        "field": v.field,
        "value": v.value,
        "source_uri": item.owner_uri,
        "value_type": v.type,
        "value_number": float(v.number),
        "value_time": v.time or EPOCH,
        "value_version": list(v.version),
        "source_name": item.source_name,
        "rule_id": v.rule_id,
        "revision": item.revision,
        "explain": explain_text(v.explain),
        "removed": 0,
        "removed_at": EPOCH,
        "agent": writer.agent,
        "user_id": writer.user_id,
        "session_id": writer.session_id,
        "actor": writer.actor,
        "source_class": writer.source_class,
        "version": version,
        **item.label_columns(),
    }


def owned_row(org: str, namespace: str, source_uri: str, r: LiveFacet) -> dict[str, Any]:
    """A live facet as `source_uri`'s row, every column kept: a tombstone the diff made."""
    row = {"org": org, "namespace": namespace, "source_uri": source_uri, **r._asdict()}
    row["value_version"] = list(r.value_version)
    return row


_LIVE: Final = (
    "SELECT source_uri, field, value, toString(value_type) AS value_type, value_number, "
    "value_time, value_version, source_name, rule_id, revision, explain, removed, removed_at, "
    "agent, user_id, session_id, actor, source_class, version "
    f"FROM {FACET_ITEMS_TABLE} "
    "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri IN {owners:Array(String)} "
    "ORDER BY source_uri, field, value, version DESC "
    "LIMIT 1 BY source_uri, field, value"
)
_TIMES: Final = frozenset({"value_time", "removed_at"})
# The integer columns, which a JSON reader answers as text past 32 bits.
_INTS: Final = frozenset({"revision", "removed", "version"})


def _live(r: Mapping[str, Any]) -> LiveFacet:
    typed: dict[str, Any] = {}
    for n in LiveFacet._fields:
        v = r[n]
        if n in _TIMES:
            v = to_naive_utc(v)
        elif n in _INTS:
            v = int(v)
        elif n == "value_number":
            v = float(v)
        elif n == "value_version":
            v = tuple(int(x) for x in v)
        typed[n] = v
    return LiveFacet(**typed)


async def live_facets(
    org: str, namespace: str, owners: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[FacetKey, LiveFacet]]:
    """The newest version of every facet key each of `owners` holds, tombstones too (a
    write passes a tombstone's version): one keyed read of the item-keyed table per form
    field's worth of owners, no FINAL, on every replica's writes. An owner with none is
    absent."""
    client = ch or _default_client()
    out: dict[str, dict[FacetKey, LiveFacet]] = {}
    with sequential_reads():
        for part in ch_params.chunks(sorted(set(owners))):
            rows = await client.query_all(
                _LIVE, params={"org": org, "ns": namespace, "owners": part}
            )
            for r in rows:
                live = _live(r)
                out.setdefault(str(r["source_uri"]), {})[live.key] = live
    return out


async def insert_facets(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One statement of facet rows (`item_links.statements` packed whole items): one part
    of `document_facets`, one block of its item-keyed copy."""
    await (ch or _default_client()).insert(FACET_TABLE, rows)


class ItemFacet(NamedTuple):
    """One live facet value of an item, as a fetch serves it."""

    field: str
    value: str
    value_type: str
    rule_id: str
    revision: int
    explain: Mapping[str, Any]


_ITEM: Final = (
    "SELECT field, value, toString(value_type) AS value_type, rule_id, revision, explain "
    f"FROM {FACET_ITEMS_TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String} "
    "AND removed = 0 ORDER BY field, value LIMIT {n:UInt32}"
)


def explain_of(raw: Any) -> Mapping[str, Any]:
    """A value's explanation as a read parses it: {} for anything but an object."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def item_facets(
    org: str, namespace: str, source_uri: str, *, limit: int, ch: _CHClient | None = None
) -> list[ItemFacet]:
    """The live facet values of one item, by field then value, at most `limit`: one keyed
    read of the item-keyed table."""
    rows = await (ch or _default_client()).query_all(
        _ITEM, params={"org": org, "ns": namespace, "uri": source_uri, "n": limit}
    )
    return [
        ItemFacet(
            str(r["field"]),
            str(r["value"]),
            str(r["value_type"]),
            str(r["rule_id"]),
            int(r["revision"]),
            explain_of(r["explain"]),
        )
        for r in rows
    ]


_ITEMS: Final = (
    "SELECT namespace, source_uri, field, value "
    f"FROM {FACET_ITEMS_TABLE} FINAL "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
    "AND (namespace, source_uri) IN {items:Array(Tuple(String, String))} AND removed = 0 "
)
_ITEMS_ORDER: Final = (
    "ORDER BY namespace, source_uri, field, value LIMIT {n:UInt32} BY namespace, source_uri"
)


async def items_facets(
    org: str,
    items: Sequence[tuple[str, str]],
    *,
    limit: int,
    field: str | None = None,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], dict[str, list[str]]]:
    """The live facet values of each of `items` (namespace, source_uri), by field, each
    field's values sorted, at most `limit` an item, of `field` alone when it is set: one
    keyed read of the item-keyed table per parameter's worth of items. An item with none
    is absent."""
    client = ch or _default_client()
    one = "" if field is None else "AND field = {field:String} "
    sql = f"{_ITEMS}{one}{_ITEMS_ORDER}"
    out: dict[tuple[str, str], dict[str, list[str]]] = {}
    for part in ch_params.chunks(sorted(set(items))):
        params: dict[str, Any] = {
            "org": org,
            "nss": sorted({ns for ns, _ in part}),
            "items": part,
            "n": limit,
        }
        if field is not None:
            params["field"] = field
        rows = await client.query_all(sql, params=params)
        for r in rows:  # read by item, field, then value
            by_field = out.setdefault((str(r["namespace"]), str(r["source_uri"])), {})
            by_field.setdefault(str(r["field"]), []).append(str(r["value"]))
    return out


class FacetsRecord(NamedTuple):
    """An item's derivation record as a fetch's explain reads it: the revision it was
    derived at, its state and class digests, and the count it keeps under one name."""

    revision: int
    state: str
    profile_digest: str
    counted: int


_RECORD: Final = (
    "SELECT revision, toString(state) AS state, profile_digest, counts[{count:String}] AS n "
    f"FROM {DERIVATION_TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)


async def facets_record(
    org: str, namespace: str, source_uri: str, *, count: str, ch: _CHClient | None = None
) -> FacetsRecord | None:
    """The item's derivation record with its count under `count` (0 when it keeps none);
    None for an item with no record. One keyed read."""
    r = await (ch or _default_client()).query_one(
        _RECORD, params={"org": org, "ns": namespace, "uri": source_uri, "count": count}
    )
    if r is None:
        return None
    return FacetsRecord(int(r["revision"]), str(r["state"]), str(r["profile_digest"]), int(r["n"]))


CONTEXT_OWNERS_MAX: Final = 2_000  # not a setting: the (owner, field) values one read serves
# One value of each named field of each owner, by the item-keyed table's key prefix
# `(org, namespace, source_uri, field)`; a field with several live values on one owner is
# left out, since it names no one context.
CONTEXT_FACETS: Final = (
    # `only`, not `value`: an alias named as the column would shadow it in HAVING
    "SELECT namespace, source_uri, field, any(value) AS only "
    f"FROM {FACET_ITEMS_TABLE} FINAL "
    "WHERE org = {org:String} "
    "AND (namespace, source_uri) IN {owners:Array(Tuple(String, String))} "
    "AND field IN {fields:Array(String)} AND removed = 0 "
    "GROUP BY namespace, source_uri, field HAVING uniqExact(value) = 1 "
    f"LIMIT {CONTEXT_OWNERS_MAX}"
)


async def context_facets(
    org: str,
    owners: Sequence[tuple[str, str]],
    fields: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], dict[str, str]]:
    """`(namespace, source_uri)` of each of `owners` -> its one live value of each of
    `fields` that has exactly one: one keyed read per form field's worth of owners; none
    for no owner or field."""
    if not fields:
        return {}
    client = ch or _default_client()
    named = sorted(set(fields))
    out: dict[tuple[str, str], dict[str, str]] = {}
    for part in ch_params.chunks(sorted(set(owners))):
        rows = await client.query_all(
            CONTEXT_FACETS, params={"org": org, "owners": part, "fields": named}
        )
        for r in rows:
            owner = (str(r["namespace"]), str(r["source_uri"]))
            out.setdefault(owner, {})[str(r["field"])] = str(r["only"])
    return out


class MirrorGroup(NamedTuple):
    """The copies of one mirrored source in a mirror that carry one access list, among
    those a count set reads: the list as stored, how many copies carry it and how many
    distinct lists share its hash (two never count as one)."""

    namespace: str
    source_id: str
    list_hash: int
    representative: str
    items: int
    lists: int
    access_json: str


async def mirror_groups(
    where: Sequence[str],
    params: Mapping[str, Any],
    *,
    mirrors: Sequence[str],
    source_tags: Sequence[str],
    coarse: Sequence[str] | None,
    observed_tags: Sequence[str] = (),
    timeout_s: float,
    ch: _CHClient | None = None,
) -> AsyncGenerator[MirrorGroup, None]:
    """The access-list groups of the copies in `mirrors` that the chunk terms `where`
    (bound by `params`, `{nss}` the mirrors) keep, every group, the largest first: one
    statement over `loom.documents`, a decision read, since the list each group carries
    is the one its admission judges. Its rows are read off one stream, which holds one of
    the process's stream slots until this generator is closed, and ClickHouse ends the
    statement after `timeout_s` seconds (0 is no limit) or once the stream is closed. A
    group is one stored list, its `checked_at` included: a worker's list admits only
    while read within its source's bound, so lists of the same readers read at other
    times are judged apart. `coarse`, outside the Postgres authority, keeps the copies
    whose stored keys may admit the reader, and those tagged with one of `observed_tags`
    (`source_candidates.coarse_filter`)."""
    terms = [
        "org = {org:String}",
        "namespace IN {mirrors:Array(String)}",
        "superseded_at IS NULL",
        "hasAny(tags, {source_tags:Array(String)})",
    ]
    bound = {**params, "mirrors": list(mirrors), "source_tags": list(source_tags)}
    if coarse is not None:
        terms.append(coarse_filter(bound, coarse, observed_tags))
    rows = stream_rows(
        ch or _default_client(),
        f"SELECT namespace, {MIRROR_SID_SQL} AS sid, cityHash64(access_json) AS list_hash, "
        "min(source_uri) AS representative, count() AS items, "
        "uniqExact(access_json) AS lists, any(access_json) AS list_json "
        "FROM loom.documents FINAL "
        f"WHERE {' AND '.join(terms)} AND (namespace, source_uri) IN "
        f"(SELECT DISTINCT namespace, source_uri FROM loom.chunks WHERE {' AND '.join(where)}) "
        "GROUP BY namespace, sid, list_hash HAVING sid != '' "
        "ORDER BY items DESC, namespace, sid, list_hash",
        bound,
        settings={
            **decision_settings(),
            **STOPS_WHEN_CUT,
            # Whole seconds as an int, as the client sends a class's timeout.
            "max_execution_time": int(timeout_s) if timeout_s.is_integer() else timeout_s,
        },
    )
    async with aclosing(rows) as groups:
        async for r in groups:
            yield MirrorGroup(
                str(r["namespace"]),
                str(r["sid"]),
                int(r["list_hash"]),
                str(r["representative"]),
                int(r["items"]),
                int(r["lists"]),
                str(r["list_json"]),
            )


def admission_sql() -> str:
    """The chunk term that keeps a mirror's copies only when their (mirror, source id,
    list hash) is among `{admitted:Array(Tuple(String, String, UInt64))}`: an ordinary
    namespace's rows pass."""
    return (
        "(NOT has({mirrors:Array(String)}, namespace) OR (namespace, source_uri) IN "
        "(SELECT namespace, source_uri FROM loom.documents FINAL WHERE org = {org:String} "
        "AND namespace IN {mirrors:Array(String)} AND superseded_at IS NULL "
        f"AND (namespace, {MIRROR_SID_SQL}, cityHash64(access_json)) "
        "IN {admitted:Array(Tuple(String, String, UInt64))}))"
    )


async def counts(
    where: Sequence[str],
    params: Mapping[str, Any],
    *,
    fields: Sequence[str],
    values: int,
    mirrors: bool,
    masked: Sequence[tuple[str, str]] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The counts of `fields` over the count set the chunk terms `where` keep (bound by
    `params`), in one statement (`facet_counts.fold_counts` reads its rows): each field's
    `values` most frequent values, each with the field's value-count total, distinct
    values and items holding one, read from one scan of the facet table, and a `t` row
    of the count set's items. An item counts once whatever its stored revisions, a mirror
    copy under its home's address (`item_key_sql`). Every value of a field stored in a
    namespace that `masked` pairs it with, (storage namespace, field), counts under the
    one value MASKED. With `mirrors`, the admission term of `where` decides which
    mirrored copies count, so the statement is a decision read."""
    key = item_key_sql(mirrors=mirrors)
    csw = " AND ".join(where)
    # Bound only when some field is masked, so the parameter is never an empty array.
    value = (
        "if((namespace, field) IN {masked:Array(Tuple(String, String))}, "
        f"'{MASKED}', value) AS value"
        if masked
        else "value"
    )
    sql = (
        "SELECT part, field, value, n, pairs, distinct_values, f FROM ("
        "SELECT 'v' AS part, field, value, n, pairs, distinct_values, f FROM ("
        "SELECT field, value, finalizeAggregation(st) AS n, "
        "sum(n) OVER (PARTITION BY field) AS pairs, "
        "count() OVER (PARTITION BY field) AS distinct_values, "
        "uniqExactMerge(st) OVER (PARTITION BY field) AS f "
        f"FROM (SELECT field, {value}, uniqExactState({key}) AS st "
        f"FROM {FACET_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        "AND field IN {fields:Array(String)} AND removed = 0 "
        f"AND (namespace, source_uri) IN (SELECT DISTINCT namespace, source_uri "
        f"FROM loom.chunks WHERE {csw}) "
        "GROUP BY field, value)) "
        "ORDER BY field, n DESC, value LIMIT {values:UInt32} BY field) "
        "UNION ALL "
        f"SELECT 't', '', '', uniqExact({key}), toUInt64(0), toUInt64(0), toUInt64(0) "
        f"FROM loom.chunks WHERE {csw}"
    )
    bound = {**params, "fields": list(fields), "values": values}
    if masked:
        bound["masked"] = list(masked)
    rows = await (ch or _default_client()).query_all(
        sql, params=bound, settings=decision_settings() if mirrors else None
    )
    return [dict(r) for r in rows]


async def presence(
    where: Sequence[str],
    params: Mapping[str, Any],
    *,
    columns: Sequence[tuple[str, str]],
    mirrors: bool,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """How many items of the count set the chunk terms `where` keep (bound by `params`)
    hold a live value of each of `columns` (field, its value type), by field, and under
    '' the count set's items: one statement, one scan of the facet table. A field no
    item holds is absent. An item counts once, as `counts` counts it, and with `mirrors`
    the statement is a decision read, as `counts` is."""
    key = item_key_sql(mirrors=mirrors)
    csw = " AND ".join(where)
    sql = (
        f"SELECT field, uniqExact({key}) AS n FROM {FACET_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} "
        "AND field IN {fields:Array(String)} "
        # An Enum8 compared by its name, as a search's facet predicates compare it.
        "AND (field, toString(value_type)) IN {typed:Array(Tuple(String, String))} "
        "AND removed = 0 "
        f"AND (namespace, source_uri) IN (SELECT DISTINCT namespace, source_uri "
        f"FROM loom.chunks WHERE {csw}) "
        "GROUP BY field "
        "UNION ALL "
        f"SELECT '' AS field, uniqExact({key}) AS n FROM loom.chunks WHERE {csw}"
    )
    bound = {**params, "fields": [f for f, _ in columns], "typed": list(columns)}
    rows = await (ch or _default_client()).query_all(
        sql, params=bound, settings=decision_settings() if mirrors else None
    )
    return {str(r["field"]): int(r["n"]) for r in rows}
