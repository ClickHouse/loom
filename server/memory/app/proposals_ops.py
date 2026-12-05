"""Handlers for memory.proposals and memory.proposal_decide."""

from __future__ import annotations

import logging
from typing import Any

from server.core import ch_params
from server.core.ch import get_client
from server.core.errors import ValidationError
from server.core.hashing import hash_text
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import scope_where
from server.memory.api.models_proposals import (
    MemoryProposal,
    MemoryProposalDecideInput,
    MemoryProposalDecideOutput,
    MemoryProposalDecision,
    MemoryProposalsInput,
    MemoryProposalsOutput,
)
from server.memory.app.conflicts_ops import forget_review_counts
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)


def _asked_keys(input: MemoryProposalsInput) -> list[str]:
    """The distinct keys the caller named, in one order whatever order they came in."""
    return sorted(set(input.memory_keys))


def _pending_filter(input: MemoryProposalsInput) -> tuple[list[str], dict[str, Any]]:
    """The pending proposals the caller may read, narrowed by prefix, tags and keys."""
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "tombstoned_at IS NULL",
        "status = 'proposed'",
    ]
    params: dict[str, Any] = {"org": input.org, "ns": input.namespace}
    if input.prefix:
        where.append("startsWith(memory_key, {p:String})")
        params["p"] = input.prefix
    if input.tags:
        where.append("hasAny(tags, {tags:Array(String)})")
        params["tags"] = list(input.tags)
    if input.memory_keys:
        where.append("memory_key IN {keys:Array(String)}")
        params["keys"] = _asked_keys(input)
    where.extend(scope_where(request_scope(), params))
    return where, params


async def _pending_count(ch: Any, input: MemoryProposalsInput) -> int:
    """Every pending proposal in scope, past the listing's scan cap, with no value read."""
    where, params = _pending_filter(input)
    rows = await ch.query_all(
        f"""
        SELECT count() AS n
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        """,
        params=params,
    )
    return int((rows[0] if rows else {}).get("n") or 0)


async def handle_memory_proposals(input: MemoryProposalsInput) -> MemoryProposalsOutput:
    from server.memory.app import proposals as _p
    from server.memory.store import conflicts as conflicts_repo

    # Checked here, after the namespace grant, so a caller outside it is refused first.
    if input.count_only and input.only:
        raise ValidationError("count_only counts every pending proposal; leave `only` empty")
    # The keys travel as one bound parameter, which ClickHouse refuses past its field limit.
    if not ch_params.fits(_asked_keys(input)):
        raise ValidationError("memory_keys is too long for one read; send fewer or shorter keys")
    ch = get_client()
    if input.count_only:
        return MemoryProposalsOutput(
            total=await _pending_count(ch, input),
            policy=await _p.policy_for(input.org, input.namespace, ch=ch),
        )
    where, params = _pending_filter(input)
    params["cap"] = settings.memory_proposals_scan_cap
    rows = await ch.query_all(
        f"""
        SELECT memory_key, toString(memory_id) AS mid, content_sha256, agent, actor, memory_type,
               -- a high value is readable by key only
               if(sensitivity = 'high', '', substring(value, 1, 400)) AS preview, sensitivity,
               tags, toString(created_at) AS created,
               conflict_with
        FROM loom.memory FINAL
        WHERE {" AND ".join(where)}
        ORDER BY created_at DESC
        LIMIT {{cap:UInt32}}
        """,
        params=params,
    )
    policy = await _p.policy_for(input.org, input.namespace, ch=ch)
    keys = [str(r["memory_key"]) for r in rows]
    scope = request_scope()
    counts = await _p.graded_counts(ch, input.org, input.namespace, keys, scope)
    usage = await _usage_counts(ch, input.org, input.namespace, [str(r["mid"]) for r in rows])
    out: list[MemoryProposal] = []
    for r in rows:
        key, mid = str(r["memory_key"]), str(r["mid"])
        c = counts.get(key, _p.GradedCounts())
        ready = _p.policy_verdict(policy, c) or ""
        if input.only == "ready" and not ready:
            continue
        used, harm = usage.get(mid, (0, 0))
        sensitivity = str(r.get("sensitivity") or "")
        out.append(
            MemoryProposal(
                memory_key=key,
                memory_id=mid,
                # A short secret's hash can be guessed, and this read leaves no audit row.
                content_sha256="" if sensitivity == "high" else hash_text(r.get("content_sha256")),
                agent=str(r.get("agent") or ""),
                actor=str(r.get("actor") or ""),
                memory_type=str(r.get("memory_type") or ""),
                value_preview=str(r.get("preview") or ""),
                sensitivity=sensitivity,
                tags=[str(t) for t in (r.get("tags") or [])],
                created_at=str(r.get("created") or ""),
                graded_passes=c.passes,
                graded_fails=c.fails,
                last_graded_at=c.last_graded_at,
                used_count=used,
                harm_count=harm,
                ready=ready,
                conflict_with=[str(x) for x in (r.get("conflict_with") or []) if x],
            )
        )
    page = out[: input.limit]
    if scope.narrowed:
        # A contradicting row outside the scope is not named, not even by its id.
        visible = await conflicts_repo.ids_in_scope(
            ch, input.org, input.namespace, [i for p in page for i in p.conflict_with], scope
        )
        for p in page:
            p.conflict_with = [i for i in p.conflict_with if i in visible]
    return MemoryProposalsOutput(proposals=page, total=len(rows), policy=policy)


async def _usage_counts(
    ch: Any, org: str, namespace: str, memory_ids: list[str]
) -> dict[str, tuple[int, int]]:
    """(used, harm) per memory id from the usage totals; {} when unreadable
    (the listing never fails on a counter)."""
    if not memory_ids:
        return {}
    try:
        rows = await ch.query_all(
            """
            SELECT toString(memory_id) AS mid, sum(used_count) AS used, sum(harm_count) AS harm
            FROM loom.memory_usage_totals
            WHERE org = {org:String} AND namespace = {ns:String}
              AND memory_id IN {ids:Array(UUID)}
            GROUP BY memory_id
            """,
            params={"org": org, "ns": namespace, "ids": memory_ids},
        )
    except Exception as e:  # noqa: BLE001 — proposals list without usage
        degradations.partial("memory.proposals", "usage_unread", e)
        log.warning("memory.proposals: usage counts unreadable for %s: %s", namespace, e)
        return {}
    return {str(r["mid"]): (int(r.get("used") or 0), int(r.get("harm") or 0)) for r in rows}


async def handle_memory_proposal_decide(
    input: MemoryProposalDecideInput,
) -> MemoryProposalDecideOutput:
    from server.memory.app import proposals as _p
    from server.memory.app.provenance import writer_actor

    results = await _p.decide(
        input.org,
        input.namespace,
        list(input.memory_keys),
        input.decision,
        actor=writer_actor() or "-",
        reason=input.reason,
        approved_sha256=input.approved_sha256,
    )
    # The Review queue badge counts the proposals: its cached counts are stale now.
    forget_review_counts(input.org, input.namespace)
    return MemoryProposalDecideOutput(
        decided=sum(1 for r in results if r.decided),
        results=[
            MemoryProposalDecision(
                memory_key=r.memory_key, decided=r.decided, status=r.status, reason=r.reason
            )
            for r in results
        ],
    )
