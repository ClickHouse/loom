"""The operator's status of the content shards (server/knowledge/app/content_capacity.py) and
its `loom doctor` line, with no stores: the orgs past a tenth of a shard's chunks while they
hold chunks on pooled shards, those with dedicated shards left out of the doctor's line,
the namespaces past a shard's chunks on one shard, the pooled shards or an org's dedicated
ones with no shard that placement draws from under its target size, the shards that
placement leaves out for totals behind the newest in their set, each shard's recorded
totals, a shard that does not answer, and the doctor's grades.
tests/integration/test_content_metering_pg.py reads a metered shard."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.cli import doctor
from server.core import ch, content_directory, pg
from server.core.content_directory import REPLACED, Shard
from server.core.content_load import Load
from server.core.errors import BackendUnavailableError
from server.knowledge.app import content_capacity
from server.knowledge.app.content_capacity import NamespaceChunks, OrgChunks, ShardStatus
from server.settings import settings

HOUR = datetime(2001, 2, 3, 4, tzinfo=UTC)


@pytest.fixture(autouse=True)
def tenth(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shard of 1,000 chunks: an org goes dedicated past 100."""
    monkeypatch.setattr(settings, "content_shard_chunks", 1000)


def _shard(shard: int, kind: str = "pooled", org: str = "", state: str = "active") -> Shard:
    return Shard(shard, kind, org, f"w{shard}", f"db{shard}", state, 1 << 30)


def test_an_org_past_a_tenth_of_a_shard_with_chunks_on_pooled_shards_is_due() -> None:
    """Chunks sum over every shard, a dedicated one's too; an org at the tenth, or past it
    with none on a pooled shard, is not due; each names its active dedicated shards; the
    most chunks first."""
    chunks = {
        1: {"acme": 60, "globex": 100, "initech": 30, "umbrella": 5},
        2: {"acme": 50, "initech": 200},
        3: {"hooli": 500},
        4: {"umbrella": 400},
    }
    shards = [
        _shard(1),
        _shard(2),
        _shard(3, "dedicated", "hooli"),
        _shard(4, "dedicated", "umbrella"),
        _shard(5, "dedicated", "acme", state="closed"),
    ]
    assert content_capacity.dedicated_chunks() == 100
    assert content_capacity.due(chunks, shards) == [
        OrgChunks("umbrella", 405, 5, 1),
        OrgChunks("initech", 230, 230, 0),
        OrgChunks("acme", 110, 110, 0),
    ]
    assert content_capacity.due({}, shards) == []


def test_a_namespace_past_a_shards_chunks_on_one_shard_spreads() -> None:
    """By each shard's chunks of it: one past a shard's on two shards together but on
    neither alone is not named, nor one at a shard's; the most chunks first."""
    chunks = {
        1: {("acme", "docs"): 1001, ("acme", "wiki"): 600, ("initech", "all"): 1000},
        2: {("acme", "wiki"): 600, ("globex", "big"): 5000},
    }
    assert content_capacity.spread(chunks) == [
        NamespaceChunks("globex", "big", 2, 5000),
        NamespaceChunks("acme", "docs", 1, 1001),
    ]
    assert content_capacity.spread({}) == []


def _status(
    shard: int, load: Load | None, kind: str = "pooled", org: str = "", state: str = "active"
) -> ShardStatus:
    return ShardStatus(shard, kind, org, f"w{shard}", f"db{shard}", state, 100, load)


def test_a_set_of_shards_with_none_placement_draws_from_under_its_target_is_full() -> None:
    """The pooled shards, '' when full, and each org's dedicated ones, by the rule placement
    draws by: a shard never metered has room, and a closed one or one whose totals trail
    the newest in its set by more than an hour does not count. Each active shard left out
    that way is stale; a closed one is not, and neither is one behind only another set's
    newer record."""
    over, under = Load(HOUR, stored_bytes=100), Load(HOUR, stored_bytes=99)
    behind = Load(HOUR - timedelta(hours=2), stored_bytes=1)
    shards = [
        _status(1, over),
        _status(2, under),
        _status(3, over, "dedicated", "acme"),
        _status(4, behind, "dedicated", "acme"),
        _status(5, behind, "dedicated", "acme", state="closed"),
        _status(6, over, "dedicated", "hooli"),
        _status(7, None, "dedicated", "hooli"),
        _status(8, behind, "dedicated", "initech"),
    ]
    assert content_capacity.full(shards) == ["acme"]
    assert content_capacity.stale(shards) == [4]
    shards[1] = _status(2, over)
    assert content_capacity.full(shards) == ["", "acme"]
    # The pooled shard under its target, but three hours behind: placement leaves it out,
    # so the set is full and the shard stale.
    shards[1] = _status(2, Load(HOUR - timedelta(hours=3), stored_bytes=1))
    assert content_capacity.full(shards) == ["", "acme"]
    assert content_capacity.stale(shards) == [2, 4]
    assert (content_capacity.full([]), content_capacity.stale([])) == ([], [])


@pytest.fixture
def shards(monkeypatch: pytest.MonkeyPatch) -> dict[int, Any]:
    """Shards 1 and 2 pooled, 3 dedicated to acme and 4 replaced, with the totals recorded
    on 1 and 3; each namespace's chunks a shard's read answers, by shard, or the error it
    raises."""
    registered = {
        1: _shard(1),
        2: _shard(2),
        3: _shard(3, "dedicated", "acme"),
        4: _shard(4, state=REPLACED),
    }
    answers: dict[int, Any] = {
        1: {("acme", "a"): 50, ("acme", "b"): 30, ("globex", "g"): 20, ("initech", "i"): 150},
        2: BackendUnavailableError("shard 2 did not answer"),
        3: {("acme", "a"): 40},
    }

    async def registry() -> content_directory._Registry:
        return content_directory._Registry(0, 0.0, registered, {})

    async def loads() -> dict[int, Load]:
        return {1: Load(HOUR, 10, 2, 3), 3: Load(HOUR, 500), 4: Load(HOUR, 9)}

    async def namespace_chunks(shard: Shard) -> Any:
        found = answers[shard.shard]
        if isinstance(found, Exception):
            raise found
        return found

    monkeypatch.setattr(content_directory, "registry", registry)
    monkeypatch.setattr(content_directory, "loads", loads)
    monkeypatch.setattr(content_capacity, "_namespace_chunks", namespace_chunks)
    return answers


async def test_the_status_names_each_shard_its_load_and_the_orgs_due(
    shards: dict[int, Any],
) -> None:
    found = await content_capacity.status()
    assert [(s.shard, s.kind, s.org, s.load) for s in found.shards] == [
        (1, "pooled", "", Load(HOUR, 10, 2, 3)),
        (2, "pooled", "", None),
        (3, "dedicated", "acme", Load(HOUR, 500)),
    ]
    assert (
        found.dedicated_chunks,
        found.due,
        found.spread,
        found.pooled_full,
        found.full,
        found.stale,
        found.unread,
    ) == (
        100,
        [OrgChunks("initech", 150, 150, 0), OrgChunks("acme", 120, 80, 1)],
        [],
        False,
        [],
        [],
        [2],
    )
    as_dict: Any = found.as_dict()
    assert (as_dict["pooled_full"], as_dict["full"], as_dict["stale"]) == (False, [], [])
    assert as_dict["shards"][0]["load"] == {
        "hour": HOUR,
        "stored_bytes": 10,
        "written_bytes": 2,
        "search_cpu_us": 3,
    }
    assert as_dict["due"][1] == {
        "org": "acme",
        "chunks": 120,
        "pooled_chunks": 80,
        "dedicated_shards": 1,
    }


async def _texts() -> list[str]:
    """The findings' texts, each graded WARN."""
    found = await content_capacity.findings()
    assert {grade for grade, _ in found} <= {"WARN"}
    return [text for _, text in found]


async def test_the_findings_warn_of_each_org_due_with_no_dedicated_shard_and_each_unread(
    shards: dict[int, Any],
) -> None:
    """acme, past the tenth with dedicated shard 3, is left out: its new namespaces start
    there."""
    found = await _texts()
    assert len(found) == 2
    assert "org initech holds 150 chunks" in found[0]
    assert "150 of them on pooled shards" in found[0]
    assert "loom content shard add --dedicated --org initech" in found[0]
    assert found[1].startswith("content shards 2 did not answer")
    shards[2] = {}
    shards[1] = {("initech", "i"): 10}
    assert await _texts() == []


async def test_the_findings_warn_of_each_namespace_past_a_shards_chunks(
    shards: dict[int, Any],
) -> None:
    """acme/a, with 1,500 chunks on its dedicated shard, spreads over shards."""
    shards[1], shards[2], shards[3] = {}, {}, {("acme", "a"): 1500}
    [line] = await _texts()
    assert line.startswith("namespace acme/a holds 1500 chunks on shard 3, more than a shard")
    assert "loom content move --namespace acme/a --buckets <first>-<last>" in line


async def test_the_findings_warn_of_each_set_of_shards_all_past_their_target(
    shards: dict[int, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """acme's one dedicated shard, and then the pooled shards, past their target: placement
    fills them anyway, so each set needs another shard."""
    shards[1], shards[2] = {}, {}

    async def loads() -> dict[int, Load]:
        return {1: Load(HOUR, 1 << 30), 3: Load(HOUR, 1 << 30)}

    monkeypatch.setattr(content_directory, "loads", loads)
    [line] = await _texts()
    assert line.startswith(
        "none of the dedicated shards of org acme that placement draws from is under its "
        "target size"
    )
    assert "loom content shard add --dedicated --org acme" in line

    async def full() -> dict[int, Load]:
        return {1: Load(HOUR, 1 << 30), 2: Load(HOUR, 1 << 31), 3: Load(HOUR, 1 << 30)}

    monkeypatch.setattr(content_directory, "loads", full)
    pooled, dedicated = await _texts()
    assert pooled.startswith("no pooled shard that placement draws from is under its target size")
    assert pooled.endswith("add one (`loom content shard add`)")
    assert dedicated.startswith("none of the dedicated shards of org acme")


async def test_the_findings_name_a_shard_placement_leaves_out_for_totals_behind(
    shards: dict[int, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pooled shard 2 answers, at 1 byte of its target, but its totals are three hours
    behind shard 1's: placement leaves it out, so the doctor names it with the hour of its
    totals, beside the full pooled set while shard 1 is past its target, and alone once
    shard 1 has room."""
    shards[1], shards[2] = {}, {}
    behind = Load(HOUR - timedelta(hours=3), 1)

    async def loads() -> dict[int, Load]:
        return {1: Load(HOUR, 1 << 30), 2: behind, 3: Load(HOUR, 1)}

    monkeypatch.setattr(content_directory, "loads", loads)
    found = await content_capacity.status()
    assert (found.pooled_full, found.full, found.stale, found.unread) == (True, [], [2], [])
    pooled, left_out = await _texts()
    assert pooled.startswith("no pooled shard that placement draws from is under its target size")
    assert left_out == (
        "content shard 2's totals are from 2001-02-03 01:00 UTC, more than an hour behind "
        "the newest in its set: placement leaves it out until the metering worker records "
        "it again"
    )

    async def room() -> dict[int, Load]:
        return {1: Load(HOUR, 1), 2: behind, 3: Load(HOUR, 1)}

    monkeypatch.setattr(content_directory, "loads", room)
    assert await content_capacity.findings() == [("WARN", left_out)]


def _doctor_line(
    monkeypatch: pytest.MonkeyPatch,
    found: list[tuple[str, str]] | Exception,
    failing_closes: tuple[str, ...] = (),
    sleeps: dict[str, float] | None = None,
    cut: list[str] | None = None,
) -> list[tuple[str, str, str]]:
    """The content_capacity line read from `found`, each close in `failing_closes`
    ("shards", "pool") raising once it ran, and the read or close named in `sleeps`
    ("read", "shards", "pool") first sleeping that many seconds; a close cancelled in
    its sleep is added to `cut`."""
    closed: list[str] = []
    sleeps = sleeps or {}
    cut = [] if cut is None else cut

    async def findings() -> list[tuple[str, str]]:
        await asyncio.sleep(sleeps.get("read", 0))
        if isinstance(found, Exception):
            raise found
        return found

    async def close(name: str) -> None:
        closed.append(name)
        try:
            await asyncio.sleep(sleeps.get(name, 0))
        except asyncio.CancelledError:
            cut.append(name)
            raise
        if name in failing_closes:
            raise RuntimeError(f"the {name} close failed")

    async def close_clients() -> None:
        await close("shards")

    async def close_pool() -> None:
        await close("pool")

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
    [(name, grade, detail)] = _doctor_line(monkeypatch, [])
    assert (name, grade) == ("content_capacity", "PASS")
    assert detail == (
        "every org past 100 chunks has dedicated shards, no namespace holds more chunks on "
        "one shard than a shard holds, and new namespaces have a shard under its target size "
        "to start on"
    )
    lines = _doctor_line(monkeypatch, [("WARN", "org acme holds 120 chunks")])
    assert lines == [("content_capacity", "WARN", "org acme holds 120 chunks")]
    [(name, grade, detail)] = _doctor_line(monkeypatch, RuntimeError("no answer"))
    assert (name, grade, detail.startswith("not checked:")) == ("content_capacity", "WARN", True)


def test_the_doctor_line_closes_the_pool_when_the_shard_clients_close_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    lines = _doctor_line(monkeypatch, [("WARN", "org acme holds 120 chunks")], ("shards",))
    assert lines == [("content_capacity", "WARN", "org acme holds 120 chunks")]


def test_a_failed_pool_close_leaves_the_line_to_its_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    [(name, grade, detail)] = _doctor_line(monkeypatch, [], ("pool",))
    assert (name, grade) == ("content_capacity", "PASS")
    assert detail.startswith("every org past 100 chunks has dedicated shards")


def test_a_failed_read_names_its_own_error_whatever_the_closes_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    lines = _doctor_line(monkeypatch, OSError("no answer"), ("shards", "pool"))
    assert lines == [("content_capacity", "WARN", "not checked: OSError: no answer")]


def test_a_shard_close_past_the_read_bound_still_closes_the_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(doctor, "_CONTENT_READ_S", 0.05)
    lines = _doctor_line(
        monkeypatch, [("WARN", "org acme holds 120 chunks")], sleeps={"shards": 0.2}
    )
    assert lines == [("content_capacity", "WARN", "org acme holds 120 chunks")]


def test_a_read_past_its_bound_warns_and_both_closes_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(doctor, "_CONTENT_READ_S", 0.05)
    lines = _doctor_line(monkeypatch, [("WARN", "never read")], sleeps={"read": 30})
    assert lines == [
        ("content_capacity", "WARN", "not checked: TimeoutError: no answer within 0.05 s")
    ]


def test_a_hanging_shard_close_is_cut_off_and_the_pool_close_runs_to_its_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(doctor, "_CONTENT_CLOSE_S", 0.05)
    cut: list[str] = []
    lines = _doctor_line(
        monkeypatch,
        [("WARN", "org acme holds 120 chunks")],
        sleeps={"shards": 30, "pool": 0.2},
        cut=cut,
    )
    assert lines == [("content_capacity", "WARN", "org acme holds 120 chunks")]
    assert cut == ["shards"]


def test_the_doctor_line_is_absent_under_clickhouse_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    assert _doctor_line(monkeypatch, [("WARN", "never read")]) == []
