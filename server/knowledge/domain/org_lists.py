"""An org's IVF lists for whole-org content searches
(docs/architecture/content-shards.md#org-lists). Pure: no I/O.

An org's centre set under a model is one generation at a time of lists over every
namespace of the org, kept on the cell's ClickHouse (`loom.content_org_lists`), each row
at a `level`: the top and middle levels of a three-level tree, each list's exact Int64 sums
of its members' int8 vectors with their count (`FINE`), and the records that make the sums
exact. A list id carries its generation in its top 8 bits, as a slice's do
(`vector_lists.list_id`), and the lists under one middle node have consecutive ids, so a
node's lists are one range.

A list's members are the rows its generation's re-list of each namespace on each shard
placed (`summed` on the shard's `vector_codes_org` row): later writes join the list nearest
them and add nothing, and the 2x retraining bounds the drift. The masking pass adds the
members of a shard's re-listed namespaces a range of lists at a time, in list order, and
subtracts the members its delete takes before it runs, with integer arithmetic, so a sum
holds its remaining members exactly (`add_rows`).

A row joins a list through the tree: the `beam` best top nodes by dot product, the `beam`
best middle nodes under them (`beam_mids`), then the nearest list under those (`nearest`).
A search takes its lists the same way, under enough middle nodes to hold twice its probes
(`probed`), when the rows the caller reads are at least
`knowledge_content_org_lists_min_share` of the org's (`takes_org_arm`).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, NamedTuple

import numpy as np

from server.core.vectors.index import ivf
from server.knowledge.domain import vector_lists
from server.knowledge.domain.vector_lists import GENERATION_SHIFT, list_id

# The levels of a `loom.content_org_lists` row.
# A list's sums and member count, which the masking pass adds and subtracts.
FINE: Final = 0
# A middle node: its centre, its top node (`parent`) and its lists' id range.
MID: Final = 1
# A top node: its centre.
TOP: Final = 2
# A generation's own row: its list count, its vectors' width and the rows it was trained
# on. Writers code into every generation with this row, at most two.
GENERATION: Final = 3
# A namespace on a shard (`shard`, `ns_id`) whose re-list of the generation ended, with
# the rows it placed (`rows`): the masking pass adds them.
RELISTED: Final = 4
# How far a masking run's sum (`run`) of the re-listed namespaces of a shard got (`shard`):
# their members in every list below the list id `list` are in the sums, `rows` of them from
# this record's range.
SUMMED: Final = 5
# A re-listed namespace on a shard whose members are all in the sums: a whole-org search
# reads the org's lists for it there.
COVERED: Final = 6
# The org's last count of its code rows on a shard (`rows`).
COUNT: Final = 7
# A generation whose swept namespaces still serving its model are covered (`SWEPT`):
# writers join its sums' centres.
COMPLETE: Final = 8
# A version's members on a shard, subtracted from the sums (`ns_id`, `doc_key`,
# `content_version`).
SUBTRACTED: Final = 9
# A list's trained centre, which writers join and searches probe until its generation is
# complete.
CENTRE: Final = 10
# A re-listed namespace on a shard that a masking run's sum (`run`) adds: its members are in
# the sums below the sum's `SUMMED` records.
SUMMING: Final = 11
# A namespace on a shard serving the model when the generation's first re-list of every
# serving namespace ended: the generation is complete once those still serving it are
# covered, and one placed later waits for none.
SWEPT: Final = 12

# The head states whose `vector_codes_org` rows the masking pass deletes
# (`census.CONTENT_MASKS`): a deleted version keeps its org rows, as its vectors, since a
# restore can make it live again between the pass's subtraction and its delete.
GONE: Final = ("superseded", "erased", "withdrawn")


class SummedVersion(NamedTuple):
    """A version on a shard whose summed rows, if it has any, leave the sums. `rows` only
    cuts the pages the sums lose them in: the version's summed rows when the masking pass
    deletes them, or its vectors in the page when its namespace retires the model."""

    org_id: int
    model: str
    ns_id: int
    doc_key: bytes
    content_version: int
    rows: int


def generation_of(list_: int) -> int:
    return list_ >> GENERATION_SHIFT


def range_span(*, page_rows: int, list_rows: int) -> int:
    """The lists of one range the masking pass adds a shard's members by: about a page of
    members at `list_rows` members a list."""
    return max(1, page_rows // max(1, list_rows))


def takes_org_arm(*, readable_rows: int, org_rows: int, min_share: float) -> bool:
    """Whether a whole-org search reads the org's lists: when the rows the caller reads
    (`readable_rows`) are at least `min_share` of the org's. Below it the org's lists would
    scan more rows the caller does not read than the namespaces' own lists scan."""
    return org_rows > 0 and readable_rows >= min_share * org_rows


# -- the tree ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tree:
    """A generation's tree: unit centres of its top nodes, its middle nodes with each one's
    top node, and its lists in id order with each one's middle node (non-decreasing), and
    the sample rows each list holds."""

    top: np.ndarray  # float32, a unit row a top node
    mid: np.ndarray  # float32, a unit row a middle node
    mid_parent: np.ndarray  # int64, each middle node's top node
    leaves: np.ndarray  # float32, a unit row a list
    leaf_parent: np.ndarray  # int64, each list's middle node, non-decreasing
    rows: np.ndarray  # int64, each list's sample rows


def level_counts(lists: int) -> tuple[int, int]:
    """The top and middle nodes above `lists` lists: about the cube root of their number
    and its square, so each node holds about as many children at each level."""
    top = max(1, round(lists ** (1 / 3)))
    mid = max(top, min(lists, round(lists ** (2 / 3))))
    return top, mid


def _weighted(children: np.ndarray, weights: np.ndarray, parents: np.ndarray, n: int) -> np.ndarray:
    """`n` unit centres, each the mean of its children (`parents`) weighted by `weights`."""
    sums = np.zeros((n, children.shape[1]), dtype=np.float64)
    weighted = ivf.unit_rows(children).astype(np.float64) * weights.astype(np.float64)[:, None]
    np.add.at(sums, parents, weighted)
    return ivf.unit_rows(sums)


def _cluster(
    rows: np.ndarray, weights: np.ndarray, count: int, seed: int, stop: Callable[[], None]
) -> tuple[np.ndarray, np.ndarray]:
    """`rows` in `count` clusters by spherical k-means: each row's cluster, and each
    cluster's unit centre, the weighted mean of its rows."""
    count = max(1, min(count, len(rows)))
    found = ivf.train(rows, count, seed=seed, deadline=math.inf, stop=stop)
    labels = ivf.assign(rows, found.centroids, np.arange(len(found.centroids), dtype=np.uint32))
    labels = labels.astype(np.int64)
    return labels, _weighted(rows, weights, labels, len(found.centroids))


def build_tree(
    sample: np.ndarray,
    lists: int,
    *,
    min_rows: int,
    seed: int,
    stop: Callable[[], None] = ivf.going_on,
) -> Tree:
    """A tree from `sample`, rows of the org's int8 vectors: its lists by spherical k-means,
    each list of fewer than `min_rows` sample rows merged into its nearest
    (`vector_lists.train`), its middle nodes by k-means of the lists and its top nodes by
    k-means of the middle nodes, each weighted by the sample rows under it. The lists are
    numbered in tree order, so a middle node's lists are consecutive. Deterministic for a
    seed."""
    trained = vector_lists.train(sample, lists, min_rows=min_rows, seed=seed, stop=stop)
    fine, rows = trained.fine, trained.rows
    top_n, mid_n = level_counts(len(fine))
    leaf_mid, mid = _cluster(fine, rows, mid_n, seed, stop)
    mid_rows = np.bincount(leaf_mid, minlength=len(mid))
    mid_top, top = _cluster(mid, mid_rows, top_n, seed, stop)
    # Tree order: by top node, then middle node, so a middle node's lists are one range and
    # a top node's middle nodes are adjacent.
    mid_order = np.lexsort((np.arange(len(mid)), mid_top))
    mid_rank = np.empty(len(mid), dtype=np.int64)
    mid_rank[mid_order] = np.arange(len(mid))
    leaf_order = np.lexsort((np.arange(len(fine)), mid_rank[leaf_mid]))
    return Tree(
        top=top.astype(np.float32),
        mid=mid[mid_order].astype(np.float32),
        mid_parent=mid_top[mid_order],
        leaves=fine[leaf_order].astype(np.float32),
        leaf_parent=mid_rank[leaf_mid][leaf_order],
        rows=rows[leaf_order].astype(np.int64),
    )


def mid_ranges(leaf_parent: np.ndarray, mids: int) -> list[tuple[int, int]]:
    """Each middle node's lists as an index range [first, first + count)."""
    counts = np.bincount(leaf_parent, minlength=mids)
    firsts = np.concatenate([[0], np.cumsum(counts)[:-1]])
    return [(int(f), int(c)) for f, c in zip(firsts, counts, strict=True)]


@dataclass(frozen=True)
class Upper:
    """A generation's upper levels as a writer or a search reads them: the top nodes' unit
    centres, the middle nodes' with each one's top node, and each middle node's lists as a
    list id range (first list id, count)."""

    generation: int
    lists: int
    top: np.ndarray  # float32
    mid: np.ndarray  # float32
    mid_parent: np.ndarray  # int64
    mid_lists: list[tuple[int, int]]


@dataclass(frozen=True)
class Leaves:
    """Lists of one generation with their centres: each list's id and unit centre, zero
    for a list no member holds, which no row joins."""

    lists: np.ndarray  # int64 list ids
    centres: np.ndarray  # float64 unit rows


def join_leaves(parts: Sequence[Leaves]) -> Leaves:
    """Lists of one generation read in parts, in one."""
    parts = [p for p in parts if len(p.lists)]
    if not parts:
        return Leaves(np.zeros(0, dtype=np.int64), np.zeros((0, 0)))
    return Leaves(
        np.concatenate([p.lists for p in parts]), np.concatenate([p.centres for p in parts])
    )


def centres_from_sums(sums: np.ndarray, members: np.ndarray) -> np.ndarray:
    """Each list's centre from its exact sums: the unit mean of its members, zero for a list
    with none."""
    out = ivf.unit_rows(sums.astype(np.float64))
    out[np.asarray(members) <= 0] = 0.0
    return out


def _best(scores: np.ndarray, k: int) -> np.ndarray:
    """The indexes of the `k` best of `scores`, best first, equal scores by index."""
    k = min(k, len(scores))
    order = np.lexsort((np.arange(len(scores)), -scores))
    return order[:k]


def beam_mids(upper: Upper, row: np.ndarray, *, beam: int, wanted_lists: int = 0) -> list[int]:
    """The middle nodes a row is looked up under: the `beam` best top nodes by dot product,
    then the best middle nodes under them, `beam` of them and enough to hold
    `wanted_lists` lists and one at least, while any is left."""
    v = np.asarray(row, dtype=np.float64)
    tops = set(_best(upper.top.astype(np.float64) @ v, beam).tolist())
    under = [i for i in range(len(upper.mid)) if int(upper.mid_parent[i]) in tops]
    scores = upper.mid[under].astype(np.float64) @ v
    out: list[int] = []
    held = 0
    for at in _best(scores, len(under)):
        out.append(under[int(at)])
        held += upper.mid_lists[under[int(at)]][1]
        if len(out) >= beam and held >= max(1, wanted_lists):
            break
    return out


def lists_under(upper: Upper, mids: Sequence[int]) -> list[int]:
    """The list ids under `mids`."""
    return [first + j for m in mids for first, count in [upper.mid_lists[m]] for j in range(count)]


def nearest(leaves: Leaves, values: np.ndarray, allowed: Sequence[Sequence[int]]) -> list[int]:
    """Each row's nearest list by dot product among the lists `allowed` names for it, never
    a zero centre's unless every allowed one is zero, then the lowest allowed list."""
    at = {int(x): i for i, x in enumerate(leaves.lists)}
    out = []
    for row, ids in zip(np.asarray(values, dtype=np.float64), allowed, strict=True):
        idx = [at[i] for i in sorted(ids) if i in at]
        if not idx:
            raise ValueError("a row has no list to join")
        centres = leaves.centres[idx]
        filled = centres.any(axis=1)
        if not filled.any():
            out.append(int(leaves.lists[idx[0]]))
            continue
        scores = centres @ row
        scores[~filled] = -np.inf
        out.append(int(leaves.lists[idx[int(scores.argmax())]]))
    return out


def probed(leaves: Leaves, allowed: Sequence[int], query: np.ndarray, *, probes: int) -> list[int]:
    """The `probes` lists a search reads: the best by dot product with `query` among the
    lists `allowed`, never a zero centre's, in id order."""
    wanted = set(allowed)
    keep = [i for i, x in enumerate(leaves.lists) if int(x) in wanted and leaves.centres[i].any()]
    if not keep:
        return []
    scores = leaves.centres[keep] @ np.asarray(query, dtype=np.float64)
    return sorted(int(leaves.lists[keep[int(i)]]) for i in _best(scores, probes))


# -- the sums ------------------------------------------------------------------------------


def add_rows(
    sums: dict[int, np.ndarray],
    members: dict[int, int],
    lists: Sequence[int],
    values: np.ndarray,
    *,
    sign: int = 1,
) -> None:
    """Add each int8 row of `values` to its list's Int64 sums in `sums`, and count it in
    `members`, times `sign`: 1 for the rows a re-list placed, -1 for erased ones. Integer
    arithmetic, so a row added and subtracted leaves no trace."""
    rows = np.asarray(values, dtype=np.int64).reshape(len(lists), -1)
    for list_, row in zip(lists, rows, strict=True):
        held = sums.get(list_)
        sums[list_] = sign * row if held is None else held + sign * row
        members[list_] = members.get(list_, 0) + sign


__all__ = [
    "CENTRE",
    "COMPLETE",
    "COUNT",
    "COVERED",
    "FINE",
    "GENERATION",
    "GONE",
    "MID",
    "RELISTED",
    "SUBTRACTED",
    "SUMMED",
    "SUMMING",
    "TOP",
    "Leaves",
    "SummedVersion",
    "Tree",
    "Upper",
    "add_rows",
    "beam_mids",
    "build_tree",
    "centres_from_sums",
    "generation_of",
    "join_leaves",
    "level_counts",
    "list_id",
    "lists_under",
    "mid_ranges",
    "nearest",
    "probed",
    "range_span",
    "takes_org_arm",
]
