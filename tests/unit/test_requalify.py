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
from server.knowledge.domain import modes
from server.knowledge.domain.contract_choice import DEFAULT_DATA_SET
from server.knowledge.domain.source_contract import WORDS, DataSet, Terms, WordResult
from server.knowledge.domain.source_worker_schedule import QUALIFY_REQUESTED_KEY
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.test_source_conformance import _assigned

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
    claimed: datetime | None = None,
    probe: WordResult | None = None,
    reason: str = "nightly",
) -> dict[str, Any]:
    """`detail` with `report` stored by the last commit at `at` of a turn claimed at
    `claimed` (`at` by default)."""
    after, status = conformance.recorded(
        detail,
        report,
        profile_digest=DIGEST,
        done=True,
        now=at,
        claimed_at=claimed or at,
        probe=probe,
        reason=reason,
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
    asked = {**stored, QUALIFY_REQUESTED_KEY: (NOW + timedelta(minutes=5)).isoformat()}
    assert conformance.requested(asked, DIGEST) == NOW + timedelta(minutes=5)
    assert conformance.qualify_due(asked, DIGEST, now=NOW + timedelta(hours=1)) == "request"
    timed_out = _report(listing=("failed", "live:deadline"))
    stopped = _run(_run({}, timed_out, NOW), timed_out, NOW + DAY)
    assert conformance.qualify_due(stopped, DIGEST, now=NOW + 5 * DAY) is None
    stopped[QUALIFY_REQUESTED_KEY] = (NOW + 5 * DAY).isoformat()
    assert conformance.qualify_due(stopped, DIGEST, now=NOW + 5 * DAY) == "request"
    # The turn that ran it reports after the request: the request is answered.
    answered = _run(asked, _report(**_BOTH), NOW + timedelta(hours=1), reason="request")
    assert conformance.requested(answered, DIGEST) is None
    assert QUALIFY_REQUESTED_KEY not in answered
    assert conformance.qualify_due(answered, DIGEST, now=NOW + timedelta(hours=2)) is None
    # A request for a spec no turn reported on waits too.
    assert conformance.requested(asked, OTHER) == NOW + timedelta(minutes=5)


def test_a_request_made_while_a_turn_runs_waits_for_the_next_turn() -> None:
    """Fails when a turn claimed before a request answers it with the report it lands
    after the request, or when the rule read at that turn's claim names the request."""
    stored = _run({}, _report(**_BOTH), NOW)
    claimed = NOW + DAY
    asked = {**stored, QUALIFY_REQUESTED_KEY: (claimed + timedelta(minutes=5)).isoformat()}
    assert conformance.qualify_due(asked, DIGEST, now=claimed) == "nightly"
    ran = _run(asked, _report(**_BOTH), claimed + timedelta(minutes=10), claimed=claimed)
    assert conformance.requested(ran, DIGEST) == claimed + timedelta(minutes=5)
    assert conformance.qualify_due(ran, DIGEST, now=claimed + timedelta(minutes=11)) == "request"
    # A record of a try that names no claim, as a build before this one writes it,
    # answers no request.
    unnamed = {**ran, conformance.TRIED_KEY: {"digest": DIGEST, "at": (NOW + 2 * DAY).isoformat()}}
    assert conformance.requested(unnamed, DIGEST) == claimed + timedelta(minutes=5)


def test_an_answered_request_goes_so_a_try_that_names_no_claim_asks_nothing() -> None:
    """Fails when the last commit of a turn claimed at or after a request leaves the
    request in the sync state, whether it stores the report or not: a record of a try
    that names no claim, as a build before this one writes it, would ask it again."""
    asked = {QUALIFY_REQUESTED_KEY: NOW.isoformat()}
    answered = _run(asked, _report(**_BOTH), NOW + timedelta(hours=1), claimed=NOW)
    assert QUALIFY_REQUESTED_KEY not in answered
    unnamed = {**answered, conformance.TRIED_KEY: {"digest": DIGEST, "at": (NOW + DAY).isoformat()}}
    assert conformance.requested(unnamed, DIGEST) is None
    other, status = conformance.recorded(
        asked,
        _report(OTHER, **_BOTH),
        profile_digest=DIGEST,
        done=True,
        now=NOW + timedelta(hours=1),
        claimed_at=NOW,
    )
    assert status == "other_digest" and QUALIFY_REQUESTED_KEY not in other


def test_a_probe_is_named_until_two_probed_turns_end_with_no_report() -> None:
    """Fails when a spec whose probed turns send no report keeps costing each claim a
    probe, when a probe's put that was paced or not answered gets no second turn, or
    when a stored report of the digest, or a count of another digest's turns, keeps the
    probe off."""
    once = conformance.unreported({}, DIGEST)
    assert conformance.names_probe(once, DIGEST)
    twice = conformance.unreported(once, DIGEST)
    assert twice[conformance.UNREPORTED_KEY] == {"digest": DIGEST, "turns": 2}
    assert not conformance.names_probe(twice, DIGEST)
    assert conformance.names_probe(twice, OTHER)
    # A report a build that keeps no count stored names the probe again.
    report = _run({}, _report(**_BOTH), NOW)[conformance.REPORT_KEY]
    assert conformance.names_probe({**twice, conformance.REPORT_KEY: report}, DIGEST)
    assert conformance.UNREPORTED_KEY not in _run(twice, _report(**_BOTH), NOW)


def test_only_a_stored_live_report_runs_nightly() -> None:
    """Fails when a live report is not run again a day after its last run, or an offline
    one is."""
    live = _run({}, _report(**_BOTH), NOW)
    assert conformance.qualify_due(live, DIGEST, now=NOW + DAY - timedelta(seconds=1)) is None
    assert conformance.qualify_due(live, DIGEST, now=NOW + DAY) == "nightly"
    offline = _run({}, _report(stage="offline", **_BOTH), NOW)
    assert conformance.qualify_due(offline, DIGEST, now=NOW + 3 * DAY) is None


def test_a_proven_digest_keeps_its_nightly_run_after_two_timed_out_runs() -> None:
    """Fails when two nightly runs cut by a slow upstream stop the digest's nightly runs
    for good while it holds a proven word: the word they could not judge would never be
    read again, so an upstream that stops meeting it would raise no incident."""
    proven = _run({}, _report(**_BOTH), NOW)
    kept = _BOTH["removal_evidence"]
    timed_out = _report(listing=("failed", "live:deadline"), removal_evidence=kept)
    cut = _run(_run(proven, timed_out, NOW + DAY), timed_out, NOW + 2 * DAY, reason="retry")
    assert cut[conformance.TRIED_KEY]["timed_out"] == conformance.TIMED_OUT_RUNS
    assert conformance.REQUALIFY_KEY not in cut
    assert cut[conformance.PROVEN_KEY]["words"] == ["listing", "removal_evidence"]
    assert conformance.qualify_due(cut, DIGEST, now=NOW + 3 * DAY - timedelta(seconds=1)) is None
    assert conformance.qualify_due(cut, DIGEST, now=NOW + 3 * DAY) == "nightly"
    # A third cut run keeps the nightly run; a verdict on it owes the word.
    again = _run(cut, timed_out, NOW + 3 * DAY)
    assert conformance.qualify_due(again, DIGEST, now=NOW + 4 * DAY) == "nightly"
    lost = _report(listing=("failed", "live:duplicate_id"), removal_evidence=kept)
    owed = _run(again, lost, NOW + 4 * DAY)
    assert conformance.requalify_of(owed, DIGEST)["words"] == ["listing"]  # type: ignore[index]
    # A digest whose cut runs hold no proven word is not asked again.
    unproven = _report(listing=("failed", "live:deadline"))
    stopped = _run(_run({}, unproven, NOW), unproven, NOW + DAY)
    assert conformance.qualify_due(stopped, DIGEST, now=NOW + 5 * DAY) is None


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


@pytest.mark.parametrize(
    "unjudged",
    [
        "live:reader:rate_limited",
        "reader:timeout",
        "live:reader:upstream_unavailable",
        "live:reader:reconnect_required",
        "reader:access_revoked",
        "live:deadline",
        "deadline",
        "live:harness_error",
        "harness_error",
        "fixtures_missing",
    ],
)
@pytest.mark.parametrize("verdict", ["live:duplicate_id", "live:deadline:lookup", "count"])
def test_a_run_that_could_not_judge_a_word_owes_nothing_and_keeps_its_proof(
    unjudged: str, verdict: str
) -> None:
    """Fails when a run that could not judge a word an earlier run proved, such as one cut
    by an upstream rate limit or its deadline, or one whose credential a person must
    reconnect, owes the word, so one transient failure or an expired credential raises
    the requalify incident; erases the earlier proof, so a later verdict that fails the
    word owes nothing; or when a verdict is read as a run that could not judge."""
    proven = _run({}, _report(**_BOTH), NOW)
    kept = _BOTH["removal_evidence"]
    cut = _run(proven, _report(listing=("failed", unjudged), removal_evidence=kept), NOW + DAY)
    assert _words(cut)["listing"] == ("failed", unjudged)
    assert conformance.REQUALIFY_KEY not in cut
    assert cut[conformance.PROVEN_KEY]["words"] == ["listing", "removal_evidence"]
    failed = _run(cut, _report(listing=("failed", verdict), removal_evidence=kept), NOW + 2 * DAY)
    assert conformance.requalify_of(failed, DIGEST)["words"] == ["listing"]  # type: ignore[index]
    # A word a verdict owes stays owed through a run that could not judge it.
    still = _run(
        failed, _report(listing=("failed", unjudged), removal_evidence=kept), NOW + 3 * DAY
    )
    assert conformance.requalify_of(still, DIGEST)["words"] == ["listing"]  # type: ignore[index]


def test_a_report_that_holds_no_result_for_a_word_owes_nothing_and_keeps_its_proof() -> None:
    """Fails when a report that leaves out a word an earlier run proved, as a worker
    leaves out `person_listing` for a claim that did not list the word, owes the word or
    erases its proof, so a later verdict that fails the word owes nothing."""
    proven = _run({}, _report(**_BOTH, person_listing=("proven", "")), NOW)
    raw = _report(**_BOTH).model_dump(mode="json")
    raw["results"] = [r for r in raw["results"] if r["word"] != "person_listing"]
    left_out = _run(proven, KnowledgeSourceWorkerQualification.model_validate(raw), NOW + DAY)
    assert "person_listing" not in _words(left_out)
    assert conformance.REQUALIFY_KEY not in left_out
    assert left_out[conformance.PROVEN_KEY]["words"] == [
        "listing",
        "person_listing",
        "removal_evidence",
    ]
    exposed = ("failed", "soundness:listed_exposed")
    failed = _run(left_out, _report(**_BOTH, person_listing=exposed), NOW + 2 * DAY)
    assert conformance.requalify_of(failed, DIGEST)["words"] == ["person_listing"]  # type: ignore[index]


@pytest.mark.parametrize(
    "verdict",
    [
        "live:reader:protocol",
        "live:reader:mapping_changed",
        "live:reader:denied",
        "live:reader:tool_not_allowed",
        "live:reader:server_off",
        "reader:profile_refused",
    ],
)
def test_a_reader_error_that_is_the_upstreams_answer_owes_a_proven_word(verdict: str) -> None:
    """Fails when a reader error other than a transient one (a rate limit, a timeout, an
    outage) or a credential a person must reconnect is read as a run that could not
    judge the word: an upstream whose API or access changed after a run proved the word
    would then owe nothing and raise no requalify incident."""
    proven = _run({}, _report(**_BOTH), NOW)
    kept = _BOTH["removal_evidence"]
    lost = _run(proven, _report(listing=("failed", verdict), removal_evidence=kept), NOW + DAY)
    assert conformance.requalify_of(lost, DIGEST)["words"] == ["listing"]  # type: ignore[index]
    assert lost[conformance.PROVEN_KEY]["words"] == ["removal_evidence"]


def test_a_lost_word_drops_the_computed_rung_at_once() -> None:
    """Fails when a report that no longer proves `removal_evidence` leaves the data set
    at `index`, which that word holds up, rather than `rolling`."""
    src = _assigned()
    index = {**_BOTH, "list_changes": ("proven", "")}
    data_set = DataSet(DEFAULT_DATA_SET, frozenset(index))

    def rung(detail: dict[str, Any]) -> str:
        caps, _ = conformance.qualified(src, detail)
        computed = modes.mode(
            caps, data_set, Terms("allowed"), None, team_namespace=False, permissioned=False
        ).computed
        return computed.name

    first = _run({}, _report(**index), NOW)
    assert rung(first) == "index"
    lost = _run(first, _report(**{**index, "removal_evidence": ("failed", "x")}), NOW + DAY)
    assert conformance.requalify_of(lost, DIGEST)["words"] == ["removal_evidence"]  # type: ignore[index]
    assert rung(lost) == "rolling"


def test_a_probe_that_fails_after_one_that_proved_owes_the_word() -> None:
    passed = _report(document_permissions=("proven", ""))
    proven = _run({}, passed, NOW, probe=PROVEN)
    leaked = WordResult("document_permissions", "failed", "leak_probe:stale_served", "")
    after = _run(proven, passed, NOW + DAY, probe=leaked)
    assert conformance.requalify_of(after, DIGEST)["words"] == ["document_permissions"]  # type: ignore[index]


def test_a_probe_that_read_nothing_owes_no_word_and_keeps_one_owed() -> None:
    """Fails when a probe whose own reads bound no source or failed is stored as proven,
    or sets `requalify` for a word an earlier probe proved, or clears a word a probe
    that read the copy failed."""
    passed = _report(document_permissions=("proven", ""))
    proven = _run({}, passed, NOW, probe=PROVEN)
    unread = WordResult("document_permissions", "failed", conformance.PROBE_UNREAD, "")
    after = _run(proven, passed, NOW + DAY, probe=unread)
    assert _words(after)["document_permissions"] == ("failed", conformance.PROBE_UNREAD)
    assert conformance.REQUALIFY_KEY not in after
    assert conformance.permissions_state(after, DIGEST) == "unproven"  # no person must act
    leaked = WordResult("document_permissions", "failed", "leak_probe:non_member", "")
    owed = _run(proven, passed, NOW + DAY, probe=leaked)
    still = _run(owed, passed, NOW + 2 * DAY, probe=unread)
    assert conformance.requalify_of(still, DIGEST)["words"] == ["document_permissions"]  # type: ignore[index]


def test_a_pass_no_probe_judged_owes_no_word_and_keeps_one_owed() -> None:
    """Fails when a `document_permissions` pass held because no probe ran, as on a source
    widened to the namespace or a turn whose claim a build without the probe answered,
    owes the word an earlier probe proved, so its `requalify` never clears; erases that
    proof; or clears a word a probe that read the copy failed."""
    passed = _report(document_permissions=("proven", ""))
    proven = _run({}, passed, NOW, probe=PROVEN)
    held = _run(proven, passed, NOW + DAY)
    assert _words(held)["document_permissions"] == ("failed", conformance.LEAK_PROBE_PENDING)
    assert conformance.REQUALIFY_KEY not in held
    assert held[conformance.PROVEN_KEY] == {"digest": DIGEST, "words": ["document_permissions"]}
    leaked = WordResult("document_permissions", "failed", "leak_probe:member", "")
    failed = _run(held, passed, NOW + 2 * DAY, probe=leaked)
    assert conformance.requalify_of(failed, DIGEST)["words"] == ["document_permissions"]  # type: ignore[index]
    still = _run(failed, passed, NOW + 3 * DAY)
    assert conformance.requalify_of(still, DIGEST)["words"] == ["document_permissions"]  # type: ignore[index]


def test_a_proof_outlives_a_report_that_did_not_read_the_word() -> None:
    """Fails when a probe that read nothing, or a report the build before stored with the
    pass held and no record of the words last proven, erases an earlier proof, so a
    later run that fails the word owes nothing; or when a run that read the word and
    failed it leaves it among the words last proven."""
    passed = _report(document_permissions=("proven", ""))
    proven = _run({}, passed, NOW, probe=PROVEN)
    unread = WordResult("document_permissions", "failed", conformance.PROBE_UNREAD, "")
    leaked = WordResult("document_permissions", "failed", "leak_probe:non_member", "")
    skipped = _run(proven, passed, NOW + DAY, probe=unread)
    assert conformance.REQUALIFY_KEY not in skipped
    failed = _run(skipped, passed, NOW + 2 * DAY, probe=leaked)
    assert conformance.requalify_of(failed, DIGEST)["words"] == ["document_permissions"]  # type: ignore[index]
    assert failed[conformance.PROVEN_KEY] == {"digest": DIGEST, "words": []}
    held = {**proven, conformance.REPORT_KEY: conformance.report_json(passed, now=NOW + DAY)}
    after = _run(held, passed, NOW + 2 * DAY, probe=leaked)
    assert conformance.requalify_of(after, DIGEST)["words"] == ["document_permissions"]  # type: ignore[index]
    # Another digest's record keeps nothing.
    other = {conformance.PROVEN_KEY: {"digest": OTHER, "words": ["document_permissions"]}}
    assert conformance.REQUALIFY_KEY not in _run(other, passed, NOW, probe=leaked)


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
