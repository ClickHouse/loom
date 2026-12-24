"""Which namespaces the org-wide view lets a speaker preview reach: never a restricted
namespace hidden from the caller, nor a collection it may not read. And who reads a speaker
saga (`saga_visible`): an org-wide admin decided by its view alone, or an admin of a scope
namespace, or of one where the saga erased a row, whose view reaches every scope namespace;
a view that cannot be told refuses."""

from __future__ import annotations

import json
from contextvars import ContextVar
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth import fail_closed, org_view, sharing
from server.auth.jwt import AuthInfo
from server.auth.org_view import OrgWideView, admits_org_wide
from server.core.principals import COLLECTION_PREFIX
from server.erasure.app import speaker_authz
from server.erasure.app.speaker_authz import SagaScope
from server.operations.base import Role

COLLECTION = f"{COLLECTION_PREFIX}team"
OTHER_COLLECTION = f"{COLLECTION_PREFIX}other"


def _auth(role: Role) -> AuthInfo:
    return AuthInfo(
        subject="alice", org="acme", namespaces=("*",), roles=(role,), is_service_account=False
    )


def test_a_hidden_namespace_is_not_admitted() -> None:
    assert not admits_org_wide("r", OrgWideView(hidden=frozenset({"r"}), readable=frozenset()))


def test_a_collection_is_admitted_only_when_readable() -> None:
    view = OrgWideView(hidden=frozenset(), readable=frozenset({COLLECTION}))
    assert admits_org_wide(COLLECTION, view)
    assert not admits_org_wide(OTHER_COLLECTION, view)


def test_a_platform_admins_view_admits_every_collection() -> None:
    assert admits_org_wide(OTHER_COLLECTION, OrgWideView(hidden=frozenset(), readable=None))


def test_a_plain_namespace_is_admitted() -> None:
    assert admits_org_wide("eng", OrgWideView(hidden=frozenset({"r"}), readable=frozenset()))


async def test_no_view_when_the_restricted_namespaces_cannot_be_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _unknown(org: str) -> list[str]:
        return ["*"]

    async def _never(*a: Any, **k: Any) -> list[str]:
        raise AssertionError("sharing.readable read without a view")

    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _unknown)
    monkeypatch.setattr(sharing, "readable", _never)
    assert await org_view.org_wide_view(_auth(Role.ORG_ADMIN), "acme") is None


async def test_the_view_holds_the_hidden_and_readable_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _hidden(org: str) -> list[str]:
        return ["r"]

    async def _readable(auth: AuthInfo, org: str) -> list[str]:
        return [COLLECTION]

    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(sharing, "readable", _readable)
    view = await org_view.org_wide_view(_auth(Role.ORG_ADMIN), "acme")
    assert view == OrgWideView(hidden=frozenset({"r"}), readable=frozenset({COLLECTION}))
    platform = await org_view.org_wide_view(_auth(Role.PLATFORM_ADMIN), "acme")
    assert platform == OrgWideView(hidden=frozenset({"r"}), readable=None)


async def test_a_read_view_leaves_out_the_repositories_and_an_erasures_view_keeps_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview, a status and a list read; an erasure deletes what the person wrote in a
    repository and reads none of it. An unread registry admits no read by the view."""
    from unittest.mock import AsyncMock

    async def _hidden(org: str) -> list[str]:
        return ["r"]

    async def _readable(auth: AuthInfo, org: str) -> list[str]:
        return []

    repositories = AsyncMock(return_value=["code-closed"])
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", _hidden)
    monkeypatch.setattr(auth_context, "repositories_hidden", repositories)
    monkeypatch.setattr(sharing, "readable", _readable)
    admin = _auth(Role.ORG_ADMIN)
    read = await org_view.org_wide_view(admin, "acme")
    assert read is not None and read.hidden == {"r", "code-closed"}
    erasing = await org_view.org_wide_view(admin, "acme", erasing=True)
    assert erasing is not None and erasing.hidden == {"r"}
    repositories.return_value = ["*"]
    assert await org_view.org_wide_view(admin, "acme") is None
    assert await org_view.org_wide_view(admin, "acme", erasing=True) == erasing
    assert [c.args for c in repositories.await_args_list] == [(admin, "acme")] * 2


# ---- saga_visible: who reads a speaker saga in erasure.status and erasure.list ----


class Grants:
    """The caller's admin namespaces (`row_in_scope`) and the org's view sets, with every
    read counted."""

    def __init__(self, admin_of: set[str], hidden: list[str], readable: list[str]) -> None:
        self.admin_of = admin_of
        self.hidden = hidden
        self.readable = readable
        self.row_reads: list[str] = []
        self.view_reads = 0

    async def row_in_scope(self, org: str, ns: str, role: Role, **_k: Any) -> bool:
        assert role is Role.ADMIN
        self.row_reads.append(ns)
        return ns in self.admin_of

    async def hidden_from(self, org: str) -> list[str]:
        self.view_reads += 1
        return self.hidden

    async def readable_by(self, auth: AuthInfo, org: str) -> list[str]:
        return self.readable


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> Grants:
    g = Grants(set(), [], [])
    monkeypatch.setattr(speaker_authz.authz, "row_in_scope", g.row_in_scope)
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", g.hidden_from)
    monkeypatch.setattr(sharing, "readable", g.readable_by)
    return g


def _scoped_admin(*namespaces: str) -> AuthInfo:
    """A namespace admin's token: its authority is its namespaces."""
    return AuthInfo(
        subject="bob",
        org="acme",
        namespaces=namespaces,
        roles=(Role.ADMIN,),
        is_service_account=False,
        ns_roles=tuple((ns, "admin") for ns in namespaces),
    )


async def test_an_org_admin_is_decided_by_its_view_alone(grants: Grants) -> None:
    """Its org role passes `row_in_scope` on every ordinary namespace, so a fall-through
    would serve a scope that names a hidden restricted namespace beside an ordinary one."""
    grants.hidden = ["r"]
    org_admin = _auth(Role.ORG_ADMIN)
    assert not await speaker_authz.saga_visible(org_admin, "acme", ["eng", "r"])
    assert await speaker_authz.saga_visible(org_admin, "acme", ["eng", "ops"])
    assert grants.row_reads == []


async def test_an_org_admin_is_refused_a_collection_it_may_not_read(grants: Grants) -> None:
    grants.readable = [COLLECTION]
    org_admin = _auth(Role.ORG_ADMIN)
    assert not await speaker_authz.saga_visible(org_admin, "acme", ["eng", OTHER_COLLECTION])
    assert await speaker_authz.saga_visible(org_admin, "acme", ["eng", COLLECTION])


async def test_a_platform_admin_reads_every_collection_but_no_hidden_namespace(
    grants: Grants,
) -> None:
    grants.hidden = ["r"]
    platform = _auth(Role.PLATFORM_ADMIN)
    assert await speaker_authz.saga_visible(platform, "acme", [OTHER_COLLECTION])
    assert not await speaker_authz.saga_visible(platform, "acme", ["r"])


async def test_a_caller_who_administers_no_scope_namespace_reads_no_view(grants: Grants) -> None:
    grants.admin_of = {"ops"}
    assert not await speaker_authz.saga_visible(_scoped_admin("ops"), "acme", ["eng", "web"])
    assert grants.row_reads == ["eng", "web"]
    assert grants.view_reads == 0


async def test_a_namespace_admin_needs_its_view_to_reach_every_scope_namespace(
    grants: Grants,
) -> None:
    """The view sets are the caller's whatever its role: an admin of eng is refused a
    scope that also names a namespace hidden from it, or a collection it may not read."""
    grants.admin_of = {"eng"}
    grants.hidden = ["r"]
    grants.readable = [COLLECTION]
    admin = _scoped_admin("eng")
    assert await speaker_authz.saga_visible(admin, "acme", ["eng", "ops"])
    assert not await speaker_authz.saga_visible(admin, "acme", ["eng", "r"])
    assert not await speaker_authz.saga_visible(admin, "acme", ["eng", OTHER_COLLECTION])
    assert await speaker_authz.saga_visible(admin, "acme", ["eng", COLLECTION])


async def test_a_view_that_cannot_be_told_refuses_every_caller(grants: Grants) -> None:
    grants.admin_of = {"eng"}
    grants.hidden = ["*"]
    assert not await speaker_authz.saga_visible(_auth(Role.ORG_ADMIN), "acme", ["eng"])
    assert not await speaker_authz.saga_visible(_scoped_admin("eng"), "acme", ["eng"])


async def test_a_page_of_scopes_reads_the_view_once_and_each_namespace_once(
    grants: Grants,
) -> None:
    """`erasure.suppressions_list` decides its page's erasures together, by the rule
    `saga_visible` applies to one."""
    grants.admin_of = {"eng"}
    grants.hidden = ["r"]
    scopes = [SagaScope(s) for s in (("eng",), ("eng", "ops"), ("eng", "r"), ("ops", "web"))]
    # A saga of ops that erased a row in eng shows to eng's admin; one of web that reached
    # r does not: the caller administers neither.
    reached = SagaScope(("ops",), reached=("eng",))
    scopes += [reached, SagaScope(("web",), reached=("r",))]
    visible = await speaker_authz.visible_scopes(_scoped_admin("eng"), "acme", scopes)
    assert visible == {SagaScope(("eng",)), SagaScope(("eng", "ops")), reached}
    assert sorted(grants.row_reads) == ["eng", "ops", "r", "web"]
    assert grants.view_reads == 1


async def test_a_sagas_view_is_read_once_its_admin_test_passed(grants: Grants) -> None:
    """`saga_view` answers the view `erasure.status` names the reached namespaces by, read
    once and only for a caller who administers a namespace of the scope or one reached."""
    grants.admin_of = {"eng"}
    grants.hidden = ["r"]
    admin = _scoped_admin("eng")
    assert await speaker_authz.saga_view(admin, "acme", SagaScope(("web",))) is None
    assert grants.view_reads == 0
    view = await speaker_authz.saga_view(admin, "acme", SagaScope(("web",), reached=("eng",)))
    assert view is not None and not admits_org_wide("r", view)
    assert grants.view_reads == 1
    assert await speaker_authz.saga_visible(admin, "acme", ["web"], reached=["eng"])
    assert not await speaker_authz.saga_visible(admin, "acme", ["r"], reached=["eng"])


async def test_a_page_no_scope_of_which_is_administered_reads_no_view(grants: Grants) -> None:
    visible = await speaker_authz.visible_scopes(
        _scoped_admin("ops"), "acme", [SagaScope(("eng",)), SagaScope(("eng",), refused=True)]
    )
    assert visible == set()
    assert grants.view_reads == 0


@pytest.fixture
def cut(grants: Grants, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sharing read fails with no outage: `sharing.readable` notes it and keeps only
    the caller's own collection. Returns the marks each module made, by name."""
    marks: list[str] = []

    async def own_only(auth: AuthInfo, org: str) -> list[str]:
        fail_closed.note_unreadable()
        return []

    from server.erasure.app import speaker_saga

    monkeypatch.setattr(fail_closed, "_unreadable", ContextVar("unreadable", default=False))
    monkeypatch.setattr(sharing, "readable", own_only)
    for module in (speaker_authz, speaker_saga):
        name = module.__name__.rsplit(".", 1)[-1]
        monkeypatch.setattr(
            module, "note_answered_unverified", lambda name=name: marks.append(name)
        )
    return marks


async def test_a_view_a_failed_read_cut_shows_no_saga_and_says_so(
    grants: Grants, cut: list[str]
) -> None:
    """Fails when a view a failed sharing read cut is taken as whole: erasure.status would
    serve the sagas it still reaches and refuse, unmarked, one naming a collection the
    caller may read, and `erasure.list` (which lists a saga exactly where this serves it)
    would drop that one alone. As for a view that cannot be told, no saga is shown, and
    the answer is the server's."""
    grants.admin_of = {"eng"}
    org_admin = _auth(Role.ORG_ADMIN)
    assert not await speaker_authz.saga_visible(org_admin, "acme", ["eng", "ops"])
    assert not await speaker_authz.saga_visible(org_admin, "acme", ["eng", COLLECTION])
    page = await speaker_authz.visible_scopes(_scoped_admin("eng"), "acme", [SagaScope(("eng",))])
    assert page == set() and cut == ["speaker_authz"] * 3


async def test_the_erasures_own_check_marks_a_refusal_a_cut_view_made(
    grants: Grants, cut: list[str]
) -> None:
    """Fails when the speaker erasure's own check refuses a collection a view a failed
    sharing read cut leaves out with no mark: the collection may be one the caller reads.
    Namespaces the cut view reaches are still admitted, unmarked."""
    from server.core.errors import AuthInsufficientError
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app import speaker_saga
    from tests.unit import speaker_world as sw

    def asked(*namespaces: str) -> ErasureRequestInput:
        scope = json.dumps(sw.request(namespaces=list(namespaces)))
        return ErasureRequestInput(
            org="acme",
            scope_type="speaker",
            scope_value=scope,
            requester="alice",
            preview_sha256="0" * 64,
        )

    org_admin = _auth(Role.ORG_ADMIN)
    assert await speaker_saga.authorize(asked("eng", "ops"), org_admin) == "org"
    assert cut == []
    with pytest.raises(AuthInsufficientError, match=f"needs admin on '{COLLECTION}'"):
        await speaker_saga.authorize(asked("eng", COLLECTION), org_admin)
    assert cut == ["speaker_saga"]


async def test_a_refused_scope_is_read_by_an_org_admin_whose_view_reaches_what_it_holds(
    grants: Grants,
) -> None:
    """Fails when a scope the parser refuses is served by role alone: an org admin without
    a restricted namespace's grant would read a saga naming that namespace. One whose
    namespaces cannot be read is checked against no view, so only a view that hides
    nothing serves it; no namespace admin reads a refused scope."""
    grants.admin_of = {"eng"}
    grants.hidden = ["r"]
    grants.readable = [COLLECTION]
    org_admin = _auth(Role.ORG_ADMIN)
    for namespaces, served in (
        (["eng"], True),
        (["eng", COLLECTION], True),
        (["eng", "r"], False),
        (["eng", OTHER_COLLECTION], False),
        ([], False),
    ):
        assert (
            await speaker_authz.saga_visible(org_admin, "acme", namespaces, refused=True) is served
        ), namespaces
        assert not await speaker_authz.saga_visible(
            _scoped_admin("eng"), "acme", namespaces, refused=True
        ), namespaces
    assert grants.row_reads == []


async def test_a_refused_scope_whose_namespaces_cannot_be_read_needs_a_view_hiding_nothing(
    grants: Grants,
) -> None:
    """Fails when a whole view that hides a namespace, or a collection, serves a refused
    scope whose namespaces cannot be read: they may name the hidden one."""
    platform = _auth(Role.PLATFORM_ADMIN)
    org_admin = _auth(Role.ORG_ADMIN)
    assert await speaker_authz.saga_visible(platform, "acme", [], refused=True)
    assert not await speaker_authz.saga_visible(org_admin, "acme", [], refused=True)
    grants.hidden = ["r"]
    assert not await speaker_authz.saga_visible(platform, "acme", [], refused=True)


async def test_a_view_that_cannot_be_told_serves_no_refused_scope(grants: Grants) -> None:
    grants.hidden = ["*"]
    platform = _auth(Role.PLATFORM_ADMIN)
    assert not await speaker_authz.saga_visible(platform, "acme", ["eng"], refused=True)
    assert not await speaker_authz.saga_visible(platform, "acme", [], refused=True)


async def test_a_cut_view_serves_no_refused_scope_and_says_so(
    grants: Grants, cut: list[str]
) -> None:
    """Fails when a cut view serves a refused scope, even one naming only namespaces the cut
    view reaches: a cut view serves no speaker saga, as it serves no parsable one, and the
    answer is marked."""
    org_admin = _auth(Role.ORG_ADMIN)
    page = [
        SagaScope(("eng",), refused=True),
        SagaScope(("eng", COLLECTION), refused=True),
        SagaScope((), refused=True),
        SagaScope(("eng",)),
    ]
    assert await speaker_authz.visible_scopes(org_admin, "acme", page) == set()
    assert cut == ["speaker_authz"]
