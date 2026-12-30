"""An evidence bundle carried across namespaces keeps the label of the reads it came from,
over HTTP. A bot exports the chunks of a restricted namespace under a run and imports them,
under the same run, into another namespace: the import stores them in that namespace's
derived shadow with the restricted namespace's label, and names no shadow in any answer. A
reader of the target who does not read the restricted namespace is served no such chunk by
`memory.export_evidence` or `memory.search`; a reader of both is served it by each.

Skips without LOOM_BASE_URL, and on a server that does not enforce auth (an auth-off server
labels no write). The ClickHouse read of where the chunk is stored skips under the Postgres
authority.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted, wait_until
from tests.integration._resources import auth_on_sync, unique_org

SHADOW = "~derived"
TEXT = "The lighthouse keeper logs the tide tables before every winter storm."
QUERY = "lighthouse keeper tide tables winter storm"


def _post(base: str, token: str, op: str, body: dict[str, Any], run: str = "") -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"}
    if run:
        headers["X-Loom-Run-Id"] = run
    with httpx.Client(base_url=base, timeout=60.0) as c:
        r = c.post(f"/v1/{op}", json=body, headers=headers)
    # No answer that serves names a shadow.
    if r.status_code < 300:
        assert SHADOW not in r.text, f"{op} named a shadow: {r.text[:400]}"
    return r


def _ok(base: str, token: str, op: str, body: dict[str, Any], run: str = "") -> dict[str, Any]:
    r = _post(base, token, op, body, run)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


def _postgres(base: str) -> bool:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return bool(c.get("/v1/health").json().get("storage_authority") == "postgres")


@pytest.mark.slow
def test_a_bundle_imported_from_a_restricted_read_is_served_only_to_its_readers(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    base = control_plane_url
    if not auth_on_sync(base):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    tag = uuid.uuid4().hex[:6]
    org, src, dst, session = unique_org("import-label"), f"src-{tag}", f"dst-{tag}", f"s-{tag}"

    def token(*namespaces: str, role: str) -> str:
        subject = f"sa:import-{uuid.uuid4().hex[:6]}"
        return str(
            mint_test_token(org=org, namespaces=list(namespaces), roles=[role], subject=subject)
        )

    # The restricted namespace's chunk, written by a bot that read nothing: unlabelled there.
    seed = {"org": org, "namespace": src, "agent": "a"}
    chunk = {"session_id": session, "chunk_index": 0, "content": TEXT}
    wrote = _ok(
        base, token(src, role="writer"), "memory.import_evidence", {**seed, "chunks": [chunk]}
    )
    assert wrote["chunks_written"] == 1, wrote

    # A bot that reads both exports it under a run and imports the bundle into `dst`.
    bot = token(src, dst, role="writer")
    run = f"run-{uuid.uuid4().hex[:10]}"
    begun = {"org": org, "namespace": dst, "agent": "a", "run_id": run, "goal": "carry"}
    _ok(base, bot, "run.begin", begun)
    asked = {"org": org, "namespace": src, "kind": "chunks", "session_id": session}
    bundle = wait_until(
        lambda: _ok(base, bot, "memory.export_evidence", asked, run)["chunks"],
        max_wait=15.0,
        description="the restricted namespace's chunk exported",
    )
    assert [c["content"] for c in bundle] == [TEXT]
    body = {"org": org, "namespace": dst, "agent": "a", "chunks": bundle}
    assert _ok(base, bot, "memory.import_evidence", body, run)["chunks_written"] == 1
    if not _postgres(base):
        stored = ch_client.query(
            "SELECT namespace, label_set_id FROM loom.memory_chunks FINAL"
            " WHERE org = {org:String} AND session_id = {s:String}"
            " AND namespace IN ({dst:String}, {shadow:String}) AND tombstoned_at IS NULL",
            parameters={"org": org, "s": session, "dst": dst, "shadow": f"{dst}{SHADOW}"},
        ).result_rows
        assert [(ns, set_id != 0) for ns, set_id in stored] == [(f"{dst}{SHADOW}", True)]
    # The import stored the shadow's first label set: another server process serves the
    # chunk from its next watermark poll.
    acl_change_adopted()

    def exported(reader: str) -> list[str]:
        ask = {"org": org, "namespace": dst, "kind": "chunks", "session_id": session}
        return [c["content"] for c in _ok(base, reader, "memory.export_evidence", ask)["chunks"]]

    def found(reader: str) -> bool:
        ask = {"org": org, "namespace": dst, "agent": "a", "query": QUERY, "fresh": True}
        hits = _ok(base, reader, "memory.search", ask).get("results", [])
        return f"chunk:{session}:0" in {str(h.get("memory_key")) for h in hits}

    both = token(dst, src, role="viewer")
    assert wait_until(lambda: exported(both), max_wait=30.0, description="exported") == [TEXT]
    wait_until(lambda: found(both), max_wait=60.0, description="the chunk searchable")

    only_dst = token(dst, role="viewer")
    assert exported(only_dst) == []
    assert found(only_dst) is False
