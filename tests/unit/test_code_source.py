"""Which repository a code call reads when it names none (`source.resolve_code_source`)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from server.auth.fail_closed import answered_unverified
from server.auth.jwt import AuthInfo
from server.code.app import source
from server.code.app.repo_scope import namespace_repo_tag
from server.code.app.source import CodeSource
from server.code.domain.index import repos
from server.code.domain.index.remote import repo_tag
from server.code.domain.scope import set_code_scope
from server.core import request_work
from server.identity.app import registration
from server.memory.domain.request_repo import set_request_repo
from server.settings import settings
from tests.unit.code_fixtures import configure_repositories, repo_config
from tests.unit.principals import ORG, principal

APP, MAIN, SECRET = "code-app", "code-main", "code-secret"
UNKNOWN_TAG = "repo:0123456789"


def _entry(namespace: str, repo: str, **fields: object) -> repos.RepoConfig:
    remote = f"https://github.com/{repo}.git"
    return repo_config(org=ORG, namespace=namespace, repo=repo, git_remote=remote, **fields)


ENTRIES = (
    _entry(APP, "acme/app"),
    _entry("code-app-next", "acme/app", git_branch="next"),
    _entry(MAIN, "acme/main"),
    _entry(SECRET, "acme/secret", classification="restricted"),
)


@pytest.fixture(autouse=True)
def _repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_repositories(monkeypatch, *ENTRIES)
    monkeypatch.setattr(settings, "code_namespace", "")


def _resolve(
    *,
    named: str = "",
    scope: str = "",
    tag: str = "",
    auth: AuthInfo | None = None,
) -> CodeSource:
    """The source for a connection that sends `scope` and `tag`, called by `auth` (an org
    member who reads no repository, by default)."""

    async def run() -> CodeSource:
        set_code_scope(scope and (scope if "/" in scope else f"{ORG}/{scope}"))
        set_request_repo(tag)
        caller = auth or principal("viewer", namespaces=("personal",))
        return await source.resolve_code_source(ORG, named, caller)

    return asyncio.run(run())


def _tag(namespace: str) -> str:
    return namespace_repo_tag(ORG, namespace)


# ---- the order


def test_a_namespace_the_call_names_is_its_own_source() -> None:
    """Beside any checkout: the caller asked for that one."""
    assert _resolve(named=MAIN, scope=APP, tag=UNKNOWN_TAG) == CodeSource(MAIN, "named")


def test_the_code_scope_comes_before_the_checkouts_tag() -> None:
    assert _resolve(scope="code-app-next", tag=_tag(APP)) == CodeSource(
        "code-app-next", "scope", "acme/app"
    )


def test_the_checkouts_tag_names_its_repositorys_trunk() -> None:
    assert _resolve(tag=_tag(APP)) == CodeSource(APP, "scope", "acme/app")


def test_the_deployments_default_answers_a_connection_that_names_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    assert _resolve() == CodeSource(MAIN, "deployment_default", "acme/main")


def test_nothing_names_a_repository() -> None:
    """A missing tag never reads as an unindexed checkout."""
    assert _resolve() == CodeSource("", "none")


def test_a_default_the_deployment_refuses_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    monkeypatch.setattr(repos, "page_namespaces", lambda: frozenset({(ORG, MAIN)}))
    assert _resolve(tag=UNKNOWN_TAG) == CodeSource("", "none", unindexed=True)


# ---- a checkout of another repository than the one that answers


def test_a_scope_beside_a_checkout_of_another_configured_repository_says_so() -> None:
    assert _resolve(scope=MAIN, tag=_tag(APP)) == CodeSource(MAIN, "scope", "acme/main", other=True)


@pytest.mark.parametrize(
    "tag", [UNKNOWN_TAG, repo_tag("git@github-work:acme/main.git"), _tag(SECRET)]
)
def test_a_tag_of_no_repository_the_caller_knows_says_nothing_beside_a_scope(tag: str) -> None:
    """The checkout may be the scope's own repository, its remote written with an SSH alias."""
    assert tag != _tag(MAIN)
    assert _resolve(scope=MAIN, tag=tag) == CodeSource(MAIN, "scope", "acme/main")


def test_a_branch_fetched_from_a_mirror_is_the_same_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remote = "https://mirror.example.com/acme/app.git"
    mirrored = repo_config(
        org=ORG, namespace="code-app-next", repo="acme/app", git_remote=remote, git_branch="next"
    )
    configure_repositories(monkeypatch, ENTRIES[0], mirrored)
    assert _tag("code-app-next") != _tag(APP)
    assert _resolve(scope="code-app-next", tag=_tag(APP)) == CodeSource(
        "code-app-next", "scope", "acme/app"
    )


def test_the_default_beside_an_unindexed_checkout_is_another_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_namespace", MAIN)
    assert _resolve(tag=UNKNOWN_TAG) == CodeSource(
        MAIN, "deployment_default", "acme/main", other=True, unindexed=True
    )


def test_a_scope_of_another_org_does_not_make_the_checkout_unindexed() -> None:
    assert _resolve(scope="elsewhere/code-app", tag=UNKNOWN_TAG) == CodeSource("", "none")


# ---- a repository the caller is not told of


@pytest.mark.parametrize("default", ["", MAIN])
def test_a_hidden_repository_is_one_that_is_not_configured(
    monkeypatch: pytest.MonkeyPatch, default: str
) -> None:
    monkeypatch.setattr(settings, "code_namespace", default)
    tag = _tag(SECRET)
    sent = [{"scope": SECRET}, {"tag": tag}, {"scope": SECRET, "tag": tag}]
    hidden = [_resolve(**headers) for headers in sent]
    configure_repositories(monkeypatch, *ENTRIES[:-1])
    assert hidden == [_resolve(**headers) for headers in sent]
    assert all(s.unindexed and s.namespace == default for s in hidden)


def test_a_restricted_repository_the_token_reads_is_told_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It has no directory row, so the listings keep it from everyone; the gate decides."""
    reads = AsyncMock(return_value=True)
    monkeypatch.setattr(source, "reads_for_wording", reads)
    assert _resolve(scope=SECRET) == CodeSource(SECRET, "scope", "acme/secret")
    reads.assert_awaited_once()


@pytest.mark.parametrize("reads", [False, True])
def test_a_failed_read_hides_a_repository_as_the_servers_unless_the_gate_admits(
    monkeypatch: pytest.MonkeyPatch, reads: bool
) -> None:
    monkeypatch.setattr(registration, "namespace_row", AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(source, "reads_for_wording", AsyncMock(return_value=reads))

    async def run() -> tuple[CodeSource, bool]:
        request_work.begin()
        set_code_scope(f"{ORG}/{SECRET}")
        caller = principal("viewer", namespaces=("personal",))
        return await source.resolve_code_source(ORG, "", caller), answered_unverified()

    shown = CodeSource(SECRET, "scope", "acme/secret")
    hidden = CodeSource("", "none", unindexed=True)
    assert asyncio.run(run()) == ((shown, False) if reads else (hidden, True))


def test_a_standard_repository_is_resolved_with_no_read(monkeypatch: pytest.MonkeyPatch) -> None:
    row, reads = AsyncMock(), AsyncMock()
    monkeypatch.setattr(registration, "namespace_row", row)
    monkeypatch.setattr(source, "reads_for_wording", reads)
    _resolve(named=SECRET)
    _resolve(scope=APP, tag=_tag(APP))
    _resolve(tag=_tag(APP))
    row.assert_not_awaited()
    reads.assert_not_awaited()
