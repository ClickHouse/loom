"""When a turn qualifies on request and nightly, how the leak probe's outcome stands in for
a worker's `document_permissions` pass, and how a run that no longer proves a word an
earlier run proved sets `requalify` until a later run proves it again."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerQualification
from server.knowledge.app import conformance
from server.knowledge.domain.source_contract import WORDS, WordResult
from server.knowledge.domain.sources import KnowledgeSource

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
DIGEST, OTHER = "ab" * 32, "cd" * 32
DAY = timedelta(days=1)
PROVEN = WordResult("document_permissions", "proven", "", "")


def _report(
    digest: str = DIGEST, stage: str = "live", **outcomes: tuple[str, str]
) -> KnowledgeSourceWorkerQualification:
    results = [
        {"word": word, "outcome": outcomes.get(word, ("not_claimed", ""))[0]}
        | {"reason": outcomes.get(word, ("", ""))[1], "fixture": "fixtures"}
        for word in WORDS
    ]
    return KnowledgeSourceWorkerQualification.model_validate(
        {"spec_digest": digest, "stage": stage, "results": results, "ran_at": NOW.isoformat()}
    )


def _run(
    detail: dict[str, Any],
    report: KnowledgeSourceWorkerQualification,
    at: datetime,
    *,
    probe: WordResult | None = None,
    reason: str = "nightly",
) -> dict[str, Any]:
    after, status = conformance.recorded(
        detail, report, profile_digest=DIGEST, done=True, now=at, probe=probe, reason=reason
    )
    assert status == "stored"
    return after


def _words(detail: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {
        r["word"]: (r["outcome"], r["reason"]) for r in detail[conformance.REPORT_KEY]["results"]
    }


_BOTH = {"listing": ("proven", ""), "removal_evidence": ("proven", "")}


def test_a_request_comes_before_every_other_rule_until_a_turn_reports_after_it() -> None:
    """Fails when an admin's request waits for the day's wait or the stop after timed-out
    runs, or when it is asked again once a turn reported after it."""
    stored = _run({}, _report(**_BOTH), NOW)
    assert conformance.qualify_due(stored, DIGEST, now=NOW + timedelta(hours=1)) is None
    asked = {**stored, conformance.REQUESTED_KEY: (NOW + timedelta(minutes=5)).isoformat()}
    assert conformance.requested(asked, DIGEST) == NOW + timedelta(minutes=5)
    assert conformance.qualify_due(asked, DIGEST, now=NOW + timedelta(hours=1)) == "request"
    timed_out = _report(listing=("failed", "live:deadline"))
    stopped = _run(_run({}, timed_out, NOW), timed_out, NOW + DAY)
    assert conformance.qualify_due(stopped, DIGEST, now=NOW + 5 * DAY) is None
    stopped[conformance.REQUESTED_KEY] = (NOW + 5 * DAY).isoformat()
    assert conformance.qualify_due(stopped, DIGEST, now=NOW + 5 * DAY) == "request"
    # The turn that ran it reports after the request: the request is answered.
    answered = _run(asked, _report(**_BOTH), NOW + timedelta(hours=1), reason="request")
    assert conformance.requested(answered, DIGEST) is None
    assert conformance.qualify_due(answered, DIGEST, now=NOW + timedelta(hours=2)) is None
    # A request for a spec no turn reported on waits too.
    assert conformance.requested(asked, OTHER) == NOW + timedelta(minutes=5)


def test_only_a_stored_live_report_runs_nightly() -> None:
    """Fails when a live report is not run again a day after its last run, or an offline
    one is."""
    live = _run({}, _report(**_BOTH), NOW)
    assert conformance.qualify_due(live, DIGEST, now=NOW + DAY - timedelta(seconds=1)) is None
    assert conformance.qualify_due(live, DIGEST, now=NOW + DAY) == "nightly"
    offline = _run({}, _report(stage="offline", **_BOTH), NOW)
    assert conformance.qualify_due(offline, DIGEST, now=NOW + 3 * DAY) is None


def test_the_leak_probe_decides_a_permissions_pass_and_a_worker_failure_stands() -> None:
    """Fails when a worker's `document_permissions` pass is stored as proven without a
    probe that proved it, when the probe's failure is not stored as the word's reason, or
    when a probe's pass overrides the worker's own failure."""
    passed = _report(document_permissions=("proven", ""))
    assert conformance.proves_permissions(passed)
    held = _run({}, passed, NOW)
    assert _words(held)["document_permissions"] == ("failed", conformance.LEAK_PROBE_PENDING)
    assert conformance.permissions_state(held, DIGEST) == "unproven"
    proven = _run({}, passed, NOW, probe=PROVEN)
    assert _words(proven)["document_permissions"] == ("proven", "")
    assert conformance.permissions_state(proven, DIGEST) == "proven"
    assert conformance.permissions_state(proven, OTHER) == "unproven"
    leaked = WordResult("document_permissions", "failed", "leak_probe:non_member", "")
    failed = _run({}, passed, NOW, probe=leaked)
    assert _words(failed)["document_permissions"] == ("failed", "leak_probe:non_member")
    assert conformance.permissions_state(failed, DIGEST) == "probe_failed"
    own = _report(document_permissions=("failed", "grant_missing"))
    assert not conformance.proves_permissions(own)
    assert _words(_run({}, own, NOW, probe=PROVEN))["document_permissions"] == (
        "failed",
        "grant_missing",
    )
    offline = _run({}, _report(stage="offline", document_permissions=("proven", "")), NOW)
    assert conformance.permissions_state(offline, DIGEST) == "unproven"


def test_a_lost_word_is_owed_until_one_run_proves_every_word_owed() -> None:
    """Fails when a run that no longer proves a word an earlier run proved sets no
    `requalify`, when a later run that loses another word forgets the first, moves when it
    was set or why, or when a run that proves every owed word keeps it."""
    first = _run({}, _report(**_BOTH), NOW)
    assert conformance.requalify_of(first, DIGEST) is None
    lost = _run(first, _report(listing=("proven", ""), removal_evidence=("failed", "x")), NOW + DAY)
    assert conformance.requalify_of(lost, DIGEST) == {
        "digest": DIGEST,
        "words": ["removal_evidence"],
        "at": (NOW + DAY).isoformat(),
        "reason": "nightly",
    }
    worse = _run(lost, _report(), NOW + 2 * DAY, reason="request")
    assert conformance.requalify_of(worse, DIGEST) == {
        "digest": DIGEST,
        "words": ["listing", "removal_evidence"],
        "at": (NOW + DAY).isoformat(),
        "reason": "nightly",
    }
    # Proving one owed word is not enough.
    half = _run(worse, _report(listing=("proven", "")), NOW + 3 * DAY)
    assert conformance.requalify_of(half, DIGEST)["words"] == ["removal_evidence"]  # type: ignore[index]
    fixed = _run(half, _report(**_BOTH), NOW + 4 * DAY)
    assert conformance.REQUALIFY_KEY not in fixed


def test_a_probe_that_fails_after_one_that_proved_owes_the_word() -> None:
    passed = _report(document_permissions=("proven", ""))
    proven = _run({}, passed, NOW, probe=PROVEN)
    leaked = WordResult("document_permissions", "failed", "leak_probe:stale_served", "")
    after = _run(proven, passed, NOW + DAY, probe=leaked)
    assert conformance.requalify_of(after, DIGEST)["words"] == ["document_permissions"]  # type: ignore[index]


def test_an_offline_first_run_and_another_digests_requalify_owe_nothing() -> None:
    """Fails when a word no live run under the digest proved is owed, or when a
    `requalify` of another digest is read as the current spec's."""
    offline = _run({}, _report(stage="offline", **_BOTH), NOW)
    assert conformance.REQUALIFY_KEY not in _run(offline, _report(), NOW + DAY)
    stale = {conformance.REQUALIFY_KEY: {"digest": OTHER, "words": ["listing"]}}
    assert conformance.requalify_of(stale, DIGEST) is None
    assert conformance.REQUALIFY_KEY not in _run(stale, _report(), NOW)


def test_a_change_of_requalify_logs_its_words_and_no_upstream_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    src = KnowledgeSource(org="acme", namespace="team", name="wiki", kind="", source_id="s-1")
    owed = {"digest": DIGEST, "words": ["listing", "removal_evidence"], "at": "", "reason": ""}
    with caplog.at_level(logging.INFO, logger=conformance.__name__):
        conformance.log_requalify(src, before=None, after=owed)
        conformance.log_requalify(src, before=owed, after=owed)
        conformance.log_requalify(src, before=owed, after=None)
    lines = [(r.levelname, r.getMessage()) for r in caplog.records]
    assert lines == [
        (
            "WARNING",
            "source requalify failed org=acme namespace=team source=wiki "
            "words=listing,removal_evidence",
        ),
        ("INFO", "source requalify passed org=acme namespace=team source=wiki"),
    ]
