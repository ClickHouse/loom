"""Refusing an unsent checkout does not destroy another person's provider grant, and a
dispatched refresh that fails revokes the grant only when the provider refused it."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest

from server.clients.connected_oauth import OAuthError
from server.core import request_work
from server.core.errors import ValidationError
from server.core.secrets_at_rest import unseal
from server.knowledge.app import connected_accounts as accounts
from server.knowledge.domain.connected_accounts import CREDENTIAL_PURPOSE
from server.operations.base import Role
from tests.unit.principals import acting_as
from tests.unit.test_connected_source_authority import _KEY, _REFRESH, _auth
from tests.unit.test_connected_source_authority import _World as _AuthorityWorld
from tests.unit.test_connected_source_operations import _operator, _World


async def test_presenter_lost_before_refresh_dispatch_releases_only_its_reservation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def provider(request: httpx.Request) -> httpx.Response:
        return await state.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        state = _World(monkeypatch, http)
        original = state.rows[_KEY]
        put = state.put

        async def persisted(row, **kwargs):
            await put(row, **kwargs)
            if row.active and row.refresh_id:
                state.roles["operator"] = Role.VIEWER

        monkeypatch.setattr(accounts.store, "put", persisted)
        assert state.source is not None
        with (
            request_work.bind(request_work.RequestWork()),
            acting_as(_operator(Role.VIEWER)),
            pytest.raises(ValidationError, match="^the connected account is unavailable$"),
        ):
            await accounts.resolve_probe(state.source, deadline=time.monotonic() + 30)
        current = state.rows[_KEY]
        assert current.active and not current.refresh_id
        assert current.connection_id == original.connection_id
        assert unseal(CREDENTIAL_PURPOSE, current.credential_enc) == _REFRESH
        assert state.source is not None and state.source.active
        assert state.refresh_requests == state.native_requests == []
        assert state.source_writes == state.retirement_rows == []


@pytest.mark.parametrize(
    ("failure", "revoked"),
    [("refused", True), ("provider", False), ("timeout", False), ("cancelled", False)],
)
async def test_a_dispatched_refresh_revokes_the_grant_only_when_the_provider_refuses_it(
    monkeypatch: pytest.MonkeyPatch, failure: str, revoked: bool
) -> None:
    """Fails when a refresh that failed once its request went out, other than by the
    provider's refusal of the grant (a timeout, a provider fault, a cancel), stops the
    account as revoked, which purges its rolling sources' copies for good though the
    owner's grant still stands; or when a refused grant stops it as anything else."""

    async def provider(request: httpx.Request) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if failure == "cancelled":
            raise asyncio.CancelledError
        if failure == "refused":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(503)

    stops: list[bool] = []

    async def stop(account: Any, *, strict: bool = False, revoked: bool) -> Any:
        stops.append(revoked)
        return account

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
        state = _AuthorityWorld(monkeypatch, http)
        monkeypatch.setattr(accounts, "_stop_locked", stop)
        assert state.source is not None
        with acting_as(_auth()), pytest.raises((OAuthError, asyncio.CancelledError)):
            await accounts.token_for(state.source, deadline=time.monotonic() + 30)
    assert stops == [revoked]
