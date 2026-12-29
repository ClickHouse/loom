"""A bot's working namespace in its runs for a person (`server.auth.working`): a delegated or
strict run of a bot the namespace's `working_for` names is admitted there at the bot's own
role, never above writer, whatever the person or the audience holds, and the label step
still runs last on that path as on the caller's. A person's own token, another bot, an
attribution run, a restricted namespace, a repository, a shadow, a personal collection and
a namespace with no default label never take the rule, and a check by `claims_reach` never
does. A collection is admitted only through the bot's own live grant there. A delegation
token carries the bot's role on each working namespace in a claim of its own, which only the
rule reads. Pure unit: the label state, the grants and the audience are fakes."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

import server.auth.authz as authz
from server.auth import context, delegation, namespace_labels, reach, scim, sharing, working
from server.auth.bot_flags import BotFlags
from server.auth.context import set_current_auth
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.core import ch, grant_cache
from server.core.errors import BackendUnavailableError
from server.core.grant_cache import GrantMap
from server.operations.base import Role

ORG = "acme"
ADA = "ada@example.com"
W, K, R = "work", "kb", "ref"  # the working namespace, its default label, another namespace
LOCKED, CODE, REPO, COLL = "payroll", "code-api", "repo-web", "col-plans"


class World:
    """What the fakes answer: the label settings, the restricted names, ada's live grants,
    the bot's grants on collections, what the audience reads, and each check asked."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = [
            {"namespace": W, "default_label": [K], "working_for": ["x"]},
            {"namespace": LOCKED, "default_label": [K], "working_for": ["x"]},
            {"namespace": CODE, "default_label": [K], "working_for": ["x"]},
            {"namespace": REPO, "default_label": [K], "working_for": ["x"]},
            {"namespace": COLL, "default_label": [K], "working_for": ["x"]},
            {"namespace": "bare", "default_label": [], "working_for": ["x"]},
        ]
        self.restricted = {LOCKED}
        self.ada_grants: dict[str, Role] = {K: Role.WRITER, R: Role.VIEWER}
        self.bot_grants: dict[str, Role] = {}
        self.audience_reads: set[str] = {K, R}
        self.creator_active = True
        self.labels_unread = False
        self.grants_unread = False
        self.registry_unread = False
        self.registry_reads: list[str] = []
        self.steps: list[str] = []
        self.statements: list[str] = []


class _NoClickHouse:
    """A ClickHouse client that refuses every statement, noting each one sent: the rule
    and the gate read the label settings from the org's cached value alone."""

    def __init__(self, world: World) -> None:
        self.world = world

    def __getattr__(self, name: str) -> Any:
        async def refused(sql: str = "", *_a: Any, **_k: Any) -> Any:
            self.world.statements.append(sql)
            raise AssertionError(f"a statement was sent: {sql}")

        return refused


class _Directory:
    """CODE a configured repository, REPO a registered one."""

    def __init__(self, world: World) -> None:
        self.world = world

    def code_entry(self, org: str, namespace: str) -> object | None:
        return object() if namespace == CODE else None

    async def is_repository(
        self, org: str, namespace: str, *, self_service_off_too: bool = False
    ) -> bool:
        if namespace == CODE:
            return True
        if self.world.registry_unread:
            raise ClassificationUnavailable("the repository registry could not be read")
        self.world.registry_reads.append(namespace)
        return namespace == REPO and self_service_off_too

    async def trunk_of(self, org: str, namespace: str) -> str:
        return ""

    async def fanout_namespaces(
        self, org: str, namespaces: list[str], kinds: str | None = None
    ) -> list[str]:
        return list(namespaces)

    def inheriting_branches(self, org: str, trunk: str) -> tuple[str, ...]:
        return ()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()

    async def load(org: str) -> namespace_labels._OrgState:
        if w.labels_unread:
            raise namespace_labels.LabelStateUnavailable()
        return namespace_labels._state_of(w.rows)

    async def restricted(org: str, namespace: str) -> bool:
        return namespace in w.restricted

    async def no(*_a: Any, **_k: Any) -> bool:
        return False

    async def creator_grant(org: str, namespace: str, subject: str) -> Role | None:
        return w.ada_grants.get(namespace) if subject == ADA else None

    async def grant_map(org: str, subject: str) -> GrantMap:
        held = w.ada_grants if subject == ADA else {}
        return GrantMap(ranks={ns: int(role) // 10 for ns, role in held.items()})

    async def granted_role(org: str, subject: str, namespace: str) -> Role | None:
        if w.grants_unread:
            raise BackendUnavailableError("the collection tree could not be read")
        return w.bot_grants.get(namespace) if subject == "sa:x" else None

    async def audience_reads(org: str, audience: reach.Audience) -> frozenset[str]:
        return frozenset(w.audience_reads)

    async def creator_active(org: str, creator: str) -> bool:
        return w.creator_active

    found = _Directory(w)
    no_clickhouse = _NoClickHouse(w)
    grant_cache.clear()
    set_current_auth(None)
    monkeypatch.setattr(type(authz.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(ch, "get_client", lambda: no_clickhouse)
    monkeypatch.setattr(authz, "may_be_restricted", restricted)
    monkeypatch.setattr(authz, "is_org_readable_code_namespace", no)
    monkeypatch.setattr(authz, "_is_code_namespace", lambda org, ns: ns == CODE)
    monkeypatch.setattr(authz, "grant_role_for", creator_grant)
    monkeypatch.setattr(authz, "directory", lambda: found)
    monkeypatch.setattr(working, "directory", lambda: found)
    monkeypatch.setattr(context, "directory", lambda: found)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(sharing, "granted_role", granted_role)
    monkeypatch.setattr(reach, "_namespaces", audience_reads)
    monkeypatch.setattr(delegation, "creator_account_active", creator_active)
    monkeypatch.setattr(scim, "refuses_auth", no)
    yield w
    set_current_auth(None)
    grant_cache.clear()


def _delegated(
    bot: str = "x",
    *,
    consented: dict[str, str] | None = None,
    working: dict[str, str] | None = None,
) -> AuthInfo:
    """Ada's delegation token for bot `bot`: the `consented` namespaces and the exchange's
    `working` entries, at the bot's roles."""
    ns_roles = consented or {K: "viewer", R: "viewer"}
    return AuthInfo(
        subject=ADA,
        org=ORG,
        namespaces=tuple(ns_roles),
        roles=(),
        is_service_account=False,
        ns_roles=tuple(ns_roles.items()),
        creator=ADA,
        reads_as_creator=True,
        ceiling_bound=True,
        act=f"sa:{bot}",
        delegation_id="c" * 32,
        working_roles=tuple(({W: "writer"} if working is None else working).items()),
    )


def _strict(**roles: str) -> AuthInfo:
    """Bot x's own token acting strictly for ada (`gateway.effective_auth`)."""
    ns_roles = roles or {W: "writer", K: "viewer"}
    return AuthInfo(
        subject=ADA,
        org=ORG,
        namespaces=tuple(ns_roles),
        roles=(),
        is_service_account=True,
        ns_roles=tuple(ns_roles.items()),
        impersonated_by="sa:x",
        creator=ADA,
        ceiling_bound=True,
        bot_flags=BotFlags(acting_for="strict"),
    )


def _run(auth: AuthInfo, audience: reach.Audience = reach.SELF) -> reach.Reach:
    """The reach the transports bind for `auth`'s request."""
    return dataclasses.replace(reach.for_token(auth, ORG), audience=audience)


GROUP = reach.Audience("group", name="g", sent="group:g")


# -- the role -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("claim", "write", "role"),
    [
        ("admin", False, Role.WRITER),
        ("admin", True, Role.WRITER),
        ("writer", True, Role.WRITER),
        ("viewer", False, Role.VIEWER),
    ],
)
async def test_a_delegated_run_takes_the_bots_role_never_above_writer(
    world: World, claim: str, write: bool, role: Role
) -> None:
    auth = _delegated(working={W: claim})
    with reach.bound(_run(auth)):
        assert await working.working_role(auth, ORG, W, write=write) is role


async def test_a_strict_acting_for_run_takes_it_too(world: World) -> None:
    auth = _strict()
    with reach.bound(_run(auth)):
        assert await working.working_role(auth, ORG, W, write=True) is Role.WRITER


def _attribution() -> AuthInfo:
    return AuthInfo(
        subject=ADA,
        org=ORG,
        namespaces=(W,),
        roles=(Role.WRITER,),
        is_service_account=True,
        ns_roles=((W, "writer"),),
        impersonated_by="sa:x",
    )


def _own() -> AuthInfo:
    return AuthInfo(
        subject=ADA,
        org=ORG,
        namespaces=(W,),
        roles=(Role.WRITER,),
        is_service_account=False,
        ns_roles=((W, "writer"),),
    )


@pytest.mark.parametrize(
    ("auth", "namespace"),
    [
        (_own(), W),
        (_attribution(), W),
        (_delegated("y"), W),
        (_delegated(consented={W: "writer", K: "viewer"}, working={}), W),
        (_delegated(working={LOCKED: "writer"}), LOCKED),
        (_delegated(working={CODE: "writer"}), CODE),
        (_delegated(working={REPO: "writer"}), REPO),
        (_delegated(working={f"{W}~derived": "writer"}), f"{W}~derived"),
        (_delegated(working={"col-me-0123": "writer"}), "col-me-0123"),
        (_delegated(working={"bare": "writer"}), "bare"),
        (_delegated(working={R: "writer"}), R),
    ],
    ids=[
        "a person's own token",
        "an attribution run",
        "a bot not named",
        "a consent entry alone",
        "a restricted namespace",
        "a configured repository",
        "a registered repository",
        "a shadow",
        "a personal collection",
        "no default label",
        "no working_for",
    ],
)
async def test_any_other_run_or_namespace_takes_no_role(
    world: World, auth: AuthInfo, namespace: str
) -> None:
    with reach.bound(_run(auth)):
        assert await working.working_role(auth, ORG, namespace, write=False) is None


async def test_outside_a_bound_request_no_run_takes_the_rule(world: World) -> None:
    assert await working.working_role(_delegated(), ORG, W, write=False) is None


async def test_a_check_of_another_principal_takes_none_of_the_runs_rule(world: World) -> None:
    with reach.bound(_run(_delegated())):
        assert await working.working_role(_delegated("y"), ORG, W, write=False) is None


async def test_an_agent_of_the_bot_takes_the_bots_own_grant_on_a_working_collection(
    world: World,
) -> None:
    """The run's acting party is one of the bot's agents: the grant read is the bot's."""
    auth = dataclasses.replace(_strict(**{COLL: "writer", K: "viewer"}), impersonated_by="sa:x:a1")
    world.bot_grants[COLL] = Role.VIEWER
    with reach.bound(_run(auth)):
        assert await working.working_role(auth, ORG, COLL, write=False) is Role.VIEWER


async def test_a_working_collection_takes_the_bots_own_live_grant(world: World) -> None:
    auth = _delegated(working={COLL: "writer"})
    with reach.bound(_run(auth)):
        assert await working.working_role(auth, ORG, COLL, write=False) is None
        world.bot_grants[COLL] = Role.VIEWER  # through a parent, as sharing reads it
        assert await working.working_role(auth, ORG, COLL, write=False) is Role.VIEWER
        world.bot_grants.pop(COLL)  # revoked, once the grant cache refreshes
        assert await working.working_role(auth, ORG, COLL, write=False) is None
        world.grants_unread = True
        with pytest.raises(BackendUnavailableError):
            await working.working_role(auth, ORG, COLL, write=False)


async def test_an_unread_repository_registry_admits_nothing_and_is_noted(world: World) -> None:
    """The rule then admits nothing on a namespace it cannot tell from a repository, and
    the refusal the caller's own check makes there is the server's."""
    world.registry_unread = True
    auth = _delegated()
    with reach.bound(_run(auth)):
        assert await working.working_role(auth, ORG, W, write=False) is None
        with pytest.raises(PermissionError) as refused:
            await authz.check_authorized(auth, Role.VIEWER, ORG, W)
    assert getattr(refused.value, "unverified", False) is True


async def test_an_unread_label_state_refuses_with_a_retry(world: World) -> None:
    world.labels_unread = True
    auth = _delegated()
    with reach.bound(_run(auth)), pytest.raises(namespace_labels.LabelStateUnavailable):
        await working.working_role(auth, ORG, W, write=False)


async def test_the_runs_working_namespaces_are_its_working_claims_names_that_pass(
    world: World,
) -> None:
    """The role on each is the gate's to decide: a collection the bot holds no grant on is
    listed here, and the gate leaves it out of the run's namespaces
    (`test_the_runs_namespaces_list_its_working_namespace`). A consent entry is no
    candidate."""
    auth = _delegated(working={ns: "writer" for ns in (W, LOCKED, REPO, "bare", COLL)})
    with reach.bound(_run(auth)):
        assert await working.working_namespaces(auth, ORG) == [W, COLL]
    assert await working.working_namespaces(auth, ORG) == []
    consented = _delegated(consented={W: "writer", K: "viewer"}, working={})
    with reach.bound(_run(consented)):
        assert await working.working_namespaces(consented, ORG) == []


def _strict_everywhere() -> AuthInfo:
    """Bot x's own flat token claiming `*`, acting strictly for ada."""
    return dataclasses.replace(_strict(), namespaces=("*",), ns_roles=(), roles=(Role.WRITER,))


async def test_a_strict_run_of_a_token_claiming_every_namespace_lists_its_working_namespaces(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its claim names no namespace, so the candidates are every namespace whose settings
    name the bot, from the org's cached settings."""
    auth = _strict_everywhere()
    set_current_auth(auth)
    with reach.bound(_run(auth)):
        assert await working.working_namespaces(auth, ORG) == [COLL, W]
        await authz.check_authorized(auth, Role.WRITER, ORG, W)

    async def delegated(auth: Any, org: str, gate: Any) -> list[str]:
        return []  # the creator's grants the claim names: `*` names none here

    monkeypatch.setattr(context, "_delegated_namespaces", delegated)
    with reach.bound(_run(auth)):
        # The bot holds no grant on the collection, so the gate leaves it out.
        assert await context.resolve_my_namespaces(ORG) == [W]


async def test_a_delegated_check_sends_no_statement_for_the_rule(world: World) -> None:
    """Every check of a delegated run takes the rule first, on any namespace: it reads the
    org's cached label settings alone, so a check of a namespace that is no working
    namespace, of the working namespace and of each candidate `CachedGate` judges sends no
    statement for them (the fixture's client refuses every one), and the working
    namespace's repository registry is read once for the request."""
    auth = _delegated()
    set_current_auth(auth)
    with reach.bound(_run(auth)):
        await authz.check_authorized(auth, Role.VIEWER, ORG, R)
        await authz.check_authorized(auth, Role.WRITER, ORG, W)
        await authz.check_authorized(auth, Role.VIEWER, ORG, W)
        gate = authz.CachedGate(auth, ORG)
        assert [ns for ns in (K, R, W) if await gate.admits(ns, Role.VIEWER)] == [K, R, W]
    assert world.statements == []
    assert world.registry_reads.count(W) == 1
    set_current_auth(auth)  # the next request reads it again
    with reach.bound(_run(auth)):
        await authz.check_authorized(auth, Role.VIEWER, ORG, W)
    assert world.registry_reads.count(W) == 2


async def test_a_consent_entry_alone_admits_the_working_namespace_only_as_any_entry(
    world: World,
) -> None:
    """The working claim is what the rule reads: a namespace that leaves the rule is read
    only where the consent names it and ada holds a grant, never through the working claim
    though she holds one."""
    world.ada_grants[W] = Role.WRITER
    world.rows[0]["working_for"] = []
    grant_cache.clear()
    auth = _delegated()
    with reach.bound(_run(auth)), pytest.raises(PermissionError):
        await authz.check_authorized(auth, Role.VIEWER, ORG, W)
    consented = _delegated(consented={W: "viewer", K: "viewer"})
    with reach.bound(_run(consented)):
        await authz.check_authorized(consented, Role.VIEWER, ORG, W)


# -- the gate's layering ------------------------------------------------------------------


@pytest.mark.parametrize(
    "audience",
    [GROUP, reach.Audience("user", name="pat", sent="user:pat")],
    ids=["a group that reads the label", "a person with no grant on it"],
)
async def test_the_working_namespace_is_admitted_under_an_audience_that_does_not_read_it(
    world: World, audience: reach.Audience
) -> None:
    auth = _delegated()
    with reach.bound(_run(auth, audience)):
        await authz.check_authorized(auth, Role.WRITER, ORG, W)
        assert reach.withheld_namespaces() == frozenset()
        # The run reads R through ada's grant, and the audience reads it too.
        await authz.check_authorized(auth, Role.VIEWER, ORG, R)


async def test_the_rule_never_admits_an_admin_check(world: World) -> None:
    auth = _delegated(working={W: "admin"})
    with reach.bound(_run(auth)), pytest.raises(PermissionError):
        await authz.check_authorized(auth, Role.ADMIN, ORG, W)
    assert world.registry_reads == []  # nor runs its reads for one


async def test_claims_reach_is_decided_without_the_rule(world: World) -> None:
    auth = _delegated()
    with reach.bound(_run(auth)):
        assert await authz.claims_reach(auth, ORG, W) is False
        assert await authz.claims_reach(auth, ORG, K) is True


async def test_a_disabled_person_refuses_before_the_rule_admits(world: World) -> None:
    world.creator_active = False
    auth = _delegated()
    with reach.bound(_run(auth)), pytest.raises(PermissionError, match="not active"):
        await authz.check_authorized(auth, Role.VIEWER, ORG, W)


async def test_the_label_step_runs_once_and_last_on_both_paths(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller, audience, label = (
        authz._check_caller,
        authz._audience_step,
        namespace_labels.filter_reach,
    )

    async def caller_step(auth: Any, role: Role, org: Any, ns: Any, **kw: Any) -> None:
        world.steps.append(f"caller {ns}")
        await caller(auth, role, org, ns, **kw)

    async def audience_step(auth: Any, role: Role, org: Any, ns: Any) -> None:
        world.steps.append(f"audience {ns}")
        await audience(auth, role, org, ns)

    async def label_step(auth: Any, org: Any, ns: Any, role: Role) -> None:
        world.steps.append(f"label {ns}")
        await label(auth, org, ns, role)

    monkeypatch.setattr(authz, "_check_caller", caller_step)
    monkeypatch.setattr(authz, "_audience_step", audience_step)
    monkeypatch.setattr(namespace_labels, "filter_reach", label_step)
    auth = _delegated()
    with reach.bound(_run(auth, GROUP)):
        await authz.check_authorized(auth, Role.VIEWER, ORG, W)
        assert world.steps == [f"label {W}"]
        world.steps.clear()
        await authz.check_authorized(auth, Role.VIEWER, ORG, R)
        assert world.steps == [f"caller {R}", f"audience {R}", f"label {R}"]


async def test_a_label_the_audience_does_not_read_withholds_the_working_namespace(
    world: World,
) -> None:
    world.audience_reads = {R}
    auth = _delegated()
    set_current_auth(auth)
    with reach.bound(_run(auth, GROUP)):
        with pytest.raises(namespace_labels.LabelWithheld):
            await authz.check_authorized(auth, Role.VIEWER, ORG, W)
        assert reach.withheld_namespaces(reason="labelled_namespace") == {W}
        assert await authz.row_reach(ORG, W) is False
        assert not await authz.CachedGate(auth, ORG).admits(W, Role.VIEWER)


async def test_a_person_who_does_not_read_the_label_withholds_it_from_the_run(
    world: World,
) -> None:
    world.ada_grants.pop(K)
    auth = _delegated()
    with reach.bound(_run(auth)):
        with pytest.raises(PermissionError) as missing:
            await authz.check_authorized(auth, Role.VIEWER, ORG, W)
        assert not isinstance(missing.value, reach.AudienceWithheld)
        assert reach.withheld_namespaces() == frozenset()


# -- a bot's own read for an audience -------------------------------------------------------


def _bot_own(subject: str = "sa:x", **roles: str) -> AuthInfo:
    """A bot's own scoped token (`subject`: the bot's, or one of its agents'), at its
    roles on `roles`' namespaces."""
    ns_roles = roles or {W: "writer", K: "viewer", R: "viewer"}
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=tuple(ns_roles),
        roles=(),
        is_service_account=True,
        ns_roles=tuple(ns_roles.items()),
    )


@pytest.mark.parametrize("subject", ["sa:x", "sa:x:a1"], ids=["the bot", "an agent of it"])
async def test_a_bots_own_read_for_an_audience_reads_its_working_namespace_by_its_label(
    world: World, subject: str
) -> None:
    """The group reads `k`, the working namespace's default label, and holds no grant on
    the namespace itself: the bot's own check admits it, and the label step, not the
    audience step, decides."""
    auth = _bot_own(subject)
    with reach.bound(_run(auth, GROUP)):
        await authz.check_authorized(auth, Role.VIEWER, ORG, W)
        await authz.check_authorized(auth, Role.WRITER, ORG, W)
        assert reach.withheld_namespaces() == frozenset()


async def test_a_label_the_audience_does_not_read_withholds_it_from_the_bots_own_read(
    world: World,
) -> None:
    world.audience_reads = {R}
    auth = _bot_own()
    with reach.bound(_run(auth, GROUP)):
        with pytest.raises(namespace_labels.LabelWithheld):
            await authz.check_authorized(auth, Role.VIEWER, ORG, W)
        assert reach.withheld_namespaces(reason="labelled_namespace") == {W}


@pytest.mark.parametrize(
    ("auth", "role"),
    [
        (_bot_own("sa:y"), Role.VIEWER),
        (_own(), Role.VIEWER),
        (_bot_own(**{W: "admin", K: "viewer"}), Role.ADMIN),
    ],
    ids=["a bot not named", "a person's own token", "an admin check"],
)
async def test_any_other_own_read_for_an_audience_is_withheld_the_working_namespace(
    world: World, auth: AuthInfo, role: Role
) -> None:
    with reach.bound(_run(auth, GROUP)):
        with pytest.raises(reach.AudienceWithheld):
            await authz.check_authorized(auth, role, ORG, W)
        assert reach.withheld_namespaces(reason="audience") == {W}


async def test_the_bots_own_check_still_decides_its_working_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flat token of the bot whose claim leaves the working namespace out, and whose
    bot holds no grant there, reads it under no audience as missing, and so under one."""
    from server.auth import service_accounts

    async def no_creator(org: str, subject: str, **_k: Any) -> None:
        return None

    monkeypatch.setattr(service_accounts, "inheriting_creator", no_creator)
    auth = AuthInfo(
        subject="sa:x", org=ORG, namespaces=(K,), roles=(Role.WRITER,), is_service_account=True
    )
    for audience in (reach.SELF, GROUP):
        with reach.bound(_run(auth, audience)):
            with pytest.raises(PermissionError) as missing:
                await authz.check_authorized(auth, Role.VIEWER, ORG, W)
            assert not isinstance(missing.value, reach.AudienceWithheld)
            assert reach.withheld_namespaces() == frozenset()


async def test_the_bots_own_read_for_an_audience_keeps_its_working_collection(
    world: World,
) -> None:
    """The collections the request reads are cut to the audience's apart from the gate
    (`sharing.readable`): the bot's working collection stays for the label step, as the
    gate's audience step leaves it, and another collection the audience does not read is
    noted as withheld."""
    names = {COLL, "col-other"}
    auth = _bot_own()
    with reach.bound(_run(auth, GROUP)):
        assert await sharing._for_audience(auth, ORG, names) == {COLL}
        assert reach.withheld_namespaces() == {"col-other"}
    other = _bot_own("sa:y")
    with reach.bound(_run(other, GROUP)):
        assert await sharing._for_audience(other, ORG, names) == set()
    with reach.bound(_run(auth)):
        assert await sharing._for_audience(auth, ORG, names) == names


async def test_the_runs_namespaces_list_its_working_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def delegated(auth: Any, org: str, gate: Any) -> list[str]:
        return [ns for ns in auth.namespaces if ns in world.ada_grants]

    monkeypatch.setattr(context, "_delegated_namespaces", delegated)
    auth = _delegated(working={W: "writer", COLL: "writer"})
    set_current_auth(auth)
    with reach.bound(_run(auth, GROUP)):
        # The bot holds no grant on the collection, so the gate leaves it out.
        assert await context.resolve_my_namespaces(ORG) == [K, R, W]
        assert reach.withheld_namespaces() == frozenset()
    world.bot_grants[COLL] = Role.VIEWER  # it does now
    with reach.bound(_run(auth, GROUP)):
        assert await context.resolve_my_namespaces(ORG) == [K, R, W, COLL]
    world.rows[0]["working_for"] = []
    grant_cache.clear()
    with reach.bound(_run(auth, GROUP)):
        assert await context.resolve_my_namespaces(ORG) == [K, R, COLL]


async def test_a_call_of_the_run_that_names_no_namespace_lands_in_its_working_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ada approved `k` and `r` at viewer, so her consent holds no namespace the run
    writes: a call of it that names none lands in the bot's working namespace, which the
    MCP identity names as its default and the token reaches, though the transport resolves
    the default before it binds the call's reach. Another bot's run for her lands where
    her consent reads, and reaches no working namespace."""
    from server.identity.app import caller_home
    from server.transport import mcp_identity

    _pick_reads(world, monkeypatch)
    auth = _delegated()
    set_current_auth(auth)
    assert await caller_home.default_and_readable(auth, ORG) == (W, [])
    assert await caller_home.reaches(auth, ORG, W)
    assert (await mcp_identity._caller_defaults(auth) or {})["namespace"] == W
    assert reach.current() is None  # the token's reach is bound for the pick alone
    other = _delegated("y")
    set_current_auth(other)
    assert await caller_home.default_and_readable(other, ORG) == (K, [])
    assert not await caller_home.reaches(other, ORG, W)


async def test_an_unaddressed_search_of_the_run_over_mcp_stays_on_its_working_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP addresses an `all_mine` search that names no namespace among the run's fan-out
    before it binds the call's reach: the fan-out holds the working namespace, so the
    search stays on the default filled in there, and the call's reach, which no audience
    narrows, reads that fan-out again from the memo."""
    from server.auth import fanout
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_call

    async def delegated(auth: Any, org: str, gate: Any) -> list[str]:
        return [ns for ns in auth.namespaces if ns in world.ada_grants]

    _pick_reads(world, monkeypatch)
    monkeypatch.setattr(context, "_delegated_namespaces", delegated)
    monkeypatch.setattr(fanout, "directory", lambda: _Directory(world))
    auth = _delegated()
    arguments: dict[str, Any] = {"query": "rota", "namespace_scope": "all_mine"}
    await mcp_call._bind_caller_identity(OPERATIONS_BY_NAME["search.query"], arguments, auth, None)
    assert arguments["namespace"] == W
    assert reach.current() is None  # the token's reach is bound for the address alone
    # The address step, which logs a failure and keeps the default, resolved the fan-out.
    assert not world.statements
    memo = context.fanout_memo.get() or {}
    assert [f.namespaces for f in memo.values()] == [(K, R, W)]
    with reach.bound(_run(auth)):
        assert (await fanout.resolve_fanout(ORG)).namespaces == (K, R, W)


def _pick_reads(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The default pick's reads: no saved pick, ada's grants ranked, no namespace kinds,
    nothing deleted, and each subject spelled one way."""
    import server.auth.aliases as aliases
    import server.identity.app.caller_defaults as caller_defaults
    import server.identity.app.namespace_kinds as nk
    from server.settings import settings

    async def saved(org: str, subject: str, *, ch: Any = None) -> str:
        return ""

    async def ranked(org: str, subjects: list[str], *, ch: Any = None) -> list[dict[str, str]]:
        return [{"namespace": ns, "role": r.name.lower()} for ns, r in world.ada_grants.items()]

    async def kinds(org: str) -> dict[str, str]:
        return {}

    async def deleted(org: str, *, fail_closed: bool = False) -> frozenset[str]:
        return frozenset()

    async def spellings(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject]

    monkeypatch.setattr(caller_defaults, "saved_default", saved)
    monkeypatch.setattr(caller_defaults, "ranked_grants", ranked)
    monkeypatch.setattr(nk, "kind_map", kinds)
    monkeypatch.setattr(nk, "deleted", deleted)
    monkeypatch.setattr(aliases, "subject_aliases", spellings)
    monkeypatch.setattr(settings, "identity_provider", "trust-network")


async def test_a_listing_shows_the_role_the_rule_admits(world: World) -> None:
    for claim, role in (("writer", Role.WRITER), ("viewer", Role.VIEWER)):
        auth = _delegated(working={W: claim})
        with reach.bound(_run(auth)):
            assert await working.listing_role(auth, ORG, W) is role
            assert await working.listing_role(auth, ORG, R) is None
    # A strict run whose write claim leaves the namespace out reads it only.
    strict = dataclasses.replace(_strict(), write_namespaces=(K,))
    with reach.bound(_run(strict)):
        assert await working.listing_role(strict, ORG, W) is Role.VIEWER


async def test_the_runs_browse_reports_the_rules_role_on_its_working_namespace(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`namespace.browse` lists a public working namespace to the run at the role the gate
    admits it at, though ada holds no grant there."""
    import server.identity.app.namespace as registry
    from server.auth.directory import directory
    from server.identity.api.models import NamespaceBrowseInput
    from server.identity.store import namespace_guides

    listed = {"description": "", "kind": "memory", "owner_email": "", "member_count": 1}
    listed |= {"requires_approval": False, "created_at": datetime(2026, 9, 18)}
    listed |= {"visibility": "public", "join_policy": "open"}

    async def browse(f: Any) -> list[dict[str, Any]]:
        return [{**listed, "namespace": ns} for ns in (R, W)]

    async def none_of(*_a: Any) -> Any:
        return {}

    async def no_names(*_a: Any) -> set[str]:
        return set()

    monkeypatch.setattr(registry, "_my_standing", none_of)
    monkeypatch.setattr(registry, "_clickhouse_browse", browse)
    monkeypatch.setattr(registry, "_restricted_names", no_names)
    monkeypatch.setattr(namespace_labels, "hidden_names", none_of)
    monkeypatch.setattr(namespace_guides, "summaries", none_of)
    monkeypatch.setattr(directory(), "restricted_code_namespaces", lambda org: set())
    auth = _delegated()
    set_current_auth(auth)
    with reach.bound(_run(auth)):
        out = await registry.handle_namespace_browse(NamespaceBrowseInput(org=ORG))
    assert {r.namespace: r.my_role for r in out.rows} == {R: "", W: "writer"}


# -- the exchange -------------------------------------------------------------------------


async def test_the_exchange_entries_are_the_bots_roles_on_its_working_namespaces(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings_of, asked = namespace_labels.settings_of, []

    async def counted(org: str, names: Any) -> Any:
        asked.append(sorted(names))
        return await settings_of(org, names)

    monkeypatch.setattr(namespace_labels, "settings_of", counted)
    roles = {
        W: "admin",
        K: "viewer",
        LOCKED: "writer",
        CODE: "writer",
        REPO: "writer",
        "bare": "writer",
    }
    assert await working.exchange_roles(ORG, "x", roles) == {W: "writer"}
    # One read of the label state for every role.
    assert asked == [sorted(roles)]
    assert await working.exchange_roles(ORG, "x", {W: "viewer"}) == {W: "viewer"}
    assert await working.exchange_roles(ORG, "x", {W: "owner"}) == {}
    assert await working.exchange_roles(ORG, "y", roles) == {}
