"""The released default origins of decision mining are the origins the committed decision
stratum result passed, and the results page is the one generated from that result."""

from __future__ import annotations

import json

from bench import decision_strata as b
from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS, STRATUM_ORIGINS

COMMITTED = json.loads(b.Paths().result.read_text(encoding="utf-8"))


def test_the_released_default_origins_are_the_committed_passing_origins() -> None:
    assert COMMITTED["passing"] == list(RELEASED_DEFAULT_ORIGINS)
    assert all(COMMITTED["origins"][o]["state"] == "pass" for o in RELEASED_DEFAULT_ORIGINS)


def test_the_gate_reads_the_released_origins_as_python_does() -> None:
    assert b.released_origins(b.Paths().origins) == RELEASED_DEFAULT_ORIGINS


def test_the_committed_result_lists_every_stratum_origin_in_order() -> None:
    assert tuple(COMMITTED["origins"]) == STRATUM_ORIGINS


def test_the_results_page_is_generated_from_the_committed_result() -> None:
    assert b.Paths().page.read_text(encoding="utf-8") == b.render_page(COMMITTED)
