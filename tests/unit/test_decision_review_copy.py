"""The sentences of review refusals (`server.memory.domain.review_copy`): looked up by action
and reason, written for where the decision came from (the kind of item, and the source it
came from when known, never a product's name), naming only the caller's own emails, and
never an email in decision.review's error message."""

from __future__ import annotations

import pytest

from server.memory.domain.review_copy import (
    ERROR_COPY,
    PARTICIPANT_COPY,
    REFUSAL_COPY,
    refusal_text,
)
from server.memory.domain.review_state import (
    ADMIN_REQUIRED,
    MINED_ORIGINS,
    NO_PARTICIPANT_EMAILS,
    NO_REVIEWER,
    NOT_PARTICIPANT,
    PERSON_REQUIRED,
    PROPOSED_REVISION_STALE,
    REDERIVING,
    REVIEW_ACTIONS,
    WRITER_REQUIRED,
)

ASK = "Ask someone with write access to this namespace to confirm it."
EDIT_NEEDS_WRITE = "Editing or marking a decision wrong needs write access to this namespace."
CONFIRM_NEEDS_WRITE = "so only people with write access to this namespace can confirm it."
SENTENCES = {
    "meeting": {
        ("confirm", NOT_PARTICIPANT): (
            f"You aren't on the attendee list of this meeting as ana@acme.com (+1 more). {ASK}"
        ),
        ("confirm", NO_PARTICIPANT_EMAILS): (
            f"This meeting has no attendee emails, {CONFIRM_NEEDS_WRITE}"
        ),
    },
    "chat": {
        ("confirm", NOT_PARTICIPANT): (
            "You aren't among the people of this chat conversation as ana@acme.com (+1 more). "
            f"{ASK}"
        ),
        ("confirm", NO_PARTICIPANT_EMAILS): (
            f"Loom has no emails for the people of this chat conversation, {CONFIRM_NEEDS_WRITE}"
        ),
    },
    "email": {
        ("confirm", NOT_PARTICIPANT): (
            f"You aren't among the people of this email thread as ana@acme.com (+1 more). {ASK}"
        ),
        ("confirm", NO_PARTICIPANT_EMAILS): (
            f"Loom has no emails for the people of this email thread, {CONFIRM_NEEDS_WRITE}"
        ),
    },
    "issue": {
        ("confirm", NOT_PARTICIPANT): (
            f"You aren't among the people of this issue thread as ana@acme.com (+1 more). {ASK}"
        ),
        ("confirm", NO_PARTICIPANT_EMAILS): (
            f"Loom has no emails for the people of this issue thread, {CONFIRM_NEEDS_WRITE}"
        ),
    },
    "document": {
        ("confirm", NOT_PARTICIPANT): (
            f"You aren't among the people this document names as ana@acme.com (+1 more). {ASK}"
        ),
        ("confirm", NO_PARTICIPANT_EMAILS): (
            f"Loom has no emails for the people of this document, {CONFIRM_NEEDS_WRITE}"
        ),
    },
}
# The words that name the item a decision was mined from: a sentence for one origin names
# no other origin's, and none names a product.
PLACE_WORDS = {
    "meeting": ("meeting", "attended", "transcript"),
    "chat": ("chat conversation",),
    "email": ("email thread",),
    "issue": ("issue thread",),
    "document": ("document",),
}
DECIDE_NEEDS_WRITE = (
    "Accepting or declining a proposed revision needs write access to this namespace."
)
EVERY_ORIGIN = {
    ("confirm", WRITER_REQUIRED): "Confirming needs write access to this namespace.",
    ("confirm", PERSON_REQUIRED): "Confirming needs a signed-in person or a service account.",
    ("withdraw", PERSON_REQUIRED): (
        "Only a person withdraws a confirmation or a mark; a service account's confirm is "
        "recorded as checked by a process."
    ),
    ("correct", WRITER_REQUIRED): EDIT_NEEDS_WRITE,
    ("reject", WRITER_REQUIRED): EDIT_NEEDS_WRITE,
    ("correct", PERSON_REQUIRED): (
        "Only a person edits a decision; a service account's confirm is recorded as checked "
        "by a process."
    ),
    ("reject", PERSON_REQUIRED): "Only a person marks a decision wrong.",
    ("reject", ADMIN_REQUIRED): (
        "Another person confirmed, edited or pinned this decision, so marking it wrong needs "
        "a namespace admin."
    ),
    ("accept", WRITER_REQUIRED): DECIDE_NEEDS_WRITE,
    ("decline", WRITER_REQUIRED): DECIDE_NEEDS_WRITE,
    ("accept", PERSON_REQUIRED): "Only a person accepts a proposed revision.",
    ("decline", PERSON_REQUIRED): "Only a person declines a proposed revision.",
    ("accept", PROPOSED_REVISION_STALE): (
        "The decision changed after this revision was proposed, so it can't be accepted as "
        "it is. Decline it, or make the change by correcting the decision."
    ),
}
# Every action waits while a decision's remaining sources state its version again.
EVERY_ORIGIN |= dict.fromkeys(
    ((action, REDERIVING) for action in REVIEW_ACTIONS),
    "Being updated from its remaining sources; review it after the update finishes.",
)
# Every action waits while no person a per-item decision's item admits may review it.
EVERY_ORIGIN |= dict.fromkeys(
    ((action, NO_REVIEWER) for action in REVIEW_ACTIONS),
    "No eligible reviewer can read this decision. Check that a namespace writer, an admin "
    "or a verified participant in the original discussion can read both the source item "
    "and the namespace.",
)
EMAILS = ["ana", "ana@acme.com", "ana.ruiz@acme.com"]


@pytest.mark.parametrize("origin", MINED_ORIGINS)
def test_each_sentence_is_written_for_the_decisions_origin(origin: str) -> None:
    expected = {**SENTENCES[origin], **EVERY_ORIGIN}
    assert set(expected) == set(REFUSAL_COPY)
    for (action, reason), sentence in expected.items():
        assert refusal_text(action, reason, origin=origin, emails=EMAILS) == sentence
        assert "Slack" not in sentence
        for other, words in PLACE_WORDS.items():
            if other != origin:
                assert not any(word in sentence for word in words), (other, sentence)


def test_a_sentence_names_the_source_the_item_came_from() -> None:
    said = refusal_text("confirm", NO_PARTICIPANT_EMAILS, origin="email", source="Support mail")
    assert said == (
        f"Loom has no emails for the people of this email thread in Support mail, "
        f"{CONFIRM_NEEDS_WRITE}"
    )
    said = refusal_text("confirm", NO_PARTICIPANT_EMAILS, origin="meeting", source="Weekly")
    assert said.startswith("This meeting in Weekly has no attendee emails")


def test_only_the_person_required_sentences_name_a_service_account() -> None:
    for (action, reason), sentence in REFUSAL_COPY.items():
        if "service account" in sentence:
            assert reason == PERSON_REQUIRED, (action, reason)


@pytest.mark.parametrize(
    ("origin", "took_part"),
    [
        ("meeting", "attended this meeting"),
        ("chat", "took part in this chat conversation"),
        ("issue", "took part in this issue thread"),
    ],
)
def test_a_participant_refused_an_edit_is_told_to_send_the_link(
    origin: str, took_part: str
) -> None:
    assert set(PARTICIPANT_COPY) <= set(REFUSAL_COPY)
    for action in ("correct", "reject", "accept", "decline"):
        said = refusal_text(action, WRITER_REQUIRED, origin=origin, participant=True)
        assert said == (
            f"You {took_part}, but fixing this decision needs write access to this namespace. "
            "Send its link to someone who can edit there."
        )
        # A participant flag on a recorded decision changes nothing.
        assert (
            refusal_text(action, WRITER_REQUIRED, origin="recorded", participant=True)
            == (EVERY_ORIGIN[(action, WRITER_REQUIRED)])
        )


def test_a_recorded_decisions_refusal_needs_no_origin_words() -> None:
    assert (
        refusal_text("confirm", WRITER_REQUIRED, origin="recorded")
        == (EVERY_ORIGIN[("confirm", WRITER_REQUIRED)])
    )


def test_the_not_participant_sentence_names_only_the_callers_own_emails() -> None:
    one = refusal_text("confirm", NOT_PARTICIPANT, origin="meeting", emails=["ana@acme.com"])
    assert one == f"You aren't on the attendee list of this meeting as ana@acme.com. {ASK}"
    # A handle with no "@" is no email to look for.
    assert refusal_text("confirm", NOT_PARTICIPANT, origin="meeting", emails=["ana"]) == (
        "You have no verified email in Loom, so Loom can't find you on the attendee list of "
        f"this meeting. {ASK}"
    )
    # The op's error message, which the request's event row stores, names none.
    op = refusal_text("confirm", NOT_PARTICIPANT, origin="chat")
    assert op == (
        "You aren't among the people of this chat conversation under any of your verified "
        f"emails. {ASK}"
    )
    assert "@" not in op


def test_a_pair_without_a_sentence_fails_loudly() -> None:
    with pytest.raises(KeyError):
        refusal_text("confirm", ADMIN_REQUIRED, origin="meeting")
    with pytest.raises(KeyError):
        refusal_text("confirm", NOT_PARTICIPANT, origin="recorded")


def test_no_error_message_names_an_email() -> None:
    for message in ERROR_COPY.values():
        assert "@" not in message
