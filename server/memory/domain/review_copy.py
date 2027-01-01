"""The sentences a person reads about reviewing a decision: why a review action is closed to
them, looked up by the action and the reason (`review_state.allowed_actions`) and written
for where the decision came from, and decision.review's error messages. Pure: no I/O.

A refusal's sentence is served in the reads' `review_refusal_text`, so the dashboard and
the CLI keep none of their own. The memory.reject refusal of a mined decision is here too:
it names decision.review, the one op that marks such a decision wrong.
frontend/src/lib/decisionWords.ts builds the dashboard's own sentences (the Confirm
tooltip and the mark dialog) on the same origin words
(tests/unit/test_decision_review_words.py)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final, NamedTuple

from server.memory.domain.review_state import (
    ADMIN_REQUIRED,
    DRY_RUN,
    FIELDS,
    HASH,
    KEY_CHANGE,
    MARKED_WRONG,
    NO_CHANGE,
    NO_PARTICIPANT_EMAILS,
    NO_PENDING_REVISION,
    NO_REVIEWER,
    NOT_A_DECISION,
    NOT_PARTICIPANT,
    NOTHING_TO_WITHDRAW,
    PERSON_REQUIRED,
    PROPOSED_REVISION_STALE,
    REASON,
    REDERIVING,
    REVIEW_ACTIONS,
    REVIEW_HISTORY_FULL,
    REVISION_ID,
    USE_DECISION_REVIEW,
    WRITER_REQUIRED,
)


class OriginWords(NamedTuple):
    place: str  # the item a mined decision came from, as a sentence names it
    on_list: str  # where a participant's email is looked for, around {place}
    took_part: str  # what a participant did, around {place}
    no_emails: str  # the item records no participant email, around {place} or {Place}


# The words review copy uses for each mined origin's item. Each names the kind of item and,
# when known, the source it came from ("this email thread in Support mail"), never a
# product's name: `chat` covers every chat source, threads and channel-days alike.
ORIGIN_WORDS: Final[dict[str, OriginWords]] = {
    "meeting": OriginWords(
        place="this meeting",
        on_list="on the attendee list of {place}",
        took_part="attended {place}",
        no_emails="{Place} has no attendee emails",
    ),
    "chat": OriginWords(
        place="this chat conversation",
        on_list="among the people of {place}",
        took_part="took part in {place}",
        no_emails="Loom has no emails for the people of {place}",
    ),
    "email": OriginWords(
        place="this email thread",
        on_list="among the people of {place}",
        took_part="took part in {place}",
        no_emails="Loom has no emails for the people of {place}",
    ),
    "issue": OriginWords(
        place="this issue thread",
        on_list="among the people of {place}",
        took_part="took part in {place}",
        no_emails="Loom has no emails for the people of {place}",
    ),
    "document": OriginWords(
        place="this document",
        on_list="among the people {place} names",
        took_part="took part in {place}",
        no_emails="Loom has no emails for the people of {place}",
    ),
}
_ASK_A_WRITER = "Ask someone with write access to this namespace to confirm it."
_EDIT_NEEDS_WRITE = "Editing or marking a decision wrong needs write access to this namespace."
_DECIDE_NEEDS_WRITE = (
    "Accepting or declining a proposed revision needs write access to this namespace."
)
_BEING_UPDATED: Final = (
    "Being updated from its remaining sources; review it after the update finishes."
)
_NO_REVIEWER: Final = (
    "No eligible reviewer can read this decision. Check that a namespace writer, an admin "
    "or a verified participant in the original discussion can read both the source item "
    "and the namespace."
)
# (action, reason) -> the sentence, with {on_list} and {no_emails} from ORIGIN_WORDS and
# {as_emails} naming the caller's own verified emails. Every pair allowed_actions returns,
# plus (action, person_required) for each action decision.review takes: a call with no
# person or service account behind it is refused every action.
REFUSAL_COPY: Final[dict[tuple[str, str], str]] = {
    ("confirm", NOT_PARTICIPANT): "You aren't {on_list}{as_emails}. " + _ASK_A_WRITER,
    ("confirm", NO_PARTICIPANT_EMAILS): (
        "{no_emails}, so only people with write access to this namespace can confirm it."
    ),
    ("confirm", WRITER_REQUIRED): "Confirming needs write access to this namespace.",
    ("confirm", PERSON_REQUIRED): "Confirming needs a signed-in person or a service account.",
    ("withdraw", PERSON_REQUIRED): (
        "Only a person withdraws a confirmation or a mark; a service account's confirm is "
        "recorded as checked by a process."
    ),
    ("correct", WRITER_REQUIRED): _EDIT_NEEDS_WRITE,
    ("reject", WRITER_REQUIRED): _EDIT_NEEDS_WRITE,
    ("correct", PERSON_REQUIRED): (
        "Only a person edits a decision; a service account's confirm is recorded as checked "
        "by a process."
    ),
    ("reject", PERSON_REQUIRED): "Only a person marks a decision wrong.",
    ("reject", ADMIN_REQUIRED): (
        "Another person confirmed, edited or pinned this decision, so marking it wrong needs "
        "a namespace admin."
    ),
    ("accept", WRITER_REQUIRED): _DECIDE_NEEDS_WRITE,
    ("decline", WRITER_REQUIRED): _DECIDE_NEEDS_WRITE,
    ("accept", PERSON_REQUIRED): "Only a person accepts a proposed revision.",
    ("decline", PERSON_REQUIRED): "Only a person declines a proposed revision.",
    ("accept", PROPOSED_REVISION_STALE): (
        "The decision changed after this revision was proposed, so it can't be accepted as "
        "it is. Decline it, or make the change by correcting the decision."
    ),
    **{(action, REDERIVING): _BEING_UPDATED for action in REVIEW_ACTIONS},
    **{(action, NO_REVIEWER): _NO_REVIEWER for action in REVIEW_ACTIONS},
}
_SEND_THE_LINK = (
    "You {took_part}, but fixing this decision needs write access to this namespace. Send "
    "its link to someone who can edit there."
)
# The sentence for a caller who took part, where it differs from REFUSAL_COPY's.
PARTICIPANT_COPY: Final[dict[tuple[str, str], str]] = {
    (action, WRITER_REQUIRED): _SEND_THE_LINK
    for action in ("correct", "reject", "accept", "decline")
}
# decision.review_queue's sentence for each action in HASHED_ACTIONS on a decision whose
# sensitivity is high (reason SENSITIVE): the list leaves out its text and content hash.
OPEN_TO_REVIEW: Final = (
    "This decision is sensitive, so the list leaves out its text. Open the decision to review it."
)
# The not_participant sentence for a caller with no verified email to look for.
NO_VERIFIED_EMAIL: Final = (
    "You have no verified email in Loom, so Loom can't find you {on_list}. " + _ASK_A_WRITER
)
# decision.review's error messages, by reason. None names an email: a refused call's
# message is stored with the request's event.
ERROR_COPY: Final[dict[str, str]] = {
    NOT_A_DECISION: "decision.review takes a decision; this memory is a {memory_type}.",
    HASH: "if_match_sha256 must be the 64-character content_sha256 you read.",
    MARKED_WRONG: (
        "This decision is marked wrong. The person who marked it, or a namespace admin, "
        "withdraws the mark first."
    ),
    NOTHING_TO_WITHDRAW: "You have no confirmation or mark on this decision to withdraw.",
    NO_CHANGE: (
        "The correction changes nothing: send the outcome, reasoning, alternatives, owner, "
        "due date or decision maker you changed."
    ),
    KEY_CHANGE: (
        "A correction keeps the decision's category and scenario. To change them, record a "
        "new decision with decision.record and mark this one wrong."
    ),
    FIELDS: "fields is taken only with action correct.",
    REASON: "reason is taken only with action reject.",
    DRY_RUN: "dry_run is taken only with action correct.",
    USE_DECISION_REVIEW: (
        "A decision mined from a source's documents is marked wrong with "
        "decision.review (Mark as wrong… on the decision in the dashboard, or loom review "
        "reject), which records who marked it and keeps it from being mined again."
    ),
    REVIEW_HISTORY_FULL: (
        "This decision holds more review records than Loom reads for one decision, so this "
        "review cannot be taken; record it again with decision.record to review it."
    ),
    PROPOSED_REVISION_STALE: REFUSAL_COPY[("accept", PROPOSED_REVISION_STALE)],
    NO_PENDING_REVISION: (
        "This decision has no pending revision with that id: someone accepted or declined it, "
        "or a later statement replaced it. Read the decision again."
    ),
    REVISION_ID: "proposed_revision_id is taken, and needed, only with action accept or decline.",
    REDERIVING: _BEING_UPDATED,
    NO_REVIEWER: _NO_REVIEWER,
}
# decision.review's 409: the decision holds other content than the hash the caller read.
CHANGED: Final = "Someone changed this decision since you opened it"


def _as_emails(emails: Sequence[str]) -> str:
    """' as <first email> (+N more)' of the caller's spellings that are emails; '' with
    none."""
    found = [e for e in emails if "@" in e]
    if not found:
        return ""
    more = f" (+{len(found) - 1} more)" if len(found) > 1 else ""
    return f" as {found[0]}{more}"


def refusal_text(
    action: str,
    reason: str,
    *,
    origin: str,
    participant: bool = False,
    emails: Sequence[str] = (),
    source: str = "",
) -> str:
    """The sentence shown beside a refused action. `participant`: the caller took part in
    the item the decision was mined from, which words a refused edit as whom to send it to.
    `emails`: the caller's own spellings (lower-cased aliases); those holding "@" are named,
    and with none the not_participant sentence says the caller has no verified email.
    Without `emails` (decision.review's error message) no email is named. `source`: the
    name of the source the item came from, which the sentence names beside the item's kind.
    KeyError for a pair not in REFUSAL_COPY, or one whose sentence needs words `origin` has
    none of: a refusal without copy fails its test, never a person."""
    template = REFUSAL_COPY[(action, reason)]
    if participant and origin in ORIGIN_WORDS:
        template = PARTICIPANT_COPY.get((action, reason), template)
    as_emails = " under any of your verified emails"
    if emails:
        as_emails = _as_emails(emails)
        if not as_emails and reason == NOT_PARTICIPANT:
            template = NO_VERIFIED_EMAIL
    return template.format_map({**origin_words(origin, source), "as_emails": as_emails})


def origin_words(origin: str, source: str = "") -> dict[str, str]:
    """The words of `origin`'s item for a sentence, naming `source` when given; none for
    an origin with no item (a recorded decision)."""
    words = ORIGIN_WORDS.get(origin)
    if words is None:
        return {}
    place = words.place + (f" in {source}" if source else "")
    named = {"place": place, "Place": place[:1].upper() + place[1:]}
    return {k: v.format_map(named) for k, v in words._asdict().items() if k != "place"}


__all__ = [
    "CHANGED",
    "ERROR_COPY",
    "NO_VERIFIED_EMAIL",
    "OPEN_TO_REVIEW",
    "ORIGIN_WORDS",
    "PARTICIPANT_COPY",
    "REFUSAL_COPY",
    "OriginWords",
    "origin_words",
    "refusal_text",
]
