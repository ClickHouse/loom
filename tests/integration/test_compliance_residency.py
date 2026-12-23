# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The evidence pack's residency and upstream hosts against a live server: the residency
file is the same bytes in two orgs' packs, a statement row first and then the places the
deployment's settings keep and send tenant data, each host alone, never a URL's user,
path or query; and an org's governance file names its own source with its kind's API
host, and nothing of another org's source."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from server.clients import gdrive
from server.insights.domain.compliance import host_of
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source
from tests.integration.test_compliance_export import (  # noqa: F401 — fixtures named in signatures
    ORG,
    SHAPE_ORG,
    _export,
    _rows,
    _window,
    audit_key,
    org_shape,
    tokens,
)


def test_the_residency_file_is_the_same_in_every_orgs_pack(
    control_plane_url: str, org_shape: dict[str, str], tokens: dict[str, str], tmp_path: Path
) -> None:
    files = []
    for org, token in ((SHAPE_ORG, org_shape["org_admin"]), (ORG, tokens["org_admin"])):
        body = {"org": org, "sections": ["residency"], **_window(1)}
        out = tmp_path / org
        out.mkdir()
        _, pack = _export(control_plane_url, token, body, out)
        files.append(pack["residency.jsonl"])
    assert files[0] == files[1]
    rows = _rows(files[0])
    assert rows[0]["kind"] == "statement"
    assert {r["kind"] for r in rows[1:]} <= {"store", "provider"}
    for row in rows[1:]:
        assert row["setting"] and set(row) - {"kind", "setting"} in ({"host"}, {"region"}), row
        assert not any(c in row.get("host", "") for c in "/@?:"), row
    assert any(r["setting"] == "ch_host" for r in rows[1:])


def test_an_orgs_governance_names_its_own_source_and_its_kinds_api_host(
    control_plane_url: str, org_shape: dict[str, str], ch_client: Any, tmp_path: Path
) -> None:
    """A source registered on the org's collection is listed under the collection with
    its kind's API host as its upstream; a source another org registered at the same time
    appears in no file of the pack."""
    name, elsewhere = f"decks-{uuid.uuid4().hex[:8]}", f"decks-{uuid.uuid4().hex[:8]}"
    seed_source(ch_client, SHAPE_ORG, org_shape["c1"], name)
    seed_source(ch_client, unique_org("evidence-elsewhere"), "team", elsewhere)
    body = {"org": SHAPE_ORG, "sections": ["governance"], **_window(1)}
    _, files = _export(control_plane_url, org_shape["org_admin"], body, tmp_path)
    [row] = [r for r in _rows(files["governance.jsonl"]) if r.get("name") == name]
    assert (row["namespace"], row["kind"], row["upstream_host"]) == (
        org_shape["c1"],
        "gdrive",
        host_of(gdrive.ORIGIN),
    )
    assert "held_by" not in row
    assert not any(elsewhere.encode() in data for data in files.values())
