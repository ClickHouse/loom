"""What a removal of some of a mined decision's sources does to each of its versions
(`server.memory.domain.decision_removal.decide_versions`): a version no live source
supports and no person stood behind is purged, one a person stood behind stays with its
source gone, one whose author was removed while another source supports it is stripped
for that source to state again when it may (`queued_ids`) and purged otherwise, and kept
as it is once that source stated it again (`restated_ids`), one that lost only a
restating source stays as it is, and the current version is the one said latest of those
that stay. A replay scrubs the memory versions an earlier pass read as holding the
removed words before its strip (`prior_scrub`). A stripped version its remaining sources
did not state again in time is purged (`expiry_plan`)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from server.memory.domain.decision_people import People, PersonRef, people_tags
from server.memory.domain.decision_removal import VersionPlan, decide_versions, expiry_plan
from server.memory.domain.decision_versions import EdgeRead, VersionRead
from server.memory.domain.lineage import LineageEdge

T0 = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)
KEY = ("team", "loom-decisions", "-", "-", "decision:storage_retries")
CHAT = ("team", "chat/c1")
MEETING = ("team", "meetings/m1")
ISSUE = ("team", "issues/i1")
PRIVACY = "retention"
TERMS = "rolling_expired"
# An owner a source gave (its assignee field), a maker it quoted, a due date a person set.
SOURCED = People(
    decision_maker=PersonRef("Ana", ("pk-ana",)),
    decision_maker_basis="stated",
    owner=PersonRef("Ben", ("pk-ben",)),
    owner_basis="field",
    due=T0.date(),
    due_basis="reviewed",
)
NOBODY = People()
# The tags of a row stating SOURCED, and its people tags sorted.
SOURCED_TAGS = ("decision", *people_tags(SOURCED))
SOURCED_PEOPLE_TAGS = ("decision:maker:pk-ana", "decision:owner:pk-ben")


def _at(hours: float) -> datetime:
    return T0 + timedelta(hours=hours)


def _edge(
    at: tuple[str, str],
    stance: str,
    record_ids: tuple[str, ...],
    *,
    state: str = "live",
    cause: str = "",
) -> LineageEdge:
    return LineageEdge(
        org="acme",
        key=KEY,
        doc_namespace=at[0],
        source_uri=at[1],
        memory_id="00000000-0000-0000-0000-0000000000a1",
        section="",
        doc_revision=1,
        origin="chat",
        item_type="slack_thread",
        item_time=None,
        quotes=(),
        outcome_quote_sha256="",
        check_flags=(),
        state=state,
        cause=cause,
        kept_by="",
        pass_id="",
        record_ids=record_ids,
        stance=stance,
    )


def _version(
    rid: str,
    said: float,
    *,
    status: str = "superseded",
    ingested: float | None = None,
    people: People = NOBODY,
    memory_versions: tuple[int, ...] = (),
) -> VersionRead:
    return VersionRead(
        version_id=rid,
        said_at=_at(said),
        ingested_at=_at(said if ingested is None else ingested),
        status=status,
        current=status == "active",
        texts={"outcome": rid},
        people=people,
        edges=(),
        memory_versions=memory_versions,
    )


def _proposal(rid: str, at: tuple[str, str]) -> VersionRead:
    edge = EdgeRead(at[0], at[1], "chat", "live", "", "changes", None, "", (), (), (rid,))
    return replace(_version(rid, 9, status="pending"), proposal=True, edges=(edge,))


def _actions(plan: VersionPlan) -> dict[str, str]:
    return {s.record_id: s.action for s in plan.steps}


def _two_versions(
    *, people: People = NOBODY, memory_versions: tuple[int, ...] = ()
) -> tuple[list[VersionRead], list[LineageEdge]]:
    """v1 stated in chat C, the current v2 stated in meeting M alone."""
    v2 = _version("v2", 2, status="active", people=people, memory_versions=memory_versions)
    edges = [_edge(CHAT, "states", ("v1",)), _edge(MEETING, "changes", ("v2",))]
    return [_version("v1", 1), v2], edges


def test_a_version_no_live_source_supports_is_purged_and_the_one_before_is_current() -> None:
    versions, edges = _two_versions(memory_versions=(3,))
    versions[0] = replace(versions[0], memory_versions=(1, 2))
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={})
    assert _actions(plan) == {"v1": "keep", "v2": "purge"}
    assert (plan.current, plan.move_row, plan.cause, plan.terms) == ("v1", True, PRIVACY, False)
    assert plan.purged == ("v2",) and plan.scrub == (3,)
    assert [e.address for e in plan.dropped] == [MEETING] and plan.kept == ()


def test_a_version_a_person_stood_behind_stays_with_its_source_gone() -> None:
    versions, edges = _two_versions(people=SOURCED)
    plan = decide_versions(
        versions, edges, {MEETING: PRIVACY}, frozen={"v2": "pinned"}, row_tags=SOURCED_TAGS
    )
    (step,) = [s for s in plan.steps if s.record_id == "v2"]
    assert (step.action, step.source_gone, step.frozen) == ("keep_source_gone", True, "pinned")
    # The fields the removed source gave it go; the due date a person set stays.
    assert step.cleared == ("decision_maker", "owner")
    assert (plan.current, plan.move_row, plan.purged) == ("v2", False, ())
    (kept,) = plan.kept
    assert (kept.edge.address, kept.kept_by, kept.cause) == (MEETING, "pinned", PRIVACY)
    assert plan.stale_tags == SOURCED_PEOPLE_TAGS and plan.restamped == (step,)


def test_a_marked_version_that_stays_live_loses_its_source_gone_mark() -> None:
    """Fails when a version marked `source_gone` keeps the mark while a live source supports
    it, one it got back outside the cascade (a placement, an older build's release): its
    history would read "source removed" for a version that has a source."""
    versions, edges = _two_versions()
    versions = [replace(v, source_gone=True) for v in versions]
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    plan = decide_versions(versions, edges, {CHAT: PRIVACY}, frozen={"v2": "pinned"})
    v1, v2 = plan.steps
    assert (v1.action, v1.source_back) == ("purge", False)
    assert (v2.action, v2.source_gone, v2.source_back) == ("keep", False, True)
    assert plan.restamped == (v2,) and not plan.idle
    unfrozen = decide_versions(versions, edges, {CHAT: PRIVACY}, frozen={})
    assert [(s.action, s.source_back) for s in unfrozen.steps] == [
        ("purge", False),
        ("keep", True),
    ]


def test_a_frozen_version_another_source_supports_is_kept_never_re_derived() -> None:
    versions, edges = _two_versions(people=SOURCED)
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={"v2": "outcome"})
    (step,) = [s for s in plan.steps if s.record_id == "v2"]
    assert (step.action, step.source_gone, step.live) == ("keep_source_gone", False, True)
    assert step.cleared == ("decision_maker", "owner")
    # Still supported by a live source, so no edge at the removed document is kept.
    assert plan.kept == () and [e.address for e in plan.dropped] == [MEETING]


def test_a_version_whose_author_went_while_another_source_restates_it_is_re_derived() -> None:
    versions, edges = _two_versions(people=SOURCED, memory_versions=(2,))
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    plan = decide_versions(
        versions, edges, {MEETING: PRIVACY}, frozen={}, queued_ids={"v2"}, row_tags=SOURCED_TAGS
    )
    (step,) = [s for s in plan.steps if s.record_id == "v2"]
    assert (step.action, step.live, step.remaining) == ("rederive", True, (ISSUE,))
    # Its words and the people its author gave it go; the reviewed due date is not one.
    assert step.cleared == ("decision_maker", "owner")
    # It stays current, its text left only in the memory versions that held it.
    assert plan.purged == () and plan.current == "v2" and not plan.idle
    assert [s.record_id for s in plan.rederived] == ["v2"] and plan.scrub == (2,)
    assert plan.stale_tags == SOURCED_PEOPLE_TAGS
    # The restating edge stays for the re-derivation; the removed one goes.
    assert [e.address for e in plan.dropped] == [MEETING] and plan.released == ()


def test_a_version_the_remaining_sources_may_not_state_again_is_purged() -> None:
    versions, edges = _two_versions(people=SOURCED)
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={})
    (step,) = [s for s in plan.steps if s.record_id == "v2"]
    # Its remaining source is still named, for the removal's receipt.
    assert (step.action, step.remaining) == ("purge", (ISSUE,))
    assert plan.purged == ("v2",) and plan.current == "v1" and plan.rederived == ()
    assert [s.record_id for s in plan.restatable_steps] == ["v2"]
    # The restating edge supported v2 alone, so it would name no record: it goes too,
    # and the issue's next mining places it again.
    assert [e.address for e in plan.dropped] == [MEETING, ISSUE] and plan.released == ()


def test_a_version_its_remaining_sources_stated_again_stays_on_a_replay() -> None:
    versions, edges = _two_versions(people=SOURCED, memory_versions=(2,))
    versions[1] = replace(versions[1], rederived=True)
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    # A replay of the removal's pass, the removed document's edge still there: the version
    # its remaining source wrote again is neither stripped again nor purged.
    plan = decide_versions(
        versions, edges, {MEETING: PRIVACY}, frozen={}, queued_ids={"v2"}, restated_ids={"v2"}
    )
    (step,) = [s for s in plan.steps if s.record_id == "v2"]
    assert (step.action, step.cleared, step.remaining) == ("keep", (), ())
    assert plan.rederived == () and plan.purged == () and plan.scrub == ()
    assert plan.current == "v2" and [e.address for e in plan.dropped] == [MEETING]
    # A provider's terms purge it all the same.
    plan = decide_versions(versions, edges, {MEETING: TERMS}, frozen={}, restated_ids={"v2"})
    assert _actions(plan)["v2"] == "purge"


def test_a_replay_scrubs_what_an_earlier_pass_read_before_its_strip() -> None:
    """Fails when a replay of a removal's pass that stopped before its purge keeps a
    memory version holding the removed source's words: the strip changed the stripped
    version's statement, so the replay's read finds that memory version the version's own
    once its remaining source stated it again, or no version's, and only the earlier
    pass's read names it."""
    versions, edges = _two_versions(people=SOURCED, memory_versions=(2,))
    versions[1] = replace(versions[1], rederived=True)
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    plan = decide_versions(
        versions,
        edges,
        {MEETING: PRIVACY},
        frozen={},
        queued_ids={"v2"},
        restated_ids={"v2"},
        prior_scrub={2},
    )
    assert _actions(plan)["v2"] == "keep" and plan.scrub == (2,)
    # Still waiting: stripped again, with what this read finds and what the earlier did.
    versions[1] = replace(versions[1], rederived=False, memory_versions=(3,))
    plan = decide_versions(
        versions, edges, {MEETING: PRIVACY}, frozen={}, queued_ids={"v2"}, prior_scrub={2}
    )
    assert _actions(plan)["v2"] == "rederive" and plan.scrub == (2, 3)


def test_a_providers_terms_purge_a_version_another_source_restates() -> None:
    versions, edges = _two_versions(people=SOURCED)
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    plan = decide_versions(versions, edges, {MEETING: TERMS}, frozen={}, queued_ids={"v2"})
    (step,) = [s for s in plan.steps if s.record_id == "v2"]
    assert (step.action, step.remaining) == ("purge", ())
    assert plan.restatable_steps == ()


def test_an_edge_at_a_document_left_stays_while_it_supports_a_version_that_stays() -> None:
    versions, edges = _two_versions()
    edges.append(_edge(ISSUE, "restates", ("v1", "v2"), state="kept", cause="deleted"))
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={})
    assert plan.purged == ("v2",) and plan.current == "v1"
    assert [e.address for e in plan.dropped] == [MEETING]
    assert [e.address for e in plan.released] == [ISSUE]


def test_a_removed_restating_or_folded_source_leaves_the_version_as_it_is() -> None:
    for stance in ("restates", "folded"):
        versions, edges = _two_versions(people=SOURCED)
        edges.append(_edge(ISSUE, stance, ("v2",)))
        plan = decide_versions(versions, edges, {ISSUE: PRIVACY}, frozen={}, row_tags=SOURCED_TAGS)
        (step,) = [s for s in plan.steps if s.record_id == "v2"]
        assert (step.action, step.cleared, step.source_gone) == ("keep", (), False), stance
        assert plan.purged == () and plan.current == "v2" and plan.stale_tags == ()
        assert [e.address for e in plan.dropped] == [ISSUE]


def test_an_edge_an_earlier_build_wrote_strips_the_active_version_as_its_author() -> None:
    versions = [_version("v1", 1, status="active", people=SOURCED)]
    edges = [_edge(MEETING, "", ()), _edge(CHAT, "restates", ("v1",))]
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={}, queued_ids={"v1"})
    assert _actions(plan) == {"v1": "rederive"} and plan.current == "v1"


def test_a_re_derived_version_counts_each_of_its_sources_as_its_author() -> None:
    v2 = replace(_version("v2", 2, status="active"), rederived=True)
    edges = [_edge(CHAT, "states", ("v1",)), _edge(MEETING, "restates", ("v2",))]
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    plan = decide_versions(
        [_version("v1", 1), v2], edges, {MEETING: PRIVACY}, frozen={}, queued_ids={"v2"}
    )
    assert _actions(plan)["v2"] == "rederive"


def test_the_current_version_is_the_one_said_latest_of_those_left_not_written_last() -> None:
    # v2, said before v1, was written after it (a history version).
    versions = [_version("v1", 3, ingested=1), _version("v2", 1, ingested=5)]
    versions.append(_version("v3", 5, status="active"))
    edges = [
        _edge(CHAT, "states", ("v1",)),
        _edge(ISSUE, "changes", ("v2",)),
        _edge(MEETING, "changes", ("v3",)),
    ]
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={})
    assert plan.purged == ("v3",) and plan.current == "v1"
    # A tie in said time goes by ingest time.
    versions[1] = _version("v2", 3, ingested=2)
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={})
    assert plan.current == "v2"


def test_a_provider_s_terms_purge_a_version_a_person_stood_behind() -> None:
    versions, edges = _two_versions()
    plan = decide_versions(versions, edges, {MEETING: TERMS}, frozen={"v2": "pinned"})
    assert _actions(plan)["v2"] == "purge" and plan.terms and plan.cause == TERMS
    assert plan.move_row


def test_a_document_gone_with_no_privacy_cause_retires_the_version_it_alone_stated() -> None:
    versions, edges = _two_versions()
    plan = decide_versions(versions, edges, {MEETING: "deleted"}, frozen={})
    assert _actions(plan) == {"v1": "keep", "v2": "retire"}
    assert (plan.retired, plan.purged, plan.cause, plan.scrub) == (("v2",), (), "deleted", ())
    # Frozen, it stays, its source gone, and its people fields stay: none was removed.
    plan = decide_versions(versions, edges, {MEETING: "deleted"}, frozen={"v2": "edited"})
    (step,) = [s for s in plan.steps if s.record_id == "v2"]
    assert (step.action, step.source_gone, step.cleared) == ("keep_source_gone", True, ())


def test_with_no_version_left_there_is_no_current_version() -> None:
    versions = [_version("v1", 1, status="active")]
    plan = decide_versions(
        versions, [_edge(MEETING, "states", ("v1",))], {MEETING: PRIVACY}, frozen={}
    )
    assert plan.current is None and plan.purged == ("v1",)


def test_the_proposals_a_removed_source_stated_go_and_a_kept_edge_at_a_live_document_is_released() -> (
    None
):
    versions, edges = _two_versions()
    edges[0] = replace(edges[0], state="kept", cause="deleted")
    versions += [_proposal("p1", MEETING), _proposal("p2", CHAT)]
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={})
    assert plan.proposals == ("p1",)
    assert [e.address for e in plan.released] == [CHAT]
    assert "p1" not in _actions(plan)


def test_a_purged_version_s_people_tags_leave_the_row_but_those_the_current_one_names() -> None:
    versions = [
        _version("v1", 1, people=People(owner=PersonRef("Ben", ("pk-ben",)), owner_basis="stated")),
        _version("v2", 2, status="active", people=SOURCED),
    ]
    edges = [_edge(CHAT, "states", ("v1",)), _edge(MEETING, "changes", ("v2",))]
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={}, row_tags=SOURCED_TAGS)
    assert plan.stale_tags == ("decision:maker:pk-ana",)


def test_a_person_still_named_in_another_field_loses_the_tag_of_the_field_emptied() -> None:
    """Fails when the tags to clear are read by person: a pinned version whose owner came
    from the removed meeting's assignee field, and whose decision maker, the same person,
    a reviewer set, keeps the owner tag, so an owner query still finds the decision on
    the word of the removed meeting."""
    dana = PersonRef("Dana", ("pk-dana",))
    both = People(
        decision_maker=dana, decision_maker_basis="reviewed", owner=dana, owner_basis="field"
    )
    versions, edges = _two_versions(people=both)
    row_tags = ("decision", *people_tags(both))
    plan = decide_versions(
        versions, edges, {MEETING: PRIVACY}, frozen={"v2": "pinned"}, row_tags=row_tags
    )
    (step,) = [s for s in plan.steps if s.record_id == "v2"]
    assert (step.action, step.cleared) == ("keep_source_gone", ("owner",))
    assert plan.stale_tags == ("decision:owner:pk-dana",)


def test_a_replay_after_the_restamp_still_takes_the_removed_author_s_tags_off_the_row() -> None:
    """Fails when the tags to clear are read off the versions: once a first pass emptied
    the kept version's owner and stopped before the tag clear, the replay finds no owner
    to clear and the row keeps the removed issue's owner tag for good."""
    versions, edges = _two_versions(people=SOURCED)
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    first = decide_versions(
        versions, edges, {MEETING: PRIVACY}, frozen={"v2": "pinned"}, row_tags=SOURCED_TAGS
    )
    assert first.stale_tags == SOURCED_PEOPLE_TAGS and not first.move_row
    # The restamp landed: v2's record holds only the due date a person set.
    kept = People(due=T0.date(), due_basis="reviewed")
    versions[1] = replace(versions[1], people=kept)
    replay = decide_versions(
        versions, edges, {MEETING: PRIVACY}, frozen={"v2": "pinned"}, row_tags=SOURCED_TAGS
    )
    assert replay.restamped == () and not replay.idle
    assert replay.stale_tags == SOURCED_PEOPLE_TAGS
    # Once the tags are off the row, nothing is left to clear.
    cleared = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={"v2": "pinned"})
    assert cleared.stale_tags == ()


def test_a_restore_outlives_the_return_of_one_of_its_documents() -> None:
    """Fails when the edge a person's restore left `retired` at a document still gone is
    dropped once another document is back: the decision would lose the restore, and a
    later privacy removal of the document that came back would purge a decision a person
    restored, where the whole-decision rules keep it (R7)."""
    versions = [_version("v1", 1, status="active", people=SOURCED)]
    edges = [
        _edge(MEETING, "states", ("v1",), state="retired", cause="deleted"),
        _edge(CHAT, "restates", ("v1",), state="retired", cause="deleted"),
    ]
    # The chat is back while the meeting is still gone: the restore still holds.
    plan = decide_versions(versions, edges, {MEETING: "deleted"}, frozen={"v1": "restored"})
    assert _actions(plan) == {"v1": "keep"} and plan.current == "v1" and not plan.move_row
    (kept,) = plan.kept
    assert (kept.edge.address, kept.kept_by, kept.cause) == (MEETING, "restored", "deleted")
    assert plan.dropped == () and [e.address for e in plan.released] == [CHAT]
    # The next pass finds the meeting's edge `kept` for the restore, and keeps it so.
    edges = [replace(edges[0], state="kept", kept_by="restored"), replace(edges[1], state="live")]
    plan = decide_versions(versions, edges, {MEETING: "deleted"}, frozen={"v1": "restored"})
    assert [(k.edge.address, k.kept_by) for k in plan.kept] == [(MEETING, "restored")]
    assert plan.dropped == () and plan.released == () and plan.idle
    # A privacy removal of the chat then keeps the decision, its source gone.
    out = {MEETING: "deleted", CHAT: PRIVACY}
    plan = decide_versions(versions, edges, out, frozen={"v1": "restored"})
    (step,) = plan.steps
    assert (step.action, step.source_gone, step.cleared) == ("keep_source_gone", True, ())
    assert [(k.edge.address, k.kept_by, k.cause) for k in plan.kept] == [
        (MEETING, "restored", "deleted"),
        (CHAT, "restored", PRIVACY),
    ]
    assert plan.purged == () and plan.current == "v1"


def test_a_memory_version_holding_the_text_of_a_version_left_is_not_redacted() -> None:
    versions, edges = _two_versions(memory_versions=(2, 3))
    versions[0] = replace(versions[0], memory_versions=(1, 2))
    plan = decide_versions(versions, edges, {MEETING: PRIVACY}, frozen={})
    assert plan.scrub == (3,)


def test_a_plan_with_nothing_to_write_is_idle() -> None:
    versions, edges = _two_versions()
    plan = decide_versions(versions, edges, {}, frozen={})
    assert plan.idle and plan.current == "v2" and plan.cause == ""


def test_a_version_not_stated_again_in_time_is_purged_and_the_current_recomputed() -> None:
    versions, edges = _two_versions(people=SOURCED, memory_versions=(2,))
    edges.append(_edge(ISSUE, "restates", ("v2",)))
    edges = [e for e in edges if e.address != MEETING]  # dropped in the removal's pass
    plan = expiry_plan(versions, edges, {"v2"}, cause=PRIVACY, row_tags=SOURCED_TAGS)
    assert _actions(plan) == {"v1": "keep", "v2": "purge"}
    assert plan.purged == ("v2",) and plan.current == "v1" and plan.move_row
    # v2's memory version goes; the edge that supported v2 alone names no record left.
    assert plan.scrub == (2,) and [e.address for e in plan.dropped] == [ISSUE]
    # v1 names nobody, so the row's people tags leave with v2.
    assert plan.stale_tags == SOURCED_PEOPLE_TAGS


def test_an_expiry_scrubs_what_the_removal_s_pass_read_before_its_strip() -> None:
    versions, edges = _two_versions(memory_versions=(3,))
    plan = expiry_plan(versions, edges, {"v2"}, cause=PRIVACY, prior_scrub={2})
    assert plan.purged == ("v2",) and plan.scrub == (2, 3)


def test_an_expiry_of_a_version_that_is_not_active_leaves_the_row_where_it_is() -> None:
    versions, edges = _two_versions()
    plan = expiry_plan(versions, edges, {"v1"}, cause=PRIVACY)
    assert plan.purged == ("v1",) and plan.current == "v2" and not plan.move_row


def test_an_expiry_of_every_version_leaves_none_current() -> None:
    versions, edges = _two_versions()
    plan = expiry_plan(versions, edges, {"v1", "v2"}, cause=PRIVACY)
    assert plan.current is None and plan.purged == ("v1", "v2")
