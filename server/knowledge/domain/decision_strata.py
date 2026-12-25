"""Decision strata: gold decisions, their free checks, the quote-position matcher and the
quality figures with their intervals.

A mined decision matches a gold decision when one of its quotes lies in one of the gold
decision's support spans, counted in the item's own turns; no model grades. Gold holds
references only (spans, a date), so no label holds an item's words. The public stratum
(`bench/decision_strata.py`) and a deployment stratum score through this one module.

Coordinates. A span names a 1-based turn of the item's turn map and characters [start, end)
of that turn's text, or the whole turn (start == end == -1, for a person: its speaker), or,
for an item with no turn map, characters of its whole text (turn 0). A server's turn ids are
never compared with these: a server turn is a run of one speaker, so its ids shift.

Gold decisions that state one decision on several items of a set are one group (the closure
of `same_as`). Decisions join into one only within one scope, so a group's gold decisions in
one scope are one gold decision there: a mined decision pairs with that whole unit, and a
second mined decision on it is a split, counted wrong for precision.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from itertools import combinations
from typing import Any, Final, Literal, cast

from server.core.decision_origins import STRATUM_ORIGINS
from server.knowledge.domain.discussion import Turn
from server.tracker.domain.test_signal import wilson_interval

Origin = Literal["meeting", "chat", "email", "issue", "document"]  # == STRATUM_ORIGINS
FigureState = Literal["pass", "fail", "not_measured", "too_few"]

# not a setting: the quality gate for mined decisions (methodology "Decision strata").
# Decision precision compares its Wilson lower bound; every other figure its point estimate.
GATE: Final[Mapping[str, float]] = {
    "decision_precision": 0.85,
    "decision_recall": 0.60,
    "maker_precision": 0.90,
    "owner_precision": 0.90,
    "owner_recall": 0.60,
    "due_precision": 0.90,
    "lineage_precision": 0.90,
    "lineage_recall": 0.70,
}
FIGURE_KEYS: Final = tuple(GATE)
PRECISION_KEYS: Final = (
    "decision_precision",
    "maker_precision",
    "owner_precision",
    "due_precision",
    "lineage_precision",
)
# not a setting: per origin, the fewest gold owners and same-decision item pairs a checked
# public stratum holds, so its owner and lineage recall are measured on every origin
RECALL_MINIMUM: Final = 30
SUPPORT_MAX: Final = 8  # not a setting: the spans one gold decision's support holds at most

_REF: Final = re.compile(r"[a-z0-9_-]{1,40}")
_GOLD_KEYS: Final = frozenset({"ref", "item", "support", "maker", "owner", "due", "same_as"})
_SPAN_KEYS: Final = frozenset({"turn", "start", "end"})


@dataclass(frozen=True, slots=True)
class Span:
    turn: int = 0  # 1-based turn of the item's turn map; 0: the item has no turn map
    start: int = -1  # [start, end) characters of the turn's text, or of the item's text at turn 0
    end: int = -1  # start == end == -1 with turn > 0: the whole turn

    @property
    def whole_turn(self) -> bool:
        return self.turn > 0 and self.start == -1

    def overlaps(self, other: Span) -> bool:
        """Same turn and either is the whole turn or the character ranges intersect."""
        if self.turn != other.turn:
            return False
        if self.whole_turn or other.whole_turn:
            return True
        return self.start < other.end and other.start < self.end


@dataclass(frozen=True, slots=True)
class Pointer:
    """A span of another item of the same set that states the same decision."""

    item: str
    span: Span


@dataclass(frozen=True, slots=True)
class GoldDecision:
    ref: str  # [a-z0-9_-]{1,40}, unique within the gold set
    item: str
    support: tuple[Span, ...]  # 1..8: where the item states or confirms the decision
    maker: Span | None = None  # where it names who decided; a whole turn means its speaker
    owner: Span | None = None  # where it names who carries it out
    due: date | None = None  # the due date it states, resolved to a calendar date
    same_as: tuple[Pointer, ...] = ()


@dataclass(frozen=True, slots=True)
class Item:
    id: str
    origin: Origin
    set_id: str  # '' for an item alone
    scope: str  # decisions join into one only within one scope
    turn_chars: tuple[int, ...]  # characters of each turn; (len(text),) with no turn map
    turns: bool  # whether the item has a turn map


@dataclass(frozen=True, slots=True)
class MinedDecision:
    id: str
    origin: str
    quotes: tuple[tuple[str, Span], ...]  # (item id, span) of each quote on an item of the set
    maker: str = ""  # as served; '' when not stated
    owner: str = ""
    due: date | None = None


@dataclass(frozen=True, slots=True)
class Matching:
    # (mined id, gold ref): each mined decision with the gold decisions it quotes of the one
    # gold decision (a group within a scope) it pairs with; one to one at that level
    pairs: tuple[tuple[str, str], ...]
    split: tuple[str, ...]  # mined ids whose gold decision another mined decision holds
    unmatched: tuple[str, ...]  # mined ids that quote no gold decision's support
    missed: tuple[str, ...]  # gold refs no mined decision pairs with


@dataclass(frozen=True, slots=True)
class Figure:
    key: str
    hits: int
    n: int
    value: float | None
    ci: tuple[float, float] | None
    state: FigureState = "not_measured"


# --- gold as JSON ---------------------------------------------------------------------------


def _no_unknown(obj: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(set(obj) - allowed)
    if unknown:
        raise ValueError(f"{where}{unknown[0]}: unknown field")


def _int(obj: Mapping[str, Any], key: str, where: str, default: int) -> int:
    value = obj.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{where}.{key}: needs an integer")
    return value


def span_from_json(obj: Any, where: str) -> Span:
    """A span from `{"turn", "start", "end"}`, each key optional (`{"turn": 3}` is the whole
    turn); ValueError("<field>: <problem>") on a malformed one."""
    if not isinstance(obj, Mapping):
        raise ValueError(f"{where}: needs an object of turn, start and end")
    _no_unknown(obj, _SPAN_KEYS, f"{where}.")
    span = Span(
        _int(obj, "turn", where, 0), _int(obj, "start", where, -1), _int(obj, "end", where, -1)
    )
    if span.turn < 0:
        raise ValueError(f"{where}.turn: needs 0 or more")
    if span.start == span.end == -1:
        if span.turn == 0:
            raise ValueError(f"{where}: a whole turn needs a turn")
    elif not 0 <= span.start < span.end:
        raise ValueError(f"{where}: needs 0 <= start < end, or neither for a whole turn")
    return span


def span_to_json(span: Span) -> dict[str, int]:
    out = {"turn": span.turn} if span.turn else {}
    if not span.whole_turn:
        out |= {"start": span.start, "end": span.end}
    return out


def _optional_span(obj: Mapping[str, Any], key: str) -> Span | None:
    value = obj.get(key)
    return None if value is None else span_from_json(value, key)


def _due_from_json(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, str) and len(value) == 10:
        with suppress(ValueError):
            return date.fromisoformat(value)
    raise ValueError("due: needs a date as YYYY-MM-DD")


def _list(obj: Mapping[str, Any], key: str) -> list[Any]:
    value = obj.get(key, [])
    if not isinstance(value, list):
        raise ValueError(f"{key}: needs a list")
    return value


def _pointer(obj: Any, where: str) -> Pointer:
    if not isinstance(obj, Mapping) or not isinstance(obj.get("item"), str) or not obj["item"]:
        raise ValueError(f"{where}.item: needs an item id")
    _no_unknown(obj, frozenset({"item", "span"}), f"{where}.")
    return Pointer(obj["item"], span_from_json(obj.get("span"), f"{where}.span"))


def gold_from_json(obj: Mapping[str, Any]) -> GoldDecision:
    """A gold decision from its JSON object; ValueError("<field>: <problem>") on a malformed
    one. Counts and positions against the item are `check_gold`'s."""
    _no_unknown(obj, _GOLD_KEYS, "")
    ref, item = obj.get("ref"), obj.get("item")
    if not isinstance(ref, str) or not _REF.fullmatch(ref):
        raise ValueError("ref: needs 1 to 40 of a-z, 0-9, _ and -")
    if not isinstance(item, str) or not item:
        raise ValueError("item: needs an item id")
    return GoldDecision(
        ref=ref,
        item=item,
        support=tuple(
            span_from_json(s, f"support[{i}]") for i, s in enumerate(_list(obj, "support"))
        ),
        maker=_optional_span(obj, "maker"),
        owner=_optional_span(obj, "owner"),
        due=_due_from_json(obj.get("due")),
        same_as=tuple(_pointer(p, f"same_as[{i}]") for i, p in enumerate(_list(obj, "same_as"))),
    )


def gold_to_json(g: GoldDecision) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ref": g.ref,
        "item": g.item,
        "support": [span_to_json(s) for s in g.support],
    }
    for key, span in (("maker", g.maker), ("owner", g.owner)):
        if span is not None:
            out[key] = span_to_json(span)
    if g.due is not None:
        out["due"] = g.due.isoformat()
    if g.same_as:
        out["same_as"] = [{"item": p.item, "span": span_to_json(p.span)} for p in g.same_as]
    return out


# --- the free checks ------------------------------------------------------------------------


def _by_item(
    items: Mapping[str, Item], gold: Iterable[GoldDecision]
) -> dict[str, list[GoldDecision]]:
    """Each item's gold decisions, in gold order; gold on an item outside `items` is left out."""
    out: dict[str, list[GoldDecision]] = defaultdict(list)
    for g in gold:
        if g.item in items:
            out[g.item].append(g)
    return out


def _stating(
    by_item: Mapping[str, list[GoldDecision]], item: str, span: Span
) -> list[GoldDecision]:
    """The gold decisions of `item` whose support overlaps `span`."""
    return [g for g in by_item.get(item, ()) if any(span.overlaps(s) for s in g.support)]


def _span_problems(item: Item, span: Span) -> Iterator[str]:
    n = len(item.turn_chars) if item.turns else 0
    if span.turn > n:
        yield f"turn {span.turn} is past the item's {n} turns"
        return
    if span.turn == 0 and item.turns:
        yield f"turn 0 names no turn of the item's {n} turns"
        return
    if span.whole_turn:
        return
    if span.end > item.turn_chars[max(span.turn - 1, 0)]:
        where = f"turn {span.turn}" if span.turn else "the item"
        yield f"characters {span.start}-{span.end} are outside {where}"


def _pointer_problems(
    item: Item,
    p: Pointer,
    items: Mapping[str, Item],
    by_item: Mapping[str, list[GoldDecision]],
    resolve: bool,
) -> Iterator[str]:
    target = items.get(p.item)
    if target is None or target.id == item.id or not item.set_id or target.set_id != item.set_id:
        yield f"same_as names item {p.item}, which is not another item of set {item.set_id}"
        return
    yield from _span_problems(target, p.span)
    if resolve:
        stating = len(_stating(by_item, p.item, p.span))
        if stating != 1:
            how_many = "more than one" if stating else "no"
            yield f"same_as points at {how_many} gold decision of item {p.item}"


def _gold_problems(
    g: GoldDecision,
    items: Mapping[str, Item],
    by_item: Mapping[str, list[GoldDecision]],
    resolve: bool,
) -> Iterator[str]:
    item = items.get(g.item)
    if item is None:
        yield f"item {g.item} is not in the set"
        return
    if not 1 <= len(g.support) <= SUPPORT_MAX:
        yield f"support needs 1 to {SUPPORT_MAX} spans"
    for span in (*g.support, *(s for s in (g.maker, g.owner) if s is not None)):
        yield from _span_problems(item, span)
    for p in g.same_as:
        yield from _pointer_problems(item, p, items, by_item, resolve)


def _origin_problems(
    items: Mapping[str, Item], gold: Sequence[GoldDecision], origins: Sequence[str], minimum: int
) -> Iterator[str]:
    placed = [(items[g.item].origin, g) for g in gold if g.item in items]
    decisions: Counter[str] = Counter(o for o, _ in placed)
    owners: Counter[str] = Counter(o for o, g in placed if g.owner is not None)
    pairs = pairs_by_origin(items, gold)
    least = RECALL_MINIMUM
    for o in origins:
        if decisions[o] < minimum:
            yield f"origin {o}: {decisions[o]} gold decisions, fewer than {minimum}"
        if owners[o] < least:
            yield f"origin {o}: {owners[o]} gold decisions naming an owner, fewer than {least}"
        if pairs.get(o, 0) < least:
            yield f"origin {o}: {pairs.get(o, 0)} same-decision item pairs, fewer than {least}"


def check_gold(
    items: Mapping[str, Item],
    gold: Sequence[GoldDecision],
    *,
    origins: Sequence[str] = STRATUM_ORIGINS,
    minimum: int = 0,
    resolve: bool = True,
) -> list[str]:
    """One line per problem of a gold set, in item order then gold order, then per origin when
    `minimum` is above 0 (gold decisions, gold owners and same-decision item pairs); nothing
    for a sound set. `resolve=False` leaves out whether each `same_as` points at exactly one
    gold decision, for a label checked before the set's other items carry gold."""
    position = {item_id: i for i, item_id in enumerate(items)}
    ordered = sorted(enumerate(gold), key=lambda p: (position.get(p[1].item, len(position)), p[0]))
    by_item = _by_item(items, gold)
    seen: set[str] = set()
    lines: list[str] = []
    for _, g in ordered:
        if g.ref in seen:
            lines.append(f"gold {g.ref}: duplicate ref")
        seen.add(g.ref)
        lines += [f"gold {g.ref}: {p}" for p in _gold_problems(g, items, by_item, resolve)]
    if minimum > 0:
        lines += _origin_problems(items, gold, origins, minimum)
    return lines


# --- groups and pairs -----------------------------------------------------------------------


def _groups(by_item: Mapping[str, list[GoldDecision]]) -> dict[str, str]:
    """Each gold ref's group: the lowest ref of its `same_as` closure. A pointer joins only
    when it states exactly one gold decision of another item."""
    parent = {g.ref: g.ref for golds in by_item.values() for g in golds}

    def root(ref: str) -> str:
        while parent[ref] != ref:
            parent[ref] = parent[parent[ref]]
            ref = parent[ref]
        return ref

    for golds in by_item.values():
        for g in golds:
            for p in g.same_as:
                stating = _stating(by_item, p.item, p.span)
                if len(stating) == 1 and p.item != g.item:
                    a, b = sorted((root(g.ref), root(stating[0].ref)))
                    parent[b] = a
    return {ref: root(ref) for ref in parent}


def _gold_pairs(
    items: Mapping[str, Item], by_item: Mapping[str, list[GoldDecision]]
) -> set[tuple[str, str, str]]:
    """(group, item, item) for each pair of items of one scope holding gold of one group."""
    group = _groups(by_item)
    holders: dict[str, set[str]] = defaultdict(set)
    for item_id, golds in by_item.items():
        for g in golds:
            holders[group[g.ref]].add(item_id)
    return {
        (root, a, b)
        for root, held in holders.items()
        for a, b in combinations(sorted(held), 2)
        if items[a].scope == items[b].scope
    }


def _origins_of(items: Mapping[str, Item], a: str, b: str) -> set[str]:
    """An item pair counts under each of its items' origins, once when they share one."""
    return {items[a].origin, items[b].origin}


def pairs_by_origin(items: Mapping[str, Item], gold: Sequence[GoldDecision]) -> dict[str, int]:
    """The gold same-decision item pairs per origin."""
    counts: Counter[str] = Counter()
    for _, a, b in _gold_pairs(items, _by_item(items, gold)):
        counts.update(_origins_of(items, a, b))
    return dict(counts)


# --- matching -------------------------------------------------------------------------------


def match(
    items: Mapping[str, Item], gold: Sequence[GoldDecision], mined: Sequence[MinedDecision]
) -> Matching:
    """Pairs each mined decision with at most one gold decision, a group within a scope: its
    candidates are the gold decisions whose support a quote overlaps. Pairs are taken greedily
    by the quotes that overlap (most first), then by the lowest gold ref, then by mined id."""
    by_item = _by_item(items, gold)
    group = _groups(by_item)
    edges: list[tuple[int, str, str, tuple[str, str], tuple[str, ...]]] = []
    for m in mined:
        overlap: Counter[tuple[str, str]] = Counter()
        held: dict[tuple[str, str], set[str]] = defaultdict(set)
        for item_id, span in m.quotes:
            touched: dict[tuple[str, str], set[str]] = defaultdict(set)
            for g in _stating(by_item, item_id, span):
                touched[(group[g.ref], items[item_id].scope)].add(g.ref)
            overlap.update(touched.keys())
            for unit, stated in touched.items():
                held[unit] |= stated
        for unit, count in overlap.items():
            refs = tuple(sorted(held[unit]))
            edges.append((-count, refs[0], m.id, unit, refs))
    paired_mined: set[str] = set()
    paired_units: set[tuple[str, str]] = set()
    pairs: list[tuple[str, str]] = []
    for _, _, mined_id, unit, refs in sorted(edges):
        if mined_id not in paired_mined and unit not in paired_units:
            paired_mined.add(mined_id)
            paired_units.add(unit)
            pairs += [(mined_id, ref) for ref in refs]
    candidates = {e[2] for e in edges}
    paired_refs = {ref for _, ref in pairs}
    return Matching(
        pairs=tuple(sorted(pairs)),
        split=tuple(m.id for m in mined if m.id in candidates and m.id not in paired_mined),
        unmatched=tuple(m.id for m in mined if m.id not in candidates),
        missed=tuple(g.ref for g in gold if g.item in items and g.ref not in paired_refs),
    )


# --- figures --------------------------------------------------------------------------------


class _Tally:
    """Hits and n per origin and figure key."""

    def __init__(self) -> None:
        self.counts: dict[str, dict[str, list[int]]] = {
            o: {key: [0, 0] for key in FIGURE_KEYS} for o in STRATUM_ORIGINS
        }

    def add(self, origins: Iterable[str], key: str, hit: bool) -> None:
        for o in origins:
            if o in self.counts:
                cell = self.counts[o][key]
                cell[0] += hit
                cell[1] += 1

    def figures(self) -> dict[str, dict[str, Figure]]:
        return {
            o: {key: figure(key, hits, n) for key, (hits, n) in keys.items()}
            for o, keys in self.counts.items()
        }


def figure(key: str, hits: int, n: int) -> Figure:
    """A figure's value and its Wilson 95% interval, both None over no items."""
    return Figure(key, hits, n, hits / n if n else None, wilson_interval(hits, n))


def _people(
    t: _Tally,
    m: MinedDecision,
    golds: Sequence[GoldDecision],
    items: Mapping[str, Item],
    person: Callable[[str, Span], str],
) -> None:
    """Attribution of one paired mined decision: precision under its origin against any gold
    decision it pairs with, owner recall under each gold decision's item origin."""
    for key, stated, field in (
        ("maker_precision", m.maker, "maker"),
        ("owner_precision", m.owner, "owner"),
    ):
        if stated:
            named = [person(g.item, s) for g in golds if (s := getattr(g, field)) is not None]
            t.add((m.origin,), key, any(same_person(n, stated) for n in named))
    if m.due is not None:
        t.add((m.origin,), "due_precision", any(g.due == m.due for g in golds))
    for g in golds:
        if g.owner is not None:
            hit = bool(m.owner) and same_person(person(g.item, g.owner), m.owner)
            t.add((items[g.item].origin,), "owner_recall", hit)


def _lineage(
    t: _Tally,
    items: Mapping[str, Item],
    by_item: Mapping[str, list[GoldDecision]],
    mined: Sequence[MinedDecision],
) -> None:
    """Item pairs a mined decision joins against the gold same-decision item pairs."""
    group = _groups(by_item)
    joined: set[tuple[str, str, str]] = set()
    for m in mined:
        quoted: dict[str, set[str]] = defaultdict(set)  # item -> groups its quotes there state
        for item_id, span in m.quotes:
            if item_id in items:
                quoted[item_id] |= {group[g.ref] for g in _stating(by_item, item_id, span)}
        for a, b in combinations(sorted(quoted), 2):
            same = quoted[a] & quoted[b] if items[a].scope == items[b].scope else set()
            joined |= {(root, a, b) for root in same}
            t.add(_origins_of(items, a, b), "lineage_precision", bool(same))
    for root, a, b in sorted(_gold_pairs(items, by_item)):
        t.add(_origins_of(items, a, b), "lineage_recall", (root, a, b) in joined)


def figures(
    items: Mapping[str, Item],
    gold: Sequence[GoldDecision],
    mined: Sequence[MinedDecision],
    m: Matching,
    *,
    person: Callable[[str, Span], str],
) -> dict[str, dict[str, Figure]]:
    """Every figure per origin (each of `STRATUM_ORIGINS`): precision figures under a mined
    decision's origin, recall figures under a gold decision's item origin, lineage figures
    under each item's origin. `person(item_id, span)` names the person a gold span names: a
    whole turn's speaker, else the span's text."""
    t = _Tally()
    by_item = _by_item(items, gold)
    refs = {g.ref: g for golds in by_item.values() for g in golds}
    paired: dict[str, list[GoldDecision]] = defaultdict(list)
    for mined_id, ref in m.pairs:
        paired[mined_id].append(refs[ref])
    for d in mined:
        t.add((d.origin,), "decision_precision", d.id in paired)
        if d.id in paired:
            _people(t, d, paired[d.id], items, person)
    paired_refs = {ref for _, ref in m.pairs}
    for ref, g in refs.items():
        t.add((items[g.item].origin,), "decision_recall", ref in paired_refs)
    _lineage(t, items, by_item, mined)
    return t.figures()


# --- the gate -------------------------------------------------------------------------------


def _state(f: Figure, min_n: int) -> FigureState:
    if min_n > 0 and f.n < min_n:
        return "too_few"
    if f.n == 0 or f.value is None:
        # Precision over nothing: the miner stated no such value. Recall over nothing: the
        # origin ran with no gold of a kind, which only the public stratum reaches.
        return "not_measured" if f.key in PRECISION_KEYS else "fail"
    measured = f.ci[0] if f.key == "decision_precision" and f.ci else f.value
    return "pass" if measured >= GATE[f.key] else "fail"


def gate(figs: Mapping[str, Figure], *, min_n: int = 0) -> dict[str, Figure]:
    """Each figure with its state: `too_few` below `min_n` items (0 included, only when
    `min_n` is above 0), then over no items `not_measured` for a precision figure and `fail`
    for a recall figure, then the comparison with `GATE`."""
    return {key: replace(f, state=_state(f, min_n)) for key, f in figs.items()}


def passes(figs: Mapping[str, Figure]) -> bool:
    """Every figure passes or was not measured."""
    return all(f.state in ("pass", "not_measured") for f in figs.values())


# --- people ---------------------------------------------------------------------------------


def _person_key(name: str) -> str:
    folded = unicodedata.normalize("NFKC", name).casefold()
    kept = "".join(c for c in folded if c in "@." or not unicodedata.category(c).startswith("P"))
    return " ".join(kept.split())


def same_person(a: str, b: str) -> bool:
    """Equal after NFKC, case folding, dropping punctuation other than `@` and `.` and
    collapsing whitespace; or, when one side is an email address, equal local parts."""
    x, y = _person_key(a), _person_key(b)
    if not x or not y:
        return False
    if x == y:
        return True
    if "@" in x or "@" in y:
        local_x, local_y = x.partition("@")[0], y.partition("@")[0]
        return bool(local_x) and local_x == local_y
    return False


# --- a deployment stratum's draw ------------------------------------------------------------

# not a setting: a measurement task's lifetime; the owner draws a new task after it
TASK_DAYS: Final = 180
# not a setting: the documents linked to one sampled document that join its set
LINKED_MAX: Final = 3
# not a setting: the widest item-time window a rule takes, and the one it takes by default
WINDOW_DAYS_MAX: Final = 366
WINDOW_DAYS_DEFAULT: Final = 90
# The metadata keys a document's origin is read from (`lineage.origin_of`): the draw selects
# these values alone and maps them to an origin, and a unit test checks every metadata case
# reads the same origin cut to them.
ORIGIN_KEYS: Final = ("ingested_format", "source_kind", "source_item_type")
# schemas/migrations/411_decision_strata.sql: nothing writes loom.decision_strata until every
# live process runs it, since an older process's erasure and privacy purge have no step for
# the table.
DECISION_STRATA_MIGRATION: Final = 411


@dataclass(frozen=True, slots=True)
class SampleRule:
    """The stated rule of one draw, recorded with its task before anything is drawn."""

    origins: tuple[str, ...]  # of STRATUM_ORIGINS, in its order
    precision_per_origin: int  # mined decisions drawn per origin
    documents_per_origin: int  # documents drawn per origin
    linked: bool  # each sampled document's set takes up to LINKED_MAX linked documents
    since: datetime  # item time, UTC, inclusive at both ends
    until: datetime
    sources: tuple[str, ...]  # source names; () is every source that mines decisions
    seed: int  # 0..2**63-1: the hash order of the draw


def _when(at: datetime) -> str:
    return at.strftime("%Y-%m-%d" if at.time() == time() else "%Y-%m-%d %H:%M:%S UTC")


def rule_text(rule: SampleRule) -> str:
    """The stated rule as one sentence a person can check."""
    sources = (
        f"the sources {', '.join(rule.sources)} that mine decisions and are not rolling"
        if rule.sources
        else "every source that mines decisions and is not rolling"
    )
    text = (
        f"Per origin ({', '.join(rule.origins)}), the first {rule.precision_per_origin} mined"
        f" decisions and the first {rule.documents_per_origin} documents of {sources}, with"
        f" item time from {_when(rule.since)} to {_when(rule.until)}, in the order of a hash of"
        f" seed {rule.seed} and each decision's key or document's address"
    )
    if rule.linked:
        text += f"; each sampled document's set adds up to {LINKED_MAX} documents linked to it"
    return text + "."


def rule_to_json(rule: SampleRule) -> str:
    """The task row's body: numbers, origins, times, source names and the seed."""
    return json.dumps(
        {
            "origins": list(rule.origins),
            "precision_per_origin": rule.precision_per_origin,
            "documents_per_origin": rule.documents_per_origin,
            "linked": rule.linked,
            "since": rule.since.isoformat(),
            "until": rule.until.isoformat(),
            "sources": list(rule.sources),
            "seed": rule.seed,
        },
        separators=(",", ":"),
    )


def rule_from_json(body: str) -> SampleRule:
    """A task row's body as `rule_to_json` wrote it."""
    raw = json.loads(body)
    return SampleRule(
        origins=tuple(raw["origins"]),
        precision_per_origin=int(raw["precision_per_origin"]),
        documents_per_origin=int(raw["documents_per_origin"]),
        linked=bool(raw["linked"]),
        since=datetime.fromisoformat(raw["since"]),
        until=datetime.fromisoformat(raw["until"]),
        sources=tuple(raw["sources"]),
        seed=int(raw["seed"]),
    )


def sampled_id(task_id: str, kind: str, namespace: str, key: str) -> str:
    """A sampled item's id: the same item of one task always reads the same id, and no
    two items of a task share one."""
    digest = hashlib.sha256("\0".join((task_id, kind, namespace, key)).encode()).hexdigest()
    return digest[:32]


# --- a deployment stratum's labels ----------------------------------------------------------

# not a setting: the labellers a set seats, by its kind. A labelling set seats a third, who
# adjudicates, while one of its items has two labels that disagree.
SEATS: Final[Mapping[str, int]] = {"labelling": 2, "precision": 1}
LabelState = Literal["claimed", "labelled", "agreed", "needs_adjudication", "adjudicated"]


@dataclass(frozen=True, slots=True)
class ClaimRow:
    """A labeller's newest claim row on one item of a set."""

    labeller: str
    held: bool
    ts: datetime


@dataclass(frozen=True, slots=True)
class Label:
    """A labeller's gold decisions for one item, or the item's adjudication, at its version
    (1 for the first, one more for each replacement)."""

    version: int
    decisions: tuple[GoldDecision, ...]


def label_to_json(label: Label) -> str:
    """A label row's body: its version and its gold decisions, references only."""
    return json.dumps(
        {"version": label.version, "decisions": [gold_to_json(g) for g in label.decisions]},
        separators=(",", ":"),
    )


def label_from_json(body: str) -> Label:
    """A label row's body as `label_to_json` wrote it."""
    raw = json.loads(body)
    return Label(int(raw["version"]), tuple(gold_from_json(g) for g in raw["decisions"]))


def holders(claims: Iterable[ClaimRow]) -> tuple[str, ...]:
    """The labellers whose newest claim row in the set is held, in the order they claimed
    it: by their earliest row, then by labeller. A release written in the same instant as a
    hold wins."""
    first: dict[str, datetime] = {}
    newest: dict[str, tuple[datetime, bool]] = {}  # labeller -> (ts, released) of their newest
    for c in claims:
        first[c.labeller] = min(c.ts, first.get(c.labeller, c.ts))
        mark = (c.ts, not c.held)  # a release sorts after a hold of the same instant
        newest[c.labeller] = max(mark, newest.get(c.labeller, mark))
    held = (who for who, (_, released) in newest.items() if not released)
    return tuple(sorted(held, key=lambda who: (first[who], who)))


def claimants(claims: Iterable[ClaimRow], *, kind: str, disputed: bool = False) -> tuple[str, ...]:
    """The set's seated labellers: the first `SEATS[kind]` holders, and a third of a
    labelling set while one of its items is `disputed`. A holder past them has no
    effective claim, and their labels count for nothing."""
    seats = SEATS[kind] + int(disputed and kind == "labelling")
    return holders(claims)[:seats]


def effective_labels(seated: Sequence[str], labels: Mapping[str, Label]) -> list[tuple[str, Label]]:
    """The labels of an item by the set's two labellers, in their seat order: a third seat
    adjudicates and labels nothing."""
    return [(who, labels[who]) for who in seated[: SEATS["labelling"]] if who in labels]


def _same_named(
    x: GoldDecision,
    a: Span | None,
    y: GoldDecision,
    b: Span | None,
    person: Callable[[str, Span], str],
) -> bool:
    """Both name no one, or the same span, or spans naming the same person."""
    if a is None or b is None:
        return a is b
    return a == b or same_person(person(x.item, a), person(y.item, b))


def _same_decision(x: GoldDecision, y: GoldDecision, person: Callable[[str, Span], str]) -> bool:
    """`x` and `y` may pair: their support overlaps, and they state the same due date,
    point to the same other items and name the same decision maker and owner. The people
    are compared last, so `person` is asked only for a pair that agrees on the rest."""
    return (
        any(s.overlaps(t) for s in x.support for t in y.support)
        and x.due == y.due
        and {p.item for p in x.same_as} == {p.item for p in y.same_as}
        and _same_named(x, x.maker, y, y.maker, person)
        and _same_named(x, x.owner, y, y.owner, person)
    )


def _pairable(
    a: Sequence[GoldDecision], b: Sequence[GoldDecision], person: Callable[[str, Span], str]
) -> list[list[int]]:
    """For each decision of `a`, the decisions of `b` it may pair with, every pair checked."""
    return [[j for j, y in enumerate(b) if _same_decision(x, y, person)] for x in a]


def _pairs_all(edges: Sequence[Sequence[int]], n: int) -> bool:
    """A one-to-one pairing takes every decision of `a` to one of the `n` of `b` (augmenting
    paths; both lists hold at most 50 decisions)."""
    paired: list[int] = [-1] * n  # b's decision -> a's decision paired with it

    def augment(i: int, seen: set[int]) -> bool:
        for j in edges[i]:
            if j not in seen:
                seen.add(j)
                if paired[j] < 0 or augment(paired[j], seen):
                    paired[j] = i
                    return True
        return False

    return all(augment(i, set()) for i in range(len(edges)))


def agree(
    a: Sequence[GoldDecision], b: Sequence[GoldDecision], *, person: Callable[[str, Span], str]
) -> bool:
    """Two labels of one item state the same decisions: a one-to-one pairing by support
    overlap covers every decision of both, and each pair names the same decision maker
    and owner (`same_person` over `person(item, span)`, or neither), the same due date and
    same-decision pointers to the same items. Two labels of no decision agree."""
    return len(a) == len(b) and _pairs_all(_pairable(a, b, person), len(b))


def compared_people(a: Sequence[GoldDecision], b: Sequence[GoldDecision]) -> set[tuple[str, Span]]:
    """Every `(item, span)` that `agree(a, b, ...)` may ask `person` to name, so a caller
    reads the names of those alone; none when the labels mark the same people's spans."""
    asked: set[tuple[str, Span]] = set()

    def anyone(item: str, span: Span) -> str:
        asked.add((item, span))
        return "anyone"  # one name `same_person` matches, so every later check is reached

    if len(a) == len(b):
        _pairable(a, b, anyone)
    return asked


def disputed(effective: Sequence[tuple[str, Label]], *, person: Callable[[str, Span], str]) -> bool:
    """The item's two labels disagree, so the set seats a third to adjudicate it."""
    return len(effective) == 2 and not agree(
        effective[0][1].decisions, effective[1][1].decisions, person=person
    )


def settled_gold(
    effective: Sequence[tuple[str, Label]],
    adjudication: Label | None,
    *,
    person: Callable[[str, Span], str],
) -> tuple[GoldDecision, ...] | None:
    """An item's gold: its adjudication by the seated third when there is one; else the
    first of two labels that agree; else none."""
    if adjudication is not None:
        return adjudication.decisions
    if len(effective) == 2 and not disputed(effective, person=person):
        return effective[0][1].decisions
    return None


def label_state(
    caller: str,
    effective: Sequence[tuple[str, Label]],
    *,
    agreed: bool,
    adjudicated: bool,
) -> LabelState:
    """Where an item of a labelling set stands for `caller`: with two labels, `agreed`, or
    `adjudicated`, or else `needs_adjudication`; with fewer, `labelled` once the caller's
    own label is in, else `claimed`."""
    if len(effective) == 2:
        if agreed:
            return "agreed"
        return "adjudicated" if adjudicated else "needs_adjudication"
    return "labelled" if any(who == caller for who, _ in effective) else "claimed"


def progress_counts(marks: Iterable[Mapping[str, Any]]) -> dict[str, tuple[int, int, int]]:
    """Per origin, from a task's claim, label and adjudication rows (`row_kind`, `item_id`,
    `set_id`, `origin`, `item_kind`, `labeller`, `state`, `ts`): the items a seated
    labeller holds, the items both labellers labelled, and the items the third holder of
    their set wrote an adjudication of. An adjudication counts once written, even after
    the item's two labels agree again: telling would read every label and its names."""
    claims: dict[str, list[ClaimRow]] = defaultdict(list)
    kind: dict[str, str] = {}
    items: dict[str, dict[str, str]] = defaultdict(dict)  # set -> item -> origin
    marked: dict[tuple[str, str], set[str]] = defaultdict(set)  # (row kind, item) -> labellers
    for r in marks:
        set_id, item_id = str(r["set_id"]), str(r["item_id"])
        kind[set_id] = str(r["item_kind"])
        items[set_id][item_id] = str(r["origin"])
        if r["row_kind"] == "claim":
            claims[set_id].append(ClaimRow(str(r["labeller"]), r["state"] == "held", r["ts"]))
        else:
            marked[(str(r["row_kind"]), item_id)].add(str(r["labeller"]))
    counts: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    for set_id, rows in claims.items():
        seats = claimants(rows, kind=kind[set_id], disputed=True)  # with the adjudicator's
        if not seats:
            continue
        labellers, third = seats[: SEATS[kind[set_id]]], seats[SEATS[kind[set_id]] :]
        for item_id, origin in items[set_id].items():
            c = counts[origin]
            c[0] += 1
            c[1] += len(labellers) == 2 and set(labellers) <= marked[("label", item_id)]
            c[2] += bool(third) and third[0] in marked[("adjudication", item_id)]
    return {origin: (c[0], c[1], c[2]) for origin, c in counts.items()}


def person_named(span: Span, text: str, turns: Sequence[Turn] | None) -> str:
    """Who a gold span names in its item: a whole turn's speaker, else the span's text,
    counted in its turn's own text (in the item's whole text at turn 0). '' for a span
    the item does not hold."""
    if span.turn == 0:
        return text[span.start : span.end]
    if not turns or span.turn > len(turns):
        return ""
    turn = turns[span.turn - 1]
    if span.whole_turn:
        return turn.speaker
    start = turn.char_start + span.start
    return text[start : min(turn.char_start + span.end, turn.char_end)]


def label_item(
    item_id: str,
    *,
    origin: str,
    set_id: str,
    scope: str,
    turns: Sequence[Turn] | None,
    text_chars: int,
) -> Item:
    """A sampled item as `check_gold` reads it: its turns' lengths from its turn map, or
    its whole text's length when it has none."""
    chars = tuple(t.char_end - t.char_start for t in turns) if turns else (text_chars,)
    return Item(item_id, cast(Origin, origin), set_id, scope, chars, bool(turns))


# --- a deployment stratum's report ----------------------------------------------------------

# not a setting: the fewest items a deployment figure counts before it is compared with the
# gate. Over fewer, none included, it reads `too_few` and never raises the alert, so a fresh
# task raises nothing.
ALERT_MIN_N: Final = 30
# The figures each half of a deployment stratum gives. Precision comes from the reviewed
# precision sample alone: a labelled document's mined decisions are not a random sample of
# mined decisions. Recall comes from the labelled documents' settled gold, lineage from the
# sets whose every item has it.
REVIEWED_KEYS: Final = ("decision_precision", "maker_precision", "owner_precision", "due_precision")
LABELLED_KEYS: Final = ("decision_recall", "owner_recall")
LINEAGE_KEYS: Final = ("lineage_precision", "lineage_recall")
SOURCE_KEYS: Final = ("decision_precision", "decision_recall")
# A precision item's people fields, as its body names them, each with its figure.
PEOPLE_PRECISION: Final[Mapping[str, str]] = {
    "maker": "maker_precision",
    "owner": "owner_precision",
    "due": "due_precision",
}
ReviewOutcome = Literal["correct", "wrong", "pending"]


@dataclass(frozen=True, slots=True)
class Reviewed:
    """A sampled mined decision as a person's standing review leaves it."""

    origin: str
    source: str  # the source of the item it was first said in
    outcome: ReviewOutcome
    stated: frozenset[str] = frozenset()  # the people fields its mined version stated
    corrected: frozenset[str] = frozenset()  # of them, those a person's correction changed


def precision_figures(
    reviewed: Iterable[Reviewed], *, checked: Collection[str]
) -> dict[str, dict[str, Figure]]:
    """The precision sample's figures per origin of `STRATUM_ORIGINS` (`REVIEWED_KEYS`):
    decision precision, correct / (correct + wrong), and each people field's precision over
    the correct decisions whose mined version stated it, kept / (kept + corrected). A people
    field outside `checked`, which no review can correct, counts nothing; a pending decision
    counts nowhere."""
    t = _Tally()
    for r in reviewed:
        if r.outcome == "pending":
            continue
        t.add((r.origin,), "decision_precision", r.outcome == "correct")
        if r.outcome == "correct":
            for name in r.stated:
                if name in checked:
                    t.add((r.origin,), PEOPLE_PRECISION[name], name not in r.corrected)
    return {o: {k: figs[k] for k in REVIEWED_KEYS} for o, figs in t.figures().items()}


def report_figures(
    reviewed: Mapping[str, Mapping[str, Figure]],
    labelled: Mapping[str, Mapping[str, Figure]],
    lineage: Mapping[str, Mapping[str, Figure]],
    origins: Sequence[str],
) -> dict[str, dict[str, Figure]]:
    """Per origin of `origins`, every figure from the half that measures it, in
    `FIGURE_KEYS` order, gated with `ALERT_MIN_N`."""
    half = {
        **dict.fromkeys(REVIEWED_KEYS, reviewed),
        **dict.fromkeys(LABELLED_KEYS, labelled),
        **dict.fromkeys(LINEAGE_KEYS, lineage),
    }
    return {o: gate({k: half[k][o][k] for k in FIGURE_KEYS}, min_n=ALERT_MIN_N) for o in origins}


def below_gate(figures_by_origin: Mapping[str, Mapping[str, Figure]]) -> list[str]:
    """The origins with a figure that fails the gate, in their order."""
    return [
        o for o, figs in figures_by_origin.items() if any(f.state == "fail" for f in figs.values())
    ]


def source_figures(
    reviewed: Iterable[Reviewed], recalled: Iterable[tuple[str, bool]]
) -> dict[str, dict[str, Figure]]:
    """Decision precision per source a reviewed decision was first said in, and decision
    recall per source of a settled gold decision's document (`recalled`: its source and
    whether a mined decision pairs with it), each gated with `ALERT_MIN_N`, by source
    name."""
    counts: dict[str, dict[str, list[int]]] = defaultdict(
        lambda: {key: [0, 0] for key in SOURCE_KEYS}
    )
    for r in reviewed:
        if r.outcome != "pending":
            cell = counts[r.source]["decision_precision"]
            cell[0] += r.outcome == "correct"
            cell[1] += 1
    for source, hit in recalled:
        cell = counts[source]["decision_recall"]
        cell[0] += hit
        cell[1] += 1
    return {
        source: gate({k: figure(k, h, n) for k, (h, n) in keys.items()}, min_n=ALERT_MIN_N)
        for source, keys in sorted(counts.items())
    }


def figure_people(
    items: Mapping[str, Item],
    gold: Sequence[GoldDecision],
    mined: Sequence[MinedDecision],
    m: Matching,
) -> set[tuple[str, Span]]:
    """Every `(item, span)` that `figures(items, gold, mined, m, ...)` asks `person` to
    name, so a caller reads the names of those alone."""
    asked: set[tuple[str, Span]] = set()

    def anyone(item: str, span: Span) -> str:
        asked.add((item, span))
        return ""

    figures(items, gold, mined, m, person=anyone)
    return asked


def settling_people(
    claims: Sequence[ClaimRow], labels: Mapping[str, Mapping[str, Label]]
) -> set[tuple[str, Span]]:
    """Every `(item, span)` that `settled_set(claims, labels, ...)` may ask `person` to
    name, so a caller reads the names of those alone."""
    seated = claimants(claims, kind="labelling")
    asked: set[tuple[str, Span]] = set()
    for by in labels.values():
        effective = effective_labels(seated, by)
        if len(effective) == 2:
            asked |= compared_people(effective[0][1].decisions, effective[1][1].decisions)
    return asked


def settled_set(
    claims: Sequence[ClaimRow],
    labels: Mapping[str, Mapping[str, Label]],
    adjudications: Mapping[str, Mapping[str, Label]],
    *,
    person: Callable[[str, Span], str],
) -> dict[str, tuple[GoldDecision, ...]]:
    """The settled gold of each item of one labelling set that has it (`settled_gold`):
    its adjudication by the set's seated third, else the first of its two labellers'
    labels when they agree. `labels` and `adjudications` map each item to its labels by
    labeller."""
    seated = claimants(claims, kind="labelling")
    pairs = {item: effective_labels(seated, by) for item, by in labels.items()}
    if any(disputed(effective, person=person) for effective in pairs.values()):
        seated = claimants(claims, kind="labelling", disputed=True)
    third = seated[2] if len(seated) > 2 else ""
    out: dict[str, tuple[GoldDecision, ...]] = {}
    for item in sorted(labels.keys() | adjudications.keys()):
        adjudication = adjudications.get(item, {}).get(third) if third else None
        gold = settled_gold(pairs.get(item, []), adjudication, person=person)
        if gold is not None:
            out[item] = gold
    return out


def revision_span(turns: Sequence[Turn] | None, char_start: int, char_end: int) -> Span | None:
    """A lineage quote's offsets, which count in the whole text of its revision, as a span
    of the item's own turns: within the turn holding `char_start`, clipped at that turn's
    end, or of the whole text for an item with no turn map (turn 0). None for an empty
    range or a start no turn holds."""
    if not 0 <= char_start < char_end:
        return None
    if not turns:
        return Span(0, char_start, char_end)
    i = bisect_right(turns, char_start, key=lambda t: t.char_start) - 1
    if i < 0 or char_start >= turns[i].char_end:
        return None
    turn = turns[i]
    return Span(i + 1, char_start - turn.char_start, min(char_end, turn.char_end) - turn.char_start)


def figure_to_json(f: Figure) -> dict[str, Any]:
    """A figure as a report stores and answers it: its counts, value, interval and state."""
    low, high = f.ci if f.ci is not None else (None, None)
    return {
        "hits": f.hits,
        "n": f.n,
        "value": f.value,
        "ci_low": low,
        "ci_high": high,
        "state": f.state,
    }


def report_to_json(
    figures_by_origin: Mapping[str, Mapping[str, Figure]],
    by_source: Mapping[str, Mapping[str, Figure]],
    below: Sequence[str],
) -> str:
    """A report row's body: every figure per origin and per source, and `below`, the
    origins below the gate, which the alert's gauge reads."""

    def side(figs: Mapping[str, Mapping[str, Figure]]) -> dict[str, dict[str, Any]]:
        return {
            name: {k: figure_to_json(f) for k, f in keyed.items()} for name, keyed in figs.items()
        }

    return json.dumps(
        {"figures": side(figures_by_origin), "by_source": side(by_source), "below": list(below)},
        separators=(",", ":"),
    )
