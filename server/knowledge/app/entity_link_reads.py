"""The link-store reads that resolve entity addresses (`server.memory.app.entity_read`)
and feed the entity suggestion pass (`server.memory.app.entity_suggest_pass`). It imports
no link reader, so a link reader may import the entity reads."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import batched
from typing import Final

from server.core import ch_params
from server.core.repo_base import _CHClient
from server.knowledge.store import document_facets
from server.knowledge.store import item_links as store
from server.observability import degradations

CO_MENTION_PAIRS_MAX: Final = 500  # not a setting: the pairs one co-mention read counts
EXAMPLES_PER_KEY: Final = 3  # not a setting: the mentioning items read for one example


@dataclass(frozen=True, slots=True)
class MentionForm:
    """An entity address a live `mentions` link names, and its newest link version."""

    address: str
    version: int


@dataclass(frozen=True, slots=True)
class MentionEnd:
    """A live `mentions` link into an entity address key: the mentioning item, where it is
    stored, and the key."""

    namespace: str
    owner_uri: str
    end_key: int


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
    the namespace, each naming the record itself, at most `item_links.ALIASES_READ_MAX`:
    a retracted alias names none. One read per form field's worth of owners."""
    held = await store.owned_alias_addresses(org, {(namespace, o): [o] for o in owners}, ch=ch)
    return {owner: sorted(addresses) for (_ns, owner), addresses in held.items()}


async def aliases_owned_by(
    org: str, owners: Sequence[tuple[str, str]], *, limit: int
) -> set[tuple[str, str]]:
    """`(namespace, address)` of every address the entity aliases of each owner
    `(namespace, owner_uri)` (a record's address or `decision:<id>`) name it by in the
    owner's namespace, retracted ones too: the alias addresses a person erasure takes as
    the person's there, since mention links name them. More than `limit` past the bound."""
    return await store.entity_aliases_owned(org, owners, limit=limit)


async def alias_targets(
    org: str, keys: Sequence[int], namespaces: Sequence[str] | None, *, per_key: int
) -> dict[tuple[str, int], list[str]]:
    """`(namespace, alias_key)` for each of `keys` a live entity alias names in one of
    `namespaces` (None: every namespace of the org) -> the canonical addresses those
    aliases resolve it to there, at most `per_key`: whose a person erasure's address may
    be in each namespace besides the person's."""
    return await store.entity_alias_targets(org, keys, namespaces, per_key=per_key)


def _ends(rows: Iterable[tuple[str, str, int]]) -> list[MentionEnd]:
    """`rows` as mention ends, each item and key once (two asserters give two rows)."""
    return list(dict.fromkeys(MentionEnd(ns, uri, k) for ns, uri, k in rows))


async def mention_ends(
    org: str, keys: Sequence[int], targets: Sequence[str], *, limit: int
) -> tuple[list[MentionEnd], int]:
    """The items whose live `mentions` links name one of `keys`, as the request's label
    condition over `targets` admits their links, in the link table's key order, and how
    many rows the read served: at most `limit`. The caller passes the namespaces its
    reader reads, whose readable shadows the condition adds (`LinkScope.label_targets`),
    so a mention of a namespace or a label set it cannot read never fills the read."""
    rows = await store.mention_ends(org, keys, targets, limit=limit)
    return _ends(rows), len(rows)


async def mention_examples(
    org: str, keys: Sequence[int], targets: Sequence[str]
) -> dict[int, list[MentionEnd]]:
    """Each of `keys` -> at most EXAMPLES_PER_KEY items that mention it, read as
    `mention_ends` reads, one arm per key so a key many items mention is read only to its
    bound."""
    rows = await store.mention_examples(org, keys, targets, per_key=EXAMPLES_PER_KEY)
    out: dict[int, list[MentionEnd]] = defaultdict(list)
    for end in _ends(rows):
        out[end.end_key].append(end)
    return dict(out)


async def context_facets(
    org: str, owners: Sequence[tuple[str, str]], fields: Sequence[str]
) -> Mapping[tuple[str, str], Mapping[str, str]]:
    """`(namespace, source_uri)` of each mentioning item of `owners` -> its one value of
    each of `fields`. The owners are items the caller's links read already admitted, so the
    read adds no reach of its own; an owner with no value or several of a field gives none
    for it."""
    return await document_facets.context_facets(org, owners, fields)
