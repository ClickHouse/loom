"""knowledge.source.consolidate against copies its caller's labels hide: each case runs the
same request in two worlds that differ only by a copy that a lapsed removal entry the
caller does not hold hides, in a retiring registration's namespace, the survivor's, or
another registration's of the tenant that the survivor's readiness counts.

A source keeps its copies in their home namespace, never in a derived shadow, so a copy is
hidden from a caller only by such an entry. A caller that holds every lapsed entry of the
namespaces counted is answered every count and the outcome they decide, and its confirm
runs, whatever label sets their shadows hold: one that carries items, or one it does not
read. Any other caller is decided so by its label state alone, before any count is read:
its dry run answers no count, no outcome the counts decide, no item name and no hash, with
`counts_withheld`, reads no copy and is refused nothing a count decides; its confirm is
refused before any count is read. So its answer, and whether it is refused, are the same
in both worlds. The labelled rows a per-item retirement leaves served to nobody sit in any
namespace's shadow under labels each item's list decides, and a registration read per item
withholds every count from a caller with a principal, so only a request with no caller is
counted them. An offered grant counts the items of a source it opens only for a caller
served every copy of its namespace."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any, Literal

import pytest

from server.auth import context as auth_context
from server.auth import namespace_labels
from server.core import label_scope, naming
from server.core.errors import BackendUnavailableError
from server.core.label_scope import LabelScope
from server.knowledge.app import consolidate, served_counts
from server.observability import degradations
from tests.unit.test_consolidate import (
    MIRROR,
    OPS,
    ORG,
    SURVIVOR,
    TEAM,
    TEAM_COPIES,
    World,
    _call,
    _per_item,
    _refused,
    _src,
)
from tests.unit.test_consolidate import world as world  # the fixture

# A removal entry of each namespace whose rule lapsed; the partial caller does not hold it.
ENTRY = "hr#1:everyone"
SURVIVOR_COPIES = f"source:wiki@{SURVIVOR}"
OTHER = "col-other"
HASH = "a" * 64
# The label sets of each shadow: one the caller reads, one that carries items, read per
# item, and one the caller does not hold.
READ, ITEMS, UNHELD = 7, 8, 9
# Where the hidden copy is, and the namespace whose entry the partial caller lacks.
HOMES = {"retiring": TEAM, "survivor": SURVIVOR, "other": OTHER}
# Why the removals cannot be judged, where a read again may clear it (`_labels`).
type Unread = Literal["raises", "removals", "gate", "past_bound"]


def _labels(
    monkeypatch: pytest.MonkeyPatch,
    *,
    partial: frozenset[str] = frozenset(),
    unread: Unread | None = None,
    unread_in: str | None = None,
    labelled: bool = False,
) -> None:
    """The request's label scope, as the loader builds it: each shadow holds a set the
    caller reads, one that carries items and one it does not hold, so no namespace's rows
    are kept whole (`label_scope.keeps_every_row`). Each namespace has a lapsed removal
    entry, which the caller holds except in `partial`. `unread`: the loader raises, the
    removals went unread, the gate check that holds a namespace's entry, the retiring one's
    unless `unread_in` names another, could not verify, or the org holds more removal
    entries than `label_removals_max`, each as `namespace_labels._scope` builds it; with
    `unread_in`, only for a scope over that namespace. `labelled`: whether the org may hold
    a labelled row."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        state = unread if unread_in is None or unread_in in names else None
        if state == "raises":
            raise BackendUnavailableError("the label state could not be read")
        if state == "removals":
            return LabelScope(targets=names, summary_unread=True, removals_unverified=True)
        if state == "past_bound":
            return LabelScope(targets=names, summary_unread=True)
        gate = unread_in or TEAM
        failed = state == "gate" and gate in names
        left_out = partial | ({gate} if failed else set())
        shadows = [naming.shadow_of(n) for n in names]
        return LabelScope(
            targets=names,
            shadows={s: (READ,) for s in shadows},
            loaded={s: frozenset({READ, ITEMS, UNHELD}) for s in shadows},
            per_item={s: frozenset({ITEMS}) for s in shadows},
            items_judged={s: frozenset({ITEMS}) for s in shadows},
            unheld={n: (ENTRY,) for n in names if n in left_out},
            lapsed_held={n: (ENTRY,) for n in names if n not in left_out},
            removals_unverified=failed,
        )

    async def possible(org: str) -> bool:
        return labelled

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(label_scope, "_labels_possible", possible)


def _hide(world: World, where: str) -> None:
    """A copy the partial caller is not served: of an item only the retiring registration
    holds, of an item both hold in the survivor's namespace, or, in another registration
    of the tenant, of an item the survivor holds."""
    if where == "retiring":
        world.held[TEAM_COPIES].add("h1")
    elif where == "survivor":
        world.held[SURVIVOR_COPIES].add("v1")
    else:
        world.held[f"source:wiki@{OTHER}"] = {"u1"}


def _answers(world: World, where: str, **over: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The answer in the world without the hidden copy, then in the one with it."""
    without = _call(**over).model_dump()
    _hide(world, where)
    return without, _call(**over).model_dump()


def _other(world: World, **over: Any) -> None:
    """Another registration of the tenant, kept without a reason, in a namespace of its own."""
    world.others = [_src(OTHER, "wiki", **over)]
    world.held[f"source:wiki@{OTHER}"] = set()


@pytest.mark.parametrize("where", sorted(HOMES))
def test_a_dry_run_answers_a_partial_caller_the_same_whatever_copy_its_labels_hide(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when a dry run's answer to a caller that lacks a removal entry of one of the
    namespaces counted, that one alone, differs with a copy the entry hides there: the
    items a retiring registration holds, those the survivor holds too, those only it holds,
    their names, and the survivor's readiness that counts the tenant's other
    registrations."""
    _other(world)
    _labels(monkeypatch, partial=frozenset({HOMES[where]}))
    without, hidden = _answers(world, where)
    assert hidden == without
    [retiring] = without["retiring"]
    assert without["counts_withheld"] is True and without["preview_sha256"] == ""
    assert (retiring["items"], retiring["shared"], retiring["only_here"]) == (None, None, None)
    assert (retiring["only_here_named"], retiring["only_here_named_truncated"]) == ([], None)
    assert (retiring["labelled_rows"], retiring["labelled_rows_truncated"]) == (None, None)
    assert retiring["outcome"] == "retire"  # no option sent: it retires whatever it holds
    assert (retiring["decisions"], retiring["decisions_kept"]) == (3, 1)  # judged by row
    assert without["losing_reach"] == ["person:bo"]
    assert set(world.reads) == {("source_decisions", "")}  # no copy is read


@pytest.mark.parametrize(
    ("over", "where"),
    [
        ({"extend": True}, "retiring"),  # one hidden item only it holds: not_extendable
        ({"keep_reason": "read by support only"}, "retiring"),  # kept, or retired
        ({"extend": True}, "survivor"),  # the survivor holds the one item only it held
    ],
)
def test_a_partial_callers_outcome_and_refusal_do_not_turn_on_a_hidden_copy(
    world: World, monkeypatch: pytest.MonkeyPatch, over: dict[str, Any], where: str
) -> None:
    """Fails when what a dry run says the confirm does with a registration, or whether it
    refuses `not_extendable`, turns for a partial caller on a copy its labels hide."""
    world.held[TEAM_COPIES] = {"u1"} if where == "retiring" else {"u1", "v1"}
    _labels(monkeypatch, partial=frozenset({HOMES[where]}))
    without, hidden = _answers(world, where, **over)
    assert hidden == without
    assert without["retiring"][0]["outcome"] is None
    # Who loses reach counts a registration whose outcome is withheld as one it may retire.
    assert without["losing_reach"] == ["person:bo"]


def test_the_readiness_gate_counts_no_copy_for_a_partial_caller(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the survivor's readiness refuses a partial caller's dry run on copies its
    labels may hide: another registration's copy of an item the survivor holds."""
    _other(world)
    _labels(monkeypatch, partial=frozenset({OTHER}))
    world.held[f"source:wiki@{OTHER}"] = {"u1", "u2"}  # past 1.05 copies per item
    out = _call()
    assert out.counts_withheld and out.retiring[0].items is None
    assert ("held_items", SURVIVOR_COPIES) not in world.reads


def test_a_registration_kept_with_a_reason_is_not_judged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a registration of the tenant kept with a reason, whose copies the
    survivor's readiness does not count, withholds the counts from a caller that lacks a
    removal entry of its namespace alone."""
    _other(world, duplicate_reason="segmentation")
    _labels(monkeypatch, partial=frozenset({OTHER}))
    out = _call()
    assert out.counts_withheld is False and out.retiring[0].items == 2


@pytest.mark.parametrize("where", sorted(HOMES))
def test_a_partial_callers_confirm_is_refused_before_any_count(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when a confirm from a caller that lacks a removal entry of one namespace
    counted, that one alone, runs, or is refused by anything but its label state: the
    same refusal in both worlds, before any copy is read or any step recorded."""
    _other(world)
    _labels(monkeypatch, partial=frozenset({HOMES[where]}))
    first = _refused(dry_run=False, preview_sha256=HASH)
    _hide(world, where)
    second = _refused(dry_run=False, preview_sha256=HASH)
    assert (first.code, first.extra["reason"]) == ("VALIDATION_FAILED", "labels_leave_rows_out")
    assert (second.code, second.extra, str(second)) == (first.code, first.extra, str(first))
    assert world.reads == [] and world.journal == [] and world.removed == []


@pytest.mark.parametrize("unread", ["raises", "removals", "gate"])
def test_an_unread_label_state_withholds_the_counts_and_refuses_the_confirm_to_retry(
    world: World, monkeypatch: pytest.MonkeyPatch, unread: Unread
) -> None:
    """Fails when a dry run whose caller's removals cannot be judged answers counts, or
    answers without noting it in `degraded`, or when such a confirm runs or is refused as
    if the caller's labels hid a copy rather than for a retry: the loader raised, returned
    a scope whose removals went unread, or one whose gate check could not verify a lapsed
    entry it left out (`removals_unverified`)."""
    _labels(monkeypatch, unread=unread)
    degradations.begin()
    out = _call()
    assert out.counts_withheld and out.retiring[0].only_here is None
    [note] = degradations.on_response(out.model_dump())["degraded"]
    assert note.startswith("knowledge.source.consolidate: label_scope_unread")
    refused = _refused(dry_run=False, preview_sha256=HASH)
    assert (refused.code, refused.extra["reason"]) == (
        "BACKEND_UNAVAILABLE",
        "label_state_unavailable",
    )
    assert (refused.extra["retryable"], refused.extra["retry_after_s"]) == (True, 5)
    assert set(world.reads) == {("source_decisions", "")}  # the dry run's; no copy is read
    assert world.journal == [] and world.removed == []


def test_removals_past_their_bound_withhold_the_counts_and_name_the_bound(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, with more removal entries than `label_removals_max`, which hide the
    copies from every caller, a dry run answers counts or does not note the bound in
    `degraded`, or a confirm runs or is refused as if another admin could confirm it
    rather than as `namespace_labels.short_scope` refuses such a scope."""
    _labels(monkeypatch, unread="past_bound")
    degradations.begin()
    out = _call()
    assert out.counts_withheld and out.retiring[0].only_here is None
    [note] = degradations.on_response(out.model_dump())["degraded"]
    assert note.startswith("knowledge.source.consolidate: label_removals_past_bound")
    refused = _refused(dry_run=False, preview_sha256=HASH)
    assert isinstance(refused, namespace_labels.LabelSetsPastBound)
    assert (refused.code, refused.extra["reason"], refused.extra["retryable"]) == (
        "BACKEND_UNAVAILABLE",
        "label_state_unavailable",
        True,
    )
    assert str(refused) == namespace_labels.past_removals("nothing was changed.")
    assert set(world.reads) == {("source_decisions", "")}  # the dry run's; no copy is read
    assert world.journal == [] and world.removed == []


def test_a_caller_holding_every_removal_is_answered_and_confirms_whatever_its_shadows_hold(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller that holds every lapsed removal entry of the namespaces counted
    is not answered the copies other callers are not served, or its consolidation does not
    run, because a shadow of one holds a label set that carries items or one it does not
    hold: no copy is stored in a shadow."""
    _other(world)
    _labels(monkeypatch)
    scope = asyncio.run(label_scope.scope(ORG, [TEAM]))
    assert not label_scope.keeps_every_row(scope, TEAM)  # its shadow is not kept whole
    _hide(world, "retiring")
    out = _call()
    [retiring] = out.retiring
    assert out.counts_withheld is False and len(out.preview_sha256) == 64
    assert (retiring.items, retiring.shared, retiring.only_here) == (3, 1, 2)
    assert retiring.only_here_named == ["h1", "v1"] and retiring.outcome == "retire"
    done = _call(dry_run=False, preview_sha256=out.preview_sha256)
    assert done.retiring[0].done and world.removed == ["wiki"]


@pytest.mark.parametrize("labelled", [True, False])
def test_labelled_rows_are_counted_only_for_a_request_with_no_caller(
    world: World, monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """Fails when a caller with a principal is counted the labelled rows a per-item
    retirement leaves served to nobody, in an org that may hold a labelled row or in one
    that may not: they sit in any namespace's shadow under labels each item's list decides,
    and a registration read per item withholds every count from such a caller. A request
    with no caller is counted them."""
    [team] = _per_item(world, TEAM)
    world.held[f"source-id:{team.source_id}@{MIRROR}"] = {"u1", "v1"}
    world.rows[(SURVIVOR, "wiki")] = replace(world.rows[(SURVIVOR, "wiki")], access="observed")
    world.held[f"source-id:id-{SURVIVOR}-wiki@{MIRROR}"] = world.held.pop(SURVIVOR_COPIES)
    world.labelled = {f"v1#{team.source_id}"}
    _labels(monkeypatch, labelled=labelled)
    monkeypatch.setattr(consolidate, "current_auth", lambda: object())
    monkeypatch.setattr(auth_context, "current_auth", lambda: object())
    [retiring] = _call().retiring
    assert (retiring.only_here, retiring.labelled_rows, retiring.labelled_rows_truncated) == (
        None,
        None,
        None,
    )
    assert ("rows_carrying_items", "") not in world.reads
    monkeypatch.setattr(consolidate, "current_auth", lambda: None)
    monkeypatch.setattr(auth_context, "current_auth", lambda: None)
    assert _call().retiring[0].labelled_rows == 1


def test_an_offer_counts_only_the_items_of_a_source_whose_copies_the_caller_is_served(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an offered grant counts the items of a source it opens in a namespace
    where the caller lacks a removal entry, or reads them, or withholds them where a
    shadow's label sets alone leave rows out."""
    world.under.append(OPS)
    world.rows[(OPS, "notes")] = _src(OPS, "notes", tenant_key="notion:ws2")
    world.held[f"source:notes@{OPS}"] = {"n1"}
    world.rows[(TEAM, "notes")] = _src(TEAM, "notes", tenant_key="notion:ws3")
    world.held[f"source:notes@{TEAM}"] = {"n1", "n2"}
    _labels(monkeypatch, partial=frozenset({OPS}))
    [offer] = _call().offers
    assert [(o.namespace, o.name, o.items) for o in offer.opens] == [
        (OPS, "notes", None),
        (TEAM, "notes", 2),
    ]
    assert ("held_items", f"source:notes@{OPS}") not in world.reads


@pytest.mark.parametrize(
    ("partial", "unread", "unread_in", "withheld", "items", "noted"),
    [
        # A gate check of a namespace only an offer opens could not verify.
        (frozenset({SURVIVOR}), "gate", OPS, True, [None, 2], []),
        (frozenset(), "gate", OPS, False, [None, 2], []),
        # The offers' scope alone could not be read.
        (frozenset(), "raises", OPS, False, [None, None], ["opens_label_scope_unread"]),
        # The org's removals went unread, or are past their bound.
        (frozenset(), "removals", None, True, [None, None], ["label_scope_unread"]),
        (frozenset(), "past_bound", None, True, [None, None], ["label_removals_past_bound"]),
    ],
)
def test_an_offer_judges_each_namespace_apart_and_notes_nothing_the_counts_note(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    partial: frozenset[str],
    unread: Unread,
    unread_in: str | None,
    withheld: bool,
    items: list[int | None],
    noted: list[str],
) -> None:
    """Fails when a gate check that could not verify in a namespace only an offer opens
    nulls the items of a source in another, or notes `label_scope_unread`, which the dialog
    reads as the reason the counts are withheld; when an offers' scope that cannot be read
    is not noted under its own effect; or when removals unread or past their bound leave
    an offered source's items counted. Those two cases cannot tell whether the offers
    repeat the note the counts wrote, which `degraded` lists once:
    `test_the_offers_repeat_no_note_of_the_counts` checks that."""
    world.under.append(OPS)
    world.rows[(OPS, "notes")] = _src(OPS, "notes", tenant_key="notion:ws2")
    world.held[f"source:notes@{OPS}"] = {"n1"}
    world.rows[(TEAM, "notes")] = _src(TEAM, "notes", tenant_key="notion:ws3")
    world.held[f"source:notes@{TEAM}"] = {"n1", "n2"}
    _labels(monkeypatch, partial=partial, unread=unread, unread_in=unread_in)
    degradations.begin()
    out = _call()
    [offer] = out.offers
    assert out.counts_withheld is withheld
    assert [(o.namespace, o.items) for o in offer.opens] == list(
        zip([OPS, TEAM], items, strict=True)
    )
    notes = degradations.on_response(out.model_dump()).get("degraded", [])
    effects = [n.removeprefix("knowledge.source.consolidate: ").split(" (")[0] for n in notes]
    assert effects == noted
    assert ("held_items", f"source:notes@{OPS}") not in world.reads


@pytest.mark.parametrize("unread", ["removals", "past_bound"])
def test_the_offers_repeat_no_note_of_the_counts(
    monkeypatch: pytest.MonkeyPatch, unread: Unread
) -> None:
    """Fails when the offers' judgment over removals unread or past `label_removals_max`
    counts an offered source's items or notes anything: the counts note those removals,
    and the dialog reads `label_scope_unread` and `label_removals_past_bound` as their
    reason."""
    _labels(monkeypatch, unread=unread)
    degradations.begin()
    kept = asyncio.run(served_counts.copies_served_apart(ORG, [OPS, TEAM], op=consolidate.OP))
    assert kept == frozenset()
    assert degradations.current() == []
