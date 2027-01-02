"""The joined reads of `document_facet_items` and `item_derivations`
(`server/knowledge/store/document_facets.py`) on content namespaces' shards, each answering
as main's does under the Postgres authority: an item's facet values and its derivation
record, read by key beside its document's newest landed head (`shard_tables`). No op,
worker, boot step or CLI command calls them until the content tier's switch routes those
reads here.

A text facet's value is a keyed HMAC on a shard, the value itself sealed beside it
(`content_cutover.TYPED_FACETS`), so a read opens every value of the items it reads and
orders them in the process; main orders in ClickHouse.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from server.core.ch import decision_reads
from server.knowledge.store import shard_tables
from server.knowledge.store.document_facets import FacetsRecord, ItemFacet
from server.knowledge.store.field_classes import ItemValue
from server.knowledge.store.shard_tables import Joined

_ITEMS = "document_facet_items"
_RECORDS = "item_derivations"
# `value` (the HMAC its sort key places a sealed value by) comes before `value_enc`, which
# opens over it under the plain name.
_FACET = ("source_uri", "field", "value", "value_enc", "value_type", "rule_id", "revision")


def _explain(raw: Any) -> Mapping[str, Any]:
    """A value's explanation as main's read parses it: {} for anything but an object."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


async def _facets(
    org: str,
    items: Sequence[tuple[str, str]],
    columns: Sequence[str],
    *,
    where: str = "",
    params: Mapping[str, Any] | None = None,
    removed: bool = False,
) -> list[Joined]:
    """The live facet values (removed ones too, with `removed`) of `items` (namespace,
    source_uri) that `where` keeps, read by key, of documents whose newest landed head is
    live or deleted, as main reads them whatever their document's state, in (item, field,
    value) order."""
    bound = dict(params or {})
    rows, head = shard_tables.at_keys(bound, items)
    found = await shard_tables.joined(
        org,
        sorted({ns for ns, _ in items}),
        _ITEMS,
        columns,
        where=("" if removed else " AND removed = 0") + where + rows,
        head_where=head,
        params=bound,
        deleted=True,
    )
    return sorted(
        found,
        key=lambda f: (
            f.entry.namespace,
            str(f.row["source_uri"]),
            str(f.row["field"]),
            str(f.row["value"]),
        ),
    )


async def item_facets(org: str, namespace: str, source_uri: str, *, limit: int) -> list[ItemFacet]:
    """`document_facets.item_facets`: the live facet values of one item, by field then
    value, at most `limit`, read by key."""
    found = await _facets(org, [(namespace, source_uri)], (*_FACET, "explain_enc"))
    return [
        ItemFacet(
            str(f.row["field"]),
            str(f.row["value"]),
            str(f.row["value_type"]),
            str(f.row["rule_id"]),
            int(f.row["revision"]),
            _explain(f.row["explain"]),
        )
        for f in found[:limit]
    ]


async def items_facets(
    org: str, items: Sequence[tuple[str, str]], *, limit: int, field: str | None = None
) -> dict[tuple[str, str], dict[str, list[str]]]:
    """`document_facets.items_facets`: the live facet values of each of `items` by field,
    each field's values sorted, at most `limit` an item, of `field` alone when it is set.
    An item with none is absent."""
    if not items:
        return {}
    where, params = ("", {}) if field is None else (" AND field = {field:String}", {"field": field})
    found = await _facets(org, sorted(set(items)), _FACET, where=where, params=params)
    out: dict[tuple[str, str], dict[str, list[str]]] = {}
    taken: dict[tuple[str, str], int] = {}
    for f in found:
        item = (f.entry.namespace, str(f.row["source_uri"]))
        if taken.get(item, 0) >= limit:
            continue
        taken[item] = taken.get(item, 0) + 1
        out.setdefault(item, {}).setdefault(str(f.row["field"]), []).append(str(f.row["value"]))
    return out


async def facets_record(
    org: str, namespace: str, source_uri: str, *, count: str
) -> FacetsRecord | None:
    """`document_facets.facets_record`: the item's derivation record with its count under
    `count` (0 when it keeps none); None for an item with no record. Read by key."""
    params: dict[str, Any] = {}
    rows, head = shard_tables.at_keys(params, [(namespace, source_uri)])
    found = await shard_tables.joined(
        org,
        [namespace],
        _RECORDS,
        ("revision", "state", "profile_digest", "counts"),
        where=rows,
        head_where=head,
        params=params,
        deleted=True,
    )
    if not found:
        return None
    r = found[0].row
    counts = dict(r["counts"] or {})
    return FacetsRecord(
        int(r["revision"]), str(r["state"]), str(r["profile_digest"]), int(counts.get(count, 0))
    )


async def item_values(
    org: str, items: Sequence[tuple[str, str]], pairs: Sequence[tuple[str, str]], *, limit: int
) -> list[ItemValue]:
    """`field_classes.item_values`: the distinct values `items` (storage namespace,
    address) hold under the hidden (storage namespace, field) `pairs`, removed ones too, at
    most `limit`, read by key as decision reads. A read that fails raises, so the caller
    masks rather than serves."""
    if not items or not pairs:
        return []
    hidden = set(pairs)
    with decision_reads():
        found = await _facets(
            org,
            sorted(set(items)),
            _FACET,
            where=" AND field IN {fields:Array(String)}",
            params={"fields": sorted({f for _, f in hidden})},
            removed=True,
        )
    values = dict.fromkeys(
        ItemValue(
            f.entry.namespace,
            str(f.row["source_uri"]),
            str(f.row["field"]),
            str(f.row["value"]),
            str(f.row["value_type"]),
        )
        for f in found
        if (f.entry.namespace, str(f.row["field"])) in hidden
    )
    return list(values)[:limit]


__all__ = ["facets_record", "item_facets", "item_values", "items_facets"]
