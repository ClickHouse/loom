"""A content slice's IVF lists: list ids and centre generations, which slice rows a batch
codes, and the list each code row joins (docs/architecture/content-shards.md#code-rows).
Pure: no I/O.

A slice is a namespace's rows on one shard, and each of its models has a space of its own.
A list id carries its centres' generation in its top 8 bits (`list_id`), so the code rows
of two generations never share a list. A generation is complete once its row with
`complete = 1` is stored, and only the newest complete one is read (`newest_complete`):
generation numbers wrap at 256, and a slice keeps at most two at once, so of two the newer
is the one fewer than 128 steps ahead. A slice with no complete generation has one list,
`UNTRAINED_LIST`. A centre is stored under the list id its code rows carry, at level
`FINE`; a vector joins the list of its nearest centre by dot product (`assign`), and a zero
centre, a list a recompute left empty, takes none unless every centre is zero.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import numpy as np

from server.knowledge.domain.content_batch import WITHDRAWN, StoredHead, version_of

GENERATION_SHIFT: Final = 24
GENERATIONS: Final = 1 << 8
LISTS_PER_GENERATION: Final = 1 << GENERATION_SHIFT
# The level of a list's own centre; the coarse level above it is training's.
FINE: Final = 0
# The one list of a slice with no complete generation.
UNTRAINED_LIST: Final = 0


def list_id(generation: int, index: int) -> int:
    """The id of list `index` of generation `generation`."""
    if not 0 <= generation < GENERATIONS or not 0 <= index < LISTS_PER_GENERATION:
        raise ValueError(f"no list {index} of generation {generation}")
    return generation << GENERATION_SHIFT | index


def generation_of(list_: int) -> int:
    return list_ >> GENERATION_SHIFT


def newer(a: int, b: int) -> bool:
    """Whether generation `a` follows generation `b`."""
    return 0 < (a - b) % GENERATIONS < GENERATIONS // 2


@dataclass(frozen=True)
class Generation:
    """One generation of a slice's centres under a model: whether its complete row is
    stored, and the newest `ins_time` of its rows, which a recomputed centre moves."""

    model: str
    generation: int
    complete: bool
    newest: datetime


def newest_complete(found: Iterable[Generation], model: str) -> Generation | None:
    """The generation of `model`'s space a batch assigns against and a search reads: the
    newest complete one, None for none. An incomplete one is never read."""
    best: Generation | None = None
    for g in found:
        if g.model != model or not g.complete:
            continue
        if best is None or newer(g.generation, best.generation):
            best = g
    return best


@dataclass(frozen=True)
class Centres:
    """A complete generation's fine centres: each one's list id and its vector, its int8
    values times its scale, a row each."""

    generation: int
    lists: np.ndarray  # uint32, one a centre
    vectors: np.ndarray  # float32, one row a centre


def centres_of(generation: int, rows: Sequence[tuple[int, Sequence[int], float]]) -> Centres:
    """`generation`'s centres from their stored (list, int8 values, scale) rows."""
    lists = np.asarray([r[0] for r in rows], dtype=np.uint32)
    if any(generation_of(int(x)) != generation for x in lists):
        raise ValueError(f"a centre of generation {generation} names another's list")
    vectors = np.asarray([r[1] for r in rows], dtype=np.float32).reshape(len(rows), -1)
    vectors *= np.asarray([r[2] for r in rows], dtype=np.float32)[:, None]
    return Centres(generation, lists, vectors)


@dataclass(frozen=True, eq=False)
class ChunkVector:
    """A chunk version's vector of record under a model, as a code row needs it."""

    doc_key: bytes
    content_version: int
    chunk: int
    model: str
    values: np.ndarray  # int8


def assign(centres: Centres | None, values: np.ndarray) -> list[int]:
    """The list of each vector, a row of int8 `values`: its nearest centre's by dot product,
    never a zero centre's, or `UNTRAINED_LIST` for a slice with no complete generation. A
    generation whose centres are all zero, every list emptied by a recompute, gives each
    vector its lowest list. A vector's own scale is the same for every centre, so its int8
    values rank them alike. The writer's batch and every re-list assign with it, so a chunk
    that two of them code against one generation gets one key."""
    rows = np.asarray(values, dtype=np.float32).reshape(len(values), -1)
    if centres is None or not len(centres.lists):
        return [UNTRAINED_LIST] * len(rows)
    filled = centres.vectors.any(axis=1)
    if not filled.any():
        return [int(centres.lists.min())] * len(rows)
    scores = rows @ centres.vectors.T
    scores[:, ~filled] = -np.inf
    return [int(centres.lists[i]) for i in scores.argmax(axis=1)]


def _newest(before: Iterable[StoredHead]) -> dict[tuple[bytes, int], StoredHead]:
    """Each version's newest head; a `withdrawn` one closes a batch that did not land."""
    out: dict[tuple[bytes, int], StoredHead] = {}
    for h in before:
        key = (h.doc_key, h.content_version)
        if h.state != WITHDRAWN and (key not in out or h.head_version > out[key].head_version):
            out[key] = h
    return out


def recoded(
    written: Iterable[Mapping[str, Any]], before: Iterable[StoredHead]
) -> set[tuple[bytes, int]]:
    """The versions a batch codes again from their stored vectors: each one it writes a
    `live` head for whose newest head before the batch was not live (a restore) or named
    another access group (a narrowing or a widening). A new version has no head before its
    batch, and its vectors come with it or with a later batch; a head that keeps the state
    and the group (a label, `hidden_visible`, metadata) codes nothing again."""
    return _recoded(written, _newest(before))


def _recoded(
    written: Iterable[Mapping[str, Any]], newest: Mapping[tuple[bytes, int], StoredHead]
) -> set[tuple[bytes, int]]:
    out: set[tuple[bytes, int]] = set()
    for row in written:
        old = newest.get(version_of(row))
        if row["state"] != "live" or old is None:
            continue
        if old.state != "live" or bytes(old.row["access_group"]) != bytes(row["access_group"]):
            out.add(version_of(row))
    return out


def miscoded(
    written: Iterable[Mapping[str, Any]], before: Iterable[StoredHead]
) -> set[tuple[bytes, int]]:
    """The versions whose code rows a batch that did not land, whose head rows were
    `written`, left under a group their heads (`before`) do not name: those it coded again
    (`recoded`) whose newest head is still live. A version whose head is not live keeps
    them, which no head check passes."""
    newest = _newest(before)
    return {v for v in _recoded(written, newest) if newest[v].state == "live"}


def groups_before(before: Iterable[StoredHead]) -> dict[tuple[bytes, int], bytes]:
    """Each version's access group as its newest head in `before` names it."""
    return {v: bytes(h.row["access_group"]) for v, h in _newest(before).items()}


def group_of(
    written: Iterable[Mapping[str, Any]], before: Iterable[StoredHead]
) -> dict[tuple[bytes, int], bytes]:
    """Each version's access group once the batch lands: the group of the head row the batch
    writes for it, else of its newest head before."""
    found = groups_before(before)
    found.update({version_of(row): bytes(row["access_group"]) for row in written})
    return found


__all__ = [
    "FINE",
    "GENERATIONS",
    "GENERATION_SHIFT",
    "LISTS_PER_GENERATION",
    "UNTRAINED_LIST",
    "Centres",
    "ChunkVector",
    "Generation",
    "assign",
    "centres_of",
    "generation_of",
    "group_of",
    "groups_before",
    "list_id",
    "miscoded",
    "newer",
    "newest_complete",
    "recoded",
]
