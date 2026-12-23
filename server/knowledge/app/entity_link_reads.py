"""The link-store reads that resolve entity addresses (`server.memory.app.entity_read`)
and feed the entity suggestion pass (`server.memory.app.entity_suggest_pass`). It imports
no link reader, so a link reader may import the entity reads."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Final

from server.core import ch_params
from server.core.repo_base import _CHClient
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
    org: str, alias_keys: Sequence[int], readable: Sequence[str], *, ch: _CHClient | None = None
) -> list[AliasRow]:
    """The live aliases of entity addresses under `alias_keys`, in the `readable`
    namespaces only, bound into the read: a row of a namespace the caller cannot read is
    never read, counted or able to fill a key's bound. At most ENTITY_ALIASES_PER_KEY of
    each key, the first by namespace and canonical address; a key past it is cut there
    and noted (`identity: entity_aliases_capped`). No read for an empty set."""
    rows = await store.entity_aliases_by_key(org, alias_keys, readable, ch=ch)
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
    org: str,
    namespace: str,
    after: tuple[int, str],
    *,
    upto: int,
    limit: int,
    ch: _CHClient | None = None,
) -> list[MentionForm]:
    """The entity addresses the namespace's live `mentions` links name, each with its
    newest version up to `upto`, past `after`, a `(version, address)` position, by
    position, at most `limit`."""
    rows = await store.mention_forms_since(org, namespace, after, upto=upto, limit=limit, ch=ch)
    return [MentionForm(a, v) for a, v in rows]


def _pair_widths(item: tuple[int, tuple[Sequence[int], Sequence[int]]]) -> tuple[int, int]:
    """What one pair adds, at most, to the co-mention read's `keys` and `ends`."""
    keys = [k for side in item[1] for k in set(side)]
    return (
        sum(map(ch_params.rendered_width, keys)),
        sum(ch_params.rendered_width((CO_MENTION_PAIRS_MAX, 2, k)) for k in keys),
    )


async def co_mentions_many(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[Sequence[int], Sequence[int]]],
    *,
    ch: _CHClient | None = None,
) -> list[int]:
    """For each pair of ends, each the address keys it is named by, the namespace's items
    that mention both, capped at `item_links.CO_MENTIONS_MAX`: one read per
    CO_MENTION_PAIRS_MAX pairs, or fewer where their keys outgrow a form field."""
    out = [0] * len(pairs)
    for batch in batched(enumerate(pairs), CO_MENTION_PAIRS_MAX):
        for part in ch_params.chunks_multi(batch, widths=_pair_widths):
            ends = [
                (j, side, k)
                for j, (_, (left, right)) in enumerate(part)
                for side, keys in ((1, left), (2, right))
                for k in sorted(set(keys))
            ]
            counted = await store.co_mentions(org, namespace, ends, pairs=len(part), ch=ch)
            for j, n in counted.items():
                out[part[j][0]] = n
    return out


async def owned_alias_addresses(
    org: str, namespace: str, owners: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[str]]:
    """Each of `owners` (record addresses) -> the addresses of the live aliases it owns in
    the namespace, at most `item_links.ALIASES_READ_MAX`: a retracted alias names none.
    One read per form field's worth of owners."""
    out: dict[str, list[str]] = {}
    for part in ch_params.chunks(sorted({(namespace, o) for o in owners})):
        held = await store.owned_alias_addresses(org, part, ch=ch)
        out |= {owner: sorted(addresses) for (_ns, owner), addresses in held.items()}
    return out


async def context_facets(
    org: str, owners: Sequence[tuple[str, str]], fields: Sequence[str]
) -> Mapping[tuple[str, str], Mapping[str, str]]:
    """`(namespace, source_uri)` of each mentioning item of `owners` -> its one value of
    each of `fields`. The owners are items the caller's links read already admitted, so the
    read adds no reach of its own; an owner with no value or several of a field gives none
    for it."""
    return await document_facets.context_facets(org, owners, fields)
