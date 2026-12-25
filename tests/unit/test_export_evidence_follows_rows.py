"""memory.export_evidence serves a typed link and a chunk only beside the rows they name: a
link with an end, or a chunk with a parent, that is a row the caller does not read is left
out, and a chunk names only the linked rows the caller reads. A key is hidden when a live
row of the namespace or of its derived shadow holds it and the request's label scope and
read scope admit none of those rows; a key no live row holds (a digest, a deleted row) is
not."""

from __future__ import annotations

from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import label_scope
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_evidence_transfer import MemoryExportEvidenceInput
from server.memory.app import chunk_links, evidence_transfer
from server.memory.store import operator_edges, reads
from tests.unit.ch_fake import RecordingCH

# A removal the caller does not hold: a row of the target that carries it is left out.
_LAPSED = "ops#1:public"


def _row(
    key: str, namespace: str = "team", *, label_set_id: int = 0, user_id: str = "-", **more: Any
) -> dict[str, Any]:
    return {
        "memory_key": key,
        "namespace": namespace,
        "user_id": user_id,
        "session_id": "-",
        "label_set_id": label_set_id,
        "reach_removed": [],
        "input_namespaces": [],
        **more,
    }


@pytest.fixture
def scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller reads label set 7 of the shadow and not 9, and does not hold `_LAPSED`."""
    held = label_scope.LabelScope(
        targets=("team",), shadows={"team~derived": (7,)}, unheld={"team": (_LAPSED,)}
    )

    async def scope_of(_org: str, targets: Any) -> label_scope.LabelScope:
        assert list(targets) == ["team"]
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)


async def test_a_key_is_hidden_when_no_live_row_of_it_is_read(scope: None) -> None:
    ch = RecordingCH().on(
        "FROM loom.memory FINAL",
        [
            _row("labelled", "team~derived", label_set_id=9),
            _row("shared", "team~derived", label_set_id=7),
            _row("lapsed", reach_removed=[_LAPSED]),
            _row("moved"),
            _row("moved", "team~derived", label_set_id=9),
            _row("plain"),
        ],
    )
    asked = ["plain", "labelled", "shared", "lapsed", "moved", "digest:s1", "plain"]
    hidden = await reads.hidden_keys("acme", "team", asked, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    # One row the caller reads keeps a key, and a key no live row holds is no row's.
    assert hidden == {"labelled", "lapsed"}
    (read,) = ch.statements()
    assert "tombstoned_at IS NULL" in read.sql
    assert read.params["keys"] == sorted(set(asked))
    # Every live row of the namespace and its shadow, whatever the caller may read.
    assert ["team", "team~derived"] in read.params.values()


async def test_a_key_only_another_users_rows_hold_is_hidden_from_a_token_bound_to_one(
    scope: None,
) -> None:
    ch = RecordingCH().on(
        "FROM loom.memory FINAL", [_row("mine", user_id="u1"), _row("theirs", user_id="u2")]
    )
    bound = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    hidden = await reads.hidden_keys("acme", "team", ["mine", "theirs"], scope=bound, ch=ch)  # type: ignore[arg-type]
    assert hidden == {"theirs"}


async def test_no_key_reads_nothing() -> None:
    ch = RecordingCH()
    assert await reads.hidden_keys("acme", "team", [], scope=WHOLE_NAMESPACE, ch=ch) == set()  # type: ignore[arg-type]
    assert ch.calls == []


def _edge(a: str, b: str) -> dict[str, Any]:
    return {"from_key": a, "to_key": b, "relation": "supports", "explanation": f"{a} backs {b}"}


@pytest.fixture
def hidden(monkeypatch: pytest.MonkeyPatch) -> list[set[str]]:
    """`hidden_keys` that hides `secret`, `vault` and `gone`, with the keys each call asked."""
    asked: list[set[str]] = []

    async def hidden_keys(org: str, namespace: str, keys: Any, *, scope: Any) -> set[str]:
        assert (org, namespace, scope) == ("o", "team", WHOLE_NAMESPACE)
        asked.append(set(keys))
        return {"secret", "vault", "gone"} & set(keys)

    monkeypatch.setattr(memory_repo, "hidden_keys", hidden_keys)
    return asked


async def test_a_link_naming_a_hidden_row_is_left_out_and_the_page_moves_past_it(
    monkeypatch: pytest.MonkeyPatch, hidden: list[set[str]]
) -> None:
    stored = [_edge("a", "b"), _edge("a", "secret"), _edge("gone", "b"), _edge("c", "d")]

    async def list_live(_org: str, _ns: str, *, limit: int, **_: Any) -> list[dict[str, Any]]:
        return stored[:limit]

    monkeypatch.setattr(operator_edges, "list_live", list_live)

    async def page(limit: int) -> Any:
        asked = MemoryExportEvidenceInput(org="o", namespace="team", kind="edges", limit=limit)
        return await evidence_transfer._export_edges(asked)

    first = await page(3)
    assert [(e.from_key, e.to_key) for e in first.edges] == [("a", "b")]
    assert hidden == [{"a", "b", "secret", "gone"}]
    # The cursor follows the last link read, so the next page starts after the left-out ones.
    assert first.has_more
    assert evidence_transfer._decode_edge_cursor(first.next_cursor) == ("gone", "b", "supports")
    # A page whose every link names a hidden row is empty and still moves on.
    stored[:] = [_edge("a", "secret"), _edge("c", "d")]
    empty = await page(1)
    assert empty.edges == [] and empty.has_more
    assert evidence_transfer._decode_edge_cursor(empty.next_cursor) == ("a", "secret", "supports")


async def test_a_chunk_of_a_hidden_row_is_left_out_and_a_chunk_names_only_rows_read(
    monkeypatch: pytest.MonkeyPatch, hidden: list[set[str]], no_blacklisted_values: None
) -> None:
    stored = [
        {"session_id": "s", "chunk_index": 0, "content": "plain talk", "embedding_dim": 2},
        {
            "session_id": "s",
            "chunk_index": 1,
            "content": "about the archive",
            "parent_memory_key": "note",
            "embedding_dim": 2,
        },
        {
            "session_id": "s",
            "chunk_index": 2,
            "content": "the restricted plan",
            "parent_memory_key": "secret",
            "embedding_dim": 2,
        },
        {"session_id": "s", "chunk_index": 3, "content": "more talk", "embedding_dim": 2},
    ]

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "loom.memory_chunks" in sql
            return stored[: params["lim"]]

    async def links(_ch: Any, **_k: Any) -> dict[tuple[str, int], list[str]]:
        return {("s", 0): ["k", "gone"], ("s", 1): ["vault"], ("s", 2): [], ("s", 3): []}

    async def marks(_org: str, _ns: str, keys: Any, **_k: Any) -> memory_repo.EvidenceMarks:
        # `vault`, a row the caller does not read, had a high version.
        return memory_repo.EvidenceMarks({"vault"} & set(keys), set(keys))

    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH())
    monkeypatch.setattr(chunk_links, "chunk_memory_keys", links)
    monkeypatch.setattr(memory_repo, "evidence_marks", marks)
    page = await evidence_transfer.handle_memory_export_evidence(
        MemoryExportEvidenceInput(org="o", namespace="team", kind="chunks", limit=3)
    )
    # The secret row's chunk is left out unseen, the chunk linked to the high row is held
    # back as high, and the chunk the caller keeps names only the row it reads.
    assert [(c.chunk_index, c.memory_keys) for c in page.chunks] == [(0, ["k"])]
    assert page.held_high == 1
    assert hidden == [{"note", "secret", "k", "gone", "vault"}]
    # The cursor follows the last chunk read, the left-out one.
    assert page.has_more
    assert evidence_transfer._decode_cursor(page.next_cursor) == ("s", 2)
