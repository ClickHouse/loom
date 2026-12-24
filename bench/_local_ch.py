"""A ClickHouse client over clickhouse-local for the harness tests that run the scale load's
SQL: the memory tables, their versions view, the audit log and the embeddings, as schema.sql
has them. The tests that use it skip without the `clickhouse` binary."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import ddl, view


class KeptLocalCH:
    """A client whose database is kept under `path`. The statements in `setup` run in the
    next read's process, so no merge runs between them."""

    def __init__(self, path: Any) -> None:
        self.path = path
        setup = [
            ddl("memory"),
            ddl("memory_versions"),
            view("memory_versions_mv"),
            ddl("audit_log"),
        ]
        clickhouse_local.run([*clickhouse_local.EMBEDDINGS, *setup], "SELECT 1", path=path)
        self.setup: list[str] = []

    def command(self, sql: str, settings: dict[str, Any] | None = None) -> None:
        clickhouse_local.run([sql], "SELECT 1", path=self.path)

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> Any:
        setup, self.setup = self.setup, []
        rows = clickhouse_local.run(setup, sql, parameters, path=self.path)
        return SimpleNamespace(result_rows=[list(r.values()) for r in rows])
