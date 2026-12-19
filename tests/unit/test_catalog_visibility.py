"""The mirrored-item rule, `catalog_card.visible_item`, over every input, and the viewer
the catalogue builds from the caller's grants."""

from __future__ import annotations

import asyncio
import itertools
from typing import Any

import pytest

from server.knowledge.app import catalog
from server.knowledge.domain.catalog_card import Viewer, access_digest, visible_item
from server.operations.base import Role

MEMBER = Viewer(namespace_admin=False, platform_admin=False)
ADMIN = Viewer(namespace_admin=True, platform_admin=False)
PLATFORM = Viewer(namespace_admin=False, platform_admin=True)
BOTH = Viewer(namespace_admin=True, platform_admin=True)


def _expected(item_private: bool, mirrored: bool, admitted: bool, viewer: Viewer) -> str:
    """The rule written out: an item every reader of the namespace sees is full; a mirrored
    item is full when its access lists admit the reader, and to a platform admin; a
    namespace admin sees any other by name; anyone else sees nothing."""
    if not item_private and not mirrored:
        return "full"
    if viewer.platform_admin or (mirrored and admitted):
        return "full"
    return "name_only" if viewer.namespace_admin else "hidden"


@pytest.mark.parametrize(
    ("item_private", "mirrored", "admitted", "viewer"),
    list(
        itertools.product(
            (False, True), (False, True), (False, True), (MEMBER, ADMIN, PLATFORM, BOTH)
        )
    ),
)
def test_visible_item_follows_the_rule(
    item_private: bool, mirrored: bool, admitted: bool, viewer: Viewer
) -> None:
    assert visible_item(item_private, mirrored, admitted, viewer) == _expected(
        item_private, mirrored, admitted, viewer
    )


def test_a_mirrored_item_by_viewer() -> None:
    assert visible_item(True, True, True, MEMBER) == "full"
    assert visible_item(True, True, False, MEMBER) == "hidden"
    assert visible_item(True, True, False, ADMIN) == "name_only"
    assert visible_item(True, True, False, PLATFORM) == "full"
    assert visible_item(False, False, False, MEMBER) == "full"


def test_the_access_digest_keys_only_a_mirrored_list() -> None:
    assert access_digest('{"users":["m@example.com"]}', mirrored=False) == ""
    one = access_digest('{"users":["m@example.com"]}', mirrored=True)
    assert len(one) == 64
    assert one != access_digest('{"users":["o@example.com"]}', mirrored=True)
    assert access_digest("", mirrored=True) != ""  # a list that admits no one is one row too


@pytest.mark.parametrize(("reach", "admin"), [(True, True), (False, False), (None, False)])
def test_an_unverifiable_admin_grant_is_no_grant(
    monkeypatch: pytest.MonkeyPatch, reach: bool | None, admin: bool
) -> None:
    asked: list[Any] = []

    async def row_reach(org: str, namespace: str, role: Role) -> bool | None:
        asked.append((org, namespace, role))
        return reach

    monkeypatch.setattr(catalog.authz, "row_reach", row_reach)
    viewer = asyncio.run(catalog._viewer(None, "acme", "team"))
    assert viewer == Viewer(namespace_admin=admin, platform_admin=False)
    assert asked == [("acme", "team", Role.ADMIN)]
