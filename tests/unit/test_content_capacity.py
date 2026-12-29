"""The operator's status of the content shards (server/knowledge/app/content_capacity.py) and
its `loom doctor` line, with no stores: the orgs past a tenth of a shard's chunks while they
hold chunks on pooled shards, each shard's newest totals, a shard that does not answer, and
the doctor's grades. tests/integration/test_content_metering_pg.py reads a metered shard."""

from __future__ import annotations

from typing import Any

import pytest

from server.cli import doctor
from server.core import ch, content_directory, pg
from server.core.content_directory import REPLACED, Shard
from server.core.content_load import Load
from server.core.errors import BackendUnavailableError
from server.knowledge.app import content_capacity
from server.knowledge.app.content_capacity import OrgChunks
from server.settings import settings


@pytest.fixture(autouse=True)
def tenth(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shard of 1,000 chunks: an org goes dedicated past 100."""
    monkeypatch.setattr(settings, "content_shard_chunks", 1000)


def test_an_org_past_a_tenth_of_a_shard_with_chunks_on_pooled_shards_is_due() -> None:
    """Chunks sum over every shard, a dedicated one's too; an org at the tenth, or past it
    with none on a pooled shard, is not due; the most chunks first."""
    chunks = {
        1: {"acme": 60, "globex": 100, "initech": 30, "umbrella": 5},
        2: {"acme": 50, "initech": 200},
        3: {"hooli": 500},
        4: {"umbrella": 400},
    }
    assert content_capacity.dedicated_chunks() == 100
    assert content_capacity.due(chunks, pooled=[1, 2]) == [
        OrgChunks("umbrella", 405, 5),
        OrgChunks("initech", 230, 230),
        OrgChunks("acme", 110, 110),
    ]
    assert content_capacity.due({}, pooled=[1]) == []


def _shard(shard: int, kind: str = "pooled", org: str = "", state: str = "active") -> Shard:
    return Shard(shard, kind, org, f"w{shard}", f"db{shard}", state, 1 << 30)


@pytest.fixture
def shards(monkeypatch: pytest.MonkeyPatch) -> dict[int, Any]:
    """Shards 1 and 2 pooled, 3 dedicated to acme and 4 replaced; what each one's read
    answers, by shard, or the error it raises."""
    registered = {
        1: _shard(1),
        2: _shard(2),
        3: _shard(3, "dedicated", "acme"),
        4: _shard(4, state=REPLACED),
    }
    answers: dict[int, Any] = {
        1: (Load(10, 2, 3), {"acme": 80, "globex": 20}),
        2: BackendUnavailableError("shard 2 did not answer"),
        3: (Load(500), {"acme": 40}),
    }

    async def registry() -> content_directory._Registry:
        return content_directory._Registry(0, 0.0, registered, {})

    async def read(shard: Shard) -> Any:
        found = answers[shard.shard]
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_capacity, "_read", read)
    return answers


async def test_the_status_names_each_shard_its_load_and_the_orgs_due(
    shards: dict[int, Any],
) -> None:
    found = await content_capacity.status()
    assert [(s.shard, s.kind, s.org, s.load) for s in found.shards] == [
        (1, "pooled", "", Load(10, 2, 3)),
        (2, "pooled", "", None),
        (3, "dedicated", "acme", Load(500)),
    ]
    assert (found.dedicated_chunks, found.due, found.unread) == (
        100,
        [OrgChunks("acme", 120, 80)],
        [2],
    )
    as_dict: Any = found.as_dict()
    assert as_dict["shards"][0]["load"] == {
        "stored_bytes": 10,
        "written_bytes": 2,
        "search_cpu_us": 3,
    }
    assert as_dict["due"] == [{"org": "acme", "chunks": 120, "pooled_chunks": 80}]


async def test_the_findings_warn_of_each_org_due_and_each_shard_unread(
    shards: dict[int, Any],
) -> None:
    found = await content_capacity.findings()
    assert [grade for grade, _ in found] == ["WARN", "WARN"]
    assert "org acme holds 120 chunks" in found[0][1]
    assert "80 of them on pooled shards" in found[0][1]
    assert "loom content shard add --dedicated --org acme" in found[0][1]
    assert found[1][1].startswith("content shards 2 did not answer")
    shards[2] = (Load(), {})
    shards[1] = (Load(), {"acme": 10})
    assert await content_capacity.findings() == []


def _doctor_line(
    monkeypatch: pytest.MonkeyPatch, found: list[tuple[str, str]] | Exception
) -> list[tuple[str, str, str]]:
    closed: list[str] = []

    async def findings() -> list[tuple[str, str]]:
        if isinstance(found, Exception):
            raise found
        return found

    async def close_clients() -> None:
        closed.append("shards")

    async def close_pool() -> None:
        closed.append("pool")

    monkeypatch.setattr(content_capacity, "findings", findings)
    monkeypatch.setattr(ch, "disconnect_content_shard_clients", close_clients)
    monkeypatch.setattr(pg, "close_pool", close_pool)
    lines = doctor._content_capacity_checks()
    assert closed == (["shards", "pool"] if pg.enabled() else [])
    return lines


def test_the_doctor_line_warns_of_each_finding_and_passes_with_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    assert _doctor_line(monkeypatch, []) == [
        ("content_capacity", "PASS", "no org on pooled shards is past 100 chunks")
    ]
    lines = _doctor_line(monkeypatch, [("WARN", "org acme holds 120 chunks")])
    assert lines == [("content_capacity", "WARN", "org acme holds 120 chunks")]
    [(name, grade, detail)] = _doctor_line(monkeypatch, RuntimeError("no answer"))
    assert (name, grade, detail.startswith("not checked:")) == ("content_capacity", "WARN", True)


def test_the_doctor_line_is_absent_under_clickhouse_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    assert _doctor_line(monkeypatch, [("WARN", "never read")]) == []
