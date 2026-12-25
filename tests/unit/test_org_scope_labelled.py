"""The org-wide scope of a labelled read (`resolve_org_scope(labelled=True)`): the label
scope's condition in place of the namespace term on every branch, `key` over names alone,
and the plain filter unchanged for any other table."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import context, namespace_labels
from server.auth.context import OrgScopeFilter, set_current_auth
from server.auth.jwt import AuthInfo
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.naming import not_reserved_sql
from server.operations.base import Role

ORG = "acme"
MEMBER = ["docs", "team"]


@pytest.fixture(autouse=True)
def _world(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    async def nothing_hidden(org: str) -> list[str]:
        return []

    async def no_collections(org: str, column: str) -> tuple[str, dict[str, Any]]:
        return "", {}

    async def members(org: str) -> list[str]:
        return list(MEMBER)

    async def no_label_hidden(auth: Any, org: str, among: Any = None) -> list[str]:
        return []

    monkeypatch.setattr(context, "org_wide_read_hidden", nothing_hidden)
    monkeypatch.setattr(namespace_labels, "hidden_names", no_label_hidden)
    monkeypatch.setattr(context, "collection_clause", no_collections)
    monkeypatch.setattr(context, "rollup_member_namespaces", members)
    set_current_auth(None)
    yield
    set_current_auth(None)


def _member(monkeypatch: pytest.MonkeyPatch) -> None:
    set_current_auth(
        AuthInfo(
            subject="ana",
            org=ORG,
            namespaces=tuple(MEMBER),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    monkeypatch.setattr(context, "reads_every_namespace", lambda auth, org: False)


def _loader(scope_of: dict[tuple[str, ...] | None, LabelScope]) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return scope_of.get(targets, LabelScope(targets=targets))

    label_scope.install(load)


async def test_an_unlabelled_scope_is_the_plain_filter_on_every_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read of a table without label columns gets anything but the plain
    filter: its statement would name a column the table does not hold."""
    off = await context.resolve_org_scope(ORG)
    assert off == OrgScopeFilter(
        accessible=True, where=f" AND {not_reserved_sql('namespace')}", params={}
    )
    _member(monkeypatch)
    member = await context.resolve_org_scope(ORG, column="f.namespace")
    assert member == OrgScopeFilter(
        accessible=True,
        where=" AND f.namespace IN {ns_list:Array(String)}",
        params={"ns_list": MEMBER},
        names=tuple(MEMBER),
    )
    assert member.names_where == member.where


async def test_a_labelled_scope_takes_the_condition_on_every_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a labelled org-wide or member scope keeps its own namespace term in
    place of the label scope's condition, or its `key` reads a label column."""
    unheld = LabelScope(targets=None, unheld={"docs": ("r#0:public",)})
    _loader({None: unheld})
    off = await context.resolve_org_scope(ORG, labelled=True)
    assert off.label == unheld
    assert off.where == (
        " AND (NOT match(namespace, {ls_r:String}) AND NOT ((namespace = {ls_p0:String}"
        " AND hasAny(reach_removed, {ls_u0:Array(String)}))))"
    )
    assert off.key == " AND NOT match(namespace, {lk_r:String})"
    assert off.params["ls_p0"] == "docs" and off.params["ls_u0"] == ["r#0:public"]

    every = await context.every_namespace_scope(ORG, labelled=True)
    assert (every.where, every.key) == (off.where, off.key)

    _member(monkeypatch)
    member = await context.resolve_org_scope(ORG, labelled=True)
    assert member.where == " AND (namespace IN {ls_g0:Array(String)})"
    assert member.key == " AND namespace IN {lk_n:Array(String)}"
    assert member.params == {"ls_g0": MEMBER, "lk_n": MEMBER}
    assert member.names == tuple(MEMBER)
    assert "reach_removed" not in member.names_where


async def test_admitted_reads_the_names_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `admitted`, which applies a scope to bare names, applies the labelled
    condition, whose label columns the names do not have."""
    _member(monkeypatch)
    scope = await context.resolve_org_scope(ORG, labelled=True)
    seen: list[str] = []

    class _Client:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            seen.append(sql)
            return [{"namespace": "docs"}]

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Client())
    assert await context.admitted(scope, ["docs", "other"]) == ["docs"]
    assert seen and all(scope.key in s and "reach_removed" not in s for s in seen)


async def test_a_labelled_scope_binds_its_postgres_terms(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a labelled scope's Postgres terms do not carry the label scope's
    condition, or its placeholders are not bound through the caller's binder."""
    _loader({tuple(MEMBER): LabelScope(targets=tuple(MEMBER), unheld={"team": ("r#0:public",)})})
    _member(monkeypatch)
    scope = await context.resolve_org_scope(ORG, labelled=True)
    args: list[Any] = ["acme"]

    def bind(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    (term,) = scope.pg_terms(bind)
    assert "?| $4::text[]" in term and args == ["acme", ["docs"], ["team"], ["r#0:public"]]
