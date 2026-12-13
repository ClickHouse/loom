"""Repository for loom.learnings_queue and loom.learnings_supporters.

learnings_queue holds one ReplacingMergeTree row per candidate version,
collapsed on (org, namespace, candidate_id); a review writes a newer
version. learnings_supporters holds one append-only row per (candidate,
user, session) behind an `assistant_turn` rule, with that user's quotes.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.curator import REWRITTEN_PREFIX
from server.memory.domain.definitions import CURATOR_DRAFT_KIND, PRIVATE_CANDIDATE_KINDS


async def list_by_status(
    org: str,
    namespace: str,
    status: str,
    *,
    limit: int = 100,
    source_kind: str | None = None,
    exclude_source_kinds: tuple[str, ...] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Page through the queue, newest first, filtered to one status.

    `source_kind`, when set, restricts to candidates from one seeder.
    """
    ch = ch or _default_client()
    extra = ""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "status": status,
        "lim": int(limit),
    }
    if source_kind is not None:
        extra = " AND source_kind = {sk:String}"
        params["sk"] = source_kind
    if exclude_source_kinds:
        extra += " AND source_kind NOT IN {excluded_kinds:Array(String)}"
        params["excluded_kinds"] = list(exclude_source_kinds)
    return await ch.query_all(
        f"""
        SELECT candidate_id, memory_key, memory_type, proposed_value,
               supporter_count, confidence_avg, supporters, rationale,
               source_kind, source_resource_id, agent, evidence,
               status, proposed_at, decided_at, decided_by, decision_reason
        FROM loom.learnings_queue FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND status = {{status:String}}
          {extra}
        ORDER BY proposed_at DESC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def private_candidate_namespaces(where: str, params: dict[str, Any]) -> list[str]:
    """Namespaces holding private drafts inside an already authorized rollup scope."""
    rows = await _default_client().query_all(
        f"""SELECT DISTINCT namespace FROM loom.learnings_queue FINAL
        WHERE {where} AND source_kind IN {{private_kinds:Array(String)}}""",
        params={**params, "private_kinds": list(PRIVATE_CANDIDATE_KINDS)},
    )
    return [str(r["namespace"]) for r in rows]


# What an open drafted answer is, for the count and for both lists: a pending candidate
# of the kind that still holds its text. A rejected or promoted draft is not open, and
# neither is one an erasure blanked.
_OPEN_DRAFT_SQL = (
    "org = {org:String} AND namespace = {ns:String} "
    "AND source_kind = {kind:String} AND status = 'pending' AND proposed_value != ''"
)


async def open_curator_drafts(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> int:
    """The curator's drafted answers of the namespace that wait for review
    (`_OPEN_DRAFT_SQL`), counted up to `limit`."""
    from server.core.ch import sequential_reads

    # As of every write that landed: a draft this pass just wrote is counted.
    with sequential_reads():
        row = await (ch or _default_client()).query_one(
            f"""
            SELECT count() AS n FROM (
                SELECT 1 FROM loom.learnings_queue FINAL
                WHERE {_OPEN_DRAFT_SQL}
                LIMIT {{lim:UInt32}}
            )
            """,
            params={"org": org, "ns": namespace, "kind": CURATOR_DRAFT_KIND, "lim": int(limit)},
        )
    return int(row["n"]) if row else 0


async def open_curator_draft_rows(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The rows `open_curator_drafts` counts, the oldest proposed first, at most `limit`:
    each with its candidate id, key, agent and the time it was proposed. No text of a
    draft leaves the statement."""
    from server.core.ch import sequential_reads

    # As of every write that landed: a draft just written or just decided is seen.
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"""
            SELECT toString(candidate_id) AS candidate_id, memory_key, agent, proposed_at
            FROM loom.learnings_queue FINAL
            WHERE {_OPEN_DRAFT_SQL}
            ORDER BY proposed_at ASC, candidate_id ASC
            LIMIT {{lim:UInt32}}
            """,
            params={"org": org, "ns": namespace, "kind": CURATOR_DRAFT_KIND, "lim": int(limit)},
        )


# A decided draft is rewritten when its row is rejected and its reason is the reserved
# prefix and the id of the fact that replaced it, the rule of `curator.rewritten_fact`:
# the statement binds the prefix and holds no copy of it. The reason is compared in the
# statement and no text column is returned. The read is bounded by the (org, namespace)
# prefix of the sort key.
_DRAFT_DECISIONS_SQL = """
    SELECT countIf(status = 'promoted') AS accepted_30d,
           countIf(status = 'rejected' AND rewritten) AS rewritten_30d,
           countIf(status = 'rejected' AND NOT rewritten) AS rejected_30d
    FROM (
        SELECT status,
               startsWith(decision_reason, {prefix:String})
                 AND toUUIDOrNull(substring(decision_reason, {after:UInt32})) IS NOT NULL
                 AS rewritten
        FROM loom.learnings_queue FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND source_kind = {kind:String}
          AND status != 'pending'
          AND decided_at >= now() - INTERVAL 30 DAY
    )
"""


async def curator_draft_decisions(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """The curator's drafted answers of the namespace decided in the last 30 days, by
    `decided_at`: those accepted (`accepted_30d`), those their reviewer rewrote
    (`rewritten_30d`) and every other rejected one (`rejected_30d`). A draft that
    waits and a candidate of another kind are in none."""
    row = await (ch or _default_client()).query_one(
        _DRAFT_DECISIONS_SQL,
        params={
            "org": org,
            "ns": namespace,
            "kind": CURATOR_DRAFT_KIND,
            "prefix": REWRITTEN_PREFIX,
            "after": len(REWRITTEN_PREFIX) + 1,
        },
    )
    return {
        k: int((row or {}).get(k) or 0) for k in ("accepted_30d", "rejected_30d", "rewritten_30d")
    }


async def pending_curator_drafts(
    org: str,
    namespace: str,
    *,
    limit: int,
    candidate_ids: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The curator's drafted answers of the namespace that wait for review, newest
    first, at most `limit`: the rows `open_curator_drafts` counts, so a candidate of
    another kind, a decided draft and one an erasure blanked are not among them. With
    `candidate_ids`, only those of them; an empty list names none."""
    if candidate_ids is not None and not candidate_ids:
        return []
    narrowed = "" if candidate_ids is None else " AND candidate_id IN {ids:Array(UUID)}"
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "kind": CURATOR_DRAFT_KIND,
        "lim": int(limit),
    }
    if candidate_ids is not None:
        params["ids"] = list(candidate_ids)
    return await (ch or _default_client()).query_all(
        f"""
        SELECT candidate_id, memory_key, proposed_value, source_resource_id, evidence
        FROM loom.learnings_queue FINAL
        WHERE {_OPEN_DRAFT_SQL}{narrowed}
        ORDER BY proposed_at DESC, candidate_id
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def quality_by_namespace(
    where: str, params: dict[str, Any], private_namespaces: list[str] | None
) -> list[dict[str, Any]]:
    """Counts within the authorized scope, excluding private drafts before aggregation."""
    params = dict(params)
    if private_namespaces is not None:
        where += """ AND (source_kind NOT IN {private_kinds:Array(String)}
            OR namespace IN {draft_admin_ns:Array(String)})"""
        params.update(
            private_kinds=list(PRIVATE_CANDIDATE_KINDS), draft_admin_ns=private_namespaces
        )
    return await _default_client().query_all(
        f"""
        SELECT namespace,
               countIf(status='pending') AS pending,
               countIf(status='promoted') AS promoted,
               countIf(status='rejected') AS rejected,
               if(countIf(status IN ('promoted','rejected')) > 0,
                  countIf(status='promoted') / countIf(status IN ('promoted','rejected')),
                  0.0) AS approve_ratio
        FROM loom.learnings_queue FINAL
        WHERE {where}
        GROUP BY namespace
        ORDER BY pending DESC, namespace
        """,
        params=params,
    )


async def find_candidate(
    org: str,
    namespace: str,
    candidate_id: str,
    *,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """Resolve one candidate row. learnings.review precheck (None → 404)
    and the candidate side of `memory.lineage`'s provenance chain.

    `seeded_from_*` is surfaced so lineage can point at the originating
    conversation turn; `supporter_count`, `confidence_avg`, `proposed_at`, `agent` and
    `evidence` so a review's new version carries them forward; `decision_reason` so a
    review reads the fact a rewritten draft names.
    """
    ch = ch or _default_client()
    from server.core.ch import sequential_reads

    with sequential_reads():
        return await ch.query_one(
            """
        SELECT candidate_id, memory_key, memory_type, proposed_value,
               status, supporters, rationale, source_kind, source_resource_id, version,
               seeded_from_thread_id, seeded_from_msg_id,
               supporter_count, confidence_avg, proposed_at,
               agent, evidence, decision_reason
        FROM loom.learnings_queue FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND candidate_id = {cid:UUID}
        LIMIT 1
        """,
            params={"org": org, "ns": namespace, "cid": candidate_id},
        )


async def candidate_kinds(
    org: str,
    namespace: str,
    candidate_ids: list[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, str]:
    """candidate id → `source_kind` of the candidates among `candidate_ids` the
    namespace holds. The caller binds UUIDs, in a list that fits one parameter."""
    if not candidate_ids:
        return {}
    ch = ch or _default_client()
    # `AS cid`, not `AS candidate_id`: a same-named alias shadows the column in WHERE.
    rows = await ch.query_all(
        """
        SELECT toString(candidate_id) AS cid, source_kind
        FROM loom.learnings_queue FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND candidate_id IN {ids:Array(UUID)}
        LIMIT {n:UInt32}
        """,
        params={"org": org, "ns": namespace, "ids": candidate_ids, "n": len(candidate_ids)},
    )
    return {str(r["cid"]): str(r.get("source_kind") or "") for r in rows}


async def rule_promoted(
    org: str,
    namespace: str,
    agent: str,
    memory_key: str,
    *,
    ch: _CHClient | None = None,
) -> bool:
    """Whether an `assistant_turn` rule of this bot under this key is served: its
    `learning://<candidate_id>` document is live. Only a knowledge promotion writes
    that document, and a later reject leaves it, so the status is not read. A rule
    whose document was deleted no longer counts, so a revised rule under its key is
    filed again.

    The queue is read without FINAL: every version of a candidate carries the
    agent, key and source_kind its id is derived from, so any version names it."""
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT count() AS n FROM loom.documents FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND source_uri IN (
            SELECT concat('learning://', toString(candidate_id))
            FROM loom.learnings_queue
            WHERE org = {org:String} AND namespace = {ns:String}
              AND agent = {agent:String} AND memory_key = {k:String}
              AND source_kind = 'assistant_turn'
          )
          AND superseded_at IS NULL
        """,
        params={"org": org, "ns": namespace, "agent": agent, "k": memory_key},
    )
    return bool(row and int(row["n"]))


async def insert_row(
    row: dict[str, Any],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Insert a queue row; review writes a new row with the decided status. Every row
    carries `evidence`: a version written without the column would read as a candidate
    that cites nothing."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.learnings_queue",
        [{"evidence": "", **row}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


# The supporter entries learnings.list returns per `assistant_turn` candidate.
_SUPPORTER_PAIRS = 50  # not a setting: a bound on one wire field's length

# loom.learnings_supporters' columns, in table order (tests/unit/test_assistant_learnings.py).
SUPPORTER_COLUMNS = (
    "org",
    "namespace",
    "agent",
    "candidate_id",
    "user_id",
    "session_id",
    "actor",
    "confidence",
    "asked",
    "said",
    "created_at",
)


async def insert_supporter(
    row: dict[str, Any],
    *,
    ch: _CHClient | None = None,
) -> None:
    """One session's support for an `assistant_turn` candidate, with that user's own
    quotes. Append-only; every column is written."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.learnings_supporters",
        [{c: row[c] for c in SUPPORTER_COLUMNS}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def supporter_exists(
    org: str,
    namespace: str,
    candidate_id: str,
    user_id: str,
    session_id: str,
    *,
    ch: _CHClient | None = None,
) -> bool:
    """Whether this (user, session) already backs the candidate."""
    ch = ch or _default_client()
    row = await ch.query_one(
        """
        SELECT count() AS n FROM loom.learnings_supporters
        WHERE org = {org:String} AND namespace = {ns:String}
          AND candidate_id = {cid:UUID}
          AND user_id = {uid:String} AND session_id = {sid:String}
        """,
        params={
            "org": org,
            "ns": namespace,
            "cid": candidate_id,
            "uid": user_id,
            "sid": session_id,
        },
    )
    return bool(row and int(row["n"]))


async def supporter_stats(
    org: str,
    namespace: str,
    candidate_ids: list[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Per candidate: distinct users, distinct sessions, distinct writers (the
    principals that wrote the rows: one token can send many user_ids), the mean
    confidence, the first `_SUPPORTER_PAIRS` (user_id, session_id) pairs by time
    and the earliest remaining supporter's quotes.

    A (user, session) counts once even when two racing filings both wrote its row:
    the inner query keeps its earliest row. The quotes are one row's pair, the
    earliest by (time, user_id, session_id), so a tie never mixes two users' words."""
    ch = ch or _default_client()
    return await ch.query_all(
        f"""
        SELECT candidate_id,
               uniqExact(user_id) AS users,
               count() AS sessions,
               uniqExact(a) AS writers,
               avg(c) AS confidence,
               groupArraySorted({_SUPPORTER_PAIRS})((t, user_id, session_id)) AS pairs,
               argMin(q, (t, user_id, session_id)) AS quotes,
               quotes.1 AS asked,
               quotes.2 AS said
        FROM (
            SELECT candidate_id, user_id, session_id,
                   min(created_at) AS t,
                   argMin((asked, said), created_at) AS q,
                   argMin(actor, created_at) AS a,
                   argMin(confidence, created_at) AS c
            FROM loom.learnings_supporters
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND candidate_id IN {{ids:Array(UUID)}}
            GROUP BY candidate_id, user_id, session_id
        )
        GROUP BY candidate_id
        """,
        params={"org": org, "ns": namespace, "ids": candidate_ids},
    )


async def private_candidates_after(org: str, namespace: str, after: str) -> list[dict[str, Any]]:
    """A bounded page for redaction; callers compare canonical JSON hashes."""
    from server.core.ch import sequential_reads

    with sequential_reads():
        return await _default_client().query_all(
            "SELECT toString(candidate_id) AS candidate_id, proposed_value "
            "FROM loom.learnings_queue FINAL WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_kind IN {kinds:Array(String)} AND proposed_value != '' "
            "AND toString(candidate_id) > {after:String} ORDER BY toString(candidate_id) LIMIT 128",
            params={
                "org": org,
                "ns": namespace,
                "kinds": list(PRIVATE_CANDIDATE_KINDS),
                "after": after,
            },
        )


async def scrub_private_candidate(org: str, namespace: str, candidate_id: str) -> None:
    """Blank all versions, including the row a previous status copied."""
    await _default_client().execute(
        "ALTER TABLE loom.learnings_queue UPDATE proposed_value = '', "
        "rationale = '', decision_reason = '', evidence = '' "
        "WHERE org = {org:String} AND namespace = {ns:String} AND candidate_id = {cid:UUID} "
        "AND source_kind IN {kinds:Array(String)} SETTINGS mutations_sync = 2",
        params={
            "org": org,
            "ns": namespace,
            "cid": candidate_id,
            "kinds": list(PRIVATE_CANDIDATE_KINDS),
        },
    )


async def delete_candidate_through(org: str, namespace: str, cid: str, version: int) -> None:
    await _default_client().execute(
        "DELETE FROM loom.learnings_queue WHERE org = {org:String} "
        "AND namespace = {ns:String} "
        "AND candidate_id = {cid:UUID} AND version <= {v:UInt64} "
        "SETTINGS lightweight_deletes_sync = 2",
        params={"org": org, "ns": namespace, "cid": cid, "v": version},
    )
