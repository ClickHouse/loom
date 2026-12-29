"""`assistant.feedback.submit`: a person, or a token with no person behind it, labels an
assistant answer's run; `assistant.feedback.list`: an admin pages the labelled answers of
a namespace; `assistant.feedback.close`: an admin settles a label that waits as an answer
report (docs/architecture/assistant.md, "Answer feedback").

Who labels comes from the credential alone, never the body: the person it stands for,
folded onto one spelling, else the token's own principal as automation. A caller may label
a run it asked, a run whose audience holds it, or a run whose every namespace it reads; any
other run, a run of another org and a missing run all answer as missing. The call is filed
under the answer's home namespace, and judged by its history rules, only when the caller
reads that namespace now; a caller admitted otherwise whose check there cannot be verified
is refused 503. A labeler's newer label replaces their earlier one, and the label
keeps the answer's hash, the namespaces it read and the online judge's fingerprint in force.
A person's `correct` or `partly_correct` credits the items the answer cited that the person
reads now against the answer's run (`label_credits`); a later label of theirs never takes a
credit back. A person's `wrong` files a review draft on each item the answer cited that the
person reads now (`reports.file_answer_drafts`), and a person's `wrong`, `partly_correct` or
`unsure` with a note waits for the home namespace's admins as an answer report, which the
worklist lists (`answer_reports_waiting`) until one closes it.

The list names no namespace its caller does not read: the namespaces an answer read are a
count, a cited item shows only in a namespace the caller reads, and a note only to a caller
who reads every namespace the answer read. The run's record of its reads takes each
namespace the page serves from: the listed one, each shown item's and, for a shown note,
every namespace its answer read, whose content the note can repeat. Only a caller who reads
every namespace the answer read closes a report: a close settles a note its caller must be
able to read.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final, get_args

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
from server.assistant.app import answer_judge, answer_record, runtime
from server.assistant.domain.feedback import (
    CREDITING_LABELS,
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
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.auth.own_namespace import person_behind
from server.core import ch, request_work
from server.core.background import bounded_gather
from server.core.cursors import decode_bound_cursor, encode_bound_cursor
from server.core.datetimes import naive_utc_now, to_naive_utc
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    ErasureRunningError,
    NotFoundError,
    ValidationError,
)
from server.core.principals import USER, actor_in, is_platform, principal_id, subject_in
from server.identity.app.policy_gate import gate_row
from server.knowledge.app import citation_credits, reports
from server.knowledge.app.people import PersonUnresolved, folded_person
from server.knowledge.domain.citation_credits import CreditItem
from server.memory.domain.provenance import source_class_for
from server.memory.domain.worklist import ANSWER_REPORT, Caller, Entry
from server.observability import degradations, metrics
from server.observability.budget_shape import note_budget_shape
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

# The labeler kinds a label row counts as; a judge row counts as the judge's.
_LABELER_KINDS: frozenset[str] = frozenset(get_args(LabelerKind))
# A run's answer row as the list reads it, and its citations.
type _Answer = tuple[Mapping[str, Any], list[CitedItem]]
# A close by an admin who does not read every namespace the answer read: it names none.
CLOSE_NOTE_UNREADABLE: Final = (
    "only an admin who reads every namespace this answer read can close its report"
)
# A crediting label reads each cited namespace's reach and items.
_CREDIT_READS_AT_ONCE: Final = 8  # not a setting: one call's fan-out
# The budget shape of a submit that files review drafts (`OP_SHAPE_BUDGETS_P99_MS`).
DRAFTS_SHAPE: Final = "drafts"


@dataclass(frozen=True, slots=True)
class Labeler:
    """Who labels: the folded person, or the token's principal for automation."""

    key: str
    kind: LabelerKind
    user_id: str  # the folded person; '-' for automation
    actor: str  # the credential's principal, kind:subject as `writer_actor` gives it


def _person_of(auth: AuthInfo, org: str) -> str:
    """The person the credential labels for, unfolded; '' for none. A sign-in, a personal
    token and a delegation token read as their person (`person_behind`); an end-user
    token as its user, whom its issuer acts for; a token acting for someone as its
    subject; then the user the token reads as."""
    if runtime.single_user(auth):
        return auth.subject
    person = person_behind(auth, org) or principal_id(auth.subject, USER)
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
    actor = actor_in(auth, org)
    if is_platform(actor):
        # An operator of the deployment in another org labels as its own spelling there,
        # never as the member of the org who shares its name (`principals.subject_in`).
        return Labeler(key=actor, kind="person", user_id=actor, actor=actor)
    person = _person_of(auth, org)
    if person:
        try:
            person = await folded_person(org, person)
        except PersonUnresolved as e:
            raise e.refusal("a label") from e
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


async def _in_audience(record: AnswerRecord, auth: AuthInfo, labeler: Labeler) -> bool | None:
    """Whether the caller is in the run's audience; None when the grant subjects it holds
    could not be read and its own names do not admit it."""
    if not record.audience:
        return False
    own = frozenset((f"{USER}{labeler.key}", f"{USER}{subject_in(auth, record.org)}"))
    try:
        held = own | frozenset(await sharing.principals(auth, record.org))
    except Exception as e:  # noqa: BLE001 — unread grant subjects admit only the caller's own names
        log.warning("answer audience not read: %s", type(e).__name__)
        return audience_admits(record.audience, own) or None
    return audience_admits(record.audience, held)


async def _row_admits(record: AnswerRecord, auth: AuthInfo, labeler: Labeler) -> bool | None:
    """Whether the stored answer row admits the caller with no role check: they asked the
    run (by the token's principal, or as the same person with any token), or its audience
    holds them. None when the audience could not be read and nothing else admits them."""
    if labeler.actor == record.actor:
        return True
    if labeler.kind == "person" and labeler.user_id == record.user_id:
        return True
    return await _in_audience(record, auth, labeler)


def _missing(admitted: bool | None) -> AnswerRecord | None:
    """None, the answer for a run the caller may not label. A refusal an unread audience
    may have caused marks the request the server's."""
    if admitted is None:
        fail_closed.note_answered_unverified()
    return None


async def readable_answer(
    org: str, run_id: str, auth: AuthInfo, labeler: Labeler
) -> AnswerRecord | None:
    """The run's answer record when the caller may label it: they asked it, they are in its
    audience (`_row_admits`), or they read its home namespace and every namespace it read
    as a viewer now. None otherwise, and for a missing run, alike. The asker and audience
    paths need no role on the home namespace now: both facts come from the stored row, so
    a run id cannot be probed through them (docs/architecture/assistant.md, "Answer
    feedback"). A refusal that an unread audience or a gate that cannot verify the caller
    may have caused marks the request the server's (`authz.row_in_scope`).

    The home namespace is checked last, once the caller is admitted or every other
    namespace read admitted them: a pass files the call's ledger row there, whose history
    rules then judge it (`gate_row`). An asker or audience member it refuses still labels,
    and the call is filed under no namespace; one it could not verify is refused 503, as a
    label filed under none would skip the rules that may deny it there."""
    row = await feedback_store.answer_by_run(
        org, run_id, retention=settings.answer_feedback_retention_days
    )
    if row is None:
        return None
    record = _record(org, row)
    admitted = await _row_admits(record, auth, labeler)
    if not admitted:
        for namespace in dict.fromkeys(n for n in record.namespaces_read if n != record.home):
            if not await authz.row_in_scope(org, namespace, Role.VIEWER):
                return _missing(admitted)
    reads_home, unverified = await fail_closed.noting_unverified(
        authz.row_in_scope(org, record.home, Role.VIEWER, files_row=True)
    )
    if reads_home:
        return record
    if not admitted:
        return _missing(admitted)
    if unverified:
        raise BackendUnavailableError(
            "the grants of the answer's namespace could not be read; retry"
        )
    return record


async def label_credits(org: str, record: AnswerRecord) -> list[CreditItem]:
    """The items a person's `correct` or `partly_correct` on `record` credits: each cited
    item of a known version, in a namespace the answer read that the labeler reads as a
    viewer now, that a read now still finds. The asker and an audience member label
    without reading every namespace the answer read, and a label can come long after the
    answer, so a stored citation is never credited as it stands. The namespaces are read
    at once, eight at a time; the items come grouped by namespace, in the citations'
    order."""
    read = frozenset(record.namespaces_read)
    by_namespace: dict[str, list[CreditItem]] = {}
    for c in record.citations:
        if c.version > 0 and c.namespace in read:
            by_namespace.setdefault(c.namespace, []).append(answer_record.credit_item(c))
    found = await bounded_gather(
        _CREDIT_READS_AT_ONCE,
        (_namespace_credits(org, namespace, cited) for namespace, cited in by_namespace.items()),
    )
    return [i for items in found for i in items]


async def _namespace_credits(org: str, namespace: str, cited: list[CreditItem]) -> list[CreditItem]:
    """The items of `cited`, all in `namespace`, that a label credits: those a read now
    finds, when the labeler reads the namespace as a viewer now. A refusal, and one that
    could not be verified, credits nothing there (fail closed). It does not decide the
    label, so it does not mark the request unverified."""
    if not await authz.row_in_scope(org, namespace, Role.VIEWER, hides_answer=False):
        return []
    found = await citation_credits.live_items(org, namespace, cited)
    return [i for i in cited if (i.kind, i.item_key) in found]


async def _credit_label(org: str, record: AnswerRecord, labeler: Labeler) -> None:
    """Credit what a person's label stands behind against the answer's run, under the
    person. Never fails the label, which is stored already, nor marks its request: the
    label's own checks ran before, and a read beneath the credit's (the label scope a
    document read takes, a memory row read) that could not verify a grant or read in
    full credits less without deciding the label. So the unverified mark is put back as
    the label's checks left it, and the reads' `degraded` notes stay in a list of their
    own, which no response shows."""
    bag = request_work.current()
    unverified = bag is not None and bag.answered_unverified
    try:
        with degradations.scoped():
            items = await label_credits(org, record)
    except Exception as e:  # noqa: BLE001 — a credit must not fail the label
        citation_credits.record_failure("person_label", e)
        return
    finally:
        if bag is not None:
            bag.answered_unverified = unverified
    citation_credits.record(
        "person_label", items, org=org, run_id=record.run_id, bound_user=labeler.user_id
    )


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
    await gate_row("assistant.feedback.submit")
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
    metrics.record_answer_feedback(label=input.label, labeler_kind=labeler.kind)
    drafts = 0
    # A person's wrong with items to file drafts on pays their checks and reads, so it is
    # held to the drafts shape's budget, even when every item is skipped.
    if (
        labeler.kind == "person"
        and input.label == "wrong"
        and (targets := draft_targets(record.citations))
    ):
        note_budget_shape(DRAFTS_SHAPE)
        drafts = await reports.file_answer_drafts(
            input.org, input.run_id, targets, labeler=labeler.key
        )
    if labeler.kind == "person" and input.label in CREDITING_LABELS:
        await _credit_label(input.org, record, labeler)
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
    admin the run, with its note withheld. One whose reach of such a namespace could not
    be verified is refused 503 with a retry. The admin check files the call under the home
    namespace, whose history rules then judge it (`gate_row`). An erasure that deletes the
    label and reached it since the close began refuses the close (409 `ERASURE_RUNNING`),
    as does a full page of unfinished erasures in the org; an erasure ledger or directory
    that cannot be read fails it with the read's error."""
    await machines.require_fleet(ch.get_client(), feedback_store.ANSWER_FEEDBACK_MIGRATION)
    # Before the label is read: an erasure from here on may delete what the copy repeats.
    started_s = int(time.time())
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
    await gate_row("assistant.feedback.close")
    # A run's labels copy the answer's namespaces read.
    read = [str(n) for n in row["namespaces_read"]]
    reach = await _reach_of(input.org, read)
    readable = {n for n, reads in reach.items() if reads}
    if not note_visible(readable=readable, namespaces_read=read):
        if False in reach.values():
            raise AuthInsufficientError(CLOSE_NOTE_UNREADABLE, reason="note_unreadable")
        # No namespace refused the caller: a grant that could not be read withholds the
        # note, and a retry may find it readable.
        raise BackendUnavailableError(
            "the grants of a namespace the answer read could not be read; retry"
        )
    if not opens_answer_report(
        labeler_kind=str(row["labeler_kind"]),
        label=str(row["label"]),
        has_note=bool(row["note"]),
        closed=row["closed_at"] > EPOCH,
    ):
        return AssistantFeedbackCloseOutput(closed=False)
    # The copy keeps the label's note and its `ts`, which a user erasure's census counts.
    # An erasure of the labeler, of the home namespace or of a namespace the answer read
    # deletes the label, and so does a person erasure of one of those namespaces when the
    # label names its person by an address that is no Loom account: one recorded before this
    # check that was unfinished when the label was read, or finished since, refuses the
    # copy. The check and the insert share no fence with the eraser, so one recorded in
    # between can leave the copy behind; its residue census counts the copy and re-opens
    # the step that deletes it.
    people = answer_record.people_named(
        user_id=str(row["user_id"]), actor=str(row["actor"]), labeler=str(row["labeler"])
    )
    home = str(row["namespace"])
    if await answer_record.erasure_may_have_passed(input.org, (home, *read), people, started_s):
        raise ErasureRunningError("an erasure reaching this label is running; retry after it")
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
    runs = await feedback_store.page_runs(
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
    page = runs[: input.limit]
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
    # Each run's answer row, the one row that stores citations, with its citations read.
    answers: dict[str, _Answer] = {}
    for row in rows:
        run_id = str(row["run_id"])
        by_run.setdefault(run_id, []).append(row)
        if row["kind"] == "answer":
            answers[run_id] = (row, [_cited(c) for c in row["citations"]])
    names = {c.namespace for _, cited in answers.values() for c in cited}
    if input.include_notes:
        names.update(str(n) for row in rows for n in row["namespaces_read"])
    readable = set(
        await authz.readable_among(input.org, names, unverified="answer_reach_unverified")
    )
    items: list[AnswerFeedbackItem] = []
    for p in page:
        run_id = str(p["run_id"])
        item = _item(p, by_run.get(run_id, []), answers.get(run_id), readable, input)
        if item is not None:
            items.append(item)
    next_cursor = ""
    if len(runs) > input.limit:
        next_cursor = encode_bound_cursor(scope, page[-1]["answered_at"], str(page[-1]["run_id"]))
    return AssistantFeedbackListOutput(items=items, next_cursor=next_cursor)


async def _reach_of(org: str, names: Iterable[str]) -> dict[str, bool | None]:
    """Whether the caller reads each of `names` as a viewer now, by the request's gate:
    None where the check could not be verified, which a close answers apart from a
    refusal. One cached check per distinct name, all at once."""
    distinct = sorted(set(names))
    verdicts = await asyncio.gather(*(authz.row_reach(org, n, Role.VIEWER) for n in distinct))
    return dict(zip(distinct, verdicts, strict=True))


def _label(row: Mapping[str, Any]) -> LabelRow | None:
    """A label or judge row as a `LabelRow`, classed by its kind as the page's statement
    classes it: a judge row is the judge's, and a label row counts only as a person's or
    automation's. None for the answer row and for a label row of any other labeler kind."""
    if row["kind"] == "judge":
        labeler_kind: EffectiveKind = "judge"
    elif row["kind"] == "label" and row["labeler_kind"] in _LABELER_KINDS:
        labeler_kind = row["labeler_kind"]
    else:
        return None
    return LabelRow(
        labeler=str(row["labeler"]),
        labeler_kind=labeler_kind,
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
    citations: Sequence[CitedItem], readable: Collection[str]
) -> tuple[list[AnswerCitedItem], int]:
    """The answer's cited items the caller may see, one per item version in citation
    order, and how many others it cited: an item shows only in a namespace the caller
    reads (`readable`), and is noted as served from it. A token that reads below the
    whole namespace, or one bound to an audience, never gets here: the gate refuses it
    (`gates.read_scope`)."""
    shown: list[AnswerCitedItem] = []
    hidden = 0
    for kind, namespace, key, version in dict.fromkeys(
        (c.kind, c.namespace, c.item_key, c.version) for c in citations
    ):
        if namespace not in readable:
            hidden += 1
        else:
            request_work.note_served(namespace)
            shown.append(AnswerCitedItem(kind=kind, namespace=namespace, key=key, version=version))
    return shown, hidden


def _item(
    page_row: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    answer: _Answer | None,
    readable: Collection[str],
    input: AssistantFeedbackListInput,
) -> AnswerFeedbackItem | None:
    """One run of the page from its page row, its rows and its `answer`; None when the
    label it counts no longer passes the call's `labels` and `labeler_kind` (either unset
    keeps any), or none counts: a label or a retraction landed between the two reads. The
    answer row gives the namespaces read and the citations; with it gone (its asker
    erased), the newest label gives the namespaces and no item is cited. A note shown is
    noted as served from every namespace the answer read."""
    labelled = sorted(
        ((row, label) for row in rows if (label := _label(row)) is not None),
        key=lambda pair: (pair[1].recorded_at, pair[1].version),
        reverse=True,
    )
    effective = effective_label([label for _, label in labelled])
    if (
        effective is None
        or (input.labels and effective.label not in input.labels)
        or input.labeler_kind not in (None, effective.labeler_kind)
    ):
        return None
    answer_row, citations = answer or (labelled[0][0], [])
    read = [str(n) for n in answer_row["namespaces_read"]]
    cited, hidden = _cited_items(citations, readable)
    shows = input.include_notes and note_visible(readable=readable, namespaces_read=read)
    if shows and any(label.note for _, label in labelled):
        for namespace in read:
            request_work.note_served(namespace)
    return AnswerFeedbackItem(
        run_id=str(page_row["run_id"]),
        answered_at=page_row["answered_at"],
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
                note_withheld=input.include_notes and not shows and bool(row["has_note"]),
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
