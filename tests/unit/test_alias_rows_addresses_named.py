"""`alias_rows.addresses_named`: the forms an alias row of the org holds, in any state and
whoever entered it, read in one statement on the head of the memory authority, and a read
that fails raises; under each authority."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import alias_rows, pg_alias_rows
from server.auth.alias_rows import PENDING, REMOVED, VERIFIED
from server.core import ch as ch_module
from server.core import mode_steps, pg
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ROWS = [
    ("kim", "kim@example.com", PENDING, "admin"),
    ("lee", "lee@example.com", VERIFIED, "directory"),
    ("ann", "ann@example.com", REMOVED, "admin"),
]


def _row(person: str, address: str, state: str, origin: str, org: str = "acme") -> dict[str, Any]:
    return {
        "org": org,
        "person": person,
        "address": address,
        "origin": origin,
        "state": state,
        "entered_by": "op",
        "proved_at": None,
        "version": 1,
    }


class _Stores:
    """Each store's statements, and which one this authority must not send."""

    def __init__(self) -> None:
        self.ch: list[str] = []
        self.pg: list[tuple[str, tuple[Any, ...]]] = []
        self.sequential: list[bool] = []
        self.rows = [_row(*r) for r in ROWS]
        self.fail = False


@pytest.fixture(params=["clickhouse", "postgres"])
def stores(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> _Stores:
    s = _Stores()
    monkeypatch.setattr(settings, "storage_authority", request.param)

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        s.ch.append(sql)
        s.sequential.append(ch_module.sequential_reads_active())
        if s.fail:
            raise ConnectionError("down")
        wanted = [v for k, v in params.items() if k.startswith("address")]
        flat = {a for v in wanted for a in (v if isinstance(v, list) else [v])}
        return [r for r in s.rows if r["org"] == params["org"] and r["address"] in flat]

    ch = RecordingCH().on("FROM loom.person_aliases", answer)
    ch.install(monkeypatch, "server.auth.alias_rows")

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        s.pg.append((sql, args))
        if s.fail:
            raise ConnectionError("down")
        org, addresses = args[0], set(args[1])
        return [r for r in s.rows if r["org"] == org and r["address"] in addresses]

    async def ready(step: str) -> None:
        return None

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(mode_steps, "ready", ready)
    return s


async def test_a_form_held_in_any_state_by_any_writer_is_named(stores: _Stores) -> None:
    forms = ["KIM@example.com", "lee@example.com", "ann@example.com", "nobody@example.com"]
    found = await alias_rows.addresses_named("acme", forms)
    assert found == {"kim@example.com", "lee@example.com", "ann@example.com"}
    # One statement over the whole set, on the authority's own store alone.
    if pg.enabled():
        assert len(stores.pg) == 1 and stores.ch == []
        sql, args = stores.pg[0]
        assert "FROM loom.person_aliases" in sql and "address = ANY($2::text[])" in sql
    else:
        assert len(stores.ch) == 1 and stores.pg == [] and stores.sequential == [True]


async def test_another_orgs_alias_is_not_named(stores: _Stores) -> None:
    stores.rows = [_row("kim", "kim@example.com", VERIFIED, "admin", org="other")]
    assert await alias_rows.addresses_named("acme", ["kim@example.com"]) == set()


async def test_no_form_sends_no_statement(stores: _Stores) -> None:
    assert await alias_rows.addresses_named("acme", ["", ""]) == set()
    assert stores.ch == [] and stores.pg == []


async def test_a_failed_read_raises(stores: _Stores) -> None:
    stores.fail = True
    with pytest.raises(ConnectionError):
        await alias_rows.addresses_named("acme", ["kim@example.com"])


async def test_under_postgres_a_form_no_row_can_hold_leaves_the_rest_answered(
    stores: _Stores,
) -> None:
    if not pg.enabled():
        pytest.skip("the Postgres branch")
    found = await alias_rows.addresses_named("acme", ["kim@example.com", "x\x00@example.com"])
    assert found == {"kim@example.com"}


async def test_under_postgres_the_read_waits_for_the_aliases_copy(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not pg.enabled():
        pytest.skip("the Postgres branch")

    async def open_step(step: str) -> None:
        raise mode_steps.StepOpen(step)

    monkeypatch.setattr(mode_steps, "ready", open_step)
    with pytest.raises(mode_steps.StepOpen):
        await alias_rows.addresses_named("acme", ["kim@example.com"])
    assert stores.pg == []
    assert pg_alias_rows.STEP == "table_copied:person_aliases"
