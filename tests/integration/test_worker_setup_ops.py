"""Source worker setup answers only a collection administrator, for an account link or
the approved profiles a collection member, or for a worker source a collection writer,
and refuses with a status that says nothing about the collection's approvals, accounts
or sources.

A writer is refused the administrator operations and a viewer the source operations by
the role gate, and a token bounded below the namespace every operation by the read-scope
gate. A service token is not a personal protected sign-in, and the caller check runs
before the deployment's provision is consulted, so it gets `denied` whether or not the
server has a worker routes file, never `unavailable`, a profile, a generation, a
connection, a preview or a source. Needs a server that enforces auth; skips otherwise.
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from tests.integration._resources import unique_org

_SOURCE = {
    "name": "handbook",
    "worker_id": str(uuid.uuid4()),
    "profile_digest": "a" * 64,
    "connection_id": str(uuid.uuid4()),
    "mode": "live",
    "selection": [{"type": "resource", "id": "doc:one"}],
}
_BODIES = {
    "knowledge.source.worker_accounts": {},
    "knowledge.source.worker_profiles": {},
    "knowledge.source.worker_approve": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "modes": ["live"],
        "expected_generation": "0",
    },
    "knowledge.source.worker_disconnect": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
    },
    "knowledge.source.worker_enroll": {
        "worker_id": str(uuid.uuid4()),
        "profile_digest": "a" * 64,
        "connection_id": str(uuid.uuid4()),
        "connection_generation": "1",
    },
    "knowledge.source.worker_preview": _SOURCE,
    "knowledge.source.worker_register": {**_SOURCE, "fingerprint": "a" * 64, "evidence": "x"},
}
_ADMIN_OPS = ["knowledge.source.worker_approve", "knowledge.source.worker_profiles"]
_SOURCE_OPS = ["knowledge.source.worker_preview", "knowledge.source.worker_register"]
# Whatever a refused answer carries, none of these.
_ANSWER_FIELDS = (
    "profiles",
    "approval_generation",
    "connection_id",
    "connection_generation",
    "fingerprint",
    "evidence",
    "source_id",
    "name",
)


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
    assert not any(body.get(field) for field in _ANSWER_FIELDS), body


@pytest.mark.parametrize("op", _SOURCE_OPS)
def test_a_viewer_is_refused_a_worker_source_by_the_role_gate(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    assert _call(control_plane_url, token, op, org, namespace).status_code == 403


@pytest.mark.parametrize("op", _SOURCE_OPS)
def test_a_writer_without_a_protected_session_registers_nothing(
    control_plane_url: str, mint_test_token, scope: tuple[str, str], op: str
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["writer"])
    r = _call(control_plane_url, token, op, org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not any(body.get(field) for field in _ANSWER_FIELDS), body
    listed = httpx.post(
        f"{control_plane_url}/v1/knowledge.source.list",
        json={"org": org, "namespace": namespace},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["sources"] == [], listed.text


def test_a_viewer_without_a_protected_session_sees_no_profile_or_account(
    control_plane_url: str, mint_test_token, scope: tuple[str, str]
) -> None:
    org, namespace = scope
    token = mint_test_token(org=org, namespaces=[namespace], roles=["viewer"])
    r = _call(control_plane_url, token, "knowledge.source.worker_accounts", org, namespace)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "denied", body
    assert not body.get("profiles") and not body.get("next_page"), body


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
