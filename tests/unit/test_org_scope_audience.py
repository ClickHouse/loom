"""An org-wide read under an audience that narrows the request (`context.resolve_org_scope`,
`every_namespace_scope`): its filter gains the audience's inclusion term, in ClickHouse and
in Postgres, bound in parts when it passes one parameter, and notes the cut; an audience
that reads nothing leaves the read nothing and notes the cut too; a reach that narrows
nothing leaves the filter as it is and reads no audience."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import nullcontext
from typing import Any

import pytest

from server.auth import context, reach, sharing
from server.auth.context import OrgScopeFilter
from server.auth.jwt import AuthInfo
from server.core.naming import NOT_RESERVED_PG, not_reserved_sql
from server.operations.base import Role

ORG = "acme"
GROUP = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))
# Every org-wide view leaves out the mirrors.
_NO_MIRROR = f" AND {not_reserved_sql()}"
_AUDIENCE_TERM = " AND namespace IN {aud_ns:Array(String)}"
# An org admin's own scope leaves out the collections it cannot read; it reads col-x.
_COLLECTIONS, _COLLECTION_PARAMS = context.collections_where(["col-x"])
_COLLECTIONS_PG = "(NOT starts_with(namespace, $1::text) OR namespace = ANY($2::text[]))"


@pytest.fixture(autouse=True)
def audience(monkeypatch: pytest.MonkeyPatch) -> Iterator[set[str]]:
    """What the group audience reads; the read fails for any other audience. The caller
    reads the collection col-x."""
    reads: set[str] = set()

    async def hidden(org: str) -> list[str]:
        return []

    async def audience_namespaces(org: str, of: reach.Audience) -> frozenset[str]:
        assert (org, of) == (ORG, GROUP.audience)
        return frozenset(reads)

    async def readable(auth: Any, org: str) -> list[str]:
        return ["col-x"]

    monkeypatch.setattr(context, "restricted_namespaces_hidden_from", hidden)
    monkeypatch.setattr(reach, "audience_namespaces", audience_namespaces)
    monkeypatch.setattr(sharing, "readable", readable)
    yield reads
    context.set_current_auth(None)


def _org_admin() -> None:
    context.set_current_auth(
        AuthInfo(
            subject="op",
            org=ORG,
            namespaces=("*",),
            roles=(Role.ORG_ADMIN,),
            is_service_account=False,
        )
    )


def _scope(bound: reach.Reach | None, *, admin: bool) -> tuple[OrgScopeFilter, bool]:
    """The org-wide scope under `bound` (auth off, or an org admin's own scope), and whether
    the request noted a cut."""
    if admin:
        _org_admin()
    read = context.every_namespace_scope if admin else context.resolve_org_scope

    async def run() -> tuple[OrgScopeFilter, bool]:
        with reach.bound(bound) if bound is not None else nullcontext():
            return await read(ORG), reach.audience_cut()

    return asyncio.run(run())


@pytest.mark.parametrize("admin", [False, True], ids=["auth off", "org admin"])
def test_an_org_wide_read_keeps_to_what_the_audience_reads(audience: set[str], admin: bool) -> None:
    audience.update({"team", "col-x"})
    scope, cut = _scope(GROUP, admin=admin)
    assert scope.accessible and cut
    head, params = (_COLLECTIONS, _COLLECTION_PARAMS) if admin else ("", {})
    assert scope.where == head + _NO_MIRROR + _AUDIENCE_TERM
    assert scope.params == {**params, "aud_ns": ["col-x", "team"]}
    assert scope.audience == ("col-x", "team")


@pytest.mark.parametrize("admin", [False, True], ids=["auth off", "org admin"])
def test_an_audience_that_reads_nothing_leaves_the_read_nothing_and_notes_the_cut(
    admin: bool,
) -> None:
    scope, cut = _scope(GROUP, admin=admin)
    assert not scope.accessible and cut


@pytest.mark.parametrize(
    "bound",
    [
        None,
        reach.Reach(org=ORG),
        reach.Reach(
            org=ORG, person="alice", audience=reach.Audience("user", "alice", "user:alice")
        ),
    ],
    ids=["no request", "the caller alone", "the person read as"],
)
def test_a_reach_that_narrows_nothing_leaves_the_scope_as_it_is(
    bound: reach.Reach | None,
) -> None:
    """The fixture refuses any audience but the group's: none is read here."""
    scope, cut = _scope(bound, admin=True)
    assert scope.accessible and not cut
    assert scope.where == _COLLECTIONS + _NO_MIRROR and scope.params == _COLLECTION_PARAMS
    assert scope.audience is None


def test_the_audience_term_reads_the_same_in_postgres(audience: set[str]) -> None:
    audience.update({"team", "col-x"})
    scope, _ = _scope(GROUP, admin=True)
    args: list[Any] = []

    def bind(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    assert scope.pg_terms(bind) == [
        _COLLECTIONS_PG,
        NOT_RESERVED_PG,
        "namespace = ANY($3::text[])",
    ]
    assert args == [*_COLLECTION_PARAMS.values(), ["col-x", "team"]]


def test_an_audience_past_one_parameter_is_bound_in_parts(audience: set[str]) -> None:
    """A large org's audience never passes one form field: its list is cut over as many
    parameters as it needs, each one term, and Postgres binds it as one array."""
    names = [f"col-{n:03}-" + "x" * 1000 for n in range(100)]
    audience.update(names)
    scope, _ = _scope(GROUP, admin=True)
    parts = sorted(
        (name for name in scope.params if name.startswith("aud_ns")),
        key=lambda name: (len(name), name),
    )
    assert parts[:2] == ["aud_ns", "aud_ns_1"]
    assert [ns for part in parts for ns in scope.params[part]] == names
    terms = " OR ".join(f"namespace IN {{{part}:Array(String)}}" for part in parts)
    assert scope.where == f"{_COLLECTIONS}{_NO_MIRROR} AND ({terms})"
    args: list[Any] = []

    def bind(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    assert scope.pg_terms(bind) == [
        _COLLECTIONS_PG,
        NOT_RESERVED_PG,
        "namespace = ANY($3::text[])",
    ]
    assert args == [*_COLLECTION_PARAMS.values(), names]
