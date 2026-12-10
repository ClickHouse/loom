"""A writer that deletes search documents asks the memory vector index to drop their
copies: one `purge` row per namespace, written after the delete.

A defect these fail on: a redaction or a refusal cleanup that deletes rows of
`loom.memory_embeddings` and leaves their vectors in `loom.memory_vectors` with no
request the build answers, a request written before the delete (a build that begins
in between copies the row again), a state statement while the index is turned off,
and a failed request swallowed, which answers the delete as done.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.core.vectors.index import state as index_state
from server.memory.domain.vector_index import MEMORY_INDEX
from server.memory.store import redaction, refusals
from server.settings import settings

PURGE = index_state.sql(MEMORY_INDEX).write_purge


class _CH:
    """Records each statement; every count is one row."""

    def __init__(self, *, failing: str = "") -> None:
        self.failing = failing
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        return {"n": 1}

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        if self.failing and self.failing in sql:
            raise RuntimeError("the write failed")
        self.calls.append((sql, dict(params or {})))

    def heads(self) -> list[str]:
        return ["purge" if sql == PURGE else sql.split("\n")[0] for sql, _ in self.calls]


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "memory_vector_index_max_namespaces_per_org", 1)


def _scrubs() -> list[redaction.Scrub]:
    where = "org = {org:String} AND namespace = {ns:String}"
    params = {"org": "o", "ns": "n"}
    return [
        redaction.Scrub("loom.memory_embeddings", redaction._EMBEDDINGS_PURGE, where, params),
        redaction.Scrub("loom.memory_chunks", redaction._CHUNKS_PURGE, where, params),
    ]


async def test_a_redaction_requests_a_purge_after_its_embeddings_delete() -> None:
    ch = _CH()
    await redaction.run_scrubs(_scrubs(), apply=True, ch=ch)  # type: ignore[arg-type]
    assert ch.heads() == [
        "DELETE FROM loom.memory_embeddings",
        "purge",
        "DELETE FROM loom.memory_chunks",
    ]
    _, params = ch.calls[1]
    assert (params["org"], params["ns"], params["actor"]) == ("o", "n", "process:memory-redact")


async def test_a_dry_run_or_the_index_turned_off_requests_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH()
    await redaction.run_scrubs(_scrubs(), apply=False, ch=ch)  # type: ignore[arg-type]
    assert ch.calls == []
    monkeypatch.setattr(settings, "memory_vector_index_max_namespaces_per_org", 0)
    await redaction.run_scrubs(_scrubs(), apply=True, ch=ch)  # type: ignore[arg-type]
    assert "purge" not in ch.heads()


async def test_a_failed_purge_request_fails_the_redaction() -> None:
    ch = _CH(failing="memory_vector_state")
    with pytest.raises(RuntimeError):
        await redaction.run_scrubs(_scrubs(), apply=True, ch=ch)  # type: ignore[arg-type]
    assert ch.heads() == ["DELETE FROM loom.memory_embeddings"]


async def test_an_orphan_vector_cleanup_requests_a_purge_after_its_delete() -> None:
    ch = _CH()
    row = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "embedding_model": "m",
        "memory_key": "k",
        "version": 3,
        "scope": "private",
    }
    await refusals._delete_old_vector(ch, row)  # type: ignore[arg-type]
    assert [h.split()[0] for h in ch.heads()] == ["DELETE", "purge"]
    _, params = ch.calls[1]
    assert (params["org"], params["ns"], params["actor"]) == ("o", "n", "process:memory-refusals")
