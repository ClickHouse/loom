"""The erasure of `loom.memory_vectors`: where the drop runs in each saga, the census row,
and the namespaces a user erasure drops.

A defect these fail on: a drop that runs before a step that removes the search documents
it copies (a fill between them copies one back), a user drop that runs after
`memory.retire` deleted the memory rows its namespace read needs, a census that never
counts the table, a step module that keys a table by another name than its index spec
does, a user erasure that keeps the partition of a namespace whose only indexed
copies of the user's memories are a summary or a shared copy under another identity,
and a user drop that keeps the namespace-wide `build` row a build below the scopes'
migration wrote, whose cursor and recall sample no scope's build rewrites.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.erasure.app import saga_steps
from server.erasure.store import census, steps_ledgers
from server.erasure.store import steps_index_vectors as steps
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.memory.domain.vector_index import MEMORY_INDEX
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

_DELETES_DOCUMENTS = {"memory_embeddings.tombstone", "consolidated.tombstone", "shared.tombstone"}


def _order(saga: tuple[tuple[str, object], ...]) -> list[str]:
    return [name for name, _ in saga]


def test_the_user_drop_runs_after_every_document_step_and_before_the_retire() -> None:
    order = _order(saga_steps.USER_STEPS)
    drop = order.index("memory_vectors.drop")
    assert all(order.index(name) < drop for name in _DELETES_DOCUMENTS)
    assert drop < order.index("memory.retire")


def test_the_namespace_drop_runs_after_the_documents_step() -> None:
    order = _order(saga_steps.NAMESPACE_STEPS)
    assert order.index("memory_embeddings.tombstone") < order.index("memory_vectors.drop")


def test_the_census_counts_the_table_and_its_reset_table() -> None:
    (row,) = [s for s in census._CENSUS if s.table == "loom.memory_vectors"]
    assert (row.user_step, row.ns_step) == ("memory_vectors.drop", "memory_vectors.drop")
    assert census.STEP_ONLY_TABLES["memory_vectors.drop"] == ("loom.memory_vector_state",)


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_a_user_drop_reads_the_namespaces_of_the_users_memory_rows(tmp_path: Path) -> None:
    rows = [
        "INSERT INTO loom.memory_vectors (org, namespace, agent, user_id, session_id, scope, "
        "embedding_model, memory_key, version, created_at, embedding) VALUES "
        "('o', 'own', 'a', 'u', '-', 'private', 'm', 'k', 1, now(), arrayWithConstant(3072, 0.5)), "
        "('o', 'summary', 'a', 'other', '-', 'private', 'm', 's', 1, now(), arrayWithConstant(3072, 0.5)), "
        "('o', 'shared', '_shared', '-', '-', 'shared', 'm', 'k', 1, now(), arrayWithConstant(3072, 0.5)), "
        "('o', 'unrelated', 'a', 'other', '-', 'private', 'm', 'k', 1, now(), arrayWithConstant(3072, 0.5)), "
        "('p', 'own', 'a', 'u', '-', 'private', 'm', 'k', 1, now(), arrayWithConstant(3072, 0.5))",
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key) "
        "VALUES ('o', 'summary', 'a', 'u', '-', 'k'), ('o', 'shared', 'a', 'u', '-', 'k')",
    ]
    setup = [ddl("memory_vectors"), ddl("memory"), *rows]
    found = run(setup, steps.MEMORY_USER_NAMESPACES, {"org": "o", "uid": "u"}, path=tmp_path)
    assert [r["namespace"] for r in found] == ["own", "shared", "summary"]


def test_the_step_module_names_each_index_table_as_its_spec_does() -> None:
    assert (steps.CHUNK_TABLE, steps.MEMORY_TABLE) == (
        DOCUMENT_INDEX.index_table,
        MEMORY_INDEX.index_table,
    )


async def test_a_user_drop_deletes_the_namespace_wide_build_row_with_the_partitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The memory index's scopes build apart, so no build rewrites the namespace-wide
    `build` row a build below their migration wrote: a user drop deletes it with the
    partitions, before the request that starts each scope's build again."""
    trace: list[str] = []

    async def no_wait(*_: Any) -> float:
        return 0.0

    async def request_reset(
        spec: Any, org: str, namespaces: Sequence[str], *_: Any, **kw: Any
    ) -> None:
        assert spec is MEMORY_INDEX
        trace.append(f"reset {kw['drop']}")

    async def pending_drops(spec: Any, org: str) -> list[str]:
        return []

    async def namespaces_of_user(org: str, user_id: str, *, table: str) -> list[str]:
        assert table == MEMORY_INDEX.index_table
        return ["own", "summary"]

    async def drop_index_by_namespace(org: str, namespaces: Sequence[str], *, table: str) -> int:
        trace.append(f"drop {','.join(namespaces)}")
        return len(namespaces)

    async def delete_index_build_row(
        org: str, namespaces: Sequence[str], *, table: str, slot: str = "build"
    ) -> None:
        trace.append(f"build row {table} {slot} {','.join(namespaces)}")

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(index_state, "fill_wait_seconds", no_wait)
    monkeypatch.setattr(index_state, "request_reset", request_reset)
    monkeypatch.setattr(index_state, "pending_drops", pending_drops)
    monkeypatch.setattr(steps, "namespaces_of_user", namespaces_of_user)
    monkeypatch.setattr(steps, "drop_index_by_namespace", drop_index_by_namespace)
    monkeypatch.setattr(steps_ledgers, "delete_index_build_row", delete_index_build_row)

    assert await saga_steps._step_drop_memory_vectors_by_user("o", "u", sleep=no_sleep) == 2
    assert MEMORY_INDEX.scopes_migration and MEMORY_INDEX.slot(vi.BUILD) == vi.BUILD
    assert trace == [
        f"reset {vi.DROP_PENDING}",
        "drop own,summary",
        f"build row {MEMORY_INDEX.state_table} {vi.BUILD} own,summary",
        f"reset {vi.DROP_DONE}",
    ]
