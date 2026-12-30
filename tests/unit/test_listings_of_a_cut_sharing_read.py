"""The listings of what a caller may read and a sharing read that fails without an outage.

`sharing.readable` then keeps only the caller's own collection and notes the failure
(`fail_closed.note_unreadable`). No listing serves that short list as the whole:
`collection.list` and `namespace.list_accessible` answer 503, retryable, and
`namespace.list` lists the namespaces the read does not decide with
`identity: collections_unread` in `degraded`, an answer counted as the server's failure.
A sharing read that answered lists every collection the caller reads with no mark, though
a failure another check noted earlier in the request stays noted."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import context, fail_closed, namespace_labels, sharing
from server.auth.authz import CachedGate
from server.auth.jwt import AuthInfo
from server.core import grant_cache, request_work
from server.core.errors import BackendUnavailableError
from server.identity.api.models import NamespaceListAccessibleInput, NamespaceListInput
from server.identity.api.models_collections import CollectionListInput
from server.identity.app import collections, namespace
from server.identity.app.namespace_membership import handle_namespace_list_accessible
from server.identity.store import namespaces as namespaces_repo
from server.observability import degradations
from server.operations.base import Role

ORG = "acme"
# ann reads `col-q3` through a viewer grant and owns the namespace `team`; `col-hr` is
# shared with nobody.
_TREE = sharing.Tree(parent={"col-hr": "", "col-q3": ""})
_GRANTS = {"ann@acme.io": {"col-q3": 1}}
_REGISTRY = ["col-hr", "col-q3", "team"]


@pytest.fixture
def shares(monkeypatch: pytest.MonkeyPatch) -> dict[str, bool]:
    """The real `sharing.readable` over the tree and grants above, whose grant read fails
    with no outage while `failing` is set; a fail-closed flag of the test's own."""
    state = {"failing": False}

    async def tree(org: str) -> sharing.Tree:
        return _TREE

    async def no_groups(org: str, principal: str) -> list[str]:
        return []

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        if state["failing"]:
            raise RuntimeError("grant map unreadable")
        return grant_cache.GrantMap(ranks=_GRANTS.get(subject, {}))

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(sharing, "tree", tree)
    monkeypatch.setattr(sharing, "groups_of", no_groups)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    return state


def _ann(*namespaces: str, role: Role = Role.VIEWER) -> AuthInfo:
    return AuthInfo(
        subject="ann@acme.io",
        org=ORG,
        namespaces=namespaces,
        roles=(role,),
        is_service_account=False,
    )


async def _as(auth: AuthInfo, call: Any, *, noted_before: bool = False) -> Any:
    """`call()` as `auth` in a request of its own: its answer, whether it counts as the
    server's failure, its `degraded` notes, and whether a failure stays noted after it.
    `noted_before`: another check noted a failure earlier in the request."""
    request_work.begin()
    degradations.begin()
    context.set_current_auth(auth)
    if noted_before:
        fail_closed.note_unreadable()
    try:
        out = await call()
    finally:
        context.set_current_auth(None)
    return out, fail_closed.answered_unverified(), degradations.current(), fail_closed.unreadable()


# ── collection.list ─────────────────────────────────────────────────────


@pytest.fixture
def collection_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page's own reads (labels, take-up, rules, archive and person grouping, opt-outs,
    default answer sets) answer nothing."""

    async def nothing(*_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(namespaces_repo, "labels", nothing)
    for read in (
        "_in_sessions",
        "_page_rules",
        "_page_settings",
        "_page_opt_outs",
        "_page_answer_defaults",
    ):
        monkeypatch.setattr(collections, read, nothing)


def _collection_list() -> Any:
    return collections.handle_collection_list(CollectionListInput(org=ORG))


@pytest.mark.usefixtures("collection_page")
def test_collection_list_answers_503_when_a_failed_sharing_read_cut_it(
    shares: dict[str, bool],
) -> None:
    """Fails when `collection.list` answers 200 with the caller's own collection alone,
    which the dashboard's Library renders as every collection the caller reads."""
    shares["failing"] = True
    with pytest.raises(BackendUnavailableError) as refused:
        asyncio.run(_as(_ann("team"), _collection_list))
    assert refused.value.to_detail()["retryable"] is True


@pytest.mark.usefixtures("collection_page")
def test_collection_list_lists_every_collection_after_a_read_that_answered(
    shares: dict[str, bool],
) -> None:
    out, the_servers, degraded, noted = asyncio.run(
        _as(_ann("team"), _collection_list, noted_before=True)
    )
    assert [(c.namespace, c.role) for c in out.collections] == [("col-q3", "viewer")]
    assert (the_servers, degraded) == (False, [])
    assert noted is True, "a failure noted earlier in the request is forgotten"


# ── namespace.list ──────────────────────────────────────────────────────


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry rows of `_REGISTRY`, filtered as the statement filters them: a
    collection only when the caller reads it. No restricted namespace is hidden."""
    at = datetime(2026, 1, 1, tzinfo=UTC)

    async def hidden(org: str) -> list[str]:
        return []

    async def listed(
        input: NamespaceListInput, readable: list[str] | None, hidden: list[str], after: Any
    ) -> list[dict[str, Any]]:
        return [
            {
                "namespace": ns,
                "owner_email": "ann@acme.io",
                "description": "",
                "tags": [],
                "active": True,
                "conflict_threshold": None,
                "created_at": at,
                "updated_at": at,
            }
            for ns in _REGISTRY
            if readable is None or not sharing.is_collection(ns) or ns in readable
        ]

    monkeypatch.setattr(context, "listing_hidden_from", hidden)
    monkeypatch.setattr(namespace, "_listed_in_clickhouse", listed)


def _namespace_list() -> Any:
    return namespace.handle_namespace_list(NamespaceListInput(org=ORG))


@pytest.mark.usefixtures("registry")
def test_namespace_list_cut_by_a_failed_sharing_read_says_so(shares: dict[str, bool]) -> None:
    """Fails when the list a failed sharing read cut answers as whole: with no
    `degraded` note, or not counted as the server's failure."""
    shares["failing"] = True
    out, the_servers, degraded, _ = asyncio.run(
        _as(_ann("*", role=Role.ORG_ADMIN), _namespace_list)
    )
    assert [r.namespace for r in out.rows] == ["team"]
    assert degraded == ["identity: collections_unread"]
    assert the_servers is True


@pytest.mark.usefixtures("registry")
def test_namespace_list_after_a_read_that_answered_is_whole_and_unmarked(
    shares: dict[str, bool],
) -> None:
    out, the_servers, degraded, noted = asyncio.run(
        _as(_ann("*", role=Role.ORG_ADMIN), _namespace_list, noted_before=True)
    )
    assert [r.namespace for r in out.rows] == ["col-q3", "team"]
    assert (the_servers, degraded) == (False, [])
    assert noted is True, "a failure noted earlier in the request is forgotten"


# ── namespace.list_accessible ───────────────────────────────────────────


@pytest.fixture
def accessible(monkeypatch: pytest.MonkeyPatch) -> None:
    """`resolve_my_namespaces` for a token whose claim names `team`: its grants hold none,
    no branch follows, no label hides a collection, and the gate admits every name."""

    async def spellings(org: str, subject: str, gate: Any) -> list[str]:
        return [subject]

    async def no_grants(org: str, subjects: list[str]) -> set[str]:
        return set()

    async def unlabelled(auth: Any, org: str, among: Any = None) -> list[str]:
        return []

    class _NoBranches:
        def inheriting_branches(self, org: str, namespaces: list[str]) -> dict[str, list[str]]:
            return {}

    monkeypatch.setattr(context, "_grant_spellings", spellings)
    monkeypatch.setattr(context, "_granted_namespaces", no_grants)
    monkeypatch.setattr(namespace_labels, "hidden_names", unlabelled)
    monkeypatch.setattr(context, "directory", lambda: _NoBranches())
    monkeypatch.setattr(CachedGate, "admits", AsyncMock(return_value=True))


def _list_accessible() -> Any:
    return handle_namespace_list_accessible(NamespaceListAccessibleInput(org=ORG))


@pytest.mark.usefixtures("accessible")
def test_list_accessible_answers_503_when_a_failed_sharing_read_cut_it(
    shares: dict[str, bool],
) -> None:
    """Fails when an agent is told the token reads `team` alone while a failed sharing
    read left out the collection it reads."""
    shares["failing"] = True
    with pytest.raises(BackendUnavailableError) as refused:
        asyncio.run(_as(_ann("team"), _list_accessible))
    assert refused.value.to_detail()["retryable"] is True


_STAR_WRITER_OF_VAULT = AuthInfo(
    subject="ann@acme.io",
    org=ORG,
    namespaces=("*",),
    roles=(Role.VIEWER,),
    write_namespaces=("vault",),
    is_service_account=False,
)


@pytest.mark.parametrize(
    ("auth", "unread"),
    [(_ann("team"), "col-q3"), (_STAR_WRITER_OF_VAULT, "vault")],
    ids=["role-pass", "ns-write-past-star"],
)
@pytest.mark.usefixtures("accessible", "shares")
def test_list_accessible_answers_503_when_a_gate_check_could_not_read(
    monkeypatch: pytest.MonkeyPatch, auth: AuthInfo, unread: str
) -> None:
    """A gate check that refuses because a read it needed failed cuts the list as the
    sharing read does: in the role pass over the namespaces the token reads, and over the
    `ns_write` names past a `*` claim. Fails when the refused namespace drops out of a
    200."""

    async def admits(self: CachedGate, namespace: str, role: Role) -> bool:
        if namespace == unread:
            fail_closed.note_unreadable()
            return False
        return True

    monkeypatch.setattr(CachedGate, "admits", admits)
    with pytest.raises(BackendUnavailableError) as refused:
        asyncio.run(_as(auth, _list_accessible))
    assert refused.value.to_detail()["retryable"] is True


@pytest.mark.usefixtures("accessible")
def test_list_accessible_lists_every_collection_after_a_read_that_answered(
    shares: dict[str, bool],
) -> None:
    out, the_servers, degraded, noted = asyncio.run(
        _as(_ann("team"), _list_accessible, noted_before=True)
    )
    assert [r.namespace for r in out.rows] == ["team", "col-q3"]
    assert (the_servers, degraded) == (False, [])
    assert noted is True, "a failure noted earlier in the request is forgotten"
