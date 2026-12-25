"""knowledge.suites.decision_sample action=report on the real schema: a fresh task reports
every figure `too_few` and nothing below the gate, stores one report row that `get` reads
back without writing, and leaves the alert's query with nothing below the gate; a closed
task leaves that query. A namespace with no task answers `none` and writes nothing.

Documents run in-process; the op goes to the server. Skips without LOOM_BASE_URL and
LOOM_CH_HOST.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.core.decision_origins import RELEASED_DEFAULT_ORIGINS
from tests.integration.test_decision_strata_draw import (
    RULE,
    _call,
    _namespace,
    _ok,
    _person,
    _rows,
)
from tests.integration.test_decision_strata_draw import client as client  # the fixture
from tests.integration.test_decision_strata_draw import org as org  # the fixture

pytestmark = pytest.mark.asyncio


async def _below(org: str) -> list[dict[str, Any]]:
    """The org's rows of the alert runbook's query: open tasks' reports and their origins
    below the gate."""
    from server.core.ch import get_client
    from server.observability.otel_probes import DECISION_STRATA_BELOW

    got = await get_client().query_all(
        f"SELECT * FROM ({DECISION_STRATA_BELOW}) WHERE org = {{org:String}}",
        {"org": org},
        settings={"do_not_merge_across_partitions_select_final": 1},
    )
    return [dict(r) for r in got]


def _reports(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r["row_kind"] == "report"]


async def test_a_fresh_task_reports_nothing_below_the_gate_and_get_reads_it_back(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a fresh task's figure reads other than `too_few`, an origin is below the
    gate, the report is not stored once with the task, a get after it answers other
    figures or writes, or a closed task's report stays in the alert's query."""
    ns, _ = await _namespace(org)
    admin = _person(mint_test_token, org, ns)
    drawn = await _ok(client, admin, org, ns, action="draw", rule=RULE)
    before = await _ok(client, admin, org, ns, action="get")
    assert (before["figures"], before["below_gate"], before["reported_at"]) == ({}, [], None)
    assert before["public_default_origins"] == list(RELEASED_DEFAULT_ORIGINS)

    out = await _ok(client, admin, org, ns, action="report")
    assert out["task_id"] == drawn["task_id"]
    assert list(out["figures"]) == RULE["origins"]
    states = {f["state"] for figs in out["figures"].values() for f in figs.values()}
    assert states == {"too_few"}, out["figures"]
    assert (out["below_gate"], out["by_source"]) == ([], {})
    assert out["reported_at"] is not None
    (stored,) = _reports(await _rows(org, ns))
    assert stored["item_id"] == "" and stored["source_uri"] == ""
    assert [(r["task_id"], r["below"]) for r in await _below(org)] == [(drawn["task_id"], [])]

    again = await _ok(client, admin, org, ns, action="get", task_id=drawn["task_id"])
    for key in ("figures", "by_source", "below_gate", "reported_at"):
        assert again[key] == out[key], key
    (unchanged,) = _reports(await _rows(org, ns))
    assert unchanged["version"] == stored["version"], "a get wrote the report again"

    await _ok(client, admin, org, ns, action="close")
    assert await _below(org) == []


async def test_a_namespace_with_no_task_reports_none_and_a_writer_is_refused(
    org: str, client: httpx.AsyncClient, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a report on a namespace with no task answers other than `none` or
    writes a row, or a writer reaches the action."""
    ns = f"strata-none-{uuid.uuid4().hex[:6]}"
    admin = _person(mint_test_token, org, ns)
    out = await _ok(client, admin, org, ns, action="report")
    assert (out["state"], out["figures"], out["below_gate"]) == ("none", {}, [])
    writer = _person(mint_test_token, org, ns, role="writer")
    refused = await _call(client, writer, org, ns, action="report")
    assert refused.status_code == 403, refused.text[:400]
    assert await _rows(org, ns, final=False) == []
