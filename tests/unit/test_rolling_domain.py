"""A rolling source's window: when a copy is derived again and when it expires
(`server.knowledge.domain.rolling`), and the Drive options that set it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.core.vectors.index.domain import PURGE_DUE_BY
from server.knowledge.domain import kinds, rolling
from server.knowledge.domain.kinds import gdrive
from server.knowledge.domain.modes import Rung
from server.knowledge.domain.sources import KnowledgeSource

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)
ATTESTED = {"terms_attestation": {"at": "2026-11-01T00:00:00+00:00", "sha256": "0" * 64}}
URI = "https://docs.example.com/d/acme-plan"


def _source(kind: str = "gdrive", **kw: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="drive",
        kind=kind,
        source_id="s1",
        config={},
        items=[],
        **kw,
    )


def _clock(days: int = 28, *, rederive: bool = True, margin_h: int = 48) -> rolling.Clock:
    since = NOW - timedelta(days=60)
    return rolling.Clock(rolling.Rolling(days, rederive), since, timedelta(hours=margin_h), NOW)


def test_a_copy_is_kept_then_derived_again_then_due_for_removal() -> None:
    c = _clock()
    assert c.rederive_age == timedelta(days=26)
    assert c.expire_age == timedelta(days=27)
    for age, due in (
        (timedelta(0), "keep"),
        (c.rederive_age - timedelta(seconds=1), "keep"),
        (c.rederive_age, "rederive"),
        (c.expire_age, "purge"),
    ):
        assert c.due(NOW - age, URI) == due, age


def test_a_short_window_derives_again_at_half_its_expire_age() -> None:
    c = _clock(2)
    assert c.expire_age == timedelta(hours=24)
    assert c.rederive_age == timedelta(hours=12)


def test_strict_mode_never_derives_again() -> None:
    c = _clock(rederive=False)
    assert {c.due(NOW - timedelta(hours=h), URI) for h in range(0, 26 * 24, 7)} == {"keep"}
    assert c.due(NOW - c.expire_age, URI) == "purge"


def test_a_copy_from_before_the_window_is_spread_over_its_first_span() -> None:
    since = NOW - timedelta(days=3)
    c = rolling.Clock(rolling.Rolling(28, True), since, timedelta(hours=48), NOW)
    at = c.due_at(None, URI)
    assert since <= at < since + c.rederive_age
    assert c.due_at(since - timedelta(days=100), URI) == at
    # Never removed before the window's own expire age, counted from `since`.
    later = rolling.Clock(c.rolling, since, c.margin, since + c.expire_age - timedelta(seconds=1))
    assert later.due(since - timedelta(days=400), URI) != "purge"
    gone = rolling.Clock(c.rolling, since, c.margin, since + c.expire_age)
    assert gone.due(None, URI) == "purge"


def test_spread_is_stable_and_inside_its_span() -> None:
    span = timedelta(days=26)
    points = {rolling.spread(f"{URI}-{i}", span) for i in range(200)}
    assert all(timedelta(0) <= p < span for p in points)
    assert len(points) > 150
    assert rolling.spread(URI, span) == rolling.spread(URI, span)


def test_the_sweep_runs_four_times_between_due_and_removal() -> None:
    c = _clock()
    assert c.sweep_every == timedelta(hours=6)
    assert c.sweep_due(None)
    assert not c.sweep_due(NOW - timedelta(hours=5))
    assert c.sweep_due(NOW - timedelta(hours=6))


def test_the_clock_starts_on_a_first_turn_and_on_a_shorter_window() -> None:
    window = rolling.Rolling(28, True)
    first, keys = rolling.clock({}, window, margin_h=48, now=NOW)
    assert first.since == NOW
    assert keys == {
        "rolling_since": NOW.isoformat(),
        "rolling_applied": {"days": 28, "rederive": True},
    }
    stored = {**keys}
    later = NOW + timedelta(days=3)
    same, unchanged = rolling.clock(stored, window, margin_h=48, now=later)
    assert (same.since, unchanged) == (NOW, {})
    longer, keys = rolling.clock(stored, rolling.Rolling(30, True), margin_h=48, now=later)
    assert longer.since == NOW and "rolling_since" not in keys
    shorter, keys = rolling.clock(stored, rolling.Rolling(14, True), margin_h=48, now=later)
    assert shorter.since == later and keys["rolling_since"] == later.isoformat()


def test_every_drive_source_but_a_workers_is_rolling() -> None:
    assert rolling.rolling_of(_source()) == rolling.Rolling(28, True)
    assert rolling.rolling_of(_source(credential_mode="connected")) == rolling.Rolling(28, True)
    assert rolling.rolling_of(_source(credential_mode="crawl")) == rolling.Rolling(28, True)
    assert rolling.rolling_of(_source(kind_options=ATTESTED)) is None
    assert rolling.rolling_of(_source(kind_options={**ATTESTED, "rolling_days": 60})) == (
        rolling.Rolling(60, True)
    )
    strict = {"rolling_days": 10, "rolling_rederive": False}
    assert rolling.rolling_of(_source(kind_options=strict)) == rolling.Rolling(10, False)
    assert rolling.rolling_of(_source("notion")) is None
    assigned = _source(credential_mode="worker", worker_subject="sa:reader")
    assert rolling.rolling_of(assigned) is None


def test_a_copy_may_be_rolling_by_its_stamp_or_its_kind() -> None:
    assert rolling.may_be_rolling({"source_terms": "rolling"})
    assert rolling.may_be_rolling({"source_kind": "gdrive"})
    assert not rolling.may_be_rolling({"source_kind": "notion"})
    assert rolling.document_rolling({"source_kind": "gdrive"}, None) == rolling.Rolling(28, True)
    assert (
        rolling.document_rolling({"source_kind": "gdrive"}, _source(kind_options=ATTESTED)) is None
    )
    stamped = {"source_kind": "gdrive", "source_terms": "rolling"}
    assert rolling.document_rolling(stamped, _source(kind_options=ATTESTED)) == (
        rolling.Rolling(28, True)
    )
    assert rolling.document_rolling({"source_kind": "gdrive"}, _source("notion")) == (
        rolling.Rolling(28, True)
    )


@pytest.mark.parametrize(
    ("sent", "prior", "refused"),
    [
        (
            {"rolling_days": 1},
            {},
            "kind_options.rolling_days: a whole number of days, 2 to 30, or to 365 with a terms"
            " attestation",
        ),
        (
            {"rolling_days": 31},
            {},
            "kind_options.rolling_days: 31 is past this source's 30-day limit",
        ),
        ({"rolling_days": 31}, ATTESTED, ""),
        ({"rolling_days": 366}, ATTESTED, "kind_options.rolling_days: a whole number of days"),
        ({"rolling_rederive": "no"}, {}, "kind_options.rolling_rederive: true or false"),
    ],
)
def test_the_window_option_is_bounded(
    sent: dict[str, Any], prior: dict[str, Any], refused: str
) -> None:
    if not refused:
        assert kinds.parse_kind_options("gdrive", sent, prior=prior)["rolling_days"] == 31
        return
    with pytest.raises(BadConfigError) as e:
        kinds.parse_kind_options("gdrive", sent, prior=prior)
    assert refused in str(e.value)
    assert e.value.to_detail()["reason"] == "kind_options"


def test_the_options_wait_for_the_rolling_gate() -> None:
    from server.knowledge.domain.sources import GDRIVE_ROLLING_MIGRATION

    assert gdrive.ROLLING_DAYS.gate == gdrive.ROLLING_REDERIVE.gate == GDRIVE_ROLLING_MIGRATION


def test_the_admin_choice_is_the_window() -> None:
    assert rolling.rung_of(_source(kind_options={"rolling_days": 14})) == Rung("rolling", days=14)
    assert rolling.rung_of(_source(kind_options=ATTESTED)) is None
    assert rolling.rung_of(_source("notion")) is None


def test_the_purge_lead_covers_the_vector_purge_and_the_purge_pass() -> None:
    from server.workers.registry import worker_spec

    purge = worker_spec("knowledge_document_purge")
    assert rolling.PURGE_LEAD >= PURGE_DUE_BY + timedelta(seconds=purge.interval_seconds)
