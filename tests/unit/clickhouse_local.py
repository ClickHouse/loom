"""Run a statement the server issues on clickhouse-local against the production table
definitions in schemas/schema.sql, for the unit tests that check real SQL. Tests that use
it skip when the `clickhouse` binary is not installed (`CLICKHOUSE` is None). The session
reads and writes `DateTime` in UTC, as the server pins it (`server/core/ch.py`), whatever
the host's zone."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from clickhouse_connect.driver.binding import bind_query, format_bind_value

from server.core.ch_params import FIELD_BYTES
from server.core.label_scope import _PLACE as _LABEL_PLACE
from server.core.naming import shadow_name_sql
from tests.unit import schema_ddl

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client

ROOT = Path(__file__).resolve().parents[2]
CLICKHOUSE = shutil.which("clickhouse")


def ddl(table: str, database: str = "loom") -> str:
    """The `CREATE TABLE` for `<database>.<table>` as schema.sql has it."""
    schema = (ROOT / "schemas" / "schema.sql").read_text()
    body = schema.split(f"CREATE TABLE IF NOT EXISTS {database}.{table}\n", 1)[1]
    return f"CREATE TABLE {database}.{table}\n" + body.split(";", 1)[0]


def ddl_less_vector_codec(table: str) -> str:
    """`ddl(table)` less its vector column's codec, which refuses a row whose vector is
    empty or shorter than the codec's width: for a test whose rows carry no real vector."""
    return re.sub(r" CODEC\(Quantized\([^)]*\)\)", "", ddl(table))


def migration(name: str) -> list[str]:
    """The statements of `schemas/migrations/<name>`, split as the runner splits them."""
    from server.core.schema.journal import split_statements

    return split_statements((ROOT / "schemas" / "migrations" / name).read_text())


def view(name: str) -> str:
    """The `CREATE MATERIALIZED VIEW` for `loom.<name>` as schema.sql has it."""
    schema = (ROOT / "schemas" / "schema.sql").read_text()
    head = f"CREATE MATERIALIZED VIEW IF NOT EXISTS loom.{name} "
    return head + schema.split(head, 1)[1].split(";", 1)[0]


def schema_view(name: str) -> str:
    """The `CREATE VIEW` for `loom.<name>` as schema.sql has it, defined by the user running
    the statement, as the migration runner defines it (`definer_rewrite`)."""
    from server.core.schema.migrate import definer_rewrite

    return definer_rewrite(schema_ddl.ddl(name).rstrip(";"))


# The views every SQL surface view reads its scope from: the grant and the restricted
# namespaces.
SURFACE_SOURCES = ("sql_surface_scope", "sql_surface_restricted")

# `loom.viewer`, the user that `currentUser()` names inside a definer view, for an access
# row that grants the views' reader: '' on some clickhouse-local releases, the definer on
# others.
VIEWER = (
    "CREATE VIEW loom.viewer DEFINER = CURRENT_USER SQL SECURITY DEFINER "
    "AS SELECT currentUser() AS user_name"
)


def run(
    setup: list[str],
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    path: Path | None = None,
    settings: dict[str, Any] | None = None,
    config: Path | None = None,
) -> list[dict[str, Any]]:
    """The rows `sql` returns after the `setup` statements, in a fresh `loom` database, or
    in the one kept under `path` so a later call sees what this one wrote, under the
    `settings` a statement is sent with and with the server configuration file `config`, if
    given. Its `{name:Type}` parameters are bound by type, as the server binds them, so a
    parameter whose type does not fit its column fails or matches what it would in
    production."""
    return _output(
        setup, sql, params, path=path, fmt="JSONEachRow", settings=settings, config=config
    )


# A capital Python's `str.lower` keeps and the binary's `lowerUTF8` lowers, and what it
# lowers it to.
NEWER_CAPITAL, NEWER_CAPITAL_LOWERED = "\ua7dc", "\u019b"


def assert_folds_apart() -> None:
    """Fails once Python lowers `NEWER_CAPITAL` or `lowerUTF8` no longer lowers it to
    `NEWER_CAPITAL_LOWERED`: a test that relies on the two folds differing on it would then
    pass with either fold, and the pair has to name a capital the two still fold apart."""
    assert NEWER_CAPITAL.lower() == NEWER_CAPITAL, NEWER_CAPITAL.lower()
    low = run([], "SELECT lowerUTF8({c:String}) AS low", {"c": NEWER_CAPITAL})
    assert low == [{"low": NEWER_CAPITAL_LOWERED}], low


class KeptClient:
    """The `query` and `command` of a clickhouse-connect client, over clickhouse-local kept
    under `path`, in the database `loom`, which the tools' client connects to."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> SimpleNamespace:
        """The rows `sql` returns, as JSON values (a UUID, a datetime or a FixedString as a
        string), or none for an INSERT, which the driver also sends through `query`."""
        if sql.lstrip().startswith("INSERT"):
            self.command(sql, parameters)
            return SimpleNamespace(result_rows=[])
        found = run(["USE loom"], sql, parameters, path=self.path)
        return SimpleNamespace(result_rows=[tuple(r.values()) for r in found])

    def command(self, stmt: str, parameters: Any = None, settings: Any = None) -> None:
        run(["USE loom", stmt], "SELECT 1", parameters, path=self.path)


def _filled(sql: str) -> str:
    """`sql`, refused while it holds a `/*label*/` or `/*key*/` place: the server sends a
    statement through `label_scope.fill`, and the bare place leaves a condition with no
    term, which ClickHouse reports only as a syntax error further on."""
    for place in _LABEL_PLACE.finditer(sql):
        if place[1] in ("label", "key"):
            raise AssertionError(
                f"{place[0]} is not filled: pass the statement through label_scope.fill, "
                "as the server does"
            )
    return sql


def _args(bound: dict[str, str]) -> list[str]:
    """The bound parameters as command-line flags. No argument can carry a NUL, and
    ClickHouse reads `\\0` in a parameter's value as one."""
    return [f"--{k}=" + v.replace("\x00", "\\0") for k, v in bound.items()]


def _raw(sql: str, params: dict[str, Any] | None, *, path: Path) -> bytes:
    """What `sql` prints in the FORMAT it names, in the database kept under `path`."""
    _, bound = bind_query(_filled(sql), params or {}, UTC)
    out = subprocess.run(
        [
            CLICKHOUSE or "clickhouse",
            "local",
            "--session_timezone=UTC",
            "--path",
            str(path),
            *_args(bound),
        ],
        input=sql.encode(),
        capture_output=True,
    )
    if out.returncode != 0:
        raise AssertionError(out.stderr.decode(errors="replace").strip()[-2000:])
    return out.stdout


def ast_elements(sql: str, params: dict[str, Any] | None = None) -> int:
    """The nodes of `sql`'s syntax tree once its values are bound, its format's name among
    them, as ClickHouse counts them against `max_ast_elements`: the lines of its EXPLAIN
    AST, which reads no table."""
    with TemporaryDirectory(prefix="loom-clickhouse-local-") as path:
        out = _raw(f"EXPLAIN AST {sql} FORMAT TSVRaw", params, path=Path(path))
    return len(out.splitlines())


def _output(
    setup: list[str],
    sql: str,
    params: dict[str, Any] | None,
    *,
    path: Path | None,
    fmt: str,
    settings: dict[str, Any] | None = None,
    config: Path | None = None,
) -> list[Any]:
    """The parsed lines `sql` prints in `fmt` after the `setup` statements (see `run`),
    under `settings`."""
    script = ";\n".join(["CREATE DATABASE IF NOT EXISTS loom", *setup, _filled(sql)])
    # The server's own binder, which also keeps a DateTime64 value's fraction; the
    # session is in UTC, as the server's is, since a zone-less one is read in it.
    _, bound = bind_query(script, params or {}, UTC)
    binds = _args(bound)
    binds += [f"--{k}={v}" for k, v in (settings or {}).items()]
    # Use private storage even when clickhouse-local defaults to a persistent path.
    storage = (
        TemporaryDirectory(prefix="loom-clickhouse-local-")
        if path is None
        else nullcontext(str(path))
    )
    # The script goes on stdin because vector rows can outgrow one argument's limit.
    with storage as data_path:
        out = subprocess.run(
            [
                CLICKHOUSE or "clickhouse",
                "local",
                "--multiquery",
                "--session_timezone=UTC",
                "--path",
                data_path,
                *(["--config-file", str(config)] if config else []),
                *binds,
                # Custom settings under `SQL_`, as a server's default config takes them:
                # the analysis views read their signed scope from such settings.
                "--",
                "--custom_settings_prefixes=SQL_",
            ],
            input=f"{script} FORMAT {fmt}",
            capture_output=True,
            text=True,
        )
    if out.returncode != 0:
        error = out.stderr.strip()
        # The first line names the error, and a stack trace after it can run long.
        if len(error) > 2000:
            error = f"{error.splitlines()[0]}\n...\n{error[-2000:]}"
        raise AssertionError(error)
    return [json.loads(line) for line in out.stdout.splitlines() if line.strip()]


def bytes_read(setup: list[str], sql: str, params: dict[str, Any] | None = None) -> int:
    """The bytes ClickHouse read to answer `sql` after the `setup` statements, subqueries
    and lazily read columns included; 0 when it reports no progress, as for a statement
    over empty tables."""
    return summarized(setup, sql, params)[1]["read_bytes"]


def rows_read(
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    path: Path,
    settings: dict[str, Any] | None = None,
    setup: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], int]:
    """The rows `sql` returns in the database kept under `path`, after the `setup`
    statements and under `settings`, and the rows ClickHouse read to answer it, those it
    read again for lazily read columns included."""
    rows, summary = summarized(setup, sql, params, path=path, settings=settings)
    return rows, summary["read_rows"]


def summarized(
    setup: Sequence[str],
    sql: str,
    params: dict[str, Any] | None = None,
    *,
    path: Path | None = None,
    settings: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The rows `sql` returns after the `setup` statements, in a fresh database or the one
    kept under `path` and under `settings`, and the `read_rows` and `read_bytes`
    ClickHouse reports for it, as a server's response summary carries them."""
    lines = _output(
        list(setup), sql, params, path=path, fmt="JSONEachRowWithProgress", settings=settings
    )
    progress = [line["progress"] for line in lines if "progress" in line]
    last = progress[-1] if progress else {}
    summary = {name: int(last.get(name, 0)) for name in ("read_rows", "read_bytes")}
    return [line["row"] for line in lines if "row" in line], summary


# The bytes of each chunk `KeptCH.raw_stream` hands over: a prime, so a row of any
# fixed width ends inside some chunk.
STREAM_CHUNK_BYTES = 4093
# one embedding at the codec's declared width, and the setup its table needs
VECTOR = "[" + ",".join(["0.1"] * 3072) + "]"
EMBEDDINGS = ("SET enable_quantized_codec = 1", ddl("memory_embeddings"))
# The copy row of each chunk that holds a vector, but a derived shadow's, which has none:
# where a search's scans read a namespace's vectors from. A fixture that stores its
# chunks with their vectors runs `COPIED_CHUNKS` after them, or creates `COPYING_CHUNKS`
# before them, which copies each later insert too; both on a `loom.chunk_ivf` it creates.
_CHUNK_COPIES = (
    "SELECT org, namespace, embedding_model, source_uri, chunk_idx, doc_version, hidden, "
    "agent, user_id, session_id, label_set_id, reach_removed, embed_input_sha256, embedding, "
    "created_at FROM loom.chunks WHERE embedding_dim > 0 AND length(embedding) = embedding_dim "
    f"AND NOT {shadow_name_sql()}"
)
COPIED_CHUNKS = (
    "INSERT INTO loom.chunk_ivf (org, namespace, embedding_model, source_uri, chunk_idx, "
    "doc_version, hidden, agent, user_id, session_id, label_set_id, reach_removed, "
    f"embed_input_sha256, embedding, created_at) {_CHUNK_COPIES}"
)
COPYING_CHUNKS = f"CREATE MATERIALIZED VIEW loom.chunk_copies TO loom.chunk_ivf AS {_CHUNK_COPIES}"
# loom.shared, the history of its rows and the view that fills it
SHARED = (ddl("shared"), ddl("shared_versions"), view("shared_versions_mv"))


class LocalCH:
    """A ClickHouse client over clickhouse-local that runs the `setup` statements before
    each read, so a test's rows are the whole database, with the server configuration file
    `config`, if given. A read takes the tables of its `external_data` as a query reads
    them."""

    def __init__(self, *setup: str, config: Path | None = None) -> None:
        self.setup, self.config = list(setup), config

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        external_data: Any = None,
        **_: Any,
    ) -> Any:
        with TemporaryDirectory(prefix="loom-external-") as files:
            tables = _external_tables(external_data, Path(files))
            return run([*self.setup, *tables], sql, params, config=self.config)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        rows = run(self.setup, sql, params, config=self.config)
        return rows[0] if rows else None


class RecordedCH(LocalCH):
    """A `LocalCH` that keeps each statement, its parameters and its answer."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.answers: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        self.answers.append((sql, dict(params or {}), rows))
        return rows

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        """The first row of `sql`, kept as `query_all` keeps each statement."""
        rows = await self.query_all(sql, params, **kw)
        return rows[0] if rows else None


# The fact read's LIMIT. The gap leg binds it too, but only under an overlay.
FACT_READ = "{internal_limit:UInt32}"


class SentCH(LocalCH):
    """A `LocalCH` that runs each statement under the settings the code sends with it."""

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None, **_: Any
    ) -> Any:
        return run(self.setup, sql, params, settings=settings)


class _MigrationClient:
    """The synchronous migration client's `query`, run on a `LocalCH`."""

    def __init__(self, local: LocalCH) -> None:
        self.local = local

    def query(self, sql: str, parameters: Any = None) -> Any:
        rows = asyncio.run(self.local.query_all(sql, parameters or {}))
        return SimpleNamespace(result_rows=[tuple(r.values()) for r in rows])


def migration_client(local: LocalCH) -> Client:
    """`local` as the migration client a schema precheck takes: `query(...).result_rows`."""
    return cast("Client", _MigrationClient(local))


_CREATED = re.compile(r"\bCREATE TABLE (?:IF NOT EXISTS )?([\w.]+)")
# Side tables a write path inserts into and no KeptCH test reads back.
_UNREAD = {"loom.audit_log", "loom.memory_projection_failures"}


def _unwrap(column_type: str) -> str:
    """The value type inside Nullable(...) or SimpleAggregateFunction(fn, ...), either
    around the other."""
    while column_type.startswith(("SimpleAggregateFunction(", "Nullable(")):
        if column_type.startswith("Nullable("):
            column_type = column_type.removeprefix("Nullable(")[:-1]
        else:
            column_type = column_type.split(", ", 1)[1][:-1]
    return column_type


class KeptCH:
    """A ClickHouse client over clickhouse-local whose database is kept under `path`, so
    each statement sees what the earlier ones wrote. An insert into one of the `_UNREAD`
    side tables is dropped unless the fixture created it; any other statement on a table
    the fixture did not create raises. A read runs under the `settings` it is sent, an
    insert's and a mutation's are ignored, and a row is
    inlined between `$$` quotes, so a value holding `$$` cannot be inserted.
    Explicit asynchronous mutations finish before their local process closes. A read
    runs with the server configuration file `config`, if given."""

    def __init__(self, path: Path, *setup: str, config: Path | None = None) -> None:
        self.path, self.config = path, config
        self.tables: set[str] = set()
        self.create(*setup)

    def create(self, *statements: str) -> None:
        """Run DDL (with any session `SET` it needs) in one session."""
        created = {m.group(1) for statement in statements for m in _CREATED.finditer(statement)}
        if "loom.memory" in created:
            # Canonical writers read consent and erasure state even when both are empty.
            dependencies = ("memory_refusals", "erasure_requests")
            statements += tuple(
                ddl(table) for table in dependencies if f"loom.{table}" not in created | self.tables
            )
        run(list(statements), "SELECT 1", path=self.path)
        self.tables |= {m.group(1) for s in statements for m in _CREATED.finditer(s)}

    async def execute(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: Any = None,
        dedup: bool = True,
        form_params: bool = False,
        external_data: Any = None,
    ) -> int:
        """Run `sql`, with the tables of `external_data` as a query reads them; 0 rows
        written, as clickhouse-local answers no summary. Each run is one attempt, so
        `dedup` changes nothing here, and every parameter is inlined, so `form_params`
        does not either."""
        # A local process cannot keep mutating after it exits. Await the mutation here;
        # the store's next poll still reads its real system.mutations receipt.
        sql = re.sub(
            r"\b((?:lightweight_deletes_sync|mutations_sync)\s*=\s*)0\s*$",
            r"\g<1>2",
            sql,
        )
        run([*_external_tables(external_data, self.path), sql], "SELECT 1", params, path=self.path)
        return 0

    async def insert(
        self,
        table: str,
        rows: list[dict[str, Any]],
        settings: Any = None,
        *,
        required_columns: Any = frozenset(),
    ) -> None:
        # Every column a row names is inserted: there is no projection to keep them from.
        if table in _UNREAD and table not in self.tables:
            return
        for r in rows:
            cols = ", ".join(r)
            data = json.dumps(r, default=str)
            await self.execute(
                f"INSERT INTO {table} ({cols}) SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
            )

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: Any = None,
        external_data: Any = None,
    ) -> list[Any]:
        lines = _output(
            _external_tables(external_data, self.path),
            sql,
            params,
            path=self.path,
            fmt="JSONCompactEachRowWithNamesAndTypes",
            settings=settings,
            config=self.config,
        )
        names, types, *rows = lines
        # A DateTime column as the driver answers it: a datetime, not JSON text, also
        # inside Nullable or a SimpleAggregateFunction such as max(bumped_at).
        dated = [_unwrap(t).startswith("DateTime") for t in types]
        return [
            {
                k: datetime.fromisoformat(v) if d and isinstance(v, str) else v
                for k, d, v in zip(names, dated, row, strict=True)
            }
            for row in rows
        ]

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        rows = await self.query_all(sql, params)
        return rows[0] if rows else None

    async def raw_bytes(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> bytes:
        """What `sql` prints in the FORMAT it names, as bytes (as the server's
        `raw_bytes` answers a RowBinary or RawBLOB read)."""
        return _raw(sql, params, path=self.path)

    @asynccontextmanager
    async def raw_stream(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        """What `sql` prints in the FORMAT it names, in chunks cut at odd places, as the
        server's `raw_stream` hands a response over."""
        body = _raw(sql, params, path=self.path)

        async def chunks() -> AsyncIterator[bytes]:
            for at in range(0, len(body), STREAM_CHUNK_BYTES):
                yield body[at : at + STREAM_CHUNK_BYTES]

        yield chunks()

    def rows_read(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> int:
        """The rows ClickHouse read to answer `sql` under `settings`, subqueries
        included."""
        lines = _output(
            [], sql, params, path=self.path, fmt="JSONEachRowWithProgress", settings=settings
        )
        return int([line for line in lines if "progress" in line][-1]["progress"]["read_rows"])


def _external_tables(data: Any, path: Path) -> list[str]:
    """The statements that make each file of `data` (the driver's ExternalData) the
    temporary table of its name that ClickHouse makes of an external table, which
    clickhouse-local does not take: written beside the database under `path`, read in."""
    if data is None:
        return []
    statements = []
    for file in data.files:
        written = path / f"{file.name}.external"
        written.write_bytes(file.data)
        statements += [
            f"CREATE TEMPORARY TABLE {file.name} ({file.structure}) ENGINE = Memory",
            f"INSERT INTO {file.name} FROM INFILE '{written}' FORMAT {file.fmt}",
        ]
    return statements


class FieldBoundCH(KeptCH):
    """KeptCH that refuses a read binding a parameter longer than one form field carries
    (`server.core.ch_params.FIELD_BYTES`), as ClickHouse refuses one past its
    `http_max_field_value_size`; `statements` counts the reads."""

    statements = 0

    def _bound(self, params: dict[str, Any] | None) -> None:
        for name, value in (params or {}).items():
            size = len(format_bind_value(value).encode())
            assert size <= FIELD_BYTES, f"{name}: {size} bytes"
        self.statements += 1

    async def query_all(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        settings: Any = None,
        external_data: Any = None,
    ) -> list[Any]:
        self._bound(params)
        return await super().query_all(sql, params, settings=settings, external_data=external_data)

    async def raw_bytes(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> bytes:
        self._bound(params)
        return await super().raw_bytes(sql, params, settings=settings)
