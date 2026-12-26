"""loom.answer_feedback: an assistant answer's record and its labels
(`server.assistant.domain.feedback`, docs/architecture/assistant.md, "Answer feedback").

Every statement of the table is here. A row is inserted without `ts` and `version`: the
column defaults stamp both with the server's clock, which the erasure census compares
with when the erasure was recorded. Every read keeps a row within both retention bounds:
the live setting, so a lowered one applies at once, and the row's own stamp, so a raised
one never shows a row past it that a merge has not dropped yet.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.assistant.domain.feedback import EPOCH, AnswerRecord, FinishedAnswer
from server.core import ch

TABLE: Final = "loom.answer_feedback"
# The table's migration (`schemas/migrations/*_answer_feedback.sql`, which
# tests/unit/test_answer_feedback_schema.py ties to this number): nothing writes the
# table until every live process runs it, since an older process's erasure has no step
# for it.
ANSWER_FEEDBACK_MIGRATION: Final = 441
# What every read keeps: within the live setting and the row's own stamp.
LIVE_ROWS_SQL: Final = (
    "answered_at >= now64(3) - toIntervalDay({retention:UInt16})"
    " AND toDateTime(answered_at) + toIntervalDay(retention_days) > now()"
)
# A run's rows share answered_at, so FINAL need not merge across monthly partitions.
FINAL_SETTINGS: Final = {"do_not_merge_across_partitions_select_final": 1}
# Each row names its identity and its writer; the insert refuses one without them.
REQUIRED: Final = frozenset(
    {
        "answered_at",
        "org",
        "namespace",
        "run_id",
        "kind",
        "user_id",
        "actor",
        "source_class",
        "retention_days",
    }
)

# The sort key cannot serve a run id without its namespace: `run_id_bloom_idx` reads one
# granule a part in range.
_ANSWER_BY_RUN_SQL: Final = f"""
SELECT answered_at, ts, namespace, run_id, answer_sha256, namespaces_read, citations,
       audience, user_id, actor, retention_days
FROM {TABLE} FINAL
WHERE org = {{org:String}} AND run_id = {{run_id:String}} AND kind = 'answer'
  AND {LIVE_ROWS_SQL}
LIMIT 1
"""


def answer_row(
    answer: FinishedAnswer,
    *,
    user_id: str,
    actor: str,
    answered_at: datetime,
    retention_days: int,
) -> dict[str, Any]:
    """The answer row: what the answer read and cited, its audience and its asker. The
    server saw the answer and nobody asserted it, so it is `observed`. Raises ValueError,
    naming no namespace, for a citation in a namespace the answer did not read: the
    namespace erasure finds every row through `namespaces_read`."""
    read = set(answer.namespaces_read)
    if any(c.namespace not in read for c in answer.citations):
        raise ValueError("a citation names a namespace the answer did not read")
    return {
        "answered_at": answered_at,
        "org": answer.org,
        "namespace": answer.home,
        "run_id": answer.run_id,
        "kind": "answer",
        "labeler": "",
        "labeler_kind": "",
        "label": "",
        "note": "",
        "answer_sha256": answer.answer_sha256,
        "fingerprint": "",
        "namespaces_read": list(answer.namespaces_read),
        "citations": [c.as_tuple() for c in answer.citations],
        "audience": answer.audience,
        "closed_at": EPOCH,
        "agent": "-",
        "user_id": user_id,
        "session_id": "-",
        "actor": actor,
        "source_class": "observed",
        "retention_days": retention_days,
    }


def label_row(
    record: AnswerRecord,
    *,
    labeler: str,
    labeler_kind: str,
    label: str,
    note: str,
    fingerprint: str,
    user_id: str,
    actor: str,
    source_class: str,
) -> dict[str, Any]:
    """One labeler's label of the run. It copies the answer's `answered_at` and
    `retention_days`, so it replaces the labeler's earlier label in the run's partition
    and expires with the run, and its hash and namespaces read. Not its citations or its
    audience, which the answer row keeps: erasing that audience user would otherwise
    delete other people's labels."""
    return {
        "answered_at": record.answered_at,
        "org": record.org,
        "namespace": record.home,
        "run_id": record.run_id,
        "kind": "label",
        "labeler": labeler,
        "labeler_kind": labeler_kind,
        "label": label,
        "note": note,
        "answer_sha256": record.answer_sha256,
        "fingerprint": fingerprint,
        "namespaces_read": list(record.namespaces_read),
        "citations": [],
        "audience": "",
        "closed_at": EPOCH,
        "agent": "-",
        "user_id": user_id,
        "session_id": "-",
        "actor": actor,
        "source_class": source_class,
        "retention_days": record.retention_days,
    }


async def insert_rows(rows: Sequence[dict[str, Any]]) -> None:
    """Insert `rows` as built; the column defaults stamp `ts` and `version`."""
    await ch.get_client().insert(TABLE, list(rows), required_columns=REQUIRED)


async def answer_by_run(org: str, run_id: str, *, retention: int) -> dict[str, Any] | None:
    """The answer row of `run_id` within both retention bounds, None for none. It decides
    who may act on the run, and a label sent right after the answer finished must find it,
    so it is a decision read with sequential consistency, whoever calls it."""
    with ch.own_write_reads(), ch.decision_reads():
        rows = await ch.get_client().query_all(
            _ANSWER_BY_RUN_SQL,
            params={"org": org, "run_id": run_id, "retention": retention},
            settings=dict(FINAL_SETTINGS),
        )
    return rows[0] if rows else None
