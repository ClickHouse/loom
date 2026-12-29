"""The guard on the cell's document tables under the Postgres authority
(`server/core/content_tables.py`): what it refuses and lets through, that ClickHouse-only
never registers it, and that every run-time listing of the cell's org-keyed tables leaves
its set out once it is registered and keeps every table while it is not. CH-free."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.core import ch, content_tables, pg
from server.core.content_tables import GUARDED, ContentTableInPostgresMode

ROOT = Path(__file__).resolve().parents[2]
# A memory table, a link table and a view whose name starts with a guarded one: kept.
KEPT = ("loom.memory", "loom.item_links", "loom.chunk_terms_mv")


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(ch, "_STATEMENT_GUARDS", [content_tables.guard])
    yield


def _guard(sql: str, table: str | None = None) -> Any:
    return asyncio.run(content_tables.guard(sql, table, {"x": 1}))


# -- the guard ---------------------------------------------------------------------------


@pytest.mark.parametrize("table", sorted(GUARDED))
def test_every_guarded_table_is_refused_by_statement_and_by_insert(table: str) -> None:
    name = table.removeprefix("loom.")
    for sql in (
        f"SELECT count() FROM {table} WHERE org = {{org:String}}",
        f"SELECT 1 FROM loom . `{name}` FINAL",
        f"INSERT INTO {table} (org) VALUES ('a')",
        f"ALTER TABLE {table} DELETE WHERE 1",
    ):
        with pytest.raises(ContentTableInPostgresMode) as e:
            _guard(sql)
        assert e.value.table == table
    with pytest.raises(ContentTableInPostgresMode):
        _guard("", table)


def test_the_configured_database_name_is_refused_too(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_database", "cell_db")
    with pytest.raises(ContentTableInPostgresMode):
        _guard("SELECT 1 FROM cell_db.chunks")
    with pytest.raises(ContentTableInPostgresMode):
        _guard("", "cell_db.documents")
    assert _guard("SELECT 1 FROM other_db.chunks") == {"x": 1}


def test_a_shard_statement_and_the_cell_tables_it_does_not_replace_pass() -> None:
    """A content shard names its tables without a database, so its `chunk_terms` and
    `datasets` pass; so do the link tables and every other cell table."""
    for sql in (
        "SELECT * FROM chunk_terms WHERE org_id = 1",
        "INSERT INTO datasets (org_id) VALUES (1)",
        *(f"SELECT 1 FROM {t}" for t in KEPT),
        "SELECT 1 FROM loom.memory_chunks",
    ):
        assert _guard(sql) == {"x": 1}
    assert _guard("", "chunk_terms") == {"x": 1}
    assert _guard("", "loom.item_links") == {"x": 1}


def test_migrating_lets_every_statement_through() -> None:
    with content_tables.migrating():
        assert _guard("TRUNCATE TABLE loom.chunks") == {"x": 1}
        assert _guard("", "loom.documents") == {"x": 1}
    with pytest.raises(ContentTableInPostgresMode):
        _guard("TRUNCATE TABLE loom.chunks")


def test_clickhouse_only_wiring_registers_no_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.wiring import wire

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(ch, "_STATEMENT_GUARDS", [])
    wire()
    assert not ch.has_statement_guard(content_tables.guard)
    assert content_tables.guarded() == frozenset()


def test_the_guarded_set_is_the_registered_guards(registered: None) -> None:
    assert content_tables.guarded() == GUARDED


# -- the run-time table listings ---------------------------------------------------------


class _Listing:
    """Answers a listing with every guarded table and `KEPT` as rows of database loom, and
    keeps each other statement it is sent."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.names = [t.removeprefix("loom.") for t in sorted(GUARDED | set(KEPT))]

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if "system." in sql:
            return [
                {
                    "database": "loom",
                    "name": n,
                    "table": n,
                    "engine": "MergeTree",
                    "rows": 1,
                    "bytes": 1,
                }
                for n in self.names
            ]
        self.sent.append(sql)
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> None:
        self.sent.append(sql)


def _org_tables(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    from server.erasure.store import org_scope

    monkeypatch.setattr(pg, "enabled", lambda: False)
    return set(asyncio.run(org_scope.org_tables(ch=_Listing())))  # type: ignore[arg-type]


def test_org_deletion_leaves_the_guarded_tables_out_once_registered(
    monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    tables = _org_tables(monkeypatch)
    assert not tables & GUARDED
    assert set(KEPT) <= tables


def test_org_deletion_keeps_every_table_with_no_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ch, "_STATEMENT_GUARDS", [])
    assert GUARDED <= _org_tables(monkeypatch)


def test_backups_take_no_guarded_table_once_registered(registered: None) -> None:
    from server.core.backup_groups import GROUPS, Restore, tables_of

    existing = GUARDED | set(KEPT)
    taken = {t for g in GROUPS for t in tables_of(g, existing)}
    assert not taken & GUARDED and "loom.memory" in taken
    restore = Restore({g: 10**6 for g in GROUPS})
    assert not {t for g in GROUPS for t in restore.tables(g, existing)} & GUARDED


def test_backups_keep_the_guarded_tables_with_no_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core.backup_groups import GROUPS, tables_of

    monkeypatch.setattr(ch, "_STATEMENT_GUARDS", [])
    assert GUARDED <= {t for g in GROUPS for t in tables_of(g, GUARDED)}


def _sign_up_probes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from server.identity.store import namespace_census

    listing = _Listing()
    assert not asyncio.run(namespace_census.org_in_use("acme", ch=listing))  # type: ignore[arg-type]
    assert not asyncio.run(
        namespace_census.in_use("acme", "team", sorted(GUARDED | set(KEPT)), ch=listing)  # type: ignore[arg-type]
    )
    return listing.sent


def test_the_sign_up_probes_name_no_guarded_table_once_registered(
    monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    probes = _sign_up_probes(monkeypatch)
    assert len(probes) == 2
    for sql in probes:
        assert content_tables.named(sql) is None
        assert "FROM loom.memory WHERE" in sql


def test_the_sign_up_probes_read_the_guarded_tables_with_no_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ch, "_STATEMENT_GUARDS", [])
    org_probe, _ = _sign_up_probes(monkeypatch)
    assert all(f"FROM {t} WHERE" in org_probe for t in GUARDED)


def _scanned(monkeypatch: pytest.MonkeyPatch) -> tuple[set[str], list[str]]:
    from server.cli import cell_scan
    from server.core.cell_ch import Topology

    listing = _Listing()

    async def per_host(_ch: Any, _t: Any, _n: Any, sql: str, params: Any = None) -> Any:
        if "columns" in sql:
            return {"": [{"h": "", "database": "loom", "table": n} for n in listing.names]}
        return {
            "": [
                {"h": "", "database": "loom", "name": n, "engine": "MergeTree"}
                for n in listing.names
            ]
        }

    monkeypatch.setattr(cell_scan, "per_host", per_host)
    one = Topology("default", 1, (("localhost", 9000),))
    tables, refusals = asyncio.run(cell_scan.list_clickhouse(listing, one, {}, ["loom"]))
    assert refusals == []
    reversed_ = asyncio.run(cell_scan.reverse_clickhouse(listing, tables, GUARDED))
    assert reversed_ == []
    return {t.canonical for t in tables}, listing.sent


def test_the_cell_scan_lists_and_describes_no_guarded_table_once_registered(
    monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    listed, sent = _scanned(monkeypatch)
    assert not listed & GUARDED and set(KEPT) <= listed
    assert sent == []


def test_the_cell_scan_lists_the_guarded_tables_with_no_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ch, "_STATEMENT_GUARDS", [])
    listed, _ = _scanned(monkeypatch)
    assert GUARDED <= listed


def test_the_usage_readers_count_no_guarded_table_once_registered(
    monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    from server.insights.store import usage

    listing = _Listing()
    asyncio.run(usage.held_ch_bytes(listing))  # type: ignore[arg-type]
    assert listing.sent and all(content_tables.named(s) is None for s in listing.sent)


# -- every listing reads the set ---------------------------------------------------------

# A statement listing the cell's tables by their `org` column: org deletion, the sign-up
# probe, the cell scan, the cell move's removal, an absorb and the usage readers.
_LISTS_TABLES = re.compile(r"system\.(tables|columns|parts)|\{source:(tables|columns)\}")
_BY_ORG = re.compile(r"\bname = 'org'")


def test_every_listing_of_the_org_keyed_tables_reads_the_guarded_set() -> None:
    """Each module that lists the cell's org-keyed tables at run time reads
    `content_tables.guarded`, as does `backup_groups`, whose listing has no `org` filter:
    a table listed so is one a statement is then sent to, which the guard would refuse."""
    found = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        text = path.read_text()
        if _LISTS_TABLES.search(text) and _BY_ORG.search(text):
            found.append(path.relative_to(ROOT).as_posix())
    found.append("server/core/backup_groups.py")
    assert {
        "server/erasure/store/org_scope.py",
        "server/identity/store/namespace_census.py",
        "server/cli/cell_scan.py",
    } <= set(found)
    missing = [p for p in found if "content_tables.guarded()" not in (ROOT / p).read_text()]
    assert missing == []
