"""What a receipt page and a file's walk read, in clickhouse-local with both receipt tables
as schema.sql has them (a smaller granule, so a month spans hundreds) and each month merged
into one part: the worst case, where no part's `ts` range narrows a window. Each
statement's rows read come from its own progress.

- a first page of the default window reads at most the org's receipts of the month the
  window lies in, plus a granule per part, and none of another org's;
- a page positioned in the earlier of two months reads none of the later month;
- a person filter's page over the whole window reads under a tenth of the org's receipts;
- a file's walk of the window returns each receipt once and reads under twice the org's
  receipts, plus a granule per part per statement: each statement reads its own rows and
  stops within a granule or two of them in each part;
- a file's page smaller than a granule reads a few granules in each part of its store, at
  most four, wherever it stands in the window: the floor every page pays, which a walk's
  pages must hold several granules per part to make small.

A defect these fail on: a slice widened to the whole remaining window, a page that reads a
month past its position, a person term no index serves, or a key-order read that runs each
part on past its page: ordered by a column the sort key lacks, or in blocks wider than a
granule.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core.naming import not_reserved_sql
from server.insights.app.reads import DEFAULT_WINDOW
from server.insights.store import receipts
from server.insights.store.receipts import ReadsScope
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, rows_read, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG = "o1"
TABLES = ("read_receipts", "read_receipts_private")
GRANULE = 64
PER_DAY = 500
# 40 days across two calendar months.
SINCE, UNTIL = datetime(2026, 10, 12, tzinfo=UTC), datetime(2026, 11, 21, tzinfo=UTC)
PERSON = "x@example.com"
# A platform admin's org-level view: both stores.
PLATFORM = ReadsScope(
    f" AND {not_reserved_sql()} AND namespace NOT IN {{ns_hidden:Array(String)}}",
    {"ns_hidden": ["r1"]},
    private=True,
)
_RECEIPTS = (
    "INSERT INTO loom.{table} (ts, org, namespace, kind, item_key, operation, actor)"
    " SELECT toDateTime('2026-10-12 00:00:00') + intDiv(number * 86400, {per_day}), '{org}',"
    " ['n1', 'n2', 'n3'][number % 3 + 1], 'memory', toString(number), 'memory.get',"
    " 'reader@example.com' FROM numbers({rows})"
)
# The person's three receipts: as the reader, as the person read for and in the audience.
_PERSON = (
    "INSERT INTO loom.{table} (ts, org, namespace, kind, item_key, operation, actor, person,"
    " audience) VALUES"
    " ('2026-11-10 08:00:00', 'o1', 'n1', 'memory', 'x', 'memory.get', '{p}', '', []),"
    " ('2026-11-10 08:00:01', 'o1', 'n1', 'memory', 'x', 'memory.get', 'bot', '{p}', []),"
    " ('2026-11-10 08:00:02', 'o1', 'n1', 'memory', 'x', 'memory.get', 'bot', '', ['user:{p}'])"
)


class Measured:
    """A client over the database kept under `path` that keeps the rows each statement
    read."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.read: list[int] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[dict[str, Any]]:
        rows, read = rows_read(sql, params, path=self.path, settings=settings)
        self.read.append(read)
        return rows


@pytest.fixture(scope="module")
def kept(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("receipt-reads")
    setup = [
        ddl(t).replace("index_granularity = 8192", f"index_granularity = {GRANULE}") for t in TABLES
    ]
    rows = 40 * PER_DAY
    setup += [
        _RECEIPTS.format(table=t, org=org, per_day=PER_DAY, rows=rows)
        for t in TABLES
        for org in (ORG, "o2")
    ]
    setup += [_PERSON.format(table=t, p=PERSON) for t in TABLES]
    setup += [f"OPTIMIZE TABLE loom.{t} FINAL" for t in TABLES]
    run(setup, "SELECT 1", path=path)
    return path


def _receipts(path: Path, month: int | None = None) -> int:
    """The org's receipts in both stores, of one month or of all."""
    when = f" AND toYYYYMM(ts) = {month}" if month else ""
    return sum(
        int(run([], f"SELECT count() AS n FROM loom.{t} WHERE org = 'o1'{when}", path=path)[0]["n"])
        for t in TABLES
    )


def _parts(path: Path) -> int:
    [row] = run(
        [], "SELECT count() AS n FROM system.parts WHERE database = 'loom' AND active", path=path
    )
    return int(row["n"])


def test_each_month_is_one_part(kept: Path) -> None:
    assert _parts(kept) == 4


async def test_a_first_page_of_the_default_window_reads_only_its_month(kept: Path) -> None:
    ch = Measured(kept)
    until = datetime(2026, 11, 20, 12, tzinfo=UTC)
    page = await receipts.read_page(
        ORG, PLATFORM, "", {}, since=until - DEFAULT_WINDOW, until=until,
        before=None, limit=51, ch=ch,  # type: ignore[arg-type]
    )  # fmt: skip
    assert len(page) == 51 and len(ch.read) == 1
    # Of the month's two parts, one per store: none of October, none of the other org.
    assert sum(ch.read) <= _receipts(kept, 202611) + 2 * GRANULE


async def test_a_page_positioned_in_the_earlier_month_reads_none_of_the_later(
    kept: Path,
) -> None:
    ch = Measured(kept)
    before = (datetime(2026, 10, 25, tzinfo=UTC), "ffffffff-ffff-ffff-ffff-ffffffffffff")
    page = await receipts.read_page(
        ORG, PLATFORM, "", {}, since=SINCE, until=UNTIL, before=before,
        limit=51, ch=ch,  # type: ignore[arg-type]
    )  # fmt: skip
    assert len(page) == 51
    assert sum(ch.read) <= _receipts(kept, 202610) + 2 * GRANULE * len(ch.read)


async def test_a_person_filter_reads_under_a_tenth_of_the_window(kept: Path) -> None:
    ch = Measured(kept)
    where, params = receipts.filter_where(person=[PERSON])
    page = await receipts.read_page(
        ORG, PLATFORM, where, params, since=SINCE, until=UNTIL, before=None,
        limit=51, ch=ch,  # type: ignore[arg-type]
    )  # fmt: skip
    assert len(page) == 6
    assert sum(ch.read) < _receipts(kept) / 10


async def test_a_files_walk_reads_each_receipt_about_once(
    kept: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Blocks of the test tables' granule, as the walk reads in blocks of the real ones'.
    monkeypatch.setattr(receipts, "GRANULE_ROWS", GRANULE)
    ch = Measured(kept)
    walked: list[str] = []
    after = None
    while True:
        rows, after = await receipts.read_export_page(
            ORG, PLATFORM, "", {}, since=SINCE, until=UNTIL, after=after,
            limit=2000, ch=ch,  # type: ignore[arg-type]
        )  # fmt: skip
        walked += [f"{r['store']}/{r['receipt_id']}" for r in rows]
        if after is None:
            break
    total = _receipts(kept)
    assert len(walked) == len(set(walked)) == total
    assert sum(ch.read) < 2 * total + 2 * GRANULE * len(ch.read)


async def test_a_files_page_smaller_than_a_granule_reads_four_granules_a_part_at_most(
    kept: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pages of 10 receipts over granules of 64, at the window's start and 3,000 receipts
    on each time: each reads at most four granules in each part of its store, the
    position's and the block past its end among them."""
    monkeypatch.setattr(receipts, "GRANULE_ROWS", GRANULE)
    ordinary = ReadsScope(PLATFORM.where, PLATFORM.params)  # one store, whose parts it reads
    parts = _parts(kept) // len(TABLES)
    after = None
    for _ in range(4):
        ch = Measured(kept)
        rows, at = await receipts.read_export_page(
            ORG, ordinary, "", {}, since=SINCE, until=UNTIL, after=after,
            limit=10, ch=ch,  # type: ignore[arg-type]
        )  # fmt: skip
        assert len(rows) >= 10 and len(ch.read) == 1
        assert ch.read[0] <= 4 * GRANULE * parts, ch.read
        _, after = await receipts.read_export_page(
            ORG, ordinary, "", {}, since=SINCE, until=UNTIL, after=at,
            limit=3000, ch=Measured(kept),  # type: ignore[arg-type]
        )  # fmt: skip
