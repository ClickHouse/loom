"""The chart's content embedder: pinned by digest, its request logging off, reached only by
the release's web and workers pods, and its refusals."""

from __future__ import annotations

import shutil

import pytest

pytestmark = pytest.mark.skipif(
    not shutil.which("helm"), reason="needs helm (the CI helm job runs it)"
)


def test_the_server_logs_no_request_and_is_pinned_and_locked_down() -> None:
    from scripts.gates import helm_content_embedder as gate

    for overlay in ("values-kind.yaml", "values-eks.yaml"):
        gate.check_on(overlay)


def test_off_nothing_of_it_renders() -> None:
    from scripts.gates import helm_content_embedder as gate

    gate.check_off()


def test_values_it_cannot_serve_are_refused() -> None:
    from scripts.gates import helm_content_embedder as gate

    gate.check_refusals()
