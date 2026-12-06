"""A server installed without the `code` extra has no numpy, which the conflict resolver
compares a batch's rows with: a bulk write with the resolver off never loads that
comparison, and a server with the resolver on refuses to start without numpy."""

from __future__ import annotations

import asyncio
import importlib
import sys
from typing import Any

import pytest

import server.memory.domain as memory_domain
from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry
from server.memory.app import bulk_set as _bulk_set_mod
from server.memory.app import session_summary as _session_summary_mod
from server.memory.app.extract import handler as mem_extract
from server.memory.domain import conflict_resolution
from server.memory.store.conflict_resolver import OWED_MARK
from server.settings import settings

_MODULE = "server.memory.domain.conflict_resolution"


@pytest.fixture
def base_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """A process on the base dependencies: `import numpy` raises ImportError,
    `find_spec("numpy")` answers None, and the resolver's judgement module is not
    loaded yet, so the next import of it runs the module again."""
    monkeypatch.setitem(sys.modules, "numpy", None)
    # Teardown puts both names back, so a test that imported the module again leaves
    # every other test the one module object it started with.
    monkeypatch.setattr(memory_domain, "conflict_resolution", conflict_resolution)
    monkeypatch.delitem(sys.modules, _MODULE)


def test_the_conflict_domain_module_imports_without_numpy(base_install: None) -> None:
    # A numpy import at module level fails every importer of the module, and with it
    # every bulk write, whether the resolver is on or off.
    module = importlib.import_module(_MODULE)
    assert module is not conflict_resolution, "the import ran the module again"
    # The comparison of a batch's rows is what needs numpy.
    with pytest.raises(ImportError):
        module.later_close_siblings([[1.0, 0.0], [0.8, 0.6]], ["semantic", "semantic"], 0.6)


class _StubCH:
    def __init__(self) -> None:
        self.tables: list[str] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        self.tables.append(table)


class _OneVectorEmbedder:
    """Every text gets the same vector: each row of a batch is a close sibling of the
    row before it, which the resolver's mark step would mark."""

    model_name = "fake-test"
    dim = 3

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in texts]


async def test_a_bulk_write_succeeds_without_numpy_when_the_resolver_is_off(
    monkeypatch: pytest.MonkeyPatch, base_install: None
) -> None:
    ch = _StubCH()
    embedding_rows: list[dict[str, Any]] = []
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", False)
    monkeypatch.setattr(_bulk_set_mod, "get_client", lambda: ch)
    monkeypatch.setattr(_session_summary_mod, "get_client", lambda: ch)
    monkeypatch.setattr(_bulk_set_mod, "get_embedder", lambda: _OneVectorEmbedder())
    monkeypatch.setattr(_session_summary_mod, "get_embedder", lambda: _OneVectorEmbedder())

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def no_entities(*_: Any, **__: Any) -> dict[str, str]:
        return {}

    async def keep_embedding_rows(rows: list[dict[str, Any]], *, ch: Any) -> None:
        embedding_rows.extend(rows)

    monkeypatch.setattr("server.memory.app.blacklist_guard.find_match", nothing)
    monkeypatch.setattr("server.memory.app.blacklist_guard.note_hit", nothing)
    monkeypatch.setattr(
        "server.memory.app.entity_resolution.resolve_entities_for_write", no_entities
    )
    monkeypatch.setattr("server.memory.store.insert_embedding_rows", keep_embedding_rows)
    monkeypatch.setattr(_bulk_set_mod, "write_entity_vectors", nothing)
    monkeypatch.setattr(_bulk_set_mod, "write_entity_edges", nothing)
    monkeypatch.setattr(_bulk_set_mod, "write_entity_triples", nothing)

    out = await mem_extract.handle_memory_bulk_set(
        MemoryBulkSetInput(
            org="test",
            namespace="personal",
            agent="cursor",
            user_id="u",
            session_id="s",
            entries=[
                _BulkSetEntry(
                    memory_key="office_city",
                    memory_type="semantic",
                    value="The office is in Paris.",
                ),
                _BulkSetEntry(
                    memory_key="office_city_now",
                    memory_type="semantic",
                    value="The office moved to Rome.",
                ),
            ],
        )
    )

    # An ImportError out of the mark step would fail the whole write before its insert.
    assert [r.memory_key for r in out.written] == ["office_city", "office_city_now"]
    assert "loom.memory" in ch.tables
    assert [r["memory_key"] for r in embedding_rows] == ["office_city", "office_city_now"]
    # With the resolver off no row is owed a judgement, and the mark step reads the
    # setting before it loads the resolver's judgement module.
    assert OWED_MARK not in [r.get("conflict_checked_at") for r in embedding_rows]
    assert _MODULE not in sys.modules


class _PastTheCheck(Exception):
    """Raised by the startup step after the dependency checks: they let the process start."""


def _start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the server's startup up to its first connection to ClickHouse."""
    from server import main

    async def past() -> None:
        raise _PastTheCheck

    monkeypatch.setenv("LOOM_INSTANCE_LABEL", "test")
    monkeypatch.setattr(main.boot, "require_clickhouse_ready", past)

    async def start() -> None:
        async with main.lifespan(main.app):
            pass

    asyncio.run(start())


def test_the_resolver_setting_refuses_to_start_without_numpy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", True)
    with pytest.raises(_PastTheCheck):
        _start(monkeypatch)  # numpy is installed: the resolver's server starts
    monkeypatch.setitem(sys.modules, "numpy", None)
    # The mark step is fail-open: a server that started here would leave every bulk
    # write's rows unmarked, and the resolver would never judge them against each other.
    with pytest.raises(RuntimeError, match="needs numpy: install the `code` extra") as refused:
        _start(monkeypatch)
    assert "LOOM_MEMORY_CONFLICT_RESOLVER_ENABLED=false" in str(refused.value)
    monkeypatch.setattr(settings, "memory_conflict_resolver_enabled", False)
    with pytest.raises(_PastTheCheck):
        _start(monkeypatch)  # the resolver off needs no numpy
