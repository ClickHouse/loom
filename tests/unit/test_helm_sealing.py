"""The chart's sealing root: its Secrets carry each root set, a missing or short root and
other routes are refused, a changed root rolls the pods, the post-upgrade reseal Job
retries, succeeds and fails on the reseal's exit codes, and the pre-upgrade sealing check
refuses an upgrade whose stored values do not open under the sealing root
(`scripts/gates/helm_sealing.py`)."""

from __future__ import annotations

import shutil

import pytest

from scripts.gates import helm_sealing


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_the_chart_carries_and_guards_the_sealing_root() -> None:
    helm_sealing.main()
