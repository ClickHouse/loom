"""The orphan reads on the production DDL, on clickhouse-local and on chDB, Loom Lite's
engine, where its module is installed: the paths whose test facet, contract or registration
rows outlived their file, past a grace, and the files past the size cap that still hold a
live chunk or symbol whose newest row is past it."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index.ingest_stats import SKIPPED
from server.code.store.index import CodeRepo
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, ddl_less_vector_codec

ROOT = Path(__file__).resolve().parents[2]
# A row written two hours ago, past every grace these reads are asked with
OLD = "toUInt64(toUnixTimestamp64Nano(now64(9))) - 7200000000000"
SIZE_ERROR = f"{SKIPPED}: 2000000 bytes > code_ingest_max_file_bytes (1000000)"

DDL = (
    ddl("code_files"),
    ddl("code_test_facets"),
    ddl("code_contract_facets"),
    ddl("code_registrations"),
    ddl_less_vector_codec("code_chunks"),
    ddl("code_symbols"),
)


def _file(path: str, *, error: str = "", chunks: int = 1, gone: bool = False) -> str:
    tomb = "now()" if gone else "NULL"
    return (
        "INSERT INTO loom.code_files (org, namespace, path, chunk_count, index_error, "
        f"tombstoned_at, version) VALUES ('o', 'n', '{path}', {chunks}, '{error}', {tomb}, "
        f"{OLD})"
    )


def _facet(table: str, path: str, name: str, *, version: str = OLD) -> str:
    return (
        f"INSERT INTO loom.{table} (org, namespace, facet_kind, name, path, version) "
        f"VALUES ('o', 'n', 'env_var', '{name}', '{path}', {version})"
    )


def _chunk(path: str, *, model: str = "m", gone: bool = False, version: str = OLD) -> str:
    tomb = "now()" if gone else "NULL"
    return (
        "INSERT INTO loom.code_chunks (org, namespace, embedding_model, path, chunk_id, "
        f"content, tombstoned_at, version) VALUES ('o', 'n', '{model}', '{path}', "
        f"generateUUIDv4(), 'x', {tomb}, {version})"
    )


def _symbol(path: str) -> str:
    return (
        "INSERT INTO loom.code_symbols (org, namespace, tier, qualified_name, symbol_id, path, "
        f"version) VALUES ('o', 'n', 'treesitter', 'pkg::{path}', 'id-{path}', '{path}', {OLD})"
    )


def _registration(path: str) -> str:
    return (
        "INSERT INTO loom.code_registrations (org, namespace, key, role, path, version) "
        f"VALUES ('o', 'n', '', 'file', '{path}', {OLD})"
    )


ROWS = (
    # a live file with its facets and contract facts
    _file("src/live.py"),
    _facet("code_test_facets", "src/live.py", "HOME"),
    _facet("code_contract_facets", "src/live.py", "GET /v1/live"),
    # a file deleted while a build that kept its test facets served
    _file("src/deleted.py", gone=True),
    _facet("code_test_facets", "src/deleted.py", "ALPHA_MODE"),
    # contract facts of two paths with no file row at all
    _facet("code_contract_facets", "src/renamed.ts", "GET /v1/a"),
    _facet("code_contract_facets", "src/moved.ts", "GET /v1/b"),
    # a file being ingested writes its contract facts before its file row
    _facet("code_contract_facets", "src/young.ts", "GET /v1/c", version="DEFAULT"),
    # registration facts of a live file and of the deleted one
    _registration("src/live.py"),
    _registration("src/deleted.py"),
    # files past the size cap: one that kept a chunk, one that kept a symbol, one whose
    # chunks are tombstoned or another model's, and one whose error row was written now
    _file("big.json", error=SIZE_ERROR, chunks=0),
    _chunk("big.json"),
    _file("gen.pb.go", error=SIZE_ERROR, chunks=0),
    _symbol("gen.pb.go"),
    _file("empty.json", error=SIZE_ERROR, chunks=0),
    _chunk("empty.json", gone=True),
    _chunk("empty.json", model="other"),
    "INSERT INTO loom.code_files (org, namespace, path, chunk_count, index_error) "
    f"VALUES ('o', 'n', 'fresh.json', 0, '{SIZE_ERROR}')",
    _chunk("fresh.json"),
    # a file written back under the cap whose ingest has not written its file row yet: its
    # new chunk lands before that row, beside a symbol of the earlier content
    _file("young.json", error=SIZE_ERROR, chunks=0),
    _chunk("young.json", version="DEFAULT"),
    _symbol("young.json"),
    # a file the parser failed on records another stage
    _file("broken.py", error="parse: SyntaxError", chunks=0),
    _chunk("broken.py"),
)


async def _reads(ch: Any) -> None:
    repo = CodeRepo(ch)
    facets, contracts = "code_test_facets", "code_contract_facets"
    assert await repo.orphan_paths("o", "n", facets, 3600, 10) == ["src/deleted.py"]
    orphans = ["src/moved.ts", "src/renamed.ts"]
    assert await repo.orphan_paths("o", "n", contracts, 3600, 10) == orphans
    assert await repo.orphan_paths("o", "n", contracts, 3600, 1) == orphans[:1]
    assert await repo.orphan_paths("o", "n", "code_registrations", 3600, 10) == ["src/deleted.py"]
    prefix = f"{SKIPPED}: "
    leftovers = ["big.json", "fresh.json", "gen.pb.go"]
    assert await repo.oversize_leftover_paths("o", "n", "m", prefix, 3600, 10) == leftovers
    assert await repo.oversize_leftover_paths("o", "n", "m", prefix, 3600, 1) == leftovers[:1]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_orphan_reads_on_clickhouse_local() -> None:
    await _reads(LocalCH(*DDL, *ROWS))


class _Http:
    """The reads of a clickhouse-connect client, as `CodeRepo` sends them."""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        return list(self.client.query(sql, parameters=params).named_results())


# chDB opens one engine per process, so it runs in a child of its own, behind the Lite
# harness's ClickHouse HTTP shim.
_SHIM = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from tests.integration._lite_server import ChdbHttpShim
    shim = ChdbHttpShim(Path(sys.argv[1]), user="loom", password="pw").start()
    print(shim.port, flush=True)
    sys.stdin.read()
    shim.stop()
    """
)


def test_the_orphan_reads_on_chdb(tmp_path: Path) -> None:
    pytest.importorskip("chdb")
    import clickhouse_connect

    child = subprocess.Popen(
        [sys.executable, "-c", _SHIM, str(tmp_path)],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert child.stdout is not None and child.stdin is not None
    try:
        port = int(child.stdout.readline())
        client = clickhouse_connect.get_client(
            host="127.0.0.1", port=port, username="loom", password="pw"
        )
        for statement in ("CREATE DATABASE IF NOT EXISTS loom", *DDL, *ROWS):
            client.command(statement)
        asyncio.run(_reads(_Http(client)))
        client.close()
    finally:
        child.stdin.close()
        child.wait(timeout=60)
