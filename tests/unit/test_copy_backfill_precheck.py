"""The precheck of the migration from which a document chunk's vector is stored once, in
its copy (`prechecks.copy_backfill_complete`): it refuses while a namespace that holds
chunk vectors of a model the copies are for has no `ready` copy of that model, an access
mirror's too, and lists no derived shadow."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.core.schema import prechecks
from server.core.vectors.index.domain import COPY_NAMESPACES
from server.knowledge.domain.vector_copy import VECTORS_IN_COPY_MIGRATION
from server.settings import settings

MIRROR = "acl-0123456789abcdef01234567"


class _CH:
    """The statements the precheck sends: the tables present, the `ready` copy rows, the
    models of the chunk vectors and, for each model, the namespaces whose live chunks
    hold one (`COPY_NAMESPACES`, which leaves out a derived shadow)."""

    def __init__(
        self,
        held: dict[str, list[tuple[str, str]]],
        ready: list[tuple[str, str, str]],
        *,
        tables: tuple[str, ...] = ("chunks", "chunk_vector_state"),
    ) -> None:
        self.held = held
        self.ready = ready
        self.tables = tables
        self.models_asked: list[str] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> Any:
        params = parameters or {}
        if "FROM system.tables" in sql:
            rows: list[tuple[Any, ...]] = [(t,) for t in self.tables if t in params["names"]]
        elif "JSONExtractString(detail, 'model')" in sql:
            rows = list(self.ready)
        elif sql == prechecks._CHUNK_MODELS:
            rows = [(model,) for model in sorted(self.held)]
        else:
            assert sql == f"SELECT org, namespace FROM ({COPY_NAMESPACES})", sql
            self.models_asked.append(params["model"])
            rows = list(self.held.get(params["model"], []))
        return SimpleNamespace(result_rows=rows)


@pytest.fixture(autouse=True)
def _model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_model", "m-2")


def test_the_precheck_is_the_migration_that_drops_the_vectors() -> None:
    [path] = MIGRATIONS_DIR.glob(f"{VECTORS_IN_COPY_MIGRATION:03d}_*.sql")
    name = path.name.split("_", 1)[1]
    assert prechecks.PRECHECKS[name] is prechecks.copy_backfill_complete


def test_a_mirror_with_no_ready_copy_refuses_the_run() -> None:
    """An access mirror keeps its chunks' vectors, and every read of them is its copy's
    from this migration on: one with no `ready` copy refuses, named in the refusal."""
    ch = _CH({"m-2": [("acme", "docs"), ("acme", MIRROR)]}, [("acme", "docs", "m-2")])
    with pytest.raises(RuntimeError, match="the copies of 1 of 2 namespaces") as refused:
        prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert MIRROR in str(refused.value) and "'docs'" not in str(refused.value)


def test_every_ready_copy_passes() -> None:
    held = {"m-2": [("acme", "docs"), ("acme", MIRROR)]}
    ready = [("acme", "docs", "m-2"), ("acme", MIRROR, "m-2")]
    ch = _CH(held, ready)
    prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert ch.models_asked == ["m-2"]


def test_the_models_are_the_ready_rows_and_the_environments() -> None:
    """A model no `ready` row names and the environment does not serve is not asked
    about: its chunks are the leftover of an earlier model."""
    held = {"m-1": [("acme", "old")], "m-2": [("acme", "docs")], "m-3": [("acme", "new")]}
    ch = _CH(held, [("acme", "docs", "m-2"), ("acme", "gone", "m-3")])
    with pytest.raises(RuntimeError, match="the copies of 1 of 2 namespaces"):
        prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert ch.models_asked == ["m-2", "m-3"]


def test_with_no_ready_copy_every_model_of_the_chunks_is_asked_about() -> None:
    ch = _CH({"m-1": [("acme", "docs")]}, [])
    with pytest.raises(RuntimeError, match="the copies of 1 of 1 namespaces"):
        prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert ch.models_asked == ["m-1"]


def test_a_dry_run_against_a_new_server_passes() -> None:
    ch = _CH({"m-2": [("acme", "docs")]}, [], tables=("chunks",))
    prechecks.copy_backfill_complete(ch)  # type: ignore[arg-type]
    assert ch.models_asked == []
