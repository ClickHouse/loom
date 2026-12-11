"""A repository or tracker source that takes a name back from a soft-deleted directory
row registers it again: the row is live, built as a first row from this add, never behind
the soft-deleted one, with the retention, review rule, cost caps and capture choice the
name had, and a restriction the name held stays. Every other caller of the directory
writers leaves a soft-deleted row as it is."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.code.app.index.registry as registry
import server.identity.app.namespace_classification as nc
import server.tracker.app.registry as tracker_registry
from server.core.errors import LoomServerError, ValidationError
from tests.unit.code_fixtures import repo_config

LATER = datetime.now(UTC).replace(microsecond=0, tzinfo=None) + timedelta(hours=1)
KEPT = {
    "retention_days": 30,
    "warm_days": 7,
    "retention_changed_at": LATER - timedelta(days=2),
    "retention_lowered_at": LATER - timedelta(days=2),
    "retention_lengthened_at": LATER - timedelta(days=9),
    "review_policy": "on",
    "daily_cost_cap_usd": 5.0,
    "daily_user_cost_cap_usd": 1.0,
    "capture_generation_io": False,
}


def _deleted(**over: Any) -> dict[str, Any]:
    """A soft-deleted row from an earlier registration, versioned ahead of this clock."""
    return {
        "org": "acme",
        "namespace": "code-p",
        "owner_email": "ops@x",
        "password_hash": "h",
        "contact_email": "ops@x",
        "description": "an earlier registration",
        "tags": ["memory"],
        "active": False,
        "kind": "memory",
        "visibility": "private",
        "classification": "standard",
        "join_policy": "inherit",
        "updated_at": LATER,
        **KEPT,
        **over,
    }


class _Client:
    def __init__(self, existing: dict[str, Any] | None, access: dict[str, Any] | None) -> None:
        self.existing, self.access = existing, access
        self.inserted: list[dict[str, Any]] = []
        self.fail = False

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        return self.access if "loom.code_repos" in sql else self.existing

    async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == "loom.namespaces"
        if self.fail:
            raise TimeoutError("insert timed out")
        self.inserted.extend(rows)


def _cfg() -> Any:
    return repo_config(org="acme", namespace="code-p", repo="acme/p", git_branch="master")


def _first_row(row: dict[str, Any]) -> dict[str, Any]:
    """The inserted row without its `created_at`, which is the write's own clock."""
    created = row.pop("created_at")
    assert created <= LATER
    return row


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
@pytest.mark.parametrize(
    ("access", "classification", "join_policy"),
    [
        (ACCESS, "standard", "open"),
        (
            {**ACCESS, "classification": "restricted", "join_policy": "closed"},
            "restricted",
            "closed",
        ),
    ],
    ids=["standard entry", "restricted entry"],
)
async def test_a_code_name_taken_back_is_registered_again_as_a_first_row(
    access: dict[str, Any], classification: str, join_policy: str
) -> None:
    client = _Client(_deleted(), access)
    assert await registry.ensure_registered(
        _cfg(), ch=client, sync=False, account_held=True, taken_back=True
    )
    (row,) = client.inserted
    assert _first_row(row) == {
        **KEPT,
        "org": "acme",
        "namespace": "code-p",
        "owner_email": "",
        "description": registry.describe(_cfg()),
        "tags": ["code"],
        "active": True,
        "kind": "code",
        "visibility": "private",
        "classification": classification,
        "join_policy": join_policy,
        "updated_at": LATER,  # never behind the soft-deleted row
    }


@pytest.mark.asyncio
async def test_an_ingest_pass_leaves_a_soft_deleted_code_row_deleted() -> None:
    client = _Client(_deleted(), ACCESS)
    assert not await registry._write_row(_cfg(), client)
    assert client.inserted == []


@pytest.mark.asyncio
async def test_a_take_back_registers_again_a_name_this_process_registered_before() -> None:
    assert await registry.ensure_registered(
        _cfg(), ch=_Client(None, ACCESS), sync=False, account_held=True
    )
    assert ("acme", "code-p") in registry._DONE
    client = _Client(_deleted(), ACCESS)
    assert await registry.ensure_registered(
        _cfg(), ch=client, sync=False, account_held=True, taken_back=True
    )
    assert [r["active"] for r in client.inserted] == [True]


def _stub_code_add(monkeypatch: pytest.MonkeyPatch, ensure: AsyncMock) -> dict[str, AsyncMock]:
    """Stubs `repo_admin._register`'s writes for acme/p; returns them by name."""
    from server.code.app import repo_admin
    from server.code.app.index import bootstrap

    stubs = {"entry": AsyncMock(), "stage": AsyncMock(), "sync": AsyncMock(), "ensure": ensure}
    cfg = SimpleNamespace(org="acme", namespace="code-p")
    monkeypatch.setattr(repo_admin, "_namespace_taken", AsyncMock(return_value=False))
    monkeypatch.setattr(repo_admin, "_empty_tracker_links", AsyncMock())
    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("alice", None))
    monkeypatch.setattr("server.identity.app.registration.grant_self_admin", AsyncMock())
    monkeypatch.setattr(repo_admin.reg, "insert_entry", stubs["entry"])
    monkeypatch.setattr(repo_admin.reg, "refresh_db_repos", AsyncMock())
    monkeypatch.setattr(repo_admin, "registry_repos", lambda: [cfg])
    monkeypatch.setattr(registry, "ensure_registered", ensure)
    monkeypatch.setattr(registry, "sync_maintainers", stubs["sync"])
    monkeypatch.setattr(bootstrap, "set_stage", stubs["stage"])
    return stubs


async def _code_add(join_policy: str = "open") -> Any:
    from server.code.app import repo_admin

    return await repo_admin._register(
        org="acme",
        namespace="code-p",
        repo="acme/p",
        git_remote="https://github.com/acme/p",
        provider="github",
        branch="master",
        classification="standard",
        join_policy=join_policy,
        github_token="",
        path_prefixes=[],
        exclude=[],
        remote_head="abc",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [_deleted(), None], ids=["taken back", "never registered"])
async def test_an_add_whose_directory_write_fails_is_queued(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None
) -> None:
    """The add stores, syncs and queues the repository either way; a name never registered
    is written by the next ingest pass, and a take-back, which no pass writes again,
    answers with the remedy."""

    async def _row(org: str, namespace: str, **_k: Any) -> dict[str, Any] | None:
        return row

    monkeypatch.setattr("server.identity.app.registration.namespace_row", _row)
    stubs = _stub_code_add(monkeypatch, AsyncMock(return_value=False))
    if row is None:
        assert (await _code_add()).index_stage == "queued"
    else:
        with pytest.raises(LoomServerError, match="namespace.register and active: true"):
            await _code_add()
    for name in ("entry", "sync", "stage"):
        stubs[name].assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("taken_back", "classification", "join_policy"),
    [(True, "standard", "open"), (True, "restricted", "closed"), (False, "standard", "open")],
)
async def test_a_tracker_name_is_registered_again_only_when_taken_back(
    taken_back: bool, classification: str, join_policy: str
) -> None:
    client = _Client(_deleted(namespace="tracker-ops"), None)
    registered = await tracker_registry.ensure_tracker_registered(
        "acme",
        "tracker-ops",
        ch=client,
        classification=classification,
        join_policy=join_policy,
        taken_back=taken_back,
    )
    assert registered is taken_back
    if not taken_back:
        assert client.inserted == []
        return
    (row,) = client.inserted
    assert _first_row(row) == {
        **KEPT,
        "org": "acme",
        "namespace": "tracker-ops",
        "owner_email": "",
        "description": "tracker record, read live (issues, PRs, triage, risk; read-only reference data)",
        "tags": ["tracker"],
        "active": True,
        "kind": "tracker",
        "visibility": "private",
        "classification": classification,
        "join_policy": join_policy,
        "updated_at": LATER,
    }


@pytest.mark.asyncio
async def test_a_tracker_take_back_registers_again_a_name_this_process_registered_before() -> None:
    assert await tracker_registry.ensure_tracker_registered(
        "acme", "tracker-ops", ch=_Client(None, None)
    )
    assert ("acme", "tracker-ops") in tracker_registry._DONE
    client = _Client(_deleted(namespace="tracker-ops"), None)
    assert await tracker_registry.ensure_tracker_registered(
        "acme", "tracker-ops", ch=client, taken_back=True
    )
    assert [r["active"] for r in client.inserted] == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("asked", ["open", "closed"])
@pytest.mark.parametrize(
    ("row", "kept"),
    [
        (_deleted(classification="restricted"), "approval"),
        (_deleted(classification="restricted", join_policy="closed"), "closed"),
        (_deleted(), ""),
        (_deleted(classification="restricted", active=True), ""),  # in use: refused
        (None, ""),
    ],
    ids=["restricted", "restricted closed", "standard", "active", "never registered"],
)
async def test_a_name_taken_back_keeps_its_restriction(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, Any] | None, kept: str, asked: str
) -> None:
    """A repository's entry and answer turn restricted, keeping the narrower join rule; a
    tracker source is refused a standard namespace there, as its restriction decides what
    it reads, and takes a restricted one with a closed rule kept. Only a soft-deleted row
    is a take-back."""
    from server.tracker.app import sources

    async def _row(org: str, namespace: str, **_k: Any) -> dict[str, Any] | None:
        return row

    monkeypatch.setattr("server.identity.app.registration.namespace_row", _row)
    deleted = row if row is not None and row["active"] is False else None
    monkeypatch.setattr(sources, "_namespace_taken", AsyncMock(return_value=False))
    standard = {"namespace": "tracker-ops", "repos": [], "restricted": False, "join_policy": ""}
    if kept:
        with pytest.raises(ValidationError, match="restricted: true"):
            await sources._refuse_taken("acme", standard)
    else:
        assert await sources._refuse_taken("acme", standard) is deleted
    restricted = {**standard, "restricted": True}
    taken = {"tracker-ops": await sources._refuse_taken("acme", restricted)}
    assert taken["tracker-ops"] is deleted
    tracker_entry = AsyncMock(return_value=True)
    monkeypatch.setattr(tracker_registry, "ensure_tracker_registered", tracker_entry)
    (answer,) = await sources._register_namespaces("acme", [restricted], taken)
    assert answer == sources._planned_namespaces([restricted], taken)[0]
    assert answer["join_policy"] == tracker_entry.await_args_list[0].kwargs["join_policy"]
    assert answer["join_policy"] == ("closed" if kept == "closed" else "approval")
    assert tracker_entry.await_args_list[0].kwargs["taken_back"] is (deleted is not None)

    stubs = _stub_code_add(monkeypatch, AsyncMock(return_value=True))
    out = await _code_add(asked)
    narrower = "closed" if "closed" in (kept, asked) else "approval"
    want = ("restricted", narrower) if kept else ("standard", asked)
    (call,) = stubs["entry"].await_args_list
    got = call.kwargs
    assert (got["classification"], got["join_policy"]) == want
    assert (out.classification, out.join_policy) == want
    assert stubs["ensure"].await_args_list[0].kwargs["taken_back"] is (deleted is not None)
