# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The evidence pack's access sections against a live server: for an org
admin and a platform admin, the `credentials` and `bots` files hold the allowlisted
projection of the same listings the same token reads, every file keeps the allowlisted
fields alone, the `grants` file lists the collection the org admin holds a viewer grant
on, and the manifest names the caller's reach in its role's fixed sentence; the access
files of two adjacent one-hour windows are the same bytes. Needs a server that enforces
auth, as `test_compliance_export.py` does."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.insights.app.compliance_sections import ALLOWLIST, project
from server.insights.domain.compliance import MANIFEST_SENTENCES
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
    role = "org_admin" if who == "org_admin" else "platform_admin"
    assert (manifest["scope"], manifest["role"]) == ("caller_reach", role)
    assert manifest["scope_statement"] == MANIFEST_SENTENCES[role]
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
    bots = _listing(control_plane_url, token, "/v1/admin/bots.list", {"org": SHAPE_ORG}, "bots")
    consents = _listing(
        control_plane_url,
        token,
        "/v1/delegation.list",
        {"org": SHAPE_ORG, "scope": "org", "limit": 200},
        "delegations",
    )
    expected = [project("bots", b) for b in bots] + [project("bots", d) for d in consents]
    assert _rows(files["bots.jsonl"]) == expected
    grants = _rows(files["grants.jsonl"])
    namespaces = [g["namespace"] for g in grants]
    assert namespaces == sorted(namespaces)
    if who == "org_admin":
        assert any(g["namespace"] == org_shape["c1"] and g["role"] == "viewer" for g in grants)


def test_the_access_files_are_the_same_for_adjacent_windows(
    control_plane_url: str, org_shape: dict[str, str], tmp_path: Path
) -> None:
    """The access files hold what the listings answer at the export, whatever the window:
    a platform admin's packs of two adjacent one-hour windows differ in their manifests'
    windows alone."""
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
