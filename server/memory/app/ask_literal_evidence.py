"""Literal completion for count questions: the raw turns that name the
asked value join the pool.

Facet completion pulls every memory whose KEY carries the counted attribute; it cannot
pull a fact the extractor never wrote. Example: nine Chicago events stated, eight
`_location` facts extracted ("CraftFit Fest is happening in Chicago, IL" became
`user_attending_craftfit_fest` and nothing else), answer 8 against 9 with evidence
recall 1.0 — the missing statement was in the store as a raw turn all along. A raw turn
is a leaf, not a cache: when the question names a literal value — a place, a number —
the turns containing that literal are the complete set by construction. This module
extracts the literals from the question stem (capitalised spans, quoted strings), reads
the user turns containing each from `memory_evidence` with sequential consistency, and
adds them as hits labelled with their minute so the count runs over the whole set. Each
hit names the class its evidence row is read by, and while the ask's pool holds
unattested `external` rows out, a turn whose row stores `external` is no hit, no
statement of the count and none of the rows the read is limited to. The turns read lie
inside the caller's session reach (`server.knowledge.domain.session_reach`), as
`memory.recall`'s do, and inside the request's read scope, and are those of the user the
ask names, when it names one. Fail-open to no extra hits.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import Any

from server.core.naming import named
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import scope_and
from server.knowledge.app.session_reach import session_reach
from server.knowledge.domain.session_reach import Reach, reach_sql
from server.memory.api.models_search import _MemorySearchHit
from server.memory.domain.link_rows import TIE_TO_TOMBSTONE
from server.memory.domain.probation import UNHELD_TURN_SQL
from server.memory.domain.prompt_fence import printed_key
from server.memory.domain.provenance import fenced_class
from server.memory.domain.question_literals import question_literals
from server.memory.domain.search_sql import user_session_bounds
from server.memory.domain.sensitivity import without_high
from server.observability import degradations

log = logging.getLogger(__name__)

# How many user turns carried the question's literal on the last completion,
# duplicates included — a generated count counts every message that
# satisfies the predicate, so an asker who says "count every stated instance"
# wants this number, not the number of distinct entities. A turn probation holds
# out of the ask's pool is not counted. Read by
# ask_threshold.verify_statement_count; set to zero where each ask starts.
LAST_LITERAL_STATEMENTS: contextvars.ContextVar[int] = contextvars.ContextVar(
    "loom_last_literal_statements", default=0
)

# The characters of a session id a turn hit's key holds. With `turn:`, the minute and a
# repeat's number the key stays within the 200 characters a printed label keeps
# (`prompt_fence.fence_label`), so the window prints each turn's key whole.
_KEY_SESSION_CHARS = 180  # not a setting: derived from the length a printed label keeps


async def fetch_turns_with_literal(
    *,
    org: str,
    namespace: str,
    literal: str,
    limit: int,
    held_out: bool,
    reach: Reach,
    session_id: str | None,
    session_ids: list[str],
    user_id: str | None = None,
    ch: Any | None = None,
) -> list[dict[str, Any]]:
    """The oldest `limit` live user turns of the namespace that hold `literal` and that
    the caller may read, each with the class its latest version stores: the turns inside
    `reach` and the request's read scope, of `user_id` when the ask names a user, and of
    the session and the set of sessions the ask is bounded to (`user_session_bounds`;
    None / empty = every session). Both session bounds are required, so no caller reads
    every session's turns by leaving them out. When `held_out` (the ask's pool holds
    probationary rows out), less the turns probation holds."""
    from contextlib import nullcontext

    from server.core.ch import get_client, sequential_reads
    from server.memory.store import read_your_writes_enabled

    client = ch or get_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "lit": literal, "lim": int(limit)}
    in_scope = scope_and(request_scope(), params)
    bounds = user_session_bounds(user_id, session_id, session_ids, params, alias="")
    in_scope += "".join(f" AND {bound}" for bound in bounds)
    # Versioned, not FINAL. The reach and the hold are predicates of the outer query:
    # outside the version pick, where either would let an older version stand in for a
    # turn's latest one, and before the LIMIT, so a turn the caller does not read takes
    # none of its rows.
    in_reach = reach_sql(reach, params, time_column="said_at")
    unheld = f" AND {UNHELD_TURN_SQL}" if held_out else ""
    sql = f"""
        SELECT session_id, role, toString(said_at) AS observed_at, content, source_class
        FROM (
            SELECT session_id, role, observed_at AS said_at, content, source_class,
                   evidence_id, tombstoned_at, namespace, writer
            FROM loom.memory_evidence
            WHERE org = {{org:String}}
              AND namespace = {{ns:String}}
              AND role = 'user'
              AND positionCaseInsensitive(content, {{lit:String}}) > 0{in_scope}
            ORDER BY evidence_id, {TIE_TO_TOMBSTONE} DESC
            LIMIT 1 BY evidence_id
        )
        WHERE tombstoned_at IS NULL AND {in_reach}{unheld}
        ORDER BY said_at ASC, evidence_id
        LIMIT {{lim:UInt32}}
    """
    scope = sequential_reads() if read_your_writes_enabled() else nullcontext()
    with scope:
        rows = await client.query_all(sql, params=params)
    return list(rows or [])


def turn_hits(rows: list[dict[str, Any]], ranked: list[Any], *, max_hits: int) -> list[Any]:
    """A hit for each turn of `rows`, one per distinct text, keyed by its session and
    minute. A session id is text its writer chose, and the key is printed outside the
    hit's fence and returned with the answer, so it holds the session id by the fence's
    label rule (`prompt_fence.fence_label`), cut at `_KEY_SESSION_CHARS`, and nothing for
    an empty one; the key names no stored row. A hit names the class its evidence row is
    read by (`provenance.fenced_class`) and no attestation: an evidence row has none."""
    have = {getattr(h, "memory_key", "") for h in ranked}
    seen_text: set[str] = set()
    out: list[Any] = []
    for i, r in enumerate(rows):
        content = str(r.get("content") or "").strip()
        if not content or content.lower() in seen_text:
            continue
        seen_text.add(content.lower())
        observed = str(r.get("observed_at") or "")[:19].replace("T", " ")
        session = str(r.get("session_id") or "")
        sid = printed_key(session)[:_KEY_SESSION_CHARS]
        key = f"turn:{sid}:{observed[11:16] or i}"
        n = 2
        while key in have:
            key = f"turn:{sid}:{observed[11:16] or i}#{n}"
            n += 1
        have.add(key)
        try:
            out.append(
                _MemorySearchHit(
                    memory_key=key,
                    memory_type="episodic",
                    content_excerpt=f"[user @ {observed[:16]}] {content[:400]}",
                    distance=0.0,
                    similarity=0.0,
                    rank_score=0.0,
                    valid_at=observed,
                    source="evidence",
                    source_class=fenced_class(str(r.get("source_class") or "")),
                    explanation="literal completion",
                )
            )
        except Exception as exc:  # noqa: BLE001 — skip a row that won't validate
            degradations.partial("memory.ask", "literal_turns_dropped", exc)
            continue
        if len(out) >= max_hits:
            break
    return out


async def literal_complete(
    search_input: Any, stem: str, ranked: list[Any], *, max_hits: int, held_out: bool
) -> list[Any]:
    """Extra hits for the turns naming the question's literals; [] when the
    question names none or on any failure. The turns are those inside the caller's
    session reach, of the user, the session and the session set `search_input` names; a
    reach that cannot be read reads no turn, and neither does an input that holds no
    session field. When `held_out` (the ask's pool holds probationary rows out), the read
    returns no turn whose evidence row stores `external`: such a turn is no statement
    of the count and no hit, and takes the place of no kept turn of the same words."""
    LAST_LITERAL_STATEMENTS.set(0)
    lits = question_literals(stem)
    if not lits:
        return []
    org = str(getattr(search_input, "org", "") or "")
    ns = str(getattr(search_input, "namespace", "") or "")
    try:
        reach = await session_reach(org, [ns])
    except Exception as e:  # noqa: BLE001 — additive, never fatal: no reach, no turn
        degradations.partial("memory.ask", "literal_turns_dropped", e)
        log.warning("literal completion read no turn (fail-open): %s", type(e).__name__)
        return []
    user_id = named(getattr(search_input, "user_id", None))
    rows: list[dict[str, Any]] = []
    for lit in lits:
        try:
            rows += await fetch_turns_with_literal(
                org=org,
                namespace=ns,
                literal=lit,
                limit=max_hits * 2,
                held_out=held_out,
                reach=reach,
                session_id=search_input.session_id,
                session_ids=list(search_input.session_ids),
                user_id=user_id,
            )
        except Exception as e:  # noqa: BLE001 — additive, never fatal
            degradations.partial("memory.ask", "literal_turns_dropped", e)
            log.warning("literal completion failed for %r (fail-open): %s", lit, e)
    # A turn that reads as high still counts as a statement, but its text never
    # becomes a hit or reaches the synthesis prompt.
    LAST_LITERAL_STATEMENTS.set(len(rows))
    shown = await asyncio.to_thread(without_high, rows, lambda r: str(r.get("content") or ""))
    hits = turn_hits(shown, ranked, max_hits=max_hits)
    if hits:
        log.info(
            "memory.ask: literal completion %s → %d turn(s) (%d rows)", lits, len(hits), len(rows)
        )
    return hits


__all__ = ["fetch_turns_with_literal", "literal_complete", "turn_hits"]
