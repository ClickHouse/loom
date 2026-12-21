"""The configuration a branch's inheritance is read from: the operator entry's `trunk` and
`inherits_trunk_access` keys, a registry row's column, an access row's decided value, and
the index that gives each entry its repository's trunk."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from server.code.app.index import repo_registry as reg
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.index.repos import trunk_entry
from server.settings import settings
from tests.unit.code_fixtures import repo_config

ORG = "acme"


@pytest.fixture(autouse=True)
def _scalars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_org", ORG)
    monkeypatch.setattr(settings, "code_namespace", "code-api")
    monkeypatch.setattr(settings, "code_repo", "acme/api")
    monkeypatch.setattr(settings, "code_git_dir", "var/code_repos/api.git")
    monkeypatch.setattr(settings, "code_repos_json", "")
    monkeypatch.setattr(repos, "_index", None)


def _row(**kw: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": "code-api-dev",
        "repo": "acme/api",
        "git_remote": "",
        "git_branch": "dev",
        "path_prefixes": [],
        "exclude": [],
        "classification": "standard",
        "join_policy": "open",
        "github_token_enc": "",
        **kw,
    }


def test_an_entry_names_its_trunk_and_inheritance_and_a_bad_value_skips_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A value that is not true or false skips the entry: a guess would open the branch
    to its trunk's readers, or close it."""
    monkeypatch.setattr(
        settings,
        "code_repos_json",
        json.dumps(
            [
                {"namespace": "code-a", "trunk": True},
                {"namespace": "code-b", "inherits_trunk_access": False},
                {"namespace": "code-c"},
                {"namespace": "code-d", "inherits_trunk_access": "yes"},
                {"namespace": "code-e", "trunk": 1},
            ]
        ),
    )
    listed = {c.namespace: (c.trunk, c.inherits_trunk_access) for c in repos.configured_repos()}
    assert listed == {"code-a": (True, None), "code-b": (False, False), "code-c": (False, None)}
    for skipped, key in (("code-d", "inherits_trunk_access"), ("code-e", "trunk")):
        (reason,) = repos.config_errors_for(skipped)
        assert reason == f"code repo {skipped} skipped: {key} takes true or false"


def test_an_entry_marked_trunk_is_its_mirrors_trunk() -> None:
    mirror = "var/code_repos/api.git"
    marked = repo_config(
        org=ORG, namespace="code-api", git_dir=mirror, git_branch="trunk", trunk=True
    )
    release = repo_config(org=ORG, namespace="code-api-1", git_dir=mirror, git_branch="1.0")
    elsewhere = repo_config(org=ORG, namespace="code-x-1", git_dir="var/x.git", git_branch="1.0")
    entries = [marked, release, elsewhere]
    assert trunk_entry(release, entries) is marked
    assert trunk_entry(marked, entries) is None
    assert trunk_entry(elsewhere, entries) is None
    assert repos.is_trunk(marked) and not repos.is_trunk(release)
    assert repos.is_trunk(repo_config(git_branch="main"))


@pytest.mark.parametrize(
    ("column", "field"),
    [(inheritance.NO, False), (inheritance.YES, True), (inheritance.UNDECIDED, None)],
)
def test_a_registry_row_reads_its_column(column: int, field: bool | None) -> None:
    assert reg.row_to_config(_row(inherits_trunk_access=column)).inherits_trunk_access is field


def test_a_row_without_the_column_reads_undecided() -> None:
    assert reg.row_to_config(_row()).inherits_trunk_access is None


@pytest.mark.parametrize(
    ("entry", "access", "carried"),
    [
        (None, inheritance.NO, False),
        (True, inheritance.NO, False),
        (False, inheritance.YES, True),
        (False, inheritance.UNDECIDED, False),
        (None, inheritance.UNDECIDED, None),
    ],
)
def test_an_access_rows_decided_value_wins_over_the_entrys_own(
    monkeypatch: pytest.MonkeyPatch, entry: bool | None, access: int, carried: bool | None
) -> None:
    """A maintainer's decided value survives every boot; an undecided access row leaves
    the entry's own key."""
    key = {} if entry is None else {"inherits_trunk_access": entry}
    monkeypatch.setattr(
        settings, "code_repos_json", json.dumps([{"namespace": "code-api-dev", **key}])
    )
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    reg.reset_for_tests()
    try:
        row = reg.row_to_config(_row(row_kind="access", inherits_trunk_access=access))
        repos.set_registry_repos([row], frozenset())
        (cfg,) = repos.configured_repos()
        assert cfg.source == "config" and cfg.inherits_trunk_access is carried
    finally:
        reg.reset_for_tests()


def _serve(monkeypatch: pytest.MonkeyPatch, entries: list[repos.RepoConfig]) -> None:
    monkeypatch.setattr(repos, "config_entries", lambda: list(entries))


def test_the_index_gives_each_branch_its_repositorys_trunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch added from the page beside an operator's entry fetches into a mirror of
    its own and is still a branch of that entry's repository; a fork is another one."""
    trunk = repo_config(org=ORG, namespace="code-api", repo="acme/api", git_branch="main")
    added = reg.row_to_config(_row())
    fork = reg.row_to_config(_row(namespace="code-fork-dev", repo="someone/api"))
    other = repo_config(org="other", namespace="code-api-dev", repo="acme/api", git_branch="dev")
    _serve(monkeypatch, [trunk, added, fork, other])
    index = repos.entry_index()
    assert added.git_dir != trunk.git_dir
    assert index.entries[(ORG, "code-api")] == (trunk, None)
    assert index.entries[(ORG, "code-api-dev")] == (added, trunk)
    assert index.entries[(ORG, "code-fork-dev")] == (fork, None)
    assert index.entries[("other", "code-api-dev")] == (other, None)
    assert index.branches == {(ORG, "code-api"): (added,)}


def test_the_index_is_built_again_only_when_the_entries_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trunk = repo_config(org=ORG, namespace="code-api", repo="acme/api", git_branch="main")
    branch = repo_config(org=ORG, namespace="code-api-dev", repo="acme/api", git_branch="dev")
    _serve(monkeypatch, [trunk, branch])
    first = repos.entry_index()
    # Equal entries in a new list, as each call of config_entries() returns.
    assert repos.entry_index() is first
    decided = dataclasses.replace(branch, inherits_trunk_access=True)
    _serve(monkeypatch, [trunk, decided])
    second = repos.entry_index()
    assert second is not first
    assert second.entries[(ORG, "code-api-dev")] == (decided, trunk)
