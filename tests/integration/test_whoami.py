"""GET /v1/whoami — service-account self-introspection, and `loom whoami`, which prints
the endpoint's answer for the same token and headers. Every answer is the pinned
`WhoamiAnswer` (`server.operations.route_contracts`), a consented bot's and a trusted
caller's acting for a person among them."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from tests.integration._delegation import FRONT_DOOR, World
from tests.integration._delegation import world as world  # the fixture
from tests.integration._eventually import acl_change_adopted
from tests.integration._resources import unique_org
from tests.integration.test_delegation_tokens import _grant_ada, _keyed_bot, _tokens
from tests.integration.test_delegation_tokens import served as served

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


@pytest.mark.asyncio
async def test_whoami_unauthenticated(control_plane_url: str) -> None:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=5.0) as c:
        r = await c.get("/v1/whoami")
    assert r.status_code == 200
    body = r.json()
    assert body["authenticated"] is False


@pytest.mark.asyncio
async def test_whoami_with_valid_token(control_plane_url: str) -> None:
    from server.auth.jwt import mint_token

    # mint_token defaults to ttl_seconds=None (indefinite — no exp
    # claim). This test wants an exp to assert on, so opt in explicitly.
    token = mint_token(
        subject="sa-test",
        org="clickhouse",
        namespaces=["eng-tooling"],
        roles=["VIEWER", "WRITER"],
        ttl_seconds=3600,
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=5.0,
        headers={"Authorization": f"Bearer {token}"},
    ) as c:
        r = await c.get("/v1/whoami")
    body = r.json()
    assert body["authenticated"] is True
    assert body["subject"] == "sa-test"
    assert body["org"] == "clickhouse"
    assert body["namespaces"] == ["eng-tooling"]
    assert set(body["roles"]) == {"VIEWER", "WRITER"}
    assert body["is_service_account"] is True
    # the signing kid: `default` (the root secret) unless a keyring key signs
    assert body["kid"] == pyjwt.get_unverified_header(token)["kid"]
    assert body["exp"] > 0


@pytest.mark.asyncio
async def test_whoami_rejects_invalid_token(control_plane_url: str) -> None:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=5.0,
        headers={"Authorization": "Bearer not-a-real-jwt-at-all"},
    ) as c:
        r = await c.get("/v1/whoami")
    # whoami intentionally returns 200 + authenticated=false on bad tokens
    # so the SPA can drop the stale token and show the login surface
    # without bouncing into an error state.
    assert r.status_code == 200
    body = r.json()
    assert body["authenticated"] is False
    assert body.get("reason")


@pytest.mark.asyncio
async def test_whoami_surfaces_kid_during_rotation(control_plane_url: str) -> None:
    """A token's signing kid is reported back."""
    from server.auth.jwt import mint_token

    token = mint_token(
        subject="sa-kid-test",
        org="clickhouse",
        namespaces=["t"],
        roles=["VIEWER"],
    )
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        timeout=5.0,
        headers={"Authorization": f"Bearer {token}"},
    ) as c:
        body = (await c.get("/v1/whoami")).json()
    assert body["kid"] == pyjwt.get_unverified_header(token)["kid"]


@pytest.mark.asyncio
async def test_whoami_reports_a_pinned_session_scope(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    token = mint_test_token(
        org=unique_org("whoami"),
        namespaces=["test"],
        roles=["viewer"],
        read_scope="own_session",
        read_user_id="pinned",
    )
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=5.0) as c:
        response = await c.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    body = response.json()
    assert body["read_scope"] == "own_session"
    assert body["read_user_pinned"] is True
    assert "read_user_id" not in body


async def _whoami_acting_for(base_url: str, token: str, acting_for: str) -> dict[str, object]:
    headers = {"Authorization": f"Bearer {token}", "X-Loom-On-Behalf-Of": acting_for}
    async with httpx.AsyncClient(base_url=base_url, timeout=5.0) as c:
        response = await c.get("/v1/whoami", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
async def test_whoami_from_a_bearer_that_is_not_trusted_reports_no_impersonator(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    token = mint_test_token(org=unique_org("whoami"), namespaces=["test"], roles=["viewer"])
    body = await _whoami_acting_for(control_plane_url, token, "person@example.com")
    assert body["effective_subject"] == body["subject"] == "test-suite"
    assert body["impersonated_by"] == ""


@pytest.mark.asyncio
async def test_whoami_from_a_trusted_caller_reports_the_person_it_acts_for(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """`gateway` is the caller the development server and CI's integration jobs trust
    (LOOM_TRUSTED_CALLERS)."""
    token = mint_test_token(
        org=unique_org("whoami"), namespaces=["test"], roles=["viewer"], subject="gateway"
    )
    body = await _whoami_acting_for(control_plane_url, token, "person@example.com")
    if body["effective_subject"] == body["subject"]:
        pytest.skip("the server under test does not trust `gateway` (LOOM_TRUSTED_CALLERS)")
    assert (body["subject"], body["effective_subject"], body["impersonated_by"]) == (
        "gateway",
        "person@example.com",
        "gateway",
    )


def _both(
    base: str, token: str, tmp_path: Path, *, acting_for: str = "", audience: str = ""
) -> tuple[dict[str, Any], dict[str, Any]]:
    """`/v1/whoami`'s answer and `loom whoami`'s, for `token` with the acting-for and
    audience headers given; the CLI's without the credential and server it names first."""
    from loom._address import server_shown

    headers = {"Authorization": f"Bearer {token}"}
    argv = [sys.executable, "-m", "loom", "whoami"]
    if acting_for:
        headers["X-Loom-On-Behalf-Of"] = acting_for
        argv += ["--on-behalf-of", acting_for]
    if audience:
        headers["X-Loom-Audience"] = audience
        argv += ["--audience", audience]
    r = httpx.get(f"{base}/v1/whoami", headers=headers, timeout=10.0)
    assert r.status_code == 200, r.text
    env = {
        **os.environ,
        "HOME": str(tmp_path),  # no stored session or token file of this machine
        "LOOM_API_KEY": token,
        "LOOM_BASE_URL": base,
        "PYTHONPATH": os.pathsep.join(
            filter(None, [str(ROOT / "sdk" / "python"), os.environ.get("PYTHONPATH")])
        ),
    }
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert done.returncode == 0, done.stderr[-2000:]
    printed = json.loads(done.stdout)
    named = {"credential": printed.pop("credential"), "server": printed.pop("server")}
    assert named == {"credential": "LOOM_API_KEY", "server": server_shown(base.rstrip("/"))}
    return r.json(), printed


def _strict_bot_for_a_person_in_a_group(base: str) -> tuple[str, str, str]:
    """A strict bot's token acting through `gateway`, a person, and a group the person is
    in, whose name is unique to this case."""
    from server.auth.jwt import mint_token

    org, nonce = unique_org("whoami-acting"), uuid.uuid4().hex[:8]
    person, group = f"p{nonce}", f"g{nonce}"
    idp = mint_token(
        subject="whoami-idp", org=org, namespaces=["*"], roles=["org_admin"], ttl_seconds=600
    )
    r = httpx.post(
        f"{base}/scim/v2/Groups",
        json={"externalId": group, "members": [{"value": person}]},
        headers={"Authorization": f"Bearer {idp}"},
        timeout=30.0,
    )
    assert r.status_code == 201, r.text[:400]
    acl_change_adopted()
    bot = mint_token(
        subject="gateway",
        org=org,
        namespaces=["n"],
        roles=[],
        ns_roles={"n": "viewer"},
        ttl_seconds=600,
        bot_flags={"acting_for": "strict"},
    )
    return bot, person, group


@pytest.mark.parametrize("audience", ["", "group:h-whoami"])
def test_loom_whoami_prints_the_acting_party_mode_and_audience_whoami_answers(
    control_plane_url: str, tmp_path: Path, audience: str
) -> None:
    """Fails when `loom whoami` and `/v1/whoami` differ for a strict bot acting for a
    person, with or without an audience, or either names the person's group."""
    bot, person, group = _strict_bot_for_a_person_in_a_group(control_plane_url)
    http, cli = _both(control_plane_url, bot, tmp_path, acting_for=person, audience=audience)
    if http["effective_subject"] != person:
        pytest.skip("the server under test does not trust `gateway` (LOOM_TRUSTED_CALLERS)")
    if "act" not in http:
        pytest.skip("the server under test answers no `act` for a call that acts for a subject")
    assert cli == http
    assert (http["act"], http["acting_for_mode"]) == ("gateway", "strict")
    assert http["audience"] == (audience or None)
    assert "groups" not in http and group not in json.dumps(http)


def test_loom_whoami_from_a_bearer_that_is_not_trusted_answers_its_own_identity(
    control_plane_url: str, tmp_path: Path, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a token no trusted caller holds, naming a person in the acting-for
    header, is answered as acting for them, or either output names them."""
    person = f"p{uuid.uuid4().hex[:8]}"
    viewer = mint_test_token(
        org=unique_org("whoami-other"),
        namespaces=["n"],
        roles=["viewer"],
        subject=f"v{uuid.uuid4().hex[:8]}",
    )
    http, cli = _both(control_plane_url, viewer, tmp_path, acting_for=person)
    if "act" not in http:
        pytest.skip("the server under test answers no `act` for a caller reading as itself")
    assert cli == http
    assert (http["act"], http["acting_for_mode"], http["impersonated_by"]) == ("", "own", "")
    assert person not in json.dumps(http)


@pytest.mark.asyncio
async def test_whoami_answers_a_delegation_through_its_pinned_model(world: World) -> None:
    """Fails when whoami's answer for a consented bot's token, or for a trusted caller
    acting for the person, is not what `WhoamiAnswer` pins, or leaves out the delegated
    mode, the consent's end or whether the person holds a grant of their own."""
    from server.auth.route_models import WhoamiAnswer

    w = world
    bot = f"desk{uuid.uuid4().hex[:6]}x"
    await _grant_ada(w, w.ordinary)
    delegated, _ = await _tokens(w, bot, await _keyed_bot(w, bot))
    trusted = w.mint(org=w.org, namespaces=[w.ordinary], roles=["viewer"], subject=FRONT_DOOR)
    answers = []
    for bearer, acting_for in ((delegated, {}), (trusted, {"X-Loom-On-Behalf-Of": w.ada})):
        headers = {"Authorization": f"Bearer {bearer}", **acting_for}
        r = await w.client.get("/v1/whoami", headers=headers)
        assert r.status_code == 200, r.text[:400]
        assert WhoamiAnswer.answered(r.json()) == r.json()
        answers.append(r.json())
    by_bot, by_caller = answers
    assert (by_bot["subject"], by_bot["acting_for_mode"]) == (w.ada, "delegated")
    assert by_bot["delegation_id"] and isinstance(by_bot["consent_expires_at"], str)
    assert (by_caller["effective_subject"], by_caller["impersonated_by"]) == (w.ada, FRONT_DOOR)
    assert by_caller["holds_own_grant"] is True
