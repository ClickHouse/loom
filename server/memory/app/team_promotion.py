"""Evaluate a team's explicit publication rule without reading a member's source."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import server.memory.store as memory
from server.core import leases, pg
from server.core.ch import decision_reads, sequential_reads
from server.core.hashing import sha256_value
from server.memory.app import curator_gates
from server.memory.app.search import pg_validation
from server.memory.domain import copy_rules, proposal_review, team_contribution, trust
from server.memory.domain.delete_marks import copy_rule_trace
from server.memory.domain.proposal_policy import TeamPromotion
from server.memory.store import copy_rules as stored_rules
from server.memory.store import proposals, review_gate, usage
from server.settings import settings


async def permitted(org: str, namespace: str, ch: Any) -> bool:
    """An unread or stricter rule always leaves the decision with a person."""
    if (
        not settings.auth_actually_required()
        or not await curator_gates.mode_on(org, namespace)
        or await curator_gates.served(org, namespace) != curator_gates.OPEN
    ):
        return False
    rules = (await review_gate.read(ch, org, [namespace]))[namespace]
    return not (rules.review or rules.writer_proposals or rules.protection)


async def _consents(org: str, namespace: str, ch: Any) -> set[tuple[str, str, str]]:
    """An ordinary copy rule or an earlier revision cannot opt a member in."""
    rules = await stored_rules.list_live(org, namespace, copy_rules.MAX_RULES, ch=ch)
    consent = set()
    for row in rules:
        conditions, readable = copy_rules.stored_conditions(row["conditions"])
        if (
            row["enabled"]
            and readable
            and {team_contribution.SHARE, team_contribution.PUBLISH}
            <= set(conditions.get("tags_all", []))
        ):
            consent.add(
                (
                    copy_rule_trace(row["rule_id"], row["revision"]),
                    row["from_namespace"],
                    row["owner"],
                )
            )
    return consent


async def _supported(org: str, namespace: str, rows: list[Any], ch: Any) -> set[str]:
    """Read consent and harm per copy at selection and again under the rule claim."""
    from server.memory.app import run_feedback

    if not await run_feedback.labels_landed("run.grade"):
        return set()
    consent = await _consents(org, namespace, ch)
    used = await usage.usage_totals_of(org, [(r.namespace, r.memory_id) for r in rows], ch=ch)
    return {
        r.memory_id
        for r in rows
        if (r.source_trace, r.cross_promoted_from_namespace, trust.subject_of(r.actor)) in consent
        and not used.get((r.namespace, r.memory_id), (0, 0, 0))[1]
    }


async def _groups(org: str, namespace: str, hashes: list[str], ch: Any) -> dict[str, list[str]]:
    if pg.enabled():
        # A parked delivery may hold another copy that rules out publication. Every copy
        # decides, whoever reads it, so every revision is waited for.
        await pg_validation.admit_review_rows(org, [namespace])
    return await proposals.promotion_groups(ch, org, namespace, hashes)


async def candidates(
    org: str,
    namespace: str,
    rule: TeamPromotion,
    heads: list[dict[str, Any]],
    ready: set[str],
    ch: Any,
    *,
    page: dict[str, int] | None = None,
) -> dict[str, list[Any]]:
    """One canonical key per identical fact. Every supporting copy must qualify.

    Bind the grade to the version that supplied its text floor. A second copy
    from the same account or source does not add an independent contribution.
    """
    by_key = {str(h["memory_key"]): h for h in heads if h["memory_key"] in ready}
    if not by_key or len(heads) > settings.memory_proposals_scan_cap:
        return {}
    hashes = sorted(
        {h["content_sha256"] for h in by_key.values() if trust.hash_is_set(h["content_sha256"])}
    )
    with decision_reads(), sequential_reads():
        if not await permitted(org, namespace, ch):
            return {}
        groups = await _groups(org, namespace, hashes, ch)
        cap = settings.memory_proposals_scan_cap
        # A grade can name several groups. Admit whole groups up to the read budget.
        keys: list[str] = []
        for members in sorted(groups.values()):
            if not members or members[0] not in by_key:
                continue
            # An untagged sibling holds its own group without displacing the next.
            if page is not None and page.get(members[0]) != len(members):
                continue
            if len(keys) + len(members) <= cap:
                keys.extend(members)
        if not keys:
            return {}
        current = await memory.pending_heads_by_keys(
            org, namespace, keys, cap=cap, unambiguous_only=True, every_row=True, ch=ch
        )
        if len(current) > cap:
            return {}
        whole = await memory.whole_rows(org, namespace, current, every_row=True, ch=ch)
        supported = await _supported(org, namespace, list(whole.values()), ch)

    valid = {
        row.memory_key: row
        for row in whole.values()
        if team_contribution.qualifies(row, rule) and row.memory_id in supported
    }
    selected = {}
    for digest, members in groups.items():
        if not members or members[0] not in by_key or any(k not in valid for k in members):
            continue
        key = members[0]
        first = valid[key]
        head = by_key[key]
        if (first.memory_id, first.version) != (str(head["memory_id"]), int(head["version"])):
            continue
        rows = [valid[k] for k in members]
        if any(r.content_sha256 != digest or sha256_value(r.value) != digest for r in rows):
            continue
        pairs = ((trust.fold_principal(r.actor), r.cross_promoted_from_namespace) for r in rows)
        if team_contribution.enough_contributors(pairs, rule.min_contributors):
            selected[key] = rows
    return selected


@asynccontextmanager
async def publication(
    org: str, namespace: str, groups: dict[str, list[Any]] | None, ch: Any
) -> AsyncIterator[dict[Any, Any] | None]:
    """Keep all supporting heads and member consents valid through the write."""
    if groups is None:
        yield {}
        return

    async with leases.holding(copy_rules.rules_claim(org, namespace), ttl_s=60) as held:
        with decision_reads(), sequential_reads():
            if not held or not await permitted(org, namespace, ch):
                yield None
                return
            # A new key may already have published this text since selection.
            expected = {
                group[0].content_sha256: [r.memory_key for r in group] for group in groups.values()
            }
            if await _groups(org, namespace, sorted(expected), ch) != expected:
                yield None
                return
            rows = [r for group in groups.values() for r in group]
            # A different text under the same key is invisible to the hash lookup.
            ids = {r.memory_key: str(r.memory_id) for r in rows}
            current = await memory.pending_heads_by_keys(
                org,
                namespace,
                sorted(ids),
                cap=len(ids),
                unambiguous_only=True,
                every_row=True,
                ch=ch,
            )
            if {h["memory_key"]: str(h["memory_id"]) for h in current} != ids:
                yield None
                return
            supported = await _supported(org, namespace, rows, ch)
        if any(r.memory_id not in supported for r in rows):
            yield None
            return
        with proposal_review.automatic():
            yield {memory.identity_key(r): r for group in groups.values() for r in group[1:]}
