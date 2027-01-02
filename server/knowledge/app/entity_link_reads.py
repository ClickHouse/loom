"""The link-store reads that resolve entity addresses (`server.memory.app.entity_read`)
and feed the entity suggestion pass (`server.memory.app.entity_suggest_pass`). It imports
no link reader, so a link reader may import the entity reads."""

from __future__ import annotations

import math
import time
from collections import Counter, defaultdict
from collections.abc import (
    Callable,
    Collection,
    Container,
    Coroutine,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from itertools import batched
from typing import Any, Final, Protocol

from server.core import ch_params
from server.core.ch import class_timeout_s
from server.core.repo_base import _CHClient
from server.insights.app import audit_pages
from server.knowledge.store import document_facets
from server.knowledge.store import item_links as store
from server.observability import degradations
from server.settings import settings

CO_MENTION_PAIRS_MAX: Final = 500  # not a setting: the pairs one co-mention read counts
EXAMPLES_PER_KEY: Final = 3  # not a setting: the mentioning items read for one example
# not a setting: the rows a mention read's page past its first reads at least, as many
# as one check of mirrored copies' access lists takes
PAGE_ROWS_MIN: Final = 64
# not a setting: the rows a page of `mention_ends` past its first reads at most, however
# few of the items read so far the check admitted
PAGE_ROWS_MAX: Final = 16_384
# not a setting: the rows of one key a page of `mention_examples` reads at most
EXAMPLE_PAGE_MAX: Final = 1024


class Admit(Protocol):
    """The check a mention read spends its places by (`item_links_read.OwnerCheck`)."""

    async def __call__(self, owners: Collection[tuple[str, str]]) -> Container[tuple[str, str]]:
        """Which of some mentioning items, by `(namespace, owner_uri)`, the reader may
        read."""
        ...

    def targets(self) -> list[str]:
        """The namespaces the read's next page takes the request's label condition over;
        none when no item it would read can be admitted."""
        ...


@dataclass(frozen=True, slots=True)
class MentionForm:
    """An entity address a live `mentions` link names, its newest link version, and the
    hash of the address that orders a window's position (`item_links.MENTION_FORMS_SINCE`)."""

    address: str
    version: int
    hash: int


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
    after: tuple[int, int],
    *,
    upto: int,
    limit: int,
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[MentionForm]:
    """The entity addresses the live `mentions` links of the namespace's items that every
    reader of it reads name (no label set, no removal entry), less the items the term
    `exclude` binds leaves out (`copy_freshness.Withheld.sql`), each with its newest
    version up to `upto`, past `after`, a `(version, hash)` position, by position, at most
    `limit`."""
    rows = await store.mention_forms_since(
        org, namespace, after, upto=upto, limit=limit, exclude=exclude, ch=ch
    )
    return [MentionForm(a, v, h) for a, v, h in rows]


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
    exclude: Callable[[dict[str, Any]], str] | None = None,
    ch: _CHClient | None = None,
) -> list[int]:
    """For each pair of ends, each the address keys it is named by, the namespace's items
    that every reader of it reads (no label set, no removal entry), less those `exclude`
    leaves out as `mention_forms_since` takes it, that mention both, capped at
    `item_links.CO_MENTIONS_MAX`: one read per CO_MENTION_PAIRS_MAX pairs, or fewer where
    their keys outgrow a form field."""
    out = [0] * len(pairs)
    for batch in batched(enumerate(pairs), CO_MENTION_PAIRS_MAX):
        for part in ch_params.chunks_multi(batch, widths=_pair_widths):
            ends = [
                (j, side, k)
                for j, (_, (left, right)) in enumerate(part)
                for side, keys in ((1, left), (2, right))
                for k in sorted(set(keys))
            ]
            counted = await store.co_mentions(
                org, namespace, ends, pairs=len(part), exclude=exclude, ch=ch
            )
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


def _ends(rows: Iterable[store.MentionRow]) -> list[MentionEnd]:
    """`rows` as mention ends, each item and key once (two asserters give two rows)."""
    return list(dict.fromkeys(MentionEnd(r.namespace, r.owner_uri, r.end_key) for r in rows))


async def _check(
    admit: Admit, rows: Iterable[store.MentionRow], admitted: dict[tuple[str, str], bool]
) -> None:
    """Note in `admitted` whether `admit` admits each item of `rows` not asked about yet:
    one call, none when there is no such item."""
    fresh = {(r.namespace, r.owner_uri) for r in rows} - admitted.keys()
    if fresh:
        held = await admit(fresh)
        admitted |= {a: a in held for a in fresh}


async def mention_ends(
    org: str, keys: Sequence[int], admit: Admit, *, limit: int
) -> tuple[list[MentionEnd], bool] | None:
    """The first `limit` items, in the link table's key order, whose live `mentions` links
    name one of `keys` and that `admit` admits, each item and key once, and whether there
    were that many; None when a page would start past the time one caller-shaped read may
    run (`_deadline`), as no part of the rows would answer as the whole does. Each page
    reads the links the request's label condition over `admit.targets()` admits: the
    namespaces the reader reads, whose readable shadows the condition adds
    (`LinkScope.label_targets`), so a mention of a namespace or a label set it cannot read
    is never read. The first page reads `limit` rows; while the items
    admitted fall short and the rows go on, the next page reads on past the last row read:
    the items still wanting times the rows read per item admitted so far (every row read
    per item, with none admitted), between PAGE_ROWS_MIN and PAGE_ROWS_MAX rows. An item
    `admit` refuses, such as a mirrored copy whose access list leaves the reader out, takes
    no place: the list and the flag are those of a read where it does not exist. Each
    page's statement and check run unseen (`audit_pages.unseen`), so the pages an item
    refused costs count in no part of the request's work, its ledger row or its cost; only
    its time grows, and a check that could not verify its refusal still marks the answer
    the server's."""
    out: dict[MentionEnd, None] = {}
    admitted: dict[tuple[str, str], bool] = {}
    page, after, read = limit, None, 0
    deadline = _deadline()
    while targets := admit.targets():
        if after is not None and not _in_time(deadline):
            return None
        rows = await audit_pages.unseen(
            _checked(
                store.mention_ends(org, keys, targets, limit=page, after=after), admit, admitted
            )
        )
        read += len(rows)
        out |= dict.fromkeys(e for e in _ends(rows) if admitted[(e.namespace, e.owner_uri)])
        if len(out) >= limit or len(rows) < page:
            break
        page, after = _page_rows(limit - len(out), read, len(out)), rows[-1]
    ends = list(out)[:limit]
    return ends, len(ends) >= limit


async def _checked(
    page: Coroutine[Any, Any, list[store.MentionRow]],
    admit: Admit,
    admitted: dict[tuple[str, str], bool],
) -> list[store.MentionRow]:
    """The rows `page` reads, each of their items checked once (`_check`)."""
    rows = await page
    await _check(admit, rows, admitted)
    return rows


def _page_rows(wanting: int, read: int, admitted: int) -> int:
    """The rows of `mention_ends`' next page: the items still `wanting` times the rows
    `read` per item `admitted` so far (every row read per item, with none admitted),
    between PAGE_ROWS_MIN and PAGE_ROWS_MAX."""
    estimate = math.ceil(wanting * read / max(admitted, 1))
    return min(max(estimate, PAGE_ROWS_MIN), PAGE_ROWS_MAX)


def _clock() -> float:
    """The clock a mention read's pages are timed by."""
    return time.monotonic()


def _deadline() -> float | None:
    """When a mention read's pages must have ended: the time one caller-shaped read may run
    from now (`ch_caller_shaped_max_execution_s`, else the read class's timeout); None
    with no ceiling."""
    ceiling_s = settings.ch_caller_shaped_max_execution_s or class_timeout_s("read")
    return _clock() + ceiling_s if ceiling_s > 0 else None


def _in_time(deadline: float | None) -> bool:
    """Whether a page may start before `deadline`."""
    return deadline is None or _clock() <= deadline


def _example_pages() -> Iterator[int]:
    """The rows of each key the pages of `mention_examples` read: EXAMPLES_PER_KEY, then
    PAGE_ROWS_MIN, then twice the page before, up to EXAMPLE_PAGE_MAX."""
    yield EXAMPLES_PER_KEY
    size = PAGE_ROWS_MIN
    while True:
        yield size
        size = min(2 * size, EXAMPLE_PAGE_MAX)


async def mention_examples(
    org: str, keys: Sequence[int], admit: Admit
) -> tuple[dict[int, MentionEnd], bool]:
    """Each of `keys` -> the first item in key order that mentions it and that `admit`
    admits, read as `mention_ends` reads, and whether every key's read ended; a key no
    such item mentions is absent, as is one still reading when a page would start past
    the time `mention_ends`' pages may run, which ends the read with False. The first
    page reads EXAMPLES_PER_KEY rows of each key, one arm per key so a key many items
    mention is read only to its bound; a key none of whose rows `admit` admits and whose
    rows go on reads on past its last row, PAGE_ROWS_MIN rows the first page past them and
    twice the page before each page after, up to EXAMPLE_PAGE_MAX, so an item `admit`
    refuses takes no key's place. Its pages run unseen, as `mention_ends`' do."""
    out: dict[int, MentionEnd] = {}
    admitted: dict[tuple[str, str], bool] = {}
    after: dict[int, store.MentionRow] = {}
    pending, pages = sorted(set(keys)), _example_pages()
    deadline = _deadline()
    while pending and (targets := admit.targets()):
        if after and not _in_time(deadline):
            return out, False
        per_key = next(pages)
        rows = await audit_pages.unseen(
            _checked(
                store.mention_examples(org, pending, targets, per_key=per_key, after=after),
                admit,
                admitted,
            )
        )
        # The arms of one statement may send their rows in any order.
        by_key: dict[int, list[store.MentionRow]] = defaultdict(list)
        for r in sorted(rows, key=lambda r: r.place):
            by_key[r.end_key].append(r)
        going = []
        for k in pending:
            held = by_key.get(k, [])
            first = next((r for r in held if admitted[(r.namespace, r.owner_uri)]), None)
            if first is not None:
                out[k] = MentionEnd(first.namespace, first.owner_uri, k)
            elif len(held) >= per_key:
                after[k] = held[-1]
                going.append(k)
        pending = going
    return out, True


async def context_facets(
    org: str, owners: Sequence[tuple[str, str]], fields: Sequence[str]
) -> Mapping[tuple[str, str], Mapping[str, str]]:
    """`(namespace, source_uri)` of each mentioning item of `owners` -> its one value of
    each of `fields`. The owners are items the caller's links read already admitted, so the
    read adds no reach of its own; an owner with no value or several of a field gives none
    for it."""
    return await document_facets.context_facets(org, owners, fields)
