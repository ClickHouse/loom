"""The citation prior's default: both searches share one, and a default above 0 needs a
document sweep whose paired recall@10 lower bound is above 0
(docs/benchmarks/methodology.md, "The citation prior's default")."""

from __future__ import annotations

import json

from server.core.paths import REPO_ROOT
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.memory.api.models_loom_search import SearchInput

SWEEP = REPO_ROOT / "docs" / "benchmarks" / "citation-prior-sweep.json"


def test_a_default_prior_carries_a_sweep_that_clears_zero() -> None:
    defaults = {
        m.model_fields["citation_prior"].default for m in (KnowledgeSearchInput, SearchInput)
    }
    assert len(defaults) == 1, "both searches share one citation_prior default"
    (default,) = defaults
    if default == 0:
        return
    report = json.loads(SWEEP.read_text())
    assert (report["op"], report["top_k"]) == ("knowledge.search", 10)
    arm = next(a for a in report["arms"] if a["arm"].get("citation_prior") == default)
    assert arm["gate"]["verdict"] != "withheld" and arm["gate"]["lb_pp"] > 0, (
        "a citation_prior default needs a document sweep whose recall@10 lower bound is above 0"
    )
