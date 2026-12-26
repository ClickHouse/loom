"""The record a finished assistant answer leaves, so its run can take a label: its text's
hash, the namespaces it read, the memories and documents it cited that its reads verified,
its audience and its asker (docs/architecture/assistant.md, "Answer feedback"). No text of
the question or the answer is stored."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from server.assistant.app import evidence
from server.assistant.domain.feedback import FinishedAnswer, answer_digest
from server.assistant.store import feedback as feedback_store
from server.core import instances
from server.settings import settings

if TYPE_CHECKING:
    from server.assistant.app.feedback import Labeler
    from server.assistant.app.runtime import Answer, Ticket


def finished_answer(ticket: Ticket, answer: Answer) -> FinishedAnswer:
    """What `answer`, run under `ticket`, leaves to record: its set's namespaces, home
    first, its audience, and the items its text cites that its check verified
    (`answer.citations`, against the receipts of that check), so it is built after them."""
    text = "".join(answer.text)
    checked = answer.state.checked if answer.state else None
    receipts = checked.receipts if checked else ()
    verified = {c.text for c in answer.citations if c.verified}
    return FinishedAnswer(
        org=ticket.org,
        home=ticket.namespace,
        run_id=answer.run_id,
        answer_sha256=answer_digest(text),
        namespaces_read=ticket.members,
        citations=evidence.cited_items(text, receipts, home=ticket.namespace, verified=verified),
        audience=ticket.answer_set.audience,
    )


async def record_answer(answer: FinishedAnswer, *, asker: Labeler, answered_at: datetime) -> bool:
    """Write the answer row; False, writing nothing, while a live replica lacks the
    table's migration, read from the heartbeat rows in memory, so an answer costs no extra
    query. Raises on a failed insert, and ValueError, with nothing written, on a citation
    outside the namespaces the answer read."""
    if not instances.every_live_replica_at(feedback_store.ANSWER_FEEDBACK_MIGRATION):
        return False
    row = feedback_store.answer_row(
        answer,
        user_id=asker.user_id,
        actor=asker.actor,
        answered_at=answered_at,
        retention_days=settings.answer_feedback_retention_days,
    )
    await feedback_store.insert_rows([row])
    return True
