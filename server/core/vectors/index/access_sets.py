"""The access sets of an access mirror, and the key ranges of its coded copy a reader's
search reads (docs/architecture/vector-index-methods.md, "Access mirrors").

An access set is one distinct access list among a mirror's documents, named by the set
id of its access keys (`access_set_id`, the one set id of `server/core/set_ids.py`). A
mirror's copy rows (`loom.chunk_ivf`) carry their document's set id in `set_id`, the
column after the model in the copy's sort key, so the sets a reader may hold are key
ranges of the copy, read codes first. `loom.vector_access_sets` holds each set's keys,
each as its hash (`key_hashes`), so a set row names no one, and its copy rows, one row a
set of a mirror; set 0 is the set with no key, which also holds the rows no writer
stamped (a build before this one's, or a copy written before its document's list was
known), and its row holds the mirror's copy rows too.

A set is a reader's when its keys hold one of the reader's candidate keys, the bucket
keys (`owner`, `group`, `email_unicode`, `domain_unicode`) included, so the ranges hold
every row the reader's coarse keys admit; set 0 is every reader's. The ranges only prune:
the per-row access check decides what is served. Past `MAX_SET_RANGES` sets, or past
`vector_access_set_fallback_share` of the mirror's granules, the ranges read about as
much as the whole copy, so the search reads the whole mirror with the per-row check
(`SetRanges.fallback`). So does a mirror its sync turn has not counted yet, which has no
row of set 0: until then its set rows may not name every set its copy rows carry. The
whole mirror is always a correct read.

A derived shadow's copy rows carry their chunk's label set in the same column
(`vi.copy_set_id`), so a search reads the label sets a reader may read there, which the
request's label scope already holds, as key ranges too (`shadow_ranges`), set 0 among
them, and the whole shadow past `MAX_SET_RANGES` sets. One term keeps a read of either
class's copy to those ranges and to the clusters a query routes to within them
(`shadow_ranges_sql`).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from math import ceil
from typing import Any, Final

from server.core import ch_params, set_ids
from server.core.ch import decision_settings, query_tag
from server.core.repo_base import _CHClient, _default_client
from server.settings import settings

# The set id of a set of access keys: the one of `server/core/set_ids.py`, so the id a copy
# row stores has one implementation in Python and one in ClickHouse.
access_set_id = set_ids.set_id
access_set_id_sql = set_ids.set_id_sql


def key_hashes(keys: Iterable[str]) -> list[int]:
    """The hashes a set row holds of the access keys `keys`, sorted and each once: each
    the set id of its key alone, so a set row names no one and a reader's keys meet it
    by their own hashes."""
    return sorted({access_set_id((key,)) for key in keys})


TABLE: Final = "loom.vector_access_sets"
# The migration that creates `TABLE`. No set row is written, and no copy row stamped with a
# set, until every live process runs it: the namespace erasure of a build before it has no
# step for the table, so it would leave an erased mirror's sets.
MIGRATION: Final = 495
# not a setting: past this many sets a reader's ranges are no narrower read than the
# whole mirror, and their parameter grows past what a statement should bind
MAX_SET_RANGES: Final = 1024
# not a setting: `loom.chunk_ivf`'s `index_granularity`, which its migration fixes; the
# fewest rows one key range reads
GRANULE_ROWS: Final = 256

# Each mirror's row of set 0, which a sync turn's count writes with the rows no writer
# stamped and the mirror's copy rows (`total`), read by its key; then the sets whose key
# hashes meet the reader's, with their rows, through the hashes' bloom filter, one more
# than MAX_SET_RANGES of a mirror telling a reader past it. So the read keeps to the
# granules that hold the reader's sets.
_READER_SETS: Final = (
    f"SELECT namespace, set_id, rows, total FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND set_id = 0 "
    f"UNION ALL SELECT namespace, set_id, rows, total FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND set_id != 0 "
    "AND hasAny(key_hashes, {keys:Array(UInt64)}) "
    f"LIMIT {MAX_SET_RANGES + 1} BY namespace"
)
# FINAL reads no skip index without the first. Every version of a set holds the same key
# hashes, those of the keys its id is the hash of, so a granule the filter skips holds no
# version of a matched set, FINAL over the kept granules picks the version it would pick
# over them all, and the exact mode's re-read of the ranges they intersect is not needed.
# Two lists whose keys hash to one id are the exception, and a skipped granule can then
# only add that set to a reader's, which the per-row check covers.
_BLOOM_FINAL: Final = {"use_skip_indexes_if_final": 1, "use_skip_indexes_if_final_exact_mode": 0}


@dataclass(frozen=True)
class SetRanges:
    """The key ranges of one mirror's copy a reader's search reads."""

    # The reader's set ids, set 0 first: the rows no writer stamped are every reader's.
    set_ids: tuple[int, ...]
    # The ranges read about as much as the whole mirror: read it whole, with the
    # per-row check.
    fallback: bool


# A mirror no sync turn has counted: the whole mirror is read.
WHOLE: Final = SetRanges(set_ids=(0,), fallback=True)


def granule_share(set_rows: Iterable[int], total_rows: int) -> float:
    """The share of a mirror's granules the ranges of sets of `set_rows` rows read, of
    its `total_rows`, at most 1: each range one granule more than its rows fill, since
    it can begin inside one."""
    total = max(1, ceil(total_rows / GRANULE_ROWS))
    return min(1.0, sum(ceil(r / GRANULE_ROWS) + 1 for r in set_rows) / total)


def set_ranges(
    sets: Sequence[tuple[int, int]], unstamped: int, total: int, *, cut: float
) -> SetRanges:
    """A reader's ranges of one mirror from its matched `sets` ((set id, rows) each), the
    rows of set 0 (`unstamped`) and the mirror's rows (`total`): the whole mirror past
    `MAX_SET_RANGES` sets or past `cut` of its granules."""
    share = granule_share((unstamped, *(rows for _, rows in sets)), total)
    fallback = len(sets) > MAX_SET_RANGES or share > cut
    return SetRanges((0, *(s for s, _ in sets)), fallback)


async def reader_sets(
    org: str,
    namespaces: Sequence[str],
    reach_keys: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, SetRanges]:
    """The ranges of each mirror of `namespaces` a reader whose candidate keys are
    `reach_keys` reads, from one statement for every mirror; `WHOLE` for a mirror with no
    row of set 0. A decision statement: a cached condition over an older set list would
    leave readable rows out."""
    if not namespaces:
        return {}
    cut = settings.vector_access_set_fallback_share
    params = {"org": org, "nss": sorted(set(namespaces)), "keys": key_hashes(reach_keys)}
    with query_tag("knowledge.mirror.reader_sets"):
        rows = await (ch or _default_client()).query_all(
            _READER_SETS, params=params, settings={**decision_settings(), **_BLOOM_FINAL}
        )
    # Set 0's rows and the mirror's, and the matched sets' (set id, rows), by mirror.
    zero: dict[str, tuple[int, int]] = {}
    matched: defaultdict[str, list[tuple[int, int]]] = defaultdict(list)
    for r in rows:
        ns, set_id, n = str(r["namespace"]), int(r["set_id"]), int(r["rows"])
        if set_id:
            matched[ns].append((set_id, n))
        else:
            zero[ns] = (n, int(r["total"]))
    found: dict[str, SetRanges] = {ns: WHOLE for ns in namespaces}
    for ns, (unstamped, total) in zero.items():
        found[ns] = set_ranges(matched[ns], unstamped, total, cut=cut)
    return found


def range_pairs(ranges: Mapping[str, SetRanges]) -> list[tuple[str, int]]:
    """The (mirror, set id) key ranges of `ranges`, for a statement's typed tuple
    parameter."""
    return [(ns, s) for ns, r in sorted(ranges.items()) for s in r.set_ids]


def shadow_ranges(
    sets: Mapping[str, Sequence[int]], shadows: Iterable[str], *, capped: Collection[str] = ()
) -> tuple[list[tuple[str, int]], list[str]]:
    """The (shadow, set id) key ranges of the coded copy a read of `shadows` reads, by the
    label sets the reader may read in each (`LabelScope.shadows`): set 0, the rows no
    writer stamped, and each set; and the shadows read whole, those past `MAX_SET_RANGES`
    sets and those whose sets the loader could not read whole (`capped`), whose rows the
    read's label condition alone decides. A shadow with no readable set is never read,
    so it is in neither. The ranges only prune: the label condition decides."""
    pairs: list[tuple[str, int]] = []
    whole: list[str] = []
    for shadow in sorted(set(shadows)):
        ids = sets.get(shadow, ())
        if shadow in capped or len(ids) > MAX_SET_RANGES:
            whole.append(shadow)
        elif ids:
            pairs += [(shadow, s) for s in (0, *sorted({int(i) for i in ids}))]
    return pairs, whole


def key_ranges(pairs: Sequence[tuple[str, int]], param: str) -> tuple[str, dict[str, Any]]:
    """The term that keeps a read of a coded copy to the (namespace, set id) key ranges
    `pairs`, typed tuple parameters, which ClickHouse keeps a key condition, and its
    parameters: one named `param` while the pairs fit a form field, else one a field's
    worth each (`ch_params.one_of`), so many readable namespaces near `MAX_SET_RANGES`
    sets each never pass ClickHouse's field limit."""
    return ch_params.one_of(
        "(namespace, set_id)",
        [(ns, int(s)) for ns, s in pairs],
        param,
        of="Tuple(String, UInt64)",
    )


def shadow_ranges_sql(
    pairs: Sequence[tuple[str, int]],
    clusters: Sequence[tuple[str, int, int]],
    params: dict[str, Any],
    *also: str,
) -> str:
    """The term that keeps a read of shadows' coded copy rows to the (shadow, set id) key
    ranges `pairs` (`shadow_ranges`), the (shadow, set id, cluster) ranges `clusters` a
    query routes to within the clustered label sets, and the caller's own terms `also`,
    bound in `params`; '' for none. The ranges only prune: the read's label condition
    decides."""
    terms = []
    if pairs:
        in_ranges, bound = key_ranges(pairs, "shadow_ranges")
        params.update(bound)
        terms.append(in_ranges)
    if clusters:
        in_clusters, bound = ch_params.one_of(
            "(namespace, set_id, cid)",
            [(ns, int(s), int(c)) for ns, s, c in clusters],
            "shadow_clusters",
            of="Tuple(String, UInt64, UInt32)",
        )
        params.update(bound)
        terms.append(in_clusters)
    terms += also
    return f"({' OR '.join(terms)})" if terms else ""
