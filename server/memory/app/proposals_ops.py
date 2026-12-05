"""Handlers for memory.proposals and memory.proposal_decide."""

from __future__ import annotations

import logging
from typing import Any

from server.core import ch_params
from server.core.ch import get_client
from server.core.errors import ValidationError
from server.core.hashing import hash_text
from server.identity.app.request_scope import request_scope
from server.memory.api.models_proposals import (
    MemoryProposal,
    MemoryProposalDecideInput,
    MemoryProposalDecideOutput,
    MemoryProposalDecision,
    MemoryProposalsInput,
    MemoryProposalsOutput,
)
from server.memory.app.conflicts_ops import forget_review_counts
from server.memory.store import proposals as proposals_repo
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)


def _asked_keys(input: MemoryProposalsInput) -> list[str]:
    """The distinct keys the caller named, in one order whatever order they came in."""
    return sorted(set(input.memory_keys))


async def handle_memory_proposals(input: MemoryProposalsInput) -> MemoryProposalsOutput:
    from server.memory.app import proposals as _p
    from server.memory.store import conflicts as conflicts_repo

    # Checked here, after the namespace grant, so a caller outside it is refused first.
    if input.count_only and input.only:
        raise ValidationError("count_only counts every pending proposal; leave `only` empty")
    # The keys travel as one bound parameter, which ClickHouse refuses past its field limit.
    asked_keys = _asked_keys(input)
    if not ch_params.fits(asked_keys):
        raise ValidationError("memory_keys is too long for one read; send fewer or shorter keys")
    ch = get_client()
    scope = request_scope()
    if input.count_only:
        return MemoryProposalsOutput(
            total=await proposals_repo.count_pending(
                ch,
                input.org,
                input.namespace,
                prefix=input.prefix,
                tags=input.tags,
                keys=asked_keys,
                scope=scope,
            ),
            policy=await _p.policy_for(input.org, input.namespace, ch=ch),
        )
    rows = await proposals_repo.locate_pending(
        ch,
        input.org,
        input.namespace,
        prefix=input.prefix,
        tags=input.tags,
        keys=asked_keys,
        scope=scope,
        cap=settings.memory_proposals_scan_cap,
    )
    policy = await _p.policy_for(input.org, input.namespace, ch=ch)
    keys = [str(r["memory_key"]) for r in rows]
    counts = await _p.graded_counts(ch, input.org, input.namespace, keys, scope)
    usage = await _usage_counts(ch, input.org, input.namespace, [str(r["mid"]) for r in rows])
    # Each proposal beside the version its row was located at.
    out: list[tuple[MemoryProposal, int]] = []
    for r in rows:
        key, mid = str(r["memory_key"]), str(r["mid"])
        c = counts.get(key, _p.GradedCounts())
        ready = _p.policy_verdict(policy, c) or ""
        if input.only == "ready" and not ready:
            continue
        used, harm = usage.get(mid, (0, 0))
        sensitivity = str(r.get("sensitivity") or "")
        proposal = MemoryProposal(
            memory_key=key,
            memory_id=mid,
            # A short secret's hash can be guessed, and this read leaves no audit row.
            content_sha256="" if sensitivity == "high" else hash_text(r.get("content_sha256")),
            agent=str(r.get("agent") or ""),
            actor=str(r.get("actor") or ""),
            memory_type=str(r.get("memory_type") or ""),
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
        out.append((proposal, int(r["version"])))
    kept = out[: input.limit]
    # The text is read for the rows this answer returns; a high value is readable by key
    # only, so its row is never named.
    previews = await proposals_repo.fetch_previews(
        ch,
        input.org,
        input.namespace,
        [(p.memory_id, version) for p, version in kept if p.sensitivity != "high"],
        scope,
    )
    page: list[MemoryProposal] = []
    for p, version in kept:
        p.value_preview = previews.get((p.memory_id, version), "")
        page.append(p)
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
