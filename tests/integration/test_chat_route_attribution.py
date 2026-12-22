"""A trusted caller's chat request acting for a person is recorded as the person's,
with the caller as the party that asked: the answer's ledger row, found by the caller's
request id, names both, even when the request is refused.

The request is refused before any model call (its `messages` is not a list), so the test
needs no provider. It needs a server that trusts the `gateway` caller
(LOOM_TRUSTED_CALLERS), as the development server and CI's integration jobs do."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

ROUTE = "/v1/assistant/chat/completions"
PERSON = "person@example.com"


def _trusted(base_url: str, token: str) -> bool:
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": PERSON}
    with httpx.Client(base_url=base_url, timeout=10.0) as client:
        r = client.get("/v1/whoami", headers=headers)
    assert r.status_code == 200, r.text
    return bool(r.json()["effective_subject"] == PERSON)


def test_a_refused_chat_request_acting_for_a_person_records_both_parties(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("chat-attr"), "notes"
    token = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="gateway")
    if not _trusted(control_plane_url, token):
        pytest.skip("the server under test does not trust `gateway` (LOOM_TRUSTED_CALLERS)")
    request_id = "chat-" + secrets.token_hex(12)
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Loom-Namespace": ns,
        "X-Loom-On-Behalf-Of": PERSON,
        "X-Request-Id": request_id,
    }
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as client:
        r = client.post(ROUTE, headers=headers, json={"messages": "not a list"})
    assert r.status_code == 422, r.text
    assert r.headers["X-Request-Id"] == request_id

    def recorded() -> tuple[str, str, str] | None:
        rows = ch_client.query(
            "SELECT subject, impersonated_by, error_code FROM loom.agent_events"
            " WHERE org = {org:String} AND operation = 'assistant.ask'"
            " AND request_id = {rid:String}",
            parameters={"org": org, "rid": request_id},
        ).result_rows
        return tuple(rows[0]) if rows else None  # type: ignore[return-value]

    row = wait_until(recorded, max_wait=30, description="the answer's ledger row")
    assert row == (PERSON, "gateway", "VALIDATION_FAILED")
