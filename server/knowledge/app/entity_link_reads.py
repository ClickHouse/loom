"""The link-store reads that resolve entity addresses (`server.memory.app.entity_read`)
and feed the entity suggestion pass (`server.memory.app.entity_suggest_pass`). It imports
no link reader, so a link reader may import the entity reads."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from server.knowledge.store import document_facets
from server.knowledge.store import item_links as store
from server.observability import degradations

CO_MENTION_PAIRS_MAX: Final = 500  # not a setting: the pairs one co-mention read counts


@dataclass(frozen=True, slots=True)
class MentionForm:
    """An entity address a live `mentions` link names, and its newest link version."""

    address: str
    version: int


@dataclass(frozen=True, slots=True)
class AliasRow:
    alias_key: int
    namespace: str
    alias_address: str
    canonical_address: str
    owner_uri: str
    reason: str


async def entity_alias_rows(
    org: str, alias_keys: Sequence[int], readable: Sequence[str]
) -> list[AliasRow]:
    """The live aliases of entity addresses under `alias_keys`, in the `readable`
    namespaces only, bound into the read: a row of a namespace the caller cannot read is
    never read, counted or able to fill a key's bound. At most ENTITY_ALIASES_PER_KEY of
    each key, the first by namespace and canonical address; a key past it is cut there
    and noted (`identity: entity_aliases_capped`). No read for an empty set."""
    rows = await store.entity_aliases_by_key(org, alias_keys, readable)
    held: Counter[int] = Counter()
    out: list[AliasRow] = []
    for r in rows:
        k = int(r["alias_key"])
        held[k] += 1
        if held[k] > store.ENTITY_ALIASES_PER_KEY:
            continue
        out.append(
            AliasRow(
                k,
                str(r["namespace"]),
                str(r["alias_address"]),
                str(r["canonical_address"]),
                str(r["owner_uri"]),
                str(r["reason"]),
            )
        )
    if len(out) < len(rows):
        degradations.partial("identity", "entity_aliases_capped")
    return out


async def mention_forms_since(
    org: str, namespace: str, after_version: int, *, limit: int
) -> list[MentionForm]:
    """The entity addresses the namespace's live `mentions` links written after
    `after_version` name, each with its newest version, oldest first, at most `limit`."""
    rows = await store.mention_forms_since(org, namespace, after_version, limit=limit)
    return [MentionForm(a, v) for a, v in rows]


async def co_mentions_many(
    org: str, namespace: str, pairs: Sequence[tuple[Sequence[int], Sequence[int]]]
) -> list[int]:
    """For each pair of ends, each the address keys it is named by, the namespace's items
    that mention both, capped at `item_links.CO_MENTIONS_MAX`: one read per
    CO_MENTION_PAIRS_MAX pairs."""
    out = [0] * len(pairs)
    for start in range(0, len(pairs), CO_MENTION_PAIRS_MAX):
        part = pairs[start : start + CO_MENTION_PAIRS_MAX]
        ends = [
            (i, side, k)
            for i, (left, right) in enumerate(part)
            for side, keys in ((1, left), (2, right))
            for k in sorted(set(keys))
        ]
        for i, n in (await store.co_mentions(org, namespace, ends, pairs=len(part))).items():
            out[start + i] = n
    return out


async def owned_alias_addresses(
    org: str, namespace: str, owners: Sequence[str]
) -> dict[str, list[str]]:
    """Each of `owners` (record addresses) -> the addresses of the live aliases it owns in
    the namespace, at most `item_links.ALIASES_READ_MAX`: a retracted alias names none."""
    held = await store.owned_alias_addresses(org, [(namespace, o) for o in owners])
    return {owner: sorted(addresses) for (_ns, owner), addresses in held.items()}


async def context_facets(
    org: str, owners: Sequence[tuple[str, str]], fields: Sequence[str]
) -> Mapping[tuple[str, str], Mapping[str, str]]:
    """`(namespace, source_uri)` of each mentioning item of `owners` -> its one value of
    each of `fields`. The owners are items the caller's links read already admitted, so the
    read adds no reach of its own; an owner with no value or several of a field gives none
    for it."""
    return await document_facets.context_facets(org, owners, fields)
