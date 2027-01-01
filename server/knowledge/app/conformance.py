"""A source's qualification: when a worker turn is asked to qualify its spec, how the
report its last commit carries is stored on the source's sync state, and the capability
words a card shows from it (docs/architecture/source-contract.md#qualification). Pure:
the callers read and write the state.

A report proves words only for the spec digest it judged, and only from the live stage:
no report, an unreadable one, one for another digest and an offline one prove nothing.
A native kind's words are proven by the release (`native_proof`). The report's reasons
are shown to the namespace's admins alone.

A turn qualifies on a namespace admin's request, then while no report that claims a word
holds for the digest, and once a day after a live one (`qualify_due`). A
`document_permissions` pass is held until the server's leak probe of the turn's access
probe confirms it (`leak_probe`). A run that no longer proves a word the last run that
read it under the same digest proved sets `requalify` until a later run proves it again.
A run that could not judge a word (a reader's transient error such as an upstream rate
limit, or a credential a person must reconnect, the deadline, a harness or fixtures that
could not run, a pass no probe judged) says nothing of the upstream and owes nothing, and
a source read namespace-wide, which no probe judges, owes no `document_permissions`.

A worker's done commit also carries the contract its spec declares (data sets, lag bounds,
terms, credential mode), stored for the assigned digest beside the report. A contract of
another digest, or none, declares one data set and no bound tighter than the
deployment's, and one of the assigned digest this build cannot read also forbids copies;
it proves nothing either way, since only the report proves words. So does the link
pattern the spec declares, stored for the assigned digest, and the harness's check of
it on the recorded fixtures, stored inside the report: a link resolves through the
pattern only while that check passed under the assigned digest (`link_pattern_for`).

A revision of the spec, mounted beside the assigned one, takes effect only once it
qualifies under its own digest and a namespace admin approves it. A namespace admin asks
for its qualification (`REVISION_KEY`), and the next claim of a worker that holds both
digests and qualifies revisions is a turn bound to the revision, unless a request for the
assigned spec made since waits (`revision_due`); that claim is the revision's try
(`revision_claimed`). The turn's report, declared contract and link pattern go to a
record beside the assigned spec's (`revision_recorded`). An approval is refused until
that record holds a live report of the revision and a passed check of the link pattern
it declares (`revision_refusal`), and then carries it into the assigned keys
(`approved`).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Final, Literal

import pydantic

from server.core.logging_config import log_value
from server.knowledge.api.models_contract import DeclaredContract
from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerLinkPatternCheck,
    KnowledgeSourceWorkerQualification,
    KnowledgeSourceWorkerWordResult,
)
from server.knowledge.domain import kinds
from server.knowledge.domain.assigned_source import AssignedSourceRefused, assigned_config
from server.knowledge.domain.contract_choice import DEFAULT_DATA_SET, ChoiceRefused
from server.knowledge.domain.native_proof import (
    NATIVE_PERSON_LISTING,
    NATIVE_PROVEN,
    native_digest,
)
from server.knowledge.domain.source_contract import (
    NATIVE_WORDS,
    PARTIAL_WORDS,
    PERSON_LISTING,
    WORDS,
    Capabilities,
    Contract,
    DataSet,
    LagBounds,
    PersonListingProof,
    QualificationReport,
    Terms,
    Word,
    WordResult,
    WordState,
    capabilities_from,
    parse_report,
    person_listing_from,
    person_listing_of,
    tighter_bounds,
    tighter_terms,
)
from server.knowledge.domain.source_worker_schedule import QUALIFY_REQUESTED_KEY, parsed_time
from server.knowledge.domain.sources import KnowledgeSource, is_worker_source

log = logging.getLogger(__name__)

# The word of a claim answer's `server_features` that says the server stores the report a
# turn's last commit carries.
CONTRACT_V2: Final = "contract_v2"
# The word that says the server stores the contract a done commit declares.
CONTRACT_DECLARED: Final = "contract_declared"
# A claim lists the word `person_listing` among its `server_features`, and a worker sends
# that word only then, once every live process runs this migration: an older build's
# report parser reads a report that names the word as unreadable, and its commit model
# refuses the word.
PERSON_LISTING_MIGRATION: Final = 503
REPORT_KEY: Final = "qualification"  # the stored report, in the sync detail
# {digest, contract}: the contract the last done commit declared, and the digest it was
# stored for.
CONTRACT_KEY: Final = "declared_contract"
# {digest, at, claimed_at, timed_out}: the last report a turn sent, when its commit landed
# and when its turn was claimed, and with `timed_out` how many of the digest's stored
# reports in a row ran out of time.
TRIED_KEY: Final = "qualify_tried"
# not a setting: the most a stored report takes as JSON, which the commit model's bounds
# keep every report of the fourteen words under (a unit test holds it), so the state row
# stays small.
MAX_REPORT_BYTES: Final = 8192
# not a setting: a digest a turn reported on is not asked for again sooner, so a report
# that was not stored, or failed on what a later run may not meet, costs one run a day.
RETRY_AFTER_S: Final = 86_400
# The failures a later run of the same spec may not meet: a live check's, which read the
# upstream as it was then, a reader's error, fixtures as the worker found them mounted,
# the run's deadline and a harness that could not run. A criterion's verdict on the
# recording, `live_ops`'s `deadline:<op>` included, is not retried: only the nightly run
# of a live report reads it again.
_RETRIED_PREFIXES: Final = ("live:", "reader:", "fixtures_")
_RETRIED: Final = frozenset({"deadline", "harness_error"})
# The failures of a run that could not judge its word, a criterion's or its live check's
# (`live:<failure>`): a reader's transient error (the upstream's rate limit, its timeout
# or its outage), a credential the upstream no longer takes (`reconnect_required`,
# `access_revoked`), which the turn's own status asks a person to fix, fixtures as the
# worker found them mounted (`fixtures_<rule>`), the run's deadline and a harness that
# could not run. None says anything of the upstream. Every other reader error, such as
# `protocol`, `mapping_changed` or `denied`, is the upstream's answer: a verdict.
_UNJUDGED_FAILURES: Final = frozenset(
    {
        "deadline",
        "harness_error",
        "reader:access_revoked",
        "reader:rate_limited",
        "reader:reconnect_required",
        "reader:timeout",
        "reader:upstream_unavailable",
    }
)
# The failures of a run whose time ran out. A reader that waits longer between requests
# than the run's bound allows meets them on every run.
_TIMED_OUT: Final = frozenset(
    {"deadline", "reader:timeout", "live:deadline", "live:reader:timeout"}
)
# not a setting: the stored reports in a row that ran out of time after which a digest
# that holds no proven word is not asked for again until the spec changes: one retry for
# a run a slow upstream cut. One that holds a proven word keeps its nightly run.
TIMED_OUT_RUNS: Final = 2
# The start of every reason the server's leak probe gives `document_permissions`; a
# worker's report that names one is refused, so a stored one is always the probe's.
PROBE_REASON: Final = "leak_probe"
# The rule a `document_permissions` pass is held on until the server's leak probe confirms
# it: the worker alone never proves the word.
LEAK_PROBE_PENDING: Final = "leak_probe_pending"
# The leak probe's failure when its own reads bound no source or failed.
PROBE_UNREAD: Final = "leak_probe:unread"
# The reasons of a `document_permissions` result no leak probe judged: none ran, or its
# own reads failed. Neither says anything of the upstream.
_UNPROBED: Final = frozenset({LEAK_PROBE_PENDING, PROBE_UNREAD})
# {holder, reason, canary}: the qualification a claim handed out, until that turn's last
# commit, which keeps only {canary}; the source's next claim retires the canary a record
# names and drops it.
TURN_KEY: Final = "qualify_turn"
# {digest, words, at, reason}: the words the stored report no longer proves that an
# earlier report under the same digest proved.
REQUALIFY_KEY: Final = "requalify"
# {digest, words}: the words the last run that read them proved under the digest, kept
# through a report whose run could not judge them, so a later run that fails one owes it.
PROVEN_KEY: Final = "qualify_proven"
# {digest, turns}: how many turns of the digest in a row named an access probe and ended
# with no report, as every turn of a spec that runs no qualification does.
UNREPORTED_KEY: Final = "qualify_unreported"
# not a setting: the turns in a row that named an access probe and ended with no report
# after which a claim names none until the digest has a report: one more try for a put
# that was paced or not answered.
UNREPORTED_TURNS: Final = 2
# not a setting: a live report is run again once a day, so a word the upstream stopped
# keeping is found within a day.
REQUALIFY_INTERVAL_S: Final = 86_400
# The word of a claim's `features` that says the worker puts the access probe a
# qualification turn names.
QUALIFY_CANARY: Final = "qualify_canary"
PERMISSIONS: Final[Word] = "document_permissions"
# The word of a claim answer's `server_features` that says a done commit's `link_pattern`
# and `link_pattern_check` are stored.
LINK_PATTERNS: Final = "link_patterns"
# The word of a claim's `features` that says the worker qualifies a revision of a spec
# it holds beside the assigned one.
QUALIFY_REVISION: Final = "qualify_revision"
# {digest, pattern}: the link pattern the last done commit declared, '' for none, and the
# digest it was stored for.
PATTERN_KEY: Final = "declared_link_pattern"
# Inside a stored report: the harness's check of the spec's link pattern on its fixtures.
CHECK_KEY: Final = "link_pattern_check"
# {digest, requested_at, claimed_at}: the one revision of the spec a namespace admin asked
# to qualify, and when the last turn bound to it was claimed: its try, ended or not.
REVISION_KEY: Final = "qualify_revision"
# {holder, digest}: the turn a claim bound to a revision, until that turn's last commit;
# the source's next claim drops it. Apart from TURN_KEY, whose every record the build
# before reads as naming an access probe.
REVISION_TURN_KEY: Final = "qualify_revision_turn"
# {digest, report, contract, link_pattern, claimed_at}: what the last turn bound to a
# revision reported: its report (the link pattern's check inside), the contract and the
# link pattern it declares, and when that turn was claimed.
REVISION_RECORD_KEY: Final = "qualification_revision"

Status = Literal["stored", "stored_revision", "other_digest", "not_last_commit"]
Reason = Literal["first", "retry", "request", "nightly"]


def _unjudged_failure(reason: str) -> bool:
    """Whether a failure's `reason` says its run could not judge the word."""
    failure = reason.removeprefix("live:")
    return failure in _UNJUDGED_FAILURES or failure.startswith("fixtures_")


def _retried(report: QualificationReport) -> bool:
    """Whether the report failed a word on what a later run may not meet."""
    return any(
        r.outcome == "failed" and (r.reason in _RETRIED or r.reason.startswith(_RETRIED_PREFIXES))
        for r in report.results
    )


def _timed_out(report: QualificationReport | KnowledgeSourceWorkerQualification) -> bool:
    """Whether the report's run ran out of time."""
    return any(r.outcome == "failed" and r.reason in _TIMED_OUT for r in report.results)


def _tried(detail: Mapping[str, Any], profile_digest: str) -> Mapping[str, Any]:
    """The record of the last turn that reported on `profile_digest`; empty for none."""
    tried = detail.get(TRIED_KEY)
    return tried if isinstance(tried, Mapping) and tried.get("digest") == profile_digest else {}


def _timed_out_runs(tried: Mapping[str, Any]) -> int:
    runs = tried.get("timed_out")
    return runs if type(runs) is int else 0


def requested(detail: Mapping[str, Any], profile_digest: str) -> datetime | None:
    """When a namespace admin asked for a qualification that no turn claimed since has
    reported on under `profile_digest`; None when none waits. A turn claimed before the
    request started without it, so its report answers none."""
    at = parsed_time(detail.get(QUALIFY_REQUESTED_KEY))
    if at is None:
        return None
    claimed = parsed_time(_tried(detail, profile_digest).get("claimed_at"))
    return at if claimed is None or at > claimed else None


def _claiming(detail: Mapping[str, Any], profile_digest: str) -> QualificationReport | None:
    """The stored report of `profile_digest` when it claims a word; None for none, an
    unreadable one, another digest's and one that claims no word, as an approved revision
    whose spec has no `conformance` block holds: its turns send no report, so they are
    asked and probed as those of any spec that sends none."""
    report = parse_report(detail.get(REPORT_KEY))
    if report is None or report.spec_digest != profile_digest:
        return None
    return report if any(r.outcome != "not_claimed" for r in report.results) else None


def qualify_due(detail: Mapping[str, Any], profile_digest: str, *, now: datetime) -> Reason | None:
    """Why a turn of the source on `profile_digest` claimed at `now` should qualify its
    spec: `request` while a namespace admin's request made by `now` waits (`requested`),
    whatever else holds; `first` while no report that claims a word is stored for the
    digest (`_claiming`); `retry` while the stored one failed a word on what a later run
    may not meet; `nightly` while the stored one ran live, once REQUALIFY_INTERVAL_S
    passed since a turn reported on the digest. None otherwise, and within RETRY_AFTER_S
    of that turn. Once TIMED_OUT_RUNS of its reports in a row ran out of time, `first` and
    `retry` stop, and `nightly` holds on the same interval while the digest still holds a
    proven word (`_last_proven`), so a word the upstream stops meeting is still found."""
    asked = requested(detail, profile_digest)
    if asked is not None and asked <= now:  # one made since is the next turn's
        return "request"
    report = _claiming(detail, profile_digest)
    tried = _tried(detail, profile_digest)
    at = parsed_time(tried.get("at"))
    # The last try is the server's own time, never older than the stored report.
    aged = at is None or now - at >= timedelta(seconds=REQUALIFY_INTERVAL_S)
    if report is not None and not _retried(report):
        return "nightly" if report.stage == "live" and aged else None
    if _timed_out_runs(tried) >= TIMED_OUT_RUNS:
        return "nightly" if aged and _last_proven(detail, profile_digest) else None
    if at is not None and now - at < timedelta(seconds=RETRY_AFTER_S):
        return None
    return "first" if report is None else "retry"


def _unreported_turns(detail: Mapping[str, Any], profile_digest: str) -> int:
    held = detail.get(UNREPORTED_KEY)
    if not isinstance(held, Mapping) or held.get("digest") != profile_digest:
        return 0
    turns = held.get("turns")
    return turns if type(turns) is int else 0


def names_probe(detail: Mapping[str, Any], profile_digest: str) -> bool:
    """Whether a qualification turn of `profile_digest` names an access probe: not once
    UNREPORTED_TURNS turns in a row that named one ended with no report while the digest
    has none stored that claims a word (`_claiming`), as a spec that runs no
    qualification does, so its claims write nothing; again once the digest has one."""
    if _claiming(detail, profile_digest) is not None:
        return True
    return _unreported_turns(detail, profile_digest) < UNREPORTED_TURNS


def unreported(detail: dict[str, Any], profile_digest: str) -> dict[str, Any]:
    """The sync detail once the last commit of a turn of `profile_digest` whose claim
    named an access probe carried no report."""
    turns = _unreported_turns(detail, profile_digest) + 1
    return {**detail, UNREPORTED_KEY: {"digest": profile_digest, "turns": turns}}


def proves_permissions(report: KnowledgeSourceWorkerQualification) -> bool:
    """Whether the worker's harness passed `document_permissions`, which only the leak
    probe confirms."""
    return any(r.word == PERMISSIONS and r.outcome == "proven" for r in report.results)


def _held(result: KnowledgeSourceWorkerWordResult, probe: WordResult | None) -> dict[str, Any]:
    """The stored form of a result; a `document_permissions` pass is the leak probe's
    outcome, held as failed while no probe ran, and a proven `person_listing` keeps its
    flag."""
    if result.word == PERMISSIONS and result.outcome == "proven":
        if probe is None:
            return {"word": result.word, "outcome": "failed", "reason": LEAK_PROBE_PENDING}
        return {"word": result.word, "outcome": probe.outcome, "reason": probe.reason}
    held: dict[str, Any] = {"word": result.word, "outcome": result.outcome, "reason": result.reason}
    if result.enumeration_complete is not None:
        held["enumeration_complete"] = result.enumeration_complete
    return held


def report_json(
    report: KnowledgeSourceWorkerQualification,
    *,
    now: datetime,
    probe: WordResult | None = None,
    check: KnowledgeSourceWorkerLinkPatternCheck | None = None,
) -> dict[str, Any]:
    """The report as the sync detail stores it, with the leak probe's outcome `probe` and
    the link pattern's `check`."""
    stored: dict[str, Any] = {
        "spec_digest": report.spec_digest,
        "stage": report.stage,
        "api_version": report.api_version,
        "results": [{**_held(r, probe), "fixture": r.fixture} for r in report.results],
        "checks": [c.model_dump() for c in report.checks],
        "ran_at": report.ran_at.isoformat(),
        "stored_at": now.replace(microsecond=0).isoformat(),
    }
    if check is not None:
        stored[CHECK_KEY] = check.model_dump()
    return stored


def proven_words(raw: object, profile_digest: str) -> frozenset[str]:
    """The words a stored report proves under `profile_digest` from the live stage; none
    for no report, an unreadable one, another digest's and an offline one."""
    report = parse_report(raw)
    if report is None or report.spec_digest != profile_digest or report.stage != "live":
        return frozenset()
    return frozenset(r.word for r in report.results if r.outcome == "proven")


def requalify_of(detail: Mapping[str, Any], profile_digest: str) -> Mapping[str, Any] | None:
    """The stored `requalify` of `profile_digest`; None for none and another digest's."""
    held = detail.get(REQUALIFY_KEY)
    if isinstance(held, Mapping) and held.get("digest") == profile_digest:
        return held
    return None


def _unjudged(stored: Mapping[str, Any], words: frozenset[str]) -> frozenset[str]:
    """The words of `words` the stored report does not judge: one it holds no result for,
    as a worker leaves out `person_listing` for a claim that did not list the word, and
    one failed by a run that could not judge it: a reader's transient error, such as an
    upstream rate limit, or a credential a person must reconnect, the deadline, a harness
    that could not run or fixtures it could not read (`_unjudged_failure`), and a
    `document_permissions` pass no leak probe judged, none having run, as for a source
    read namespace-wide or a turn whose claim a build without the probe answered, or its
    own reads having failed. None says anything of the upstream, so the word is stored
    unproven and owes nothing."""
    results = {r["word"]: r for r in stored["results"]}
    return frozenset(
        word
        for word in words
        if (r := results.get(word)) is None
        or (
            r["outcome"] == "failed"
            and (r["reason"] in _UNPROBED or _unjudged_failure(r["reason"]))
        )
    )


def _last_proven(detail: Mapping[str, Any], profile_digest: str) -> frozenset[str]:
    """The words the last run that read them proved under `profile_digest`: those kept
    in `PROVEN_KEY`, with those of the stored report, which a build that keeps no such
    record may have written since."""
    held = detail.get(PROVEN_KEY)
    kept: frozenset[str] = frozenset()
    if isinstance(held, Mapping) and held.get("digest") == profile_digest:
        words = held.get("words")
        if isinstance(words, list):
            kept = frozenset(w for w in words if isinstance(w, str))
    return kept | proven_words(detail.get(REPORT_KEY), profile_digest)


def _requalified(
    before: Mapping[str, Any],
    after: dict[str, Any],
    profile_digest: str,
    *,
    now: datetime,
    reason: str,
    mirrored: bool,
) -> None:
    """Set `after`'s `requalify` to the words the new report does not prove that the last
    run that read them proved (`_last_proven`), but for one the new run could not judge
    (`_unjudged`), or that a `requalify` of the digest still owed; drop it once the new
    report proves them all. A source not `mirrored` owes no `document_permissions`: no
    probe judges a copy read namespace-wide. A `requalify` that still owes a word keeps
    when it was set and why. A word the run could not judge stays among the words last
    proven."""
    held = requalify_of(before, profile_digest)
    owed = set(held.get("words") or ()) if held is not None else set()
    proven = proven_words(after[REPORT_KEY], profile_digest)
    last = _last_proven(before, profile_digest)
    unjudged = _unjudged(after[REPORT_KEY], last)
    owed |= last - unjudged
    owed -= proven
    if not mirrored:
        owed.discard(PERMISSIONS)
    after[PROVEN_KEY] = {"digest": profile_digest, "words": sorted(proven | unjudged)}
    if not owed:
        after.pop(REQUALIFY_KEY, None)
        return
    started: dict[str, Any] = {"at": now.replace(microsecond=0).isoformat(), "reason": reason}
    if held is not None:
        started = {"at": held.get("at"), "reason": held.get("reason")}
    after[REQUALIFY_KEY] = {"digest": profile_digest, "words": sorted(owed), **started}


def recorded(
    detail: dict[str, Any],
    report: KnowledgeSourceWorkerQualification,
    *,
    profile_digest: str,
    done: bool,
    now: datetime,
    claimed_at: datetime,
    probe: WordResult | None = None,
    check: KnowledgeSourceWorkerLinkPatternCheck | None = None,
    reason: str = "",
    mirrored: bool = True,
) -> tuple[dict[str, Any], Status]:
    """The sync detail with the report a commit of the turn claimed at `claimed_at`
    carried applied, and the commit answer's status: stored for the assigned digest on
    the turn's last commit, its `document_permissions` pass the leak probe's outcome
    `probe` and the link pattern's `check` inside; another digest's is not stored.
    Either counts as the turn's try, so the next
    turn does not ask again before RETRY_AFTER_S, and answers a request made by the
    claim, which it removes: a try the build before records names no claim, and would
    ask it again. A stored report whose run ran out of time extends the digest's run of
    such reports; any other report ends it. A stored report also sets or clears
    `requalify`, naming the qualification's `reason`, where a source not `mirrored` owes
    no `document_permissions`, records the words last proven and ends the digest's turns
    with no report."""
    if not done:
        return detail, "not_last_commit"
    stored = report.spec_digest == profile_digest
    tried: dict[str, Any] = {
        "digest": profile_digest,
        "at": now.replace(microsecond=0).isoformat(),
        "claimed_at": claimed_at.isoformat(),
    }
    if stored and _timed_out(report):
        tried["timed_out"] = _timed_out_runs(_tried(detail, profile_digest)) + 1
    after = {**detail, TRIED_KEY: tried}
    asked = parsed_time(detail.get(QUALIFY_REQUESTED_KEY))
    if asked is not None and asked <= claimed_at:
        del after[QUALIFY_REQUESTED_KEY]
    if not stored:
        return after, "other_digest"
    after.pop(UNREPORTED_KEY, None)
    after[REPORT_KEY] = report_json(report, now=now, probe=probe, check=check)
    _requalified(detail, after, profile_digest, now=now, reason=reason, mirrored=mirrored)
    return after, "stored"


def permissions_state(
    detail: Mapping[str, Any], profile_digest: str
) -> Literal["proven", "probe_failed", "unproven"]:
    """`document_permissions` as the stored live report of `profile_digest` holds it:
    proven, failed by the leak probe (`leak_probe:<case>`), or neither, as after a probe
    that read nothing (`PROBE_UNREAD`), which the next run reads again."""
    report = parse_report(detail.get(REPORT_KEY))
    if report is None or report.spec_digest != profile_digest or report.stage != "live":
        return "unproven"
    for result in report.results:
        if result.word != PERMISSIONS:
            continue
        if result.outcome == "proven":
            return "proven"
        if result.reason.startswith(f"{PROBE_REASON}:") and result.reason != PROBE_UNREAD:
            return "probe_failed"
    return "unproven"


def log_requalify(
    src: KnowledgeSource, *, before: Mapping[str, Any] | None, after: Mapping[str, Any] | None
) -> None:
    """Log a change of the source's `requalify`, read before and after `recorded`, which
    stays pure: the words lost, or that the source proves them again. Words only."""
    if after is not None and after != before:
        log.warning(
            "source requalify failed org=%s namespace=%s source=%s words=%s",
            log_value(src.org),
            log_value(src.namespace),
            log_value(src.name),
            ",".join(str(w) for w in after.get("words") or ()),
        )
    elif before is not None and after is None:
        log.info(
            "source requalify passed org=%s namespace=%s source=%s",
            log_value(src.org),
            log_value(src.namespace),
            log_value(src.name),
        )


def approved_api_version(detail: Mapping[str, Any], profile_digest: str) -> str:
    """The upstream API version the stored report of `profile_digest` names: the one its
    mapping was reviewed against. '' for none, an unreadable report or another digest's."""
    report = parse_report(detail.get(REPORT_KEY))
    if report is None or report.spec_digest != profile_digest:
        return ""
    return report.api_version


def spec_digest(src: KnowledgeSource) -> str:
    """The digest of the spec the source runs: its assigned profile's, a native kind's
    release digest, '' for any other source."""
    if is_worker_source(src):
        history = src.worker_history
        if history is None:
            return ""
        try:
            return assigned_config(history.config_json).profile_digest
        except AssignedSourceRefused:
            return ""
    return native_digest(src.kind) if src.kind in NATIVE_WORDS else ""


def _native(kind: str, digest: str) -> Capabilities:
    """A native kind's words under its release `digest`: proven by the release as
    `NATIVE_PROVEN` says, and `person_listing` as its proven live verdict says with its
    flag, with no run time; a declared word without that proof is unproven,
    `no_release_proof`."""
    declared = NATIVE_WORDS.get(kind, frozenset())
    proven, partial = NATIVE_PROVEN.get(kind, frozenset()), PARTIAL_WORDS.get(kind, frozenset())
    complete: bool | None = None
    if (listing := NATIVE_PERSON_LISTING.get(kind)) is not None and listing.proven:
        proven, complete = proven | {PERSON_LISTING}, listing.enumeration_complete
    states: dict[Word, WordState] = {}
    for word in WORDS:
        if word not in declared:
            states[word] = WordState(declared=False, proven=False, proven_at=None)
        elif word in proven:
            states[word] = WordState(
                declared=True,
                proven=True,
                proven_at=None,
                reason="partial" if word in partial else "",
                enumeration_complete=complete if word == PERSON_LISTING else None,
            )
        else:
            states[word] = WordState(
                declared=True, proven=False, proven_at=None, reason="no_release_proof"
            )
    return Capabilities(MappingProxyType(states), digest)


def _pending(caps: Capabilities, claimed: Iterable[Word]) -> Capabilities:
    """`caps` with every claimed word unproven, `live_pending`: an offline report has not
    met the upstream."""
    pending = frozenset(claimed)
    states = {
        word: WordState(declared=True, proven=False, proven_at=None, reason="live_pending")
        if word in pending
        else state
        for word, state in caps.words.items()
    }
    return Capabilities(MappingProxyType(states), caps.spec_digest)


def shown(caps: Capabilities) -> Capabilities:
    """`caps` without its reasons, for a reader who is no admin. Whether enumeration is
    complete is a fact of the proof, not of the report, so every reader sees it."""
    states = {word: replace(state, reason="") for word, state in caps.words.items()}
    return Capabilities(MappingProxyType(states), caps.spec_digest)


def qualified(
    src: KnowledgeSource, detail: Mapping[str, Any], *, digest: str | None = None
) -> tuple[Capabilities, QualificationReport | None]:
    """The source's words as an admin's card shows them, each unproven one with why, and
    the stored report of the spec the source runs, or of the spec of `digest`, from one
    read of that report. A native kind's words are the release's, and it has no report.
    A worker source's are those of the report its sync state holds, read fail closed:
    none or an unreadable one proves nothing, another digest's proves none of the words
    it claims and is not answered, and an offline one proves none either. `shown` drops
    the reasons for anyone else."""
    digest = spec_digest(src) if digest is None else digest
    if not is_worker_source(src):
        return _native(src.kind, digest), None
    caps, report, _ = _worker_read(detail, digest)
    return caps, report


def _worker_read(
    detail: Mapping[str, Any], digest: str
) -> tuple[Capabilities, QualificationReport | None, str]:
    """A worker source's words and report for the spec `digest`, as `qualified` answers
    them, and '' or why no report was read: `no_report` when its sync state holds none,
    `unreadable` when it holds one this build cannot parse. The one read of the report,
    for the card and for the proof of `person_listing` alike."""
    raw = detail.get(REPORT_KEY)
    report = parse_report(raw)
    if report is None:
        unread = "no_report" if raw is None else "unreadable"
        return capabilities_from((), None, digest, unreadable=raw is not None), None, unread
    claimed = [r.word for r in report.results if r.outcome != "not_claimed"]
    caps = capabilities_from(claimed, report, digest)
    if not digest or report.spec_digest != digest:
        return caps, None, ""
    return (caps if report.stage == "live" else _pending(caps, claimed)), report, ""


def kind_person_listing(kind: str) -> PersonListingProof:
    """Whether a native kind proves `person_listing`, before any source of it exists: as
    its committed live verdict says (`NATIVE_PERSON_LISTING`), a failed one naming its
    probe; `no_release_proof` for a kind with no live set."""
    listing = NATIVE_PERSON_LISTING.get(kind)
    if listing is None:
        return person_listing_from(False, "no_release_proof", None)
    return person_listing_from(listing.proven, listing.reason, listing.enumeration_complete)


def person_listing_proof(src: KnowledgeSource, detail: Mapping[str, Any]) -> PersonListingProof:
    """Whether `src` proves `person_listing`, with the reason and probe for an admin's
    refusal. A native source answers for its kind (`kind_person_listing`), so a failed
    verdict, which leaves the word undeclared, still names its probe; a worker source
    answers from the words its card reads (`_worker_read`), with `no_report` when
    its sync state holds no report and `unreadable` when it holds one this build cannot
    parse, since only a report says which words the spec declares."""
    if not is_worker_source(src):
        return kind_person_listing(src.kind)
    caps, _, unread = _worker_read(detail, spec_digest(src))
    return person_listing_from(False, unread, None) if unread else person_listing_of(caps)


def contract_recorded(
    detail: dict[str, Any], contract: DeclaredContract | None, *, profile_digest: str, done: bool
) -> dict[str, Any]:
    """The sync detail with the contract a commit declared stored for the assigned digest.
    Only a done commit stores it: a None contract, or a commit that is not done, leaves
    the detail as it is."""
    if contract is None or not done:
        return detail
    stored = {"digest": profile_digest, "contract": contract.model_dump(mode="json")}
    return {**detail, CONTRACT_KEY: stored}


def pattern_recorded(
    detail: dict[str, Any], pattern: str | None, *, profile_digest: str, done: bool
) -> dict[str, Any]:
    """The sync detail with the link pattern a done commit declared, '' for none, stored
    for the assigned digest. A None pattern, from a worker that does not send one, or a
    commit that is not done, leaves the detail as it is."""
    if pattern is None or not done:
        return detail
    return {**detail, PATTERN_KEY: {"digest": profile_digest, "pattern": pattern}}


def _pattern_of(detail: Mapping[str, Any], digest: str) -> str:
    """The link pattern stored for `digest`; '' for none and another digest's."""
    held = detail.get(PATTERN_KEY)
    if not digest or not isinstance(held, Mapping) or held.get("digest") != digest:
        return ""
    pattern = held.get("pattern")
    return pattern if isinstance(pattern, str) else ""


def check_of(raw: object) -> Mapping[str, str] | None:
    """The link pattern's check a stored report holds, {outcome, reason, fixture}; None
    for none and an unreadable one."""
    check = raw.get(CHECK_KEY) if isinstance(raw, Mapping) else None
    if not isinstance(check, Mapping) or check.get("outcome") not in ("passed", "failed"):
        return None
    return {key: str(check.get(key) or "") for key in ("outcome", "reason", "fixture")}


def declared_pattern(src: KnowledgeSource, detail: Mapping[str, Any]) -> str:
    """The link pattern the spec the source runs declares; '' for none."""
    return _pattern_of(detail, spec_digest(src))


def link_pattern_for(src: KnowledgeSource, detail: Mapping[str, Any]) -> str | None:
    """The link pattern of the spec the source runs, once the stored report of that spec
    holds a passed check of it; None otherwise, fail closed: no pattern, no report, one
    this build cannot read (`parse_report`), a report of another digest, a check that
    failed, none and an unreadable one. The contract view shows the pattern proven by
    the same rule."""
    digest = spec_digest(src)
    pattern = _pattern_of(detail, digest)
    raw = detail.get(REPORT_KEY)
    report = parse_report(raw) if pattern else None
    if report is None or report.spec_digest != digest:
        return None
    check = check_of(raw)
    return pattern if check is not None and check["outcome"] == "passed" else None


def pending_revision(detail: Mapping[str, Any]) -> tuple[str, datetime] | None:
    """The revision of the spec a namespace admin asked to qualify and when; None for
    none and an unreadable one."""
    held = detail.get(REVISION_KEY)
    if not isinstance(held, Mapping):
        return None
    digest, at = held.get("digest"), parsed_time(held.get("requested_at"))
    if not isinstance(digest, str) or not digest or at is None:
        return None
    return digest, at


def revision_request(digest: str, requested_at: str) -> dict[str, Any]:
    """The change to the sync state of a namespace admin's request, stamped
    `requested_at`, to qualify the revision `digest` of the spec, in place of any
    revision asked for before."""
    return {REVISION_KEY: {"digest": digest, "requested_at": requested_at}}


def revision_record(detail: Mapping[str, Any], digest: str) -> Mapping[str, Any] | None:
    """The record of the last turn bound to the revision `digest` that reported; None for
    none and another digest's."""
    held = detail.get(REVISION_RECORD_KEY)
    if not isinstance(held, Mapping) or held.get("digest") != digest:
        return None
    return held


def revision_due(
    detail: Mapping[str, Any],
    profile_digest: str,
    *,
    now: datetime,
    held: Collection[str],
    features: Collection[str],
) -> str:
    """The digest of the revision a turn of the source on `profile_digest` claimed at
    `now` should qualify in place of its spec; '' for none. Due for a claim whose worker
    holds the revision (`held`) and qualifies revisions (`features`), while the revision
    a namespace admin asked for by `now` is not the assigned spec and no turn claimed
    since that request reported on it, unless the last turn bound to it was claimed
    within RETRY_AFTER_S (`revision_claimed`), as one whose last commit never landed or
    carried no report. A request for the assigned spec made with it or since, by `now`,
    goes first (`requested`); one made before it waits, so a request no turn answers, as
    for a spec that sends no report, holds back no revision asked for later."""
    pending = pending_revision(detail)
    if pending is None or QUALIFY_REVISION not in features:
        return ""
    digest, asked = pending
    if digest == profile_digest or digest not in held or asked > now:
        return ""
    assigned = requested(detail, profile_digest)
    if assigned is not None and asked <= assigned <= now:
        return ""
    tried = parsed_time(detail[REVISION_KEY].get("claimed_at"))
    if tried is None or tried < asked:
        return digest
    record = revision_record(detail, digest)
    reported = parsed_time(record.get("claimed_at")) if record is not None else None
    if reported is not None and reported >= asked:
        return ""
    return digest if now - tried >= timedelta(seconds=RETRY_AFTER_S) else ""


def revision_claimed(
    detail: dict[str, Any], digest: str, *, claimed_at: datetime
) -> dict[str, Any]:
    """The sync detail once a turn claimed at `claimed_at` was bound to the revision
    `digest`: the claim is the revision's try, so a turn whose last commit never lands,
    as one whose claim was lost, waits RETRY_AFTER_S as one that carried no report does,
    and the source's turns go on under the assigned spec meanwhile. A request for another
    revision, made since the claim read the state, is left as it is."""
    pending = pending_revision(detail)
    if pending is None or pending[0] != digest:
        return detail
    return {**detail, REVISION_KEY: {**detail[REVISION_KEY], "claimed_at": claimed_at.isoformat()}}


def revision_recorded(
    detail: dict[str, Any],
    report: KnowledgeSourceWorkerQualification | None,
    *,
    digest: str,
    contract: DeclaredContract | None,
    pattern: str | None,
    check: KnowledgeSourceWorkerLinkPatternCheck | None,
    now: datetime,
    claimed_at: datetime,
    probe: WordResult | None = None,
) -> tuple[dict[str, Any], Status | Literal[""]]:
    """The sync detail once the last commit of a turn claimed at `claimed_at` and bound to
    the revision `digest` carried `report`, and the commit answer's status ('' with no
    report). A report of `digest` is recorded with the leak `probe`'s outcome and the
    link pattern's `check` inside, beside the `contract` and the `pattern` the revision
    declares; the assigned spec's report, its `requalify` and its tries are left as they
    are. A report of another digest is not recorded. The claim already counted as the
    revision's try (`revision_claimed`)."""
    if report is None:
        return detail, ""
    if report.spec_digest != digest:
        return detail, "other_digest"
    record = {
        "digest": digest,
        "report": report_json(report, now=now, probe=probe, check=check),
        "contract": contract.model_dump(mode="json") if contract is not None else None,
        "link_pattern": pattern or "",
        "claimed_at": claimed_at.isoformat(),
    }
    return {**detail, REVISION_RECORD_KEY: record}, "stored_revision"


def _live_report(record: Mapping[str, Any] | None, digest: str) -> Mapping[str, Any] | None:
    """The live report of `digest` a revision record holds; None for none."""
    report = record.get("report") if record is not None else None
    parsed = parse_report(report)
    if parsed is None or parsed.spec_digest != digest or parsed.stage != "live":
        return None
    return report if isinstance(report, Mapping) else None


def revision_refusal(detail: Mapping[str, Any], digest: str) -> ChoiceRefused | None:
    """Why an approval of the revision `digest` of the source's spec is refused before
    the rungs its record proves are checked: `revision_unqualified` while no live report
    of the revision is recorded; `link_pattern_failed`, naming the rule and the fixture,
    while the revision declares a link pattern whose check did not pass or did not run.
    None when neither holds."""
    record = revision_record(detail, digest)
    report = _live_report(record, digest)
    if record is None or report is None:
        return ChoiceRefused(
            "revision_unqualified",
            f"profile {digest[:12]} has no live qualification report; mount it beside the "
            "assigned profile on a worker that holds both, upgrade that worker if its build "
            "does not qualify revisions, run Qualify with this digest, and approve it once "
            "it passes",
        )
    if not record.get("link_pattern"):
        return None
    check = check_of(report)
    if check is None:
        return ChoiceRefused(
            "link_pattern_failed",
            "the spec's link_pattern was never checked: declare a conformance block with "
            "fixtures and qualify the revision again",
            rule="not_checked",
            fixture="",
        )
    if check["outcome"] == "passed":
        return None
    reason, fixture = check["reason"] or "not_checked", check["fixture"] or "none"
    return ChoiceRefused(
        "link_pattern_failed",
        f"the spec's link_pattern failed its fixture check ({reason}, fixture {fixture}); "
        "fix the pattern or the fixtures and qualify the revision again",
        rule=reason,
        fixture=check["fixture"],
    )


def approved(detail: Mapping[str, Any], digest: str) -> dict[str, Any]:
    """The sync detail an approval of the revision `digest` writes: the revision's report,
    declared contract and link pattern as the assigned spec's, and the turn that reported
    it as the digest's last try, so the next run is a day after it; the revision's
    record, its request and the replaced spec's `requalify` dropped, every other key
    kept, a request for another revision among them, which still waits for its own turn.
    The caller has found the record of `digest` (`revision_record`, which
    `revision_refusal` reads)."""
    record = revision_record(detail, digest)
    assert record is not None, "an approval needs the revision's record"
    dropped = {REVISION_RECORD_KEY, REQUALIFY_KEY}
    if (pending := pending_revision(detail)) is not None and pending[0] == digest:
        dropped.add(REVISION_KEY)
    after = {key: value for key, value in detail.items() if key not in dropped}
    report = record.get("report")
    after[REPORT_KEY] = report
    tried: dict[str, Any] = {"digest": digest}
    if isinstance(report, Mapping) and isinstance(report.get("stored_at"), str):
        tried["at"] = report["stored_at"]
    if isinstance(record.get("claimed_at"), str):
        tried["claimed_at"] = record["claimed_at"]
    after[TRIED_KEY] = tried
    after[PATTERN_KEY] = {"digest": digest, "pattern": record.get("link_pattern") or ""}
    contract = record.get("contract")
    if contract is None:
        after.pop(CONTRACT_KEY, None)
    else:
        after[CONTRACT_KEY] = {"digest": digest, "contract": contract}
    return after


def declared_of(detail: Mapping[str, Any], digest: str) -> DeclaredContract | None:
    """The stored contract declared for `digest`; None for none and another digest's. A
    key this build does not know is ignored, so a contract a later build stored keeps its
    data sets, bounds and terms here; one it still cannot read declares one data set and
    terms that forbid copies, so it never raises a rung."""
    stored = detail.get(CONTRACT_KEY)
    if not digest or not isinstance(stored, Mapping) or stored.get("digest") != digest:
        return None
    try:
        return DeclaredContract.model_validate(stored.get("contract"), extra="ignore")
    except pydantic.ValidationError:
        return DeclaredContract.model_validate({"terms": {"storage": "forbidden"}})


# The terms of a worker source whose declared contract states none, and of one before a
# done commit stored its contract: copies allowed, outside senders' bodies not stated.
UNSTATED_TERMS: Final = Terms("allowed")


def _terms_of(declared: DeclaredContract) -> Terms:
    return declared.terms.terms() if declared.terms is not None else UNSTATED_TERMS


def declared_terms(src: KnowledgeSource, detail: Mapping[str, Any]) -> Terms | None:
    """The terms of the contract a done commit stored for the source's assigned digest
    (`declared_of`), `UNSTATED_TERMS` for one that states none; None before the worker's
    first done commit and under another digest."""
    declared = declared_of(detail, spec_digest(src))
    return None if declared is None else _terms_of(declared)


def terms_in_force(declared: Terms | None, admin: Terms | None) -> Terms:
    """A worker source's terms in force: `declared` (`declared_terms`), or before they are
    stored `UNSTATED_TERMS`, tightened by `admin`, its card's terms or those a preview
    sends."""
    return tighter_terms(declared if declared is not None else UNSTATED_TERMS, admin)


def worker_terms(src: KnowledgeSource, detail: Mapping[str, Any], admin: Terms | None) -> Terms:
    """The terms in force of the worker source `src`, whose sync state is `detail`, under
    its card's terms `admin` (`terms_in_force`)."""
    return terms_in_force(declared_terms(src, detail), admin)


def contract_for(
    src: KnowledgeSource, detail: Mapping[str, Any], caps: Capabilities, *, bounds: LagBounds
) -> Contract:
    """The source's contract over `bounds`, the deployment's lag bounds for it, with `caps`,
    its words as `qualified` read them. A native kind's holds one data set with the words
    its release declares and the terms in force for it (`kinds.ceiling_of`: its kind's,
    unless an attestation lifts them); a worker source's, the contract stored for
    its assigned digest as `declared_of` reads it, each declared bound only tightening
    `bounds` and a data set declaring no word claiming every word the report claims; a
    worker source with no contract stored for that digest, one data set, `bounds` and
    terms that allow copies. The words are proven only by the report, read fail closed."""
    claimed = frozenset(word for word, state in caps.words.items() if state.declared)
    if not is_worker_source(src):
        return Contract(
            version=2,
            engine="native",
            data_sets=(DataSet(DEFAULT_DATA_SET, claimed),),
            capabilities=caps,
            lag_bounds=bounds,
            terms=kinds.ceiling_of(src),
            credential_mode="connected" if src.credential_mode == "connected" else "service",
            rate_budget=None,
        )
    declared = declared_of(detail, caps.spec_digest)
    if declared is None:
        return Contract(
            version=2,
            engine="worker",
            data_sets=(DataSet(DEFAULT_DATA_SET, claimed),),
            capabilities=caps,
            lag_bounds=bounds,
            terms=UNSTATED_TERMS,
            credential_mode="service",
            rate_budget=None,
        )
    data_sets = tuple(
        DataSet(d.name, frozenset(w for w in WORDS if w in d.words) if d.words else claimed)
        for d in declared.data_sets
    )
    return Contract(
        version=2,
        engine="worker",
        data_sets=data_sets or (DataSet(DEFAULT_DATA_SET, claimed),),
        capabilities=caps,
        lag_bounds=tighter_bounds(bounds, declared.lag_bounds.sent()),
        terms=_terms_of(declared),
        credential_mode=declared.credential_mode,
        rate_budget=None,
    )
