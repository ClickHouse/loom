"""A head read leaves `value_json` unread. Reading that JSON column costs every dynamic path
of each granule the read touches, whatever the row holds, so the procedure fields
(`sql.PROCEDURE_GUIDANCE_FIELDS`) are read apart, by the readers that decide a procedure's
guidance, for the procedures alone."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core import label_scope, pg
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app import for_file as mff
from server.memory.app.search import guidance
from server.memory.app.use_guidance import procedure_status_for_row
from server.memory.store import code_plane_reads, reads
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.test_search_use_guidance import _INPUT as SG_INPUT
from tests.unit.test_search_use_guidance import _KEY as SG_KEY
from tests.unit.test_search_use_guidance import _head as sg_head
from tests.unit.test_search_use_guidance import _hit as sg_hit

pytestmark = pytest.mark.asyncio

QUARANTINED = '{"quarantined": {}}'


def _key(name: str) -> tuple[str, str, str, str, str, str]:
    return ("o", "n", "a", "-", "-", name)


def _identity(name: str) -> dict[str, str]:
    return {"namespace": "n", "agent": "a", "user_id": "-", "session_id": "-", "memory_key": name}


def _row(name: str, memory_type: str, **over: Any) -> dict[str, Any]:
    return _identity(name) | {
        "memory_type": memory_type,
        "version": 1,
        "status": "active",
        "tags": [],
        "files": [],
        **over,
    }


async def test_guidance_heads_read_no_value_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """The head read, a procedure's head among them, sends one statement, which names no
    `value_json`."""
    statements: list[str] = []

    async def sliced(_ch: Any, sql: str, params: dict[str, Any], name: str) -> list[dict[str, Any]]:
        statements.append(sql)
        return [
            {"org": "o", **_identity(key[5]), "memory_type": "procedural", "version": 1}
            for key in params[name]
        ]

    monkeypatch.setattr(reads, "query_all_sliced", sliced)

    await reads.guidance_heads([_key("k-procedure")])

    assert len(statements) == 1 and "value_json" not in statements[0]


def _search_hit(memory_type: str, name: str) -> _MemorySearchHit:
    hit = sg_hit()
    hit.memory_key, hit.memory_type = name, memory_type
    return hit


def _search_key(name: str) -> tuple[str, ...]:
    return (*SG_KEY[:-1], name)


async def test_search_reads_procedure_fields_for_its_procedural_hits_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A semantic hit and a procedure: the procedure's fields are read for its key alone, at
    the version its head read found, and its guidance reads the quarantine from them."""
    asked: list[dict[tuple[str, ...], int]] = []

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {key: sg_head(version=42) for key in keys}

    async def fields(versions: dict[tuple[str, ...], int]) -> dict[tuple[str, ...], str]:
        asked.append(versions)
        return dict.fromkeys(versions, QUARANTINED)

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "procedure_fields", fields)
    plain, procedure = _search_hit("semantic", "k-plain"), _search_hit("procedural", "k-proc")

    await guidance.attach_search_guidance(SG_INPUT, [plain, procedure])

    assert asked == [{_search_key("k-proc"): 42}]
    assert procedure.use_guidance is not None
    assert procedure.use_guidance.lifecycle.procedure_status == "quarantined"
    assert plain.use_guidance is not None
    assert plain.use_guidance.lifecycle.procedure_status == "not_applicable"


async def test_a_search_under_postgres_reads_no_procedure_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The heads Postgres serves carry the procedure fields: no ClickHouse read is sent."""

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {key: sg_head(version=42, procedure_fields=QUARANTINED) for key in keys}

    async def fields(versions: dict[tuple[str, ...], int]) -> dict[tuple[str, ...], str]:
        raise AssertionError("read under Postgres")

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "procedure_fields", fields)
    monkeypatch.setattr(guidance.pg, "enabled", lambda: True)
    procedure = _search_hit("procedural", "k-proc")

    await guidance.attach_search_guidance(SG_INPUT, [procedure])

    assert procedure.use_guidance is not None
    assert procedure.use_guidance.lifecycle.procedure_status == "quarantined"


async def test_procedure_fields_of_a_head_that_moved_on_are_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revision that lands between the row read and the fields read: the fields are the
    new revision's, so the row's procedure status is unknown, not the new revision's
    lifecycle on the old revision's content, nor its displayed value's."""

    async def sliced(_ch: Any, sql: str, params: dict[str, Any], name: str) -> list[dict[str, Any]]:
        if "procedure_fields" not in sql:
            return []
        moved = {"k-moved": 2}
        return [
            {
                "org": "o",
                **_identity(key[5]),
                "version": moved.get(key[5], 1),
                "procedure_fields": QUARANTINED,
            }
            for key in params[name]
        ]

    monkeypatch.setattr(reads, "query_all_sliced", sliced)
    held = _row("k-held", "procedural")
    moved = _row("k-moved", "procedural", value=QUARANTINED)

    await mff.guided_file_rows("o", [held, moved])

    assert held["use_guidance"].lifecycle.procedure_status == "quarantined"
    assert moved["use_guidance"].lifecycle.procedure_status == "unknown"


async def test_file_rows_match_a_version_that_reached_the_row_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A UInt64 can reach a row as text: its fields still match the revision it names."""

    async def sliced(_ch: Any, sql: str, params: dict[str, Any], name: str) -> list[dict[str, Any]]:
        if "procedure_fields" not in sql:
            return []
        return [{"org": "o", **_identity("k"), "version": 2, "procedure_fields": QUARANTINED}]

    monkeypatch.setattr(reads, "query_all_sliced", sliced)
    row = _row("k", "procedural", version="2")

    await mff.guided_file_rows("o", [row])

    assert row["use_guidance"].lifecycle.procedure_status == "quarantined"


async def test_file_rows_read_procedure_fields_for_each_procedure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A procedure whose value was cut, one read whole and a code lesson's procedure, which
    holds an excerpt and no value, are the keys read: the file projection's `value` is a
    display column, not the stored body. A semantic row is not read. Each procedure's
    guidance reads the quarantine from its fields."""
    asked: list[dict[tuple[str, ...], int]] = []

    async def fields(versions: dict[tuple[str, ...], int]) -> dict[tuple[str, ...], str]:
        asked.append(versions)
        return dict.fromkeys(versions, QUARANTINED)

    monkeypatch.setattr(reads, "procedure_fields", fields)

    cut = _row("cut", "procedural", value='{"description": "pre', value_truncated=True, version=3)
    whole = _row("whole", "procedural", value="Deploy: run the release steps.")
    lesson = _row("lesson", "procedural", excerpt="a preview")
    plain = _row("plain", "semantic", value='"x"', value_truncated=True)

    await mff.guided_file_rows("o", [cut, whole, lesson, plain])

    # Each at the version its row holds.
    assert asked == [{_key("cut"): 3, _key("whole"): 1, _key("lesson"): 1}]
    assert [r["use_guidance"].next_step for r in (cut, whole, lesson)] == ["inspect_only"] * 3


@pytest.mark.parametrize("fails", ["raises", "outlasts the bound"])
async def test_a_search_whose_fields_read_fails_serves_its_hits_unknown(
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    """A fields read that fails, or runs past the guidance reads' bound, keeps the hit and
    its head: the procedure's status is unknown and the degradation is noted."""

    async def heads(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], dict[str, Any]]:
        return {key: sg_head(version=42) for key in keys}

    async def fields(versions: dict[tuple[str, ...], int]) -> dict[tuple[str, ...], str]:
        if fails == "raises":
            raise RuntimeError("memory table down")
        await asyncio.sleep(5)
        return dict.fromkeys(versions, QUARANTINED)

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    monkeypatch.setattr(guidance, "procedure_fields", fields)
    procedure = _search_hit("procedural", "k-proc")
    degradations.begin()

    kept = await guidance.attach_search_guidance(SG_INPUT, [procedure], timeout_s=0.05)

    assert kept == [procedure]
    assert procedure.use_guidance is not None
    assert procedure.use_guidance.lifecycle.procedure_status == "unknown"
    assert procedure.use_guidance.review == "human"  # read from the head
    assert any(
        n.startswith("use_guidance: procedure_state_unknown") for n in degradations.current()
    )


async def test_an_unread_procedure_is_unknown_and_noted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed procedure-fields read leaves the procedure's status unknown, not read from
    the displayed value, and notes the degradation; the rows are still served."""

    async def sliced(_ch: Any, sql: str, _params: Any, _name: str) -> list[dict[str, Any]]:
        if "procedure_fields" in sql:
            raise RuntimeError("memory table down")
        return []

    monkeypatch.setattr(reads, "query_all_sliced", sliced)
    whole = _row("whole", "procedural", value=QUARANTINED)
    degradations.begin()

    await mff.guided_file_rows("o", [whole])

    assert whole["procedure_fields"] == ""
    assert procedure_status_for_row(whole) == "unknown"
    assert any(
        n.startswith("use_guidance: procedure_state_unknown") for n in degradations.current()
    )


async def test_file_rows_read_no_procedure_fields_under_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres the merged head carries the fields, so the row's guidance reads them
    and no ClickHouse read of them is sent."""

    async def fields(_versions: dict[tuple[str, ...], int]) -> dict[tuple[str, ...], str]:
        raise AssertionError("read under Postgres")

    monkeypatch.setattr(reads, "procedure_fields", fields)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    row = _row("whole", "procedural", procedure_fields=QUARANTINED)

    await mff.guided_file_rows("o", [row])

    assert row["use_guidance"].next_step == "inspect_only"


async def test_the_file_and_lesson_reads_name_no_value_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.for_file's statement and a code read's lesson statement read no
    `value_json`."""
    assert "value_json" not in mff._select("1")
    seen: list[str] = []

    async def sliced(_ch: Any, sql: str, _params: Any, _name: str) -> list[dict[str, Any]]:
        seen.append(sql)
        return []

    async def where(_params: Any, *, org: str, targets: Any) -> str:
        return "1"

    monkeypatch.setattr(code_plane_reads, "query_all_sliced", sliced)
    monkeypatch.setattr(label_scope, "where", where)

    await code_plane_reads.served_excerpts(
        "o", ["n"], [("n", "a", "-", "-", "k", "00000000-0000-0000-0000-000000000001")], limit=3
    )

    assert len(seen) == 1 and "value_json" not in seen[0]


def _version(name: str, version: int, value: str, memory_type: str = "procedural") -> str:
    """One version of `name` in `loom.memory`."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_type, value, version) VALUES ('o', 'n', 'a', '-', '-', '{name}',"
        f" '{memory_type}', '{value}', {version})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_fields_read_runs_on_clickhouse_at_the_version_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On ClickHouse a key read at its head's version gets that version's fields, a head
    that holds no procedure gets '', and a key whose head moved past the version asked for
    gets none."""
    ch = LocalCH(
        ddl("memory"),
        _version("held", 1, QUARANTINED),
        _version("moved", 1, QUARANTINED),
        _version("moved", 2, '{"steps": []}'),
        _version("fact", 1, "plain", memory_type="semantic"),
    )
    monkeypatch.setattr(reads, "_default_client", lambda: ch)

    fields = await reads.procedure_fields({_key("held"): 1, _key("moved"): 1, _key("fact"): 1})

    assert set(fields) == {_key("held"), _key("fact")}
    assert json.loads(fields[_key("held")])["quarantined"] == {}
    assert fields[_key("fact")] == ""
