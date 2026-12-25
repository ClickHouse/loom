# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An entity catalogue's removal guard on the test's own ClickHouse, through the real router
and the catalogue worker's pass in this process, with `live_catalogue_stub`'s operation
answering fewer instances than before.

A partition that lost more rows than the keep ratio allows is held with its records live,
while a partition within it applies and retires the record its snapshot no longer holds; a
namespace admin's dry run changes nothing, and the confirmation it previews is audited and
lets the next run retire the held partition's records; and a record retired before the
history window is deleted with every version of its key.

Skips without LOOM_CH_HOST."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    live_targets,
    post,
)
from tests.integration.test_entity_catalog import (  # noqa: F401 — fixture reuse
    NAME,
    NS,
    OPERATION,
    CatalogueStub,
    live_catalogue_stub,
)

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)


def _answering_without(monkeypatch: pytest.MonkeyPatch, *gone: str) -> None:
    """Every later run's answer leaves out the instances `gone`, as an upstream that
    deleted them."""
    from server.live.app import broker

    real = broker.run_service

    async def run_service(*args: Any, **kw: Any) -> Any:
        result = await real(*args, **kw)
        if result.table is None:
            return result
        at = [name for name, _type in result.table.columns].index("id")
        rows = tuple(r for r in result.table.rows if r[at] not in gone)
        table = dataclasses.replace(result.table, rows=rows, total=len(rows), sizes=())
        return dataclasses.replace(result, table=table, rows=len(rows))

    monkeypatch.setattr(broker, "run_service", run_service)


def _states(stub: CatalogueStub) -> dict[str, str]:
    """{key: state} of the catalogue's records."""
    return {r["key"]: r["state"] for r in stub.records()}


async def test_a_partition_that_lost_its_rows_is_held_until_an_admin_confirms_it(
    live_catalogue_stub: CatalogueStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a held partition's records retire before a confirmation, an accepted
    partition keeps a record its snapshot no longer holds, the dry run changes anything,
    or a confirmation lands without its audit row or leaves the partition's records
    live."""
    stub = live_catalogue_stub
    await stub.approve()
    await stub.run()
    assert set(_states(stub).values()) == {"live"}

    # West loses both its instances, past the keep ratio; east one of its two, within it.
    _answering_without(monkeypatch, "abc", "db-2", "web-1")
    await stub.run()
    assert _states(stub) == {
        "abc": "retired",
        "api-1": "live",
        "api-2": "live",
        "db-1": "live",
        "db-2": "live",
        "web-1": "live",
    }
    [card] = await stub.cards()
    assert (card["state"], card["rows"]) == ("held", 5)
    held = {p["name"]: p["held"] for p in card["partitions"] if p["held"]}
    assert list(held) == ["west"]
    assert (held["west"]["proposed"], held["west"]["agreeing_runs"]) == (0, 0)

    where = {
        "org": stub.org,
        "namespace": NS,
        "source_name": NAME,
        "operation": OPERATION,
        "partition": "west",
    }
    dry = await post(stub.client, stub.admin, "live.catalogue.confirm", where)
    assert dry.status_code == 200, dry.text[:800]
    preview = dry.json()
    assert (preview["confirmed"], preview["accepted_rows"], preview["proposed_rows"]) == (
        False,
        2,
        0,
    )
    assert preview["would_retire"] == 2
    [card] = await stub.cards()
    assert card["state"] == "held"

    confirmed = await post(
        stub.client,
        stub.admin,
        "live.catalogue.confirm",
        {**where, "preview_sha256": preview["preview_sha256"]},
    )
    assert confirmed.status_code == 200, confirmed.text[:800]
    assert (confirmed.json()["confirmed"], confirmed.json()["refresh_requested"]) == (True, True)
    [(actor, subject)] = stub.ch.query(
        "SELECT actor, subject FROM loom.audit_log "
        "WHERE org = {org:String} AND event_type = 'live.catalogue.confirm'",
        parameters={"org": stub.org},
    ).result_rows
    assert actor.endswith(f"admin-{NS}@example.com")
    assert json.loads(subject)["partition"] == "west"
    # Nothing retires before the run that applies the confirmed count.
    assert _states(stub)["web-1"] == "live"

    await stub.run()
    assert _states(stub) == {
        "abc": "retired",
        "api-1": "live",
        "api-2": "live",
        "db-1": "live",
        "db-2": "retired",
        "web-1": "retired",
    }
    [card] = await stub.cards()
    assert (card["state"], card["rows"]) == ("fresh", 3)
    assert [p["name"] for p in card["partitions"]] == ["east", "north"]
    again = await post(stub.client, stub.admin, "live.catalogue.confirm", where)
    assert (again.status_code, again.json()["detail"]["reason"]) == (409, "not_held")


async def test_a_record_retired_before_the_history_window_is_deleted(
    live_catalogue_stub: CatalogueStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a record retired past the history window stays, an older version of its
    key comes back, or a record inside the window is deleted."""
    from server.settings import settings

    stub = live_catalogue_stub
    await stub.approve()
    await stub.run()
    _answering_without(monkeypatch, "abc", "api-2")
    await stub.run()
    assert (_states(stub)["abc"], _states(stub)["api-2"]) == ("retired", "retired")

    # A later version of abc's row, retired two days ago.
    stub.ch.command(
        "INSERT INTO loom.entity_records SELECT * REPLACE (version + 1 AS version, "
        "retired_at - toIntervalDay(2) AS retired_at) FROM loom.entity_records FINAL "
        "WHERE org = {org:String} AND key = 'abc'",
        parameters={"org": stub.org},
    )
    monkeypatch.setattr(settings, "knowledge_entity_catalog_history_days", 1)
    await stub.run()
    assert _states(stub) == {
        "api-1": "live",
        "api-2": "retired",
        "db-1": "live",
        "db-2": "live",
        "web-1": "live",
    }
    [(versions,)] = stub.ch.query(
        "SELECT count() FROM loom.entity_records WHERE org = {org:String} AND key = 'abc'",
        parameters={"org": stub.org},
    ).result_rows
    assert versions == 0
