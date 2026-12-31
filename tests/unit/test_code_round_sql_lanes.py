"""A round's SQL lanes (the statements of a SQL file, and the SQL a Python or Ruby file
runs) are built once, by the prefetch, which reads their names with the round's one name
read; each file's lane edges are the ones it binds on its own, a name the round writes is
read again, and a file without a lane, or a round without the edge stage, builds none."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index import ingest, ingest_edges
from server.code.app.index.ingest_edges import _EdgeNames, _language_pass_edges
from server.code.app.index.ingest_parse import parse_for_ingest
from server.code.app.index.ingest_stats import FileIngestStats
from server.code.app.index.round_reads import RoundReads
from server.settings import settings

ORG, NS = "o", "n"
# Indexed before the round: the tables the lanes read and write, and the TypeScript types
INDEXED = {
    "db/schema.sql": (
        b"CREATE TABLE customers (id Int64, name String);\nCREATE TABLE audit_log (id Int64);\n"
    ),
    "web/types.ts": (
        b"export interface OrderTotal { name: string; total: number }\n"
        b"export function format(t: OrderTotal): string { return t.name; }\n"
    ),
}
SOURCES = {
    "models/orders.sql": (
        b"CREATE TABLE orders (id Int64, customer_id Int64, amount Float64);\n"
        b"CREATE VIEW order_totals AS SELECT c.name, sum(o.amount) AS total FROM orders o "
        b"JOIN customers c ON c.id = o.customer_id GROUP BY c.name;\n"
        b"INSERT INTO audit_log SELECT id FROM orders;\n"
    ),
    "app/report.py": (
        b"def report(cursor):\n"
        b'    cursor.execute("SELECT name FROM customers WHERE id = %s", (1,))\n'
        b'    cursor.execute("INSERT INTO audit_log (id) VALUES (1)")\n'
        b'    cursor.execute("SELECT id FROM invoices")\n'
    ),
    # the requires name the file's dialect at the parse; resolving them later changes
    # no statement of the lane
    "app/setup.rb": (
        b'require "pg"\nclass Setup\n  def run\n'
        b'    connection.execute("INSERT INTO audit_log SELECT 1")\n'
        b'    connection.execute("SELECT name FROM customers")\n  end\nend\n'
    ),
    # its type references are read per file, beside the lanes
    "web/totals.ts": b"export function show(t: OrderTotal): string {\n  return format(t);\n}\n",
}
LANES = ("models/orders.sql", "app/report.py", "app/setup.rb")
PLAIN = {  # code files that run no SQL
    "app/plain.py": b"def total(xs):\n    return sum(xs)\n",
    "app/plain.rb": b"class Plain\n  def run\n    puts 1\n  end\nend\n",
}


def _indexed() -> dict[str, list[tuple[str, str, str]]]:
    table: dict[str, list[tuple[str, str, str]]] = {}
    for path, source in INDEXED.items():
        pf, err = parse_for_ingest(path, source)
        assert err == "" and pf is not None
        for s in pf.symbols:
            table.setdefault(s.name, []).append((s.id, s.qualified_name, s.kind))
    return table


class _Store:
    """The name read as the statement answers it, one entry per read; no path has a live row
    yet, as at a first index."""

    def __init__(self, *, fail_first: bool = False) -> None:
        self.names = _indexed()
        self.reads: list[list[str]] = []
        self.fail_first = fail_first  # the first read fails, as one that times out

    async def name_candidate_views(
        self,
        org: str,
        ns: str,
        names: list[str],
        *,
        pending: dict[str, list[dict[str, Any]]] | None = None,
    ) -> Any:
        self.reads.append(sorted(names))
        if self.fail_first and len(self.reads) == 1:
            raise TimeoutError("read timed out")
        found = {n: list(self.names[n]) for n in names if n in self.names}
        for name in names:
            for row in (pending or {}).get(name, ()):
                found.setdefault(name, []).append(
                    (row["symbol_id"], row["qualified_name"], row["kind"])
                )
        return found, found

    async def name_candidates(self, org: str, ns: str, names: list[str]) -> Any:
        return (await self.name_candidate_views(org, ns, names))[0]

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        if table != "code_symbols":
            return
        for r in rows:
            self.names.setdefault(r["name"], []).append(
                (r["symbol_id"], r["qualified_name"], r["kind"])
            )

    def __getattr__(self, name: str) -> Any:
        if not name.startswith("live_"):
            raise AttributeError(name)

        async def none_live(*_: Any) -> Any:
            return [] if name.endswith("_for_path") else {}

        return none_live


@pytest.fixture
def lanes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    monkeypatch.setattr(settings, "code_py_sql_islands", True)


def _count_builds(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The paths `sql_lane` builds a lane for, in call order: the prefetch and the edge pass
    both look it up on the module when they run."""
    built: list[str] = []
    build = ingest_edges.sql_lane

    def counted(pf: Any) -> Any:
        built.append(pf.path)
        return build(pf)

    monkeypatch.setattr(ingest_edges, "sql_lane", counted)
    return built


async def _edges(repo: Any, pf: Any) -> list[Any]:
    names = _EdgeNames(calls={}, reads={}, member_sites=[], chains={})
    return await _language_pass_edges(repo, ORG, NS, pf, [], names, FileIngestStats(path=pf.path))


async def _alone(path: str, store: _Store | None = None) -> list[Any]:
    pf, _ = parse_for_ingest(path, SOURCES[path])
    return await _edges(store or _Store(), pf)


async def _round() -> tuple[_Store, RoundReads]:
    store = _Store()
    reads = RoundReads(store, ORG, NS)
    await reads.prefetch(dict(SOURCES))
    return store, reads


@pytest.mark.parametrize("columns", [False, True], ids=["tables", "columns"])
def test_a_rounds_lanes_read_their_names_with_the_round_and_bind_as_alone(
    lanes_on: None, monkeypatch: pytest.MonkeyPatch, columns: bool
) -> None:
    monkeypatch.setattr(settings, "code_sql_column_lineage", columns)

    async def go() -> None:
        store, reads = await _round()
        assert len(store.reads) == 1
        for path in SOURCES:
            got = await _edges(reads, reads.parsed[path][0])
            assert got == await _alone(path)
            assert got, path
        # the type reference is the one name the round did not collect
        assert store.reads[1:] == [["OrderTotal"]]

    asyncio.run(go())


def test_a_table_the_round_writes_is_read_again_for_a_later_lane(lanes_on: None) -> None:
    async def go() -> None:
        store, reads = await _round()
        # an earlier file of the round creates `invoices`, which the report reads
        created = {
            "name": "invoices",
            "symbol_id": "s-invoices",
            "qualified_name": "db.billing::invoices",
            "kind": "table",
            "path": "db/billing.sql",
        }
        await reads.insert_rows("code_symbols", [created])
        got = await _edges(reads, reads.parsed["app/report.py"][0])
        alone = _Store()
        await alone.insert_rows("code_symbols", [created])
        assert got == await _alone("app/report.py", alone)
        assert "db.billing::invoices" in {e.to_qualified_name for e in got}
        assert store.reads[1:] == [["invoices"]]

    asyncio.run(go())


def test_a_first_index_reads_again_only_the_names_a_file_defines_and_uses(
    lanes_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`ingest_file` writes a file's symbols before its edges, and the write drops their
    names from the round's cache: the SQL file reads `orders`, the table it creates and then
    reads, again, and the other lanes send no read of their own. The edge stage takes each
    lane the prefetch built."""
    built = _count_builds(monkeypatch)

    async def go() -> None:
        store, reads = await _round()
        for path, source in SOURCES.items():
            stats = await ingest.ingest_file(
                reads,
                ORG,
                NS,
                path=path,
                source=source,
                commit_sha="c" * 40,
                embedding_model="",
                parsed=reads.parsed[path],
            )
            assert stats.error == "", path
        assert store.reads[1:] == [["orders"], ["OrderTotal"]]
        # one build per lane, the prefetch's; the TypeScript file has none to build
        assert sorted(built) == sorted(LANES)

    asyncio.run(go())


@pytest.mark.parametrize(
    ("lanes", "built_for"),
    [(False, ["app/setup.rb"]), (True, sorted(LANES))],
    ids=["default settings", "lanes on"],
)
def test_a_file_without_a_lane_is_sent_to_no_build(
    monkeypatch: pytest.MonkeyPatch, lanes: bool, built_for: list[str]
) -> None:
    """Only a file with a SQL lane waits for a CPU slot to build one, in the prefetch or the
    edge pass: with statement records and Python islands off, as by default, the Ruby file
    that runs SQL; with them on, every lane file. A Python or Ruby file that runs no SQL,
    and the TypeScript file, never do."""
    monkeypatch.setattr(settings, "code_sql_statement_records", lanes)
    monkeypatch.setattr(settings, "code_py_sql_islands", lanes)
    built = _count_builds(monkeypatch)

    async def go() -> None:
        reads = RoundReads(_Store(), ORG, NS)
        await reads.prefetch({**SOURCES, **PLAIN})
        for path in reads.parsed:
            await _edges(reads, reads.parsed[path][0])
        assert sorted(built) == built_for
        assert sorted(reads.sql_lanes) == built_for

    asyncio.run(go())


def test_a_lane_setting_flipped_after_the_prefetch_applies_from_the_next_round(
    lanes_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edge stage takes the lane the prefetch built under the settings its parse saw:
    Python islands turned off between them change nothing until the next round."""

    async def go() -> None:
        want = await _alone("app/report.py")
        _, reads = await _round()
        monkeypatch.setattr(settings, "code_py_sql_islands", False)
        assert await _edges(reads, reads.parsed["app/report.py"][0]) == want
        _, later = await _round()
        assert "app/report.py" not in later.sql_lanes

    asyncio.run(go())


def test_a_round_without_the_edge_stage_builds_no_lane(
    lanes_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A heal scoped without the edge stage builds no lane and reads none of their names."""
    built = _count_builds(monkeypatch)

    async def go() -> None:
        store = _Store()
        reads = RoundReads(store, ORG, NS)
        await reads.prefetch(dict(SOURCES), edge_stage=False)
        assert built == []
        assert reads.sql_lanes == {}
        assert len(store.reads) == 1
        assert not {"orders", "customers", "audit_log", "invoices"} & set(store.reads[0])

    asyncio.run(go())


def test_a_lane_the_prefetch_fails_to_build_is_built_by_the_edge_stage(
    lanes_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The prefetch keeps the file's call names when its lane build fails; the edge stage
    builds the lane and binds it as alone."""
    build = ingest_edges.sql_lane
    failed: list[str] = []

    def fails_once(pf: Any) -> Any:
        if pf.path == "app/report.py" and not failed:
            failed.append(pf.path)
            raise RecursionError("deep statement")
        return build(pf)

    monkeypatch.setattr(ingest_edges, "sql_lane", fails_once)

    async def go() -> None:
        store, reads = await _round()
        assert failed == ["app/report.py"]
        assert "app/report.py" not in reads.sql_lanes
        assert "execute" in store.reads[0]  # its call names
        pf = reads.parsed["app/report.py"][0]
        assert await _edges(reads, pf) == await _alone("app/report.py")

    asyncio.run(go())


def test_a_failed_round_read_leaves_each_lane_to_read_its_own_names(lanes_on: None) -> None:
    """A round read that fails keeps the lanes the prefetch built; each reads its own names
    and binds as alone."""

    async def go() -> None:
        store = _Store(fail_first=True)
        reads = RoundReads(store, ORG, NS)
        await reads.prefetch(dict(SOURCES))
        assert sorted(reads.sql_lanes) == sorted(LANES)
        for path in LANES:
            assert await _edges(reads, reads.parsed[path][0]) == await _alone(path)
        # each lane's names once, the Ruby file's being the SQL file's, then the Ruby file's
        # call name
        assert store.reads[1:] == [
            ["audit_log", "customers", "orders", "sum"],
            ["invoices"],
            ["execute"],
        ]

    asyncio.run(go())
