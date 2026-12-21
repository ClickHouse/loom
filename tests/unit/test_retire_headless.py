"""What `loom restore-carry apply` retires of a deleted key a restored copy holds no row
of (`handlers.retire_headless`): the rows `_retire_derived` retires that a backup which
copied loom.memory before the key was written holds, counted without writing in a dry run."""

from __future__ import annotations

from typing import Any

import pytest

import server.memory.store as memory_repo
from server.memory.app import handlers, set_chunks

KEY = ("acme", "shop", "a", "u", "-", "k")


@pytest.fixture
def copy(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The copy's rows derived from the key, and every write asked for."""
    held: dict[str, Any] = {"versions": [], "chunks": 0, "records": 0, "runs": 0, "writes": []}

    async def live(keys: list[Any], **_: Any) -> list[dict[str, Any]]:
        assert keys == [KEY]
        return [{"version": v} for v in held["versions"]]

    async def heads_chunks(key: Any, head: Any) -> frozenset[tuple[int, str]]:
        assert key == KEY and head is None
        return frozenset({(0, "kept")})

    async def chunks(*, apply: bool, keep: Any, user_id: str, **_: Any) -> int:
        assert keep == frozenset({(0, "kept")}) and user_id == "u"
        if apply:
            held["writes"].append("chunks")
        return int(held["chunks"])

    async def records(org: str, ns: str, keys: list[str], *, schema: str, **_: Any) -> int:
        assert (org, ns, keys) == ("acme", "shop", ["k"])
        return int(held["records"])

    async def runs(org: str, ns: str, key: str, **_: Any) -> int:
        return int(held["runs"])

    def write(name: str) -> Any:
        async def written(*args: Any, **kwargs: Any) -> None:
            held["writes"].append((name, kwargs.get("version")))

        return written

    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(memory_repo, "live_rows_for_keys", live)
    monkeypatch.setattr(set_chunks, "copy_heads_chunks", heads_chunks)
    monkeypatch.setattr(set_chunks, "tombstone_set_chunks", chunks)
    monkeypatch.setattr(memory_repo, "kind_records_to_tombstone", records)
    monkeypatch.setattr(memory_repo, "procedure_runs_held", runs)
    monkeypatch.setattr(memory_repo, "tombstone_embeddings_for_key", write("vectors"))
    monkeypatch.setattr(memory_repo, "tombstone_kind_records", write("records"))
    monkeypatch.setattr(memory_repo, "delete_procedure_runs_by_key", write("runs"))
    return held


@pytest.mark.parametrize("apply", [False, True])
async def test_the_search_rows_below_the_tombstone_and_the_stale_chunks_go(
    copy: dict[str, Any], apply: bool
) -> None:
    """A search row below the delete's tombstone and a chunk no live head of the copy
    writes are retired; a dry run counts them and writes nothing."""
    copy |= {"versions": [3, 12], "chunks": 2}
    assert await handlers.retire_headless(KEY, "semantic", version=10, apply=apply)
    assert copy["writes"] == ([("vectors", 10), "chunks"] if apply else [])


async def test_a_later_write_s_search_row_stays(copy: dict[str, Any]) -> None:
    copy["versions"] = [10, 12]
    assert not await handlers.retire_headless(KEY, "semantic", version=10, apply=True)
    assert copy["writes"] == []


@pytest.mark.parametrize(
    ("memory_type", "field", "write"),
    [("decision", "records", ("records", 10)), ("procedural", "runs", ("runs", None))],
)
async def test_a_kind_s_records_and_a_procedure_s_runs_go_by_the_type(
    copy: dict[str, Any], memory_type: str, field: str, write: tuple[str, Any]
) -> None:
    """A kind's active records and a procedure's runs are read by the tombstone's type,
    and only for it: a memory of another type holds none."""
    copy[field] = 1
    assert not await handlers.retire_headless(KEY, "semantic", version=10, apply=True)
    assert await handlers.retire_headless(KEY, memory_type, version=10, apply=False)
    assert copy["writes"] == []
    assert await handlers.retire_headless(KEY, memory_type, version=10, apply=True)
    assert copy["writes"] == [write]
