"""The paired verdict on a document-search ranking change: two reports of one
measurement, a baseline and a treatment arm, judged per query class on nDCG@10.

It reads two reports in the shape `bench/knowledge_retrieval.py --out` and
`bench/beir_knowledge.py --out` write: `instrument`, `params`, `settings`, `literal_ran`
(the queries whose literal passes ran) and `queries` rows with `id`, `metrics` and, when
present, `kind` and `cluster`. A row's class is its `kind`, else the report's dataset
(`instrument["dataset"]`), else `all`. The two reports must be one measurement (the same
`instrument`) and differ in the arm alone: a request knob both carry in `params`
(`--arm-field`), or a runtime setting changed between the two runs (`--arm-setting`),
whose value in force each run recorded in `settings` (the harness's `--setting NAME`).
Two runs of one arm are refused, so a setting that was not changed, or had not reached
the server, never passes as a treatment; two fusion weight values that serve the same
weights are one arm. A field arm that a report left out, or sent blank or null, is
refused too: that knob ran at the op's default. So is a setting arm the gate knows its
reports cannot measure (`unmeasurable`): the default reranker under a sent `rerank`; a
reranker's settings in runs that rerank nothing; its timeout under an operator endpoint,
which may carry its own; the rewrite switch, which a field arm measures; the rewrite
leg's model timeout; the fusion's weights and k in runs that rank by one leg; the bound
of the priors in runs whose `prefer` names neither `current` nor `authoritative`; the
recency half-life in runs whose `prefer` does not name `recent`, that rank by one leg, or
whose recorded fusion weights weigh the recency leg 0; and, once both runs recorded it, a
change of the fusion weights that moves only legs the runs do not fuse
(`unfused_weights`). It checks no other setting.

Per class the treatment is judged non-inferior by the paired bootstrap of each query's
nDCG@10 over the report's clusters (`bench._gate.paired_score_gate`): `pass` when the
95% lower bound of treatment minus baseline is above -3 points, `fail` when the upper
bound is below it, `unresolved` in between, and `withheld` when a query of the baseline
has no treatment row. A class of fewer than 300 queries, which the margin needs, is
always `unresolved`: the fixture of `knowledge_retrieval.py` is a smoke test, never
evidence. The exit code is 0 only when every class passes, 1 otherwise, 2 on a usage
error. It prints ids and figures only, no query text.

    PYTHONPATH=$PWD .venv/bin/python bench/retrieval_gate.py base.json treat.json \\
        --arm-setting search_fusion_weights
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

from bench._gate import Verdict, WithheldResult, paired_score_gate
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.memory.api.models_loom_search import SearchInput
from server.settings.catalog import parse_fusion_weights

# The nDCG@10 non-inferiority margin of a ranking change, in percentage points.
MARGIN_PP: Final = -3.0
# The queries per class the margin needs: their interval's half-width is about 2.3 points.
MIN_QUERIES: Final = 300
METRIC: Final = "ndcg@10"
# The setting that names the reranker a `search.query` request that leaves `rerank` out
# runs at.
QUERY_RERANK_SETTING: Final = "knowledge_search_rerank_default"
# The reranker timeout, which an operator endpoint's own `timeout_s`
# (`rerank_endpoint_options_json`) overrides; a builtin reranker has none of its own.
RERANKER_TIMEOUT_SETTING: Final = "knowledge_search_rerank_timeout_s"
# The settings only a reranked search reads.
RERANKER_SETTINGS: Final = frozenset(
    {
        "knowledge_search_rerank_top",
        "knowledge_search_rerank_excerpt_chars",
        RERANKER_TIMEOUT_SETTING,
    }
)
# The switch only a request for the rewrite leg (`rewrite: "on"`) reads.
REWRITE_SETTING: Final = "search_rewrite_enabled"
# The timeout of the rewrite leg's model call, which only that leg makes on a knowledge
# search.
REWRITE_TIMEOUT_SETTING: Final = "memory_search_hyde_timeout_s"
# The weight of each leg of a fused search, and the k of their reciprocal-rank fusion,
# which the recency leg of `prefer` `recent` reads too.
FUSION_WEIGHTS_SETTING: Final = "search_fusion_weights"
FUSION_K_SETTING: Final = "search_fusion_rrf_k"
# The bound of the priors of `prefer` `current` and `authoritative` (`PRIORS`).
PRIOR_BOOST_SETTING: Final = "search_prior_max_boost"
PRIORS: Final = ("current", "authoritative")
# The half-life of the recency leg of `prefer` `recent`.
RECENCY_HALF_LIFE_SETTING: Final = "search_prior_recent_half_life_days"


@dataclass(frozen=True, slots=True)
class ClassVerdict:
    """One query class's verdict, with each arm's mean and the paired interval in
    points; the figures are None for a withheld class."""

    kind: str
    n: int
    verdict: Verdict
    reason: str
    baseline: float | None
    treatment: float | None
    delta_pp: float | None
    lb_pp: float | None
    ub_pp: float | None

    def line(self) -> str:
        """`<kind> n=<n> baseline <mean> treatment <mean> Δ <delta> pp [<lb>, <ub>]
        <verdict>: <reason>`, the figures left out of a withheld class."""
        figures = ""
        if self.baseline is not None and self.treatment is not None:
            figures = (
                f" baseline {self.baseline:.3f} treatment {self.treatment:.3f}"
                f" Δ {self.delta_pp:+.2f} pp [{self.lb_pp:+.2f}, {self.ub_pp:+.2f}]"
            )
        return f"{self.kind} n={self.n}{figures} {self.verdict}: {self.reason}"


def _differ(
    baseline: Mapping[str, Any], treatment: Mapping[str, Any], part: str, arm: str | None = None
) -> list[str]:
    """The keys of `part` whose values the two reports hold apart, `arm` aside."""
    one, other = baseline.get(part, {}), treatment.get(part, {})
    return sorted(k for k in {*one, *other} if k != arm and one.get(k) != other.get(k))


def arm_values(
    baseline: Mapping[str, Any],
    treatment: Mapping[str, Any],
    *,
    arm_field: str | None = None,
    arm_setting: str | None = None,
) -> tuple[Any, Any]:
    """The arm's value in each report: its `params[arm_field]`, or the
    `settings[arm_setting]` its run recorded; None where the report holds none."""
    part, arm = ("params", arm_field) if arm_setting is None else ("settings", arm_setting)
    return baseline.get(part, {}).get(arm), treatment.get(part, {}).get(arm)


def served_default_reranker(value: str) -> str:
    """The reranker a recorded default (`QUERY_RERANK_SETTING`) names as the server serves
    it: stripped, and `none` when empty."""
    return value.strip() or "none"


def recorded_fusion_weights(value: Any) -> dict[str, float]:
    """The weights a report's recorded `FUSION_WEIGHTS_SETTING` serves, by leg, as the
    server parses them (`parse_fusion_weights`), without the legs it weighs 1, as it weighs
    a leg it does not name: {} when blank. SystemExit naming a value that is not the string
    `settings.list` serves, or one the server would refuse, as only a hand-edited report
    holds."""
    if not isinstance(value, str):
        raise SystemExit(
            f"a recorded {FUSION_WEIGHTS_SETTING} is not the string settings.list serves: {value!r}"
        )
    try:
        weights = parse_fusion_weights(value)
    except (ValueError, AttributeError) as e:
        # Bad JSON, an unknown leg or a weight out of range, or JSON that is no object.
        raise SystemExit(
            f"a recorded {FUSION_WEIGHTS_SETTING} is not one the server serves: {value!r} ({e})"
        ) from None
    return {leg: w for leg, w in weights.items() if w != 1}


def _as_served(value: Any, arm: str | None = None) -> Any:
    """A knob's or a recorded setting's value with a string stripped, as the server strips
    `rerank` and `knowledge_search_rerank_default`; a default reranker (`arm`
    `QUERY_RERANK_SETTING`) as `served_default_reranker` reads it, and fusion weights
    (`FUSION_WEIGHTS_SETTING`) as `recorded_fusion_weights` does."""
    if arm == FUSION_WEIGHTS_SETTING:
        return recorded_fusion_weights(value)
    if not isinstance(value, str):
        return value
    if arm == QUERY_RERANK_SETTING:
        return served_default_reranker(value)
    return value.strip()


def _sides(baseline: bool, treatment: bool) -> str:
    """The reports a refusal names, so only the run that lacks the arm is repeated: "" when
    neither."""
    return " and ".join(
        side for side, hit in (("baseline", baseline), ("treatment", treatment)) if hit
    )


def _unnamed(value: Any) -> bool:
    """Whether a knob's value names nothing: null, or a string the server strips to
    nothing."""
    return _as_served(value) in (None, "")


def _ran_at(report: Mapping[str, Any], knob: str) -> Any:
    """The value of the request knob `knob` a report's requests ran at: the one its params
    sent, else the default of the op it searched (`instrument["op"]`, `knowledge.search`
    when unrecorded)."""
    params = report.get("params", {})
    if knob in params:
        return params[knob]
    op = report.get("instrument", {}).get("op", "knowledge.search")
    model = SearchInput if op == "search.query" else KnowledgeSearchInput
    return model.model_fields[knob].get_default(call_default_factory=True)


def _fused(report: Mapping[str, Any]) -> bool:
    """Whether a report's requests fuse legs, in hybrid mode or in semantic mode with the
    rewrite leg: otherwise every query ranks by one leg, the lexical or the vector one, and
    no exact-key or literal leg runs beside it, so no fusion weight or k is read, nor the
    recency leg, which a ranking of one leg serves off."""
    mode = _ran_at(report, "search_mode")
    return mode == "hybrid" or (mode == "semantic" and _ran_at(report, "rewrite") == "on")


# A condition of a run that fuses a leg: as a refusal names it, and whether a report meets
# it.
_Condition = tuple[str, Callable[[Mapping[str, Any]], bool]]
_HYBRID: Final[_Condition] = (
    "search_mode hybrid",
    lambda report: _ran_at(report, "search_mode") == "hybrid",
)


def _named_identifiers(report: Mapping[str, Any]) -> bool:
    """Whether a report's queries may name an identifier, the literal leg's last condition:
    false only when its knobs ran the literal passes (hybrid mode, `literal: "auto"`) and
    its `literal_ran`, the queries whose passes ran, is 0. Knobs that keep the passes off,
    or a report that does not record the count, show nothing about the queries."""
    ran = _ran_at(report, "search_mode") == "hybrid" and _ran_at(report, "literal") == "auto"
    return not ran or report.get("literal_ran") != 0


# The conditions of the runs that fuse each leg whose part in the fusion a report decides:
# only they read its weight. No document search fuses `live`.
LEG_RUNS: Final[dict[str, tuple[_Condition, ...]]] = {
    "lexical": (
        _HYBRID,
        # A lexical_weight of 0 scales the leg's weight to nothing.
        ("a lexical_weight above 0", lambda report: _ran_at(report, "lexical_weight") != 0),
    ),
    "keys": (_HYBRID,),
    "literal": (
        _HYBRID,
        ("--param literal=auto", lambda report: _ran_at(report, "literal") == "auto"),
        ("queries that name an identifier", _named_identifiers),
    ),
    "recency": (
        ("--param prefer naming recent", lambda report: "recent" in _ran_at(report, "prefer")),
    ),
    "rewrite": (
        (
            "--param rewrite=on, on a deployment that turns the leg on",
            lambda report: _ran_at(report, "rewrite") == "on",
        ),
    ),
}


def _unmet(report: Mapping[str, Any], leg: str) -> tuple[str, ...]:
    """The conditions of the runs that fuse `leg` (`LEG_RUNS`) that `report` does not
    meet, as a refusal names them."""
    return tuple(text for text, met in LEG_RUNS[leg] if not met(report))


def _unfused_legs(report: Mapping[str, Any]) -> set[str]:
    """The legs whose weight no request of a fused report (`_fused`) reads: `live`, which
    no document search fuses, and each leg of `LEG_RUNS` with a condition the report does
    not meet: its knobs, and for the literal leg the queries its `literal_ran` shows. A leg
    left out may still go unread, as the exact-key leg does when no query names a key."""
    return {"live"} | {leg for leg in LEG_RUNS if _unmet(report, leg)}


def unfused_weights(
    one: Any, other: Any, report: Mapping[str, Any], *, mode: str = ""
) -> str | None:
    """Why two runs like `report` cannot measure a change of
    `FUSION_WEIGHTS_SETTING` from the value `one` recorded to `other`, two values that
    serve other weights: every leg whose weight it changes is one their requests do not
    fuse (`_unfused_legs`). The runs that would measure it, if any; None when a leg it
    changes may be fused, or when the two serve the same weights. A run names only the
    conditions `report` does not already meet, and any one of the runs named is
    enough, so a run whose conditions hold another's is left out; `mode`, when set, is
    the search_mode every run named is asked for in. SystemExit naming a value the server
    would not serve (`recorded_fusion_weights`)."""
    a = recorded_fusion_weights(one)
    b = recorded_fusion_weights(other)
    changed = sorted(leg for leg in {*a, *b} if a.get(leg) != b.get(leg))
    if not changed or not set(changed) <= _unfused_legs(report):
        return None
    needs = list(dict.fromkeys(_unmet(report, leg) for leg in changed if leg in LEG_RUNS))
    runs = [" and ".join(need) for need in needs if not any(set(n) < set(need) for n in needs)]
    why = f"they change only legs their requests do not fuse ({', '.join(changed)})"
    if not runs:
        return f"{why}: no document search fuses live, so no harness run measures it"
    rerun = f"run each arm in search_mode {mode} with" if mode else "run each arm with"
    if len(runs) == 1:
        return f"{why}: {rerun} {runs[0]}"
    return f"{why}: {rerun} one of: {'; '.join(runs)}"


def unmeasurable(
    setting: str, report: Mapping[str, Any], values: tuple[Any, Any] | None
) -> str | None:
    """Why two of the harness's reports with `report`'s params, recorded settings and
    `literal_ran` cannot measure the runtime setting `setting`, and what would measure
    it, if anything; None when the gate knows no reason. A `knowledge.search` report
    always sends `rerank` (`none` for an arm that leaves it out), and a `search.query`
    report records the default reranker its requests that leave `rerank` out ran at. A
    run whose `rewrite: "on"` is served off fails in the harness, so no pair of its
    reports that reads the rewrite switch holds two values of it, and no report holds a
    rewrite model call its timeout cut off. The priors and the recency leg apply only as
    a request's `prefer` asks (`hit_priors.apply_priors`); the fusion's weights and k,
    and the recency leg, only in a fused ranking (`_fused`, `hit_priors.served`); and
    the recency leg's half-life only under a recency weight above 0, which scales its
    term. A run of one leg that asks for `prefer` `recent` fails in the harness, which
    refuses a preference served off, so for the half-life the one-leg condition guards a
    hand-built report, and otherwise names what a rerun that asks for `recent` also
    needs. Each refusal names every condition the recorded params, settings and
    `literal_ran` show unmet, so the rerun it asks for is not refused in turn. `values`,
    the arm's two recorded values when both runs recorded it, let it refuse fusion
    weights that change only legs the runs do not fuse (`unfused_weights`), and in a
    ranking of one leg name the runs that a hybrid ranking would still need."""
    params = report.get("params", {})
    named = params.get("rerank", report.get("settings", {}).get(QUERY_RERANK_SETTING))
    # A sent rerank is never empty (the harness refuses one), so this reads it as sent.
    reranker = served_default_reranker(named) if isinstance(named, str) else named
    if setting == QUERY_RERANK_SETTING and "rerank" in params:
        return (
            "they send rerank, which overrides it: run each arm on --op search.query without"
            " --param rerank"
        )
    if setting in RERANKER_SETTINGS and reranker == "none":
        return "they rerank nothing, and only a reranked search reads it: run each arm with" + (
            " --param rerank naming a builtin reranker"
            if setting == RERANKER_TIMEOUT_SETTING
            else " --param rerank=NAME"
        )
    if (
        setting == RERANKER_TIMEOUT_SETTING
        and isinstance(reranker, str)
        and not reranker.startswith("builtin:")
    ):
        return (
            f"their reranker {reranker!r} is an operator endpoint, whose own timeout_s, if"
            " set (rerank_endpoint_options_json), overrides it and is not recorded: run each"
            " arm with a builtin reranker"
        )
    if setting == REWRITE_SETTING:
        return (
            "only a request for the rewrite leg reads it, and a run whose leg is served off"
            " fails: measure the leg as a field arm, --arm-field rewrite, on a deployment that"
            " turns it on"
        )
    if setting == REWRITE_TIMEOUT_SETTING:
        return (
            "on a document search only the rewrite leg's model call reads it, and a call it cuts"
            " off gives no answer, so the leg is served off and the run fails: no harness run"
            " measures it"
        )
    if setting in (FUSION_WEIGHTS_SETTING, FUSION_K_SETTING) and not _fused(report):
        why = "their requests rank by one leg, and only a fused ranking reads it"
        # A run of one leg runs no literal pass, so its `literal_ran` says nothing of what
        # a hybrid run's queries would.
        hybrid = {**report, "params": {**params, "search_mode": "hybrid"}, "literal_ran": None}
        if (
            setting == FUSION_WEIGHTS_SETTING
            and values
            and (more := unfused_weights(*values, hybrid, mode="hybrid"))
        ):
            return f"{why}, and in search_mode hybrid {more}"
        return f"{why}: run each arm in search_mode hybrid, the default"
    if setting == FUSION_WEIGHTS_SETTING and values and (more := unfused_weights(*values, report)):
        return more
    prefer = _ran_at(report, "prefer")
    if setting == PRIOR_BOOST_SETTING and not any(p in prefer for p in PRIORS):
        return (
            "it bounds the priors of prefer current and authoritative, which their requests do"
            " not ask for: run each arm with --param prefer naming current or authoritative,"
            " over documents that a source grade, a replacement or an archive tells apart"
        )
    if setting == RECENCY_HALF_LIFE_SETTING:
        recorded = report.get("settings", {})
        weighed = FUSION_WEIGHTS_SETTING not in recorded or (
            recorded_fusion_weights(recorded[FUSION_WEIGHTS_SETTING]).get("recency", 1.0) > 0
        )
        unmet = [
            (lack, fix)
            for lack, fix, met in (
                (
                    "their requests do not ask for it",
                    "--param prefer naming recent",
                    "recent" in prefer,
                ),
                ("their requests rank by one leg", "search_mode hybrid", _fused(report)),
                (
                    f"their recorded {FUSION_WEIGHTS_SETTING} weighs the leg 0",
                    "a recency weight above 0",
                    weighed,
                ),
            )
            if not met
        ]
        if unmet:
            return (
                "only the recency leg of prefer recent reads it, in a fused ranking under a"
                f" recency weight above 0, and {'; '.join(lack for lack, _ in unmet)}: run each"
                f" arm with {' and '.join(fix for _, fix in unmet)}, over passages of different"
                " ages"
            )
    return None


def check_pair(
    baseline: Mapping[str, Any],
    treatment: Mapping[str, Any],
    *,
    arm_field: str | None = None,
    arm_setting: str | None = None,
) -> None:
    """Refuse (SystemExit naming the field) two reports that are not one measurement or
    differ in more than their one arm, a request knob (`arm_field`) or a runtime setting
    (`arm_setting`): `params` or recorded `settings` that differ on another key
    (compared as recorded); an arm that holds one value in both as served (`_as_served`);
    a report that names no value for the arm; a setting the gate knows the reports cannot
    measure (`unmeasurable`), or, once both recorded them, fusion weights that change only
    legs the runs do not fuse (`unfused_weights`). A knob a report left out, or sent blank
    or null, ran at the op's default, which may be the other arm's value, and a setting
    it did not record cannot be shown to have run."""
    if (arm_field is None) == (arm_setting is None):
        raise ValueError("one arm: a field or a setting")
    differ = _differ(baseline, treatment, "instrument")
    if differ:
        raise SystemExit(f"not one measurement: they differ on {', '.join(differ)}")
    for part, arm in (("params", arm_field), ("settings", arm_setting)):
        differ = _differ(baseline, treatment, part, arm)
        if differ:
            raise SystemExit(f"the arms differ in more than their arm: on {', '.join(differ)}")
    one, other = arm_values(baseline, treatment, arm_field=arm_field, arm_setting=arm_setting)
    if arm_setting is not None:
        recorded = all(arm_setting in r.get("settings", {}) for r in (baseline, treatment))
        # The params, and the settings outside the arm, are equal, so the baseline speaks
        # for both, with `literal_ran` 0 only when both reports count 0; asked before a
        # missing record, so no run is repeated only to record a setting it cannot measure.
        neither_ran = all(r.get("literal_ran") == 0 for r in (baseline, treatment))
        speaks = {**baseline, "literal_ran": 0 if neither_ran else None}
        cannot = unmeasurable(arm_setting, speaks, (one, other) if recorded else None)
        # Two recorded values the server serves as one changed nothing: said with whatever
        # else the runs cannot measure, so the rerun it asks for is not refused in turn.
        if recorded and _as_served(one, arm_setting) == _as_served(other, arm_setting):
            raise SystemExit(
                f"the arms do not differ in {arm_setting}"
                + (f", and the reports cannot measure it: {cannot}" if cannot else "")
            )
        if cannot:
            raise SystemExit(f"the reports cannot measure {arm_setting}: {cannot}")
    if arm_field is not None:
        missing = _sides(_unnamed(one), _unnamed(other))
        why = (
            f"no {arm_field} value; run again with --param {arm_field}=VALUE, since a knob"
            " left out, blank or null runs at the op's default"
        )
    else:
        missing = _sides(
            arm_setting not in baseline.get("settings", {}),
            arm_setting not in treatment.get("settings", {}),
        )
        why = f"no recorded {arm_setting}; run again with --setting {arm_setting}"
    if missing:
        raise SystemExit(f"{missing}: {why}")
    if arm_field is not None and _as_served(one) == _as_served(other):
        raise SystemExit(f"the arms do not differ in {arm_field}")


def by_class(report: Mapping[str, Any]) -> dict[str, dict[str, Mapping[str, Any]]]:
    """The report's query rows by class, then by id."""
    fallback = str(report.get("instrument", {}).get("dataset") or "all")
    out: dict[str, dict[str, Mapping[str, Any]]] = {}
    for row in report.get("queries", []):
        out.setdefault(str(row.get("kind") or fallback), {})[str(row["id"])] = row
    return out


def gate(
    baseline: Mapping[str, Any],
    treatment: Mapping[str, Any],
    *,
    arm_field: str | None = None,
    arm_setting: str | None = None,
    metric: str = METRIC,
    margin_pp: float = MARGIN_PP,
    min_queries: int = MIN_QUERIES,
    seed: int = 7,
) -> list[ClassVerdict]:
    """Each class's verdict, in class order, after `check_pair`."""
    check_pair(baseline, treatment, arm_field=arm_field, arm_setting=arm_setting)
    base, treat = by_class(baseline), by_class(treatment)
    if set(base) != set(treat):
        raise SystemExit(f"the reports hold other classes: {sorted(base)} and {sorted(treat)}")
    out = []
    for kind in sorted(base):
        rows, other = base[kind], treat[kind]
        a = {q: [float(row["metrics"][metric])] for q, row in rows.items()}
        # A baseline query the treatment has no row for is unfinished: the pair is withheld.
        b = {q: [float(other[q]["metrics"][metric])] for q in rows if q in other}
        clusters = {q: str(row.get("cluster", q)) for q, row in rows.items()}
        result = paired_score_gate(
            a, b, judge=None, clusters=clusters, min_delta_pp=margin_pp, seed=seed, expected=list(a)
        )
        if isinstance(result, WithheldResult):
            out.append(ClassVerdict(kind, len(a), "withheld", result.reason, *(None,) * 5))
            continue
        verdict, reason = result.verdict, result.reason
        if result.n < min_queries:
            verdict = "unresolved"
            reason = (
                f"{result.n} queries, below the {min_queries} the {margin_pp:g}-point margin needs"
            )
        out.append(
            ClassVerdict(
                kind,
                result.n,
                verdict,
                reason,
                result.accuracy_a,
                result.accuracy_b,
                result.delta_pp,
                result.lb_pp,
                result.ub_pp,
            )
        )
    return out


def print_verdicts(
    verdicts: list[ClassVerdict], arm: str, metric: str = METRIC, margin_pp: float = MARGIN_PP
) -> bool:
    """Print the arm, each class's verdict and whether the default may change, which it may
    only when every class passes; returns that."""
    print(f"arm: {arm}, {metric} at a {margin_pp:g}-point margin")
    for verdict in verdicts:
        print(verdict.line())
    allowed = bool(verdicts) and all(v.verdict == "pass" for v in verdicts)
    print(f"default change: {'allowed' if allowed else 'not allowed'}")
    return allowed


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("baseline", type=Path, help="the baseline arm's report")
    ap.add_argument("treatment", type=Path, help="the treatment arm's report")
    arm = ap.add_mutually_exclusive_group(required=True)
    arm.add_argument("--arm-field", help="the request knob the arms differ in (`params`)")
    arm.add_argument("--arm-setting", help="the runtime setting changed between the two runs")
    ap.add_argument("--metric", default=METRIC, help=f"the per-query metric (default {METRIC})")
    ap.add_argument(
        "--margin-pp",
        type=float,
        default=MARGIN_PP,
        help=f"the non-inferiority margin in points (default {MARGIN_PP:g})",
    )
    ap.add_argument(
        "--min-queries",
        type=int,
        default=MIN_QUERIES,
        help=f"the queries a class needs for a verdict (default {MIN_QUERIES})",
    )
    ap.add_argument("--json", type=Path, help="write the verdicts here as JSON")
    args = ap.parse_args(argv)
    reports = [json.loads(p.read_text()) for p in (args.baseline, args.treatment)]
    verdicts = gate(
        *reports,
        arm_field=args.arm_field,
        arm_setting=args.arm_setting,
        metric=args.metric,
        margin_pp=args.margin_pp,
        min_queries=args.min_queries,
    )
    values = arm_values(*reports, arm_field=args.arm_field, arm_setting=args.arm_setting)
    arm_name = f"field {args.arm_field}" if args.arm_field else f"setting {args.arm_setting}"
    shown = " -> ".join(json.dumps(v) for v in values)
    allowed = print_verdicts(verdicts, f"{arm_name} {shown}", args.metric, args.margin_pp)
    if args.json:
        record = {
            "arm_field": args.arm_field,
            "arm_setting": args.arm_setting,
            "arm_values": list(values),
            "metric": args.metric,
            "margin_pp": args.margin_pp,
            "min_queries": args.min_queries,
            "classes": [asdict(v) for v in verdicts],
            "allowed": allowed,
        }
        args.json.write_text(json.dumps(record, indent=1) + "\n")
    return 0 if allowed else 1


if __name__ == "__main__":
    sys.exit(main())
