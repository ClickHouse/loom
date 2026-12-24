"""`bench/retrieval_gate.py` on reports built here: the verdict per query class, the size
a class needs for one, and the pairs it refuses as not one measurement or not one arm."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bench.retrieval_gate import LEG_RUNS, by_class, gate, main
from server.settings.catalog import FUSION_LEGS

INSTRUMENT = {"embedding_model": "acme-embed", "embedding_dim": 8, "fixture": "f1"}


def _report(
    scores: dict[str, float],
    *,
    kind: str | None = "prose",
    params: dict[str, Any] | None = None,
    instrument: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rows = []
    for q, score in scores.items():
        row: dict[str, Any] = {"id": q, "cluster": q, "metrics": {"ndcg@10": score}}
        if kind is not None:
            row["kind"] = kind
        rows.append(row)
    return {
        "instrument": instrument if instrument is not None else dict(INSTRUMENT),
        "params": params if params is not None else {"rerank": "off"},
        "settings": settings or {},
        "queries": rows,
    }


def _scores(n: int, value: float, prefix: str = "q") -> dict[str, float]:
    return {f"{prefix}{i}": value for i in range(n)}


def _arm(**params: Any) -> dict[str, Any]:
    return {"rerank": "off", **params}


def test_equal_arms_of_300_queries_pass() -> None:
    (verdict,) = gate(
        _report(_scores(300, 0.5)),
        _report(_scores(300, 0.5), params=_arm(rerank="on")),
        arm_field="rerank",
    )
    assert (verdict.kind, verdict.n, verdict.verdict, verdict.lb_pp) == ("prose", 300, "pass", 0.0)
    assert (verdict.baseline, verdict.treatment, verdict.delta_pp) == (0.5, 0.5, 0.0)


def test_a_treatment_ten_points_lower_fails() -> None:
    (verdict,) = gate(
        _report(_scores(300, 0.5)),
        _report(_scores(300, 0.4), params=_arm(rerank="on")),
        arm_field="rerank",
    )
    assert verdict.verdict == "fail"
    assert verdict.ub_pp is not None and verdict.ub_pp < -3


def test_a_class_below_300_queries_is_unresolved_whatever_its_interval() -> None:
    (verdict,) = gate(
        _report(_scores(299, 0.5)),
        _report(_scores(299, 0.5), params=_arm(rerank="on")),
        arm_field="rerank",
    )
    assert verdict.verdict == "unresolved"
    assert "299" in verdict.reason and "300" in verdict.reason


def test_a_query_the_treatment_did_not_score_withholds_the_class() -> None:
    treated = _scores(300, 0.5)
    del treated["q7"]
    (verdict,) = gate(
        _report(_scores(300, 0.5)), _report(treated, params=_arm(rerank="on")), arm_field="rerank"
    )
    assert (verdict.verdict, verdict.baseline, verdict.lb_pp) == ("withheld", None, None)
    assert "unfinished" in verdict.reason
    assert verdict.line().startswith("prose n=300 withheld: ")


def _two_classes(code_treatment: float) -> tuple[dict[str, Any], dict[str, Any]]:
    base, treat = _report(_scores(300, 0.5)), _report(_scores(300, 0.5), params=_arm(rerank="on"))
    base["queries"] += _report(_scores(300, 0.6, "c"), kind="code")["queries"]
    treat["queries"] += _report(_scores(300, code_treatment, "c"), kind="code")["queries"]
    return base, treat


@pytest.mark.parametrize(("code_treatment", "code"), [(0.6, 0), (0.4, 1)])
def test_a_default_change_is_allowed_only_when_every_class_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], code_treatment: float, code: int
) -> None:
    base, treat = _two_classes(code_treatment)
    paths = [tmp_path / "base.json", tmp_path / "treat.json"]
    for path, report in zip(paths, (base, treat), strict=True):
        path.write_text(json.dumps(report))
    out = tmp_path / "verdict.json"
    assert main([*map(str, paths), "--arm-field", "rerank", "--json", str(out)]) == code
    printed = capsys.readouterr().out.splitlines()
    assert printed[0] == 'arm: field rerank "off" -> "on", ndcg@10 at a -3-point margin'
    assert [line.split()[0] for line in printed[1:3]] == ["code", "prose"]
    assert printed[-1] == f"default change: {'allowed' if code == 0 else 'not allowed'}"
    record = json.loads(out.read_text())
    assert record["allowed"] is (code == 0)
    assert record["arm_values"] == ["off", "on"]
    assert [c["verdict"] for c in record["classes"]] == ["pass" if code == 0 else "fail", "pass"]


def test_an_arm_field_pair_differs_in_that_field_alone() -> None:
    base = _report(_scores(3, 0.5), params={"rerank": "off", "search_mode": "hybrid"})
    other = _report(_scores(3, 0.5), params={"rerank": "on", "search_mode": "lexical"})
    with pytest.raises(SystemExit, match="search_mode"):
        gate(base, other, arm_field="rerank")
    same = _report(_scores(3, 0.5), params={"rerank": "off", "search_mode": "hybrid"})
    with pytest.raises(SystemExit, match="do not differ in rerank"):
        gate(base, same, arm_field="rerank")
    # The server strips `rerank`, so a padded copy of the baseline's value is the same arm.
    padded = _report(_scores(3, 0.5), params={"rerank": "off ", "search_mode": "hybrid"})
    with pytest.raises(SystemExit, match="do not differ in rerank"):
        gate(base, padded, arm_field="rerank")
    moved = _report(_scores(3, 0.5), instrument={**INSTRUMENT, "embedding_dim": 16})
    with pytest.raises(SystemExit, match="not one measurement: they differ on embedding_dim"):
        gate(_report(_scores(3, 0.5)), moved, arm_field="rerank")


@pytest.mark.parametrize(
    ("arm", "named", "unnamed"),
    [
        pytest.param("literal", {"literal": "auto"}, {}, id="literal-left-out"),
        pytest.param("rerank", {"rerank": "builtin:openai"}, {"rerank": ""}, id="rerank-empty"),
        pytest.param("rerank", {"rerank": "builtin:openai"}, {"rerank": " "}, id="rerank-blank"),
        pytest.param(
            "min_similarity", {"min_similarity": 0.3}, {"min_similarity": None}, id="floor-null"
        ),
    ],
)
@pytest.mark.parametrize("side", ["baseline", "treatment", "baseline and treatment"])
def test_a_report_that_names_no_value_for_the_field_arm_is_refused(
    side: str, arm: str, named: dict[str, Any], unnamed: dict[str, Any]
) -> None:
    """Fails when a report that left the arm's knob out, or sent it blank or null, is
    judged: on `search.query` a left-out `literal`, a blank `rerank` and a null
    `min_similarity` run at the default, which may be the value the other arm named, so a
    treatment that changed nothing could pass. The refusal names each such report, so only
    its run is repeated."""
    sides = {
        "baseline": (unnamed, named),
        "treatment": (named, unnamed),
        "baseline and treatment": (unnamed, unnamed),
    }
    pair = [_report(_scores(300, 0.5), params=p) for p in sides[side]]
    with pytest.raises(SystemExit, match=f"^{side}: no {arm} value; run again with --param"):
        gate(*pair, arm_field=arm)


def test_two_reports_that_name_no_value_in_different_ways_are_refused() -> None:
    """Fails when a `rerank` left out and one sent empty count as two arms: both runs
    rank with the deployment's reranker on `search.query`, though the values differ."""
    pair = [_report(_scores(300, 0.5), params=p) for p in ({}, {"rerank": ""})]
    with pytest.raises(SystemExit, match="^baseline and treatment: no rerank value"):
        gate(*pair, arm_field="rerank")


@pytest.mark.parametrize(
    ("arm", "one", "other"),
    [
        pytest.param("min_similarity", 0, 0.3, id="floor-zero"),
        pytest.param("narrow_spans", False, True, id="false"),
        pytest.param("prefer", [], ["recent"], id="empty-list"),
    ],
)
def test_a_falsy_value_a_report_names_is_an_arm(arm: str, one: Any, other: Any) -> None:
    """Fails when a value a report named is refused for being falsy: `min_similarity` 0
    turns the floor off, `narrow_spans` false and `prefer` [] are values of their own, and
    each pair is judged."""
    (verdict,) = gate(
        _report(_scores(300, 0.5), params={arm: one}),
        _report(_scores(300, 0.5), params={arm: other}),
        arm_field=arm,
    )
    assert verdict.verdict == "pass"


WEIGHTS = "search_fusion_weights"


def _weights(value: str, **settings: Any) -> dict[str, Any]:
    return {WEIGHTS: value, **settings}


def test_a_setting_pair_runs_under_equal_params_and_records_two_values() -> None:
    """Fails when two runs of one setting value, or runs that do not record the setting,
    pass as a baseline and its treatment, or runs that differ in a request knob or in
    another recorded setting pair as one arm."""
    base = _report(_scores(300, 0.5), settings=_weights(""))
    treated = _report(_scores(300, 0.5), settings=_weights('{"lexical": 1.2}'))
    (verdict,) = gate(base, treated, arm_setting=WEIGHTS)
    assert verdict.verdict == "pass"
    with pytest.raises(SystemExit, match="literal"):
        gate(base, {**treated, "params": _arm(literal="auto")}, arm_setting=WEIGHTS)
    with pytest.raises(SystemExit, match="do not differ in search_fusion_weights"):
        gate(base, _report(_scores(300, 0.5), settings=_weights("")), arm_setting=WEIGHTS)
    with pytest.raises(SystemExit, match="^treatment: no recorded search_fusion_weights"):
        gate(base, _report(_scores(300, 0.5)), arm_setting=WEIGHTS)
    with pytest.raises(SystemExit, match="^baseline and treatment: no recorded"):
        gate(_report(_scores(300, 0.5)), _report(_scores(300, 0.5)), arm_setting=WEIGHTS)
    moved = _report(
        _scores(300, 0.5), settings=_weights('{"lexical": 1.2}', search_fusion_rrf_k=30)
    )
    with pytest.raises(SystemExit, match="search_fusion_rrf_k"):
        gate(base, moved, arm_setting=WEIGHTS)
    # The server serves an empty default reranker as none, so the two are one arm.
    setting = "knowledge_search_rerank_default"
    with pytest.raises(SystemExit, match=f"do not differ in {setting}"):
        gate(
            _report(_scores(300, 0.5), params={}, settings={setting: ""}),
            _report(_scores(300, 0.5), params={}, settings={setting: " none"}),
            arm_setting=setting,
        )
    # The server strips the default reranker's name, so a padded copy is the same arm.
    named, padded = ({setting: "builtin:openai"}, {setting: "builtin:openai "})
    with pytest.raises(SystemExit, match=f"do not differ in {setting}"):
        gate(
            _report(_scores(300, 0.5), params={}, settings=named),
            _report(_scores(300, 0.5), params={}, settings=padded),
            arm_setting=setting,
        )


# Each refusal's reason and the runs it names, matched to the end of the message.
RERANK_NOTHING = "they rerank nothing.*: run each arm with --param rerank=NAME$"
OPERATOR_ENDPOINT = (
    "'partner-rerank' is an operator endpoint.*: run each arm with a builtin reranker$"
)
RERANK_NOTHING_TIMEOUT = (
    "they rerank nothing.*: run each arm with --param rerank naming a builtin reranker$"
)
FIELD_ARM = "measure the leg as a field arm, --arm-field rewrite, on a deployment that turns it on$"
NO_RUN = "so the leg is served off and the run fails: no harness run measures it$"
ONE_LEG = "only a fused ranking reads it: run each arm in search_mode hybrid, the default$"
PRIORS_UNASKED = (
    "run each arm with --param prefer naming current or authoritative, over documents that a"
    " source grade, a replacement or an archive tells apart$"
)
RECENT_UNASKED = "run each arm with --param prefer naming recent, over passages of different ages$"
HALF_LIFE_ONE_LEG = (
    "above 0, and their requests rank by one leg: run each arm with search_mode hybrid, over"
    " passages of different ages$"
)
HALF_LIFE_ONE_LEG_UNASKED = (
    "above 0, and their requests do not ask for it; their requests rank by one leg: run each"
    " arm with --param prefer naming recent and search_mode hybrid, over passages of"
    " different ages$"
)
HALF_LIFE_UNWEIGHED = (
    "above 0, and their recorded search_fusion_weights weighs the leg 0: run each arm with a"
    " recency weight above 0, over passages of different ages$"
)
HALF_LIFE_NONE_MET = (
    "above 0, and their requests do not ask for it; their requests rank by one leg; their"
    " recorded search_fusion_weights weighs the leg 0: run each arm with --param prefer"
    " naming recent and search_mode hybrid and a recency weight above 0, over passages of"
    " different ages$"
)
HALF_LIFE_UNASKED_UNWEIGHED = (
    "above 0, and their requests do not ask for it; their recorded search_fusion_weights"
    " weighs the leg 0: run each arm with --param prefer naming recent and a recency weight"
    " above 0, over passages of different ages$"
)


@pytest.mark.parametrize(
    ("setting", "values", "params", "settings", "why"),
    [
        (
            "knowledge_search_rerank_default",
            ("", "builtin:openai"),
            {"rerank": "none"},
            {},
            "overrides it: run each arm on --op search.query without --param rerank$",
        ),
        ("knowledge_search_rerank_default", ("", "builtin:openai"), {}, {}, None),
        ("knowledge_search_rerank_top", (30, 60), {"rerank": "none"}, {}, RERANK_NOTHING),
        (
            "knowledge_search_rerank_top",
            (30, 60),
            {},
            {"knowledge_search_rerank_default": " "},
            RERANK_NOTHING,
        ),
        ("knowledge_search_rerank_top", (30, 60), {"rerank": "builtin:openai"}, {}, None),
        (
            "knowledge_search_rerank_excerpt_chars",
            (800, 1600),
            {},
            {"knowledge_search_rerank_default": "builtin:openai"},
            None,
        ),
        (
            "knowledge_search_rerank_timeout_s",
            (8.0, 2.0),
            {"rerank": "partner-rerank"},
            {},
            OPERATOR_ENDPOINT,
        ),
        (
            "knowledge_search_rerank_timeout_s",
            (8.0, 2.0),
            {},
            {"knowledge_search_rerank_default": "partner-rerank"},
            OPERATOR_ENDPOINT,
        ),
        ("knowledge_search_rerank_timeout_s", (8.0, 2.0), {"rerank": "builtin:cohere"}, {}, None),
        (
            "knowledge_search_rerank_timeout_s",
            (8.0, 2.0),
            {"rerank": "none"},
            {},
            RERANK_NOTHING_TIMEOUT,
        ),
        ("search_rewrite_enabled", (False, True), {"rerank": "none"}, {}, FIELD_ARM),
        ("search_rewrite_enabled", (False, True), {"rewrite": "on"}, {}, FIELD_ARM),
        ("memory_search_hyde_timeout_s", (5.0, 1.0), {"rerank": "none"}, {}, NO_RUN),
        ("memory_search_hyde_timeout_s", (5.0, 1.0), {"rewrite": "on"}, {}, NO_RUN),
        ("search_prior_max_boost", (0.1, 0.3), {"rerank": "none"}, {}, PRIORS_UNASKED),
        ("search_prior_max_boost", (0.1, 0.3), {"prefer": ["recent"]}, {}, PRIORS_UNASKED),
        ("search_prior_max_boost", (0.1, 0.3), {"prefer": ["current"]}, {}, None),
        (
            "search_prior_max_boost",
            (0.1, 0.3),
            {"prefer": ["authoritative"], "search_mode": "lexical"},
            {},
            None,
        ),
        (
            "search_prior_recent_half_life_days",
            (30.0, 7.0),
            {"prefer": ["current"]},
            {},
            RECENT_UNASKED,
        ),
        ("search_prior_recent_half_life_days", (30.0, 7.0), {"prefer": ["recent"]}, {}, None),
        (
            "search_prior_recent_half_life_days",
            (30.0, 7.0),
            {"prefer": ["recent"], "search_mode": "lexical"},
            {},
            HALF_LIFE_ONE_LEG,
        ),
        (
            "search_prior_recent_half_life_days",
            (30.0, 7.0),
            {"prefer": ["current"], "search_mode": "semantic"},
            {},
            HALF_LIFE_ONE_LEG_UNASKED,
        ),
        (
            "search_prior_recent_half_life_days",
            (30.0, 7.0),
            {"prefer": ["recent"], "search_mode": "semantic", "rewrite": "on"},
            {},
            None,
        ),
        (
            "search_prior_recent_half_life_days",
            (30.0, 7.0),
            {"prefer": ["recent"]},
            {"search_fusion_weights": '{"recency": 0}'},
            HALF_LIFE_UNWEIGHED,
        ),
        (
            "search_prior_recent_half_life_days",
            (30.0, 7.0),
            {"prefer": ["current"]},
            {"search_fusion_weights": '{"recency": 0}'},
            HALF_LIFE_UNASKED_UNWEIGHED,
        ),
        (
            "search_prior_recent_half_life_days",
            (30.0, 7.0),
            {"prefer": ["current"], "search_mode": "lexical"},
            {"search_fusion_weights": '{"recency": 0}'},
            HALF_LIFE_NONE_MET,
        ),
        (
            "search_prior_recent_half_life_days",
            (30.0, 7.0),
            {"prefer": ["recent"]},
            {"search_fusion_weights": '{"recency": 0.5}'},
            None,
        ),
        (
            "search_prior_recent_half_life_days",
            (30.0, 7.0),
            {"prefer": ["recent"]},
            {"search_fusion_weights": '{"lexical": 2}'},
            None,
        ),
        (
            "search_fusion_weights",
            ("", '{"lexical": 1.2}'),
            {"rerank": "none", "search_mode": "lexical"},
            {},
            ONE_LEG,
        ),
        ("search_fusion_rrf_k", (60, 30), {"search_mode": "semantic"}, {}, ONE_LEG),
        ("search_fusion_rrf_k", (60, 30), {"search_mode": "semantic", "rewrite": "on"}, {}, None),
        ("search_fusion_rrf_k", (60, 30), {"rerank": "none"}, {}, None),
    ],
    ids=[
        "default-sent",
        "default-left-out",
        "top-sent-none",
        "top-default-unset",
        "top-sent-named",
        "excerpt-default-set",
        "timeout-operator-endpoint",
        "timeout-operator-default",
        "timeout-builtin",
        "timeout-sent-none",
        "rewrite-not-asked",
        "rewrite-asked",
        "hyde-timeout-not-asked",
        "hyde-timeout-asked",
        "boost-prefer-left-out",
        "boost-prefer-recent",
        "boost-prefer-current",
        "boost-prefer-authoritative-one-leg",
        "half-life-prefer-current",
        "half-life-prefer-recent",
        "half-life-one-leg",
        "half-life-one-leg-prefer-current",
        "half-life-semantic-rewrite",
        "half-life-recency-weight-0",
        "half-life-prefer-current-recency-weight-0",
        "half-life-no-condition-met",
        "half-life-recency-weighed",
        "half-life-recency-unnamed",
        "weights-lexical-mode",
        "k-semantic-mode",
        "k-semantic-rewrite",
        "k-hybrid",
    ],
)
def test_a_setting_arm_the_reports_cannot_measure_is_refused(
    setting: str,
    values: tuple[Any, Any],
    params: dict[str, Any],
    settings: dict[str, Any],
    why: str | None,
) -> None:
    """Fails when two runs pass as an arm of a setting they cannot measure, so a treatment
    that changed nothing could pass: the default reranker under a sent `rerank`, a
    reranker's setting in runs that rerank nothing (sent `none`, or a `search.query` run
    whose recorded default is unset), its timeout under an operator endpoint, sent or the
    recorded default, which may set its own `timeout_s`, the rewrite switch, which a run
    served off fails on, so only a field arm measures it, the rewrite leg's model
    timeout, which no harness run measures, since a run whose call it cuts off fails, the
    bound of the priors when `prefer` names neither `current` nor `authoritative`, the
    fusion's weights and k in a ranking of one leg (lexical, or semantic without the
    rewrite leg), and the recency half-life when `prefer` does not name `recent`, in a
    ranking of one leg, which serves the recency leg off, or under a recorded recency
    weight of 0, which scales the leg's term to nothing, each of these unmet conditions
    named in one refusal. Runs that read the setting are judged, the priors' bound in a
    ranking of one leg included, and a refusal comes before the one that asks a run to
    record the setting, so no run is repeated for it."""
    reports = [
        _report(_scores(300, 0.5), params=params, settings={**settings, setting: v}) for v in values
    ]
    if why:
        refusal = f"^the reports cannot measure {setting}: .*{why}"
        with pytest.raises(SystemExit, match=refusal):
            gate(*reports, arm_setting=setting)
        unrecorded = [_report(_scores(300, 0.5), params=params, settings=settings)] * 2
        with pytest.raises(SystemExit, match=refusal):
            gate(*unrecorded, arm_setting=setting)
        return
    (verdict,) = gate(*reports, arm_setting=setting)
    assert verdict.verdict == "pass"


SEARCH_QUERY = {**INSTRUMENT, "op": "search.query"}


@pytest.mark.parametrize(
    ("values", "params", "instrument", "why"),
    [
        pytest.param(
            ("", '{"live": 2}'),
            {"rerank": "none"},
            INSTRUMENT,
            r"\(live\): no document search fuses live, so no harness run measures it$",
            id="live",
        ),
        pytest.param(
            ("", '{"recency": 2}'),
            {"rerank": "none", "prefer": ["current"]},
            INSTRUMENT,
            r"\(recency\): run each arm with --param prefer naming recent$",
            id="recency-not-asked",
        ),
        pytest.param(
            ('{"rewrite": 1}', '{"rewrite": 2, "live": 0}'),
            {"rerank": "none"},
            INSTRUMENT,
            r"\(live, rewrite\): run each arm with --param rewrite=on, on a deployment that"
            " turns the leg on$",
            id="rewrite-off-and-live",
        ),
        pytest.param(
            ("", '{"literal": 2}'),
            {"rerank": "none"},
            INSTRUMENT,
            r"\(literal\): run each arm with --param literal=auto$",
            id="literal-off-by-default",
        ),
        pytest.param(
            ('{"lexical": 1.2}', '{"lexical": 0.8}'),
            {"rerank": "none", "lexical_weight": 0},
            INSTRUMENT,
            r"\(lexical\): run each arm with a lexical_weight above 0$",
            id="lexical-scaled-to-nothing",
        ),
        pytest.param(
            ("", '{"lexical": 1.2}'),
            {"search_mode": "semantic", "rewrite": "on"},
            SEARCH_QUERY,
            r"\(lexical\): run each arm with search_mode hybrid$",
            id="lexical-semantic-rewrite",
        ),
        pytest.param(
            ("", '{"lexical": 1.2, "literal": 2}'),
            {"search_mode": "semantic", "rewrite": "on"},
            SEARCH_QUERY,
            r"\(lexical, literal\): run each arm with search_mode hybrid$",
            id="lexical-and-literal-need-one-condition",
        ),
        pytest.param(
            ("", '{"lexical": 1.2}'),
            {"search_mode": "semantic", "rewrite": "on", "lexical_weight": 0},
            SEARCH_QUERY,
            r"\(lexical\): run each arm with search_mode hybrid and a lexical_weight above 0$",
            id="lexical-needs-both-conditions",
        ),
        pytest.param(
            ("", '{"keys": 2, "literal": 2}'),
            {"search_mode": "semantic", "rewrite": "on"},
            INSTRUMENT,
            r"\(keys, literal\): run each arm with search_mode hybrid$",
            id="keys-and-literal-one-run-enough",
        ),
        pytest.param(
            ("", '{"literal": 2, "recency": 2}'),
            {"rerank": "none"},
            INSTRUMENT,
            r"\(literal, recency\): run each arm with one of: --param literal=auto; --param"
            " prefer naming recent$",
            id="literal-and-recency-either-run",
        ),
        pytest.param(
            ("", '{"recency": 2}'), {"prefer": ["recent"]}, INSTRUMENT, None, id="recency"
        ),
        pytest.param(("", '{"literal": 2}'), {}, SEARCH_QUERY, None, id="literal-auto-by-default"),
        pytest.param(("", '{"literal": 2}'), {"literal": "auto"}, INSTRUMENT, None, id="literal"),
        pytest.param(("", '{"rewrite": 2}'), {"rewrite": "on"}, INSTRUMENT, None, id="rewrite"),
        pytest.param(("", '{"keys": 2}'), {"rerank": "none"}, INSTRUMENT, None, id="keys"),
        pytest.param(
            ("", '{"live": 2, "lexical": 1.2}'), {"rerank": "none"}, INSTRUMENT, None, id="lexical"
        ),
        pytest.param(
            ("", '{"semantic": 2}'),
            {"search_mode": "semantic", "rewrite": "on"},
            INSTRUMENT,
            None,
            id="semantic-semantic-rewrite",
        ),
    ],
)
def test_a_weight_arm_that_changes_only_legs_the_runs_do_not_fuse_is_refused(
    values: tuple[str, str],
    params: dict[str, Any],
    instrument: dict[str, Any],
    why: str | None,
) -> None:
    """Fails when two runs pass as an arm of `search_fusion_weights` though every leg the
    change weighs is one their requests do not fuse, so no hit moved: `live`, which no
    document search fuses, recency without `prefer` `recent`, rewrite without `rewrite:
    "on"`, literal without `literal: "auto"` (the default of `search.query`, not of
    `knowledge.search`), lexical under a `lexical_weight` of 0 or outside hybrid mode. A
    change that weighs a leg the runs may fuse is judged. The refusal names only the
    conditions the runs do not already meet, and reads the two recorded values, so it comes
    after the one that asks a run to record the setting."""
    reports = [
        _report(_scores(300, 0.5), params=params, instrument=instrument, settings=_weights(v))
        for v in values
    ]
    if why:
        refusal = f"^the reports cannot measure {WEIGHTS}: they change only legs.* {why}"
        with pytest.raises(SystemExit, match=refusal):
            gate(*reports, arm_setting=WEIGHTS)
        unrecorded = _report(_scores(300, 0.5), params=params, instrument=instrument)
        with pytest.raises(SystemExit, match=f"^baseline: no recorded {WEIGHTS}"):
            gate(unrecorded, reports[1], arm_setting=WEIGHTS)
        return
    (verdict,) = gate(*reports, arm_setting=WEIGHTS)
    assert verdict.verdict == "pass"


@pytest.mark.parametrize(
    "values", [("", '{"lexical": 1}'), ('{"lexical": 1.2}', '{"keys": 1.0, "lexical":1.2}')]
)
def test_two_weight_values_that_serve_the_same_weights_are_one_arm(
    values: tuple[str, str],
) -> None:
    """Fails when two spellings of one set of weights pass as two arms: a leg not named
    weighs 1, so `""` and `{"lexical": 1}` fuse alike, and so do two objects that differ
    in spacing or in a leg weighed 1."""
    reports = [_report(_scores(300, 0.5), settings=_weights(v)) for v in values]
    with pytest.raises(SystemExit, match=f"^the arms do not differ in {WEIGHTS}$"):
        gate(*reports, arm_setting=WEIGHTS)


@pytest.mark.parametrize(
    ("record", "refusal"),
    [
        (None, "is not the string settings.list serves: None$"),
        ({"recency": 0}, "is not the string settings.list serves: {'recency': 0}$"),
        (
            '{"bogus": 1}',
            "is not one the server serves: '{\"bogus\": 1}' \\('bogus' is no fusion leg",
        ),
        ("null", "is not one the server serves: 'null' \\("),
    ],
    ids=["null", "object", "unknown-leg", "json-null"],
)
@pytest.mark.parametrize("arm", [WEIGHTS, "search_prior_recent_half_life_days"])
def test_a_weight_record_the_server_would_not_serve_is_refused_by_name(
    record: Any, refusal: str, arm: str
) -> None:
    """Fails when a report whose recorded weights the server would not serve, as only a
    hand-edited one holds, is judged or ends in a traceback, as the weights arm or as the
    recency weight a half-life arm reads: `settings.list` serves this setting as a string
    the server parsed."""
    if arm == WEIGHTS:
        settings = [{WEIGHTS: record}, {WEIGHTS: '{"lexical": 1.2}'}]
    else:
        settings = [{WEIGHTS: record, arm: v} for v in (30.0, 7.0)]
    reports = [
        _report(_scores(300, 0.5), params={"prefer": ["recent"]}, settings=one) for one in settings
    ]
    with pytest.raises(SystemExit, match=f"^a recorded {WEIGHTS} {refusal}"):
        gate(*reports, arm_setting=arm)


@pytest.mark.parametrize(
    ("setting", "values", "params", "why"),
    [
        (WEIGHTS, ("", '{"lexical": 1}'), {"search_mode": "lexical"}, ONE_LEG),
        ("search_fusion_rrf_k", (60, 60), {"search_mode": "lexical"}, ONE_LEG),
        ("memory_search_hyde_timeout_s", (5.0, 5.0), {}, NO_RUN),
        ("search_fusion_rrf_k", (60, 60), {}, None),
    ],
    ids=["weights-one-leg", "k-one-leg", "hyde-timeout", "k-hybrid"],
)
def test_runs_of_one_recorded_value_are_refused_with_what_they_cannot_measure(
    setting: str, values: tuple[Any, Any], params: dict[str, Any], why: str | None
) -> None:
    """Fails when two runs that recorded one value of a setting are refused for one reason
    alone though they also cannot measure it, so the rerun the refusal asks for is refused
    in turn for the other; a pair they can measure is refused as one arm alone."""
    reports = [_report(_scores(300, 0.5), params=params, settings={setting: v}) for v in values]
    same = f"^the arms do not differ in {setting}"
    refusal = f"{same}, and the reports cannot measure it: .*{why}" if why else f"{same}$"
    with pytest.raises(SystemExit, match=refusal):
        gate(*reports, arm_setting=setting)


@pytest.mark.parametrize(
    ("values", "params", "instrument", "why"),
    [
        (
            ("", '{"live": 2}'),
            {"search_mode": "lexical"},
            INSTRUMENT,
            r"\(live\): no document search fuses live, so no harness run measures it$",
        ),
        (
            ("", '{"literal": 2}'),
            {"search_mode": "lexical"},
            INSTRUMENT,
            r"\(literal\): run each arm in search_mode hybrid with --param literal=auto$",
        ),
        (("", '{"lexical": 2}'), {"search_mode": "lexical"}, INSTRUMENT, None),
        (
            ("", '{"rewrite": 2}'),
            {"search_mode": "semantic"},
            INSTRUMENT,
            r"\(rewrite\): run each arm in search_mode hybrid with --param rewrite=on, on a"
            " deployment that turns the leg on$",
        ),
        (("", '{"literal": 2}'), {"search_mode": "lexical"}, SEARCH_QUERY, None),
    ],
    ids=["live", "literal", "lexical", "semantic-rewrite", "literal-auto-no-pass-ran"],
)
def test_a_one_leg_weight_refusal_names_what_a_hybrid_rerun_still_needs(
    values: tuple[str, str], params: dict[str, Any], instrument: dict[str, Any], why: str | None
) -> None:
    """Fails when two runs of one leg whose weights change only legs a hybrid run would
    not fuse either are sent to rerun in hybrid mode alone, or to a run that leaves out
    hybrid mode, a pair the gate refuses in turn; a change a hybrid run fuses names hybrid
    mode alone, even when no literal pass ran, as none does in a run of one leg."""
    reports = [
        {
            **_report(
                _scores(300, 0.5), params=params, instrument=instrument, settings=_weights(v)
            ),
            "literal_ran": 0,
        }
        for v in values
    ]
    head = f"^the reports cannot measure {WEIGHTS}: their requests rank by one leg, and only a fused ranking reads it"
    tail = (
        f", and in search_mode hybrid they change only legs.* {why}"
        if why
        else ": run each arm in search_mode hybrid, the default$"
    )
    with pytest.raises(SystemExit, match=head + tail):
        gate(*reports, arm_setting=WEIGHTS)


@pytest.mark.parametrize(
    ("ran", "params", "why"),
    [
        ((0, 0), {}, r"\(literal\): run each arm with queries that name an identifier$"),
        (
            (0, 0),
            {"literal": "off"},
            r"\(literal\): run each arm with --param literal=auto$",
        ),
        (
            (0, 0),
            {"search_mode": "semantic", "rewrite": "on"},
            r"\(literal\): run each arm with search_mode hybrid$",
        ),
        ((0, 4), {}, None),
        ((4, 4), {}, None),
        ((None, None), {}, None),
    ],
    ids=["none-ran", "passes-off", "fused-not-hybrid", "one-ran", "both-ran", "unrecorded"],
)
def test_a_literal_weight_arm_whose_queries_ran_no_literal_pass_is_refused(
    ran: tuple[int | None, int | None], params: dict[str, Any], why: str | None
) -> None:
    """Fails when two `search.query` runs that change only the literal weight pass as an
    arm though neither ran a literal pass (`literal_ran` 0 in both reports), so no literal
    pool reached the fusion; or when one that ran a pass, or that did not record the count,
    is refused, or when runs whose knobs keep the passes off are asked for other queries."""
    reports = []
    for value, count in zip(("", '{"literal": 2}'), ran, strict=True):
        report = _report(
            _scores(300, 0.5), params=params, instrument=SEARCH_QUERY, settings=_weights(value)
        )
        if count is not None:
            report["literal_ran"] = count
        reports.append(report)
    if why:
        refusal = f"^the reports cannot measure {WEIGHTS}: they change only legs.* {why}"
        with pytest.raises(SystemExit, match=refusal):
            gate(*reports, arm_setting=WEIGHTS)
        return
    (verdict,) = gate(*reports, arm_setting=WEIGHTS)
    assert verdict.verdict == "pass"


def test_the_gate_names_every_fusion_leg_the_server_weighs() -> None:
    """Fails when the server weighs a fusion leg the gate does not know: a weights arm
    that changes only that leg would be judged as fused, whether or not a run fires it.
    `semantic` is in every fusion and `live` in none."""
    assert {*LEG_RUNS, "semantic", "live"} == set(FUSION_LEGS)


def test_a_setting_arm_prints_the_value_each_run_recorded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = [tmp_path / "base.json", tmp_path / "treat.json"]
    for path, value in zip(paths, ("", '{"lexical": 1.2}'), strict=True):
        path.write_text(json.dumps(_report(_scores(300, 0.5), settings=_weights(value))))
    assert main([*map(str, paths), "--arm-setting", WEIGHTS]) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert first == (
        f'arm: setting {WEIGHTS} "" -> "{{\\"lexical\\": 1.2}}", ndcg@10 at a -3-point margin'
    )


@pytest.mark.parametrize(
    "flags", [[], ["--arm-field", "rerank", "--arm-setting", "search_fusion_weights"]]
)
def test_exactly_one_arm_flag_is_taken(tmp_path: Path, flags: list[str]) -> None:
    with pytest.raises(SystemExit) as refused:
        main([str(tmp_path / "a.json"), str(tmp_path / "b.json"), *flags])
    assert refused.value.code == 2


def test_a_row_without_a_kind_takes_the_dataset_else_all() -> None:
    beir = _report(_scores(2, 0.5), kind=None, instrument={**INSTRUMENT, "dataset": "scifact"})
    assert list(by_class(beir)) == ["scifact"]
    assert list(by_class(_report(_scores(2, 0.5), kind=None))) == ["all"]
