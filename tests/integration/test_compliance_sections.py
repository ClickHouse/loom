# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The evidence pack's access sections against a live server: for an org admin, with or
without the platform role, the `credentials` file holds the allowlisted projection of the
listing the same token reads, and the `bots` file that of the org admin's bot listing,
each bot's roles cut to the org admin's view, where the listing answers the platform role
every registered role; every file keeps the allowlisted fields alone, the `grants` file
lists the collection the org admin holds a viewer grant on, and the manifest names the
caller's reach in the org admin's fixed sentence; the access files of two adjacent one-hour
windows are the same bytes; and, on the server in this process, the governance file holds
a source's tier check, its override's reason for the namespace's admin alone. Needs a
server that enforces auth, as `test_compliance_export.py` does."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.insights.app.compliance_sections import ALLOWLIST, project
from server.insights.domain.compliance import SCOPE_STATEMENT, Window
from tests.integration.test_compliance_export import (  # noqa: F401 — fixtures named in signatures
    SHAPE_ORG,
    _export,
    _post,
    _rows,
    _window,
    audit_key,
    org_shape,
)

ACCESS = ["grants", "bots", "credentials", "governance", "residency"]


def _listing(base_url: str, token: str, path: str, body: dict[str, Any], key: str) -> list[Any]:
    """The rows `key` of a listing the token reads; none where it is refused, as the
    section reader leaves a refused read out."""
    answered = _post(base_url, token, path, body)
    if answered.status_code == 403:
        return []
    assert answered.status_code == 200, (path, answered.text)
    return answered.json()[key]


@pytest.mark.parametrize("who", ["org_admin", "platform"])
def test_each_access_file_holds_the_allowlisted_rows_of_the_callers_own_reads(
    control_plane_url: str, org_shape: dict[str, str], tmp_path: Path, who: str
) -> None:
    token = org_shape[who]
    body = {"org": SHAPE_ORG, "sections": ACCESS, **_window(1)}
    manifest, files = _export(control_plane_url, token, body, tmp_path)
    assert (manifest["scope"], manifest["role"]) == ("caller_reach", "org_admin")
    assert manifest["scope_statement"] == SCOPE_STATEMENT
    for section in ACCESS:
        for row in _rows(files[f"{section}.jsonl"]):
            assert set(row) <= ALLOWLIST[section], (section, row)
    credentials = _listing(
        control_plane_url,
        token,
        "/v1/credentials.list",
        {"org": SHAPE_ORG, "scope": "org", "limit": 500},
        "credentials",
    )
    assert _rows(files["credentials.jsonl"]) == [project("credentials", c) for c in credentials]
    # The pack is an org admin's, so each bot reads as the org admin's listing shows it.
    listed = "/v1/admin/bots.list", {"org": SHAPE_ORG}, "bots"
    bots = _listing(control_plane_url, org_shape["org_admin"], *listed)
    consents = _listing(
        control_plane_url,
        token,
        "/v1/delegation.list",
        {"org": SHAPE_ORG, "scope": "org", "limit": 200},
        "delegations",
    )
    expected = [project("bots", b) for b in bots] + [project("bots", d) for d in consents]
    assert _rows(files["bots.jsonl"]) == expected
    # Its role on the restricted namespace, which neither admin holds a grant on, is left
    # out of the pack; the token's own listing shows it to the platform role alone.
    vault = f"{org_shape['vault']}=viewer"
    [packed] = [b for b in _rows(files["bots.jsonl"]) if b.get("name") == org_shape["bot"]]
    assert packed["namespace_roles"] == [f"{org_shape['team']}=viewer"]
    own_bots = _listing(control_plane_url, token, *listed)
    [own] = [b for b in own_bots if b["name"] == org_shape["bot"]]
    assert (vault in own["namespace_roles"]) is (who == "platform")
    grants = _rows(files["grants.jsonl"])
    namespaces = [g["namespace"] for g in grants]
    assert namespaces == sorted(namespaces)
    if who == "org_admin":
        assert any(g["namespace"] == org_shape["c1"] and g["role"] == "viewer" for g in grants)


def test_the_access_files_are_the_same_for_adjacent_windows(
    control_plane_url: str, org_shape: dict[str, str], tmp_path: Path
) -> None:
    """The access files hold what the listings answer at the export, whatever the window:
    an org admin's packs of two adjacent one-hour windows, one who is also a platform
    admin, differ in their manifests' windows alone."""
    edge = (datetime.now(UTC) - timedelta(minutes=5)).replace(minute=0, second=0, microsecond=0)
    packs = []
    for i, since in enumerate((edge - timedelta(hours=1), edge)):
        until = since + timedelta(hours=1)
        body = {
            "org": SHAPE_ORG,
            "sections": ACCESS,
            "since": since.isoformat(),
            "until": until.isoformat(),
        }
        (tmp_path / str(i)).mkdir()
        manifest, files = _export(control_plane_url, org_shape["platform"], body, tmp_path / str(i))
        rows = {name: data for name, data in files.items() if name.endswith(".jsonl")}
        packs.append((manifest["window"], rows))
    (earlier_window, earlier), (later_window, later) = packs
    assert earlier_window != later_window
    assert set(earlier) == {f"{s}.jsonl" for s in ACCESS}
    assert earlier == later


async def _governance_rows(token: str, org: str) -> list[dict[str, Any]]:
    """The governance file's rows, as the pack's reader reads them for the caller `token`
    names."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import verify_token
    from server.insights.app.compliance_sections import READERS

    window = Window(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC))
    set_current_auth(verify_token(token))
    try:
        return [row async for page in READERS["governance"].pages(org, window) for row in page]
    finally:
        set_current_auth(None)


async def test_governance_tier_rows_hold_the_override_reason_for_the_namespaces_admin_alone(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any, ch_client: Any
) -> None:
    """On a staging deployment in this process, a production source a namespace admin
    overrode: its row in the governance file holds its tier check, with the override's
    reason in the pack of the namespace's admin and without it in the pack of an org admin
    whose write claim leaves the namespace out, so who is no admin of it; a source of a
    restricted namespace neither caller can list is in neither pack."""
    from server.auth.jwt import mint_token
    from server.core import environment_tier
    from server.settings import settings
    from tests.integration import _in_process
    from tests.integration._resources import seed_namespaces, unique_org
    from tests.integration._sources import CONFIG, put_source

    org, tag = unique_org("evidence-tier"), uuid.uuid4().hex[:6]
    ns, restricted = f"decks-{tag}", f"vault-{tag}"
    seed_namespaces(
        ch_client,
        [
            {"org": org, "namespace": n, "owner_email": "owner@example.com", "classification": c}
            for n, c in ((ns, "standard"), (restricted, "restricted"))
        ],
    )
    reason = f"Release drill {tag}."
    override = environment_tier.TierOverride(
        reason=reason,
        by="human:ana@example.com",
        at=datetime(2026, 3, 2, 9, tzinfo=UTC),
        tier="production",
        deployment_tier="staging",
    )
    for namespace, name in ((ns, "decks"), (restricted, f"vault-decks-{tag}")):
        put_source(
            ch_client,
            {
                "org": org,
                "namespace": namespace,
                "name": name,
                "source_id": str(uuid.uuid4()),
                "kind": "gdrive",
                "config_json": json.dumps(CONFIG),
                "credential_enc": "not-a-sealed-value",
                "created_by": "ana",
                "active": True,
                "tier": "production",
                "tier_override": environment_tier.override_json(override),
            },
        )
    admin = mint_test_token(
        org=org,
        namespaces=[ns],
        roles=["admin", "writer"],
        subject="ana@example.com",
        is_service_account=False,
    )
    auditor = mint_token(
        subject="auditor@example.com",
        org=org,
        namespaces=["personal"],
        roles=["org_admin"],
        write_namespaces=["personal"],
        is_service_account=False,
        ttl_seconds=600,
    )
    monkeypatch.setattr(settings, "environment_tier", "staging")
    async with _in_process.served(monkeypatch):
        own = await _governance_rows(admin, org)
        other = await _governance_rows(auditor, org)

    for rows in (own, other):
        assert f"vault-decks-{tag}" not in json.dumps(rows)
    (mine,) = [r for r in own if r.get("name") == "decks"]
    (theirs,) = [r for r in other if r.get("name") == "decks"]
    for row in (mine, theirs):
        check = row["tier_check"]
        assert (row["namespace"], row["tier"]) == (ns, "production"), row
        assert (check["state"], check["tier"], check["deployment_tier"]) == (
            "override",
            "production",
            "staging",
        )
        assert check["override"]["by"] == "human:ana@example.com"
    assert mine["tier_check"]["override"]["reason"] == reason
    assert theirs["tier_check"]["override"].get("reason") is None
    assert reason not in json.dumps(other)
