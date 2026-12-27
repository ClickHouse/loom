"""A platform grant: an org admin's consent that an operator of the deployment reads or
writes one namespace of the org, given to `platform:<subject>` with an expiry at most
30 days out and a reason (docs/architecture/security.md, operators and tenant content).

The gate's cross-org branch admits a wielded platform admin in another org through such a
grant alone, never through the grant of a member who shares its subject, and keeps each
namespace it admitted for the audit row the transport writes. `grants.create` gives one
only from an org admin's own token, in its shape; `grants.invite`, `grants.approve` and
`namespace.join` refuse the subject; the grant store refuses a row out of the shape;
`org.platform_grants` lists the live ones to the org's own admins; and a restore or an
instance import leaves them out. Pure unit: the grant read, the classification and the
grant store are faked."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import ClickHouseError

from server.auth import authz, org_host
from server.auth import directory as directory_module
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.code.app import member_writes
from server.core import grant_cache, request_work
from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.core.grant_cache import GrantMap
from server.core.grant_sql import PLATFORM_GRANT_DAYS, platform_row_refusal
from server.identity.api.models import NamespaceJoinInput
from server.identity.api.models_grants import (
    GrantsApproveInput,
    GrantsCreateInput,
    GrantsInviteInput,
)
from server.identity.api.models_platform_grants import OrgPlatformGrantsInput
from server.identity.app import grants, invites, namespace_membership, platform_grants
from server.identity.store import grants as grants_repo
from server.operations.base import Role, grant_rank
from tests.unit.principals import acting_as

ORG, OPS = "acme", "ops"
NS, RESTRICTED, COLLECTION, REPO = "shop", "payroll", "col-team", "billing-repo"
BRANCH = "shop-dev"  # takes the readers of its trunk, `shop`
OPERATOR = "sa:operator"
PLATFORM_SUBJECT = f"platform:{OPERATOR}"


def _operator(**fields: Any) -> AuthInfo:
    """A platform admin's own token, of the operators' org."""
    return AuthInfo(
        subject=OPERATOR,
        org=OPS,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=True,
        **fields,
    )


def _org_admin(org: str = ORG) -> AuthInfo:
    return AuthInfo(
        subject="ana@example.com",
        org=org,
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )


class _Directory:
    """Classifies `payroll` restricted and `billing-repo` a repository; `unreadable` reads
    as a classification outage."""

    def __init__(self, *, unreadable: bool = False) -> None:
        self.unreadable = unreadable

    async def is_restricted(self, org: str, namespace: str) -> bool:
        if self.unreadable:
            raise ClassificationUnavailable("classification down")
        return namespace == RESTRICTED

    async def is_repository(self, org: str, namespace: str, **_kw: Any) -> bool:
        return namespace == REPO

    def code_entry(self, org: str, namespace: str) -> SimpleNamespace | None:
        if namespace != REPO:
            return None
        return SimpleNamespace(classification="standard", org_readable=False)

    def may_be_closed(self, org: str, namespace: str) -> bool:
        return False

    async def trunk_of(self, org: str, namespace: str) -> str:
        return NS if namespace == BRANCH else ""


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[tuple[str, str], dict[str, str]]]:
    """The grants each (org, subject) holds, as `grant_map` reads them (exact spelling: the
    operator's `platform:` subject and a member's bare one are different keys). Starts
    with a member of acme who shares the operator's subject, writer on every namespace."""
    grants_held: dict[tuple[str, str], dict[str, str]] = {
        (ORG, OPERATOR): {NS: "writer", RESTRICTED: "writer", COLLECTION: "writer"},
    }

    async def grant_map(org: str, subject: str) -> GrantMap:
        roles = grants_held.get((org, subject), {})
        return GrantMap(ranks={ns: grant_rank(r) for ns, r in roles.items()})

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(directory_module, "_directory", _Directory())
    yield grants_held


def _grant_operator(held: dict[tuple[str, str], dict[str, str]], role: str = "viewer") -> None:
    held[(ORG, PLATFORM_SUBJECT)] = {NS: role, RESTRICTED: role, COLLECTION: role, REPO: role}


# ---- the gate's cross-org branch ---------------------------------------------------------


async def test_a_platform_grant_admits_the_operator_at_its_role_writer_at_most(
    held: dict[tuple[str, str], dict[str, str]],
) -> None:
    """Fails when the branch admits above the grant's role, or on a row that names admin
    (one a namespace admin wrote before the prefix was reserved) above writer, or above
    viewer on a repository, where a platform grant makes no member."""
    _grant_operator(held, "viewer")
    assert await authz._platform_grant_admits(_operator(), Role.VIEWER, ORG, NS)
    assert not await authz._platform_grant_admits(_operator(), Role.WRITER, ORG, NS)
    _grant_operator(held, "admin")
    assert await authz._platform_grant_admits(_operator(), Role.WRITER, ORG, NS)
    assert not await authz._platform_grant_admits(_operator(), Role.ADMIN, ORG, NS)
    assert await authz._platform_grant_admits(_operator(), Role.VIEWER, ORG, REPO)
    assert not await authz._platform_grant_admits(_operator(), Role.WRITER, ORG, REPO)


@pytest.mark.parametrize("namespace", [REPO, NS])
async def test_an_admin_platform_row_admits_the_operator_at_no_admin_check(
    held: dict[tuple[str, str], dict[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    namespace: str,
) -> None:
    """A `platform:` row naming admin, on a repository, where platform reach admits no admin
    check, and on a standard namespace with platform reach taken away: fails when the gate's
    grant step, or the grant the cached gate hands it, admits the operator there, or when
    the refusal is not the generic one."""
    _grant_operator(held, "admin")
    if namespace == NS:
        monkeypatch.setattr(authz, "_platform_covers", _covers_nothing)
    request_work.begin()
    with pytest.raises(PermissionError) as refused:
        await authz.check_authorized(_operator(), Role.ADMIN, ORG, namespace)
    assert str(refused.value) == authz._denied_message(_operator(), ORG, namespace)
    assert not await authz.CachedGate(_operator(), ORG).admits(namespace, Role.ADMIN)
    assert request_work.take_platform_access() == []


async def _covers_nothing(*_a: Any) -> bool:
    return False


@pytest.mark.parametrize("role", ["viewer", "admin"])
async def test_a_refused_operator_gets_the_generic_words(
    held: dict[tuple[str, str], dict[str, str]], role: str
) -> None:
    """A viewer or an admin `platform:` row on a repository and a writer check: fails when
    the gate admits the operator's write there, which would pass the ordinary gate rather
    than the member rule, or when the refusal names the grant, which goes no further than
    viewer on a repository, or a join, which refuses every `platform:` subject."""
    _grant_operator(held, role)
    request_work.begin()
    with pytest.raises(PermissionError) as refused:
        await authz.check_authorized(_operator(), Role.WRITER, ORG, REPO)
    assert str(refused.value) == authz._denied_message(_operator(), ORG, REPO)
    assert request_work.take_platform_access() == []


async def test_the_cached_gate_answers_an_admin_platform_row_as_the_gate_does(
    held: dict[tuple[str, str], dict[str, str]],
) -> None:
    """An admin `platform:` row on a standard namespace, where platform reach admits the
    admin check: fails when the cached gate hands the gate the row's role as a known grant,
    which skips platform reach and then refuses what the gate admits."""
    _grant_operator(held, "admin")
    request_work.begin()
    await authz.check_authorized(_operator(), Role.ADMIN, ORG, NS)
    assert await authz.CachedGate(_operator(), ORG).admits(NS, Role.ADMIN)


async def test_the_default_pick_counts_a_platform_grant_alone(
    held: dict[tuple[str, str], dict[str, str]],
) -> None:
    """The gate's answer without the operator's own reach (`admits_without_reach`, the
    default pick and an org-wide read): fails when it leaves out a namespace a platform
    grant opens, or admits one past the grant's role or with no grant."""
    gate = authz.CachedGate(_operator(), ORG)
    assert not await gate.admits_without_reach(NS, Role.VIEWER)
    _grant_operator(held, "viewer")
    gate = authz.CachedGate(_operator(), ORG)
    assert await gate.admits_without_reach(NS, Role.VIEWER)
    assert await gate.admits_without_reach(REPO, Role.VIEWER)
    assert not await gate.admits_without_reach(NS, Role.WRITER)


async def test_a_members_grant_under_the_operators_subject_admits_nothing(
    held: dict[tuple[str, str], dict[str, str]],
) -> None:
    """The member `sa:operator` of acme holds writer everywhere; the operator, who shares the
    subject, holds no platform grant. Fails when the branch reads the bare subject."""
    request_work.begin()
    assert not await authz._platform_grant_admits(_operator(), Role.VIEWER, ORG, NS)
    assert request_work.take_platform_access() == []


@pytest.mark.parametrize(
    ("case", "auth", "namespace"),
    [
        ("own org", _operator(), NS),
        ("restricted namespace", _operator(), RESTRICTED),
        ("collection", _operator(), COLLECTION),
        ("scoped token", _operator(ns_roles=(("*", "admin"),)), NS),
        ("acting for a subject", _operator(impersonated_by="gateway"), NS),
        ("org admin of another org", _org_admin(OPS), NS),
    ],
)
async def test_the_branch_falls_through_for_every_other_case(
    held: dict[tuple[str, str], dict[str, str]], case: str, auth: AuthInfo, namespace: str
) -> None:
    """A platform grant opens a standard namespace or a repository of another org to a
    wielded platform admin, nothing else; the gate then goes on as for any token."""
    _grant_operator(held, "writer")
    held[(OPS, OPERATOR)] = {NS: "writer"}
    org = OPS if case == "own org" else ORG
    request_work.begin()
    assert not await authz._platform_grant_admits(auth, Role.VIEWER, org, namespace), case
    assert request_work.take_platform_access() == []


async def test_an_unreadable_classification_leaves_the_namespace_to_the_restricted_gate(
    held: dict[tuple[str, str], dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _grant_operator(held, "writer")
    monkeypatch.setattr(directory_module, "_directory", _Directory(unreadable=True))
    assert not await authz._platform_grant_admits(_operator(), Role.VIEWER, ORG, NS)


async def test_check_authorized_and_the_cached_gate_keep_each_admitted_pair(
    held: dict[tuple[str, str], dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when either gate admits through a platform grant without keeping the pair, or
    keeps a pair for a namespace the grant did not admit, or the cached gate reads the
    operator's grant map again although it holds it."""
    _grant_operator(held, "writer")
    request_work.begin()
    await authz.check_authorized(_operator(), Role.WRITER, ORG, NS)
    assert request_work.take_platform_access() == [(ORG, NS)]
    gate = authz.CachedGate(_operator(), ORG)
    assert (await gate.grants()).rank(NS) == grant_rank("writer")  # the `platform:` map
    reads: list[tuple[str, str]] = []
    read = grant_cache.grant_map

    async def counted(org: str, subject: str) -> GrantMap:
        reads.append((org, subject))
        return await read(org, subject)

    monkeypatch.setattr(grant_cache, "grant_map", counted)
    assert await gate.admits(NS, Role.VIEWER)
    assert request_work.take_platform_access() == [(ORG, NS)]
    assert reads == []


async def test_a_branch_read_through_its_trunk_keeps_the_branch(
    held: dict[tuple[str, str], dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer platform grant on the trunk, none on the branch, platform reach taken away:
    the branch is read through its trunk. Fails when the audit pair names the trunk instead
    of the namespace the operator read."""
    _grant_operator(held, "viewer")
    monkeypatch.setattr(authz, "_platform_covers", _covers_nothing)
    request_work.begin()
    await authz.check_authorized(_operator(), Role.VIEWER, ORG, BRANCH)
    assert request_work.take_platform_access() == [(ORG, BRANCH)]


async def test_a_check_a_later_step_refuses_keeps_no_pair(
    held: dict[tuple[str, str], dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A platform grant admits the operator, and the label step then hides the namespace:
    fails when the refused check still leaves a `namespace.platform_access` pair."""
    _grant_operator(held, "writer")

    async def hidden(*_a: Any) -> None:
        raise PermissionError("hidden by a default label")

    monkeypatch.setattr(authz.namespace_labels, "filter_reach", hidden)
    request_work.begin()
    with pytest.raises(PermissionError):
        await authz.check_authorized(_operator(), Role.VIEWER, ORG, NS)
    assert not await authz.CachedGate(_operator(), ORG).admits(NS, Role.VIEWER)
    assert request_work.take_platform_access() == []


async def test_an_operators_platform_grant_on_a_repository_is_no_membership(
    held: dict[tuple[str, str], dict[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer platform grant on a repository reads it: fails when the operator counts as a
    member, whose write of a team rule the member rule admits."""
    _grant_operator(held, "viewer")

    async def lookup(_org: str, _ns: str, subject: str) -> Role | None:
        return Role.VIEWER if subject == PLATFORM_SUBJECT else None

    monkeypatch.setattr(authz, "_is_code_namespace", lambda *_a: True)
    monkeypatch.setattr(authz, "_lookup_grant", lookup)
    assert not await member_writes.is_member(_operator(), ORG, NS)


# ---- grants.create -----------------------------------------------------------------------


def _create(**fields: Any) -> GrantsCreateInput:
    body: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "subject": PLATFORM_SUBJECT,
        "role": "viewer",
        "expires_at": datetime.now(UTC) + timedelta(days=7),
        "reason": "support ticket 42",
    }
    return GrantsCreateInput(**{**body, **fields})


async def _check(**fields: Any) -> None:
    """`grants._check_platform` as `grants.create` asks it."""
    sent = _create(**fields)
    await grants._check_platform(sent, grants._expiry(sent.expires_at))


@pytest.fixture
def classified(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(directory_module, "_directory", _Directory())


async def test_an_org_admin_gives_a_platform_grant_in_its_shape(classified: None) -> None:
    request_work.begin()
    with acting_as(_org_admin()), request_work.handler_checks_noted():
        await _check()
        await _check(role="writer", expires_at=datetime.now(UTC) + timedelta(days=29))
    # A repeat of the key is served its answer only while the caller is an org admin there.
    assert request_work.handler_checks() == {(ORG, NS): ("ORG_ADMIN", int(Role.ORG_ADMIN))}


@pytest.mark.parametrize(
    ("caller", "why"),
    [
        (_org_admin(OPS), "an org admin of another org"),
        (_operator(), "the operator itself"),
        (
            AuthInfo(
                subject="ana@example.com",
                org=ORG,
                namespaces=("*",),
                roles=(Role.ADMIN,),
                is_service_account=False,
            ),
            "a namespace admin",
        ),
        (
            AuthInfo(
                subject="ana@example.com",
                org=ORG,
                namespaces=("*",),
                roles=(Role.ORG_ADMIN,),
                is_service_account=False,
                creator="ana@example.com",
            ),
            "an org admin's delegated token",
        ),
    ],
)
async def test_only_an_org_admins_own_token_gives_one(
    classified: None, caller: AuthInfo, why: str
) -> None:
    with acting_as(caller), pytest.raises(AuthInsufficientError, match="only an org admin"):
        await _check()


async def test_a_platform_admins_token_of_the_org_gives_none_on_its_host(
    classified: None,
) -> None:
    """On the org's host a platform admin's token of the org counts as its org admin
    (`wielded_roles`): fails when the operator consents to its own access there."""
    caller = AuthInfo(
        subject=OPERATOR,
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=True,
    )
    bound = org_host.bind(ORG)
    try:
        assert Role.ORG_ADMIN in caller.wielded_roles
        with acting_as(caller), pytest.raises(AuthInsufficientError, match="only an org admin"):
            await _check()
    finally:
        org_host.unbind(bound)


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        ({"role": "admin"}, "viewer or writer"),
        ({"expires_at": None}, "at most 30 days out"),
        (
            {"expires_at": datetime.now(UTC) + timedelta(days=PLATFORM_GRANT_DAYS, hours=1)},
            "at most 30 days out",
        ),
        ({"reason": "  "}, "needs a reason"),
        ({"namespace": RESTRICTED}, "never opens a restricted namespace"),
    ],
)
async def test_a_platform_grant_out_of_its_shape_is_refused(
    classified: None, fields: dict[str, Any], refusal: str
) -> None:
    with acting_as(_org_admin()), pytest.raises(ValidationError, match=refusal):
        await _check(**fields)


@pytest.mark.parametrize(
    ("namespace", "subject", "refusal"),
    [
        (COLLECTION, PLATFORM_SUBJECT, "never a collection"),
        (NS, "platform:", "no platform grant's subject"),
        (NS, "platform:platform:sa:operator", "no platform grant's subject"),
        (NS, "Platform:sa:operator", "the prefix in lowercase"),
    ],
)
def test_a_platform_grant_names_an_operator_on_no_collection(
    namespace: str, subject: str, refusal: str
) -> None:
    """The grant target's rule, which every grant write passes (`store_grant`)."""
    grants.enforce_principal_target(NS, PLATFORM_SUBJECT)
    with pytest.raises(ValidationError, match=refusal):
        grants.enforce_principal_target(namespace, subject)


async def test_an_unreadable_classification_refuses_the_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(directory_module, "_directory", _Directory(unreadable=True))
    with acting_as(_org_admin()), pytest.raises(BackendUnavailableError):
        await _check()


async def test_grants_create_checks_the_shape_before_it_writes(
    classified: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `grants.create` writes a platform grant a namespace admin sent."""

    async def create_grant(*_a: Any, **_k: Any) -> None:
        raise AssertionError("a refused platform grant was written")

    monkeypatch.setattr(grants, "create_grant", create_grant)
    admin = AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("*",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    with acting_as(admin), pytest.raises(AuthInsufficientError):
        await grants.handle_grants_create(_create())


# ---- the ops that never write one --------------------------------------------------------


async def test_approve_invite_and_join_refuse_the_operators_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A platform grant is given with grants.create alone: it is never a request to approve,
    an invitation, or a join of the operator's own in another org."""
    with acting_as(_org_admin()):
        with pytest.raises(ValidationError, match="given only with grants.create"):
            await grants.handle_grants_approve(
                GrantsApproveInput(org=ORG, namespace=NS, subject=PLATFORM_SUBJECT)
            )
        with pytest.raises(ValidationError, match="given only with grants.create"):
            await invites.handle_grants_invite(
                GrantsInviteInput(org=ORG, namespace=NS, to=f" {PLATFORM_SUBJECT}", role="viewer")
            )
    monkeypatch.setattr(namespace_membership, "is_collection", lambda _ns: False)
    with acting_as(_operator()), pytest.raises(ValidationError, match="given only with"):
        await namespace_membership.handle_namespace_join(
            NamespaceJoinInput(org=ORG, namespace=NS, role="viewer")
        )


# ---- what an operator creates in another org ---------------------------------------------


async def test_an_operator_creates_no_collection_repository_or_tracker_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The creator of each administers it, and a platform admin row is no platform grant:
    fails when an operator of another org gets past the refusal, as itself or as the member
    who shares its subject, or is refused in the grant store's words, after a write. A
    repository add is refused before it reads the remote or looks the entry up, on both
    of its paths."""
    from server.code.api.models_repos import CodeRepoAddInput
    from server.code.app import repo_admin
    from server.identity.api.models_collections import CollectionCreateInput
    from server.identity.app import collections
    from server.settings import settings
    from server.tracker.api.models import TrackerSourceAddInput, TrackerSourceNamespaceSpec
    from server.tracker.app import sources

    def went_on(*_a: Any, **_k: Any) -> None:
        pytest.fail("an operator's create went on")

    monkeypatch.setattr(collections, "_create_named", went_on)
    monkeypatch.setattr(repo_admin, "_branch_claimed", went_on)
    monkeypatch.setattr(repo_admin, "_named_remote", went_on)
    monkeypatch.setattr(repo_admin, "_require_unindexed", went_on)
    monkeypatch.setattr(sources, "_admissible", went_on)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_paths_apply_enabled", True)
    remote = "https://git.example.com/acme/billing.git"
    with acting_as(_operator()):
        creates = [
            collections.handle_collection_create(
                CollectionCreateInput(org=ORG, namespace=COLLECTION)
            ),
            repo_admin.register_local_checkout(
                ORG, REPO, repo="acme/billing", path="/src/billing", branch="main", head="0" * 40
            ),
            repo_admin.handle_code_repo_add(CodeRepoAddInput(org=ORG, repo=remote)),
            repo_admin.handle_code_repo_add(
                CodeRepoAddInput(org=ORG, repo=remote, branch="main", indexer="external")
            ),
            sources.handle_tracker_source_add(
                TrackerSourceAddInput(
                    org=ORG,
                    name="tickets",
                    host="tickets.example.com",
                    database="tickets",
                    user="reader",
                    password="secret",
                    namespaces=[TrackerSourceNamespaceSpec(namespace="qa-shop")],
                )
            ),
        ]
        for create in creates:
            with pytest.raises(AuthInsufficientError, match="creates no namespace"):
                await create


# ---- the grant store's shape -------------------------------------------------------------


def _row(**fields: Any) -> dict[str, Any]:
    granted = datetime(2026, 1, 1)
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "subject": PLATFORM_SUBJECT,
        "role": "viewer",
        "granted_at": granted,
        "granted_by": "ana@example.com",
        "revoked_at": None,
        "expires_at": granted + timedelta(days=PLATFORM_GRANT_DAYS),
        "reason": "support ticket 42",
        "version": 1,
        "field_classes": [],  # as grants.create writes it, so the store reads no live row's
    }
    return {**row, **fields}


@pytest.mark.parametrize(
    ("fields", "refusal"),
    [
        ({"role": "admin"}, "viewer or writer"),
        ({"reason": ""}, "carries a reason"),
        ({"expires_at": None}, "carries an expiry"),
        ({"expires_at": datetime(2026, 1, 31, 0, 0, 1)}, "at most 30 days"),
    ],
)
async def test_the_store_refuses_a_platform_row_out_of_its_shape(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any], refusal: str
) -> None:
    """Fails when a writer other than grants.create could store a platform grant that
    admins, never ends or carries no reason: refused before the journal reads anything."""

    async def journal(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the journal was reached")

    monkeypatch.setattr(grants_repo.governance_journal, "governed_write", journal)
    assert platform_row_refusal(_row(**fields)) is not None
    with pytest.raises(ValidationError, match=refusal):
        await grants_repo.insert_rows([_row(), _row(**fields)])


async def test_the_store_writes_a_revocation_an_erasure_rewrite_and_other_subjects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    written: list[list[dict[str, Any]]] = []

    async def journal(_table: str, rows: list[dict[str, Any]], _write: Any) -> None:
        written.append(rows)

    monkeypatch.setattr(grants_repo.pg, "enabled", lambda: False)
    monkeypatch.setattr(grants_repo.governance_journal, "governed_write", journal)
    revoked = _row(role="admin", reason="", revoked_at=datetime(2026, 1, 2))
    await grants_repo.insert_rows([_row(), revoked, _row(subject="bob", role="admin")])
    await grants_repo.insert_row(_row(reason="", expires_at=None), keep_date=True)
    assert len(written) == 2


# ---- org.platform_grants -----------------------------------------------------------------


async def test_the_org_lists_its_live_platform_grants_to_its_own_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, int]] = []

    async def live(org: str, limit: int) -> list[dict[str, Any]]:
        asked.append((org, limit))
        return [_row(namespace=f"ns-{i}") for i in range(3)]

    monkeypatch.setattr(platform_grants.repo, "live_platform_grants", live)
    with acting_as(_org_admin()):
        out = await platform_grants.handle_org_platform_grants(
            OrgPlatformGrantsInput(org=ORG, limit=2)
        )
    assert asked == [(ORG, 3)]  # one more than asked: whether the list was cut
    assert [(g.namespace, g.subject, g.role) for g in out.grants] == [
        ("ns-0", PLATFORM_SUBJECT, "viewer"),
        ("ns-1", PLATFORM_SUBJECT, "viewer"),
    ]
    assert out.truncated is True


_PLATFORM_ADMIN_OF_THE_ORG = AuthInfo(
    subject=OPERATOR,
    org=ORG,
    namespaces=("*",),
    roles=(Role.PLATFORM_ADMIN,),
    is_service_account=True,
)


@pytest.mark.parametrize(
    "caller",
    [_operator(), _org_admin(OPS), _PLATFORM_ADMIN_OF_THE_ORG],
    ids=["operator", "other", "platform-admin-of-the-org"],
)
async def test_only_an_org_admins_own_token_reads_the_platform_grants(
    monkeypatch: pytest.MonkeyPatch, caller: AuthInfo
) -> None:
    """Fails when a token that gives no platform grant reads them: another org's, and a
    platform admin's token of the org, which on the org's host wields org_admin."""

    async def live(*_a: Any) -> list[dict[str, Any]]:
        raise AssertionError("a token that gives no platform grant read them")

    monkeypatch.setattr(platform_grants.repo, "live_platform_grants", live)
    bound = org_host.bind(ORG)
    try:
        with acting_as(caller), pytest.raises(AuthInsufficientError, match="own org admins"):
            await platform_grants.handle_org_platform_grants(OrgPlatformGrantsInput(org=ORG))
    finally:
        org_host.unbind(bound)


async def test_an_unreadable_grant_table_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def live(*_a: Any) -> list[dict[str, Any]]:
        raise ClickHouseError("down")

    monkeypatch.setattr(platform_grants.repo, "live_platform_grants", live)
    with acting_as(_org_admin()), pytest.raises(BackendUnavailableError):
        await platform_grants.handle_org_platform_grants(OrgPlatformGrantsInput(org=ORG))


async def test_the_listing_reads_live_platform_rows_alone_in_either_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when either statement reads a row of another subject, an ended one or a
    pending request, or leaves out the bound."""
    seen: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            seen.append(sql)
            assert params == {"org": ORG, "limit": 5}
            return []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        seen.append(sql)
        assert args == (ORG, 5)
        return []

    monkeypatch.setattr(grants_repo.pg, "enabled", lambda: False)
    await grants_repo.live_platform_grants(ORG, 5, ch=_CH())  # type: ignore[arg-type]
    monkeypatch.setattr(grants_repo.pg, "enabled", lambda: True)
    monkeypatch.setattr(grants_repo.pg, "fetch_rows", fetch_rows)
    await grants_repo.live_platform_grants(ORG, 5)
    for sql in seen:
        assert "'platform:'" in sql and "status = 'active'" in sql and "revoked_at IS NULL" in sql
        assert "expires_at > now()" in sql and "LIMIT" in sql
