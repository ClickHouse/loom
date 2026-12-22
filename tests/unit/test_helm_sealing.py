"""The chart's sealing root: its Secrets carry each root set, other routes and a short root
are refused, a changed root rolls the pods, and the post-upgrade reseal Job retries,
succeeds and fails on the reseal's exit codes (`scripts/gates/helm_sealing.py`)."""

from __future__ import annotations

import shutil

import pytest

from scripts.gates import helm_sealing


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_the_chart_carries_and_guards_the_sealing_root() -> None:
    helm_sealing.main()
