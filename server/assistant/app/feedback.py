"""`assistant.feedback.submit`: a person, or a token with no person behind it, labels an
assistant answer's run; `assistant.feedback.list`: an admin pages the labelled answers of
a namespace; `assistant.feedback.close`: an admin settles a label that waits as an answer
report (docs/architecture/assistant.md, "Answer feedback").

Who labels comes from the credential alone, never the body: the person it stands for,
folded onto one spelling, else the token's own principal as automation. A caller may label
a run it asked, a run whose audience holds it, or a run whose every namespace it reads; any
other run, a run of another org and a missing run all answer as missing. A labeler's newer
label replaces their earlier one, and the label keeps the answer's hash, the namespaces it
read and the online judge's fingerprint in force. A person's `wrong` files a review draft
on each item the answer cited that the person reads now (`reports.file_answer_drafts`), and
a person's `wrong`, `partly_correct` or `unsure` with a note waits for the home namespace's
admins as an answer report, which the worklist lists (`answer_reports_waiting`) until one
closes it.

The list names no namespace its caller does not read: the namespaces an answer read are a
count, a cited item shows only in a namespace the caller reads, and a note only to a caller
who reads every namespace the answer read. Only such a caller closes a report: a close
settles a note its caller must be able to read.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast, get_args

from server.assistant.api.models import (
    AnswerCitedItem,
    AnswerFeedbackItem,
    AnswerLabelItem,
    AssistantFeedbackCloseInput,
    AssistantFeedbackCloseOutput,
    AssistantFeedbackListInput,
    AssistantFeedbackListOutput,
    AssistantFeedbackSubmitInput,
    AssistantFeedbackSubmitOutput,
    EffectiveLabel,
)
from server.assistant.app import answer_judge, runtime
from server.assistant.domain.feedback import (
    EPOCH,
    LIST_WINDOW_DAYS,
    AnswerRecord,
    CitedItem,
    EffectiveKind,
    LabelerKind,
    LabelRow,
    audience_admits,
    draft_targets,
    effective_label,
    note_visible,
    opens_answer_report,
)
from server.assistant.store import feedback as feedback_store
from server.auth import authz, fail_closed, machines, sharing
from server.auth.context import current_auth, process_caller
from server.auth.jwt import AuthInfo
from server.auth.own_namespace import person_behind
from server.core import ch, request_work
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    NotFoundError,
    ValidationError,
)
from server.core.principals import USER, principal_id
from server.identity.app.request_scope import request_narrowed
from server.knowledge.app import reports
from server.knowledge.app.people import PersonUnresolved, folded_person
from server.memory.domain.provenance import source_class_for
from server.memory.domain.trust import actor_for
from server.memory.domain.worklist import ANSWER_REPORT, Caller, Entry
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

# The classes a label counts in; a row of any other is no run's label.
_RANKED: frozenset[str] = frozenset(get_args(EffectiveKind))
# A close by an admin who does not read every namespace the answer read: it names none.
CLOSE_NOTE_UNREADABLE = (
    "only an admin who reads every namespace this answer read can close its report"
)


@dataclass(frozen=True, slots=True)
class Labeler:
    """Who labels: the folded person, or the token's principal for automation."""

    key: str
    kind: LabelerKind
    user_id: str  # the folded person; '-' for automation
    actor: str  # the credential's principal, kind:subject as `writer_actor` gives it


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
    token to two accounts refuses (403), and one that cannot be read refuses (503), as a
    knowledge report's reporter does: a label is never stored under a spelling that stops
    matching once it folds. The actor is `auth`'s principal as `writer_actor` gives it, a
    delegation token's a process (`process_caller`), so no check takes a bot for the person
    it labels for. It is read from `auth`, not the ambient token, so the auth-off single
    user's answers and labels name the same actor on every route."""
    actor = actor_for(auth.subject, is_service_account=process_caller(auth))
    person = _person_of(auth)
    if person:
        try:
            person = await folded_person(org, person)
        except PersonUnresolved as e:
            if e.tied:
                raise AuthInsufficientError(
                    "the directory ties the token to two accounts; a label needs one person"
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
    drafts = 0
    if labeler.kind == "person" and input.label == "wrong":
        drafts = await reports.file_answer_drafts(
            input.org, input.run_id, draft_targets(record.citations), labeler=labeler.key
        )
    return AssistantFeedbackSubmitOutput(
        run_id=input.run_id,
        label=input.label,
        labeler_kind=labeler.kind,
        recorded_at=naive_utc_now(),
        drafts_opened=drafts,
        answer_report=opens_answer_report(
            labeler_kind=labeler.kind, label=input.label, has_note=bool(note), closed=False
        ),
    )


async def handle_assistant_feedback_close(
    input: AssistantFeedbackCloseInput,
) -> AssistantFeedbackCloseOutput:
    """Close the labeler's label on the run when it waits as an answer report. A caller
    who does not administer the answer's home namespace, a run of another org and a
    missing label are answered alike, as missing. An admin of it who does not read every
    namespace the answer read, as the label's note asks, is refused 403 `note_unreadable`
    before the label's state is told, naming no namespace: the list already shows that
    admin the run, with its note withheld."""
    await machines.require_fleet(ch.get_client(), feedback_store.ANSWER_FEEDBACK_MIGRATION)
    row = await feedback_store.label_of(
        input.org,
        input.run_id,
        input.labeler,
        retention=settings.answer_feedback_retention_days,
    )
    if row is None or not await authz.row_in_scope(
        input.org, str(row["namespace"]), Role.ADMIN, files_row=True
    ):
        raise NotFoundError(f"answer run {input.run_id!r} has no such label")
    # A run's labels copy the answer's namespaces read.
    read = [str(n) for n in row["namespaces_read"]]
    reach = await _reach_of(input.org, read)
    if not note_visible(admin_of_home=True, reach=reach, namespaces_read=read):
        raise AuthInsufficientError(CLOSE_NOTE_UNREADABLE, reason="note_unreadable")
    if not opens_answer_report(
        labeler_kind=str(row["labeler_kind"]),
        label=str(row["label"]),
        has_note=bool(row["note"]),
        closed=row["closed_at"] > EPOCH,
    ):
        return AssistantFeedbackCloseOutput(closed=False)
    await feedback_store.insert_rows([feedback_store.closed_row(row)])
    return AssistantFeedbackCloseOutput(closed=True)


async def answer_reports_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's labels that wait as answer reports: the whole count, and at most
    `limit` of them, the oldest first. The kind's listing role already asked the caller
    for admin, and every such caller is answered the same. An entry names the run and the
    labeler, the settling op's arguments, and the label; never the note."""
    retention = settings.answer_feedback_retention_days
    total = await feedback_store.count_open_answer_reports(org, namespace, retention=retention)
    if limit == 0:
        return total, False, []
    rows = await feedback_store.open_answer_reports(
        org, namespace, limit=limit, retention=retention
    )
    entries = [
        Entry(
            kind=ANSWER_REPORT,
            target_kind="answer",
            target_key=str(r["run_id"]),
            agent="-",
            # The labeler, which the settling op takes with the run.
            ref=str(r["labeler"]),
            revision=None,
            state="open",
            label=str(r["label"]),
            waiting_since=r["ts"],
        )
        for r in rows
    ]
    # The count reads every open report, so it is exact.
    return total, False, entries


async def handle_assistant_feedback_list(
    input: AssistantFeedbackListInput,
) -> AssistantFeedbackListOutput:
    """One page of the namespace's labelled answers, newest first. The gate required admin
    on the namespace, the home of every row listed; each note and cited item is then
    decided by what the caller reads now."""
    until = to_naive_utc(input.until) if input.until else naive_utc_now()
    retention = settings.answer_feedback_retention_days
    # One run is a key read, so it looks over the whole retention: a link to an answer
    # older than the default window still finds it. So do the waiting reports, which the
    # worklist counts over the retention.
    wide = input.run_id or input.open_only
    window = timedelta(days=retention if wide else LIST_WINDOW_DAYS)
    since = to_naive_utc(input.since) if input.since else until - window
    if since >= until:
        raise ValidationError("since must be before until", reason="window_empty")
    scope = ("assistant.feedback.list", input.org, input.namespace)
    after = decode_bound_cursor(input.cursor, scope) if input.cursor else None
    read = await feedback_store.page_runs(
        input.org,
        input.namespace,
        since=since,
        until=until,
        labels=input.labels,
        labeler_kind=input.labeler_kind or "",
        run_id=input.run_id,
        after=after,
        limit=input.limit + 1,
        retention=retention,
        open_only=input.open_only,
    )
    page = read[: input.limit]
    if not page:
        return AssistantFeedbackListOutput()
    rows = await feedback_store.rows_of_runs(
        input.org,
        input.namespace,
        [str(p["run_id"]) for p in page],
        oldest=page[-1]["answered_at"],
        newest=page[0]["answered_at"],
        include_notes=input.include_notes,
        retention=retention,
    )
    by_run: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_run.setdefault(str(row["run_id"]), []).append(row)
    names = {c.namespace for row in rows for c in map(_cited, row["citations"])}
    if input.include_notes:
        names.update(str(n) for row in rows for n in row["namespaces_read"])
    reach = await _reach_of(input.org, names)
    narrowed = request_narrowed()
    items: list[AnswerFeedbackItem] = []
    for p in page:
        run_id = str(p["run_id"])
        item = _item(
            run_id,
            p["answered_at"],
            by_run.get(run_id, []),
            reach,
            include_notes=input.include_notes,
            narrowed=narrowed,
        )
        if item is not None:
            items.append(item)
    if None in reach.values():
        degradations.partial("grant_gate", "reach_withheld", "reach_unverified")
    next_cursor = ""
    if len(read) > input.limit:
        next_cursor = encode_bound_cursor(scope, page[-1]["answered_at"], str(page[-1]["run_id"]))
    return AssistantFeedbackListOutput(items=items, next_cursor=next_cursor)


async def _reach_of(org: str, names: Iterable[str]) -> dict[str, bool | None]:
    """Whether the caller reads each of `names` as a viewer now, by the request's gate,
    which applies its bound audience: None where the check could not be verified. One
    cached check per distinct name."""
    return {n: await authz.row_reach(org, n, Role.VIEWER) for n in set(names)}


def _label(row: Mapping[str, Any]) -> LabelRow | None:
    """A label or judge row as a `LabelRow`; None for the answer row and for a row of no
    class a label counts in."""
    if row["kind"] not in ("label", "judge"):
        return None
    labeler_kind = "judge" if row["kind"] == "judge" else str(row["labeler_kind"])
    if labeler_kind not in _RANKED:
        return None
    return LabelRow(
        kind=row["kind"],
        labeler=str(row["labeler"]),
        labeler_kind=cast(EffectiveKind, labeler_kind),
        label=str(row["label"]),
        note=str(row.get("note") or ""),
        closed=row["closed_at"] > EPOCH,
        version=int(row["version"]),
        recorded_at=row["ts"],
        fingerprint=str(row["fingerprint"]),
    )


def _cited(value: Any) -> CitedItem:
    """One stored citation tuple, by position, as a `CitedItem`."""
    kind, namespace, key, version, chunk, verified, doc_id = (
        value.values() if isinstance(value, dict) else value
    )
    return CitedItem(
        kind, str(namespace), str(key), int(version), int(chunk), bool(verified), str(doc_id)
    )


def _cited_items(
    citations: Sequence[CitedItem], reach: Mapping[str, bool | None], *, narrowed: bool
) -> tuple[list[AnswerCitedItem], int]:
    """The answer's cited items the caller may see, one per item version in citation
    order, and how many others it cited: an item shows only in a namespace the caller
    reads (`reach` True), and only to a token that reads the whole namespace."""
    shown: list[AnswerCitedItem] = []
    hidden = 0
    for kind, namespace, key, version in dict.fromkeys(
        (c.kind, c.namespace, c.item_key, c.version) for c in citations
    ):
        if narrowed or reach.get(namespace) is not True:
            hidden += 1
        else:
            shown.append(AnswerCitedItem(kind=kind, namespace=namespace, key=key, version=version))
    return shown, hidden


def _item(
    run_id: str,
    answered_at: datetime,
    rows: Sequence[Mapping[str, Any]],
    reach: Mapping[str, bool | None],
    *,
    include_notes: bool,
    narrowed: bool,
) -> AnswerFeedbackItem | None:
    """One run of the page from its rows; None when no label of it counts any more (a
    retraction landed between the two reads). The answer row gives the namespaces read and
    the citations; with it gone (its asker erased), the newest label gives the namespaces
    read and no item is cited."""
    labelled = sorted(
        ((row, label) for row in rows if (label := _label(row)) is not None),
        key=lambda pair: (pair[1].recorded_at, pair[1].version),
        reverse=True,
    )
    effective = effective_label([label for _, label in labelled])
    if effective is None:
        return None
    answer = next((r for r in rows if r["kind"] == "answer"), None)
    read = [str(n) for n in (answer or labelled[0][0])["namespaces_read"]]
    cited, hidden = _cited_items(
        [_cited(c) for c in answer["citations"]] if answer else [], reach, narrowed=narrowed
    )
    shows = include_notes and note_visible(admin_of_home=True, reach=reach, namespaces_read=read)
    return AnswerFeedbackItem(
        run_id=run_id,
        answered_at=answered_at,
        effective=EffectiveLabel(label=effective.label, labeler_kind=effective.labeler_kind),
        labels=[
            AnswerLabelItem(
                label=label.label,
                labeler=label.labeler,
                labeler_kind=label.labeler_kind,
                recorded_at=label.recorded_at,
                fingerprint=label.fingerprint,
                note=label.note if shows else "",
                # Only a list that asked for notes says one is withheld.
                note_withheld=include_notes and not shows and bool(row["has_note"]),
                closed=label.closed,
                waiting=opens_answer_report(
                    labeler_kind=label.labeler_kind,
                    label=label.label,
                    has_note=bool(row["has_note"]),
                    closed=label.closed,
                ),
            )
            for row, label in labelled
        ],
        cited_items=cited,
        cited_hidden=hidden,
        namespaces_read_count=len(read),
    )
