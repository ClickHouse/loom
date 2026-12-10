"""One vector index engine for any source table (`server/core/vectors/index`): the
document index runs on it with the statements it sent before the engine existed.

A defect these fail on: a state statement or a chunk statement that changed in the
move, a knowledge store that no longer gives the build a statement it calls, a core
function that reaches a plane by an import instead of the spec, the store and the
hooks, a cap or min-rows setting read under a name the spec does not give, a state
statement sent while the index is turned off, a cache check that counts the graphs of
one index table only, and a core module that imports a plane.
"""

from __future__ import annotations

import ast
import inspect
import json
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

import pytest

from server.core.vectors.index import build, state
from server.core.vectors.index import domain as vi
from server.knowledge.app import vector_index_build
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_index as repo
from server.settings import Settings, settings

ROOT = Path(__file__).resolve().parents[2]
# The statements as main sent them before the engine existed, captured from the
# knowledge store's constants of that tree. A changed statement is a reviewed change.
FIXTURE = Path(__file__).parent / "fixtures" / "vector_index_sql.json"
MAIN = json.loads(FIXTURE.read_text())

OTHER = replace(
    DOCUMENT_INDEX,
    index_table="loom.other_vectors",
    state_table="loom.other_vector_state",
    source_table="loom.others",
    worker="other_vector_index",
)


def test_every_state_statement_is_the_one_main_sent() -> None:
    assert state.sql(DOCUMENT_INDEX)._asdict() == MAIN["state"]


def test_every_chunk_statement_is_the_one_main_sent() -> None:
    chunks = dict(MAIN["chunks"])
    assert build.INDEX_CACHE == chunks.pop("INDEX_CACHE")
    assert {name: getattr(repo, name) for name in chunks} == chunks


def test_another_spec_renders_its_own_state_table() -> None:
    statements = state.sql(OTHER)
    for name, text in statements._asdict().items():
        assert "loom.chunk_vector_state" not in text, name
        assert "loom.other_vector_state" in text, name


def _protocol_members() -> set[str]:
    return {
        name
        for name, value in vars(build.IndexStore).items()
        if not name.startswith("_") and inspect.isfunction(value)
    }


def test_the_knowledge_store_is_the_builds_index_store() -> None:
    members = _protocol_members()
    assert {"fill", "missing", "counts", "batch_end", "sample", "orphans", "worn"} <= members
    for name in members:
        assert callable(getattr(repo, name, None)), name
        wanted = inspect.signature(getattr(build.IndexStore, name))
        given = inspect.signature(getattr(repo, name))
        for param in list(wanted.parameters)[1:]:  # past `self`
            assert param in given.parameters, (name, param)
    assert vector_index_build.DOCUMENTS.store is repo
    assert repo.batch_rows() > 0 and repo.spare_keys() > 0
    assert repo.parse_key(["doc://a", 1, 2]) == ("doc://a", 1, 2)


def test_core_takes_the_spec_the_store_and_the_hooks() -> None:
    assert [f.name for f in fields(build.Plane)] == ["spec", "store", "hooks"]
    assert [f.name for f in fields(build.BuildHooks)] == [
        "drop",
        "delete_build_row",
        "model",
        "check_stop",
        "note_failure",
        "resume_cursor",
        "set_cursor",
        "index_specs",
    ]
    for fn in (build.run_once, build.turn_off, build.disable, build.sweep, build.read_pass):
        assert next(iter(inspect.signature(fn).parameters)) == "plane", fn.__name__
    for name, fn in vars(state).items():
        if inspect.iscoroutinefunction(fn) and fn.__module__ == state.__name__:
            assert next(iter(inspect.signature(fn).parameters)) == "spec", name
    plane = vector_index_build.DOCUMENTS
    assert plane.spec is DOCUMENT_INDEX and plane.hooks.index_specs == (DOCUMENT_INDEX,)
    assert DOCUMENT_INDEX.actor == "process:knowledge-vector-index"
    assert vector_index_build.WORKER == DOCUMENT_INDEX.worker


def test_core_reads_the_settings_the_spec_names(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = Settings.model_fields
    assert DOCUMENT_INDEX.cap_setting in catalog
    assert DOCUMENT_INDEX.min_rows_setting in catalog
    monkeypatch.setattr(settings, DOCUMENT_INDEX.cap_setting, 7)
    monkeypatch.setattr(settings, DOCUMENT_INDEX.min_rows_setting, 1234)
    assert state.cap(DOCUMENT_INDEX) == 7 and not state.disabled(DOCUMENT_INDEX)
    assert state.min_rows(DOCUMENT_INDEX) == 1234
    other = replace(OTHER, cap_setting="embedding_dim", min_rows_setting="embedding_dim")
    assert state.cap(other) == state.min_rows(other) == settings.embedding_dim
    monkeypatch.setattr(settings, DOCUMENT_INDEX.cap_setting, 0)
    assert state.disabled(DOCUMENT_INDEX)


class _Recorder:
    """A client that records every statement and answers no row."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        self.sent.append(sql)
        return []

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> dict[str, Any] | None:
        self.sent.append(sql)
        return None


async def test_a_turned_off_index_sends_no_state_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _Recorder()
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(settings, DOCUMENT_INDEX.cap_setting, 0)
    assert await state.indexed_namespaces(DOCUMENT_INDEX, "o") == frozenset()
    assert await state.index_width(DOCUMENT_INDEX, "o") == 0
    assert ch.sent == []
    monkeypatch.setattr(settings, DOCUMENT_INDEX.cap_setting, 4)
    assert await state.indexed_namespaces(DOCUMENT_INDEX, "o") == frozenset()
    assert ch.sent == [state.sql(DOCUMENT_INDEX).state]


def _ready(org: str, namespace: str, graph_bytes: int) -> vi.IndexState:
    return vi.index_state(
        {
            "org": org,
            "namespace": namespace,
            "method": vi.HNSW,
            "build": vi.READY,
            "build_detail": json.dumps({"graph_bytes": graph_bytes}),
        }
    )


async def test_the_cache_check_counts_the_graphs_of_every_spec_the_hooks_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def below(ch: Any, migration: int) -> tuple[int, bool]:
        return 1 << 40, False

    async def declared_width(spec: vi.IndexSpec, **kw: Any) -> int:
        return 4

    async def build_states(spec: vi.IndexSpec, **kw: Any) -> list[vi.IndexState]:
        assert spec == OTHER  # the plane's own states come from its pass
        return [_ready("o", "docs", 300)]

    monkeypatch.setattr(build.instances, "read_below", below)
    monkeypatch.setattr(state, "declared_width", declared_width)
    monkeypatch.setattr(state, "build_states", build_states)
    monkeypatch.setattr(build, "get_client", lambda: object())
    plane = vector_index_build.DOCUMENTS
    hooks = replace(plane.hooks, index_specs=(DOCUMENT_INDEX, OTHER), model=lambda: "m")
    env = await build.read_pass(replace(plane, hooks=hooks), [_ready("o", "docs", 200)])
    assert env.ready_graphs == {
        ("loom.chunk_vectors", "o", "docs"): 200,
        ("loom.other_vectors", "o", "docs"): 300,
    }
    # The knowledge plane declares its own index alone.
    alone = await build.read_pass(plane, [_ready("o", "docs", 200)])
    assert alone.ready_graphs == {("loom.chunk_vectors", "o", "docs"): 200}


def test_the_engine_imports_only_core_and_settings() -> None:
    for path in sorted((ROOT / "server/core/vectors/index").glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            else:
                continue
            for name in names:
                if name.startswith("server."):
                    assert name.startswith(("server.core", "server.settings")), (path, name)
