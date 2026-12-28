"""A bot's `memory.record.write` takes the label its run's reads give it, against a real
ClickHouse through the real routes in this process on a server that requires a token
(`test_write_label_rules.served`, docs/architecture/labels.md#typed-records).

Bot x writes records of schema `rota_owner` into `notes`. A write that declares nothing
after a run that read nothing is refused 422 `derivation_required` and stores nothing; the
same write declaring `labels: []` is stored in `notes`, its label checked. One token, two
runs: its token run read `r1`, and a run that read `notes` alone stores its record in
`notes`, with `r1` named on the audit row (`token_run_excluded`); a second run that read
`r1` is refused 422 `label_too_wide` with cause `record`, and stores no record in `notes`
or its derived shadow. The cases read the stored rows from ClickHouse, so they skip under
the Postgres authority, whose refusal of a removal its writer's memory row does not carry
`tests/unit/test_record_write_label.py` covers.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.memory.app import run_reads
from tests.integration.label_world import assert_derivation_required
from tests.integration.label_world import labelled_reads as labelled_reads
from tests.integration.test_write_label_rules import (  # noqa: F401 — fixture reuse
    NS,
    World,
    X,
    _read,
    served,
    world,
)

pytestmark = pytest.mark.asyncio

SCHEMA: dict[str, Any] = {
    "name": "rota_owner",
    "fields": [{"name": "owner", "type": "string", "required": True}],
    "created_by": "record-label-test",
}


def _record(key: str, **declared: Any) -> dict[str, Any]:
    fields = {"owner": {"value": f"Owner of {key}."}}
    body = {"namespace": NS, "agent": "a", "memory_key": key, "schema_name": SCHEMA["name"]}
    return {**body, "fields": fields, **declared}


async def _stored(w: World, key: str) -> list[tuple[str, list[str]]]:
    """The namespace and label of each live record at `key`, the shadow's included."""
    rows = await w.rows("loom.memory_records", "memory_key", key)
    return sorted((str(r["namespace"]), list(r["input_namespaces"])) for r in rows)


async def _audited(w: World, key: str) -> dict[str, Any]:
    """The subject of the `memory.record.write` audit row of `key`, once it landed."""
    sql = (
        "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
        " AND event_type = 'memory.record.write'"
        " AND JSONExtractString(subject, 'memory_key') = {k:String}"
        " SETTINGS select_sequential_consistency = 1"
    )
    for _ in range(50):
        row = await w.store.query_one(sql, {"org": w.org, "k": key})
        if row:
            return dict(json.loads(row["subject"]))
        await asyncio.sleep(0.2)
    raise AssertionError(f"no memory.record.write audit row of {key}")


async def test_a_bots_record_that_declares_nothing_after_reading_nothing_is_refused(
    world: World,  # noqa: F811
) -> None:
    w = world
    await w.ok(w.admin, "memory_schema.register", {"namespace": NS, **SCHEMA})
    assert_derivation_required(await w.op(w.x, "memory.record.write", _record("rota")))
    assert await _stored(w, "rota") == []
    # Content from outside Loom, declared: stored in the target, its label checked.
    wrote = await w.ok(w.x, "memory.record.write", _record("rota", labels=[]))
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [])
    assert await _stored(w, "rota") == [(NS, [])]
    audited = await _audited(w, "rota")
    assert (audited["writer_rule"], audited["declaration"]) == ("bot", "external")


async def test_a_record_after_a_restricted_read_is_refused_and_one_after_its_target_stored(
    world: World,  # noqa: F811
) -> None:
    from server.auth.jwt import mint_token

    w, bot = world, X
    assert bot is not None
    await w.ok(w.admin, "memory_schema.register", {"namespace": NS, **SCHEMA})
    # A token run that read r1, then a run that read the target alone: the run counts.
    token = mint_token("sa:x", w.org, [NS], ["writer"], ttl_seconds=600, jti=bot.token_id)
    await _read(w.org, f"tok:{bot.token_id}::", bot, "r1")
    await run_reads.begin(w.org, "y1", bot)
    await _read(w.org, "run:y1", bot, NS)
    wrote = await w.ok(token, "memory.record.write", _record("rota"), **{"X-Loom-Run-Id": "y1"})
    assert (wrote["label_checked"], wrote["input_namespaces"]) == (True, [])
    assert await _stored(w, "rota") == [(NS, [])]
    audited = await _audited(w, "rota")
    assert (audited["writer_rule"], audited["token_run_excluded"]) == ("bot", ["r1"])

    # A run that read r1: every reader of the target would be served the record.
    await run_reads.begin(w.org, "y2", bot)
    await _read(w.org, "run:y2", bot, "r1")
    refused = await w.op(token, "memory.record.write", _record("leave"), **{"X-Loom-Run-Id": "y2"})
    assert refused.status_code == 422, refused.text[:400]
    detail = refused.json()["detail"]
    assert (detail["reason"], detail["cause"], detail["limit"], detail["namespaces"]) == (
        "label_too_wide",
        "record",
        0,
        ["r1"],
    ), detail
    assert await _stored(w, "leave") == []
