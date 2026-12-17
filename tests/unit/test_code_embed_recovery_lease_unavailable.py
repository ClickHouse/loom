"""One entry lease the lease store cannot answer for leaves its namespace to the next pass:
the vectors embedded for the other namespaces are still written."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.entry_lock import EntryLockUnavailable
from server.code.app.index.store_control.keeper import fence as entry_fence
from server.code.workers import embed_recovery
from server.core import org_registry
from server.workers import pass_context

ORG = "o"


class _Holds:
    def __init__(self, answers: dict[str, bool | Exception]) -> None:
        self.answers = answers

    async def take(self, org: str, ns: str) -> bool:
        answer = self.answers[ns]
        if isinstance(answer, Exception):
            raise answer
        return answer


async def test_a_lease_the_store_cannot_answer_leaves_the_namespace_to_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(entry_fence, "is_member", lambda org, ns: True)
    holds = _Holds({"a": EntryLockUnavailable("a"), "b": False})
    assert await embed_recovery._held_by_another(holds, ORG, "a") is True
    assert await embed_recovery._held_by_another(holds, ORG, "b") is True


async def test_one_unreachable_lease_keeps_the_vectors_embedded_for_the_other_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error ended the whole `_embed_held`: the vectors already embedded for the
    namespaces before it were dropped with the insert never reached."""
    monkeypatch.setattr(entry_fence, "is_member", lambda org, ns: ns in ("a", "c"))
    monkeypatch.setattr(embed_recovery, "_reuse_sources", lambda *_: [])
    monkeypatch.setattr(embed_recovery, "_watermark", {})
    monkeypatch.setattr(embed_recovery, "_unpublished", set())
    monkeypatch.setattr(embed_recovery, "_members_of", lambda keys: keys)

    async def vectors(repo: Any, org: str, ns: str, sources: Any, group: Any, *_: Any) -> Any:
        return embed_recovery._Staged(group, {i: [0.5, 0.5] for i in range(len(group))}, {}, [])

    monkeypatch.setattr(embed_recovery, "_group_vectors", vectors)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    written: list[dict[str, Any]] = []

    class _Repo:
        @staticmethod
        def tombstone_of(table: str, live: dict[str, Any]) -> dict[str, Any]:
            return dict(live)

        async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
            written.extend(rows)

    rows = [
        {"org": ORG, "namespace": ns, "path": "a.py", "chunk_id": ns, "version": 5, "content": "x"}
        for ns in ("b", "a", "c")
    ]
    result = embed_recovery.CodeEmbedRecoveryResult()
    pass_context.begin("code_embed_recovery")
    try:
        embedded = await embed_recovery._embed_held(
            _Repo(),
            "code_chunks",
            rows,
            _VectorEmbedder(),
            text_of=lambda r: "text",
            max_attempts=3,
            result=result,
            calls=embed_recovery.OrgCalls(),
            refused=[],
            holds=_Holds({"a": EntryLockUnavailable("a"), "c": True}),
        )
    finally:
        pass_context.clear()

    assert embedded.embedded == 2
    assert sorted(r["namespace"] for r in written) == ["b", "c"]
    assert result.held == 1


class _VectorEmbedder:
    model_name = "m"
