"""A bot's flags against a real server: a token carrying a flag this build does not
enforce is refused 503 `bot_flags_pending` with a 30-second retry before anything is read,
on HTTP and MCP; a grants-only bot's read is answered as a namespace that does not exist,
and every other call 403 `grants_only`; `public` is no grant subject. The tokens are
signed with the secret this process and the server both read, carrying the claim a bot's
row gives them at mint (`server/auth/bot_flags.py`)."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from server.auth.jwt import mint_token  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402


def _token(
    org: str, namespaces: list[str], *, role: str, flags: dict[str, Any] | None, subject: str = ""
) -> str:
    return mint_token(
        subject=subject or f"sa:flagged-{uuid.uuid4().hex[:6]}",
        org=org,
        namespaces=namespaces,
        roles=[role],
        ttl_seconds=600,
        bot_flags=flags,
    )


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def _mcp(base: str, token: str, op: str, arguments: dict[str, Any]) -> httpx.Response:
    call = {"name": "loom_op", "arguments": {"op": op, "arguments": arguments}}
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {token}"},
        )


def _written(base: str, org: str, ns: str) -> None:
    """`ns` exists, holding one memory."""
    writer = _token(org, [ns], role="writer", flags=None, subject="sa:bot-flags-writer")
    body = {"org": org, "namespace": ns, "agent": "itest", "memory_key": "fact/1"}
    r = _post(base, writer, "memory.set", {**body, "value": "the launch moved to friday"})
    assert r.status_code == 200, r.text[:300]


@pytest.mark.parametrize(
    "flags", [{"read_only": True}, {"acting_for": "strict"}, {"require_audience": True}]
)
def test_a_flag_this_server_does_not_enforce_is_refused_before_any_read(
    control_plane_url: str, flags: dict[str, Any]
) -> None:
    """Fails when a bot whose flag this build cannot enforce is served, wider than its
    flag allows, or refused in a way a client drops its token for."""
    org, ns = unique_org("bot-flags"), f"team-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    token = _token(org, [ns], role="writer", flags=flags)
    at = {"org": org, "namespace": ns}
    for op, body in (("memory.search", {"query": "launch"}), ("search.query", {"query": "launch"})):
        r = _post(control_plane_url, token, op, {**at, **body})
        assert r.status_code == 503, r.text[:300]
        assert r.headers["Retry-After"] == "30"
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("AUTH_UNAVAILABLE", "bot_flags_pending")
        assert "launch moved" not in r.text
    r = _mcp(control_plane_url, token, "memory.search", {**at, "query": "launch"})
    assert r.status_code == 503 and r.headers["Retry-After"] == "30", r.text[:300]
    data = r.json()["error"]["data"]
    assert (data["code"], data["reason"]) == ("AUTH_UNAVAILABLE", "bot_flags_pending")
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        who = c.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert who.status_code == 503 and who.headers["Retry-After"] == "30"


def test_a_grants_only_bot_reads_nothing_and_calls_no_other_op(control_plane_url: str) -> None:
    """Fails when a grants-only bot's read of a namespace that exists is answered apart from
    one of a namespace that does not, or when it is served any other call."""
    org, ns, home = unique_org("bot-grants"), f"team-{uuid.uuid4().hex[:6]}", "home"
    missing = f"nope-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    subject = f"sa:granter-{uuid.uuid4().hex[:6]}"
    grants_only = {"grants_only": True, "grants_only_max_role": "viewer"}
    granter = _token(org, [home], role="admin", flags=grants_only, subject=subject)
    plain = _token(org, [home], role="admin", flags=None, subject=subject)

    def answer(token: str, namespace: str) -> tuple[int, str]:
        r = _post(
            control_plane_url,
            token,
            "memory.search",
            {"org": org, "namespace": namespace, "query": "launch"},
        )
        return r.status_code, r.text.replace(namespace, "<ns>")

    read = answer(granter, ns)
    assert read[0] == 403 and "launch moved" not in read[1]
    assert read == answer(granter, missing) == answer(plain, missing)
    assert "grants_only" not in read[1] and "refused_instead" not in read[1]
    mcp = _mcp(
        control_plane_url, granter, "memory.search", {"org": org, "namespace": ns, "query": "x"}
    )
    assert "launch moved" not in mcp.text and "grants_only" not in mcp.text

    for op, body in (
        ("grants.create", {"org": org, "namespace": ns, "subject": "bob", "role": "viewer"}),
        ("ops.capabilities", {}),
    ):
        r = _post(control_plane_url, granter, op, body)
        assert r.status_code == 403, r.text[:300]
        detail = r.json()["detail"]
        assert (detail["code"], detail["reason"]) == ("AUTH_INSUFFICIENT", "grants_only")
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        headers = {"Authorization": f"Bearer {granter}"}
        download = c.get(
            "/v1/knowledge.download",
            params={"org": org, "namespace": ns, "source_uri": "doc:1"},
            headers=headers,
        )
        who = c.get("/v1/whoami", headers=headers).json()
    assert download.status_code == 403
    assert download.json()["detail"]["reason"] == "grants_only"
    assert who["bot_flags"] == "pending"
    assert who["flags"]["grants_only"] is True and "delegation" not in who["flags"]


def test_the_fleet_reports_bot_flags_pending(control_plane_url: str) -> None:
    org = unique_org("bot-caps")
    r = _post(
        control_plane_url, _token(org, ["*"], role="viewer", flags=None), "ops.capabilities", {}
    )
    assert r.status_code == 200, r.text[:300]
    assert r.json()["bot_flags"] == "pending"


def test_public_is_no_grant_subject(control_plane_url: str) -> None:
    """Fails when a grant is written under the reserved subject `public`."""
    org, ns = unique_org("bot-public"), f"team-{uuid.uuid4().hex[:6]}"
    _written(control_plane_url, org, ns)
    admin = _token(org, [ns], role="admin", flags=None, subject="sa:bot-flags-admin")
    for subject in ("public", "Public"):
        r = _post(
            control_plane_url,
            admin,
            "grants.create",
            {"org": org, "namespace": ns, "subject": subject, "role": "viewer"},
        )
        assert r.status_code == 422, r.text[:300]
        assert r.json()["detail"]["reason"] == "public_reserved"
    listed = _post(control_plane_url, admin, "grants.list", {"org": org, "namespace": ns})
    assert listed.status_code == 200, listed.text[:300]
    assert "public" not in {str(g.get("subject", "")).lower() for g in listed.json()["rows"]}
