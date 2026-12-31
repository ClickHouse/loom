"""The one predicate every reader of removal records applies: a privacy removal is a
privacy record in state `removed` or `purged` naming the document, never `deferred`."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest

from server.knowledge.domain import removals
from server.knowledge.domain.removals import Removal, privacy_removal, restorable_removal


def _record(kind: str, state: str, doc_id: str, cause: str = "retention") -> Removal:
    return Removal(
        removal_id=f"{kind}-{state}-{doc_id}",
        kind=kind,
        cause=cause,
        state=state,
        source_name="",
        item_type="other_document",
        item_time=None,
        hold_ids=(),
        pass_id="p",
        doc_id=doc_id,
        changed_at=datetime(2026, 12, 3, tzinfo=UTC),
    )


# newest first, as the store answers them
RECORDS = [
    _record("restorable", "removed", "A", "source_retired"),
    _record("privacy", "purged", "A"),
    _record("privacy", "removed", "B"),
]


def test_a_privacy_removal_names_its_document() -> None:
    assert privacy_removal(RECORDS, "A") == RECORDS[1]
    assert privacy_removal(RECORDS, "B") == RECORDS[2]
    assert privacy_removal(RECORDS, "C") is None


def test_with_no_row_left_any_privacy_removal_of_the_address_answers() -> None:
    assert privacy_removal(RECORDS, None) == RECORDS[1]


def test_a_deferred_record_is_never_a_removal() -> None:
    held = [_record("privacy", "deferred", "A"), _record("privacy", "candidate", "A")]
    assert privacy_removal(held, "A") is None
    assert privacy_removal(held, None) is None


def test_a_restorable_removal_is_never_a_privacy_one() -> None:
    assert restorable_removal(RECORDS, "A") == RECORDS[0]
    assert restorable_removal(RECORDS, "B") is None
    assert privacy_removal(RECORDS[:1], "A") is None


def test_the_ids_are_stable_per_change_or_pass_and_address() -> None:
    assert removals.removal_id_for("pc_1", "a.md") == removals.removal_id_for("pc_1", "a.md")
    assert removals.removal_id_for("pc_1", "a.md") != removals.removal_id_for("pc_2", "a.md")
    assert removals.removal_id_for("pc_1", "a.md") != removals.removal_id_for("pc_1", "b.md")
    assert removals.deferral_id("source_retired") == "hold:source_retired"


def test_the_zero_doc_id_reads_empty() -> None:
    assert removals.record_doc_id(removals.NIL_DOC_ID) == ""
    assert removals.record_doc_id("d1") == "d1"


@pytest.mark.parametrize(
    ("before", "after", "allowed"),
    [
        ("candidate", "removed", True),
        ("candidate", "cancelled", True),
        ("removed", "purged", True),
        ("removed", "deferred", True),
        ("deferred", "deferred", True),
        ("purged", "removed", False),
        ("cancelled", "removed", False),
        ("removed", "candidate", False),
    ],
)
def test_the_transitions(before: str, after: str, allowed: bool) -> None:
    assert (after in removals.TRANSITIONS[before]) is allowed


def test_no_holds_covers_nothing() -> None:
    assert removals.NoHolds().covers(["a"], "a.md") == ()


def test_a_revoked_credential_is_a_privacy_cause() -> None:
    assert "credential_revoked" in removals.PRIVACY_CAUSES
    assert "credential_revoked" not in removals.RESTORABLE_CAUSES


def test_the_end_of_a_rolling_window_is_a_privacy_cause_of_retention() -> None:
    """Fails when a copy removed at the end of its source's rolling window can be
    restored, or is recorded under another mechanism than a retention bound's."""
    assert "rolling_expired" in removals.PRIVACY_CAUSES
    assert "rolling_expired" not in removals.RESTORABLE_CAUSES
    assert removals.MECHANISM_OF_CAUSE["rolling_expired"] == "retention"


RECEIPT_KEYS = {
    "source",
    "source_id",
    "kind",
    "cause",
    "mechanism",
    "removed",
    "deferred",
    "done_at",
}


def _receipt(**extra: object) -> dict[str, object]:
    return removals.receipt_subject(
        source="eng-chat",
        source_id="id-1",
        kind="slack",
        cause="credential_revoked",
        mechanism="revocation",
        removed=12,
        deferred=1,
        done_at="2026-12-23T10:00:00+00:00",
        **extra,  # type: ignore[arg-type]
    )


def test_a_receipt_names_the_source_the_cause_and_the_counts_and_nothing_unset() -> None:
    subject = _receipt()
    assert set(subject) == RECEIPT_KEYS
    assert (subject["removed"], subject["deferred"]) == (12, 1)
    assert None not in subject.values()


def test_a_receipt_with_the_optional_keys_keeps_the_required_ones_unchanged() -> None:
    given = {
        "learned_at": "2026-12-20T09:00:00+00:00",
        "due_by": "2026-12-21T09:00:00+00:00",
        "late": False,
        "purged": 0,
        "hold_ids": (7,),
    }
    subject = _receipt(**given)
    assert {k: subject[k] for k in RECEIPT_KEYS} == _receipt()
    assert {k: subject[k] for k in given} == {**given, "hold_ids": [7]}


def test_a_receipt_read_without_its_counts_keeps_its_names_and_times_alone() -> None:
    """Fails when a reader `purge_counts_shown` does not admit is served a count of the receipt
    or a hold it names, or loses its source, cause, mechanism or times; or when a caller
    with a principal is admitted."""
    given = {"learned_at": "2026-12-20T09:00:00+00:00", "late": True, "purged": 11}
    whole = _receipt(**given, hold_ids=(7,))
    cut = removals.uncounted_receipt(whole)
    assert cut == {
        **{k: v for k, v in whole.items() if k != "hold_ids"},
        "removed": None,
        "purged": None,
        "deferred": None,
    }
    # A receipt without `purged` (a chat source's) gets no such key.
    assert "purged" not in removals.uncounted_receipt(_receipt())
    assert (
        removals.purge_counts_shown(principal=True),
        removals.purge_counts_shown(principal=False),
    ) == (
        False,
        True,
    )


def test_a_listing_digest_ignores_order_and_repeats() -> None:
    digest = removals.listing_digest(["b", "a", "a"])
    assert digest == removals.listing_digest(["a", "b"])
    assert digest == hashlib.sha256(b"a\nb\n").hexdigest()
    assert removals.listing_digest([]) == hashlib.sha256(b"").hexdigest()
    assert removals.listing_digest(["a"]) != removals.listing_digest(["a", "b"])


def test_a_decision_names_a_known_mechanism_with_its_own_fields() -> None:
    digest = removals.listing_digest(["a"])
    listing = removals.Decided("listing", 1, digest, "cd" * 32)
    assert listing.subject() == {
        "mechanism": "listing",
        "listing_count": 1,
        "listing_digest": digest,
        "profile_digest": "cd" * 32,
    }
    assert removals.Decided("lookup").subject() == {"mechanism": "lookup"}
    # A listing that recorded neither its size nor its digest names neither.
    assert removals.Decided("listing").subject() == {"mechanism": "listing"}
    for bad in (
        lambda: removals.Decided("guess"),  # type: ignore[arg-type]
        lambda: removals.Decided("lookup", 1),
        lambda: removals.Decided("lookup", listing_digest=digest),
        lambda: removals.Decided("listing", -1),
        lambda: removals.Decided("listing", 1, "not-a-digest"),
        lambda: removals.Decided("lookup", profile_digest="AB" * 32),
    ):
        with pytest.raises(ValueError):
            bad()


def test_every_cause_has_the_mechanism_a_record_written_before_them_takes() -> None:
    causes = set(removals.PRIVACY_CAUSES) | set(removals.RESTORABLE_CAUSES)
    assert set(removals.MECHANISM_OF_CAUSE) == causes
    assert set(removals.MECHANISM_OF_CAUSE.values()) <= set(removals.MECHANISMS)


def test_a_record_of_no_mechanism_adds_nothing_to_its_audit_row() -> None:
    unset = {"listing_count": 0, "listing_digest": "", "profile_digest": ""}
    assert removals.decision_subject(mechanism="", **unset) == {}


# When a `purged` record entered the state, at a millisecond as the store answers it (one
# a float of seconds cannot hold), and that moment as a document version (nanoseconds
# since the epoch), counted in whole numbers.
_PURGED_AT = datetime(2026, 5, 1, 10, 0, 0, 123_000, tzinfo=UTC)
_PURGED_NS = (int(_PURGED_AT.replace(microsecond=0).timestamp()) * 1_000 + 123) * 1_000_000
_ONE = "11111111-1111-4111-8111-111111111111"
_TWO = "22222222-2222-4222-8222-222222222222"


@pytest.mark.parametrize(
    ("doc_id", "version", "purged", "expected"),
    [
        pytest.param(_ONE, _PURGED_NS - 1, [], False, id="no record"),
        pytest.param(
            _ONE, _PURGED_NS + 1, [(_ONE, 0, _PURGED_AT)], True, id="a record names its id"
        ),
        pytest.param(
            "",
            _PURGED_NS + 1,
            [(removals.NIL_DOC_ID, 0, _PURGED_AT)],
            True,
            id="no id, the zero UUID",
        ),
        pytest.param(
            "", _PURGED_NS + 1, [(_ONE, 0, _PURGED_AT)], False, id="no id, a record of another"
        ),
        pytest.param(
            _TWO,
            _PURGED_NS - 1,
            [(_ONE, 0, _PURGED_AT)],
            True,
            id="written before the record's time",
        ),
        pytest.param(
            _TWO, _PURGED_NS, [(_ONE, 0, _PURGED_AT)], False, id="written at the record's time"
        ),
        pytest.param(
            _TWO,
            _PURGED_NS + 1,
            [(_ONE, 0, _PURGED_AT)],
            False,
            id="written after the record's time",
        ),
        pytest.param(
            _TWO,
            _PURGED_NS + 1,
            [(_ONE, 0, _PURGED_AT), (_TWO, 0, _PURGED_AT)],
            True,
            id="one of two records names its id",
        ),
        pytest.param(
            _TWO,
            _PURGED_NS + 1,
            [(_ONE, 0, datetime(2026, 5, 1, 9, 0, 0, tzinfo=UTC))],
            False,
            id="another id and an earlier record",
        ),
        pytest.param(_TWO, 7, [(_ONE, 7, _PURGED_AT)], True, id="at the version the record holds"),
        pytest.param(_TWO, 6, [(_ONE, 7, _PURGED_AT)], True, id="below the version"),
        pytest.param(
            _TWO, 8, [(_ONE, 7, _PURGED_AT)], False, id="above the version, before the purge"
        ),
        pytest.param(
            _ONE, 8, [(_ONE, 7, _PURGED_AT)], True, id="above the version, a record names its id"
        ),
        pytest.param(
            _TWO,
            8,
            [(_ONE, 7, _PURGED_AT), (_ONE, 0, _PURGED_AT)],
            True,
            id="above one record's version, beside a record that holds none",
        ),
        pytest.param(
            _TWO,
            _PURGED_NS + 1,
            [(_ONE, _PURGED_NS + 2, _PURGED_AT)],
            False,
            id="at or below the version, written after the record's time",
        ),
    ],
)
def test_a_stored_row_is_of_a_purged_document_by_its_id_or_by_a_version_before_the_purge(
    doc_id: str, version: int, purged: list[tuple[str, int, datetime]], expected: bool
) -> None:
    """A row is of a document a `purged` record stands for when a record names its id (the
    zero UUID for a row with none), or entered the state after the row's version was
    written and holds no version or one at or above the row's. Fails when a row written
    after every record at its address, under another id, is matched, when a row above
    the version a record holds is matched by that record's time, when a version alone
    matches a row written after the record's time, or when a row under a named id is
    not."""
    assert removals.of_purged_document(doc_id, version, purged) is expected
