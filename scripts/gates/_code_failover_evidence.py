"""Replay recorded failover observations without starting or contacting either node."""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any

Row = dict[str, Any]


def timings(attempts: list[dict[str, Any]]) -> dict[str, Any]:
    result = {}
    for phase in ("baseline", "outage", "rejoined"):
        values = sorted(row["elapsed_ms"] for row in attempts if row["phase"] == phase)
        if values:
            result[phase] = {
                "n": len(values),
                "p50_ms": values[math.ceil(0.5 * len(values)) - 1],
                "p95_ms": values[math.ceil(0.95 * len(values)) - 1],
            }
    return result


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def _positive(value: Any) -> bool:
    return type(value) in (int, float) and value > 0 and math.isfinite(value)


def _us(ms: float) -> int:
    """The collector writes milliseconds at microsecond precision."""
    _require(_positive(ms), "invalid latency or timestamp")
    ticks = round(ms * 1000)
    _require(ticks > 0 and ticks / 1000 == ms, "expected whole microseconds")
    return ticks


def _end_us(row: Row) -> int:
    return _us(row["start_ms"]) + _us(row["elapsed_ms"])


def check_refresh_deadline(first: Row, last: Row) -> None:
    _require(
        _end_us(last) - _us(first["start_ms"]) <= 20_000_000,
        "revocation response exceeded the refresh deadline",
    )


def _id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value != "0" * 32
        and re.fullmatch("[0-9a-f]{32}", value) is not None
    )


def _observation(row: Row) -> None:
    status = row["status"]
    if status != 200:
        _require("callers" not in row, "unexpected caller count on a failed read")
    if status is None:
        _require(
            row["transport"] in ("ConnectError", "ReadError", "RemoteProtocolError"),
            "expected connection loss",
        )
    elif type(status) is int and status == 401:
        _require(row["disclosed"] is False, "a refusal disclosed graph data")
    else:
        _require(type(status) is int and status == 200, "unexpected response")
        _require(
            row["seed_matches"] is True
            and row["repair_pending"] is False
            and row["repair_unread"] is False,
            "missing seed or uncertain repair state",
        )
        _require(
            type(row["callers"]) is int and row["epistemic"] in ("lower_bound", "exact"),
            "invalid caller observation",
        )
        if row["phase"] == "lag":
            _require(
                row["callers"] == 0 and row["epistemic"] == "lower_bound",
                "expected an empty lower bound on the delayed replica",
            )
        else:
            confidence = 0.875 if row["phase"] in ("replacement", "rejoined") else 1.0
            _require(
                row["callers"] == 1
                and row["caller_matches"] is True
                and _positive(row["confidence"])
                and row["confidence"] == confidence,
                "wrong caller or stale edge version",
            )
            return
    _require(
        not {"caller_matches", "confidence", "edges"}.intersection(row),
        "unexpected caller data on a miss or refusal",
    )


def _sequence(rows: list[Row], samples: int) -> None:
    """Only during revocation propagation can a reader still get an authorized answer."""
    index = 0

    def take(phase: str, node: str, identity: str = "viewer", expected: int | None = 200) -> None:
        nonlocal index
        _require(index < len(rows), f"missing {phase} observation")
        row = rows[index]
        _require(
            (row["phase"], row["node"], row["identity"], row["status"])
            == (phase, node, identity, expected),
            f"unexpected observation at {index + 1}",
        )
        index += 1

    def denied(node: str, identity: str, *, refreshing: bool = False) -> None:
        first = index
        while refreshing and index < len(rows) and rows[index]["status"] == 200:
            take("revocation", node, identity)
        take("revocation", node, identity, 401)
        check_refresh_deadline(rows[first], rows[index - 1])

    take("published", "primary")
    take("lag", "standby")
    for node in ("primary", "standby"):
        for identity in ("before", "during"):
            take("warm", node, identity)
    for node in ("primary", "standby"):
        denied(node, "before", refreshing=True)
    for _ in range(samples):
        take("baseline", "primary")
    while index < len(rows) and rows[index]["status"] == 200:
        take("switch", "primary")
    take("switch", "primary", expected=None)
    take("failover", "standby")
    denied("standby", "before")
    for _ in range(samples):
        take("outage", "standby")
    denied("standby", "during", refreshing=True)
    take("replacement", "standby")
    for node in ("primary", "standby"):
        for identity in ("before", "during"):
            denied(node, identity)
    for _ in range(samples):
        take("rejoined", "primary")
    _require(index == len(rows), "extra observations")


def _placement(raw: bytes, report: Row, receipt: Row) -> None:
    """The operator authenticates the independent controller record before checking it."""
    _require(
        receipt["run_id"] == report["run_id"]
        and receipt["report_sha256"] == hashlib.sha256(raw).hexdigest(),
        "placement record belongs to a different run",
    )
    for key in ("host", "volume"):
        a, b = receipt["primary"][key], receipt["standby"][key]
        _require(_id(a) and _id(b) and a != b, f"expected distinct physical {key} aliases")
    stopped, restarted = _us(receipt["stopped_ms"]), _us(receipt["restart_ms"])
    _require(stopped < restarted, "invalid outage interval")
    for row in report["attempts"]:
        start, end = _us(row["start_ms"]), _end_us(row)
        if row["phase"] in ("outage", "replacement"):
            _require(stopped <= start and end <= restarted, "read outside confirmed outage")
        if row["node"] == "primary" and row["status"] is not None:
            _require(end <= stopped or start >= restarted, "primary answered during outage")


def verify(raw: bytes, receipt: Row | None = None) -> str:
    """Check the entire trace, then verify scope and recompute the latency summaries."""
    report = json.loads(raw)
    try:
        _require(report["passed"] is True and _id(report["run_id"]), "incomplete drill")
        _require(report["single_host"] is (receipt is None), "scope and placement disagree")
        samples, rows = report["samples"], report["attempts"]
        _require(
            type(samples) is int and 1 <= samples <= 20 and isinstance(rows, list),
            "invalid sample count or observations",
        )
        queued = report["replication_queue_at_lag"]
        _require(type(queued) is int and queued > 0, "missing replication lag")
        seen: set[str] = {report["run_id"]}
        end = 0
        for row in rows:
            attempt = row["attempt_id"]
            _require(_id(attempt) and attempt not in seen, "missing or repeated attempt id")
            seen.add(attempt)
            _require(_us(row["start_ms"]) >= end, "overlapping latency samples")
            end = _end_us(row)
            _observation(row)
        _sequence(rows, samples)
        _require(
            json.dumps(report["timings"], sort_keys=True)
            == json.dumps(timings(rows), sort_keys=True),
            "latencies differ from observations",
        )
        if receipt is not None:
            _placement(raw, report, receipt)
            return "Separate host report matches the supplied placement record."
        return "Single-host simulation verified."
    except (TypeError, KeyError, OverflowError) as exc:
        raise ValueError("incomplete or malformed evidence") from exc
