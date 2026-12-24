"""`code.index_status` answers from a status at most `code_status_ttl_s` old, on
ClickHouse: the first call made a TTL after a head moved reads the head as stored."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.unit.clock_fake import ManualClock


@pytest.mark.asyncio
async def test_the_first_status_call_past_the_ttl_reads_the_head_as_stored(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A head written while a status is kept shows on the first call past the TTL: that
    call computes the status from the stored rows, and is not answered the one kept
    before the write. Inside the TTL the kept status answers."""
    from server.code.api.models_status import CodeIndexStatusInput
    from server.code.app import index_status
    from server.code.store.index import CodeRepo
    from server.core import ttl_cache
    from server.core.ch import get_client
    from server.settings import settings

    clock = ManualClock(t=1000.0)
    seam = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(index_status, "time", seam)
    monkeypatch.setattr(ttl_cache, "time", seam)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    index_status.reset_repo_status_cache()
    await get_client().connect()
    org, ns = unique_org("status-age"), "code-status-age"
    repo = CodeRepo()
    ask = CodeIndexStatusInput(org=org, namespace=ns)
    indexed, moved = "a" * 40, "b" * 40

    await repo.set_state(org, ns, "git_head", indexed)
    assert (await index_status.handle_code_index_status(ask)).git_head == indexed
    await repo.set_state(org, ns, "git_head", moved)
    clock.advance(settings.code_status_ttl_s - 1)
    assert (await index_status.handle_code_index_status(ask)).git_head == indexed
    clock.advance(1)
    assert (await index_status.handle_code_index_status(ask)).git_head == moved
    index_status.reset_repo_status_cache()
