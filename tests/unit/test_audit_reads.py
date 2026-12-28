"""audit.reads: who reads which receipts, the window, the continuation and the page.

The gates, the scope helpers and the page read are faked, so each case pins one decision
of the handler: a named namespace the caller cannot read answers an empty page and one it
only views a 403; a member's org-level view holds the namespaces it administers; an
org-wide admin's view drops the restricted namespaces, repositories, collections and, for
a `*` claim without an org admin's reach, claimed namespaces it only views, and a token
whose write claim keeps its admin check reads the namespaces it administers among its own
and those the claim names, so no view is wider than the namespaces it may name; only a
platform admin's org-level view reads the private store, whose rows show codes and ids.
The real gate's answers those fakes stand for are pinned on their own. Reading receipts
writes no audit row.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError as InputError

from server.auth import authz, context, fail_closed, machines, org_host, sharing
from server.auth import directory as directory_module
from server.auth.context import OrgScopeFilter, collections_where
from server.auth.directory import ClassificationUnavailable
from server.auth.jwt import AuthInfo
from server.core import grant_cache, instances, request_work
from server.core.cursor_envelope import filters_digest
from server.core.cursors import encode_bound_cursor
from server.core.datetimes import as_aware_utc
from server.core.errors import (
    AuthInsufficientError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.insights.api.models_reads import AuditReadsInput, ReceiptRow
from server.insights.app import reads
from server.insights.store import receipts
from server.observability import audit as audit_log
from server.operations.base import Role, grant_rank
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.settings import settings
from server.transport.mcp_op import _INSTEAD, operator_read

ORG = "acme"
NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
MIRROR = "acl-0123456789abcdef01234567"
# The page read itself, which the `world` fixture fakes.
_READ_PAGE = receipts.read_page


def _auth(roles: tuple[Role, ...], namespaces: tuple[str, ...] = ("*",), **k: Any) -> AuthInfo:
    return AuthInfo(
        subject="ada@example.com",
        org=ORG,
        namespaces=namespaces,
        roles=roles,
        is_service_account=False,
        **k,
    )


def _row(i: int, *, store: str = "ordinary", namespace: str = "n1") -> dict[str, Any]:
    return {
        "store": store,
        "ts": datetime(2026, 12, 10, 11, 0, 0) - timedelta(seconds=i),
        "receipt_id": f"{i:08d}-0000-0000-0000-000000000000",
        "request_id": f"q{i}",
        "operation": "knowledge.get",
        "namespace": namespace,
        "kind": "document",
        "item_key": f"doc-{i}",
        "version": 3,
        "content_sha256": "ab" * 32,
        "chunk_idx": -1,
        "source_id": "s1",
        "leg": "indexed",
        "credential_mode": "",
        "op_digest": "",
        "rows": 0,
        "bytes": 0,
        "actor": "sa:desk",
        "bot": "desk",
        "person": "ben@example.com",
        "audience": ["user:ben@example.com"],
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "run_id": "-",
        "token_id": "t1",
        "consumer": "",
    }


class World:
    """The faked gates and store: who reads which namespace, who administers which (None:
    the check could not read what decides it), the org's restricted namespaces and
    repositories, and the rows the page read answers. `asked` and `read` note the
    namespaces the gate was asked about at admin and at viewer."""

    def __init__(self) -> None:
        self.auth: AuthInfo | None = _auth((Role.ADMIN,), ("n1",))
        self.readable: set[str] = {"n1", "n2"}
        self.admin: dict[str, bool | None] = {"n1": True}
        self.member: list[str] = ["n1", "n2"]
        self.restricted: set[str] = {"r1"}
        self.repositories: set[str] = set()
        self.classified = True
        self.asked: list[str] = []
        self.read: list[str] = []
        self.collections: list[str] = []
        self.collection_roles: dict[str, Role | None] = {}
        self.rows: list[dict[str, Any]] = []
        self.pages: list[dict[str, Any]] = []
        self.gated: list[str] = []
        self.fleet = True
        self.now = NOW
        self.spellings: list[str] = []

    async def read_page(
        self, org: str, scope: Any, where: str, params: dict[str, Any], **kw: Any
    ) -> list[dict[str, Any]]:
        self.pages.append({"org": org, "scope": scope, "where": where, "params": params, **kw})
        return self.rows[: kw["limit"]]

    def gate(self, auth: AuthInfo, org: str) -> Any:
        """`authz.CachedGate`: admits at admin where `admin` says so and at viewer where
        `readable` does, and notes a check whose read failed and marks the request the
        server's, as the real gate does."""
        world = self

        class Gate:
            def __init__(self) -> None:
                self.auth = auth

            async def admits(self, namespace: str, role: Role) -> bool:
                if role == Role.VIEWER:
                    world.read.append(namespace)
                    return namespace in world.readable
                assert role == Role.ADMIN
                world.asked.append(namespace)
                verdict = world.admin.get(namespace, False)
                if verdict is None:
                    fail_closed.note_unreadable()
                    fail_closed.note_answered_unverified()
                return bool(verdict)

        return Gate()

    def directory(self) -> Any:
        world = self

        class Directory:
            def restricted_code_namespaces(self, org: str) -> set[str]:
                return set()

            async def restricted_set(self, org: str) -> frozenset[str]:
                if not world.classified:
                    raise ClassificationUnavailable("unread")
                return frozenset(world.restricted)

            async def repositories(self, org: str) -> frozenset[str]:
                return frozenset(world.repositories)

        return Directory()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def row_in_scope(org: str, ns: str, *a: Any, **k: Any) -> bool:
        return ns in w.readable

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return w.admin.get(ns, False) if role == Role.ADMIN else ns in w.readable

    async def gate_row(op: str) -> None:
        w.gated.append(op)

    async def every_namespace_scope(org: str, **k: Any) -> OrgScopeFilter:
        """The view as the real one binds it: the readable collections (no term for a
        platform admin, who reads every one), then the hidden."""
        everywhere = w.auth is None or w.auth.has_role(Role.PLATFORM_ADMIN)
        where, params = collections_where(None if everywhere else w.collections)
        return OrgScopeFilter(
            accessible=True,
            where=where + " AND namespace NOT IN {ns_hidden:Array(String)}",
            params={**params, "ns_hidden": ["r1"]},
            hidden=("r1",),
        )

    async def readable_collections(org: str) -> list[str] | None:
        raise AssertionError("the view has read the readable collections once already")

    async def roles(auth: Any, org: str, namespaces: list[str]) -> dict[str, Role | None]:
        return {ns: w.collection_roles.get(ns) for ns in namespaces}

    async def rollup_member_namespaces(org: str) -> list[str]:
        return list(w.member)

    async def fleet(migration: int) -> bool:
        return w.fleet

    async def spellings(org: str, subject: str, **k: Any) -> list[str]:
        return [subject, *w.spellings]

    async def no_audit_row(*a: Any, **k: Any) -> None:
        raise AssertionError("reading receipts writes no audit row")

    from server.auth import aliases

    monkeypatch.setattr(context, "current_auth", lambda: w.auth)
    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(authz, "CachedGate", w.gate)
    monkeypatch.setattr(reads, "directory", w.directory)
    monkeypatch.setattr(reads, "gate_row", gate_row)
    monkeypatch.setattr(context, "every_namespace_scope", every_namespace_scope)
    monkeypatch.setattr(context, "readable_collections", readable_collections)
    monkeypatch.setattr(sharing, "roles", roles)
    monkeypatch.setattr(context, "rollup_member_namespaces", rollup_member_namespaces)
    monkeypatch.setattr(instances, "fleet_at_cached", fleet)
    monkeypatch.setattr(receipts, "read_page", w.read_page)
    monkeypatch.setattr(reads, "get_client", lambda: object())
    monkeypatch.setattr(reads, "utc_now", lambda: w.now)
    monkeypatch.setattr(aliases, "spellings", spellings)
    for name in ("emit", "emit_strict", "emit_unawaited", "emit_many"):
        monkeypatch.setattr(audit_log, name, no_audit_row)
    return w


async def test_a_named_namespace_the_caller_cannot_read_answers_an_empty_page(world: World) -> None:
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="elsewhere"))
    assert out.rows == [] and out.next is None
    assert world.pages == [] and world.gated == []


async def test_a_named_namespace_the_caller_only_views_is_refused(world: World) -> None:
    with pytest.raises(AuthInsufficientError):
        await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n2"))
    assert world.pages == []


async def test_an_unverified_admin_check_refuses_and_marks_the_request(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[bool] = []
    monkeypatch.setattr(reads, "note_answered_unverified", lambda: noted.append(True))
    world.admin["n2"] = None
    with pytest.raises(AuthInsufficientError):
        await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n2"))
    assert noted == [True]


async def test_a_named_namespace_its_admin_reads_is_bound_to_it_and_gated(world: World) -> None:
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1"))
    (page,) = world.pages
    assert page["scope"].where == " AND namespace = {ns:String}"
    assert page["scope"].params == {"ns": "n1"} and page["scope"].private is False
    assert world.gated == ["audit.reads"] and out.private_read is False


async def test_a_members_org_level_view_holds_only_the_namespaces_it_administers(
    world: World,
) -> None:
    world.admin = {"n1": True, "n3": True}
    world.member = ["n1", "n2", "n3"]
    await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    (page,) = world.pages
    assert page["scope"].where == " AND namespace IN {ns_list:Array(String)}"
    assert page["scope"].params == {"ns_list": ["n1", "n3"]}
    assert page["scope"].private is False


async def test_a_member_who_administers_no_namespace_is_refused(world: World) -> None:
    world.admin = {}
    with pytest.raises(AuthInsufficientError, match="administer no namespace"):
        await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    assert world.pages == []


async def test_an_org_admins_view_drops_the_collections_it_only_views(world: World) -> None:
    """Of the collections the view keeps, as it read them, only those with an admin grant
    in their tree stay."""
    world.auth = _auth((Role.ORG_ADMIN,))
    world.collections = ["col-team", "col-viewed"]
    world.collection_roles = {"col-team": Role.ADMIN, "col-viewed": Role.VIEWER}
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    (page,) = world.pages
    scope = page["scope"]
    assert " AND namespace NOT IN {ns_hidden:Array(String)}" in scope.where
    assert scope.params["col_readable"] == ["col-team", "col-viewed"]
    assert scope.where.endswith(
        " AND (NOT startsWith(namespace, {col_prefix:String})"
        " OR namespace IN {col_admin:Array(String)})"
    )
    assert scope.params["col_admin"] == ["col-team"] and scope.params["col_prefix"] == "col-"
    assert scope.private is False and out.private_read is False


def test_the_org_scope_names_the_collections_its_term_binds() -> None:
    where, params = collections_where(["col-team"])
    assert OrgScopeFilter(True, where, params).collections() == ["col-team"]
    # A filter with no collection term admits every collection: it names none.
    with pytest.raises(ValueError, match="no collection term"):
        OrgScopeFilter(True, "", {}).collections()


async def test_an_org_admins_view_is_never_wider_than_the_namespaces_it_may_name(
    world: World,
) -> None:
    """The org-wide view keeps restricted namespace r2 (a viewer grant and a claim) and two
    repositories; the caller administers r3 and repo-b alone, so r2 and repo-a are left
    out, as naming either is refused. n9, which the claim names, is not asked: the org
    admin's reach admits it at admin whatever grant caps the claim."""
    world.auth = _auth((Role.ORG_ADMIN,), ("*", "n9"))
    world.restricted = {"r1", "r2", "r3"}
    world.repositories = {"repo-a", "repo-b"}
    world.admin = {"r3": True, "repo-b": True}
    await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    (page,) = world.pages
    scope = page["scope"]
    assert " AND namespace NOT IN {ns_unadmin:Array(String)}" in scope.where
    assert scope.params["ns_unadmin"] == ["r2", "repo-a"]
    # r1 the view leaves out already, and an ordinary namespace is the org admin's.
    assert sorted(world.asked) == ["r2", "r3", "repo-a", "repo-b"]
    world.readable |= {"r2", "repo-a"}
    for named in ("r2", "repo-a"):
        with pytest.raises(AuthInsufficientError):
            await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace=named))


async def test_a_star_claim_without_an_org_admins_reach_drops_the_claimed_namespaces_it_views(
    world: World,
) -> None:
    """A session of another application holds no org admin's reach: its `*` claim admits it
    at admin on the org, but its claim of n9 is capped at a viewer grant, so n9 is left out
    and naming it is refused."""
    world.auth = _auth((Role.ORG_ADMIN,), ("*", "n9"), session_id="s-1")
    assert context.reads_every_namespace(world.auth, ORG)
    assert not authz.org_reach(world.auth, ORG)
    world.admin = {}
    await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    (page,) = world.pages
    assert page["scope"].params["ns_unadmin"] == ["n9"]
    assert world.asked == ["n9"]
    world.readable.add("n9")
    with pytest.raises(AuthInsufficientError):
        await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n9"))


async def test_an_admin_tokens_star_claim_reads_the_org_wide_view(world: World) -> None:
    """A token of the org with the admin role and a `*` claim, which holds no grant and no
    org admin's role: the gate admits it at admin on n1 and every other ordinary namespace,
    so its org-level view is the org-wide one, as when it names n1, not a refusal."""
    world.auth = _auth((Role.ADMIN,))
    world.member = []
    world.admin = {}
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    (page,) = world.pages
    scope = page["scope"]
    assert " AND namespace NOT IN {ns_hidden:Array(String)}" in scope.where
    assert "ns_unadmin" not in scope.params and "col_admin" in scope.params
    assert scope.private is False and out.private_read is False


@pytest.mark.parametrize(
    ("auth", "org_wide"),
    [
        (_auth((Role.ADMIN,)), True),
        (_auth((Role.ORG_ADMIN,)), True),
        (_auth((Role.WRITER,)), False),
        (_auth((Role.ADMIN,), ("n1",)), False),
        (_auth((Role.ADMIN,), ns_roles=(("*", "admin"),)), False),
        (_auth((Role.ADMIN,), creator="ben@example.com"), False),
    ],
    ids=["admin", "org_admin", "writer", "named", "scoped", "delegated"],
)
def test_an_admin_role_with_a_flat_star_claim_administers_the_org(
    auth: AuthInfo, org_wide: bool
) -> None:
    assert reads._admin_on_the_org(auth, ORG) is org_wide
    assert reads._admin_on_the_org(auth, "globex") is False


@pytest.mark.parametrize(
    "roles", [(Role.ORG_ADMIN,), (Role.PLATFORM_ADMIN,)], ids=["org_admin", "platform_admin"]
)
async def test_a_write_claim_keeps_an_admins_view_to_the_namespaces_it_administers(
    world: World, roles: tuple[Role, ...]
) -> None:
    """The write claim keeps the token's admin check, whatever its reach, to n1 and r1 and
    the grants. The member list holds n3 and n4, its admin and viewer grants, as the
    resolver lists a `*` claim's grants; the claim adds n1, which it reads, and not
    restricted r1, which its claim does not name. So its view is n1 and n3, with no
    private store."""
    world.auth = _auth(roles, write_namespaces=("n1", "r1"))
    assert context.reads_every_namespace(world.auth, ORG)
    world.member = ["n3", "n4"]
    world.readable = {"n1", "n2", "n3", "n4"}
    world.admin = {"n1": True, "n3": True}
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    (page,) = world.pages
    assert page["scope"].where == " AND namespace IN {ns_list:Array(String)}"
    assert page["scope"].params == {"ns_list": ["n1", "n3"]}
    assert page["scope"].private is False and out.private_read is False


async def test_a_write_claim_of_every_namespace_keeps_the_org_wide_view(world: World) -> None:
    world.auth = _auth((Role.ORG_ADMIN,), write_namespaces=("*",))
    await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    (page,) = world.pages
    assert "col_admin" in page["scope"].params and world.read == []


@pytest.mark.parametrize(
    ("org", "write", "claim"),
    [
        (ORG, (), None),
        (ORG, ("*",), None),
        (ORG, ("n1", "-", "n2"), ["n1", "n2"]),
        ("globex", ("n1",), []),
        ("globex", ("*",), []),
    ],
)
def test_a_write_claim_keeps_the_admin_check_where_can_write_does(
    org: str, write: tuple[str, ...], claim: list[str] | None
) -> None:
    assert reads._write_claim(_auth((Role.ORG_ADMIN,), write_namespaces=write), org) == claim


class _Unclassified:
    """No namespace of the org is restricted or a repository."""

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return False

    async def is_repository(self, org: str, namespace: str, **k: Any) -> bool:
        return False

    def code_entry(self, org: str, namespace: str) -> None:
        return None


@pytest.mark.parametrize(
    ("auth", "admitted"),
    [
        # An org admin's own reach admits it past a claim capped at a viewer grant.
        (_auth((Role.ORG_ADMIN,), ("*", "n9")), {"n1", "n2", "n9"}),
        # A `*` claim alone admits it on the org, but not where the grant caps the claim.
        (_auth((Role.ORG_ADMIN,), ("*", "n9"), session_id="s-1"), {"n1", "n2"}),
        # A write claim keeps a platform or org admin's reach and a `*` claim to its names.
        (_auth((Role.ORG_ADMIN,), write_namespaces=("n1",)), {"n1"}),
        (_auth((Role.PLATFORM_ADMIN,), write_namespaces=("n1",)), {"n1"}),
        (_auth((Role.ORG_ADMIN,), ("n9",), write_namespaces=("*",)), {"n1", "n2", "n9"}),
        # An admin role's `*` claim admits it on the org, n9 included, which it does not name.
        (_auth((Role.ADMIN,)), {"n1", "n2", "n9"}),
        # Its claim of n9 is capped at the viewer grant there.
        (_auth((Role.ADMIN,), ("*", "n9")), {"n1", "n2"}),
    ],
    ids=[
        "org_reach",
        "star_claim",
        "org_admin_write",
        "platform_admin_write",
        "write_star",
        "admin_star",
        "admin_star_capped",
    ],
)
async def test_the_gate_admits_at_admin_as_the_scope_assumes(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, admitted: set[str]
) -> None:
    """The real gate, with n9 granted at viewer: the answers the fakes above stand for."""
    grants = grant_cache.GrantMap(ranks={"n9": grant_rank("viewer")})
    monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(return_value=grants))
    monkeypatch.setattr(directory_module, "_directory", _Unclassified())
    monkeypatch.setattr(
        "server.auth.service_accounts.inheriting_creator", AsyncMock(return_value=None)
    )
    gate = authz.CachedGate(auth, ORG)
    assert {ns for ns in ("n1", "n2", "n9") if await gate.admits(ns, Role.ADMIN)} == admitted


async def test_an_org_admins_view_reads_nothing_when_the_classification_is_unread(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[bool] = []
    monkeypatch.setattr(reads, "note_answered_unverified", lambda: noted.append(True))
    world.auth = _auth((Role.ORG_ADMIN,))
    world.classified = False
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    assert out.rows == [] and world.pages == [] and noted == [True]


async def test_a_member_check_that_could_not_be_read_drops_the_namespace_and_marks_the_request(
    world: World,
) -> None:
    world.admin = {"n1": True, "n2": None}
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    (page,) = world.pages
    assert page["scope"].params == {"ns_list": ["n1"]}
    assert bag.answered_unverified is True


async def test_only_a_platform_admins_org_level_view_reads_the_private_store(
    world: World,
) -> None:
    world.auth = _auth((Role.PLATFORM_ADMIN,))
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    (page,) = world.pages
    assert page["scope"].private is True and out.private_read is True
    # The namespaces `audit.list` shows it, every collection included: no admin term.
    assert "col_admin" not in page["scope"].params and world.asked == []
    world.readable.add("n1")
    world.admin["n1"] = True
    named = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1"))
    assert world.pages[-1]["scope"].private is False and named.private_read is False


@pytest.mark.parametrize(
    ("auth", "host"),
    [(_auth((Role.PLATFORM_ADMIN,), session_id="s-1"), ""), (_auth((Role.PLATFORM_ADMIN,)), ORG)],
    ids=["third_party_session", "org_host"],
)
async def test_a_platform_admin_role_that_counts_lower_reads_no_private_receipt(
    world: World, monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, host: str
) -> None:
    """A session of another application counts its platform admin role as writer, and a
    call on an org host as org admin: its page reads the ordinary table alone."""
    statements: list[str] = []

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any], **k: Any) -> list[Any]:
            statements.append(sql)
            return []

    monkeypatch.setattr(receipts, "read_page", _READ_PAGE)
    monkeypatch.setattr(reads, "get_client", Client)
    world.auth = auth
    bound = org_host.bind(host)
    try:
        assert not auth.has_role(Role.PLATFORM_ADMIN)
        out = await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    finally:
        org_host.unbind(bound)
    assert out.private_read is False
    assert statements and not any(receipts.TABLES["private"] in sql for sql in statements)


async def test_a_closed_fleet_refuses_before_any_read(world: World) -> None:
    world.fleet = False
    with pytest.raises(OverloadedError) as refused:
        await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1"))
    detail = refused.value.to_detail()
    assert detail["retry_after_s"] == 30 and detail["reason"] == "rollout_incomplete"
    assert refused.value.message == machines.ROLLOUT_INCOMPLETE
    assert world.pages == []


async def test_the_window_defaults_to_a_day_and_is_echoed(world: World) -> None:
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1"))
    assert (out.since, out.until) == (NOW - timedelta(hours=24), NOW)
    (page,) = world.pages
    assert (page["since"], page["until"]) == (out.since, out.until)


async def test_a_since_older_than_the_retention_is_clamped_and_echoed(world: World) -> None:
    until = datetime(2026, 12, 1, tzinfo=UTC)
    out = await reads.handle_audit_reads(
        AuditReadsInput(org=ORG, namespace="n1", since=datetime(2020, 1, 1), until=until)
    )
    assert out.since == until - timedelta(days=settings.retention_read_receipts_days)
    assert out.until == until


async def test_a_fractional_bound_reads_the_whole_seconds_it_covers(world: World) -> None:
    out = await reads.handle_audit_reads(
        AuditReadsInput(
            org=ORG,
            namespace="n1",
            since=datetime(2026, 12, 1, 0, 0, 0, 500_000, tzinfo=UTC),
            until=datetime(2026, 12, 2, 0, 0, 0, 1, tzinfo=UTC),
        )
    )
    assert out.since == datetime(2026, 12, 1, 0, 0, 1, tzinfo=UTC)
    assert out.until == datetime(2026, 12, 2, 0, 0, 1, tzinfo=UTC)


async def test_a_bound_with_an_offset_is_read_and_echoed_in_utc(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An `until` at +05:00 is 03:00 UTC on December 1: the first slice starts at the UTC
    month start, the day before is the second, and the answer echoes the window in UTC."""
    bounds: list[tuple[str, str]] = []

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any], **k: Any) -> list[Any]:
            bounds.append((params["lo"].isoformat(), params["hi"].isoformat()))
            return []

    monkeypatch.setattr(receipts, "read_page", _READ_PAGE)
    monkeypatch.setattr(reads, "get_client", Client)
    until = datetime(2026, 12, 1, 8, tzinfo=timezone(timedelta(hours=5)))
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1", until=until))
    assert bounds == [
        ("2026-12-01T00:00:00+00:00", "2026-12-01T03:00:00+00:00"),
        ("2026-11-30T03:00:00+00:00", "2026-12-01T00:00:00+00:00"),
    ]
    assert out.until.isoformat() == "2026-12-01T03:00:00+00:00"
    assert out.since.isoformat() == "2026-11-30T03:00:00+00:00"


async def test_an_empty_window_is_refused_before_any_read(world: World) -> None:
    at = datetime(2026, 12, 1, tzinfo=UTC)
    with pytest.raises(ValidationError) as refused:
        await reads.handle_audit_reads(AuditReadsInput(org=ORG, since=at, until=at))
    assert refused.value.to_detail()["reason"] == "window_invalid"
    assert world.pages == []


@pytest.mark.parametrize(
    "bounds",
    [
        {"until": datetime(1, 1, 1, tzinfo=UTC)},
        {"since": datetime(9999, 12, 31, 23, 59, 59, 500_000, tzinfo=UTC)},
        {"since": datetime(1969, 12, 31, 23, 59, 59, tzinfo=UTC)},
        # Rounded up to the second, it is the first one past the column's end.
        {"until": datetime(2106, 2, 7, 6, 28, 15, 500_000, tzinfo=UTC)},
    ],
    ids=["until_year_1", "since_year_9999", "since_before_1970", "until_rounds_past_2106"],
)
async def test_a_bound_a_datetime_column_does_not_hold_is_refused(
    world: World, bounds: dict[str, datetime]
) -> None:
    asked = AuditReadsInput(
        org=ORG, namespace="n1", since=bounds.get("since"), until=bounds.get("until")
    )
    with pytest.raises(ValidationError) as refused:
        await reads.handle_audit_reads(asked)
    assert refused.value.to_detail()["reason"] == "window_invalid"
    assert world.pages == []


async def test_a_window_at_the_columns_edges_is_read(world: World) -> None:
    """The last second the column holds ends a window, and a default start before the
    epoch starts at it."""
    end = datetime(2106, 2, 7, 6, 28, 15, tzinfo=UTC)
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1", until=end))
    assert (out.since, out.until) == (end - timedelta(hours=24), end)
    early = datetime(1970, 1, 1, 5, tzinfo=UTC)
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1", until=early))
    assert (out.since, out.until) == (datetime(1970, 1, 1, tzinfo=UTC), early)


async def test_the_page_reads_one_more_row_and_next_repeats_the_call(world: World) -> None:
    world.rows = [_row(i) for i in range(3)]
    asked = AuditReadsInput(
        org=ORG,
        namespace="n1",
        bot="desk",
        actor=["sa:desk"],
        limit=2,
        source_id="s1",
        run="r1",
    )
    out = await reads.handle_audit_reads(asked)
    assert world.pages[0]["limit"] == 3 and world.pages[0]["before"] is None
    assert [r.receipt_id for r in out.rows] == [_row(0)["receipt_id"], _row(1)["receipt_id"]]
    assert out.next is not None and out.next.op == "audit.reads"
    arguments = out.next.arguments
    assert arguments["bot"] == "desk" and arguments["actor"] == ["sa:desk"]
    assert arguments["source_id"] == "s1" and arguments["namespace"] == "n1"
    assert arguments["run"] == "r1" and world.pages[0]["params"]["f_run"] == "r1"
    assert arguments["limit"] == 2
    assert arguments["since"] == out.since.isoformat()
    assert arguments["until"] == out.until.isoformat()
    assert arguments["cursor"]

    world.rows = [_row(2)]
    following = await reads.handle_audit_reads(AuditReadsInput(**arguments))
    ts, receipt_id = world.pages[1]["before"]
    assert (ts.replace(tzinfo=None), receipt_id) == (_row(1)["ts"], _row(1)["receipt_id"])
    assert len(following.rows) == 1 and following.next is None


async def test_the_run_id_an_sdk_call_carries_filters_nothing(world: World) -> None:
    """The SDKs send `run_id` on every call, `-` outside a run and the agent's run inside
    one: the call's identity, never a filter of the receipts listed."""
    for carried in ("-", "r1"):
        asked = AuditReadsInput.model_validate({"org": ORG, "namespace": "n1", "run_id": carried})
        await reads.handle_audit_reads(asked)
    assert ["run_id" in page["where"] for page in world.pages] == [False, False]


async def test_a_continuation_of_another_caller_or_other_filters_is_not_issued(
    world: World,
) -> None:
    world.rows = [_row(i) for i in range(3)]
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1", limit=2))
    assert out.next is not None
    arguments = out.next.arguments
    for changed in (
        {"bot": "other"},
        {"person": "ben@example.com"},
        {"run": "r2"},
        {"until": (out.until + timedelta(seconds=1)).isoformat()},
        {"cursor": arguments["cursor"][:-4] + "AAAA"},
    ):
        with pytest.raises(ValidationError, match="not one this op issued"):
            await reads.handle_audit_reads(AuditReadsInput(**{**arguments, **changed}))
    world.auth = AuthInfo(
        subject="cy@example.com",
        org=ORG,
        namespaces=("n1",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    with pytest.raises(ValidationError, match="not one this op issued"):
        await reads.handle_audit_reads(AuditReadsInput(**arguments))


async def test_a_continuation_without_a_run_is_bound_as_a_build_without_the_filter(
    world: World,
) -> None:
    """A call that sends no run digests no run key, so during a rollout a cursor a build
    without the filter issued reads on here, and one issued here reads on there."""
    world.rows = [_row(i) for i in range(3)]
    asked = AuditReadsInput(org=ORG, namespace="n1", bot="desk", limit=2)
    out = await reads.handle_audit_reads(asked)
    assert out.next is not None and "run" not in out.next.arguments
    earlier = asked.model_dump(
        mode="json", include={"actor", "bot", "person", "source_id", "item", "request_id"}
    )
    last = out.rows[-1]
    cursor = encode_bound_cursor(
        ["audit.reads", "ada@example.com", ORG, "n1"]
        + [filters_digest({**earlier, "since": out.since, "until": out.until})],
        as_aware_utc(last.ts),
        f"{last.receipt_id}/{int(NOW.timestamp())}",
    )
    assert out.next.arguments["cursor"] == cursor
    world.rows = [_row(2)]
    await reads.handle_audit_reads(AuditReadsInput(**{**out.next.arguments, "cursor": cursor}))
    assert world.pages[1]["before"][1] == last.receipt_id


async def test_a_continuation_past_its_lifetime_is_refused_as_expired(world: World) -> None:
    world.rows = [_row(i) for i in range(3)]
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1", limit=2))
    assert out.next is not None
    ttl = settings.search_page_ttl_s
    world.now = NOW + timedelta(seconds=ttl)
    await reads.handle_audit_reads(AuditReadsInput(**out.next.arguments))
    world.now = NOW + timedelta(seconds=ttl + 1)
    with pytest.raises(ValidationError) as refused:
        await reads.handle_audit_reads(AuditReadsInput(**out.next.arguments))
    assert refused.value.to_detail()["reason"] == "page_expired"
    assert str(ttl) in refused.value.message


async def test_a_continuation_is_read_only_after_the_scope_admits_the_caller(
    world: World,
) -> None:
    """A caller who lost the namespace's admin is refused before its cursor is read."""
    world.rows = [_row(i) for i in range(3)]
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1", limit=2))
    assert out.next is not None
    world.admin["n1"] = False
    with pytest.raises(AuthInsufficientError):
        await reads.handle_audit_reads(
            AuditReadsInput(**{**out.next.arguments, "cursor": "not-a-cursor"})
        )


async def test_a_private_row_shows_codes_and_ids(world: World) -> None:
    world.auth = _auth((Role.PLATFORM_ADMIN,))
    world.rows = [
        _row(0, store="private", namespace=MIRROR),
        _row(1, store="private", namespace="r1"),
        _row(2),
    ]
    out = await reads.handle_audit_reads(AuditReadsInput(org=ORG))
    mirror, private, ordinary = out.rows
    assert (mirror.store, mirror.namespace) == ("private", "mirror")
    assert (private.store, private.namespace) == ("private", "private")
    for row in (mirror, private):
        assert row.version is None and row.content_sha256 is None
        assert row.bot == "desk" and row.person == "ben@example.com"
    assert (ordinary.store, ordinary.namespace, ordinary.version) == ("ordinary", "n1", 3)


async def test_a_person_filter_matches_every_spelling_lower_cased(world: World) -> None:
    world.spellings = ["Ben.Smith@Example.com"]
    await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1", person="ben"))
    (page,) = world.pages
    assert page["params"]["f_person"] == ["ben", "ben.smith@example.com"]
    assert page["params"]["f_audience"] == ["user:ben", "user:ben.smith@example.com"]
    assert "lowerUTF8(person) IN {f_person:Array(String)}" in page["where"]


async def test_a_person_more_pairs_name_than_the_directory_read_takes_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a person filter past the bound of `aliases.spellings` reads a page, or
    answers anything but 409 `PRECONDITION_FAILED` that says the bound and the filter to
    send instead."""
    from server.auth import aliases

    async def past_the_bound(org: str, subject: str, **k: Any) -> list[str]:
        raise aliases.TooManySpellings

    monkeypatch.setattr(aliases, "spellings", past_the_bound)
    with pytest.raises(PreconditionFailedError) as refused:
        await reads.handle_audit_reads(AuditReadsInput(org=ORG, namespace="n1", person="ben"))
    detail = refused.value.to_detail()
    assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "too_many_spellings")
    assert f"more than {aliases.WHOLE_TIE_ROWS:,} pairs" in detail["message"]
    assert "`actor`" in detail["message"]
    assert world.pages == []


def test_the_limit_defaults_to_fifty_and_is_bounded() -> None:
    assert AuditReadsInput(org=ORG).limit == 50
    assert AuditReadsInput(org=ORG, limit=500).limit == 500
    for limit in (0, 501):
        with pytest.raises(InputError):
            AuditReadsInput(org=ORG, limit=limit)
    with pytest.raises(InputError):
        AuditReadsInput(org=ORG, actor=[f"a{i}" for i in range(21)])


def test_the_op_writes_no_audit_row_and_is_hidden_from_mcp_with_a_built_refusal() -> None:
    op = OPERATIONS_BY_NAME["audit.reads"]
    assert op.audit is False and op.read_only and op.skip_namespace_authz and op.row_scoped
    assert op.returns_content is False
    assert "audit.reads" in _MCP_HIDDEN_OPS
    assert _INSTEAD["audit.reads"] == operator_read(
        "on the dashboard's Audit log → Reads tab", "the CLI's `loom call` with this operation"
    )


def test_the_ledger_row_holds_no_filtered_person() -> None:
    from server.observability.event_args import project_args

    body = AuditReadsInput(
        org=ORG, person="ben@example.com", actor=["ben@example.com"], bot="desk"
    ).model_dump(mode="json", exclude_none=True)
    args = project_args(body, AuditReadsInput)
    assert not any("ben@example.com" in v or v == "desk" for v in args.values()), args


def test_a_receipt_row_takes_every_column_the_page_reads() -> None:
    columns = [c.split(" AS ")[-1].strip() for c in receipts.PAGE_COLUMNS.split(",")]
    assert set(columns) | {"store"} == set(ReceiptRow.model_fields)
