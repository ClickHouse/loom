"""The threshold report's words, the method words and the scopes no set writes: the
server's, the dashboard's and the fixture both are tested against stay one set."""

from __future__ import annotations

import json
from pathlib import Path
from typing import get_args

from server.knowledge.domain.vector_method_report import (
    Binding,
    GraphRefusal,
    PendingBuild,
)
from server.knowledge.domain.vector_search_option import (
    BINDING_TEXT,
    METHOD_WORDS,
    NO_RECOMMENDATION,
    READ_ONLY,
    binding_text,
    report_detail,
)

FIXTURE = Path(__file__).resolve().parents[2] / "frontend/src/lib/vectorBindingText.fixture.json"


def test_the_templates_are_the_fixtures() -> None:
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert fixture["binding_text"] == BINDING_TEXT
    assert fixture["no_recommendation"] == NO_RECOMMENDATION
    # The dashboard's short method names are the server's method words.
    assert fixture["method_words"] == METHOD_WORDS
    # The dashboard offers no Change on a scope a set refuses as `scope_not_settable`.
    assert fixture["read_only"] == sorted(f"{cls}/{scope}" for cls, scope in READ_ONLY)


def test_every_binding_has_a_template() -> None:
    assert set(BINDING_TEXT) == set(get_args(Binding))


def test_every_phase_of_a_method_still_to_serve_and_every_refusal_has_a_sentence() -> None:
    reasons = [*get_args(PendingBuild), *get_args(GraphRefusal)]
    assert len(set(reasons)) == len(reasons), "a reason names one sentence"
    assert set(NO_RECOMMENDATION) == {"mirror", "chunks", "other", *reasons}


def test_a_conflict_check_reads_its_template() -> None:
    assert binding_text("conflict_scan", 1.12, "codes_first", None) == (
        "write-time conflict check p95 at 112% of its 200 ms target"
    )
    told = report_detail(
        "conflict_scan",
        1.12,
        "codes_first",
        None,
        recommended=["hnsw"],
        scope="private",
        pending_build=None,
        graph_refused=None,
    )
    assert told == ("write-time conflict check p95 at 112% of its 200 ms target; recommended: hnsw")


def test_an_ivf_scope_past_its_cluster_cap_reads_its_template() -> None:
    assert binding_text("ivf_clusters", 1.05, "ivf", None) == "105% of the 32,768-cluster cap"
