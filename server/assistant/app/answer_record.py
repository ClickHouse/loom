"""The record a finished assistant answer leaves, so its run can take a label: its text's
hash, the namespaces it read, the memories and documents it cited that its reads verified
and it delivered, its audience and its asker (docs/architecture/assistant.md, "Answer
feedback"). No text of the question or the answer is stored. A recorded answer also
credits the items it quoted against its run (`credit_quotes`)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Final

from server.assistant.app import evidence
from server.assistant.domain.feedback import CitedItem, FinishedAnswer, answer_digest
from server.assistant.store import feedback as feedback_store
from server.core import instances
from server.core.principals import USER
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover_read_records
from server.knowledge.app import citation_credits
from server.knowledge.domain.citation_credits import CreditItem
from server.memory.domain.trust import actor_subject
from server.settings import settings

if TYPE_CHECKING:
    from server.assistant.app.feedback import Labeler
    from server.assistant.app.runtime import Answer, Ticket

# The unfinished erasures one fence reads; a full page counts as one that may have passed.
_LEDGER_ROWS: Final = 100  # not a setting: bounds one read


def finished_answer(ticket: Ticket, answer: Answer) -> FinishedAnswer:
    """What `answer`, run under `ticket`, leaves to record: its set's namespaces, home
    first, its audience, and the citations its final text's check verified that it still
    carries (`answer.citations`), read from the items that verified them
    (`evidence.cited_items`), so it is built after that check and the outbound screen: a
    withheld answer carries none, and a citation the screen left out or masked is not
    recorded. A delivered citation is known by its whole marker, so one whose quote alone
    the screen masked is left out too. Matching by source instead would record a citation
    the screen dropped for its namespace or link, since two citations of one source can
    differ in those."""
    text = "".join(answer.text)
    checked = answer.state.checked if answer.state else None
    delivered = {c.text for c in answer.citations}
    return FinishedAnswer(
        org=ticket.org,
        home=ticket.namespace,
        run_id=answer.run_id,
        answer_sha256=answer_digest(text),
        namespaces_read=ticket.members,
        citations=evidence.cited_items(checked, home=ticket.namespace, delivered=delivered)
        if checked is not None
        else (),
        audience=ticket.answer_set.audience,
    )


def people_named(*, user_id: str, actor: str, labeler: str = "", audience: str = "") -> set[str]:
    """Who a user erasure deletes a feedback row for (`predicates.FEEDBACK_PERSON`): its
    user, its labeler and its writer, each principal by its subject, and a `user:`
    audience."""
    named = {user_id, actor_subject(labeler), actor_subject(actor)}
    if audience.startswith(USER):
        named.add(audience.removeprefix(USER))
    return {p.lower() for p in named if p and p != "-"}


async def erasure_may_have_passed(
    org: str, namespaces: Iterable[str], people: Iterable[str], since_s: int
) -> bool:
    """Whether an erasure that deletes a feedback row of `namespaces` or of `people` had not
    finished at `since_s` (wall-clock seconds), or finished since
    (`ledger_reads.unfinished_since`): its step for the table may already have passed, so a
    row written now would keep what it erased. Any scope but a user's counts when it may
    cover one of `namespaces` (`may_cover_read_records`), a person erasure among them, whose
    `speaker.receipts` deletes the rows that name its person by an address that is no Loom
    account of an answer asked in or reading its namespaces or any mirror they have had.
    Such an erasure counts for a namespace of its scope or a mirror it includes, and for
    any mirror's name, since the scope alone cannot tell whose mirror a name is. A
    user's counts only when it names a spelling of one of `people`
    (`ledger_reads.names_a_person`). One ledger read for every namespace, a full page of
    which counts as one. An abandoned saga is left out, since it would stay unfinished for
    good. Resumed, its census counts what was written meanwhile that it deletes: a row of
    its namespace, and a row of its user or person stamped up to the second it was recorded,
    such as a close's copy, which keeps the label's `ts`. An answer row is stamped when
    written, after the erasure was recorded, so it is no residue of a user's or a person's.
    Raises when the ledger or the directory cannot be read, and the caller writes nothing."""
    rows = await ledger_reads.unfinished_since(
        org, since_s, ledger_reads.LEDGER_CLOCK_MARGIN_S, limit=_LEDGER_ROWS, skip_abandoned=True
    )
    if len(rows) >= _LEDGER_ROWS:
        return True
    names = set(namespaces)
    users: set[str] = set()
    for row in rows:
        scope, value = str(row["scope_type"]), str(row["scope_value"])
        if scope == "user_id":
            users.add(value.lower())
        elif any(may_cover_read_records(scope, value, namespace) for namespace in names):
            return True
    return await ledger_reads.names_a_person(org, users, people)


async def record_answer(
    answer: FinishedAnswer, *, asker: Labeler, answered_at: datetime, asked_s: int
) -> bool:
    """Write the answer row; False, writing nothing, while a live replica lacks the
    table's migration, read from the heartbeat rows in memory, or while an erasure of a
    namespace the answer read, a person erasure of one included, or of a person the row
    names may have passed the answer (`erasure_may_have_passed`): the answer is still
    returned, without a record its run could be labelled by. Raises on a failed insert or
    an unread erasure ledger or directory, and ValueError, with nothing written, on a
    citation outside the namespaces the answer read."""
    if not instances.every_live_replica_at(feedback_store.ANSWER_FEEDBACK_MIGRATION):
        return False
    row = feedback_store.answer_row(
        answer,
        user_id=asker.user_id,
        actor=asker.actor,
        answered_at=answered_at,
        retention_days=settings.answer_feedback_retention_days,
    )
    people = people_named(user_id=asker.user_id, actor=asker.actor, audience=answer.audience)
    if await erasure_may_have_passed(answer.org, answer.namespaces_read, people, asked_s):
        return False
    await feedback_store.insert_rows([row])
    return True


def credit_item(cited: CitedItem) -> CreditItem:
    """The credit an answer's citation gives its item: where it is, the version cited and
    the chunk."""
    return CreditItem(
        cited.kind, cited.namespace, cited.item_key, cited.version, chunk_idx=cited.chunk_idx
    )


def credit_quotes(answer: FinishedAnswer, *, asker: Labeler) -> int:
    """Credit each item `answer` cited with a quote its reads verified against its run,
    under the asker when the credential stands for a person. The credits queued; never
    raises."""
    return citation_credits.record(
        "quote_verified",
        (credit_item(c) for c in answer.citations if c.quoted),
        org=answer.org,
        run_id=answer.run_id,
        bound_user=asker.user_id if asker.kind == "person" else "",
    )
