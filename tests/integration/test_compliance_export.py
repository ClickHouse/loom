"""`compliance.export` and `POST /v1/compliance/pack` against a live server: the default
plan, a pack that verifies offline, the export's row and audit row naming the manifest's
digest, and the refusals of a window too wide, of another org's admin (as for an org nobody
registered) and of a namespace's admin or viewer."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from loom.compliance_verify import verify_pack  # noqa: E402

from server.auth.jwt import mint_token  # noqa: E402
from tests.integration._eventually import wait_until  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

ORG = unique_org("evidence")
OTHER_ORG = unique_org("evidence-other")
# How long the server's first audit key may take to sign: the credential upkeep worker
# makes it on its first pass.
KEY_WAIT_S = 90.0


def _mint(org: str, namespaces: list[str], roles: list[str], subject: str) -> str:
    return mint_token(subject=subject, org=org, namespaces=namespaces, roles=roles, ttl_seconds=900)


@pytest.fixture(scope="module")
def tokens() -> dict[str, str]:
    return {
        "org_admin": _mint(ORG, ["*"], ["org_admin"], "evidence-admin@example.com"),
        "platform": _mint(ORG, ["*"], ["platform_admin"], "evidence-platform@example.com"),
        "other_org": _mint(OTHER_ORG, ["*"], ["org_admin"], "other-admin@example.com"),
        "ns_admin": _mint(ORG, ["team"], ["admin"], "ns-admin@example.com"),
        "viewer": _mint(ORG, ["team"], ["viewer"], "viewer@example.com"),
    }


def _window(days: int = 7) -> dict[str, str]:
    until = datetime.now(UTC) + timedelta(hours=1)
    return {"since": (until - timedelta(days=days)).isoformat(), "until": until.isoformat()}


def _post(base_url: str, token: str, path: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base_url}{path}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=120.0,
    )


def _plan(base_url: str, token: str, body: dict[str, Any]) -> httpx.Response:
    """The plan, once the server's audit key opens (a fresh server makes its first one on
    the credential upkeep worker's first pass)."""

    def answered() -> httpx.Response | None:
        r = _post(base_url, token, "/v1/compliance.export", body)
        detail = r.json().get("detail") if r.status_code == 503 else None
        waiting = isinstance(detail, dict) and detail.get("reason") == "evidence_unavailable"
        return None if waiting and "audit key" in str(detail.get("message")) else r

    return wait_until(answered, max_wait=KEY_WAIT_S, interval=2.0, description="an audit key")


def test_the_default_plan_names_three_sections_and_its_pack_verifies(
    control_plane_url: str, ch_client: Any, tokens: dict[str, str], tmp_path: Path
) -> None:
    planned = _plan(control_plane_url, tokens["org_admin"], {"org": ORG, **_window()})
    assert planned.status_code == 200, planned.text
    plan = planned.json()
    assert [s["section"] for s in plan["sections"]] == ["audit", "reads_summary", "erasures"]
    assert plan["role"] == "org_admin" and plan["scope"] == "caller_reach"
    assert plan["stream"]["path"] == "/v1/compliance/pack"

    pack = _post(
        control_plane_url, tokens["org_admin"], plan["stream"]["path"], plan["stream"]["body"]
    )
    assert pack.status_code == 200, pack.text[:500]
    assert pack.headers["content-type"] == "application/zip"
    path = tmp_path / "pack.zip"
    path.write_bytes(pack.content)
    result = verify_pack(str(path))
    assert result.code == 0, result.message
    with zipfile.ZipFile(io.BytesIO(pack.content)) as z:
        assert z.namelist() == [
            "audit.jsonl",
            "reads_summary.jsonl",
            "erasures.jsonl",
            "manifest.json",
            "manifest.sig",
        ]
        manifest_raw = z.read("manifest.json")
    manifest = json.loads(manifest_raw)
    digest = hashlib.sha256(manifest_raw).hexdigest()
    assert manifest["org"] == ORG and manifest["role"] == "org_admin"

    def done() -> dict[str, Any] | None:
        rows = ch_client.query(
            "SELECT state, manifest_sha256, key_id FROM loom.compliance_exports FINAL"
            " WHERE org = {org:String} AND manifest_sha256 = {digest:String}",
            parameters={"org": ORG, "digest": digest},
        ).named_results()
        return next(iter(rows), None)

    row = wait_until(done, description="the export's done row")
    assert (row["state"], row["key_id"]) == ("done", manifest["key_id"])

    def audited() -> list[dict[str, Any]]:
        rows = ch_client.query(
            "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
            " AND event_type = 'compliance.exported' AND position(subject, {digest:String}) > 0",
            parameters={"org": ORG, "digest": digest},
        ).named_results()
        return list(rows)

    [exported] = wait_until(audited, description="the compliance.exported row")
    assert json.loads(exported["subject"])["manifest_sha256"] == digest


def test_a_platform_admins_pack_verifies(
    control_plane_url: str, tokens: dict[str, str], tmp_path: Path
) -> None:
    body = {"org": ORG, "sections": ["erasures"], **_window(1)}
    planned = _plan(control_plane_url, tokens["platform"], body)
    assert planned.status_code == 200, planned.text
    plan = planned.json()
    assert plan["role"] == "platform_admin"
    pack = _post(
        control_plane_url, tokens["platform"], plan["stream"]["path"], plan["stream"]["body"]
    )
    assert pack.status_code == 200, pack.text[:500]
    path = tmp_path / "pack.zip"
    path.write_bytes(pack.content)
    assert verify_pack(str(path)).code == 0


def test_a_window_too_wide_is_refused_by_the_plan_and_the_route(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    body = {"org": ORG, **_window(367)}
    for path in ("/v1/compliance.export", "/v1/compliance/pack"):
        refused = _post(control_plane_url, tokens["org_admin"], path, body)
        assert refused.status_code == 422, refused.text
        detail = refused.json()["detail"]
        assert detail["reason"] == "window_too_wide" and detail["max_days"] == 366


def test_compliance_export_out_of_reach_answers_as_missing(
    control_plane_url: str, tokens: dict[str, str]
) -> None:
    """Another org's admin naming the org gets, from the plan and the route, the answer an
    org nobody registered gets, and no plan or pack of it."""
    nobody = unique_org("evidence-none")
    for path in ("/v1/compliance.export", "/v1/compliance/pack"):
        real = _post(control_plane_url, tokens["other_org"], path, {"org": ORG, **_window()})
        missing = _post(control_plane_url, tokens["other_org"], path, {"org": nobody, **_window()})
        assert real.status_code == missing.status_code == 403, (path, real.text, missing.text)
        assert real.json()["detail"]["code"] == missing.json()["detail"]["code"]
        assert real.headers.get("content-type", "").startswith("application/json")


@pytest.mark.parametrize("who", ["ns_admin", "viewer"])
def test_a_caller_without_the_orgs_admin_is_refused(
    control_plane_url: str, tokens: dict[str, str], who: str
) -> None:
    body = {"org": ORG, **_window()}
    for path in ("/v1/compliance.export", "/v1/compliance/pack"):
        refused = _post(control_plane_url, tokens[who], path, body)
        assert refused.status_code == 403, (path, refused.text)
        assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
        assert refused.headers.get("content-type", "").startswith("application/json")
