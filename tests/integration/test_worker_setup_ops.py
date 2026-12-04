"""Source worker setup answers only a collection administrator, or for an account link a
collection member, and refuses with a status that says nothing about the collection's
approvals or accounts.

A writer is refused the administrator operations by the role gate, and a token bounded
below the namespace every operation by the read-scope gate. A service token is not a
personal protected sign-in, and the caller check runs before the deployment's provision
is consulted, so it gets `denied` whether or not the server has a worker routes file,
never `unavailable`, a profile, a generation or a connection. Needs a server that
enforces auth; skips otherwise.
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from tests.integration._resources import unique_org

_BODIES = {
    "knowledge.source.worker_profiles": {},
    "knowledge.source.worker_approve": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "modes": ["live"],
        "expected_generation": "0",
    },
    "knowledge.source.worker_enroll": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "connection_id": str(uuid.uuid4()),
        "connection_generation": "1",
    },
}
_ADMIN_OPS = ["knowledge.source.worker_approve", "knowledge.source.worker_profiles"]


def _call(base: str, token: str, op: str, org: str, namespace: str) -> httpx.Response:
    body = {"org": org, "namespace": namespace, **_BODIES[op]}
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


@pytest.fixture
def scope(control_plane_url: str) -> tuple[str, str]:
    if (
        httpx.post(f"{control_plane_url}/v1/insights.catalog", json={}, timeout=30).status_code
        != 401
    ):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    return unique_org("worker-setup"), f"docs-{uuid.uuid4().hex[:8]}"


@pytest.mark.parametrize("op", _ADMIN_OPS)
def test_a_writer_is_refused_by_the_role_gate(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    assert _call(control_plane_url, token, op, org, namespace).status_code == 403


@pytest.mark.parametrize("op", sorted(_BODIES))
def test_an_administrator_without_a_protected_session_learns_nothing(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"])
    r = _call(control_plane_url, token, op, org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not body.get("profiles") and not body.get("approval_generation"), body
    assert not body.get("connection_id") and not body.get("connection_generation"), body


def test_a_viewer_without_a_protected_session_links_no_account(
    control_plane_url: str, mint_test_token, scope: tuple[str, str]
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    r = _call(control_plane_url, token, "knowledge.source.worker_enroll", org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not body.get("connection_id") and not body.get("connection_generation"), body


@pytest.mark.parametrize("op", sorted(_BODIES))
@pytest.mark.parametrize("scope_claim", [{"read_user_id": "u1"}, {"read_scope": "own_user"}])
def test_a_token_bounded_below_the_namespace_is_refused(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str, scope_claim
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["admin"], **scope_claim)
    r = _call(control_plane_url, token, op, org, namespace)
    assert r.status_code == 403, r.text
