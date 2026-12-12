"""memory.instructions_sync against a running server: a sync records which memories a
repository's instruction files carry, memory.get shows the refs, a marker the caller cannot
reach answers as a random one does, and an erasure deletes the refs.

Skips without LOOM_BASE_URL (tests/integration/conftest.py); the residue checks also need
LOOM_CH_HOST. The marker of a same-org namespace the token cannot read is checked only on
a server that enforces auth.
"""

from __future__ import annotations

import time
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

AGENT = "it"


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def _ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _auth_enforced(base: str) -> bool:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        return c.post("/v1/memory.instructions_sync", json={}).status_code == 401


class _Repo:
    """One org's memories tagged with one repository, and syncs at ever later commits."""

    def __init__(self, base: str, mint: Any, org: str, repo_id: str) -> None:
        self.base, self.org, self.tag = base, org, f"repo:{repo_id}"
        self.admin = mint(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
        self._at = int(time.time()) - 10_000

    def remember(self, namespace: str, key: str, user_id: str = "-") -> dict[str, Any]:
        body = {
            "org": self.org,
            "namespace": namespace,
            "agent": AGENT,
            "user_id": user_id,
            "memory_key": key,
            "value": f"Run the formatter before each commit ({key}).",
            "tags": [self.tag],
        }
        return _ok(self.base, self.admin, "memory.set", body)

    def sync(self, token: str, namespaces: list[str], markers: list[str]) -> dict[str, Any]:
        """One sync at a commit later than the last; every marker in AGENTS.md."""
        self._at += 1
        body = {
            "org": self.org,
            "repo": self.tag,
            "repo_name": "acme/widgets",
            "commit": uuid.uuid4().hex + uuid.uuid4().hex[:8],
            "committed_at": self._at,
            "namespaces": namespaces,
            "markers": [{"marker": m, "path": "AGENTS.md"} for m in markers],
        }
        return _ok(self.base, token, "memory.instructions_sync", body)

    def sync_until_present(self, token: str, namespaces: list[str], markers: list[str]) -> None:
        """Sync until every marker is present: under the Postgres memory authority the
        lookup reads ClickHouse's copy of the memory, which can lag a write by seconds."""
        for _ in range(30):
            if self.sync(token, namespaces, markers)["present"] == len(markers):
                return
            time.sleep(1)
        pytest.fail("the markers never resolved")


def _marker(written: dict[str, Any]) -> str:
    return f"loom:{written['memory_id'].replace('-', '')[:12]}.{written['content_sha256'][:8]}"


def _refs(ch: Any, org: str) -> set[tuple[str, str, str]]:
    """`(namespace, user_id, state)` of every ref row the table holds for the org, old
    versions included."""
    rows = ch.query(
        "SELECT DISTINCT namespace, user_id, toString(state) FROM loom.memory_instruction_refs "
        "WHERE org = {org:String}",
        parameters={"org": org},
    ).result_rows
    return {(str(r[0]), str(r[1]), str(r[2])) for r in rows}


def test_sync_records_refs_and_memory_get_shows_them(
    control_plane_url: str, mint_test_token: Any
) -> None:
    org, ns = unique_org("instructions"), f"app-{uuid.uuid4().hex[:6]}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    written = repo.remember(ns, "conventions/format")
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    repo.sync_until_present(writer, [ns], [_marker(written)])

    got = _ok(
        control_plane_url,
        repo.admin,
        "memory.get",
        {"org": org, "namespace": ns, "agent": AGENT, "memory_key": "conventions/format"},
    )
    [ref] = got["instruction_refs"]
    assert (ref["repo"], ref["repo_name"], ref["path"]) == (repo.tag, "acme/widgets", "AGENTS.md")
    assert (ref["state"], ref["current"]) == ("present", True)
    by_id = _ok(
        control_plane_url,
        repo.admin,
        "memory.get_by_id",
        {"org": org, "memory_id": written["memory_id"]},
    )
    assert by_id["instruction_refs"] == got["instruction_refs"]

    # The line gone from a later commit: the ref is declined, and the memory reads so.
    assert repo.sync(writer, [ns], [])["declined"] == 1
    got = _ok(
        control_plane_url,
        repo.admin,
        "memory.get",
        {"org": org, "namespace": ns, "agent": AGENT, "memory_key": "conventions/format"},
    )
    assert [r["state"] for r in got["instruction_refs"]] == ["declined"]


def test_foreign_marker_equals_random(control_plane_url: str, mint_test_token: Any) -> None:
    """A marker of another org's memory, of a same-org namespace the token cannot read, and
    a random one give the same answer: nothing tells the caller such a memory exists."""
    org, repo_id = unique_org("instructions-foreign"), uuid.uuid4().hex[:10]
    tag = uuid.uuid4().hex[:6]
    mine, hidden = f"app-{tag}", f"hidden-{tag}"
    repo = _Repo(control_plane_url, mint_test_token, org, repo_id)
    other = _Repo(control_plane_url, mint_test_token, unique_org("instructions-other"), repo_id)
    writer = mint_test_token(org=org, namespaces=[mine], roles=["writer"])

    markers = [_marker(other.remember("app", "conventions/format")), "loom:0123456789ab.01234567"]
    if _auth_enforced(control_plane_url):
        markers.append(_marker(repo.remember(hidden, "conventions/format")))
    answers = [repo.sync(writer, [mine, hidden], [m]) for m in markers]
    assert answers[0]["unmatched"] == 1
    assert answers[0]["unwritable_namespaces"] == []
    assert all(a == answers[0] for a in answers), answers


def test_erasure_deletes_the_refs(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A user erasure deletes the refs of the user's memories and leaves the watermark; a
    namespace erasure deletes every ref of the namespace."""
    org = unique_org("instructions-erasure")
    tag = uuid.uuid4().hex[:6]
    ns, kept = f"app-{tag}", f"kept-{tag}"
    repo = _Repo(control_plane_url, mint_test_token, org, uuid.uuid4().hex[:10])
    alice = repo.remember(ns, "conventions/format", user_id="alice")
    shared = repo.remember(ns, "conventions/lint")
    elsewhere = repo.remember(kept, "conventions/format")
    writer = mint_test_token(org=org, namespaces=[ns, kept], roles=["writer"])
    repo.sync_until_present(writer, [ns, kept], [_marker(m) for m in (alice, shared, elsewhere)])
    assert _refs(ch_client, org) == {
        (ns, "alice", "present"),
        (ns, "-", "present"),
        (ns, "-", "synced"),
        (kept, "-", "present"),
        (kept, "-", "synced"),
    }

    def erase(scope_type: str, scope_value: str) -> None:
        body = {"org": org, "scope_type": scope_type, "scope_value": scope_value}
        result = _ok(control_plane_url, repo.admin, "erasure.request", body | {"requester": "it"})
        assert result["status"] == "completed", result

    erase("user_id", "alice")
    assert (ns, "alice", "present") not in _refs(ch_client, org)
    assert (ns, "-", "synced") in _refs(ch_client, org)
    erase("namespace", ns)
    assert _refs(ch_client, org) == {(kept, "-", "present"), (kept, "-", "synced")}
