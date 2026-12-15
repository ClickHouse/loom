"""Identity on read: which stored entity names a read treats as one entity.

Two layers make a namespace's identity. The machine layer is the alias map
(`loom.entity_canonical_map`): each name points at one canonical name, its head. The person
layer is the decisions people make (`loom.entity_decisions`): `same`, `different` and
`not_entity`. A read combines the two for the names it gathered and nothing else, so no
combined state is stored anywhere and a revoke is exact (docs/architecture/storage-layout.md).

Pure: the reads live in `server.memory.store.entity_identity`, the gather in
`server.memory.app.identity`."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Literal

from server.memory.domain.graph_quality import identifier_kind, identifier_mismatch

# The decisions a person makes; `upgrade_separated` and `pass_summary` rows are the
# one-time pass's and change no read.
PERSON_KINDS: Final = ("same", "different", "not_entity")
# not a setting: chain hops a read follows from a name to its head
HOPS: Final = 3
# not a setting: the names one read binds for a name's cluster (the entity_filter contract)
READABLE_CAP: Final = 256

# Why the identifier gate keeps two names apart.
GateReason = Literal["digit_runs", "file_paths", "urls", "error_names", "identifiers"]
_GATE_REASONS: Final[dict[str, GateReason]] = {
    "file": "file_paths",
    "url": "urls",
    "error": "error_names",
    "commit": "identifiers",
    "version": "identifiers",
}


def gate_reason(mention: str, canonical: str) -> GateReason | None:
    """Why `identifier_mismatch` refuses the pair: the kind of identifier they name two of,
    or `digit_runs` for two plain names whose digit runs differ; None when it allows it."""
    if not identifier_mismatch(mention, canonical):
        return None
    kind = identifier_kind(mention) or identifier_kind(canonical)
    return _GATE_REASONS[kind] if kind else "digit_runs"


@dataclass(frozen=True, slots=True)
class Decision:
    """A person decision in force. `other` is empty for `not_entity`; `keep` names the
    side of a `same` whose name the cluster shows (`entity` or `other`, `other` when
    empty); `actor` is case-folded."""

    decision_id: str
    kind: str
    entity: str
    other: str
    keep: str
    actor: str
    decided_at: datetime

    def names(self) -> tuple[str, ...]:
        return (self.entity, self.other) if self.other else (self.entity,)

    def display(self) -> str:
        return self.entity if self.keep == "entity" else self.other


@dataclass(frozen=True, slots=True)
class Decisions:
    """The decisions one read fetched, each once, in `(decided_at, decision_id)` order;
    `hidden` maps each name a `not_entity` names to its newest one."""

    ordered: tuple[Decision, ...] = ()
    hidden: Mapping[str, Decision] = field(default_factory=dict)


def decisions(rows: Iterable[Decision]) -> Decisions:
    """The fetched decisions deduplicated by id and ordered."""
    unique = {d.decision_id: d for d in rows}
    ordered = tuple(sorted(unique.values(), key=lambda d: (d.decided_at, d.decision_id)))
    return Decisions(ordered, {d.entity: d for d in ordered if d.kind == "not_entity"})


@dataclass(frozen=True, slots=True)
class MapRow:
    """A name's own newest row of the alias map: `mention` points at `canonical`."""

    mention: str
    canonical: str
    strategy: str = ""
    confidence: float = 1.0
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class Facts:
    """What a read gathered: `forward` maps a name to its own map row (absent: no join,
    or not read), `members` a head to the members its forward map confirms, `degree` a
    name to its summed co-occurrence degree. `capped` when a bound cut the gather."""

    forward: Mapping[str, MapRow] = field(default_factory=dict)
    members: Mapping[str, Sequence[str]] = field(default_factory=dict)
    decisions: Decisions = field(default_factory=Decisions)
    degree: Mapping[str, int] = field(default_factory=dict)
    capped: bool = False


@dataclass(frozen=True, slots=True)
class Cluster:
    """One effective cluster. `names` holds every gathered stored name of it, hidden
    ones included, the display name first and then by degree; `hidden` maps each hidden
    one to its `not_entity`; `same` is the newest `same` in force inside it."""

    display_name: str
    names: tuple[str, ...]
    hidden: Mapping[str, Decision]
    same: Decision | None

    def readable(self, cap: int = READABLE_CAP) -> tuple[str, ...]:
        """The names a read may match, the display name first, at most `cap`."""
        return tuple(n for n in self.names if n not in self.hidden)[:cap]


def _walk(facts: Facts, name: str, hops: int) -> tuple[list[str], bool]:
    """The names a walk from `name` passes, and whether a cycle ended it: it follows
    forward rows, at most `hops` of them, and stops before a row the identifier gate
    refuses. A walk that meets a name already on it ends at the smallest name of that
    cycle, cut back to that name's place, so every name of a cycle a race left reads one
    head."""
    path = [name]
    for _ in range(hops):
        here = path[-1]
        row = facts.forward.get(here)
        if row is None or row.canonical == here or identifier_mismatch(here, row.canonical):
            break
        if row.canonical in path:
            smallest = min(path[path.index(row.canonical) :])
            return path[: path.index(smallest) + 1], True
        path.append(row.canonical)
    return path, False


def walk_end(facts: Facts, name: str, hops: int = HOPS) -> tuple[str, bool]:
    """The last name of the walk `star` folds back, and whether a cycle ended it (the
    last name is then the cycle's smallest)."""
    path, cycle = _walk(facts, name, hops)
    return path[-1], cycle


def star(facts: Facts, name: str, hops: int = HOPS) -> str:
    """The head a read gives `name`: the walk's last name, folded back so each name
    keeps the head of the name it points at unless the identifier gate refuses that pair,
    and is then its own head. For a walk that ends within `hops`, `star(x)` is `x` or
    `star(next(x))`, so `star(star(x)) == star(x)`."""
    path, _cycle = _walk(facts, name, hops)
    head = path[-1]
    for earlier in reversed(path[:-1]):
        if identifier_mismatch(earlier, head):
            head = earlier
    return head


def cut(facts: Facts, names: Iterable[str]) -> dict[str, str]:
    """Each name's head after the flatten and the person cuts: for each `different`, in
    decision order, whose two names read one head, the side that is not the head leaves
    alone (`other` when `entity` is the head, which keeps its other aliases)."""
    flat = {n: star(facts, n) for n in names}

    def head(name: str) -> str:
        return flat.get(name) or star(facts, name)

    for d in facts.decisions.ordered:
        if d.kind != "different" or head(d.entity) != head(d.other):
            continue
        leaving = d.entity if d.entity != head(d.entity) else d.other
        if leaving in flat:
            flat[leaving] = leaving
    return flat


def clusters(facts: Facts, names: Iterable[str]) -> dict[str, Cluster]:
    """The effective cluster of each of `names`: heads after `cut`, joined by each
    `same` in decision order unless a `different` in force would end inside the union
    (a `different` always wins). Hidden names stay in the structure, so the other
    members of a partly hidden cluster stay one cluster."""
    names = list(dict.fromkeys(names))
    flat = cut(facts, names)
    parent: dict[str, str] = {}
    # The far ends of the `different` decisions of each root's members.
    far: dict[str, list[str]] = {}

    def node(name: str) -> str:
        return flat.get(name, name)

    def find(x: str) -> str:
        root = x
        while parent.get(root, root) != root:
            root = parent[root]
        while parent.get(x, x) != root:
            parent[x], x = root, parent[x]
        return root

    ordered = facts.decisions.ordered
    for d in ordered:
        if d.kind == "different":
            far.setdefault(node(d.entity), []).append(d.other)
            far.setdefault(node(d.other), []).append(d.entity)
    for d in ordered:
        if d.kind != "same":
            continue
        a, b = find(node(d.entity)), find(node(d.other))
        if a == b:
            continue
        small, large = (a, b) if len(far.get(a, ())) <= len(far.get(b, ())) else (b, a)
        if any(find(node(y)) == large for y in far.get(small, ())):
            continue
        parent[small] = large
        far.setdefault(large, []).extend(far.pop(small, ()))

    groups: dict[str, list[str]] = {}
    for n in names:
        groups.setdefault(find(node(n)), []).append(n)
    # Each group's newest `same` with both names in it, in one walk of the decisions.
    asked = set(names)
    newest: dict[str, Decision] = {}
    for d in reversed(ordered):
        if d.kind == "same" and d.entity in asked and d.other in asked:
            root = find(node(d.entity))
            if root == find(node(d.other)):
                newest.setdefault(root, d)
    out: dict[str, Cluster] = {}
    for root, group in groups.items():
        cluster = _cluster(facts, group, flat, newest.get(root))
        out.update(dict.fromkeys(group, cluster))
    return out


def _cluster(
    facts: Facts, group: list[str], flat: Mapping[str, str], same: Decision | None
) -> Cluster:
    degree = facts.degree
    inside = set(group)
    hidden = {n: facts.decisions.hidden[n] for n in group if n in facts.decisions.hidden}
    if same is not None:
        display = same.display()
    else:
        # The head of the star with the highest summed degree.
        weight: dict[str, int] = {}
        for n in group:
            head = flat[n] if flat[n] in inside else n
            weight[head] = weight.get(head, 0) + degree.get(n, 0)
        display = min(weight, key=lambda h: (-weight[h], h))
    by_degree = sorted(group, key=lambda n: (-degree.get(n, 0), n))
    if display in hidden:
        display = next((n for n in by_degree if n not in hidden), display)
    names = (display, *(n for n in by_degree if n != display))
    return Cluster(display, names, hidden, same)
