"""What a copy rule does with one source memory: the rows it never copies, and what
the destination's rows at the key make of the rest. One test a cell of the outcome
table and one an exclusion code; each fails when its case answers another status or
code. The label check of a promotion and a move to a team, whose copy carries no label,
is tested here too."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import LabelledCopyRefusedError
from server.memory.domain.copy_outcome import (
    Outcome,
    deciding_copy,
    outcome_with,
    source_exclusion,
)
from server.memory.domain.labels import refuse_labelled_copy

NOW = datetime(2030, 1, 1, 12, 0, 0)
SOURCE_NS, DEST_NS = "alice-notes", "team-notes"
SOURCE_ID, COPY_ID = "11111111-1111-1111-1111-111111111111", "c0py"
SAME, OTHER = "a" * 64, "b" * 64


def source(**over: Any) -> Any:
    """A live, active, namespace-wide source memory a rule copies."""
    fields: dict[str, Any] = {
        "memory_id": SOURCE_ID,
        "namespace": SOURCE_NS,
        "memory_key": "runbook/deploy",
        "memory_type": "semantic",
        "status": "active",
        "requires_review": False,
        "invalid_at": None,
        "expires_at": None,
        "valid_to": None,
        "sensitivity": "",
        "redacted_at": None,
        "cross_promoted_from_namespace": "",
        "content_sha256": SAME,
        "value": "deploy with the blue pipeline",
    }
    return SimpleNamespace(**{**fields, **over})


def held(**over: Any) -> dict[str, Any]:
    """A destination row at the source's key: by default this source's copy, live and
    active, with the source's hash."""
    fields: dict[str, Any] = {
        "memory_id": COPY_ID,
        "namespace": DEST_NS,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "runbook/deploy",
        "status": "active",
        "tombstoned_at": None,
        "redacted_at": None,
        "content_sha256": SAME,
        "cross_promoted_from_memory_id": SOURCE_ID,
        "cross_promoted_from_namespace": SOURCE_NS,
    }
    return {**fields, **over}


def outcome(*rows: dict[str, Any], src: Any = None) -> Outcome:
    src = src or source()
    return outcome_with(src, list(rows), deciding_copy(src, list(rows)))


# ---------------------------------------------------------------- the outcome table


def test_a_free_key_is_new() -> None:
    assert outcome() == Outcome("would_apply", "", "")


def test_a_tombstone_of_another_origin_frees_the_key() -> None:
    """A deleted row that is not this source's copy holds nothing, at the copy's
    identity or another, with the source's hash or another."""
    for row in (
        held(tombstoned_at=NOW, cross_promoted_from_memory_id=None),
        held(tombstoned_at=NOW, cross_promoted_from_namespace="bob-notes"),
        held(tombstoned_at=NOW, agent="planner", content_sha256=OTHER),
    ):
        assert outcome(row) == Outcome("would_apply", "", "")


def test_a_row_under_another_identity_is_a_collision() -> None:
    """A live row at the key under another agent, user or session, whatever it holds
    and whatever lineage it carries."""
    for row in (
        held(agent="planner"),
        held(user_id="u1", content_sha256=OTHER),
        held(session_id="s1", cross_promoted_from_memory_id=None),
    ):
        assert outcome(row) == Outcome("refused", "collision", "")


def test_a_live_row_at_the_copys_identity_from_elsewhere_is_a_collision() -> None:
    for row in (
        held(cross_promoted_from_memory_id=None, cross_promoted_from_namespace=""),
        held(cross_promoted_from_memory_id="22222222-2222-2222-2222-222222222222"),
        held(cross_promoted_from_namespace="bob-notes", content_sha256=OTHER),
    ):
        assert outcome(row) == Outcome("refused", "collision", "")


def test_a_removed_copy_of_the_same_hash_is_held() -> None:
    assert outcome(held(tombstoned_at=NOW)) == Outcome("refused", "removed", COPY_ID)


def test_an_edited_source_is_new_over_a_removed_copy() -> None:
    row = held(tombstoned_at=NOW, content_sha256=OTHER)
    assert outcome(row) == Outcome("would_apply", "", COPY_ID)


def test_a_rejected_copy_of_the_same_hash_is_held() -> None:
    assert outcome(held(status="rejected")) == Outcome("refused", "rejected", COPY_ID)


def test_an_edited_source_is_new_over_a_rejected_copy() -> None:
    row = held(status="rejected", content_sha256=OTHER)
    assert outcome(row) == Outcome("would_apply", "", COPY_ID)


def test_an_undecided_proposal_of_the_same_hash_is_pending() -> None:
    assert outcome(held(status="proposed")) == Outcome("noop", "pending", COPY_ID)


def test_an_undecided_proposal_of_another_hash_is_replaced() -> None:
    row = held(status="proposed", content_sha256=OTHER)
    assert outcome(row) == Outcome("would_apply", "", COPY_ID)


def test_a_live_copy_under_the_other_name_answers_before_its_tombstone() -> None:
    """Fails when the tombstone a label change left under one name answers for the copy
    while this source's live proposal sits under the other: an edited source would be
    refused as a collision with its own copy on every run."""
    gone = held(tombstoned_at=NOW, memory_id="old-copy", content_sha256=OTHER)
    live = held(status="proposed", content_sha256=OTHER)
    edited = source(content_sha256=SAME)
    assert outcome(gone, live, src=edited) == Outcome("would_apply", "", COPY_ID)
    assert outcome(gone, held(status="proposed")) == Outcome("noop", "pending", COPY_ID)


def test_of_two_live_copies_the_one_that_holds_a_fact_answers_in_either_order() -> None:
    """The owner's run proposes beside an accepted copy under the other name that its
    caller is not served, and both stay live. Fails when the row order decides which one
    answers, so one run says `already_copied` and the next `pending`, or, for an edited
    source, `collision`; or when two undecided copies are judged by the order too."""
    accepted = held(namespace=f"{DEST_NS}~derived", memory_id="accepted")
    proposal = held(namespace=DEST_NS, status="proposed", memory_id="proposal")
    edited = source(content_sha256=OTHER)
    assert outcome(accepted, proposal) == outcome(proposal, accepted)
    assert outcome(proposal, accepted) == Outcome("already_copied", "", "accepted")
    assert outcome(proposal, accepted, src=edited) == Outcome("noop", "diverged", "accepted")
    assert outcome(accepted, proposal, src=edited) == Outcome("noop", "diverged", "accepted")
    shadowed = held(namespace=f"{DEST_NS}~derived", status="proposed", memory_id="shadowed")
    assert deciding_copy(source(), [shadowed, proposal]) is proposal
    assert deciding_copy(source(), [proposal, shadowed]) is proposal


def test_of_two_tombstones_of_a_copy_the_later_answers_in_either_order() -> None:
    """A copy moved to the other name and then deleted leaves a tombstone under each.
    Fails when the row order decides which one answers, so one call says `removed` and
    the next a new write."""
    moved = held(tombstoned_at=NOW - timedelta(days=1), content_sha256=OTHER)
    deleted = held(tombstoned_at=NOW)
    assert (
        outcome(moved, deleted) == outcome(deleted, moved) == Outcome("refused", "removed", COPY_ID)
    )


@pytest.mark.parametrize("status", ["active", "conflicted", "duplicate", "superseded"])
def test_a_served_copy_of_the_same_hash_is_already_copied(status: str) -> None:
    assert outcome(held(status=status)) == Outcome("already_copied", "", COPY_ID)


@pytest.mark.parametrize("status", ["active", "conflicted", "duplicate", "superseded"])
def test_a_served_copy_of_another_hash_is_kept(status: str) -> None:
    row = held(status=status, content_sha256=OTHER)
    assert outcome(row) == Outcome("noop", "diverged", COPY_ID)


def test_a_copy_is_named_by_the_source_id_and_namespace_together() -> None:
    """The id as ClickHouse answers it, a UUID object, names the source as its text
    does; the same id under another namespace does not."""
    import uuid

    assert outcome(held(cross_promoted_from_memory_id=uuid.UUID(SOURCE_ID))).status == (
        "already_copied"
    )
    assert outcome(held(), src=source(namespace="carol-notes")).reason == "collision"


def test_a_hash_that_is_not_set_equals_none() -> None:
    """A destination row with no stored hash is not known to hold the source's text: a
    served copy is kept as diverged and a removed one does not hold the key."""
    for unset in ("", "0"):
        assert outcome(held(content_sha256=unset), src=source(content_sha256=unset)) == Outcome(
            "noop", "diverged", COPY_ID
        )
        assert outcome(held(content_sha256=unset, tombstoned_at=NOW)).status == "would_apply"


@pytest.mark.parametrize("unset", ["", "0"])
def test_a_source_with_no_hash_is_not_proposed_over_its_decided_or_undecided_copy(
    unset: str,
) -> None:
    """A source row stored without a hash is not known to hold another text than the
    copy a person removed or rejected, or the one that waits for review: a run writes
    none of them again, whatever hash the copy carries."""
    src = source(content_sha256=unset)
    for sha256 in (unset, SAME):
        row = held(content_sha256=sha256)
        assert outcome({**row, "tombstoned_at": NOW}, src=src) == Outcome(
            "refused", "removed", COPY_ID
        )
        assert outcome({**row, "status": "rejected"}, src=src) == Outcome(
            "refused", "rejected", COPY_ID
        )
        assert outcome({**row, "status": "proposed"}, src=src) == Outcome(
            "noop", "pending", COPY_ID
        )
    # A key the destination does not hold this source's copy at is still new.
    assert outcome(src=src) == Outcome("would_apply", "", "")


@pytest.mark.parametrize("sha256", [SAME, OTHER], ids=["same_hash", "another_hash"])
def test_a_redacted_copy_that_is_deleted_rejected_or_undecided_is_not_written_again(
    sha256: str,
) -> None:
    """A redacted copy is one whose text `memory.redact` or an `anonymize` expiry removed
    from the destination, and a run writes nothing over it. Its hash is the source's or
    another: the marker's, which an expiry leaves, or the one `memory.redact` keeps, of a
    text the source no longer holds. Fails when a run would write again over the copy a
    person removed or rejected, or the one that waits for review, because the hashes
    differ."""
    row = held(content_sha256=sha256, redacted_at=NOW)
    assert outcome({**row, "tombstoned_at": NOW}) == Outcome("refused", "removed", COPY_ID)
    assert outcome({**row, "status": "rejected"}) == Outcome("refused", "rejected", COPY_ID)
    assert outcome({**row, "status": "proposed"}) == Outcome("noop", "pending", COPY_ID)


def test_a_redacted_copy_that_was_accepted_is_kept() -> None:
    """An accepted copy answers by its hash, redacted or not, and nothing is written over
    it. The shell an `anonymize` expiry left holds the marker's hash and is kept as a copy
    of another text; a copy `memory.redact` scrubbed keeps the hash of its text."""
    assert outcome(held(content_sha256=OTHER, redacted_at=NOW)) == Outcome(
        "noop", "diverged", COPY_ID
    )
    assert outcome(held(redacted_at=NOW)) == Outcome("already_copied", "", COPY_ID)


def test_a_copy_that_needs_no_write_answers_before_a_collision() -> None:
    """With this source's copy and another live row at the key: a copy a run leaves as
    it is answers for itself, and a run that would write is refused."""
    other = held(agent="planner", memory_id="0ther")
    assert outcome(held(), other) == Outcome("already_copied", "", COPY_ID)
    assert outcome(other, held(status="proposed")) == Outcome("noop", "pending", COPY_ID)
    assert outcome(held(tombstoned_at=NOW), other) == Outcome("refused", "removed", COPY_ID)
    assert outcome(held(status="proposed", content_sha256=OTHER), other) == Outcome(
        "refused", "collision", COPY_ID
    )


# ---------------------------------------------------------------- the exclusions


def test_a_live_active_row_is_not_excluded() -> None:
    assert source_exclusion(source(), now=NOW) is None


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "proposed", "requires_review": True},
        {"status": "rejected", "requires_review": True},
        {"status": "active", "requires_review": True},
    ],
)
def test_a_proposal_or_a_rejected_one_is_pending_review(fields: dict[str, Any]) -> None:
    assert source_exclusion(source(**fields), now=NOW) == "pending_review"


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "superseded"},
        {"invalid_at": NOW},
        {"status": "conflicted"},
        {"status": "duplicate"},
        {"status": "rejected"},
        {"expires_at": NOW},
        {"valid_to": NOW - timedelta(seconds=1)},
    ],
)
def test_a_row_that_is_not_live_is_not_served(fields: dict[str, Any]) -> None:
    assert source_exclusion(source(**fields), now=NOW) == "not_served"


def test_a_row_that_expires_or_ends_later_is_served() -> None:
    later = NOW + timedelta(seconds=1)
    assert source_exclusion(source(expires_at=later, valid_to=later), now=NOW) is None


def test_a_high_row_is_sensitive_and_a_lower_grade_is_not() -> None:
    assert source_exclusion(source(sensitivity="high"), now=NOW) == "sensitive"
    for grade in ("", "low", "medium"):
        assert source_exclusion(source(sensitivity=grade), now=NOW) is None


def test_a_redacted_row_is_redacted() -> None:
    assert source_exclusion(source(redacted_at=NOW), now=NOW) == "redacted"


@pytest.mark.parametrize("memory_type", ["profile", "definition"])
def test_a_profile_or_a_definition_is_not_copied(memory_type: str) -> None:
    assert source_exclusion(source(memory_type=memory_type), now=NOW) == "type_not_copied"


def test_a_copy_is_never_copied() -> None:
    row = source(cross_promoted_from_namespace="bob-notes")
    assert source_exclusion(row, now=NOW) == "is_a_copy"


LABELLED = {
    # Stored in the source's derived shadow.
    "shadow": {"namespace": f"{SOURCE_NS}~derived"},
    "label_set": {"label_set_id": 7},
    "entries": {"input_namespaces": ["r1#0"]},
    # A removal of another namespace, which the destination's summary does not list.
    "removal": {"reach_removed": ["finance#0:everyone"]},
    # A removal of the destination itself: no reader of it needs one, and the copy would
    # carry it, so the destination would refuse a snapshot and an export.
    "removal_of_destination": {"reach_removed": [f"{DEST_NS}#2:everyone"]},
}


@pytest.mark.parametrize("fields", LABELLED.values(), ids=LABELLED.keys())
def test_a_row_a_copy_would_serve_wider_is_refused(fields: dict[str, Any]) -> None:
    """Stored in the destination, the copy would be served to readers the row is not, or
    carry a label column into a namespace that holds none. A rule copies it with a label
    of its own (`labels.label_for_copy`)."""
    row = source(**fields)
    with pytest.raises(LabelledCopyRefusedError):
        refuse_labelled_copy(row, "memory.move_to_team", into=DEST_NS)
    assert source_exclusion(row, now=NOW) is None


def test_a_copy_into_the_row_s_own_namespace_keeps_its_removals() -> None:
    """Any removal when the copy stays in the row's own namespace, whose summary tests it,
    a removal of that namespace included. `derived_from_run` alone no read checks."""
    for removal in ("finance#0:everyone", f"{SOURCE_NS}#2:everyone"):
        refuse_labelled_copy(source(reach_removed=[removal]), "memory.move_to_team", into=SOURCE_NS)
    refuse_labelled_copy(source(derived_from_run="run-1"), "memory.move_to_team", into=DEST_NS)


def test_the_first_exclusion_that_applies_names_the_row() -> None:
    """In the table's order: review, liveness, sensitivity, redaction, type, lineage."""
    every = {
        "status": "proposed",
        "requires_review": True,
        "expires_at": NOW,
        "sensitivity": "high",
        "redacted_at": NOW,
        "memory_type": "profile",
        "cross_promoted_from_namespace": "bob-notes",
    }
    order = [
        "pending_review",
        "not_served",
        "sensitive",
        "redacted",
        "type_not_copied",
    ]
    cleared: list[dict[str, Any]] = [
        {"status": "active", "requires_review": False},
        {"expires_at": None},
        {"sensitivity": ""},
        {"redacted_at": None},
        {"memory_type": "semantic"},
    ]
    for code, clear in zip(order, cleared, strict=True):
        assert source_exclusion(source(**every), now=NOW) == code
        every.update(clear)
    assert source_exclusion(source(**every), now=NOW) == "is_a_copy"
