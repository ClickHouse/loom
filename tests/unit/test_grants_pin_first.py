"""A grant to a service's end user on a branch that shares its repository's chunk content is
refused until the branch is pinned, whichever way the grant is made."""

from __future__ import annotations

import pytest

from server.core.errors import ValidationError
from server.identity.api.models_grants import GrantsApproveInput
from server.identity.app import grants


class _Registry:
    async def content_store_of(self, org: str, namespace: str) -> str:
        return "crs-0123456789abcdef01234567"


async def test_approving_a_request_for_a_shared_branch_is_refused_until_it_is_pinned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("server.code.store.index.CodeRepo", _Registry)
    request = GrantsApproveInput(
        org="o", namespace="code-ky", subject="user:alice", decision="approve", role="viewer"
    )

    with pytest.raises(ValidationError) as refused:
        await grants.handle_grants_approve(request)

    assert "pin it first" in str(refused.value)
