"""A new namespace's first admin grant goes to its creator: for a delegated token, the
account that created that token, whose grant the token's gate reads everywhere but a
restricted namespace (`authz._check_delegated`). The grant names the caller that made it."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.identity.app import namespace as ns_app
from server.identity.app import registration
from tests.unit.principals import acting_as, principal


@pytest.mark.parametrize(
    ("auth", "holder"),
    [
        (principal("writer", subject="tok"), "tok"),
        (principal("writer", subject="tok", creator="ann"), "ann"),
        (None, "tok"),
    ],
    ids=["own token", "delegated token", "auth off"],
)
def test_the_first_admin_grant_goes_to_the_namespace_s_creator(
    monkeypatch: pytest.MonkeyPatch, auth: Any, holder: str
) -> None:
    rows: list[dict[str, Any]] = []

    async def _row(row: dict[str, Any], **_k: Any) -> None:
        rows.append(row)

    async def _rows(batch: list[dict[str, Any]], **_k: Any) -> None:
        rows.extend(batch)

    # code.repo.add and tracker.source.add write through the first; namespace.register,
    # a new collection and a snapshot restored to a new name through the second.
    monkeypatch.setattr(registration.grants_repo, "insert_row", _row)
    monkeypatch.setattr(ns_app.grants_repo, "insert_rows", _rows)
    with acting_as(auth):
        asyncio.run(registration.grant_self_admin("o", "ns-a", "tok"))
        asyncio.run(ns_app.insert_admin_grant(None, "o", "ns-b", "tok"))  # type: ignore[arg-type]
    assert [(r["namespace"], r["subject"], r["role"], r["granted_by"]) for r in rows] == [
        ("ns-a", holder, "admin", "tok"),
        ("ns-b", holder, "admin", "tok"),
    ]
