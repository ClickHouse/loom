"""A person adds a repository index from the page
(code.repo.add / code.repo.add_branch); the registry merges with the
operator's config; the worker clones and builds the first index."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import os
import pwd
import re
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.code.app.index.repo_registry as reg
import server.code.app.repo_admin as admin
import server.code.domain.index.repos as repos
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.api.models_repos import (
    CodeRepoAddBranchInput,
    CodeRepoAddInput,
    CodeRepoRemoteBranchesInput,
)
from server.code.domain.index.remote import entry_tag, reference_tag
from server.core.errors import (
    AuthInsufficientError,
    ErasureRunningError,
    GrantBusyError,
    LoomServerError,
    RepoQuotaError,
    ValidationError,
)
from server.operations.base import Role
from tests.unit import single_user

# The scalar code repository these tests model (none is configured by default).
pytestmark = pytest.mark.usefixtures("scalar_code_repo")

ORG = "clickhouse"


# --- names ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("repo", "branch", "ns"),
    [
        ("ClickHouse/ClickHouse", "master", "code-clickhouse"),
        ("ClickHouse/ClickHouse", "26.8", "code-clickhouse-26-8"),
        ("ClickHouse/example-private", "main", "code-example-private"),
        ("acme/My.Repo_X", "feature/foo-bar", "code-my-repo-x-feature-foo-bar"),
    ],
)
def test_namespace_for_matches_the_operator_shape(repo: str, branch: str, ns: str) -> None:
    assert reg.namespace_for(repo, branch) == ns


def test_repo_and_branch_validation() -> None:
    assert reg.valid_repo("ClickHouse/ClickHouse")
    assert not reg.valid_repo("ClickHouse")
    assert not reg.valid_repo("../etc/passwd")
    assert not reg.valid_repo("a/b/c")
    assert reg.valid_branch("release/26.8")
    assert not reg.valid_branch("-flag")
    assert not reg.valid_branch("a..b")
    assert not reg.valid_branch("x.lock")


@pytest.mark.parametrize("branch", ["main\n", "release/26.8\n"])
def test_a_branch_with_a_final_newline_is_refused(branch: str) -> None:
    # `$` alone matches before a final newline; the name lands in git refspecs.
    assert not reg.valid_branch(branch)


def _digest(identity: bytes) -> str:
    return hashlib.sha256(identity).hexdigest()[:32]


def test_git_dir_is_one_mirror_per_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mirror is named for its org and the repository's key, a checkout for its org and
    namespace: the digest is over the JSON list of the two, so a change of its form
    renames every directory."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_repos_root", "var/code_repos/self")
    remote = "https://github.com/ClickHouse/ClickHouse.git"
    mirror = _digest(b'["clickhouse","github.com/clickhouse/clickhouse"]')
    assert (
        reg.git_dir_for(ORG, "ClickHouse/ClickHouse", remote)
        == f"var/code_repos/self/clickhouse_{mirror}.git"
    )
    assert reg.git_dir_for(ORG, "ClickHouse/ClickHouse", remote) == reg.git_dir_for(
        ORG, "clickhouse/clickhouse", ""
    )
    checkout = _digest(b'["clickhouse","code-clickhouse"]')
    assert (
        reg.checkout_dir_for(ORG, "code-clickhouse")
        == f"var/code_repos/self/checkout-code-clickhouse_{checkout}"
    )
    # A key holds what its path percent-decodes to, and the JSON list writes a character
    # outside ASCII as its `\u` escape.
    accented = _digest(rb'["org-a","git.example/acm\u00e9/api"]')
    assert (
        reg.git_dir_for(
            "org-a", "git.example/acm\u00e9/api", "https://git.example/acm%C3%A9/api.git"
        )
        == f"var/code_repos/self/api_{accented}.git"
    )
    # A host written in brackets keeps them in the key, before a port that is not the
    # default: an entry added by such a URL and a branch that copies the URL from an
    # operator's entry share the mirror.
    bracketed = _digest(b'["org-a","[2001:db8::1]:8443/acme/api"]')
    remote = "https://[2001:db8::1]:8443/acme/api.git"
    assert (
        reg.git_dir_for("org-a", "[2001:db8::1]/acme/api", remote)
        == reg.git_dir_for("org-a", "acme/api", remote)
        == f"var/code_repos/self/api_{bracketed}.git"
    )


def test_a_checkout_name_with_a_digest_is_no_name_without_one() -> None:
    """The digest follows one underscore, a character no namespace holds, so
    `checkout-<namespace>` is no checkout's name with a digest, for any namespace."""
    checkout = os.path.basename(reg.checkout_dir_for("org-a", "code-api"))
    digest = _digest(b'["org-a","code-api"]')
    assert checkout.endswith(digest)
    namespace = reg.namespace_for(f"corp/api-{digest}", "main")
    assert namespace == f"code-api-{digest}"
    assert f"checkout-{namespace}" != checkout
    assert checkout == f"checkout-code-api_{digest}"


def test_a_mirror_name_with_a_digest_is_no_name_without_one() -> None:
    """The digest follows one underscore, a character no slug of a repository's name
    holds, so the slugs of a name, alone or joined by two underscores, are no mirror's
    name with a digest."""
    remote = "https://github.com/acme/api.git"
    mirror = os.path.basename(reg.git_dir_for("org-a", "acme/api", remote))
    digest = _digest(b'["org-a","github.com/acme/api"]')
    assert mirror.endswith(f"{digest}.git")
    assert mirror not in (f"api-{digest}.git", f"corp__api-{digest}.git")
    assert mirror == f"api_{digest}.git"


# --- token at rest -------------------------------------------------------------------


def test_token_round_trips_and_is_not_plaintext(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    enc = reg.encrypt_token("ghp_abc123")
    assert enc and "ghp_abc123" not in enc
    assert reg.decrypt_token(enc) == "ghp_abc123"
    assert reg.encrypt_token("") == "" and reg.decrypt_token("") == ""


def test_rotated_secret_makes_the_token_unusable_not_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "sealing_secret", "one")
    enc = reg.encrypt_token("ghp_abc123")
    monkeypatch.setattr(settings, "sealing_secret", "two")
    assert reg.decrypt_token(enc) == ""


# --- registry rows become RepoConfig, merged after the operator's entries -------------


def _row(**kw: Any) -> dict[str, Any]:
    base = {
        "org": ORG,
        "namespace": "code-acme",
        "repo": "acme/acme",
        "git_remote": "",
        "git_branch": "main",
        "path_prefixes": ["src/"],
        "exclude": [],
        "classification": "standard",
        "join_policy": "open",
        "github_token_enc": "",
    }
    base.update(kw)
    return base


def test_row_to_config_is_a_registry_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_repos_root", "var/code_repos/self")
    cfg = reg.row_to_config(_row())
    assert cfg.source == "registry" and cfg.public is True and cfg.org_readable is False
    assert cfg.git_remote == "https://github.com/acme/acme.git"
    assert cfg.git_dir == reg.git_dir_for(ORG, "acme/acme", cfg.git_remote)
    assert re.fullmatch(r"var/code_repos/self/acme_[0-9a-f]{32}\.git", cfg.git_dir)
    # its own tree, never the operator's
    assert cfg.scip_checkout_dir == reg.checkout_dir_for(ORG, cfg.namespace)
    assert re.fullmatch(
        r"var/code_repos/self/checkout-code-acme_[0-9a-f]{32}", cfg.scip_checkout_dir
    )
    restricted = reg.row_to_config(_row(classification="restricted", join_policy="approval"))
    assert restricted.public is False and restricted.classification == "restricted"
    # a row from before the column, or with none, takes the deployment's default identity
    assert cfg.git_proxy_identity == ""
    assert reg.row_to_config(
        _row(git_proxy_identity="acme.widgets-indexer")
    ).git_proxy_identity == ("acme.widgets-indexer")


def _added(org: str, raw: str, branch: str = "main") -> repos.RepoConfig:
    """The entry of the row `code.repo.add` stores for `raw` in `org`."""
    repo, url, _ = reg.normalize_remote(raw)
    return reg.row_to_config(
        _row(
            org=org,
            namespace=reg.namespace_for(repo, branch),
            repo=repo,
            git_remote=url,
            git_branch=branch,
        )
    )


@pytest.mark.parametrize(
    "remotes",
    [
        ("acme/api.team", "acme/api-team", "acme/api_team"),
        ("https://git.example/acme/api", "https://git-example/acme/api"),
        ("https://git.example/acme/api", "https://git.example:8443/acme/api"),
        ("acme/api", "https://acme/api.git"),
        ("acme/api", "git@acme:api.git"),
        ("https://git.example/acme/api__team", "https://git.example/acme/api-team"),
        ("https://git.example/~acme/api", "https://git.example/acme/api"),
        ("https://[2001:db8::1]/acme/api", "https://[2001::db8:1]/acme/api"),
    ],
)
def test_two_repositories_of_one_org_have_two_mirrors(remotes: tuple[str, ...]) -> None:
    """Rows whose repository keys differ have a mirror each, however alike their names
    read."""
    entries = [_added("org-a", raw) for raw in remotes]
    assert len({e.git_dir for e in entries}) == len(remotes)


def test_a_branch_entry_has_no_trunk_in_another_repository() -> None:
    trunk = _added("org-a", "acme/api-team")
    branch = _added("org-a", "acme/api_team", "dev")
    assert repos.trunk_entry(branch, [trunk, branch]) is None


def test_two_orgs_have_two_mirrors_and_two_checkouts() -> None:
    a, b = _added("org-a", "acme/api"), _added("org-b", "acme/api")
    assert a.namespace == b.namespace == "code-api"
    assert a.git_dir != b.git_dir
    assert a.scip_checkout_dir != b.scip_checkout_dir
    # another repository of the same name, so the same namespace, in the other org
    other = _added("org-b", "corp/api")
    assert other.namespace == a.namespace
    assert other.git_dir != a.git_dir
    assert other.scip_checkout_dir != a.scip_checkout_dir


def test_the_branches_and_spellings_of_one_repository_share_its_mirror() -> None:
    trunk = _added("org-a", "Acme/Api")
    branch = _added("org-a", "acme/api", "26.1")
    spelled = [
        _added("org-a", raw)
        for raw in ("https://github.com/acme/api.git", "git@github.com:acme/api.git")
    ]
    assert {e.git_dir for e in (trunk, branch, *spelled)} == {trunk.git_dir}
    assert trunk.scip_checkout_dir != branch.scip_checkout_dir
    assert repos.trunk_entry(branch, [branch, trunk]) is trunk


def test_a_mirror_name_is_bounded() -> None:
    raw = "https://git.example/" + "/".join(["a" * 60] * 15)
    assert len(raw) > 900
    name = os.path.basename(_added("org-a", raw).git_dir)
    assert len(name.encode()) <= 255
    assert re.fullmatch(r"[a-z0-9-]{1,40}_[0-9a-f]{32}\.git", name)


def test_configured_repos_appends_registry_and_operator_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_repos_json", json.dumps([{"namespace": "code-acme"}]))
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    reg.reset_for_tests()
    monkeypatch.setattr(repos, "_registry_loaded", True)  # as a read leaves it
    monkeypatch.setattr(
        repos,
        "_registry_repos",
        [
            reg.row_to_config(_row()),
            reg.row_to_config(_row(namespace="code-other", repo="acme/other")),
        ],
    )
    got = {c.namespace: c for c in repos.configured_repos()}
    assert got["code-acme"].source == "config", "the operator's entry wins on a collision"
    assert got["code-other"].source == "registry"
    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    assert [c.namespace for c in repos.configured_repos()] == ["code-acme"]
    reg.reset_for_tests()


# --- handlers ---------------------------------------------------------------------------


class _CH:
    def __init__(self) -> None:
        self.inserted: list[tuple[str, list[dict[str, Any]]]] = []
        self.taken: set[str] = set()
        self.count = 0
        self.heads: dict[str, str] = {"code-clickhouse": "a" * 40}  # namespace -> git_head

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        params = params or {}
        if "AS in_use" in sql:  # the in-use read: a name taken is in use
            return {"in_use": 1} if params.get("ns") in self.taken else None
        if sql.lstrip().startswith("SELECT * FROM loom.code_repos"):  # one row, as stored
            stored = [
                r
                for t, rows in self.inserted
                for r in rows
                if t == "loom.code_repos"
                and (r.get("org"), r["namespace"]) == (params.get("org"), params.get("ns"))
            ]
            return {"active": True, **stored[-1]} if stored else None
        if "loom.code_repos" in sql:
            return {"n": self.count}
        if "loom.code_index_state" in sql:
            head = self.heads.get(str(params.get("ns"))) if params.get("key") == "git_head" else ""
            return {"state_value": head} if head else None
        if "loom.namespaces" in sql:
            return {"one": 1} if params.get("ns") in self.taken else None
        return None

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_settings: Any
    ) -> list[dict[str, Any]]:
        if "loom.code_repo_audience" in sql:  # no repository names an audience
            return []
        if "loom.namespaces" in sql:  # the restricted or closed directory rows, as selected
            return [
                {
                    "org": ORG,
                    "namespace": r["namespace"],
                    "restricted": r["classification"] == "restricted",
                    "closed": r.get("join_policy") == "closed",
                }
                for t, rows in self.inserted
                for r in rows
                if t == "loom.namespaces"
                and (r["classification"] == "restricted" or r.get("join_policy") == "closed")
            ]
        if "count() AS n" in sql:  # each org's active repositories
            return [{"org": org, "n": self.count} for org in (params or {})["orgs"]]
        return [
            {"active": True, **r}  # the registry read: each row as it is stored
            for _t, rows in self.inserted
            for r in rows
            if _t == "loom.code_repos"
        ]

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserted.append((table, rows))


@pytest.fixture
def plane(monkeypatch: pytest.MonkeyPatch):
    import server.core.ch as ch_mod
    import server.identity.app.namespace_classification as nc
    from server.identity.store import grants as grants_repo
    from server.settings import settings

    ch = _CH()
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps([{"namespace": "code-clickhouse", "repo": "ClickHouse/ClickHouse"}]),
    )
    from server.code.app.index import sandbox

    monkeypatch.setattr(sandbox, "_available", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_self_service_max_repos", 3)
    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    reg.reset_for_tests()
    nc.reset()  # this process's classification snapshot outlives a test
    # Every serving build runs the migration that takes the branch claim.
    from server.auth import machines

    async def _fleet(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", _fleet)

    async def _remote_ok(repo: str, branch: str, token: str, **_: Any) -> str:
        if token == "no-access":
            raise ValueError(f"{repo} is not readable with this token")
        if branch == "nope":
            raise ValueError(f"{repo} has no branch named {branch!r}")
        return "abc123def456" + "0" * 28

    monkeypatch.setattr(reg, "remote_has_branch", _remote_ok)
    grants: list[dict[str, Any]] = []

    async def _insert_grant(row: dict[str, Any], **_: Any) -> None:
        grants.append(row)

    monkeypatch.setattr(grants_repo, "insert_row", _insert_grant)

    async def _registered(cfg: Any, **_: Any) -> bool:
        ch.inserted.append(
            (
                "loom.namespaces",
                [
                    {
                        "namespace": cfg.namespace,
                        "join_policy": "open" if cfg.public else "approval",
                        "classification": cfg.classification,
                    }
                ],
            )
        )
        return True

    import server.code.app.index.registry as registry

    monkeypatch.setattr(registry, "ensure_registered", _registered)

    from server.erasure.app import ledger_reads

    erasing: list[dict[str, Any]] = []  # the unfinished erasures a test sets

    async def _unfinished(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return erasing

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _unfinished)

    import server.code.store.index as code_repo_mod

    class _CodeRepo(code_repo_mod.CodeRepo):
        """The real store (its registry statements run on `ch`), state writes recorded."""

        states: list[tuple[str, str, str, str]] = []
        # (org, namespace, key) -> value, what the state reads answer
        stored: dict[tuple[str, str, str], str] = {}

        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            _CodeRepo.states.append((org, ns, key, value))
            _CodeRepo.stored[(org, ns, key)] = value

        async def get_state_or_none(self, org: str, ns: str, key: str) -> str | None:
            if (org, ns, key) in _CodeRepo.stored:
                return _CodeRepo.stored[(org, ns, key)]
            return await super().get_state_or_none(org, ns, key)  # `ch`: the git_head rows

    monkeypatch.setattr(code_repo_mod, "CodeRepo", _CodeRepo)
    _CodeRepo.states.clear()
    _CodeRepo.stored.clear()
    set_current_auth(
        AuthInfo(
            subject="alice@x",
            org=ORG,
            namespaces=("personal",),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    yield SimpleNamespace(
        ch=ch, grants=grants, states=_CodeRepo.states, stored=_CodeRepo.stored, erasing=erasing
    )
    set_current_auth(None)
    reg.reset_for_tests()
    nc.reset()


@pytest.mark.asyncio
async def test_the_fake_answers_the_directory_read_with_the_columns_it_selects(plane) -> None:
    """The handlers read an org's restricted and closed namespaces through the real
    `restricted_set`, whose statement selects `restricted` and `closed` for the rows that
    are either. The fake answers those columns for the directory rows it holds."""
    import server.identity.app.namespace_classification as nc

    rows = [
        {"namespace": "code-secret", "classification": "restricted", "join_policy": "approval"},
        {"namespace": "code-closed", "classification": "standard", "join_policy": "closed"},
        {"namespace": "code-open", "classification": "standard", "join_policy": "open"},
    ]
    plane.ch.inserted.append(("loom.namespaces", rows))
    nc.reset()
    try:
        assert await nc.restricted_set(ORG) == frozenset({"code-secret"})
        assert [nc.may_be_closed(ORG, r["namespace"]) for r in rows] == [False, True, False]
    finally:
        nc.reset()


@pytest.mark.asyncio
async def test_code_repo_add_registers_and_makes_the_caller_maintainer(plane) -> None:
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG, repo="https://github.com/acme/widgets.git", branch="main", join_policy="open"
        )
    )
    assert (
        out.namespace == "code-widgets" and out.index_stage == "queued" and out.my_role == "admin"
    )
    tables = [t for t, _ in plane.ch.inserted]
    assert "loom.code_repos" in tables and "loom.namespaces" in tables
    row = next(r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows)
    assert (
        row["repo"] == "acme/widgets"
        and row["created_by"] == "alice@x"
        and row["github_token_enc"] == ""
    )
    assert (
        plane.grants
        and plane.grants[0]["role"] == "admin"
        and plane.grants[0]["subject"] == "alice@x"
    )
    assert (ORG, "code-widgets", "bootstrap_stage", "queued") in plane.states
    # the registry snapshot now carries it, so configured_repos() does too
    assert any(
        c.namespace == "code-widgets" and c.source == "registry" for c in repos.configured_repos()
    )


@pytest.mark.asyncio
async def test_code_repo_add_restricted_is_never_open_and_stores_the_token_encrypted(plane) -> None:
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG,
            repo="acme/secret",
            branch="main",
            join_policy="open",
            classification="restricted",
            access_token="ghp_zzz",
        )
    )
    assert out.join_policy == "approval" and out.classification == "restricted"
    row = next(r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows)
    assert row["github_token_enc"] and "ghp_zzz" not in row["github_token_enc"]


@pytest.mark.asyncio
async def test_code_repo_add_names_no_part_of_a_url_it_cannot_parse(plane) -> None:
    """Fails when the `BAD_REPO` answer of `code.repo.add` for a URL whose port is no
    number holds a part of the value sent, or when such a URL is registered."""
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="https://ci:made-up%40git.example/acme/api.git")
        )
    detail = ei.value.to_detail()
    assert detail["code"] == "BAD_REPO"
    assert detail["message"] == "repository must be owner/name or an HTTPS/SSH Git URL"
    assert "made-up" not in json.dumps(detail) and "made-up" not in str(ei.value)
    assert not plane.ch.inserted


@pytest.mark.asyncio
async def test_code_repo_add_stores_a_host_in_brackets_as_written(plane, monkeypatch) -> None:
    """Fails when `code.repo.add` stores the name or the remote of a repository on a
    host written in brackets without the brackets: the stored remote would be none git
    reads with that host and port, and the entry's id would not be the one a checkout
    of the repository names."""
    from server.code.app.index import sandbox

    remote = "ssh://git@[2001:db8::1]:2222/acme/api.git"
    monkeypatch.setattr(sandbox, "_SEATBELT", False)  # no ssh refusal, on any host
    out = await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=remote, branch="main"))
    assert out.namespace == "code-api"
    row = next(r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows)
    assert (row["repo"], row["git_remote"]) == ("[2001:db8::1]/acme/api", remote)
    added = next(c for c in repos.configured_repos() if c.namespace == "code-api")
    assert entry_tag(added.git_remote, added.repo) == reference_tag(remote) == "repo:fb62a7ab5f"


@pytest.mark.asyncio
async def test_code_repo_add_refusals_are_sentences(plane, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="not-a-repo"))
    assert ei.value.to_detail()["code"] == "BAD_REPO"
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="nope")
        )
    assert ei.value.to_detail()["code"] == "REMOTE_REFUSED"
    with pytest.raises(ValidationError) as ei:  # already the operator's entry
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="ClickHouse/ClickHouse", branch="master")
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    plane.ch.taken.add("code-taken")
    with pytest.raises(ValidationError) as ei:  # a memory namespace of that name
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/taken", branch="main")
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    plane.ch.count = 3

    async def no_remote_job(*_a: Any, **_k: Any) -> str:
        raise AssertionError("a full org is refused before any remote job")

    monkeypatch.setattr(reg, "remote_has_branch", no_remote_job)
    monkeypatch.setattr(reg, "remote_branches", no_remote_job)
    for branch in ("main", ""):  # a blank branch would ask the remote for its default
        with pytest.raises(RepoQuotaError) as quota:
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo="acme/fourth", branch=branch, branches=["dev"])
            )
        assert quota.value.to_detail()["code"] == "REPO_QUOTA"


@pytest.mark.asyncio
async def test_an_orgs_own_repo_limit_replaces_the_cap_and_is_checked_again_before_the_register(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`/v1/admin/tenant_quota.set` (unit `code_repos`) lifts one org past
    `code_self_service_max_repos`; another add that takes the last place while this one
    asks the remote leaves it refused, with nothing registered."""
    from server.core import org_quota

    org_quota.reset()
    org_quota.set_limit(ORG, org_quota.CODE_REPOS, 4)
    plane.ch.count = 3
    real_remote = reg.remote_has_branch
    asked: list[int] = []

    async def another_add_lands(*a: Any, **kw: Any) -> str:
        asked.append(plane.ch.count)  # 3 of 4: past the first check
        plane.ch.count = 4
        return await real_remote(*a, **kw)

    monkeypatch.setattr(reg, "remote_has_branch", another_add_lands)
    try:
        with pytest.raises(RepoQuotaError) as quota:
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo="acme/fourth", branch="main")
            )
        assert quota.value.status_code == 409 and quota.value.extra["limit"] == 4
        assert asked == [3]
        assert not [t for t, _ in plane.ch.inserted if t == "loom.code_repos"]
    finally:
        org_quota.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [False, True], ids=["sandbox-optional", "sandbox-required"])
async def test_code_repo_add_is_refused_without_the_sandbox(plane, monkeypatch, required) -> None:
    """A self-registered repository's build tiers run its own code, so without the
    repository-job sandbox nothing is registered and the remote is never asked. The
    refusal offers LOOM_CODE_REPOS_JSON only where operator entries still index."""
    from server.code.app.index import sandbox
    from server.settings import settings

    monkeypatch.setattr(sandbox, "_available", False)
    monkeypatch.setattr(settings, "code_sandbox_required", required)
    for call in (
        admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")),
        admin.handle_code_repo_remote_branches(CodeRepoAddInput(org=ORG, repo="acme/widgets")),
    ):
        with pytest.raises(ValidationError) as ei:
            await call
        detail = ei.value.to_detail()
        assert detail["code"] == "SANDBOX_UNAVAILABLE"
        assert "ask the operator" in detail["message"]
        assert ("LOOM_CODE_REPOS_JSON" in detail["message"]) == (not required)
    assert plane.ch.inserted == []


@pytest.mark.asyncio
async def test_an_ssh_remote_is_refused_before_any_job_where_the_macos_sandbox_runs(
    plane, monkeypatch
) -> None:
    """Under the macOS profile ssh cannot look its own user up, so an add, a branch of an
    ssh entry and the branch list are refused with the reason, before a remote job and
    with nothing registered."""
    from server.code.app.index import sandbox

    ssh = "git@github.com:acme/widgets.git"
    monkeypatch.setattr(sandbox, "_SEATBELT", False)  # registered where bwrap runs
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=ssh, branch="main"))
    registered = list(plane.ch.inserted)
    monkeypatch.setattr(sandbox, "_SEATBELT", True)

    async def no_remote_job(*_a: Any, **_k: Any) -> str:
        raise AssertionError("an unreachable remote runs no job")

    monkeypatch.setattr(reg, "remote_has_branch", no_remote_job)
    monkeypatch.setattr(reg, "remote_branches", no_remote_job)
    for call in (
        admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=f"{ssh[:-4]}2", branch="main")),
        admin.handle_code_repo_remote_branches(CodeRepoRemoteBranchesInput(org=ORG, repo=ssh)),
        admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="dev")
        ),
    ):
        with pytest.raises(ValidationError) as ei:
            await call
        detail = ei.value.to_detail()
        assert detail["code"] == "REMOTE_REFUSED"
        assert detail["message"] == sandbox.SEATBELT_SSH_REFUSAL
    assert plane.ch.inserted == registered


@pytest.mark.asyncio
async def test_the_sandbox_probe_runs_off_the_event_loop(plane, monkeypatch) -> None:
    """The first probe runs bwrap for up to 20 s; on the loop it would stall every
    request the process serves."""
    import threading

    from server.code.app.index import sandbox

    threads: list[threading.Thread] = []

    def probe() -> bool:
        threads.append(threading.current_thread())
        return False

    monkeypatch.setattr(sandbox, "sandbox_available", probe)
    with pytest.raises(ValidationError):
        await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/w", branch="main"))
    assert threads and threads[0] is not threading.main_thread()


@pytest.mark.asyncio
async def test_code_repo_add_refuses_another_org(plane) -> None:
    from server.core.errors import AuthInsufficientError

    with pytest.raises(AuthInsufficientError):
        await admin.handle_code_repo_add(CodeRepoAddInput(org="acme", repo="acme/widgets"))


def _writing_to(*namespaces: str) -> AuthInfo:
    """A writer's token whose write claim (`ns_write`) names `namespaces`."""
    return AuthInfo(
        subject="alice@x",
        org=ORG,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=False,
        write_namespaces=namespaces,
    )


async def _add_refusal(request: CodeRepoAddInput, namespace: str) -> dict[str, Any]:
    """The refusal of `request`, its namespace spelled `NS`."""
    with pytest.raises(LoomServerError) as ei:
        await admin.handle_code_repo_add(request)
    return json.loads(json.dumps(ei.value.to_detail()).replace(namespace, "NS"))


@pytest.mark.asyncio
async def test_a_write_claim_adds_a_repository_only_under_a_name_it_names(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token whose write claim leaves the new namespace out is refused before the
    branch's remote read and the taken-name check, so a free and a taken name answer
    alike; nothing is written. Within its claim the add goes through."""
    free = CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")
    # The operator's entry holds code-clickhouse.
    taken = CodeRepoAddInput(org=ORG, repo="acme/clickhouse", branch="main")
    assert (await _add_refusal(taken, "code-clickhouse"))["code"] == "REPO_EXISTS"
    remote = reg.remote_has_branch

    async def no_remote_job(*_a: Any, **_k: Any) -> str:
        raise AssertionError("a name outside the claim runs no remote job")

    monkeypatch.setattr(reg, "remote_has_branch", no_remote_job)
    set_current_auth(_writing_to("other"))
    answers = [
        await _add_refusal(free, "code-widgets"),
        await _add_refusal(taken, "code-clickhouse"),
    ]
    assert answers[0]["code"] == "AUTH_INSUFFICIENT"
    assert answers[0] == answers[1]
    assert "not an admin of 'clickhouse/NS'" in answers[0]["message"]
    assert plane.ch.inserted == [] and plane.grants == []
    monkeypatch.setattr(reg, "remote_has_branch", remote)
    set_current_auth(_writing_to("code-widgets"))
    out = await admin.handle_code_repo_add(free)
    assert (out.namespace, out.my_role) == ("code-widgets", "admin")


@pytest.mark.asyncio
async def test_a_write_claim_skips_an_extra_branch_outside_it_before_its_remote_read(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The skip says the token does not write the branch's namespace, and the remote is
    not asked for that branch. A branch inside the claim is added."""
    remote = reg.remote_has_branch
    asked: list[str] = []

    async def spy(repo: str, branch: str, *a: Any, **kw: Any) -> str:
        asked.append(branch)
        return await remote(repo, branch, *a, **kw)

    monkeypatch.setattr(reg, "remote_has_branch", spy)
    set_current_auth(_writing_to("code-widgets"))
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", branches=["dev"])
    )
    assert asked == ["main"]
    assert out.namespace == "code-widgets" and out.also == []
    assert out.skipped == [
        {"branch": "dev", "reason": "this token does not write code-widgets-dev"}
    ]
    set_current_auth(_writing_to("code-gadgets", "code-gadgets-dev"))
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/gadgets", branch="main", branches=["dev"])
    )
    assert [a["namespace"] for a in out.also] == ["code-gadgets-dev"] and out.skipped == []
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert [r["namespace"] for r in rows] == ["code-widgets", "code-gadgets", "code-gadgets-dev"]


def _mapped(*roles: tuple[str, str]) -> AuthInfo:
    """A token whose role map (`ns_roles`) is `roles`."""
    return AuthInfo(
        subject="alice@x",
        org=ORG,
        namespaces=tuple(ns for ns, _ in roles),
        roles=(),
        is_service_account=False,
        ns_roles=roles,
    )


@pytest.mark.asyncio
async def test_a_scoped_admin_of_an_entry_adds_a_branch_only_where_its_map_names_it(
    plane,
) -> None:
    """`code.repo.add_branch` makes the branch's own namespace: a token with a role map
    reaches it only where the map names it, as `namespace.register` holds a new name."""
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    add_dev = CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="dev")
    set_current_auth(_mapped(("code-widgets", "admin")))
    with pytest.raises(
        AuthInsufficientError, match="not an admin of 'clickhouse/code-widgets-dev'"
    ):
        await admin.handle_code_repo_add_branch(add_dev)
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert [r["namespace"] for r in rows] == ["code-widgets"]
    set_current_auth(_mapped(("code-widgets", "admin"), ("code-widgets-dev", "writer")))
    assert (await admin.handle_code_repo_add_branch(add_dev)).namespace == "code-widgets-dev"


def _platform_admin(**fields: Any) -> AuthInfo:
    """A platform admin's flat token; `fields` scope it or make it act for a subject."""
    return AuthInfo(
        **{
            "subject": "ops@x",
            "org": ORG,
            "namespaces": ("*",),
            "roles": (Role.PLATFORM_ADMIN,),
            "is_service_account": True,
            **fields,
        }
    )


async def _add_side_calls(source: str) -> tuple[Any, Any, Any]:
    """The three ops that start a remote job or add an index, as one caller runs them:
    list a remote's branches, add the repository, add a branch to `source`."""
    listed = await admin.handle_code_repo_remote_branches(
        CodeRepoRemoteBranchesInput(org=ORG, repo="acme/widgets")
    )
    added = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")
    )
    branch = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace=source, branch="release/1.2")
    )
    return listed, added, branch


@pytest.fixture
def remote_lists_main(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _branches(repo: str, token: str, **_: Any) -> dict[str, Any]:
        return {"default_branch": "main", "branches": [{"name": "main", "sha": "a" * 40}]}

    monkeypatch.setattr(reg, "remote_branches", _branches)


@pytest.mark.asyncio
async def test_platform_admin_only_refuses_a_member_before_any_probe_or_remote_job(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY a member gets the authorization
    error from each op that starts a remote job or adds an index: the sandbox is not
    probed, the remote is not asked and nothing is registered."""
    from server.code.app.index import sandbox
    from server.settings import settings

    def no_probe() -> bool:
        raise AssertionError("a refused caller starts no sandbox probe")

    async def no_remote_job(*_a: Any, **_k: Any) -> str:
        raise AssertionError("a refused caller starts no remote job")

    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    monkeypatch.setattr(sandbox, "sandbox_available", no_probe)
    monkeypatch.setattr(reg, "remote_has_branch", no_remote_job)
    monkeypatch.setattr(reg, "remote_branches", no_remote_job)
    calls = [
        (
            admin.handle_code_repo_remote_branches,
            CodeRepoRemoteBranchesInput(org=ORG, repo="acme/widgets"),
        ),
        (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")),
        (
            admin.handle_code_repo_add_branch,
            CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8"),
        ),
    ]
    for handler, request in calls:
        with pytest.raises(AuthInsufficientError) as ei:
            await handler(request)
        detail = ei.value.to_detail()
        assert detail["code"] == "AUTH_INSUFFICIENT"
        assert "LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY" in detail["message"]
    assert plane.ch.inserted == []


@pytest.mark.asyncio
async def test_platform_admin_only_admits_a_platform_admin_to_the_three_ops(
    plane, remote_lists_main, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    set_current_auth(_platform_admin())
    listed, added, branch = await _add_side_calls("code-widgets")
    assert listed.default_branch == "main"
    assert (added.namespace, added.my_role) == ("code-widgets", "admin")
    assert branch.namespace == "code-widgets-release-1-2"
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert [r["created_by"] for r in rows] == ["ops@x", "ops@x"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth",
    [
        _platform_admin(ns_roles=(("code-widgets", "admin"),)),
        _platform_admin(subject="alice@x", impersonated_by="gateway@x"),
        _platform_admin(roles=(Role.ORG_ADMIN,)),
    ],
    ids=["scoped-token", "acting-for-a-subject", "org-admin"],
)
async def test_platform_admin_only_counts_the_role_on_a_flat_token_of_its_own_subject(
    plane, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo
) -> None:
    """A scoped token's authority is its namespaces, and a trusted caller's role is
    not the subject's it acts for: neither adds a repository as a platform admin."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    set_current_auth(auth)
    request = CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")
    with pytest.raises(AuthInsufficientError, match="LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY"):
        await admin.handle_code_repo_add(request)
    assert plane.ch.inserted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [("auth_required", False), ("identity_provider", "single-user")],
    ids=["auth-not-required", "single-user"],
)
async def test_platform_admin_only_passes_a_call_without_a_principal_where_auth_is_off(
    plane, remote_lists_main, monkeypatch: pytest.MonkeyPatch, field: str, value: Any
) -> None:
    """With auth off no transport asks for a token: a call without one carries no
    principal and there is no caller to refuse, so the three ops run as without the
    setting."""
    from server.settings import settings

    monkeypatch.setattr(settings, field, value)
    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    set_current_auth(None)
    listed, added, branch = await _add_side_calls("code-widgets")
    assert listed.default_branch == "main"
    assert (added.namespace, branch.namespace) == ("code-widgets", "code-widgets-release-1-2")


@pytest.mark.asyncio
async def test_platform_admin_only_refuses_a_call_without_a_principal_where_auth_is_on(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A call that reaches a handler with no principal, on a deployment whose auth is
    on, is no platform admin's: each of the three ops answers the authorization error
    before the sandbox probe and any remote job, as it does to a member."""
    from server.code.app.index import sandbox
    from server.settings import settings

    def no_probe() -> bool:
        raise AssertionError("a refused caller starts no sandbox probe")

    async def no_remote_job(*_a: Any, **_k: Any) -> str:
        raise AssertionError("a refused caller starts no remote job")

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    monkeypatch.setattr(sandbox, "sandbox_available", no_probe)
    monkeypatch.setattr(reg, "remote_has_branch", no_remote_job)
    monkeypatch.setattr(reg, "remote_branches", no_remote_job)
    set_current_auth(None)
    calls = [
        (
            admin.handle_code_repo_remote_branches,
            CodeRepoRemoteBranchesInput(org=ORG, repo="acme/widgets"),
        ),
        (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")),
        (
            admin.handle_code_repo_add_branch,
            CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8"),
        ),
    ]
    for handler, request in calls:
        with pytest.raises(AuthInsufficientError) as ei:
            await handler(request)
        assert "LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY" in ei.value.to_detail()["message"]
    assert not [t for t, _ in plane.ch.inserted if t in ("loom.code_repos", "loom.namespaces")]


@pytest.mark.asyncio
async def test_the_git_waiver_admits_the_three_ops_without_the_sandbox(
    plane, remote_lists_main, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED lifts the SANDBOX_UNAVAILABLE refusal of
    the three ops. Each still probes off the event loop: the remote job that follows
    asks the probe on the loop, which must find the answer cached."""
    import threading

    from server.code.app.index import sandbox
    from server.settings import settings

    probes: list[threading.Thread] = []

    def probe() -> bool:
        probes.append(threading.current_thread())
        return False

    monkeypatch.setattr(sandbox, "sandbox_available", probe)
    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    monkeypatch.setattr(settings, "code_self_service_git_unsandboxed", True)
    set_current_auth(_platform_admin())
    listed, added, branch = await _add_side_calls("code-widgets")
    assert listed.default_branch == "main" and added.index_stage == "queued"
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert [r["git_branch"] for r in rows] == ["main", "release/1.2"]
    assert branch.namespace == "code-widgets-release-1-2"
    assert len(probes) == 3 and threading.main_thread() not in probes


@pytest.mark.asyncio
async def test_with_auth_off_the_waiver_path_reaches_the_remote_a_request_names(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With auth off the handler has no caller to refuse: with both settings on and
    no sandbox the add asks the remote the request names and registers the entry.
    The settings stop it instead: the waiver does not load with auth off (the load
    test in test_repo_job_sandbox.py)."""
    from server.code.app.index import sandbox
    from server.settings import settings

    asked: list[str] = []

    async def _remote(
        repo: str,
        branch: str,
        token: str,
        *,
        git_remote: str = "",
        proxy_identity: str = "",
        by_path: bool = False,
    ) -> str:
        assert not by_path
        asked.append(git_remote)
        return "abc123def456" + "0" * 28

    monkeypatch.setattr(reg, "remote_has_branch", _remote)
    monkeypatch.setattr(sandbox, "_available", False)
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    monkeypatch.setattr(settings, "code_self_service_git_unsandboxed", True)
    set_current_auth(None)
    remote = "https://git.example:8443/acme/widgets.git"
    out = await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=remote, branch="main"))
    assert asked == [remote]
    assert (out.namespace, out.index_stage) == ("code-widgets", "queued")


@pytest.mark.asyncio
async def test_code_repo_add_branch_inherits_the_repository(plane) -> None:
    await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG, repo="acme/widgets", branch="main", join_policy="open", path_prefixes=["src/"]
        )
    )
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    assert out.namespace == "code-widgets-release-1-2" and out.join_policy == "open"
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert rows[-1]["path_prefixes"] == ["src/"] and rows[-1]["git_branch"] == "release/1.2"
    assert [r["row_kind"] for r in rows] == ["page", "page"]
    assert [r["base_namespace"] for r in rows] == ["", "code-widgets"]
    assert [r["github_token_enc"] for r in rows] == ["", ""]  # an entry with no token
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="not-a-repo", branch="x")
        )
    assert ei.value.to_detail()["code"] == "NOT_A_REPO"


def _asked(
    monkeypatch: pytest.MonkeyPatch, where: list[dict[str, Any]] | None = None
) -> list[tuple[str, str]]:
    """The remote answers every ask and records it: each repository with the token sent,
    and in `where` the remote and proxy identity it was asked at."""
    asked: list[tuple[str, str]] = []

    async def _remote(repo: str, branch: str, token: str, **at: Any) -> str:
        asked.append((repo, token))
        if where is not None:
            where.append(at)
        return "abc123def456" + "0" * 28

    monkeypatch.setattr(reg, "remote_has_branch", _remote)
    return asked


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_whose_stored_token_no_longer_opens_is_refused(
    plane, monkeypatch
) -> None:
    """Fails when a branch is registered from an entry whose sealed token the sealing root
    no longer opens (its row would hold no token), or the remote is asked first."""
    from server.settings import settings

    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", access_token="ghp_one")
    )
    asked = _asked(monkeypatch)
    monkeypatch.setattr(settings, "sealing_secret", "another-root-secret")
    monkeypatch.setattr(settings, "sealing_secret_previous", "")

    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )

    refused = ei.value.to_detail()
    assert refused["code"] == "CREDENTIAL_REFUSED"
    assert "ask the operator to set the previous root" in refused["message"]
    # The other way on names what `code.repo.add` does not inherit from the entry.
    assert "classification, join_policy and path filters" in refused["message"]
    assert "for a closed entry: approval, then code.repo.set_access" in refused["message"]
    assert asked == []
    assert [r["namespace"] for r in _registered(plane)] == ["code-widgets"]


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_whose_token_the_previous_secret_opens_is_sealed_under_the_root(
    plane, monkeypatch
) -> None:
    """Fails when, during a rotation of the sealing root, a branch is refused or its row's
    token does not open with the sealing root alone."""
    from server.settings import settings

    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", access_token="ghp_one")
    )
    asked = _asked(monkeypatch)
    monkeypatch.setattr(settings, "sealing_secret_previous", settings.sealing_secret)
    monkeypatch.setattr(settings, "sealing_secret", "another-root-secret")

    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )

    branch = _registered(plane)[-1]
    assert asked == [("acme/widgets", "ghp_one")] and branch["git_branch"] == "release/1.2"
    monkeypatch.setattr(settings, "sealing_secret_previous", "")
    assert reg.decrypt_token(branch["github_token_enc"]) == "ghp_one"


def _lagging(monkeypatch: pytest.MonkeyPatch) -> None:
    """This process's next registry read is skipped: its snapshot is the one before."""
    refresh, lagging = reg.refresh_db_repos, [True]

    async def _lags_once(**kw: Any) -> Any:
        return None if lagging and lagging.pop() else await refresh(**kw)

    monkeypatch.setattr(reg, "refresh_db_repos", _lags_once)


_GADGETS = "https://git.example.com/acme/gadgets.git"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repo", "remote"),
    [("acme/widgets", ""), ("acme/gadgets", _GADGETS)],
    ids=["the-same-repository", "another-repository"],
)
async def test_a_branch_is_added_from_its_entry_s_row_where_the_snapshot_lags(
    plane, monkeypatch, repo: str, remote: str
) -> None:
    """Fails when a branch takes its token from the entry's row and anything else from this
    process's snapshot. The name was removed and added again, restricted, by approval, over
    other paths and with a token, for the same repository or another, while the snapshot
    still holds the standard, open, tokenless entry: the branch of a private repository
    would be registered open to the org, or the row's token would go to the snapshot's
    remote."""
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    where: list[dict[str, Any]] = []
    asked = _asked(monkeypatch, where)
    added_again = {
        "repo": repo,
        "git_remote": remote,
        "classification": "restricted",
        "join_policy": "approval",
        "path_prefixes": ["lib/"],
    }
    _registered(plane)[-1].update(
        {**added_again, "github_token_enc": reg.encrypt_token("ghp_again")}
    )
    _lagging(monkeypatch)

    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )

    branch = _registered(plane)[-1]
    assert asked == [(repo, "ghp_again")]
    assert where == [
        {"git_remote": remote or reg.remote_for(repo), "proxy_identity": "", "by_path": False}
    ]
    assert (out.classification, out.join_policy) == ("restricted", "approval")
    assert {k: branch[k] for k in added_again} == {
        **added_again,
        "git_remote": remote or reg.remote_for(repo),
    }
    assert branch["git_branch"] == "release/1.2"
    assert reg.decrypt_token(branch["github_token_enc"]) == "ghp_again"


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_removed_since_the_snapshot_is_refused(
    plane, monkeypatch
) -> None:
    """Fails when a branch is asked for or registered from an entry whose row is no longer
    active while this process's snapshot still lists it: its row would hold no token."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", access_token="ghp_one")
    )
    asked = _asked(monkeypatch)
    _registered(plane)[-1].update({"active": False, "github_token_enc": ""})
    _lagging(monkeypatch)

    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )

    assert ei.value.to_detail()["code"] == "NOT_A_REPO"
    assert asked == [] and len(_registered(plane)) == 1


@pytest.mark.asyncio
async def test_a_branch_of_an_operator_entry_takes_the_configured_token(plane, monkeypatch) -> None:
    """Fails when a branch of an operator-configured entry is asked for or registered with
    anything but the configured token, or is refused over the token column of the entry's
    access row, which no fetch reads."""
    from server.settings import settings

    entry = {
        "namespace": "code-clickhouse",
        "repo": "ClickHouse/ClickHouse",
        "github_token": "ghp_configured",
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    reg.reset_for_tests()
    access = {
        "org": ORG,
        "namespace": "code-clickhouse",
        "repo": "ClickHouse/ClickHouse",
        "row_kind": "access",
        "github_token_enc": "gAAAA-opens-with-no-secret",
    }
    plane.ch.inserted.append(("loom.code_repos", [access]))
    asked = _asked(monkeypatch)

    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="release/1.2")
    )

    branch = _registered(plane)[-1]
    assert asked == [("ClickHouse/ClickHouse", "ghp_configured")]
    assert branch["git_branch"] == "release/1.2"
    assert reg.decrypt_token(branch["github_token_enc"]) == "ghp_configured"


@pytest.mark.asyncio
async def test_a_branch_of_an_operator_entry_takes_the_access_rule_its_row_holds_now(
    plane, monkeypatch
) -> None:
    """Fails when a branch of an operator-configured entry is registered under the access
    rule this process's snapshot holds: a maintainer set the entry to approval while the
    snapshot still holds it open, and the branch would be open to the org."""
    from server.settings import settings

    entry = {
        "namespace": "code-clickhouse",
        "repo": "ClickHouse/ClickHouse",
        "github_token": "ghp_configured",
        "public": True,
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    reg.reset_for_tests()
    await reg.refresh_db_repos(force=True)  # the snapshot from before the access change
    access = {
        "org": ORG,
        "namespace": "code-clickhouse",
        "repo": "ClickHouse/ClickHouse",
        "row_kind": "access",
        "classification": "standard",
        "join_policy": "approval",
        "active": True,
    }
    plane.ch.inserted.append(("loom.code_repos", [access]))
    asked = _asked(monkeypatch)
    _lagging(monkeypatch)

    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="release/1.2")
    )

    branch = _registered(plane)[-1]
    assert asked == [("ClickHouse/ClickHouse", "ghp_configured")]
    assert (out.join_policy, branch["join_policy"]) == ("approval", "approval")
    assert reg.decrypt_token(branch["github_token_enc"]) == "ghp_configured"


@pytest.mark.asyncio
async def test_an_add_branch_while_the_token_waits_for_the_sealing_root_writes_nothing(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process that read the entry before the key manager unwrapped the sealing root holds
    its token unopened: the branch's entry, which inherits the token, is refused (503)
    rather than written without it."""
    from server.core.secrets_at_rest import SealingUnavailable

    await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG, repo="acme/widgets", branch="main", join_policy="open", access_token="t"
        )
    )

    def waits(*_: Any, **__: Any) -> str:
        raise SealingUnavailable()

    monkeypatch.setattr(reg, "unseal", waits)
    with pytest.raises(SealingUnavailable):
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )
    (entry,) = repos.registry_repos()
    assert entry.github_token == "" and entry.github_token_unopened
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert [r["git_branch"] for r in rows] == ["main"]
    # Nor does any clone or fetch of it run without the token: the pass, the mirrors, a
    # history read and every caller of the mirror's clone and fetch leave it until the
    # registry is read again.
    from server.code.app.index import bootstrap, ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult

    result = CodeIngestResult()
    assert ingest_pass._without_unsandboxed([entry], result) == []
    assert result.note == f"code-widgets: {repos.TOKEN_UNOPENED}"
    assert bootstrap.network_refusal(entry) == repos.TOKEN_UNOPENED
    assert await bootstrap.clone_mirror(entry) == repos.TOKEN_UNOPENED
    assert await bootstrap.fetch_mirror(entry) == repos.TOKEN_UNOPENED


def _erasing(plane: Any, namespace: str) -> None:
    plane.erasing.append(
        {
            "erasure_id": "era-9",
            "scope_type": "namespace_list",
            "scope_value": json.dumps({"namespaces": [namespace], "external": False}),
        }
    )


def _written(plane: Any) -> bool:
    return any(t == "loom.code_repos" for t, _ in plane.ch.inserted) or bool(plane.grants)


@pytest.mark.asyncio
async def test_an_add_over_an_unfinished_erasure_is_refused_before_anything_is_written(
    plane,
) -> None:
    _erasing(plane, "code-widgets")
    with pytest.raises(ErasureRunningError, match="erasure era-9"):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
        )
    assert not _written(plane) and plane.states == []


@pytest.mark.asyncio
async def test_an_extra_branch_over_an_unfinished_erasure_is_skipped_with_the_erasure(
    plane,
) -> None:
    _erasing(plane, "code-widgets-dev")
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG, repo="acme/widgets", branch="main", join_policy="open", branches=["dev"]
        )
    )
    assert out.namespace == "code-widgets" and out.also == []
    assert [s["branch"] for s in out.skipped] == ["dev"]
    assert "being erased (erasure era-9)" in out.skipped[0]["reason"]
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert [r["git_branch"] for r in rows] == ["main"]


@pytest.mark.asyncio
async def test_an_add_branch_over_an_unfinished_erasure_is_refused(plane) -> None:
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    _erasing(plane, "code-widgets-dev")
    with pytest.raises(ErasureRunningError):
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="dev")
        )
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert [r["git_branch"] for r in rows] == ["main"]


def _link_rows(plane: Any) -> list[tuple[str, str, str, str]]:
    from server.tracker.app import binding

    keys = (binding.OVERRIDE_KEY, binding.BRANCH_OF_KEY)
    return [r for r in plane.states if r[2] in keys]


@pytest.fixture
def links(monkeypatch):
    from server.tracker.app import binding

    async def _no_refresh(**_: Any) -> None:
        return None

    monkeypatch.setattr(binding, "refresh_overrides", _no_refresh)
    binding.reset_overrides_for_tests()
    yield binding
    binding.reset_overrides_for_tests()


@pytest.mark.asyncio
async def test_a_branch_of_an_operator_repository_follows_the_operator_map(
    plane, links, monkeypatch
) -> None:
    """The operator's glob links only operator entries; a branch added through
    self-service is a registry entry that names its source, and reads the source's
    links when read, so a glob the operator removes stops linking it too."""
    from server.settings import settings

    monkeypatch.setattr(
        settings, "tracker_code_namespace_bindings_json", '{"code-clickhouse*": "tracker-ch"}'
    )
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )
    assert out.namespace == "code-clickhouse-26-8"
    rows = _link_rows(plane)
    assert rows == [(ORG, "code-clickhouse-26-8", links.BRANCH_OF_KEY, "code-clickhouse")]
    branch = "code-clickhouse-26-8"
    assert links.tracker_namespaces_for(ORG, branch) == []  # the glob alone does not reach it
    links.reset_overrides_for_tests(branches={(o, n): v for o, n, _k, v in rows})
    assert links.tracker_namespaces_for(ORG, branch) == ["tracker-ch"]
    assert links.tracker_namespaces_for("other-org", branch) == []
    monkeypatch.setattr(settings, "tracker_code_namespace_bindings_json", "")
    assert links.tracker_namespaces_for(ORG, branch) == []


@pytest.mark.asyncio
async def test_a_branch_copies_its_self_service_source_s_maintainer_link(plane, links) -> None:
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    plane.stored[(ORG, "code-widgets", links.OVERRIDE_KEY)] = "tracker-w,tracker-desk"
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    assert _link_rows(plane) == [
        (ORG, "code-widgets-release-1-2", links.OVERRIDE_KEY, "tracker-w,tracker-desk"),
    ]  # no `qa_branch_of`: a self-service root is never followed


@pytest.mark.asyncio
@pytest.mark.parametrize(("inherits", "column"), [(True, 1), (False, 0)])
async def test_a_branch_is_stored_taking_its_trunks_readers_unless_the_call_says_not(
    plane, inherits: bool, column: int
) -> None:
    """The source's own row is left undecided, which the refresher decides; a branch
    stores the call's answer from creation."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG,
            namespace="code-widgets",
            branch="release/1.2",
            inherits_trunk_access=inherits,
        )
    )
    source, branch = _registered(plane)
    assert (source["namespace"], source["inherits_trunk_access"]) == ("code-widgets", 2)
    assert (branch["namespace"], branch["inherits_trunk_access"]) == (
        "code-widgets-release-1-2",
        column,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("inherits", "column"), [(True, 2), (False, 0)])
async def test_a_branch_of_a_repository_with_no_trunk_is_stored_undecided_unless_the_call_says_not(
    plane, inherits: bool, column: int
) -> None:
    """With no trunk yet, true is set for no trunk: the branch is stored undecided, which
    the refresher decides by the rule against the trunk a writer adds later."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="develop", join_policy="open")
    )
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG,
            namespace="code-widgets-develop",
            branch="release/1.2",
            inherits_trunk_access=inherits,
        )
    )
    _, branch = _registered(plane)
    assert (branch["namespace"], branch["inherits_trunk_access"]) == (
        "code-widgets-release-1-2",
        column,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "column"), [("code-widgets-develop", 2), ("code-widgets", 1)])
async def test_a_branch_copied_from_one_registered_before_its_trunk_is_stored_undecided(
    plane, source: str, column: int
) -> None:
    """The trunk's readers never read a branch registered before that trunk, so true on a
    copy of it is undecided and the rule decides it against the trunk (no on a restricted
    repository); a copy of the trunk stores true."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="develop", join_policy="open")
    )
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets-develop", branch="main")
    )
    develop, trunk = _registered(plane)
    assert trunk["namespace"] == "code-widgets"
    develop["created_at"] = trunk["created_at"] - timedelta(minutes=1)
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace=source, branch="release/1.2")
    )
    *_, branch = _registered(plane)
    assert (branch["namespace"], branch["inherits_trunk_access"]) == (
        "code-widgets-release-1-2",
        column,
    )


_STANDARD_OPEN = {"join_policy": "open"}
_STANDARD_APPROVAL = {"join_policy": "approval"}
_RESTRICTED = {"classification": "restricted"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trunk", "source", "asked", "column"),
    [
        (_STANDARD_OPEN, _STANDARD_OPEN, True, 1),
        (_RESTRICTED, _RESTRICTED, True, 1),
        (_RESTRICTED, _STANDARD_OPEN, True, 2),
        (_STANDARD_OPEN, _RESTRICTED, True, 2),
        (_STANDARD_OPEN, _STANDARD_APPROVAL, True, 2),
        (_RESTRICTED, _STANDARD_OPEN, False, 0),
    ],
    ids=[
        "standard-as-its-trunk",
        "restricted-as-its-trunk",
        "standard-under-a-restricted-trunk",
        "restricted-under-a-standard-trunk",
        "under-a-stricter-join-rule",
        "set-apart-and-not-asked",
    ],
)
async def test_a_branch_added_from_one_set_apart_from_its_trunk_is_stored_undecided(
    plane, trunk: dict[str, str], source: dict[str, str], asked: bool, column: int
) -> None:
    """Fails when a branch added from an entry that keeps its own readers, classified
    otherwise than its trunk or under a stricter join rule, is stored taking the trunk's
    readers: once a change of its own access ends the difference, which asks for no
    preview, it would take the readers of a restricted trunk. The entry's own value is
    yes, so its access alone decides. A copy of an entry that stands as its trunk does
    stores true. A copy of one set apart is stored undecided, which the refresher decides
    by the rule, and false where the call says so."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", **trunk)
    )
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="develop", **source)
    )
    _registered(plane)[-1]["inherits_trunk_access"] = 1
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG,
            namespace="code-widgets-develop",
            branch="release/1.2",
            inherits_trunk_access=asked,
        )
    )
    *_, added_from, branch = _registered(plane)
    assert (branch["namespace"], branch["inherits_trunk_access"]) == (
        "code-widgets-release-1-2",
        column,
    )
    # The branch takes the access of the entry it is added from.
    assert (branch["classification"], branch["join_policy"]) == (
        added_from["classification"],
        added_from["join_policy"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("access", [_STANDARD_OPEN, _RESTRICTED], ids=["standard", "restricted"])
@pytest.mark.parametrize(
    ("held", "column"), [(0, 2), (2, 2), (1, 1)], ids=["off", "undecided", "yes"]
)
async def test_a_branch_added_from_one_that_keeps_its_own_readers_by_its_value_is_stored_undecided(
    plane, access: dict[str, str], held: int, column: int
) -> None:
    """Fails when a branch added from an entry whose own value is off or undecided is
    stored taking the trunk's readers, who do not read that entry. The entry stands with
    its trunk's access, so its value alone keeps it apart. A copy of it is stored
    undecided, which the refresher decides by the rule. A copy of an entry whose value is
    yes stores true."""
    for branch in ("main", "develop"):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch=branch, **access)
        )
    _registered(plane)[-1]["inherits_trunk_access"] = held
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG,
            namespace="code-widgets-develop",
            branch="release/1.2",
            inherits_trunk_access=True,
        )
    )
    trunk, added_from, added = _registered(plane)
    assert (added_from["namespace"], added_from["inherits_trunk_access"]) == (
        "code-widgets-develop",
        held,
    )
    assert (added["namespace"], added["inherits_trunk_access"]) == (
        "code-widgets-release-1-2",
        column,
    )
    # The entry it is added from, and so the branch, stands with the trunk's access.
    for row in (added_from, added):
        assert (row["classification"], row["join_policy"]) == (
            trunk["classification"],
            trunk["join_policy"],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "access",
    [{"public": True}, {"classification": "restricted"}],
    ids=["standard", "restricted"],
)
@pytest.mark.parametrize(
    ("key", "column"),
    [({}, 2), ({"inherits_trunk_access": True}, 1)],
    ids=["sets-none", "sets-true"],
)
async def test_a_branch_added_from_an_operator_branch_that_sets_no_value_is_stored_undecided(
    plane,
    monkeypatch: pytest.MonkeyPatch,
    access: dict[str, Any],
    key: dict[str, bool],
    column: int,
) -> None:
    """Fails when a branch added from an operator's branch entry that sets no
    `inherits_trunk_access` is stored taking the trunk's readers: that entry has no
    decided value, so its copy is stored undecided. A copy of an operator's branch entry
    that sets true, with its trunk's access, stores true."""
    from server.settings import settings

    entries = [
        {"namespace": "code-widgets", "repo": "acme/widgets", "git_branch": "main", **access},
        {
            "namespace": "code-widgets-develop",
            "repo": "acme/widgets",
            "git_branch": "develop",
            **access,
            **key,
        },
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    reg.reset_for_tests()
    plane.ch.heads.update({"code-widgets": "a" * 40, "code-widgets-develop": "b" * 40})

    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG,
            namespace="code-widgets-develop",
            branch="release/1.2",
            inherits_trunk_access=True,
        )
    )

    (added,) = _registered(plane)
    assert (added["namespace"], added["inherits_trunk_access"]) == (
        "code-widgets-release-1-2",
        column,
    )
    assert out.classification == access.get("classification", "standard")


@pytest.mark.asyncio
@pytest.mark.parametrize("held", [0, 2], ids=["off", "undecided"])
async def test_a_branch_added_from_the_trunk_is_stored_true_whatever_the_trunk_s_own_row_holds(
    plane, held: int
) -> None:
    """A trunk takes no readers but its own, so the value its row holds decides nothing: a
    branch added from it with true stores true."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    _registered(plane)[-1]["inherits_trunk_access"] = held
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG, namespace="code-widgets", branch="release/1.2", inherits_trunk_access=True
        )
    )
    trunk, added = _registered(plane)
    assert (trunk["namespace"], trunk["inherits_trunk_access"]) == ("code-widgets", held)
    assert (added["namespace"], added["inherits_trunk_access"]) == ("code-widgets-release-1-2", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "access",
    [{"public": True}, {"classification": "restricted"}],
    ids=["standard", "restricted"],
)
async def test_a_branch_added_from_a_second_entry_on_a_trunk_name_is_stored_undecided(
    plane, monkeypatch: pytest.MonkeyPatch, access: dict[str, Any]
) -> None:
    """Fails when a branch added from an entry on `main` beside the repository's trunk,
    the operator's entry on `master`, is stored taking the trunk's readers. An entry on
    `master` or `main` that is not the trunk is no branch of it: it keeps its own readers
    whatever value it stores, here the yes its own add from the trunk gave it, and stands
    with the trunk's access. So its copy is stored undecided, which the refresher decides
    by the rule."""
    from server.settings import settings

    trunk = {"namespace": "code-ch-widgets", "repo": "acme/widgets", "git_branch": "master"}
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([{**trunk, **access}]))
    reg.reset_for_tests()
    plane.ch.heads.update({"code-ch-widgets": "a" * 40})
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-ch-widgets", branch="main")
    )
    (second,) = _registered(plane)
    assert (second["namespace"], second["inherits_trunk_access"]) == ("code-widgets", 1)

    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG, namespace="code-widgets", branch="release/1.2", inherits_trunk_access=True
        )
    )

    *_, added = _registered(plane)
    assert (added["namespace"], added["inherits_trunk_access"]) == ("code-widgets-release-1-2", 2)
    assert out.classification == access.get("classification", "standard")


@pytest.mark.asyncio
async def test_a_branch_added_while_its_trunk_is_removed_is_stored_undecided(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch added from a branch that takes its trunk's readers is stored
    yes although the trunk, which this process still lists, has no rows left to compare
    the branch's access with."""
    for branch in ("main", "develop"):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch=branch, join_policy="open")
        )
    _registered(plane)[-1]["inherits_trunk_access"] = 1
    asked_of: list[str] = []

    async def _removed(_ch: Any, trunk: Any) -> None:
        asked_of.append(trunk.namespace)

    monkeypatch.setattr(admin, "_trunk_standing", _removed)
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG,
            namespace="code-widgets-develop",
            branch="release/1.2",
            inherits_trunk_access=True,
        )
    )
    *_, added = _registered(plane)
    # The add reads what the branch takes before the remote is asked and under the claim.
    assert asked_of == ["code-widgets", "code-widgets"]
    assert (added["namespace"], added["inherits_trunk_access"]) == ("code-widgets-release-1-2", 2)


@pytest.mark.parametrize(
    ("key", "row", "held"),
    [
        (True, {"inherits_trunk_access": 0}, 0),
        (False, {"inherits_trunk_access": 1}, 1),
        (True, {"inherits_trunk_access": 2}, 1),
        (None, {"inherits_trunk_access": 2}, 2),
        (True, None, 1),
        (None, None, 2),
    ],
    ids=[
        "its-row-decided-off-over-a-key-of-true",
        "its-row-decided-yes-over-a-key-of-false",
        "its-row-undecided-under-a-key-of-true",
        "its-row-undecided-and-no-key",
        "no-row-under-a-key-of-true",
        "no-row-and-no-key",
    ],
)
def test_an_entry_s_value_is_its_row_s_where_decided_else_its_operator_key(
    key: bool | None, row: dict[str, int] | None, held: int
) -> None:
    """Fails when an operator entry under an access row that decided its value is read
    by the entry's key, or a row that decided nothing hides the key."""
    cfg = SimpleNamespace(inherits_trunk_access=key)
    assert admin._held_inheritance(cfg, row) == held


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trunk", "column"),
    [(_STANDARD_OPEN, 2), (_RESTRICTED, 1)],
    ids=["given-another-access", "given-that-access"],
)
async def test_a_branch_whose_name_is_taken_back_restricted_keeps_true_only_for_that_access(
    plane, monkeypatch: pytest.MonkeyPatch, trunk: dict[str, str], column: int
) -> None:
    """Fails when a branch given true for the access of the entry it is added from keeps
    it under a name taken back restricted: the add registers the restriction the name
    held, which sets the branch apart from its standard trunk, so the rule decides. Also
    fails when a branch added from a restricted trunk, which is given the access the name
    held, loses the true decided for it."""
    rows = _directory(monkeypatch)
    written_again = AsyncMock()
    monkeypatch.setattr("server.code.app.index.registry.register_taken_back", written_again)
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", **trunk)
    )
    rows["code-widgets-release-1-2"] = {
        "active": False,
        "classification": "restricted",
        "join_policy": "approval",
    }
    out = await admin.handle_code_repo_add_branch(_release())
    branch = _registered(plane)[-1]
    assert (out.classification, out.join_policy) == ("restricted", "approval")
    assert (branch["classification"], branch["inherits_trunk_access"]) == ("restricted", column)
    written_again.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_branch_of_a_self_service_source_ignores_an_operator_entry_of_its_name(
    plane, links, monkeypatch
) -> None:
    """The operator may later configure the self-service source's name; its branch, whose
    admin never needed the operator entry's admin, must not start reading the map."""
    from server.settings import settings

    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    assert _link_rows(plane) == []
    monkeypatch.setattr(
        settings, "tracker_code_namespace_bindings_json", '{"code-widgets*": "tracker-w"}'
    )
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps([{"org": ORG, "namespace": "code-widgets", "repo": "acme/widgets"}]),
    )
    # The entry is skipped: the member's namespace stays theirs and reads no map.
    assert links.tracker_namespaces_for(ORG, "code-widgets") == []
    assert links.tracker_namespaces_for(ORG, "code-widgets-release-1-2") == []


@pytest.mark.asyncio
async def test_a_branch_of_a_cleared_operator_source_copies_no_qa_binding(plane, links) -> None:
    plane.stored[(ORG, "code-clickhouse", links.OVERRIDE_KEY)] = ""
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )
    assert [r[2] for r in _link_rows(plane)] == [links.BRANCH_OF_KEY]
    # the branch reads the source, whose cleared row closes the glob for both
    links.reset_overrides_for_tests(
        {(ORG, "code-clickhouse"): ""}, branches={(ORG, "code-clickhouse-26-8"): "code-clickhouse"}
    )
    assert links.tracker_namespaces_for(ORG, "code-clickhouse-26-8") == []


@pytest.mark.asyncio
async def test_a_failed_link_write_leaves_the_branch_registered(plane, links, monkeypatch) -> None:
    import server.code.store.index as code_repo_mod

    # a branch of the operator root with links of its own, then a branch of that branch
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )
    plane.stored[(ORG, "code-clickhouse-26-8", links.OVERRIDE_KEY)] = "tracker-w"
    real = code_repo_mod.CodeRepo.set_state

    async def _boom(self, org, ns, key, value, detail=""):
        if key == links.OVERRIDE_KEY:
            raise RuntimeError("down")
        return await real(self, org, ns, key, value, detail)

    monkeypatch.setattr(code_repo_mod.CodeRepo, "set_state", _boom)
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse-26-8", branch="26.9")
    )
    assert out.namespace == "code-clickhouse-26-9"
    # the copy failed, so no qa_branch_of after it: the branch does not follow the root
    assert [r for r in _link_rows(plane) if r[1] == "code-clickhouse-26-9"] == []


@pytest.mark.asyncio
async def test_a_failed_source_read_leaves_the_branch_off_the_operator_root(
    plane, links, monkeypatch
) -> None:
    """B1 is a branch of an operator repository; reading B1's own row fails while B2 is
    added from it. qa_branch_of is written last, so B2 does not follow the root."""
    import server.code.store.index as code_repo_mod
    from server.settings import settings

    monkeypatch.setattr(
        settings, "tracker_code_namespace_bindings_json", '{"code-clickhouse*": "tracker-ch"}'
    )
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )

    real = code_repo_mod.CodeRepo.get_state_or_none

    async def _boom(self, org: str, ns: str, key: str) -> str | None:
        if ns == "code-clickhouse-26-8" and key == links.OVERRIDE_KEY:
            raise RuntimeError("down")  # B1's own row, read for B2
        return await real(self, org, ns, key)

    monkeypatch.setattr(code_repo_mod.CodeRepo, "get_state_or_none", _boom)
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse-26-8", branch="26.9")
    )
    rows = _link_rows(plane)
    assert [r for r in rows if r[1] == "code-clickhouse-26-9"] == []
    links.reset_overrides_for_tests(branches={(o, n): v for o, n, k, v in rows})
    assert links.tracker_namespaces_for(ORG, "code-clickhouse-26-9") == []


@pytest.mark.asyncio
async def test_a_cleared_self_service_source_copies_its_empty_row(plane, links) -> None:
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    plane.stored[(ORG, "code-widgets", links.OVERRIDE_KEY)] = ""
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    assert _link_rows(plane) == [
        (ORG, "code-widgets-release-1-2", links.OVERRIDE_KEY, ""),
    ]  # no `qa_branch_of`: a self-service root is never followed


@pytest.mark.asyncio
async def test_a_branch_of_an_unlinked_repository_copies_no_qa_binding(
    plane, links, monkeypatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "tracker_code_namespace_bindings_json", "")
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )
    assert [r[2] for r in _link_rows(plane)] == [links.BRANCH_OF_KEY]
    links.reset_overrides_for_tests(branches={(ORG, "code-clickhouse-26-8"): "code-clickhouse"})
    assert links.tracker_namespaces_for(ORG, "code-clickhouse-26-8") == []


@pytest.mark.asyncio
async def test_a_clear_on_the_operator_source_reaches_its_branch(plane, links) -> None:
    """An operator source's own link is followed, never copied: a copy would win over
    following, and a later clear on the source would not reach the branch."""
    plane.stored[(ORG, "code-clickhouse", links.OVERRIDE_KEY)] = "tracker-x"
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )
    branch = "code-clickhouse-26-8"
    assert [r[2] for r in _link_rows(plane)] == [links.BRANCH_OF_KEY]
    rows = {(ORG, branch): "code-clickhouse"}
    links.reset_overrides_for_tests({(ORG, "code-clickhouse"): "tracker-x"}, branches=rows)
    assert links.tracker_namespaces_for(ORG, branch) == ["tracker-x"]
    links.reset_overrides_for_tests({(ORG, "code-clickhouse"): ""}, branches=rows)
    assert links.tracker_namespaces_for(ORG, branch) == []


@pytest.mark.asyncio
async def test_a_branch_of_a_branch_names_the_root_repository(plane, links) -> None:
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse-26-8", branch="26.9")
    )
    assert [r for r in _link_rows(plane) if r[2] == links.BRANCH_OF_KEY] == [
        (ORG, "code-clickhouse-26-8", links.BRANCH_OF_KEY, "code-clickhouse"),
        (ORG, "code-clickhouse-26-9", links.BRANCH_OF_KEY, "code-clickhouse"),
    ]


@pytest.mark.asyncio
async def test_a_branch_of_a_cleared_branch_stays_cleared(plane, links, monkeypatch) -> None:
    """B1 follows the operator root; its maintainer clears it; B2 added from B1 keeps
    B1's cleared row instead of following the root again."""
    from server.settings import settings

    monkeypatch.setattr(
        settings, "tracker_code_namespace_bindings_json", '{"code-clickhouse*": "tracker-ch"}'
    )
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )
    plane.stored[(ORG, "code-clickhouse-26-8", links.OVERRIDE_KEY)] = ""
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse-26-8", branch="26.9")
    )
    b2 = [r for r in _link_rows(plane) if r[1] == "code-clickhouse-26-9"]
    assert b2 == [
        (ORG, "code-clickhouse-26-9", links.OVERRIDE_KEY, ""),
        (ORG, "code-clickhouse-26-9", links.BRANCH_OF_KEY, "code-clickhouse"),
    ]
    links.reset_overrides_for_tests(
        {(ORG, "code-clickhouse-26-9"): ""},
        branches={(ORG, "code-clickhouse-26-9"): "code-clickhouse"},
    )
    assert links.tracker_namespaces_for(ORG, "code-clickhouse-26-9") == []


@pytest.mark.asyncio
async def test_an_operator_source_s_own_branch_row_does_not_pick_the_root(plane, links) -> None:
    plane.stored[(ORG, "code-clickhouse", links.BRANCH_OF_KEY)] = "code-elsewhere"
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )
    assert _link_rows(plane) == [
        (ORG, "code-clickhouse-26-8", links.BRANCH_OF_KEY, "code-clickhouse")
    ]


def _last_rows(plane: Any, namespace: str) -> tuple[dict[Any, str], dict[Any, str]]:
    """The snapshot the store would hold for `namespace`: the last row per key."""
    from server.tracker.app import binding

    over: dict[Any, str] = {}
    branches: dict[Any, str] = {}
    for org, ns, key, value in plane.states:
        if ns != namespace:
            continue
        if key == binding.OVERRIDE_KEY:
            over[(org, ns)] = value
        elif key == binding.BRANCH_OF_KEY:
            branches[(org, ns)] = value
    return over, branches


@pytest.mark.asyncio
async def test_a_branch_re_added_under_a_removed_name_drops_the_old_rows(
    plane, links, monkeypatch
) -> None:
    """A removal on an earlier build writes no clear, and the purge is detached: the old
    namespace's rows are still there when the same name is registered again."""
    from server.settings import settings

    monkeypatch.setattr(
        settings, "tracker_code_namespace_bindings_json", '{"code-clickhouse*": "tracker-ch"}'
    )
    branch = "code-clickhouse-26-8"
    plane.stored[(ORG, branch, links.BRANCH_OF_KEY)] = "code-old"
    plane.stored[(ORG, branch, links.OVERRIDE_KEY)] = "tracker-old"
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
    )
    over, branches = _last_rows(plane, branch)
    assert over == {(ORG, branch): ""} and branches == {(ORG, branch): "code-clickhouse"}
    links.reset_overrides_for_tests(
        {(ORG, branch): "tracker-old"} | over, branches={(ORG, branch): "code-old"} | branches
    )
    assert links.tracker_namespaces_for(ORG, branch) == []  # never the old link


@pytest.mark.asyncio
async def test_a_repository_re_added_under_a_removed_name_drops_the_old_rows(plane, links) -> None:
    plane.stored[(ORG, "code-widgets", links.BRANCH_OF_KEY)] = "code-clickhouse"
    plane.stored[(ORG, "code-widgets", links.OVERRIDE_KEY)] = "tracker-old"
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    over, branches = _last_rows(plane, "code-widgets")
    assert over == {(ORG, "code-widgets"): ""} and branches == {(ORG, "code-widgets"): ""}


@pytest.mark.asyncio
async def test_a_fresh_name_writes_no_clear(plane, links) -> None:
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    assert _link_rows(plane) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["", None])
async def test_a_re_add_after_a_removal_on_another_replica_drops_the_stale_snapshot_rows(
    plane, stored
) -> None:
    """Another replica removed the name: its rows are emptied ("") or already purged
    (None) in the store, but this replica's snapshot still holds the old link and the
    operator root. Registering the name drops both from the snapshot."""
    from server.tracker.app import binding

    binding.reset_overrides_for_tests(
        {(ORG, "code-widgets"): "tracker-old"},
        branches={(ORG, "code-widgets"): "code-clickhouse"},
    )
    if stored is not None:
        plane.stored[(ORG, "code-widgets", binding.BRANCH_OF_KEY)] = stored
        plane.stored[(ORG, "code-widgets", binding.OVERRIDE_KEY)] = stored
    try:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
        )
        assert _link_rows(plane) == []  # nothing holds a value, so nothing is written
        assert binding.override_for(ORG, "code-widgets") is None
        assert (ORG, "code-widgets") not in binding._BRANCH_OF
    finally:
        binding.reset_overrides_for_tests()


@pytest.mark.asyncio
async def test_the_link_reads_around_a_registration_read_their_own_writes(
    plane, links, monkeypatch
) -> None:
    """A link the source's maintainer cleared a moment ago must not come back from a
    lagging ClickHouse replica: the stale-row check and the copy read with sequential
    consistency."""
    import server.code.store.index as code_repo_mod
    from server.core import ch as ch_mod

    seen: list[tuple[str, bool]] = []
    repo_cls = code_repo_mod.CodeRepo
    real_get, real_or_none = repo_cls.get_state, repo_cls.get_state_or_none

    async def _get(self: Any, org: str, ns: str, key: str) -> str:
        seen.append((key, ch_mod.sequential_reads_active()))
        return await real_get(self, org, ns, key)

    async def _or_none(self: Any, org: str, ns: str, key: str) -> str | None:
        seen.append((key, ch_mod.sequential_reads_active()))
        return await real_or_none(self, org, ns, key)

    monkeypatch.setattr(repo_cls, "get_state", _get)
    monkeypatch.setattr(repo_cls, "get_state_or_none", _or_none)
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    link_reads = [on for key, on in seen if key in (links.OVERRIDE_KEY, links.BRANCH_OF_KEY)]
    assert link_reads and all(link_reads)


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_restricted_by_its_directory_row_is_restricted(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry's own classification says standard and it is public, but its
    directory row restricts it: the new branch is restricted and not open. Fails also
    when the branch, restricted by the snapshot while its trunk's two rows stand
    standard, is stored taking the trunk's readers."""
    from server.auth.directory import ClassificationUnavailable
    from server.core.errors import BackendUnavailableError
    from server.identity.app import namespace_classification as nc

    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    directory = {"state": "restricted"}

    async def is_restricted(org: str, namespace: str) -> bool:
        if directory["state"] == "unreadable":
            raise ClassificationUnavailable(org)
        return directory["state"] == "restricted" and namespace == "code-widgets"

    monkeypatch.setattr(nc, "is_restricted", is_restricted)
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    assert out.join_policy == "approval"
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert rows[-1]["classification"] == "restricted"
    assert rows[-1]["join_policy"] == "approval"
    # The snapshot restricts the branch while the trunk's two rows stand standard.
    assert rows[-1]["inherits_trunk_access"] == 2
    # restricted by a row newer than this process's snapshot
    directory["state"] = "stale"

    async def fresh_row(_ch: Any, org: str, namespace: str) -> dict[str, Any]:
        return {"org": org, "namespace": namespace, "classification": "restricted"}

    monkeypatch.setattr(admin, "_directory_row", fresh_row)
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.4")
    )
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert out.join_policy == "approval" and rows[-1]["classification"] == "restricted"
    directory["state"] = "unreadable"

    async def no_remote_call(*_a: Any, **_k: Any) -> str:
        raise AssertionError("an unreadable classification refuses before the remote")

    monkeypatch.setattr(reg, "remote_has_branch", no_remote_call)
    with pytest.raises(BackendUnavailableError):
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.3")
        )
    # an unreadable directory row refuses the same way
    directory["state"] = "stale"

    async def unreadable_row(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise BackendUnavailableError("directory down")

    monkeypatch.setattr(admin, "_directory_row", unreadable_row)
    registered = len(plane.ch.inserted)
    with pytest.raises(BackendUnavailableError):
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.5")
        )
    assert len(plane.ch.inserted) == registered  # nothing registered


@pytest.mark.asyncio
async def test_a_branch_of_a_closed_entry_is_closed(plane, monkeypatch: pytest.MonkeyPatch) -> None:
    """A maintainer closed the repository with `code.repo.set_access`: its new
    branch takes no join requests either."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )

    async def closed_row(_ch: Any, org: str, namespace: str) -> dict[str, Any]:
        return {"org": org, "namespace": namespace, "join_policy": "closed"}

    monkeypatch.setattr(admin, "_directory_row", closed_row)
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    assert out.join_policy == "closed"
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert rows[-1]["join_policy"] == "closed"


# --- the entry changes while a branch add waits on its remote ------------------------------


def _directory(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """The directory rows the repository handlers read, by namespace: none until a test
    stores one."""
    rows: dict[str, dict[str, Any]] = {}

    async def _row(_ch: Any, org: str, namespace: str) -> dict[str, Any] | None:
        return rows.get(namespace)

    monkeypatch.setattr(admin, "_directory_row", _row)
    return rows


def _while_the_remote_is_asked(
    monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]
) -> list[tuple[str, str]]:
    """The remote answers once `change` ran: a write to the entry lands while the branch
    add waits on its remote. Returns each (repository, token) the remote was asked with."""
    asked: list[tuple[str, str]] = []

    async def _remote(repo: str, branch: str, token: str, **_: Any) -> str:
        asked.append((repo, token))
        change()
        return "abc123def456" + "0" * 28

    monkeypatch.setattr(reg, "remote_has_branch", _remote)
    return asked


def _release(namespace: str = "code-widgets") -> CodeRepoAddBranchInput:
    return CodeRepoAddBranchInput(org=ORG, namespace=namespace, branch="release/1.2")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stores",
    [("registry",), ("directory",), ("registry", "directory")],
    ids=["its-registry-row", "its-directory-row", "both-rows"],
)
async def test_a_branch_of_an_entry_restricted_while_its_remote_is_asked_is_restricted(
    plane, monkeypatch: pytest.MonkeyPatch, stores: tuple[str, ...]
) -> None:
    """Fails when a branch is registered with the access its entry held before the remote
    was asked. The entry is restricted, by approval, while the remote answers: the branch
    of a private repository would be standard and open to the org."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    directory = _directory(monkeypatch)
    access = {"classification": "restricted", "join_policy": "approval"}

    def restrict() -> None:
        if "registry" in stores:
            _registered(plane)[0].update(access)
        if "directory" in stores:
            directory["code-widgets"] = {
                "org": ORG,
                "namespace": "code-widgets",
                "kind": "code",
                **access,
            }

    asked = _while_the_remote_is_asked(monkeypatch, restrict)

    out = await admin.handle_code_repo_add_branch(_release())

    branch = _registered(plane)[-1]
    assert asked == [("acme/widgets", "")] and branch["git_branch"] == "release/1.2"
    assert (out.classification, out.join_policy) == ("restricted", "approval")
    assert (branch["classification"], branch["join_policy"]) == ("restricted", "approval")


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_closed_while_its_remote_is_asked_is_closed(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the branch of an entry closed while the remote answers takes a join
    request, or is open to the org."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    directory = _directory(monkeypatch)

    def close() -> None:
        _registered(plane)[0].update({"join_policy": "closed"})
        directory["code-widgets"] = {
            "org": ORG,
            "namespace": "code-widgets",
            "kind": "code",
            "classification": "standard",
            "join_policy": "closed",
        }

    _while_the_remote_is_asked(monkeypatch, close)

    out = await admin.handle_code_repo_add_branch(_release())

    branch = _registered(plane)[-1]
    assert branch["git_branch"] == "release/1.2"
    assert (out.join_policy, branch["join_policy"]) == ("closed", "closed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"github_token_enc": "ghp_two"},
        {"repo": "acme/gadgets", "git_remote": _GADGETS},
        {"git_proxy_identity": "acme.widgets-indexer"},
        {"indexer": "external"},
        {"name_stem": "widgets"},
    ],
    ids=["its-token", "its-remote", "its-git-proxy-identity", "its-indexer", "its-name-stem"],
)
async def test_a_branch_is_not_registered_where_what_its_remote_was_asked_with_changed(
    plane, monkeypatch: pytest.MonkeyPatch, change: dict[str, str]
) -> None:
    """Fails when a branch is registered although its entry's token, remote or git proxy
    identity changed while the remote answered, the entry became another instance's to
    index, or the stem its branches are named with changed: the answer was for another
    remote or credential, and the branch's row would store the one the entry holds no
    more, one no remote was asked with, or a namespace named by another stem. The call
    answers GRANT_BUSY, to be sent again, and holds no claim after it."""
    from server.auth import grant_claims
    from tests.unit.claims_fake import MemoryClaims

    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", access_token="ghp_one")
    )

    def write() -> None:
        row = dict(change)
        if "github_token_enc" in row:
            row["github_token_enc"] = reg.encrypt_token(row["github_token_enc"])
        _registered(plane)[0].update(row)

    asked = _while_the_remote_is_asked(monkeypatch, write)

    with pytest.raises(GrantBusyError) as ei:
        await admin.handle_code_repo_add_branch(_release())

    assert ei.value.to_detail()["code"] == "GRANT_BUSY"
    assert asked == [("acme/widgets", "ghp_one")]
    assert [r["namespace"] for r in _registered(plane)] == ["code-widgets"]
    assert not claims.held


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_removed_while_its_remote_is_asked_is_not_registered(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch of an entry removed while the remote answers is registered: an
    index of a repository its maintainer has just retired. The refusal holds no claim
    after it."""
    from server.auth import grant_claims
    from tests.unit.claims_fake import MemoryClaims

    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", access_token="ghp_one")
    )

    def remove() -> None:
        _registered(plane)[0].update({"active": False, "github_token_enc": ""})

    asked = _while_the_remote_is_asked(monkeypatch, remove)

    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(_release())

    assert ei.value.to_detail()["code"] == "NOT_A_REPO"
    assert asked == [("acme/widgets", "ghp_one")]
    assert [r["namespace"] for r in _registered(plane)] == ["code-widgets"]
    assert not claims.held


@pytest.mark.asyncio
async def test_a_branch_of_an_operator_entry_retired_while_its_remote_is_asked_is_not_registered(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch of an operator-configured entry a maintainer retired while the
    remote answers is registered."""
    retired = {
        "org": ORG,
        "namespace": "code-clickhouse",
        "repo": "ClickHouse/ClickHouse",
        "row_kind": "page",
        "active": False,
    }
    asked = _while_the_remote_is_asked(
        monkeypatch, lambda: plane.ch.inserted.append(("loom.code_repos", [retired]))
    )

    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(_release("code-clickhouse"))

    assert ei.value.to_detail()["code"] == "NOT_A_REPO"
    assert len(asked) == 1 and _registered(plane) == [retired]


@pytest.mark.asyncio
async def test_a_branch_takes_the_path_rules_its_entry_holds_once_its_remote_answered(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch indexes the paths its entry held before the remote was asked:
    the two would index other paths."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG,
            repo="acme/widgets",
            branch="main",
            path_prefixes=["src/"],
            exclude=["src/x/**"],
        )
    )
    rules = {"path_prefixes": ["lib/"], "exclude": ["lib/gen/**"], "exclude_generated": False}
    _while_the_remote_is_asked(monkeypatch, lambda: _registered(plane)[0].update(rules))

    await admin.handle_code_repo_add_branch(_release())

    branch = _registered(plane)[-1]
    assert branch["git_branch"] == "release/1.2"
    assert {field: branch[field] for field in rules} == rules


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_nothing_changed_takes_what_the_entry_holds(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch of an entry no writer touched is refused, or is registered with
    anything but the entry's remote, access, token, path rules and name."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG,
            repo="acme/widgets",
            branch="main",
            name="gears",
            join_policy="approval",
            access_token="ghp_one",
            path_prefixes=["src/"],
            exclude=["src/x/**"],
        )
    )
    asked = _while_the_remote_is_asked(monkeypatch, lambda: None)

    out = await admin.handle_code_repo_add_branch(_release("code-gears"))

    entry, branch = _registered(plane)
    assert asked == [("acme/widgets", "ghp_one")]
    assert (out.namespace, out.classification, out.join_policy) == (
        "code-gears-release-1-2",
        "standard",
        "approval",
    )
    inherited = (
        "repo",
        "git_remote",
        "classification",
        "join_policy",
        "path_prefixes",
        "exclude",
        "exclude_generated",
        "scip_producer",
        "git_proxy_identity",
        "name_stem",
    )
    assert {field: branch[field] for field in inherited} == {f: entry[f] for f in inherited}
    assert reg.decrypt_token(branch["github_token_enc"]) == "ghp_one"
    assert (branch["namespace"], branch["git_branch"], branch["base_namespace"]) == (
        "code-gears-release-1-2",
        "release/1.2",
        "code-gears",
    )


@pytest.mark.asyncio
async def test_a_branch_add_reads_its_entry_s_directory_row_in_order(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the directory row that decides a branch's classification and join rule is
    read without sequential consistency, or with the condition cache on: a lagging or a
    short answer would register the branch wider than its entry."""
    import server.core.ch as ch_mod

    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    sent: list[dict[str, Any]] = []
    answer = plane.ch.query_one

    async def _recorded(sql: str, params: dict[str, Any] | None = None) -> Any:
        row_read = sql.lstrip().startswith("SELECT * FROM loom.namespaces")
        if row_read and (params or {}).get("ns") == "code-widgets":
            sent.append(ch_mod.query_settings())
        return await answer(sql, params)

    monkeypatch.setattr(plane.ch, "query_one", _recorded)

    await admin.handle_code_repo_add_branch(_release())

    assert sent, "the entry's directory row was not read"
    for settings_sent in sent:
        assert settings_sent.get("select_sequential_consistency") == 1
        assert settings_sent.get("use_query_condition_cache") == 0


@pytest.mark.asyncio
async def test_a_branch_add_reads_its_trunk_s_rows_in_order(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the trunk's directory row or registry row, by which an add from another
    branch that takes the trunk's readers decides whether the new branch is set apart
    from its trunk, is not read, or is read without sequential consistency or with the
    condition cache on: a lagging or a short answer would store true for a branch whose
    trunk was restricted since."""
    import server.core.ch as ch_mod

    for branch in ("main", "develop"):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch=branch)
        )
    _registered(plane)[-1]["inherits_trunk_access"] = 1  # develop takes the trunk's readers
    sent: dict[str, list[dict[str, Any]]] = {"loom.namespaces": [], "loom.code_repos": []}
    answer = plane.ch.query_one

    async def _recorded(sql: str, params: dict[str, Any] | None = None) -> Any:
        if (params or {}).get("ns") == "code-widgets":
            for table, settings_sent in sent.items():
                if sql.lstrip().startswith(f"SELECT * FROM {table}"):
                    settings_sent.append(ch_mod.query_settings())
        return await answer(sql, params)

    monkeypatch.setattr(plane.ch, "query_one", _recorded)

    await admin.handle_code_repo_add_branch(_release("code-widgets-develop"))

    for table, settings_sent in sent.items():
        assert settings_sent, f"the trunk's {table} row was not read"
        for one in settings_sent:
            assert one.get("select_sequential_consistency") == 1
            assert one.get("use_query_condition_cache") == 0


@pytest.mark.asyncio
async def test_a_branch_of_an_operator_entry_takes_the_access_row_written_while_its_remote_is_asked(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch of an operator-configured entry is registered under the access
    the entry held before the remote was asked, or with anything but the configured token.
    A maintainer restricts the entry while the remote answers: the branch would be
    standard and open to the org."""
    from server.settings import settings

    entry = {
        "namespace": "code-clickhouse",
        "repo": "ClickHouse/ClickHouse",
        "github_token": "ghp_configured",
        "public": True,
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    reg.reset_for_tests()
    access = {
        "org": ORG,
        "namespace": "code-clickhouse",
        "repo": "ClickHouse/ClickHouse",
        "row_kind": "access",
        "classification": "restricted",
        "join_policy": "approval",
        "active": True,
    }
    asked = _while_the_remote_is_asked(
        monkeypatch, lambda: plane.ch.inserted.append(("loom.code_repos", [access]))
    )

    out = await admin.handle_code_repo_add_branch(_release("code-clickhouse"))

    branch = _registered(plane)[-1]
    assert asked == [("ClickHouse/ClickHouse", "ghp_configured")]
    assert branch["git_branch"] == "release/1.2"
    assert (out.classification, out.join_policy) == ("restricted", "approval")
    assert (branch["classification"], branch["join_policy"]) == ("restricted", "approval")
    assert reg.decrypt_token(branch["github_token_enc"]) == "ghp_configured"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "branch", "added"),
    [
        ("code-widgets", "release/1.2", "code-widgets-release-1-2"),
        ("code-widgets-develop", "main", "code-widgets"),
    ],
    ids=["the-entry-s-name-first", "the-branch-s-name-first"],
)
async def test_a_branch_add_holds_its_entry_s_account_claim_beside_its_own(
    plane, monkeypatch: pytest.MonkeyPatch, source: str, branch: str, added: str
) -> None:
    """Fails when a branch is registered without the account claim every writer of its
    entry holds, when what it takes from the entry is not read again under that claim, or
    when the claims are taken in another order: the repository branch's first, then the
    two namespaces' by name, as every holder of several account claims takes them."""
    from server.auth import grant_claims
    from tests.unit.claims_fake import MemoryClaims

    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)

    def _account(namespace: str) -> str:
        return grant_claims._account(ORG, namespace)[0]

    first = "main" if source == "code-widgets" else "develop"
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch=first))
    claims.taken.clear()
    held_at_read: list[set[str]] = []
    base = reg.branch_base

    async def _base(cfg: Any) -> Any:
        held_at_read.append({name for name in claims.held if name.startswith("account:")})
        return await base(cfg)

    monkeypatch.setattr(reg, "branch_base", _base)

    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace=source, branch=branch)
    )

    assert out.namespace == added
    of_branch = _account(
        admin._branch_claim_key("acme/widgets", reg.remote_for("acme/widgets"), branch)
    )
    accounts = [name for name in claims.taken if name.startswith("account:")]
    assert accounts == [of_branch, *(_account(ns) for ns in sorted([source, added]))]
    # Before the remote is asked under no claim, then under all three.
    assert held_at_read == [set(), set(accounts)]
    assert not claims.held


@pytest.mark.asyncio
async def test_a_branch_add_that_cannot_hold_its_entry_s_account_claim_registers_nothing(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch is registered while another change holds its entry's account
    claim past the wait, or when the refused add leaves a grant or a claim of its own.
    The call answers GRANT_BUSY, to be sent again."""
    from server.auth import grant_claims
    from tests.unit.claims_fake import MemoryClaims

    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    of_entry = grant_claims._account(ORG, "code-widgets")[0]
    claims.held.add(of_entry)  # another change of the entry runs
    monkeypatch.setattr(grant_claims, "WAIT_S", 0.05)
    asked = _while_the_remote_is_asked(monkeypatch, lambda: None)
    granted = len(plane.grants)

    with pytest.raises(GrantBusyError) as ei:
        await admin.handle_code_repo_add_branch(_release())

    assert ei.value.to_detail()["code"] == "GRANT_BUSY"
    assert len(asked) == 1
    assert [r["namespace"] for r in _registered(plane)] == ["code-widgets"]
    assert len(plane.grants) == granted
    assert claims.held == {of_entry}


@pytest.mark.asyncio
async def test_a_branch_add_whose_read_under_the_claims_fails_registers_nothing(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch is registered although its entry's directory row could not be
    read under the claims, with the access read before the remote was asked, or when the
    failed add leaves a grant or a claim."""
    from server.auth import grant_claims
    from server.core.errors import BackendUnavailableError
    from tests.unit.claims_fake import MemoryClaims

    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    of_entry = grant_claims._account(ORG, "code-widgets")[0]
    held_at_read: list[bool] = []

    async def _row(_ch: Any, org: str, namespace: str) -> dict[str, Any] | None:
        held_at_read.append(of_entry in claims.held)
        if held_at_read[-1]:
            raise BackendUnavailableError("directory down")
        return None

    monkeypatch.setattr(admin, "_directory_row", _row)
    granted = len(plane.grants)

    with pytest.raises(BackendUnavailableError):
        await admin.handle_code_repo_add_branch(_release())

    # Before the remote is asked the entry's row is read once, for its access, which is
    # the trunk's, the entry being the trunk; under the claim the read fails.
    assert held_at_read == [False, True]
    assert [r["namespace"] for r in _registered(plane)] == ["code-widgets"]
    assert len(plane.grants) == granted
    assert not claims.held


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["CREDENTIAL_REFUSED", "sealing_unavailable"])
async def test_a_branch_whose_entry_s_token_stops_opening_while_its_remote_is_asked_is_not_registered(
    plane, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """Fails when a branch is registered although its entry's stored token, read again
    under the claims, opens with no root of this process (`CREDENTIAL_REFUSED`) or waits
    for the sealing root (503): the branch's row would store no token, or the one the
    remote was asked with. The refusal is that read's, and leaves no grant and no claim."""
    from server.auth import grant_claims
    from server.core.secrets_at_rest import SealingUnavailable
    from server.settings import settings
    from tests.unit.claims_fake import MemoryClaims

    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", access_token="ghp_one")
    )
    of_entry = grant_claims._account(ORG, "code-widgets")[0]
    refused_at_read: list[tuple[bool, str]] = []  # the entry's claim held, the refusal
    base = reg.branch_base

    async def _base(cfg: Any) -> Any:
        try:
            entry = await base(cfg)
        except LoomServerError as e:
            refused_at_read.append((of_entry in claims.held, str(e.to_detail().get("code"))))
            raise
        refused_at_read.append((of_entry in claims.held, ""))
        return entry

    monkeypatch.setattr(reg, "branch_base", _base)

    def waits(*_: Any, **__: Any) -> str:
        raise SealingUnavailable()

    def stops_opening() -> None:
        if answer == "CREDENTIAL_REFUSED":
            monkeypatch.setattr(settings, "sealing_secret", "another-root-secret")
            monkeypatch.setattr(settings, "sealing_secret_previous", "")
        else:
            monkeypatch.setattr(reg, "unseal", waits)

    asked = _while_the_remote_is_asked(monkeypatch, stops_opening)
    granted = len(plane.grants)

    with pytest.raises(LoomServerError) as ei:
        await admin.handle_code_repo_add_branch(_release())

    refused = ei.value.to_detail()
    if answer == "CREDENTIAL_REFUSED":
        assert (ei.value.status_code, refused["code"]) == (422, "CREDENTIAL_REFUSED")
    else:
        assert isinstance(ei.value, SealingUnavailable)
        assert (ei.value.status_code, refused["reason"]) == (503, "sealing_unavailable")
    assert asked == [("acme/widgets", "ghp_one")]
    # The read before the remote was asked answered; the one under the claims refused.
    assert refused_at_read == [(False, ""), (True, str(refused["code"]))]
    assert [r["namespace"] for r in _registered(plane)] == ["code-widgets"]
    assert len(plane.grants) == granted
    assert not claims.held


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("of_registry_row", "of_directory_row"),
    [("open", "approval"), ("approval", "open"), ("closed", "approval")],
    ids=[
        "its-directory-row-asks-for-approval",
        "its-registry-row-asks-for-approval",
        "its-registry-row-alone-is-closed",
    ],
)
async def test_a_branch_is_open_to_join_only_where_both_of_its_entry_s_rows_are(
    plane, monkeypatch: pytest.MonkeyPatch, of_registry_row: str, of_directory_row: str
) -> None:
    """Fails when a branch is open to join although one of its entry's rows asks for
    approval, or closed although its entry's directory row is not. The directory row is
    the rule a join of the entry reads: a branch open beside it would be joined without
    the approval the entry asks for, and one closed beside it would refuse the join
    request the entry takes. An entry keeps no `closed` of its registry row, so a
    registry row closed over a directory row by approval gives a branch by approval.
    Fails also when a branch registered by approval beside a trunk that stands open by
    its directory row is stored taking the trunk's readers."""
    added_as = "approval" if of_registry_row == "closed" else of_registry_row
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy=added_as)
    )
    # `code.repo.add` takes no `closed`: the row holds it as an access change stores it.
    _registered(plane)[0]["join_policy"] = of_registry_row
    _directory(monkeypatch)["code-widgets"] = {
        "org": ORG,
        "namespace": "code-widgets",
        "kind": "code",
        "classification": "standard",
        "join_policy": of_directory_row,
    }

    out = await admin.handle_code_repo_add_branch(_release())

    branch = _registered(plane)[-1]
    assert branch["git_branch"] == "release/1.2"
    assert (out.classification, out.join_policy) == ("standard", "approval")
    assert (branch["classification"], branch["join_policy"]) == ("standard", "approval")
    # Registered by approval, it is set apart from a trunk that stands open by its
    # directory row, and takes the readers of one that stands by approval.
    assert branch["inherits_trunk_access"] == (2 if of_directory_row == "open" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True], ids=["added-from-the-page", "an-operator-s"])
async def test_a_branch_of_an_entry_closed_by_its_registry_row_alone_is_closed(
    plane, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    """Fails when the branch of an entry that its registry row closes, and that has no
    directory row, takes join requests: the entry keeps no `closed` of that row, so by
    the entry alone the branch is joined by approval. With no directory row to hold the
    rule a join reads, the registry row read with the entry does. The entry is one added
    from the page, or an operator's under its maintainer's access row."""
    if configured:
        source = "code-clickhouse"
        access = {
            "org": ORG,
            "namespace": source,
            "repo": "ClickHouse/ClickHouse",
            "row_kind": "access",
            "classification": "standard",
            "join_policy": "closed",
            "active": True,
        }
        plane.ch.inserted.append(("loom.code_repos", [access]))
    else:
        source = "code-widgets"
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="approval")
        )
        # `code.repo.add` takes no `closed`: the row holds it as an access change stores it.
        _registered(plane)[0]["join_policy"] = "closed"
    assert _directory(monkeypatch) == {}

    out = await admin.handle_code_repo_add_branch(_release(source))

    branch = _registered(plane)[-1]
    assert branch["git_branch"] == "release/1.2"
    assert (out.classification, out.join_policy) == ("standard", "closed")
    assert (branch["classification"], branch["join_policy"]) == ("standard", "closed")


@pytest.mark.asyncio
async def test_a_branch_add_cut_off_at_its_write_leaves_its_entry_s_claim_to_expire(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch add cut off at its write releases a claim it holds: the insert
    may still land with the access the add read, so the entry's account claim, the
    branch's own and the repository branch's are left to expire. Until then an access
    change of the entry and another branch add from it answer GRANT_BUSY and write
    nothing."""
    from server.auth import grant_claims
    from tests.unit.claims_fake import MemoryClaims

    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    _access_writes(plane, monkeypatch)
    sent = asyncio.Event()

    async def _never_answered(**_: Any) -> None:
        sent.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(reg, "insert_entry", _never_answered)
    add = asyncio.create_task(admin.handle_code_repo_add_branch(_release()))
    await asyncio.wait_for(sent.wait(), 30)
    added = "code-widgets-release-1-2"
    (write,) = [t for t in asyncio.all_tasks() if t.get_name() == f"code.repo.add {added}"]
    write.cancel()  # the server stops without waiting for the insert's answer
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(add, 30)

    remote = reg.remote_for("acme/widgets")
    of_branch = admin._branch_claim_key("acme/widgets", remote, "release/1.2")
    left = {grant_claims._account(ORG, name)[0] for name in ("code-widgets", added, of_branch)}
    assert claims.held == left
    monkeypatch.setattr(grant_claims, "WAIT_S", 0.05)
    with pytest.raises(GrantBusyError):
        await _restrict_widgets()
    with pytest.raises(GrantBusyError):
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.3")
        )
    assert [r["namespace"] for r in _registered(plane)] == ["code-widgets"]
    assert _access_of(plane, "code-widgets") == ("standard", "open")
    assert claims.held == left


def _access_writes(plane: Any, monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """`code.repo.set_access` over the plane's rows, for an entry `code-widgets` that is
    standard and open: the handler, its claims, its reads of the registry and its order
    are real. Its directory write and its registry write change the stored rows in
    place; the mirror's mode, the maintainer sync and this process's classification
    snapshot are left alone, and `code.repos` lists every branch to the caller. Returns
    the directory rows by namespace."""
    from server.code.app import repos as listing
    from server.code.app.index import maintainers
    from server.identity.app import namespace_classification as nc

    nc.reset()  # this process's classification snapshot outlives a test
    monkeypatch.setattr(nc, "note_restricted", lambda org, ns: None)
    monkeypatch.setattr(nc, "note_code_join", lambda org, ns, policy: None)
    directory = _directory(monkeypatch)
    directory["code-widgets"] = {
        "org": ORG,
        "namespace": "code-widgets",
        "kind": "code",
        "classification": "standard",
        "join_policy": "open",
    }

    async def _write_directory(
        _ch: Any, cfg: Any, row: dict[str, Any], changes: dict[str, Any]
    ) -> None:
        directory[cfg.namespace] = {**row, **changes}

    async def _upsert(cfg: Any, *, classification: str, join_policy: str, **_: Any) -> None:
        stored = next(r for r in _registered(plane) if r["namespace"] == cfg.namespace)
        stored.update({"classification": classification, "join_policy": join_policy})

    async def _no_sync(*_a: Any, **_k: Any) -> None:
        return None

    async def _all_listed(_auth: Any, _org: str, names: Any) -> dict[str, bool | None]:
        return dict.fromkeys(names, True)

    monkeypatch.setattr(listing, "listing_gates", _all_listed)
    monkeypatch.setattr(admin, "_write_directory_access", _write_directory)
    monkeypatch.setattr(reg, "upsert_access", _upsert)
    monkeypatch.setattr(admin, "restrict_entry", lambda cfg: None)
    monkeypatch.setattr(maintainers, "sync_quietly", _no_sync)
    return directory


def _restrict_widgets() -> Any:
    from server.code.api.models_repos import CodeRepoSetAccessInput

    return admin.handle_code_repo_set_access(
        CodeRepoSetAccessInput(
            org=ORG, namespace="code-widgets", classification="restricted", join_policy="approval"
        )
    )


def _access_of(plane: Any, namespace: str) -> tuple[str, str]:
    row = [r for r in _registered(plane) if r["namespace"] == namespace][-1]
    return str(row["classification"]), str(row["join_policy"])


@pytest.mark.asyncio
async def test_a_branch_of_a_trunk_restricted_while_its_remote_is_asked_is_restricted(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a branch is registered standard and open although `code.repo.set_access`
    restricted its trunk, to its end, while the branch add waited on its remote."""
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    _access_writes(plane, monkeypatch)
    answers: list[Any] = []

    async def _remote(repo: str, branch: str, token: str, **_: Any) -> str:
        answers.append(await _restrict_widgets())
        return "abc123def456" + "0" * 28

    monkeypatch.setattr(reg, "remote_has_branch", _remote)

    out = await admin.handle_code_repo_add_branch(_release())

    assert [a.classification for a in answers] == ["restricted"]
    assert _access_of(plane, "code-widgets") == ("restricted", "approval")
    assert (out.classification, out.join_policy) == ("restricted", "approval")
    assert _access_of(plane, "code-widgets-release-1-2") == ("restricted", "approval")


@pytest.mark.asyncio
async def test_a_trunk_is_not_restricted_past_a_branch_registered_while_the_call_waits(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `code.repo.set_access` restricts a trunk alone although a branch was
    registered from it, standard and open, since the call found the trunk's branches.
    A branch add holds the trunk's account claim, its row not yet written; the access
    call finds no branch and waits on that claim; the add ends. The call then reads the
    registry in order under the trunk's claims, finds the branch and answers GRANT_BUSY
    with the trunk as it was. Sent again, it restricts the branch, whose join rule this
    process's classification snapshot does not hold, and then the trunk."""
    import server.core.ch as ch_mod
    from server.auth import grant_claims
    from tests.unit.claims_fake import MemoryClaims

    claims = MemoryClaims()
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    directory = _access_writes(plane, monkeypatch)
    of_trunk = grant_claims._account(ORG, "code-widgets")[0]
    waited = asyncio.Event()

    async def _take(name: str, **kw: Any) -> Any:
        if name == of_trunk and name in claims.held:
            waited.set()
        return await claims.take(name, **kw)

    monkeypatch.setattr(grant_claims, "take", _take)
    entered, go = asyncio.Event(), asyncio.Event()
    insert = reg.insert_entry
    held_at_insert: list[bool] = []

    async def _paused(**kw: Any) -> None:
        held_at_insert.append(of_trunk in claims.held)
        entered.set()
        await go.wait()
        await insert(**kw)

    monkeypatch.setattr(reg, "insert_entry", _paused)
    registry_reads: list[tuple[Any, dict[str, Any]]] = []  # the task, the settings sent
    answer = plane.ch.query_all

    async def _recorded(sql: str, params: dict[str, Any] | None = None, **settings: Any) -> Any:
        if "loom.code_repos" in sql and "count() AS n" not in sql:
            registry_reads.append((asyncio.current_task(), ch_mod.query_settings()))
        return await answer(sql, params, **settings)

    monkeypatch.setattr(plane.ch, "query_all", _recorded)

    add = asyncio.create_task(admin.handle_code_repo_add_branch(_release()))
    await asyncio.wait_for(entered.wait(), 30)
    assert held_at_insert == [True]  # the claim the access call is to wait on
    restrict = asyncio.create_task(_restrict_widgets())
    await asyncio.wait_for(waited.wait(), 30)
    assert not restrict.done()
    go.set()
    branch = await asyncio.wait_for(add, 30)
    with pytest.raises(GrantBusyError) as ei:
        await asyncio.wait_for(restrict, 30)

    assert ei.value.to_detail()["code"] == "GRANT_BUSY"
    assert (branch.classification, branch.join_policy) == ("standard", "open")
    assert _access_of(plane, "code-widgets-release-1-2") == ("standard", "open")
    # The trunk is as it was, in both of its rows.
    assert _access_of(plane, "code-widgets") == ("standard", "open")
    row = directory["code-widgets"]
    assert (row["classification"], row["join_policy"]) == ("standard", "open")
    # The access call read the registry twice: at its start, and in order under the
    # trunk's claims, which found the branch.
    sent = [settings_sent for task, settings_sent in registry_reads if task is restrict]
    assert len(sent) == 2 and sent[-1].get("select_sequential_consistency") == 1
    assert not claims.held

    # The branch's directory row, as its registration writes it.
    of_branch = {**directory["code-widgets"], "namespace": "code-widgets-release-1-2"}
    directory["code-widgets-release-1-2"] = of_branch
    again = await _restrict_widgets()

    assert _access_of(plane, "code-widgets-release-1-2") == ("restricted", "approval")
    assert _access_of(plane, "code-widgets") == ("restricted", "approval")
    assert (again.applied_to, again.left_unchanged) == (["code-widgets-release-1-2"], [])
    assert not claims.held


@pytest.mark.asyncio
async def test_a_trunk_is_not_restricted_past_a_branch_registered_from_one_of_its_branches(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `code.repo.set_access` restricts a trunk although a branch was
    registered, standard and open, from one of the trunk's branches since the call found
    them. The add holds the account claim of the branch it is added from, not the
    trunk's, its row not yet written; the access call finds one branch and waits on that
    branch's claim; the add ends. The call then restricts the branch it found, reads the
    registry under the trunk's claims, finds the other and answers GRANT_BUSY with the
    trunk as it was. Sent again, it restricts the branch registered meanwhile, leaves
    the one it restricted before, and restricts the trunk."""
    from server.auth import grant_claims
    from server.core.listed_names import quoted_name
    from tests.unit.claims_fake import MemoryClaims

    claims = MemoryClaims()
    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    directory = _access_writes(plane, monkeypatch)
    source = (await admin.handle_code_repo_add_branch(_release())).namespace
    directory[source] = {**directory["code-widgets"], "namespace": source}
    of_trunk = grant_claims._account(ORG, "code-widgets")[0]
    of_source = grant_claims._account(ORG, source)[0]
    waited = asyncio.Event()

    async def _take(name: str, **kw: Any) -> Any:
        if name == of_source and name in claims.held:
            waited.set()
        return await claims.take(name, **kw)

    monkeypatch.setattr(grant_claims, "take", _take)
    entered, go = asyncio.Event(), asyncio.Event()
    insert = reg.insert_entry
    held_at_insert: list[tuple[bool, bool]] = []

    async def _paused(**kw: Any) -> None:
        held_at_insert.append((of_source in claims.held, of_trunk in claims.held))
        entered.set()
        await go.wait()
        await insert(**kw)

    monkeypatch.setattr(reg, "insert_entry", _paused)

    add = asyncio.create_task(
        admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace=source, branch="release/1.3")
        )
    )
    await asyncio.wait_for(entered.wait(), 30)
    assert held_at_insert == [(True, False)]  # the source branch's claim, not the trunk's
    restrict = asyncio.create_task(_restrict_widgets())
    await asyncio.wait_for(waited.wait(), 30)
    assert not restrict.done()
    go.set()
    branch = await asyncio.wait_for(add, 30)
    with pytest.raises(GrantBusyError) as ei:
        await asyncio.wait_for(restrict, 30)

    assert ei.value.to_detail()["message"] == (
        f"the branches of {quoted_name('code-widgets')} changed while this call ran; send it again"
    )
    assert (branch.classification, branch.join_policy) == ("standard", "open")
    assert _access_of(plane, branch.namespace) == ("standard", "open")
    # The branch the call found is narrower than the trunk, which is as it was.
    assert _access_of(plane, source) == ("restricted", "approval")
    assert _access_of(plane, "code-widgets") == ("standard", "open")
    row = directory["code-widgets"]
    assert (row["classification"], row["join_policy"]) == ("standard", "open")
    assert not claims.held

    # The new branch's directory row, as its registration writes it.
    directory[branch.namespace] = {**directory["code-widgets"], "namespace": branch.namespace}
    again = await _restrict_widgets()

    assert _access_of(plane, branch.namespace) == ("restricted", "approval")
    assert _access_of(plane, source) == ("restricted", "approval")
    assert _access_of(plane, "code-widgets") == ("restricted", "approval")
    assert (again.applied_to, again.left_unchanged) == ([branch.namespace], [source])
    assert not claims.held


@pytest.mark.asyncio
async def test_an_extra_branch_past_the_quota_runs_no_remote_job(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The primary branch takes the org's last slot; the extra branch is skipped for
    the quota before any remote job is spent on it."""

    async def active_count(org: str) -> int:
        # 0 before the primary branch is registered, the quota once it is
        registered = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
        return 3 if registered else 0

    asked: list[str] = []

    async def remote_ok(repo: str, branch: str, token: str, **_: Any) -> str:
        asked.append(branch)
        return "abc123def456" + "0" * 28

    monkeypatch.setattr(reg, "active_count", active_count)
    monkeypatch.setattr(reg, "remote_has_branch", remote_ok)
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", branches=["dev"])
    )
    assert asked == ["main"]
    assert out.skipped == [{"branch": "dev", "reason": "the org's repository quota is reached"}]


@pytest.mark.asyncio
async def test_an_add_taking_back_a_restricted_name_registers_its_other_branches_restricted(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other branches take the rule the first one was registered with, as
    `code.repo.add_branch` gives a branch of a restricted repository."""
    from datetime import datetime

    import server.identity.app.namespace_classification as nc

    first, other = (
        reg.namespace_for("acme/widgets", "main"),
        reg.namespace_for("acme/widgets", "dev"),
    )
    deleted = {
        "org": ORG,
        "namespace": first,
        "kind": "code",
        "active": False,
        "classification": "restricted",
        "join_policy": "approval",
        "updated_at": datetime(2026, 1, 1),
    }

    async def _row(org: str, namespace: str, **_: Any) -> dict[str, Any] | None:
        return deleted if namespace == first else None

    monkeypatch.setattr("server.identity.app.registration.namespace_row", _row)
    monkeypatch.setattr(admin, "_namespace_taken", AsyncMock(return_value=False))
    try:
        out = await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", branches=["dev"])
        )
    finally:  # the take-back notes the names restricted in this process's snapshot
        nc.reset()
    assert [a["branch"] for a in out.also] == ["dev"]
    entries = {
        r["namespace"]: (r["classification"], r["join_policy"])
        for t, rows in plane.ch.inserted
        if t == "loom.code_repos"
        for r in rows
    }
    assert entries == {first: ("restricted", "approval"), other: ("restricted", "approval")}


@pytest.mark.asyncio
async def test_add_sees_an_entry_another_replica_registered_moments_ago(plane) -> None:
    """The duplicate check reads the registry afresh: an entry written by another
    replica inside the refresh interval is found under another spelling."""
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    plane.ch.inserted.append(
        ("loom.code_repos", [_row(namespace="code-gadget", repo="acme/gadget")])
    )
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="https://www.github.com/acme/gadget", branch="main")
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"


@pytest.mark.asyncio
async def test_add_branch_of_a_configured_entry_waits_for_its_first_index(plane) -> None:
    """Before the backfill the operator may still restrict the entry; a branch added
    then would be a standard self-service index of the same repository."""
    plane.ch.heads.clear()
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="26.8")
        )
    assert ei.value.to_detail()["code"] == "REPO_NOT_INDEXED"
    assert not [t for t, _ in plane.ch.inserted if t == "loom.code_repos"]


@pytest.mark.asyncio
async def test_a_branch_already_indexed_under_another_name_is_refused(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    entry = {"namespace": "code-ch", "repo": "ClickHouse/ClickHouse", "git_branch": "master"}
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    reg.reset_for_tests()
    monkeypatch.setattr(repos, "_registry_loaded", True)  # as a read leaves it
    plane.ch.heads["code-ch"] = "a" * 40
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-ch", branch="master")
        )
    # the namespace that holds it may be restricted: the refusal does not name it
    assert ei.value.to_detail()["code"] == "REPO_EXISTS" and "code-ch" not in str(ei.value)
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="clickhouse/clickhouse", branch="master")
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS" and "code-ch" not in str(ei.value)
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="ClickHouse/ClickHouse", branch="26.8", branches=["master"])
    )
    assert out.skipped == [{"branch": "master", "reason": "already indexed here"}]
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    assert [r["git_branch"] for r in rows] == ["26.8"]


@pytest.mark.asyncio
async def test_a_configured_entry_on_another_host_is_matched_by_its_remote(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    entry = {
        "namespace": "code-internal-tool",
        "repo": "group/tool",
        "git_remote": "https://gitlab.com/group/tool.git",
        "git_branch": "main",
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    reg.reset_for_tests()
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="https://gitlab.com/group/tool", branch="main")
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"


def _two_spellings(monkeypatch: pytest.MonkeyPatch, plane: Any) -> None:
    """Two operator entries of one repository, the second named freely."""
    from server.settings import settings

    entries = [
        {
            "namespace": "code-ch",
            "repo": "ClickHouse/ClickHouse",
            "git_remote": "https://github.com/ClickHouse/ClickHouse.git",
            "git_branch": "master",
        },
        {
            "namespace": "code-ch-lts",
            "repo": "clickhouse-lts",
            "git_remote": "https://www.github.com/clickhouse/clickhouse",
            "git_branch": "26.3",
        },
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    reg.reset_for_tests()
    plane.ch.heads.update({"code-ch": "a" * 40, "code-ch-lts": "b" * 40})


@pytest.mark.asyncio
async def test_add_branch_finds_a_branch_held_by_an_entry_spelled_differently(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_spellings(monkeypatch, plane)
    for ns, branch in (("code-ch", "26.3"), ("code-ch-lts", "master")):
        with pytest.raises(ValidationError) as ei:
            await admin.handle_code_repo_add_branch(
                CodeRepoAddBranchInput(org=ORG, namespace=ns, branch=branch)
            )
        assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    assert not [t for t, _ in plane.ch.inserted if t == "loom.code_repos"]


@pytest.mark.asyncio
async def test_an_entry_is_known_by_its_remote_not_its_free_name(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An entry named `group/tool` whose remote is on another host is not the GitHub
    repository of that name."""
    from server.settings import settings

    entry = {
        "namespace": "code-internal-tool",
        "repo": "group/tool",
        "git_remote": "https://gitlab.com/group/tool.git",
        "git_branch": "main",
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    reg.reset_for_tests()
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="group/tool", branch="main")
    )
    assert out.namespace == "code-tool"


@pytest.mark.asyncio
async def test_a_caller_who_cannot_read_the_remote_learns_nothing_of_the_index(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    _two_spellings(monkeypatch, plane)
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo="ClickHouse/ClickHouse", branch="master", access_token="no-access"
            )
        )
    assert ei.value.to_detail()["code"] == "REMOTE_REFUSED"
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG,
            repo="ClickHouse/ClickHouse",
            branch="26.8",
            branches=["master", "26.3", "26.7"],
            access_token="",
        )
    )
    held = [b for b in out.skipped if b["reason"] == "already indexed here"]
    assert [b["branch"] for b in held] == ["master", "26.3"]


@pytest.mark.asyncio
async def test_remote_branches_lists_a_branch_held_under_another_name_without_its_namespace(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The picker learns the branch is taken; the namespace that holds it is named only
    to a caller who may read it."""
    from types import SimpleNamespace as NS

    import server.auth.authz as authz

    _two_spellings(monkeypatch, plane)

    async def _branches(repo: str, token: str, **_: Any) -> dict[str, Any]:
        names = ["master", "26.3", "26.8"]
        return {"default_branch": "master", "branches": [{"name": n} for n in names]}

    monkeypatch.setattr(reg, "remote_branches", _branches)

    async def _in_scope(org: str, ns: str, *a: Any, **k: Any) -> bool:
        return ns == "code-ch"

    monkeypatch.setattr(authz, "row_reach", _in_scope)
    out = await admin.handle_code_repo_remote_branches(
        NS(org=ORG, repo="https://github.com/clickhouse/ClickHouse.git", access_token="")
    )
    assert out.indexed == [
        {"branch": "26.3", "namespace": ""},  # code-ch-lts: not readable by this caller
        {"branch": "master", "namespace": "code-ch"},
    ]
    assert "26.3" not in out.suggested

    async def _unverified(org: str, ns: str, *a: Any, **k: Any) -> bool | None:
        return True if ns == "code-ch" else None

    # a grant that could not be read: the namespace is not named, and the answer says so
    from server.observability import degradations

    monkeypatch.setattr(authz, "row_reach", _unverified)
    degradations.begin()
    out = await admin.handle_code_repo_remote_branches(
        NS(org=ORG, repo="https://github.com/clickhouse/ClickHouse.git", access_token="")
    )
    assert out.indexed[0] == {"branch": "26.3", "namespace": ""}
    assert degradations.current() == ["identity: branch_namespace_unverified"]


@pytest.mark.asyncio
async def test_the_entry_not_the_namespace_name_is_what_refuses(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code-ch` is not the name `namespace_for` gives ClickHouse@master (`code-clickhouse`),
    so the derived name is free and only the entry check can refuse; its remote is
    spelled with a dot segment as well."""
    from server.settings import settings

    entry = {
        "namespace": "code-ch",
        "repo": "ch",
        "git_remote": "https://github.com/ClickHouse/./ClickHouse.git",
        "git_branch": "master",
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    reg.reset_for_tests()
    monkeypatch.setattr(repos, "_registry_loaded", True)  # as a read leaves it
    plane.ch.heads["code-ch"] = "a" * 40
    assert not await admin._namespace_taken(
        ORG, reg.namespace_for("ClickHouse/ClickHouse", "master")
    )
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="ClickHouse/ClickHouse", branch="master")
        )
    assert "is already indexed here; join it instead" in str(ei.value)
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-ch", branch="master")
        )
    assert str(ei.value).endswith("is already indexed here")


@pytest.mark.asyncio
async def test_a_remote_check_runs_in_the_sandbox_without_the_servers_ssh_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sandbox builds the job: an empty HOME, no agent socket, and no mount of the
    server's HOME or a directory above it, so an ssh remote answers only to what the
    caller can reach, never to a key of the server's."""
    from server.code.app.index import sandbox
    from server.code.app.index.sandbox import JobResult

    seen: dict[str, Any] = {}

    async def _exec(*argv: Any, env: Any = None, **_: Any) -> Any:
        seen.update(argv=list(argv), env=dict(env))
        return SimpleNamespace()

    async def _result(proc: Any, job: Any, secrets: Any) -> Any:
        return JobResult(0, b"abc123\trefs/heads/main\n", b"")

    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/user/1000/agent.sock")
    monkeypatch.setattr(sandbox, "sandbox_available", lambda: True)
    monkeypatch.setattr(sandbox, "_SEATBELT", False)  # bwrap's mounts, on any host
    monkeypatch.setattr(sandbox, "_seccomp_fd", lambda: os.open(os.devnull, os.O_RDONLY))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)
    monkeypatch.setattr(sandbox, "_result", _result)
    remote = "ssh://git@github.com/acme/widget.git"
    assert (
        await reg.remote_has_branch("acme/widget", "main", "", git_remote=remote, by_path=False)
        == "abc123"
    )
    argv, env = seen["argv"], seen["env"]
    assert "ls-remote" in argv and remote in argv
    assert env["HOME"] == "/tmp/home"
    assert not {"SSH_AUTH_SOCK", "GIT_SSH", "SSH_ASKPASS"} & set(env)
    assert "ProxyCommand" in env["GIT_SSH_COMMAND"] and "-i " not in env["GIT_SSH_COMMAND"]
    assert any(argv[i : i + 2] == ["--dir", "/tmp/home"] for i in range(len(argv)))
    home = Path.home().absolute()
    sources = [Path(argv[i + 1]) for i, a in enumerate(argv) if a in ("--bind", "--ro-bind")]
    # a python under HOME (a uv-managed one) may be mounted, never HOME or ~/.ssh; ssh
    # finds ~/.ssh through the user database, so its home counts as well
    passwd_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    assert sources
    for ssh in {home / ".ssh", passwd_home / ".ssh"}:
        assert not [src for src in sources if ssh.is_relative_to(src)]


@pytest.mark.asyncio
async def test_an_add_without_the_sandbox_is_refused(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import sandbox

    monkeypatch.setattr(sandbox, "sandbox_available", lambda: False)
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")
        )
    assert ei.value.to_detail()["code"] == "SANDBOX_UNAVAILABLE"
    assert not [t for t, _ in plane.ch.inserted if t == "loom.code_repos"]


# --- git proxy identity -----------------------------------------------------------------

IDENTITY = "acme.widgets-indexer"


def _probes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The identity each remote read of an add was made under."""
    under: list[str] = []

    async def _has_branch(repo: str, branch: str, token: str, **kw: Any) -> str:
        under.append(kw["proxy_identity"])
        return "abc123def456" + "0" * 28

    async def _branches(repo: str, token: str, **kw: Any) -> dict[str, Any]:
        under.append(kw["proxy_identity"])
        return {"default_branch": "main", "branches": [{"name": "main", "sha": "a" * 40}]}

    monkeypatch.setattr(reg, "remote_has_branch", _has_branch)
    monkeypatch.setattr(reg, "remote_branches", _branches)
    return under


def _registered(plane: Any) -> list[dict[str, Any]]:
    return [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]


@pytest.mark.asyncio
async def test_a_platform_admin_s_add_stores_the_git_proxy_identity_and_reads_the_remote_under_it(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.principals import acting_as

    under = _probes(monkeypatch)
    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo="acme/widgets", git_proxy_identity=IDENTITY, branches=["release/1.2"]
            )
        )
    # the default branch's discovery, its probe, then the extra branch's probe
    assert under == [IDENTITY] * 3
    assert [r["git_proxy_identity"] for r in _registered(plane)] == [IDENTITY] * 2
    listed = [c for c in repos.configured_repos() if c.repo == "acme/widgets"]
    assert {c.git_proxy_identity for c in listed} == {IDENTITY} and len(listed) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller",
    [
        {"roles": (Role.VIEWER,)},
        {"roles": (Role.ORG_ADMIN,)},
        {"roles": (Role.PLATFORM_ADMIN,), "ns_roles": (("code-widgets", "admin"),)},
        {"roles": (Role.PLATFORM_ADMIN,), "impersonated_by": "sa:gateway"},
    ],
    ids=["a member", "an org admin", "a scoped token", "an admin acting for someone else"],
)
async def test_only_a_platform_admin_names_a_git_proxy_identity(
    plane, monkeypatch: pytest.MonkeyPatch, caller: dict[str, Any]
) -> None:
    from tests.unit.principals import acting_as

    under = _probes(monkeypatch)
    auth = AuthInfo(
        subject="alice@x", org=ORG, namespaces=("personal",), is_service_account=False, **caller
    )
    with acting_as(auth):
        with pytest.raises(AuthInsufficientError, match="git_proxy_identity"):
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo="acme/widgets", git_proxy_identity=IDENTITY)
            )
        with pytest.raises(AuthInsufficientError, match="git_proxy_identity"):
            await admin.handle_code_repo_remote_branches(
                CodeRepoRemoteBranchesInput(
                    org=ORG, repo="acme/widgets", git_proxy_identity=IDENTITY
                )
            )
    # refused before any remote job and before any write
    assert under == [] and _registered(plane) == []


def test_a_caller_without_a_principal_names_an_identity_only_where_auth_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With auth off the single user is the operator. With auth on, a caller no
    principal was bound for (an MCP endpoint left open on loopback) is nobody."""
    from server.settings import settings
    from tests.unit.principals import acting_as

    with acting_as(None):
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: False)
        admin._require_git_proxy_admin(IDENTITY, "refused")
        admin._require_git_proxy_admin("", "refused")
        monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
        admin._require_git_proxy_admin("", "refused")  # naming none is anyone's
        with pytest.raises(AuthInsufficientError, match="refused"):
            admin._require_git_proxy_admin(IDENTITY, "refused")


@pytest.mark.asyncio
async def test_a_platform_admin_lists_a_remote_s_branches_under_the_identity(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.principals import acting_as

    under = _probes(monkeypatch)
    with acting_as(_platform_admin()):
        out = await admin.handle_code_repo_remote_branches(
            CodeRepoRemoteBranchesInput(org=ORG, repo="acme/widgets", git_proxy_identity=IDENTITY)
        )
    assert under == [IDENTITY] and out.default_branch == "main"


@pytest.mark.asyncio
async def test_a_branch_inherits_the_git_proxy_identity_and_only_a_platform_admin_adds_it(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.unit.principals import acting_as

    under = _probes(monkeypatch)
    branch = CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo="acme/widgets", branch="main", git_proxy_identity=IDENTITY
            )
        )
    # The fixture's caller maintains the namespace; the identity is not theirs to pass on.
    with pytest.raises(AuthInsufficientError, match="code-widgets carries a git proxy identity"):
        await admin.handle_code_repo_add_branch(branch)
    assert len(_registered(plane)) == 1
    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add_branch(branch)
    assert under == [IDENTITY] * 2
    assert [r["git_proxy_identity"] for r in _registered(plane)] == [IDENTITY] * 2


@pytest.mark.asyncio
async def test_a_branch_from_another_remote_takes_no_git_proxy_identity_and_needs_no_platform_admin(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch fetched from another remote does not take the index's git proxy identity,
    so the platform admin that identity asks for is not asked of its maintainer."""
    from tests.unit.principals import acting_as

    under = _probes(monkeypatch)
    with acting_as(_platform_admin()):
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo="acme/widgets", branch="main", git_proxy_identity=IDENTITY
            )
        )
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG, namespace="code-widgets", branch="dev", git_remote="fork/widgets"
        )
    )
    assert under == [IDENTITY, ""]
    assert [r["git_proxy_identity"] for r in _registered(plane)] == [IDENTITY, ""]


@pytest.mark.asyncio
async def test_a_branch_from_another_remote_is_never_stored_taking_the_trunks_readers(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A branch of the index's remote added with `inherits_trunk_access` takes its trunk's
    readers at once. One from another remote belongs to that remote's trunk, whose readers
    do not read the index, so it is stored undecided and the refresher's rule decides it.
    Fails when the add stores yes for it."""
    _probes(monkeypatch)
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    plane.ch.heads["code-widgets"] = "b" * 40
    for branch, remote in (("dev", ""), ("next", "fork/widgets")):
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(
                org=ORG,
                namespace="code-widgets",
                branch=branch,
                git_remote=remote,
                inherits_trunk_access=True,
            )
        )
    assert [r["inherits_trunk_access"] for r in _registered(plane)[1:]] == [1, 2]


@pytest.mark.asyncio
async def test_an_org_readable_branch_of_an_index_restricted_meanwhile_is_not_registered(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index is restricted while the remote answers: the branch's access is read again
    under the index's claim, and so is the refusal of `org_readable` on it. Fails when the
    branch is registered."""
    from tests.unit.principals import acting_as

    _probes(monkeypatch)
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    plane.ch.heads["code-widgets"] = "b" * 40

    async def _restricted_meanwhile(*_a: Any, **_k: Any) -> str:
        _registered(plane)[0]["classification"] = "restricted"
        return "a" * 40

    monkeypatch.setattr(reg, "remote_has_branch", _restricted_meanwhile)
    with acting_as(_platform_admin()), pytest.raises(ValidationError) as refused:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(
                org=ORG, namespace="code-widgets", branch="dev", org_readable=True
            )
        )
    assert refused.value.extra["code"] == "RESTRICTED_NOT_ORG_READABLE"
    assert [r["namespace"] for r in _registered(plane)] == ["code-widgets"]


@pytest.mark.asyncio
async def test_the_original_keeps_its_documents_option_beside_a_forks_main(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's repro: acme/handbook on `main`, then a second `main` entry from
    fork/handbook named `fork`, whose namespace sorts first. Fails when turning the
    documents off on the original is refused and sent to the fork, or when a pass, the
    settings and the listing name different owners."""
    from server.code.api.models_repos import CodeRepoSetDocumentsInput
    from server.code.app import repo_scope
    from server.code.app.index import repo_documents as leg
    from server.code.domain.index import repo_documents as docs
    from server.knowledge.app import catalog_admin
    from server.memory.app import provenance

    async def _no_state(self: Any, org: str, ns: str) -> dict[str, Any]:
        return {}

    async def _no_card(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr("server.code.store.index.CodeRepo.all_state", _no_state)
    monkeypatch.setattr(catalog_admin, "repository_card", _no_card)
    monkeypatch.setattr(provenance, "setter_actor", lambda: "human:alice@x")
    _probes(monkeypatch)
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/handbook", branch="main"))
    plane.ch.heads["code-handbook"] = "b" * 40
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG,
            namespace="code-handbook",
            branch="main",
            git_remote="fork/handbook",
            name="fork",
        )
    )
    assert [r["namespace"] for r in _registered(plane)] == ["code-handbook", "code-fork"]

    out = await admin.handle_code_repo_set_documents(
        CodeRepoSetDocumentsInput(org=ORG, namespace="code-handbook", enabled=False)
    )
    assert (out.namespace, out.enabled) == ("code-handbook", False)
    assert (ORG, "code-handbook", docs.STATE_KEY, "off") in plane.states
    with pytest.raises(ValidationError, match="trunk code namespace, code-handbook"):
        await admin.handle_code_repo_set_documents(
            CodeRepoSetDocumentsInput(org=ORG, namespace="code-fork", enabled=False)
        )
    for ns in ("code-handbook", "code-fork"):
        assert repo_scope.trunk_namespace_of(ORG, ns) == "code-handbook"
        assert leg._trunk_of(repos.repo_for_namespace(ORG, ns)).namespace == "code-handbook"


@pytest.mark.asyncio
@pytest.mark.parametrize("behind_s", [0, 5], ids=["one second", "a clock behind"])
async def test_a_fork_registered_in_the_originals_second_never_takes_its_documents(
    plane, monkeypatch: pytest.MonkeyPatch, behind_s: int
) -> None:
    """The reviewer's repro: the repository is named acme/handbook-lite, which neither
    remote is, and the second `main` entry, from fork/handbook, is registered in the same
    second or by a host whose clock is behind. Fails when the namespace that sorts first
    holds the documents."""
    import datetime as clock

    from server.code.app import repo_scope

    seconds = [30]

    class _Clock(clock.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> _Clock:
            return cls(2026, 12, 24, 0, 42, seconds[0], tzinfo=tz)

    monkeypatch.setattr(clock, "datetime", _Clock)
    _probes(monkeypatch)
    await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG, repo="acme/handbook", repo_name="acme/handbook-lite", branch="main"
        )
    )
    original = _registered(plane)[0]["namespace"]
    plane.ch.heads[original] = "b" * 40
    seconds[0] -= behind_s
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(
            org=ORG, namespace=original, branch="main", git_remote="fork/handbook", name="a-fork"
        )
    )
    assert [r["repo"] for r in _registered(plane)] == ["acme/handbook-lite"] * 2
    members = [c.namespace for c in repos.repo_members(ORG, "acme/handbook-lite")]
    assert members == [original, "code-a-fork"] != sorted(members)
    for ns in members:
        assert repo_scope.trunk_namespace_of(ORG, ns) == original


@pytest.mark.asyncio
async def test_of_two_remotes_added_at_once_under_one_name_one_is_first(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's repro: fork/handbook on `release` and acme/handbook on `main` are added
    at once as acme/handbook, in one second. Fails when each reads the registry before the
    other is stored, so both get one time and the entry stored later takes the documents.
    A claim here is a lock per name, and an add that has read the registry goes on once the
    other has read it too, or cannot."""
    import datetime as clock

    class _Clock(clock.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> _Clock:
            return cls(2026, 12, 24, 0, 42, 30, tzinfo=tz)

    locks: dict[str, asyncio.Lock] = {}
    both = asyncio.Event()
    read: list[int] = []
    registry = reg.read_registry

    @contextlib.asynccontextmanager
    async def _claim(_org: str, name: str, **_options: Any) -> AsyncIterator[None]:
        async with locks.setdefault(name, asyncio.Lock()):
            yield

    async def _read(*a: Any, **k: Any) -> bool:
        done = await registry(*a, **k)
        read.append(1)
        if len(read) == 2:
            both.set()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(both.wait(), 0.3)
        return done

    monkeypatch.setattr(clock, "datetime", _Clock)
    _probes(monkeypatch)
    monkeypatch.setattr(admin, "account_change", _claim)
    monkeypatch.setattr(reg, "read_registry", _read)
    name = "acme/handbook"
    await asyncio.gather(
        admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo="fork/handbook", repo_name=name, branch="release", name="a-fork"
            )
        ),
        admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=name, branch="main")),
    )
    first, second = _registered(plane)
    assert first["created_at"] < second["created_at"]
    await reg.refresh_db_repos(force=True)
    assert repos.repo_members(ORG, name)[0].namespace == first["namespace"]


@pytest.mark.parametrize("identity", ["acme:widgets", "two words", "a/b", "x" * 129, "ok\n"])
def test_a_git_proxy_identity_outside_its_shape_is_refused_on_the_wire(identity: str) -> None:
    from pydantic import ValidationError as WireError

    for model in (CodeRepoAddInput, CodeRepoRemoteBranchesInput):
        with pytest.raises(WireError, match="git_proxy_identity"):
            model(org=ORG, repo="acme/widgets", git_proxy_identity=identity)
        assert model(org=ORG, repo="acme/widgets").git_proxy_identity == ""


# --- a branch added from the page reuses its source's vectors -----------------------------


def test_row_to_config_reuses_the_vectors_of_the_namespace_a_branch_was_added_from() -> None:
    assert reg.row_to_config(_row()).embed_reuse_from == ""
    assert reg.row_to_config(_row(base_namespace="")).embed_reuse_from == ""
    assert (
        reg.row_to_config(_row(base_namespace="code-acme-main")).embed_reuse_from
        == "code-acme-main"
    )


class _SliceRepo:
    """Enough of the code repository for the real `index_slice` and `ingest_file`: the chunk
    rows written are kept, and a vector lookup in another namespace reads what `held` keeps
    for it."""

    def __init__(self, held: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.state: dict[str, str] = {}
        self.chunks: list[dict[str, Any]] = []
        self.held = held or {}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, **_: Any) -> None:
        self.state[key] = value

    async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
        return (len(self.chunks), len(self.chunks))

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        if table == "code_chunks":
            self.chunks.extend(rows)

    async def embeddings_for_texts(
        self, org: str, ns: str, *, embedding_model: str, path: str, content_hashes: list[str]
    ) -> list[dict[str, Any]]:
        return [r for r in self.held.get(ns, []) if r["path"] == path]

    async def name_candidates(self, *_: Any, **__: Any) -> dict[str, Any]:
        return {}

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("live_") and name != "chunks_full_by_ids":
            raise AttributeError(name)

        async def nothing(*_: Any, **__: Any) -> Any:
            return {} if name.endswith("_for_paths") else []

        return nothing


class _CountingEmbedder:
    model_name, dim = "m", 4

    def __init__(self, value: float) -> None:
        self.value = value
        self.texts: list[str] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.texts.extend(texts)
        return [[self.value] * 4 for _ in texts]


@pytest.mark.asyncio
async def test_a_branch_added_from_the_page_embeds_no_chunk_its_source_holds(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import bootstrap as bs
    from server.code.app.index import denylist as dl
    from server.code.app.index import gitrepo, ingest_headers
    from server.embedding import embedder as emb
    from server.settings import settings

    async def ls_tree(git_dir: str, head: str, prefixes: Any) -> list[str]:
        return ["a.py"]

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        return b"def f():\n    return 1\n"

    async def no_denylist(cfg: Any, head: str, show: Any) -> None:
        return None

    async def stamps(repo: Any, org: str, ns: str) -> None:
        return None

    monkeypatch.setattr(gitrepo, "ls_tree", ls_tree)
    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(dl, "load_denylist", no_denylist)
    monkeypatch.setattr(ingest_headers, "headers_first", lambda paths: list(paths))
    monkeypatch.setattr(bs, "record_backfill_stamps", stamps)
    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", False)
    bs.reset_embed_breaker()

    async def first_index(cfg: Any, repo: _SliceRepo, embedder: _CountingEmbedder) -> None:
        monkeypatch.setattr(emb, "get_embedder", lambda: embedder)
        monkeypatch.setattr(bs, "bootstrap_embedder", lambda: embedder)
        progress = await bs.index_slice(cfg, repo, "f" * 40)
        assert progress["stage"] in ("ready", "embedding")

    await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    source = repos.repo_for_namespace(ORG, "code-widgets")
    branch = repos.repo_for_namespace(ORG, out.namespace)
    assert source is not None and branch is not None
    assert (source.embed_reuse_from, branch.embed_reuse_from) == ("", "code-widgets")

    source_repo, source_embedder = _SliceRepo(), _CountingEmbedder(0.25)
    await first_index(source, source_repo, source_embedder)
    assert source_embedder.texts and source_repo.chunks, "the source embeds its own chunks"

    # The branch holds the same file: every chunk has a twin in the source.
    branch_repo = _SliceRepo({"code-widgets": source_repo.chunks})
    branch_embedder = _CountingEmbedder(0.75)
    await first_index(branch, branch_repo, branch_embedder)
    assert branch_embedder.texts == []
    assert [c["embedding"] for c in branch_repo.chunks] == [
        c["embedding"] for c in source_repo.chunks
    ]


def test_the_embed_exclude_of_a_row_reaches_its_entry() -> None:
    assert reg.row_to_config(_row(embed_exclude=["b/**", "a/**"])).embed_exclude == (
        "b/**",
        "a/**",
    )
    assert reg.row_to_config(_row()).embed_exclude == ()


_INDEXING_FIELDS = {
    "embed_exclude": ["bench/**"],
    "forge": "forgejo",
    "depends_on": ["code-other"],
    "scip_extra_producers": ["typescript"],
    "scip_ts_projects": ["web"],
    "include_contrib": 1,
    "include_contrib_paths": ["contrib/weave"],
    "ignore_file": ".indexignore",
}


@pytest.mark.asyncio
async def test_a_branch_of_an_operator_entry_is_registered_with_its_indexing_rules(
    plane, monkeypatch
) -> None:
    """The row `code.repo.add_branch` writes carries how the entry it came from is indexed:
    an operator entry spells the whole tree and can switch compiler tiers off, take in
    `contrib/` paths, name other namespaces its calls resolve into and embed-exclude globs.
    Passing only four fields to `_register` left every one of these at a row's default, so
    the branch embedded what its source excludes and ran tiers its source does not."""
    from server.settings import settings

    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps(
            [
                {
                    "namespace": "code-clickhouse",
                    "repo": "ClickHouse/ClickHouse",
                    "path_prefixes": "src/",
                    "exclude": ["src/gen/**"],
                    "embed_exclude": _INDEXING_FIELDS["embed_exclude"],
                    "exclude_generated": True,
                    "scip_producer": "python",
                    "scip_extra_producers": _INDEXING_FIELDS["scip_extra_producers"],
                    "scip_ts_projects": _INDEXING_FIELDS["scip_ts_projects"],
                    "include_contrib": True,
                    "include_contrib_paths": _INDEXING_FIELDS["include_contrib_paths"],
                    "ignore_file": _INDEXING_FIELDS["ignore_file"],
                    "depends_on": _INDEXING_FIELDS["depends_on"],
                    "forge": _INDEXING_FIELDS["forge"],
                }
            ]
        ),
    )
    reg.reset_for_tests()
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-clickhouse", branch="feat")
    )
    rows = [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]
    row = rows[-1]
    assert row["path_prefixes"] == ["src/"] and row["exclude"] == ["src/gen/**"]
    assert row["scip_producer"] == "python"
    for field, value in _INDEXING_FIELDS.items():
        assert row[field] == value, field


def test_the_registry_read_names_the_indexing_columns() -> None:
    from server.code.store.index.code_repos import CodeReposMixin

    seen: list[str] = []

    class _Recorder:
        async def query_all(self, sql: str, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            seen.append(sql)
            return []

    repo = CodeReposMixin.__new__(CodeReposMixin)
    repo._ch = _Recorder()  # type: ignore[attr-defined]
    asyncio.run(repo.registry_rows())
    for field in _INDEXING_FIELDS:
        assert field in seen[0], field


def test_the_indexing_fields_of_a_row_reach_its_entry() -> None:
    row = _row(
        embed_exclude=["bench/**"],
        forge="forgejo",
        depends_on=["code-other"],
        scip_extra_producers=["typescript"],
        scip_ts_projects=["web"],
        include_contrib=1,
        include_contrib_paths=["contrib/weave"],
        ignore_file=".indexignore",
    )
    cfg = reg.row_to_config(row)
    assert cfg.embed_exclude == ("bench/**",)
    assert (cfg.forge, cfg.depends_on) == ("forgejo", ("code-other",))
    assert (cfg.scip_extra_producers, cfg.scip_ts_projects) == (("typescript",), ("web",))
    assert cfg.include_contrib and cfg.include_contrib_paths == ("contrib/weave",)
    assert cfg.ignore_file == ".indexignore"


# --- a branch of an operator entry whose remote is a path on the server ------------------

# The read itself: `plane` puts a stand-in in its place.
_remote_has_branch = reg.remote_has_branch
_HEADS = {"main": "a" * 40, "release/1.2": "b" * 40, "release/1.3": "d" * 40}


def _operator_entry(
    monkeypatch: pytest.MonkeyPatch, plane: Any, remote: str, repo: str
) -> list[tuple[list[str], dict[str, Any]]]:
    """An operator entry `code-widgets` of `repo` over `remote`, restricted, with path
    rules and a first index. Returns the repository jobs a read of it starts, each
    answered as a repository holding `_HEADS` would."""
    from server.code.app.index import sandbox
    from server.settings import settings

    entry = {
        "namespace": "code-widgets",
        "repo": repo,
        "git_remote": remote,
        "git_branch": "main",
        "classification": "restricted",
        "path_prefixes": "src/",
        "exclude": ["src/gen/**"],
        "exclude_generated": False,  # a row's own default is True
        "scip_producer": "python",
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    monkeypatch.setattr(sandbox, "_SEATBELT", False)  # no ssh refusal of the entry, on any host
    reg.reset_for_tests()
    plane.ch.heads["code-widgets"] = "c" * 40
    started: list[tuple[list[str], dict[str, Any]]] = []

    async def _run(argv: Any, **options: Any) -> Any:
        started.append((list(argv), options))
        sha = _HEADS.get(argv[-1].removeprefix("refs/heads/"))
        return sandbox.JobResult(0, f"{sha}\t{argv[-1]}\n".encode() if sha else b"", b"")

    monkeypatch.setattr(sandbox, "run_job", _run)
    monkeypatch.setattr(reg, "remote_has_branch", _remote_has_branch)
    return started


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repo", "provider"),
    [("git.example.com/team/widgets", "git"), ("acme/widgets", "github")],
    ids=["named-by-host", "named-as-github"],
)
async def test_a_branch_of_an_operator_entry_over_a_path_is_registered(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, repo: str, provider: str
) -> None:
    """The operator's entry reads a repository at a path on the server. An admin of it
    names a branch, no path: the read runs on the entry's path with no network, and the
    row holds that path, the entry's name, classification and rules. The provider is the
    one the entry's index status names, read from its name where the remote is a path."""
    from server.code.app.index import gitrepo

    mirror = str(tmp_path / "mirrors" / "widgets.git")
    started = _operator_entry(monkeypatch, plane, mirror, repo)
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    ((argv, options),) = started
    assert argv[:2] == ["git", "ls-remote"] and argv[-2:] == [mirror, "refs/heads/release/1.2"]
    assert options["readonly"] == [Path(mirror)] and "network" not in options
    namespace = "code-widgets-release-1-2"
    assert out.model_dump() == {
        "org": ORG,
        "namespace": namespace,
        "repo": repo,
        "remote": mirror,
        "provider": provider,
        "branch": "release/1.2",
        "join_policy": "approval",
        "classification": "restricted",
        "index_stage": "queued",
        "my_role": "admin",
        "remote_head": "b" * 40,
        "also": [],
        "skipped": [],
    }
    (row,) = _registered(plane)
    stamps = {"created_at", "updated_at", "version"}
    assert {k: v for k, v in row.items() if k not in stamps} == {
        "org": ORG,
        "namespace": namespace,
        "repo": repo,
        "git_remote": mirror,
        "git_branch": "release/1.2",
        "path_prefixes": ["src/"],
        "exclude": ["src/gen/**"],
        "exclude_generated": False,
        "scip_producer": "python",
        "row_kind": "page",
        "classification": "restricted",
        "join_policy": "approval",
        "github_token_enc": "",
        "git_proxy_identity": "",
        "base_namespace": "code-widgets",
        "name_stem": "",
        # a branch takes its trunk's readers unless the call says not to
        "inherits_trunk_access": 1,
        "created_by": "alice@x",
        "active": True,
        "indexer": "local",
        "org_readable": 0,
        "trunk": 0,
        **reg.indexing_columns(repos.repo_for_namespace(ORG, "code-widgets")),
    }
    # read back: an entry of the registry over a path, which the workers clone as they
    # clone any such entry
    cfg = repos.repo_for_namespace(ORG, namespace)
    assert cfg is not None and (cfg.source, cfg.git_remote) == ("registry", mirror)
    assert gitrepo.is_local_remote(cfg.git_remote) and cfg.provider == out.provider
    # a branch the repository lacks
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="nope")
        )
    assert ei.value.to_detail()["code"] == "REMOTE_REFUSED"
    assert ei.value.to_detail()["message"] == f"{repo} has no branch named 'nope'"
    assert len(_registered(plane)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "written", ["relative", "two-relative-parts", "two-parts-and-a-slash", "file-url"]
)
async def test_a_branch_holds_the_path_as_the_operator_entry_writes_it(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, written: str
) -> None:
    """The row and the answer hold the entry's remote as the entry writes it, so the
    branch and the entry name one repository to every reader of the registry. The read
    names it as the clone does: a relative path made absolute from the server's working
    directory, a `file` URL as written. A path of two relative parts reads as a GitHub
    name wherever a remote is parsed, with a trailing `/` too, which the parse drops: the
    provider is then `github` whatever the entry's `repo` is."""
    from server.code.app.index import gitrepo

    monkeypatch.chdir(tmp_path)
    mirror = os.path.join(os.getcwd(), "mirrors", "widgets.git")
    remote, named, provider = {
        "relative": ("./mirrors/widgets.git", mirror, "git"),
        "two-relative-parts": ("mirrors/widgets.git", mirror, "github"),
        "two-parts-and-a-slash": ("mirrors/widgets.git/", mirror, "github"),
        "file-url": (f"file://{mirror}", f"file://{mirror}", "git"),
    }[written]
    repo = "git.example.com/team/widgets"
    started = _operator_entry(monkeypatch, plane, remote, repo)
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    ((argv, options),) = started
    upload_pack = gitrepo.upload_pack_args(named)
    assert len(upload_pack) == 1 and upload_pack[0].startswith("--upload-pack=")
    assert argv == [
        "git",
        "ls-remote",
        *upload_pack,
        "--heads",
        "--",
        named,
        "refs/heads/release/1.2",
    ]
    assert options["readonly"] == [Path(mirror)] and "network" not in options
    assert (out.repo, out.remote, out.provider) == (repo, remote, provider)
    assert (out.namespace, out.remote_head) == ("code-widgets-release-1-2", "b" * 40)
    (row,) = _registered(plane)
    assert (row["repo"], row["git_remote"], row["git_branch"]) == (repo, remote, "release/1.2")
    cfg = repos.repo_for_namespace(ORG, out.namespace)
    assert cfg is not None and (cfg.source, cfg.git_remote) == ("registry", remote)
    assert gitrepo.is_local_remote(cfg.git_remote) and cfg.provider == provider
    # the entry answers the same provider, so the two agree in `code.index_status`
    entry = repos.repo_for_namespace(ORG, "code-widgets")
    assert entry is not None and entry.provider == provider


@pytest.mark.asyncio
async def test_a_branch_of_a_branch_over_a_path_is_read_at_the_path_its_row_holds(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A branch added from an operator entry over a path is a registry row that holds the
    path. A further branch added from that row is read at the same path, with no network,
    and holds it too: the row's remote is read as the entry's is. It is restricted as the
    first branch's row is, which took that from the operator's entry."""
    mirror = str(tmp_path / "mirrors" / "widgets.git")
    repo = "git.example.com/team/widgets"
    started = _operator_entry(monkeypatch, plane, mirror, repo)
    first = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    assert first.namespace == "code-widgets-release-1-2"
    started.clear()
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace=first.namespace, branch="release/1.3")
    )
    ((argv, options),) = started
    assert argv[:2] == ["git", "ls-remote"] and argv[-2:] == [mirror, "refs/heads/release/1.3"]
    assert options["readonly"] == [Path(mirror)] and "network" not in options
    assert (first.classification, first.join_policy) == ("restricted", "approval")
    assert out.model_dump() == {
        **first.model_dump(),
        "namespace": "code-widgets-release-1-3",
        "branch": "release/1.3",
        "remote_head": "d" * 40,
    }
    was, row = _registered(plane)
    stamps = {"created_at", "updated_at", "version"}
    assert {k: v for k, v in row.items() if k not in stamps} == {
        **{k: v for k, v in was.items() if k not in stamps},
        "namespace": "code-widgets-release-1-3",
        "git_branch": "release/1.3",
        "base_namespace": first.namespace,
    }
    assert (row["repo"], row["git_remote"], row["classification"]) == (repo, mirror, "restricted")
    # a branch already added is refused, whichever entry it is asked of
    for source in ("code-widgets", first.namespace):
        with pytest.raises(ValidationError) as ei:
            await admin.handle_code_repo_add_branch(
                CodeRepoAddBranchInput(org=ORG, namespace=source, branch="release/1.2")
            )
        assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    assert len(_registered(plane)) == 2


def _repository(root: Path) -> tuple[Path, str]:
    """A repository under `root` with `main` and, one commit behind it, `release/1.2`:
    its path and that branch's head."""
    from tests.unit.git_repo import git

    source = root / "mirrors" / "widgets"
    source.mkdir(parents=True)
    git(source, "init", "-q", "-b", "main")
    (source / "main.py").write_text("print('ok')\n")
    git(source, "add", "main.py")
    git(source, "commit", "-qm", "initial")
    git(source, "branch", "release/1.2")
    (source / "main.py").write_text("print('later')\n")
    git(source, "commit", "-qam", "later")
    head = git(source, "rev-parse", "release/1.2").strip()
    assert head != git(source, "rev-parse", "main").strip()
    return source, head


def _host_without_the_sandbox(
    monkeypatch: pytest.MonkeyPatch, plane: Any, remote: str
) -> list[tuple[list[str], dict[str, Any]]]:
    """The operator entry `code-widgets` over `remote` on a host with no sandbox, where
    LOOM_CODE_SELF_SERVICE_PLATFORM_ADMIN_ONLY is on and a platform admin calls. Returns
    the plain processes its repository jobs start, each run as the server runs it."""
    from server.code.app.index import sandbox
    from server.settings import settings

    run_job, run_plain = sandbox.run_job, sandbox._run_plain
    _operator_entry(monkeypatch, plane, remote, "git.example.com/team/widgets")
    plain: list[tuple[list[str], dict[str, Any]]] = []

    async def _plain(argv: Any, **job: Any) -> Any:
        plain.append((list(argv), job))
        return await run_plain(argv, **job)

    async def _sandboxed(argv: Any, **job: Any) -> Any:
        raise AssertionError(f"this host has no sandbox: {argv}")

    monkeypatch.setattr(sandbox, "run_job", run_job)  # the job itself, not a stand-in
    monkeypatch.setattr(sandbox, "_run_plain", _plain)
    monkeypatch.setattr(sandbox, "run_sandboxed", _sandboxed)
    monkeypatch.setattr(sandbox, "_available", False)
    monkeypatch.setattr(settings, "code_self_service_platform_admin_only", True)
    set_current_auth(_platform_admin())
    return plain


@pytest.mark.asyncio
async def test_under_the_git_waiver_a_branch_over_a_path_is_read_by_a_plain_process(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A host without the sandbox refuses the op, and LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED
    admits it for a platform admin. The read of the entry's path is then a plain process
    on the server, as the entry's own clone and fetches are there: git runs on the
    repository at the path and the branch is registered. The branch's git jobs run there
    too; nothing of it that runs the repository's code does."""
    from server.code.app.index import compiler_tier, gitrepo
    from server.settings import settings

    source, head = _repository(tmp_path)
    plain = _host_without_the_sandbox(monkeypatch, plane, str(source))
    request = CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(request)
    assert ei.value.to_detail()["code"] == "SANDBOX_UNAVAILABLE"
    assert plain == [] and _registered(plane) == []

    monkeypatch.setattr(settings, "code_self_service_git_unsandboxed", True)
    out = await admin.handle_code_repo_add_branch(request)
    ((argv, job),) = plain
    assert argv == [
        "git",
        "ls-remote",
        *gitrepo.upload_pack_args(str(source)),
        "--heads",
        "--",
        str(source),
        "refs/heads/release/1.2",
    ]
    assert "network" not in job and "network_git" not in job
    assert (out.remote, out.remote_head, out.index_stage) == (str(source), head, "queued")
    (row,) = _registered(plane)
    assert (row["git_remote"], row["git_branch"], row["created_by"]) == (
        str(source),
        "release/1.2",
        "ops@x",
    )
    # What the workers then run of it on this host, with the setting on or off: its git
    # jobs and the tiers that run none of its build (Go, Python, TypeScript), and no tier
    # that runs it (C/C++, JVM).
    cfg = repos.repo_for_namespace(ORG, out.namespace)
    assert cfg is not None and cfg.source == "registry"
    for waived in (True, False):
        monkeypatch.setattr(settings, "code_self_service_git_unsandboxed", waived)
        assert compiler_tier.unsandboxed_skip(cfg, "code_ingest", git_only=True) == ""
        assert compiler_tier.unsandboxed_skip(cfg, "code_scip_go_delta") == ""
        assert compiler_tier.unsandboxed_skip(cfg, "code_scip_delta", runs_repo_code=True) == (
            compiler_tier.UNSANDBOXED_SKIP
        )
    # with LOOM_CODE_SANDBOX_REQUIRED nothing of it runs there
    monkeypatch.setattr(settings, "code_sandbox_required", True)
    assert compiler_tier.unsandboxed_skip(cfg, "code_ingest", git_only=True) == (
        compiler_tier.SANDBOX_REQUIRED_SKIP
    )


@pytest.mark.asyncio
async def test_under_the_git_waiver_a_file_url_with_no_authority_is_read_by_a_plain_process(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An entry written `file://<path>` takes a branch under the waiver: one plain
    process reads the URL as written, and the branch's row holds the URL as written."""
    from server.settings import settings

    source, head = _repository(tmp_path)
    remote = f"file://{source}"
    plain = _host_without_the_sandbox(monkeypatch, plane, remote)
    monkeypatch.setattr(settings, "code_self_service_git_unsandboxed", True)
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    ((argv, _job),) = plain
    assert argv[-4:] == ["--heads", "--", remote, "refs/heads/release/1.2"]
    assert (out.remote, out.remote_head) == (remote, head)
    (row,) = _registered(plane)
    assert (row["git_remote"], row["git_branch"]) == (remote, "release/1.2")


_TAKES_NO_BRANCH = (
    "'code-widgets' takes no branch: the file URL of the operator's entry holds user info "
    "that can be a credential, which a branch would store and show; ask the operator to "
    "rewrite it as a path on the server"
)
_CANNOT_HOLD = (
    "'code-widgets' takes no branch: the remote of the operator's entry is one code.repo.add "
    "does not take, which a branch would copy; ask the operator to rewrite it as a path on "
    "the server or as a remote code.repo.add takes"
)
# URLs an operator's entry is not read with: the parser refuses each for a credential.
_CREDENTIAL_URLS = {
    "user-and-token": "https://x-access-token:ghp_operator@github.com/acme/widgets.git",
    "token-as-user": "https://ghp_operator@github.com/acme/widgets.git",
    "ssh-password": "ssh://git:ghp_operator@git.example.com/acme/widgets.git",
}


@pytest.mark.asyncio
async def test_a_branch_of_an_operator_entry_whose_file_url_holds_user_info_is_refused(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator's entry keeps a `file` URL as written, user info in its authority
    included: the loader's check reads https and ssh URLs alone. A branch of that entry
    is refused before any job: its row and the answer would hold the URL. The sentence
    names the entry the caller named and whose URL it is, and shows nothing of the
    URL."""
    remote = "file://ghp_operator@host/srv/mirrors/widgets.git"
    started = _operator_entry(monkeypatch, plane, remote, "acme/widgets")
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )
    assert ei.value.to_detail()["code"] == "REMOTE_REFUSED"
    assert ei.value.to_detail()["message"] == _TAKES_NO_BRANCH
    assert started == [] and _registered(plane) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", _CREDENTIAL_URLS.values(), ids=_CREDENTIAL_URLS)
async def test_an_operator_entry_whose_url_holds_a_credential_is_no_entry_to_add_a_branch_to(
    plane, monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    """An operator's entry whose URL holds a user name under https, or a password, is not
    read, so its namespace names no entry: a branch of it answers as for a namespace
    that is no repository index, before any job, stores no row and shows nothing of the
    URL."""
    started = _operator_entry(monkeypatch, plane, remote, "acme/widgets")
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )
    assert ei.value.to_detail()["code"] == "NOT_A_REPO"
    assert ei.value.to_detail()["message"] == "code-widgets is not a repository index"
    assert started == [] and _registered(plane) == []


# Operator entries' remotes that `code.repo.add` refuses for another reason than a
# credential, each one an operator entry can hold.
_REMOTES_NO_ROW_HOLDS = {
    "query": "https://github.com/acme/widgets.git?access_token=ghp_operator",
    # git reads the scheme as ssh, where the user name is a login: the entry clones
    "git-ssh-login": "git+ssh://git@git.example.com/acme/widgets.git",
    "http": "http://git.example.com/acme/widgets.git",
    "cannot-be-split": "https://user:ghp_operator@[x/acme/widgets.git",
    # brackets hold an IPv6 address alone: the split takes a name and a port inside them
    "name-in-brackets": "ssh://git@[v1.made-up:2222]/acme/api.git",
    # a square bracket stands only around the address in the host position
    "bracket-in-the-login": "ssh://[git.example]@v1.made-up:2222/acme/api.git",
    "bracket-in-the-path": "git@git.example:acme@[v1.made-up]:api.git",
    "dot-segment": "https://github.com/acme/./widgets.git",  # an HTTPS URL as it is
    "file-url-host": "file://somehost/srv/mirrors/widgets.git",
    "file-url-localhost": "file://localhost/srv/mirrors/widgets.git",
    "file-url-escaped-user-info": "file://user%3Aghp_operator%40host/srv/mirrors/widgets.git",
    # git decodes the escape and reads a path from it
    "file-url-escaped-slash": "file://%2Fsrv/mirrors/widgets.git",
    # a port is a number from 1 to 65535
    "port-0": "https://git.example:0/acme/api.git",
    # `login@host:path`: its path starts with no `//`, its login with no `-`
    "path-starts-with-two-slashes": "git@git.example://acme/api.git",
    "login-starts-with-a-dash": "-git@git.example:acme/api.git",
    # every character of a remote prints
    "del-in-the-path": "git@git.example:acme/api\x7f.git",
    "tab-after-the-scheme": "https:\t//git.example/acme/api.git",
    # the user info of an SSH URL holds no `:`
    "colon-ends-the-user-info": "ssh://git:@git.example:2222/acme/api.git",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", _REMOTES_NO_ROW_HOLDS.values(), ids=_REMOTES_NO_ROW_HOLDS)
async def test_a_branch_of_an_operator_entry_whose_remote_the_registry_cannot_hold_is_refused(
    plane, monkeypatch: pytest.MonkeyPatch, remote: str
) -> None:
    """What else the registry refuses in a remote it stores is refused for a branch too,
    before any job, in one sentence for the admin of the entry, who named no URL: it
    names the entry, says whom to ask, and shows nothing of the URL or of the words the
    parse has for it. The sentence is true of each: `code.repo.add` takes none of them,
    an HTTPS URL with a dot segment in its path included. A login name under a scheme
    the registry does not take is not called a credential."""
    started = _operator_entry(monkeypatch, plane, remote, "acme/widgets")
    # no add takes it either, so what the sentence says of it holds
    with pytest.raises(ValidationError) as add:
        await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=remote, branch="main"))
    assert add.value.to_detail()["code"] == "BAD_REPO"
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )
    assert ei.value.to_detail()["code"] == "REMOTE_REFUSED"
    assert ei.value.to_detail()["message"] == _CANNOT_HOLD
    assert started == [] and _registered(plane) == []


@pytest.mark.asyncio
async def test_a_branch_of_an_operator_entry_whose_remote_ends_with_a_character_that_does_not_print_is_refused(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `code.repo.add_branch` reads the remote of an entry without its ends,
    as the parse does: a branch's row copies the text as the entry holds it, so an entry
    whose remote ends with a character that does not print takes no branch, before any
    job, in the sentence of a remote the registry cannot hold."""
    remote = "https://git.example/acme/api.git\u00a0"
    started = _operator_entry(monkeypatch, plane, remote, "acme/api")
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )
    assert ei.value.to_detail()["code"] == "REMOTE_REFUSED"
    assert ei.value.to_detail()["message"] == _CANNOT_HOLD
    assert started == [] and _registered(plane) == []


@pytest.mark.asyncio
async def test_a_branch_hands_on_the_refusal_of_the_outbound_host_allowlist(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `code.repo.add_branch` answers a validation error, or another code or
    status than `EGRESS_REFUSED` and 503, where the job of its branch probe is refused
    by the outbound host allowlist, or when it registers a branch of that entry."""
    from server.code.domain.index.state import EGRESS_REMOTE_REFUSAL
    from server.core.errors import EgressRefused

    async def _refused(*a: Any, **kw: Any) -> str:
        raise EgressRefused(EGRESS_REMOTE_REFUSAL)

    _operator_entry(monkeypatch, plane, "https://git.example/acme/api.git", "acme/api")
    monkeypatch.setattr(reg, "remote_has_branch", _refused)
    with pytest.raises(EgressRefused) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )
    assert not isinstance(ei.value, ValidationError | ValueError)
    assert (ei.value.to_detail()["code"], ei.value.status_code) == ("EGRESS_REFUSED", 503)
    assert str(ei.value) == EGRESS_REMOTE_REFUSAL and _registered(plane) == []


_ROW_CANNOT_HOLD = (
    "'code-team' takes no branch: the remote of this entry is one code.repo.add does not "
    "take, which a branch would copy; where the repository has a remote code.repo.add takes, "
    "remove the entry and add it by that remote, and where it has none ask the operator to "
    "list it over a path on the server"
)
# The repository of the row below, by every form of remote `code.repo.add` reads: the
# bracket is part of its path, so each form holds it, written or percent-encoded.
_REMOTES_OF_THE_ROW = (
    "git@git.example:acme/[team].git",
    "ssh://git@git.example/acme/[team].git",
    "https://git.example/acme/[team].git",
    "https://git.example/acme/%5Bteam%5D.git",
)


@pytest.mark.asyncio
async def test_a_branch_of_a_registry_row_whose_remote_the_parser_refuses_is_refused_in_its_own_words(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registry row can hold a remote `code.repo.add` does not take, such as one with
    a square bracket in its path. A branch of that row is refused before any job, as a
    branch of an operator's entry is, and in a sentence for the row's admin: the
    operator holds no such entry, so the sentence calls the row no
    entry of the operator's. A removal erases the row's namespace, so the sentence asks
    one only of a repository an add takes back. For a repository no add takes, as this
    row's, it names the other route: an entry of the operator's over a path on the
    server. It shows nothing of the remote."""
    from server.code.app.index import sandbox

    remote = _REMOTES_OF_THE_ROW[0]
    stored = _row(
        namespace="code-team", repo="git.example/acme/[team]", git_remote=remote, row_kind="page"
    )
    plane.ch.inserted.append(("loom.code_repos", [stored]))
    plane.ch.heads["code-team"] = "c" * 40  # its first index is built
    monkeypatch.setattr(sandbox, "_SEATBELT", False)  # no ssh refusal of the row, on any host
    started: list[list[str]] = []

    async def _run(argv: Any, **_options: Any) -> Any:
        started.append(list(argv))
        return sandbox.JobResult(0, f"{'b' * 40}\t{argv[-1]}\n".encode(), b"")

    monkeypatch.setattr(sandbox, "run_job", _run)
    monkeypatch.setattr(reg, "remote_has_branch", _remote_has_branch)
    # no add takes the repository, by the remote as stored or by another form of it, so
    # the sentence asks no removal of this row
    for form in _REMOTES_OF_THE_ROW:
        with pytest.raises(ValidationError) as add:
            await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=form, branch="main"))
        assert add.value.to_detail()["code"] == "BAD_REPO"
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-team", branch="release/1.2")
        )
    # the entry asked of is the row, read with its remote as stored
    entry = repos.repo_for_namespace(ORG, "code-team")
    assert entry is not None and (entry.source, entry.git_remote) == ("registry", remote)
    assert ei.value.to_detail()["code"] == "REMOTE_REFUSED"
    message = ei.value.to_detail()["message"]
    assert message == _ROW_CANNOT_HOLD
    # the removal stands after its condition, and the route with no removal is named
    condition = message.index("where the repository has a remote code.repo.add takes")
    assert condition < message.index("remove the entry") < message.index("where it has none")
    assert "operator's entry" not in message and "[team]" not in message
    assert started == [] and _registered(plane) == [stored]


@pytest.mark.asyncio
async def test_an_operator_entry_over_a_path_that_holds_a_square_bracket_takes_a_branch(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The route the sentence of a registry row names for a repository no `code.repo.add`
    takes holds for that repository: listed by the operator over a path on the server,
    it takes a branch, the read runs on the path, and the branch's row holds the path
    as the entry writes it, square bracket included."""
    mirror = str(tmp_path / "mirrors" / "[team].git")
    started = _operator_entry(monkeypatch, plane, mirror, "git.example/acme/[team]")
    out = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
    )
    ((argv, options),) = started
    assert argv[-2:] == [mirror, "refs/heads/release/1.2"]
    assert options["readonly"] == [Path(mirror)] and "network" not in options
    (row,) = _registered(plane)
    assert (out.remote, out.remote_head) == (mirror, "b" * 40)
    assert (row["repo"], row["git_remote"], row["git_branch"]) == (
        "git.example/acme/[team]",
        mirror,
        "release/1.2",
    )


@pytest.mark.asyncio
async def test_a_full_org_is_refused_before_the_entry_s_remote_is_checked(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check of the entry's remote is the last one before the read: an org with no
    room for another repository answers its quota for an entry whose remote takes no
    branch too, and no job starts."""
    started = _operator_entry(monkeypatch, plane, _REMOTES_NO_ROW_HOLDS["http"], "acme/widgets")
    plane.ch.count = 3
    with pytest.raises(RepoQuotaError) as quota:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )
    assert quota.value.to_detail()["code"] == "REPO_QUOTA"
    assert started == [] and _registered(plane) == []


# --- no caller but the one user of a single-user server names a path ---------------------

_PATHS = {"absolute": "/srv/repo", "relative": "./repo", "file-url": "file:///srv/repo"}
_NO_PATH = b"repository must use HTTPS or SSH; local and file remotes are not allowed"


def _a_repository_wherever_a_read_looks(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The real reads of a remote, each repository job answered as a repository whose
    one branch is `main` would: a path that reached a read would be listed, and an add
    of it registered. Returns the jobs started."""
    from server.code.app.index import sandbox

    started: list[list[str]] = []
    sha = "a" * 40

    async def _run(argv: Any, **_options: Any) -> Any:
        started.append(list(argv))
        symref = f"ref: refs/heads/main\tHEAD\n{sha}\tHEAD\n" if "--symref" in argv else ""
        return sandbox.JobResult(0, f"{symref}{sha}\trefs/heads/main\n".encode(), b"")

    monkeypatch.setattr(sandbox, "run_job", _run)
    monkeypatch.setattr(reg, "remote_has_branch", _remote_has_branch)
    return started


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _PATHS.values(), ids=_PATHS)
async def test_code_repo_add_refuses_a_path_before_any_job(
    plane, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A read of a path on the server is one `code.repo.add_branch` starts, on the path
    an operator configured, or one the one user of a single-user server names under a
    listed directory. From a caller with a token `code.repo.add` takes a remote, and
    refuses a path in the parse's words, with a branch named or left for the remote's
    default: no job starts and nothing is stored."""
    started = _a_repository_wherever_a_read_looks(monkeypatch)
    for branch in ("main", ""):
        with pytest.raises(ValidationError) as ei:
            await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=path, branch=branch))
        detail = ei.value.to_detail()
        assert detail["code"] == "BAD_REPO" and detail["message"].encode() == _NO_PATH
    assert started == []
    assert (plane.ch.inserted, plane.grants, plane.states) == ([], [], [])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _PATHS.values(), ids=_PATHS)
async def test_code_repo_remote_branches_refuses_a_path_before_any_job(
    plane, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """`code.repo.remote_branches` lists what a remote shows for a caller's own text: it
    refuses a path in the same words, so no op lists the branches at a path on the
    server for a caller with a token."""
    started = _a_repository_wherever_a_read_looks(monkeypatch)
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_remote_branches(
            CodeRepoRemoteBranchesInput(org=ORG, repo=path)
        )
    detail = ei.value.to_detail()
    assert detail["code"] == "BAD_REPO" and detail["message"].encode() == _NO_PATH
    assert started == []
    assert (plane.ch.inserted, plane.grants, plane.states) == ([], [], [])


# --- a name for the namespace ----------------------------------------------------------


def _page_rows(plane: Any) -> list[dict[str, Any]]:
    return [r for t, rows in plane.ch.inserted if t == "loom.code_repos" for r in rows]


@pytest.mark.asyncio
async def test_a_named_add_and_its_branches_sit_beside_a_repository_of_the_same_last_name(
    plane,
) -> None:
    """`team-a/api` takes `code-api`; `team-b/api` named `api-b` takes `code-api-b`, and a
    branch added to it later follows the name. Without the name the second add is refused."""
    first = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="team-a/api", branch="main")
    )
    assert first.namespace == "code-api"
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="team-b/api", branch="main")
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="team-b/api", branch="main", name="api-b")
    )
    assert out.namespace == "code-api-b"
    # kept on the row, so a restart and `repo_for_namespace` read the same stem
    assert _page_rows(plane)[-1]["name_stem"] == "api-b"
    cfg = repos.repo_for_namespace(ORG, "code-api-b")
    assert cfg is not None and cfg.name_stem == "api-b"
    plane.ch.heads["code-api-b"] = "b" * 40  # its first index is done
    branch = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-api-b", branch="dev")
    )
    assert branch.namespace == "code-api-b-dev"
    assert _page_rows(plane)[-1]["name_stem"] == "api-b"
    plane.ch.heads["code-api"] = "c" * 40
    other = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-api", branch="dev")
    )
    assert other.namespace == "code-api-dev"


@pytest.mark.asyncio
async def test_only_main_and_master_take_the_name_unsuffixed(plane) -> None:
    """The rule is main's for every repository, named or not: a named repository whose
    default branch is `trunk` gets `code-api-b-trunk`, and `main` added later `code-api-b`."""
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="team-b/api", branch="trunk", name="api-b")
    )
    assert out.namespace == "code-api-b-trunk"
    plane.ch.heads["code-api-b-trunk"] = "b" * 40
    main = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-api-b-trunk", branch="main")
    )
    assert main.namespace == "code-api-b"


@pytest.mark.asyncio
async def test_the_branches_chosen_at_a_named_add_follow_its_name(plane) -> None:
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="team-b/api", branch="main", name="api-b", branches=["dev"])
    )
    assert out.namespace == "code-api-b"
    assert [a["namespace"] for a in out.also] == ["code-api-b-dev"] and out.skipped == []
    assert [r["name_stem"] for r in _page_rows(plane)] == ["api-b", "api-b"]


@pytest.mark.asyncio
async def test_a_name_that_makes_a_taken_namespace_is_refused(plane) -> None:
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="team-a/api", branch="main"))
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="team-b/other", branch="main", name="api")
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    assert len(_page_rows(plane)) == 1


@pytest.mark.parametrize("name", ["Api", "api_b", "-api", "api-", "api--b", "api b", "v" * 57])
def test_a_name_that_is_no_namespace_stem_is_refused_by_the_input(name: str) -> None:
    from pydantic import ValidationError as ModelError

    with pytest.raises(ModelError):
        CodeRepoAddInput(org=ORG, repo="acme/widgets", name=name)


def test_the_longest_name_still_leaves_a_branch_its_own_namespace() -> None:
    """At 57 characters the cut at 63 dropped the hyphen and the branch took the stem's
    namespace; 56 keeps `code-<name>-` and one character of the branch inside 63."""
    widest = CodeRepoAddInput(org=ORG, repo="acme/widgets", name="v" * 56)
    base = reg.namespace_for("acme/widgets", "main", widest.name)
    branch = reg.namespace_for("acme/widgets", "dev", widest.name)
    assert (len(base), len(branch)) == (61, 63) and branch != base


@pytest.mark.asyncio
async def test_an_add_that_names_nothing_is_unchanged(plane) -> None:
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")
    )
    assert out.namespace == "code-widgets"
    assert _page_rows(plane)[0]["name_stem"] == ""
    cfg = repos.repo_for_namespace(ORG, "code-widgets")
    assert cfg is not None and cfg.name_stem == ""
    plane.ch.heads["code-widgets"] = "b" * 40
    branch = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="26.8")
    )
    assert branch.namespace == "code-widgets-26-8"
    assert [r["name_stem"] for r in _page_rows(plane)] == ["", ""]


def test_the_registry_read_names_the_stem_column() -> None:
    from server.code.store.index.code_repos import CodeReposMixin

    seen: list[str] = []

    class _Recorder:
        async def query_all(self, sql: str, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            seen.append(sql)
            return []

    repo = CodeReposMixin.__new__(CodeReposMixin)
    repo._ch = _Recorder()  # type: ignore[attr-defined]
    asyncio.run(repo.registry_rows())
    assert "name_stem" in seen[0]
    from server.core.cell_ch import WHOLE_SQL

    assert WHOLE_SQL in seen[0]
    assert reg.row_to_config(_row(name_stem="api-b")).name_stem == "api-b"
    assert reg.row_to_config(_row()).name_stem == ""


# --- a name for the repository ---------------------------------------------------------


@pytest.mark.asyncio
async def test_an_add_with_a_repo_name_stores_the_entry_under_that_name(plane) -> None:
    """`repo_name` is the entry's `repo`, as an operator's entry names it; the namespace
    takes its last part, and a branch chosen at the add follows it."""
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG,
            repo="acme/widgets",
            branch="main",
            repo_name="acme/widgets-lite",
            branches=["dev"],
        )
    )
    assert (out.repo, out.namespace) == ("acme/widgets-lite", "code-widgets-lite")
    assert [a["namespace"] for a in out.also] == ["code-widgets-lite-dev"]
    assert [r["repo"] for r in _page_rows(plane)] == ["acme/widgets-lite"] * 2
    cfg = repos.repo_for_namespace(ORG, "code-widgets-lite")
    assert cfg is not None and cfg.repo == "acme/widgets-lite"
    assert cfg.git_remote == "https://github.com/acme/widgets.git"


@pytest.mark.asyncio
async def test_a_write_claim_is_held_to_the_name_a_repo_name_gives(plane) -> None:
    """Fails where the reach of a scoped token is asked of the namespace the remote's own
    name would get, on the add or on its other branches."""
    call: dict[str, Any] = {
        "org": ORG,
        "repo": "acme/widgets",
        "branch": "main",
        "repo_name": "acme/widgets-lite",
        "branches": ["dev"],
    }
    set_current_auth(_writing_to("code-widgets", "code-widgets-dev"))
    with pytest.raises(AuthInsufficientError):
        await admin.handle_code_repo_add(CodeRepoAddInput(**call))
    assert _page_rows(plane) == []
    set_current_auth(_writing_to("code-widgets-lite", "code-widgets-lite-dev"))
    out = await admin.handle_code_repo_add(CodeRepoAddInput(**call))
    assert out.namespace == "code-widgets-lite"
    assert [a["namespace"] for a in out.also] == ["code-widgets-lite-dev"]


@pytest.mark.asyncio
async def test_a_second_name_over_one_remote_is_a_repository_of_its_own(plane) -> None:
    """The same remote under another name, on another branch, is another repository: its
    branches are its own and its first branch is its trunk. The branch the first name
    indexes is not indexed again under the second."""
    from server.code.app.memory_links import trunk_namespace

    first = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main")
    )
    plane.ch.heads[first.namespace] = "b" * 40
    await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace=first.namespace, branch="dev")
    )
    second = await admin.handle_code_repo_add(
        CodeRepoAddInput(
            org=ORG,
            repo="acme/widgets",
            branch="26.8",
            repo_name="acme/widgets-lite",
            confirm="acme/widgets-lite",
        )
    )
    assert (second.repo, second.namespace) == ("acme/widgets-lite", "code-widgets-lite-26-8")
    assert [c.namespace for c in repos.repo_members(ORG, "acme/widgets")] == [
        "code-widgets",
        "code-widgets-dev",
    ]
    assert [c.namespace for c in repos.repo_members(ORG, "acme/widgets-lite")] == [
        "code-widgets-lite-26-8"
    ]
    assert trunk_namespace(ORG, "code-widgets-dev") == "code-widgets"
    assert trunk_namespace(ORG, "code-widgets-lite-26-8") == "code-widgets-lite-26-8"
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo="acme/widgets", branch="dev", repo_name="acme/widgets-lite"
            )
        )
    assert ei.value.to_detail()["code"] == "REPO_EXISTS"
    plane.ch.heads[second.namespace] = "c" * 40
    joined = await admin.handle_code_repo_add_branch(
        CodeRepoAddBranchInput(org=ORG, namespace=second.namespace, branch="27.1")
    )
    assert (joined.repo, joined.namespace) == ("acme/widgets-lite", "code-widgets-lite-27-1")


def _over_widgets(monkeypatch: pytest.MonkeyPatch, *entries: tuple[str, str, str]) -> None:
    """An operator's entries over acme/widgets, each (namespace, repo, branch)."""
    from server.settings import settings

    listed = [
        {"org": ORG, "namespace": ns, "repo": repo, "git_branch": branch}
        | {"git_remote": "https://github.com/acme/widgets.git", "git_dir": "/srv/widgets.git"}
        for ns, repo, branch in entries
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(listed))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "repo_name", "asked"),
    [
        ("acme/widgets", "acme/widgets-lite", "acme/widgets-lite"),
        ("acme/internal-name", "", "acme/widgets"),
    ],
    ids=["a name beside the remote's", "the remote's beside a name"],
)
async def test_a_second_name_for_a_remote_is_added_once_confirmed(
    plane, monkeypatch: pytest.MonkeyPatch, held: str, repo_name: str, asked: str
) -> None:
    """Fails where an add gives a remote of the org another name with no confirmation, or
    names the index the caller may not read. The same call with `confirm` goes through, its
    other branches with it, and a further add under the name asks nothing."""
    _over_widgets(monkeypatch, ("code-kept-back", held, "main"))
    call = {"org": ORG, "repo": "acme/widgets", "branch": "dev", "repo_name": repo_name}
    for confirm in ("", held, "code-kept-back"):
        with pytest.raises(ValidationError) as refused:
            await admin.handle_code_repo_add(CodeRepoAddInput(**call, confirm=confirm))
        assert refused.value.to_detail()["code"] == "CONFIRM_REQUIRED"
        said = refused.value.message
        assert f"{asked!r} would be a repository of its own" in said
        assert said.endswith("send the new name in `confirm`")
        assert "code-kept-back" not in said and "internal-name" not in said
        assert _page_rows(plane) == [] and plane.grants == []
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(**call, branches=["26.8"], confirm=asked)
    )
    assert out.repo == asked and [a["branch"] for a in out.also] == ["26.8"]
    again = await admin.handle_code_repo_add(CodeRepoAddInput(**(call | {"branch": "27.1"})))
    assert again.repo == asked


@pytest.mark.asyncio
async def test_a_branch_from_a_remote_with_another_name_here_is_added_once_confirmed(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """fork/widgets is indexed as itself, and a branch of it is added to acme/widgets. Fails
    where that asks for no confirmation or names the fork's index. A further branch of the
    fork, one from a remote nobody indexes and one from the index's own remote ask nothing."""
    from server.code.app import repo_scope
    from server.settings import settings

    monkeypatch.setattr(settings, "code_self_service_max_repos", 9)
    listed = [
        {"org": ORG, "namespace": "code-kept-back", "repo": "fork/widgets", "git_branch": "main"}
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(listed))
    await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main"))
    plane.ch.heads["code-widgets"] = "b" * 40

    async def _branch(branch: str, **given: str) -> Any:
        return await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch=branch, **given)
        )

    for confirm in ("", "fork/widgets"):
        with pytest.raises(ValidationError) as refused:
            await _branch("dev", git_remote="fork/widgets", confirm=confirm)
        assert refused.value.to_detail()["code"] == "CONFIRM_REQUIRED"
        said = refused.value.message
        assert "would join 'acme/widgets'" in said and "code-kept-back" not in said
        assert "fork/widgets" not in said and "add_branch" not in said
        assert len(_page_rows(plane)) == 1
    out = await _branch("dev", git_remote="fork/widgets", confirm="acme/widgets")
    assert out.repo == "acme/widgets"
    # what the refusal says of the two: one tag, and a lookup by it answers one of them
    tag = repo_scope.namespace_repo_tag(ORG, "code-kept-back")
    assert tag and tag == repo_scope.namespace_repo_tag(ORG, out.namespace)
    found = repo_scope.resolve_repository(ORG, tag)
    assert found is not None and found.code_namespace == "code-kept-back"
    await _branch("26.8", git_remote="fork/widgets")
    await _branch("27.1", git_remote="third/widgets")
    await _branch("27.2")
    assert {r["repo"] for r in _page_rows(plane)} == {"acme/widgets"}
    assert len(_page_rows(plane)) == 5


@pytest.mark.asyncio
async def test_a_branch_already_indexed_is_refused_before_a_name_is_asked_about(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The branch the first name indexes stays `REPO_EXISTS`, confirmed or not, and an add
    under the name the remote has asks nothing."""
    _over_widgets(monkeypatch, ("code-widgets", "acme/widgets", "main"))
    for confirm in ("", "acme/widgets-lite"):
        with pytest.raises(ValidationError) as refused:
            await admin.handle_code_repo_add(
                CodeRepoAddInput(
                    org=ORG,
                    repo="acme/widgets",
                    branch="main",
                    repo_name="acme/widgets-lite",
                    confirm=confirm,
                )
            )
        assert refused.value.to_detail()["code"] == "REPO_EXISTS"
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="dev")
    )
    assert out.repo == "acme/widgets"


@pytest.mark.asyncio
@pytest.mark.parametrize("lite", ["code-a-lite", "code-z-lite"])
async def test_what_two_names_over_one_remote_share_is_what_the_confirmation_says(
    plane, monkeypatch: pytest.MonkeyPatch, lite: str
) -> None:
    """Fails when a sentence of `_require_name_confirmed` stops being true: documents and
    decisions are read in each name's own namespace, a memory's tag is the same for both,
    a lookup by the id or by the remote answers one of the two, the first listed, and one by
    a name its own."""
    from server.code.app import memory_links, repo_scope

    first, second = sorted([("code-widgets", "acme/widgets"), (lite, "acme/widgets-lite")])
    _over_widgets(monkeypatch, (*first, "main"), (*second, "dev"))
    assert await reg.read_registry()

    async def _reads(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr(repo_scope, "row_reach", _reads)
    tags = set()
    for ns, _repo in (first, second):
        monkeypatch.setattr(repo_scope, "current_code_scope", lambda ns=ns: (ORG, ns))
        assert await repo_scope.repo_namespace_in_scope(ORG) == ns
        tags.add(await repo_scope.session_repo_tag(ORG, "team-notes"))
    (tag,) = tags
    assert tag.startswith("repo:")
    for named, own in (
        (tag, first),
        ("https://github.com/acme/widgets.git", first),
        (first[1], first),
        (second[1], second),
    ):
        found = repo_scope.resolve_repository(ORG, named)
        assert found is not None and (found.code_namespace, found.name) == own
    assert memory_links.namespace_for_tags(ORG, [tag]) == first[0]


@pytest.mark.asyncio
async def test_an_add_without_a_repo_name_stores_the_remotes_name(plane) -> None:
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", repo_name="  ")
    )
    assert (out.repo, out.namespace) == ("acme/widgets", "code-widgets")
    assert _page_rows(plane)[0]["repo"] == "acme/widgets"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("repo_name", "code"),
    [
        ("local/0123456789/widgets", "BAD_REPO"),
        ("widgets-lite", "BAD_REPO"),  # no lookup by a name finds a name of one part
        ("acme/--", "BAD_NAMESPACE"),
    ],
)
async def test_a_repo_name_of_the_path_form_of_one_part_or_with_no_stem_is_refused(
    plane, repo_name: str, code: str
) -> None:
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", repo_name=repo_name)
        )
    assert ei.value.to_detail()["code"] == code
    assert _page_rows(plane) == []


# --- the one user of a single-user server names a path -----------------------------------

_HINT = (
    "; to add a path on this machine, list its directory in LOOM_CODE_LOCAL_ROOTS and "
    "restart the server"
)


def _the_one_user(
    monkeypatch: pytest.MonkeyPatch, *listed: Path
) -> list[tuple[list[str], dict[str, Any]]]:
    """A single-user server only this machine reaches that lists `listed` in
    LOOM_CODE_LOCAL_ROOTS, called with no token. Returns the repository jobs it starts,
    each run by git as a plain process: the unit suite has no sandbox, and what a job
    would mount is in its options. A call is the one user's inside
    `single_user.from_peer()`."""
    from server.code.app.index import sandbox
    from server.settings import settings

    single_user.serve(monkeypatch)
    set_current_auth(None)
    monkeypatch.setattr(settings, "code_local_roots", ",".join(map(str, listed)))
    run_plain = sandbox._run_plain
    started: list[tuple[list[str], dict[str, Any]]] = []

    async def _run(argv: Any, **options: Any) -> Any:
        started.append((list(argv), options))
        return await run_plain(argv, **options)

    monkeypatch.setattr(sandbox, "run_job", _run)
    monkeypatch.setattr(reg, "remote_has_branch", _remote_has_branch)
    return started


@contextlib.contextmanager
def _no_path_is_read(monkeypatch: pytest.MonkeyPatch, under: Path | None = None) -> Iterator[None]:
    """Inside the block, admitting a path, and every call that resolves, stats or opens
    one, fails the test. With `under`, a call that names a path outside that directory
    runs: an op that lists the operator's entries resolves their mirror directories.
    The block ends it: the report of a failure reads source files."""
    from server.code.app.index import local_paths

    def _refusing(real: Any) -> Any:
        def _read(*args: Any, **kwargs: Any) -> Any:
            named = args[0] if args else ""
            inside = under is None or "dir_fd" in kwargs or not isinstance(named, (str, Path))
            if inside or Path(named).is_relative_to(under):
                raise AssertionError(f"a path was read: {args}")
            return real(*args, **kwargs)

        return _read

    with monkeypatch.context() as patched:
        patched.setattr(local_paths, "admit", _refusing(local_paths.admit))
        patched.setattr(os.path, "realpath", _refusing(os.path.realpath))
        for name in ("stat", "lstat", "open"):
            patched.setattr(os, name, _refusing(getattr(os, name)))
        yield


def _listed_repository(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """A repository under a directory to list: (the directory, the repository, the head
    of its `main`, the head of its `release/1.2`). Both paths have their links
    resolved."""
    from tests.unit.git_repo import git

    listed = Path(os.path.realpath(tmp_path)) / "src"
    source, release = _repository(listed)
    return listed, source, git(source, "rev-parse", "main").strip(), release


@pytest.mark.asyncio
async def test_the_one_user_adds_a_repository_by_its_path(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the one user of a single-user server cannot add a repository under a
    listed directory by its path, or when the entry is not what the design says: named
    `local/<hash>/<slug>` for the path with a repeated or trailing `/` dropped, stored
    with that path (never the spelling sent), provider `git`, `approval` though the
    request said `open`, queued,
    and read by a job that mounts the listed directory, with no network and no token."""
    from server.code.app.index import gitrepo, local_paths
    from server.code.domain.index.remote import path_repo_name

    listed, source, main, _release = _listed_repository(tmp_path)
    started = _the_one_user(monkeypatch, listed)
    written = f" {listed}//mirrors/{source.name}/ "
    request = CodeRepoAddInput(org=ORG, repo=written, branch="main", join_policy="open")
    with single_user.from_peer():
        out = await admin.handle_code_repo_add(request)
    name = path_repo_name(str(source))
    assert name.startswith("local/") and name.endswith("/widgets")
    assert out.model_dump() == {
        "org": ORG,
        "namespace": "code-widgets",
        "repo": name,
        "remote": str(source),
        "provider": "git",
        "branch": "main",
        "join_policy": "approval",
        "classification": "standard",
        "index_stage": "queued",
        "my_role": "admin",
        "remote_head": main,
        "also": [],
        "skipped": [],
    }
    (row,) = _registered(plane)
    stamps = {"created_at", "updated_at", "version"}
    assert {k: v for k, v in row.items() if k not in stamps} == {
        "org": ORG,
        "namespace": "code-widgets",
        "repo": name,
        "git_remote": str(source),
        "git_branch": "main",
        "path_prefixes": [],
        "exclude": [],
        "exclude_generated": True,
        "scip_producer": "",
        "row_kind": "page",
        "classification": "standard",
        "join_policy": "approval",
        "github_token_enc": "",
        "git_proxy_identity": "",
        "base_namespace": "",
        "indexer": "local",
        "name_stem": "",
        # undecided, as every add stores it: the refresher decides a branch
        "inherits_trunk_access": 2,
        "embed_exclude": [],
        "include_contrib": 0,
        "include_contrib_paths": [],
        # the per-repository settings an add by path names none of
        "forge": "",
        "depends_on": [],
        "scip_extra_producers": [],
        "scip_ts_projects": [],
        "org_readable": 0,
        "git_extra_branches": "",
        "git_fetch_pr_heads": 1,
        "trunk": 0,
        "created_by": "you",
        "active": True,
    }
    assert (ORG, "code-widgets", "bootstrap_stage", "queued") in plane.states
    assert [(g["subject"], g["role"], g["namespace"]) for g in plane.grants] == [
        ("you", "admin", "code-widgets")
    ]
    # read back: an entry added by path, which no member of the org joins at once
    cfg = repos.repo_for_namespace(ORG, "code-widgets")
    assert cfg is not None and (cfg.source, cfg.repo, cfg.git_remote) == (
        "registry",
        name,
        str(source),
    )
    assert gitrepo.is_path_entry(cfg) and not cfg.public and cfg.provider == "git"
    assert local_paths.path_entry_skip(cfg) == ""
    # the one read: git on the stored path, the listed directory mounted read-only
    ((argv, options),) = started
    assert argv == [
        "git",
        "ls-remote",
        *gitrepo.upload_pack_args(str(source)),
        "--heads",
        "--",
        str(source),
        "refs/heads/main",
    ]
    assert options["readonly"] == [listed]
    assert "network" not in options and "network_git" not in options
    assert options["env"]["GIT_NO_LAZY_FETCH"] == "1"
    # the audit row names what was registered: the entry's name, with no token
    subject = admin.repo_add_audit_subject(request, out.model_dump())
    assert (subject["repo"], subject["namespace"], subject["join_policy"]) == (
        name,
        "code-widgets",
        "approval",
    )
    assert subject["authenticated"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", ["path", "file-url", "repeated-slash", "upper-case-scheme"])
async def test_a_path_already_added_is_refused_in_every_spelling(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spelling: str
) -> None:
    """Fails when a directory added once can be added again as its `file` URL, with a
    repeated `/` or with a trailing one: each spelling is the one path the entry is
    named for."""
    listed, source, _main, _release = _listed_repository(tmp_path)
    _the_one_user(monkeypatch, listed)
    again = {
        "path": f"{source}/",
        "file-url": f"file://{source}",
        "repeated-slash": f"{listed}//mirrors//{source.name}",
        "upper-case-scheme": f"FILE://{source}/",
    }[spelling]
    with single_user.from_peer():
        first = await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=str(source), branch="main")
        )
        with pytest.raises(ValidationError) as ei:
            await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=again, branch="main"))
    detail = ei.value.to_detail()
    assert detail["code"] == "REPO_EXISTS"
    assert detail["message"] == f"{first.repo} @ main is already indexed here; join it instead"
    assert len(_registered(plane)) == 1


@pytest.mark.asyncio
async def test_the_other_branches_of_a_path_are_added_as_approval_too(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a branch chosen beside the first at add time is registered `open`,
    under another name or over another remote than the first: each is an entry added by
    path."""
    from server.code.app.index import gitrepo

    listed, source, main, release = _listed_repository(tmp_path)
    _the_one_user(monkeypatch, listed)
    with single_user.from_peer():
        out = await admin.handle_code_repo_add(
            CodeRepoAddInput(
                org=ORG, repo=str(source), branch="main", join_policy="open",
                branches=["release/1.2", "absent"],
            )
        )  # fmt: skip
    assert (out.remote_head, out.join_policy) == (main, "approval")
    assert out.also == [
        {"branch": "release/1.2", "namespace": "code-widgets-release-1-2", "remote_head": release}
    ]
    assert out.skipped == [
        {"branch": "absent", "reason": f"{out.repo} has no branch named 'absent'"}
    ]
    first, second = _registered(plane)
    assert (second["repo"], second["git_remote"], second["join_policy"]) == (
        first["repo"],
        str(source),
        "approval",
    )
    for namespace in ("code-widgets", "code-widgets-release-1-2"):
        cfg = repos.repo_for_namespace(ORG, namespace)
        assert cfg is not None and gitrepo.is_path_entry(cfg) and not cfg.public


@pytest.mark.asyncio
async def test_a_blank_branch_is_the_branch_the_checkout_is_on(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when an add by path with no branch does not take the branch the checkout
    is on, or when a repository whose HEAD names a commit and no branch, or a branch with
    no commit beside the branches that have one, a checkout or a bare repository, is
    answered the sentence for a remote or one that is not true of it, or is registered.
    The case rests on what this host's `git ls-remote --symref` prints for such a HEAD:
    no default branch."""
    from tests.unit.git_repo import git

    listed, source, main, release = _listed_repository(tmp_path)
    git(listed, "clone", "-q", "--bare", str(source), "bare.git")
    _the_one_user(monkeypatch, listed)
    with single_user.from_peer():
        for path, head in (
            (source, ("checkout", "-q", "--detach", "main")),
            (source, ("symbolic-ref", "HEAD", "refs/heads/not-yet")),
            (listed / "bare.git", ("symbolic-ref", "HEAD", "refs/heads/not-yet")),
        ):
            git(path, *head)
            with pytest.raises(ValidationError) as ei:
                await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=str(path)))
            detail = ei.value.to_detail()
            assert detail["code"] == "BAD_BRANCH", (path, head)
            assert detail["message"] == (
                "the repository's HEAD names no branch that has a commit; name a branch"
            ), (path, head)
            assert _registered(plane) == []
        git(source, "checkout", "-q", "-f", "release/1.2")
        out = await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=str(source)))
    assert (out.branch, out.remote_head, out.namespace) == (
        "release/1.2",
        release,
        "code-widgets-release-1-2",
    )
    assert release != main and len(_registered(plane)) == 1


@pytest.mark.asyncio
async def test_a_remote_that_names_no_default_branch_keeps_its_sentence(
    plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the sentence for a repository whose HEAD names no branch is answered
    for a remote that advertises no default, or when the add decides by the name
    whether a repository was named by its path: with a parse that lets a remote through
    under the name of an entry added by path, the add is still a remote's, with its
    sentence and the join policy the call sent."""
    from server.code.app.index import sandbox

    async def _run(argv: Any, **_options: Any) -> Any:
        return sandbox.JobResult(0, f"{'a' * 40}\trefs/heads/main\n".encode(), b"")

    monkeypatch.setattr(sandbox, "run_job", _run)
    monkeypatch.setattr(reg, "remote_has_branch", _remote_has_branch)
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets"))
    detail = ei.value.to_detail()
    assert detail["code"] == "BAD_BRANCH"
    assert detail["message"] == "the remote did not advertise a default branch"
    named = ("local/0123456789/widgets", "https://git.example/acme/widgets.git", "git")
    monkeypatch.setattr(reg, "normalize_remote", lambda _repo: named)
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="acme/widgets"))
    assert ei.value.to_detail()["message"] == "the remote did not advertise a default branch"
    out = await admin.handle_code_repo_add(
        CodeRepoAddInput(org=ORG, repo="acme/widgets", branch="main", join_policy="open")
    )
    assert (out.repo, out.remote, out.join_policy) == (named[0], named[1], "open")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _PATHS.values(), ids=_PATHS)
async def test_with_no_directory_listed_the_one_user_is_told_to_list_one(
    plane, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when the one user's path is read while LOOM_CODE_LOCAL_ROOTS is empty, or
    when the refusal does not say what to set: the parse's sentence, then the setting.
    Nothing is resolved, no job starts and nothing is stored. A value that is no path,
    and one written as a path the op takes with no list either (`./repo`), get the
    parse's sentence alone: listing a directory would not make the op take them."""
    started = _the_one_user(monkeypatch)
    hint = _HINT if path.startswith(("/", "file:///")) else ""
    with _no_path_is_read(monkeypatch), single_user.from_peer():
        for call, request in (
            (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=path, branch="main")),
            (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=path)),
            (
                admin.handle_code_repo_remote_branches,
                CodeRepoRemoteBranchesInput(org=ORG, repo=path),
            ),
        ):
            with pytest.raises(ValidationError) as ei:
                await call(request)
            detail = ei.value.to_detail()
            assert detail["code"] == "BAD_REPO"
            assert detail["message"] == _NO_PATH.decode() + hint
        with pytest.raises(ValidationError) as other:
            await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo="not-a-repo"))
    assert other.value.to_detail()["code"] == "BAD_REPO"
    assert "LOOM_CODE_LOCAL_ROOTS" not in other.value.to_detail()["message"]
    assert started == []
    assert (plane.ch.inserted, plane.grants, plane.states) == ([], [], [])


# Every caller that is not the one user of a single-user server only this machine
# reaches: the settings that differ from that server's, the HTTP peer of the call, and
# whether the call carries a token.
_NOT_THE_ONE_USER: dict[str, tuple[dict[str, Any], str, bool]] = {
    **{name: (over, "127.0.0.1", False) for name, over in single_user.NOT_LOCAL.items()},
    **{name: ({}, peer, False) for name, peer in single_user.NOT_THE_USER.items()},
    "a token": ({}, "127.0.0.1", True),
    "sign-in on, a token": (single_user.NOT_LOCAL["sign-in on"], "127.0.0.1", True),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("who", _NOT_THE_ONE_USER)
async def test_any_other_caller_gets_the_refusal_of_a_path_before_anything_is_read(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, who: str
) -> None:
    """Fails when a path reaches a read of the disk for a caller that is not the one
    user: with sign-in on, on a server bound, published or proxied beyond this machine,
    from another host, over a transport with no HTTP peer, or with a token. A directory
    is listed and holds a repository; the answer is the one sentence every server gives
    a path, for the repository, for its `file` URL and for a path that is not there, so
    it tells no caller what the disk holds or that this server takes paths."""
    from server.settings import settings

    listed, source, _main, _release = _listed_repository(tmp_path)
    over, peer, token = _NOT_THE_ONE_USER[who]
    caller = None if not token else AuthInfo(
        subject="alice@x", org=ORG, namespaces=("personal",), roles=(Role.VIEWER,),
        is_service_account=False,
    )  # fmt: skip
    started = _a_repository_wherever_a_read_looks(monkeypatch)
    single_user.serve(monkeypatch, **over)
    monkeypatch.setattr(settings, "code_local_roots", str(listed))
    assert settings.code_local_root_dirs() == (str(listed),)
    set_current_auth(caller)
    with _no_path_is_read(monkeypatch), single_user.from_peer(peer):
        for path in (str(source), f"file://{source}", f"{listed}/absent", "/srv/repo"):
            for call, request in (
                (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=path, branch="main")),
                (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=path)),
                (
                    admin.handle_code_repo_remote_branches,
                    CodeRepoRemoteBranchesInput(org=ORG, repo=path),
                ),
            ):
                with pytest.raises(ValidationError) as ei:
                    await call(request)
                detail = ei.value.to_detail()
                assert detail["code"] == "BAD_REPO", path
                assert detail["message"].encode() == _NO_PATH, path
    assert started == []
    assert (plane.ch.inserted, plane.grants, plane.states) == ([], [], [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credential", [{"access_token": "ghp_zzz"}, {"git_proxy_identity": IDENTITY}], ids=str
)
async def test_a_path_takes_no_token_and_no_proxy_identity(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, credential: dict[str, str]
) -> None:
    """Fails when an add or a branch listing by path takes a token or a git proxy
    identity: a path holds no credential and reaches no proxy, and the row would store
    one it never uses. Refused before the path is admitted."""
    from server.code.app.index import local_paths

    listed, source, _main, _release = _listed_repository(tmp_path)
    started = _the_one_user(monkeypatch, listed)

    def _admitted(path: str) -> Any:
        raise AssertionError(f"the path was admitted: {path}")

    monkeypatch.setattr(local_paths, "admit", _admitted)
    with single_user.from_peer():
        for call, request in (
            (
                admin.handle_code_repo_add,
                CodeRepoAddInput(org=ORG, repo=str(source), branch="main", **credential),
            ),
            (
                admin.handle_code_repo_remote_branches,
                CodeRepoRemoteBranchesInput(org=ORG, repo=str(source), **credential),
            ),
        ):
            with pytest.raises(ValidationError) as ei:
                await call(request)
            detail = ei.value.to_detail()
            assert detail["code"] == "BAD_REPO"
            assert detail["message"] == (
                "a repository added by path takes no access_token and no git_proxy_identity"
            )
    assert started == [] and _registered(plane) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["the one user", "a token"])
async def test_an_entry_another_instance_indexes_is_not_added_by_path(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, who: str
) -> None:
    """Fails when `code.repo.add` with `indexer: external`, which reads no remote and
    asks for no sandbox, takes a path: the row would hold a path that no admission
    walked. The one user and a caller with a token, with the directory listed, get the
    sentence every server gives a path, for the repository and for its `file` URL,
    with nothing read, no job and nothing stored."""
    from server.settings import settings

    listed, source, _main, _release = _listed_repository(tmp_path)
    started = _the_one_user(monkeypatch, listed)
    if who == "a token":
        set_current_auth(
            AuthInfo(
                subject="alice@x", org=ORG, namespaces=("personal",), roles=(Role.ADMIN,),
                is_service_account=False,
            )
        )  # fmt: skip
    monkeypatch.setattr(settings, "code_paths_apply_enabled", True)
    assert settings.code_local_root_dirs() == (str(listed),)
    with single_user.from_peer(), _no_path_is_read(monkeypatch):
        for spelling in (str(source), f"file://{source}"):
            with pytest.raises(ValidationError) as ei:
                await admin.handle_code_repo_add(
                    CodeRepoAddInput(org=ORG, repo=spelling, branch="main", indexer="external")
                )
            detail = ei.value.to_detail()
            assert detail["code"] == "BAD_REPO", spelling
            assert detail["message"].encode() == _NO_PATH, spelling
    assert started == [] and _registered(plane) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("waived", [False, True], ids=["no-waiver", "git-waiver"])
async def test_without_the_sandbox_a_path_is_refused_before_it_is_looked_at(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, waived: bool
) -> None:
    """Fails when a host without the sandbox admits or reads a path, with
    LOOM_CODE_SELF_SERVICE_GIT_UNSANDBOXED on too: under that setting a remote is read
    by a plain process, which no mount confines, so a path is refused with its own
    sentence before anything of it is resolved."""
    from server.code.app.index import sandbox
    from server.settings import settings

    listed, source, _main, _release = _listed_repository(tmp_path)
    started = _the_one_user(monkeypatch, listed)
    assert settings.code_local_root_dirs() == (str(listed),)
    monkeypatch.setattr(sandbox, "_available", False)
    monkeypatch.setattr(settings, "code_self_service_git_unsandboxed", waived)
    with _no_path_is_read(monkeypatch), single_user.from_peer():
        for call, request in (
            (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=str(source))),
            (
                admin.handle_code_repo_remote_branches,
                CodeRepoRemoteBranchesInput(org=ORG, repo=f"file://{source}"),
            ),
        ):
            with pytest.raises(ValidationError) as ei:
                await call(request)
            detail = ei.value.to_detail()
            assert detail["code"] == "SANDBOX_UNAVAILABLE"
            assert ("adding a repository by path needs" in detail["message"]) is waived
    if waived:
        assert detail["message"] == (
            "adding a repository by path needs the repository-job sandbox, which this host "
            "cannot run (`loom doctor` says why)"
        )
    assert started == [] and _registered(plane) == []


_REFUSED_PATHS = {
    "relative": ("./repo", "a path on the server is written as an absolute path"),
    "home": ("~/src/repo", "a path on the server is written as an absolute path"),
    "file-url-localhost": ("file://localhost{source}", "a file URL names a path on the server as"),
    "file-url-query": ("file://{source}?ref=main", "a file URL names a path on the server as"),
    "control-character": ("{source}\x1b[2J", "a path on the server holds no control character"),
    # each names the repository outside the list, or the listed one, through a dot segment
    "dot-dot": ("{listed}/../elsewhere/mirrors/widgets", "a path on the server holds no `.` or"),
    "dot": ("{source}/.", "a path on the server holds no `.` or"),
    "file-url-dot-dot": ("file://{source}/%2e%2e/widgets", "a path on the server holds no `.` or"),
    "outside-the-list": ("{outside}", "the path is not under a directory LOOM_CODE_LOCAL_ROOTS"),
    "absent": ("{listed}/absent", "{listed}/absent does not exist"),
    "no-repository": ("{listed}", "{listed} is not a git repository"),
    "a-link-to-itself": ("{listed}/loop", "{listed}/loop is or passes through a symlink"),
    # a link to the repository itself, under the listed directory
    "a-link": ("{listed}/link", "{listed}/link is or passes through a symlink, which is not"),
    "through-a-link": ("{listed}/up/mirrors/widgets", "{listed}/up/mirrors/widgets is or passes"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", _REFUSED_PATHS)
async def test_a_path_the_one_user_cannot_add_is_refused_with_its_reason(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str
) -> None:
    """Fails when a path that is not written as one the server takes, or one `admit`
    refuses, is read by a job or registered, or is answered another code than
    `BAD_REPO` with its reason."""
    listed, source, _main, _release = _listed_repository(tmp_path)
    outside, _head = _repository(listed.parent / "elsewhere")
    (listed / "loop").symlink_to(listed / "loop")
    (listed / "link").symlink_to(source)
    (listed / "up").symlink_to(listed)
    started = _the_one_user(monkeypatch, listed)
    written, why = (
        text.format(source=source, listed=listed, outside=outside) for text in _REFUSED_PATHS[case]
    )
    with single_user.from_peer():
        for call, request in (
            (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=written, branch="main")),
            (
                admin.handle_code_repo_remote_branches,
                CodeRepoRemoteBranchesInput(org=ORG, repo=written),
            ),
        ):
            with pytest.raises(ValidationError) as ei:
                await call(request)
            detail = ei.value.to_detail()
            assert detail["code"] == "BAD_REPO"
            assert detail["message"].startswith(why), detail["message"]
    assert started == [] and _registered(plane) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["", "main"])
async def test_a_job_of_an_add_by_path_never_mounts_the_path(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, branch: str
) -> None:
    """Fails when a job of an add by path mounts the path itself. The admission passed,
    and by the time the job starts no job mounts a listed directory to read the path,
    as when a link is put at a place every job hides: mounted by itself, the path would
    be read wherever it leads by then. The add, with its branch looked up and with it
    named, and the branch listing answer `REMOTE_REFUSED` with the sentence of an entry
    no job reads, no job starts and nothing is stored."""
    from server.code.app.index import gitrepo

    listed, source, _main, _release = _listed_repository(tmp_path)
    started = _the_one_user(monkeypatch, listed)
    monkeypatch.setattr(gitrepo, "mounted_root", lambda _path: "")
    with single_user.from_peer():
        for call, request in (
            (
                admin.handle_code_repo_add,
                CodeRepoAddInput(org=ORG, repo=str(source), branch=branch),
            ),
            (
                admin.handle_code_repo_remote_branches,
                CodeRepoRemoteBranchesInput(org=ORG, repo=str(source)),
            ),
        ):
            with pytest.raises(ValidationError) as ei:
                await call(request)
            detail = ei.value.to_detail()
            assert (detail["code"], detail["message"]) == (
                "REMOTE_REFUSED",
                "repository added by path, no clone or fetch: no repository job reads its "
                "path under a directory LOOM_CODE_LOCAL_ROOTS lists",
            )
    assert started == [] and _registered(plane) == []


@pytest.mark.asyncio
async def test_the_one_user_lists_the_branches_of_a_path(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when `code.repo.remote_branches` does not list the branches of a
    repository under a listed directory for the one user, with the branch the checkout
    is on as the default, the entry's name and its path, read by one job that mounts
    the listed directory."""
    from server.code.domain.index.remote import path_repo_name

    listed, source, main, release = _listed_repository(tmp_path)
    started = _the_one_user(monkeypatch, listed)
    with single_user.from_peer():
        out = await admin.handle_code_repo_remote_branches(
            CodeRepoRemoteBranchesInput(org=ORG, repo=f"file://{source}")
        )
    assert (out.repo, out.remote, out.provider) == (path_repo_name(str(source)), str(source), "git")
    assert out.default_branch == "main"
    assert out.branches == [
        {"name": "main", "sha": main},
        {"name": "release/1.2", "sha": release},
    ]
    assert out.indexed == []
    ((argv, options),) = started
    assert argv[:2] == ["git", "ls-remote"] and str(source) in argv
    assert options["readonly"] == [listed] and "network" not in options
    assert _registered(plane) == []


# --- a branch of an entry added by path ---------------------------------------------------


async def _added_by_path(
    plane: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[list[tuple[list[str], dict[str, Any]]], Path, Any, str]:
    """The one user's entry `code-widgets`, added by path and indexed once: (the jobs
    started since, the listed directory, the add's answer, the head of `release/1.2`)."""
    listed, source, _main, release = _listed_repository(tmp_path)
    started = _the_one_user(monkeypatch, listed)
    with single_user.from_peer():
        out = await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=str(source), branch="main")
        )
    plane.ch.heads[out.namespace] = "c" * 40
    started.clear()
    return started, listed, out, release


@pytest.mark.asyncio
async def test_the_one_user_adds_a_branch_of_an_entry_added_by_path(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the one user cannot add another branch of an entry added by path, or
    when the branch is not an entry added by path itself: the same name and path,
    `approval`, read by a job that mounts the listed directory. The entry stores no
    token, so the branch is added from its row with none opened and none missed: the
    secret that opens a stored token is not asked for."""
    from server.code.app.index import gitrepo
    from server.core import secrets_at_rest

    started, listed, added, release = await _added_by_path(plane, monkeypatch, tmp_path)
    opened: list[str] = []
    opener = secrets_at_rest._opener

    def _opened(purpose: str, secrets: Any) -> Any:
        opened.append(purpose)
        return opener(purpose, secrets)

    monkeypatch.setattr(secrets_at_rest, "_opener", _opened)
    with single_user.from_peer():
        out = await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace=added.namespace, branch="release/1.2")
        )
    assert opened == []
    assert out.model_dump() == {
        **added.model_dump(),
        "namespace": "code-widgets-release-1-2",
        "branch": "release/1.2",
        "remote_head": release,
    }
    assert out.join_policy == "approval"
    ((argv, options),) = started
    assert argv[-2:] == [added.remote, "refs/heads/release/1.2"]
    assert options["readonly"] == [listed] and "network" not in options
    cfg = repos.repo_for_namespace(ORG, out.namespace)
    assert cfg is not None and gitrepo.is_path_entry(cfg) and not cfg.public
    assert (cfg.repo, cfg.git_remote) == (added.repo, added.remote)
    assert cfg.github_token == ""
    assert [r["github_token_enc"] for r in _registered(plane)] == ["", ""]


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_added_by_path_takes_readers_only_from_its_checkout_s_trunk(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a branch of an entry added by path can take the readers of an entry
    any member of the org joins, or of an entry that is not of its checkout. The branch
    is stored taking its trunk's readers, as every branch is. That trunk is the entry
    added by path on `main`: `approval` though the add said `open`, as the branch is, so
    whoever reads either was admitted by an admin. An operator's entry over the same
    directory under a name of its own is another repository, and a trunk that is `open`
    while the branch is not is looser than the branch, which then keeps its own readers."""
    import dataclasses

    from server.code.app.index import gitrepo
    from server.code.domain import inheritance

    listed, source, _main, _release = _listed_repository(tmp_path)
    _the_one_user(monkeypatch, listed)
    with single_user.from_peer():
        added = await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=str(source), branch="main", join_policy="open")
        )
        plane.ch.heads[added.namespace] = "c" * 40
        out = await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace=added.namespace, branch="release/1.2")
        )
    rows = _registered(plane)
    assert [
        (r["namespace"], r["classification"], r["join_policy"], r["inherits_trunk_access"])
        for r in rows
    ] == [
        ("code-widgets", "standard", "approval", inheritance.UNDECIDED),
        ("code-widgets-release-1-2", "standard", "approval", inheritance.YES),
    ]
    branch = repos.repo_for_namespace(ORG, out.namespace)
    assert branch is not None and gitrepo.is_path_entry(branch)
    # the operator's entry over the same directory, on `main` and open to the org
    operator = dataclasses.replace(
        branch, repo="acme/widgets", namespace="code-acme", git_branch="main",
        source="config", public=True,
    )  # fmt: skip
    trunk = repos.repository_trunk(branch, [operator, *repos.configured_repos()])
    assert trunk is not None and trunk.namespace == "code-widgets"
    assert gitrepo.is_path_entry(trunk) and not trunk.public
    assert repos.repository_trunk(operator, [operator, *repos.configured_repos()]) is operator

    def access(row: dict[str, Any], join_policy: str = "") -> inheritance.BranchAccess:
        return inheritance.BranchAccess(
            field=inheritance.field_of(row["inherits_trunk_access"]),
            classification=row["classification"],
            join_policy=join_policy or row["join_policy"],
            configured=False,
        )

    stored_trunk, stored_branch = rows
    assert inheritance.blocked_by(access(stored_branch), access(stored_trunk)) == ""
    assert inheritance.blocked_by(access(stored_branch), access(stored_trunk, "open")) == (
        "join_policy"
    )


@pytest.mark.asyncio
async def test_a_branch_added_to_an_entry_added_by_path_takes_the_rule_its_source_holds(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when `code.repo.add_branch` on an entry added by path writes or answers
    another join rule than its source holds. The add wrote the source `approval`; once
    its registry row holds `open`, as `code.repo.set_access` by an admin leaves it, the
    branch added to it is stored and answered `open`, as a branch of any other entry
    is."""
    from server.code.app.index import gitrepo

    _started, _listed, added, release = await _added_by_path(plane, monkeypatch, tmp_path)
    (source,) = _registered(plane)
    assert (added.join_policy, source["join_policy"]) == ("approval", "approval")
    source["join_policy"] = "open"
    with single_user.from_peer():
        out = await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace=added.namespace, branch="release/1.2")
        )
    assert out.model_dump() == {
        **added.model_dump(),
        "namespace": "code-widgets-release-1-2",
        "branch": "release/1.2",
        "remote_head": release,
        "join_policy": "open",
    }
    assert [(r["namespace"], r["join_policy"]) for r in _registered(plane)] == [
        ("code-widgets", "open"),
        ("code-widgets-release-1-2", "open"),
    ]
    cfg = repos.repo_for_namespace(ORG, out.namespace)
    assert cfg is not None and gitrepo.is_path_entry(cfg) and cfg.public


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_added_by_path_restricted_while_its_path_is_read_is_restricted(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a branch of an entry added by path is registered with the access its
    entry held before its path was read, or without its entry's account claim. The entry
    is restricted while the path is read: the branch would be standard. The claims are
    the name's with no branch, the branch's, then the two namespaces' by name."""
    from server.auth import grant_claims
    from server.identity.app import namespace_classification as nc
    from tests.unit.claims_fake import MemoryClaims

    nc.reset()  # this process's classification snapshot outlives a test
    _started, _listed, added, _release = await _added_by_path(plane, monkeypatch, tmp_path)
    claims = MemoryClaims()
    monkeypatch.setattr(grant_claims, "take", claims.take)
    access = {"classification": "restricted", "join_policy": "approval"}
    asked = _while_the_remote_is_asked(monkeypatch, lambda: _registered(plane)[0].update(access))

    with single_user.from_peer():
        out = await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace=added.namespace, branch="release/1.2")
        )

    branch = _registered(plane)[-1]
    assert asked == [(added.repo, "")] and branch["git_branch"] == "release/1.2"
    assert (out.classification, out.join_policy) == ("restricted", "approval")
    assert (branch["classification"], branch["join_policy"]) == ("restricted", "approval")

    def _account(name: str) -> str:
        return grant_claims._account(ORG, name)[0]

    assert [name for name in claims.taken if name.startswith("account:")] == [
        _account(admin._branch_claim_key(added.repo, added.remote, "")),
        _account(admin._branch_claim_key(added.repo, added.remote, "release/1.2")),
        *(_account(ns) for ns in sorted([added.namespace, out.namespace])),
    ]
    assert not claims.held


# What an add answers for a path that gets the name another entry holds.
_NAME_HELD = "another entry already holds the name this checkout gets; rename the checkout's folder"
_ONE_NAME = "local/0123456789/widgets"


def _two_paths_of_one_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[Path, Path, list[str]]:
    """Two repositories under one listed directory whose paths get one name, as two
    whose digests agree in ten hex digits and whose last folders are named alike do:
    (the first, the second, the claims an add takes, in order)."""
    from server.code.app.index import local_paths

    listed, source, _main, _release = _listed_repository(tmp_path)
    other, _ = _repository(listed / "elsewhere")
    assert other != source and other.name == source.name
    monkeypatch.setattr(local_paths, "path_repo_name", lambda _path: _ONE_NAME)
    _the_one_user(monkeypatch, listed)
    claims: list[str] = []
    claim = admin.account_change

    def _claimed(org: str, name: str, **options: Any) -> Any:
        claims.append(name)
        return claim(org, name, **options)

    monkeypatch.setattr(admin, "account_change", _claimed)
    return source, other, claims


@pytest.mark.asyncio
async def test_a_path_that_gets_the_name_another_path_s_entry_holds_is_not_added(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when a second path that gets the name of an entry added by path is added
    on the entry's branch, on another, with a `name` of its own or with no branch named,
    or is listed with the entry's branches as indexed: the two would be one repository to
    the mirror, the trunk a branch takes its readers from and the maintainers. Fails too
    when the refusal is the sentence of a branch already indexed or holds a path, when a
    row is written, or when the first path on another branch is refused."""
    source, other, _claims = _two_paths_of_one_name(monkeypatch, tmp_path)
    with single_user.from_peer():
        await admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=str(source), branch="main"))
        rows = copy.deepcopy(_registered(plane))
        assert [(r["repo"], r["git_remote"]) for r in rows] == [(_ONE_NAME, str(source))]
        for call, request in (
            (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=str(other), branch="main")),
            (
                admin.handle_code_repo_add,
                CodeRepoAddInput(org=ORG, repo=str(other), branch="release/1.2"),
            ),
            (
                admin.handle_code_repo_add,
                CodeRepoAddInput(org=ORG, repo=str(other), branch="release/1.2", name="second"),
            ),
            (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=str(other))),
            (
                admin.handle_code_repo_remote_branches,
                CodeRepoRemoteBranchesInput(org=ORG, repo=str(other)),
            ),
        ):
            with pytest.raises(ValidationError) as ei:
                await call(request)
            detail = ei.value.to_detail()
            assert (detail["code"], detail["message"]) == ("BAD_REPO", _NAME_HELD), request
        assert _registered(plane) == rows
        again = await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=str(source), branch="release/1.2")
        )
    assert again.namespace == "code-widgets-release-1-2"
    assert [(r["namespace"], r["git_remote"]) for r in _registered(plane)] == [
        ("code-widgets", str(source)),
        ("code-widgets-release-1-2", str(source)),
    ]
    assert _registered(plane)[0] == rows[0]


async def _operator_holds(
    monkeypatch: pytest.MonkeyPatch, name: str, remote: str, branch: str
) -> None:
    """The operator's entry `code-ops` named `name` over `remote` on `branch`, put in the
    configuration now and read as the server reads it."""
    from server.settings import settings

    entry = {
        "org": ORG, "namespace": "code-ops", "repo": name, "git_remote": remote,
        "git_branch": branch,
    }  # fmt: skip
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    await reg.refresh_db_repos(force=True)
    (operator,) = [c for c in repos.configured_repos() if c.namespace == "code-ops"]
    assert (operator.repo, operator.git_remote, operator.source) == (name, remote, "config")


@pytest.mark.asyncio
@pytest.mark.parametrize("over", ["another path", "a network remote"])
async def test_a_path_whose_name_an_operator_s_entry_holds_is_not_added(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, over: str
) -> None:
    """Fails when a path is added, or its branches are listed, where an operator's entry
    holds the name the path gets: over another local path, where the two have one key,
    or over a network remote on another host, where the keys differ and the maintainers
    still group the two by the name as written. `BAD_REPO` on the operator's branch and
    on another, and no row."""
    from server.code.domain.index.remote import path_repo_name, repo_key

    listed, source, _main, _release = _listed_repository(tmp_path)
    _the_one_user(monkeypatch, listed)
    name = path_repo_name(str(source))
    remote = {
        "another path": str(tmp_path / "mirrors" / "widgets.git"),
        "a network remote": "https://git.example/acme/widgets.git",
    }[over]
    await _operator_holds(monkeypatch, name, remote, "main")
    one_key = repo_key(name, remote) == repo_key(name, str(source))
    assert one_key == (over == "another path")
    with single_user.from_peer():
        for call, request in (
            (
                admin.handle_code_repo_add,
                CodeRepoAddInput(org=ORG, repo=str(source), branch="main"),
            ),
            (
                admin.handle_code_repo_add,
                CodeRepoAddInput(org=ORG, repo=str(source), branch="release/1.2"),
            ),
            (
                admin.handle_code_repo_remote_branches,
                CodeRepoRemoteBranchesInput(org=ORG, repo=str(source)),
            ),
        ):
            with pytest.raises(ValidationError) as ei:
                await call(request)
            detail = ei.value.to_detail()
            assert (detail["code"], detail["message"]) == ("BAD_REPO", _NAME_HELD), request
    assert _registered(plane) == []


@pytest.mark.asyncio
async def test_a_branch_of_an_entry_whose_name_another_entry_holds_is_not_added(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when `code.repo.add_branch` on an entry added by path adds a branch, reads
    the remote, or answers that the branch is already indexed, once an operator's entry
    holds the entry's name over another path: that answer names the index of another
    checkout. `BAD_REPO` for the branch the operator's entry indexes and for one it
    does not, no job and no row."""
    started, _listed, added, _release = await _added_by_path(plane, monkeypatch, tmp_path)
    rows = copy.deepcopy(_registered(plane))
    await _operator_holds(monkeypatch, added.repo, str(tmp_path / "mirrors" / "widgets.git"), "dev")
    with single_user.from_peer():
        for branch in ("dev", "release/1.2"):
            with pytest.raises(ValidationError) as ei:
                await admin.handle_code_repo_add_branch(
                    CodeRepoAddBranchInput(org=ORG, namespace=added.namespace, branch=branch)
                )
            detail = ei.value.to_detail()
            assert (detail["code"], detail["message"]) == ("BAD_REPO", _NAME_HELD), branch
    assert started == [] and _registered(plane) == rows


@pytest.mark.asyncio
async def test_of_two_adds_at_once_of_paths_that_get_one_name_one_lands(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when two adds at once of two paths that get one name, on two branches, both
    land: each passed the check before its claims while neither was stored. A claim
    here is a lock per name, and the first add to hold one goes on only once the other
    add has reached a claim, so the other asks again under the claim after the first
    landed: one row, and `BAD_REPO` for the other."""
    source, other, _claims = _two_paths_of_one_name(monkeypatch, tmp_path)
    locks: dict[str, asyncio.Lock] = {}
    reached: set[Any] = set()
    both = asyncio.Event()

    @contextlib.asynccontextmanager
    async def _claim(_org: str, name: str, **_options: Any) -> AsyncIterator[None]:
        reached.add(asyncio.current_task())
        if len(reached) == 2:
            both.set()
        async with locks.setdefault(name, asyncio.Lock()):
            await asyncio.wait_for(both.wait(), 10)
            await asyncio.sleep(0)
            yield

    monkeypatch.setattr(admin, "account_change", _claim)
    with single_user.from_peer():
        answers = await asyncio.gather(
            admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=str(source), branch="main")),
            admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo=str(other), branch="release/1.2")
            ),
            return_exceptions=True,
        )
    refused = [answer for answer in answers if isinstance(answer, BaseException)]
    assert len(refused) == 1 and isinstance(refused[0], ValidationError), answers
    detail = refused[0].to_detail()
    assert (detail["code"], detail["message"]) == ("BAD_REPO", _NAME_HELD)
    assert len(_registered(plane)) == 1


@pytest.mark.asyncio
async def test_an_add_by_path_claims_the_name_then_its_branch_and_asks_the_name_under_them(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when the name of a path is checked only before the add's claim, or when an
    add by path claims its branch alone: two adds at once of two paths that get one
    name, on two branches, would hold two claims and both find the name free. Here the
    second add's check before the claim is patched to see nothing, as when the first
    lands after it. Every add by path, and a branch added to its entry, claims the name
    with no branch first, then the branch as every add does."""
    source, other, claims = _two_paths_of_one_name(monkeypatch, tmp_path)
    name_claim = admin._branch_claim_key(_ONE_NAME, str(source), "")
    assert name_claim == admin._branch_claim_key(_ONE_NAME, str(other), "")
    with single_user.from_peer():
        added = await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=str(source), branch="main")
        )
        rows = copy.deepcopy(_registered(plane))

        async def _saw_nothing(*_: Any, **__: Any) -> None:
            return None

        with monkeypatch.context() as before_the_claim:
            before_the_claim.setattr(admin, "_require_unindexed", _saw_nothing)
            with pytest.raises(ValidationError) as ei:
                await admin.handle_code_repo_add(
                    CodeRepoAddInput(org=ORG, repo=str(other), branch="release/1.2")
                )
        detail = ei.value.to_detail()
        assert (detail["code"], detail["message"]) == ("BAD_REPO", _NAME_HELD)
        assert _registered(plane) == rows
        plane.ch.heads[added.namespace] = "c" * 40
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace=added.namespace, branch="release/1.2")
        )
    assert len(_registered(plane)) == 2
    # one add, one refused add and one added branch: the name's claim, then the branch's
    assert [c for c in claims if c.startswith("branch:")] == [
        name_claim,
        admin._branch_claim_key(_ONE_NAME, str(source), "main"),
        name_claim,
        admin._branch_claim_key(_ONE_NAME, str(other), "release/1.2"),
        name_claim,
        admin._branch_claim_key(_ONE_NAME, str(source), "release/1.2"),
    ]
    assert claims[0] == name_claim


# What stops a branch of an entry added by path, as the change made to the server the
# entry was added on, and the sentence the caller reads.
_BRANCH_STOPPED = {
    "sign-in on": "single-user",
    "bound beyond loopback": "single-user",
    "a public address": "single-user",
    "a proxy beyond loopback": "single-user",
    "another host": "caller",
    "no HTTP peer": "caller",
    "a token": "caller",
    "the directory off the list": "root",
    "a listed directory no job mounts": "root",
    "no sandbox": "sandbox",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("change", _BRANCH_STOPPED)
async def test_a_branch_of_an_entry_added_by_path_is_refused_once_its_rule_fails(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str
) -> None:
    """Fails when `code.repo.add_branch` reads the path of an entry added by path after
    sign-in is turned on, after the server is opened to another machine, for a caller
    that is not the one user, with its directory off the list or under one no job
    mounts, or without the sandbox. The caller may be an admin of the namespace who
    never named the path: the sentence is fixed, shows no path, and no job starts. On a
    server where the entry's rule holds, a caller that is not the one user reads that,
    and not that the server is no single-user one."""
    from server.code.app.index import gitrepo, local_paths, sandbox
    from server.settings import settings

    started, listed, added, _release = await _added_by_path(plane, monkeypatch, tmp_path)
    peer = single_user.NOT_THE_USER.get(change, "127.0.0.1")
    if change in single_user.NOT_LOCAL:
        single_user.serve(monkeypatch, **single_user.NOT_LOCAL[change])
    if change in ("sign-in on", "a token"):
        set_current_auth(
            AuthInfo(
                subject="alice@x", org=ORG, namespaces=(added.namespace,), roles=(Role.ADMIN,),
                is_service_account=False,
            )
        )  # fmt: skip
    if change == "the directory off the list":
        monkeypatch.setattr(settings, "code_local_roots", str(listed / "mirrors" / "other"))
    if change == "a listed directory no job mounts":
        monkeypatch.setattr(settings, "code_local_roots", "/")
    if change == "no sandbox":
        monkeypatch.setattr(sandbox, "_available", False)
        monkeypatch.setattr(settings, "code_self_service_git_unsandboxed", True)
    reason = {
        "single-user": local_paths.SINGLE_USER_SKIP,
        "caller": local_paths.NOT_THE_USER,
        "root": gitrepo.PATH_NOT_MOUNTED,
        "sandbox": local_paths.SANDBOX_SKIP,
    }[_BRANCH_STOPPED[change]]
    assert local_paths.NOT_THE_USER == (
        "repository added by path, a branch of it is added only by a call without a token "
        "over HTTP from this machine"
    )
    registered = len(_registered(plane))
    with single_user.from_peer(peer), pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace=added.namespace, branch="release/1.2")
        )
    detail = ei.value.to_detail()
    assert detail["code"] == "REMOTE_REFUSED"
    assert detail["message"] == (
        f"{reason}; add the repository by its remote to index another branch"
    )
    assert added.remote not in detail["message"] and str(listed) not in detail["message"]
    assert started == [] and len(_registered(plane)) == registered


@pytest.mark.asyncio
@pytest.mark.parametrize("who", ["another host", "no HTTP peer", "a token"])
@pytest.mark.parametrize(
    "disk",
    ["as added", "the directory off the list", "a listed directory no job mounts", "no sandbox"],
)
async def test_a_branch_of_an_entry_added_by_path_reads_nothing_for_another_caller(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, who: str, disk: str
) -> None:
    """Fails when `code.repo.add_branch` asks the disk rule of an entry added by path
    for a caller that is not the one user: the answer would tell that caller whether a
    job mounts the listed directory. Whatever the disk and the sandbox are by then, the
    answer is the one sentence for such a caller, with nothing under the listed
    directory resolved, stat-ed or opened, and the sandbox not probed."""
    from server.code.app.index import local_paths, sandbox
    from server.settings import settings

    started, listed, added, _release = await _added_by_path(plane, monkeypatch, tmp_path)
    if disk == "the directory off the list":
        monkeypatch.setattr(settings, "code_local_roots", str(listed / "mirrors" / "other"))
    if disk == "a listed directory no job mounts":
        monkeypatch.setattr(settings, "code_local_roots", "/")
    if disk == "no sandbox":
        monkeypatch.setattr(sandbox, "_available", False)
    if who == "a token":
        set_current_auth(
            AuthInfo(
                subject="alice@x", org=ORG, namespaces=(added.namespace,), roles=(Role.ADMIN,),
                is_service_account=False,
            )
        )  # fmt: skip

    def _probed() -> bool:
        raise AssertionError("the sandbox was asked")

    monkeypatch.setattr(sandbox, "sandbox_available", _probed)
    registered = len(_registered(plane))
    peer = single_user.NOT_THE_USER.get(who, "127.0.0.1")
    with single_user.from_peer(peer), _no_path_is_read(monkeypatch, under=listed):
        with pytest.raises(ValidationError) as ei:
            await admin.handle_code_repo_add_branch(
                CodeRepoAddBranchInput(org=ORG, namespace=added.namespace, branch="release/1.2")
            )
    detail = ei.value.to_detail()
    assert (detail["code"], detail["message"]) == (
        "REMOTE_REFUSED",
        f"{local_paths.NOT_THE_USER}; add the repository by its remote to index another branch",
    )
    assert started == [] and len(_registered(plane)) == registered


@pytest.mark.asyncio
async def test_an_operator_entry_named_as_one_added_by_path_takes_no_added_branch(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when `code.repo.add_branch` reads, or registers a branch of, an operator's
    entry over a path whose name has the form kept for an entry added by path: the
    branch's row would read as one added by path, which a server that is not
    single-user never reads. `REMOTE_REFUSED` before any job, in a sentence that is
    true of an operator's entry and holds no path."""
    mirror = str(tmp_path / "mirrors" / "widgets.git")
    started = _operator_entry(monkeypatch, plane, mirror, "local/0123456789/widgets")
    with pytest.raises(ValidationError) as ei:
        await admin.handle_code_repo_add_branch(
            CodeRepoAddBranchInput(org=ORG, namespace="code-widgets", branch="release/1.2")
        )
    detail = ei.value.to_detail()
    assert (detail["code"], detail["message"]) == (
        "REMOTE_REFUSED",
        "the name form local/<10 hex>/<name> is kept for repositories added by path, so an "
        "operator entry named so takes no added branch; rename it in LOOM_CODE_REPOS_JSON",
    )
    assert started == [] and _registered(plane) == []


# --- what else an add by path answers ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("spelling", ["https://local/{id}/widgets", "git@local:{id}/widgets.git"])
async def test_a_remote_that_reads_as_an_entry_added_by_path_is_refused(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spelling: str
) -> None:
    """Fails when `code.repo.add` or `code.repo.remote_branches` takes a remote whose
    name is that of an entry added by path, here one that is registered: the two would
    share a name, a mirror and an id. Refused for the one user and for a caller with a
    token, with `BAD_REPO`, no job and nothing stored. The path itself was added under
    that name."""
    from server.code.domain.index.remote import is_path_repo

    started, _listed, added, _release = await _added_by_path(plane, monkeypatch, tmp_path)
    assert is_path_repo(added.repo) and added.repo.endswith("/widgets")
    remote = spelling.format(id=added.repo.split("/")[1])
    token = AuthInfo(
        subject="alice@x", org=ORG, namespaces=("personal",), roles=(Role.VIEWER,),
        is_service_account=False,
    )  # fmt: skip
    for caller in (None, token):
        set_current_auth(caller)
        with single_user.from_peer():
            for call, request in (
                (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=remote, branch="main")),
                (
                    admin.handle_code_repo_remote_branches,
                    CodeRepoRemoteBranchesInput(org=ORG, repo=remote),
                ),
            ):
                with pytest.raises(ValidationError) as ei:
                    await call(request)
                detail = ei.value.to_detail()
                assert detail["code"] == "BAD_REPO"
                assert detail["message"] == (
                    "repository remote must not read as local/<10 hex>/<name>, the name of "
                    "a repository added by path"
                )
    assert started == [] and len(_registered(plane)) == 1


def _listed_repository_with_no_commit(tmp_path: Path) -> tuple[Path, Path]:
    """(a directory to list, a repository under it that `git init` made and nothing
    was committed to), both with their links resolved."""
    from tests.unit.git_repo import git

    listed = Path(os.path.realpath(tmp_path)) / "src"
    empty = listed / "empty"
    empty.mkdir(parents=True)
    git(empty, "init", "-q", "-b", "main")
    return listed, empty


@pytest.mark.asyncio
async def test_a_repository_with_no_commit_has_no_branch_to_add(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when an add by path of a repository that holds no commit is registered, or
    is answered as a repository whose HEAD names no branch: the read lists no branch
    (what this host's `git ls-remote --symref` prints for a repository with no commit),
    so the add with no branch named and the branch listing answer `REMOTE_REFUSED` that
    it has none, and the add of a named branch that it has no such branch."""
    from server.code.domain.index.remote import path_repo_name

    listed, empty = _listed_repository_with_no_commit(tmp_path)
    name = path_repo_name(str(empty))
    _the_one_user(monkeypatch, listed)
    answers = []
    with single_user.from_peer():
        for call, request in (
            (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=str(empty))),
            (
                admin.handle_code_repo_remote_branches,
                CodeRepoRemoteBranchesInput(org=ORG, repo=str(empty)),
            ),
            (admin.handle_code_repo_add, CodeRepoAddInput(org=ORG, repo=str(empty), branch="main")),
        ):
            with pytest.raises(ValidationError) as ei:
                await call(request)
            detail = ei.value.to_detail()
            answers.append((detail["code"], detail["message"]))
    assert answers == [
        ("REMOTE_REFUSED", f"{name} has no branches"),
        ("REMOTE_REFUSED", f"{name} has no branches"),
        ("REMOTE_REFUSED", f"{name} has no branch named 'main'"),
    ]
    assert _registered(plane) == []


@pytest.mark.asyncio
async def test_a_second_checkout_of_one_directory_name_asks_for_the_namespace_of_the_first(
    plane, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fails when two checkouts whose directories share a name, under different
    folders, are one repository, or when the second is registered on the branch whose
    namespace the first holds: the namespace is made of the directory's name and the
    branch, so the second add answers `REPO_EXISTS` for the namespace. On another
    branch it is added, under its own name, and on the same branch with a `name` for
    its namespace, as a repository added by its remote is."""
    from server.code.domain.index.remote import path_repo_name

    listed, source, _main, _release = _listed_repository(tmp_path)
    other, other_release = _repository(listed / "team")
    assert (source.name, other.name) == ("widgets", "widgets") and source != other
    _the_one_user(monkeypatch, listed)
    with single_user.from_peer():
        first = await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=str(source), branch="main")
        )
        with pytest.raises(ValidationError) as ei:
            await admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo=str(other), branch="main")
            )
        second = await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=str(other), branch="release/1.2")
        )
        named = await admin.handle_code_repo_add(
            CodeRepoAddInput(org=ORG, repo=str(other), branch="main", name="team-widgets")
        )
    detail = ei.value.to_detail()
    assert detail["code"] == "REPO_EXISTS"
    assert detail["message"] == (
        f"the namespace code-widgets that {path_repo_name(str(other))} @ main would get is "
        "taken in this org; give the index another name"
    )
    assert (first.repo, first.namespace) == (path_repo_name(str(source)), "code-widgets")
    assert (second.repo, second.namespace, second.remote_head) == (
        path_repo_name(str(other)),
        "code-widgets-release-1-2",
        other_release,
    )
    assert (named.repo, named.namespace, named.join_policy) == (
        second.repo,
        "code-team-widgets",
        "approval",
    )
    stems = [row["name_stem"] for row in _registered(plane)]
    assert first.repo != second.repo and stems == ["", "", "team-widgets"]
