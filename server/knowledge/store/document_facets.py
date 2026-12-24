"""`loom.document_facets`: an item's typed field values, one row per (item, field, value),
keyed for filters and counts; `loom.document_facet_items` holds the same rows keyed by
item, written by its materialized view only (docs/architecture/links.md#tables-and-keys).

Every write goes to `document_facets`: a direct write to the item-keyed table would
count its rows twice. The reads by item (a derive's owned-set diff, a fetch's facets)
go to `document_facet_items`, one keyed read for many items; a fetch that explains its
facets, or whose answer leaves part of the text out, also reads the item's derivation
record.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.ch import sequential_reads
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.facets import FacetKey, FacetValue, LiveFacet, explain_text
from server.knowledge.domain.item_links import (
    DERIVATION_TABLE,
    EPOCH,
    FACET_ITEMS_TABLE,
    FACET_TABLE,
    ItemRef,
    Writer,
)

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
)


def facet_row(item: ItemRef, writer: Writer, v: FacetValue, *, version: int) -> dict[str, Any]:
    """One version of the value `v` of `item`, at its revision, with `writer`'s identity
    tuple, `actor` and `source_class`."""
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


def _explain(raw: Any) -> Mapping[str, Any]:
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
            _explain(r["explain"]),
        )
        for r in rows
    ]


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
