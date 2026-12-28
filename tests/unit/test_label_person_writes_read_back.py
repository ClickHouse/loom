"""Whether people's writes are labelled from their runs' reads (`label_person_writes`) is
read back where the settings dialogs read a namespace's and a collection's settings:
`namespace.get` for both and each `collection.list` item, from the label settings of the
name the write-label path reads (`namespace_labels.label_person_writes`). Label settings
that cannot be read answer null, and the list notes it, rather than failing the read."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.identity.api.models_collections import CollectionListInput
from server.identity.app import collections, namespace_membership
from server.observability import degradations
from server.operations.base import Role
from tests.unit.namespace_get_fake import get_namespace, registry_row

_PAGE = ["col-a", "col-b"]


def _stored(monkeypatch: pytest.MonkeyPatch, on: set[str] | None) -> list[str]:
    """The names whose label settings turn it on; None for settings that cannot be read.
    Returns the names asked."""
    asked: list[str] = []

    async def label_person_writes(org: str, namespace: str) -> bool:
        asked.append(namespace)
        if on is None:
            raise namespace_labels.LabelStateUnavailable()
        return namespace in on

    monkeypatch.setattr(namespace_labels, "label_person_writes", label_person_writes)
    return asked


@pytest.mark.parametrize(("on", "served"), [({"n"}, True), (set(), False), (None, None)])
async def test_namespace_get_reads_it_from_the_name_s_label_settings(
    monkeypatch: pytest.MonkeyPatch, on: set[str] | None, served: bool | None
) -> None:
    asked = _stored(monkeypatch, on)
    out = await get_namespace(monkeypatch, registry_row())
    assert out.found and out.label_person_writes is served
    assert asked == ["n"]


@pytest.fixture
def listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every collection of `_PAGE` readable as a viewer."""

    async def tree(_org: str) -> Any:
        return SimpleNamespace(parent=dict.fromkeys(_PAGE, ""))

    async def readable(*_a: Any) -> list[str]:
        return list(_PAGE)

    async def roles(_auth: Any, _org: str, names: list[str]) -> dict[str, Role | None]:
        return dict.fromkeys(names, Role.VIEWER)

    async def none(*_a: Any, **_k: Any) -> Any:
        return {}

    async def taken_up(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(collections, "current_auth", lambda: object())
    monkeypatch.setattr(collections.sharing, "tree", tree)
    monkeypatch.setattr(collections.sharing, "readable", readable)
    monkeypatch.setattr(collections.sharing, "roles", roles)
    monkeypatch.setattr(collections.namespaces_repo, "labels", none)
    monkeypatch.setattr(collections, "_page_settings", none)
    monkeypatch.setattr(collections, "_page_rules", none)
    monkeypatch.setattr(namespace_membership, "taken_up", taken_up)


async def _listed() -> dict[str, bool | None]:
    out = await collections.handle_collection_list(CollectionListInput(org="o"))
    return {c.namespace: c.label_person_writes for c in out.collections}


async def test_each_collection_item_reads_it_from_the_collection_s_label_settings(
    monkeypatch: pytest.MonkeyPatch, listed: None
) -> None:
    asked = _stored(monkeypatch, {"col-b"})
    assert await _listed() == {"col-a": False, "col-b": True}
    assert sorted(asked) == _PAGE


async def test_unread_label_settings_answer_null_and_are_noted(
    monkeypatch: pytest.MonkeyPatch, listed: None
) -> None:
    _stored(monkeypatch, None)
    degradations.begin()
    assert await _listed() == dict.fromkeys(_PAGE)
    noted = degradations.current()
    assert [n for n in noted if n.startswith("collection.list: label_settings_unread (")]
