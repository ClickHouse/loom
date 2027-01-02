"""A self-service repository checks its name again under the account claim after the
remote probe, writes the creator's grant first, and waits on no claim inside it."""

from collections.abc import Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from server.code.app import repo_admin
from server.core.errors import ValidationError
from tests.unit.principals import acting_as, principal

# The token `_register` reads its creator from.
_ALICE = principal(org="dev", subject="alice", service_account=False)


@pytest.fixture
def alice() -> Iterator[None]:
    """`alice` of dev makes the add."""
    with acting_as(_ALICE):
        yield


def _given(*, name_stem: str = "", base_namespace: str = "") -> repo_admin.EntryKeywords:
    """The keywords a plain add gives `_register` for a standard, open entry of the whole
    tree with no token."""
    return repo_admin.EntryKeywords(
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        name_stem=name_stem,
        base_namespace=base_namespace,
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("alice")
async def test_a_name_taken_during_the_probe_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The free-name check runs again under the account's claim, which sign-up and
    namespace.register hold: one that took the name meanwhile wins. The refusal of an add
    says to give the index another name, whatever namespace it copies vectors from; that
    of an entry another Loom instance indexes says both entries get the other namespace,
    since a shipment fits no other; a branch added from an entry takes that entry's stem,
    so its refusal offers none, whatever namespace it copies vectors from."""
    held: list[str] = []

    @asynccontextmanager
    async def _account_change(org: str, namespace: str) -> Any:
        held.append(namespace)
        try:
            yield
        finally:
            held.pop()

    @asynccontextmanager
    async def _accounts_change(org: str, namespaces: list[str]) -> Any:
        held.extend(namespaces)
        try:
            yield
        finally:
            del held[-len(namespaces) :]

    async def _taken(org: str, namespace: str) -> bool:
        # Asked under the account claim, inside the branch's.
        assert held[:2] == [
            repo_admin._branch_claim_key("o/x", "https://github.com/o/x", "main"),
            "code-x",
        ]
        return True

    monkeypatch.setattr(repo_admin, "account_change", _account_change)
    monkeypatch.setattr(repo_admin, "accounts_change", _accounts_change)
    emptied = AsyncMock()
    monkeypatch.setattr(repo_admin, "_empty_tracker_links", emptied)
    monkeypatch.setattr(repo_admin, "_namespace_taken", _taken)
    monkeypatch.setattr(repo_admin.reg, "read_registry", AsyncMock(return_value=True))
    insert = AsyncMock()
    monkeypatch.setattr(repo_admin.reg, "insert_entry", insert)
    make = AsyncMock()
    monkeypatch.setattr("server.identity.app.registration.grant_self_admin", make)

    def from_entry(base_namespace: str) -> repo_admin._AddedFrom:
        """A branch added from the entry `code-x-trunk`, copying vectors from `base_namespace`."""

        async def read() -> repo_admin.EntryKeywords:
            return _given(base_namespace=base_namespace)

        return repo_admin._AddedFrom(namespace="code-x-trunk", read=read)

    async def refusal(
        indexer: str = "local",
        entry: repo_admin.EntryKeywords | repo_admin._AddedFrom | None = None,
    ) -> dict[str, Any]:
        with pytest.raises(ValidationError) as ei:
            await repo_admin._register(
                org="dev",
                namespace="code-x",
                repo="o/x",
                git_remote="https://github.com/o/x",
                provider="github",
                branch="main",
                remote_head="abc",
                indexer=indexer,
                entry=_given() if entry is None else entry,
            )
        return ei.value.to_detail()

    # Each names the caller's own name and offers no join: the holder may be one the caller
    # does not read, a closed repository included, which `namespace.join` answers as a
    # missing name.
    taken = "the namespace 'code-x' is taken in this org"
    for entry in (_given(), _given(base_namespace="code-base")):
        of_an_add = await refusal(entry=entry)
        assert of_an_add["code"] == "REPO_EXISTS"
        assert of_an_add["message"] == f"{taken}; give the index another name"
    of_an_external_add = await refusal(indexer="external")
    assert of_an_external_add["code"] == "REPO_EXISTS"
    assert of_an_external_add["message"] == (
        f"{taken}; a shipment fits an entry only under the namespace of the indexer's own "
        "entry, so give both entries the same other namespace"
    )
    for base_namespace in ("code-x-trunk", ""):
        of_a_branch = await refusal(entry=from_entry(base_namespace))
        assert of_a_branch["code"] == "REPO_EXISTS"
        assert of_a_branch["message"] == taken
    insert.assert_not_awaited()
    emptied.assert_not_awaited()  # another's tracker links are left alone
    make.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("alice")
async def test_no_claim_is_waited_on_under_the_account_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The maintainers' fan-out waits on claims of its own, so it runs once the account
    claim is released, not inside its bound (`ensure_registered(sync=False)`)."""
    from server.code.app.index import bootstrap, registry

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
        remote_head="abc",
        entry=_given(),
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
@pytest.mark.usefixtures("alice")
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
            remote_head="abc",
            entry=_given(name_stem="right"),
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    assert claims == [repo_admin._branch_claim_key("o/x", "https://github.com/o/x", "main")]
    insert.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("alice")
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
            remote_head="abc",
            entry=_given(),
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


def test_the_fleet_gate_of_a_rows_settings_is_the_migration_that_adds_them() -> None:
    """The gate, the governance field's first migration and the file move together through a
    renumber, and the gate asks for each column the file adds."""
    import re
    from pathlib import Path

    from server.code.app.repo_admin import _SETTINGS_DEFAULTS
    from server.code.domain.index.repos import CODE_REPO_SETTINGS_MIGRATION
    from server.core.governance_fields import _ORG_READABLE_SINCE

    journal = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    (file,) = journal.glob("*_code_repo_entry_settings.sql")
    assert int(file.name[:3]) == CODE_REPO_SETTINGS_MIGRATION == _ORG_READABLE_SINCE
    added = re.findall(r"ADD COLUMN IF NOT EXISTS\s+`?(\w+)", file.read_text())
    assert sorted(added) == sorted(_SETTINGS_DEFAULTS)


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
