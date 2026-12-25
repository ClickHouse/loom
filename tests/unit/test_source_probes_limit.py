"""A document source's probe ends within its time bound: a request's by
LOOM_KNOWLEDGE_SOURCE_PROBE_TIMEOUT_S, a scheduled one by the bound its caller passes, and
past it raises `SourceTimedOut`, which every caller of a request's probe reads as the
source being unreachable."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.knowledge.app import source_probes
from server.settings import settings


@pytest.fixture
def slow(monkeypatch: pytest.MonkeyPatch) -> None:
    """A kind whose probe answers after a second."""

    async def probe(items: Any, config: Any, credential: Any) -> source_probes.Probe:
        await asyncio.sleep(1.0)
        return source_probes.Probe(documents=1)

    monkeypatch.setitem(source_probes.PROBES, "slow", probe)


async def _probe(limit_s: float | None = None) -> source_probes.Probe:
    return await source_probes.probe("slow", {}, "token", items=[], limit_s=limit_s)


@pytest.mark.usefixtures("slow")
async def test_the_callers_bound_replaces_the_request_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a scheduled probe's bound is not the one it passed, either way."""
    monkeypatch.setattr(settings, "knowledge_source_probe_timeout_s", 0.05)
    assert (await _probe(limit_s=5.0)).documents == 1
    monkeypatch.setattr(settings, "knowledge_source_probe_timeout_s", 5.0)
    with pytest.raises(source_probes.SourceTimedOut, match=r"within 0\.05 s"):
        await _probe(limit_s=0.05)


@pytest.mark.usefixtures("slow")
async def test_a_request_s_probe_past_its_bound_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the timeout stops being a `SourceUnreachable`, which add, update, check
    and rotate answer as an unreachable source."""
    monkeypatch.setattr(settings, "knowledge_source_probe_timeout_s", 0.05)
    with pytest.raises(source_probes.SourceUnreachable) as raised:
        await _probe()
    assert isinstance(raised.value, source_probes.SourceTimedOut)
