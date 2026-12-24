"""The live-leg figures mode advice reads, on clickhouse-local over the production
`loom.audit_log` definition and `live.leg` subjects as the broker writes them
(`broker._subject`): calls, the p95 share of the deadline with a cut-off leg at 1, the
rate-limited share, the identity skips and the repeats within the permission lag."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.read_envelope import LegState
from server.live.app import broker
from server.live.domain.model import LegResult, LegStats
from server.live.store import audit_reads
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, NS = "acme", "eng"
NOW = datetime.now(UTC).replace(microsecond=0)


def _leg(
    source_id: str,
    *,
    state: LegState = "searched",
    reason: str | None = None,
    elapsed_ms: int = 100,
    digest: str = "op1",
    params: str = "p1",
) -> LegResult:
    return LegResult(
        id="leg",
        namespace=NS,
        registration_id=source_id,
        source_name="issues",
        engine="native",
        operation_id="search",
        credential_mode="service",
        state=state,
        reason=reason,
        rows=1,
        bytes=10,
        locators=(),
        params_digest=params,
        digest=digest,
        stats=LegStats(elapsed_ms=elapsed_ms, upstream_calls=1),
    )


def _row(leg: LegResult, at: datetime, *, private: bool = False) -> str:
    subject = json.dumps(broker._subject(leg, private=private)).replace("'", "\\'")
    stamp = at.strftime("%Y-%m-%d %H:%M:%S")
    return f"('{stamp}', 'live.leg', '{ORG}', '{NS}', 'svc', '{subject}', 'r')"


def _figures(rows: list[str], lags: dict[str, int], deadline_ms: int = 1000) -> dict[str, Any]:
    insert = (
        "INSERT INTO loom.audit_log (ts, event_type, org, namespace, actor, subject, request_id)"
        " VALUES " + ", ".join(rows)
    )
    ids = sorted(lags)
    found = run(
        [ddl("audit_log"), insert],
        audit_reads.LEG_SIGNALS_SQL,
        {
            "org": ORG,
            "ns": NS,
            "days": 30,
            "ids": ids,
            "lags": [lags[i] for i in ids],
            "deadline_ms": deadline_ms,
            "limit": len(ids),
        },
    )
    return {r["source_id"]: r for r in found}


def test_each_registrations_calls_shares_and_skips() -> None:
    rows = [
        _row(_leg("s1", elapsed_ms=200, params="a"), NOW - timedelta(hours=1)),
        _row(_leg("s1", elapsed_ms=400, params="b"), NOW - timedelta(hours=2)),
        _row(_leg("s1", state="rate_limited", params="c"), NOW - timedelta(hours=3)),
        _row(_leg("s1", state="cut_off", reason="deadline", params="d"), NOW - timedelta(hours=4)),
        _row(_leg("s1", state="skipped", reason="identity", params="e"), NOW - timedelta(hours=5)),
        # Out of the window, a private run's row, and a registration not asked for.
        _row(_leg("s1", params="f"), NOW - timedelta(days=40)),
        _row(_leg("s1", params="g"), NOW - timedelta(hours=1), private=True),
        _row(_leg("s2", params="h"), NOW - timedelta(hours=1)),
    ]
    found = _figures(rows, {"s1": 3600})
    assert set(found) == {"s1"}
    s1 = found["s1"]
    assert int(s1["calls"]) == 5
    assert s1["rate_limited_share"] == pytest.approx(0.2)
    assert int(s1["identity_skips"]) == 1
    assert s1["repeat_share"] == pytest.approx(0.0)
    # The cut-off leg counts as the whole deadline: the p95 of five shares is the largest.
    assert float(s1["p95_share"]) == pytest.approx(1.0, abs=0.05)


def test_the_same_call_in_one_lag_bucket_repeats_and_in_another_does_not() -> None:
    hour = NOW.replace(minute=0, second=0)
    rows = [
        _row(_leg("s1"), hour + timedelta(minutes=1)),
        _row(_leg("s1"), hour + timedelta(minutes=2)),
    ]
    assert _figures(rows, {"s1": 3600})["s1"]["repeat_share"] == pytest.approx(0.5)
    # A one-second lag puts the two calls in two buckets.
    assert _figures(rows, {"s1": 1})["s1"]["repeat_share"] == pytest.approx(0.0)
