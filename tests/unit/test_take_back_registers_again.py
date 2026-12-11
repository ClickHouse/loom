"""A repository or tracker source that claims a name back from a soft-deleted directory
row registers it again: the row is live, built as a first row from this add, never behind
the soft-deleted one, and a restriction the name held stays. Every other caller of the
directory writers leaves a soft-deleted row as it is."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.code.app.index.registry as registry
import server.identity.app.namespace_classification as nc
import server.tracker.app.registry as tracker_registry
from tests.unit.code_fixtures import repo_config

LATER = datetime.now(UTC).replace(microsecond=0, tzinfo=None) + timedelta(hours=1)


def _deleted(**over: Any) -> dict[str, Any]:
    """A soft-deleted row from an earlier registration, versioned ahead of this clock."""
    return {
        "org": "acme",
        "namespace": "code-p",
        "owner_email": "ops@x",
        "password_hash": "h",
        "description": "an earlier registration",
        "tags": ["memory"],
        "active": False,
        "kind": "memory",
        "visibility": "private",
        "classification": "standard",
        "join_policy": "inherit",
        "updated_at": LATER,
        **over,
    }


class _Client:
    def __init__(self, existing: dict[str, Any] | None, access: dict[str, Any] | None) -> None:
        self.existing, self.access = existing, access
        self.inserted: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        return self.access if "loom.code_repos" in sql else self.existing

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == "loom.namespaces"
        self.inserted.extend(rows)


def _cfg() -> Any:
    return repo_config(org="acme", namespace="code-p", repo="acme/p", git_branch="master")


ACCESS = {"classification": "standard", "join_policy": "open", "active": True}


@pytest.fixture(autouse=True)
def _reset() -> Any:
    registry.reset_for_tests()
    tracker_registry.reset_for_tests()
    nc.reset()
    yield
    registry.reset_for_tests()
    tracker_registry.reset_for_tests()
    nc.reset()


@pytest.mark.asyncio
async def test_a_claimed_code_name_is_registered_again_as_a_first_row() -> None:
    client = _Client(_deleted(), ACCESS)
    assert await registry.ensure_registered(
        _cfg(), ch=client, sync=False, account_held=True, claimed=True
    )
    (row,) = client.inserted
    assert row["active"] is True and row["kind"] == "code" and row["tags"] == ["code"]
    assert (row["classification"], row["join_policy"]) == ("standard", "open")  # this add's
    assert row["updated_at"] == LATER  # never behind the soft-deleted row
    assert row["owner_email"] == "" and "password_hash" not in row  # nothing carried over


@pytest.mark.asyncio
async def test_an_ingest_pass_leaves_a_soft_deleted_code_row_deleted() -> None:
    client = _Client(_deleted(), ACCESS)
    assert not await registry.ensure_registered(_cfg(), ch=client, sync=False)
    assert client.inserted == []


@pytest.mark.asyncio
async def test_a_claim_registers_again_a_name_this_process_registered_before() -> None:
    kw = {"sync": False, "account_held": True}
    await registry.ensure_registered(_cfg(), ch=_Client(None, ACCESS), **kw)
    client = _Client(_deleted(), ACCESS)
    assert await registry.ensure_registered(_cfg(), ch=client, **kw, claimed=True)
    assert [r["active"] for r in client.inserted] == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [True, False])
async def test_a_tracker_name_is_registered_again_only_when_claimed(claimed: bool) -> None:
    client = _Client(_deleted(namespace="tracker-ops"), None)
    registered = await tracker_registry.ensure_tracker_registered(
        "acme", "tracker-ops", ch=client, join_policy="open", claimed=claimed
    )
    assert registered is claimed
    if claimed:
        (row,) = client.inserted
        assert row["active"] is True and row["kind"] == "tracker"
        assert row["join_policy"] == "open" and row["updated_at"] == LATER
    else:
        assert client.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "kept"),
    [
        (_deleted(classification="restricted"), True),
        (_deleted(), False),
        (_deleted(classification="restricted", active=True), False),  # in use: refused
        (None, False),
    ],
    ids=["soft-deleted restricted", "soft-deleted standard", "active", "never registered"],
)
async def test_a_name_claimed_back_keeps_its_restriction(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, kept: bool
) -> None:
    """Both adds read it: the tracker spec and the repository's entry turn restricted."""
    from server.code.app import repo_admin
    from server.code.app.index import bootstrap
    from server.tracker.app import sources

    async def _row(org: str, namespace: str, **_k: Any) -> dict[str, Any] | None:
        return row

    monkeypatch.setattr("server.identity.app.registration.namespace_row", _row)
    monkeypatch.setattr(sources, "_namespace_taken", AsyncMock(return_value=False))
    spec = {"namespace": "tracker-ops", "restricted": False, "join_policy": "open"}
    await sources._claim_spec("acme", spec)
    assert spec["restricted"] is kept

    entry = AsyncMock()
    cfg = SimpleNamespace(org="acme", namespace="code-p")
    monkeypatch.setattr(repo_admin, "_namespace_taken", AsyncMock(return_value=False))
    monkeypatch.setattr(repo_admin, "_empty_tracker_links", AsyncMock())
    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("alice", None))
    monkeypatch.setattr("server.identity.app.registration.grant_self_admin", AsyncMock())
    monkeypatch.setattr(repo_admin.reg, "insert_entry", entry)
    monkeypatch.setattr(repo_admin.reg, "refresh_db_repos", AsyncMock())
    monkeypatch.setattr(repo_admin, "registry_repos", lambda: [cfg])
    monkeypatch.setattr(registry, "ensure_registered", AsyncMock(return_value=True))
    monkeypatch.setattr(registry, "sync_maintainers", AsyncMock())
    monkeypatch.setattr(bootstrap, "set_stage", AsyncMock())
    out = await repo_admin._register(
        org="acme",
        namespace="code-p",
        repo="acme/p",
        git_remote="https://github.com/acme/p",
        provider="github",
        branch="master",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        remote_head="abc",
    )
    want = ("restricted", "approval") if kept else ("standard", "open")
    got = entry.await_args.kwargs if entry.await_args else {}
    assert (got["classification"], got["join_policy"]) == want
    assert (out.classification, out.join_policy) == want
