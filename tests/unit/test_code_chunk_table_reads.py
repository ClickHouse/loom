"""The reads of a model's chunk rows that `code.branch.diff`'s fence and `loom code ship` make
take their table from `LOOM_CODE_VECTOR_TABLES`: the capture, the fingerprints, the count of
rows after the head, the retirement check, ingest and shipment reads and the paths written
since its last batch all name the table the model is mapped to, and `loom.code_chunks` for a
model that is not."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.code.store.index import CodeRepo
from server.core.vectors import code_tables
from server.settings import settings

MAPPED, PLAIN = "mapped-model", "plain-model"
TABLE = "loom.code_chunks_mapped"


class _Recorder:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.sql.append(sql)
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sql.append(sql)
        return None


@pytest.fixture
def mapped(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        settings, "code_vector_tables", json.dumps({MAPPED: {"table": TABLE, "dim": 8}})
    )
    code_tables.reset()
    yield
    code_tables.reset()


async def _reads(model: str) -> list[str]:
    ch = _Recorder()
    repo = CodeRepo(ch)
    await repo.definition_capture("o", "n", ["a.py"], model, "treesitter")
    await repo.definition_fingerprints("o", "n", ["a.py"], model)
    await repo.rows_after_head("o", "n", "h" * 40, "", model)
    await repo.has_retired_file_chunks("o", "n", ("a.py",), model)
    await repo.live_chunks_for_paths("o", "n", ["a.py"], model)
    # what a deletion and a file's reconcile write from
    await repo.live_chunks_for_path("o", "n", "a.py", model)
    await repo.live_chunk_index_for_path("o", "n", "a.py", model)
    await repo.live_chunk_index_for_paths("o", "n", ["a.py"], model)
    await repo.chunks_full_by_ids("o", "n", "a.py", model, ["cid"])
    await repo.paths_written_since("o", "n", 1, model, "treesitter")
    return [q for q in ch.sql if "code_chunks" in q]


@pytest.mark.asyncio
async def test_every_read_of_a_mapped_models_chunks_names_its_table(mapped) -> None:
    reads = await _reads(MAPPED)
    assert len(reads) == 10
    assert all(f"FROM {TABLE}" in q for q in reads)
    # A pin's retirements carry no model and are in the default table: three reads take them too.
    default = [q for q in reads if "FROM loom.code_chunks " in q]
    assert len(default) == 3 and all("embedding_model = ''" in q for q in default)


@pytest.mark.asyncio
async def test_every_read_of_an_unmapped_models_chunks_names_the_default_table(mapped) -> None:
    reads = await _reads(PLAIN)
    assert len(reads) == 10
    assert all("FROM loom.code_chunks" in q and TABLE not in q for q in reads)


@pytest.mark.asyncio
async def test_the_count_after_the_head_joins_the_repair_evidence_instead_of_probing_a_map() -> (
    None
):
    """A map of the repair rows indexed once per tombstoned row grows with both sides, so
    the evidence is joined to the rows on their path and read under the prefix asked."""
    ch = _Recorder()
    await CodeRepo(ch).rows_after_head("o", "n", "h" * 40, "src/", PLAIN)
    (count,) = [q for q in ch.sql if "code_files" in q and "code_symbols" in q]
    assert "cover[" not in count and "mapFromArrays" not in count
    # files, symbols, chunks; and the chunks again for a member row's receipt (no model)
    assert count.count("JOIN") == 4
