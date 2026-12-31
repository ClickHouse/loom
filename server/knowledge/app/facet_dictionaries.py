"""The names a source profile's dictionary facet rules give codes
(docs/guides/source-profiles.md#dictionaries): a dataset stored in the source's own
namespace maps each code in its key column to the name in its value column, read at the
snapshot its live document serves.

A derive asks once a wave for every code its items hold (`lookup_many`): one read of the
live versions of the datasets' documents, then one catalog read per dataset and one keyed
read of the snapshot per dataset, both cached a minute. The versions are read at every
ask, so neither a removal nor a newer document version waits on the cache.

A name is stored in a facet of the item that holds the code, which every reader of the
source reads, so a dataset whose document carries a removal entry, which some reader of
the namespace may not read, names no code. That holds for the derive, which reads as the
sync worker, and for an apply, which refuses such a dataset as missing whoever asks: the
refusal tells no caller the document exists. The derive reads only the namespace the
profile's admin registered the source in."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.core import request_work
from server.core.ttl_cache import MISS, TtlCache
from server.knowledge.app import copy_freshness
from server.knowledge.domain import datasets as ds
from server.knowledge.domain.facets import Dictionary, DictionaryFacet, FacetRule
from server.knowledge.store import datasets as datasets_store
from server.knowledge.store import documents as documents_store

# The slots a code or a name is read from: this build's text and number slot columns. A
# slot a later build's schema names past them reads as no column.
_NAME_SLOTS: Final = frozenset(
    s for s in ds.SLOT_COLUMNS if s.rstrip("0123456789") in ds.TEXT_AND_NUMBER_SLOT_KINDS
)
# not a setting: how long a catalog read at a document version and a code's name are held,
# so how long an approval that types a dataset again at that version waits to name codes
CACHE_S: Final = 60


@dataclass(frozen=True, slots=True)
class ServedCatalog:
    """A dataset's catalog row at the snapshot its live document serves, and the slot of
    each of its text and number columns, read from its schema once."""

    row: dict[str, Any]
    slots: dict[str, str]  # column name -> slot

    @classmethod
    def of(cls, row: dict[str, Any]) -> ServedCatalog:
        """A catalog row with the slots of its text and number columns that this build
        holds: those a code or a name is read from."""
        columns = ds.columns_from_json(json.loads(row["schema"]))
        return cls(row, {c.name: c.slot for c in columns if c.slot in _NAME_SLOTS})

    @property
    def snapshot(self) -> int:
        return int(self.row["snapshot_id"])


# The catalog of each dataset by (org, namespace, document, dataset id, document version);
# a version with no catalog of the dataset is not held.
_CATALOGS: TtlCache[tuple[str, str, str, str, int], ServedCatalog] = TtlCache(
    CACHE_S, name="knowledge.facet_dictionary_catalogs", maxsize=1_024
)
# A code's name by (org, namespace, dataset id, snapshot, key slot, value slot, code); None
# for a code the snapshot does not hold.
_NAMES: TtlCache[tuple[str, str, str, int, str, str, str], str | None] = TtlCache(
    CACHE_S, name="knowledge.facet_dictionary_names", maxsize=50_000
)

# A dictionary rule's dataset and columns: what one lookup answers.
type NeedKey = tuple[str, str, str, str]


@dataclass(frozen=True, slots=True)
class DictionaryNeed:
    """The codes one dictionary rule asks a dataset to name."""

    source_uri: str
    dataset_id: str
    key_column: str
    value_column: str
    codes: frozenset[str]

    @property
    def key(self) -> NeedKey:
        return (self.source_uri, self.dataset_id, self.key_column, self.value_column)


def need_key(rule: FacetRule) -> NeedKey:
    """The dataset and columns of a dictionary rule."""
    d = rule.rule
    assert isinstance(d, DictionaryFacet)
    return (d.source_uri, d.dataset_id, d.key_column, d.value_column)


def need(rule: FacetRule, codes: Iterable[str]) -> DictionaryNeed:
    """What a dictionary rule asks for the `codes` its input holds."""
    return DictionaryNeed(*need_key(rule), frozenset(codes))


async def served_catalogs(
    org: str, namespace: str, datasets: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], ServedCatalog | None]:
    """Each (document, dataset id)'s catalog at the version its live document serves now;
    None for one with no served snapshot, or whose document carries a removal entry
    (`documents.live_versions`, `every_reader`): each name is served to every reader of
    the namespace. A document the label condition leaves out for the caller carries one,
    so it answers as missing to every caller. One read of the live versions at every
    call, which no cached catalog skips, and one catalog read per dataset and version
    not cached. That read takes a document that carries a removal entry before its
    condition leaves it out, so in an org that may hold a labelled row the request holds
    its store figures back first (`request_work.withhold_store_parts_in`)."""
    wanted = list(dict.fromkeys(datasets))
    if not wanted:
        return {}
    await request_work.withhold_store_parts_in(org)
    uris = await copy_freshness.served(org, namespace, sorted({u for u, _ in wanted}))
    versions = await documents_store.live_versions(org, namespace, uris, every_reader=True)
    out: dict[tuple[str, str], ServedCatalog | None] = {}
    for uri, dataset_id in wanted:
        catalog = None
        if (version := versions.get(uri)) is not None:
            key = (org, namespace, uri, dataset_id, version)
            if (catalog := _CATALOGS.get(key)) is None:
                rows = await datasets_store.at_version(
                    org, namespace, uri, version, dataset_id=dataset_id
                )
                if rows:
                    catalog = ServedCatalog.of(rows[0])
                    _CATALOGS.put(key, catalog)
        out[(uri, dataset_id)] = catalog
    return out


async def lookup_many(
    org: str, namespace: str, needs: Sequence[DictionaryNeed]
) -> dict[NeedKey, Dictionary | None]:
    """Each need's dataset and columns -> the snapshot read and each code's name (None
    for a code the snapshot does not hold); None for a dataset with no served snapshot
    in `namespace`, or whose key or value column is not a text or number slot. One read
    per dataset of the codes no cache holds, the needs of one dataset and columns joined;
    a dataset and columns no need asks a code of are not read and not answered."""
    codes: dict[NeedKey, set[str]] = {}
    for n in needs:
        if n.codes:
            codes.setdefault(n.key, set()).update(n.codes)
    catalogs = await served_catalogs(org, namespace, ((k[0], k[1]) for k in codes))
    out: dict[NeedKey, Dictionary | None] = {}
    for k, wanted in codes.items():
        uri, dataset_id, key_column, value_column = k
        catalog = catalogs.get((uri, dataset_id))
        key_slot = catalog.slots.get(key_column) if catalog is not None else None
        value_slot = catalog.slots.get(value_column) if catalog is not None else None
        if catalog is None or not key_slot or not value_slot:
            out[k] = None
            continue
        snapshot = catalog.snapshot
        cached = (org, namespace, dataset_id, snapshot, key_slot, value_slot)
        names: dict[str, str | None] = {}
        unread = []
        for code in sorted(wanted):
            hit = _NAMES.get((*cached, code), MISS)
            if hit is MISS:
                unread.append(code)
            else:
                names[code] = hit
        if unread:
            found = await datasets_store.lookup(catalog.row, key_slot, value_slot, unread)
            for code in unread:
                names[code] = found.get(code)
                _NAMES.put((*cached, code), names[code])
        out[k] = Dictionary(snapshot, names)
    return out
