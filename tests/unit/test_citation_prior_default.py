"""The citation prior's default: both searches share one, and a default above 0 needs a
document sweep whose paired recall@10 lower bound is above 0, on every question and on
the questions whose gold a run that did not ask them credited too
(docs/benchmarks/methodology.md, "The citation prior's default")."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import relied_on_sweep
from server.core.paths import REPO_ROOT
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.memory.api.models_loom_search import SearchInput

SWEEP = REPO_ROOT / "docs" / "benchmarks" / "citation-prior-sweep.json"


def refusal(report: dict[str, Any], default: float) -> str:
    """Why the sweep `report` does not carry a `citation_prior` default of `default`; ''
    when it does. Each question's gold was credited by the run that asked it, and the
    prior counts that credit, so the lift must also hold on the gold credited elsewhere."""
    if (report.get("op"), report.get("top_k")) != ("knowledge.search", 10):
        return "the sweep must search knowledge.search at top_k 10"
    arm = next((a for a in report["arms"] if a["arm"].get("citation_prior") == default), None)
    if arm is None:
        return f"the sweep has no arm at citation_prior {default}"
    for name, what in (
        ("gate", "every question"),
        ("credited_elsewhere", "the gold credited elsewhere"),
    ):
        gate = arm.get(name) or {}
        if gate.get("verdict", "withheld") == "withheld" or not gate.get("lb_pp", 0) > 0:
            return f"the recall@10 lower bound on {what} is not above 0"
    return ""


def test_a_default_prior_carries_a_sweep_that_clears_zero() -> None:
    defaults = {
        m.model_fields["citation_prior"].default for m in (KnowledgeSearchInput, SearchInput)
    }
    assert len(defaults) == 1, "both searches share one citation_prior default"
    (default,) = defaults
    if default:
        assert not (why := refusal(json.loads(SWEEP.read_text()), default)), why


class _Server:
    """`knowledge.search` over the set of the test below: the prior arm finds the gold of
    each question whose gold only its asking run credited (`s…`), and of the others
    (`e…`) only when `elsewhere`; the baseline finds none."""

    def __init__(self, elsewhere: bool) -> None:
        self.elsewhere = elsewhere

    def __enter__(self) -> _Server:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def post(self, url: str, *, json: dict[str, Any], **_: Any) -> httpx.Response:
        assert url.endswith("/v1/knowledge.search")
        gold = f"docs/{json['query']}.md"
        lifted = json.get("citation_prior") and (self.elsewhere or json["query"][0] == "s")
        uris = [gold] if lifted else ["docs/other.md"]
        request = httpx.Request("POST", url)
        return httpx.Response(
            200, json={"results": [{"source_uri": u} for u in uris]}, request=request
        )


@pytest.mark.parametrize("elsewhere", [True, False])
def test_the_guard_reads_the_sweep_and_refuses_a_lift_only_own_credits_carry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, elsewhere: bool
) -> None:
    """Fails when the guard reads a figure the sweep does not write, or admits a lift the
    asking runs' own credits alone carry."""
    questions = [
        {"query": f"{kind}{i}", "gold_keys": [f"docs/{kind}{i}.md"], "gold_credited_elsewhere": []}
        for kind in ("e", "s")
        for i in range(30)
    ]
    for q in questions[:30]:
        q["gold_credited_elsewhere"] = list(q["gold_keys"])
    dataset = tmp_path / "documents.json"
    dataset.write_text(json.dumps({"org": "acme", "namespace": "docs", "questions": questions}))
    out = tmp_path / "sweep.json"
    monkeypatch.setattr(httpx, "Client", lambda: _Server(elsewhere))
    argv = ["--op", "knowledge.search", "--dataset", str(dataset), "--top-k", "10"]
    arms = ["--arms", '[{}, {"citation_prior": 0.5}]', "--resamples", "500", "--out", str(out)]
    assert relied_on_sweep.main([*argv, *arms]) == 0

    report = json.loads(out.read_text())
    assert report["credited_elsewhere_share"] == 0.5
    why = refusal(report, 0.5)
    assert why == (
        ""
        if elsewhere
        else "the recall@10 lower bound on the gold credited elsewhere is not above 0"
    )
