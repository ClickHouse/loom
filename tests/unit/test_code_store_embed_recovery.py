"""Embed recovery scans a multi-branch repository's store once, in place of its members,
and republishes the members its vectors complete (server/code/workers/embed_recovery.py)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.code.domain.index import stores
from server.code.workers import embed_recovery

STORE = "crs-" + "b" * 24


@pytest.fixture(autouse=True)
def _registry() -> Iterator[None]:
    stores.set_store_rows(
        [{"org": "o", "namespace": STORE, "row_kind": "repository", "active": True}]
        + [
            {
                "org": "o",
                "namespace": ns,
                "row_kind": "member",
                "repository": STORE,
                "store": store,
                "active": True,
            }
            for ns, store in (("main", STORE), ("dev", STORE), ("locked", ""))
        ]
    )
    yield
    stores.set_store_rows([])


def test_the_store_is_scanned_once_in_place_of_its_members() -> None:
    scanned = embed_recovery._chunk_namespaces(
        [("o", "main"), ("o", "dev"), ("o", "locked"), ("o", "single")]
    )
    assert scanned == [("o", STORE), ("o", "locked"), ("o", "single")]


def test_vectors_landed_in_a_store_republish_its_members() -> None:
    assert embed_recovery._members_of({("o", STORE), ("o", "single")}) == {
        ("o", "main"),
        ("o", "dev"),
        ("o", "single"),
    }


def test_a_member_read_before_the_registry_waits_for_the_next_pass() -> None:
    stores.reset_for_tests()
    assert embed_recovery._chunk_namespaces([("o", "main")]) == []


def test_a_store_copies_the_vectors_its_trunk_member_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store's stubs belong to every member: the embed phase scans the store, and the
    vectors it copies come from the source its trunk's entry names."""
    from types import SimpleNamespace

    from server.code.domain.index import repos

    stores.set_store_rows(
        [
            {
                "org": "o",
                "namespace": STORE,
                "row_kind": "repository",
                "trunk_namespace": "main",
                "active": True,
            }
        ]
        + [
            {
                "org": "o",
                "namespace": ns,
                "row_kind": "member",
                "repository": STORE,
                "store": STORE,
                "active": True,
            }
            for ns in ("main", "dev")
        ]
    )
    entries = {"main": SimpleNamespace(embed_reuse_from="code-source")}
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: entries.get(ns))
    assert embed_recovery._reuse_sources("code_chunks", "o", STORE) == ["code-source"]
    assert embed_recovery._reuse_sources("code_chunks", "o", "main") == ["code-source"]
    assert embed_recovery._reuse_sources("code_chunks", "o", "dev") == []
    assert embed_recovery._reuse_sources("code_symbols", "o", STORE) == []


def test_a_pinned_member_is_scanned_with_its_store_and_the_store_copies_its_vectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pinned member holds chunk rows of its own and publishes them, stubs included,
    into the store: both are scanned, and a store stub takes the vector the pinned member
    holds by content hash (never a second model call)."""
    from server.code.domain.index import repos

    stores.set_store_rows(
        [{"org": "o", "namespace": STORE, "row_kind": "repository", "active": True}]
        + [
            {
                "org": "o",
                "namespace": ns,
                "row_kind": "member",
                "repository": STORE,
                "store": store,
                "pinned": pinned,
                "active": True,
            }
            for ns, store, pinned in (("pin", "", 1), ("dev", STORE, 0), ("pin2", "", 1))
        ]
    )
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: None)
    assert embed_recovery._chunk_namespaces([("o", "pin"), ("o", "dev"), ("o", "pin2")]) == [
        ("o", "pin"),
        ("o", STORE),
        ("o", "pin2"),
    ]
    assert embed_recovery._reuse_sources("code_chunks", "o", STORE) == ["pin", "pin2"]
    assert embed_recovery._reuse_sources("code_chunks", "o", "pin") == []
