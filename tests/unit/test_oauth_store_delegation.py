"""A public client's refresh grant is stored under a record type of its own, which a build
that knows only sign-in sessions never reads, with the consent it was issued under; a
sign-in session's grant keeps its type and names no consent. The read takes either."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import oauth_store
from server.auth.oauth_store import ClickHouseStore, Grant


def _grant(**over: Any) -> Grant:
    g: Grant = {
        "client_id": "https://notes.example.com/oauth/client.json",
        "redirect_uri": "",
        "code_challenge": "",
        "subject": "ada",
        "org": "acme",
        "namespaces": [],
        "roles": [],
        "exp": 2_000_000_000,
        "family": "fam-1",
        "generation": 3,
        "upstream_refresh": "",
    }
    return {**g, **over}  # type: ignore[typeddict-item]


class _Rows:
    """ClickHouse answering one stored row, recording each statement."""

    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self.row = row
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.inserted: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self.sent.append((sql, params))
        return None if self.row is None else dict(self.row)

    async def insert(self, table: str, rows: list[dict[str, Any]], *_: Any, **__: Any) -> None:
        self.inserted += rows


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> tuple[ClickHouseStore, _Rows]:
    store, ch = ClickHouseStore(), _Rows()
    monkeypatch.setattr(store, "_ch", lambda: ch)
    return store, ch


async def test_a_public_clients_grant_keeps_its_type_and_consent_through_the_store(
    rows: tuple[ClickHouseStore, _Rows],
) -> None:
    store, ch = rows
    await store._save_refresh_grant("rid", _grant(kind="delegation", consent_id="c-1"))
    [(version_read, params)] = ch.sent
    assert params["t"] == "public_delegation_refresh"
    [row] = ch.inserted
    assert (row["record_type"], row["consent_id"]) == ("public_delegation_refresh", "c-1")
    ch.row, ch.sent = row, []
    got = await store.refresh_grant("rid")
    assert got is not None
    assert (got["kind"], got["consent_id"], got["generation"]) == ("delegation", "c-1", 3)
    [(read, params)] = ch.sent
    assert "WHERE record_type IN {ts:Array(String)} AND id = {id:String}" in read
    assert "consent_id" in read
    assert params["ts"] == ["session_refresh", "public_delegation_refresh"]


def test_a_sign_in_sessions_grant_names_no_consent() -> None:
    row = oauth_store._refresh_row("rid", _grant(), 1)
    assert (row["record_type"], row["consent_id"]) == ("session_refresh", "")
    got = oauth_store._grant(row)
    assert "kind" not in got and "consent_id" not in got
