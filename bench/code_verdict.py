"""Check a frozen code study against cost, time and blinded answer criteria offline."""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict
from pathlib import Path
from statistics import mean, median
from typing import Annotated

from pydantic import Field, StrictBool

from bench.bootstrap import bootstrap_statistic
from bench.code_billing import Statement, attempts, join
from bench.code_clients import Frozen, Method, Ranking, check_ranking
from bench.code_cost import Row, _loom_code, report
from bench.code_retrieval import ranking_work
from bench.sdk_issue_resolution import digest

Pair = tuple[Row, Row]
Sample = Sequence[Pair]
Metric = Callable[[Sample], float | None]
# Seven statistics per comparator, one shipped cost guard and four site estimates.
_ALPHA = 0.05 / 19


class Design(Frozen):
    """Freeze these choices alongside the launcher plan, before observing outcomes."""

    plan_digest: str = Field(min_length=1)
    min_repositories: Annotated[int, Field(strict=True, ge=2)]
    rubric: dict[str, list[str]]


class Card(Frozen):
    attempt: str
    blinded: StrictBool
    claims: dict[str, StrictBool]
    unsupported: Annotated[int, Field(strict=True, ge=0)]


def _check(plan: Row, design: Design, rows: list[Row]) -> dict[tuple[str, int], Row]:
    if digest(plan) != design.plan_digest:
        raise ValueError("assignment plan differs from preregistration")
    cells = plan["cells"]
    expected = {c["attempt"]: c for c in cells}
    if not cells or len(expected) != len(cells):
        raise ValueError("missing or duplicate assignment")
    if len(rows) != len(cells) or {r["attempt"] for r in rows} != expected.keys():
        raise ValueError("every assignment needs a receipt")
    groups: dict[tuple[str, int], Row] = {}
    repos: dict[str, str] = {}
    for r in rows:
        key, arm = (r["task"], r["repetition"]), r["arm"]
        assignment = expected[r["attempt"]]
        check_ranking(assignment, r)
        if (
            r.get("protocol") != plan["protocol"]
            or not r["protocol"]
            or any(r.get(k) != v for k, v in assignment.items())
            or digest([r["protocol"], *key, arm]) != r["attempt"]
        ):
            raise ValueError("receipt differs from preregistration")
        repo = r.get("repository")
        if not isinstance(repo, str) or not repo.strip() or repos.setdefault(key[0], repo) != repo:
            raise ValueError("missing or inconsistent repository")
        cell = groups.setdefault(key, {})
        if arm in cell:
            raise ValueError("duplicate session")
        cell[arm] = r
    if repos.keys() != design.rubric.keys() or any(
        not keys or len(set(keys)) != len(keys) or any(not k.strip() for k in keys)
        for keys in design.rubric.values()
    ):
        raise ValueError("declare distinct required claims for every task")
    if any(not set("ADEF").issubset(cell) for cell in groups.values()):
        raise ValueError("each pair needs A, D, E and F")
    return groups


def _card_scores(rows: list[Row], cards: list[Card], design: Design) -> dict[str, Card]:
    by_id = {card.attempt: card for card in cards}
    if any(not card.blinded for card in cards):
        raise ValueError("unblinded scorecard")
    if len(by_id) != len(cards) or by_id.keys() - {r["attempt"] for r in rows}:
        raise ValueError("duplicate or unassigned scorecard")
    for r in rows:
        if card := by_id.get(r["attempt"]):
            if card.claims.keys() != set(design.rubric[r["task"]]):
                raise ValueError("score every prescribed claim, including omissions")
    return by_id


def _relative(left: float, right: float) -> float | None:
    return right / left - 1 if left > 0 else None


def _per_solve(rows: Sample, field: str) -> float | None:
    solves = [sum(pair[i]["resolved"] for pair in rows) for i in (0, 1)]
    if not all(solves):
        return None
    costs = [sum(pair[i][field] for pair in rows) / solves[i] for i in (0, 1)]
    return _relative(costs[0], costs[1])


def _time(rows: Sample, *, tail: bool) -> float | None:
    times = [
        sorted(pair[i]["elapsed_seconds"] for pair in rows if tail or pair[i]["resolved"])
        for i in (0, 1)
    ]
    if not all(times):
        return None
    a, b = [t[math.ceil(0.95 * len(t)) - 1] if tail else median(t) for t in times]
    return _relative(a, b)


def _difference(field: str) -> Metric:
    return lambda pairs: mean(b[field] - a[field] for a, b in pairs)


def _cost(rows: Sample) -> float | None:
    return _per_solve(rows, "task_dollars")


def _mean_change(rows: Sample) -> float | None:
    return _relative(
        sum(a["task_dollars"] for a, _ in rows), sum(b["task_dollars"] for _, b in rows)
    )


def _median_change(rows: Sample) -> float | None:
    if any(not a["task_dollars"] for a, _ in rows):
        return None
    return float(median(b["task_dollars"] / a["task_dollars"] - 1 for a, b in rows))


def _estimate(rows: Sample, stat: Metric, design: Design, draws: int) -> Row:
    clusters = [a["repository"] for a, _ in rows]
    if len(set(clusters)) < design.min_repositories:
        return {"reason": "too few repositories", "clusters": len(set(clusters)), "n": len(rows)}
    try:
        return asdict(bootstrap_statistic(rows, stat, clusters, resamples=draws, alpha=_ALPHA))
    except ValueError as exc:
        return {"reason": str(exc)}


def _eligible(rows: list[Row]) -> Counter[str]:
    gaps: Counter[str] = Counter()
    for r in rows:
        if r["arm"] not in {"A", "D", "E", "F"}:
            continue
        if (
            r.get("error")
            or r.get("grader_status") != "graded"
            or type(r.get("resolved")) is not bool
            or r.get("state") not in ("finished", "timeout", "client_error", "incomplete")
        ):
            gaps["ungraded or invalid assignment"] += 1
        if r["arm"] in ("D", "F") and r.get("index_verified") is not True:
            gaps["unknown index coverage"] += 1
        if r["arm"] == "F" and not any(
            _loom_code(t) for t in r.get("listed") or [] if isinstance(t, str)
        ):
            gaps["candidate code tools missing"] += 1
        if r.get("task_dollars") is None or not r.get("elapsed_seconds"):
            gaps["missing price or elapsed time"] += 1
        if type(r.get("known_site")) is not bool:
            gaps["unknown site cohort"] += 1
    return gaps


def _paired_quality(pairs: Sample, scores: dict[str, Card], design: Design) -> Row:
    """Check each task and repetition before gains elsewhere can offset a loss."""
    missing = []
    losses = []
    for control, candidate in pairs:
        a, b = control["attempt"], candidate["attempt"]
        lost_solve = control["resolved"] and not candidate["resolved"]
        change: Row = {"control": a, "candidate": b, "lost_solve": lost_solve}
        if a not in scores or b not in scores:
            missing.extend(key for key in (a, b) if key not in scores)
            if lost_solve:
                losses.append(change)
            continue
        before, after = scores[a], scores[b]
        # Use the frozen order so the report need not repeat the grader's text.
        lost = [
            i
            for i, claim in enumerate(design.rubric[control["task"]], 1)
            if before.claims[claim] and not after.claims[claim]
        ]
        extra = max(0, after.unsupported - before.unsupported)
        if lost_solve or lost or extra:
            losses.append(dict(change, lost_claims=lost, extra_unsupported=extra))
    return {
        "pairs": len(pairs),
        "missing_scorecards": missing,
        "losses": losses,
        "passed": not missing and not losses,
    }


def _contrast(pairs: Sample, design: Design, draws: int, scored: bool, shipped: bool) -> Row:
    def measure(stat: Metric) -> Row:
        return _estimate(pairs, stat, design, draws)

    cost = measure(_cost)
    if shipped:
        return {"cost_per_solve": cost, "no_cost_increase": cost.get("ub", math.inf) <= 0}
    solve = measure(_difference("resolved"))
    speed = measure(lambda rows: _time(rows, tail=False))
    tail = measure(lambda rows: _time(rows, tail=True))
    total = measure(lambda rows: _per_solve(rows, "elapsed_seconds"))
    correct: Row = measure(_difference("correct")) if scored else {"reason": "missing scorecards"}
    unsupported: Row = (
        measure(_difference("unsupported")) if scored else {"reason": "missing scorecards"}
    )
    return {
        "cost_per_solve": cost,
        "verified_seconds": speed,
        "p95_all_seconds": tail,
        "elapsed_per_solve": total,
        "solve_rate_difference": solve,
        "claim_accuracy_difference": correct,
        "unsupported_difference": unsupported,
        "lower_cost": cost.get("value", math.inf) <= -0.10 + 1e-12 and cost.get("ub", math.inf) < 0,
        "faster": speed.get("value", math.inf) <= -0.10 + 1e-12
        and speed.get("ub", math.inf) < 0
        and tail.get("ub", math.inf) <= 0.05 + 1e-12
        and total.get("ub", math.inf) <= 0,
        "better_answers": correct.get("value", -math.inf) >= 0.03 - 1e-12
        and correct.get("lb", -math.inf) > 0
        and unsupported.get("ub", math.inf) <= 0
        and solve.get("lb", -math.inf) > -0.01,
        "higher_solve_rate": solve.get("lb", -math.inf) > 0,
    }


class Search(Frozen):
    connectivity: Method
    work: dict[str, Annotated[int, Field(strict=True, ge=0)]]


class Capture(Frozen):
    attempt: str
    complete: StrictBool
    searches: list[Search]


def _ranking(plan: Row, captures: list[Capture], gaps: Counter[str]) -> Row:
    expected = {
        cell["attempt"]: Ranking.model_validate(cell.get("candidate_search", {}))
        for cell in plan["cells"]
        if cell["arm"] == "F"
    }
    selected = next(iter(expected.values()))
    if any(policy != selected for policy in expected.values()):
        raise ValueError("mixed candidate ranking policies")
    if not selected.selected:
        if captures:
            raise ValueError("unexpected candidate search evidence")
        return {}
    seen: set[str] = set()
    graphs: Counter[str] = Counter()
    unused = 0
    for capture in captures:
        if capture.attempt not in expected or capture.attempt in seen:
            raise ValueError("foreign or duplicate candidate search capture")
        seen.add(capture.attempt)
        if not capture.complete:
            gaps["incomplete candidate search capture"] += 1
        elif not capture.searches:
            unused += 1
        for search in capture.searches:
            if search.connectivity not in ("off", selected.connectivity):
                raise ValueError("search differs from candidate policy")
            proof = ranking_work(search.connectivity, 0, search.work)
            graphs[proof["graph"]] += 1
    if missing := len(expected) - len(seen):
        gaps["missing candidate search capture"] += missing
    if selected.connectivity != "off" and not graphs["ran"]:
        gaps["no observed graph ranking with candidates"] += 1
    return dict(
        policy=selected.model_dump(),
        attempts=len(expected),
        unused=unused,
        graph_states=dict(graphs),
    )


def verdict(
    plan: Row,
    design: Design,
    rows: list[Row],
    cards: list[Card],
    *,
    draws: int = 10000,
    captures: list[Capture] | None = None,
) -> Row:
    groups = _check(plan, design, rows)
    scores = _card_scores(rows, cards, design)
    gaps = _eligible(rows)
    ranking = _ranking(plan, captures or [], gaps)
    reports = {a: report(rows, a, "F") for a in "ADE"}
    for arm, data in reports.items():
        if not data["treatment"]["verified"]:
            gaps[f"{arm} vs F treatment unverified"] += 1
    result: Row = {
        "protocol": plan["protocol"],
        "paired_reports": reports,
        "candidate_search": ranking,
        "blocked": dict(gaps),
        "interval_alpha": _ALPHA,
        "draws": draws,
        "criteria_met": False,
    }
    if gaps:
        return result
    estimates = {}
    quality = {}
    for arm in "ADE":
        pairs = []
        for key in sorted(groups):
            cell = groups[key]
            a, b = (cell[k].copy() for k in (arm, "F"))
            for r in (a, b):
                if card := scores.get(r["attempt"]):
                    r.update(correct=mean(card.claims.values()), unsupported=card.unsupported)
            pairs.append((a, b))
        quality[arm] = _paired_quality(pairs, scores, design)
        scored = not quality[arm]["missing_scorecards"]
        estimates[arm] = _contrast(pairs, design, draws, scored, arm == "D")
        if arm == "A":
            cohorts = {}
            for flag, name in [(True, "known"), (False, "remaining")]:
                cohort = [p for p in pairs if p[0]["known_site"] is flag]
                change = _estimate(cohort, _mean_change, design, draws)
                middle = _estimate(cohort, _median_change, design, draws)
                cohorts[name] = {
                    "mean_change": change,
                    "median_change": middle,
                    "passed": middle.get("value", math.inf) <= 0
                    and change.get("ub", math.inf) < 0.03 - 1e-12,
                }
            result["cohorts"] = cohorts
    result["estimates"] = estimates
    result["paired_quality"] = quality
    result["criteria_met"] = (
        all(check["passed"] for check in quality.values())
        and estimates["D"]["no_cost_increase"]
        and all(estimates[a][k] for a in "AE" for k in ("lower_cost", "faster", "better_answers"))
        and all(group["passed"] for group in result["cohorts"].values())
    )
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("run", "design", "ledger", "cards"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--searches", type=Path)
    args = parser.parse_args()
    plan = json.loads((args.run / "plan.json").read_bytes())
    design = Design.model_validate_json(args.design.read_bytes())
    if digest(plan) != design.plan_digest:
        raise ValueError("assignment plan differs from preregistration")
    bills = [Statement.model_validate_json(s) for s in args.ledger.read_bytes().splitlines()]
    scores = [Card.model_validate_json(s) for s in args.cards.read_bytes().splitlines()]
    captures = (
        [Capture.model_validate_json(line) for line in args.searches.read_bytes().splitlines()]
        if args.searches
        else []
    )
    decision = verdict(plan, design, join(attempts(args.run), bills), scores, captures=captures)
    print(json.dumps(decision, allow_nan=False, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
