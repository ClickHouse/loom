"""The chain read statements of `server.memory.store.run_reads`, run on clickhouse-local
against the real `loom.run_reads`: two items of one mirror stay two entries, each read at
its newest time; item entries, with their markers, and the other rows are bounded apart; a
writer identity key's rows and markers older than the window are neither returned nor
counted toward the limit, while a run's count at any age; and a writer identity key's
newest item marker within the window is read back as the time its hold runs from."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from server.memory.store import run_reads as store
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
MIRROR = "acl-" + "cd" * 12
WINDOW = timedelta(hours=8)


def _row(key: str, kind: str, item: str, at: datetime, *, person: str = "") -> str:
    expires = (NOW + timedelta(days=30)).isoformat(sep=" ")
    return (
        "INSERT INTO loom.run_reads (org, run_key, kind, namespace, item, reader_person,"
        f" first_read_at, expires_at) VALUES ('acme', '{key}', '{kind}', '{MIRROR}', '{item}',"
        f" '{person}', '{at.isoformat(sep=' ', timespec='milliseconds')}', '{expires}')"
    )


def _level(*rows: str, keys: tuple[str, ...], limit: int = 100) -> list[dict[str, object]]:
    params = {"org": "acme", "keys": list(keys), "limit": limit, "since": NOW - WINDOW}
    return run([ddl("run_reads"), *rows], store._LEVEL_SQL, params)


def _marked(*rows: str, keys: tuple[str, ...]) -> set[tuple[str, str]]:
    params = {"org": "acme", "keys": list(keys), "limit": 10, "since": NOW - WINDOW}
    found = run([ddl("run_reads"), *rows], store._INCOMPLETE_SQL, params)
    return {(str(r["run_key"]), str(r["kind"])) for r in found}


def test_two_items_of_one_mirror_stay_apart_each_at_its_newest_read() -> None:
    early, late = NOW - timedelta(hours=2), NOW - timedelta(hours=1)
    got = _level(
        _row("run:r1", "item", "plan", early),
        _row("run:r1", "item", "plan", late),
        _row("run:r1", "item", "budget", early),
        keys=("run:r1",),
    )
    entries = {str(r["item"]): r["last_at"] for r in got}
    assert set(entries) == {"plan", "budget"}
    assert str(entries["plan"]).startswith(late.isoformat(sep=" "))
    assert str(entries["budget"]).startswith(early.isoformat(sep=" "))


def test_the_people_of_a_read_keep_its_entries_apart() -> None:
    at = NOW - timedelta(minutes=5)
    got = _level(
        _row("wid:bot:sa:helper", "item", "plan", at, person="ana@example.com"),
        _row("wid:bot:sa:helper", "item", "plan", at, person="bo@example.com"),
        keys=("wid:bot:sa:helper",),
    )
    assert sorted(str(r["reader_person"]) for r in got) == ["ana@example.com", "bo@example.com"]


def test_item_entries_and_the_other_rows_are_bounded_apart() -> None:
    at = NOW - timedelta(minutes=5)
    got = _level(
        *(_row("run:r1", "item", f"doc-{i}", at) for i in range(3)),
        _row("run:r1", "read", "", at),
        keys=("run:r1",),
        limit=2,
    )
    assert sorted(str(r["kind"]) for r in got) == ["item", "item", "read"]


def test_an_item_marker_counts_toward_the_item_entries_bound() -> None:
    """As the Postgres twin bounds it: with the item entries, not the other rows."""
    early, at = NOW - timedelta(minutes=10), NOW - timedelta(minutes=5)
    got = _level(
        _row("run:r1", "item_incomplete", "", early),
        *(_row("run:r1", "item", f"doc-{i}", at) for i in range(3)),
        _row("run:r1", "read", "", at),
        keys=("run:r1",),
        limit=2,
    )
    assert sorted(str(r["kind"]) for r in got) == ["item", "item_incomplete", "read"]


def test_an_identity_row_older_than_the_window_is_neither_returned_nor_counted() -> None:
    old, fresh = NOW - WINDOW - timedelta(minutes=1), NOW - timedelta(minutes=1)
    rows = [_row("wid:tok:jti-1", "item", f"old-{i}", old) for i in range(3)]
    got = _level(
        *rows,
        _row("wid:tok:jti-1", "item", "fresh", fresh),
        _row("run:r1", "item", "kept", old),
        keys=("wid:tok:jti-1", "run:r1"),
        limit=2,
    )
    assert sorted(str(r["item"]) for r in got) == ["fresh", "kept"]


def test_an_identity_marker_counts_only_within_the_window() -> None:
    old = NOW - WINDOW - timedelta(minutes=1)
    assert _marked(
        _row("wid:tok:jti-1", "item_incomplete", "", old),
        _row("run:r1", "item_incomplete", "", old),
        _row("run:r1", "incomplete", "", old),
        keys=("wid:tok:jti-1", "run:r1"),
    ) == {("run:r1", "item_incomplete"), ("run:r1", "incomplete")}
    fresh = NOW - timedelta(minutes=1)
    assert _marked(
        _row("wid:tok:jti-1", "item_incomplete", "", fresh), keys=("wid:tok:jti-1",)
    ) == {("wid:tok:jti-1", "item_incomplete")}


def _lost_at(*rows: str, key: str) -> object:
    params = {"org": "acme", "key": key, "since": NOW - WINDOW}
    (row,) = run([ddl("run_reads"), *rows], store._ITEM_LOST_AT_SQL, params)
    return row["at"]


def test_an_identity_keys_newest_marker_within_the_window_is_its_lost_time() -> None:
    """Fails when the statement does not run, or reads an item entry, another key's marker
    or one older than the window as the marker the hold's `Retry-After` runs from."""
    key, early, late = "wid:tok:jti-1", NOW - timedelta(hours=2), NOW - timedelta(hours=1)
    at = _lost_at(
        _row(key, "item_incomplete", "", NOW - WINDOW - timedelta(minutes=1)),
        _row(key, "item_incomplete", "", early),
        _row(key, "item_incomplete", "", late),
        _row(key, "item", "plan", NOW),
        _row(key, "incomplete", "", NOW),
        _row("wid:tok:jti-2", "item_incomplete", "", NOW),
        key=key,
    )
    assert str(at).startswith(late.isoformat(sep=" "))
    old = NOW - WINDOW - timedelta(minutes=1)
    assert _lost_at(_row(key, "item_incomplete", "", old), key=key) is None
