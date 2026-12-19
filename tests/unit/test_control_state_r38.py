"""R38: the fence is judged again after chDB stages a document's temporary table, before the
durable statement (review 4988821055)."""

from __future__ import annotations

from typing import Any

import pytest
from clickhouse_connect.driver.external import ExternalData

from server.core import ch, chdb
from server.core.errors import LoomServerError


class _Conn:
    """A chDB connection that records each statement and runs `on_staged` once the table
    that holds the document has been filled."""

    def __init__(self, on_staged: Any) -> None:
        self.sent: list[str] = []
        self._on_staged = on_staged

    def command(self, sql: str, data: Any = None, **_: Any) -> str:
        self.sent.append(sql)
        if (
            sql.startswith("INSERT INTO `control_doc` FORMAT")
            or "FORMAT" not in sql
            and (sql.startswith("CREATE TEMPORARY") and "_loom_fenced_rows" in sql)
        ):
            self._on_staged()
        return ""

    def insert(self, table: str, *a: Any, **k: Any) -> None:
        self.sent.append(f"insert into {table}")
        self._on_staged()


@pytest.fixture
async def client_of() -> Any:
    clients: list[chdb.AsyncChdbClient] = []

    def make(conn: _Conn) -> chdb.AsyncChdbClient:
        client = chdb.AsyncChdbClient(size=1)
        client._client = lambda: conn  # type: ignore[method-assign]
        clients.append(client)
        return client

    yield make
    for client in clients:
        await client.close()


def _durable(sent: list[str]) -> list[str]:
    return [s for s in sent if s.startswith(("ALTER TABLE", "INSERT INTO loom."))]


async def test_a_lease_that_ends_while_the_document_is_staged_sends_no_durable_statement(
    client_of: Any,
) -> None:
    ended = {"v": False}

    def check() -> None:
        if ended["v"]:
            raise LoomServerError("lease moved")

    conn = _Conn(lambda: ended.update(v=True))
    client = client_of(conn)
    doc = ExternalData(
        file_name="control_doc", data=b"{}", fmt="RawBLOB", structure=["body String"]
    )
    with ch.checked_attempts(check), pytest.raises(LoomServerError, match="lease moved"):
        await client.command(
            "ALTER TABLE loom.control_state UPDATE body = (SELECT body FROM control_doc)",
            external_data=doc,
        )
    assert _durable(conn.sent) == [], conn.sent
    assert conn.sent[-1] == "DROP TEMPORARY TABLE IF EXISTS `control_doc`", "the table is dropped"
    assert list(client._idle) == [conn], "and the connection goes back"


async def test_a_lease_still_held_after_staging_lets_the_statement_run(client_of: Any) -> None:
    conn = _Conn(lambda: None)
    client = client_of(conn)
    doc = ExternalData(
        file_name="control_doc", data=b"{}", fmt="RawBLOB", structure=["body String"]
    )
    with ch.checked_attempts(lambda: None):
        await client.command(
            "ALTER TABLE loom.control_state UPDATE body = (SELECT body FROM control_doc)",
            external_data=doc,
        )
    assert len(_durable(conn.sent)) == 1


async def test_a_lease_that_ends_while_a_guarded_batch_is_staged_sends_no_insert(
    client_of: Any,
) -> None:
    ended = {"v": False}

    def check() -> None:
        if ended["v"]:
            raise LoomServerError("lease moved")

    conn = _Conn(lambda: ended.update(v=True))
    client = client_of(conn)
    with ch.checked_attempts(check), pytest.raises(LoomServerError, match="lease moved"):
        await client.fenced_insert(
            "loom.t",
            [[1]],
            column_names=["k"],
            column_type_names=["UInt8"],
            condition="1",
            settings={},
        )
    assert _durable(conn.sent) == [], conn.sent
    assert conn.sent[-1] == "DROP TEMPORARY TABLE IF EXISTS _loom_fenced_rows"
