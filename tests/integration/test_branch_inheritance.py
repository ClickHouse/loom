"""Branch inheritance through the real gate, in this process, on the deployment's stores:
registry rows, directory rows and grants as the server stores them, the registry snapshot
read as every process reads it (`repo_registry.refresh_db_repos`), the org's
classification snapshot read from the directory, the refresher's decision
(`inheritance_decide.run`), and the gate's checks (`authz.check_authorized`,
`authz.CachedGate`). The fleet gate is set as the refresher sets it once every live
process runs the migration (`inheritance_state`).

A reader of a restricted repository's trunk reads a branch added with the default value,
on their own token and through a bot reading for them within its ceiling, with no grant
on the branch, until the trunk grant is revoked; a token naming another branch alone is
refused on it as on a namespace the org does not hold. The refresher closes the
repository's undecided branches. On a standard repository it closes a stricter branch,
opens an equal one and keeps a maintainer's value, and `code.repos` lists the open one as
inheriting once the fleet gate opens. An org member reads a branch added under an
org-readable entry until the branch is restricted, and not an operator's branch entry set
not to take the trunk's readers. The admin of a trunk added after a branch reads none of
it. Under an audience the gate decides a branch on its trunk too, and an org-readable
entry whose directory row restricts it reaches no audience but a person with a grant on
it. An unreadable classification refuses the branch, marked unverified. Runs under each
memory authority."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio

from server.auth import reach
from server.auth.authz import CachedGate, check_authorized
from server.auth.context import resolve_my_namespaces, set_current_auth
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.code.app.index import inheritance_decide, inheritance_state
from server.code.app.index import repo_registry as reg
from server.code.domain import inheritance
from server.code.domain.index import repos
from server.core.ch import set_query_tag
from server.identity.app import directory as identity_directory
from server.identity.app import namespace_classification as nc
from server.operations.base import Role
from server.settings import settings
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._resources import grant_rows, register_rows, unique_org

pytestmark = pytest.mark.asyncio


@dataclasses.dataclass
class _Repo:
    """One repository of a fresh org: its trunk on `main` and its branches by name."""

    org: str
    name: str
    trunk: str
    branches: dict[str, str]  # branch -> namespace

    @property
    def remote(self) -> str:
        return f"https://example.com/{self.name}.git"


@pytest_asyncio.fixture
async def stores(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """This process's store client, the registry on, the fleet gate open and every
    snapshot read again."""
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(inheritance_state, "_applied", True)
    set_query_tag("test.branch_inheritance")
    async with _in_process.stores() as ch:
        nc.reset()
        yield ch
        nc.reset()
    set_current_auth(None)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


def _directory_row(org: str, namespace: str, classification: str, join: str) -> dict[str, Any]:
    """A code namespace's directory row, as registering a repository leaves it."""
    return {
        "org": org,
        "namespace": namespace,
        "owner_email": "ops",
        "description": "",
        "active": True,
        "kind": "code",
        "visibility": "private",
        "classification": classification,
        "join_policy": join,
        "created_at": _now(),
        "updated_at": _now(),
    }


def _grant(
    org: str, namespace: str, subject: str, *, revoked: bool = False, role: str = "viewer"
) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": role,
        "granted_at": _now(),
        "granted_by": "ops",
        "revoked_at": _now() if revoked else None,
        "expires_at": None,
        "reason": "",
        "version": 2 if revoked else 1,
        "status": "revoked" if revoked else "active",
    }


async def _register(
    ch: Any,
    repo: _Repo,
    namespace: str,
    branch: str,
    *,
    classification: str,
    join: str,
    inherits: int = inheritance.UNDECIDED,
) -> None:
    """A registry row and its directory row, as `code.repo.add` (`inherits` undecided) or
    `code.repo.add_branch` (its value) writes them."""
    await reg.insert_entry(
        org=repo.org,
        namespace=namespace,
        repo=repo.name,
        git_remote=repo.remote,
        branch=branch,
        classification=classification,
        join_policy=join,
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="ops",
        inherits_trunk_access=inherits,
    )
    await register_rows(ch, [_directory_row(repo.org, namespace, classification, join)])


async def _snapshot() -> None:
    """The registry and the classification read again, as the next refresh reads them."""
    await reg.refresh_db_repos(force=True)
    nc.reset()


async def _restricted_repo(ch: Any) -> _Repo:
    """A restricted repository: its trunk, two branches registered before the column
    (undecided) and one added with the default value."""
    tag = uuid.uuid4().hex[:6]
    org = unique_org("inherit")
    repo = _Repo(org, f"acme/vault-{tag}", f"code-vault-{tag}", {})
    await _register(ch, repo, repo.trunk, "main", classification="restricted", join="closed")
    for branch in ("26.1", "26.2"):
        repo.branches[branch] = f"code-vault-{tag}-{branch.replace('.', '-')}"
        await _register(
            ch, repo, repo.branches[branch], branch, classification="restricted", join="closed"
        )
    repo.branches["26.3"] = f"code-vault-{tag}-26-3"
    await _register(
        ch,
        repo,
        repo.branches["26.3"],
        "26.3",
        classification="restricted",
        join="closed",
        inherits=inheritance.YES,
    )
    await _snapshot()
    return repo


def _person(org: str, *namespaces: str, subject: str = "pat") -> AuthInfo:
    """A person's token whose claim names `namespaces`."""
    return AuthInfo(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


def _for_person(org: str, person: str, *ceiling: str) -> AuthInfo:
    """A bot's token reading as `person` within `ceiling` (a delegation token)."""
    return AuthInfo(
        subject=person,
        org=org,
        namespaces=ceiling,
        roles=(Role.VIEWER,),
        ns_roles=tuple((ns, "viewer") for ns in ceiling),
        is_service_account=False,
        creator=person,
        reads_as_creator=True,
        ceiling_bound=True,
        act="sa:reader-bot",
        delegation_id=uuid.uuid4().hex,
    )


async def _reads(auth: AuthInfo, org: str, namespace: str) -> bool:
    try:
        await check_authorized(auth, Role.VIEWER, org, namespace)
    except PermissionError:
        return False
    return True


async def _reads_for(auth: AuthInfo, audience: str, namespace: str) -> bool:
    """`_reads` under `audience`, bound as the transports bind a content read's reach."""
    bound = reach.Reach(org=auth.org, person=auth.subject, audience=reach.parse_audience(audience))
    with reach.bound(bound):
        return await _reads(auth, auth.org, namespace)


async def _refusal(auth: AuthInfo, org: str, namespace: str) -> PermissionError:
    with pytest.raises(PermissionError) as refused:
        await check_authorized(auth, Role.VIEWER, org, namespace)
    return refused.value


async def _refused_as_unknown(auth: AuthInfo, org: str, namespace: str) -> None:
    """`auth` is refused on `namespace` in the words a namespace the org does not hold is
    refused in, which name nothing but the namespace asked for: not its trunk."""
    unknown = f"code-nope-{uuid.uuid4().hex[:6]}"
    got, expected = await _refusal(auth, org, namespace), await _refusal(auth, org, unknown)
    assert type(got) is type(expected)
    assert str(got) == str(expected).replace(unknown, namespace), (str(got), str(expected))


async def test_a_trunk_reader_reads_a_new_branch_of_a_restricted_repository(stores: Any) -> None:
    repo = await _restricted_repo(stores)
    org, trunk, b1, b3 = repo.org, repo.trunk, repo.branches["26.1"], repo.branches["26.3"]
    await grant_rows(stores, [_grant(org, trunk, "pat"), _grant(org, b1, "kim")])
    pat = _person(org, trunk)
    assert await _reads(pat, org, b3)
    # The cached gate passes the branch's grant, which the trunk's check does not reuse.
    assert await CachedGate(pat, org).admits(b3, Role.VIEWER)
    set_current_auth(pat)
    assert await resolve_my_namespaces(org) == [trunk, b3]

    # A bot reading for pat within a ceiling of the trunk, with pat's grant on it.
    bot = _for_person(org, "pat", trunk)
    assert await _reads(bot, org, b3)
    assert await CachedGate(bot, org).admits(b3, Role.VIEWER)
    assert not await _reads(_for_person(org, "pat", b1), org, b3)

    # A token naming another branch alone, with a grant there, reads neither the branch
    # nor the trunk, and its refusals say nothing of the repository.
    kim = _person(org, b1, subject="kim")
    assert await _reads(kim, org, b1)
    await _refused_as_unknown(kim, org, b3)
    await _refused_as_unknown(kim, org, trunk)
    # Nor does a write reach the branch through the trunk.
    with pytest.raises(PermissionError):
        await check_authorized(_person(org, trunk, b3), Role.WRITER, org, b3)

    # Without the fleet gate no branch is read through its trunk.
    inheritance_state._applied = False
    try:
        assert not await _reads(pat, org, b3)
    finally:
        inheritance_state._applied = True

    # The trunk grant revoked: the branch goes with it, at the next grant read.
    await grant_rows(stores, [_grant(org, trunk, "pat", revoked=True)])

    async def cut() -> bool:
        return not await _reads(pat, org, b3)

    await eventually(cut, max_wait=30.0, description="the branch refused with the trunk")


async def _decided(org: str, namespaces: dict[str, bool | None]) -> Callable[[], Any]:
    """A predicate that runs the refresher's decision over `org`'s entries and holds once
    each of `namespaces` reads its value. Another process's refresher may decide them
    first, or hold the decision's lease: the outcome is the same."""

    async def held() -> bool:
        await inheritance_decide.run()
        await _snapshot()
        await nc.restricted_set(org)
        read = {c.namespace: c.inherits_trunk_access for c in repos.config_entries()}
        return all(read.get(ns) is value for ns, value in namespaces.items())

    return held


async def test_the_refresher_closes_a_restricted_repositorys_undecided_branches(
    stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = await _restricted_repo(stores)
    org, trunk, b1, b2 = repo.org, repo.trunk, repo.branches["26.1"], repo.branches["26.2"]
    await grant_rows(stores, [_grant(org, trunk, "pat")])
    entries = repos.config_entries
    monkeypatch.setattr(repos, "config_entries", lambda: [c for c in entries() if c.org == org])
    await eventually(
        await _decided(org, {b1: False, b2: False, repo.branches["26.3"]: True}),
        max_wait=30.0,
        description="the restricted branches decided",
    )
    for branch in (b1, b2):
        assert await identity_directory.branch_inheritance(org, branch) == (
            identity_directory.BranchInheritance(False, "off", "field")
        )
        assert not await _reads(_person(org, trunk), org, branch)


async def test_the_refresher_decides_a_standard_repositorys_branches_by_their_join_rule(
    stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = uuid.uuid4().hex[:6]
    org = unique_org("inherit-std")
    repo = _Repo(org, f"acme/shop-{tag}", f"code-shop-{tag}", {})
    await _register(stores, repo, repo.trunk, "main", classification="standard", join="open")
    stricter, equal, kept = (f"code-shop-{tag}-{n}" for n in ("strict", "equal", "kept"))
    await _register(stores, repo, stricter, "26.1", classification="standard", join="approval")
    await _register(stores, repo, equal, "26.2", classification="standard", join="open")
    # A maintainer's false, written before the refresher ran.
    await _register(
        stores, repo, kept, "26.3", classification="standard", join="open", inherits=inheritance.NO
    )
    await _snapshot()
    entries = repos.config_entries
    monkeypatch.setattr(repos, "config_entries", lambda: [c for c in entries() if c.org == org])
    await eventually(
        await _decided(org, {stricter: False, equal: True, kept: False}),
        max_wait=30.0,
        description="the standard branches decided",
    )
    state = identity_directory.branch_inheritance
    assert await state(org, equal) == identity_directory.BranchInheritance(True, "inherits")
    assert await state(org, stricter) == identity_directory.BranchInheritance(
        False, "off", "join_policy"
    )
    assert await state(org, kept) == identity_directory.BranchInheritance(False, "off", "field")
    inheritance_state._applied = False
    assert await state(org, equal) == identity_directory.BranchInheritance(True, "from_upgrade")


async def test_an_org_member_reads_a_branch_of_an_org_readable_entry_until_it_is_restricted(
    stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = uuid.uuid4().hex[:6]
    org = unique_org("inherit-open")
    repo = _Repo(org, f"acme/docs-{tag}", f"code-docs-{tag}", {})
    entry = {
        "org": org,
        "namespace": repo.trunk,
        "repo": repo.name,
        "git_remote": repo.remote,
        "git_branch": "main",
        "classification": "standard",
        "org_readable": True,
    }
    # An operator's branch entry set not to take the trunk's readers keeps its own.
    closed = f"code-docs-{tag}-26-7"
    kept = {**entry, "namespace": closed, "git_branch": "26.7", "inherits_trunk_access": False}
    del kept["org_readable"]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry, kept]))
    # Joined by approval, as the page adds a branch beside an org-readable entry.
    await register_rows(
        stores,
        [
            _directory_row(org, repo.trunk, "standard", "approval"),
            _directory_row(org, closed, "standard", "approval"),
        ],
    )
    branch = f"code-docs-{tag}-26-8"
    await _register(
        stores,
        repo,
        branch,
        "26.8",
        classification="standard",
        join="approval",
        inherits=inheritance.YES,
    )
    await _snapshot()
    # A member whose claim names neither: the entry's flag alone admits the trunk.
    member = _person(org, f"home-{tag}", subject="mia")
    assert await _reads(member, org, repo.trunk)
    assert await _reads(member, org, branch)
    assert await _reads(_for_person(org, "mia", repo.trunk), org, branch)
    assert not await _reads(member, org, closed)
    assert await identity_directory.branch_inheritance(org, closed) == (
        identity_directory.BranchInheritance(False, "off", "field")
    )
    inheritance_state._applied = False
    try:
        assert not await _reads(member, org, branch)
    finally:
        inheritance_state._applied = True

    # Restricted, as `code.repo.set_access` leaves the row and the directory: the branch
    # answers as a namespace the org does not hold.
    await _register(
        stores,
        repo,
        branch,
        "26.8",
        classification="restricted",
        join="approval",
        inherits=inheritance.YES,
    )
    await _snapshot()
    await _refused_as_unknown(member, org, branch)


async def test_an_audience_reads_a_branch_on_its_trunk(stores: Any) -> None:
    """kim, who reads a restricted trunk, serves its added branch to pat, who reads the
    trunk by a direct grant, and to no audience that does not read the trunk."""
    repo = await _restricted_repo(stores)
    org, trunk, added = repo.org, repo.trunk, repo.branches["26.3"]
    await grant_rows(stores, [_grant(org, trunk, "pat"), _grant(org, trunk, "kim")])
    kim = _person(org, trunk, subject="kim")
    assert await _reads_for(kim, "user:pat", added)
    assert not await _reads_for(kim, "user:lee", added)
    assert not await _reads_for(kim, "everyone", added)


async def test_an_org_readable_entry_reaches_an_audience_until_its_directory_row_restricts_it(
    stores: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Everyone reads an org-readable entry and the branch added under it. Once the entry's
    directory row is restricted, as `namespace.register` leaves it, its readers serve it
    to no audience but a person with a grant on it."""
    tag = uuid.uuid4().hex[:6]
    org = unique_org("inherit-aud")
    repo = _Repo(org, f"acme/guide-{tag}", f"code-guide-{tag}", {})
    entry = {
        "org": org,
        "namespace": repo.trunk,
        "repo": repo.name,
        "git_remote": repo.remote,
        "git_branch": "main",
        "classification": "standard",
        "org_readable": True,
    }
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))
    await register_rows(stores, [_directory_row(org, repo.trunk, "standard", "approval")])
    branch = f"code-guide-{tag}-26-8"
    await _register(
        stores,
        repo,
        branch,
        "26.8",
        classification="standard",
        join="approval",
        inherits=inheritance.YES,
    )
    await _snapshot()
    member = _person(org, f"home-{tag}", subject="mia")
    assert await _reads_for(member, "everyone", repo.trunk)
    assert await _reads_for(member, "everyone", branch)

    await register_rows(stores, [_directory_row(org, repo.trunk, "restricted", "approval")])
    await grant_rows(stores, [_grant(org, repo.trunk, "pat"), _grant(org, repo.trunk, "kim")])
    await _snapshot()
    pat = _person(org, repo.trunk)
    assert await _reads(pat, org, repo.trunk)
    for audience in ("everyone", f"group:g{tag}", "user:mia"):
        assert not await _reads_for(pat, audience, repo.trunk), audience
    assert await _reads_for(pat, "user:kim", repo.trunk)


async def test_the_admin_of_a_trunk_added_after_a_branch_reads_none_of_it(stores: Any) -> None:
    """A writer adds `main` to a restricted repository registered on another branch and
    is the new trunk's admin. A branch stored to take its trunk's readers before that is
    refused to them as a namespace the org does not hold; one added after it is read."""
    tag = uuid.uuid4().hex[:6]
    org = unique_org("inherit-late")
    repo = _Repo(org, f"acme/late-{tag}", f"code-late-{tag}", {})
    develop, old, new = (f"code-late-{tag}-{n}" for n in ("develop", "1-0", "1-1"))

    async def register(namespace: str, branch: str, inherits: int) -> None:
        await _register(
            stores,
            repo,
            namespace,
            branch,
            classification="restricted",
            join="approval",
            inherits=inherits,
        )

    await register(develop, "develop", inheritance.UNDECIDED)
    await register(old, "1.0", inheritance.YES)
    await asyncio.sleep(1.1)  # the next second: a row's time is in whole seconds
    await register(repo.trunk, "main", inheritance.UNDECIDED)
    await register(new, "1.1", inheritance.YES)
    await _snapshot()
    await grant_rows(stores, [_grant(org, repo.trunk, "wes", role="admin")])
    wes = _person(org, repo.trunk, subject="wes")
    assert await _reads(wes, org, repo.trunk)
    assert await _reads(wes, org, new)
    await _refused_as_unknown(wes, org, old)
    assert await identity_directory.branch_inheritance(org, old) == (
        identity_directory.BranchInheritance(True, "off", "newer_trunk")
    )


async def test_unreadable_directory_refuses(stores: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The org's classification cannot be read and no snapshot is held: a trunk reader is
    refused the branch, marked unverified (a 503 at the transport), never admitted."""
    repo = await _restricted_repo(stores)
    org, trunk, b3 = repo.org, repo.trunk, repo.branches["26.3"]
    await grant_rows(stores, [_grant(org, trunk, "pat")])
    pat = _person(org, trunk)
    assert await _reads(pat, org, b3)

    async def unreadable(org: str, namespace: str | None = None) -> frozenset[str]:
        raise ClassificationUnavailable("the restricted set could not be read")

    nc.reset()
    monkeypatch.setattr(nc, "restricted_set", unreadable)
    refused = await _refusal(pat, org, b3)
    assert getattr(refused, "unverified", False), str(refused)
