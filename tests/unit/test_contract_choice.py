"""A namespace admin's choice of a source's contract: each refusal of `validate_change`
with the reason and fields it names, the choices it keeps and removes, the wire shapes a
call sends, and how a stored choice reads back, an unreadable one never above `none`."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import pydantic
import pytest

from server.knowledge.api.models_catalog import RungView
from server.knowledge.api.models_contract import (
    LagBoundsInput,
    RungChoice,
    TermsInput,
    change_of,
)
from server.knowledge.domain import contract_choice, modes
from server.knowledge.domain.contract_choice import (
    UNREAD,
    CardContract,
    ChoiceRefused,
    ContractChange,
    card_contract,
    columns_of,
    validate_change,
)
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.source_contract import (
    Capabilities,
    Contract,
    DataSet,
    LagBounds,
    QualificationReport,
    Terms,
    Word,
    WordResult,
    capabilities_from,
)

DIGEST = "d" * 64
AT = datetime(2026, 12, 1, tzinfo=UTC)
BOUNDS = LagBounds(content_s=990, permissions_s=3600, discoverability_s=3600, deletion_s=86400)
DELETION_MAX = 259_200
ALLOWED = Terms("allowed")
EVERY: tuple[Word, ...] = (
    "listing",
    "list_changes",
    "removal_evidence",
    "complete_enumeration",
    "live_ops",
)


def _caps(proven: Iterable[Word], declared: Iterable[Word] = EVERY) -> Capabilities:
    held = frozenset(proven)
    results = tuple(
        WordResult(w, "proven" if w in held else "failed", "" if w in held else "rule", "f")
        for w in declared
    )
    return capabilities_from(
        declared, QualificationReport(DIGEST, "live", "v1", results, AT), DIGEST
    )


def _contract(
    proven: Iterable[Word],
    *,
    terms: Terms = ALLOWED,
    sets: tuple[str, ...] = ("documents",),
) -> Contract:
    return Contract(
        version=2,
        engine="worker",
        data_sets=tuple(DataSet(name, frozenset(EVERY)) for name in sets),
        capabilities=_caps(proven),
        lag_bounds=BOUNDS,
        terms=terms,
        credential_mode="service",
        rate_budget=None,
    )


def _change(
    contract: Contract,
    change: ContractChange,
    stored: CardContract | None = None,
    *,
    assigned: bool = True,
    kind: str = "mcp",
    always_withhold: bool = False,
    access: str = "namespace",
    prove_kept: bool = False,
) -> CardContract:
    return validate_change(
        change,
        contract=contract,
        stored=stored if stored is not None else CardContract(),
        deletion_max_s=DELETION_MAX,
        team_namespace=False,
        access=access,
        assigned=assigned,
        kind=kind,
        always_withhold=always_withhold,
        prove_kept=prove_kept,
    )


def _refused(contract: Contract, change: ContractChange, **kw: Any) -> ChoiceRefused:
    with pytest.raises(ChoiceRefused) as caught:
        _change(contract, change, **kw)
    return caught.value


def _modes(**rungs: Rung | None) -> ContractChange:
    return ContractChange(modes=rungs)


# Fails when index over a source that proves neither removal word is kept, or its refusal
# does not name the cheapest missing word and both ways to prove it.
def test_index_without_a_removal_word_is_refused_naming_both_ways() -> None:
    refused = _refused(_contract({"listing", "list_changes"}), _modes(documents=Rung("index")))
    assert refused.reason == "rung_unproven"
    assert refused.extra == {
        "data_set": "documents",
        "rung": "index",
        "missing": ["removal_evidence"],
    }
    assert "removal_evidence or complete_enumeration" in str(refused)


# Fails when an assigned source's refusal does not say to qualify it, or a native kind's
# tells the admin to qualify what only a release proves.
def test_an_unproven_rung_names_the_way_on_for_the_source() -> None:
    contract = _contract({"listing"})
    assigned = _refused(contract, _modes(documents=Rung("index")), assigned=True)
    assert "qualify the source and set it again" in str(assigned)
    native = _refused(contract, _modes(documents=Rung("index")), assigned=False, kind="notion")
    assert "not proven for the notion kind in this release" in str(native)
    assert "its proven words allow at most rolling" in str(native)
    assert "qualify" not in str(native)


# Fails when a rung its words prove and its terms allow is refused, or is not stored.
def test_a_proven_rung_within_the_terms_is_kept() -> None:
    contract = _contract({"listing"}, terms=Terms("bounded", 30))
    kept = _change(contract, _modes(documents=Rung("rolling", days=28)))
    assert kept.choice("documents") == Rung("rolling", days=28)
    assert kept.mode_choices == {"documents": Rung("rolling", days=28)}


def test_a_rung_above_the_terms_is_refused() -> None:
    contract = _contract({"listing"}, terms=Terms("bounded", 30))
    refused = _refused(contract, _modes(documents=Rung("rolling", days=60)))
    assert refused.reason == "terms_ceiling"
    assert "at most rolling(30)" in str(refused)


# Fails when a copy rung over an access this build does not know is kept, sent or carried
# through an approval, or its refusal blames the terms: it misses no word, and no copy of
# such a source is provable.
@pytest.mark.parametrize("rung", [Rung("cache", ttl_s=60), Rung("rolling", days=7), Rung("index")])
def test_a_copy_rung_over_an_unknown_access_is_refused(rung: Rung) -> None:
    contract = _contract(EVERY)
    stored = CardContract(mode_choices={"documents": rung})
    sent = _refused(contract, _modes(documents=rung), access="other")
    kept = _refused(contract, ContractChange(), stored=stored, access="other", prove_kept=True)
    for refused in (sent, kept):
        assert refused.reason == "rung_unproven"
        assert refused.extra == {"data_set": "documents", "rung": rung.name, "missing": []}
        assert "access is 'other'" in str(refused)
    live = _change(contract, _modes(documents=Rung("live")), access="other")
    assert live.choice("documents") == Rung("live")


# Fails when null for a data set does not remove its choice, or is refused though the
# rung it removed is no longer proven.
def test_null_removes_a_choice_and_is_never_refused() -> None:
    stored = CardContract(mode_choices={"documents": Rung("index"), "other": Rung("live")})
    kept = _change(_contract(()), _modes(documents=None), stored)
    assert kept.mode_choices == {"other": Rung("live")}


# Fails when the choice of a data set a new spec dropped cannot be removed, still binds the
# checks of a change, or can be given a rung.
def test_a_choice_the_spec_no_longer_declares_is_removable_and_binds_nothing() -> None:
    tight = dataclasses.replace(_contract(EVERY), lag_bounds=LagBounds(990, 1800, 3600, 86400))
    stale = CardContract(
        mode_choices={"pages": Rung("cache", ttl_s=3600), "documents": Rung("index")}
    )
    removed = _change(tight, _modes(pages=None), stale)
    assert removed.mode_choices == {"documents": Rung("index")}
    # A stale cache above the permission bound refuses no other change.
    after = _change(tight, ContractChange(lag_bounds={"content": 600}), stale)
    assert after.mode_choices == stale.mode_choices
    assert after.lag_bounds == {"content": 600}
    refused = _refused(tight, _modes(pages=Rung("cache", ttl_s=900)), stored=stale)
    assert (refused.reason, refused.extra) == ("unknown_data_set", {"data_set": "pages"})


def test_the_delegated_rung_is_not_built() -> None:
    refused = _refused(_contract(EVERY), _modes(documents=Rung("delegated")))
    assert (refused.reason, refused.extra) == ("mode_not_built", {"data_set": "documents"})


def test_an_unknown_data_set_names_the_declared_ones() -> None:
    refused = _refused(_contract(EVERY, sets=("pages", "files")), _modes(tickets=Rung("none")))
    assert refused.reason == "unknown_data_set"
    assert "its data sets are pages, files" in str(refused)


def test_a_looser_lag_bound_is_refused_naming_its_clock() -> None:
    refused = _refused(_contract(EVERY), ContractChange(lag_bounds={"permissions": 7200}))
    assert refused.reason == "lag_bound_looser"
    assert refused.extra == {"clock": "permissions", "limit": 3600}
    kept = _change(_contract(EVERY), ContractChange(lag_bounds={"permissions": 600}))
    assert kept.lag_bounds == {"permissions": 600}


# Fails when a deletion bound above the deployment's maximum is kept because the spec's is
# higher still.
def test_a_deletion_bound_above_the_deployments_maximum_is_refused() -> None:
    loose = dataclasses.replace(_contract(EVERY), lag_bounds=LagBounds(990, 3600, 3600, 10**7))
    refused = _refused(loose, ContractChange(lag_bounds={"deletion": DELETION_MAX + 1}))
    assert (refused.reason, refused.extra["limit"]) == ("lag_bound_looser", DELETION_MAX)


# Fails when an admin may loosen the spec's terms, or may not tighten them.
def test_terms_are_only_tightened() -> None:
    contract = _contract(EVERY, terms=Terms("bounded", 30))
    refused = _refused(contract, ContractChange(terms=Terms("allowed")))
    assert refused.reason == "terms_looser"
    assert "the spec allows bounded(30)" in str(refused)
    assert _change(contract, ContractChange(terms=Terms("bounded", 10))).terms == Terms(
        "bounded", 10
    )
    assert _change(contract, ContractChange(terms=Terms("bounded", 30))).terms == Terms(
        "bounded", 30
    )


# Fails when terms as strict as the spec's are refused for their note, or the view keeps
# the spec's note over the one the admin wrote.
@pytest.mark.parametrize(
    "spec", [Terms("bounded", 30, "the spec's"), Terms("allowed"), Terms("forbidden")]
)
def test_terms_as_strict_as_the_specs_are_kept_with_their_note(spec: Terms) -> None:
    sent = dataclasses.replace(spec, note="Kept by contract")
    kept = _change(_contract(EVERY, terms=spec), ContractChange(terms=sent))
    assert kept.terms == sent
    assert contract_choice.effective_terms(spec, kept) == sent


# Fails when a cache keeps a result past the bound after which a permission change shows.
def test_a_cache_longer_than_the_permission_bound_is_refused() -> None:
    refused = _refused(_contract(EVERY), _modes(documents=Rung("cache", ttl_s=7200)))
    assert (refused.reason, refused.extra["bound_s"]) == ("cache_ttl_over_bound", 3600)
    # A tighter permission bound sent in the same call is the bound it is held to.
    change = ContractChange(
        modes={"documents": Rung("cache", ttl_s=900)}, lag_bounds={"permissions": 600}
    )
    assert _refused(_contract(EVERY), change).reason == "cache_ttl_over_bound"
    assert _change(_contract(EVERY), _modes(documents=Rung("cache", ttl_s=900))).choice(
        "documents"
    ) == Rung("cache", ttl_s=900)


# Fails when a call that tightens the permission bound leaves a stored cache longer than
# the bound it sets, unless the same call shortens or removes the cache.
def test_a_bound_tightened_below_a_stored_cache_is_refused() -> None:
    stored = CardContract(mode_choices={"documents": Rung("cache", ttl_s=3600)})
    tightened = ContractChange(lag_bounds={"permissions": 600})
    refused = _refused(_contract(EVERY), tightened, stored=stored)
    assert (refused.reason, refused.extra) == (
        "cache_ttl_over_bound",
        {"data_set": "documents", "bound_s": 600},
    )
    for modes_sent in ({"documents": Rung("cache", ttl_s=600)}, {"documents": None}):
        kept = _change(_contract(EVERY), dataclasses.replace(tightened, modes=modes_sent), stored)
        assert kept.lag_bounds == {"permissions": 600}


# Fails when a stored cache above a bound that tightened without the call (a new spec's,
# the deployment's) refuses a change that leaves both alone: the view cuts the cache.
def test_a_bound_tightened_elsewhere_refuses_no_other_change() -> None:
    tight = dataclasses.replace(_contract(EVERY), lag_bounds=LagBounds(990, 600, 3600, 86400))
    stored = CardContract(mode_choices={"documents": Rung("cache", ttl_s=3600)})
    for change in (ContractChange(terms=Terms("forbidden")), ContractChange(lag_bounds={})):
        assert _change(tight, change, stored).mode_choices == stored.mode_choices
    over = dataclasses.replace(stored, lag_bounds={"permissions": 600})
    after = _change(_contract(EVERY), ContractChange(lag_bounds={"content": 600}), over)
    assert after.lag_bounds == {"permissions": 600, "content": 600}
    # A call that sets that data set's cache is held to the bound.
    refused = _refused(tight, _modes(documents=Rung("cache", ttl_s=900)), stored=stored)
    assert (refused.reason, refused.extra["bound_s"]) == ("cache_ttl_over_bound", 600)


def test_a_cache_is_read_cut_to_the_bound_in_force() -> None:
    assert contract_choice.within_bound(Rung("cache", ttl_s=3600), 600) == Rung("cache", ttl_s=600)
    assert contract_choice.within_bound(Rung("cache", ttl_s=300), 600) == Rung("cache", ttl_s=300)
    assert contract_choice.within_bound(Rung("index"), 600) == Rung("index")
    assert contract_choice.within_bound(None, 600) is None


# Fails when a rung read from a card cannot be sent back as it reads.
def test_a_cards_rung_view_is_sent_back_unchanged() -> None:
    for view in (
        RungView(name="rolling", days=28),
        RungView(name="cache", ttl_s=900),
        RungView(name="index"),
    ):
        assert RungChoice.model_validate(view.model_dump()).model_dump() == view.model_dump()


@pytest.mark.parametrize(
    "sent",
    [
        {"name": "rolling"},
        {"name": "cache"},
        {"name": "index", "days": 3},
        {"name": "live", "ttl_s": 600},
        {"name": "rolling", "days": 0},
        {"name": "cache", "ttl_s": 10},
        {"name": "rolling", "days": 3, "window": 4},
    ],
)
def test_a_rung_of_the_wrong_shape_is_refused_on_the_wire(sent: dict[str, Any]) -> None:
    with pytest.raises(pydantic.ValidationError):
        RungChoice.model_validate(sent)


def test_terms_take_days_only_when_bounded() -> None:
    for sent in ({"storage": "bounded"}, {"storage": "allowed", "bounded_days": 3}):
        with pytest.raises(pydantic.ValidationError):
            TermsInput.model_validate(sent)
    with pytest.raises(pydantic.ValidationError):
        LagBoundsInput(content_s=10)


def test_the_wire_change_is_the_domains() -> None:
    change = change_of(
        {"documents": RungChoice(name="rolling", days=7), "pages": None},
        LagBoundsInput(content_s=600),
        TermsInput(storage="bounded", bounded_days=3, note="Kept three days."),
    )
    assert change.modes == {"documents": Rung("rolling", days=7), "pages": None}
    assert change.lag_bounds == {"content": 600}
    assert change.terms == Terms("bounded", 3, "Kept three days.")
    assert change_of(None, None, None) == ContractChange()
    assert change_of(None, None, None, "withhold") == ContractChange(deletion_lag_action="withhold")


# Fails when `flag` is kept for a source whose copies always withhold past the deletion
# bound, when `withhold` is refused for a native one, or when the action is written though
# the call did not change it.
def test_flag_is_refused_where_the_copies_always_withhold() -> None:
    contract = _contract(EVERY)
    refused = _refused(contract, ContractChange(deletion_lag_action="flag"), always_withhold=True)
    assert refused.reason == "deletion_always_withheld"
    held = _change(contract, ContractChange(deletion_lag_action="withhold"), always_withhold=True)
    assert held.deletion_lag_action == "withhold"

    native = _change(contract, ContractChange(deletion_lag_action="withhold"))
    assert columns_of(native, CardContract()) == {"deletion_lag_action": "withhold"}
    back = _change(contract, ContractChange(deletion_lag_action="flag"), native)
    assert columns_of(back, native) == {"deletion_lag_action": "flag"}
    kept = _change(contract, ContractChange(lag_bounds={"content": 600}), native)
    assert kept.deletion_lag_action == "withhold"
    assert "deletion_lag_action" not in columns_of(kept, native)


# Fails when a stored action this build cannot read, '' included, reads as anything but the
# `withhold` the read that leaves documents out takes it for, or when a row with no action
# column reads as anything but the column's default.
@pytest.mark.parametrize(
    ("raw", "action"),
    [("withhold", "withhold"), ("flag", "flag"), ("", "withhold"), ("hide", "withhold")],
)
def test_an_unknown_stored_action_reads_as_withhold(raw: str, action: str) -> None:
    assert card_contract({"deletion_lag_action": raw}).deletion_lag_action == action
    assert card_contract({}).deletion_lag_action == "flag"


# Fails when a stored value this build cannot read raises a data set above `none`, or is
# written back over by a change that never read it.
@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '{"documents": {"name": "teleport"}}',
        '{"documents": {"name": "rolling", "days": -1}}',
    ],
)
def test_an_unreadable_choice_reads_as_none(raw: str) -> None:
    stored = card_contract({"mode_choices": raw})
    assert stored.mode_choices is None
    assert stored.choice("documents") == Rung("none")
    contract = _contract(EVERY)
    found = modes.mode(
        contract.capabilities,
        contract.data_sets[0],
        contract.terms,
        stored.choice("documents"),
        team_namespace=False,
        access="namespace",
    )
    assert found.computed == Rung("none")
    # A change of the bounds alone leaves the unread choice as stored.
    after = _change(contract, ContractChange(lag_bounds={"content": 600}), stored)
    assert "mode_choices" not in columns_of(after, stored)


def test_unreadable_terms_read_as_forbidden_and_bounds_as_the_specs() -> None:
    stored = card_contract({"terms_override": '{"storage": "rented"}', "lag_bounds": "[1]"})
    assert (stored.terms, stored.terms_unread) == (Terms("forbidden"), True)
    assert stored.lag_bounds == {}
    assert card_contract(None) == CardContract()
    assert UNREAD.choice("anything") == Rung("none")


# Fails when terms sent over stored terms this build cannot read are not written because
# they read the same, or a change that sends no terms writes over them.
def test_terms_sent_over_unreadable_terms_are_written() -> None:
    stored = card_contract({"terms_override": '{"storage": "rented"}'})
    sent = _change(_contract(EVERY), ContractChange(terms=Terms("forbidden")), stored)
    assert columns_of(sent, stored) == {
        "terms_override": '{"bounded_days":null,"note":"","storage":"forbidden"}'
    }
    assert card_contract(columns_of(sent, stored)) == sent
    other = _change(_contract(EVERY), ContractChange(lag_bounds={"content": 600}), stored)
    assert "terms_override" not in columns_of(other, stored)


# Fails when a choice is stored in a form that reads back otherwise, or a part the call
# did not change is written.
def test_a_choice_round_trips_as_canonical_json() -> None:
    new = CardContract(
        mode_choices={"documents": Rung("rolling", days=28)},
        lag_bounds={"content": 600},
        terms=Terms("bounded", 30, "Thirty days."),
    )
    columns = columns_of(new, CardContract())
    assert columns == {
        "mode_choices": '{"documents":{"days":28,"name":"rolling","ttl_s":null}}',
        "lag_bounds": '{"content":600}',
        "terms_override": '{"bounded_days":30,"note":"Thirty days.","storage":"bounded"}',
    }
    assert card_contract(columns) == new
    assert columns_of(new, new) == {}
    assert contract_choice.terms_text(Terms("forbidden")) == "forbidden"
