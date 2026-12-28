"""The record of a document source's last probe (`source_probe_state`): how a probe's
outcome moves the count of failures in a row, how a turn that ended ok since ends it, when
the next scheduled probe is due, which stored values read as a record at all, and the one
ClickHouse statement that reads the sources' status, block and record once a source can be
due (`store.read_probe_states`)."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import pg
from server.knowledge.api.models_sources import KnowledgeSourceSync, ProbeOut
from server.knowledge.domain.source_probe_state import (
    ProbeRecord,
    as_detail,
    is_due,
    next_record,
    record_of,
    standing,
)
from server.knowledge.domain.sources import sync_of
from server.knowledge.store import sources as store
from tests.unit.ch_fake import RecordingCH

NOW = datetime(2026, 3, 1, 12, 0, 0, 250_000, tzinfo=UTC)
AT = "2026-03-01T11:00:00+00:00"


def _stored(**changes: Any) -> dict[str, Any]:
    return {"status": "failed", "at": AT, "failures": 2, "reason": "unreachable"} | changes


@pytest.mark.parametrize(
    ("status", "failures"),
    [("ok", 0), ("failed", 3), ("timeout", 3), ("skipped", 2), ("unconfigured", 2)],
)
def test_a_probe_moves_the_count_of_failures_in_a_row(status: Any, failures: int) -> None:
    """Fails when ok does not reset the count, a failed or timed-out probe does not add
    one, or a probe that sent nothing (skipped, unconfigured) moves it."""
    last = ProbeRecord("failed", AT, 2, "unreachable")
    record = next_record(last, status, "", NOW)
    assert (record.status, record.failures) == (status, failures)
    assert record.at == "2026-03-01T12:00:00+00:00"


@pytest.mark.parametrize(("status", "failures"), [("failed", 1), ("skipped", 0), ("ok", 0)])
def test_a_first_probe_counts_from_zero(status: Any, failures: int) -> None:
    assert next_record(None, status, "", NOW).failures == failures


@pytest.mark.parametrize(
    ("last_ok_at", "failures"),
    [
        ("2026-03-01T11:30:00+00:00", 1),
        (AT, 3),
        ("2026-03-01T10:00:00+00:00", 3),
        (None, 3),
        ("not a time", 3),
    ],
)
def test_a_turn_that_ended_ok_since_the_last_probe_starts_the_count_again(
    last_ok_at: object, failures: int
) -> None:
    """Fails when a failure after a recovery adds to the failures of an earlier run, or
    when a turn that ended ok before the last probe, or an unreadable stamp, resets it."""
    last = ProbeRecord("failed", AT, 2, "unreachable")
    assert next_record(last, "failed", "unreachable", NOW, last_ok_at).failures == failures


@pytest.mark.parametrize(
    ("last_ok_at", "failures"),
    [("2026-03-01T11:30:00+00:00", 0), (AT, 2), ("2026-03-01T10:00:00+00:00", 2), (None, 2)],
)
def test_a_record_stands_at_no_failures_once_a_turn_ended_ok_after_it(
    last_ok_at: object, failures: int
) -> None:
    """Fails when a record keeps its failures in a row past a later turn that ended ok, or
    loses them to an earlier one."""
    last = ProbeRecord("failed", AT, 2, "unreachable")
    assert standing(last, last_ok_at) == dataclasses.replace(last, failures=failures)
    assert standing(None, last_ok_at) is None


def test_a_probe_is_due_at_nine_tenths_of_the_interval() -> None:
    """Fails when a record younger than 0.9 of the interval is due, or one that old is
    not, so a pass that starts a little early would skip a whole interval."""
    assert is_due(None, NOW, 300)
    young, due = NOW - timedelta(seconds=269), NOW - timedelta(seconds=270)
    assert not is_due(young, NOW, 300)
    assert is_due(due, NOW, 300)
    assert is_due(young, NOW, 60)


def test_a_stored_record_reads_back_whole() -> None:
    record = record_of(_stored())
    assert record == ProbeRecord("failed", AT, 2, "unreachable")
    assert as_detail(record) == _stored()


@pytest.mark.parametrize(
    "value",
    [
        None,
        "failed",
        [],
        _stored(status="broken"),
        _stored(status=["failed"]),
        _stored(failures=-1),
        _stored(failures=True),
        _stored(failures=1.5),
        _stored(failures="3"),
        _stored(at=""),
        _stored(at="yesterday"),
        _stored(at="2026-01-01T00:00:00"),
        _stored(at=1_767_225_600),
        {"status": "ok", "failures": 0},
    ],
)
def test_a_malformed_record_reads_as_none(value: object) -> None:
    """Fails when a stored value outside the record's shape, or one written by a build
    without the field (None), reads as a record."""
    assert record_of(value) is None


@pytest.mark.parametrize("reason", ["a_code_a_later_build_writes", "x" * 40, 7, ["unreachable"]])
def test_an_unknown_reason_reads_as_empty_and_keeps_the_status(reason: object) -> None:
    record = record_of(_stored(reason=reason))
    assert record is not None and (record.status, record.reason) == ("failed", "")


def test_every_record_it_answers_fits_the_sync_answer() -> None:
    """Fails when a record `record_of` accepts would fail the `probe` field of a source's
    sync answer."""
    for stored in (_stored(), _stored(status="skipped", reason="rate_limited", failures=0)):
        record = record_of(stored)
        assert record is not None
        shown = KnowledgeSourceSync(probe=as_detail(record))
        assert shown.probe == ProbeOut(**as_detail(record))


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        (_stored(), _stored()),
        (_stored(reason="a_code_a_later_build_writes"), _stored(reason="")),
        (_stored(failures=-1), None),
        (None, None),
    ],
)
def test_a_source_s_sync_answer_shows_the_record_it_reads(
    stored: object, shown: dict[str, Any] | None
) -> None:
    """Fails when a source's sync answer leaves out its stored record, or shows one
    `record_of` refuses, which the answer's model may not take."""
    answer = KnowledgeSourceSync(**sync_of(json.dumps({"status": "failed", "probe": stored})))
    assert answer.probe == (None if shown is None else ProbeOut(**shown))


def test_a_source_s_sync_answer_counts_no_failures_after_a_turn_that_ended_ok() -> None:
    """Fails when a source that recovered after its last probe shows that probe's failures
    in a row, which the next probe no longer counts, so a healthy source reads as failing."""
    recovered = {"status": "ok", "probe": _stored(), "last_ok_at": "2026-03-01T11:30:00+00:00"}
    answer = KnowledgeSourceSync(**sync_of(json.dumps(recovered)))
    assert answer.probe == ProbeOut(**_stored(failures=0))
    earlier = recovered | {"status": "failed", "last_ok_at": "2026-03-01T10:00:00+00:00"}
    assert KnowledgeSourceSync(**sync_of(json.dumps(earlier))).probe == ProbeOut(**_stored())


async def test_the_probe_read_is_one_statement_of_its_members(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    probe = _stored()
    ch = RecordingCH().on(
        "JSONExtractRaw(detail, 'probe')",
        [
            {
                "org": "acme",
                "namespace": "docs",
                "state_key": "knowledge_source:drive",
                "status": '"failed"',
                "blocked": "",
                "probe": json.dumps(probe),
                "slack_config": "",
            },
            {
                "org": "acme",
                "namespace": "docs",
                "state_key": "knowledge_source:wiki",
                "status": '"upstream_disabled"',
                "blocked": '{"by": "policy"}',
                "probe": "{not json",
                "slack_config": '{"team_id": "T0001"}',
            },
        ],
    )
    sources = {("acme", "docs", name): "sid" for name in ("drive", "wiki", "chat")}

    read = await store.read_probe_states(sources, {"upstream_disabled", "failed"}, ch=ch)

    assert read == {
        ("acme", "docs", "drive"): {
            "status": "failed",
            "blocked": None,
            "probe": probe,
            "slack_config": None,
        },
        ("acme", "docs", "wiki"): {
            "status": "upstream_disabled",
            "blocked": {"by": "policy"},
            "probe": None,
            "slack_config": {"team_id": "T0001"},
        },
    }
    [sent] = ch.calls
    assert sent.sql.startswith(
        "SELECT org, namespace, state_key, JSONExtractRaw(detail, 'status') AS status, "
        "JSONExtractRaw(detail, 'blocked') AS blocked, JSONExtractRaw(detail, 'probe') AS probe, "
        "JSONExtractRaw(detail, 'slack_config') AS slack_config FROM loom.code_index_state FINAL "
    )
    assert sent.params["keys"] == [
        ("acme", "docs", f"knowledge_source:{name}") for name in ("drive", "wiki", "chat")
    ]
    assert (sent.params["statuses"], sent.params["lim"]) == (["failed", "upstream_disabled"], 3)
    assert await store.read_probe_states({}, {"failed"}, ch=ch) == {} and len(ch.calls) == 1
