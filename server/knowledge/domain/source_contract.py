"""What a source can prove, what its terms allow and how stale each of its four clocks may
get (docs/architecture/source-contract.md). Pure: no I/O and no settings; callers pass the
bounds they read.

A capability word is proven only by a qualification report run against the source's
current spec digest, or for a native kind by its release (`native_proof`). No report, an
unreadable one or one for another digest proves nothing, so no word a reader merely
declares lifts its mode.

A spec may declare a link pattern: a link template with exactly one `{id}` that maps an
upstream link to the id of the document it names (`check_link_pattern`, `link_id`). The
worker holds the same rules, and both copies are held to
`source_worker/tests/fixtures/link_pattern_cases.json`.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import Final, Literal, get_args

Word = Literal[
    "listing",
    "search",
    "revisions",
    "removal_evidence",
    "subscriptions",
    "list_changes",
    "complete_enumeration",
    "document_permissions",
    "identities",
    "service_auth",
    "live_ops",
    "relations",
    "facets",
    "person_listing",
]
WORDS: tuple[Word, ...] = get_args(Word)
# The words a worker's capability read answers, in the order of `WorkerCapabilitiesOutput`'s
# fields: reordering `Word` changes it, and a unit test pins it.
WORKER_WORDS: tuple[Word, ...] = WORDS[:8]
# The word proven per person against a stated ground truth; its proof says whether
# enumeration is complete.
PERSON_LISTING: Final[Word] = "person_listing"
# A source's `access` whose copies every reader of the namespace reads, so a copy rung
# needs no word saying who may read each one (`sources.NAMESPACE_ACCESS`).
NAMESPACE_COPIES: Final = "namespace"
# The word that proves who may read a copy, by each other `access`: an item's own access
# list for a mirrored source, each person's own listing for an observed one. A copy rung
# over an `access` named in neither is never provable.
ACCESS_WORDS: Final[Mapping[str, Word]] = MappingProxyType(
    {"mirrored": "document_permissions", "observed": PERSON_LISTING}
)
# The probes of a `person_listing` verdict, in the order they run; a failed one is stored
# as the reason `failed:<probe>:<rule>`.
PERSON_LISTING_PROBES: Final = ("soundness", "revocation", "content_invariance")
CredentialMode = Literal["service", "connected", "obo", "none"]
Stage = Literal["offline", "live", "release"]  # release: a native kind proven in CI
Outcome = Literal["proven", "failed", "not_claimed"]
_STAGES: tuple[Stage, ...] = get_args(Stage)
_OUTCOMES: tuple[Outcome, ...] = get_args(Outcome)
REPORT_RESULTS_MAX = 64  # not a setting: fourteen words, a few fixtures each
REPORT_TEXT_MAX = 200  # not a setting: a reason, fixture or API version in a stored report
REASON_MAX = 80  # not a setting: a word's reason in its state, a failed rule's name included
# A spec digest: the SHA-256 of a spec, as 64 lowercase hex characters.
DIGEST_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class WordState:
    declared: bool
    proven: bool
    proven_at: datetime | None  # the proving report's run; None when unproven
    # '' when proven or not declared; else no_report, unreadable, other_digest,
    # not_claimed, failed:<rule>, live_pending (an offline report only) or
    # no_release_proof (a native kind's release does not prove it); partial when proven
    # with a limit
    reason: str = ""
    # A proven `person_listing` alone: whether every person's listing enumerates all that
    # person may open, which decides how an item's absence from a listing is read.
    # Unflagged reads as incomplete, the reading under which absence removes nobody.
    enumeration_complete: bool | None = None


@dataclass(frozen=True, slots=True)
class WordResult:
    word: Word
    outcome: Outcome
    reason: str  # the failed rule for `failed`
    fixture: str
    enumeration_complete: bool | None = None  # as the stored result flags it; None for none


@dataclass(frozen=True, slots=True)
class QualificationReport:
    spec_digest: str
    stage: Stage
    api_version: str
    results: tuple[WordResult, ...]
    ran_at: datetime


def _choice[T: str](value: object, choices: tuple[T, ...]) -> T | None:
    return next((choice for choice in choices if choice == value), None)


def _text(value: object) -> str | None:
    return value if type(value) is str and len(value) <= REPORT_TEXT_MAX else None


def _aware(value: object) -> datetime | None:
    if type(value) is str:
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    return value if isinstance(value, datetime) and value.tzinfo is not None else None


def _result(raw: object) -> WordResult | None:
    if not isinstance(raw, Mapping):
        return None
    word = _choice(raw.get("word"), WORDS)
    outcome = _choice(raw.get("outcome"), _OUTCOMES)
    reason, fixture = _text(raw.get("reason")), _text(raw.get("fixture"))
    flag = raw.get("enumeration_complete")
    if word is None or outcome is None or reason is None or fixture is None:
        return None
    if flag is not None and type(flag) is not bool:
        return None
    return WordResult(word, outcome, reason, fixture, flag)


def parse_report(raw: object) -> QualificationReport | None:
    """The stored report, or None for anything else: a missing or mistyped field, an
    unknown word, stage or outcome, more than REPORT_RESULTS_MAX results, a text longer
    than REPORT_TEXT_MAX, a result's `enumeration_complete` that is neither absent nor a
    bool, a naive or unparseable `ran_at`, or a digest that is not 64 lowercase hex
    characters. A key it does not know is ignored."""
    if not isinstance(raw, Mapping):
        return None
    digest, results = raw.get("spec_digest"), raw.get("results")
    stage = _choice(raw.get("stage"), _STAGES)
    api_version, ran_at = _text(raw.get("api_version")), _aware(raw.get("ran_at"))
    if (
        type(digest) is not str
        or not DIGEST_RE.fullmatch(digest)
        or stage is None
        or api_version is None
        or ran_at is None
        or not isinstance(results, list | tuple)
        or len(results) > REPORT_RESULTS_MAX
    ):
        return None
    parsed = tuple(r for r in map(_result, results) if r is not None)
    if len(parsed) != len(results):
        return None
    return QualificationReport(digest, stage, api_version, parsed, ran_at)


@dataclass(frozen=True, slots=True)
class Capabilities:
    words: Mapping[Word, WordState]  # every word of WORDS, read-only
    spec_digest: str

    def proven(self, word: Word) -> bool:
        state = self.words.get(word)
        return state is not None and state.proven


def _unproven(reason: str) -> WordState:
    """A declared word that is not proven, and why."""
    return WordState(declared=True, proven=False, proven_at=None, reason=reason)


def _word_state(word: Word, report: QualificationReport, partial: frozenset[Word]) -> WordState:
    """A declared word's state under a report for the current digest: any failed result
    fails it, and it is proven only when it has results and every one is `proven`. A
    proven `person_listing` is enumeration complete only when every result says so."""
    results = [r for r in report.results if r.word == word]
    failed = next((r for r in results if r.outcome == "failed"), None)
    if failed is not None:
        return _unproven(f"failed:{failed.reason}"[:REASON_MAX])
    if not results or any(r.outcome != "proven" for r in results):
        return _unproven("not_claimed")
    reason = "partial" if word in partial else ""
    complete = (
        all(r.enumeration_complete is True for r in results) if word == PERSON_LISTING else None
    )
    return WordState(
        declared=True,
        proven=True,
        proven_at=report.ran_at,
        reason=reason,
        enumeration_complete=complete,
    )


def capabilities_from(
    declared: Iterable[Word],
    report: QualificationReport | None,
    spec_digest: str,
    *,
    unreadable: bool = False,
    partial: Iterable[Word] = (),
) -> Capabilities:
    """Every word's state. A word is proven only when it is declared, the report's digest
    equals `spec_digest` (never '') and its results are `proven`. No report proves nothing
    (reason `no_report`, or `unreadable` when the caller could not parse the stored one);
    another digest proves nothing (`other_digest`). A proven word in `partial` keeps reason
    `partial`: it holds with a limit."""
    claimed, limited = frozenset(declared), frozenset(partial)
    states: dict[Word, WordState] = {}
    for word in WORDS:
        if word not in claimed:
            states[word] = WordState(declared=False, proven=False, proven_at=None)
        elif report is None:
            states[word] = _unproven("unreadable" if unreadable else "no_report")
        elif not spec_digest or report.spec_digest != spec_digest:
            states[word] = _unproven("other_digest")
        else:
            states[word] = _word_state(word, report, limited)
    return Capabilities(MappingProxyType(states), spec_digest)


@dataclass(frozen=True, slots=True)
class PersonListingProof:
    """Whether a source or a native kind proved `person_listing`, which observed access
    relies on. A refusal names `probe` when one failed, else `reason`."""

    proven: bool
    probe: str  # the probe a `failed:<probe>:<rule>` reason names; '' otherwise
    # '' when proven; else the word's reason (`no_report`, `other_digest`, `failed:...`,
    # `no_release_proof` and the rest) or `not_declared`
    reason: str
    # Set only when proven, and never None then: a missing flag reads as incomplete, the
    # reading under which an item's absence from a listing removes nobody.
    enumeration_complete: bool | None


def person_listing_from(
    proven: bool, reason: str, enumeration_complete: bool | None
) -> PersonListingProof:
    """The proof of a `person_listing` proven or not with `reason`: when proven, its flag;
    else the reason, and the probe it names when it reads `failed:<probe>:<rule>`. Any
    other failure (`failed:transient_open`, `failed:no_person_fixtures`) names none."""
    if proven:
        return PersonListingProof(True, "", "", enumeration_complete is True)
    head, _, rest = reason.partition(":")
    probe, _, rule = rest.partition(":")
    named = head == "failed" and bool(rule) and probe in PERSON_LISTING_PROBES
    return PersonListingProof(False, probe if named else "", reason, None)


def person_listing_of(caps: Capabilities) -> PersonListingProof:
    """The proof of `person_listing` among `caps`; an undeclared word reads `not_declared`."""
    state = caps.words.get(PERSON_LISTING)
    if state is None or not state.declared:
        return person_listing_from(False, "not_declared", None)
    return person_listing_from(state.proven, state.reason, state.enumeration_complete)


Storage = Literal["allowed", "bounded", "forbidden"]
_STRICTNESS: Mapping[Storage, int] = MappingProxyType({"allowed": 0, "bounded": 1, "forbidden": 2})
OutsideBodies = Literal["allow", "deny"]
OUTSIDE_BODIES: tuple[OutsideBodies, ...] = get_args(OutsideBodies)


@dataclass(frozen=True, slots=True)
class Terms:
    """What the upstream's terms let Loom keep: copies without a bound, copies for
    `bounded_days`, or none; and whether a mail source may store the bodies of messages
    from senders outside the org's verified domains (`outside_bodies`), None when the
    terms do not say, which stores none."""

    storage: Storage
    bounded_days: int = 0  # >= 1 when storage is `bounded`, else 0
    note: str = ""
    outside_bodies: OutsideBodies | None = None


def _looser_storage(spec: Terms, terms: Terms) -> bool:
    spec_rank, rank = _STRICTNESS[spec.storage], _STRICTNESS[terms.storage]
    if rank != spec_rank:
        return rank < spec_rank
    return terms.storage == "bounded" and terms.bounded_days > spec.bounded_days


def looser_terms(spec: Terms, terms: Terms) -> bool:
    """Whether `terms` let Loom keep more than `spec`: a storage that keeps more, both
    bounded and more days, or outside senders' bodies allowed where `spec` does not allow
    them. An unstated `outside_bodies` loosens nothing. The note is not judged."""
    if terms.outside_bodies == "allow" and spec.outside_bodies != "allow":
        return True
    return _looser_storage(spec, terms)


def tighter_outside(
    spec: OutsideBodies | None, admin: OutsideBodies | None
) -> OutsideBodies | None:
    """`deny` when either says it, else `allow` only when the spec says it, else None: an
    admin's None or `allow` never loosens."""
    if "deny" in (spec, admin):
        return "deny"
    return "allow" if spec == "allow" else None


def tighter_terms(spec: Terms, admin: Terms | None) -> Terms:
    """The stricter of the two: an admin may only tighten. Both bounded: the fewer days.
    An admin's storage as strict as the spec's is kept, with the admin's note; outside
    senders' bodies as `tighter_outside` decides."""
    if admin is None:
        return spec
    kept = spec if _looser_storage(spec, admin) else admin
    return replace(kept, outside_bodies=tighter_outside(spec.outside_bodies, admin.outside_bodies))


ClockName = Literal["content", "permissions", "discoverability", "deletion"]


@dataclass(frozen=True, slots=True)
class LagBounds:
    """How far, in seconds, each clock may fall behind before its state changes."""

    content_s: int
    permissions_s: int
    discoverability_s: int
    deletion_s: int


def tighter_bounds(spec: LagBounds, admin: Mapping[ClockName, int]) -> LagBounds:
    """Per clock, the smaller of the spec's bound and a positive admin value; a missing,
    zero or negative admin value leaves the spec's."""

    def tighter(name: ClockName, bound: int) -> int:
        value = admin.get(name, 0)
        return min(bound, value) if value > 0 else bound

    return LagBounds(
        content_s=tighter("content", spec.content_s),
        permissions_s=tighter("permissions", spec.permissions_s),
        discoverability_s=tighter("discoverability", spec.discoverability_s),
        deletion_s=tighter("deletion", spec.deletion_s),
    )


def content_bound_s(interval_s: int, factor: float) -> int:
    """Seconds past which a source's last sync is behind: its sync interval times
    `knowledge_source_age_objective_factor`, rounded up (after rounding away float noise,
    so 900 x 1.1 is 990). A read's coverage, the card's state and its content clock all
    read this bound."""
    return math.ceil(round(interval_s * factor, 6))


def default_bounds(
    *,
    sync_interval_s: int,
    content_factor: float,
    acl_stale_s: int,
    deletion_max_s: int,
    worker_withhold_s: int,
    worker: bool,
) -> LagBounds:
    """Content: the sync interval times `knowledge_source_age_objective_factor`
    (`content_factor`, `content_bound_s`). Permissions and discoverability: the access
    listing's stale bound. Deletion: the deployment maximum, or for a worker source its
    copies' withhold bound."""
    return LagBounds(
        content_s=content_bound_s(sync_interval_s, content_factor),
        permissions_s=acl_stale_s,
        discoverability_s=acl_stale_s,
        deletion_s=worker_withhold_s if worker else deletion_max_s,
    )


def clamp_deletion(bounds: LagBounds, deletion_max_s: int) -> LagBounds:
    """A declared deletion bound above the deployment maximum is clamped to it."""
    return replace(bounds, deletion_s=min(bounds.deletion_s, deletion_max_s))


@dataclass(frozen=True, slots=True)
class DataSet:
    """One addressable collection of a source (a channel, a repository, a table) and the
    words its reader declares for it."""

    name: str
    declared: frozenset[Word]


@dataclass(frozen=True, slots=True)
class Contract:
    version: int  # the contract's format version
    engine: str  # native or worker
    data_sets: tuple[DataSet, ...]
    capabilities: Capabilities
    lag_bounds: LagBounds
    terms: Terms
    credential_mode: CredentialMode
    rate_budget: float | None  # requests per second the spec allows; None: learned


# The words each native kind declares, a partially held word among them (PARTIAL_WORDS).
# `slack` declares what its private channels need; a public channel's items are
# namespace-wide and need no `document_permissions`. `recording` declares what its
# participants audience needs: each copy's list is its meeting's host, its participants
# with an email and the source's groups. Its namespace audience is read by the namespace
# the admin chose and needs no word, and no other word of the kind is declared, so its
# card shows only what CI proves. A kind declares `person_listing` exactly when its
# committed live verdict proves it (`native_proof.NATIVE_PERSON_LISTING`).
NATIVE_WORDS: Mapping[str, frozenset[Word]] = MappingProxyType(
    {
        "slack": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "document_permissions",
                "identities",
                "service_auth",
                "live_ops",
                "revisions",
            }
        ),
        "linear": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "document_permissions",
                "identities",
                "service_auth",
                "live_ops",
                "revisions",
                "subscriptions",
            }
        ),
        "notion": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "service_auth",
                "live_ops",
                "revisions",
                "subscriptions",
            }
        ),
        "gdrive": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "document_permissions",
                "identities",
                "service_auth",
                "live_ops",
                "revisions",
                "subscriptions",
            }
        ),
        "github": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "service_auth",
                "live_ops",
                "revisions",
                "subscriptions",
            }
        ),
        "recording": frozenset({"document_permissions"}),
        "repository": frozenset(
            {
                "listing",
                "list_changes",
                "removal_evidence",
                "complete_enumeration",
                "service_auth",
                "revisions",
            }
        ),
    }
)
# The native words a kind holds only in part: proven, each keeps reason `partial`.
PARTIAL_WORDS: Mapping[str, frozenset[Word]] = MappingProxyType(
    {
        "notion": frozenset({"listing"}),
        "linear": frozenset({"identities"}),
        "github": frozenset({"subscriptions"}),
    }
)
# The p95 time from an upstream change to a searchable copy each kind aims for: a
# reporting target, not the content clock's bound, which `default_bounds` sets.
FRESHNESS_TARGET_S: Mapping[str, int] = MappingProxyType(
    {
        "slack": 1800,
        "linear": 1800,
        "gdrive": 1800,
        "github": 1800,
        "notion": 3600,
        "repository": 86400,
    }
)


LINK_PATTERN_MAX: Final = 512  # not a setting: the spec's bound on a link pattern
_LINK_ID: Final = "{id}"
_LINK_SCHEMES: Final = ("http", "https")
LinkPatternRule = Literal["size", "scheme", "id", "host", "brace", "fragment"]


def _authority_end(rest: str) -> int:
    """Where the authority of `rest`, a link after its `://`, ends: at its first '/',
    '?', '#' or '{', else at its end."""
    ends = [at for at in map(rest.find, "/?#{") if at >= 0]
    return min(ends, default=len(rest))


def _id_in_authority(rest: str) -> bool:
    """Whether the one `{id}` of `rest`, a pattern after its `://`, falls inside the
    authority. It may follow a whole host, with its port, when a path, a query, a
    fragment or nothing comes after it; anywhere else in the authority it is part of a
    name, as in `https://docs.{id}.example/` and `https://docs.example:{id}/`."""
    end = _authority_end(rest)
    if rest.find(_LINK_ID) != end:
        return False
    host, after = rest[:end], rest[end + len(_LINK_ID) :]
    return not host or host.endswith((".", "-", ":")) or after[:1] not in ("", "/", "?", "#")


def check_link_pattern(pattern: str) -> LinkPatternRule | None:
    """The first rule `pattern` breaks, checked in this order, or None: `size` (over
    LINK_PATTERN_MAX characters), `scheme` (no `http://` or `https://`), `id` (not
    exactly one `{id}`, or `{id}` inside the authority), `host` (no host, or a user
    name), `brace` (another `{` or `}`), `fragment` (a `#`). `{id}` may follow the host
    directly (`https://site.example{id}`): the id is then the link's path and query."""
    if len(pattern) > LINK_PATTERN_MAX:
        return "size"
    scheme, separator, rest = pattern.partition("://")
    if not separator or scheme.lower() not in _LINK_SCHEMES:
        return "scheme"
    if pattern.count(_LINK_ID) != 1 or _id_in_authority(rest):
        return "id"
    authority = rest[: _authority_end(rest)]
    if not authority or "@" in authority:
        return "host"
    others = pattern.replace(_LINK_ID, "")
    if "{" in others or "}" in others:
        return "brace"
    if "#" in pattern:
        return "fragment"
    return None


def _origin_and_rest(link: str) -> tuple[str, str] | None:
    """`link` as its origin, `scheme://authority` in lower case, and the rest."""
    scheme, separator, rest = link.partition("://")
    if not separator:
        return None
    end = _authority_end(rest)
    return f"{scheme}://{rest[:end]}".lower(), rest[end:]


def link_id(pattern: str, link: str) -> str | None:
    """The upstream id `link` names under `pattern`, a pattern `check_link_pattern`
    admits, or None: one prefix test and one suffix test, so no link costs any
    backtracking. The link's fragment is dropped. Scheme and host compare in any case,
    the rest exactly, and percent escapes stay as written. The id is the non-empty text
    between what the pattern holds before `{id}` and what it holds after, and may hold
    any character but '#'. In the host form the id is the link's path and query and
    starts with '/', so a longer host never matches; otherwise a pattern without '?'
    drops the link's query, so a link pasted with a tracking query names the stored id."""
    before, _, after = pattern.partition(_LINK_ID)
    want, split = _origin_and_rest(before), _origin_and_rest(link.partition("#")[0])
    if want is None or split is None or want[0] != split[0]:
        return None
    prefix, rest = want[1], split[1]
    if not prefix:
        if not rest.startswith("/"):
            return None
    elif "?" not in pattern:
        rest = rest.partition("?")[0]
    if len(rest) <= len(prefix) + len(after):
        return None
    if not rest.startswith(prefix) or not rest.endswith(after):
        return None
    return rest[len(prefix) : len(rest) - len(after)]
