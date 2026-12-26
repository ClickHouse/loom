"""A GitHub source's retention against a running server, under either memory authority:
a 365-day retention names its scope, is previewed, confirmed and, once due, applied by
the governance pass, which removes the issue whose last change is 400 days old, keeps
one opened as long ago and changed since, and keeps the old one a legal hold covers with
a deferred record. The preview counts what the pass removes and what the hold keeps.

The issues are written in this process as the GitHub sync writes them (`native_write`),
the hold is seeded into loom.legal_holds directly, and the pass runs in this process
(`knowledge_source_governance`'s `run_pass`). Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.knowledge.app import document_removals, native_write
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.issues import compose_issue
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.memory.domain.provenance import pipeline_actor
from tests.integration._in_process import run
from tests.integration._resources import unique_org
from tests.integration._sources import put_source
from tests.integration.test_legal_hold_deferral import _seed_hold

NAME = "issues"
REPO = "acme/api"
ITEM = {"type": "repository", "id": REPO, "owner": "acme", "name": "api"}
OP = "knowledge.source.set_retention"


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


def _seed(ch_client: Any, org: str, ns: str) -> None:
    """A GitHub source over one repository, as an add stores it (an add needs a reachable
    installation)."""
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": NAME,
            "source_id": str(uuid.uuid4()),
            "kind": "github",
            "config_json": "{}",
            "items_json": json.dumps([ITEM], sort_keys=True),
            "credential_enc": "not-sealed",
            "created_by": "ana",
            "active": True,
        },
    )


def _entry(n: int, *, opened: datetime, changed: datetime) -> dict[str, Any]:
    """An issue as GitHub lists it."""

    def stamp(at: datetime) -> str:
        return at.strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        "number": n,
        "title": f"Issue {n}",
        "html_url": f"https://github.com/{REPO}/issues/{n}",
        "state": "open",
        "state_reason": None,
        "labels": [],
        "user": {"login": "ana", "id": 501, "type": "User"},
        "body": f"The body of issue {n}.",
        "created_at": stamp(opened),
        "updated_at": stamp(changed),
        "comments": 0,
    }


async def _write(org: str, ns: str, entries: list[dict[str, Any]]) -> None:
    """The issues, written as the GitHub sync writes them."""
    from server.knowledge.store import sources as store

    src = await store.get_source(org, ns, NAME)
    assert src is not None
    for entry in entries:
        record = github.record_of(entry, [], REPO)
        composed = compose_issue(record, github.ignore_lists(record, ITEM), store_kind="github")
        assert composed is not None
        with pipeline_actor(SYNC_WORKER_ACTOR):
            written = await native_write.write_native(
                src, github.document(entry, composed, REPO, digest="")
            )
        assert written == "written", entry["number"]


def _live(url: str, token: str, org: str, ns: str, uri: str) -> bool:
    got = _post(url, token, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri})
    assert got.status_code == 200, got.text[:300]
    body = got.json()
    return bool(body.get("found")) and not body.get("superseded")


def _due_now(ch_client: Any, org: str, ns: str, change_id: str) -> None:
    """The change's hour has passed: a newer version of its row, due a minute ago."""
    rows = ch_client.query(
        "SELECT * FROM loom.knowledge_source_changes FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_name = {name:String} "
        "AND change_id = {id:String}",
        parameters={"org": org, "ns": ns, "name": NAME, "id": change_id},
    )
    row = dict(zip(rows.column_names, rows.result_rows[0], strict=True))
    row["deletes_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    row["version"] = int(row["version"]) + 1
    ch_client.insert("loom.knowledge_source_changes", [list(row.values())], column_names=list(row))


def test_a_github_retention_counts_from_each_issue_s_last_change_and_keeps_a_held_one(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.knowledge.workers import source_governance as worker

    org = unique_org("gh-retention")
    ns = f"ghr-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    at = {"org": org, "namespace": ns, "name": NAME}
    _seed(ch_client, org, ns)
    now = datetime.now(UTC)
    long_ago = now - timedelta(days=400)
    old, held, changed = (github.address(REPO, n) for n in (1, 2, 3))
    entries = [
        _entry(1, opened=long_ago, changed=long_ago),
        _entry(2, opened=long_ago, changed=long_ago),
        # Opened as long ago, commented on last week: its last change keeps it.
        _entry(3, opened=long_ago, changed=now - timedelta(days=5)),
    ]
    run(lambda: _write(org, ns, entries))
    _seed_hold(ch_client, org, ns, 1, ("document", held))

    # A retention on an issue source names its scope: every document.
    unscoped = _post(url, admin, OP, {**at, "retention_days": 365, "dry_run": True})
    assert unscoped.status_code == 422, unscoped.text[:300]
    assert unscoped.json()["detail"]["reason"] == "scope_required"

    asked = {**at, "retention_days": 365, "retention_scope": "all"}
    preview = _post(url, admin, OP, {**asked, "dry_run": True})
    assert preview.status_code == 200, preview.text[:300]
    would = preview.json()["would_delete"]
    assert (would["documents"], would["documents_on_hold"]) == (1, 1), would
    assert would["by_type"]["other_document"] == 1

    confirm = {**asked, "confirm": NAME, "preview_sha256": would["preview_sha256"]}
    opened = _post(url, admin, OP, confirm)
    assert opened.status_code == 200, opened.text[:300]
    change = opened.json()["pending_change"]
    assert change["documents"] == 1
    _due_now(ch_client, org, ns, change["id"])
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and _live(url, admin, org, ns, old):
        run(worker.run_pass)

    # The pass removed what the preview counted, and the hold kept the one it named.
    assert not _live(url, admin, org, ns, old)
    assert _live(url, admin, org, ns, held) and _live(url, admin, org, ns, changed)
    waiting = run(lambda: document_removals.deferred_uris(org, ns, source_name=NAME))
    assert waiting == {held}
    after = _post(url, admin, "knowledge.source.inspect", at).json()
    assert (after["retention_days"], after["pending_changes"]) == (365, [])
