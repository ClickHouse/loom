"""A source's qualification on the server: when a turn is asked to qualify, how the report
a turn's last commit carries is stored, and the words a card reads from it, fail closed
and with the reasons for admins alone."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any

import pytest

from server.knowledge.api.models_source_worker import (
    REPORT_CHECKS_MAX,
    REPORT_FIXTURE_MAX,
    REPORT_REASON_MAX,
    REPORT_VERSION_MAX,
    KnowledgeSourceWorkerQualification,
)
from server.knowledge.app import conformance
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.native_proof import (
    NATIVE_PROVEN,
    NativePersonListing,
    native_digest,
)
from server.knowledge.domain.source_contract import (
    NATIVE_WORDS,
    PERSON_LISTING,
    WORDS,
    PersonListingProof,
    QualificationReport,
    WordResult,
    WordState,
    capabilities_from,
    person_listing_from,
    person_listing_of,
)
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource

NOW = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)
RAN = datetime(2026, 3, 10, 11, 58, tzinfo=UTC)
DIGEST, OTHER = "ab" * 32, "cd" * 32


def _assigned(digest: str = DIGEST) -> KnowledgeSource:
    config = AssignedSourceConfig(
        version=1,
        reader="sitemap",
        ref="docs-1",
        generation=1,
        profile_digest=digest,
        selection="listed",
        changed_since=False,
        max_documents=100,
        paused=False,
    )
    return encode_assigned_source(
        org="acme",
        namespace="team",
        name="docs",
        source_id="22222222-2222-4333-8444-555555555555",
        worker_subject="sa:worker",
        registrant="sa:control",
        access=NAMESPACE_ACCESS,
        config=config,
        items=(AssignedItem(id="site"),),
    )


def _native(kind: str) -> KnowledgeSource:
    return KnowledgeSource(org="acme", namespace="team", name=kind, kind=kind, source_id="s-1")


def _report(
    digest: str = DIGEST, stage: str = "live", **outcomes: tuple[str, str]
) -> KnowledgeSourceWorkerQualification:
    results = [
        {"word": word, "outcome": outcomes.get(word, ("not_claimed", ""))[0]}
        | {"reason": outcomes.get(word, ("", ""))[1], "fixture": "fixtures"}
        for word in WORDS
    ]
    return KnowledgeSourceWorkerQualification.model_validate(
        {"spec_digest": digest, "stage": stage, "results": results, "ran_at": RAN.isoformat()}
    )


_LIVE = {
    "listing": ("proven", ""),
    "removal_evidence": ("proven", ""),
    "document_permissions": ("proven", ""),
    "search": ("failed", "no_criterion"),
}


def _stored(report: KnowledgeSourceWorkerQualification, digest: str = DIGEST) -> dict[str, Any]:
    detail, status = conformance.recorded(
        {"status": "ok"}, report, profile_digest=digest, done=True, now=NOW, claimed_at=NOW
    )
    assert status == "stored"
    return detail


def test_a_last_commit_stores_the_report_of_the_assigned_digest() -> None:
    before = {"status": "ok", "kept": 1}
    claimed = NOW - timedelta(minutes=5)
    after, status = conformance.recorded(
        before, _report(**_LIVE), profile_digest=DIGEST, done=True, now=NOW, claimed_at=claimed
    )
    assert status == "stored"
    assert after["kept"] == 1
    assert after[conformance.TRIED_KEY] == {
        "digest": DIGEST,
        "at": NOW.isoformat(),
        "claimed_at": claimed.isoformat(),
    }
    stored = after[conformance.REPORT_KEY]
    assert (stored["spec_digest"], stored["stage"], stored["stored_at"]) == (
        DIGEST,
        "live",
        NOW.isoformat(),
    )
    words = {r["word"]: (r["outcome"], r["reason"]) for r in stored["results"]}
    assert words["listing"] == ("proven", "")
    # The worker alone never proves who may read a document: the leak probe decides.
    assert words["document_permissions"] == ("failed", conformance.LEAK_PROBE_PENDING)
    assert before == {"status": "ok", "kept": 1}  # the detail read is left as it was


def test_another_digests_report_is_not_stored_but_counts_as_the_try() -> None:
    after, status = conformance.recorded(
        {"status": "ok"},
        _report(OTHER, **_LIVE),
        profile_digest=DIGEST,
        done=True,
        now=NOW,
        claimed_at=NOW,
    )
    assert status == "other_digest"
    assert conformance.REPORT_KEY not in after
    assert after[conformance.TRIED_KEY]["digest"] == DIGEST


def test_a_report_on_a_commit_that_does_not_end_the_turn_changes_nothing() -> None:
    before = {"status": "ok"}
    after, status = conformance.recorded(
        before, _report(**_LIVE), profile_digest=DIGEST, done=False, now=NOW, claimed_at=NOW
    )
    assert (after, status) == (before, "not_last_commit")


def test_a_report_at_every_bound_fits_the_stored_bound() -> None:
    """Fails when a report of every word, each at its wire bounds and the person listing
    proven with its flag, stores past MAX_REPORT_BYTES."""
    reason = "a" * REPORT_REASON_MAX
    results = [
        {"word": word, "outcome": "not_claimed", "reason": reason}
        | {"fixture": "f" * REPORT_FIXTURE_MAX}
        for word in WORDS
    ]
    results[-1] |= {"word": PERSON_LISTING, "outcome": "proven", "enumeration_complete": False}
    assert len(results) == 14
    checks = [{"name": "mcp_conformance", "outcome": "not_run", "reason": reason}]
    report = KnowledgeSourceWorkerQualification.model_validate(
        {
            "spec_digest": DIGEST,
            "stage": "offline",
            "api_version": "v" * REPORT_VERSION_MAX,
            "results": results,
            "checks": checks * REPORT_CHECKS_MAX,
            "ran_at": "2026-03-10T11:58:00.123456+00:00",
        }
    )
    stored = _stored(report)[conformance.REPORT_KEY]
    assert stored["results"][-1]["enumeration_complete"] is False
    assert len(json.dumps(stored, separators=(",", ":")).encode()) <= conformance.MAX_REPORT_BYTES


def _words(src: KnowledgeSource, detail: dict[str, Any], *, admin: bool = True) -> dict[str, Any]:
    caps, _ = conformance.qualified(src, detail)
    caps = caps if admin else conformance.shown(caps)
    return {
        word: (state.declared, state.proven, state.proven_at, state.reason)
        for word, state in caps.words.items()
    }


def test_a_native_kind_reads_the_words_its_release_proves() -> None:
    words = _words(_native("linear"), {})
    for word in WORDS:
        declared = word in NATIVE_WORDS["linear"]
        if word in NATIVE_PROVEN["linear"]:
            assert words[word] == (True, True, None, "")
        elif declared:
            assert words[word] == (True, False, None, "no_release_proof")
        else:
            assert words[word] == (False, False, None, "")
    caps, report = conformance.qualified(_native("linear"), {})
    assert report is None
    assert caps.spec_digest == native_digest("linear") == conformance.spec_digest(_native("linear"))
    # A report in a native source's state proves nothing more.
    assert _words(_native("notion"), _stored(_report(**_LIVE))) == _words(_native("notion"), {})


def test_a_worker_source_without_a_readable_report_proves_nothing() -> None:
    nothing = {word: (False, False, None, "") for word in WORDS}
    assert _words(_assigned(), {}) == nothing
    unreadable = {conformance.REPORT_KEY: {"spec_digest": DIGEST, "results": "all"}}
    assert _words(_assigned(), unreadable) == nothing
    assert _words(_native("web"), _stored(_report(**_LIVE))) == nothing


def test_a_live_report_for_the_digest_proves_its_words() -> None:
    words = _words(_assigned(), _stored(_report(**_LIVE)))
    assert words["listing"] == (True, True, RAN, "")
    assert words["removal_evidence"] == (True, True, RAN, "")
    assert words["document_permissions"] == (True, False, None, "failed:leak_probe_pending")
    assert words["search"] == (True, False, None, "failed:no_criterion")
    assert words["relations"] == (False, False, None, "")


def test_a_report_for_another_digest_proves_none_of_its_words() -> None:
    # The source was assigned again on another profile after the report was stored.
    words = _words(_assigned(OTHER), _stored(_report(**_LIVE)))
    assert words["listing"] == (True, False, None, "other_digest")
    assert words["relations"] == (False, False, None, "")


def test_an_offline_report_waits_for_its_live_stage() -> None:
    words = _words(_assigned(), _stored(_report(stage="offline", **_LIVE)))
    assert words["listing"] == (True, False, None, "live_pending")
    assert words["search"] == (True, False, None, "live_pending")


def test_every_reader_reads_whether_a_proven_person_listing_is_complete() -> None:
    """Fails when the flag is dropped for a reader who is no admin, as a reason is: it is
    a fact of the proof, which every reader of the proven word sees."""
    outcomes = _LIVE | {PERSON_LISTING: ("proven", "")}
    raw = _report(**outcomes).model_dump(mode="json")
    raw["results"][-1]["enumeration_complete"] = True
    detail = _stored(KnowledgeSourceWorkerQualification.model_validate(raw))
    caps, _ = conformance.qualified(_assigned(), detail)
    for state in (caps.words, conformance.shown(caps).words):
        assert (state[PERSON_LISTING].proven, state[PERSON_LISTING].enumeration_complete) == (
            True,
            True,
        )
        assert state["listing"].enumeration_complete is None


def test_a_reader_who_is_no_admin_reads_no_reason() -> None:
    detail = _stored(_report(**_LIVE))
    for src in (_assigned(), _assigned(OTHER), _native("linear")):
        admin, viewer = _words(src, detail), _words(src, detail, admin=False)
        assert {w: s[:3] for w, s in admin.items()} == {w: s[:3] for w, s in viewer.items()}
        assert all(state[3] == "" for state in viewer.values())


@pytest.mark.parametrize(
    ("detail", "due"),
    [
        ({}, "first"),
        (
            {
                conformance.TRIED_KEY: {
                    "digest": DIGEST,
                    "at": (NOW - timedelta(hours=1)).isoformat(),
                }
            },
            None,
        ),
        (
            {
                conformance.TRIED_KEY: {
                    "digest": DIGEST,
                    "at": (NOW - timedelta(days=2)).isoformat(),
                }
            },
            "first",
        ),
        ({conformance.TRIED_KEY: {"digest": OTHER, "at": NOW.isoformat()}}, "first"),
        ({conformance.TRIED_KEY: "garbled"}, "first"),
    ],
)
def test_a_turn_qualifies_first_while_no_report_holds_for_the_digest(
    detail: dict[str, Any], due: str | None
) -> None:
    assert conformance.qualify_due(detail, DIGEST, now=NOW) == due


def test_a_stored_live_report_asks_again_nightly_and_another_digest_from_the_start() -> None:
    """Fails when a stored live report is run again within a day, or not after one, or
    when another digest is not qualified from the start."""
    detail = _stored(_report(**_LIVE))
    assert conformance.qualify_due(detail, DIGEST, now=NOW + timedelta(hours=23)) is None
    later = NOW + timedelta(days=3)
    assert conformance.qualify_due(detail, DIGEST, now=later) == "nightly"
    assert conformance.qualify_due(detail, OTHER, now=later) == "first"
    # An offline report waits for its live run, never for the night.
    offline = _stored(_report(stage="offline", **_LIVE))
    assert conformance.qualify_due(offline, DIGEST, now=later) is None


@pytest.mark.parametrize(
    ("reason", "due"),
    [
        ("live:reader:rate_limited", "retry"),
        ("live:duplicate_id", "retry"),
        ("live:deadline:lookup", "retry"),
        ("reader:timeout", "retry"),
        ("deadline", "retry"),
        ("fixtures_missing", "retry"),
        ("harness_error", "retry"),
        # A criterion's verdict on the recording is not retried: only the nightly run
        # reads it again.
        ("duplicate_id", "nightly"),
        ("transient_gone:timeout", "nightly"),
        ("no_criterion", "nightly"),
        ("deadline:lookup", "nightly"),
    ],
)
def test_a_stored_report_that_failed_on_what_a_later_run_may_not_meet_asks_again(
    reason: str, due: str | None
) -> None:
    """Fails when a report whose word failed on the upstream's answer at the time, such as
    a rate limit during the live listing, leaves the word unproven until the spec changes,
    or when a retry is asked for before RETRY_AFTER_S."""
    detail = _stored(_report(listing=("proven", ""), removal_evidence=("failed", reason)))
    assert conformance.qualify_due(detail, DIGEST, now=NOW + timedelta(hours=1)) is None
    later = NOW + timedelta(seconds=conformance.RETRY_AFTER_S)
    assert conformance.qualify_due(detail, DIGEST, now=later) == due
    # The proven words stay proven until the retry's report replaces the report.
    assert _words(_assigned(), detail)["listing"] == (True, True, RAN, "")


def _tried(
    detail: dict[str, Any], report: KnowledgeSourceWorkerQualification, at: datetime
) -> dict[str, Any]:
    after, status = conformance.recorded(
        detail, report, profile_digest=DIGEST, done=True, now=at, claimed_at=at
    )
    assert status == "stored"
    return after


@pytest.mark.parametrize(
    "reason", ["deadline", "reader:timeout", "live:deadline", "live:reader:timeout"]
)
def test_a_digest_that_proves_nothing_and_ran_out_of_time_twice_is_not_asked_again(
    reason: str,
) -> None:
    """Fails when a spec whose reader waits longer between requests than a run's bound
    allows, and that holds no proven word, is qualified again every day, each run
    spending that bound of a turn."""
    timed_out = _report(removal_evidence=("failed", reason))
    day = timedelta(seconds=conformance.RETRY_AFTER_S)
    detail = _tried({"status": "ok"}, timed_out, NOW)
    assert conformance.qualify_due(detail, DIGEST, now=NOW + day) == "retry"
    detail = _tried(detail, timed_out, NOW + day)
    assert detail[conformance.TRIED_KEY]["timed_out"] == conformance.TIMED_OUT_RUNS
    assert conformance.qualify_due(detail, DIGEST, now=NOW + 5 * day) is None
    # Another digest is another spec, qualified from the start.
    assert conformance.qualify_due(detail, OTHER, now=NOW + 5 * day) == "first"


def test_a_report_whose_run_kept_its_time_ends_the_run_of_those_that_did_not() -> None:
    timed_out = _report(listing=("failed", "live:deadline"))
    limited = _report(listing=("failed", "live:reader:rate_limited"))
    day = timedelta(seconds=conformance.RETRY_AFTER_S)
    detail = _tried(_tried({"status": "ok"}, timed_out, NOW), limited, NOW + day)
    assert "timed_out" not in detail[conformance.TRIED_KEY]
    detail = _tried(detail, timed_out, NOW + 2 * day)
    assert detail[conformance.TRIED_KEY]["timed_out"] == 1
    assert conformance.qualify_due(detail, DIGEST, now=NOW + 3 * day) == "retry"


# The person listing proof


def _listing(
    outcome: str, reason: str = "", *, flag: bool | None = None, **over: Any
) -> KnowledgeSourceWorkerQualification:
    """A live report whose `person_listing` result is `outcome` with `reason`, and `flag`
    as its `enumeration_complete`, stored for DIGEST."""
    raw = _report(**(_LIVE | {PERSON_LISTING: (outcome, reason)}), **over).model_dump(mode="json")
    raw["results"][WORDS.index(PERSON_LISTING)]["enumeration_complete"] = flag
    return KnowledgeSourceWorkerQualification.model_validate(raw)


@pytest.mark.parametrize(
    ("src", "detail", "proof"),
    [
        # Without a readable report the spec declares nothing; the reason says why.
        (_assigned(), {}, (False, "", "no_report", None)),
        (
            _assigned(),
            {conformance.REPORT_KEY: {"spec_digest": DIGEST, "results": "all"}},
            (False, "", "unreadable", None),
        ),
        (_assigned(), _stored(_listing("not_claimed")), (False, "", "not_declared", None)),
        (
            _assigned(OTHER),
            _stored(_listing("proven", flag=True)),
            (False, "", "other_digest", None),
        ),
        (
            _assigned(),
            _stored(_listing("proven", flag=True, stage="offline")),
            (False, "", "live_pending", None),
        ),
        (
            _assigned(),
            _stored(_listing("failed", "transient_open")),
            (False, "", "failed:transient_open", None),
        ),
        (
            _assigned(),
            _stored(_listing("failed", "no_person_fixtures")),
            (False, "", "failed:no_person_fixtures", None),
        ),
        (
            _assigned(),
            _stored(_listing("failed", "soundness:listed_denied")),
            (False, "soundness", "failed:soundness:listed_denied", None),
        ),
        (
            _assigned(),
            _stored(_listing("failed", "content_invariance:content_differs")),
            (False, "content_invariance", "failed:content_invariance:content_differs", None),
        ),
        (_assigned(), _stored(_listing("proven", flag=True)), (True, "", "", True)),
        (_assigned(), _stored(_listing("proven", flag=False)), (True, "", "", False)),
        # A proven result without the flag reads as incomplete.
        (_assigned(), _stored(_listing("proven")), (True, "", "", False)),
    ],
)
def test_a_worker_sources_person_listing_proof_reads_its_report(
    src: KnowledgeSource, detail: dict[str, Any], proof: tuple[bool, str, str, bool | None]
) -> None:
    """Fails when a refusal of observed access could not name the failed probe, or could
    not tell a missing or unreadable report from a spec that does not declare the word,
    or when a report that proves nothing for the source's spec reads as proven."""
    got = conformance.person_listing_proof(src, detail)
    assert (got.proven, got.probe, got.reason, got.enumeration_complete) == proof


def test_a_failed_reason_names_its_probe_only_with_a_rule() -> None:
    named = person_listing_from(False, "failed:soundness:listed_denied", None)
    assert named == PersonListingProof(False, "soundness", "failed:soundness:listed_denied", None)
    assert person_listing_from(False, "failed:soundness:", None).probe == ""
    assert person_listing_from(False, "failed:soundness", None).probe == ""


def test_a_word_with_a_result_not_proven_beside_a_proven_one_reads_not_claimed() -> None:
    results = (
        WordResult(PERSON_LISTING, "proven", "", "one", True),
        WordResult(PERSON_LISTING, "not_claimed", "", "two"),
    )
    report = QualificationReport(DIGEST, "live", "v1", results, RAN)
    got = person_listing_of(capabilities_from([PERSON_LISTING], report, DIGEST))
    assert got == PersonListingProof(False, "", "not_claimed", None)


def test_a_kind_without_a_live_verdict_reads_no_release_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(conformance, "NATIVE_PERSON_LISTING", MappingProxyType({}))
    for kind in (*NATIVE_WORDS, "web"):
        assert conformance.kind_person_listing(kind) == PersonListingProof(
            False, "", "no_release_proof", None
        )
        assert conformance.person_listing_proof(_native(kind), {}) == PersonListingProof(
            False, "", "no_release_proof", None
        )


def test_a_failed_live_verdict_names_its_probe_for_the_kind_and_its_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a native source of a kind whose verdict failed, a word the kind then
    does not declare, reads `not_declared` instead of the failed probe."""
    failed = NativePersonListing(
        proven=False, reason="failed:revocation:revoked_opened", enumeration_complete=None
    )
    monkeypatch.setattr(conformance, "NATIVE_PERSON_LISTING", MappingProxyType({"notion": failed}))
    declared = {**NATIVE_WORDS, "notion": NATIVE_WORDS["notion"] - {PERSON_LISTING}}
    monkeypatch.setattr(conformance, "NATIVE_WORDS", MappingProxyType(declared))
    kind = conformance.kind_person_listing("notion")
    assert kind == PersonListingProof(False, "revocation", "failed:revocation:revoked_opened", None)
    assert conformance.person_listing_proof(_native("notion"), {}) == kind
    words = conformance.qualified(_native("notion"), {})[0].words
    assert not words[PERSON_LISTING].declared


@pytest.mark.parametrize("complete", [False, True])
def test_a_proven_live_verdict_proves_the_word_with_its_flag(
    monkeypatch: pytest.MonkeyPatch, complete: bool
) -> None:
    """Fails when a native kind's proven verdict does not reach its sources' words with
    the release's mark (no run time) and its flag, or reaches them through NATIVE_PROVEN."""
    proven = NativePersonListing(proven=True, reason="", enumeration_complete=complete)
    monkeypatch.setattr(conformance, "NATIVE_PERSON_LISTING", MappingProxyType({"notion": proven}))
    declared = {**NATIVE_WORDS, "notion": NATIVE_WORDS["notion"] | {PERSON_LISTING}}
    monkeypatch.setattr(conformance, "NATIVE_WORDS", MappingProxyType(declared))
    caps, _ = conformance.qualified(_native("notion"), {})
    for shown in (caps, conformance.shown(caps)):
        state = shown.words
        assert state[PERSON_LISTING] == WordState(
            declared=True, proven=True, proven_at=None, enumeration_complete=complete
        )
        assert state["listing"].enumeration_complete is None
    assert PERSON_LISTING not in NATIVE_PROVEN["notion"]
    want = PersonListingProof(True, "", "", complete)
    assert conformance.kind_person_listing("notion") == want
    assert conformance.person_listing_proof(_native("notion"), {}) == want
