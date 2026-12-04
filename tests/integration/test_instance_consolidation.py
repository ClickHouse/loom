"""`loom instance export` and `loom instance import` against a real ClickHouse: one org
moves into another that already has an account and a namespace with the same names. The
dry run refuses until the map settles both; the apply lands them under the mapped names
with every field of the source rows, merges a third namespace into the target's, leaves
the target's own rows alone, and a second apply of the same plan writes nothing."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from server.core.ch import get_client
from tests.integration._resources import unique_org

ROOT = Path(__file__).resolve().parents[2]
pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("ch_target_required")]

HASH = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA"
KEYS = ("deploys", "oncall")
# What a restore owns on a row it writes: everything else is the source's.
RESTORED = {"version", "version_text", "actor", "source_class"}


@pytest.fixture(autouse=True)
async def ch() -> Any:
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


async def _account(ch: Any, org: str, name: str, email: str, active: bool = True) -> None:
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await ch.insert(
        "loom.namespaces",
        [
            {
                "org": org,
                "namespace": name,
                "owner_email": name,
                "contact_email": email,
                "password_hash": HASH,
                "description": "",
                "tags": [],
                "active": active,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
        ],
    )


def _op(url: str, token: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{name}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )
    assert r.status_code == 200, (name, r.text)
    out: dict[str, Any] = r.json()
    return out


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "server.cli", "instance", *args],
        cwd=ROOT,
        env=os.environ,
        capture_output=True,
        text=True,
        timeout=300,
    )


def _get(url: str, token: str, org: str, namespace: str, key: str) -> dict[str, Any]:
    body = {"org": org, "namespace": namespace, "agent": "a", "memory_key": key}
    return _op(url, token, "memory.get", body)


async def test_an_org_moves_into_a_live_one_under_the_map(
    ch: Any, control_plane_url: str, mint_test_token: Any, tmp_path: Path
) -> None:
    src, dst = unique_org("isrc"), unique_org("idst")
    s = mint_test_token(org=src, roles=["admin"])
    t = mint_test_token(org=dst, roles=["admin"])
    await _account(ch, src, "alice", "alice@src.test")
    _op(
        control_plane_url,
        s,
        "namespace.register",
        {"org": src, "namespace": "team", "owner_email": "alice"},
    )
    _op(
        control_plane_url,
        s,
        "grants.create",
        {"org": src, "namespace": "team", "subject": "alice", "role": "writer"},
    )
    for key in KEYS:
        body = {"org": src, "namespace": "team", "agent": "a", "memory_key": key}
        _op(control_plane_url, s, "memory.set", {**body, "value": f"the team's {key} rule"})
    notes = {"org": src, "namespace": "notes", "owner_email": "alice"}
    _op(control_plane_url, s, "namespace.register", notes)
    standup = {"org": src, "namespace": "notes", "agent": "a", "memory_key": "standup"}
    _op(control_plane_url, s, "memory.set", {**standup, "value": "standup is at ten"})
    # The target's own alice and team are someone else's.
    await _account(ch, dst, "alice", "alice@dst.test")
    _op(
        control_plane_url,
        t,
        "namespace.register",
        {"org": dst, "namespace": "team", "owner_email": "alice"},
    )
    theirs = {"org": dst, "namespace": "team", "agent": "a", "memory_key": KEYS[0]}
    _op(control_plane_url, t, "memory.set", {**theirs, "value": "the target's own rule"})

    bundle = tmp_path / "bundle"
    out = _cli("export", "--org", src, "--out", str(bundle))
    assert out.returncode == 0, out.stderr
    # A source is another deployment: its accounts do not sign in to this one.
    await _account(ch, src, "alice", "alice@src.test", active=False)

    mapping = tmp_path / "map.yaml"
    mapping.write_text(yaml.safe_dump({"orgs": {src: dst}}))
    refused = _cli("import", "--bundle", str(bundle), "--map", str(mapping))
    assert refused.returncode == 1, refused.stderr
    proposals = yaml.safe_load(refused.stdout.split("plan again):\n", 1)[1])
    assert proposals == {
        "namespaces": {f"{src}/team": {"rename": "team-legacy"}},
        # The minted token's subject: no account, email or principal the target knows.
        "subjects": {f"{src}/alice": {"claim": "alice-legacy"}, f"{src}/test-suite": "drop"},
    }
    proposals["namespaces"][f"{src}/notes"] = {"merge": "team"}
    mapping.write_text(yaml.safe_dump({"orgs": {src: dst}, **proposals}))
    dry = _cli("import", "--bundle", str(bundle), "--map", str(mapping))
    assert dry.returncode == 0, dry.stdout + dry.stderr
    digest = re.search(r"^plan (\w+)$", dry.stdout, re.M)
    assert digest, dry.stdout
    plan = ("--map", str(mapping), "--expect-plan", digest[1], "--apply")
    applied = _cli("import", "--bundle", str(bundle), *plan)
    assert applied.returncode == 0, applied.stdout + applied.stderr

    versions = {}
    for key in KEYS:
        before = _get(control_plane_url, s, src, "team", key)
        after = _get(control_plane_url, t, dst, "team-legacy", key)
        assert before["found"] and after["found"]
        assert {k for k in before if before[k] != after[k]} == RESTORED
        assert (after["source_class"], after["actor"]) == ("imported", "process:cli:instance")
        versions[key] = after["version"]
    assert _get(control_plane_url, t, dst, "team", KEYS[0])["value"] == "the target's own rule"
    assert not _get(control_plane_url, t, dst, "team", KEYS[1])["found"]
    # A merge writes through memory.bulk_set: the fact and its validity are the source's.
    before = _get(control_plane_url, s, src, "notes", "standup")
    merged = _get(control_plane_url, t, dst, "team", "standup")
    assert (merged["value"], merged["memory_type"]) == (before["value"], before["memory_type"])
    assert merged["valid_at"] == (before["valid_at"] or before["created_at"])
    assert (merged["source_class"], merged["actor"]) == ("imported", "process:cli:instance")
    versions["standup"] = merged["version"]

    accounts = await ch.query_all(
        "SELECT namespace, owner_email, contact_email, password_hash FROM loom.namespaces FINAL "
        "WHERE org = {org:String} AND namespace IN ('alice', 'alice-legacy') ORDER BY namespace",
        params={"org": dst},
    )
    assert [tuple(r.values()) for r in accounts] == [
        ("alice", "alice", "alice@dst.test", HASH),
        ("alice-legacy", "alice-legacy", "alice@src.test", HASH),
    ]
    grants = await ch.query_all(
        "SELECT namespace, subject, role FROM loom.namespace_grants FINAL "
        "WHERE org = {org:String} AND revoked_at IS NULL ORDER BY namespace, subject",
        params={"org": dst},
    )
    assert ("team-legacy", "alice-legacy", "writer") in [tuple(r.values()) for r in grants]
    assert all(r["namespace"] != "team" for r in grants if r["subject"] == "alice-legacy")

    audit = (
        "SELECT event_type, namespace, JSONExtractString(subject, 'plan') AS plan "
        "FROM loom.audit_log WHERE org = {org:String} AND event_type LIKE 'instance.import%' "
        "ORDER BY event_type, namespace SETTINGS select_sequential_consistency = 1"
    )
    landed = [tuple(r.values()) for r in await ch.query_all(audit, params={"org": dst})]
    assert landed == [
        (event, name, digest[1])
        for event in ("instance.import", "instance.import.done")
        for name in ("alice-legacy", "team", "team-legacy")
    ]

    again = _cli("import", "--bundle", str(bundle), *plan)
    assert again.returncode == 0, again.stdout + again.stderr
    assert f"plan {digest[1]}" in again.stdout
    assert [tuple(r.values()) for r in await ch.query_all(audit, params={"org": dst})] == landed
    for key in KEYS:
        assert _get(control_plane_url, t, dst, "team-legacy", key)["version"] == versions[key]
    assert _get(control_plane_url, t, dst, "team", "standup")["version"] == versions["standup"]
