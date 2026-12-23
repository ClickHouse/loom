"""The chunks a redaction keeps for a live head are those `write_set_chunks` wrote for it:
`set_chunk_identities` of the value read back from its stored column, planned as far as
the chunks written for it."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from server.memory.app.set_chunks import (
    passage_identities,
    passages_cut,
    plan_set_chunks,
    set_chunk_identities,
)
from server.memory.store.rows import parse_memory_value, serialize_value
from server.settings import settings

_LONG = "\n\n".join(f"Paragraph {i}: the incident notes run on. " * 12 for i in range(40))


@pytest.mark.parametrize(
    "value", [_LONG, {"summary": _LONG, "tags": ["a", "b"]}], ids=["text", "object"]
)
def test_the_stored_value_names_the_chunks_written_for_it(value: Any) -> None:
    written = set_chunk_identities(value, "semantic", "k")
    assert written
    assert (
        set_chunk_identities(parse_memory_value(serialize_value(value)), "semantic", "k") == written
    )


def test_a_plan_reaches_the_chunks_written_under_a_higher_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redaction and search judge a live head's chunks by these identities: with the cap
    lowered since the head was written, a plan asked to reach its stored chunks names
    them all, and one asked for nothing more stops at today's cap."""
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 48)
    planned, _ = plan_set_chunks(_LONG, "semantic", "k")
    written = {(i, hashlib.sha256(c.encode()).hexdigest()) for i, (c, _s, _e) in enumerate(planned)}
    assert len(written) > 4
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 4)
    assert len(set_chunk_identities(_LONG, "semantic", "k")) == 4
    assert set_chunk_identities(_LONG, "semantic", "k", at_least=len(written)) == written


def test_a_removal_names_the_passages_written_under_a_higher_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delete of one version retires the chunks its value wrote: with the cap lowered
    since, the value is cut, and a plan asked to reach the key's stored chunks names every
    passage the higher cap wrote. A value today's cap chunks whole is not cut."""
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 48)
    written = passage_identities(_LONG, "semantic")
    assert len(written) > 4 and not passages_cut(_LONG, "semantic")
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 4)
    assert passages_cut(_LONG, "semantic")
    assert len(passage_identities(_LONG, "semantic")) == 4
    assert passage_identities(_LONG, "semantic", at_least=len(written)) == written
    assert not passages_cut("a short value", "semantic")
    assert not passages_cut(_LONG, "episodic")


@pytest.mark.parametrize("strict", [False, True])
async def test_a_delete_of_one_version_plans_its_chunks_to_the_key_s_reach(
    monkeypatch: pytest.MonkeyPatch, strict: bool
) -> None:
    """memory.delete_version (fail-open) and its carry (`strict`) both name the removed
    value's chunks, and those they put back, as far as the key's rows reach once today's
    cap cuts the value, and read no reach when it does not."""
    from types import SimpleNamespace

    import server.memory.store as memory_repo
    from server.memory.app import handlers
    from server.memory.app import set_chunks as set_chunks_mod

    reached: list[int] = []
    retired: list[int] = []
    put_back: list[int] = []

    async def reach(*_: Any, any_writer: bool = False, **__: Any) -> int:
        assert any_writer
        reached.append(48)
        return 48

    async def tombstone(row: Any, *, reach: int = 0, **_: Any) -> int:
        retired.append(reach)
        return 0

    async def restore(existing: Any, *, reach: int = 0, **_: Any) -> None:
        put_back.append(reach)

    monkeypatch.setattr(memory_repo, "set_chunk_count", reach)
    monkeypatch.setattr(set_chunks_mod, "tombstone_row_chunks", tombstone)
    monkeypatch.setattr(set_chunks_mod, "tombstone_row_chunks_fail_open", tombstone)
    monkeypatch.setattr(handlers, "_restore_newer_chunks", restore)
    monkeypatch.setattr(handlers, "get_client", lambda: None)
    monkeypatch.setattr(handlers, "request_scope", lambda: None)
    row = SimpleNamespace(
        org="o",
        namespace="n",
        agent="a",
        user_id="u",
        memory_key="k",
        value=_LONG,
        memory_type="semantic",
    )
    cut = {"version": 7, "op": "memory.delete_version", "only_its_own": True, "before": None}
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 48)
    await handlers._retire_chunks(row, strict=strict, **cut)
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 1)
    await handlers._retire_chunks(row, strict=strict, **cut)
    assert (reached, retired, put_back) == ([48], [0, 48], [0, 48])


async def test_a_copy_s_heads_name_the_chunks_another_agent_s_rows_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another agent's head of the key serves the value whose rows, written under a cap
    of 48 and stamped with that agent, the copy holds: `loom restore-carry` keeps every one
    of them under a cap of 4, counting the key's rows whoever wrote them."""
    import server.memory.store as memory_repo
    from server.memory.app.set_chunks import copy_heads_chunks

    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 48)
    written = set_chunk_identities(_LONG, "semantic", "k")
    monkeypatch.setattr(settings, "memory_set_chunk_max_chunks", 4)

    async def served(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"value": serialize_value(_LONG), "memory_type": "semantic"}]

    async def reach(*_: Any, any_writer: bool = False, **__: Any) -> int:
        return len(written) if any_writer else 0  # the rows are the other agent's

    monkeypatch.setattr(memory_repo, "served_key_rows", served)
    monkeypatch.setattr(memory_repo, "set_chunk_count", reach)
    assert await copy_heads_chunks(("o", "n", "a", "u", "-", "k"), None) == written
