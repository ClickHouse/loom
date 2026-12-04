"""A listing over the configured repositories derives them once.

Deriving the configured entries parses the operator's configuration and takes a
`realpath` and a `stat` of every entry's clone directory. A call that walks every entry
and asks, for each, a helper that takes one namespace (the gate, its classification, its
trunk) derives them again per entry: the entries squared, on the event loop, and no
other request is answered until it ends.

The entries here go through the real configuration parse and the real gate: two orgs,
repositories of several branches whose trunk is neither first nor last, a branch added
from the Repositories page, and entries the caller may only ask to join or may not see.
Each listing's answer is asserted beside its derivation count.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_repos import CodeReposInput
from server.code.app import index_status, repo_scope
from server.code.app import repos as listing
from server.code.app.index import repo_registry
from server.code.domain.index import repos
from server.code.domain.index.remote import repo_tag
from server.identity.app import namespace_classification
from server.memory.app import code_link_reads
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import acting_as, principal

pytestmark = pytest.mark.asyncio

ME = "avery@example.com"


def _entry(org: str, namespace: str, repo: str, branch: str, **fields: Any) -> dict[str, Any]:
    return {"org": org, "namespace": namespace, "repo": repo, "git_branch": branch, **fields}


# org `o`, the caller's. `p` configures one release branch of a repository whose trunk
# only `o` does: that branch is the repository's trunk in `p`.
ENTRIES = [
    _entry("o", "code-widgets-26-1", "acme/widgets", "26.1", org_readable=True),
    _entry("o", "code-widgets", "acme/widgets", "main", org_readable=True),
    _entry("o", "code-widgets-26-2", "acme/widgets", "26.2", org_readable=True),
    _entry("o", "code-gears-25-8", "acme/gears", "25.8"),  # the caller holds a grant
    _entry("o", "code-gears", "acme/gears", "main"),  # no grant: may ask to join
    _entry("o", "code-safe", "acme/safe", "main", classification="restricted"),
    _entry("o", "code-vault", "acme/vault", "main", classification="restricted"),  # closed
    _entry("p", "code-p-widgets", "acme/widgets", "26.1", org_readable=True),
]
# a branch a member added from the Repositories page
PAGE_BRANCH = ("o", "code-widgets-25-3")


def _directory() -> RecordingCH:
    """The directory rows the listing and the gate read: `code-vault` is closed, the
    caller reads `code-gears-25-8` by grant, and nobody maintains `code-gears`."""
    ch = RecordingCH(strict=False)
    ch.on(
        "toString(join_policy) AS join_policy",
        [
            {"org": "o", "namespace": "code-vault", "join_policy": "closed"},
            {"org": "o", "namespace": "code-widgets", "join_policy": "open"},
        ],
    )
    ch.on(
        "WHERE subject IN",
        [{"org": "o", "namespace": "code-gears-25-8", "status": "active", "role": "viewer"}],
    )
    ch.on(
        "WHERE role = 'admin'",
        [{"org": "o", "namespace": ns} for ns in ("code-widgets", "code-safe", "code-vault")],
    )
    return ch


@pytest.fixture
def derivations(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """The entries above as the configured ones, the directory they are gated by, and
    the number of times the operator's entries are derived."""

    async def status(cfg: Any, **_: Any) -> Any:
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=0,
            scip_py_lag=0,
            tier_health=[],
            state={},
            last_refresh_at="",
            counts={},
            chunks_total=0,
            chunks_embedded=0,
            embedding_coverage=1.0,
        )

    async def registry_as_set(**_: Any) -> list[Any]:
        return []

    count = [0]
    derive = repos._configured_from_env

    def counted(config: Any, errors: dict[str, str]) -> list[Any]:
        count[0] += 1
        return derive(config, errors)

    monkeypatch.setattr(settings, "code_repos_json", json.dumps(ENTRIES))
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(repo_registry, "refresh_db_repos", registry_as_set)
    monkeypatch.setattr(index_status, "_repo_status", status)
    monkeypatch.setattr(repos, "_configured_from_env", counted)
    _directory().install(monkeypatch)
    org, namespace = PAGE_BRANCH
    page = repo_config(
        org=org,
        namespace=namespace,
        repo="acme/widgets",
        git_remote="https://github.com/acme/widgets.git",
        git_branch="25.3",
        source="registry",
        row_kind="page",
    )
    repos.set_registry_repos([page], frozenset({PAGE_BRANCH}))
    index_status.reset_repo_status_cache()
    namespace_classification.reset()
    yield count
    repos.reset_for_tests()
    index_status.reset_repo_status_cache()
    namespace_classification.reset()


def _member() -> Any:
    """A person of org `o` whose token names only a memory namespace of their own."""
    return principal(
        Role.VIEWER, org="o", namespaces=("personal",), subject=ME, service_account=False
    )


# namespace, readable, primary namespace, classification, join policy, role, why refused
LISTED = [
    ("code-widgets-26-1", True, "code-widgets", "standard", "approval", "", ""),
    ("code-widgets", True, "code-widgets", "standard", "open", "", ""),
    ("code-widgets-26-2", True, "code-widgets", "standard", "approval", "", ""),
    ("code-gears-25-8", True, "code-gears", "standard", "approval", "viewer", ""),
    ("code-gears", False, "", "standard", "approval", "", "not_member"),
    ("code-safe", False, "", "restricted", "approval", "", "not_member"),
    ("code-widgets-25-3", False, "", "standard", "approval", "", "not_member"),
]


async def test_code_repos_lists_what_the_caller_may_read_or_ask_to_join(
    derivations: list[int],
) -> None:
    """The closed restricted entry and the other org's entry are not listed; an entry
    the caller may not read carries no status."""
    with acting_as(_member()):
        out = await listing.handle_code_repos(CodeReposInput(org="o"))
    assert [
        (
            r.namespace,
            r.readable,
            r.primary_namespace,
            r.classification,
            r.join_policy,
            r.my_role,
            r.unreadable_reason,
        )
        for r in out.repos
    ] == LISTED
    assert {r.org for r in out.repos} == {"o"}
    assert [r.git_head for r in out.repos] == ["h", "h", "h", "h", "", "", ""]
    assert [r.has_maintainer for r in out.repos] == [False, True, False, False, False, True, False]
    assert [r.source for r in out.repos] == ["config"] * 6 + ["registry"]


async def test_code_repos_derives_the_configured_entries_once(derivations: list[int]) -> None:
    """The listing asks the gate about every entry, and the gate asks for the entry's
    classification and whether it is a repository: each answer derived every entry."""
    with acting_as(_member()):
        await listing.handle_code_repos(CodeReposInput(org="o"))
    assert derivations == [1], f"one listing derived the operator's entries {derivations[0]} times"


def _tag(repo: str) -> str:
    return repo_tag(f"https://github.com/{repo}.git")


async def _stale_links_asked(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What `stale_links` asks the link store for on a memory namespace."""
    asked: dict[str, Any] = {}

    async def stale_of_served(org: str, namespace: str, states: list[str], **kw: Any) -> list[Any]:
        asked.update(kw)
        return []

    monkeypatch.setattr(code_link_reads.store, "stale_of_served", stale_of_served)
    with acting_as(_member()):
        await code_link_reads.stale_links("o", "personal", None, limit=5)
    return asked


async def test_the_stale_links_of_a_memory_namespace_are_read_in_each_readable_trunk(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A memory namespace's links are in the trunk its `repo:` tag names: every entry
    of the org under its repository's trunk, read among those the caller may read."""
    asked = await _stale_links_asked(monkeypatch)
    widgets, gears = (_tag("acme/widgets"), "code-widgets"), (_tag("acme/gears"), "code-gears")
    assert asked["trunk"] == ""
    assert asked["tag_namespaces"] == [
        *[widgets] * 3,
        *[gears] * 2,
        (_tag("acme/safe"), "code-safe"),
        (_tag("acme/vault"), "code-vault"),
        widgets,  # the branch added from the page
    ]
    # org-readable; the caller's grant is on a branch of `acme/gears`, not its trunk
    assert asked["readable"] == ["code-widgets"]


async def test_stale_links_derive_the_configured_entries_once(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each entry of the org is asked for its trunk, and the gate for each trunk."""
    await _stale_links_asked(monkeypatch)
    assert derivations == [1], f"one read derived the operator's entries {derivations[0]} times"


async def test_repo_names_are_each_repository_under_its_trunk(derivations: list[int]) -> None:
    assert repo_scope.repo_names("o") == {
        _tag("acme/widgets"): ("acme/widgets", "code-widgets"),
        _tag("acme/gears"): ("acme/gears", "code-gears"),
        _tag("acme/safe"): ("acme/safe", "code-safe"),
        _tag("acme/vault"): ("acme/vault", "code-vault"),
    }
    # a repository's trunk is chosen within an org
    assert repo_scope.repo_names("p") == {_tag("acme/widgets"): ("acme/widgets", "code-p-widgets")}


async def test_repo_names_derive_the_configured_entries_once(derivations: list[int]) -> None:
    """Each entry of the org is asked for its trunk."""
    repo_scope.repo_names("o")
    assert derivations == [1], f"one listing derived the operator's entries {derivations[0]} times"


def _namespaces(org: str = "o") -> list[str]:
    return [c.namespace for c in repos.configured_repos() if c.org == org]


async def test_a_block_reads_a_registry_snapshot_that_replaces_the_one_it_read(
    derivations: list[int],
) -> None:
    """A branch added from the page, and a maintainer's access row that restricts an
    operator entry, are in the next answer, with nothing derived again."""
    access = repo_config(
        org="o", namespace="code-gears", classification="restricted", row_kind="access"
    )
    with repos.derived_once():
        assert "code-widgets-25-3" in _namespaces()
        assert namespace_classification.config_classification("o", "code-gears") == "standard"
        repos.set_registry_repos([access], frozenset())
        assert "code-widgets-25-3" not in _namespaces()
        assert namespace_classification.config_classification("o", "code-gears") == "restricted"
    assert derivations == [1]


async def test_nothing_is_held_once_the_block_ends(
    derivations: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's configuration is read once per block: a change to it is in the
    first answer after the block, and in a task the block started that outlives it."""
    release = asyncio.Event()

    async def later() -> list[str]:
        await release.wait()
        return _namespaces("p")

    with repos.derived_once():
        task = asyncio.create_task(later())
        assert _namespaces("p") == ["code-p-widgets"]
        with repos.derived_once():  # a block inside a block is the outer one
            assert _namespaces("p") == ["code-p-widgets"]
        monkeypatch.setattr(settings, "code_repos_json", json.dumps(ENTRIES[:-1]))
        assert _namespaces("p") == ["code-p-widgets"]
    assert derivations == [1]
    release.set()
    assert await task == []
    assert _namespaces("p") == []
    assert derivations == [3]
