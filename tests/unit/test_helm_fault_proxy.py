"""The chart's `faultProxy` block renders nothing when off, and when on gives the web and
workers pods the sidecars a test cell needs (`scripts/gates/helm_fault_proxy.py`)."""

from __future__ import annotations

import shutil

import pytest

from scripts.gates import helm_fault_proxy


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm (the CI helm job runs it)")
def test_the_fault_proxy_block_renders_as_a_test_cell_needs_it() -> None:
    helm_fault_proxy.main()
