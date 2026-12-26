"""`assistant.feedback.submit`: a person, or a token with no person behind it, labels an
assistant answer's run (docs/architecture/assistant.md, "Answer feedback").

Who labels comes from the credential alone, never the body: the person it stands for,
folded onto one spelling, else the token's own principal as automation. A caller may label
a run it asked, a run whose audience holds it, or a run whose every namespace it reads; any
other run, a run of another org and a missing run all answer as missing. A labeler's newer
label replaces their earlier one, and the label keeps the answer's hash, the namespaces it
read and the online judge's fingerprint in force.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from server.assistant.api.models import AssistantFeedbackSubmitInput, AssistantFeedbackSubmitOutput
from server.assistant.app import answer_judge, runtime
from server.assistant.domain.feedback import AnswerRecord, CitedItem, LabelerKind, audience_admits
from server.assistant.store import feedback as feedback_store
from server.auth import authz, fail_closed, machines, sharing
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.auth.own_namespace import person_behind
from server.core import ch, request_work
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    NotFoundError,
    ValidationError,
)
from server.core.principals import USER, principal_id
from server.knowledge.app.people import PersonUnresolved, folded_person
from server.memory.domain.provenance import source_class_for
from server.memory.domain.trust import actor_for
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Labeler:
    """Who labels: the folded person, or the token's principal for automation."""

    key: str
    kind: LabelerKind
    user_id: str  # the folded person; '-' for automation
    actor: str  # the credential's principal, kind:subject from the token


def _person_of(auth: AuthInfo) -> str:
    """The person the credential labels for, unfolded; '' for none. A sign-in, a personal
    token and a delegation token read as their person (`person_behind`); an end-user
    token as its user, whom its issuer acts for; a token acting for someone as its
    subject; then the user the token reads as."""
    if runtime.single_user(auth):
        return auth.subject
    person = person_behind(auth) or principal_id(auth.subject, USER)
    if person:
        return person
    return auth.subject if auth.impersonated_by else auth.read_user_id or ""


async def labeler_of(auth: AuthInfo, org: str) -> Labeler:
    """Who labels, from the credential alone (never the body). A directory that ties the
    token to two accounts refuses the subject (403 `subject_refused`), and one that cannot
    be read refuses (503), as a knowledge report's reporter does: a label is never stored
    under a spelling that stops matching once it folds. The actor is `auth`'s principal,
    not the ambient token's, so the auth-off single user's answers and labels name the
    same actor on every route."""
    actor = actor_for(auth.subject, is_service_account=auth.is_service_account)
    person = _person_of(auth)
    if person:
        try:
            person = await folded_person(org, person)
        except PersonUnresolved as e:
            if e.tied:
                raise AuthInsufficientError(
                    "the directory ties the token to two accounts; a label needs one person",
                    reason="subject_refused",
                ) from e
            raise BackendUnavailableError("the directory could not be read; retry") from e
    if person:
        return Labeler(key=person, kind="person", user_id=person, actor=actor)
    return Labeler(key=actor, kind="automation", user_id="-", actor=actor)


async def asker_of(auth: AuthInfo, org: str) -> Labeler | None:
    """`labeler_of` for the answer path: None, logged with the error's class, when the
    directory cannot fold the asker, so the answer streams and is not recorded."""
    try:
        return await labeler_of(auth, org)
    except (AuthInsufficientError, BackendUnavailableError) as e:
        log.warning("answer asker not resolved: %s", type(e).__name__)
        return None


def _cited(value: Any) -> CitedItem:
    """One stored citation tuple, by position, as a `CitedItem`."""
    kind, namespace, key, version, chunk, verified, doc_id = (
        value.values() if isinstance(value, dict) else value
    )
    return CitedItem(
        kind, str(namespace), str(key), int(version), int(chunk), bool(verified), str(doc_id)
    )


def _record(org: str, row: dict[str, Any]) -> AnswerRecord:
    return AnswerRecord(
        org=org,
        home=str(row["namespace"]),
        run_id=str(row["run_id"]),
        answered_at=row["answered_at"],
        answer_sha256=str(row["answer_sha256"]),
        namespaces_read=tuple(str(n) for n in row["namespaces_read"]),
        citations=tuple(_cited(c) for c in row["citations"]),
        audience=str(row["audience"]),
        user_id=str(row["user_id"]),
        actor=str(row["actor"]),
        retention_days=int(row["retention_days"]),
    )


def _filed(record: AnswerRecord) -> AnswerRecord:
    """`record`, with the call's ledger row filed under the answer's home namespace."""
    request_work.note_row_namespace(record.org, record.home)
    return record


async def _in_audience(record: AnswerRecord, auth: AuthInfo, labeler: Labeler) -> bool | None:
    """Whether the caller is in the run's audience; None when the grant subjects it holds
    could not be read and its own names do not admit it."""
    if not record.audience:
        return False
    own = frozenset((f"{USER}{labeler.key}", f"{USER}{auth.subject}"))
    try:
        held = own | frozenset(await sharing.principals(auth, record.org))
    except Exception as e:  # noqa: BLE001 — an unread audience admits nobody, never fails open
        log.warning("answer audience not read: %s", type(e).__name__)
        return audience_admits(record.audience, own) or None
    return audience_admits(record.audience, held)


async def readable_answer(
    org: str, run_id: str, auth: AuthInfo, labeler: Labeler
) -> AnswerRecord | None:
    """The run's answer record when the caller may label it: they asked it (by the token's
    principal, or as the same person with any token), they are in its audience, or they
    read its home namespace and every namespace it read as a viewer now. None otherwise,
    and for a missing run, alike. The asker and audience paths need no role on the home
    namespace now: both facts come from the stored row, so a run id cannot be probed
    through them (docs/architecture/assistant.md, "Answer feedback"). A refusal that an
    unread audience or a gate that cannot verify the caller may have caused marks the
    request the server's (`authz.row_in_scope`)."""
    row = await feedback_store.answer_by_run(
        org, run_id, retention=settings.answer_feedback_retention_days
    )
    if row is None:
        return None
    record = _record(org, row)
    if labeler.actor == record.actor:
        return _filed(record)
    if labeler.kind == "person" and labeler.user_id == record.user_id:
        return _filed(record)
    admitted = await _in_audience(record, auth, labeler)
    if admitted:
        return _filed(record)
    for namespace in dict.fromkeys((record.home, *record.namespaces_read)):
        if not await authz.row_in_scope(org, namespace, Role.VIEWER):
            if admitted is None:
                fail_closed.note_answered_unverified()
            return None
    return _filed(record)


async def handle_assistant_feedback_submit(
    input: AssistantFeedbackSubmitInput,
) -> AssistantFeedbackSubmitOutput:
    """Label an assistant answer's run: correct, partly_correct, wrong, unsure, or
    retracted, replacing your earlier label. The note is checked before any read, so a
    refused note costs no query."""
    auth = runtime.caller(current_auth(), input.org)
    note = input.note.strip()
    if input.label == "retracted" and note:
        raise ValidationError("a retracted label takes no note", reason="note_on_retracted")
    limit = settings.answer_feedback_note_chars
    if len(note) > limit:
        raise ValidationError(
            f"the note is longer than answer_feedback_note_chars ({limit} characters)",
            reason="note_too_long",
            limit=limit,
        )
    # An older replica's erasure has no step for the table: no label until none serves.
    await machines.require_fleet(ch.get_client(), feedback_store.ANSWER_FEEDBACK_MIGRATION)
    labeler = await labeler_of(auth, input.org)
    record = await readable_answer(input.org, input.run_id, auth, labeler)
    if record is None:
        raise NotFoundError(f"answer run {input.run_id!r} was not found")
    row = feedback_store.label_row(
        record,
        labeler=labeler.key,
        labeler_kind=labeler.kind,
        label=input.label,
        note=note,
        fingerprint=answer_judge.fingerprint_in_force(),
        user_id=labeler.user_id,
        actor=labeler.actor,
        source_class=source_class_for(
            default="asserted" if labeler.kind == "person" else "derived"
        ),
    )
    await feedback_store.insert_rows([row])
    return AssistantFeedbackSubmitOutput(
        run_id=input.run_id,
        label=input.label,
        labeler_kind=labeler.kind,
        recorded_at=naive_utc_now(),
    )
