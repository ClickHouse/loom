"""Mode advice: whether a data set's measured reads say it should move up or down the mode
ladder (docs/architecture/source-contract.md#mode-advice). Pure: no I/O and no settings;
the caller passes each data set's mode, its signals over the window and the thresholds.

A move is advice only: an admin applies it as any mode change. It never goes above the
lower of the capability and terms ceilings, and a rule that reads a signal that could not
be read gives nothing.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from typing import Any, Final, Literal, get_args

from server.core.datetimes import parse_iso_aware
from server.knowledge.domain import modes, rolling
from server.knowledge.domain.contract_choice import (
    CACHE_TTL_MAX_S,
    CACHE_TTL_MIN_S,
    parse_rung,
    rung_json,
)
from server.knowledge.domain.modes import Mode, Rung, rung_key
from server.knowledge.domain.source_contract import Capabilities, DataSet

Rule = Literal["promote_index", "promote_cache", "demote_live"]
Reason = Literal[
    "reads_high",
    "latency_over_share",
    "rate_limited",
    "repeats",
    "reads_low",
    "cost_high",
    "capped_by_terms",
    "capped_by_capability",
]
RULES: Final[tuple[Rule, ...]] = get_args(Rule)
REASONS: Final[tuple[Reason, ...]] = get_args(Reason)
# The rules that read the source's live calls alone. Every other rule reads figures taken
# over every copy of a source, a hidden one's included (the sync spend, which books every
# copy's writes, and the reads of its indexed copies), so a reader whose counts are
# withheld is shown none of its moves, a rule added later included.
LIVE_RULES: Final[frozenset[Rule]] = frozenset({"promote_index", "promote_cache"})


@dataclass(frozen=True, slots=True)
class Signals:
    """One data set's figures over the window; None for one that could not be read."""

    live_calls_per_day: float | None = None  # its live legs a day
    live_p95_share: float | None = None  # p95 of a leg's time over the default deadline
    rate_limited_share: float | None = None  # of its live legs
    repeat_share: float | None = None  # live legs that repeat a call within the permission lag
    reads_per_week: float | None = None  # reads of its indexed copies
    sync_cost_usd: float | None = None  # embedding and extraction spend
    identity_skips: int | None = None  # live legs skipped for want of an identity
    window_covered: bool = False  # its first full listing ended before the window began

    def shown(self) -> dict[str, float]:
        """The figures that could be read, by name."""
        return {
            f.name: float(value)
            for f in fields(self)
            if f.name != "window_covered" and (value := getattr(self, f.name)) is not None
        }


@dataclass(frozen=True, slots=True)
class Thresholds:
    promote_reads_per_day: float
    latency_share: float
    rate_limited_share: float
    cache_repeat_share: float
    demote_reads_per_week: float
    demote_min_cost_usd: float


@dataclass(frozen=True, slots=True)
class DataSetMode:
    """A data set's mode now and what a rung of it relies on: the source's proven words,
    its flags (`modes.ModeFlags`), its permission lag bound and whether its mode is a
    rolling window, which only a rolling rung can change (`kind_options.rolling_days`)."""

    data_set: DataSet
    mode: Mode
    caps: Capabilities
    team_namespace: bool
    access: str
    permissions_s: int
    window: bool = False


@dataclass(frozen=True, slots=True)
class Move:
    data_set: str
    current: Rung
    to: Rung
    rule: Rule
    reasons: tuple[Reason, ...]
    signals: Mapping[str, float] = field(default_factory=dict)


def _ceiling(mode: Mode) -> tuple[Rung, Reason]:
    """The lower of the capability and terms ceilings, and the reason a target above it
    is cut to it."""
    if rung_key(mode.terms_ceiling) <= rung_key(mode.capability_ceiling):
        return mode.terms_ceiling, "capped_by_terms"
    return mode.capability_ceiling, "capped_by_capability"


def target(at: DataSetMode, wanted: Rung) -> tuple[Rung, tuple[Reason, ...]] | None:
    """`wanted` cut to the data set's ceiling, with the reason when it was cut, if the
    admin may set it: its words proven, at most the ceiling, a cache within the
    permission bound and, on a source whose mode is its rolling window, a rolling rung.
    A rolling rung with no window takes the default one."""
    ceiling, cut = _ceiling(at.mode)
    reasons: tuple[Reason, ...] = ()
    if rung_key(wanted) > rung_key(ceiling):
        wanted, reasons = ceiling, (cut,)
    if wanted.name == "rolling" and wanted.days is None:
        wanted = Rung("rolling", days=rolling.DEFAULT_DAYS)
    if at.window and wanted.name != "rolling":
        return None
    longest = min(at.permissions_s, CACHE_TTL_MAX_S)
    if wanted.name == "cache" and not (
        wanted.ttl_s is not None and CACHE_TTL_MIN_S <= wanted.ttl_s <= longest
    ):
        return None
    try:
        modes.check_choice(
            wanted,
            ceiling,
            at.caps,
            at.data_set,
            team_namespace=at.team_namespace,
            access=at.access,
        )
    except (modes.ModeNotBuilt, modes.RungUnproven, modes.RungAboveCeiling):
        return None
    return wanted, reasons


def _over(value: float | None, threshold: float) -> bool:
    return value is not None and value > threshold


def _proposals(at: DataSetMode, s: Signals, t: Thresholds) -> list[tuple[Rule, Rung, list[Reason]]]:
    """The rules that hold for the data set's rung now, in order, each with its target
    before the ceiling and its reasons."""
    current = at.mode.computed.name
    out: list[tuple[Rule, Rung, list[Reason]]] = []
    if current == "live":
        busy = s.live_calls_per_day is not None and s.live_calls_per_day >= t.promote_reads_per_day
        slow = _over(s.live_p95_share, t.latency_share)
        limited = _over(s.rate_limited_share, t.rate_limited_share)
        if busy and (slow or limited):
            why: list[Reason] = ["reads_high"]
            why += ["latency_over_share"] if slow else []
            why += ["rate_limited"] if limited else []
            out.append(("promote_index", Rung("index"), why))
        if s.repeat_share is not None and s.repeat_share >= t.cache_repeat_share:
            ttl = min(at.permissions_s, CACHE_TTL_MAX_S)
            out.append(("promote_cache", Rung("cache", ttl_s=ttl), ["repeats"]))
    elif current in ("index", "rolling"):
        idle = s.reads_per_week is not None and s.reads_per_week < t.demote_reads_per_week
        costly = s.sync_cost_usd is not None and s.sync_cost_usd >= t.demote_min_cost_usd
        if s.window_covered and idle and costly:
            out.append(("demote_live", Rung("live"), ["reads_low", "cost_high"]))
    return out


def advise(at: DataSetMode, s: Signals, t: Thresholds) -> Move | None:
    """The first rule that holds and gives a move, or None. A live data set read often
    and slowly or rate limited moves to index, or the ceiling below it if that keeps
    copies by listing (`rolling(N)`); one whose calls repeat within the permission lag
    moves to a cache kept as long as that lag allows; an indexed or rolling one read
    seldom over a whole window at a cost moves to live. A target the admin could not set
    (`target`), or one not above (promote) or below (demote) the rung now, gives
    nothing, and the next rule is tried."""
    current = at.mode.computed
    for rule, wanted, why in _proposals(at, s, t):
        found = target(at, wanted)
        if found is None:
            continue
        to, cut = found
        if rule == "promote_index" and to.name not in ("index", "rolling"):
            continue  # a cache is the repeat rule's to give
        if rule == "demote_live":
            if rung_key(to) >= rung_key(current):
                continue
        elif rung_key(to) <= rung_key(current):
            continue
        return Move(at.data_set.name, current, to, rule, (*why, *cut), s.shown())
    return None


def holds(move: Move, at: DataSetMode) -> bool:
    """Whether a stored move still applies: its data set is read at the move's rung now,
    and its target is one the admin may set now, unchanged."""
    if move.current != at.mode.computed:
        return False
    found = target(at, move.to)
    return found is not None and found[0] == move.to


@dataclass(frozen=True, slots=True)
class Advice:
    """One generation of a source's advice: the window its signals covered, its moves
    (none when no rule holds), when those signals were read (None for a generation that
    read none), and since when answers have written read receipts without a break, as
    the daily runs saw it (None while they write none): a missing receipt is a missing
    read only over a window that starts at or after that time."""

    window_days: int
    moves: tuple[Move, ...] = ()
    read_at: datetime | None = None
    receipts_since: datetime | None = None


def _move_json(move: Move) -> dict[str, Any]:
    return {
        "data_set": move.data_set,
        "current": rung_json(move.current),
        "to": rung_json(move.to),
        "rule": move.rule,
        "reasons": list(move.reasons),
        "signals": dict(move.signals),
    }


def _time_json(at: datetime | None) -> str | None:
    return at.isoformat() if at is not None else None


def advice_json(advice: Advice) -> str:
    return json.dumps(
        {
            "window_days": advice.window_days,
            "moves": [_move_json(m) for m in advice.moves],
            "read_at": _time_json(advice.read_at),
            "receipts_since": _time_json(advice.receipts_since),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _parse_move(value: object) -> Move | None:
    if not isinstance(value, dict):
        return None
    current, to = parse_rung(value.get("current")), parse_rung(value.get("to"))
    rule = next((r for r in RULES if r == value.get("rule")), None)
    reasons, signals = value.get("reasons"), value.get("signals")
    if current is None or to is None or rule is None or not isinstance(value.get("data_set"), str):
        return None
    if not isinstance(reasons, list) or not isinstance(signals, dict):
        return None
    return Move(
        data_set=value["data_set"],
        current=current,
        to=to,
        rule=rule,
        reasons=tuple(r for r in REASONS if r in reasons),
        signals={
            str(k): float(v)
            for k, v in signals.items()
            if isinstance(v, int | float) and not isinstance(v, bool)
        },
    )


def parse_advice(raw: str) -> Advice | None:
    """A stored generation; None for one this build cannot read. A move it cannot read is
    left out, never guessed."""
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    days = value.get("window_days") if isinstance(value, dict) else None
    moves = value.get("moves") if isinstance(value, dict) else None
    if type(days) is not int or not isinstance(moves, list):
        return None
    return Advice(
        days,
        tuple(m for raw_move in moves if (m := _parse_move(raw_move))),
        read_at=parse_iso_aware(value.get("read_at")),
        receipts_since=parse_iso_aware(value.get("receipts_since")),
    )


def without(advice: Advice, data_sets: Sequence[str]) -> Advice:
    """`advice` without the moves of `data_sets`."""
    return replace(advice, moves=tuple(m for m in advice.moves if m.data_set not in data_sets))
