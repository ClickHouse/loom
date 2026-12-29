"""A maintainer sets a repository's access and its tracker source.

The access row wins over the deployment's entry (`_with_registry`), the
handler writes registry + directory and drops the classification cache, a
widening needs `confirm`, the op never sets a restricted index open; the QA binding
override is read before the config map and "" clears it."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import grant_claims
from server.code.api.models_repos import CodeRepoSetAccessInput
from server.code.app.index import repo_registry as reg
from server.code.domain.index import repos
from server.core.diagnostics import public_log
from server.core.errors import GrantBusyError, ValidationError
from server.settings import settings
from server.tracker.app import binding
from tests.unit.claims_fake import MemoryClaims
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines


@pytest.fixture(autouse=True)
def _no_audience_grants(monkeypatch: pytest.MonkeyPatch) -> None:
    """No repository here names an audience: a restriction reads its stored audience
    grants, and finds none."""
    from server.code.store.index import code_repo_audience

    async def none(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(code_repo_audience, "read_one", none)


ORG = "clickhouse"


@pytest.fixture(autouse=True)
def _no_copy_in_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    """The claim on an index is a lease: these tests have no lease store."""
    from contextlib import asynccontextmanager

    import server.code.app.repo_admin as h

    @asynccontextmanager
    async def free(org: str, namespace: str) -> Any:
        yield

    monkeypatch.setattr(h, "refresh_claim", free)

    from server.code.app.index import store_sweep

    async def nothing_to_free(*a: Any, **k: Any) -> int:
        return 0

    monkeypatch.setattr(store_sweep, "free_store", nothing_to_free)


def _cfg(
    ns: str, *, classification: str = "restricted", public: bool = False, source: str = "config"
) -> Any:
    return repos.RepoConfig(
        org=ORG,
        namespace=ns,
        repo="ClickHouse/weave",
        git_dir="var/x.git",
        git_remote="https://github.com/ClickHouse/weave.git",
        git_branch="main",
        path_prefixes=("src/",),
        github_token="",
        org_readable=True,
        classification=classification,
        public=public,
        source=source,
    )


def test_an_access_row_wins_over_the_entry_but_keeps_its_other_fields(monkeypatch) -> None:
    entry = _cfg("code-weave", classification="restricted", public=False)
    row = dataclasses.replace(
        _cfg("code-weave", classification="standard", public=True, source="registry"),
        path_prefixes=("other/",),
        github_token="tok",
        row_kind="access",
    )
    other = _cfg("code-added", classification="standard", public=True, source="registry")
    monkeypatch.setattr(repos, "registry_repos", lambda: [row, other])
    out = repos._with_registry([entry])
    weave = next(c for c in out if c.namespace == "code-weave")
    assert (
        weave.classification == "standard"
        and weave.public is True
        and weave.access_source == "registry"
    )
    assert (
        weave.path_prefixes == ("src/",) and weave.github_token == "" and weave.source == "config"
    )
    assert weave.org_readable is True
    assert [c.namespace for c in out] == ["code-weave", "code-added"]
    # narrowing the other way: restricted row over a standard entry forces org_readable off
    monkeypatch.setattr(
        repos,
        "registry_repos",
        lambda: [dataclasses.replace(row, classification="restricted", public=False)],
    )
    weave2 = repos._with_registry([_cfg("code-weave", classification="standard", public=True)])[0]
    assert (
        weave2.classification == "restricted"
        and weave2.public is False
        and weave2.org_readable is False
    )
    # no row: the entry as it is
    monkeypatch.setattr(repos, "registry_repos", lambda: [])
    assert repos._with_registry([entry])[0].access_source == "config"


def test_an_entry_whose_namespace_a_member_added_is_skipped(monkeypatch, caplog) -> None:
    # The member's branch is listed as it was, and the entry is logged once.
    row = dataclasses.replace(_cfg("code-weave", source="registry"), row_kind="page")
    monkeypatch.setattr(repos, "registry_repos", lambda: [row])
    monkeypatch.setattr(repos, "_page_namespaces", frozenset({(ORG, "code-weave")}))
    monkeypatch.setattr(repos, "_skipped_logged", set())
    assert repos._with_registry([_cfg("code-weave")]) == [row]
    assert repos._with_registry([_cfg("code-weave")]) == [row]
    assert len([r for r in caplog.records if "code-weave" in r.getMessage()]) == 1
    # Removed since: the namespace still holds the member's grants, so it stays skipped.
    monkeypatch.setattr(repos, "registry_repos", lambda: [])
    assert repos._with_registry([_cfg("code-weave")]) == []
    monkeypatch.setattr(repos, "_page_namespaces", frozenset())
    assert repos._with_registry([_cfg("code-weave")]) == [_cfg("code-weave")]
    # A row that is not a member's add is no skip, and logs nothing.
    monkeypatch.setattr(repos, "registry_repos", lambda: [dataclasses.replace(row, row_kind="")])
    assert repos._with_registry([_cfg("code-weave")])[0].source == "config"
    assert len([r for r in caplog.records if "code-weave" in r.getMessage()]) == 1
    # Listed in between: a later skip is logged again.
    monkeypatch.setattr(repos, "_page_namespaces", frozenset({(ORG, "code-weave")}))
    repos._with_registry([_cfg("code-weave")])
    assert len([r for r in caplog.records if "code-weave" in r.getMessage()]) == 2
    # A page row skips the entry before its read's page set is published.
    monkeypatch.setattr(repos, "registry_repos", lambda: [row])
    monkeypatch.setattr(repos, "_page_namespaces", frozenset())
    assert repos._with_registry([_cfg("code-weave")]) == [row]


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_skip_met_where_diagnostics_are_not_public_is_logged_later(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: NotPublic
) -> None:
    """A code search under private work, or later in a marked request, that first reads
    the configuration writes no line and keeps no key: the next ordinary read logs it."""
    row = dataclasses.replace(_cfg("code-weave", source="registry"), row_kind="page")
    monkeypatch.setattr(repos, "registry_repos", lambda: [row])
    monkeypatch.setattr(repos, "_page_namespaces", frozenset({(ORG, "code-weave")}))
    monkeypatch.setattr(repos, "_skipped_logged", set())
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    lines = unfiltered_lines(monkeypatch, repos.logger)  # what caplog's filter would hide
    with caplog.at_level(logging.WARNING, logger=repos.logger.name):
        with not_public(kind):
            assert repos._with_registry([_cfg("code-weave")]) == [row]
        assert lines == []
        assert repos._with_registry([_cfg("code-weave")]) == [row]
        assert repos._with_registry([_cfg("code-weave")]) == [row]
    assert len([r for r in caplog.records if "code-weave" in r.getMessage()]) == 1


def test_no_operator_entry_is_org_readable_before_the_registry_is_read(monkeypatch) -> None:
    # Unread, a namespace a member added is not known yet: the whole org must not read it.
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(repos, "registry_repos", lambda: [])
    monkeypatch.setattr(repos, "_registry_loaded", False)
    (entry,) = repos._with_registry([_cfg("code-weave", classification="standard")])
    assert entry.org_readable is False

    # The first read finishing between the flag and the rows still answers unread.
    def _read_lands() -> list[repos.RepoConfig]:
        monkeypatch.setattr(repos, "_registry_loaded", True)
        return []

    monkeypatch.setattr(repos, "registry_repos", _read_lands)
    (entry,) = repos._with_registry([_cfg("code-weave", classification="standard")])
    assert entry.org_readable is False
    monkeypatch.setattr(repos, "_registry_loaded", True)
    (entry,) = repos._with_registry([_cfg("code-weave", classification="standard")])
    assert entry.org_readable is True


def test_an_access_row_whose_entry_is_gone_is_not_a_branch(monkeypatch) -> None:
    access = dataclasses.replace(_cfg("code-weave", source="registry"), row_kind="access")
    added = dataclasses.replace(_cfg("code-added", source="registry"), row_kind="page")
    monkeypatch.setattr(repos, "registry_repos", lambda: [access, added])
    assert [c.namespace for c in repos._with_registry([])] == ["code-added"]
    monkeypatch.setattr(repos, "_registry_namespaces", repos._registry_namespaces)
    monkeypatch.setattr(repos, "_registry_repos", repos._registry_repos)
    monkeypatch.setattr(repos, "_page_namespaces", repos._page_namespaces)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    repos.set_registry_repos([access, added], frozenset())
    assert repos.registry_namespaces() == {(ORG, "code-added")}


# A live registry row, as the namespace's read answers.
_LIVE = {"active": True, "row_kind": ""}


async def _registry_read(*_a: Any, **_k: Any) -> bool:
    """The registry read a trunk's write makes under its claims: it lands, and this
    process's snapshot stays the test's."""
    return True


class _CH:
    """`row` answers the directory read, `registry` the loom.code_repos one."""

    def __init__(self, row: dict[str, Any] | None, registry: dict[str, Any] | None = _LIVE) -> None:
        self.row, self.registry = row, registry
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []
        self.queries: list[str] = []

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        self.queries.append(sql)
        found = self.registry if "loom.code_repos" in sql else self.row
        return dict(found) if found else None

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "system.columns" in sql:  # the tables that hold chunk rows: the mapped ones alone
            return []
        # The caller holds an admin grant given there, unless a test says otherwise.
        return [
            {
                "namespace": params["ns"],
                "subject": params["subs"][0],
                "role": "admin",
                "status": "active",
                "revoked_at": None,
                "granted_by": "ops",
            }
        ]

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append((table, rows))


@pytest.mark.asyncio
async def test_set_access_writes_registry_and_directory_and_needs_confirm_to_widen(
    monkeypatch,
) -> None:
    from server.code.app import repo_admin as h
    from server.identity.app import namespace_classification as nc

    cfg = _cfg("code-weave", classification="restricted")
    ch = _CH(
        {
            "org": ORG,
            "namespace": "code-weave",
            "classification": "restricted",
            "join_policy": "approval",
            "visibility": "private",
            "kind": "code",
        }
    )
    written: list[dict[str, Any]] = []

    async def refresh(*a, **k):
        return []

    async def upsert(
        c, *, classification, join_policy, created_by, current, inherits_trunk_access=None, ch=None
    ):
        written.append(
            {
                "ns": c.namespace,
                "classification": classification,
                "join_policy": join_policy,
                "by": created_by,
            }
        )

    resets: list[str] = []
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda org, ns: cfg if ns == "code-weave" else None,
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(nc, "reset", lambda: resets.append("reset"))
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    inp = CodeRepoSetAccessInput(
        org=ORG, namespace="code-weave", classification="standard", join_policy="open", confirm=""
    )
    with pytest.raises(ValidationError) as e:
        await h.handle_code_repo_set_access(inp)
    assert e.value.to_detail()["code"] == "CONFIRM_REQUIRED" and written == []
    inp.confirm = "code-weave"
    out = await h.handle_code_repo_set_access(inp)
    assert written == [
        {"ns": "code-weave", "classification": "standard", "join_policy": "open", "by": "alice"}
    ]
    assert [t for t, _ in ch.inserts] == ["loom.namespaces"]
    new_row = ch.inserts[0][1][0]
    assert (
        new_row["classification"] == "standard"
        and new_row["join_policy"] == "open"
        and new_row["visibility"] == "private"
    )
    assert resets == ["reset"]
    assert out.previous_classification == "restricted" and out.previous_join_policy == "approval"
    assert (
        out.classification == "standard"
        and out.directory_updated is True
        and out.effective_within_s > 0
    )
    # the op never sets a restricted index open; unknown values are refused; not a repo
    with pytest.raises(ValidationError) as e:
        await h.handle_code_repo_set_access(
            CodeRepoSetAccessInput(
                org=ORG,
                namespace="code-weave",
                classification="restricted",
                join_policy="open",
                confirm="",
            )
        )
    assert e.value.to_detail()["code"] == "RESTRICTED_NOT_OPEN"
    with pytest.raises(ValidationError) as e:
        await h.handle_code_repo_set_access(
            CodeRepoSetAccessInput(
                org=ORG,
                namespace="code-weave",
                classification="secret",
                join_policy="open",
                confirm="",
            )
        )
    assert e.value.to_detail()["code"] == "BAD_CLASSIFICATION"
    with pytest.raises(ValidationError) as e:
        await h.handle_code_repo_set_access(
            CodeRepoSetAccessInput(
                org=ORG,
                namespace="code-nope",
                classification="standard",
                join_policy="open",
                confirm="code-nope",
            )
        )
    assert e.value.to_detail()["code"] == "NOT_A_REPO"
    # narrowing needs no confirm and notes the restriction
    noted: list[str] = []
    monkeypatch.setattr(nc, "note_restricted", lambda org, ns: noted.append(ns))
    out = await h.handle_code_repo_set_access(
        CodeRepoSetAccessInput(
            org=ORG,
            namespace="code-weave",
            classification="restricted",
            join_policy="approval",
            confirm="",
        )
    )
    assert out.classification == "restricted" and noted == ["code-weave"]


@pytest.mark.asyncio
async def test_set_access_on_a_removed_page_branch_writes_nothing(monkeypatch) -> None:
    # Its row went inactive after this process's snapshot: no directory row either.
    from server.code.app import repo_admin as h

    async def refresh(*a, **k):
        return []

    cfg = _cfg("code-weave-dev", classification="standard", source="registry")
    ch = _CH({"org": ORG, "namespace": "code-weave-dev"}, registry=_LIVE | {"active": False})
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda o, n: cfg)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    inp = CodeRepoSetAccessInput(
        org=ORG, namespace="code-weave-dev", classification="restricted", join_policy="approval"
    )
    with pytest.raises(ValidationError) as e:
        await h.handle_code_repo_set_access(inp)
    assert e.value.to_detail()["code"] == "NOT_A_REPO" and ch.inserts == []
    # An operator entry a stale snapshot still lists, whose namespace a member added.
    entry = _cfg("code-weave-dev", classification="standard")
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda o, n: entry)
    ch.registry = _LIVE | {"row_kind": "page"}
    with pytest.raises(ValidationError) as e:
        await h.handle_code_repo_set_access(inp)
    assert e.value.to_detail()["code"] == "NOT_A_REPO" and ch.inserts == []
    # A busy account claim (an add or a removal of that name) refuses before any write.

    @asynccontextmanager
    async def busy(org: str, ns: str, **k: Any) -> Any:
        raise GrantBusyError("busy")
        yield

    monkeypatch.setattr(h, "account_change", busy)
    ch.registry = _LIVE
    with pytest.raises(GrantBusyError):
        await h.handle_code_repo_set_access(inp)
    assert ch.inserts == []


@pytest.mark.asyncio
async def test_set_source_writes_the_binding_state_and_the_override_is_read_first(
    monkeypatch,
) -> None:
    from server.code.app import repo_admin as h

    cfg = _cfg("code-weave", classification="standard", public=True)
    states: list[tuple[str, str, str, str]] = []

    class _Repo:
        async def get_state(self, org, ns, key):
            return next((v for o, n, k, v in reversed(states) if (o, n, k) == (org, ns, key)), "")

        async def set_state(self, org, ns, key, value, detail=""):
            states.append((org, ns, key, value))

    async def refresh(*a, **k):
        return []

    async def refresh_over(*, force=False, ch=None):
        # the "state" after a write: what set_state recorded last
        binding.reset_overrides_for_tests({(o, ns): v for o, ns, _k, v in states})
        return None

    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda org, ns: cfg if ns == "code-weave" else None,
    )
    # the operator's entries, the only ones the config glob links
    monkeypatch.setattr(
        "server.code.domain.index.repos.configured_repos",
        lambda: [cfg, _cfg("code-other", classification="standard")],
    )
    monkeypatch.setattr("server.code.store.index.CodeRepo", lambda: _Repo())
    monkeypatch.setattr(binding, "refresh_overrides", refresh_over)
    monkeypatch.setattr(
        "server.tracker.domain.namespaces.tracker_namespace",
        lambda org, ns: object() if ns in ("tracker-weave", "tracker-clickhouse") else None,
    )
    monkeypatch.setattr(
        binding.settings,
        "tracker_code_namespace_bindings_json",
        '{"code-*": "tracker-clickhouse"}',
        raising=False,
    )
    binding.reset_overrides_for_tests()
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    assert (
        binding.tracker_namespace_for(ORG, "code-weave") == "tracker-clickhouse"
    )  # the config glob
    out = await h.handle_code_repo_set_source(
        SimpleNamespace(org=ORG, namespace="code-weave", tracker_namespaces=["tracker-weave"])
    )
    assert states == [(ORG, "code-weave", "qa_binding", "tracker-weave")]
    assert out.previous_tracker_namespaces == ["tracker-clickhouse"] and out.tracker_namespaces == [
        "tracker-weave"
    ]
    assert (
        binding.tracker_namespace_for(ORG, "code-weave") == "tracker-weave"
    )  # the override wins over the glob
    # [] clears the links: the code namespace has no tracker record at all
    out = await h.handle_code_repo_set_source(
        SimpleNamespace(org=ORG, namespace="code-weave", tracker_namespaces=[])
    )
    assert (
        out.previous_tracker_namespaces == ["tracker-weave"]
        and binding.tracker_namespace_for(ORG, "code-weave") == ""
    )
    assert (
        binding.tracker_namespace_for(ORG, "code-other") == "tracker-clickhouse"
    )  # others still follow the config
    with pytest.raises(ValidationError) as e:
        await h.handle_code_repo_set_source(
            SimpleNamespace(org=ORG, namespace="code-weave", tracker_namespaces=["tracker-nope"])
        )
    assert e.value.to_detail()["code"] == "NOT_A_TRACKER_NAMESPACE"
    binding.reset_overrides_for_tests()


@pytest.mark.asyncio
async def test_upsert_access_copies_an_existing_registry_row_and_builds_one_for_an_entry() -> None:
    """The access row is a new version of the registry row: an existing row
    keeps every other column (a later migration's too); an entry that had
    none gets one from the repository as configured."""

    class _CH2(_CH):
        def __init__(self, row: dict[str, Any] | None) -> None:
            super().__init__(row, registry=row)

    existing = {
        "org": ORG,
        "namespace": "code-x",
        "repo": "ClickHouse/x",
        "git_remote": "r",
        "git_branch": "main",
        "path_prefixes": ["a/"],
        "exclude": [],
        "classification": "restricted",
        "join_policy": "approval",
        "github_token_enc": "enc",
        "created_by": "bob",
        "active": True,
        "created_at": "2026-09-01 00:00:00",
        "updated_at": "2026-09-01 00:00:00",
        "version": 1,
        "exclude_generated": True,
        "scip_producer": "go",
        "row_kind": "page",
    }
    ch = _CH2(existing)
    page = _cfg("code-x", source="registry")
    await reg.upsert_access(
        page,
        classification="standard",
        join_policy="open",
        created_by="alice",
        current=await reg.live_row(page, ch),
        ch=ch,
    )
    ((table, rows),) = ch.inserts
    row = rows[0]
    assert (
        table == "loom.code_repos"
        and row["classification"] == "standard"
        and row["join_policy"] == "open"
    )
    assert row["created_by"] == "alice" and row["version"] > 1 and row["exclude_generated"] is True
    assert (
        row["scip_producer"] == "go"
        and row["github_token_enc"] == "enc"
        and row["path_prefixes"] == ["a/"]
    )
    ch2 = _CH2(None)
    await reg.upsert_access(
        dataclasses.replace(_cfg("code-weave", classification="restricted"), github_token="tok"),
        classification="standard",
        join_policy="open",
        created_by="alice",
        current=await reg.live_row(_cfg("code-weave"), ch2),
        ch=ch2,
    )
    row = ch2.inserts[0][1][0]
    assert (
        row["repo"] == "ClickHouse/weave"
        and row["git_branch"] == "main"
        and row["path_prefixes"] == ["src/"]
    )
    assert row["classification"] == "standard" and row["active"] is True and "created_at" in row
    assert row["github_token_enc"] == ""  # the entry fetches with its own configured token
    # A member's add stays one; an entry's new row is its access row.
    assert ch.inserts[0][1][0]["row_kind"] == "page" and row["row_kind"] == "access"
    # An inactive access row is not copied back: the entry gets a fresh one.
    ch3 = _CH2(existing | {"active": False, "row_kind": "access"})
    await reg.upsert_access(
        _cfg("code-x"),
        classification="restricted",
        join_policy="approval",
        created_by="a",
        current=await reg.live_row(_cfg("code-x"), ch3),
        ch=ch3,
    )
    row = ch3.inserts[0][1][0]
    assert row["row_kind"] == "access" and row["repo"] == "ClickHouse/weave"
    for active in (False, True):  # a member's branch, removed or not, keeps its namespace
        with pytest.raises(ValidationError) as e:
            await reg.live_row(_cfg("code-x"), _CH2(existing | {"active": active}))
        assert e.value.to_detail()["code"] == "NOT_A_REPO"
    with pytest.raises(ValidationError) as e:  # a removed branch added from the page
        await reg.live_row(_cfg("code-x", source="registry"), _CH2(existing | {"active": False}))
    assert e.value.to_detail()["code"] == "NOT_A_REPO"


@pytest.mark.asyncio
async def test_upsert_access_writes_the_inheritance_value_only_when_given() -> None:
    """Fails when an access change that does not name the branch's inheritance writes
    one over the stored value, or one that names it does not store it."""

    class _CH2(_CH):
        def __init__(self, row: dict[str, Any] | None) -> None:
            super().__init__(row, registry=row)

    stored = {
        "org": ORG,
        "namespace": "code-x-1",
        "classification": "standard",
        "join_policy": "open",
        "active": True,
        "version": 1,
        "row_kind": "page",
        "inherits_trunk_access": 1,
    }
    branch = _cfg("code-x-1", source="registry")
    for value, expected in ((None, 1), (0, 0)):
        ch = _CH2(stored)
        await reg.upsert_access(
            branch,
            classification="standard",
            join_policy="closed",
            created_by="alice",
            current=await reg.live_row(branch, ch),
            inherits_trunk_access=value,
            ch=ch,
        )
        row = ch.inserts[0][1][0]
        assert (row["join_policy"], row["inherits_trunk_access"]) == ("closed", expected)
    # An entry with no row gets an access row holding the value, or the column default.
    for value, held in ((1, True), (None, False)):
        ch = _CH2(None)
        await reg.upsert_access(
            _cfg("code-weave-1"),
            classification="standard",
            join_policy="open",
            created_by="alice",
            current=None,
            inherits_trunk_access=value,
            ch=ch,
        )
        assert ("inherits_trunk_access" in ch.inserts[0][1][0]) is held


@pytest.mark.asyncio
async def test_restricting_a_page_branch_revokes_the_copy_a_sibling_gave_it(monkeypatch) -> None:
    from server.code.app import repo_admin as h
    from server.code.app.index import maintainers
    from server.identity.app import namespace_classification as nc

    mine = _cfg("code-weave-rc", classification="standard", source="registry")
    sibling = dataclasses.replace(mine, namespace="code-weave-dev", git_branch="dev")
    snapshot = [sibling, mine]
    copy = {
        "namespace": "code-weave-rc",
        "subject": "mallory",
        "role": "admin",
        "status": "active",
        "revoked_at": None,
        "granted_at": "2026-09-01 00:00:00",
        "granted_by": "repo-maintainers:code-weave-dev",
        "version": 1,
    }
    grants = [
        copy,
        copy | {"namespace": "code-weave-dev", "granted_by": "mallory", "version": 2},
        copy | {"subject": "alice", "granted_by": "ops", "version": 3},  # given there
    ]

    class _Directory(_CH):
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if "loom.namespaces" in sql:  # the restriction written a moment ago
                written = [r for t, rows in self.inserts if t == "loom.namespaces" for r in rows]
                return [
                    {"namespace": r["namespace"], "classification": "restricted"} for r in written
                ]
            return [g for g in grants if g["namespace"] in params["ns"]]

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            if "namespace_grants" in sql:
                key = (params["ns"], params["sub"])
                return next((g for g in grants if (g["namespace"], g["subject"]) == key), None)
            return await super().query_one(sql, params)

    ch = _Directory({"org": ORG, "namespace": "code-weave-rc", "classification": "standard"})
    held: list[str] = []
    real = grant_claims.admins_change

    @asynccontextmanager
    async def admins(org: str, ns: str) -> Any:
        async with real(org, ns):
            held.append(ns)
            yield
            held.remove(ns)

    claims = MemoryClaims()

    async def insert(table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        # The restriction's directory row is written under the account claim every
        # writer of the row holds, the repository's admins claim, which a revoke
        # holds, then the branch's, which a copy holds.
        if table == "loom.namespaces":
            assert held == ["repo:ClickHouse/weave", "code-weave-rc"]
            assert grant_claims._account(ORG, "code-weave-rc")[0] in claims.held
        ch.inserts.append((table, rows))

    monkeypatch.setattr(grant_claims, "admins_change", admins)
    monkeypatch.setattr(grant_claims, "take", claims.take)
    monkeypatch.setattr(h, "admins_change", admins)
    monkeypatch.setattr(ch, "insert", insert)

    refreshed: list[bool] = []

    async def refresh(*a, **k):
        from server.core.ch import sequential_reads_active

        if "ch" in k:  # the one after the claims: the sync reads this snapshot
            refreshed.append(sequential_reads_active())
        return []

    async def upsert(*a, **k):
        # The directory row first: a restriction cut short after it still stops copies.
        assert ch.inserts[-1][0] == "loom.namespaces"
        # Under the account claim an add from the page holds: no add lands in between.
        assert grant_claims._account(ORG, "code-weave-rc")[0] in claims.held

    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(reg, "registry_read", lambda: True)
    monkeypatch.setattr(repos, "configured_repos", lambda: snapshot)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: mine)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(nc, "note_restricted", lambda org, ns: None)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    monkeypatch.setattr(h, "restrict_entry", lambda cfg: None)
    maintainers.reset_for_tests()
    inp = CodeRepoSetAccessInput(
        org=ORG,
        namespace="code-weave-rc",
        classification="restricted",
        join_policy="approval",
        confirm="",
    )
    await h.handle_code_repo_set_access(inp)
    written = [r for t, rows in ch.inserts if t == "loom.namespace_grants" for r in rows]
    on_it = [r for r in written if r["namespace"] == "code-weave-rc"]
    assert [(r["subject"], r["revoked_at"] is not None) for r in on_it] == [("mallory", True)]

    # A sync that fails leaves the decision written and the call answered (so audited):
    # the ingest pass finishes it. A widening syncs too, bringing the siblings back.
    synced: list[str] = []

    async def busy(org: str, ns: str, **k: Any) -> int:
        synced.append(ns)
        raise GrantBusyError("busy")

    monkeypatch.setattr(maintainers, "sync_repo_maintainers", busy)
    ch.inserts.clear()
    await h.handle_code_repo_set_access(inp)
    assert [t for t, _ in ch.inserts] == ["loom.namespaces"]
    inp.classification, inp.confirm = "standard", "code-weave-rc"
    await h.handle_code_repo_set_access(inp)
    assert synced == ["code-weave-rc", "code-weave-rc"]
    assert refreshed and all(refreshed)


@pytest.mark.parametrize(
    ("source", "snapshot", "classification"),
    [
        ("registry", "standard", "restricted"),
        ("registry", "restricted", "standard"),
        ("config", "standard", "restricted"),
    ],
)
@pytest.mark.asyncio
async def test_a_page_branch_with_no_directory_row_gets_its_first_one(
    monkeypatch, source: str, snapshot: str, classification: str
) -> None:
    """A copy onto it reads that row under the branch's admins claim, and the ingest pass
    may not reach the branch for a long time (a pending clone, an org with model calls
    off): the access change writes the row itself. An operator entry's row stays the
    registrar's to write."""
    from server.code.app import repo_admin as h
    from server.code.app.index import maintainers

    async def refresh(*a, **k):
        return []

    async def upsert(*a, **k):
        return None

    async def sync(*a, **k):
        return None

    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(maintainers, "sync_quietly", sync)
    monkeypatch.setattr(h, "restrict_entry", lambda cfg: None)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda org, ns: _cfg("code-weave-rc", classification=snapshot, source=source),
    )
    # The registry row the entry was read from: with no directory row it alone says how
    # the branch is classified.
    ch = _CH(None, registry=_LIVE | {"classification": snapshot})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    inp = CodeRepoSetAccessInput(
        org=ORG,
        namespace="code-weave-rc",
        classification=classification,
        join_policy="approval",
        confirm="",
    )
    if snapshot == "restricted":  # a widening still needs confirm
        with pytest.raises(ValidationError):
            await h.handle_code_repo_set_access(inp)
        inp.confirm = "code-weave-rc"
    out = await h.handle_code_repo_set_access(inp)
    if source == "config":
        assert ch.inserts == [] and not out.directory_updated
        return
    ((table, (row,)),) = ch.inserts
    assert table == "loom.namespaces" and out.directory_updated
    assert (row["namespace"], row["kind"], row["classification"], row["join_policy"]) == (
        "code-weave-rc",
        "code",
        classification,
        "approval",
    )


@pytest.mark.asyncio
async def test_widening_needs_confirm_when_the_row_read_now_says_restricted(monkeypatch) -> None:
    """This replica's snapshot may still say standard after another restricted it."""
    from server.code.app import repo_admin as h

    async def refresh(*a, **k):
        return []

    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "read_registry", _registry_read)
    from server.code.app.index import maintainers

    async def sync(*a, **k):
        return None

    monkeypatch.setattr(maintainers, "sync_quietly", sync)
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda org, ns: _cfg("code-weave", classification="standard", source="registry"),
    )
    ch = _CH({"org": ORG, "namespace": "code-weave", "classification": "restricted"})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    with pytest.raises(ValidationError) as e:
        await h.handle_code_repo_set_access(
            CodeRepoSetAccessInput(
                org=ORG,
                namespace="code-weave",
                classification="standard",
                join_policy="approval",
                confirm="",
            )
        )
    assert e.value.to_detail()["code"] == "CONFIRM_REQUIRED" and ch.inserts == []

    # With confirm, the reply names the classification the directory row had.
    async def upsert(*a, **k):
        return None

    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(h, "restrict_entry", lambda cfg: None)
    out = await h.handle_code_repo_set_access(
        CodeRepoSetAccessInput(
            org=ORG,
            namespace="code-weave",
            classification="standard",
            join_policy="approval",
            confirm="code-weave",
        )
    )
    assert out.previous_classification == "restricted"


_STRAY = {
    "subject": "Mallory@corp.example",  # another spelling of the caller
    "role": "admin",
    "status": "active",
    "revoked_at": None,
    "granted_by": "repo-maintainers:code-weave-dev",
}


@pytest.mark.parametrize(
    ("rows", "allowed"),
    [
        ([_STRAY], False),  # a stray copy only
        ([], False),  # the copy revoked since the gate passed: no live admin row left
        ([_STRAY, {**_STRAY, "subject": "mallory", "granted_by": "alice"}], True),
        ([{**_STRAY, "granted_by": "repo-maintainers:code-weave"}], True),  # an operator copy
    ],
)
@pytest.mark.asyncio
async def test_only_an_own_admin_grant_widens_a_restricted_branch(
    monkeypatch, rows: list[dict[str, Any]], allowed: bool
) -> None:
    """A stray copy's holder could otherwise widen the branch before the next sync revokes
    the copy, and keep it for good. Every spelling of the caller counts."""
    from server.code.app import repo_admin as h
    from server.core.errors import AuthInsufficientError

    async def refresh(*a, **k):
        return []

    async def quiet(*a, **k):
        return None

    mine = _cfg("code-weave-rc", classification="restricted", source="registry")
    sibling = dataclasses.replace(mine, namespace="code-weave-dev", classification="standard")
    operator = dataclasses.replace(mine, namespace="code-weave", source="config")
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr(reg, "upsert_access", quiet)
    monkeypatch.setattr(repos, "configured_repos", lambda: [operator, sibling, mine])
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: mine)
    from server.code.app.index import maintainers

    monkeypatch.setattr(maintainers, "sync_quietly", quiet)
    seen: list[list[str]] = []

    class _Grants(_CH):
        async def query_all(self, sql, params=None):
            seen.append(params["subs"])
            return [r | {"namespace": "code-weave-rc"} for r in rows]

    async def aliases(org: str, subject: str, **_: Any) -> list[str]:
        return [subject, "Mallory@corp.example"]

    monkeypatch.setattr("server.auth.aliases.subject_aliases", aliases)
    monkeypatch.setattr(h, "current_auth", lambda: object())  # auth on
    monkeypatch.setattr(h, "_require_same_org", lambda org: None)
    ch = _Grants({"org": ORG, "namespace": "code-weave-rc", "classification": "restricted"})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(h, "current_caller", lambda: ("mallory", ORG))
    widen = CodeRepoSetAccessInput(
        org=ORG,
        namespace="code-weave-rc",
        classification="standard",
        join_policy="approval",
        confirm="code-weave-rc",
    )
    if allowed:
        await h.handle_code_repo_set_access(widen)
        assert [t for t, _ in ch.inserts] == ["loom.namespaces"]
    else:
        with pytest.raises(AuthInsufficientError):
            await h.handle_code_repo_set_access(widen)
        assert ch.inserts == []
    assert seen == [["mallory", "mallory@corp.example"]]


def test_the_default_code_namespace_never_lands_on_a_member_branch(monkeypatch) -> None:
    import argparse

    from server.cli import code_run
    from server.code.app.common import resolve_code_identity
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.tracker.app import test_signal
    from server.transport import gates

    def gate_ns(op: str) -> str | None:
        return gates.authz_target(OPERATIONS_BY_NAME[op], org="", namespace="", auth=None).namespace

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", "code-weave")
    monkeypatch.setattr(repos, "_page_namespaces", frozenset())
    assert resolve_code_identity("", "") == (ORG, "code-weave")
    assert gate_ns("code.search") == "code-weave"
    # A member added that namespace from the page, or a maintainer retired it there: no
    # call naming none lands there, and an op that takes no namespace is not refused for it.
    monkeypatch.setattr(repos, "_page_namespaces", frozenset({(ORG, "code-weave")}))
    with pytest.raises(ValidationError, match="added or retired on the Repositories page"):
        resolve_code_identity("", "")
    for op in ("code.search", "code.repos", "code.repo.add", "code.repo.remote_branches"):
        assert gate_ns(op) is None, op
    assert resolve_code_identity("", "code-weave") == (ORG, "code-weave")  # named: authz ran
    _, ns, why = asyncio.run(test_signal._code_namespace_authorized(ORG, ""))
    assert ns == "" and "added or retired on the Repositories page" in why
    with pytest.raises(SystemExit, match="added or retired on the Repositories page"):
        code_run._identity(argparse.Namespace(org="", namespace=""))
    # Unread, a member's namespace is not known yet.
    monkeypatch.setattr(repos, "_page_namespaces", frozenset())
    monkeypatch.setattr(repos, "_registry_loaded", False)
    assert gate_ns("code.repos") is None
    with pytest.raises(repos.RegistryUnread):
        resolve_code_identity("", "")
    with pytest.raises(SystemExit, match="registry could not be read; retry"):
        code_run._identity(argparse.Namespace(org="", namespace=""))
    assert code_run._identity(argparse.Namespace(org="", namespace="code-x")) == (ORG, "code-x")


def test_a_handler_never_defaults_to_a_namespace_the_gate_did_not_check(monkeypatch) -> None:
    import contextvars

    from server.code.app.common import resolve_code_identity
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", "code-weave")
    monkeypatch.setattr(repos, "_page_namespaces", frozenset())
    monkeypatch.setattr(repos, "_registry_loaded", False)
    op = OPERATIONS_BY_NAME["code.search"]

    def request() -> None:
        target = gates.authz_target(op, org="", namespace="", auth=None)
        assert target.namespace is None  # unread: the gate checks the org only
        monkeypatch.setattr(repos, "_registry_loaded", True)  # the read lands meanwhile
        with pytest.raises(repos.RegistryUnread):
            resolve_code_identity("", "")
        # The next request's gate decides afresh.
        assert gates.authz_target(op, org="", namespace="", auth=None).namespace == "code-weave"
        assert resolve_code_identity("", "") == (ORG, "code-weave")

    contextvars.copy_context().run(request)
    monkeypatch.setattr(repos, "_page_namespaces", frozenset({(ORG, "code-weave")}))
    with pytest.raises(ValidationError) as e:
        repos.default_code_namespace(ORG)
    assert e.value.to_detail()["code"] == "DEFAULT_NAMESPACE_REFUSED"


@pytest.mark.asyncio
async def test_a_scoped_token_gets_the_default_namespace_refusal(monkeypatch) -> None:
    """A scoped token needs a namespace; with the default refused it is told why (in its
    own org), not that the request is incomplete."""
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    async def _noop(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr("server.auth.authz.check_acted_for", _noop)
    monkeypatch.setattr("server.auth.personal_namespace.ensure_personal_namespace_cached", _noop)
    monkeypatch.setattr(gates, "admitted", _noop)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", "code-weave")
    op = OPERATIONS_BY_NAME["code.search"]

    def scoped(org: str) -> AuthInfo:
        return AuthInfo(
            subject="agent",
            org=org,
            namespaces=("code-x",),
            roles=(Role.VIEWER,),
            is_service_account=True,
            ns_roles=(("code-x", "viewer"),),
        )

    async def call(org: str, auth: AuthInfo) -> None:
        target = gates.authz_target(op, org=org, namespace="", auth=auth)
        await gates.authorize(op, auth, target, transport="http")

    monkeypatch.setattr(repos, "_registry_loaded", False)
    with pytest.raises(repos.RegistryUnread):
        await call("", scoped(ORG))
    monkeypatch.setattr(repos, "_registry_loaded", True)
    monkeypatch.setattr(repos, "_page_namespaces", frozenset({(ORG, "code-weave")}))
    with pytest.raises(ValidationError) as e:
        await call("", scoped(ORG))
    assert e.value.to_detail()["code"] == "DEFAULT_NAMESPACE_REFUSED"
    # Another org's token learns nothing of this org's namespaces.
    with pytest.raises(PermissionError):
        await call(ORG, scoped("other-org"))


@pytest.mark.asyncio
async def test_under_postgres_a_restriction_runs_every_step_then_waits_once(monkeypatch) -> None:
    """Both registries' writes only record their deliveries inside the op: the snapshot,
    the classification note, the host's mirror and the maintainers' sync all run, and the
    op answers PUBLICATION_PENDING (committed) once, outside its claims, while one of
    them is owed; 200 once both have landed."""
    from server.code.app import repo_admin as h
    from server.code.app.index import maintainers
    from server.core import pg, pg_lease, pg_mirrors
    from server.identity.app import namespace_classification as nc

    cfg = _cfg("code-weave", classification="standard", source="registry")
    ch = _CH({"org": ORG, "namespace": "code-weave", "classification": "standard"})
    claims = MemoryClaims()
    steps: list[str] = []
    owed: set[int] = {5, 6}

    async def change_all(org: str, namespaces: list[str], edit: Any, **k: Any) -> Any:
        assert all(grant_claims._account(ORG, ns)[0] in claims.held for ns in namespaces)
        steps.append("directory row")
        await h.pg_registry.land({org: [5]})
        return []

    async def upsert(
        c, *, classification, join_policy, created_by, current, inherits_trunk_access=None, ch=None
    ):
        steps.append("registry row")
        await h.pg_registry.land({ORG: [6]})

    async def refresh(*a, **k):
        steps.append("refresh")
        return []

    async def sync(org: str, ns: str, **k: Any) -> None:
        steps.append("sync")

    async def live_row(c: Any, ch: Any = None) -> dict[str, Any]:
        return {"org": ORG, "namespace": "code-weave", "active": True}

    async def head_row(org: str, ns: str, columns: Any = ()) -> dict[str, Any]:
        return dict(ch.row)  # under Postgres the directory row is read from the head

    async def poll(sql: str, org: str, seqs: list[int]) -> int:
        assert not claims.held  # outside every claim
        steps.append("wait")
        return len(owed & set(seqs))

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetchval", poll)
    monkeypatch.setattr(pg_mirrors.settings, "pg_mirror_wait_s", 0.05)
    monkeypatch.setattr(pg_mirrors, "POLL_S", 0.01)
    monkeypatch.setattr(grant_claims, "take", claims.take)
    monkeypatch.setattr(h.pg_registry, "change_all", change_all)
    monkeypatch.setattr(h.pg_registry, "row", head_row)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr(reg, "live_row", live_row)
    monkeypatch.setattr(maintainers, "sync_quietly", sync)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: cfg)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(nc, "note_restricted", lambda org, ns: steps.append("noted"))
    monkeypatch.setattr(h, "restrict_entry", lambda c: steps.append("host mirror"))
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    inp = CodeRepoSetAccessInput(
        org=ORG,
        namespace="code-weave",
        classification="restricted",
        join_policy="approval",
        confirm="",
    )
    with pytest.raises(pg_lease.PublicationPending):
        await h.handle_code_repo_set_access(inp)
    done = ["directory row", "registry row", "noted", "host mirror", "refresh", "sync"]
    assert steps[: len(done)] == done and set(steps[len(done) :]) == {"wait"}
    owed.clear()
    steps.clear()
    out = await h.handle_code_repo_set_access(inp)
    assert out.classification == "restricted" and steps[-1] == "wait"


async def _registry_read(*_a: Any, **_k: Any) -> bool:
    return True


@pytest.mark.asyncio
async def test_set_access_is_refused_while_the_index_is_being_copied_into_its_store(
    monkeypatch,
) -> None:
    from server.code.app import repo_admin as h
    from server.identity.app import namespace_classification as nc

    cfg = _cfg("code-weave", classification="restricted")
    ch = _CH({"org": ORG, "namespace": "code-weave", "classification": "restricted"})
    written: list[str] = []

    async def refresh(*a, **k):
        return []

    async def upsert(c, **_):
        written.append(c.namespace)

    @asynccontextmanager
    async def claimed(org: str, namespace: str) -> Any:
        raise ValidationError("being copied into its repository's store", code="BUSY")
        yield

    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda org, ns: cfg if ns == "code-weave" else None,
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(nc, "reset", lambda: None)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    monkeypatch.setattr(h, "refresh_claim", claimed)
    inp = CodeRepoSetAccessInput(
        org=ORG,
        namespace="code-weave",
        classification="standard",
        join_policy="open",
        confirm="code-weave",
    )

    with pytest.raises(ValidationError) as busy:
        await h.handle_code_repo_set_access(inp)

    assert busy.value.to_detail()["code"] == "BUSY"
    assert written == [] and ch.inserts == [], "refused before anything changed"


@pytest.mark.asyncio
async def test_a_restriction_frees_the_copy_of_the_index_from_its_store_and_survives_a_failure(
    monkeypatch,
) -> None:
    from unittest.mock import AsyncMock

    from server.code.app import repo_admin as h
    from server.code.app.index import store_sweep
    from server.code.app.index.entry_lock import EntryLockHeld
    from server.code.domain.index import content_stores

    cfg = _cfg("code-weave", classification="standard")
    store = content_stores.store_namespace(ORG, str(cfg.repo))
    free = AsyncMock()
    monkeypatch.setattr(store_sweep, "free_store", free)

    await h._free_store_of(cfg)
    free.assert_awaited_once_with(ORG, store)

    free.side_effect = EntryLockHeld(ORG, store, "held")
    await h._free_store_of(cfg)  # the daily freeing does it
    free.side_effect = RuntimeError("down")
    await h._free_store_of(cfg)  # the restriction stands


@pytest.mark.asyncio
async def test_set_access_frees_the_store_only_when_it_restricts(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from server.code.app import repo_admin as h
    from server.identity.app import namespace_classification as nc

    freed = AsyncMock()
    monkeypatch.setattr(h, "_free_store_of", freed)
    written: list[str] = []

    async def upsert(c, **kw):
        written.append(kw["classification"])

    async def refresh(*a, **k):
        return []

    cfg = _cfg("code-weave", classification="standard")
    ch = _CH({"org": ORG, "namespace": "code-weave", "classification": "standard"})
    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: cfg)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(nc, "reset", lambda: None)
    monkeypatch.setattr(nc, "note_restricted", lambda *a: None)
    monkeypatch.setattr(h, "restrict_entry", lambda c: None)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))

    def inp(cls: str, pol: str) -> CodeRepoSetAccessInput:
        return CodeRepoSetAccessInput(
            org=ORG,
            namespace="code-weave",
            classification=cls,
            join_policy=pol,
            confirm="code-weave",
        )

    await h.handle_code_repo_set_access(inp("restricted", "approval"))
    freed.assert_awaited_once_with(cfg)
    await h.handle_code_repo_set_access(inp("standard", "open"))
    assert freed.await_count == 1 and written == ["restricted", "standard"]


@pytest.mark.asyncio
async def test_pin_takes_an_index_with_rows_of_its_own_and_refuses_a_pinned_one(
    monkeypatch,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from server.code.api.models_repos import CodeRepoPinInput
    from server.code.app import repo_admin as h
    from server.code.app.index import store_pin

    cfg = _cfg("code-weave", classification="restricted")
    pin = AsyncMock(return_value=0)

    async def refresh(*a, **k):
        return []

    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(h, "require_code_intel", lambda: None)
    monkeypatch.setattr(h, "_require_self_service", lambda: None)
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: cfg)
    monkeypatch.setattr(store_pin, "pin", pin)
    monkeypatch.setattr(h.machines, "require_fleet", AsyncMock())

    out = await h.handle_code_repo_pin(CodeRepoPinInput(org=ORG, namespace="code-weave"))
    assert out.chunks == 0 and out.store == "" and pin.await_count == 1

    pinned = SimpleNamespace(**{**cfg.__dict__, "pinned": True})
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: pinned)
    with pytest.raises(ValidationError) as refused:
        await h.handle_code_repo_pin(CodeRepoPinInput(org=ORG, namespace="code-weave"))
    assert refused.value.to_detail()["code"] == "ALREADY_PINNED" and pin.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("snapshot", "row", "refused"),
    [
        ("", "crs-x", True),  # a branch the snapshot has as its own rows is shared since
        ("crs-x", "", False),  # one the snapshot has shared was pinned since
        ("crs-x", "crs-x", True),
        ("", "", False),
    ],
)
async def test_whether_a_restriction_needs_a_pin_first_is_read_under_the_claim(
    snapshot: str, row: str, refused: bool, monkeypatch
) -> None:
    from server.code.app import repo_admin as h
    from server.identity.app import namespace_classification as nc

    cfg = dataclasses.replace(
        _cfg("code-weave", classification="standard"), source="registry", content_store=snapshot
    )
    ch = _CH(
        {"org": ORG, "namespace": "code-weave", "classification": "standard"},
        {**_LIVE, "content_store": row},
    )
    written: list[str] = []

    async def refresh(*a, **k):
        return []

    async def upsert(c, **_):
        written.append(c.namespace)

    async def enforced(*a, **k):
        return None

    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(h, "_settle", enforced)
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda org, ns: cfg if ns == "code-weave" else None,
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(nc, "reset", lambda: None)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    inp = CodeRepoSetAccessInput(
        org=ORG,
        namespace="code-weave",
        classification="restricted",
        join_policy="approval",
        confirm="",
    )
    if refused:
        with pytest.raises(ValidationError) as pin_first:
            await h.handle_code_repo_set_access(inp)
        assert pin_first.value.to_detail()["code"] == "PIN_FIRST"
        assert written == [] and ch.inserts == [], "refused before anything changed"
    else:
        await h.handle_code_repo_set_access(inp)
        assert written == ["code-weave"]


class _HoldsCH(_CH):
    """`_CH`, with an entry that holds member rows (`members`) and no chunk row of its own."""

    def __init__(self, members: bool) -> None:
        super().__init__({"org": ORG, "namespace": "code-weave", "classification": "standard"})
        self.members = members

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        if "loom.code_chunk_members" in sql:
            return {"found": 1} if self.members else None
        if "FROM loom.code_chunks" in sql:
            return None
        return await super().query_one(sql, params)


@pytest.mark.asyncio
@pytest.mark.parametrize("members", [True, False])
async def test_a_configuration_entry_that_shares_is_refused_a_restriction_by_its_data(
    members: bool, monkeypatch
) -> None:
    """An operator entry whose route is not decided in this process reads as one with rows of
    its own in the snapshot; its member rows say it shares, and a restriction is refused."""
    from server.code.app import repo_admin as h
    from server.identity.app import namespace_classification as nc

    cfg = _cfg("code-weave", classification="standard")
    ch = _HoldsCH(members)
    written: list[str] = []

    async def refresh(*a, **k):
        return []

    async def upsert(c, **_):
        written.append(c.namespace)

    async def enforced(*a, **k):
        return None

    monkeypatch.setattr(reg, "read_registry", _registry_read)
    monkeypatch.setattr(reg, "refresh_db_repos", refresh)
    monkeypatch.setattr(reg, "upsert_access", upsert)
    monkeypatch.setattr(h, "_settle", enforced)
    monkeypatch.setattr(
        "server.code.domain.index.repos.repo_for_namespace",
        lambda org, ns: cfg if ns == "code-weave" else None,
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(nc, "reset", lambda: None)
    monkeypatch.setattr(h, "current_caller", lambda: ("alice", ORG))
    inp = CodeRepoSetAccessInput(
        org=ORG,
        namespace="code-weave",
        classification="restricted",
        join_policy="approval",
        confirm="",
    )
    if members:
        with pytest.raises(ValidationError) as refused:
            await h.handle_code_repo_set_access(inp)
        assert refused.value.to_detail()["code"] == "PIN_FIRST"
        assert written == [] and ch.inserts == []
    else:
        await h.handle_code_repo_set_access(inp)
        assert written == ["code-weave"]
