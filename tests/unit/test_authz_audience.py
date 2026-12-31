"""The gate under an audience: a namespace the caller reads and the audience does not is
refused in the words of one that does not exist, the cached gate agrees, a check by
`claims_reach` is decided without the audience, and a repository branch that takes its
trunk's readers is decided for the audience as for the caller, on its trunk, while an
org-readable entry a directory row restricts reaches no audience, and a cut made because
the public-grant switch could not be read is the server's. Pure unit: no grant is held,
the gate's own restricted check passes, and ClickHouse is unreachable."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from typing import Any

import pytest

import server.auth.authz as authz
from server.auth import aliases, reach, sharing
from server.auth.jwt import AuthInfo
from server.code.app import repo_audience
from server.code.domain.audience import Stored
from server.core import public_grants
from server.core.grant_cache import GrantMap
from server.core.principals import PUBLIC
from server.identity.app.directory import IdentityDirectory
from server.observability import sli
from server.operations.base import Role
from server.settings import settings
from tests.unit.code_fixtures import repo_config

ORG = "acme"
READ = "team-notes"
CUT = "shared-notes"
GHOST = "ghost-notes"
# The audience's reach as `reach` computes it, before the fixture below fakes it.
_AUDIENCE_NAMESPACES = reach._namespaces


def _scoped(*namespaces: str) -> AuthInfo:
    return AuthInfo(
        subject="sa:indexer",
        org=ORG,
        namespaces=namespaces,
        roles=(),
        is_service_account=True,
        ns_roles=tuple((ns, "viewer") for ns in namespaces),
    )


@pytest.fixture(autouse=True)
def plane(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No repository, no grant, nothing restricted or closed, auth on; the audience
    `group:g` reads `team-notes` alone; ClickHouse fails a test that reaches it."""
    import server.code.domain.index.repos as repos
    import server.core.ch as ch
    from server.identity.app import namespace_classification

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: None)

    async def _no_grant(org: str, ns: str, subject: str) -> None:
        return None

    async def _not_restricted(org: str, ns: str) -> bool:
        return False

    async def _reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset({READ})

    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(authz, "may_be_restricted", _not_restricted)
    monkeypatch.setitem(namespace_classification._closed, ORG, frozenset())
    monkeypatch.setattr(reach, "_namespaces", _reads)

    def _no_ch() -> None:
        raise AssertionError("the gate under an audience must not read ClickHouse")

    monkeypatch.setattr(ch, "get_client", _no_ch)
    yield


def _group() -> reach.Reach:
    return reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


async def _refusal(auth: AuthInfo, namespace: str) -> PermissionError:
    with pytest.raises(PermissionError) as refused:
        await authz.check_authorized(auth, Role.VIEWER, ORG, namespace)
    return refused.value


@pytest.mark.asyncio
async def test_a_namespace_the_audience_does_not_read_is_refused_as_one_that_is_not_there() -> None:
    auth = _scoped(READ, CUT)
    with reach.bound(_group()):
        await authz.check_authorized(auth, Role.VIEWER, ORG, READ)
        withheld = await _refusal(auth, CUT)
        assert reach.withheld_namespaces() == {CUT}
    missing = await _refusal(auth, GHOST)
    assert isinstance(withheld, reach.AudienceWithheld)
    assert str(withheld) == str(missing).replace(GHOST, CUT)
    assert type(withheld).__mro__[1] is PermissionError, "no reason tells it apart"


@pytest.mark.asyncio
async def test_with_no_audience_or_the_caller_s_own_nothing_is_cut() -> None:
    auth = _scoped(READ, CUT)
    await authz.check_authorized(auth, Role.VIEWER, ORG, CUT)
    with reach.bound(reach.Reach(org=ORG)):
        await authz.check_authorized(auth, Role.VIEWER, ORG, CUT)
        assert not reach.audience_cut()


@pytest.mark.asyncio
async def test_the_audience_never_admits_what_the_caller_cannot_read() -> None:
    auth = _scoped(CUT)
    with reach.bound(_group()):
        refused = await _refusal(auth, READ)
        assert not isinstance(refused, reach.AudienceWithheld)
        assert not reach.withheld_namespaces(), "only what the caller reads is noted"


@pytest.mark.asyncio
async def test_the_cached_gate_agrees_with_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import grant_cache

    async def _map(org: str, subject: str) -> GrantMap:
        return GrantMap(ranks={})

    monkeypatch.setattr(grant_cache, "grant_map", _map)
    auth = _scoped(READ, CUT)
    with reach.bound(_group()):
        gate = authz.CachedGate(auth, ORG)
        assert await gate.admits(READ, Role.VIEWER)
        assert not await gate.admits(CUT, Role.VIEWER)


@pytest.mark.asyncio
async def test_claims_reach_is_decided_without_the_audience() -> None:
    owner = _scoped(READ, CUT)
    with reach.bound(_group()):
        assert await authz.claims_reach(owner, ORG, CUT) is True
        assert await authz.claims_reach(owner, ORG, GHOST) is False
        assert not reach.audience_cut()


@pytest.mark.asyncio
async def test_a_personal_collection_is_withheld_under_any_audience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _admit(*args: object, **kw: object) -> None:
        return None

    monkeypatch.setattr(authz, "_check_caller", _admit)
    personal = "col-me-0123"
    with reach.bound(_group()):
        with pytest.raises(reach.AudienceWithheld):
            await authz.check_authorized(_scoped(READ), Role.VIEWER, ORG, personal)
        assert reach.withheld_namespaces() == {personal}


# ── repository branches that take their trunk's readers ───────────────────

TRUNK, BRANCH = "code-api", "code-api-dev"
OPEN, OPEN_BRANCH = "code-docs", "code-docs-next"
# A branch of TRUNK set restricted: it takes no reader of its trunk.
STRICT = "code-api-secret"


class _Directory(IdentityDirectory):
    """TRUNK and the org-readable entry OPEN, each with a branch that takes its readers,
    and STRICT, a branch of TRUNK that does not. It subclasses the real directory on
    purpose: OPEN is org-readable through the real `org_readable_code_namespaces`, run
    over the `config_entries` and `restricted_set` the `repositories` fixture patches;
    that method reads no instance state."""

    trunks = {BRANCH: TRUNK, OPEN_BRANCH: OPEN}

    async def trunk_of(self, org: str, namespace: str) -> str:
        return self.trunks.get(namespace, "")

    def inheriting_branches(self, org: str, trunks: Iterable[str]) -> dict[str, tuple[str, ...]]:
        taking = {t: tuple(b for b, of in self.trunks.items() if of == t) for t in trunks}
        return {trunk: branches for trunk, branches in taking.items() if branches}

    async def audience_granted(self, org: str, grants: Collection[str]) -> frozenset[str]:
        """TRUNK's audience grants name the group `h`."""
        return frozenset({TRUNK} if "group:h" in grants else ())


@pytest.fixture
def repositories(monkeypatch: pytest.MonkeyPatch) -> dict[str, frozenset[str]]:
    """The caller reads TRUNK, OPEN and STRICT on their own checks, and a branch through
    its trunk (`_check_caller`); the person `pat` holds a direct grant on TRUNK alone.
    `restricted`: the namespaces the directory rows restrict, none at first."""
    from server.code.domain.index import repos
    from server.core import grant_cache
    from server.identity.app import namespace_classification

    rows = {"restricted": frozenset[str]()}

    async def _restricted(org: str) -> frozenset[str]:
        return rows["restricted"]

    monkeypatch.setattr(
        repos, "config_entries", lambda: [repo_config(org=ORG, namespace=OPEN, org_readable=True)]
    )
    monkeypatch.setattr(namespace_classification, "restricted_set", _restricted)
    found = _Directory()
    monkeypatch.setattr(authz, "directory", lambda: found)
    monkeypatch.setattr("server.auth.directory.directory", lambda: found)
    monkeypatch.setattr(reach, "_namespaces", _AUDIENCE_NAMESPACES)

    async def _own_check(auth: Any, role: Role, org: Any, namespace: Any, **kw: Any) -> None:
        if namespace not in {TRUNK, OPEN, STRICT}:
            raise PermissionError(f"no {role.name.lower()} access to {org}/{namespace}")

    async def _no_collections(org: str, principals: Any) -> set[str]:
        return set()

    async def _no_groups(org: str, subject: str) -> list[str]:
        return []

    async def _spellings(org: str, handle: str) -> list[str]:
        return [handle]

    async def _map(org: str, subject: str) -> GrantMap:
        return GrantMap(ranks={TRUNK: 1} if subject == "pat" else {})

    monkeypatch.setattr(authz, "_check_branch_claims", _own_check)
    monkeypatch.setattr(sharing, "audience_collections", _no_collections)
    monkeypatch.setattr(sharing, "groups_of", _no_groups)
    monkeypatch.setattr(aliases, "verified_spellings", _spellings)
    monkeypatch.setattr(grant_cache, "grant_map", _map)
    return rows


async def _admitted(audience: reach.Audience, namespace: str) -> bool:
    """Whether the gate admits the caller on `namespace` under `audience`; a refusal
    other than the audience's fails the test."""
    with reach.bound(reach.Reach(org=ORG, audience=audience)):
        try:
            await authz.check_authorized(_scoped(TRUNK), Role.VIEWER, ORG, namespace)
        except reach.AudienceWithheld:
            return False
    return True


@pytest.mark.parametrize(
    ("audience", "reads"),
    [
        (reach.Audience("user", name="pat", sent="user:pat"), {TRUNK, BRANCH, OPEN, OPEN_BRANCH}),
        (reach.Audience("group", name="g", sent="group:g"), {OPEN, OPEN_BRANCH}),
        (
            reach.Audience("group", name="h", sent="group:h"),
            {TRUNK, BRANCH, OPEN, OPEN_BRANCH},
        ),
        (reach.SELF, {TRUNK, BRANCH, OPEN, OPEN_BRANCH, STRICT}),
    ],
    ids=[
        "a person with a grant on the trunk",
        "a group",
        "a group the trunk's audience grants name",
        "the caller alone",
    ],
)
@pytest.mark.usefixtures("repositories")
async def test_a_branch_is_decided_for_the_audience_on_its_trunk(
    audience: reach.Audience, reads: set[str]
) -> None:
    """A person who reads a trunk by a direct grant reads its inheriting branch, a group
    reads the branch of an org-readable entry, and a branch set restricted is withheld
    under both: the caller's check and the audience's agree on every branch."""
    admitted = {
        ns for ns in (TRUNK, BRANCH, OPEN, OPEN_BRANCH, STRICT) if await _admitted(audience, ns)
    }
    assert admitted == reads
    assert (BRANCH in admitted) == (TRUNK in admitted)
    assert (OPEN_BRANCH in admitted) == (OPEN in admitted)


@pytest.mark.parametrize(
    "audience",
    [
        reach.Audience("user", name="pat", sent="user:pat"),
        reach.Audience("group", name="g", sent="group:g"),
        reach.Audience("everyone", sent="everyone"),
    ],
    ids=["a person with no grant on it", "a group", "everyone"],
)
async def test_an_org_readable_entry_its_directory_row_restricts_is_withheld(
    repositories: dict[str, frozenset[str]], audience: reach.Audience
) -> None:
    """The gate asks the directory row before the entry's flag: once the row restricts
    OPEN, a caller who still reads it serves neither it nor its branch to an audience."""
    repositories["restricted"] = frozenset({OPEN})
    assert not await _admitted(audience, OPEN)
    assert not await _admitted(audience, OPEN_BRANCH)
    assert await _admitted(reach.SELF, OPEN)


@pytest.mark.parametrize(
    "audience",
    [reach.Audience("public", sent="public"), reach.Audience("group", name="g", sent="group:g")],
    ids=["the public", "a group"],
)
@pytest.mark.usefixtures("repositories")
async def test_a_cut_made_on_an_unread_public_grant_switch_is_the_server_s(
    monkeypatch: pytest.MonkeyPatch, audience: reach.Audience
) -> None:
    """Fails when the audience's read of what it reads, a task of its own that the
    request's checks share, keeps the note of an unread public-grant switch to itself: a
    repository cut because its grant to `public` could not be served would be refused as a
    verified refusal, and an outage of the switch's table would leave the SLOs green."""
    from server.code.domain.index import repos
    from server.code.domain.index.repos import EntryIndex

    async def stored_rows(org: str) -> dict[str, Stored]:
        return {TRUNK: Stored((PUBLIC,), "op", 1, "")}

    async def unread(org: str) -> bool:
        raise RuntimeError("ClickHouse client not connected")

    index = EntryIndex(
        entries={(ORG, TRUNK): (repo_config(org=ORG, namespace=TRUNK), None)},
        branches={},
        kept_own={},
        trunks=frozenset(),
    )
    monkeypatch.setattr(repo_audience, "stored_rows", stored_rows)
    monkeypatch.setattr(repos, "entry_index", lambda: index)
    # the fixture's directory: TRUNK keeps its own readers and is not restricted
    monkeypatch.setattr(repo_audience, "directory", authz.directory)
    monkeypatch.setattr(_Directory, "audience_granted", IdentityDirectory.audience_granted)
    monkeypatch.setattr(public_grants, "_enabled", unread)
    monkeypatch.setattr(public_grants, "_unread_logged", set())
    with reach.bound(reach.Reach(org=ORG, audience=audience)):
        # the second check awaits the read the first one started
        refusals = [await _refusal(_scoped(TRUNK), ns) for ns in (TRUNK, BRANCH)]
    for refused in refusals:
        assert isinstance(refused, reach.AudienceWithheld)
        assert getattr(refused, "unverified", False) is True
        assert sli.status_class(False, "", refused) == "server"
