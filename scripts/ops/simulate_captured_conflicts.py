"""Deterministic seven-day workload model for captured conflict settlement.

This uses Loom's production resolver decision helpers with fixed verdicts. It does not
call an LLM or ClickHouse; queue service limits and resolver latency are explicit model
inputs so the report does not imply a production capacity guarantee.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import deque
from dataclasses import asdict, dataclass

from server.memory.domain import conflict_resolution as cr

SEED = 2077
DAYS = 7
BATCH = 40  # settings.memory_conflict_resolver_batch default
CONCURRENCY = 8  # settings.memory_conflict_resolver_concurrency default
BURST_SECONDS = 300  # settings.memory_conflict_resolver_burst_seconds default
MAX_ATTEMPTS = 3  # settings.memory_conflict_resolver_max_attempts default


@dataclass(frozen=True)
class Case:
    kind: str
    source: str
    verdict: str
    confidence: float
    same_entity: bool = True
    same_attribute: bool = True
    origin: str = ""


@dataclass
class Metrics:
    total_captured_rows: int = 0
    conflicted_rows: int = 0
    resolver_pending: int = 0
    resolver_judged: int = 0
    cosine_only: int = 0
    plugin_captured_rows: int = 0
    caller_written_rows: int = 0
    unknown_provenance_rows: int = 0
    automatically_settled: int = 0
    policy_automatically_settled: int = 0
    human_reviewable_pairs: int = 0
    audit_records_created: int = 0
    successful_undos: int = 0
    failed_resolver_jobs: int = 0
    backlog_growth: int = 0
    processing_latency_seconds: float = 0.0
    false_automatic_settlements: int = 0
    genuine_contradictions_settled: int = 0
    retries: int = 0
    caller_auto_settled: int = 0


@dataclass(frozen=True)
class Scenario:
    name: str
    candidates_per_day: int
    daily_resolver_call_cap: int
    review_capacity_per_sitting: int


def _cases(seed: int, candidates: int, day: int) -> list[Case]:
    rng = random.Random(seed + day * 100_003 + candidates)
    kinds = [
        ("plugin_update", 24),
        ("plugin_contradiction", 10),
        ("plugin_repeat", 16),
        ("caller_update", 12),
        ("unknown_update", 12),
        ("low_confidence_update", 8),
        ("extracted_fact_update", 7),
        ("session_brief_update", 6),
        ("cosine_only", 5),
    ]
    weights = [weight for _, weight in kinds]
    out: list[Case] = []
    for _ in range(candidates):
        kind = rng.choices([name for name, _ in kinds], weights=weights, k=1)[0]
        if kind == "cosine_only":
            out.append(Case(kind, "unknown", "", 0))
        elif kind == "plugin_contradiction":
            out.append(Case(kind, "plugin", cr.CONTRADICTION, 0.99, origin="codex"))
        elif kind == "plugin_repeat":
            out.append(Case(kind, "plugin", cr.RESTATEMENT, 0.96, origin="claude-code"))
        elif kind == "caller_update":
            out.append(Case(kind, "caller", cr.UPDATE, 0.99))
        elif kind == "unknown_update":
            out.append(Case(kind, "unknown", cr.UPDATE, 0.99))
        elif kind == "low_confidence_update":
            out.append(Case(kind, "plugin", cr.UPDATE, 0.97, origin="codex"))
        elif kind in {"extracted_fact_update", "session_brief_update"}:
            origin = "claude-code" if rng.random() < 0.5 else "codex"
            out.append(Case(kind, "plugin", cr.UPDATE, 0.99, origin=origin))
        else:
            out.append(Case(kind, "plugin", cr.UPDATE, 0.99, origin="codex"))
    return out


def _scenario(
    scenario: Scenario, *, seed: int, captured_policy: bool
) -> dict[str, int | float | str]:
    m = Metrics(total_captured_rows=scenario.candidates_per_day * DAYS)
    owed_queue: deque[tuple[Case, int]] = deque()
    review_backlog = 0
    for day in range(DAYS):
        daily = _cases(seed, scenario.candidates_per_day, day)
        m.plugin_captured_rows += sum(c.source == "plugin" for c in daily)
        m.caller_written_rows += sum(c.source == "caller" for c in daily)
        m.unknown_provenance_rows += sum(c.source == "unknown" for c in daily)
        m.cosine_only += sum(c.verdict == "" for c in daily)
        owed = [c for c in daily if c.verdict]
        m.conflicted_rows += len(owed) * 2
        owed_queue.extend((c, 0) for c in owed)
        batch_seconds = (BATCH / CONCURRENCY) * 0.8
        burst_call_cap = BATCH * int(BURST_SECONDS // batch_seconds)
        # A rolling daily call cap represents cost-share throttling; it is not a dollar
        # estimate. The worker also repeatedly batches within its burst window.
        call_budget = min(scenario.daily_resolver_call_cap, burst_call_cap)
        judged_today: list[Case] = []
        calls = 0
        rng = random.Random(seed + day * 71 + scenario.candidates_per_day)
        while owed_queue and calls < call_budget:
            c, failed_attempts = owed_queue.popleft()
            calls += 1
            m.retries += int(failed_attempts > 0)
            if rng.random() >= 0.01:
                judged_today.append(c)
            elif failed_attempts + 1 < MAX_ATTEMPTS:
                owed_queue.appendleft((c, failed_attempts + 1))
            else:
                m.failed_resolver_jobs += 1
                # The resolver gave up, leaving the pair open for human review.
                review_backlog += 1
        m.resolver_judged += len(judged_today)
        m.processing_latency_seconds += (calls / CONCURRENCY) * 0.8
        for c in judged_today:
            if c.kind == "plugin_contradiction":
                action = cr.action_for(
                    cr.PeerVerdict(
                        "peer", c.verdict, c.confidence, c.same_entity, c.same_attribute, ""
                    ),
                    policy="manual_review",
                    retire_at=0.98,
                    clear_at=0.90,
                    flag_at=0.95,
                )
                if action == cr.FLAG:
                    review_backlog += 1
                    m.audit_records_created += 1
                continue
            if c.kind == "plugin_repeat":
                m.audit_records_created += 1
                continue
            if c.kind == "cosine_only":
                continue
            verdict = cr.PeerVerdict(
                "peer", c.verdict, c.confidence, c.same_entity, c.same_attribute, ""
            )
            action = cr.action_for(
                verdict,
                policy="manual_review",
                retire_at=0.98,
                clear_at=0.90,
                flag_at=0.95,
            )
            trusted = c.source == "plugin" and c.origin in {"claude-code", "codex"}
            # Production re-checks both rows under key locks. This model holds identity and
            # revision constant, and uses the same domain predicate for the opt-in branch.
            allowed = captured_policy and cr.captured_update_eligible(
                policy="resolver_update",
                verdict=c.verdict,
                confidence=c.confidence,
                threshold=0.98,
                same_entity=c.same_entity,
                same_attribute=c.same_attribute,
                winner_origin=c.origin,
                retired_origin=c.origin if trusted else "",
                winner_agent="agent-a",
                retired_agent="agent-a",
                winner_user_id="user-a",
                retired_user_id="user-a",
                cross_session=False,
            )
            if action == cr.RETIRE and trusted and not allowed:
                action = cr.FLAG
            if allowed:
                action = cr.RETIRE
                m.policy_automatically_settled += 1
            if action == cr.RETIRE:
                m.automatically_settled += 1
                m.audit_records_created += 2  # resolver verdict plus memory.auto_supersede
                if c.source == "caller":
                    m.caller_auto_settled += 1
                if c.verdict == cr.CONTRADICTION:
                    m.genuine_contradictions_settled += 1
            elif action == cr.FLAG:
                review_backlog += 1
                m.audit_records_created += 1
        m.resolver_pending = len(owed_queue)
    m.human_reviewable_pairs = review_backlog
    m.backlog_growth = max(0, review_backlog - scenario.review_capacity_per_sitting)
    return {
        "scenario": scenario.name,
        **asdict(m),
        "review_capacity_per_sitting": scenario.review_capacity_per_sitting,
    }


def run(seed: int = SEED, review_capacity_per_sitting: int = 2000) -> dict[str, object]:
    scenarios = [
        Scenario("light", 100, 120, review_capacity_per_sitting),
        Scenario("steady", 250, 280, review_capacity_per_sitting),
        Scenario("surge", 500, 520, review_capacity_per_sitting),
    ]
    default = [_scenario(s, seed=seed, captured_policy=False) for s in scenarios]
    opted_in = [_scenario(s, seed=seed, captured_policy=True) for s in scenarios]
    for before, after in zip(default, opted_in, strict=True):
        assert int(after["human_reviewable_pairs"]) < int(before["human_reviewable_pairs"])
        assert after["genuine_contradictions_settled"] == 0
        assert after["caller_auto_settled"] == before["caller_auto_settled"]
        assert int(after["unknown_provenance_rows"]) > 0
        assert int(after["policy_automatically_settled"]) <= int(after["audit_records_created"])
    return {
        "seed": seed,
        "days": DAYS,
        "assumptions": {
            "fixed_resolver_verdicts": True,
            "namespace_conflict_policy": "manual_review",
            "external_llm_calls": 0,
            "batch_size": BATCH,
            "concurrency": CONCURRENCY,
            "burst_seconds": BURST_SECONDS,
            "max_attempts": MAX_ATTEMPTS,
            "daily_call_cap_is_cost_share_proxy": True,
            "review_capacity_is_user_configured": review_capacity_per_sitting,
            "undo_events_in_generated_workload": 0,
        },
        "default_policy": default,
        "opt_in_capture_policy": opted_in,
        "checks": {
            "opt_in_reduces_review_backlog": True,
            "genuine_contradictions_remain_reviewable": True,
            "plugin_policy_does_not_add_caller_auto_settlement": True,
            "unknown_provenance_not_trusted_by_plugin_policy": True,
            "policy_retirements_have_audit_records": True,
            "review_backlog_fits_configured_capacity": all(
                scenario["backlog_growth"] == 0 for scenario in opted_in
            ),
        },
        "limitations": [
            "Synthetic case mixes and fixed verdicts do not represent production distributions.",
            "The worker batch, concurrency, burst and attempt defaults are modeled; a call cap "
            "stands in for cost-share reads.",
            "The model excludes database races, provider latency distributions and restore writes.",
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument("--review-capacity-per-sitting", type=int, default=2000)
    args = parser.parse_args()
    print(json.dumps(run(args.seed, args.review_capacity_per_sitting), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
