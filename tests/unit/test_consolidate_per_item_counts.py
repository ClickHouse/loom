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
item, no outcome the counts decide and no hash, with `counts_withheld` and
`read_per_item`, reads no copy and is refused nothing a count decides; its confirm is
refused before any count is read. So its answer, and whether it is refused, are the same
in both worlds. A request that reads every copy is answered every count, and its confirm
acts on every copy."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import reach
from server.core.errors import LoomServerError
from server.knowledge.app import consolidate
from server.observability import degradations
from tests.unit.test_consolidate import (
    MIRROR,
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
    too, those only it holds, or the survivor's readiness, which counts the tenant's other
    registrations."""
    tag = _mirrored(world, where)
    _signed_in(monkeypatch)
    without = _answered()
    _hide(world, where, tag)
    assert _answered() == without
    [retiring] = without["retiring"]
    assert without["counts_withheld"] is True and without["read_per_item"] is True
    assert without["preview_sha256"] == ""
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


def test_a_request_an_audience_narrows_is_answered_no_count_over_copies_read_per_item(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request with no principal whose read an audience narrows, which may not
    read every copy a list admits, is answered a count over copies read per item, or its
    confirm runs."""
    tag = _mirrored(world, "retiring")
    _signed_in(monkeypatch, narrowed=True)
    without = _answered()
    _hide(world, "retiring", tag)
    assert _answered() == without
    assert without["counts_withheld"] is True and without["read_per_item"] is True
    assert without["retiring"][0]["items"] is None
    refused = _refused(dry_run=False, preview_sha256=HASH)
    assert (refused.code, refused.extra) == ("VALIDATION_FAILED", {"reason": "read_per_item"})
    assert set(world.reads) == {("source_decisions", "")} and world.removed == []


@pytest.mark.parametrize("where", WHERE)
def test_a_callers_confirm_that_counts_copies_read_per_item_is_refused_before_any_count(
    world: World, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Fails when a confirm from a caller, over registrations one of which is read per item,
    runs, or is refused by anything a copy decides: the same refusal in both worlds, before
    any copy is read or any step recorded, and not one that points to another admin or to
    a retry. Its text gives the steps that finish the consolidation by hand."""
    tag = _mirrored(world, where)
    _signed_in(monkeypatch)
    degradations.begin()
    first = _refused(dry_run=False, preview_sha256=HASH)
    _hide(world, where, tag)
    second = _refused(dry_run=False, preview_sha256=HASH)
    assert (first.code, first.extra) == ("VALIDATION_FAILED", {"reason": "read_per_item"})
    assert (second.code, second.extra, str(second)) == (first.code, first.extra, str(first))
    assert "add_items" in str(first) and "knowledge.source.remove" in str(first)
    assert world.reads == [] and world.journal == [] and world.removed == []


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
