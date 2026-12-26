"""The mode ladder over every combination of proven words, access, terms and admin
choice, the refusals of an admin's choice, the quality tiers and the four clocks."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from itertools import combinations, product
from typing import get_args

import pytest

from server.knowledge.domain import modes
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.source_contract import (
    ACCESS_WORDS,
    Capabilities,
    ClockName,
    DataSet,
    QualificationReport,
    Terms,
    Word,
    WordResult,
    capabilities_from,
)

DIGEST = "c" * 64
NOW = datetime.fromtimestamp(1_800_000_000, UTC)
# The words a rung can rely on.
EIGHT: tuple[Word, ...] = (
    "listing",
    "list_changes",
    "removal_evidence",
    "complete_enumeration",
    "live_ops",
    "service_auth",
    "document_permissions",
    "person_listing",
)
# The word a copy rung needs by each access, written out apart from ACCESS_WORDS; any
# other access is one no build knows.
NAMESPACE, OTHER = "namespace", "other"
COPY_WORD: dict[str, str | None] = {
    NAMESPACE: None,
    "mirrored": "document_permissions",
    "observed": "person_listing",
}
ACCESSES = (*COPY_WORD, OTHER)
LADDER = ("none", "live", "cache", "rolling", "index")
TERMS = (Terms("allowed"), Terms("bounded", 30), Terms("forbidden"))
ADMIN = (
    None,
    Rung("none"),
    Rung("live"),
    Rung("cache", ttl_s=600),
    Rung("rolling", days=7),
    Rung("index"),
)


def _caps(proven: Iterable[Word], declared: Iterable[Word] = EIGHT) -> Capabilities:
    """Every word of `declared` declared; those in `proven` proven, the rest failed."""
    held = frozenset(proven)
    results = tuple(
        WordResult(w, "proven" if w in held else "failed", "" if w in held else "rule", "f")
        for w in declared
    )
    report = QualificationReport(DIGEST, "offline", "v1", results, NOW)
    return capabilities_from(declared, report, DIGEST)


DATA_SET = DataSet("all", frozenset(EIGHT))


def _serves(rung: str, proven: frozenset[str], *, team: bool, access: str) -> bool:
    """Whether the proven words carry a rung, written from the contract's rules rather
    than from REQUIRES: a copy of a mirrored source's items needs
    `document_permissions`, of an observed source's `person_listing`, and of an access no
    build knows is never kept; a team credential's copies need `service_auth`, a read at
    request time `live_ops`, a rolling window a listing, and an index a listing kept in
    step by its changes and by proof of removal or a complete enumeration."""
    if rung == "none":
        return True
    if rung != "live":  # a rung that keeps copies
        if access not in COPY_WORD:
            return False
        word = COPY_WORD[access]
        if word is not None and word not in proven:
            return False
    if team and rung in ("rolling", "index") and "service_auth" not in proven:
        return False
    if rung in ("live", "cache"):
        return "live_ops" in proven
    if rung == "rolling":
        return "listing" in proven
    return {"listing", "list_changes"} <= proven and bool(
        {"removal_evidence", "complete_enumeration"} & proven
    )


def _oracle(
    proven: frozenset[str], *, team: bool, access: str, terms: Terms, admin: Rung | None
) -> Rung:
    """The lowest of the three ceilings, stepped down to the highest rung the words carry."""

    def serves(name: str) -> bool:
        return _serves(name, proven, team=team, access=access)

    capability = Rung(max((n for n in LADDER if serves(n)), key=LADDER.index))
    by_terms = {
        "allowed": Rung("index"),
        "bounded": Rung("rolling", days=terms.bounded_days),
        "forbidden": Rung("live"),
    }[terms.storage]
    ceilings = [r for r in (capability, by_terms, admin) if r is not None]
    rank = min(LADDER.index(r.name) for r in ceilings)
    tied = [r for r in ceilings if LADDER.index(r.name) == rank]
    lowest = Rung(
        LADDER[rank],
        days=min((r.days for r in tied if r.days is not None), default=None),
        ttl_s=min((r.ttl_s for r in tied if r.ttl_s is not None), default=None),
    )
    if serves(lowest.name):
        return lowest
    return Rung(next(n for n in reversed(LADDER[:rank]) if serves(n)))


SUBSETS = [frozenset(c) for k in range(len(EIGHT) + 1) for c in combinations(EIGHT, k)]
CAPS = [(proven, _caps(proven)) for proven in SUBSETS]


@pytest.mark.parametrize(("terms", "admin"), list(product(TERMS, ADMIN)))
def test_the_computed_mode_is_the_lowest_ceiling_stepped_down(
    terms: Terms, admin: Rung | None
) -> None:
    """Every subset of the eight words a rung relies on, on a team credential or not, over
    a namespace-wide, mirrored, observed or unknown access: 256 x 2 x 4 cases for each
    terms and admin pair, 36,864 in all. A mirrored source computes as one whose items
    carry their own permissions always did, a namespace-wide one as one whose items do
    not."""
    assert len(SUBSETS) == 256
    wrong = []
    for (proven, caps), team, access in product(CAPS, (False, True), ACCESSES):
        got = modes.mode(caps, DATA_SET, terms, admin, team_namespace=team, access=access)
        want = _oracle(proven, team=team, access=access, terms=terms, admin=admin)
        rungs = modes.provable(caps, DATA_SET, team_namespace=team, access=access)
        rank = LADDER.index(got.computed.name)
        ceilings = (got.capability_ceiling, got.terms_ceiling, admin)
        if (
            got.computed != want
            or got.computed.name not in rungs
            or any(rank > LADDER.index(c.name) for c in ceilings if c is not None)
        ):
            wrong.append((sorted(proven), team, access, got.computed, want))
    assert not wrong, wrong[:5]


def test_the_access_words_name_the_mirrored_and_observed_words() -> None:
    assert {k: v for k, v in COPY_WORD.items() if v is not None} == ACCESS_WORDS


def test_an_observed_sources_copies_need_person_listing_and_not_document_permissions() -> None:
    for rung in modes.COPY_RUNGS:
        for team in (False, True):
            observed = modes.required(rung, team_namespace=team, access="observed")
            mirrored = modes.required(rung, team_namespace=team, access="mirrored")
            assert observed and all(
                "person_listing" in alt and "document_permissions" not in alt for alt in observed
            )
            assert [alt - {"person_listing"} for alt in observed] == [
                alt - {"document_permissions"} for alt in mirrored
            ]
    caps = _caps(set(EIGHT) - {"person_listing"})
    got = modes.mode(caps, DATA_SET, Terms("allowed"), None, team_namespace=True, access="observed")
    assert got.capability_ceiling == Rung("live") and got.missing == ("person_listing",)


def test_an_unknown_access_proves_no_copy_rung() -> None:
    """Fails when an access this build does not know reads as namespace-wide, keeping
    copies whose readers it cannot check, or when finding nothing to name raises."""
    caps = _caps(EIGHT)
    for team in (False, True):
        assert modes.provable(caps, DATA_SET, team_namespace=team, access=OTHER) == {
            "none",
            "live",
        }
        assert all(
            not modes.required(r, team_namespace=team, access=OTHER) for r in modes.COPY_RUNGS
        )
    got = modes.mode(caps, DATA_SET, Terms("allowed"), None, team_namespace=False, access=OTHER)
    assert got.capability_ceiling == got.computed == Rung("live")
    assert got.missing == ()
    with pytest.raises(modes.RungAboveCeiling) as refused:
        modes.check_choice(
            Rung("cache", ttl_s=60),
            got.capability_ceiling,
            caps,
            DATA_SET,
            team_namespace=False,
            access=OTHER,
        )
    assert refused.value.ceiling == Rung("live")
    # The capability ceiling bounds the choice whatever ceiling the caller passes.
    for choice in (Rung("cache", ttl_s=60), Rung("rolling", days=7), Rung("index")):
        with pytest.raises(modes.RungAboveCeiling) as refused:
            modes.check_choice(
                choice, Rung("index"), caps, DATA_SET, team_namespace=False, access=OTHER
            )
        assert refused.value.ceiling == Rung("live")
    modes.check_choice(
        Rung("live"), Rung("live"), caps, DATA_SET, team_namespace=False, access=OTHER
    )


def test_terms_that_forbid_copies_without_live_ops_serve_nothing() -> None:
    caps = _caps({"listing", "list_changes", "removal_evidence"})
    got = modes.mode(
        caps, DATA_SET, Terms("forbidden"), None, team_namespace=False, access=NAMESPACE
    )
    assert got.capability_ceiling == Rung("index")
    assert got.terms_ceiling == Rung("live")
    assert got.computed == Rung("none")


def test_bounded_terms_over_a_proven_index_keep_a_rolling_window() -> None:
    caps = _caps({"listing", "list_changes", "complete_enumeration"})
    bounded = Terms("bounded", 30)
    got = modes.mode(caps, DATA_SET, bounded, None, team_namespace=False, access=NAMESPACE)
    assert got.computed == Rung("rolling", days=30)
    chosen = modes.mode(
        caps, DATA_SET, bounded, Rung("rolling", days=7), team_namespace=False, access=NAMESPACE
    )
    assert chosen.computed == Rung("rolling", days=7)
    assert chosen.admin_choice == Rung("rolling", days=7)


def test_of_equal_rungs_the_tighter_window_or_ttl_is_lower() -> None:
    index, rolling_30, cache_60 = Rung("index"), Rung("rolling", days=30), Rung("cache", ttl_s=60)
    every = frozenset(modes.ORDER)
    assert modes.mode_for(index, rolling_30, Rung("rolling"), provable_rungs=every) == rolling_30
    assert (
        modes.mode_for(index, rolling_30, Rung("rolling", days=90), provable_rungs=every)
        == rolling_30
    )
    assert (
        modes.mode_for(cache_60, index, Rung("cache", ttl_s=600), provable_rungs=every) == cache_60
    )
    assert modes.mode_for(index, Rung("index"), None, provable_rungs=every) == index


def test_mode_for_steps_down_to_the_rungs_it_is_given() -> None:
    index = Rung("index")
    copies = frozenset({"none", "rolling", "index"})
    assert modes.mode_for(index, Rung("live"), None, provable_rungs=copies) == Rung("none")
    reads = frozenset({"none", "live"})
    assert modes.mode_for(index, index, Rung("cache", ttl_s=60), provable_rungs=reads) == Rung(
        "live"
    )


def test_an_admin_choice_off_the_ladder_serves_nothing() -> None:
    """A rung a later build may store, such as `delegated`, cannot be ranked here, so it
    bounds the mode at `none` rather than being dropped."""
    index, delegated = Rung("index"), Rung("delegated")
    got = modes.mode(
        _caps(EIGHT),
        DATA_SET,
        Terms("allowed"),
        delegated,
        team_namespace=False,
        access=NAMESPACE,
    )
    assert got.capability_ceiling == index
    assert got.computed == Rung("none")
    assert got.admin_choice == delegated
    every = frozenset(modes.ORDER)
    assert modes.mode_for(index, index, delegated, provable_rungs=every) == Rung("none")


@pytest.mark.parametrize(
    ("rung", "text"),
    [
        (Rung("index"), "index"),
        (Rung("rolling", days=30), "rolling(30)"),
        (Rung("cache", ttl_s=600), "cache(600s)"),
        (Rung("delegated"), "delegated"),
    ],
)
def test_a_rung_prints_its_window_or_ttl(rung: Rung, text: str) -> None:
    assert str(rung) == text


def test_terms_with_zero_bounded_days_keep_one_day() -> None:
    assert modes.terms_ceiling(Terms("bounded")) == Rung("rolling", days=1)


def test_a_word_the_data_set_does_not_declare_carries_no_rung() -> None:
    caps = _caps({"listing"})
    channel = DataSet("channel", frozenset({"live_ops"}))
    assert modes.provable(caps, channel, team_namespace=False, access=NAMESPACE) == {"none"}
    assert modes.capability_ceiling(caps, channel, team_namespace=False, access=NAMESPACE) == Rung(
        "none"
    )


def test_nothing_proven_computes_none() -> None:
    caps = capabilities_from(EIGHT, None, DIGEST)
    got = modes.mode(caps, DATA_SET, Terms("allowed"), None, team_namespace=False, access=NAMESPACE)
    assert got.computed == got.capability_ceiling == Rung("none")
    assert got.missing == ("live_ops",)


@pytest.mark.parametrize(
    ("proven", "team", "missing"),
    [
        ({"live_ops"}, False, ("listing",)),
        ({"listing"}, False, ("removal_evidence", "list_changes")),
        ({"listing", "list_changes"}, False, ("removal_evidence",)),
        ({"listing", "service_auth"}, True, ("removal_evidence", "list_changes")),
        ({"listing", "list_changes", "complete_enumeration", "live_ops"}, True, ("service_auth",)),
        ({"listing", "list_changes", "removal_evidence"}, False, ()),
    ],
)
def test_missing_names_the_cheapest_way_one_rung_up(
    proven: set[Word], team: bool, missing: tuple[Word, ...]
) -> None:
    got = modes.mode(
        _caps(proven), DATA_SET, Terms("allowed"), None, team_namespace=team, access=NAMESPACE
    )
    assert got.missing == missing


def test_required_adds_service_auth_and_the_access_word_where_they_apply() -> None:
    for rung in modes.ORDER:
        plain = modes.required(rung, team_namespace=False, access=NAMESPACE)
        assert plain == modes.REQUIRES[rung]
        team = modes.required(rung, team_namespace=True, access=NAMESPACE)
        adds_auth = rung in ("rolling", "index")
        assert all(("service_auth" in alt) == adds_auth for alt in team), rung
        for access, word in ACCESS_WORDS.items():
            per_reader = modes.required(rung, team_namespace=False, access=access)
            assert per_reader and all(
                (word in alt) == (rung in modes.COPY_RUNGS) for alt in per_reader
            ), (rung, access)


def test_the_tables_are_read_only() -> None:
    with pytest.raises(TypeError):
        modes.REQUIRES["index"] = (frozenset(),)  # type: ignore[index]


# An admin's choice


def _check(choice: Rung, ceiling: Rung, proven: Iterable[Word]) -> None:
    modes.check_choice(
        choice, ceiling, _caps(proven), DATA_SET, team_namespace=False, access=NAMESPACE
    )


def test_delegated_is_not_built() -> None:
    with pytest.raises(modes.ModeNotBuilt):
        _check(Rung("delegated"), Rung("index"), EIGHT)


def test_a_rung_whose_words_do_not_hold_names_its_cheapest_missing_words() -> None:
    proven: set[Word] = {"listing", "removal_evidence"}
    ceiling = modes.capability_ceiling(
        _caps(proven), DATA_SET, team_namespace=False, access=NAMESPACE
    )
    with pytest.raises(modes.RungUnproven) as refused:
        _check(Rung("index"), ceiling, proven)
    assert refused.value.rung == "index" and refused.value.missing == ("list_changes",)
    assert str(refused.value) == "index needs list_changes proven"


def test_a_rung_above_the_ceiling_is_refused() -> None:
    proven: set[Word] = {"listing", "list_changes", "removal_evidence"}
    caps = _caps(proven)
    capability = modes.capability_ceiling(caps, DATA_SET, team_namespace=False, access=NAMESPACE)
    ceiling = min(
        capability, modes.terms_ceiling(Terms("forbidden")), key=lambda r: LADDER.index(r.name)
    )
    with pytest.raises(modes.RungAboveCeiling) as refused:
        _check(Rung("index"), ceiling, proven)
    assert refused.value.rung == Rung("index") and refused.value.ceiling == Rung("live")
    assert str(refused.value) == "index is above the source's ceiling, live"


@pytest.mark.parametrize("choice", [Rung("rolling", days=60), Rung("rolling")])
def test_a_longer_window_than_the_ceilings_is_refused(choice: Rung) -> None:
    """On the ceiling's rung a longer window is above it, and a window with no bound is
    the longest."""
    with pytest.raises(modes.RungAboveCeiling) as refused:
        _check(choice, Rung("rolling", days=30), {"listing"})
    assert str(refused.value) == f"{choice} is above the source's ceiling, rolling(30)"


def test_a_provable_choice_within_the_ceiling_passes() -> None:
    proven: set[Word] = {"listing", "list_changes", "removal_evidence"}
    _check(Rung("rolling", days=7), Rung("index"), proven)
    _check(Rung("index"), Rung("index"), proven)
    _check(Rung("none"), Rung("none"), ())
    _check(Rung("rolling", days=30), Rung("rolling", days=30), proven)
    _check(Rung("rolling", days=7), Rung("rolling", days=30), proven)
    _check(Rung("rolling", days=7), Rung("rolling"), proven)


CHOICES = [rung for rung in ADMIN if rung is not None]


def test_a_kept_choice_is_provable_and_computes_as_itself_under_any_ceiling() -> None:
    """Every subset of the eight words, on a team credential or not, over every access,
    each rung chosen under an `index` ceiling: fails when a choice the check keeps is not
    provable or computes as another rung, as a copy rung over an unknown access would."""
    wrong = []
    for (proven, caps), team, access, choice in product(CAPS, (False, True), ACCESSES, CHOICES):
        try:
            modes.check_choice(
                choice, Rung("index"), caps, DATA_SET, team_namespace=team, access=access
            )
        except (modes.RungUnproven, modes.RungAboveCeiling):
            continue
        got = modes.mode(
            caps, DATA_SET, Terms("allowed"), choice, team_namespace=team, access=access
        )
        if got.computed != choice or not _serves(choice.name, proven, team=team, access=access):
            wrong.append((sorted(proven), team, access, choice))
    assert not wrong, wrong[:5]


# Quality tiers


@pytest.mark.parametrize(
    ("access", "tier"),
    [
        (NAMESPACE, "indexed_namespace"),
        ("mirrored", "indexed_mirrored"),
        ("observed", "indexed_mirrored"),
        (OTHER, "indexed_mirrored"),
    ],
)
def test_only_a_namespace_wide_index_is_indexed_for_the_namespace(access: str, tier: str) -> None:
    """Fails when an index of copies read per reader, an observed source's among them,
    claims reach over the whole namespace."""
    for fetchable in (False, True):
        assert modes.quality_tier(Rung("index"), access=access, fetchable=fetchable) == tier


@pytest.mark.parametrize(
    ("rung", "fetchable", "tier"),
    [
        (Rung("rolling", days=30), False, "rolling"),
        (Rung("rolling", days=30), True, "rolling"),
        (Rung("cache", ttl_s=60), False, "cached"),
        (Rung("cache"), True, "cached"),
        (Rung("live"), False, "live"),
        (Rung("live"), True, "live"),
        (Rung("none"), True, "fetch_only"),
        (Rung("none"), False, None),
    ],
)
def test_every_other_rung_has_one_tier_for_every_access(
    rung: Rung, fetchable: bool, tier: str | None
) -> None:
    for access in ACCESSES:
        assert modes.quality_tier(rung, access=access, fetchable=fetchable) == tier, access


# The four clocks

BOUND = 3600
PAST = {
    "content": "behind",
    "permissions": "withheld",
    "discoverability": "withheld",
    "deletion": "behind",
}
CLOCKS: tuple[ClockName, ...] = get_args(ClockName)


def _state(
    name: ClockName,
    at: datetime | None,
    bound_s: int = BOUND,
    *,
    now: datetime = NOW,
    applies: bool = True,
    action: modes.DeletionAction = "flag",
    always: bool = False,
) -> modes.ClockState:
    return modes.clock_state(
        name, at, bound_s, now, applies=applies, deletion_action=action, always_withhold=always
    )


@pytest.mark.parametrize("name", CLOCKS)
@pytest.mark.parametrize(
    ("offset_s", "bound_s", "within"),
    [
        (None, BOUND, False),  # the evidence could not be read
        (0, BOUND, True),
        (-BOUND, BOUND, True),
        (-(BOUND + 1), BOUND, False),
        (modes.CLOCK_SKEW_S, BOUND, True),
        (modes.CLOCK_SKEW_S + 1, BOUND, False),  # further ahead than any skew
        (-10, 0, False),  # no usable bound
        (-10, -60, False),
    ],
)
def test_a_clock_is_current_only_within_its_bound(
    name: ClockName, offset_s: int | None, bound_s: int, within: bool
) -> None:
    at = None if offset_s is None else NOW + timedelta(seconds=offset_s)
    assert _state(name, at, bound_s) == ("current" if within else PAST[name])


@pytest.mark.parametrize(
    ("action", "always", "state"),
    [
        ("flag", False, "behind"),
        ("withhold", False, "withheld"),
        ("flag", True, "withheld"),
        ("withhold", True, "withheld"),
    ],
)
def test_deletion_past_its_bound_withholds_by_action_or_always(
    action: modes.DeletionAction, always: bool, state: str
) -> None:
    late = NOW - timedelta(seconds=BOUND + 1)
    assert _state("deletion", late, action=action, always=always) == state
    assert _state("deletion", None, action=action, always=always) == state
    assert _state("deletion", NOW, action=action, always=always) == "current"


@pytest.mark.parametrize("name", ["content", "permissions", "discoverability"])
def test_the_deletion_action_moves_no_other_clock(name: ClockName) -> None:
    late = NOW - timedelta(seconds=BOUND + 1)
    assert _state(name, late, action="withhold", always=True) == PAST[name]


@pytest.mark.parametrize("name", CLOCKS)
def test_a_clock_that_does_not_apply_reads_not_applicable(name: ClockName) -> None:
    assert _state(name, None, applies=False) == "not_applicable"
    assert _state(name, NOW, applies=False, action="withhold", always=True) == "not_applicable"


def test_a_naive_time_reads_as_utc() -> None:
    naive = (NOW - timedelta(seconds=10)).replace(tzinfo=None)
    assert _state("content", naive) == "current"
    assert _state("content", NOW - timedelta(seconds=10), now=NOW.replace(tzinfo=None)) == "current"
    stale = (NOW - timedelta(seconds=BOUND + 1)).replace(tzinfo=None)
    assert _state("permissions", stale) == "withheld"


@pytest.mark.parametrize(
    ("at", "incident"),
    [
        (NOW - timedelta(seconds=1.9 * BOUND), False),
        (NOW - timedelta(seconds=2.1 * BOUND), True),
        (None, True),
    ],
)
def test_a_deletion_incident_starts_past_twice_the_bound(
    at: datetime | None, incident: bool
) -> None:
    assert modes.deletion_incident(at, BOUND, NOW) is incident


def test_a_deletion_incident_without_a_bound() -> None:
    assert modes.deletion_incident(NOW, 0, NOW) is True
