"""The chat route's ledger row names who asked. A trusted caller's request acting for a
person is recorded as the person's, with the caller as the party that asked: the answer's
ledger row, found by the caller's request id, names both, even when the request is refused.
A trusted caller acting as itself that names an upstream person (`X-Loom-Unmapped-Person`)
gets the row filed under `user_id` `unmapped:<id>`, in the shape the bots listing's read
finds: operation `assistant.ask` in `loom.agent_events`, filed under agent `-` with the
caller's subject. A token outside LOOM_TRUSTED_CALLERS, and a trusted caller acting for
someone, file no person.

Each request is refused before any model call (its `messages` is not a list), so the test
needs no provider. It needs a server that trusts the `gateway` caller
(LOOM_TRUSTED_CALLERS), as the development server and CI's integration jobs do.
`bots.list` lists only registered bots, whose subjects are `sa:<name>`, and `gateway` is
none, so the listing's statement (`bot_activity.bots_answering_unmapped`) runs in this
process over the rows."""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.identity.store import bot_activity
from tests.integration import _in_process
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

ROUTE = "/v1/assistant/chat/completions"
PERSON = "person@example.com"
GATEWAY = "gateway"
NS = "support"
UPSTREAM_ID = "U0UPSTREAM1"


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


def _ask(base_url: str, token: str, acting_for: str = "") -> str:
    """A request with the unmapped header, refused before any model call; its request id."""
    request_id = uuid.uuid4().hex
    sent = {
        "Authorization": f"Bearer {token}",
        "X-Loom-Namespace": NS,
        "X-Request-Id": request_id,
        "X-Loom-Unmapped-Person": UPSTREAM_ID,
    }
    if acting_for:
        sent["X-Loom-On-Behalf-Of"] = acting_for
    with httpx.Client(base_url=base_url, timeout=30.0) as client:
        r = client.post(ROUTE, headers=sent, json={"messages": "not a list"})
    assert r.status_code == 422, r.text
    return request_id


def _row(ch_client: Any, org: str, request_id: str) -> tuple[Any, ...]:
    """The answer's ledger row: its subject, namespace, agent and user."""

    def recorded() -> tuple[Any, ...] | None:
        rows = ch_client.query(
            "SELECT subject, namespace, agent, user_id"
            " FROM loom.agent_events WHERE org = {org:String}"
            " AND operation = 'assistant.ask' AND request_id = {rid:String}",
            parameters={"org": org, "rid": request_id},
        ).result_rows
        return tuple(rows[0]) if rows else None

    return wait_until(recorded, max_wait=30, description="the answer's ledger row")


def _found(org: str, *subjects: str) -> frozenset[tuple[str, str]] | None:
    """What the bots listing's statement finds for `subjects` in `org` and `NS`."""
    return _in_process.run(lambda: bot_activity.bots_answering_unmapped(org, list(subjects), [NS]))


def _gateway(base_url: str, mint: Callable[..., str], org: str) -> str:
    """`gateway`'s token in `org`, or a skip when the server under test does not trust it."""
    token = mint(org=org, namespaces=[NS], roles=["viewer"], subject=GATEWAY)
    if not _trusted(base_url, token):
        pytest.skip("the server under test does not trust `gateway` (LOOM_TRUSTED_CALLERS)")
    return token


def test_a_trusted_caller_acting_as_itself_files_the_person_where_the_listing_reads(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org = unique_org("chat-unmapped")
    token = _gateway(control_plane_url, mint_test_token, org)
    request_id = _ask(control_plane_url, token)
    assert _row(ch_client, org, request_id) == (GATEWAY, NS, "-", f"unmapped:{UPSTREAM_ID}")
    assert _found(org, GATEWAY) == {(GATEWAY, NS)}
    # The read keeps to its org: another org's read of the subject finds nothing.
    assert _found(unique_org("chat-unmapped-b"), GATEWAY) == frozenset()


def test_a_token_that_is_not_trusted_files_no_person(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org = unique_org("chat-unmapped")
    token = mint_test_token(org=org, namespaces=[NS], roles=["viewer"], subject="reader-svc")
    request_id = _ask(control_plane_url, token)
    assert _row(ch_client, org, request_id) == ("reader-svc", NS, "-", "-")
    assert _found(org, "reader-svc") == frozenset()


def test_a_trusted_caller_acting_for_someone_files_no_person(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org = unique_org("chat-unmapped")
    token = _gateway(control_plane_url, mint_test_token, org)
    person = f"pat-{uuid.uuid4().hex[:6]}@example.com"
    request_id = _ask(control_plane_url, token, acting_for=person)
    assert _row(ch_client, org, request_id) == (person, NS, "-", "-")
    assert _found(org, person, GATEWAY) == frozenset()
