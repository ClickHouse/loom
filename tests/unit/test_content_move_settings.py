"""Two settings of a content namespace's move (server/knowledge/app/content_move.py)
without stores: the native port the target's writer service reads the source shard at
(`content_move_native_port`), and the deadline of each statement the run sends and of each
write it announces on the move's row (`content_move_statement_seconds`).
tests/unit/test_content_move.py holds the run's steps."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import ch, content_directory
from server.core.content_directory import Entry, Shard, Warehouse
from server.knowledge.app import content_move, content_restore
from server.knowledge.store import content_moves as moves
from server.settings import settings
from tests.unit.test_content_move import ENTRY, HEADS, T0, _run

SECONDS = 77  # not the setting's default
UNTIL = T0 + timedelta(seconds=SECONDS)


def _directory(monkeypatch: pytest.MonkeyPatch, source: str, target: str) -> None:
    """Shard 1 on a warehouse whose writer service is `source`, shard 2 on one whose is
    `target`, and the deployment's ClickHouse credentials."""
    shards = {
        1: Shard(1, "pooled", "", "wh-a", "shard_a", "active", 1 << 40),
        2: Shard(2, "pooled", "", "wh-b", "shard_b", "active", 1 << 40),
    }
    warehouses = {
        "wh-a": Warehouse("wh-a", source, source),
        "wh-b": Warehouse("wh-b", target, target),
    }

    async def get_shard(shard_id: int) -> Shard:
        return shards[shard_id]

    async def get_warehouse(name: str) -> Warehouse:
        return warehouses[name]

    monkeypatch.setattr(content_directory, "get_shard", get_shard)
    monkeypatch.setattr(content_directory, "get_warehouse", get_warehouse)
    monkeypatch.setattr(settings, "ch_secure", None)  # the writer's port decides TLS
    monkeypatch.setattr(settings, "ch_user", "loom")
    monkeypatch.setattr(settings, "ch_password", "secret")


@pytest.mark.parametrize(
    ("writer", "port", "endpoint", "secure"),
    [
        ("ch-a.example:8443", 0, "ch-a.example:9440", True),
        ("ch-a.example:8123", 0, "ch-a.example:9000", False),
        ("ch-a.example:8443", 9441, "ch-a.example:9441", True),
        ("ch-a.example:8123", 9441, "ch-a.example:9441", False),
    ],
)
async def test_the_target_reads_the_source_at_its_writers_native_port(
    monkeypatch: pytest.MonkeyPatch, writer: str, port: int, endpoint: str, secure: bool
) -> None:
    """With `content_move_native_port` at 0 the port follows the source writer's TLS: 9440
    with it, 9000 without. A port set is the one read at, with TLS or without."""
    _directory(monkeypatch, source=writer, target="ch-b.example:8443")
    monkeypatch.setattr(settings, "content_move_native_port", port)
    assert await content_move._reach(1, 2) == moves.Source(
        "shard_a", endpoint, "loom", "secret", secure
    )


@pytest.mark.parametrize("port", [0, 9441])
async def test_a_source_on_the_targets_own_writer_is_read_at_no_address(
    monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    """Both shards on one writer service: the copy reads the source's database there,
    whatever `content_move_native_port` says."""
    _directory(monkeypatch, source="ch-a.example:8443", target="ch-a.example:8443")
    monkeypatch.setattr(settings, "content_move_native_port", port)
    assert await content_move._reach(1, 2) == moves.Source("shard_a")


class _Clock:
    """The move's clock at `T0`: a write's announced end is `T0` plus the setting."""

    @staticmethod
    def now(tz: Any = None) -> datetime:
        return T0


def _timed(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, list[tuple[str, Any]]]:
    """A run under `content_move_statement_seconds` of `SECONDS`, and what it sent: each
    announcement with the end it names, each statement with the deadline it ran under."""
    run, _ = _run(monkeypatch)
    seen: list[tuple[str, Any]] = []

    async def sending(_move: moves.Move, until: datetime) -> None:
        seen.append(("announce", until))

    monkeypatch.setattr(moves, "sending", sending)
    monkeypatch.setattr(content_move, "datetime", _Clock)
    monkeypatch.setattr(settings, "content_move_statement_seconds", SECONDS)
    return run, seen


def _statement(
    seen: list[tuple[str, Any]], name: str, answer: Any
) -> Callable[..., Awaitable[Any]]:
    """A store statement that records the deadline the client gives it."""

    async def sent(*_a: Any) -> Any:
        seen.append((name, ch.statement_timeout_var.get()))
        return answer

    return sent


async def test_a_ranges_copy_and_its_check_run_under_the_statement_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copy is announced to end `content_move_statement_seconds` from the clock and is
    sent with that deadline, and so is the check that follows it."""
    run, seen = _timed(monkeypatch)
    monkeypatch.setattr(moves, "copy", _statement(seen, "copy", 5))
    monkeypatch.setattr(moves, "check", _statement(seen, "check", 0))
    await content_move._range(run, HEADS, T0, T0 + timedelta(hours=1))
    assert seen == [("announce", UNTIL), ("copy", float(SECONDS)), ("check", float(SECONDS))]


async def test_a_postings_range_is_bounded_and_copied_under_the_statement_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The read of a range's last key on the source and the range's copy on the target
    each take the setting as their deadline, the copy announced to end that far on, of
    `postings` and of `pair_postings`."""
    run, seen = _timed(monkeypatch)

    async def tables(_t: Any, _s: Any, names: list[str]) -> list[moves.Table]:
        return [moves.Table(n, ("term",)) for n in names]

    monkeypatch.setattr(moves, "tables", tables)
    monkeypatch.setattr(moves, "postings_bound", _statement(seen, "bound", None))
    monkeypatch.setattr(moves, "copy_postings", _statement(seen, "copy", 10))
    await content_move._postings(run)
    one = [("bound", float(SECONDS)), ("announce", UNTIL), ("copy", float(SECONDS))]
    assert seen == one * 2


async def test_each_page_of_replayed_postings_is_announced_for_the_statement_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before each page of logged postings is inserted, the move's row names an end
    `content_move_statement_seconds` from the clock."""
    run, seen = _timed(monkeypatch)

    async def replay(
        c: Any,
        entry: Entry,
        since: datetime,
        before_page: Callable[[], Awaitable[None]],
        _buckets: Any,
        *,
        recode: bool,
    ) -> content_restore.Logged:
        assert (c, entry, since) == ("dst", ENTRY, T0)
        await before_page()
        await before_page()
        return content_restore.Logged(postings=3)

    monkeypatch.setattr(content_restore, "replay_postings", replay)
    await content_move._postings_since(run, T0)
    assert seen == [("announce", UNTIL), ("announce", UNTIL)]
    assert run.report.postings == 3
