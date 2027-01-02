"""knowledge.source.consolidate against copies read per item that its caller's item lists
may not admit: each case runs the same request in two worlds that differ only by one copy
in a mirror whose list does not admit the caller, in a retiring registration's copies, the
survivor's, or another registration's of the tenant that the survivor's readiness counts.

A copy read per item lives in a mirror, where each item's list decides who reads it, so no
label state vouches that a caller reads every copy there: as every count of a mirror's
copies, these go only to a request that reads every copy, one with no principal and not
narrowed to an audience (`context.reads_every_copy`). The caller here holds every lapsed
removal entry, so its labels hide no copy. A request with a principal, or one narrowed to
an audience, is still answered no count of a consolidation that counts copies read per
item and no outcome the counts decide, with `counts_withheld` and `read_per_item`, reads no
copy and is refused nothing a count decides. With neither `extend` nor `keep_reason` each
registration named retires whatever it holds, so the dry run answers the hash, which covers
no count, and the confirm retires them without reading a count: it skips the survivor's
copies per item, re-points the labels and edges citing every copy, as the consolidation
always did, checks the survivor's permission clock, and refuses a registration read per
item into a collection-wide survivor outright, whatever options are sent. An option, or
such a survivor, answers no hash and refuses the confirm before any count is read. The
caller's label state decides nothing there: it is not read. So the answer, the hash and
whether it is refused are the same in both worlds. A request that reads every copy is
answered every count, and its confirm acts on every copy."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import reach
from server.core.errors import LoomServerError
from server.core.label_scope import ItemRef
from server.knowledge.app import consolidate
from server.observability import degradations
from tests.unit.test_consolidate import (
    MIRROR,
    SURVIVOR,
    TEAM,
    TEAM_COPIES,
    World,
    _call,
    _clocks,
    _per_item,
    _refused,
    _src,
)
from tests.unit.test_consolidate import world as world  # the fixture
from tests.unit.test_consolidate_counts_served import HASH, OTHER, SURVIVOR_COPIES, _labels

# Where the copy the caller's item list does not admit is.
WHERE = ("other", "retiring", "survivor")


def _mirrored(world: World, where: str) -> str:
    """Make the registration of `where` one read per item, its copies moved to the mirror;
    the tag of its copies there."""
    if where == "other":
        world.others = [_src(OTHER, "wiki", access="observed")]
        tag = f"source-id:{world.others[0].source_id}@{MIRROR}"
        world.held[tag] = set()
        return tag
    namespace, was = (TEAM, TEAM_COPIES) if where == "retiring" else (SURVIVOR, SURVIVOR_COPIES)
    [src] = _per_item(world, namespace)
    tag = f"source-id:{src.source_id}@{MIRROR}"
    world.held[tag] = world.held.pop(was)
    return tag


def _hide(world: World, where: str, tag: str) -> None:
    """A copy no list admits the caller to: of an item only the retiring registration
    holds, of an item the retiring one holds too in the survivor's copies, or, in another
    registration's, of each item the survivor holds, past the readiness bound."""
    world.held[tag] |= {"retiring": {"h1"}, "survivor": {"v1"}, "other": {"u1", "u2"}}[where]


def _answered(**over: Any) -> Any:
    """The answer's fields, or the refusal's code and details."""
    try:
        return _call(**over).model_dump()
    except LoomServerError as e:
        return (e.code, e.extra, str(e))


def _signed_in(monkeypatch: pytest.MonkeyPatch, *, narrowed: bool = False) -> None:
    """A caller that holds every lapsed removal entry of the namespaces counted: one with a
    principal, or with `narrowed`, a request with none whose read an audience narrows."""
    _labels(monkeypatch)
    if narrowed:
        monkeypatch.setattr(reach, "narrowed", lambda: True)
        return
    monkeypatch.setattr(consolidate, "current_auth", lambda: object())
    monkeypatch.setattr(auth_context, "current_auth", lambda: object())


@pytest.mark.parametrize("where", WHERE)
def test_a_dry_run_answers_a_caller_the_same_whatever_copy_read_per_item_it_holds(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when a dry run's answer to a caller differs with a copy read per item that its
    list does not admit: the items a retiring registration holds, those the survivor holds
    too, those only it holds, the survivor's readiness, which counts the tenant's other
    registrations, or the hash. The hash is answered with no option sent, except for a
    registration read per item retiring into a collection-wide survivor."""
    tag = _mirrored(world, where)
    _signed_in(monkeypatch)
    without = _answered()
    _hide(world, where, tag)
    assert _answered() == without
    [retiring] = without["retiring"]
    assert without["counts_withheld"] is True and without["read_per_item"] is True
    assert len(without["preview_sha256"]) == (0 if where == "retiring" else 64)
    assert (retiring["items"], retiring["shared"], retiring["only_here"]) == (None, None, None)
    assert (retiring["only_here_named"], retiring["labelled_rows"]) == ([], None)
    assert retiring["outcome"] == "retire"  # no option sent: it retires whatever it holds
    assert without["losing_reach"] == ["person:bo"]
    assert set(world.reads) == {("source_decisions", "")}  # no copy is read


@pytest.mark.parametrize("over", [{"extend": True}, {"keep_reason": "read by support only"}])
def test_an_outcome_and_not_extendable_do_not_turn_on_a_copy_read_per_item(
    world: World, monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    """Fails when what a dry run says the confirm does with a registration read per item,
    or whether `extend` refuses `not_extendable`, turns on a copy of an item only it holds
    that the caller's list does not admit."""
    tag = _mirrored(world, "retiring")
    world.held[tag] = {"u1"}  # every item it holds the survivor holds too
    _signed_in(monkeypatch)
    without = _answered(**over)
    _hide(world, "retiring", tag)
    assert _answered(**over) == without
    assert without["retiring"][0]["outcome"] is None and without["counts_withheld"] is True


@pytest.mark.parametrize("where", ["both", "other", "survivor"])
@pytest.mark.parametrize("over", [{"extend": True}, {"keep_reason": "read by support only"}])
def test_a_dry_run_with_an_option_over_copies_read_per_item_answers_no_hash(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str, over: dict[str, Any]
) -> None:
    """Fails when a caller's dry run that sends `extend` or `keep_reason` answers a hash
    where nothing but the option keeps the confirm from running without counts: the
    survivor, or another registration of the tenant, is read per item, and no registration
    read per item retires into a collection-wide survivor. The answer is the same in both
    worlds."""
    tag = _tagged(world, where)
    _signed_in(monkeypatch)
    without = _answered(**over)
    _hide(world, "retiring" if where == "both" else where, tag)
    assert _answered(**over) == without
    assert without["read_per_item"] is True and without["preview_sha256"] == ""
    assert without["retiring"][0]["outcome"] is None
    assert len(_call().preview_sha256) == 64  # the same request with no option has one


def test_a_request_an_audience_narrows_is_answered_no_count_over_copies_read_per_item(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request with no principal whose read an audience narrows, which may not
    read every copy a list admits, is answered a count over copies read per item, or its
    confirm runs where retiring a registration read per item into a collection-wide
    survivor needs a count."""
    tag = _mirrored(world, "retiring")
    _signed_in(monkeypatch, narrowed=True)
    without = _answered()
    _hide(world, "retiring", tag)
    assert _answered() == without
    assert without["counts_withheld"] is True and without["read_per_item"] is True
    assert without["retiring"][0]["items"] is None
    refused = _refused(dry_run=False, preview_sha256=HASH)
    assert (refused.code, refused.extra) == (
        "VALIDATION_FAILED",
        {"reason": "per_item_into_collection_wide"},
    )
    assert set(world.reads) == {("source_decisions", "")} and world.removed == []


@pytest.mark.parametrize("where", ["other", "survivor"])
@pytest.mark.parametrize("over", [{"extend": True}, {"keep_reason": "read by support only"}])
def test_a_callers_confirm_with_an_option_over_copies_read_per_item_is_refused_before_any_count(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str, over: dict[str, Any]
) -> None:
    """Fails when a confirm from a caller that sends `extend` or `keep_reason`, over
    registrations one of which is read per item, runs, or is refused by anything a copy
    decides: the same refusal in both worlds, before any copy is read or any step recorded,
    and not one that points to another admin or to a retry. Its text says a confirm with
    neither option retires them, and gives the steps that finish the consolidation by
    hand."""
    tag = _mirrored(world, where)
    _signed_in(monkeypatch)
    degradations.begin()
    first = _refused(dry_run=False, preview_sha256=HASH, **over)
    _hide(world, where, tag)
    second = _refused(dry_run=False, preview_sha256=HASH, **over)
    assert (first.code, first.extra) == ("VALIDATION_FAILED", {"reason": "read_per_item"})
    assert (second.code, second.extra, str(second)) == (first.code, first.extra, str(first))
    assert "neither extend nor keep_reason" in str(first)
    assert "add_items" in str(first) and "knowledge.source.remove" in str(first)
    assert world.reads == [] and world.journal == [] and world.removed == []


def _tagged(world: World, where: str) -> str:
    """Make the registrations of `where` read per item, `both` the survivor and the
    retiring one; the tag of the copies a hidden copy goes in."""
    if where != "both":
        return _mirrored(world, where)
    _, team = _both_per_item(world)
    return f"source-id:{team}@{MIRROR}"


def _both_per_item(world: World) -> tuple[str, str]:
    """Make the survivor and the retiring registration both read per item, their copies
    moved to the mirror; the source id of each."""
    survivor, team = _per_item(world, SURVIVOR, TEAM)
    world.held[f"source-id:{survivor.source_id}@{MIRROR}"] = world.held.pop(SURVIVOR_COPIES)
    world.held[f"source-id:{team.source_id}@{MIRROR}"] = world.held.pop(TEAM_COPIES)
    return survivor.source_id, team.source_id


def test_a_signed_in_callers_retire_with_no_option_repoints_the_per_item_labels(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller with a principal cannot retire a registration read per item into
    a survivor read per item with no option sent, or its confirm does not move the label
    entries naming the retiring copy of an item both hold to the survivor's copy before it
    removes the registration: done by hand, those rows are served to nobody."""
    survivor, team = _both_per_item(world)
    _signed_in(monkeypatch)
    dry = _call()
    assert dry.counts_withheld and dry.read_per_item and len(dry.preview_sha256) == 64
    done = _call(dry_run=False, preview_sha256=dry.preview_sha256)
    moved = {ItemRef(MIRROR, f"u1#{team}"): ItemRef(MIRROR, f"u1#{survivor}")}
    assert world.labels_repointed == [moved] and world.repointed == []
    assert [r.done for r in done.retiring] == [True] and world.removed == ["wiki"]
    assert [c.body["step"] for c in world.journal] == ["repoint", "retire"]
    assert done.counts_withheld and done.read_per_item and done.retiring[0].items is None
    assert done.preview_sha256 == ""


@pytest.mark.parametrize("where", ["other", "survivor"])
def test_a_signed_in_callers_retire_with_no_option_repoints_a_collection_wide_duplicates_edges(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when a caller with a principal cannot retire a collection-wide registration
    whose survivor, or another registration of the tenant kept without a reason, is read per
    item, or its confirm does not give the decisions citing the retiring copy of an item
    both hold an edge at the survivor's copy before it removes the registration."""
    _mirrored(world, where)
    _signed_in(monkeypatch)
    dry = _call()
    assert dry.counts_withheld and dry.read_per_item and len(dry.preview_sha256) == 64
    done = _call(dry_run=False, preview_sha256=dry.preview_sha256)
    own = (MIRROR, f"u1#id-{SURVIVOR}-wiki") if where == "survivor" else (SURVIVOR, "u1")
    assert world.repointed == [{(TEAM, "u1"): own}] and world.labels_repointed == []
    assert [r.done for r in done.retiring] == [True] and world.removed == ["wiki"]


@pytest.mark.parametrize("where", ["both", "other", "survivor"])
def test_a_retire_with_no_option_answers_the_same_whatever_copy_read_per_item_it_acts_on(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when a caller's confirm with no option answers, records or refuses other than
    in the world without the copy its list does not admit, reads a count, or asks for a new
    dry run because such a copy appeared after it: the hash a dry run in the first world
    answered is confirmed in the second. The survivor's readiness counts no copy, so
    another registration's copies past its bound refuse nothing. The confirm acts on every
    copy: an item the hidden copy makes shared is re-pointed too."""
    tag = _tagged(world, where)
    _signed_in(monkeypatch)
    rows = dict(world.rows)
    sent = _call().preview_sha256
    assert len(sent) == 64
    without = _answered(dry_run=False, preview_sha256=sent)
    journal = [(c.record_id, c.body) for c in world.journal]
    first = [read for read, _ in world.reads]
    world.rows = rows  # the second world: the registration not yet retired
    world.journal.clear()
    world.removed.clear()
    world.reads.clear()
    world.repointed.clear()
    world.labels_repointed.clear()
    _hide(world, "retiring" if where == "both" else where, tag)
    assert _call().preview_sha256 == sent
    assert _answered(dry_run=False, preview_sha256=sent) == without
    assert [(c.record_id, c.body) for c in world.journal] == journal
    assert without["retiring"][0]["done"] is True and world.removed == ["wiki"]
    assert {"held_items", "shared_items"}.isdisjoint(first + [r for r, _ in world.reads])
    if where == "survivor":  # the survivor's hidden copy of v1, which the duplicate holds
        [edges] = world.repointed
        assert sorted(address for _, address in edges) == ["u1", "v1"]


def test_a_retire_with_no_option_is_hashed_over_no_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the hash a caller's dry run with no option answers turns on the copies it
    counts for no one: it is the hash a request that reads every copy is answered for the
    same registrations, with or without a copy only the retiring registration holds."""
    _, team = _both_per_item(world)
    counted = _call()
    assert counted.counts_withheld is False and len(counted.preview_sha256) == 64
    _signed_in(monkeypatch)
    assert _call().preview_sha256 == counted.preview_sha256
    world.held[f"source-id:{team}@{MIRROR}"].add("h1")
    assert _call().preview_sha256 == counted.preview_sha256


@pytest.mark.parametrize("over", [{}, {"extend": True}, {"keep_reason": "read by support only"}])
def test_a_retire_into_a_collection_wide_survivor_is_refused_outright_whatever_the_options(
    world: World, monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    """Fails when a caller's confirm retires a registration read per item into a survivor
    read collection-wide, which no label entry can name, without the count of the labelled
    rows that carry its copies, or is refused by anything a copy decides: the same refusal
    in both worlds, before any copy is read or any step recorded, and no hash in the dry
    run. An option sent with it answers that refusal too, not the `read_per_item` one,
    whose text says dropping the option lets the confirm run."""
    tag = _mirrored(world, "retiring")
    _signed_in(monkeypatch)
    first = _refused(dry_run=False, preview_sha256=HASH, **over)
    _hide(world, "retiring", tag)
    world.labelled = {f"h1#id-{TEAM}-wiki"}
    second = _refused(dry_run=False, preview_sha256=HASH, **over)
    assert (first.code, first.extra) == (
        "VALIDATION_FAILED",
        {"reason": "per_item_into_collection_wide"},
    )
    assert (second.code, second.extra, str(second)) == (first.code, first.extra, str(first))
    assert "survivor read per item" in str(first) and "knowledge.source.remove" in str(first)
    assert world.reads == [] and world.journal == [] and world.removed == []
    assert _call(**over).preview_sha256 == ""


def test_a_retire_with_no_option_checks_the_survivors_permission_clock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller's confirm with no option, which counts no copy, skips the
    survivor's permission clock: a per-item survivor whose clock has missed its bound for
    more than a week refuses it, as it refuses a counted one, before any step runs. The
    clock is a source-level row, not a copy."""
    _both_per_item(world)
    _signed_in(monkeypatch)
    world.clocks = _clocks(datetime.now(UTC) - timedelta(days=9))
    for over in ({}, {"dry_run": False, "preview_sha256": HASH}):
        refused = _refused(**over)
        assert (refused.code, refused.extra["reason"], refused.extra["measure"]) == (
            "PRECONDITION_FAILED",
            "consolidation_blocked",
            "permission_lag",
        )
    assert world.removed == [] and world.journal == [] and world.labels_repointed == []


@pytest.mark.parametrize(
    "labels", [{"partial": frozenset({TEAM})}, {"unread": "raises"}, {"unread": "past_bound"}]
)
def test_a_retire_with_no_option_is_decided_without_the_callers_label_state(
    world: World, monkeypatch: pytest.MonkeyPatch, labels: dict[str, Any]
) -> None:
    """Fails when a caller's labels decide a consolidation that counts a copy read per item:
    its label state is not read there, so a caller whose lapsed removal entry hides the
    collection-wide duplicate's copies, or whose label state cannot be read or is past its
    bound, is answered as any other, no count and the hash, and its confirm with no option
    retires the duplicate, as a removal by hand would. It is refused neither
    `labels_leave_rows_out` nor `label_state_unavailable`."""
    _mirrored(world, "survivor")
    _signed_in(monkeypatch)
    _labels(monkeypatch, **labels)
    dry = _call()
    assert dry.counts_withheld and dry.read_per_item and len(dry.preview_sha256) == 64
    assert dry.retiring[0].items is None
    done = _call(dry_run=False, preview_sha256=dry.preview_sha256)
    assert [r.done for r in done.retiring] == [True] and world.removed == ["wiki"]
    assert world.repointed == [{(TEAM, "u1"): (MIRROR, f"u1#id-{SURVIVOR}-wiki")}]


def test_a_registration_read_per_item_kept_with_a_reason_withholds_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when another registration of the tenant read per item that is kept with a
    `duplicate_reason`, which the consolidation does not count, withholds the counts from a
    caller whose labels hide no copy, or refuses its confirm: finishing such a registration
    first by hand is what lets the consolidation run."""
    kept = _src(OTHER, "wiki", access="observed", duplicate_reason="read by support only")
    world.others = [kept]
    world.held[f"source-id:{kept.source_id}@{MIRROR}"] = {"u1", "u2", "h1"}
    _signed_in(monkeypatch)
    out = _call()
    [retiring] = out.retiring
    assert out.counts_withheld is False and out.read_per_item is False
    assert len(out.preview_sha256) == 64 and retiring.items is not None
    done = _call(dry_run=False, preview_sha256=out.preview_sha256)
    assert done.retiring[0].done and world.removed == ["wiki"]


def test_a_request_that_reads_every_copy_counts_them_and_its_confirm_acts_on_them(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request with no principal and no audience, which has no reader to hide a
    copy from, is not answered the copies read per item that no list admits it to, or its
    confirm does not retire the registration with every copy."""
    tag = _mirrored(world, "retiring")
    _hide(world, "retiring", tag)
    _labels(monkeypatch, labelled=True)
    world.labelled = {"h1#id-col-team-wiki"}
    out = _call()
    [retiring] = out.retiring
    assert out.counts_withheld is False and out.read_per_item is False
    assert len(out.preview_sha256) == 64
    assert (retiring.items, retiring.shared, retiring.only_here) == (3, 1, 2)
    assert retiring.only_here_named == [] and retiring.labelled_rows == 1
    done = _call(dry_run=False, preview_sha256=out.preview_sha256)
    assert done.retiring[0].done and world.removed == ["wiki"]
