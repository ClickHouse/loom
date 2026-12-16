"""`speaker_items`: a speaker saga's write-ahead lists in both stores. Postgres is written
first under its authority, a failure there writes neither, and a read takes the union
and writes back what one store lacks, so a replay after a restore of either finds them.

A defect these fail on: a ClickHouse row written ahead of a failed Postgres insert, a
read that trusts one store alone, an older value of a document winning, and an item
list past its bound read in part.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.erasure.domain.scopes import SpeakerScopeTooLarge
from server.erasure.store import speaker_items
from tests.unit.speaker_world import ERASURE_ID, NS, ORG, WHEN

# Values as the saga writes them: sorted keys, compact.
DOC = ("document", NS, "zoom://m1", '{"rev":2,"turns":1}')
NEWER = ("document", NS, "zoom://m1", '{"rev":3,"turns":2}')
HELD = ("held", NS, "zoom://m2", "")
KEY = ("decision", NS, json.dumps([NS, "extractor", "-", "-", "k1"]), "")


class Stores:
    def __init__(self, *, pg_on: bool = True) -> None:
        self.pg_on = pg_on
        self.ch_rows: list[tuple[str, str, str, str]] = []
        self.pg_rows: list[tuple[str, str, str, str]] = []
        self.order: list[str] = []
        self.pg_fails = False

    # ClickHouse
    async def insert(self, table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        self.order.append("ch")
        self.ch_rows += [(r["kind"], r["namespace"], r["key"], r["value"]) for r in rows]

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert "FINAL" in sql and params["cap"] == speaker_items.MAX_ITEMS + 1
        return [
            dict(zip(("kind", "namespace", "key", "value"), r, strict=True)) for r in self.ch_rows
        ]

    # Postgres
    async def execute(self, sql: str, org: str, erasure_id: str, *cols: list[str]) -> None:
        self.order.append("pg")
        if self.pg_fails:
            raise RuntimeError("postgres down")
        self.pg_rows += list(zip(*cols, strict=True))

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        assert args[-1] == speaker_items.MAX_ITEMS + 1
        return [
            dict(zip(("kind", "namespace", "key", "value"), r, strict=True)) for r in self.pg_rows
        ]


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> Stores:
    s = Stores()
    monkeypatch.setattr(speaker_items.pg, "enabled", lambda: s.pg_on)
    monkeypatch.setattr(speaker_items.pg, "execute", s.execute)
    monkeypatch.setattr(speaker_items.pg, "fetch", s.fetch)
    return s


async def test_postgres_is_written_first_and_its_failure_writes_neither(stores: Stores) -> None:
    await speaker_items.insert_items(ORG, ERASURE_ID, WHEN, [DOC], ch=stores)  # type: ignore[arg-type]
    assert stores.order == ["pg", "ch"]
    stores.pg_fails = True
    with pytest.raises(RuntimeError):
        await speaker_items.insert_items(ORG, ERASURE_ID, WHEN, [HELD], ch=stores)  # type: ignore[arg-type]
    assert HELD not in stores.ch_rows


async def test_a_read_takes_the_union_and_writes_back_what_each_store_lacks(
    stores: Stores,
) -> None:
    stores.pg_rows = [DOC, KEY]
    stores.ch_rows = [NEWER, HELD]
    items = await speaker_items.read_items(ORG, ERASURE_ID, WHEN, ch=stores)  # type: ignore[arg-type]
    assert items.documents == {NS: {"zoom://m1": {"rev": 3, "turns": 2}}}
    assert items.held == {NS: frozenset({"zoom://m2"})}
    assert items.decisions == ((NS, "extractor", "-", "-", "k1"),)
    assert set(stores.pg_rows) >= {NEWER, HELD}
    assert KEY in stores.ch_rows
    # Read again, nothing is missing: no write.
    stores.order.clear()
    await speaker_items.read_items(ORG, ERASURE_ID, WHEN, ch=stores)  # type: ignore[arg-type]
    assert stores.order == []


async def test_the_larger_revision_of_a_document_wins_whichever_store_holds_it() -> None:
    assert speaker_items.of_rows([NEWER, DOC]).documents[NS]["zoom://m1"]["rev"] == 3
    assert speaker_items.of_rows([DOC, NEWER]).documents[NS]["zoom://m1"]["rev"] == 3


async def test_more_items_than_the_bound_are_never_read_in_part(stores: Stores) -> None:
    stores.ch_rows = [("held", NS, f"zoom://m{i}", "") for i in range(speaker_items.MAX_ITEMS + 1)]
    with pytest.raises(SpeakerScopeTooLarge):
        await speaker_items.read_items(ORG, ERASURE_ID, WHEN, ch=stores)  # type: ignore[arg-type]


async def test_the_clickhouse_authority_reads_and_writes_only_clickhouse(stores: Stores) -> None:
    stores.pg_on = False
    await speaker_items.insert_items(ORG, ERASURE_ID, WHEN, [DOC], ch=stores)  # type: ignore[arg-type]
    items = await speaker_items.read_items(ORG, ERASURE_ID, WHEN, ch=stores)  # type: ignore[arg-type]
    assert stores.order == ["ch"]
    assert stores.pg_rows == []
    assert items.documents[NS]["zoom://m1"]["rev"] == 2
