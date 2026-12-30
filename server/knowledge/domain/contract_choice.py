"""A namespace admin's choice of a source's contract: the rung each data set is read at,
the lag bound of each clock and the terms Loom keeps copies under
(docs/architecture/source-contract.md#the-admins-choice). Pure: no I/O and no settings;
the caller passes the source's declared contract, the words it is proven to keep and the
deployment's deletion bound.

A choice only narrows what the source proves and its spec declares: a rung whose words
are not proven, or above what the terms allow, is refused naming why; a bound or terms
looser than the spec's are refused; no cache sent, and no stored one when the call
moves the permission bound, keeps a result longer than that bound; and `delegated`, a
reserved rung, is not built. A choice for a data set the source no longer declares is not
read and can always be removed. The choice is stored on the source's card as canonical
JSON. A stored choice or terms this build cannot read never raises a rung: an unreadable
choice reads as `none` for every data set, and unreadable terms as `forbidden`.

The deletion action says what a native source's reads do once its deletion clock is past
its bound: `flag` shows the clock behind, `withhold` leaves the source's documents out of
every read. A mirrored source or a worker copy always withholds, so `flag` is refused for
it, and a stored value this build cannot read reads as `withhold`.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final, get_args

from server.knowledge.domain import modes
from server.knowledge.domain.catalog_card import rung_text
from server.knowledge.domain.modes import DeletionAction, Rung, RungName
from server.knowledge.domain.source_contract import (
    WORDS,
    ClockName,
    Contract,
    LagBounds,
    Storage,
    Terms,
    Word,
    clamp_deletion,
    looser_terms,
    tighter_bounds,
    tighter_terms,
)

DEFAULT_DATA_SET: Final = "documents"  # the one data set of a source whose spec declares none
CACHE_TTL_MIN_S: Final = 60  # not a setting: the wire's bounds on a cache's time to live
CACHE_TTL_MAX_S: Final = 86_400  # not a setting: the upper of those bounds, one day
CLOCKS: Final[tuple[ClockName, ...]] = get_args(ClockName)
_RUNGS: Final[tuple[RungName, ...]] = get_args(RungName)
_STORAGES: Final[tuple[Storage, ...]] = get_args(Storage)
_ACTIONS: Final[tuple[DeletionAction, ...]] = get_args(DeletionAction)
_NONE: Final = Rung("none")
_FORBIDDEN: Final = Terms("forbidden")


@dataclass(frozen=True, slots=True)
class CardContract:
    """The contract columns of a source's card, read. `mode_choices` is None when the
    stored choice could not be read, which every data set reads as `none`; terms that
    could not be read are `forbidden` with `terms_unread` set, so terms sent are written
    over them even when they too are `forbidden`."""

    mode_choices: Mapping[str, Rung] | None = field(default_factory=dict)
    lag_bounds: Mapping[ClockName, int] = field(default_factory=dict)  # clock -> seconds
    terms: Terms | None = None  # None: the spec's
    terms_unread: bool = False
    deletion_lag_action: DeletionAction = "flag"

    def choice(self, data_set: str) -> Rung | None:
        """The rung the admin chose for `data_set`; None for no choice."""
        if self.mode_choices is None:
            return _NONE
        return self.mode_choices.get(data_set)


# A card whose contract columns could not be read: every data set reads `none`.
UNREAD: Final = CardContract(mode_choices=None)


@dataclass(frozen=True, slots=True)
class ContractChange:
    """What one call sends. A None field changes nothing; in `modes`, a None rung removes
    that data set's choice."""

    modes: Mapping[str, Rung | None] | None = None
    lag_bounds: Mapping[ClockName, int] | None = None
    terms: Terms | None = None
    deletion_lag_action: DeletionAction | None = None


class ChoiceRefused(ValueError):
    """A change the source's contract does not allow: `reason` is its code and `extra`
    the fields a refusal names beside its message."""

    def __init__(self, reason: str, message: str, **extra: object) -> None:
        super().__init__(message)
        self.reason, self.extra = reason, extra


def _object(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _bound(value: object) -> int | None:
    """A positive whole number, else None."""
    return value if type(value) is int and value > 0 else None


def parse_rung(value: object) -> Rung | None:
    """A stored rung, the shape of a card's `RungView`; None for any other value."""
    if not isinstance(value, dict):
        return None
    name, days, ttl_s = value.get("name"), value.get("days"), value.get("ttl_s")
    rung = next((r for r in _RUNGS if r == name), None)
    if rung is None or (days is not None and _bound(days) is None):
        return None
    if ttl_s is not None and _bound(ttl_s) is None:
        return None
    return Rung(rung, days=days, ttl_s=ttl_s)


def parse_choices(raw: str) -> dict[str, Rung] | None:
    """The stored rung of each data set; None when the value cannot be read whole."""
    stored = _object(raw)
    if stored is None:
        return None
    choices = {name: parse_rung(value) for name, value in stored.items()}
    return None if None in choices.values() else {n: r for n, r in choices.items() if r}


def parse_bounds(raw: str) -> dict[ClockName, int]:
    """The stored bound of each clock; {} when the value cannot be read, which leaves the
    spec's bounds."""
    stored = _object(raw) or {}
    return {clock: b for clock in CLOCKS if (b := _bound(stored.get(clock))) is not None}


def parse_terms(raw: str) -> Terms | None:
    """Stored terms that are set; None for a value that cannot be read. An
    `outside_bodies` this build does not know reads as `deny`, so it never loosens."""
    stored = _object(raw) or {}
    storage = next((s for s in _STORAGES if s == stored.get("storage")), None)
    days, note = _bound(stored.get("bounded_days")), stored.get("note", "")
    if storage is None or type(note) is not str or (storage == "bounded" and days is None):
        return None
    outside = stored.get("outside_bodies")
    return Terms(
        storage,
        bounded_days=(days or 0) if storage == "bounded" else 0,
        note=note,
        outside_bodies=None if outside is None else ("allow" if outside == "allow" else "deny"),
    )


def parse_action(raw: str) -> DeletionAction:
    """The stored deletion action; `withhold` for a value this build cannot read, '' as
    well, as the card read that withholds documents (`store.catalog.withholding_cards`)
    takes every value but `flag`."""
    return next((a for a in _ACTIONS if a == raw), "withhold")


def card_contract(columns: Mapping[str, Any] | None) -> CardContract:
    """The contract a card row's columns hold; none for no row."""
    if columns is None:
        return CardContract()
    raw_terms = str(columns.get("terms_override") or "")
    terms = parse_terms(raw_terms) if raw_terms else None
    unread = bool(raw_terms) and terms is None
    return CardContract(
        mode_choices=parse_choices(str(columns.get("mode_choices") or "{}")),
        lag_bounds=parse_bounds(str(columns.get("lag_bounds") or "{}")),
        terms=_FORBIDDEN if unread else terms,
        terms_unread=unread,
        deletion_lag_action=parse_action(str(columns.get("deletion_lag_action", "flag"))),
    )


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def rung_json(rung: Rung) -> dict[str, Any]:
    """A rung as it is stored and served: a card's `RungView`."""
    return {"name": rung.name, "days": rung.days, "ttl_s": rung.ttl_s}


def terms_json(terms: Terms) -> dict[str, Any]:
    """`terms` as stored and served; `outside_bodies` only when the terms state it, so
    terms that do not keep the form an earlier build wrote."""
    days = terms.bounded_days if terms.storage == "bounded" else None
    out: dict[str, Any] = {"storage": terms.storage, "bounded_days": days, "note": terms.note}
    if terms.outside_bodies is not None:
        out["outside_bodies"] = terms.outside_bodies
    return out


# The card columns a contract is stored in (`columns_of`).
CONTRACT_COLUMNS: Final = ("mode_choices", "lag_bounds", "terms_override")


def columns_of(new: CardContract, stored: CardContract) -> dict[str, str]:
    """The card columns whose part `new` changes from `stored`, as canonical JSON, so a
    part this build could not read is written only when the call replaces it."""
    out: dict[str, str] = {}
    if new.mode_choices != stored.mode_choices and new.mode_choices is not None:
        out["mode_choices"] = _canonical({n: rung_json(r) for n, r in new.mode_choices.items()})
    if new.lag_bounds != stored.lag_bounds:
        out["lag_bounds"] = _canonical(dict(new.lag_bounds))
    if (new.terms, new.terms_unread) != (stored.terms, stored.terms_unread):
        out["terms_override"] = "" if new.terms is None else _canonical(terms_json(new.terms))
    if new.deletion_lag_action != stored.deletion_lag_action:
        out["deletion_lag_action"] = new.deletion_lag_action
    return out


def effective_bounds(declared: LagBounds, stored: CardContract, deletion_max_s: int) -> LagBounds:
    """Per clock, the tighter of the spec's bound and the admin's, the deletion bound cut
    to the deployment's maximum."""
    return clamp_deletion(tighter_bounds(declared, stored.lag_bounds), deletion_max_s)


def within_bound(choice: Rung | None, permissions_s: int) -> Rung | None:
    """`choice` with a cache's time to live cut to the permission bound, so a bound that
    tightened after the choice was set (a new spec's, the deployment's) never leaves a
    cached result outliving a permission change."""
    if choice is None or choice.name != "cache" or (choice.ttl_s or 0) <= permissions_s:
        return choice
    return replace(choice, ttl_s=permissions_s)


def effective_terms(declared: Terms, stored: CardContract) -> Terms:
    """The stricter of the spec's terms and the admin's; the admin's when both are as
    strict."""
    return tighter_terms(declared, stored.terms)


def _alternatives(
    rung: RungName, held: frozenset[Word], *, team_namespace: bool, access: str
) -> str:
    """The unproven words of each way the rung can be proven, in WORDS order: `a`, `a and
    b`, or several ways joined by `or`."""
    ways = modes.required(rung, team_namespace=team_namespace, access=access)
    unproven = dict.fromkeys(
        tuple(word for word in WORDS if word in way - held) for way in ways if way - held
    )
    joiner = ", or " if any(len(words) > 1 for words in unproven) else " or "
    return joiner.join(" and ".join(words) for words in unproven)


def _limit(clock: ClockName, declared: LagBounds, deletion_max_s: int) -> int:
    bound: int = getattr(declared, f"{clock}_s")
    return min(bound, deletion_max_s) if clock == "deletion" else bound


def _check_names(sent: Mapping[str, Rung | None], names: Sequence[str]) -> None:
    """Each data set given a rung is one the source declares. A None removes a choice of
    any name, so one the spec no longer declares can still be removed."""
    for name, choice in sent.items():
        if choice is not None and name not in names:
            raise ChoiceRefused(
                "unknown_data_set",
                f"the source declares no data set {name!r}; its data sets are {', '.join(names)}",
                data_set=name,
            )


def _check_rung(
    name: str,
    choice: Rung,
    *,
    contract: Contract,
    terms: Terms,
    team_namespace: bool,
    access: str,
    assigned: bool,
    kind: str,
    kept: bool = False,
) -> None:
    """Whether the data set `name` may take `choice`: its words proven, at most what the
    terms allow, and no copy over an `access` this build does not know. A `kept` rung,
    one the card keeps through an approval of a revision of the spec, is held to its
    words alone: the revision's terms cut it in the view (`modes.mode_for`), as any
    spec's do."""
    data_set = next(ds for ds in contract.data_sets if ds.name == name)
    caps = contract.capabilities
    flags = modes.ModeFlags(team_namespace=team_namespace, access=access)
    by_terms = modes.terms_ceiling(terms)
    verb = "keep" if kept else "take"
    try:
        modes.check_choice(choice, None if kept else by_terms, caps, data_set, **flags)
    except modes.RungUnproven as e:
        words = _alternatives(choice.name, modes.held(caps, data_set), **flags)
        if kept:
            why = (
                "not proven by the revision; send a lower rung with the approval, or qualify "
                "a revision that proves this one"
            )
        elif assigned:
            why = "not proven under the current spec; qualify the source and set it again"
        else:
            ceiling = rung_text(modes.capability_ceiling(caps, data_set, **flags))
            why = (
                f"not proven for the {kind} kind in this release; its proven words allow "
                f"at most {ceiling}"
            )
        raise ChoiceRefused(
            "rung_unproven",
            f"data set {name!r} cannot {verb} rung {choice.name!r}: {words} {why}",
            data_set=name,
            rung=choice.name,
            missing=list(e.missing),
        ) from None
    except modes.RungAboveCeiling as e:
        if kept or e.ceiling != by_terms:
            # Bound by the capability ceiling alone: a copy rung over an `access` this
            # build does not know, which misses no word (`modes.check_choice`).
            raise ChoiceRefused(
                "rung_unproven",
                f"data set {name!r} cannot {verb} rung {choice.name!r}: this build keeps no "
                f"copy of a source whose access is {access!r}",
                data_set=name,
                rung=choice.name,
                missing=[],
            ) from None
        raise ChoiceRefused(
            "terms_ceiling",
            f"data set {name!r} cannot take rung {choice.name!r}: the source's terms allow "
            f"at most {rung_text(by_terms)}",
            data_set=name,
            rung=choice.name,
        ) from None


def _check_ttl(name: str, choice: Rung, permissions_s: int) -> None:
    """A cache keeps a result no longer than the permission bound, so no cached result
    outlives a permission change."""
    if choice.name == "cache" and (choice.ttl_s or 0) > permissions_s:
        raise ChoiceRefused(
            "cache_ttl_over_bound",
            f"data set {name!r}: a cache may keep a result at most the permission lag "
            f"bound, {permissions_s}s",
            data_set=name,
            bound_s=permissions_s,
        )


def validate_change(
    change: ContractChange,
    *,
    contract: Contract,
    stored: CardContract,
    deletion_max_s: int,
    team_namespace: bool,
    access: str,
    assigned: bool,
    kind: str,
    always_withhold: bool,
    prove_kept: bool = False,
) -> CardContract:
    """The card's contract after `change`, or ChoiceRefused for the first check it fails,
    in this order: each data set given a rung is one the source declares; no rung is
    `delegated`; each lag bound is at most the spec's (the deletion bound also at most
    `deletion_max_s`); the terms keep no more than the spec's; then per declared data set,
    in name order, a rung sent has its words proven under `contract.capabilities` and is
    at most what the terms allow, and a cache sent, or a stored one when the call moves
    the permission bound, keeps a result no longer than that bound; last, `flag` is no
    deletion action of a source whose copies always withhold past the deletion bound
    (`always_withhold`: a mirrored source or a worker copy). With `prove_kept`, as for an
    approval of a revision of the spec, a stored rung the call does not send also has its
    words proven; the revision's terms and bounds cut it in the view and refuse nothing,
    as a new spec's do, and one off the ladder reads as `none`. A data set given None,
    declared or not, loses its choice; the choice of one the source no longer declares
    binds no check, since no view reads it. `assigned` says the source can be qualified,
    which a refusal of unproven words tells the admin to do; otherwise it names `kind`'s
    release."""
    sent = change.modes or {}
    names = [ds.name for ds in contract.data_sets]  # in declared order, as refusals list them
    _check_names(sent, names)
    for name, choice in sent.items():
        if choice is not None and choice.name == "delegated":
            raise ChoiceRefused(
                "mode_not_built",
                "the delegated rung is reserved and not built; choose none, live, cache, "
                "rolling or index",
                data_set=name,
            )
    new = stored
    if change.lag_bounds is not None:
        for clock, seconds in change.lag_bounds.items():
            limit = _limit(clock, contract.lag_bounds, deletion_max_s)
            if seconds > limit:
                raise ChoiceRefused(
                    "lag_bound_looser",
                    f"the {clock} lag bound can only be tightened: {seconds}s is above {limit}s",
                    clock=clock,
                    limit=limit,
                )
        new = replace(new, lag_bounds={**new.lag_bounds, **change.lag_bounds})
    if change.terms is not None:
        if looser_terms(contract.terms, change.terms):
            allows = terms_text(contract.terms)
            if change.terms.outside_bodies == "allow" and contract.terms.outside_bodies != "allow":
                allows = "no outside senders' bodies"
            raise ChoiceRefused(
                "terms_looser", f"terms can only be tightened: the spec allows {allows}"
            )
        new = replace(new, terms=change.terms, terms_unread=False)
    if change.modes is not None:
        # A choice this build could not read is replaced, never merged into.
        choices = dict(new.mode_choices or {})
        for name, choice in sent.items():
            if choice is None:
                choices.pop(name, None)
            else:
                choices[name] = choice
        new = replace(new, mode_choices=choices)
    terms = effective_terms(contract.terms, new)
    permissions_s = effective_bounds(contract.lag_bounds, new, deletion_max_s).permissions_s
    # A stored cache is held to the bound only when this call moves it: one a bound
    # tightened without the call (a new spec's, the deployment's) is cut by the view
    # (`within_bound`), so it refuses no other change.
    before_s = effective_bounds(contract.lag_bounds, stored, deletion_max_s).permissions_s
    bound_moved = permissions_s != before_s
    for name, choice in sorted((new.mode_choices or {}).items()):
        if name not in names:
            continue  # a data set the spec dropped: no view reads its choice
        chosen = sent.get(name) is not None
        kept = not chosen and prove_kept and choice.name in modes.ORDER
        if chosen or kept:
            _check_rung(
                name,
                choice,
                contract=contract,
                terms=terms,
                team_namespace=team_namespace,
                access=access,
                assigned=assigned,
                kind=kind,
                kept=kept,
            )
        if chosen or bound_moved:
            _check_ttl(name, choice, permissions_s)
    if change.deletion_lag_action is not None:
        if change.deletion_lag_action == "flag" and always_withhold:
            raise ChoiceRefused(
                "deletion_always_withheld",
                "a mirrored source or a worker copy always withholds past its deletion "
                "bound; flag does not apply",
            )
        new = replace(new, deletion_lag_action=change.deletion_lag_action)
    return new


def terms_text(terms: Terms) -> str:
    """`allowed`, `bounded(<days>)` or `forbidden`."""
    return f"bounded({terms.bounded_days})" if terms.storage == "bounded" else terms.storage
