"""context.pack's `other_namespaces` section against a live server: a granted namespace
reaches a member's pack once the member has acknowledged the grant."""

from __future__ import annotations

import uuid
from typing import Any

import httpx

from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import unique_org


def _ok(base: str, token: str, op: str, payload: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{base}/v1/{op}",
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60.0,
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    out: dict[str, Any] = r.json()
    return out


def test_acknowledging_a_grant_puts_the_namespace_in_the_next_pack(
    control_plane_url: str, mint_test_token
) -> None:
    """Fails when the pack after `namespace.mark_seen` lacks the section, or the pack
    before it has it."""
    org = unique_org("pack-others")
    tag = uuid.uuid4().hex[:8]
    home, team = f"home-{tag}", f"team-{tag}"
    owner = mint_test_token(
        org=org, namespaces=[team], roles=["admin", "writer"], subject=f"owner-{tag}"
    )
    member = mint_test_token(org=org, namespaces=[home], roles=["writer"], subject=f"member-{tag}")
    scope = {"org": org, "namespace": team}
    _ok(control_plane_url, owner, "namespace.register", {**scope, "owner_email": f"owner-{tag}"})
    guide = {"content": "Keys are area/topic.", "summary": "Team rules", "expected_revision": 0}
    _ok(control_plane_url, owner, "namespace.guide_set", {**scope, **guide})
    pin = {"agent": "setup", "memory_key": "rules/lint", "value": "Run make lint before a push."}
    _ok(control_plane_url, owner, "memory.pin", {**scope, **pin})
    grant = {"subject": f"member-{tag}", "role": "viewer"}
    _ok(control_plane_url, owner, "grants.create", {**scope, **grant})
    acl_change_adopted()

    def pack() -> dict[str, Any]:
        body = {"org": org, "namespace": home, "agent": "a", "mode": "startup"}
        return _ok(control_plane_url, member, "context.pack", body)

    def reads_the_pin() -> bool:
        listing = _ok(control_plane_url, member, "memory.list", {**scope, "agent": "*"})
        return any(e["memory_key"] == "rules/lint" for e in listing["entries"])

    # The grant lets the member read the namespace; it does not put it in a pack.
    wait_until(reads_the_pin, description="the member to read the granted namespace")
    before = pack()
    assert "other_namespaces" not in before["sections"]
    assert "other_namespaces" not in before["section_meta"]
    assert team not in before["rendered"]

    _ok(control_plane_url, member, "namespace.mark_seen", scope)

    def served() -> dict[str, Any] | None:
        out = pack()
        return out if "other_namespaces" in out["sections"] else None

    after = wait_until(served, description="the acknowledged namespace in the pack")
    section = after["sections"]["other_namespaces"]
    assert section.startswith(f"- [guide:{team}/1 by=")
    assert "Team rules" in section and "Keys are area/topic." in section
    assert f"- [memory:{team}/rules/lint by=" in section
    assert "Run make lint before a push." in section
    meta = after["section_meta"]["other_namespaces"]
    assert meta["namespaces"] == [team]
    tagged = f"<other_namespaces>\n{section}\n</other_namespaces>"
    assert tagged in after["rendered"]
    assert meta["added_chars"] == len(tagged) + 2
    assert after["stable_sections"][0] == "other_namespaces"
