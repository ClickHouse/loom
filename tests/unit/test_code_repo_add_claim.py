"""A self-service repository checks its name again under the account claim after the
remote probe, writes the creator's grant first, and waits on no claim inside it."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.app import repo_admin
from server.core.errors import ValidationError


@pytest.mark.asyncio
async def test_a_name_taken_during_the_probe_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The free-name check runs again under the account's claim, which sign-up and
    namespace.register hold: one that took the name meanwhile wins."""
    held: list[str] = []

    @asynccontextmanager
    async def _account_change(org: str, namespace: str) -> Any:
        held.append(namespace)
        yield
        held.pop()

    async def _taken(org: str, namespace: str) -> bool:
        # Asked under the account claim, inside the branch's.
        assert held == [
            repo_admin._branch_claim_key("o/x", "https://github.com/o/x", "main"),
            "code-x",
        ]
        return True

    monkeypatch.setattr(repo_admin, "account_change", _account_change)
    emptied = AsyncMock()
    monkeypatch.setattr(repo_admin, "_empty_tracker_links", emptied)
    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("alice", None))
    monkeypatch.setattr(repo_admin, "_namespace_taken", _taken)
    monkeypatch.setattr(repo_admin.reg, "read_registry", AsyncMock(return_value=True))
    insert = AsyncMock()
    monkeypatch.setattr(repo_admin.reg, "insert_entry", insert)
    make = AsyncMock()
    monkeypatch.setattr("server.identity.app.registration.grant_self_admin", make)
    with pytest.raises(ValidationError) as ei:
        await repo_admin._register(
            org="dev",
            namespace="code-x",
            repo="o/x",
            git_remote="https://github.com/o/x",
            provider="github",
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            remote_head="abc",
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    insert.assert_not_awaited()
    emptied.assert_not_awaited()  # another's tracker links are left alone
    make.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_claim_is_waited_on_under_the_account_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The maintainers' fan-out waits on claims of its own, so it runs once the account
    claim is released, not inside its bound (`ensure_registered(sync=False)`)."""
    from server.code.app.index import bootstrap, registry

    monkeypatch.setattr(repo_admin.machines, "require_fleet", AsyncMock())
    events: list[str] = []

    @asynccontextmanager
    async def _account_change(org: str, namespace: str) -> Any:
        events.append("claim")
        yield
        events.append("release")

    async def _ensure(cfg: Any, **kw: Any) -> bool:
        events.append(f"ensure sync={kw.get('sync', True)} account_held={kw.get('account_held')}")
        return True

    async def _sync(cfg: Any, client: Any) -> None:
        events.append("sync")

    cfg = SimpleNamespace(org="dev", namespace="code-x")
    monkeypatch.setattr(repo_admin, "account_change", _account_change)
    monkeypatch.setattr(repo_admin, "_empty_tracker_links", AsyncMock())
    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("alice", None))
    monkeypatch.setattr(repo_admin, "_namespace_taken", AsyncMock(return_value=False))
    monkeypatch.setattr("server.code.app.index.erasing.refuse_erased", AsyncMock())
    monkeypatch.setattr(
        "server.identity.app.registration.namespace_row", AsyncMock(return_value=None)
    )

    async def _entry(**_k: Any) -> None:
        events.append("entry")

    async def _grant(*_a: Any) -> None:
        events.append("grant")

    monkeypatch.setattr(repo_admin.reg, "insert_entry", _entry)
    monkeypatch.setattr(repo_admin.reg, "read_registry", AsyncMock(return_value=True))
    monkeypatch.setattr(repo_admin, "registry_repos", lambda: [cfg])
    monkeypatch.setattr(registry, "ensure_registered", _ensure)
    monkeypatch.setattr("server.identity.app.registration.grant_self_admin", _grant)
    monkeypatch.setattr(registry, "sync_maintainers", _sync)
    monkeypatch.setattr(bootstrap, "set_stage", AsyncMock())
    await repo_admin._register(
        org="dev",
        namespace="code-x",
        repo="o/x",
        git_remote="https://github.com/o/x",
        provider="github",
        branch="main",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        remote_head="abc",
    )
    # The grant first: a replica that has not loaded the entry still sees the name in use.
    assert events == [
        "claim",  # the repository branch's
        "claim",  # the namespace's
        "grant",
        "entry",
        "ensure sync=False account_held=True",
        "release",
        "release",
        "sync",
    ]


@pytest.mark.asyncio
async def test_a_branch_already_indexed_under_another_name_is_refused_under_its_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The branch's claim comes first and the duplicate check runs under it, on a registry
    read after taking it; the namespace's own claim is never taken for a refused add."""
    claims: list[str] = []
    state: list[str] = []

    @asynccontextmanager
    async def _account_change(org: str, namespace: str) -> Any:
        claims.append(namespace)
        yield

    async def _read() -> bool:
        state.append("refresh")
        return True

    def _indexed(org: str, repo: str, git_remote: str, branch: str) -> bool:
        assert state == ["refresh"]  # read after the claim, before the check
        return True

    monkeypatch.setattr(repo_admin, "account_change", _account_change)
    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("alice", None))
    monkeypatch.setattr(repo_admin.reg, "read_registry", _read)
    monkeypatch.setattr(repo_admin, "_indexed", _indexed)
    insert = AsyncMock()
    monkeypatch.setattr(repo_admin.reg, "insert_entry", insert)
    with pytest.raises(ValidationError) as ei:
        await repo_admin._register(
            org="dev",
            namespace="code-right",
            repo="o/x",
            git_remote="https://github.com/o/x",
            provider="github",
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            remote_head="abc",
            name_stem="right",
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    assert claims == [repo_admin._branch_claim_key("o/x", "https://github.com/o/x", "main")]
    insert.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_registry_that_cannot_be_read_stops_the_add_before_the_namespace_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The duplicate check would run on the last snapshot, which may miss an add that has
    just finished: the add is refused as retryable, before the namespace claim and any write."""
    from server.core.errors import GrantBusyError

    claims: list[str] = []

    @asynccontextmanager
    async def _account_change(org: str, namespace: str) -> Any:
        claims.append(namespace)
        yield

    monkeypatch.setattr(repo_admin, "account_change", _account_change)
    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("alice", None))
    monkeypatch.setattr(repo_admin.reg, "read_registry", AsyncMock(return_value=False))
    indexed = Mock(return_value=False)
    monkeypatch.setattr(repo_admin, "_indexed", indexed)
    insert = AsyncMock()
    monkeypatch.setattr(repo_admin.reg, "insert_entry", insert)
    with pytest.raises(GrantBusyError):
        await repo_admin._register(
            org="dev",
            namespace="code-right",
            repo="o/x",
            git_remote="https://github.com/o/x",
            provider="github",
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            remote_head="abc",
        )
    assert len(claims) == 1  # the branch's only
    indexed.assert_not_called()
    insert.assert_not_awaited()


def test_the_fleet_gate_of_a_custom_name_is_the_migration_that_adds_the_stem() -> None:
    """The gate waits for the build that takes the branch claim, which ships with the
    column: its number follows the migration through a renumber."""
    from pathlib import Path

    from server.code.domain.index.repos import CODE_REPO_NAME_STEM_MIGRATION

    journal = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    files = sorted(journal.glob("*_code_repo_name_stem.sql"))
    assert [int(f.name[:3]) for f in files] == [CODE_REPO_NAME_STEM_MIGRATION]


def _entry(repo: str, branch: str, stem: str, namespace: str) -> Any:
    return SimpleNamespace(repo=repo, git_branch=branch, name_stem=stem, namespace=namespace)


def test_a_branch_inherits_a_stem_only_when_it_gives_the_entrys_own_namespace() -> None:
    from server.code.app.index import repo_registry as reg

    named = _entry("team-b/api", "dev", "api-b", "code-api-b-dev")
    assert reg.inherited_stem(named) == "api-b"
    main_line = _entry("team-b/api", "main", "api-b", "code-api-b")
    assert reg.inherited_stem(main_line) == "api-b"
    # No stem stays none.
    assert reg.inherited_stem(_entry("team-a/api", "dev", "", "code-api-dev")) == ""
    # A stem left by a retired row of another repository names another namespace.
    stale = _entry("team-b/api-dev", "main", "api", "code-api-dev")
    assert reg.inherited_stem(stale) == ""
    # A stem that gives another branch's namespace is not this entry's.
    assert reg.inherited_stem(_entry("team-b/api", "dev", "api-b", "code-api-b-feat")) == ""


def test_a_stem_whose_namespace_was_cut_at_the_length_limit_is_still_inherited() -> None:
    from server.code.app.index import repo_registry as reg

    stem = "x" * 70
    cut = reg.namespace_for("team-b/api", "dev", stem)
    assert len(cut) < len("code-" + stem)  # the stored namespace is the cut one
    assert reg.inherited_stem(_entry("team-b/api", "dev", stem, cut)) == stem
    assert reg.inherited_stem(_entry("team-b/api", "dev", stem, cut + "y")) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["tracker links", "grant"])
async def test_a_failed_tracker_read_or_grant_write_leaves_no_entry_to_retry_against(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """The stale tracker links are cleared and the creator's admin grant written before the
    entry, as on main: either failing leaves no entry, so the add is retried, never refused
    `REPO_EXISTS` with an index its creator cannot manage."""
    monkeypatch.setattr(repo_admin.machines, "require_fleet", AsyncMock())
    down = AsyncMock(side_effect=RuntimeError("down"))
    emptied = down if failing == "tracker links" else AsyncMock()
    made = down if failing == "grant" else AsyncMock()
    inserted = AsyncMock()
    monkeypatch.setattr(repo_admin, "_empty_tracker_links", emptied)
    monkeypatch.setattr(repo_admin, "current_caller", lambda: ("alice", None))
    monkeypatch.setattr(repo_admin, "_namespace_taken", AsyncMock(return_value=False))
    monkeypatch.setattr("server.code.app.index.erasing.refuse_erased", AsyncMock())
    monkeypatch.setattr(
        "server.identity.app.registration.namespace_row", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(repo_admin.reg, "read_registry", AsyncMock(return_value=True))
    monkeypatch.setattr(repo_admin.reg, "insert_entry", inserted)
    monkeypatch.setattr("server.identity.app.registration.grant_self_admin", made)
    with pytest.raises(RuntimeError, match="down"):
        await repo_admin._register(
            org="dev",
            namespace="code-x",
            repo="o/x",
            git_remote="https://github.com/o/x",
            provider="github",
            branch="main",
            classification="standard",
            join_policy="open",
            github_token="",
            path_prefixes=[],
            exclude=[],
            remote_head="abc",
        )
    inserted.assert_not_awaited()
