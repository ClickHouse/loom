"""The configuration a branch's inheritance is read from: the operator entry's `trunk` and
`inherits_trunk_access` keys, a registry row's column, an access row's decided value, and
the index that gives each entry its repository's trunk."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.code.app.index import repo_registry as reg
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.code.domain.index.repos import trunk_entry
from server.settings import settings
from tests.unit.code_fixtures import repo_config

ORG = "acme"
# When the registry rows of a test were created, unless it says otherwise.
ADDED = datetime(2026, 1, 5, 9, 30)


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
        "created_at": ADDED,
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
    monkeypatch.setattr(repos, "_index", None)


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


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("[2001:db8::0.0.0.1]/acme/api", "[2001:db8::0.0.0.2]/acme/api"),
        ("[2001:db8::1]/../acme/api", "[2001:db8::2]/../acme/api"),
        ("[2001:db8::0.0.0.1]/../acme/api", "[2001:db8::0.0.0.2]/../acme/api"),
        ("ci@[2001:db8::0.0.0.1]/acme/api", "ci@[2001:db8::0.0.0.2]/acme/api"),
    ],
)
def test_the_index_reads_names_of_two_addresses_in_brackets_as_two_repositories(
    monkeypatch: pytest.MonkeyPatch, first: str, second: str
) -> None:
    """Fails when operator's entries over paths, whose names hold two IPv6 addresses in
    brackets in their first parts, written with a dotted quad or without, with a `..`
    segment after that part or text before the brackets, are not two repositories in
    the index: a branch takes the trunk of the repository its own name names, and none
    where that repository has no trunk."""
    api, team = "/srv/git/acme/api.git", "/srv/git/team/api.git"
    trunk = repo_config(
        org=ORG, namespace="code-api", repo=first, git_remote=api, git_branch="main"
    )
    release = repo_config(
        org=ORG, namespace="code-api-release", repo=first, git_remote=api, git_branch="release"
    )
    other = repo_config(
        org=ORG, namespace="code-team-release", repo=second, git_remote=team, git_branch="release"
    )
    _serve(monkeypatch, [trunk, release, other])
    index = repos.entry_index()
    assert index.entries[(ORG, "code-api")] == (trunk, None)
    assert index.entries[(ORG, "code-api-release")] == (release, trunk)
    assert index.entries[(ORG, "code-team-release")] == (other, None)
    assert index.branches == {(ORG, "code-api"): (release,)}


def _operator(namespace: str, branch: str, **kw: Any) -> repos.RepoConfig:
    return repo_config(org=ORG, namespace=namespace, repo="acme/api", git_branch=branch, **kw)


def _page(namespace: str, branch: str, **kw: Any) -> repos.RepoConfig:
    return reg.row_to_config(_row(namespace=namespace, git_branch=branch, **kw))


def _later(minutes: int) -> datetime:
    return ADDED + timedelta(minutes=minutes)


def test_a_trunk_added_from_the_page_never_displaces_the_operators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any writer may add a repository's `main` from the page. The trunk is the entry the
    operator marked, else the operator's own `master` or `main`, never the first by name,
    so the added entry neither takes the branches' readers nor becomes theirs."""
    marked = _operator("code-r-develop", "develop", trunk=True)
    release = _page("code-r-release-1", "release-1")
    added = _page("code-r", "main")
    _serve(monkeypatch, [marked, release, added])
    index = repos.entry_index()
    assert index.entries[(ORG, "code-r-release-1")] == (release, marked)
    assert index.entries[(ORG, "code-r")] == (added, None)
    assert index.branches == {(ORG, "code-r-develop"): (release,)}
    assert index.kept_own == {}

    master = _operator("code-z", "master")
    _serve(monkeypatch, [master, release, added])
    assert repos.entry_index().entries[(ORG, "code-r-release-1")] == (release, master)

    # The operator's repository names no trunk: an added `main` does not name one either.
    develop = _operator("code-r-develop", "develop")
    _serve(monkeypatch, [develop, release, added])
    index = repos.entry_index()
    assert index.entries[(ORG, "code-r-release-1")] == (release, None)
    assert index.branches == {} and index.kept_own == {}


def test_a_repository_added_from_the_page_takes_its_trunk_from_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trunk, release = _page("code-r", "main"), _page("code-r-release-1", "release-1")
    _serve(monkeypatch, [trunk, release])
    assert repos.entry_index().entries[(ORG, "code-r-release-1")] == (release, trunk)


def test_a_trunk_added_from_the_page_after_a_branch_never_takes_its_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Any writer may add `main` to a repository registered on another branch, and becomes
    its admin. A branch registered before that trunk set its value for no trunk, so the
    trunk's readers never read it; a branch registered with or after the trunk takes them,
    and the first trunk registered keeps them when a writer adds another."""
    develop = _page("code-r-develop", "develop")
    old = _page("code-r-release-1", "release-1", inherits_trunk_access=inheritance.YES)
    trunk = _page("code-r", "main", created_at=_later(5))
    new = _page("code-r-release-2", "release-2", created_at=_later(5))
    _serve(monkeypatch, [develop, old, trunk, new])
    index = repos.entry_index()
    assert index.entries[(ORG, "code-r-release-1")] == (old, None)
    assert index.entries[(ORG, "code-r-develop")] == (develop, None)
    assert index.entries[(ORG, "code-r-release-2")] == (new, trunk)
    assert index.branches == {(ORG, "code-r"): (new,)}
    assert index.kept_own == {
        (ORG, "code-r-release-1"): "newer_trunk",
        (ORG, "code-r-develop"): "newer_trunk",
    }

    master = _page("code-r-master", "master", created_at=_later(10))
    _serve(monkeypatch, [develop, old, trunk, new, master])
    index = repos.entry_index()
    assert index.entries[(ORG, "code-r-release-2")] == (new, trunk)
    assert index.entries[(ORG, "code-r-master")] == (master, None)
    assert (ORG, "code-r-release-2") not in index.kept_own
    assert repos.repository_trunk(master, [develop, old, trunk, new, master]) is trunk


def test_a_trunk_configured_by_the_operator_counts_for_every_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = _page("code-r-release-1", "release-1", created_at=_later(-60))
    trunk = _operator("code-r", "main")
    _serve(monkeypatch, [trunk, release])
    assert repos.entry_index().entries[(ORG, "code-r-release-1")] == (release, trunk)


def test_a_repository_whose_registry_times_are_unknown_has_no_trunk_for_its_branches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A time not known is never read as the older: the branch keeps its own readers."""
    trunk = _page("code-r", "main", created_at=None)
    release = _page("code-r-release-1", "release-1")
    _serve(monkeypatch, [trunk, release])
    assert repos.entry_index().entries[(ORG, "code-r-release-1")] == (release, None)
    assert repos.entry_index().kept_own == {(ORG, "code-r-release-1"): "newer_trunk"}


@pytest.mark.parametrize(
    "candidates",
    [
        [_page("code-r", "main"), _page("code-r-master", "master")],
        [_operator("code-r", "main"), _operator("code-r-master", "master")],
        [_operator("code-r-a", "a", trunk=True), _operator("code-r-b", "b", trunk=True)],
    ],
    ids=["page", "operator", "marked"],
)
def test_a_repository_with_several_candidate_trunks_has_none(
    monkeypatch: pytest.MonkeyPatch, candidates: list[repos.RepoConfig]
) -> None:
    """Its branches keep their own readers, and `code.repos` says why. Entries added from
    the page are candidates when registered at the same time."""
    release = _page("code-r-release-1", "release-1")
    _serve(monkeypatch, [*candidates, release])
    index = repos.entry_index()
    assert index.entries[(ORG, "code-r-release-1")] == (release, None)
    assert index.branches == {}
    assert index.kept_own == {(ORG, "code-r-release-1"): "several_trunks"}
    assert repos.repository_trunk(release, [*candidates, release]) is None


def test_the_index_is_built_once_per_registry_snapshot_and_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lookup parses no configuration JSON and stats no clone directory: the entries
    are derived again only when a registry read replaced the snapshot or the operator's
    configuration changed."""
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    derived: list[int] = []
    config_entries = repos.config_entries

    def counted() -> list[repos.RepoConfig]:
        derived.append(1)
        return config_entries()

    monkeypatch.setattr(repos, "config_entries", counted)
    reg.reset_for_tests()
    try:
        repos.set_registry_repos([reg.row_to_config(_row())], frozenset())
        first = repos.entry_index()
        (trunk,) = [c for c in repos.configured_repos() if c.namespace == "code-api"]
        assert first.entries[(ORG, "code-api-dev")][1] == trunk
        assert repos.entry_index() is first and len(derived) == 1
        decided = reg.row_to_config(_row(inherits_trunk_access=inheritance.YES))
        repos.set_registry_repos([decided], frozenset())
        second = repos.entry_index()
        assert second is not first and second.entries[(ORG, "code-api-dev")][0] == decided
        assert repos.entry_index() is second and len(derived) == 2
        monkeypatch.setattr(settings, "code_git_branch", "develop")
        third = repos.entry_index()
        assert third is not second and third.entries[(ORG, "code-api-dev")][1] is None
        assert len(derived) == 3
    finally:
        reg.reset_for_tests()
