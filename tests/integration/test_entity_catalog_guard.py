# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""An entity catalogue's removal guard on the test's own ClickHouse, through the real router
and the catalogue worker's pass in this process, with `live_catalogue_stub`'s operation
answering fewer instances than before.

A partition that lost more rows than the keep ratio allows is held with its records live,
listed to an org admin by `ops.incidents`, which names no partition, and counted by the
held partitions gauge, while a partition within it applies and retires the record its snapshot no longer holds; a
namespace admin's dry run changes nothing, and the confirmation it previews is audited and
lets the next run retire the held partition's records, which a read still serves and
resolves inside the history window. A record retired before the window is deleted with every
version of its key, an unmerged live one included, while a version written past its key's
own cut stays. A catalogue no approved spec declares retires its records on the second
pass that misses it, and once past the window they are deleted and its state marked
purged.

Skips without LOOM_CH_HOST."""

from __future__ import annotations

import dataclasses
import json
from datetime import timedelta
from typing import Any

import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    live_targets,
    post,
)
from tests.integration.test_entity_catalog import (  # noqa: F401 — fixture reuse
    KIND,
    NAME,
    NS,
    OPERATION,
    CatalogueStub,
    live_catalogue_stub,
    spec,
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


def _versions(stub: CatalogueStub, key: str) -> list[tuple[str, int]]:
    """(state, version) of every stored version of `key`'s row, merged or not, oldest
    first."""
    rows = stub.ch.query(
        "SELECT toString(state), version FROM loom.entity_records "
        "WHERE org = {org:String} AND key = {key:String} ORDER BY version",
        parameters={"org": stub.org, "key": key},
    ).result_rows
    return [(str(state), int(version)) for state, version in rows]


def _rewritten(stub: CatalogueStub, key: str, version: int, change: str) -> None:
    """A new version of `key`'s row at `version`, its columns as the newest version's but
    for `change`, a REPLACE list."""
    stub.ch.command(
        f"INSERT INTO loom.entity_records SELECT * REPLACE ({{v:UInt64}} AS version, {change}) "
        "FROM loom.entity_records FINAL WHERE org = {org:String} AND key = {key:String}",
        parameters={"org": stub.org, "key": key, "v": version},
    )


async def _read_as_viewer(stub: CatalogueStub, address: str) -> tuple[Any, Any]:
    """The record a read of `address` serves a viewer of the catalogue's namespace, as a
    fetch describes it, and its resolution."""
    from server.auth.context import current_auth_var
    from server.auth.jwt import AuthInfo
    from server.memory.app import entity_read
    from server.operations.base import Role

    reader = AuthInfo(
        subject="ana", org=stub.org, namespaces=[NS], roles=[Role.VIEWER], is_service_account=False
    )
    held = current_auth_var.set(reader)
    try:
        served = (await entity_read.served_records(stub.org, [address])).get(address)
        view = None if served is None else await entity_read.describe_served(stub.org, served)
        resolved = await entity_read.resolve(stub.org, [address])
    finally:
        current_auth_var.reset(held)
    return view, resolved[address]


async def test_a_partition_that_lost_its_rows_is_held_until_an_admin_confirms_it(
    live_catalogue_stub: CatalogueStub, monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> None:
    """Fails when a held partition's records retire before a confirmation, the hold is not
    listed to an org admin or counted by the gauge, an accepted partition keeps a record its
    snapshot no longer holds, the dry run changes anything, a confirmation lands without
    its audit row or leaves the partition's records live, or a read stops serving or
    resolving a retired record inside the history window."""
    from server.memory.app import entity_read
    from server.observability import otel_probes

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
    assert (held["west"]["accepted"], held["west"]["proposed"]) == (2, 0)
    assert held["west"]["agreeing_runs"] == 0

    lead = mint_test_token(
        org=stub.org, roles=["org_admin"], subject="lead-fleet", is_service_account=False
    )
    answered = await post(stub.client, lead, "ops.incidents", {"org": stub.org})
    assert answered.status_code == 200, answered.text[:800]
    sources = answered.json()["sources"]
    assert sources["catalogues_held"] == 1
    [incident] = sources["catalogues_held_sample"]
    named = ("namespace", "source_name", "operation", "accepted_rows", "status")
    assert [incident[k] for k in named] == [NS, NAME, OPERATION, 2, "catalogue_held"]
    assert "partition" not in incident  # a value of the upstream's rows
    assert incident["proposed_rows"] == 0 and incident["held_since"]
    # The gauge sums the deployment's holds, other tests' among them.
    [(partitions_held, labels)] = otel_probes._probe_held_catalogues(stub.ch)
    assert partitions_held >= 1 and labels == {}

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
    # Inside the history window a read still serves and resolves a retired record.
    view, resolution = await _read_as_viewer(stub, f"entity:{KIND}/web-1")
    assert view is not None and view.state == "retired" and view.retired_at is not None
    assert resolution != entity_read.UNRESOLVED


async def test_a_record_past_the_history_window_goes_with_every_version_up_to_its_cut(
    live_catalogue_stub: CatalogueStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under paused merges, so a retired key keeps its live version beside the retired one.
    Fails when a record retired before the history window stays, its older live version is
    left to come back under FINAL (a delete by state), a record inside the window is
    deleted, or a version written between the read of the cuts and the delete, past its
    key's own cut, goes with the key's older versions (one cut for every key)."""
    from server.knowledge.app import item_links_write
    from server.settings import settings
    from tests.integration._versions_kept import versions_kept

    stub = live_catalogue_stub
    await stub.approve()
    async with versions_kept(stub.org, "loom.entity_records"):
        await stub.run()
        # Each region loses one of its two instances, within the keep ratio.
        _answering_without(monkeypatch, "abc", "api-2", "db-2")
        await stub.run()
        assert [state for state, _ in _versions(stub, "abc")] == ["live", "retired"]
        # abc and db-2 retired two days ago, past a one-day window, db-2's at the later
        # version; api-2 stays inside it.
        newest = max(_versions(stub, "abc")[-1][1], _versions(stub, "db-2")[-1][1])
        abc_cut, revived = newest + 1, newest + 2
        moved = "retired_at - toIntervalDay(2) AS retired_at"
        _rewritten(stub, "abc", abc_cut, moved)
        _rewritten(stub, "db-2", newest + 10, moved)
        retract = item_links_write.retract_aliases

        async def retract_then_write_again(*args: Any, **kw: Any) -> int:
            retracted = await retract(*args, **kw)
            # abc is live again between the read of the cuts and the delete: past its own
            # cut, short of db-2's.
            _rewritten(stub, "abc", revived, "'live' AS state, NULL AS retired_at")
            return retracted

        monkeypatch.setattr(item_links_write, "retract_aliases", retract_then_write_again)
        monkeypatch.setattr(settings, "knowledge_entity_catalog_history_days", 1)
        await stub.run()
    # No version of db-2 is left, merged or not, and abc keeps only its newer one.
    assert _versions(stub, "db-2") == []
    assert _versions(stub, "abc") == [("live", revived)]
    assert _states(stub) == {
        "abc": "live",
        "api-1": "live",
        "api-2": "retired",
        "db-1": "live",
        "web-1": "live",
    }


async def test_a_catalogue_no_approved_spec_declares_retires_and_then_purges_its_records(
    live_catalogue_stub: CatalogueStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a catalogue dropped from its source's approved spec keeps its records live
    past the second pass that misses it, keeps their counts, keeps them past the history
    window, or is not marked purged once none is left."""
    from server.core.ch import own_write_reads
    from server.core.datetimes import iso_utc_ms, parse_iso_aware
    from server.knowledge.store import entity_catalog_state
    from server.settings import settings

    stub = live_catalogue_stub
    await stub.approve()
    await stub.run()
    stored = await post(
        stub.client, stub.admin, "live.source.set_spec", {**stub.where, "spec": spec()}
    )
    assert stored.status_code == 200, stored.text[:800]
    changes = [(c["operation"], c["change"]) for c in stored.json()["catalogue_changes"]]
    assert changes == [(OPERATION, "removed")]
    stub.digest = stored.json()["digest"]
    await stub.approve()
    await stub.run()  # the first pass that misses it
    assert set(_states(stub).values()) == {"live"}
    await stub.run()  # the second, `refresh_s` (0 here) or more after the first
    assert set(_states(stub).values()) == {"retired"}

    key = f"{NAME}:{OPERATION}"

    async def state() -> Any:
        with own_write_reads():
            return await entity_catalog_state.read_state(stub.org, NS, key)

    removed = await state()
    assert (removed.state, removed.rows, removed.partitions) == ("removed", 0, {})
    # The removal, the last run before it and every retirement two days back, past a
    # one-day window: a run later than the removal would have the catalogue removed again.
    stub.ch.command(
        "INSERT INTO loom.entity_records SELECT * REPLACE (version + 1 AS version, "
        "retired_at - toIntervalDay(2) AS retired_at) FROM loom.entity_records FINAL "
        "WHERE org = {org:String}",
        parameters={"org": stub.org},
    )
    back = iso_utc_ms(parse_iso_aware(removed.removed_at) - timedelta(days=2))
    moved = removed.model_copy(update={"removed_at": back, "last_attempt_at": back})
    await entity_catalog_state.write_catalog_state(stub.org, NS, key, moved)
    monkeypatch.setattr(settings, "knowledge_entity_catalog_history_days", 1)
    await stub.run()
    assert stub.records() == []
    assert not (await state()).purged
    await stub.run()  # finds none left
    assert (await state()).purged
