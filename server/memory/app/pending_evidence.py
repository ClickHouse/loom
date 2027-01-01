"""Pending evidence for `memory.ask`.

A deferred `memory.set_from_messages` stores the raw request
in `loom.memory_extraction_queue` (under the Postgres authority, an extraction job in
`loom.jobs`) and writes nothing else until the worker
replays it: no facts, no chunks, no summary. Until then a reader sees
`pending_extraction > 0` and an answer that does not know what was just
said: the delayed-flush loss, evidence left unresolved at query time.

This module reads the pending batches in the asked scope that the caller may
read (inside the request's read scope and the caller's session reach, a
batch's writer being whom its replay stamps its turns with: the session owner
its request was stamped with, else its enqueuer), ranks their turns by lexical
overlap with the question, and hands the best few back as hits
the synthesizer can read — labelled `source="pending"`, keyed
`pending:<queue_id>:<turn>`, carrying the batch's session and the class its
request declared, which the ask's probation reads: while the ask holds
unattested `external` rows out of its pool, a batch that declared `external`
is not read, so it gives no turn and is none of the batches the read is
limited to. No model call, bounded reads, fail-open to nothing.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from server.core import pg
from server.core.datetimes import to_naive_utc
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.knowledge.app.session_reach import session_reach
from server.knowledge.domain.session_reach import Reach, reach_sql
from server.memory.api.models_search import _MemorySearchHit
from server.memory.domain.probation import HELD_TURN_CLASS
from server.memory.domain.provenance import fenced_class
from server.memory.domain.search_sql import user_session_bounds
from server.observability import degradations

log = logging.getLogger(__name__)

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9'\-]{2,}")
_STOP = frozenset(
    "the and for you your that this with what when where which who whom how did does "
    "was were are our have has had from into about after before their they them she her "
    "his him its been will would could should than then there here also just like some "
    "any all not but can may might one two".split()
)


@dataclass
class PendingTurn:
    queue_id: str
    session_id: str
    index: int
    role: str
    content: str
    score: float
    enqueued_at: str = ""
    # The class the batch's request declared, as a read names a stored one
    # (`provenance.fenced_class`); '' for a batch that declared none, whose class the
    # write decides.
    source_class: str = ""


def _tokens(text: str) -> set[str]:
    return {t for t in _WORD_RE.findall((text or "").lower()) if t not in _STOP}


def rank_pending_turns(
    question: str,
    batches: list[dict[str, Any]],
    *,
    max_turns: int = 5,
    min_overlap: int = 2,
    max_chars: int = 600,
) -> list[PendingTurn]:
    """The pending turns most lexically related to the question. Score is
    the count of shared content words (then the shared fraction of the
    question's words); a turn under `min_overlap` shared words is not
    evidence. A malformed payload is skipped and noted. The batches are those
    `pending_batches` read, which leaves out the ones probation holds: the cut
    to `max_turns` counts kept turns only."""
    q_tokens = _tokens(question)
    if not q_tokens:
        return []
    out: list[PendingTurn] = []
    for b in batches:
        try:
            data = json.loads(b.get("payload") or "{}")
        except Exception as e:  # noqa: BLE001 — a malformed batch is not evidence
            degradations.partial("memory.ask", "pending_batch_dropped", e)
            continue
        msgs = (data.get("messages") or []) if isinstance(data, dict) else None
        if not isinstance(msgs, list):
            degradations.partial("memory.ask", "pending_batch_dropped", "messages is not a list")
            continue
        qid = str(b.get("queue_id") or "")
        sid = str(b.get("session_id") or data.get("session_id") or "")
        declared = str(data.get("source_class") or "")
        named = fenced_class(declared) if declared else ""
        for i, m in enumerate(msgs):
            if not isinstance(m, dict):
                continue
            content = str(m.get("content") or "")
            if not content.strip():
                continue
            shared = q_tokens & _tokens(content)
            if len(shared) < min_overlap:
                continue
            score = len(shared) + len(shared) / max(1, len(q_tokens))
            out.append(
                PendingTurn(
                    queue_id=qid,
                    session_id=sid,
                    index=i,
                    role=str(m.get("role") or ""),
                    content=content[:max_chars],
                    score=round(score, 4),
                    enqueued_at=str(b.get("enqueued_at") or ""),
                    source_class=named,
                )
            )
    out.sort(key=lambda t: (-t.score, t.queue_id, t.index))
    return out[: max(0, int(max_turns))]


def pending_hits(turns: list[PendingTurn], *, namespace: str) -> list[Any]:
    """Wire hits the synthesizer reads like any other memory. Similarity is
    a fixed mid-band value: the rows are relevant by construction (they
    matched the question) and unranked against the cosine pool. A hit names the
    class its batch declared and no attestation, since nothing is written yet to
    attest: the ask's probation holds a turn of a batch that declared `external`."""
    hits: list[Any] = []
    for t in turns:
        label = f"[{t.role}] " if t.role else ""
        hits.append(
            _MemorySearchHit(
                memory_key=f"pending:{t.queue_id}:{t.index}",
                memory_type="episodic",
                content_excerpt=f"{label}{t.content}",
                distance=0.5,
                similarity=0.5,
                rank_score=0.5,
                source="pending",
                source_class=t.source_class,
                namespace=namespace,
                session_id=t.session_id,
                created_at=t.enqueued_at[:19],
                explanation="raw turn of a batch still waiting for extraction",
            )
        )
    return hits


async def pending_batches(
    *,
    org: str,
    namespace: str,
    scope: ReadFilters,
    reach: Reach,
    held_out: bool,
    session_id: str | None,
    session_ids: list[str],
    agent: str | None = None,
    user_id: str | None = None,
    limit: int = 20,
    ch: Any | None = None,
) -> list[dict[str, Any]]:
    """The newest batches not yet extracted in the asked scope that the caller may read:
    those inside the read `scope` whose session `reach` reads, less a batch queued
    before its namespace's retention window. A batch's writer is whom its replay stamps
    its turns with (`extraction_queue.replay_row`): the session owner its request was
    stamped with, else its enqueuer; a batch that names neither is nobody's. Scope rules
    are `extraction_queue.pending_count`'s: `agent="*"`/None and `user_id` None widen the
    way memory.search does. When `held_out` (the ask's pool holds probationary rows out),
    a batch whose request declared `external` is none of them
    (`probation.HELD_TURN_CLASS`): it is left out before the read is cut to `limit`, which
    counts kept batches only. Under the Postgres authority they are the identity's open
    extraction jobs. `session_id` and `session_ids` keep the batches to the session and
    the set of sessions the ask is bounded to (None / empty = every session); both are
    required, so no caller reads every session's batches by leaving them out."""
    from server.core.ch import get_client
    from server.memory.app.extraction_queue import ENQUEUED_BY_KEY, SESSION_OWNER_KEY, WAITING

    if pg.enabled():
        return await _pending_jobs(
            org,
            namespace,
            agent,
            user_id,
            session_id,
            session_ids,
            scope,
            reach,
            held_out,
            max(1, int(limit)),
        )
    ch = ch or get_client()
    asked = ""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "waiting": list(WAITING),
        "lim": max(1, int(limit)),
    }
    if agent and agent != "*":
        asked += " AND agent = {agent:String}"
        params["agent"] = agent
    if user_id and user_id != "-":
        asked += " AND user_id = {uid:String}"
        params["uid"] = user_id
    bounds = user_session_bounds(None, session_id, session_ids, params, alias="")
    asked += "".join(f" AND {bound}" for bound in bounds)
    asked += scope_and(scope, params)
    # The select names the enqueue time's text `enqueued_at`, so the retention floor
    # compares the column by its table's name.
    in_reach = reach_sql(reach, params, time_column="memory_extraction_queue.enqueued_at")
    unheld = (
        f" AND JSONExtractString(payload, 'source_class') != '{HELD_TURN_CLASS}'"
        if held_out
        else ""
    )
    rows = await ch.query_all(
        f"""
        WITH JSONExtractString(payload, '{SESSION_OWNER_KEY}') AS stamped,
             if(stamped != '', stamped, JSONExtractString(payload, '{ENQUEUED_BY_KEY}')) AS writer
        SELECT queue_id, session_id, payload, toString(enqueued_at) AS enqueued_at
        FROM loom.memory_extraction_queue FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND status IN {{waiting:Array(String)}}{asked}
          AND {in_reach}{unheld}
        ORDER BY enqueued_at DESC
        LIMIT {{lim:UInt32}}
        """,
        params,
    )
    return [dict(r) for r in rows]


async def _pending_jobs(
    org: str,
    namespace: str,
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    scope: ReadFilters,
    reach: Reach,
    held_out: bool,
    limit: int,
) -> list[dict[str, Any]]:
    """`pending_batches` under the Postgres authority, each job as the queue row it was:
    its id, its session, its request as the payload and its enqueue time."""
    from server.memory.app.extraction_queue import named_agent, named_user
    from server.memory.store import pg_extraction_jobs as pg_jobs

    rows = await pg_jobs.pending_requests(
        org,
        namespace,
        agent=named_agent(agent),
        user_id=named_user(user_id),
        session_id=session_id,
        session_ids=session_ids,
        scope=scope,
        reach=reach,
        held_out=held_out,
        limit=limit,
    )
    return [
        {
            "queue_id": r["id"].hex,
            "session_id": r["session_id"],
            "payload": json.dumps(r["request"] or {}, ensure_ascii=False),
            "enqueued_at": str(to_naive_utc(r["created_at"])),
        }
        for r in rows
    ]


async def pending_evidence_for(
    question: str,
    *,
    org: str,
    namespace: str,
    agent: str | None,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    held_out: bool,
    max_turns: int = 5,
    max_batches: int = 20,
    ch: Any | None = None,
) -> list[Any]:
    """Hits for the pending turns that speak to the question and that the caller may
    read (`pending_batches`); [] when nothing is pending, nothing matches, or a read
    fails, the caller's session reach among them. `session_id`, `session_ids` and
    `held_out` as `pending_batches` reads them."""
    try:
        batches = await pending_batches(
            org=org,
            namespace=namespace,
            scope=request_scope(),
            reach=await session_reach(org, [namespace]),
            held_out=held_out,
            session_id=session_id,
            session_ids=session_ids,
            agent=agent,
            user_id=user_id,
            limit=max_batches,
            ch=ch,
        )
        if not batches:
            return []
        turns = rank_pending_turns(question, batches, max_turns=max_turns)
        return pending_hits(turns, namespace=namespace)
    except Exception as e:  # noqa: BLE001 — pending evidence never fails an answer
        degradations.partial("memory.ask", "pending_evidence_dropped", e)
        log.debug("pending evidence read failed (fail-open): %s", e)
        return []


__all__ = [
    "PendingTurn",
    "pending_batches",
    "pending_evidence_for",
    "pending_hits",
    "rank_pending_turns",
]
