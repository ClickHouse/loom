"""An org admin's own token administers access on every namespace of its org but a
personal collection: the grant ops (`Operation.administers_access`) pass the gate on a
restricted namespace, a repository and a shared collection, and so do adoption and a
claim's release (`namespace_classification.may_administer`). Reading still needs a grant:
every other op keeps the restricted gate, and its refusal of an org admin names the way
in, a grant to itself with `grants.create`."""

import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from server.auth import authz, sharing
from server.auth.directory import ClassificationUnavailable
from server.code.domain.index import repos
from server.identity.app import namespace_classification as classification
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.code_fixtures import repo_config
from tests.unit.principals import principal

ORG = "example"
SECRET = "board"  # restricted
REPO = "code-private"
SHARED = "col-team"
PERSONAL = "col-me-alice"
ROLES = sharing.roles  # the `org` fixture mocks it

# The ops an org admin administers access through.
ADMINISTERING = (
    "grants.create",
    "grants.list",
    "grants.resolve",
    "grants.revoke",
    "grants.approve",
    "grants.invite",
    "grants.list_invites",
    "grants.cancel_invite",
)


@pytest.fixture
def org(monkeypatch):
    entry = repo_config(org=ORG, namespace=REPO, repo="example/private", org_readable=False)
    entries = {(ORG, REPO): entry}
    monkeypatch.setattr(repos, "config_entry", lambda org, ns: entries.get((org, ns)))
    monkeypatch.setattr(repos, "configured_repos", lambda: list(entries.values()))
    for snapshot in ("_cache", "_read_began", "_closed", "_code_join"):
        monkeypatch.setattr(classification, snapshot, {})

    async def restricted_set(org: str) -> frozenset[str]:
        # The directory's read, which keeps the snapshot the access audit row reads.
        rows = [{"namespace": SECRET, "restricted": True}]
        return classification._keep(org, rows, time.monotonic(), ())

    monkeypatch.setattr(classification, "restricted_set", restricted_set)
    monkeypatch.setattr(authz, "grant_role_for", AsyncMock(return_value=None))
    monkeypatch.setattr(authz, "_lookup_grant", AsyncMock(return_value=None))
    # No grant on any collection: only the op's flag can admit there.
    monkeypatch.setattr(
        sharing, "roles", AsyncMock(side_effect=lambda a, o, names: dict.fromkeys(names))
    )
    monkeypatch.setattr(sharing, "tree", AsyncMock(return_value=sharing.Tree({SHARED: ""})))


def _org_admin(**fields):
    # A dashboard session's claim names only the person's own namespaces.
    auth = principal(Role.ORG_ADMIN, org=ORG, namespaces=("personal",), service_account=False)
    return replace(auth, **fields)


def _platform_admin():
    # Its principal's own token of the org, as a platform-admin bot of the org gets: has_role
    # ranks platform_admin above org_admin, and org reach reads has_role.
    return principal(Role.PLATFORM_ADMIN, org=ORG, namespaces=("*",), service_account=True)


async def _gate(auth, name, namespace):
    """The transports' gate for op `name` on (ORG, namespace)."""
    op = OPERATIONS_BY_NAME[name]
    await authz.check_authorized(auth, op.required_role, ORG, namespace, **authz.gate_flags(op))


def test_the_grant_ops_and_no_other_op_administer_access():
    flagged = {op.name for op in OPERATIONS_BY_NAME.values() if op.administers_access}
    assert flagged == set(ADMINISTERING)


@pytest.mark.parametrize("namespace", [SECRET, REPO, SHARED])
@pytest.mark.parametrize("name", ADMINISTERING)
async def test_an_org_admin_administers_access_on_every_namespace_of_its_org(org, name, namespace):
    await _gate(_org_admin(), name, namespace)
    # Loom's own sign-in sessions (the dashboard, `loom login`) too.
    await _gate(_org_admin(session_id="family-1", first_party=True), name, namespace)


@pytest.mark.parametrize("namespace", [SECRET, REPO, SHARED])
@pytest.mark.parametrize("name", ["memory.get", "memory.set", "namespace.delete"])
async def test_reading_writing_and_other_admin_ops_still_need_a_grant(org, name, namespace):
    with pytest.raises(PermissionError):
        await _gate(_org_admin(), name, namespace)


@pytest.mark.parametrize("name", ADMINISTERING)
async def test_no_one_administers_a_personal_collection_but_its_owner(org, name):
    with pytest.raises(PermissionError):
        await _gate(_org_admin(), name, PERSONAL)


@pytest.mark.parametrize("name", ["grants.create", "grants.revoke", "grants.invite"])
async def test_a_name_no_collection_holds_takes_no_grant(org, name):
    """A `col-` name deleted or never created admits no one but a platform admin
    (`sharing.check`): a grant row there would squat the name for `collection.create`."""
    with pytest.raises(PermissionError):
        await _gate(_org_admin(), name, "col-never-made")


async def test_an_unread_collection_tree_admits_no_grant_op(org, monkeypatch):
    """The flag admits nothing on a tree it cannot read, and the collection gate, reading
    the tree again, refuses the call rather than letting the read's error out."""
    monkeypatch.setattr(sharing, "tree", AsyncMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(sharing, "roles", ROLES)
    with pytest.raises(PermissionError) as refused:
        await _gate(_org_admin(), "grants.create", SHARED)
    assert "cannot access the collection" in str(refused.value)


@pytest.mark.parametrize("name", ["grants.create", "grants.revoke", "grants.invite", "memory.get"])
async def test_a_platform_admin_of_the_org_administers_no_restricted_namespace(org, name):
    """A platform admin's own token of the org holds no org_admin, whatever rank it has: the
    restricted gate decides, refuses it, and tells it no way in."""
    with pytest.raises(PermissionError) as refused:
        await _gate(_platform_admin(), name, SECRET)
    assert authz.ORG_ADMIN_GRANTS_ITSELF not in str(refused.value)


@pytest.mark.parametrize("token_org", ["other", "*"])
@pytest.mark.parametrize("name", ["grants.create", "grants.revoke", "grants.invite"])
async def test_an_org_admin_administers_no_other_org(org, name, token_org):
    for namespace in (SECRET, REPO, SHARED):
        with pytest.raises(PermissionError):
            await _gate(_org_admin(org=token_org), name, namespace)


def _not_own(auth, authority, monkeypatch):
    """`auth` holding org_admin on a token its principal does not use itself."""
    if authority == "third-party session":
        return replace(auth, session_id="family-1")
    monkeypatch.setattr(authz, "_check_creator", AsyncMock())
    return replace(auth, creator="owner@example.com", parents=("parent-token",))


@pytest.mark.parametrize("authority", ["delegated", "third-party session"])
@pytest.mark.parametrize("name", ["grants.create", "grants.revoke", "grants.invite"])
async def test_only_an_org_admins_own_token_administers_access(org, monkeypatch, name, authority):
    auth = _not_own(_org_admin(), authority, monkeypatch)
    for namespace in (SECRET, REPO, SHARED):
        with pytest.raises(PermissionError):
            await _gate(auth, name, namespace)


async def test_an_ns_write_claim_still_bounds_the_grants_it_writes(org):
    auth = _org_admin(write_namespaces=("personal",))
    with pytest.raises(PermissionError):
        await _gate(auth, "grants.create", SECRET)
    await _gate(auth, "grants.list", SECRET)


async def test_an_admitted_grant_op_reads_the_classification_its_audit_row_needs(org):
    """The access audit row of a restricted namespace reads the snapshot the gate filled
    (`is_restricted_cached`): the flag's admission fills it as the restricted gate would."""
    assert not classification.is_restricted_cached(ORG, SECRET)
    await _gate(_org_admin(), "grants.create", SECRET)
    assert classification.is_restricted_cached(ORG, SECRET)


async def test_an_unread_classification_admits_no_grant_op(org, monkeypatch):
    """With no classification the audit row could not tell a restricted namespace: the
    call is refused as the restricted gate refuses an unread one."""
    monkeypatch.setattr(
        classification, "restricted_set", AsyncMock(side_effect=ClassificationUnavailable("down"))
    )
    with pytest.raises(PermissionError) as refused:
        await _gate(_org_admin(), "grants.create", "team")
    assert getattr(refused.value, "unverified", False)


async def test_the_refusal_of_a_restricted_namespace_tells_an_org_admin_the_way_in(org):
    with pytest.raises(PermissionError) as refused:
        await _gate(_org_admin(), "memory.get", SECRET)
    said = str(refused.value)
    assert "grants.create" in said
    assert said.startswith(authz._denied_message(_org_admin(), ORG, SECRET))


@pytest.mark.parametrize(
    "auth",
    [
        principal(Role.WRITER, org=ORG, namespaces=("personal",), service_account=False),
        principal(Role.ADMIN, org=ORG, namespaces=("team",), service_account=False),
        principal(Role.ORG_ADMIN, org=ORG, namespaces=("personal",), session_id="family-1"),
        principal(Role.ORG_ADMIN, org="other", namespaces=("personal",), service_account=False),
    ],
    ids=["writer", "admin of another namespace", "org admin's third-party session", "other org"],
)
async def test_anyone_else_is_refused_a_restricted_namespace_as_a_missing_one(org, auth):
    with pytest.raises(PermissionError) as refused:
        await _gate(auth, "memory.get", SECRET)
    with pytest.raises(PermissionError) as missing:
        await _gate(auth, "memory.get", "no-such-name")
    assert str(refused.value) == str(missing.value).replace("no-such-name", SECRET)
    assert "grants.create" not in str(refused.value)


@pytest.mark.parametrize("namespace", [SECRET, "team"])
async def test_an_org_admin_adopts_and_releases_on_any_namespace_of_its_org(org, namespace):
    row = {"classification": "restricted" if namespace == SECRET else "standard"}
    assert await classification.may_administer(_org_admin(), ORG, namespace, row=row)


async def test_adoption_of_a_restricted_namespace_stays_the_restricted_gates_for_anyone_else(
    org, monkeypatch
):
    allows = AsyncMock(return_value=False)
    monkeypatch.setattr(authz, "restricted_allows", allows)
    row = {"classification": "restricted"}
    for auth in (
        _org_admin(session_id="family-1"),
        _org_admin(org="other"),
        principal(Role.PLATFORM_ADMIN, org="ops", service_account=False),
        _platform_admin(),
    ):
        assert not await classification.may_administer(auth, ORG, SECRET, row=row)
    assert allows.await_count == 4


async def test_an_unread_classification_admits_no_adoption(org, monkeypatch):
    monkeypatch.setattr(
        classification, "restricted_set", AsyncMock(side_effect=ClassificationUnavailable("down"))
    )
    assert not await classification.may_administer(_org_admin(), ORG, SECRET, row=None)
