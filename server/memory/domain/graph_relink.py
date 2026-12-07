"""The relink pass's pure parts: where a sweep stands (its cursor) and the row links it
plans for the facts it finds without one."""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import NamedTuple

from server.memory.domain import triples_follow_rows as tfr

WORKER = "graph_relink"

# The legs of one namespace, in the order a sweep runs them.
TRIPLE_KEYS, PAIR_KEYS, CARRIED = "triple_keys", "pair_keys", "carried"
LEGS = (TRIPLE_KEYS, PAIR_KEYS, CARRIED)

# The hash of a link that says a row's key named a fact the row does not hold now.
NO_VALUE = ""

# The longest cursor the status row keeps (`pass_context.MAX_CURSOR`).
MAX_CURSOR = 512  # not a setting: the width the status row stores


@dataclass(frozen=True)
class Cursor:
    """Where the pass stands: the sweeps over every namespace it has finished, and in
    the sweep under way the namespace it is in, the leg of that namespace and the last
    key that leg read. Every namespace that sorts before (`org`, `namespace`) is done."""

    sweeps: int = 0
    org: str = ""
    namespace: str = ""
    leg: str = TRIPLE_KEYS
    after: tuple[str, ...] = ()

    def passed(self, org: str, namespace: str) -> bool:
        """Whether a first sweep has gone past the namespace."""
        return self.sweeps > 0 or (org, namespace) < (self.org, self.namespace)

    def text(self) -> str:
        """The cursor as the status row stores it. A key too long to store is left out:
        the next pass reads that leg of the namespace from its start again."""
        where = [self.sweeps, self.org, self.namespace]
        for parts in ([*where, self.leg, list(self.after)], [*where, self.leg, []], where):
            text = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
            if len(text) <= MAX_CURSOR:
                return text
        return json.dumps([self.sweeps])

    @classmethod
    def parse(cls, text: str) -> Cursor:
        """The cursor `text` stores; the start of a first sweep for none, or for one
        this class did not write."""
        try:
            parts = json.loads(text)
        except ValueError:
            return cls()
        if not isinstance(parts, list) or not parts or not isinstance(parts[0], int):
            return cls()
        sweeps = max(parts[0], 0)
        if len(parts) < 3 or not all(isinstance(p, str) for p in parts[1:3]):
            return cls(sweeps)
        leg = parts[3] if len(parts) > 3 and parts[3] in LEGS else TRIPLE_KEYS
        after = parts[4] if len(parts) > 4 and isinstance(parts[4], list) else []
        return cls(sweeps, parts[1], parts[2], leg, tuple(str(a) for a in after))


class Candidate(NamedTuple):
    """A fact a row lacks a link for: the row, its writer, the hash of the value it
    holds now, the triple or the pair, and the memory key whose link names the fact
    (empty for a fact found by the row's own links)."""

    memory_id: str
    user_id: str
    content_sha256: str
    fact: tuple[str, ...]
    memory_key: str = ""


class PairLink(NamedTuple):
    """A link to write between a row's value and a pair of entities."""

    memory_id: str
    content_sha256: str
    user_id: str
    pair: tuple[str, str]


def _triple(candidate: Candidate) -> tfr.Triple:
    subject, relation, obj = candidate.fact
    return (subject, relation, obj)


def key_triple_links(
    candidates: Iterable[Candidate], held: Mapping[tfr.Triple, Collection[str]]
) -> list[tfr.RowLink]:
    """A link for each triple a row's key names and no link of the row does. `held`
    maps a triple to the ids of the rows that hold it now. A row that holds it is linked
    at its current value, as the triple plane links a row to a triple it did not state
    for that value (`inferred`), so the row still reads as one whose extractor linked
    nothing. A row that does not is linked at no value."""
    return sorted(
        {
            tfr.RowLink(c.memory_id, c.content_sha256, c.user_id, _triple(c), True)
            if c.memory_id in held.get(_triple(c), ())
            else tfr.RowLink(c.memory_id, NO_VALUE, c.user_id, _triple(c), False)
            for c in candidates
        }
    )


def held_triple_links(
    candidates: Iterable[Candidate], held: Mapping[tfr.Triple, Collection[str]]
) -> list[tfr.RowLink]:
    """A link at the row's current value for each triple it links only at another value
    and holds now by its key's link (`held`, as `key_triple_links` reads it)."""
    return sorted(
        {
            tfr.RowLink(c.memory_id, c.content_sha256, c.user_id, _triple(c), True)
            for c in candidates
            if c.memory_id in held.get(_triple(c), ())
        }
    )


def key_pair_links(
    candidates: Iterable[Candidate], held: Collection[tuple[str, str, str]]
) -> list[PairLink]:
    """A link for each pair a row's key names and no link of the row does: at the row's
    current value when the row holds the pair now (`held`: memory_id, entity_a,
    entity_b), at no value otherwise."""
    return sorted(
        {
            PairLink(
                c.memory_id,
                c.content_sha256 if (c.memory_id, *c.fact) in held else NO_VALUE,
                c.user_id,
                (c.fact[0], c.fact[1]),
            )
            for c in candidates
        }
    )


def rows_to_complete(
    candidates: Iterable[Candidate], held: Collection[tuple[str, str, str]]
) -> set[str]:
    """The rows that hold one of their candidate pairs now. A row's first link at its
    current value makes it a row with links of its own, which holds only what it
    links, so every pair such a row holds is linked in the insert that links the first."""
    return {c.memory_id for c in candidates if (c.memory_id, *c.fact) in held}


def batches(links: list[PairLink], size: int) -> list[list[PairLink]]:
    """`links` (sorted by row) cut into inserts of about `size`, never between two links
    of one row."""
    out: list[list[PairLink]] = []
    for link in links:
        same_row = bool(out) and out[-1][-1].memory_id == link.memory_id
        if out and (same_row or len(out[-1]) < size):
            out[-1].append(link)
        else:
            out.append([link])
    return out
