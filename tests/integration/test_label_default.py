"""A namespace's default label set through `namespace.register` on the real schema: an org
admin's change answers a dry run of who loses reach and writes nothing, and its
`preview_sha256` confirms it, filing one audit row. From then on the namespace is served
only to a token that reads every namespace the label names: a token that reads the
namespace alone is answered in the words of a namespace that does not exist. A namespace
admin who is no org admin is refused a change of the label and saves the settings that
take no dry run; a grant added since a dry run refuses its confirm and stores nothing; MCP
refuses a label field, a dry run's included; and another org's admin naming this org's
namespace is answered as for a namespace nobody created.

A defect these fail on: a dry run that writes, a confirm the value does not match, a label
setting stored without its audit row, a labelled namespace served to a token that lacks
the label or refused to one that holds it, a refusal that tells the namespace exists, a
label change by a namespace admin, a stale confirm that stores the change, an agent that
changes or previews the label over MCP, and a validation message that confirms another
org's namespace.

The bot writes the label applies to, the copies it carries and a server a release behind
are covered by the label write tests and the rolling-upgrade gate, not here. Skips without
LOOM_BASE_URL and LOOM_CH_HOST, with auth off, where every caller reads every namespace,
and while a replica a release behind refuses label changes.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

OWNER = "ada@example.com"
# One grant cache TTL (`grant_cache_ttl_seconds`) and a read: a replica that did not take
# the write reads the new label state by then.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0
_AUDITED = (
    "SELECT count() FROM loom.audit_log WHERE org = {org:String} AND namespace = {ns:String}"
    " AND event_type = 'namespace.label_settings'"
)


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return dict(r.json())


def _detail(r: httpx.Response) -> dict[str, Any]:
    return dict(r.json().get("detail") or {})


@dataclass
class _World:
    """An org with namespaces `t` (holding one memory) and `k`, both registered by its org
    admin `boss`, and the call that changes `t`'s settings."""

    url: str
    mint: Callable[..., str]
    org: str
    t: str
    k: str
    boss: str

    def token(self, namespaces: list[str], *roles: str, subject: str = "") -> str:
        return self.mint(
            org=self.org,
            namespaces=namespaces,
            roles=list(roles),
            subject=subject or f"{roles[0]}-{uuid.uuid4().hex[:6]}@example.com",
            is_service_account=False,
        )

    def set(self, token: str, fields: dict[str, Any]) -> httpx.Response:
        body = {"org": self.org, "namespace": self.t, "owner_email": OWNER, **fields}
        r = _call(self.url, token, "namespace.register", body)
        if r.status_code == 503 and _detail(r).get("reason") == "rollout_incomplete":
            pytest.skip("a replica a release behind refuses label changes")
        return r

    def settings(self) -> dict[str, Any] | None:
        got = _post(self.url, self.boss, "namespace.get", {"org": self.org, "namespace": self.t})
        found = got["label_settings"]
        return dict(found) if found is not None else None

    def labelled(self, default_label: list[str]) -> None:
        """Set `t`'s default label through its dry run and confirm."""
        dry = self.set(self.boss, {"default_label": default_label, "dry_run": True})
        assert dry.status_code == 200, dry.text[:500]
        sha = dry.json()["label_preview"]["preview_sha256"]
        done = self.set(self.boss, {"default_label": default_label, "preview_sha256": sha})
        assert done.status_code == 200, done.text[:500]


def _world(url: str, mint: Callable[..., str], label: str) -> _World:
    org, tag = unique_org(label), uuid.uuid4().hex[:6]
    boss = mint(
        org=org,
        namespaces=["*"],
        roles=["org_admin", "admin", "writer"],
        subject=f"boss-{tag}@example.com",
        is_service_account=False,
    )
    world = _World(url, mint, org, f"team-{tag}", f"hr-{tag}", boss)
    for name in (world.t, world.k):
        _post(
            url, boss, "namespace.register", {"org": org, "namespace": name, "owner_email": OWNER}
        )
    key = {"org": org, "namespace": world.t, "agent": "a", "memory_key": "note"}
    _post(url, boss, "memory.set", {**key, "value": "the launch moved to friday"})
    # With auth on, a namespace the token's claims do not name is refused.
    probe = world.token([world.t], "viewer")
    absent = {**key, "namespace": f"absent-{tag}"}
    if _call(url, probe, "memory.get", absent).status_code != 403:
        pytest.skip("with auth off every caller reads every namespace")
    return world


@pytest.mark.slow
def test_a_default_label_is_set_after_its_dry_run_and_served_to_its_holders(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-default")
    audited = {"org": w.org, "ns": w.t}

    dry = w.set(w.boss, {"default_label": [w.k], "dry_run": True})
    assert dry.status_code == 200, dry.text[:500]
    preview = dry.json()["label_preview"]
    assert len(preview["preview_sha256"]) == 64 and preview["caller_keeps"] is True
    assert not dry.json()["registered"] and w.settings() is None, "a dry run writes nothing"
    assert ch_client.query(_AUDITED, parameters=audited).result_rows == [(0,)]

    done = w.set(w.boss, {"default_label": [w.k], "preview_sha256": preview["preview_sha256"]})
    assert done.status_code == 200, done.text[:500]
    assert done.json()["label_preview"]["preview_sha256"] == ""
    settings = w.settings()
    assert settings is not None and settings["default_label"] == [w.k]
    assert settings["default_label_hidden"] == 0
    wait_until(
        lambda: ch_client.query(_AUDITED, parameters=audited).result_rows == [(1,)],
        max_wait=30,
        description="one audit row of the confirmed change",
    )

    key = {"org": w.org, "namespace": w.t, "agent": "a", "memory_key": "note"}
    holder = w.token([w.t, w.k], "viewer")
    lacking = w.token([w.t], "viewer")
    absent = f"absent-{uuid.uuid4().hex[:6]}"
    want = _detail(_call(w.url, lacking, "memory.get", {**key, "namespace": absent}))

    def refused() -> bool:
        r = _call(w.url, lacking, "memory.get", key)
        if r.status_code != 403:
            return False
        got = _detail(r)
        assert got["code"] == want["code"], r.text[:300]
        assert got["message"].replace(w.t, absent) == want["message"], r.text[:300]
        return True

    wait_until(refused, max_wait=_ADOPTED_S, description="the labelled namespace refused")
    assert _post(w.url, holder, "memory.get", key)["found"] is True


@pytest.mark.slow
def test_a_namespace_admin_saves_only_the_settings_that_take_no_dry_run(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-admin")
    w.labelled([w.k])
    subject = f"nadia-{uuid.uuid4().hex[:6]}@example.com"
    grant = {"org": w.org, "namespace": w.t, "subject": subject, "role": "admin"}
    _post(w.url, w.boss, "grants.create", grant)
    admin = w.token([w.t, w.k], "admin", subject=subject)

    org_admins: list[dict[str, Any]] = [{"default_label": []}, {"working_for": ["triage-bot"]}]
    for fields in org_admins:
        r = w.set(admin, {**fields, "dry_run": True})
        assert r.status_code == 403, r.text[:300]
        assert "set by an org admin" in _detail(r)["message"], r.text[:300]

    r = w.set(admin, {"declassify_review": True})
    assert r.status_code == 200, r.text[:500]
    settings = w.settings()
    assert settings is not None and settings["declassify_review"] is True
    assert settings["default_label"] == [w.k]


@pytest.mark.slow
def test_a_grant_added_since_the_dry_run_refuses_its_confirm(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-stale")
    w.labelled([w.k])
    dry = w.set(w.boss, {"default_label": [], "dry_run": True})
    assert dry.status_code == 200, dry.text[:500]
    sha = dry.json()["label_preview"]["preview_sha256"]

    grant = {"org": w.org, "namespace": w.t, "subject": "fay@example.com", "role": "viewer"}
    _post(w.url, w.boss, "grants.create", grant)
    stale = w.set(w.boss, {"default_label": [], "preview_sha256": sha})
    assert stale.status_code == 409, stale.text[:300]
    assert (_detail(stale)["code"], _detail(stale)["reason"]) == (
        "PRECONDITION_FAILED",
        "preview_changed",
    )
    settings = w.settings()
    assert settings is not None and settings["default_label"] == [w.k], "nothing was stored"


@pytest.mark.slow
def test_mcp_refuses_a_label_change_and_its_dry_run(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-mcp")
    for arguments in (
        {"default_label": [w.k], "dry_run": True},
        {"default_label": [w.k]},
        {"declassify_review": True},
    ):
        call = {
            "name": "loom_op",
            "arguments": {
                "op": "namespace.register",
                "arguments": {
                    "org": w.org,
                    "namespace": w.t,
                    "owner_email": OWNER,
                    **arguments,
                },
            },
        }
        r = httpx.post(
            f"{w.url}/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={
                "Authorization": f"Bearer {w.boss}",
                "Mcp-Session-Id": uuid.uuid4().hex,
                "Accept": "application/json, text/event-stream",
            },
            timeout=60,
        )
        assert r.status_code == 200, r.text[:400]
        result = r.json()["result"]
        assert result.get("isError") is True, result
        body = result["structuredContent"]
        assert body["code"] == "OP_NOT_ON_MCP", body
        assert "Namespace settings" in body["instead"] and "loom namespace set" in body["instead"]
    assert w.settings() is None, "nothing was changed"


@pytest.mark.slow
def test_another_orgs_admin_naming_this_orgs_namespace_reads_it_as_absent(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    w = _world(control_plane_url, mint_test_token, "label-tenant")
    other = unique_org("label-tenant-other")
    stranger = mint_test_token(
        org=other,
        namespaces=["*"],
        roles=["org_admin", "admin", "writer"],
        subject="stranger@example.com",
        is_service_account=False,
    )
    own = f"ops-{uuid.uuid4().hex[:6]}"
    body = {"org": other, "namespace": own, "owner_email": OWNER}
    _post(w.url, stranger, "namespace.register", body)
    absent = f"absent-{uuid.uuid4().hex[:6]}"
    answers = {}
    for name in (w.k, absent):
        r = _call(
            w.url,
            stranger,
            "namespace.register",
            {**body, "default_label": [name], "dry_run": True},
        )
        if r.status_code == 503 and _detail(r).get("reason") == "rollout_incomplete":
            pytest.skip("a replica a release behind refuses label changes")
        detail = _detail(r) if r.status_code != 200 else {}
        preview = dict(r.json().get("label_preview") or {}) if r.status_code == 200 else {}
        preview.pop("preview_sha256", None)  # the value covers the name sent
        message = str(detail.get("message", "")).replace(name, "<name>")
        answers[name] = (r.status_code, detail.get("reason"), message, preview)
    # The other org's namespace and one nobody created answer alike, whatever the answer.
    assert answers[w.k] == answers[absent]
