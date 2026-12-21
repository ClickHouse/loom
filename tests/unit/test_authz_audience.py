"""The gate under an audience: a namespace the caller reads and the audience does not is
refused in the words of one that does not exist, the cached gate agrees, and an
authority Loom keeps for an owner (`claims_reach`) is decided for the owner alone.
Pure unit: no grant is held, nothing is restricted, and ClickHouse is unreachable."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

import server.auth.authz as authz
from server.auth import reach
from server.auth.jwt import AuthInfo
from server.core.grant_cache import GrantMap
from server.operations.base import Role
from server.settings import settings

ORG = "acme"
READ = "team-notes"
CUT = "shared-notes"
GHOST = "ghost-notes"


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
async def test_a_kept_authority_is_decided_for_its_owner_alone() -> None:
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
