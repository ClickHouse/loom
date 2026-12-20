"""`namespace.get` reads the registry row with sequential consistency: the dashboard reads a
namespace's settings back right after a save, on a pool spread over replicas, and judges a
confirmed opt-out removal by the list it reads."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.identity.api.models import NamespaceGetInput
from server.identity.app import namespace as ns_handler


@pytest.mark.asyncio
async def test_the_registry_row_reads_with_sequential_consistency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[bool] = []

    async def row(org: str, namespace: str) -> dict[str, Any] | None:
        reads.append(sequential_reads_active())
        return None

    monkeypatch.setattr(ns_handler, "_registry_row", row)
    out = await ns_handler.handle_namespace_get(NamespaceGetInput(org="o", namespace="n"))
    assert out.found is False and reads == [True]
