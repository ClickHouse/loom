"""Wire models of `knowledge.source.*`: the document sources a namespace's admins, or
its writers from their own connected accounts, register for Loom to pull from. No
output carries a credential."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

from server.code.domain.index.remote import OptionalRepoReference, RepoReference
from server.core.content_tag import CONTENT
from server.core.environment_tier import REASON_CHARS, Tier, TierCheckView
from server.core.input_bounds import ClosedModel
from server.core.keyed_hash import contains_contact
from server.core.principals import READS_AS_MAX_LABELS
from server.core.read_envelope import Applied, AudienceEcho, AudienceInput, SourceState
from server.identity.api.models_grants import GrantRenewalPreview
from server.knowledge.api.models_archive_import import KnowledgeSourceArchiveImport
from server.knowledge.api.models_audience_admission import (
    KnowledgeSourceAudienceAdmission,
    KnowledgeSourceAudienceEnrolment,
    KnowledgeSourceAudienceEnrolmentStored,
)
from server.knowledge.api.models_catalog import (
    ArchivedOnField,
    AuthorityField,
    CardDescriptionField,
    CardTagsField,
    ContractView,
    ExamplesField,
    ItemDescriptionsField,
    ItemTagsField,
    KnowledgeSourceRate,
    PreferredSourcesField,
    SourceCardSummary,
)
from server.knowledge.api.models_contract import (
    DeletionLagActionField,
    LagBoundsField,
    ModesField,
    TermsField,
)
from server.knowledge.api.models_exposure import (
    KnowledgeSourceExposure,
    KnowledgeSourcePathOffer,
)
from server.knowledge.api.models_facets import FacetFieldDeclared
from server.knowledge.api.models_inspect import CascadeCounts
from server.knowledge.api.models_knowledge import DocumentChecksHeld
from server.knowledge.api.models_legal_holds import HOLD_FIELDS, omit_none
from server.knowledge.api.models_presenters import KnowledgeSourcePresentable
from server.knowledge.api.models_source_progress import (
    LAST_GOOD_DESCRIPTION,
    PROGRESS_DESCRIPTION,
    KnowledgeSourcePass,
    KnowledgeSourceProgress,
)
from server.knowledge.api.models_source_unread import UNREAD_DESCRIPTION, KnowledgeSourceUnread
from server.knowledge.api.models_worker_setup import WorkerSpecSummary
from server.knowledge.domain.assigned_source import (
    DEFAULT_MAX_DOCUMENTS,
    MAX_ASSIGNED_DOCUMENTS,
    MAX_ASSIGNED_ITEMS,
    MAX_ITEM_ID_BYTES,
)
from server.knowledge.domain.audience_admission import MAX_BOTS
from server.knowledge.domain.facets import FIELD_PATTERN as FACET_FIELD_PATTERN
from server.knowledge.domain.facets import VALUE_CHARS_MAX as FACET_VALUE_CHARS_MAX
from server.knowledge.domain.kinds.base import (
    LISTING_CADENCE,
    LISTING_CADENCE_MAX_S,
    LISTING_CADENCE_MIN_S,
)
from server.knowledge.domain.kinds.gdrive import REFERENCE_MAX_CHARS
from server.knowledge.domain.kinds.github import BOARD_RULE_CHARS, BOARD_RULES_MAX
from server.knowledge.domain.kinds.mail import AutomatedSenders
from server.knowledge.domain.kinds.notion import (
    UNSHARE_BOUND,
    UNSHARE_BOUND_MAX_S,
    UNSHARE_BOUND_MIN_S,
)
from server.knowledge.domain.link_checks import REPORT_GROUPS
from server.knowledge.domain.mail_guard import (
    ADDRESS_MAX,
    ATTESTATION_TEXT_MAX,
    SENDER_EXCLUSIONS_MAX,
    AttachmentNames,
    ExternalSenders,
)
from server.knowledge.domain.mcp_worker_source import WorkerMode
from server.knowledge.domain.rate_budget import CLASSES_MAX, METHOD_CLASS_RE, RPS_MAX, RPS_MIN
from server.knowledge.domain.removal_request import MAX_REQUESTER
from server.knowledge.domain.removals import Reason
from server.knowledge.domain.revalidation import LastPass
from server.knowledge.domain.screen import ALLOW_PATTERN_CHARS_MAX, ALLOW_PATTERNS_MAX
from server.knowledge.domain.slack import (
    BOT_THREAD_KEEPS_MAX,
    BOT_THREAD_PREFIX_RE,
    EXCLUDE_AUTHOR_RE,
    EXCLUDE_AUTHORS_MAX,
    bot_thread_prefix,
)
from server.knowledge.domain.source_containers import (
    CONTAINER_ID_MAX,
    CONTAINER_NAME_MAX,
    CONTAINERS_SHOWN_MAX,
    ERROR_MAX,
    FAILING_IDS_SHOWN,
    ContainerHealth,
)
from server.knowledge.domain.source_controls import MAX_RETENTION_DAYS
from server.knowledge.domain.source_crawl import MAX_PEOPLE
from server.knowledge.domain.source_exclusions import MAX_ADDRESSES
from server.knowledge.domain.source_probe_state import ProbeStatus
from server.knowledge.domain.source_profile import RuleChanges, SourceProfile
from server.knowledge.domain.source_rules import MAX_RULE_CHANGES, NOTE_CHARS
from server.knowledge.domain.source_worker_schedule import FAILED_REASONS
from server.knowledge.domain.sources import (
    DUPLICATE_REASON_CHARS,
    IDENTITY_KIND_PATTERN,
    LINEAR_DATA_SETS,
    LINEAR_DEFAULT_INCLUDE,
    MAX_BACKFILL_DAYS,
    MAX_CONFIRM_CHANNELS,
    MAX_DEPTH,
    MAX_FOLLOW_GLOBS,
    MAX_GLOB_CHARS,
    MAX_IGNORE_CHARS,
    MAX_IGNORE_ENTRIES,
    MAX_ITEMS,
    MAX_NOTION_EXCLUSIONS,
    MAX_PAGE_STORE_IDS,
    MAX_PROJECTS,
    MAX_SLACK_CHANNELS,
    MAX_TEAMS,
    MAX_WALK_FOLDERS,
    PRIVATE_CHANNEL_ID_RE,
    READS_AS_MAX_PRINCIPALS,
)
from server.knowledge.domain.unfurl import KEY_PATTERN_CHARS, KEY_PATTERNS_MAX, UNFURL_HOSTS_MAX
from server.operations.arguments import PerItemInput
from server.operations.base import CREDENTIAL, LEDGER_HIDDEN, MCP_HIDDEN
from server.operations.reply_shape import ReplyResume
from server.settings.catalog import UNRESOLVED_SAMPLES_CEILING

# A pasted link is short; anything longer is no link to a folder or a page.
MAX_LINK_CHARS = 2048  # not a setting: the wire's bound on one link
_Link = Annotated[str, Field(max_length=MAX_LINK_CHARS)]


# ---------------------------------------------------------------------------------------
# Source retention (`knowledge.source.set_retention`; docs/architecture/source-governance.md)
# ---------------------------------------------------------------------------------------


class RetentionByType(BaseModel):
    """Documents by item type."""

    meeting_transcript: int = 0
    slack_thread: int = 0
    slack_channel_day: int = 0
    other_document: int = 0


class StoreCheck(BaseModel):
    """A recording source's Zoom check: Loom asked Zoom about each transcript it holds, the
    evidence follow-the-store is turned on against. Its counts and times are null, and its
    error '', in a `knowledge.source.set_retention`, `knowledge.source.list` or
    `knowledge.source.inspect` answer to a caller whose labels may hide a document of the
    namespace: they count every transcript, or move with how many there are."""

    state: Literal["none", "running", "done", "failed", "stale"] = Field(
        ...,
        description="none: never checked; running; done; failed (error says why); stale: done "
        "more than 7 days ago, so it no longer turns follow_store on.",
    )
    check_id: str = Field(
        "",
        description="The check's id, as the next.check_id of the store_check change confirmed "
        "against it names it; '' when no check ran.",
    )
    checked: int | None = Field(
        0, description="Transcripts the check has asked Zoom about; null when withheld."
    )
    total: int | None = Field(
        0, description="Transcripts Loom held when the check started; null when withheld."
    )
    missing_at_store: int | None = Field(
        0,
        description="Transcripts Zoom answered it no longer has, while it still shows the "
        "meeting; null when withheld.",
    )
    started_at: AwareDatetime | None = Field(
        None, description="When the check started, UTC; null when withheld."
    )
    finished_at: AwareDatetime | None = Field(
        None, description="When it finished, UTC; null when withheld."
    )
    usable_until: AwareDatetime | None = Field(
        None, description="Until when a done check turns follow_store on, UTC; null when withheld."
    )
    error: str = Field(
        "", description="Why a failed check stopped; '' otherwise, and when withheld."
    )


class WouldDelete(BaseModel):
    """What a retention change deletes for good when it applies, counted as of `as_of`.
    Each count is null, and `counts_withheld` true, for a caller whose labels may hide a
    document of the namespace: the change deletes every document it reaches, those the
    caller is not served included."""

    documents: int | None = Field(
        ...,
        description="Documents the change deletes for good when it applies; held documents "
        "are counted in documents_on_hold instead. Null when counts_withheld.",
    )
    by_type: RetentionByType | None = Field(
        ..., description="documents by item type; null when counts_withheld."
    )
    decisions_deleted: int | None = Field(
        ...,
        description="Mined decisions deleted with them, those no person kept; null when "
        "counts_withheld.",
    )
    restorable: Literal[False] = Field(
        False, description="Always false: these deletions cannot be restored."
    )
    decisions_kept: int | None = Field(
        ...,
        description="Mined decisions a person kept (pinned, confirmed, edited or with an "
        "outcome), which stay and read 'source gone'; null when counts_withheld.",
    )
    decisions_exact: bool | None = Field(
        True,
        description="False when the change deletes more than 5,000 documents: "
        "decisions_deleted and decisions_kept then count the decisions of the first 5,000 "
        "only and are lower bounds. Null when counts_withheld.",
    )
    documents_on_hold: int | None = Field(
        None,
        description="Counted documents under a legal hold, deleted when the hold is "
        "released; namespace admins only.",
    )
    unknown_time: int | None = Field(
        ...,
        description="Documents in scope with no item time, which retention never deletes; "
        "null when counts_withheld.",
    )
    shortened: int | None = Field(
        0,
        description="Chat threads kept with their newer messages that lose those past "
        "retention when the change applies, every earlier version included; held threads "
        "are counted in shortened_on_hold instead. Null when counts_withheld.",
    )
    shortened_on_hold: int | None = Field(
        None,
        description="Chat threads under a legal hold that lose their messages past "
        "retention when the hold is released; namespace admins only.",
    )
    counts_withheld: bool = Field(
        False,
        description="True when the caller's labels may hide a document of the namespace: "
        "every count is null, the hash binds the change alone, and the change takes the "
        "dry run's confirm.",
    )
    as_of: AwareDatetime = Field(..., description="The moment the counts describe, UTC.")
    expires_at: AwareDatetime = Field(
        ..., description="When the preview's hash stops confirming the change, UTC."
    )
    preview_sha256: str = Field(
        "", description="The hash a confirming call sends; only a dry run answers one."
    )
    store_check: StoreCheck | None = Field(
        None,
        description="Turning follow_store on: the Zoom check these documents come from; null "
        "otherwise.",
    )


class PendingChange(BaseModel):
    """A confirmed change that deletes a source's documents when its hour has passed.
    In an answer of `knowledge.source.set_retention`, `knowledge.source.set_rules`,
    `knowledge.source.list` or `knowledge.source.inspect` to a caller whose labels may hide
    a document of the namespace, its count and types are null: it deletes every document
    it reaches."""

    id: str = Field(..., description="The change's id, as `cancel_pending` names it.")
    cause: str = Field(
        ...,
        description="retention, store_check, or rule:<rule id> (rule alone for a non-admin).",
    )
    deletes_at: AwareDatetime = Field(
        ..., description="When the change applies and its documents are deleted, UTC."
    )
    documents: int | None = Field(
        ...,
        description="Documents it deletes then, never counting a held one; null when withheld.",
    )
    by_type: RetentionByType | None = Field(
        ..., description="documents by item type; null when withheld."
    )
    previous: dict[str, Any] | None = Field(
        None, description="The values a cancel keeps; namespace admins only."
    )
    next: dict[str, Any] | None = Field(
        None, description="The values the change sets when it applies; namespace admins only."
    )
    confirmed_by: str | None = Field(None, description="Who confirmed it; namespace admins only.")


class EffectiveRetention(BaseModel):
    """The retention that deletes a source's documents first."""

    days: int = Field(..., description="Days the documents are kept.")
    owner: Literal["source", "namespace", "org"] = Field(
        ..., description="Whose setting it is: the source's, the namespace's or the org's."
    )
    clock: Literal["item_time", "ingest_time"] = Field(
        ...,
        description="What the days count from: an item's own time (source retention) or "
        "when Loom stored it (namespace and org retention).",
    )


class SourceRetentionInput(BaseModel):
    """The retention a source starts with (`knowledge.source.add`)."""

    retention_days: int | None = Field(
        None,
        ge=0,
        le=MAX_RETENTION_DAYS,
        description="Days after an item's own time its copy is deleted for good; 0 or unset: "
        "no source retention.",
    )
    retention_scope: Literal["discussions", "all"] | None = Field(
        None,
        description="discussions (transcripts and Slack items) or all documents; unset: the "
        "kind's default (discussions on gdrive, else all; notion, linear and github need all).",
    )
    follow_store: bool | None = Field(
        None,
        description="Recording sources: delete copies of transcripts Zoom deleted, on from the "
        "first sync pass (a new source stores nothing to check); unset: off.",
    )


class KnowledgeSourceSetRetentionInput(BaseModel):
    """Set, preview or cancel one source's retention: a partial update. A change that
    deletes stored documents, or older messages of a chat thread it keeps, needs `confirm`
    equal to the source's name and the `preview_sha256` of an unexpired dry run, and waits
    one hour as a pending change that `cancel_pending` cancels. Turning `follow_store` on
    takes two steps: `start_store_check` first, then, once the check is done, a dry run and
    a confirm of the transcripts it found Zoom deleted. A caller whose labels may hide a
    document of the namespace is answered no count (`counts_withheld`), and a change that
    may delete, as its values alone tell (a retention where none was, a shorter one or one
    over more item types, or follow_store on), takes the confirm and always waits its hour.
    Namespace admin; not served on MCP."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    retention_days: int | None = Field(
        None,
        ge=0,
        le=MAX_RETENTION_DAYS,
        description="Days after an item's own time its copy is deleted for good; 0 clears "
        "source retention; unset leaves it.",
    )
    retention_scope: Literal["discussions", "all"] | None = Field(
        None, description="discussions or all; unset leaves it."
    )
    cancel_pending: str = Field(
        "",
        max_length=32,
        description="The id of the source's pending retention change to cancel; nothing else "
        "may be sent with it; default none.",
    )
    dry_run: bool = Field(
        False, description="Answer would_delete and a preview_sha256, and write nothing."
    )
    confirm: str = Field(
        "",
        max_length=64,
        description="The source's name; needed when the change deletes at least one document "
        "or older messages of a chat thread, and for every change that may delete when the "
        "caller's labels may hide a document of the namespace.",
    )
    preview_sha256: str = Field(
        "", max_length=64, description="The hash of an unexpired dry run of the same values."
    )
    follow_store: bool | None = Field(
        None,
        description="Recording sources: delete copies of transcripts Zoom deleted; turning it "
        "on needs a finished store check; unset leaves it.",
    )
    start_store_check: bool = Field(
        False,
        description="Recording sources: start a store check, or answer the one running; "
        "writes nothing else; default false.",
    )
    backfill_days: int | None = Field(
        None,
        ge=0,
        le=MAX_RETENTION_DAYS,
        description="Worker, mapped, table, push and feed sources: how many days before the "
        "source was added its items are also read on the first run, 0-36,500; 0 reads only "
        "items from after it was added, as a slack source's 0 does; unset keeps the stored "
        "window. It deletes nothing already stored.",
    )
    backfill_all: bool = Field(
        False,
        description="Worker, mapped, table, push and feed sources: true reads every item on "
        "the first run, clearing a stored backfill_days; the default for a source never "
        "given a window.",
    )

    @model_validator(mode="after")
    def _one_window(self) -> KnowledgeSourceSetRetentionInput:
        if self.backfill_days is not None and self.backfill_all:
            raise ValueError("Send backfill_days or backfill_all, not both.")
        return self


class RetentionValues(BaseModel):
    retention_days: int
    retention_scope: str
    follow_store: bool = False
    backfill_days: int | None = None


_FOLLOW_STORE = (
    "Recording sources: whether Loom deletes its copies of transcripts Zoom deleted; false "
    "for every other kind, whose documents deleted at the store are always removed."
)
_STORE_CHECK = (
    "Recording sources, namespace admins only: the Zoom check follow_store is turned on "
    "against, its counts and times null where counts_withheld is true; absent for everyone "
    "else and for another kind."
)
_COUNTS_WITHHELD = (
    "True when your labels may hide a document of the namespace, or could not be read, so "
    "the counts the source's sync turns, decision mining, retirements, retention, store "
    "check, exclusion rules and turn maps make over every document are not answered. The "
    "entry's retention_pending and retention_unknown_time read 0, excluded_items and an "
    "inspect's time_precision_counts {}, the store check's error '', and each pending change's "
    "documents and by_type, each rule's removed, excluded and unchecked, the store check's "
    "counts and times and sync.store_deleted_held are null. Of a source with a shared "
    "connection, the sync block keeps only its times, status, holds and health, progress "
    "has no figure, each last good pass counts 0, the extractors', re-derivation's, teams' "
    "and channels' counts read 0, null or empty, and the mining view answers 0 and false. "
    "Of a source assigned to a worker subject whose copies live in the namespace, its sync "
    "block's turn counts and held files read 0 or empty, its expiry and last full listing "
    "times empty, its access counts and unread counts are left out, its progress names no "
    "figure, and the mining view answers 0 and false. Of any source whose copies live in "
    "the namespace, a worker's registration included, inspect answers no retirements. "
    "Absent otherwise."
)
_SECRET_POLICY = (
    "What the source's document writes do with a credential-shaped value: redact, hold or "
    "refuse; '' for the deployment default (`knowledge_secret_policy_default`)."
)
_SECRET_ALLOW_PATTERNS = (
    "How many allow patterns the source keeps: identifiers that look like credentials and "
    "are kept as written. The patterns themselves are not answered."
)
_DISCLOSURE = (
    "Whether a row drawn from the source's items may be published to readers an item's "
    "list leaves out: declassify_role (by a person who holds the declassify role on the "
    "collection and is on every item's list) or off. A mirrored source also answers off "
    "when its controls could not be read or store a disclosure value this build does not "
    "write (`degraded` names disclosure_unread)."
)
# A source read's counts of an assigned source's access lists, answered only to a namespace
# admin and dropped when None, and what each says.
ACCESS_COUNT_FIELDS = ("access_missing", "access_stale", "withheld_n1")
_ACCESS_MISSING = (
    "Documents the source's last turn could not store for want of a usable access list "
    "(mirrored sources); namespace admins only, and none of a source assigned with "
    "namespace access where your labels may hide a document of the namespace, or could not "
    "be read."
)
_ACCESS_STALE = (
    "Copies whose access list is past the source's bound now, so no reader is shown them "
    "(mirrored sources; 0 for a namespace source); namespace admins only, left out when "
    "the count could not be read and for a source assigned with namespace access where "
    "your labels may hide a document of the namespace, or could not be read."
)
_WITHHELD_N1 = (
    "Documents the worker kept back in its last turn because the server stored no access "
    "lists or took no files; namespace admins only, and none of a source assigned with "
    "namespace access where your labels may hide a document of the namespace, or could not "
    "be read."
)
# The fields a source read answers only to a namespace admin, dropped when None.
_ADMIN_FIELDS = (
    *HOLD_FIELDS,
    "mailboxes",
    *ACCESS_COUNT_FIELDS,
    "store_check",
    "retirements",
    "rate",
    "rate_budget",
)
# Dropped from a source read when None: the admin fields, and the tier of a source that
# inherits it on a deployment that checks none, so such a read carries no tier key.
_OMITTED = (*_ADMIN_FIELDS, "tier", "tier_check", "counts_withheld")
# Left out of a list entry when None: those, and the unresolved-reference report a list
# adds only with `unresolved`.
_ENTRY_OMITTED = (*_OMITTED, "unresolved")
_TIER = (
    "The source's environment tier as stored (production, staging or development); absent "
    "when it takes the deployment's."
)
_TIER_CHECK = (
    "The source's tier against this deployment's: unchecked (the deployment sets no "
    "tier), inherited, match, override (a namespace admin recorded an override for this "
    "pair of tiers, its reason shown to namespace admins only) or mismatch (the source "
    "does not sync: `sync.status` blocked with reason tier_mismatch). Absent for a source "
    "with no tier on a deployment with none."
)
_TIER_CHECK_WRITTEN = (
    "The source's tier against this deployment's after the call: unchecked, inherited, "
    "match, override or mismatch (the source does not sync until resolved); null when the "
    "call set no tier."
)
_TIER_OVERRIDE_REASON = (
    "Namespace admins only, a person: why a source of another tier than this deployment's "
    f"belongs here, 1-{REASON_CHARS} characters, recorded with who gave it and when; used "
    "only when the tiers differ."
)
_RETENTION_UNREADABLE = (
    "True when Loom could not read the source's stored retention: retention_days and "
    "retention_scope then show the defaults, not the stored values, and the source stays "
    "blocked until its retention is saved again."
)
_EXCLUDE_AUTHORS_VIEW = (
    "Namespace admins only, for a chat source: the authors its copies leave out, member "
    "and bot ids and `answer_app` for posts marked `loom_answer`; null for others."
)
_BOT_THREADS_VIEW = (
    "Namespace admins only, for a chat source: whether it leaves out the threads no person "
    "wrote in, and the channels, channel name prefixes and authors whose such threads it "
    "keeps; null for others."
)


class KnowledgeSourceBotThreads(ClosedModel):
    """A chat source's rule for threads no person wrote in, set by a namespace admin."""

    exclude: bool = Field(
        False,
        description="Leave out of the copies each thread whose every message a bot, app, "
        "integration or webhook wrote; a person's reply has the thread copied on the next "
        "pass. Off by default.",
    )
    keep_channels: list[Annotated[str, Field(pattern=f"^{PRIVATE_CHANNEL_ID_RE.pattern}$")]] = (
        Field(
            default_factory=list,
            max_length=BOT_THREAD_KEEPS_MAX,
            description="Channel ids (C…, G…) whose bot-only threads are kept, such as a "
            "channel where people read an alerting bot's posts; none by default.",
        )
    )
    keep_authors: list[Annotated[str, Field(pattern=EXCLUDE_AUTHOR_RE.pattern)]] = Field(
        default_factory=list,
        max_length=BOT_THREAD_KEEPS_MAX,
        description="Bot and member ids, as `exclude_authors` names them, whose threads are "
        "kept in any channel; none by default.",
    )
    keep_channel_prefixes: list[Annotated[str, Field(pattern=BOT_THREAD_PREFIX_RE.pattern)]] = (
        Field(
            default_factory=list,
            max_length=BOT_THREAD_KEEPS_MAX,
            description="Channel name prefixes, such as `alerts-` (1-80 characters once "
            "casefolded, no whitespace or `#`, matched case-insensitively), whose channels' "
            "bot-only threads are kept while the channel's current name starts with one, a "
            "name the sync has not read matching none; none by default.",
        )
    )

    @field_validator("keep_channel_prefixes", mode="before")
    @classmethod
    def _casefold_prefixes(cls, v: Any) -> Any:
        """Each prefix as the rule stores and matches it: casefolded, without surrounding
        spaces."""
        if isinstance(v, list):
            return [p.strip().casefold() if isinstance(p, str) else p for p in v]
        return v

    @field_validator("keep_channel_prefixes")
    @classmethod
    def _stored_prefixes(cls, v: list[str]) -> list[str]:
        """Refuse a prefix the stored check (`bot_thread_prefix`) would refuse: the pattern
        runs on the wire's regex engine, whose whitespace class is narrower than Python's,
        and a stored rule the check refuses blocks the source."""
        if not all(bot_thread_prefix(p) for p in v):
            raise ValueError("a channel name prefix holds whitespace or `#`")
        return v


class KnowledgeSourceSetRetentionOutput(BaseModel):
    name: str = Field(..., description="The source name.")
    retention_days: int = Field(
        ..., description="Days in force now; a pending change's value is in pending_change.next."
    )
    retention_scope: str = Field(..., description="The scope in force now.")
    effective_retention: EffectiveRetention | None = Field(
        None, description="The retention that deletes the source's documents first; null: none."
    )
    changed: bool = Field(..., description="Whether the call wrote anything.")
    would_delete: WouldDelete | None = Field(
        None, description="A dry run's counts; null otherwise."
    )
    pending_change: PendingChange | None = Field(
        None, description="The source's pending retention change; null: none."
    )
    previous: RetentionValues | None = Field(
        None,
        description="The values in force before a call that changed them at once, a first-run "
        "window included; null otherwise.",
    )
    restored: str = Field("", description="What a cancel kept, as a sentence.")
    retention_unreadable: bool = Field(False, description=_RETENTION_UNREADABLE)
    follow_store: bool = Field(
        False, description="Whether copies of transcripts Zoom deleted are deleted, in force now."
    )
    store_check: StoreCheck | None = Field(
        None,
        description="The source's Zoom check, answered to a call that starts one or turns "
        "follow_store on; null otherwise.",
    )
    backfill_days: int | None = Field(
        None,
        description="Worker, mapped, table, push and feed sources: how many days before the "
        "source was added its first run also reads items, 0 for none; null when it reads "
        "every item, and on every other source.",
    )


# ---------------------------------------------------------------------------------------
# Link profiles (`profile` on `knowledge.source.add` and `update`; docs/guides/source-profiles.md)
# ---------------------------------------------------------------------------------------

_PROFILE_IN = (
    "Changes to the source's link profile: metadata fields that declare links, URL links "
    "from text, person edges (off by default), reference extractors and the container "
    "rule bare references resolve in, trusted origins, facet rules that read typed "
    "field values of each item, machine blocks that set facets and state links, strip "
    "rules that remove template text before an item is stored, and, for a github source, "
    "backport rules that link a backport to its original. Each key sent replaces that "
    "part, a key left out keeps it, [] clears a list and container null clears the "
    "container rule. Changing it needs a namespace admin."
)


class ProfileAnswer(BaseModel):
    """The stored link profile after a change."""

    # The stored profile's version; 0 while none is stored.
    profile_version: int
    # The SHA-256 of the stored profile's canonical JSON.
    digest: str
    # False when the profile sent equals the stored one: nothing was written.
    changed: bool


class PreviewLink(BaseModel):
    """One link a profile change would add, rewrite or remove."""

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    # The registered relation.
    relation: str
    # The address the link is from.
    from_: str = Field(alias="from")
    # The address the link is to.
    to: str
    # declared (a metadata field) or stated (a URL in the text).
    basis: str
    # strong, or lead (a link worth following that no trust entry or strong relation stated).
    authority: Literal["strong", "lead"]
    # The trust entry id, or relation:<name>, that made the link strong; '' for a lead.
    authority_rule: str = ""
    # Who asserts it: field:<name>, stated:text or extractor:<source>/<id>@<version>.
    asserter: str


class PreviewMatch(BaseModel):
    """One match a reference extractor makes in a previewed item."""

    # The extractor: <origin>/<id>@<version>, origin default or deployment.
    extractor: str
    # The text the match is in.
    field: Literal["title", "body"]
    # Its characters in the field, as a read serves it: start, end.
    span: tuple[int, int]
    # The matched text, at most 200 characters.
    text: Annotated[str, CONTENT] = ""
    # Up to 60 characters of the field before the match, and after it.
    before: Annotated[str, CONTENT] = ""
    after: Annotated[str, CONTENT] = ""
    # The first end the match asserted: the address it names, or the entity a mention
    # names; '' when it asserted none.
    address: str = ""
    # accepted, or why nothing was asserted: a validator's, an exclusion's or the cap's
    # reason, contact_dropped or address_invalid.
    outcome: str


class PreviewKey(BaseModel):
    """One exact key `<kind>:<value>` a profile change would give an item's chunks."""

    # The key kind an extractor's key output declares.
    kind: str
    # The key's value, case-folded as the extractor's match stores it.
    value: Annotated[str, CONTENT]
    # The match's characters in the text a read serves of the item: start, end.
    span: tuple[int, int]


class PreviewFacet(BaseModel):
    """One facet value a profile change would give, take from or keep on an item."""

    # The facet field and its value in canonical text.
    field: str
    value: Annotated[str, CONTENT]
    # The value type: keyword, enum, number, version, datetime, duration, boolean, person
    # or address.
    type: str
    # The facet rule that gives the value (or gave it, for a removed one).
    rule_id: str
    change: Literal["added", "removed", "unchanged"]


class PreviewStrip(BaseModel):
    """One passage a profile change's strip rules would remove from a stored item."""

    # The strip rule's id.
    rule: str
    # Its characters in the item's stored text: start, end, and how many.
    start: int
    end: int
    chars: int
    # The first 80 characters of the passage.
    excerpt: Annotated[str, CONTENT] = ""


class PreviewBlock(BaseModel):
    """One machine block a profile change's block rules would read in a stored item."""

    # The block rule's id.
    block: str
    # Who wrote it, case-folded; '' when no author is known.
    author: Annotated[str, CONTENT] = ""
    # valid, invalid (a required key missing or a value not allowed) or malformed (it does
    # not parse).
    state: Literal["valid", "invalid", "malformed"]
    # Whether its author is listed in the rule: only such a block sets facets.
    trusted: bool = False
    # Why it is ignored: block_missing_required, block_invalid_enum or block_malformed.
    reason: str | None = None


class PreviewItem(BaseModel):
    """One stored item a profile change would change."""

    # The item's address; a mirrored copy's without its source suffix.
    source_uri: str
    title: Annotated[str, CONTENT] = ""
    # How the item's text came to be stored (`imported` for one a source copied), so that
    # over MCP the text this preview quotes of it is fenced as the item's own text is.
    source_class: str = ""
    # The links it would gain, at most 20.
    added: list[PreviewLink] = Field(default_factory=list)
    # The links it keeps with a new authority, trust entry or attributes, as they would
    # be stored, at most 20.
    changed: list[PreviewLink] = Field(default_factory=list)
    # The links it would lose, at most 20.
    removed: list[PreviewLink] = Field(default_factory=list)
    # The links it keeps as stored.
    unchanged: int = 0
    # Links the relation registry refuses, by reason.
    refused: dict[str, int] = Field(default_factory=dict)
    # Links that name no valid address, attribute or validity, by reason.
    invalid: dict[str, int] = Field(default_factory=dict)
    # Values no link was written for (a contact, an empty value, the cap), by reason; and
    # facet values a facet rule dropped, as facet:<rule id>:<reason> (template_unmatched
    # for a template no generation of which the item matched).
    dropped: dict[str, int] = Field(default_factory=dict)
    # The extractors' matches, at most 10, in profile order: each extractor's in the
    # title, then in the body, in text order; null when the profile runs no extractor.
    matches: list[PreviewMatch] | None = None
    # Every candidate the extractors found, accepted or not; null when the profile runs
    # none.
    matches_total: int | None = None
    # The exact keys a write under the change would give the item's chunks, one for each
    # key output of a match, in text order, at most 20; null when no extractor has a key
    # output.
    keys: list[PreviewKey] | None = None
    # The item's key matches that give a key, listed or not; null when no extractor has a
    # key output.
    keys_total: int | None = None
    # The item's facet values under the change, added and removed ones first, at most
    # 50; null when neither the stored profile nor the change has a facet rule.
    facets: list[PreviewFacet] | None = None
    # What the change's strip rules would remove from the item's stored text, at most 20;
    # null when the change has no strip rule.
    stripped: list[PreviewStrip] | None = None
    # The machine blocks the change's block rules read in the item, in text order, at
    # most 20; null when the change has no block rule.
    blocks: list[PreviewBlock] | None = None
    # True when a strip rule the change removes or alters removed text from the item:
    # only a fetch from the upstream restores it, which the next sync does. Null when no
    # rule ever stripped the item.
    refetch: bool | None = None


class PreviewBackfill(BaseModel):
    """What an apply of the change would re-derive."""

    # The source's stored items the backfill after an apply re-derives; 0 when no rule
    # class it applies changes, where the source's other sync counts are not shown, as for
    # a mirrored source, and where your labels may hide a document of the namespace.
    items: int = 0
    # The profile classes whose rules the change alters, sorted: blocks, extractors,
    # facets, keys, links.
    classes: list[str] = Field(default_factory=list)
    # Not answered: whether `items` was withheld from the caller (`withheld`), which the
    # update answer says in `counts_withheld`.
    _items_withheld: bool = PrivateAttr(default=False)

    @classmethod
    def withheld(cls, classes: list[str]) -> PreviewBackfill:
        """The backfill of `classes` whose `items`, a count over every copy, a hidden one's
        included, is withheld from a caller whose labels may hide a document of the
        namespace (`source_profile._backfill`): 0, and marked."""
        out = cls(classes=classes)
        out._items_withheld = True
        return out

    @property
    def items_withheld(self) -> bool:
        """Whether `items` was withheld (`withheld`)."""
        return self._items_withheld


class ProfilePreview(BaseModel):
    """What a profile change would do to the source's stored items: a sample of them,
    read as the caller may read them, and nothing written."""

    # The items previewed, at most 200: of a mirrored or observed source the copies the
    # caller's listing of it selects first. An item the caller cannot read is neither
    # listed nor counted.
    sampled: int
    # The items with a change, a match, a drop or a refusal, at most 50.
    items: list[PreviewItem] = Field(default_factory=list)
    # The sums over every sampled item: items_changed, added, changed, removed,
    # unchanged, refused, invalid, dropped; with extractors, matched, read_in_part (the
    # items an extractor read in part) and match_<reason> for each reason a match or its
    # output was not asserted; with a key output, keys for the key matches that give a
    # key, key_too_long and key_capped for those that give none (a value past 128
    # characters, past the item's match limit), key_hidden for the candidates in a
    # hidden slide or sheet, the only passages the key step reads, counted before the
    # exclusions, validators and repeats are checked, and key_read_in_part for the
    # extractors whose scan stopped short; with a facet rule, facets_added,
    # facets_removed, facets_unchanged and facets_dropped; with a strip rule, stripped
    # (the passages it removes) and refetch (the items only a fetch makes whole); with a
    # block rule, block_untrusted, block_invalid and block_malformed.
    totals: dict[str, int] = Field(default_factory=dict)
    # The rule ids an apply would add, remove and change, by profile key; `settings`
    # names the changed switches.
    rules: dict[str, RuleChanges] = Field(default_factory=dict)
    # True when an item, a link list, an item's keys, facet values, strips or blocks were
    # cut at their bound.
    truncated: bool = False
    # The items an apply would re-derive and the classes that change; null when the source
    # holds no copy.
    backfill: PreviewBackfill | None = None


class KnowledgeSourceDerivation(BaseModel):
    """The source's re-derivation of its stored items: current, a backfill after a
    profile apply, a catch-up after a build applies a new rule class, or cancelled. The
    counts are the running lap's, or the last one's; `unprocessed` also counts the items
    the hourly repair gave up on since that lap ended."""

    # The profile version the lap targets.
    profile_version: int = 0
    state: Literal["current", "backfill", "catch_up", "cancelled"] = "current"
    # Items the lap examined, and the live items it started with.
    done: int = 0
    total: int = 0
    # Items the lap gave up on, and the repair since it ended, by reason.
    unprocessed: dict[str, int] = Field(default_factory=dict)
    # When the lap started and, once it ended, when it ended, ISO UTC; '' for none.
    started_at: str = ""
    finished_at: str = ""


# ---------------------------------------------------------------------------------------
# Exclusion rules (`knowledge.source.set_rules`; docs/architecture/source-governance.md)
# ---------------------------------------------------------------------------------------

RuleKind = Literal[
    "title_contains",
    "participant",
    "meeting",
    "occurrence",
    "thread",
    "document",
    "author",
    "label",
    "container",
    "path_prefix",
    "min_length",
]
_RuleValue = Annotated[str, Field(max_length=MAX_LINK_CHARS)]


def _reason(default: str) -> Any:
    return Field(None, description=f"Why: privacy, legal, quality or other; default {default}.")


# A requester the audit row holds as a keyed hash when it is an email address
# (`removal_audit.requester_hmac`), so the ledger keeps nothing of it.
_KeyedRequester = Annotated[str, LEDGER_HIDDEN]


def _requester() -> Any:
    return Field(
        "",
        max_length=MAX_REQUESTER,
        description="Who asked: an email address or a Loom principal (user:<id>); default the "
        "caller. Erased with that user.",
    )


class RuleInput(BaseModel):
    """One exclusion rule to add."""

    kind: RuleKind = Field(
        ..., description="What the rule matches; each source kind takes some kinds."
    )
    value: dict[str, _RuleValue] = Field(
        ...,
        max_length=3,
        description="The kind's typed value: {text}, {email} | {slack_user_id} | "
        "{speaker_name}, {meeting_id}, {meeting_id, date, timezone}, {permalink} | "
        "{channel_id, thread_ts}, {address}: a document's stored address, or a Drive or "
        "Slack link to it, which the server resolves to the address; {author_id}: the "
        'upstream account id of who started or wrote the item | {non_human: "true"}: any '
        "bot, app, integration or webhook; {label}: 1 to 100 characters, any case; "
        "{container_id}: a channel, project, space, folder or repository id, not its name; "
        "{path}: a path from the container's root, matching it and everything below; or "
        "{chars}: 1 to 1,000,000, keeping out an item whose text is shorter.",
        fail_fast=True,
    )
    note: str = Field(
        default="",
        max_length=NOTE_CHARS,
        description="Why the rule exists, for namespace admins; default none, and a mirrored "
        "source's rule keeps none.",
    )
    # A `document` rule's alone, which removes the document for good; refused on the other
    # kinds (`field_not_for_kind`).
    reason: Reason | None = _reason("privacy, on a document rule only")
    requester: str = _requester()


class RuleSample(BaseModel):
    """A stored item a rule matches."""

    title: str = Field(..., description="The stored item's title.")
    first_line: Annotated[str, CONTENT] = Field(
        default="",
        description="A recording's topic, or a Slack message's first line; '' otherwise.",
    )
    item_time: AwareDatetime | None = Field(default=None, description="The item's own time, UTC.")
    matched_field: str = Field(
        ...,
        description="What matched: topic, title, first_line, participant, meeting_id, "
        "starts_at, thread, address, author, label, container, path or length.",
    )
    matched_text: Annotated[str, CONTENT] = Field(
        ..., description="The matched field's value, at most 200 characters."
    )


class RuleUnchecked(BaseModel):
    count: int = Field(default=0, description="Stored items the rule cannot be decided on.")
    reason: str = Field(
        default="",
        description="Why: no_participant_data, no_participant_emails, no_slack_ids, "
        "no_topic, text_not_read, no_author, no_labels, no_container, no_path or no_chars; "
        "'' with count 0.",
    )


class RulePreview(BaseModel):
    """What one added or removed rule matches among the stored items."""

    index: int | None = Field(
        default=None, description="The rule's position in `add`; null for a removal."
    )
    rule_id: str = Field(
        default="",
        description="An existing rule: one removed, or the stored rule an added one repeats; "
        "on a call that wrote, the id an added rule was written under.",
    )
    kind: str = Field(
        default="", description="The rule's kind; '' for a rule this server cannot read."
    )
    matches: int | None = Field(
        ..., description="Stored items the rule deletes whole; null when counts_withheld."
    )
    partial: int | None = Field(
        default=0,
        description="Stored items some, not all, of whose messages the rule matches: the "
        "sync removes those messages from each an hour after the confirm and keeps the rest "
        "(Slack channel-days). Null when counts_withheld.",
    )
    sample: list[RuleSample] = Field(
        default_factory=list,
        description="The first 20 matches, in address order; none when counts_withheld.",
    )
    unchecked: RuleUnchecked | None = Field(
        default_factory=RuleUnchecked,
        description="Stored items the rule cannot be decided on; they stay. Null when "
        "counts_withheld.",
    )
    warnings: list[Literal["name_only", "over_half"]] = Field(
        default_factory=list,
        description="name_only: a participant rule by a speaker's name, which matches anyone "
        "shown with it; over_half: the rule matches more than half the stored items.",
    )
    meeting_id: str = Field(
        default="",
        description="For a document rule on a recording source's transcript: the meeting id "
        "of its series (from the transcript's metadata or title), so a client can offer a "
        "meeting rule for the whole series; '' otherwise.",
    )
    counts_withheld: bool = Field(
        default=False,
        description="True for an added rule when the caller's labels may hide a document of "
        "the namespace: the rule deletes every stored item it matches, those the caller is "
        "not served included, so no count, sample, over_half warning or meeting id is "
        "answered.",
    )


class RuleOut(BaseModel):
    """One active exclusion rule; served to namespace admins only."""

    rule_id: str = Field(..., description="The rule's id, as `remove` names it.")
    kind: str = Field(
        ..., description="The rule's kind; unreadable for a rule this server cannot read."
    )
    value: dict[str, str] = Field(
        ...,
        description="The rule's typed value; {} when unreadable, and for a mirrored source's "
        "rule, whose address names a copy only the readers its access admits may know of.",
    )
    note: Annotated[str, CONTENT] = Field(
        default="", description="Why the rule exists; a document rule's note is its title."
    )
    created_by: str = Field(default="", description="Who added it.")
    created_at: AwareDatetime | None = Field(default=None, description="When it was added, UTC.")
    removed: int | None = Field(
        default=0,
        description="Stored items the rule deleted; null in an answer to a caller whose "
        "labels may hide a document of the namespace.",
    )
    excluded: int | None = Field(
        default=0,
        description="Items it kept out of the store's current listing window; null when "
        "removed is.",
    )
    unchecked: int | None = Field(
        default=0,
        description="Items the last listing could not check against it; null when removed is.",
    )
    pending_change: str = Field(
        default="", description="The id of its pending change; '' when none."
    )


class KnowledgeSourceSetRulesInput(PerItemInput, AudienceInput):
    """Add, preview, remove or cancel one source's exclusion rules. A rule stops matching
    items before they are fetched, from the moment it is saved; it deletes the stored
    items it matches for good, an hour after the confirm (a `document` rule at once).
    Adding a rule that deletes stored items, and removing one, needs `confirm` equal to
    the source's name; adding one that deletes also needs the `preview_sha256` of an
    unexpired dry run. Sending a stored `document` rule again removes its copy when an
    earlier confirm stopped before it did. A mirrored source takes `document` rules alone,
    and its answers name no copy's title. A caller whose labels may hide a document of the
    namespace is answered no count, sample or rule tally (`counts_withheld`); adding any
    rule takes the name and the hash, and each but a `document` rule opens a pending
    change. Namespace admin; not served on MCP."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    # A document rule's requester address the audit row holds as a keyed hash
    # (`removal_audit.requester_hmac`): the ledger keeps nothing of the rules.
    add: Annotated[list[RuleInput], LEDGER_HIDDEN] = Field(
        default_factory=list,
        max_length=MAX_RULE_CHANGES,
        description="Rules to add, at most 20; default none.",
    )
    remove: list[Annotated[str, Field(max_length=32)]] = Field(
        default_factory=list,
        max_length=MAX_RULE_CHANGES,
        description="Ids of rules to remove, at most 20; default none.",
    )
    dry_run: bool = Field(
        default=False,
        description="Answer previews, would_delete, returns_now and a preview_sha256, and "
        "write nothing.",
    )
    confirm: str = Field(
        default="",
        max_length=64,
        description="The source's name; needed to remove a rule, to add one that deletes "
        "stored items, and to add any rule when the caller's labels may hide a document of "
        "the namespace.",
    )
    preview_sha256: str = Field(
        default="", max_length=64, description="The hash of an unexpired dry run of the same call."
    )
    cancel_pending: str = Field(
        default="",
        max_length=32,
        description="The id of a rule's pending change: removes that rule and deletes "
        "nothing; send it alone.",
    )


class KnowledgeSourceSetRulesOutput(AudienceEcho):
    name: str = Field(..., description="The source name.")
    rules: list[RuleOut] = Field(
        default_factory=list, description="The source's active rules after the call."
    )
    previews: list[RulePreview] = Field(
        default_factory=list,
        description="One entry per added rule, then one per removed rule: a dry run's counts "
        "and samples; on a call that wrote, each added rule's id.",
    )
    would_delete: WouldDelete | None = Field(
        default=None,
        description="A dry run's counts over every added rule; on a call that added a "
        "document rule, what it deleted at once, without a hash; null otherwise.",
    )
    returns_now: int | None = Field(
        default=0,
        description="Items a removed rule excluded that the store still lists inside "
        "retention, read again at the next sync pass; null when the caller's labels may "
        "hide a document of the namespace.",
    )
    returns_now_exact: bool = Field(
        default=True,
        description="False when a removed rule excluded more items than Loom records per "
        "rule (500): returns_now is then a lower bound; true when returns_now is null.",
    )
    pending_changes: list[PendingChange] = Field(
        default_factory=list, description="The changes this call opened."
    )
    removed: str = Field(default="", description="What a removal or a cancel did, as a sentence.")
    changed: bool = Field(..., description="Whether the call wrote anything.")


class KnowledgeSourceChannel(BaseModel):
    """One channel of a slack source."""

    # The channel's id (C…; C… or G… on a source that reads private channels).
    id: str
    # Its name without '#', as the last probe or sync pass read it; '' before the first.
    name: str = ""
    # ok, channel_private, channel_external, archived, not_in_channel or
    # channel_not_found; on a source that reads private channels, channel_public (the
    # channel turned public) or not_a_channel (a group direct message) in place of
    # channel_private; mining_pending_notice for a read channel of a source that mines
    # whose members were not told that a model reads it: it is read, none of its documents
    # is mined until an admin confirms a notice that says so (confirm_channels), and
    # `pending_since` holds since when it waits.
    status: str = "ok"
    # When reading started (add or read_again), ISO UTC; threads whose first message is up
    # to backfill_days earlier are read too. '' in a probe's answer.
    read_from: str = ""
    # The UTC day (YYYY-MM-DD) reading reaches back to: backfill_days before read_from,
    # never before the source retention's cut-off. '' in a probe's answer.
    read_floor: str = ""
    # The UTC day (YYYY-MM-DD) of the oldest message Slack returned for the channel in its
    # last completed walk; '' before one, when that walk returned no message, and on a
    # shared source to a caller whose labels may hide a document of the namespace.
    oldest_seen: str = ""
    # Stored copies older than oldest_seen that Slack no longer returns and Loom keeps, as
    # the last completed walk counted them: Slack's history stops showing old messages,
    # which is no evidence that they were deleted. 0 where oldest_seen is withheld.
    beyond_api_window: int = 0
    # A channel the follow or propose item found: pending_notice (nothing read until its
    # notice is confirmed), reading, stopped (the app left it, or a pattern no longer
    # matches; its copies retired), follow_capped (past
    # knowledge_source_follow_max_channels: nothing new read, its copies kept), overlap
    # (an older source of the workspace reads it), proposed (offered by the propose item:
    # nothing joined or read until an admin confirms it) or awaiting_member (confirmed:
    # read once a person adds the app and the follow limit leaves it a place; `hint` names
    # the step left); '' for a channel item.
    follow: str = ""
    # With `follow`: when the follow or propose item first found the channel, when it
    # began to wait for its notice, and the confirmation it is read from, ISO UTC; ''
    # otherwise. `pending_since` is also set with status mining_pending_notice.
    followed_since: str = ""
    pending_since: str = ""
    confirmed_at: str = ""
    # With `follow`: which item found the channel, follow or propose; '' for a channel
    # item.
    origin: str = ""
    # With origin propose: when the propose item offered the channel, ISO UTC; ''
    # otherwise.
    proposed_since: str = ""
    # An awaiting_member channel's next step: adding the app, its handle named once a sync
    # pass read it ("add the app to the channel: /invite @<name>"), or, the app in it, the
    # next sync pass, or a place under knowledge_source_follow_max_channels once a sync
    # pass found none; '' otherwise.
    hint: str = ""
    # On list, inspect and update: the channel's copies as the catalogue last counted
    # them, of a mirrored source those the caller may read and of another every copy;
    # null when not counted or shown by name alone, on a shared source to a caller whose
    # labels may hide a document of the namespace, and in the channels of a probe, an add
    # and a check.
    documents: int | None = None
    # On list, inspect and update: a member-access source's access lists, fresh, stale
    # (its copies admit nobody) or unknown; '' for another source, and in the channels of
    # a probe, an add and a check.
    listing_state: str = ""
    # On list, inspect and update, to a caller shown the channel in full: a member-access
    # source's read of the channel's members, ok, unread (its copies admit nobody) or
    # members_over_limit (more than knowledge_source_acl_max_entries; its copies admit
    # nobody); '' before the first read, for another source, and in the channels of a
    # probe, an add and a check.
    acl_state: str = ""


_PARTICIPANTS = Literal["", "available", "unavailable"]
_SOURCE_PARTICIPANTS = (
    "Recording source: whether the credential reads meeting participants, as its last sync "
    "pass found; `unavailable` names the missing scope; '' for other kinds and before the "
    "first sync pass."
)
_MISSING_SCOPE = "With participants `unavailable`: the scope the credential lacks; '' otherwise."
_MISSING_SCOPES = (
    "Recording source: each option it was given that its credential cannot serve, with the "
    "scope it lacks; [] otherwise. The participant scope stays in missing_scope."
)


# A recording source's option a credential may lack a scope for.
MissingScopeFeature = Literal["meeting_transcripts", "summaries"]


class KnowledgeSourceMissingScope(BaseModel):
    """A recording source's option its credential cannot serve, and the scope it lacks."""

    feature: MissingScopeFeature = Field(
        description="What the source cannot do without the scope: read meeting transcripts "
        "made without a cloud recording, or read the meeting store's summaries."
    )
    scope: str = Field(description="The first scope of the feature the credential lacks.")


_CARD_WRITTEN = (
    "The source's card as stored after the call, with this call's lint advice to a "
    "namespace admin; null when the call set no card field. A call that sets the card "
    "answers the items, `include`, `config` and `recording_links` of a shared source, and "
    "leaves them empty for a connected, crawl or worker source."
)
_CARD_ADDED = (
    "The card the add stores, with this call's lint advice; a dry run answers the card it "
    "would store. Null when the call set no card field."
)
_RECORDING_LINKS = (
    "Recording source only: whether citations of its transcripts carry the meeting's Zoom "
    "share link with no passcode; false for other kinds."
)
_OPTOUT_REACTION = (
    "slack only: the emoji name whose reaction on a thread's first message keeps the "
    "thread out of Loom; '' when none is set, for other kinds, and when the source's "
    "controls cannot be read."
)
_READS_AS = (
    "Namespace admins only, on a mirrored source shared or assigned to a worker subject: bot "
    "identity labels, each mapped to the principals its documents' lists name (user:<email> "
    "or group:<name>), so a bot that declares a label reads, on its own token, a copy whose "
    "list names one of them"
)
_DISCOVER_ORG_WIDE = (
    "Namespace admins only, and on a crawl source one who also holds org_admin: true shows "
    "the source's org-wide and link-shared copies in search and listing to every reader "
    "their access list admits"
)


class KnowledgeSourceRepository(BaseModel):
    """One repository of a github source, as a probe found it."""

    # owner/name, lower-cased.
    repository: str
    # GitHub's id of the repository.
    id: int = 0
    # A private repository's issues are read only once a person attests that the
    # namespace's readers are its intended audience.
    private: bool = False
    # Whether it is the source's installation's: named by the pages of the installation's
    # list the probe read, or private, since the token reads no other private one. A public
    # repository the list does not name is read too.
    installed: bool = False


class KnowledgeSourceTeam(BaseModel):
    """One team of a tracker source of team or workspace items, as its sync turns left it.
    Ids, names, states and counts only."""

    # The tracker's id of the team.
    id: str
    # Its key, as its issues' identifiers carry it (ENG in ENG-12).
    key: str = ""
    name: str = ""
    # ok, private_withheld (a private team the source does not read: its issues are left
    # out), not_visible (the credential does not see it: its copies stay, unless `private`
    # says it is taken as private) or archived.
    status: str = "ok"
    # Whether it keeps its issues to its members: a private team, or a not_visible one the
    # key sees no issue of, taken as private. Its copies go to the privacy removal unless
    # the source reads private teams and the team is visible.
    private: bool = False
    # A private team's issues left out, as its last full listing counted them; None before
    # one, and for a public team.
    withheld: int | None = None
    # The copies of the team's issues the caller may read: on a member-access source as
    # the catalogue last counted them, null when not counted; on another source as its
    # last turn counted them, null on a shared source to a caller whose labels may hide a
    # document of the namespace. Null to a caller shown the team's name alone.
    documents: int | None = None
    # A member-access source's access lists, fresh, stale (its copies admit nobody) or
    # unknown; '' for another source.
    listing_state: str = ""
    # How a private team's members were last read for a source that keeps its copies for
    # them: ok, unread (nobody is admitted to its copies) or members_over_limit (more
    # members than an access list holds: nobody is admitted); '' for any other team, and
    # to a caller shown the team's name alone.
    acl_state: str = ""


class KnowledgeSourceRepositoryState(BaseModel):
    """One repository of a github source as its sync passes left it: ids, times and counts.

    The repository may be one the source no longer names: its copies are retired, and it is
    listed until none is left."""

    # owner/name, lower-cased.
    repository: str
    # ok: the last turn that reached it read it (an issue of it may still wait);
    # no_access: it could not be read (`reason`); rate_limited: GitHub limited the
    # requests until `reset_at`; withdrawn_pending: the installation no longer lists it,
    # or GitHub no longer answers for it, and its issues are retired once a second
    # complete list of the installation lacks it; '' before a pass read it.
    status: Literal["ok", "no_access", "rate_limited", "withdrawn_pending", ""] = ""
    # Why it is `no_access`: http_<status> for GitHub's answer, unreachable, too_large,
    # bad_answer (an answer that could not be read), private_unattested, or
    # `renamed: <owner/name>` (the item names its old name); `withdrawn` with
    # `withdrawn_pending`; '' for `ok`.
    reason: str = ""
    # With `no_access`: since when the next page of its listing has kept failing, asked
    # again on every turn, at smaller sizes unless a page stuck before it on that turn, ISO
    # UTC; '' while it is not stuck.
    stuck_since: str = ""
    # With `stuck_since`: the size that page failed at last; 0 otherwise.
    stuck_size: int = 0
    # With `rate_limited`: when the budget lets its next request out, ISO UTC; else ''.
    reset_at: str = ""
    # When its last listing that reached its end started, ISO UTC: every change made
    # before it is in its copies. '' before one.
    last_synced_at: str = ""
    # Where its next listing starts: changes from this time on, ISO UTC.
    stamp: str = ""
    # Its issues the source stores, its pull requests included.
    documents: int = 0
    # Its pull requests: '' while its item does not set `pulls`; missing_permission: the
    # installation does not read pull requests, and the stored ones stay as they are;
    # backfilling: a listing that names every item is under way, for the ones changed
    # before they were read (`backfill_stamp`); deferred: a rate limit holds that listing
    # until the next turn; ok: every one is read.
    pulls_status: Literal["ok", "backfilling", "deferred", "missing_permission", ""] = ""
    # Its pull requests the source stores, among `documents`.
    pull_documents: int = 0
    # Its issues stored before documents carried GitHub's node id: backfilling or
    # deferred while a listing that names every item writes them again with it; ok once
    # none is left; '' before a pass read the repository.
    ids_status: Literal["ok", "backfilling", "deferred", ""] = ""
    # With `pulls_status` or `ids_status` backfilling or deferred: where the listing that
    # names every item goes on from, ISO UTC; '' at its start.
    backfill_stamp: str = ""


class KnowledgeSourceTraversal(BaseModel):
    """A notion source's workspace reading as its sync passes left it: counts and times, no ids.
    A generation reads every shared page and data-source row over as many passes as it
    takes, then retires the stored pages it did not find and whose own lookup says they are
    gone or kept out."""

    # The current or last generation, from 1.
    generation: int = 0
    # listing: the generation reads the workspace; retiring: it looks up the stored pages
    # it did not find; done: it ended, and the next starts when a full sync is due or asked.
    phase: Literal["listing", "retiring", "done"] = "done"
    # When the generation started and when it ended, ISO UTC; '' before.
    started_at: str = ""
    done_at: str = ""
    # The entries left in the queue: databases, data sources, windows of rows, and pages;
    # at most 5,000 of them pages, and pages found past them wait outside it, uncounted.
    queue: int = 0
    # When the last pass that left work in the queue ended, ISO UTC; '' before one and
    # while the queue is empty.
    checkpoint_at: str = ""
    # A query stayed incomplete at its narrowest window, a window's query failed its every
    # try, or a map passed LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS ids: the generation retires
    # nothing and records no full reading.
    incomplete: bool = False
    # Search pages the store answered incomplete, in the generation's listing and in each
    # pass's read of the edits since its stamp; the traversal and the queries read the rest.
    search_incomplete: int = 0
    # Data-source queries split by creation time because the store answered them incomplete.
    partitioned_queries: int = 0
    # Pages an exclusion item kept out in the generation, each counted once as it is kept
    # out. A row the search lists in an excluded data source is never read and counts each
    # time it is listed, so again when an expired search cursor restarts the listing.
    excluded: int = 0
    # Pages found where they sit could not be told, kept unwritten until a later read of
    # their parent tells.
    ancestry_unknown: int = 0


class KnowledgeSourceUnshare(BaseModel):
    """A `notion` source's id pass against its unshare bound, as its sync turns left it: times
    and counts, no page id (docs/features/knowledge.md#a-page-stores-unshare-bound)."""

    # The source's unshare bound, in seconds (`kind_options.unshare_bound_s`).
    bound_s: int = 0
    # When the last id pass ended, ISO UTC, and how many seconds ago; '' and null before one.
    last_pass_at: str = ""
    pass_age_s: int | None = None
    # The page ids the last id pass's search returned: every page the integration shares.
    listed: int = 0
    # The pages the source stores, and the smallest bound it holds, in seconds, as its last
    # turn counted them.
    pages: int = 0
    smallest_bound_s: int = 0
    # What sets `smallest_bound_s`: the sync turns (`turns`) or the rate budget (`rate`).
    binds: Literal["turns", "rate"] = "turns"
    # Stored pages left to a later pass, those whose lookup failed among them.
    deferred: int = 0
    # Pages retired past the bound, every pass counted.
    missed: int = 0


# The longest detail of one checklist line, and the most lines a check answers.
CHECK_DETAIL_MAX = 300  # not a setting: wire contract
CHECKS_MAX = 20  # not a setting: wire contract


class KnowledgeSourceCheck(BaseModel):
    """One line of a check's checklist, in the order the check ran its steps."""

    # The step: credential, permissions, repositories, private_repositories, issues or
    # mode (github).
    name: str = Field(max_length=40)
    # passed; refused, which refuses the call; attention: a person has something to do
    # before the source is saved.
    outcome: Literal["passed", "refused", "attention"]
    # What the step found, in plain text: never a key, a token or an issue's text.
    detail: str = Field("", max_length=CHECK_DETAIL_MAX)


class KnowledgeSourceUntranscribed(BaseModel):
    """A media kind a source includes no file of which is transcribed, and why."""

    kind: Literal["audio", "video"] = Field(description="The media kind: audio or video.")
    reason: Literal["no_route", "unpriced"] = Field(
        description="Why: no_route when no transcriber on this deployment takes the kind, so "
        "each item is counted no_extractor; unpriced when a remote one without "
        "knowledge_stt_price_per_minute_usd takes it, so each job ends stt_unpriced."
    )


class KnowledgeSourceTranscription(BaseModel):
    """What transcribing a source's audio and video would take, projected from a listing
    bounded by the probe's time: hours of audio, the namespace's daily quota, and the
    first sync's or backfill's hours, days and cost. A floor when `cut` is set, an
    estimate when `estimated` is set without `cut`, and a ceiling when
    `meeting_transcripts` alone is; it never blocks an add. A connected source's projection
    counts nothing: it names only its route and `untranscribed`, when some of its media is
    not transcribed (a kind is named, or the route is none or unpriced) or at a daily quota
    of 0, which transcribes none of them."""

    audio_hours_per_window: float | None = Field(
        default=None,
        description="Hours of audio one window transcribes: for a rolling Drive source every "
        "media file each time its copy is derived again, no more than the daily quota over "
        "the window when it fits; for a recording source the window's meetings without a "
        "transcript; null for a Drive source that transcribes each file once.",
    )
    window_days: int | None = Field(
        default=None,
        description="The window in days: the source's rolling window, or the recording "
        "listing's 30 days; null when audio_hours_per_window is.",
    )
    daily_quota_hours: float = Field(
        description="Hours the namespace may transcribe a day (knowledge_stt_daily_audio_seconds)."
    )
    fits: bool = Field(
        description="Whether the daily quota transcribes every media file of a rolling Drive "
        "source within a copy's life (its window less 24 hours), or a recording window's "
        "hours within the window, so no copy expires and no meeting waits longer before it "
        "is transcribed; true for a source that transcribes each file once."
    )
    files_counted: int = Field(
        default=0,
        description="The media files or meetings the projection counted: none that no "
        "transcriber or an unpriced remote one takes, and for a Drive source none its "
        "retention or exclusion rules keep out.",
    )
    estimated: bool = Field(
        default=False,
        description="The hours are an estimate: some lengths were estimated from file size, "
        "or a recording scope's count was scaled from the people read.",
    )
    cut: bool = Field(
        default=False,
        description="The hours are a floor: the count stopped at its bound, the probe's time "
        "limit, a rate limit or a store search or listing that did not finish, or it left out "
        "a recursive folder's subfolders, a file or meeting the store gave no length or size "
        "for, or a recording scope's people when none were read; never set on a count scaled "
        "from the people read.",
    )
    backfill_hours: float = Field(
        description="Hours of audio the first sync (a Drive source) or the first backfill (a "
        "recording source, over backfill_days) transcribes."
    )
    backfill_days: int | None = Field(
        default=None,
        description="A recording source's backfill in days; null for a Drive source.",
    )
    backfill_days_at_quota: int | None = Field(
        default=None,
        description="Days the first sync or backfill takes at the namespace's daily quota; "
        "null when the quota is 0.",
    )
    cost_usd_per_window: float | None = Field(
        default=None,
        description="USD the window's hours cost on a priced remote transcriber "
        "(knowledge_stt_price_per_minute_usd), only those it takes when partly_local is set; "
        "null for a local one or no price.",
    )
    backfill_cost_usd: float | None = Field(
        default=None,
        description="USD the first sync or backfill costs on a priced remote transcriber; "
        "null as for cost_usd_per_window.",
    )
    partly_local: bool = Field(
        default=False,
        description="On route remote, a local transcriber takes some of the hours counted, "
        "which cost nothing: cost_usd_per_window and backfill_cost_usd price only the hours "
        "the remote one takes.",
    )
    route: Literal["local", "remote", "none", "unpriced", "unread"] = Field(
        description="The transcriber the source's audio and video would go to: local or "
        "remote; none when nothing is transcribed, as this deployment has no transcriber for "
        "them, so each item is counted no_extractor, or not every process transcribes a "
        "source's media yet, so a turn counts an item a transcriber takes skipped, and one "
        "no transcriber takes no_extractor; unpriced when a remote one without "
        "knowledge_stt_price_per_minute_usd takes some of them, whose jobs end stt_unpriced, "
        "so those files are neither transcribed nor counted; unread when its capabilities, "
        "or the deployment's processes, could not be read."
    )
    untranscribed: list[KnowledgeSourceUntranscribed] = Field(
        default_factory=list,
        description="Each media kind the source includes no file of which is transcribed, "
        "with why; a kind some of whose files a transcriber takes is not named. Empty when "
        "every kind is transcribed, when the routes could not be read, and on route none "
        "before every process transcribes a source's media.",
    )
    meeting_transcripts: bool = Field(
        default=False,
        description="A recording source that keeps the store's own meeting transcripts "
        "(transcripts: all, with the credential's scope for them): a counted meeting the "
        "store has one for is written from it and not transcribed, so fewer hours may be "
        "transcribed than counted.",
    )


_TRANSCRIPTION = (
    "projection of what transcribing the source's audio and video takes, for a Drive source "
    "including audio or video or a recording source with transcribe: the hours a window "
    "transcribes, the daily quota and what the first sync or backfill takes; null for any "
    "other source and when transcription_unread is set. For a connected source, set only on "
    "its owner's dry run or check when some of its media is not transcribed (untranscribed "
    "names a kind, or the route is none or unpriced) or the daily quota is 0, with nothing "
    "counted; null otherwise."
)
_TRANSCRIPTION_UNREAD = (
    "the source transcribes audio or video but its projection could not be read (a listing "
    "the store refused, or an upstream budget, the source's retention controls or its "
    "exclusion rules that could not be read), so transcription is null; a later dry run or "
    "check projects it again."
)


class KnowledgeSourceProbe(BaseModel):
    """What a probe that succeeded found; a probe that fails refuses the call."""

    # Documents the source lists now: the first page, 1000 at most, of the folders, of
    # each shared drive and of each filter, and each file item (gdrive); at most 1000
    # (recording; for a recording source read by scope, the meetings of the newest month
    # of the first person it reads, never the whole scope: `users` says how many people it
    # reads); each project's first page (linear); the listed pages and the first 100 pages
    # of each of up to three databases (notion); the issues among the five issues and pull
    # requests changed last of the first repository a turn reads (github); slack: 0 (a
    # probe reads no message).
    documents: int = 0
    # True when more documents match than were listed, so `documents` is a lower bound.
    more: bool = False
    # Up to five document titles, most recently changed first; [] for slack, whose
    # channels are in `channels`.
    sample: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # Items the probe checked: every item of the probed set while there are at most 20,
    # else the 20 given or added last; every channel of a slack source and every
    # repository of a github source. An update narrowed to an audience counts the channels
    # it names.
    checked: int = 0
    # True when the probed items were more than the 20 checked.
    sampled: bool = False
    # Slack only: every channel probed, with the name and status Slack answered;
    # `read_from` ''. An update narrowed to an audience names those its view shows.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack: `available` when the token holds users:read and users:read.email (members'
    # names and emails); recording: `available` when it reads past meetings'
    # participants; else `unavailable`; '' for other kinds.
    participants: _PARTICIPANTS = ""
    # With `participants` `unavailable`: the scope the token lacks (Slack: the first of
    # the two).
    missing_scope: str = ""
    missing_scopes: list[KnowledgeSourceMissingScope] = Field(
        default_factory=list, description=_MISSING_SCOPES
    )
    # Recording source read by scope: the people whose meetings it reads, exclusions
    # removed; null otherwise. For an account of more than one page of users, excluded
    # people past the first page are still counted (`users_estimated`).
    users: int | None = None
    # True when `users` may count excluded people past the account's first users page;
    # the dashboard and the check summary say "about".
    users_estimated: bool = False
    # github only: every repository item checked, with whether it is private and
    # whether it is the installation's (named by the pages of the installation's list
    # the probe read, or private); [] for other kinds.
    repositories: list[KnowledgeSourceRepository] = Field(default_factory=list)
    # The check's lines, in order; [] for a kind that states none (every kind but github).
    # A refused call carries the lines it reached in its error's `detail.checks`.
    checks: list[KnowledgeSourceCheck] = Field(default_factory=list, max_length=CHECKS_MAX)


class KnowledgeSourceFollow(BaseModel):
    """A Slack source's follow item and how its last resolution went."""

    # The item's channel-name patterns: a joined channel is followed when an include
    # pattern matches its name (every one without any) and no exclude pattern does.
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    # The last resolution that read the app's whole channel list, ISO UTC; '' before one.
    resolved_at: str = ""
    # How the last resolution's listing ended: ok or failed (nothing new followed, nothing
    # retired); '' before one.
    read: str = ""
    # Channels waiting for their notice (`slack_follow.waits`: the patterns still match and
    # no confirmation of the notice as it reads now started them), and since when the
    # longest has waited, ISO UTC ('' when none waits).
    pending: int = 0
    oldest_pending_since: str = ""
    # The channels left out past knowledge_source_follow_max_channels, and their names in
    # name order, at most 1,000: knowledge.source.inspect answers the names, list only the
    # count.
    skipped_count: int = 0
    skipped: list[str] = Field(default_factory=list)
    # Names of the matched channels an older source of the workspace reads instead.
    overlap: list[str] = Field(default_factory=list)


_FOLLOW = (
    "Slack only, to a caller shown the items: the follow item's patterns and its last "
    "resolution; null without a follow item."
)


class KnowledgeSourcePropose(BaseModel):
    """A Slack source's propose item, its last public channel listing and its offers."""

    # The item's channel-name patterns: a public channel is offered when an include
    # pattern matches its name and no exclude pattern does.
    include: list[str] = Field(default_factory=list)
    exclude: list[str] = Field(default_factory=list)
    # The last complete listing of the workspace's public channels, ISO UTC; '' before
    # one. Listed at most hourly, and on a sync pass a person asked for.
    listed_at: str = ""
    # How the last try at that listing went, kept until the next try: ok, or failed
    # (nothing offered or dropped); '' before one.
    read: str = ""
    # To an admin of the namespace: the offered channels waiting for a confirmation, those
    # waiting for their notice again after it changed included; the confirmed ones
    # waiting for a person to add the app; the confirmed ones the app is in that a sync
    # pass left waiting for a place under knowledge_source_follow_max_channels; and the
    # channels the last complete listing left out past that limit. 0 to anyone else. A
    # confirmed one the app is in that no sync pass took yet is in no count.
    proposed: int = 0
    awaiting: int = 0
    awaiting_place: int = 0
    skipped_count: int = 0


_PROPOSE = (
    "Slack only, to a caller shown the items: the propose item's patterns, its last "
    "listing and, to an admin, its offers counted; null without a propose item."
)


class KnowledgeSourceSyncFields(BaseModel):
    """What the field profile of a source's worker did in its last sync pass."""

    dropped: int = Field(
        default=0, description="Fields the profile left out of the records the reader read."
    )
    redactions: dict[str, int] = Field(
        default_factory=dict,
        description="Values redacted in the fields it kept, by form: domain (an email "
        "address's domain kept), mask (replaced with `masked`) and drop (deleted).",
    )
    refused: int = Field(
        default=0,
        description="Documents not sent: their record does not have the shape the profile "
        "needs, so none of it left the worker.",
    )


class FailedCountsOut(BaseModel):
    """A source's failed items by class, derived from the waits its last turn read."""

    item: int = Field(0, ge=0, description="Items given up for their own failure.")
    dependency: int = Field(
        0,
        ge=0,
        description="Items given up while a dependency (the embedder, an extractor, the "
        "store, the upstream) did not answer, or while an unfinished erasure held back "
        "their write.",
    )
    queued: int = Field(
        0,
        ge=0,
        description="Items waiting for another try, those a retry or a recovery re-queued "
        "included.",
    )


class DependencyHoldOut(BaseModel):
    """The dependency a source's sync waits for while it does not answer. Every field has
    a default, so a record a later build adds to still reads."""

    dependency: str = Field(
        "",
        description="The dependency that did not answer: embedder, extractor, store or upstream.",
    )
    since: str = Field("", description="When the outage was first confirmed, ISO UTC.")
    until: str = Field("", description="When the hold ends and the next try starts, ISO UTC.")
    backoff_s: float = Field(
        0.0, ge=0, description="The hold's length in seconds, doubling on each renewal."
    )


class KnowledgeSourceDisabled(BaseModel):
    """What an upstream answered when its admin turned its API off."""

    reason: str = Field(
        ...,
        max_length=64,
        description="The fixed reason code the upstream answered, for example "
        "accessnotconfigured; never upstream text.",
    )
    action: str = Field(
        ...,
        max_length=200,
        description="What an admin of the upstream account does to turn the API back on.",
    )
    at: str = Field(..., description="When Loom recorded the disabled answer, ISO UTC.")


class ProbeOut(BaseModel):
    """A document source's last probe (`source_probe_state.ProbeRecord`)."""

    status: ProbeStatus = Field(
        ...,
        description="How the probe ended: ok, failed, timeout (past its bound), unconfigured "
        "(the source's kind has no probe) or skipped (it told nothing of whether the upstream "
        "works: the budget refused it, the upstream throttled it or the budget's store did "
        "not answer).",
    )
    at: str = Field(..., description="When the probe ended, ISO UTC.")
    failures: int = Field(
        0,
        ge=0,
        description="The failed and timed-out probes since the last passing probe or the "
        "last turn that ended ok, whichever is later.",
    )
    reason: str = Field(
        "",
        description="A fixed code: credential_invalid, credential_refused, unreachable, "
        "unknown_user, upstream_disabled, timeout, rate_limited, budget_unavailable or "
        "kind_unsupported; '' for a passing probe and for a code this server does not know. "
        "Never upstream text.",
    )


class KnowledgeSourceRevocation(BaseModel):
    """The purge of a rolling source's copies after its credential was revoked
    (docs/architecture/source-governance.md, Revocation of a rolling source)."""

    state: Literal["pending", "done", "not_rolling", "cancelled"] = Field(
        description="pending: the copies are being purged; done: every copy is purged or "
        "deferred by a legal hold; not_rolling: the source was not rolling when the purge "
        "ran, so its copies are retired as any revoked source's are; cancelled: the source "
        "read its upstream again before the purge ran, so its copies are its own."
    )
    learned_at: str = Field(description="When Loom learned of the revocation, ISO UTC.")
    due_by: str = Field(
        description="When every copy is to be purged: `learned_at` plus "
        "LOOM_ROLLING_REVOCATION_PURGE_S as it was then, ISO UTC."
    )
    done_at: str = Field(default="", description="When the purge finished, ISO UTC; '' before.")
    # A withheld count is left out, not sent as null: a client built when the counts were
    # integers still decodes the answer, reading its default.
    removed: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Copies removed (purged and deferred) once the purge is done; 0 before, "
        "and absent to a caller with a principal or a read narrowed to an audience, since "
        "the counts take copies a reader may not read.",
    )
    purged: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Copies purged for good once the purge is done; 0 before; absent where "
        "`removed` is.",
    )
    deferred: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Copies a legal hold keeps, each purged once its holds are released, "
        "once the purge is done; 0 before; absent where `removed` is.",
    )
    hold_ids: list[str] | None = Field(
        default=None,
        description='The legal holds that defer copies ("H-7"), to a namespace admin alone; '
        "null where `removed` is absent, since a hold named says a copy was deferred.",
    )


class KnowledgeSourceRevoked(BaseModel):
    """A source the list no longer shows whose copies are being purged after a revocation
    of its credential."""

    name: str = Field(description="The source's name.")
    revocation: KnowledgeSourceRevocation


class KnowledgeSourceBlockIssue(BaseModel):
    """A machine block a sync pass's derive ignored."""

    address: str = Field(description="The address of the item that holds the block.")
    block: str = Field(description="The id of the profile's block rule.")
    reason: str = Field(
        description="Why it was ignored: block_malformed (the body did not parse, repeated "
        "a key, held a nested value or was past 8 KiB), block_missing_required, "
        "block_invalid_enum, or block_untrusted (its author is not in the rule's list)."
    )


class KnowledgeSourceIdentities(BaseModel):
    """The identity clock of a source whose worker reads its users and groups."""

    read_at: str = Field(
        default="",
        description="When the last whole identity turn (one that read every user and "
        "group) started, ISO UTC; empty when none has. Each group admits its members while "
        "its own membership row, and its source's over-cap row, were read within the "
        "source's permission_lag_bound_s: a turn that does not end whole still refreshes "
        "the groups it sent and the over-cap row.",
    )
    status: str = Field(
        default="",
        description="How the last identity turn ended: ok, partial (not every user or group "
        "was read, or the over-cap readers could not be counted), rate_limited, failed or "
        "no_identity_reader (the worker runs no reader of users and groups for the source); "
        "empty before the first. A turn is failed from its claim until its last page lands: "
        "while it runs, and once its lease lapsed with no last page.",
    )
    users: int = Field(
        default=0, description="Users the last identity turn sent, so far while it runs."
    )
    groups: int = Field(
        default=0, description="Groups the last identity turn sent, so far while it runs."
    )
    users_status: str = Field(
        default="",
        description="How the last identity turn recorded its users: ok; kind_unknown (the "
        "namespace defines no entity kind of the source's identity_kind, so no user was "
        "recorded); records_pending (entity records could not be written then, and the next "
        "turn sends the users again); empty before any page.",
    )
    due_at: str = Field(
        default="",
        description="When the next identity turn may start, ISO UTC: half the bound after "
        "read_at, later after a turn that did not end ok.",
    )
    org_identity: bool = Field(
        default=False,
        description="Whether the source is the org's identity source (org.identity_source), "
        "whose turns load the org's directory.",
    )
    kept_out: int | None = Field(
        default=None,
        description="The org's identity source only: addresses of the directory's people the "
        "last complete turn held out because an erasure or a keep-out entry holds them; null "
        "for any other source.",
    )
    depth_cut: int | None = Field(
        default=None,
        description="The org's identity source only: edges between groups held by groups "
        "that the last complete turn cut past knowledge_identity_nesting_max_depth, each "
        "counted once; null for any other source.",
    )
    cycle_cut: int | None = Field(
        default=None,
        description="The org's identity source only: edges back into a cycle of groups held "
        "by groups that the last complete turn cut, one for each cycle it broke; null for "
        "any other source.",
    )


class KnowledgeSourceApiVersionHeld(BaseModel):
    """A source held because its upstream reports another API version than the one its
    profile's mapping was reviewed against."""

    approved: str = Field(
        default="",
        description="The API version the profile's qualification report names: the one "
        "its mapping was reviewed against. Empty when no report of the profile is stored.",
    )
    reported: str = Field(
        default="",
        description="The API version the upstream reported, at most 64 visible ASCII "
        "characters; `unprintable` for one with any other character, empty for none.",
    )
    at: str = Field(default="", description="When the sync pass that saw it ended, ISO UTC.")


class KnowledgeSourceContainer(BaseModel):
    """One container of a source: a Slack channel, a Linear project, a GitHub repository or board.

    It keeps its own health and synced-through time, so its failure holds it alone."""

    id: str = Field(
        ...,
        max_length=CONTAINER_ID_MAX,
        description="The channel's or project's id; a repository's owner/name; a board's "
        "board:<owner>/<number>.",
    )
    name: str = Field(
        default="",
        max_length=CONTAINER_NAME_MAX,
        description="The channel's name, the repository's owner/name or the board's "
        "<owner>/projects/<number> (its id until a turn first records it); a Linear "
        "project's id, since its turn reads no name.",
    )
    health: ContainerHealth = Field(
        ...,
        description="ok, failing, rate_limited, no_access, or stopped: no longer read (private, "
        "shared externally, archived, deleted, left or withdrawn from the installation), "
        "which never holds the source behind.",
    )
    error: str = Field(
        default="",
        max_length=ERROR_MAX,
        description="A fixed code of why it is not ok, never the upstream's text; empty when ok.",
    )
    synced_through: str = Field(
        default="",
        description="Every change in it before this time is in Loom, ISO UTC; empty before "
        "its first complete read.",
    )
    health_since: str = Field(
        default="", description="Since when it has its health, ISO UTC; when first seen otherwise."
    )
    first_seen: str = Field(
        default="",
        description="When Loom first recorded it, ISO UTC; one never read whole is behind from "
        "this time.",
    )
    failures: int = Field(default=0, ge=0, description="Sync turns in a row it failed; 0 when ok.")
    failing_items: int = Field(
        default=0,
        ge=0,
        description="Its documents given up on, after three failed passes or at once when "
        "refused or too large, which hold it back no more.",
    )
    failing_item_ids: list[str] = Field(
        default_factory=list,
        max_length=FAILING_IDS_SHOWN,
        description="The ids of the first 5 of those documents, in order.",
    )


class KnowledgeSourceHeldPartition(BaseModel):
    """A partition of a source assigned to a worker subject whose documents the last full
    listing no longer named, more than its share: they were not retired."""

    partition: str = Field(
        ...,
        description="The partition's name, as the worker put its documents; empty for the "
        "pooled documents: those of no partition, or of one under 20 documents or past the "
        "256 largest.",
    )
    absent: int = Field(..., description="How many of the partition's documents were not retired.")
    copies: int = Field(
        ...,
        description="The documents the partition held when that listing was measured, an "
        "email thread once whatever its parts.",
    )


class KnowledgeSourceRevalidation(BaseModel):
    """Where a source's revalidation stands: the pass at the end of each sync turn that
    reads again, oldest-checked first, the copies its kind's listing cannot vouch for."""

    rotation_started_at: str = Field(
        default="",
        description="When the walk over every copy in progress started, ISO UTC; empty "
        "while none is in progress.",
    )
    previous_rotation_ended_at: str = Field(
        default="",
        description="When the last walk over every copy ended, ISO UTC; empty before the "
        "first one ends.",
    )
    last_pass: LastPass = Field(
        default="",
        description="How the last pass ended: complete, partial (stopped early; a pass "
        "stopped while reading copies again retires none) or error; empty before the first.",
    )
    last_checked: int = Field(
        default=0,
        ge=0,
        description="The copies the upstream answered for in the last pass: read again, "
        "answered missing or moved. A copy the revalidator skipped is not counted.",
    )
    last_retired: int = Field(
        default=0,
        ge=0,
        description="The copies it retired because the upstream answered them missing.",
    )
    last_moved: int = Field(
        default=0,
        ge=0,
        description="The copies the upstream moved whose old address it retired.",
    )
    last_held: int = Field(
        default=0,
        ge=0,
        description="The copies, missing or moved, whose retirement it deferred until the "
        "legal holds allow it; they stay live.",
    )


class KnowledgeSourceSync(BaseModel):
    """A source's sync state: the request waiting for the worker, and what its last
    pass over the source did. Of a source with a shared connection, a caller whose labels
    may hide a document of the namespace, or could not be read, is shown only when it was
    asked for and synced, its status and why, what holds, pauses or disables it, its
    token's revocation clock, when it began rolling, a recording walk's days and users,
    and its health; of a source assigned to a worker subject whose copies live in the
    namespace, none of the last turn's counts, no held file and neither when its copies
    were last retired for their age nor when its last full listing completed, as for a
    source whose copies are in a mirror: the turns and the mining worker counted every
    document (`counts_withheld`)."""

    # When `knowledge.source.sync_now` or an update asked for a sync pass that has not
    # finished yet, ISO UTC; '' = none waiting. The request worker starts the sync pass of
    # a source shared with the whole namespace within a minute, the sync worker's next
    # pass starts every other; the sync pass has finished once this is empty again.
    requested_at: str = ""
    # When the worker last finished a sync pass on the source, ISO UTC; '' = never.
    last_synced_at: str = ""
    # How that sync pass ended: ok, failed, rate_limited, credential_invalid,
    # credential_revoked (a Slack token refused as revoked for a day: see
    # `revoked_purge_at`; a Drive source's shared credential refused by its token endpoint
    # on two passes far enough apart, whose copies a rolling source then purges: see
    # `revocation`), upstream_budget_unavailable (the budget store did not answer,
    # so nothing was sent; the next pass retries), dependency_hold (a dependency did not
    # answer, so the pass stopped and charged no item: see `dependency_hold`),
    # credential_unavailable (the deployment's sealing root is not available; the next
    # pass retries), upstream_disabled (the upstream's admin turned its API off: no turn
    # runs until an admin updates the source, asks for a sync, or a check or scheduled
    # probe of the upstream API passes; `disabled` names what to do), or blocked while
    # Loom cannot read what governs the source's documents (nothing is fetched, written or
    # deleted until it can); for a source assigned to a worker subject ok, importing (the
    # listing goes on in the next sync pass), failed (retried by itself), needs_reconnect,
    # blocked or upstream_disabled (a person must act, then ask for a sync) or revoked
    # (access was withdrawn at the provider: assign the source again); '' = never run, or
    # released by a passing check or probe and not synced since.
    status: str = ""
    # Why the source is `blocked`: retention_unreadable, exclusion_rules_unreadable,
    # holds_unreadable or suppression_unreadable for a source whose copies live in the
    # namespace (the first one found); for an assigned source tool_not_allowed,
    # server_off, mapping_changed or api_version_changed (see `api_version_held`), or why
    # its sync pass `failed` (rate_limited, upstream_unavailable, timeout, protocol,
    # internal); '' otherwise.
    reason: str = ""
    # When an assigned source's worker last completed a sync pass without an error, ISO
    # UTC; '' = never, and for every other source.
    verified_at: str = ""
    copies_expired_at: str = Field(
        default="",
        description="When the source's copies were last retired because its connection had "
        "not been verified within the bound, ISO UTC; empty when never, and where the last "
        "turn's counts are withheld (a mirrored assignment, and one whose entry says "
        "counts_withheld), since the retirement runs only where the source holds a copy.",
    )
    last_full_at: str = Field(
        default="",
        description="When a sync pass that lists every document last completed its listing, "
        "ISO UTC; empty when none has, and for a source assigned to a worker subject while "
        "such a listing has started and not completed, when its copies were since retired for "
        "their age, and where its last turn's counts are withheld (a mirrored assignment, and "
        "one whose entry says counts_withheld). A source with a shared connection answers it "
        "whether or not its counts are withheld.",
    )
    first_full_at: str = Field(
        default="",
        description="When the source's first complete listing ended, ISO UTC: set once and "
        "never changed; empty until then.",
    )
    last_hint_at: str = Field(
        default="",
        description="When a change notification (set up with "
        "`knowledge.source.push_configure`) last recorded a sync request for the source, "
        "ISO UTC. Answered to a namespace admin alone; empty for anyone else, and when none "
        "has.",
    )
    hint_share: float | None = Field(
        default=None,
        description="Since a notification first requested a sync pass: of the documents "
        "that notifications' passes and scheduled passes wrote, the share that "
        "notifications' passes wrote, 0 to 1. Answered to a namespace admin alone; null for "
        "anyone else, and until one of them wrote a document.",
    )
    absent_held: int = Field(
        default=0,
        description="Only for a source assigned to a worker subject: how many documents "
        "its last full listing no longer named and did not retire, because they were more "
        "than the share one sync pass may retire of the source, or of their partition "
        "(`held_partitions`). They stay searchable until "
        "`knowledge.source.sync_now` with `accept_absent` accepts the loss, or a full "
        "listing names them again. 0 when none is held.",
    )
    copies: int = Field(
        default=0,
        description="With `absent_held` above 0: the documents the source held when that "
        "listing was measured, an email thread once whatever its parts. 0 otherwise.",
    )
    held_partitions: list[KnowledgeSourceHeldPartition] = Field(
        default_factory=list,
        description="With `absent_held` above 0, for a source whose worker puts its "
        "documents in partitions: the partitions whose documents were held, by name, each "
        "judged on its own; the other partitions' were retired. Empty otherwise, and for a "
        "source whose copies are in a mirror.",
    )
    silent: bool = Field(
        default=False,
        description="Only for a source assigned to a worker subject: true while it is not "
        "paused, its last sync pass ended ok or importing, and nobody verified it for more "
        "than a day; its copies are still stored.",
    )
    copies_withheld_at: str = Field(
        default="",
        description="Only for a source assigned to a worker subject: when its copies stop "
        "being served unless its worker verifies the connection first, ISO UTC to the "
        "second; a time in the past has happened. Empty for every other source.",
    )
    copies_delete_at: str = Field(
        default="",
        description="Only for a source assigned to a worker subject: when its copies are "
        "deleted unless its worker verifies the connection first, ISO UTC to the second; "
        "once it has passed, `copies_expired_at`, where it is shown, says when the "
        "retirement was queued. Empty for every other source.",
    )
    copies_withheld: int | None = Field(
        default=None,
        description="How many live copies of an assigned source are withheld now, as a "
        "count of the documents the caller's labels let it read: present while "
        "`copies_withheld_at` has passed and `copies_delete_at` has not, and 0 when there "
        "is none. None for a source that is not withheld, for one past its deletion time, "
        "and for every other kind of source.",
    )
    verified_gap_seconds: int = Field(
        default=0,
        description="Seconds between the last two sync passes of an assigned source that "
        "ended without an error; until the first sync pass of its second listing of the "
        "source, the seconds between sync passes its schedule gives. 0 for every other "
        "source.",
    )
    outside_bound: str = Field(
        default="",
        description="`withhold` when the source's sync passes arrive less often than the "
        "bound past which its copies are withheld, `delete` when less often than the bound past "
        "which they are deleted; empty when neither, and for every other source.",
    )
    next_due_at: str = Field(
        default="",
        description="For a source assigned to a worker subject: when its next sync pass is "
        "due, ISO UTC; empty while it waits for a person or is paused. Empty for every "
        "other source.",
    )
    paused_until: str = Field(
        default="",
        description="When the last sync pass ended rate_limited: when the source's upstream "
        "budget lets the next request out, ISO UTC. Empty otherwise.",
    )
    reader_stats: dict[str, int] = Field(
        default_factory=dict,
        description="Only for a source assigned to a worker subject: what its reader counted "
        "in the last sync pass that reported it, by name, such as Markdown fallbacks and "
        "redirects followed or refused. Empty for every other source.",
    )
    dropped_elements: dict[str, int] = Field(
        default_factory=dict,
        description="Only for a source assigned to a worker subject: the elements the HTML "
        "conversion of the documents its last sync pass fetched left out, by kind, such as "
        "`script`, `img` or `table_in_cell` (a table inside a table cell, read as the cell's "
        "text). Empty when the pass fetched none or they left none out, for every other "
        "source, and for a source whose copies are in a mirror.",
    )
    profile_changed: bool = Field(
        default=False,
        description="Only for a source assigned to a worker subject: the field profile its "
        "worker's reader reads through changed after copies were made, so some may hold what "
        "the earlier one let leave. False once a full listing that reads through the new one "
        "completes with every document it listed sent again or already current, an absence "
        "check that ran to its end and every copy it found absent retired, for every other "
        "source, and where the last turn's counts are withheld (a mirrored assignment, and "
        "one whose entry says counts_withheld).",
    )
    api_version_held: KnowledgeSourceApiVersionHeld | None = Field(
        default=None,
        description="Only for a source assigned to a worker subject: the last sync pass ended "
        "`api_version_changed`, because the upstream reported another API version than the "
        "profile's mapping was reviewed against. The source takes no turn until it is "
        "assigned again or asked to sync. An assignment to another profile ends the hold, "
        "and so does a later turn that ends any other way than `api_version_changed`, one "
        "that fails before it reads the upstream's version included. Null otherwise.",
    )
    fields: KnowledgeSourceSyncFields | None = Field(
        default=None,
        description="Only for a source assigned to a worker subject whose reader has a field "
        "profile: what the profile left out, redacted and refused in the last sync pass. "
        "Null when it did none of them, for every other source, and for a source whose "
        "copies are in a mirror.",
    )
    slack_changes_reflected_at: str = Field(
        default="",
        description="Slack only: every change Slack's history shows (a message deleted or "
        "edited, a thread deleted, a reply added or deleted) made before this time is "
        "reflected in Loom, ISO UTC. It moves about once a day, once Loom has reread each "
        "readable channel. Empty until each was reread once.",
    )
    slack_reply_edits_reflected_at: str = Field(
        default="",
        description="Slack only: every edit of a reply made before this time, in a thread "
        "with a message in the last 7 days, is reflected in Loom, ISO UTC; usually about 20 "
        "hours behind now. Empty until Loom has reread every such thread once.",
    )
    slack_old_reply_edits_reflected_at: str = Field(
        default="",
        description="Slack only: the same for threads with no message in the last 7 days; "
        "usually 7 days or more behind now.",
    )
    revoked_since: str = Field(
        default="",
        description="Slack and a Drive source's shared credential: since when every sync "
        "pass found the source's token revoked, ISO UTC; the status reads "
        "credential_revoked once that is a day ago (Slack), or ten minutes ago or a quarter "
        "of LOOM_ROLLING_REVOCATION_PURGE_S when less (Drive). "
        "Empty while the token is not refused as revoked, and after a rotation.",
    )
    revoked_purge_at: str = Field(
        default="",
        description="Slack, with `revoked_since`: when the source's copies are deleted for good "
        "unless the token is rotated first, `revoked_since` plus "
        "LOOM_KNOWLEDGE_SOURCE_REVOKED_PURGE_DAYS, ISO UTC. Empty otherwise.",
    )
    rolling_since: str = Field(
        default="",
        description="Drive only: when the source began rolling, ISO UTC, kept whatever its "
        "window becomes; a copy derived before it is derived again within the window's "
        "first days. Empty for a source that is not rolling, and before every replica runs "
        "a build that keeps the window.",
    )
    rederived_total: int = Field(
        default=0,
        description="Drive only: the copies fetched and derived again before their rolling "
        "window ended, since the source began rolling; each is embedded again and "
        "charged as any sync write. A media copy handed to transcription again is counted "
        "in rederive_queued instead.",
    )
    rederive_queued: int = Field(
        default=0,
        description="Drive only: the audio and video copies handed to transcription again "
        "before their rolling window ended, since the source began rolling; each job writes "
        "a new copy once the namespace's daily transcription quota lets it run, and a copy "
        "still waiting at the window's end is removed.",
    )
    max_derived_age_s: int = Field(
        default=0,
        description="Only for a shared Drive source whose copies are in its namespace: the "
        "age in seconds of the oldest copy within its window, as the governance pass last "
        "read it; a copy derived before the source began rolling is not counted. 0 with "
        "none, for a source that is not rolling, and for every other source, whose overdue "
        "age only the governance pass's WARNING log line names.",
    )
    purged_unrederived: int = Field(
        default=0,
        description="Only for a shared Drive source whose copies are in its namespace, 0 "
        "for every other: the live copies removed at their window's end, a day before it, "
        "because none was derived again in time, since the source began rolling; the next "
        "sync that reaches the file writes it again, except in strict mode, which waits "
        "for the file to change.",
    )
    window_phase: Literal["backfill", "full", "incremental"] | None = Field(
        default=None,
        description="Recording source read by scope: backfill while its first full listing "
        "runs (none has completed since it was added or its config changed), full while a "
        "later one lists its last backfill_days again, incremental while it keeps up with "
        "new meetings. Null for every other source.",
    )
    days_listed: int | None = Field(
        default=None,
        description="Recording source read by scope: days of the current listing whose "
        "windows are listed for every user. Null for every other source.",
    )
    days_total: int | None = Field(
        default=None,
        description="Recording source read by scope: days the current listing covers, its "
        "backfill_days in a full listing, the incremental window's days otherwise. Null for "
        "every other source.",
    )
    users_walked: int | None = Field(
        default=None,
        description="Recording source read by scope: users whose listing of the window being "
        "walked is done. Null for every other source.",
    )
    users_total: int | None = Field(
        default=None,
        description="Recording source read by scope: users the walk reads, exclusions "
        "removed. Null for every other source.",
    )
    window_end: str | None = Field(
        default=None,
        description="Recording source read by scope: the newest day of the window being "
        "walked, ISO. Null for every other source.",
    )
    window_advanced_at: str | None = Field(
        default=None,
        description="Recording source read by scope: when the last user's window was listed "
        "to its end, ISO UTC. Null for every other source.",
    )
    page_token_expired: int | None = Field(
        default=None,
        description="Recording source read by scope: windows the last sync pass walked again "
        "from their first page because the store refused a page token. Null for every other "
        "source.",
    )
    users_not_found: int | None = Field(
        default=None,
        description="Recording source read by scope: users the store answered not found for "
        "since the current full listing began; not asked again until the next one, and "
        "their copies stay. Null for every other source.",
    )
    summaries_written: int | None = Field(
        default=None,
        description="Recording source: meeting summaries the last sync pass wrote. Null for "
        "every other source.",
    )
    summary_gone: int | None = Field(
        default=None,
        description="Recording source: meetings the last sync pass found no summary of at the "
        "store; a stored summary stays. Null for every other source.",
    )
    summary_withheld: int | None = Field(
        default=None,
        description="Recording source: meeting summaries the last sync pass did not copy, "
        "or retired, because the meeting names a person the namespace's attribution opt-out "
        "list or a speaker erasure holds, or because a list or the meeting's stored map "
        "could not be read. Null for every other source.",
    )
    no_transcript: int | None = Field(
        default=None,
        description="Recording source: meetings the last sync pass found no transcript of, "
        "still waiting for one or given up. Null for every other source.",
    )
    store_deleted: int | None = Field(
        default=None,
        description="Recording source that follows the store: meetings found in the store's "
        "trash or answered deleted there since the last full listing began, whose "
        "transcripts and summaries Loom recorded for removal; governance removes them unless "
        "store_deleted_held holds them. 0 while the source does not follow the store. Null "
        "for every other source.",
    )
    store_deleted_held: int | None = Field(
        default=None,
        description="Recording source that follows the store: copies (transcripts and "
        "summaries) of meetings the store deleted or trashed, held because they are more than "
        "knowledge_source_absent_share_max of the source's copies; none is removed. To remove "
        "them: turn follow-the-store off, run a store check, then turn "
        "follow-the-store on again and confirm what the check found. The check finds a "
        "meeting transcript the store deleted at once, but a recording in the store's trash "
        "only once the store answers it missing, which may be when the store deletes it for "
        "good. Null when none is held, and where the entry's counts_withheld is true.",
    )
    pending_transcription: int | None = Field(
        default=None,
        description="Media items handed to transcription and not yet written as copies; "
        "null for a source that transcribes nothing.",
    )
    transcription_codes: list[str] | None = Field(
        default=None,
        description="A source whose copies live in its namespace's mirror (a participants "
        "audience, a mirrored Drive source): which of pending_transcription, no_extractor and "
        "transcription_failed:<code> its last turn saw, without counts, since a mirror's "
        "figures stay in it; null for every other source.",
    )
    revocation: KnowledgeSourceRevocation | None = Field(
        default=None,
        description="The purge that a revocation of the source's credential started "
        "while the source was rolling; null when none was started.",
    )
    # Files the sync pass's listing returned (every file on a full listing, else those
    # changed since the last complete one).
    documents_seen: int = 0
    # Documents the sync pass wrote: new or changed files.
    changed: int = 0
    # Documents the sync pass retired: files the source no longer has; for a source
    # assigned to a worker subject the copies its commits retired, and with revoked access every
    # copy the source held.
    removed: int = 0
    # Files not ingested: the store gave no https link, no extractor serves their
    # format, the extractor or the source refused them, they are over
    # LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_FILE_BYTES, or they were given up after three
    # passes on the same revision.
    unconverted: int = 0
    # Why, as reason -> files: no_address (no https link), no_extractor, too_large,
    # http_<status> (the source refused or failed that file), unreachable,
    # extraction_failed:<code>, extractor_unavailable, fetch_failed:<error>,
    # write_refused:<code>, write_failed:<error>, erasure_unfinished (a write an
    # unfinished erasure held back); for a source assigned to a worker subject
    # too_large, failed, over_cap (the source is at its document limit), over_budget
    # (the model gateway refused the embedding call for the namespace's identity), and
    # for its originals no_extractor, extraction_failed, object_missing,
    # object_mismatch, object_refused and object_outside.
    unconverted_reasons: dict[str, int] = Field(default_factory=dict)
    failed_reasons: dict[str, int] = Field(
        default_factory=dict,
        description="Only for a source assigned to a worker subject: why the last sync pass's "
        f"`failed` documents failed, documents by reason, each one of {', '.join(FAILED_REASONS)}. "
        "Empty when none failed, for a worker that does not report them, for a source whose "
        "copies are in a mirror, and for every other source.",
    )
    objects_audio: int = Field(
        default=0,
        description="A source assigned to a worker subject: the object rows its last turn "
        "handled whose media type is audio; 0 otherwise, and on a mirrored source.",
    )
    objects_video: int = Field(
        default=0,
        description="A source assigned to a worker subject: the object rows its last turn "
        "handled whose media type is video; 0 otherwise, and on a mirrored source.",
    )
    objects_document: int = Field(
        default=0,
        description="A source assigned to a worker subject: the object rows its last turn "
        "handled of any other media type; 0 otherwise, and on a mirrored source.",
    )
    too_large: int = Field(
        default=0,
        description="How many of the source's files are given up for their size: past "
        "LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_FILE_BYTES, a Drive spreadsheet whose export passes "
        "10 MiB, or a Drive document or spreadsheet whose export the store refuses for size. "
        "Each is tried again as any file given up is: when it changes, or on a full sync "
        "request. 0 when none is.",
    )
    comments_cut: int = Field(
        default=0,
        description="Drive only, with `kind_options.include_comments`: the files the last "
        "sync pass wrote with only their first 500 comments, the section's last line "
        "saying more are not shown. 0 otherwise.",
    )
    comments_unread: int = Field(
        default=0,
        description="Drive only, with `kind_options.include_comments`: the files the last "
        "sync pass wrote without their comments, because the store refused or failed to "
        "list them; each gets them at its next change. 0 otherwise.",
    )
    parts_left_out: int = Field(
        default=0,
        description="A mirrored source: the embedded parts with their own access the last "
        "sync pass's writes left out of their items' copies, each in place of a line that "
        "names no content: a Drive file's comments (`kind_options.include_comments`) where "
        "some readers of the file cannot open them. 0 otherwise.",
    )
    skipped_blocks: dict[str, int] = Field(
        default_factory=dict,
        description="notion only: the blocks the pages the last sync pass wrote left out, "
        "summed by block type (child_database, file, pdf, audio, ...); a page's own count is "
        "its copy's `skipped_blocks` metadata. Empty for other kinds and when no page the "
        "pass wrote left one out.",
    )
    secrets_masked: int = Field(
        default=0,
        description="The credential-shaped values the last sync pass masked in the "
        "documents it wrote (`[secret removed: <kind>]`), a link that lost a credential's "
        "signature counted as one.",
    )
    secrets_held: int = Field(
        default=0,
        description="The credential-shaped values the last sync pass held: each document "
        "stores a placeholder, and the value is kept sealed apart, out of search and fetch.",
    )
    documents_refused: int = Field(
        default=0,
        description="The documents the last sync pass did not write because they hold a "
        "credential-shaped value and the source's secret policy is `refuse`; each is given "
        "up on its revision and tried again when it changes.",
    )
    bot_threads_left_out: int = Field(
        default=0,
        description="slack only, with `bot_threads.exclude`: the threads the last sync pass "
        "did not copy because no person wrote in them, each also counted in `skipped`. 0 "
        "otherwise.",
    )
    bot_threads_forgotten: int = Field(
        default=0,
        description="slack only, with `bot_threads.exclude`: the threads the last sync pass "
        "stopped remembering as left out because the source's memory of them passed "
        "`knowledge_source_max_documents`; the next listing of each reads it again. 0 "
        "otherwise.",
    )
    links_written: int = Field(
        default=0,
        description="The link rows the last sync pass's writes stored: new links and links "
        "whose relation, attributes, validity or authority changed.",
    )
    links_retracted: int = Field(
        default=0,
        description="The links the last sync pass tombstoned: no longer stated by their "
        "item, or their item went.",
    )
    links_invalid: int = Field(
        default=0,
        description="The links the last sync pass did not store because an attribute, an "
        "address or the validity was not of its type, or their asserter was outside the "
        "writer's classes or of no known kind. For a source assigned to a worker subject, "
        "also the links its uploads declared that were malformed or past a bound, and "
        "those its copies' derives held back: a target that holds a contact, a person's "
        "while the profile's person_edges is off, or a value that names no link; 0 for one "
        "whose copies are in a mirror.",
    )
    links_capped: int = Field(
        default=0,
        description="The links the last sync pass did not store because their item already "
        "states LOOM_KNOWLEDGE_LINKS_PER_ITEM_MAX links; strong links are kept first. For a "
        "source assigned to a worker subject, as its last turn's uploads counted them; 0 "
        "for one whose copies are in a mirror.",
    )
    links_refused: dict[str, int] = Field(
        default_factory=dict,
        description="The links the last sync pass did not store because the namespace's "
        "relation registry refused them, by reason: relation_unknown, relation_retired, "
        "derived_relation (a derived rule's name, under which no link is stored), "
        "relation_reserved (a decision relation, which only decision lineage writes), "
        "endpoint_type or self_link. Empty when none was, and for a source assigned to a "
        "worker subject whose copies are in a mirror.",
    )
    facets_written: int = Field(
        default=0,
        description="The facet rows the last sync pass's writes stored: new values and "
        "values whose type, rule or source span changed.",
    )
    facets_dropped: int = Field(
        default=0,
        description="The facet values the last sync pass's facet rules dropped: a value "
        "that did not parse to its type, one past a rule that keeps one value, and one past "
        "LOOM_KNOWLEDGE_FACETS_PER_ITEM_MAX. For a source assigned to a worker subject, also "
        "the values its uploads declared that were malformed or past a bound, or under a "
        "field no facet rule's id names; 0 for one whose copies are in a mirror.",
    )
    facet_rules: dict[str, dict[str, int]] = Field(
        default_factory=dict,
        description="Each facet rule's counts over the last sync pass, by rule id: "
        "`written` (the values it produced), `dropped`, and `unmatched` (the items no "
        "generation of a template rule matched). Empty when no rule ran.",
    )
    block_issues: list[KnowledgeSourceBlockIssue] = Field(
        default_factory=list,
        description="The last 20 machine blocks the last sync pass's derives ignored, "
        "oldest first. Empty when none was, and for a source whose copies are in a mirror.",
    )
    unfurl: dict[str, int] | None = Field(
        default=None,
        description="The links in the items the last sync pass wrote, by outcome: fetched "
        "(quoted after the item's text), capability_url (it may carry a key: never "
        "requested), not_allowlisted (its host is not on the source's unfurl list or the "
        "outbound allowlist refuses it, or it is not https), over_limit (past the per-item "
        "limit) and failed (the host did not answer with a page to quote, its breaker is "
        "open, the pass's time for unreachable hosts ran out, or a person erasure keeps "
        "the page out). Null when the pass unfurled none.",
    )
    # Files not written because a live document at their address is another writer's
    # or another source's.
    skipped: int = 0
    # Why the sync pass failed (an error class and HTTP status, `http_403`, never the
    # source's response text), or what a sync pass that did not fail noted (the pass bound,
    # an incomplete listing, an unreadable item, new files held back at the bound);
    # '' when neither.
    error: str = ""
    checks_held: list[DocumentChecksHeld] = Field(
        default_factory=list,
        description="The files whose write a required regression suite holds, by address, "
        "at most 20: each with the suite, its revision, the state and counts of the "
        "file's text under it, and the `content_sha256` results are recorded under. A "
        "held file of a source Loom syncs is not fetched again until the suite passes "
        "its text or stops covering it, or the file changes; its stored copy stays "
        "served. A source assigned to a worker subject lists the documents whose upload "
        "the suite refused, each with the state and counts of its last refused upload. "
        "Empty when none is held, and for a source whose copies are in a mirror.",
    )
    checks_held_total: int = Field(
        default=0,
        description="How many files a required regression suite holds, the ones "
        "`checks_held` does not list included. 0 when none is held, and for a source "
        "whose copies are in a mirror.",
    )
    repositories: list[KnowledgeSourceRepositoryState] = Field(
        default_factory=list,
        description="github only: each repository the source has read, as the sync passes "
        "left it, by name, those removed from its items included, whose copies stay. Empty "
        "for other kinds and before the first pass.",
    )
    traversal: KnowledgeSourceTraversal | None = Field(
        default=None,
        description="notion with a workspace item only: where its reading of the workspace "
        "stands, the generation, its phase and counters. Null for other sources and before "
        "the first pass.",
    )
    unshare: KnowledgeSourceUnshare | None = Field(
        default=None,
        description="notion holding its own token only: its id pass against its unshare "
        "bound, when the last one ended, the page ids it listed, the pages the source "
        "stores, the smallest bound it holds for them and what sets it, and the pages left "
        "to a later pass. Null for other sources, for one this build does not serve and "
        "before the source's first turn.",
    )
    held_now: int | None = Field(
        default=None,
        description="How many credential-shaped values the source's documents hold aside "
        "(`hold` secret policy), counted to 201: `knowledge.source.held` lists them. "
        "`knowledge.source.list` fills it for a namespace admin whose read no audience "
        "narrows, who alone may list them; null there for any other caller, for a source "
        "whose copies are in a mirror, whose list leaves out the documents a reader may not "
        "read, and when the count could not be read (noted in `degraded`); null on every "
        "other read.",
    )
    dependency_hold: DependencyHoldOut | None = Field(
        default=None,
        description="The dependency the source's sync waits for while it does not answer; "
        "null when none is held.",
    )
    disabled: KnowledgeSourceDisabled | None = Field(
        default=None,
        description="With status upstream_disabled: the reason, what an admin does and when "
        "it was recorded; null otherwise.",
    )
    probe: ProbeOut | None = Field(
        default=None,
        description="The source's last probe: a passing check that released it from "
        "upstream_disabled, or a scheduled probe while its last turn failed or its upstream "
        "API is turned off. Null before one, for a stored record this server cannot read, "
        "and for a source not shown to every reader of its namespace (mirrored, connected, "
        "crawl or a worker's).",
    )
    failed_counts: FailedCountsOut | None = Field(
        default=None,
        description="The source's failed items by class; null before a turn that read its "
        "waits, and for a source whose copies are in a mirror.",
    )
    health: SourceState | None = Field(
        default=None,
        description="How current the source's copies are, by the rule a read's coverage and "
        "the catalogue card use: current, behind, not_syncing, paused (its admin paused it, "
        "or, for a namespace admin, its upstream budget is paused) or unknown (no sync state "
        "yet, or a status this server does not know). Null for a source not shown to every "
        "reader of its namespace (mirrored, connected, crawl or a worker's), and on every "
        "read but knowledge.source.list.",
    )
    last_success_age_s: int | None = Field(
        default=None,
        ge=0,
        description="Seconds since the source's last successful sync pass, or since it was "
        "registered when none has succeeded; a failing source's age runs from its last "
        "successful pass. Null when no time is known, where health is null, and on every "
        "read but knowledge.source.list.",
    )
    lag_bound_s: int | None = Field(
        default=None,
        description="Seconds the source's copies may age before it reads behind. Null when "
        "its admin paused it or it reads unknown, where health is null, and on every read "
        "but knowledge.source.list.",
    )
    cut_reason: str = Field(
        default="",
        description="Which bound cut the last sync pass short: documents (the worker "
        "pass's document limit), time (the worker pass's time limit), rate_limited (the "
        "source limited the requests), reader_bound (the reader stopped before the end of "
        "its listing) or absence_check (an assigned source's worker ran out of time while it "
        "checked which copies a full listing no longer names); empty when the sync pass ran "
        "to its end, for one written by a build without the field, and for a source whose "
        "copies are in a mirror.",
    )
    # The mining fields below read 0 and '' to every caller for a source whose copies are
    # in a mirror, whose documents each item's list lets only some readers read.
    # Documents whose stored revision is not yet mined for decisions: waiting to be mined,
    # a thread's quiet period included, and not held for their chat channel's notice.
    pending_extract: int = 0
    # Of `pending_extract`, the documents queued for the source's daily mining budget:
    # mined from the next UTC day once it is spent, or while it is 0, after it is raised.
    mining_queued: int = 0
    # When the source's documents were last mined for decisions, ISO UTC; '' = never, and
    # for a source whose copies are in a mirror.
    last_extracted_at: str = ""
    # Documents mined at their stored revision, each with or without a decision.
    extracted: int = 0
    # 0: decision rows a mining tags source-changed are not counted per source.
    flagged_pinned: int = 0
    # Documents given up on: three failed tries, or too large for a pass; tried again
    # once the sync writes them again.
    unextracted: int = 0
    # Why the newest failed extraction failed: not_run (it could not run on the document),
    # refused (a read or write it needed was refused for a reason of the moment, or
    # failed), out_of_time (its model reads ran past the pass's read deadline),
    # too_large_for_pass (it ran out of a whole pass's read time) or failed:<error>; or why
    # documents wait: not_searchable (their chunks are not searchable yet), rolling_due (a
    # rolling copy whose decisions would come due too soon waits for its next derivation),
    # rolling_unrecorded (a rolling copy waits for a later turn to record its revision),
    # facets_pending (their facets are not derived at their revision yet, for a source
    # with exclusion rules), pending_notice or no_entry (a chat channel's members were not
    # told that a model reads it), over_cap, switched_off, switch_unread, no_model, held,
    # label:<reason> (label:rollout_incomplete until every live build stores a decision's
    # label and keeps its removals on its record, label:derivation_pending until the label
    # state can be read, label:document_revised for a document written again while the run
    # read it, or a rolling copy derived again since the worker recorded its revision) or
    # rederiving (a decision a candidate would be placed onto is being stated again after
    # a privacy removal); or why documents are queued: budget (the source's daily mining
    # budget is spent) or paused (it is 0). '' when none, and for a source whose copies are
    # in a mirror.
    extract_error: str = ""
    identities: KnowledgeSourceIdentities | None = Field(
        default=None,
        description="Only for a source assigned to a worker subject with identity_stream on: "
        "its identity turns, which read its users and groups; null for every other source.",
    )
    containers: list[KnowledgeSourceContainer] = Field(
        default_factory=list,
        max_length=CONTAINERS_SHOWN_MAX,
        description="Slack, Linear projects and GitHub only: the source's channels, projects "
        "or repositories and boards, each with its own health, failing and behind first, at "
        "most 50; none for a mirrored source or a Linear source of team or workspace items.",
    )
    containers_total: int = Field(
        default=0,
        ge=0,
        description="How many containers the source has, those not listed included.",
    )
    lagging_container: str = Field(
        default="",
        max_length=CONTAINER_NAME_MAX,
        description="The channel, project, repository or board past the source's freshness "
        "bound longest, a Linear project by its id and a board by <owner>/projects/<number> "
        "(by its id until a turn first records it); empty when none is.",
    )
    revalidated: KnowledgeSourceRevalidation | None = Field(
        default=None,
        description="For a source whose kind reads its copies again one at a time: where "
        "that stands. Null until its first revalidation pass, and for a mirrored source.",
    )

    @model_serializer(mode="wrap")
    def _omit_unfurl(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # A source that unfurled nothing answers no key.
        return omit_none(handler(self), ("unfurl",))


class KnowledgeSourceObserved(BaseModel):
    """An observed source's presenters and listing, as an administrator of its namespace
    is shown them on inspect: counts only, never a person."""

    presenters: int = Field(description="People presenting their own account to the source.")
    stale: int = Field(
        description="Presenters whose last complete listing is older than the bound "
        "(knowledge_source_acl_stale_seconds), or who have none: they read nothing from it "
        "until their next complete listing."
    )
    waiting: int = Field(
        description="People who presented while the source's rate cannot list them at its "
        "cadence; each is admitted, in the order they presented, once it can."
    )
    in_progress: int = Field(description="Presenters whose first listing has not completed.")
    cadence_s: int = Field(
        description="Seconds between two listings of each presenter: the source's "
        "listing_cadence_s, within a sync pass's interval and half the bound."
    )
    smallest_cadence_s: int = Field(
        description="The smallest cadence at which the source's rate lists every presenter "
        "and every waiting person; a cadence below it is refused (cadence_unmeetable)."
    )
    listing_requests_per_day: int = Field(
        description="Listing requests a day the presenters' own accounts send at the cadence, "
        "an estimate from the largest listing."
    )


class KnowledgeSourceAccessRule(BaseModel):
    """Who reads the copies a source stores, as codes each surface words
    (docs/features/knowledge.md, Who reads a source's copies)."""

    # `collection_wide`: every reader of the namespace or collection reads every copy,
    # whatever the provider permits; `source_permission_checked`: at most a reader of
    # the place whom the provider's permissions, as the last complete listing read them,
    # admit, while that listing is current; `owner_only`: at most the source's owner;
    # `current_team_access`: a source worker's live source, read by its owner and by each
    # member who links their own account, through that account; `presenters_listed`: an
    # observed source, at most a reader of the place who presents their own connected
    # account to it and whose own complete listing, within the bound, held the copy;
    # `unavailable`: nobody,
    # for `reason`; `not_stated`: this answer does not say, which never means nobody. A
    # client reads a code it does not know as `not_stated`.
    reader_policy: str
    # Why nobody reads an `unavailable` source: `auth_off` (the deployment requires no
    # sign-in, so no reader can be checked), `mirrored_sources_off`
    # (LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED is off, or on while mirror readiness is not
    # green on the answering replica, as during a rolling upgrade), or, for a source
    # worker's registration, `worker_copies_off` (it keeps a copy and
    # LOOM_KNOWLEDGE_SOURCE_WORKER_COPIES_ENABLED is off) or `worker_paused` (it is
    # paused); '' for another policy.
    reason: str = ""
    # Whether the source stores copies of what it reads: false for a source worker's
    # `live` registration; None when `not_stated`, and for a source worker's registration
    # with sign-in off, paused in a copied mode, or with its copies turned off.
    stores_copy: bool | None = None
    # Whether a later pass may bring in documents the items do not name now: false when
    # every item of a gdrive source is one file, true for any other items; None when the
    # caller is not shown the items, or when `not_stated`. Always false for a source
    # worker's registration with a stated policy: it reads the resources it selected.
    later_matches: bool | None = None
    # The provider's shares the permission check does not follow: `groups_not_expanded`
    # (a share to a group admits nobody), `selected_groups_only` (a share to a group
    # admits its members only when the crawl selects the group), `link_shares_not_read`
    # (a share to anyone with the link admits nobody); of a `presenters_listed` source,
    # `single_presenter_items_held` (an item one presenter alone lists is stored only once
    # they opt in) and `enumeration_incomplete` (a presenter's listing may not name every
    # item they open, so an item leaves their list only once a lookup refuses it); []
    # when none.
    limits: list[str] = Field(default_factory=list)
    # For a source assigned to a worker with mirrored access, the seconds a copy's access
    # list is trusted after the worker read it, as every read applies it now: the source's
    # own bound or the deployment's default, never above the cap
    # LOOM_KNOWLEDGE_SOURCE_PERMISSION_LAG_MAX_SECONDS. None for any other source.
    permission_lag_bound_s: int | None = None
    # Whether the source's own bound is above that cap, so reads apply the cap; once a
    # platform admin raises the cap above it, the source's own bound applies again.
    capped: bool = False
    # For a source that takes one (shared or connected, its copies read per item), the
    # seconds after its listing past which a copy is rechecked live before it is served,
    # and withheld when the source gives no answer; 0 when off. None for a source that
    # takes none, which is offered no age.
    recheck_after_s: int | None = None
    # Of a `collection_wide` source a person acknowledged: when (UTC), and how many people
    # its collection's grants, and its ancestors', admitted then; None otherwise, and
    # from a build that does not state them.
    acknowledged_at: datetime | None = None
    reader_count: int | None = None
    # Of a `collection_wide` source that takes an acknowledgement: `ok` while it holds one
    # no grant has widened since, `ack_due` while it lacks one or a grant widened it past
    # its count, `declaration_due` while a source assigned to a worker has not declared its
    # upstream's rights, `withheld` once either is past its deadline, when the source
    # serves, syncs and mines nothing new until a person acknowledges or declares; None
    # for a source that takes none, and from a build that does not state it.
    acknowledgement: Literal["ok", "ack_due", "declaration_due", "withheld"] | None = None
    # Of a source whose `acknowledgement` is not `ok`: the deadline (UTC) it is withheld
    # from, or was; None while it has none yet, which the next retirement pass stamps once
    # every live process keeps acknowledgements, and for any other source.
    acknowledgement_due_at: datetime | None = None
    # Of a source with an `acknowledgement`: whether it needs one as it stands, by its kind
    # and options, a declaration of `per_item`, a mapped spec or what its card says (mail,
    # ignored access columns). False only for a source assigned to a worker that needs it
    # for none of these: one that lacks nothing but its declaration, or holds only an
    # acknowledgement or a due stamp nothing needs now, which no acknowledgement ends and a
    # person's declaration of `none` does. None for any other source, for a source
    # assigned to a worker whose card could not be read, and from a build that does not
    # state it.
    acknowledgement_needed: bool | None = None
    # Of a `collection_wide` source assigned to a worker: whether its upstream restricts
    # items per reader, as a person declared it, and when (UTC); None while it declares
    # neither, and for any other source.
    upstream_rights: Literal["per_item", "none"] | None = None
    upstream_rights_at: datetime | None = None
    # On list and inspect, of a source with `upstream_rights`: who declared it, the token
    # subject the audit row of the update or assignment that stored it names; None when
    # that row cannot be read.
    upstream_rights_by: str | None = None
    # Of a source with an `acknowledgement` and `acknowledged_at`: whether a `public` grant
    # on its own collection opens it past the reader count it names; one on a collection
    # above opens only that collection. False otherwise.
    public_grant: bool = False


class KnowledgeSourceWorker(BaseModel):
    """A source worker's registration: how it reads, and for its operators what it runs on.

    Its owner with the writer role and a namespace administrator see the worker and
    profile; that owner alone sees the account and its team access, and the
    registration's id here as a replacement's input (the entry's `source_id` shows the id
    to every reader)."""

    # How it reads: `live` at query time, `snapshot` once, `selected_refresh` on an
    # interval.
    mode: WorkerMode
    # Seconds between refreshes of a `selected_refresh` registration; None for another
    # mode.
    interval_seconds: int | None = None
    # How many resources the registration selected.
    resource_count: int = 0
    # The worker it runs on; None unless the caller is its owner with the writer role or a
    # namespace administrator.
    worker_id: UUID | None = None
    # The worker profile's digest; '' unless the caller is its owner with the writer role
    # or a namespace administrator.
    profile_digest: str = ""
    # The owner's account on that profile; None unless the caller is its owner with the
    # writer role.
    connection_id: UUID | None = None
    # That account's generation as exact decimal text; '' unless the caller is its owner
    # with the writer role.
    connection_generation: str = ""
    # How the source's last sync pass ended, when it ended and the stamp of a refresh
    # request that waits, ISO UTC. None unless the caller is its owner with the writer role or a
    # namespace administrator; '' to them when nothing is recorded yet.
    status: str | None = None
    last_synced_at: str | None = None
    requested_at: str | None = None
    # When a sync pass last read a resource early because its server said it had
    # changed, ISO UTC. None unless the caller is its owner with the writer role or a namespace
    # administrator; '' to them when none did.
    hinted_at: str | None = None
    # The selected resource ids in stored order, on inspect alone; None on the list and
    # unless the caller is its owner with the writer role.
    resources: list[str] | None = None
    # The registration's id, filled here as the `replaces` a replacement of its selection
    # sends (the entry's `source_id` shows the id to every reader), and whether other
    # members read it through their own accounts; None unless the caller is its owner
    # with the writer role.
    source_id: UUID | None = None
    team_access: bool | None = None


class KnowledgeSourceAssignment(BaseModel):
    """What the subject that assigned a source to a worker subject wrote for it, answered
    to that subject alone."""

    # The host's id of the connection the worker reads through.
    ref: str
    # The connection's generation at the host.
    generation: int
    # The digest of the reader profile the assignment approved.
    profile_digest: str
    # `selected`: the items are the documents; `listed`: the one item is a container.
    selection: str
    # Whether a pass asks the container only for what changed since the last one.
    changed_since: bool


_CARD = (
    "The source's card: the admin's description, tags and grade, and to a namespace admin "
    "the lint findings on its description; null when it could not be read."
)
_CARD_INSPECTED = (
    "The source's card: the admin's description, tags and grade, and to a namespace admin "
    "its item descriptions, item tags and the lint findings on it; null when it could not "
    "be read."
)
_CONTRACT = (
    "The source's contract: each data set's mode, the words it is proven to keep, its lag "
    "bounds, terms and credential mode, and to a namespace admin its qualification and why a "
    "word is unproven; null when its card could not be read."
)
_TABLE_CONTRACT = (
    "The table contract a table or push source's reader declares, and what its last turn's "
    "contract checks found, to a namespace admin with the failed check and its detail; "
    "null for any other source, and until a turn on the source's current profile reports "
    "one."
)


class KnowledgeSourceTableContract(BaseModel):
    # The contract's version.
    contract: int
    # The reader's kind: `table` or `push`.
    kind: str
    # Who reads the copies: `namespace` (every reader of the namespace) or `per_document`
    # (each copy's own access list).
    access: str
    # How a document goes: `column` (a row marked deleted, or private under a profile
    # without `allow_private`), `snapshot` (a row no longer in the table) or `listing` (a
    # document a complete listing no longer names).
    deletion_mode: str
    # With `per_document`: the seconds after a row's access list was read upstream that
    # it is sent with it.
    permission_lag_s: int | None = None
    # When the turn that reported it ended, ISO 8601 UTC.
    checked_at: str = ""
    # Whether the turn's contract checks passed; None when they did not run.
    kit_passed: bool | None = None
    # The check that failed, such as `grants`: to a namespace admin alone, '' for anyone
    # else and when every check passed.
    kit_check: str = ""
    # What the failed check found, naming a column, a type or a grant and never a value:
    # to a namespace admin alone, '' for anyone else and when every check passed.
    kit_detail: str = ""


# `copies` on an answer that changes a source, a closed set: for a worker source `kept`
# (the action removes no stored copy and starts no expiry), `retiring` (the stored copies
# are being removed), `expiring` (the copies stay until two times pass, which the answer
# carries) or `none` (nothing is stored for the source); `withheld_after_acl_bound` for
# the pause of a mirrored source Loom syncs itself (shared, connected or crawl); `purging`
# for the removal of a rolling source, whose copies are deleted for good; '' for any other
# call (a namespace source's pause, a resume of a native source).
_COPIES = (
    "What the call does to the source's stored copies: a worker source's `kept`, "
    "`retiring`, `expiring` or `none`, of an assigned source's copies in the namespace "
    "judged by those the caller's labels let it read (a removal answers `retiring` and a "
    "pause `expiring`, with no count read, where they may hide a document of the namespace "
    "or could not be read); "
    "`withheld_after_acl_bound` for the pause of a mirrored source "
    "Loom syncs itself (shared, connected or crawl), whose copies are "
    "withheld once its last listing is older than knowledge_source_acl_stale_seconds; "
    "`purging` for the removal of a rolling source, whose copies the removal queued for "
    "deletion for good; '' for any other call."
)


Rps = Annotated[float, Field(ge=RPS_MIN, le=RPS_MAX)]
_RATE = (
    "The source's upstream budget as the budget store holds it, to a namespace admin, and "
    "a connected source's only to an admin who owns it; absent for everyone else, and when "
    "the store did not answer (noted rate_unread)."
)


class KnowledgeSourceRateBudget(ClosedModel):
    """A namespace admin's declared upstream limit for the source's calls. Agents have no
    say: setting it needs admin on the namespace, and for a connected source its owner."""

    declared_rps: Rps | None = Field(
        None,
        description="Requests a second, 0.01 to 10000, of each kind of request the source's "
        "client sends that `classes` does not name; null: the documented rate, else a learned "
        "one.",
    )
    burst: float | None = Field(
        None,
        ge=1,
        le=RPS_MAX,
        description="Requests sent back to back at most, with declared_rps or classes set, up "
        "to 100 times the lowest of those rates; null: the larger of 1 and the rate.",
    )
    classes: dict[str, Rps] = Field(
        default_factory=dict,
        max_length=CLASSES_MAX,
        description="Requests a second, 0.01 to 10000, per method class of the kind's "
        "client, such as a chat method; a class not named runs at declared_rps, else its "
        "documented rate.",
        fail_fast=True,
    )

    # The names are checked here, not as a key pattern: every SDK reads the field as a
    # plain map.
    @field_validator("classes")
    @classmethod
    def _class_names(cls, classes: dict[str, float]) -> dict[str, float]:
        for name in classes:
            if not METHOD_CLASS_RE.fullmatch(name):
                raise ValueError(
                    f"{name[:64]!r} is no method class: a letter, then letters, digits, "
                    "'_' or '.', 64 characters at most"
                )
        return classes


class KnowledgeSourcePrivateAccess(ClosedModel):
    """Who reads the copies of an upstream's private containers."""

    access: Literal["members", "namespace"] = Field(
        ...,
        description="members: each copy is readable by the container's current members only "
        "(the namespace's mirror); namespace: every reader of the namespace, which needs a "
        "person's attestation.",
    )


class KnowledgeSourceTermsAttestation(ClosedModel):
    """The content owner's written permission to keep a Drive source's derived copies with
    no window, as an org admin records it."""

    reference: str = Field(
        ...,
        max_length=REFERENCE_MAX_CHARS,
        description="Where the written permission is kept (a contract or document "
        f"reference), at most {REFERENCE_MAX_CHARS} characters; '' withdraws the "
        "attestation. Recorded in the audit log, never returned.",
    )


class KnowledgeSourceKindOptions(ClosedModel):
    """Options of a shared source of a native kind.

    The native kinds are `gdrive`, `github`, `linear`, `notion`, `recording` and `slack`.
    Each null keeps the stored value on update and takes the kind's default on add."""

    author_tags: bool | None = Field(
        default=None,
        description="Whether the source's documents of every item type are tagged "
        "`author:<name>` from their stamped author; the copies already stored are retagged; "
        "null keeps the stored value on update.",
    )
    include_comments: bool | None = Field(
        default=None,
        description="gdrive only: whether each file's copy ends with a Comments section, "
        "each comment's author name, time and text with its replies, at most 500 comments; "
        "a file takes a change at its next write. Default false; null keeps the stored "
        "value on update.",
    )
    rolling_days: int | None = Field(
        default=None,
        ge=2,
        le=365,
        description="gdrive only: the rolling window in days, 2 to 30: each copy derived from "
        "a file is fetched and derived again before it is this old. The maximum of 365 applies "
        "only to a source holding a terms attestation; without one, a window past 30 is refused "
        "(BAD_CONFIG). Default 28; null keeps the stored value on update. Answered null for a "
        "source holding a terms attestation that sets no window, which keeps its copies with "
        "none.",
    )
    rolling_rederive: bool | None = Field(
        default=None,
        description="gdrive only: whether a copy is fetched and derived again before its "
        "rolling_days window ends; false (strict) derives none again, so a copy changes "
        "only when its file does. Default true; null keeps the stored value on update. "
        "Answered null, as rolling_days is, for a source that keeps no window.",
    )
    terms_attestation: KnowledgeSourceTermsAttestation | None = Field(
        default=None,
        description="gdrive, shared credential, update only: an org admin who administers "
        "the namespace records the content owner's written permission, which lifts this "
        "source's 30-day limit on keeping derived copies (rolling_days then goes up to "
        "365, and unset keeps them with no window); refused over MCP (a person gives it). "
        "Always null in an answer: see terms_attested_at.",
    )
    private_channels: KnowledgeSourcePrivateAccess | None = Field(
        default=None,
        description="slack, add only, restricted namespace, deployment switch on: read the "
        "private channels the app is in, for their members or for the namespace; null reads "
        "public channels only.",
    )
    audience_attested: bool | None = Field(
        default=None,
        description="slack, add only: a person states that the namespace's readers are the "
        "private channels' intended audience; required for private_channels access "
        "namespace; refused over MCP (a person gives it).",
    )
    private_repositories_attested: bool | None = Field(
        default=None,
        description="github: a person states that the namespace's readers are the intended "
        "audience of the source's private repositories, required when the probe finds one "
        "it does not cover; refused over MCP (a person gives it).",
    )
    board_rules: (
        list[Annotated[str, StringConstraints(min_length=1, max_length=BOARD_RULE_CHARS)]] | None
    ) = Field(
        default=None,
        max_length=BOARD_RULES_MAX,
        description="github only: name patterns over the titles of the open boards of the "
        "source's repository owners (`*` any run, `?` one character, `[...]` one of a set, "
        "case folded, whole title); a board one matches is proposed for approval "
        "(`proposed_boards` on inspect) and read only once added to a repository item's "
        f"`boards`. At most {BOARD_RULES_MAX} rules of {BOARD_RULE_CHARS} characters; [] "
        "clears them; null keeps the stored value on update.",
    )
    unshare_bound_s: int | None = Field(
        default=None,
        ge=UNSHARE_BOUND_MIN_S,
        le=UNSHARE_BOUND_MAX_S,
        description="notion only: the longest, in seconds, a page unshared from the "
        f"integration is still served, {UNSHARE_BOUND_MIN_S:,} to {UNSHARE_BOUND_MAX_S:,}; "
        "one below the smallest its sync turns and rate budget hold is refused (reason "
        "cadence_unmeetable, naming it in smallest_s). "
        f"Default {UNSHARE_BOUND.default:,} ({UNSHARE_BOUND.default // 3600} hours); null "
        "keeps the stored value on update.",
    )
    listing_cadence_s: int | None = Field(
        default=None,
        ge=LISTING_CADENCE_MIN_S,
        le=LISTING_CADENCE_MAX_S,
        description="notion, observed sources only: how often, in seconds, each "
        "presenter's own account is listed, "
        f"{LISTING_CADENCE_MIN_S:,} to {LISTING_CADENCE_MAX_S:,}, and at most half of "
        "knowledge_source_acl_stale_seconds, so each presenter is listed again before "
        "their last listing stops admitting them: one above that half "
        "is refused BAD_CONFIG (reason kind_options), and one below the smallest the "
        "source's rate budget holds for its presenters and items, or the sync interval, "
        "422 (reason cadence_unmeetable, naming it in smallest_s). "
        f"Default {LISTING_CADENCE.default:,}; null keeps the stored value on update.",
    )
    single_presenter_offer: bool | None = Field(
        default=None,
        description="notion, observed sources only: whether presenters are offered the "
        "opt-in to storing the items only they open (single_presenter_opt_in on "
        "knowledge.source.presenter_set); false holds every such item back unstored, "
        "whatever a presenter chose. Default true; null keeps the stored value on update.",
    )
    archived: Literal["keep", "retire"] | None = Field(
        default=None,
        description="linear team and workspace sources: keep an archived issue with status "
        "archived (keep, the default) or retire it (retire); null keeps the stored value.",
    )
    private_teams: KnowledgeSourcePrivateAccess | None = Field(
        default=None,
        description="linear, add only: copy private teams' issues for each team's members "
        "(members, the namespace's mirror) or for every reader of the namespace (namespace, "
        "which needs private_teams_attested); null leaves private teams out.",
    )
    private_teams_attested: bool | None = Field(
        default=None,
        description="linear, add only: a person attests that every reader of the namespace "
        "may read the private teams' issues; required for private_teams access namespace; "
        "refused over MCP (a person gives it).",
    )
    issue_event_fields: list[Annotated[str, StringConstraints(max_length=64)]] | None = Field(
        default=None,
        max_length=16,
        description="github, and linear team and workspace sources: the issue fields whose "
        "changes each issue document lists as History turns after its comments, by default "
        "status, resolution and assignee where the kind reports them; [] lists none.",
    )


_KIND_OPTIONS = (
    "A shared source of a native kind's options, each as stored, null where the kind's "
    "default applies; None for a source that takes none (connected, crawl, a worker "
    "source) and for a caller not shown the items."
)
_AUTHOR_TAG_TYPES = (
    "The document item types (metadata `source_item_type`, '' for a kind's plain "
    "documents) the stored `author_tags` choice covers; None when `kind_options` is."
)
_TERMS_ATTESTED_AT = (
    "When an org admin recorded the content owner's written permission for the source "
    "(kind_options.terms_attestation), ISO UTC; '' with none, and for a caller not shown "
    "the items."
)
_REMOVAL_PURGES = (
    "Whether removing the source deletes every copy it wrote for good, whatever "
    "delete_documents says: a rolling source's terms keep no copy once it is removed."
)


class SourceExtractor(BaseModel):
    """One reference extractor a source's profile runs."""

    id: str
    version: int
    # default: a rule Loom ships; deployment: one the profile holds inline.
    origin: Literal["default", "deployment"]
    # The matches it accepted since this version first ran.
    matched: int = 0
    # The link and mention outputs it asserted since then.
    linked: int = 0
    # What it did not assert since then, by reason, exclusions included.
    dropped: dict[str, int] = Field(default_factory=dict)
    # The items its scan stopped short in since then, at the item's scan budget or reads,
    # so the rest of each went unread.
    read_in_part: int = 0
    # What its links are read as, to a namespace admin: strong, or lead wherever links are
    # read; null to any other caller and while its audit cannot be read. Its labels and
    # interval are knowledge.links.audit's, over the samples the caller may read.
    serving: Literal["strong", "lead"] | None = None


class ExtractorDefault(BaseModel):
    """A reference extractor Loom ships, which a profile names as {default: id}."""

    id: str
    version: int


class UnresolvedGroup(BaseModel):
    """The checked links of one source to one container of one scheme, by relation."""

    relation: str
    # The target's scheme: `issue`, `entity`, `https://<host>` for a web address, or ''
    # for an address without one.
    scheme: str
    # The target address up to its last `/`.
    container: str
    # The links of the group the check worker has checked.
    links: int = Field(ge=0)
    # Those whose target no document or entity the caller can read holds.
    unresolved: int = Field(ge=0)
    # Those in a scheme the source declares unresolvable, never looked up.
    unresolvable: int = Field(ge=0)
    # Distinct target addresses of unresolved links, sorted, up to the setting
    # knowledge_unresolved_samples_max; each is an address a link of the caller's own
    # namespace names. A group with more than 200 of them lists some, which can change from
    # one read to the next.
    samples: list[str] = Field(default_factory=list, max_length=UNRESOLVED_SAMPLES_CEILING)


class KnowledgeSourceUnresolved(BaseModel):
    """A source's report of the links its items assert whose target the caller cannot read.

    See docs/architecture/links.md#coverage-unresolved-references.
    """

    links: int = Field(ge=0)
    unresolved: int = Field(ge=0)
    unresolvable: int = Field(ge=0)
    # The groups with the most unresolved links first, REPORT_GROUPS at most.
    groups: list[UnresolvedGroup] = Field(default_factory=list, max_length=REPORT_GROUPS)
    # Whether the source has more groups than `groups` lists; the totals count them all.
    truncated: bool = False
    # When the check worker last ended a lap of looking up again the namespace's links no
    # namespace held; the same for every source of the namespace. Null for a source with no
    # checked link, or before the worker's first turn of the namespace. That turn ends a
    # lap before it checks any link, so until the next lap ends this predates the checks
    # the counts hold.
    checked_at: AwareDatetime | None = None
    # False while the check worker's first walk of the namespace's links runs: links not
    # checked yet are in no count, so an empty report does not mean every link resolves.
    complete: bool = False


_DERIVATION = (
    "The re-derivation of the source's stored items after a profile change: its state "
    "and profile version, and where the source's other sync counts are shown its done, "
    "total and unprocessed counts; null for a worker source, before every live replica "
    "runs the link writers, for a mirrored source whose namespace has no live mirror, and "
    "when it could not be read."
)


MAILBOXES_MAX = 500  # not a setting: the wire bound; the deployment's is lower
# An address or an `@domain` whose messages a mail source leaves out.
SenderExclusion = Annotated[str, StringConstraints(min_length=3, max_length=ADDRESS_MAX)]
_ATTESTATIONS = (
    "A person admin's attestations to add or replace, by address; others are kept. "
    "{address, withdraw: true} withdraws one, [] withdraws all. Each answers only a "
    "mailbox the directory reports no type for, never a person's address, a user mailbox "
    "or a credential rule. Sent only by a person holding admin on the namespace, over HTTP "
    "(403 AUTH_INSUFFICIENT `person_only` otherwise); null keeps them."
)
_CREDENTIAL_ACK = (
    "A person admin's acknowledgement that the credential's reach cannot be checked (the "
    "provider cannot scope it, or the mapping reports no scope): the mailboxes are then "
    "read and shown as `credential_scope_verified: false`. It never admits a credential "
    "that reaches more than the named mailboxes. Sent only by a person holding admin on the "
    "namespace, over HTTP; null keeps it."
)
_SENDERS_GATED = (
    " A change reaches a stored thread when the thread is next written: on a mirrored "
    "source when the worker reads its list again, past half its permission_lag_bound_s; "
    "on another, when the thread changes upstream. Taken only once every live process "
    "reads the sender fields (503 OVERLOADED `rollout_incomplete`)."
)
_EXTERNAL_SENDERS = (
    "How a mail source treats a sender outside the org's verified domains: `include` keeps "
    "the message, `omit_bodies` keeps its turn (sender, time and link) with no body, "
    "`exclude` leaves it out and counts it. Unless the terms in force say "
    "`outside_bodies: allow`, `include` reads as `omit_bodies`, which "
    "`external_senders_effective` shows. A deployment with no cell router verifies no "
    "domain, so there every sender is outside. null keeps it (`include` for a new source)."
    + _SENDERS_GATED
)
_SENDER_EXCLUSIONS = (
    "Addresses or @domains whose messages a mail source leaves out, at most 500; a list "
    "replaces the stored one, [] clears it, null keeps it." + _SENDERS_GATED
)
_AUTOMATED_SENDERS = (
    "Whether a mail source keeps automated mail (auto-replies, delivery reports, mail from "
    "a no-reply address, bulk mail nobody answered): `exclude` leaves it out and counts it. "
    "null keeps it (`exclude` for a new source)." + _SENDERS_GATED
)
_ATTACHMENT_NAMES = (
    "List attachment names and sizes in each message's turn; content is never read. null "
    "keeps it (`on` for a new source)." + _SENDERS_GATED
)
_MAIL_TERMS_LINE = (
    "Of a mail source: the line its card shows for its terms, how long copies are kept and "
    "whether outside senders' bodies are stored, as the server words it; clients print it "
    "unchanged."
)
_EXTERNAL_EFFECTIVE = (
    "Of a mail source: the rule its outside senders are kept under, its `external_senders` "
    "raised to `omit_bodies` from `include` unless the terms in force say "
    "`outside_bodies: allow`."
)
# The sender fields as a mail source's card stores them, which list and inspect answer to
# a namespace admin: `sender_exclusions` replaces the whole list, so an update reads it here.
_STORED_TO_ADMIN = " As stored, to a namespace admin; absent otherwise."
_EXTERNAL_STORED = "Of a mail source: its `external_senders`." + _STORED_TO_ADMIN
_EXCLUSIONS_STORED = (
    "Of a mail source: its `sender_exclusions`, in the order set, which an update replaces "
    "whole; send this list with an entry added or removed to change one." + _STORED_TO_ADMIN
)
_AUTOMATED_STORED = "Of a mail source: its `automated_senders`." + _STORED_TO_ADMIN
_ATTACHMENT_NAMES_STORED = "Of a mail source: its `attachment_names`." + _STORED_TO_ADMIN
_MAILBOXES = (
    "The mailboxes or list archives a mail source reads, 1 to the deployment's "
    "LOOM_KNOWLEDGE_MAIL_MAILBOXES_PER_SOURCE_MAX, each an email address. A mailbox whose "
    "address is or was any person's, or that the worker reports as a user mailbox, is "
    "refused 422 (`personal_mailbox`), and one with no evidence yet is stored and pending "
    "until the worker reports its evidence. A new list replaces the stored one, and an "
    "attestation of an address it drops is withdrawn. null keeps them."
)


class KnowledgeSourceMailboxAttestation(ClosedModel):
    """A person admin's statement of one mailbox's purpose and owner, or with `withdraw`
    the withdrawal of its attestation."""

    address: str = Field(..., max_length=ADDRESS_MAX, description="The mailbox's address.")
    purpose: str = Field(
        "",
        max_length=ATTESTATION_TEXT_MAX,
        description="What the mailbox is for, never an email address; required unless withdraw.",
    )
    owner: str = Field(
        "",
        max_length=ATTESTATION_TEXT_MAX,
        description="The team or function that owns the mailbox, never an email address; "
        "required unless withdraw.",
    )
    withdraw: bool = Field(False, description="Withdraw this mailbox's attestation.")

    @model_validator(mode="after")
    def _stated(self) -> KnowledgeSourceMailboxAttestation:
        if self.withdraw and (self.purpose or self.owner):
            raise ValueError("a withdrawal sends the address alone")
        if not self.withdraw and not (self.purpose.strip() and self.owner.strip()):
            raise ValueError("an attestation states the mailbox's purpose and owner")
        # Both are kept in clear on the card and in the journal, which no erasure reaches.
        if contains_contact(self.purpose) or contains_contact(self.owner):
            raise ValueError("an attestation's purpose and owner name no email address")
        return self


class KnowledgeSourceMailboxEvidence(BaseModel):
    """What the worker last reported of one mailbox."""

    # `shared`, `group`, `list`, `resource` or `user`; '' when the directory reports none.
    type: str = ""
    # `user` when the mailbox was converted from a user mailbox; '' otherwise.
    converted_from: str = ""
    # `mailboxes`: the credential is scoped to the named set; `wider`: it reaches more;
    # `unscoped`: the provider cannot scope it; '' when the mapping reports none.
    credential_scope: str = ""
    # When the worker reported it, ISO UTC.
    reported_at: str = ""


class KnowledgeSourceMailbox(BaseModel):
    """One mailbox a mail source names, with the guard's verdict."""

    address: str
    # `ok`: admitted; `pending`: stored, and each claim names it withheld until the worker
    # reports evidence that admits it; `refused`: each claim names it withheld, and the
    # copies kept stay.
    verdict: Literal["ok", "pending", "refused"]
    # The pending or refused rule; '' when ok. Never names a person.
    rule: str = ""
    # The line the card and the dialog show for the verdict.
    text: str = ""
    # "Credential scope unverified" for a mailbox read on the acknowledgement; ''
    # otherwise.
    scope_text: str = ""
    # The refusal's full text for a refused mailbox, as a 422 states it; '' otherwise.
    refusal: str = ""
    credential_scope_verified: bool = True
    # The evidence the worker last reported; null before its first report.
    evidence: KnowledgeSourceMailboxEvidence | None = None
    # The attestation's purpose and owner, as a person admin typed them: admin
    # configuration that names no address; '' when none is given.
    purpose: str = ""
    owner: str = ""


class KnowledgeSourceMiningValue(BaseModel):
    """One container a source's mining selection names."""

    # The container as the selection stores it: a channel's id, a project's or a label's
    # name.
    id: str
    # The name the source's items show the caller for it; '' when none does.
    name: str = ""


class KnowledgeSourceMiningSelected(BaseModel):
    """The containers of one field a source mines."""

    # channels, projects or labels.
    field: str
    values: list[KnowledgeSourceMiningValue]


class KnowledgeSourceMiningExcluded(BaseModel):
    """A facet rule that keeps a source's documents from being mined."""

    facet: str
    values: list[str]


class KnowledgeSourceMiningNotice(BaseModel):
    """A chat source's read channels whose members were not told that a language model
    reads them: each is read, and none of its documents is mined, until a namespace admin
    confirms that the source's notice, which says so, was posted in it (`confirm_channels`)."""

    # How many channels wait.
    count: int = 0
    # Their ids, each in the source's `channels` with status mining_pending_notice.
    channels: list[str] = Field(default_factory=list)
    # The SHA-256 hex of the source's `notice`, the one to post, which a confirmation sends
    # as expected_notice_sha256; '' when the answer holds no notice.
    notice_sha256: str = ""


class KnowledgeSourceMiningView(BaseModel):
    """A source's decision mining: its switch and why it holds, what it mines, its budget
    and how far its documents are; the one view the source card and `loom knowledge source
    inspect` print."""

    # The source's switch; a rolling source's reads on only once an admin turned it on.
    mine_decisions: bool = False
    # What its documents are mined as (meeting, chat, email, issue or document); '' when unknown.
    origin: str = ""
    # Why the switch holds: origin_listed (on by default for its origin), origin_not_listed
    # (off by default), rolling (off by default: its decisions are removed with its
    # window), set_by_admin, or '' for a source added before the reason was kept.
    default_reason: str = ""
    # The containers mined, by field; [] mines every one.
    select: list[KnowledgeSourceMiningSelected] = Field(default_factory=list)
    # The facet rules that keep documents out; [] keeps none out.
    exclude: list[KnowledgeSourceMiningExcluded] = Field(default_factory=list)
    # USD the source may spend mining in a UTC day; 0 pauses it.
    daily_budget_usd: float = 0.0
    # Whether the budget is the deployment's (knowledge_source_mining_daily_budget_usd).
    daily_budget_default: bool = True
    # USD its mining spent in the current UTC day; 0 while its switch is off.
    spent_today_usd: float = 0.0
    # Documents waiting for the next UTC day's budget.
    queued: int = 0
    # Documents waiting to be mined, a thread's quiet period included.
    pending: int = 0
    # Whether mining is on and the source's stored documents are still being found.
    discovering: bool = False
    # Seconds a thread waits after its last message before it is mined.
    quiet_period_s: int = 0
    # Whether the quiet period is the deployment's (knowledge_mining_quiet_period_seconds).
    quiet_period_default: bool = True
    pending_notice: KnowledgeSourceMiningNotice | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The read channels waiting for a notice that says a language model reads "
        "them, none of whose documents is mined until it is confirmed; left out when none waits.",
    )
    not_mined: str = Field(
        default="",
        exclude_if=lambda value: not value,
        description="Why the source's documents are never mined; left out when they may be.",
    )
    rolling: bool = Field(
        default=False,
        exclude_if=lambda value: not value,
        description="Whether the source keeps its copies for a limited window, its decisions "
        "going with them unless an org admin attests the terms; left out when it does not.",
    )


class KnowledgeSourceEntry(BaseModel):
    # The source's name, unique in the namespace.
    name: str
    # The source's id, as source.state_changed webhook events name it; "" from a build
    # that does not answer it.
    source_id: str = ""
    # The source's kind (`gdrive`: a shared folder of docs, slides, spreadsheets, PDFs,
    # .pptx decks, .docx documents, .xlsx workbooks and Markdown, text, CSV and HTML
    # files; `linear`: a project tracker's project documents; `notion`: a
    # page store's pages and databases; `recording`: the transcripts of a meeting
    # store's recordings; `mcp`: a source worker's registration, or a source assigned to a
    # worker subject, which this build lists, inspects, pauses, resumes, refreshes and
    # removes, and reads live when it is a registration; its other operations refuse it
    # with `SOURCE_WORKER_OWNED`).
    kind: str
    # The registration's credential class; never the credential or account identity.
    credential_mode: str = "shared"
    # Whether the caller is this source's canonical owner: a connected source's, or a
    # source worker's registration's in a declared session (the caller the answer shows
    # `worker.connection_id`). False when that cannot be verified and for a source
    # assigned to a worker subject. Its private details may still be withheld (no items,
    # empty sync).
    owned_by_caller: bool = False
    # Whether an admin paused the source: a native source starts no sync turn, probe or
    # live read (the exceptions: docs/architecture/document-sources.md, "A paused
    # source"), its copies served as their permission and deletion clocks allow; a worker
    # registration takes no sync pass and serves no copy; an assigned source is not
    # claimed by its worker subject.
    paused: bool = False
    # Namespace-wide or checked mirrored document access.
    access: str = "namespace"
    # Crawl selectors, only for a current org and namespace administrator.
    crawl_options: dict[str, Any] = Field(default_factory=dict)
    # Who connected a connected source: answered to its owner whose standing holds and
    # to an administrator of the namespace; '' to anyone else, with sign-in off, and
    # for every other source.
    owner_subject: str = ""
    # The things the source reads (folders, files, shared drives, filters, pages, databases,
    # projects); [] for a recording source. A slack source of private channels shows each
    # channel by its id to a namespace admin, and none to anyone else.
    items: list[dict[str, Any]] = Field(default_factory=list)
    # The file kinds a gdrive source reads; [] for another kind.
    include: list[str] = Field(default_factory=list)
    # The source's config in the form that names ids per kind, or {} when an item
    # has no place in it; never a credential.
    config: dict[str, Any] = Field(default_factory=dict)
    # Token subject of whoever added it (a connected source's owner); '' with auth off.
    created_by: str = ""
    # When it was added, ISO UTC.
    created_at: str = ""
    # The source's sync state: a waiting request and the last pass.
    sync: KnowledgeSourceSync = Field(default_factory=KnowledgeSourceSync)
    # Who reads the source's copies; None from a build that does not state it.
    access_rule: KnowledgeSourceAccessRule | None = None
    # The subject whose token syncs a source assigned to a worker subject; '' for every
    # other source.
    worker_subject: str = ""
    # The reader an assigned source's worker subject runs; '' for every other source.
    reader: str = ""
    reader_options: dict[str, Any] | None = Field(
        default=None,
        description="The reader profile's options as the worker last reported them, on a "
        "source assigned to a worker subject; None for every other source, and before the "
        "first sync pass that reports them.",
    )
    # The subject that assigned the source, which alone changes it; '' for every other
    # source.
    managed_by: str = ""
    # The documents an assigned source keeps, at most; 0 for every other source.
    max_documents: int = 0
    # The start of the `source_uri` of every copy an assigned source keeps,
    # `source-doc:<source id>:`: a search's `uri_prefix` for that source alone, and with
    # the SHA-256 hex of a document id a copy's address; '' for every other source.
    uri_prefix: str = ""
    # Whether decisions are mined from the source's documents, with mining turned on: a
    # native source, one assigned to a worker (mapped, table and push sources included),
    # and a mirrored or observed source, whose decisions only the people each item's list
    # admits read. A native rolling Drive source mines only once an admin turned mining on
    # for it, and a mirrored or observed one never; a person's connected account is never
    # mined.
    mine_decisions: bool = False
    mining: KnowledgeSourceMiningView | None = Field(
        default=None,
        description="The source's decision mining state, as its card shows it, to a caller "
        "shown its sync block (null otherwise), whose counts, spend and discovery state read "
        "0 and false to every caller for a source whose copies are in a mirror.",
    )
    # Whether search and listing show the source's org-wide and link-shared copies to
    # every reader their access list admits (`discover_org_wide`); false while they show
    # them only to a reader the list names.
    discover_org_wide: bool = False
    # The repository id the source's documents are tagged `repo:<id>` with; '' none.
    repo: str = ""
    kind_options: KnowledgeSourceKindOptions | None = Field(default=None, description=_KIND_OPTIONS)
    author_tag_types: list[str] | None = Field(default=None, description=_AUTHOR_TAG_TYPES)
    terms_attested_at: str = Field(default="", description=_TERMS_ATTESTED_AT)
    removal_purges: bool = Field(default=False, description=_REMOVAL_PURGES)
    # A source worker's registration: how it reads and what it runs on; None for every other
    # source.
    worker: KnowledgeSourceWorker | None = None
    # How many documents the source's exclusion list keeps out of it
    # (`knowledge.source.exclude`); 0 for a list that cannot be read, and for a mirrored
    # source, whose list is not shown.
    excluded: int = 0
    # Slack only, to a caller shown the items: each channel the caller may see
    # (docs/features/knowledge.md#channels-per-viewer), with `documents`,
    # `listing_state` and, to a caller shown the channel in full, `acl_state`, then each
    # followed one read; [] otherwise. Each has its name, status, when reading started,
    # its read floor, the oldest day Slack returned and the copies kept that Slack no
    # longer returns. `follow` counts the other followed channels, and inspect names them.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # A tracker source of team or workspace items only, to a caller shown the items: each
    # team, in name order, as far as the caller is shown it (a private team in full to a
    # member its copies admit, by its name and state to a namespace admin, to no one
    # else), at most 500; [] otherwise.
    teams: list[KnowledgeSourceTeam] = Field(default_factory=list)
    # How many teams the caller is shown, of which `teams` lists the first 500.
    teams_total: int = 0
    # Slack, to a caller shown the items, and assigned sources: how many days before each
    # channel (slack) or the source (assigned) was added its items are also read; 0 reads
    # nothing from before, null on an assigned source every item. None on other kinds.
    backfill_days: int | None = None
    # Slack only, to a caller shown the items: the backfill window in days, or the source
    # retention when shorter, which counts back from today, not from a channel's
    # read_from; each channel's read_floor is the day it reads back to. None otherwise.
    read_floor_days: int | None = None
    # Slack only, to a caller shown the items: the notice to post in each channel, as it
    # reads for the source now; '' otherwise, and when it could not be built.
    notice: str = ""
    follow: KnowledgeSourceFollow | None = Field(default=None, description=_FOLLOW)
    propose: KnowledgeSourcePropose | None = Field(default=None, description=_PROPOSE)
    # Legal holds, answered to a namespace admin only: whether a hold names the source
    # (its documents can't be deleted or moved), the holds that name it ("H-7"), how
    # many of the documents you read of it any hold preserves (by the source or by
    # address), and per cause the deletions of its documents that wait on a hold.
    on_hold: bool | None = None
    hold_ids: list[str] | None = None
    documents_on_hold: int | None = None
    deferred_deletions: dict[str, int] | None = None
    # True when your labels may hide a document of the namespace, so `deferred_deletions`,
    # which counts every document's records, is left out; absent otherwise.
    hold_counts_withheld: bool | None = None
    # Source retention (docs/architecture/source-governance.md); a source whose copies live
    # elsewhere takes none and answers the defaults.
    retention_days: int = Field(
        0, description="Days after an item's own time its copy is deleted for good; 0: none."
    )
    retention_scope: str = Field(
        "",
        description="What retention reaches: discussions or all; '' for a source that takes "
        "no retention.",
    )
    effective_retention: EffectiveRetention | None = Field(
        None,
        description="The retention that deletes the source's documents first: its own, its "
        "namespace's or its org's; null: none.",
    )
    retention_unknown_time: int = Field(
        0,
        description="Documents in scope with no item time, which retention never deletes, "
        "as of the source's last governance pass; 0, not counted, where counts_withheld is "
        "true.",
    )
    retention_pending: int = Field(
        0,
        description="Documents past retention and not deleted yet, and held chat threads "
        "that lose their messages past it once the hold ends, as of the source's last "
        "governance pass; held ones count for namespace admins only. 0, not counted, where "
        "counts_withheld is true.",
    )
    pending_changes: list[PendingChange] = Field(
        default_factory=list,
        description="Confirmed changes that delete the source's documents when their hour "
        "has passed; previous, next and confirmed_by for namespace admins only, documents "
        "and by_type null where counts_withheld is true.",
    )
    retention_unreadable: bool = Field(False, description=_RETENTION_UNREADABLE)
    follow_store: bool = Field(False, description=_FOLLOW_STORE)
    store_check: StoreCheck | None = Field(None, description=_STORE_CHECK)
    recording_links: bool = Field(default=False, description=_RECORDING_LINKS)
    optout_reaction: str = Field(default="", description=_OPTOUT_REACTION)
    secret_policy: str = Field(default="", description=_SECRET_POLICY)
    secret_allow_pattern_count: int = Field(default=0, description=_SECRET_ALLOW_PATTERNS)
    exclude_authors: list[str] | None = Field(default=None, description=_EXCLUDE_AUTHORS_VIEW)
    bot_threads: KnowledgeSourceBotThreads | None = Field(
        default=None, description=_BOT_THREADS_VIEW
    )
    disclosure: str = Field(default="declassify_role", description=_DISCLOSURE)
    participants: _PARTICIPANTS = Field(default="", description=_SOURCE_PARTICIPANTS)
    missing_scope: str = Field(default="", description=_MISSING_SCOPE)
    missing_scopes: list[KnowledgeSourceMissingScope] = Field(
        default_factory=list, description=_MISSING_SCOPES
    )
    rule_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Active exclusion rules by kind; served to every reader.",
    )
    excluded_items: dict[str, int] = Field(
        default_factory=dict,
        description="Items exclusion rules kept out of the store's current listing window, "
        "by rule kind; {}, not counted, where counts_withheld is true.",
    )
    rules: list[RuleOut] | None = Field(
        None,
        description="The source's active exclusion rules with their values and notes, their "
        "removed, excluded and unchecked null where counts_withheld is true; namespace "
        "admins only, null otherwise.",
    )
    cascade: CascadeCounts | None = Field(
        None,
        description="Decisions mined from this source's documents that were retired, deleted "
        "for good or kept after their document was removed; null when the counts could not "
        "be read. Counts the decisions whose row you can read, a purged one by the label its "
        "purge recorded.",
    )
    counts_withheld: bool | None = Field(default=None, description=_COUNTS_WITHHELD)
    card: SourceCardSummary | None = Field(default=None, description=_CARD)
    contract: ContractView | None = Field(default=None, description=_CONTRACT)
    table_contract: KnowledgeSourceTableContract | None = Field(
        default=None, description=_TABLE_CONTRACT
    )
    mailboxes: list[KnowledgeSourceMailbox] | None = Field(
        default=None,
        description="Of a mail source, to a namespace admin: each mailbox it names with the "
        "guard's verdict as of the last check; absent otherwise.",
    )
    mail_terms_line: str | None = Field(
        default=None, description=_MAIL_TERMS_LINE + " To a namespace admin; absent otherwise."
    )
    external_senders_effective: ExternalSenders | None = Field(
        default=None,
        description=_EXTERNAL_EFFECTIVE + " To a namespace admin; absent otherwise.",
    )
    external_senders: ExternalSenders | None = Field(default=None, description=_EXTERNAL_STORED)
    sender_exclusions: list[str] | None = Field(default=None, description=_EXCLUSIONS_STORED)
    automated_senders: AutomatedSenders | None = Field(default=None, description=_AUTOMATED_STORED)
    attachment_names: AttachmentNames | None = Field(
        default=None, description=_ATTACHMENT_NAMES_STORED
    )
    rate: KnowledgeSourceRate | None = Field(default=None, description=_RATE)
    progress: KnowledgeSourceProgress | None = Field(default=None, description=PROGRESS_DESCRIPTION)
    last_good_pass: list[KnowledgeSourcePass] = Field(
        default_factory=list, description=LAST_GOOD_DESCRIPTION
    )
    unread: KnowledgeSourceUnread | None = Field(default=None, description=UNREAD_DESCRIPTION)
    access_missing: int | None = Field(default=None, description=_ACCESS_MISSING)
    access_stale: int | None = Field(default=None, description=_ACCESS_STALE)
    withheld_n1: int | None = Field(default=None, description=_WITHHELD_N1)
    extractors: list[SourceExtractor] = Field(
        default_factory=list,
        description="Every reference extractor the source's profile runs, with its origin, "
        "version and counters since that version first ran; the counters read zero where "
        "the source's other sync counts are not shown, as for a mirrored source.",
    )
    derivation: KnowledgeSourceDerivation | None = Field(default=None, description=_DERIVATION)
    # The source's unresolved-reference report, on a list with `unresolved` by a namespace
    # admin; left out otherwise, and for a mirrored source, whose links are not checked.
    unresolved: KnowledgeSourceUnresolved | None = None
    tier: str | None = Field(default=None, description=_TIER)
    tier_check: TierCheckView | None = Field(default=None, description=_TIER_CHECK)

    @model_serializer(mode="wrap")
    def _omit_admin_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), _ENTRY_OMITTED)


class KnowledgeSourceListInput(ReplyResume, PerItemInput, AudienceInput):
    """List document connections and sync status in a namespace or collection.
    Use knowledge.list for stored documents.
    Any reader of the namespace may list them; the credential is never returned."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the sources live in.")
    unresolved: bool = Field(
        default=False,
        description="Add each source's unresolved-reference report (`unresolved`): links "
        "whose target no document or entity you can read holds, by relation, scheme and "
        "container, with sample addresses, and links to schemes the source declares "
        "unresolvable counted apart. Namespace admins only; for other callers no entry "
        "carries it and `applied` names the field.",
    )
    presentable: bool = Field(
        default=False,
        description="Answer `presentable` instead of `sources`: the observed sources on "
        "every collection you read, each with your presenter state, which you may present "
        "your own connected account to (knowledge.source.presenter_set); `namespace` need "
        "only be one you read. Default false.",
    )


class KnowledgeSourceCopyCounts(BaseModel):
    """What the namespace's sources assigned to a worker subject count, from the sync
    states the list shows."""

    expired_sources_week: int = Field(
        default=0,
        description="Assigned sources whose copies were retired for their age within the "
        "last seven days, counted over those whose `sync.copies_expired_at` you are shown.",
    )
    silent_sources: int = Field(
        default=0, description="Assigned sources for which `sync.silent` holds."
    )
    withheld_sources: int = Field(
        default=0,
        description="Assigned sources whose copies are withheld now with their deletion "
        "still ahead (`sync.copies_withheld` is a number), whether or not they hold a copy.",
    )


class KnowledgeSourceListOutput(AudienceEcho):
    # The namespace's active sources, by name; none with `presentable`.
    sources: list[KnowledgeSourceEntry] = Field(default_factory=list)
    presentable: list[KnowledgeSourcePresentable] | None = Field(
        default=None,
        description="With `presentable`: the observed sources on the collections you read, "
        "by namespace and name, each with your presenter state; null otherwise.",
    )
    presenter_notice: str | None = Field(
        default=None,
        description="With `presentable`: the notice a person reads before presenting, whose "
        "version each entry's `notice_version` names; null otherwise.",
    )
    # Request fields this answer did not apply, each with why.
    applied: list[Applied] = Field(default_factory=list)
    copy_counts: KnowledgeSourceCopyCounts = Field(
        default_factory=KnowledgeSourceCopyCounts,
        description="How many of the listed assigned sources are silent, how many lost "
        "their copies to the age bound this week, and how many have withheld copies; zeros "
        "in a namespace with none.",
    )
    # Whether this deployment runs the sync worker (LOOM_KNOWLEDGE_SOURCE_SYNC_ENABLED);
    # false: sources are stored and probed, but nothing pulls from them.
    enabled: bool = False
    # False where add would refuse the namespace (PERSONAL_NAMESPACE, NAMESPACE_INACTIVE).
    accepts_sources: bool = True
    # Whether knowledge.source.add and rotate answer on this deployment
    # (LOOM_KNOWLEDGE_SOURCE_SELF_SERVICE_ENABLED); the page offers neither when false.
    self_service: bool = True
    # Whether this deployment lets a slack source read private channels
    # (LOOM_KNOWLEDGE_SLACK_PRIVATE_CHANNELS_ENABLED) and the caller may add sources here;
    # False otherwise. Whether the namespace is restricted is namespace.get's classification.
    slack_private_channels: bool = False
    # Whether a slack source of private channels may keep them for each channel's members
    # here (sign-in, LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED and mirror readiness green);
    # False otherwise.
    slack_private_channel_members: bool = False
    # Whether this deployment lets a linear source keep private teams for their members
    # (sign-in, LOOM_KNOWLEDGE_MIRRORED_SOURCES_ENABLED and mirror readiness green) and the
    # caller may add sources here; False otherwise. The kind option is private_teams access
    # members.
    linear_private_team_members: bool = False
    revoked_sources: list[KnowledgeSourceRevoked] = Field(
        default_factory=list,
        description="The sources `sources` no longer lists whose copies are being purged "
        "after a revocation of their credential, such as a connected source whose account "
        "was disconnected, by name, 100 at most: an assigned source's to every reader of "
        "the namespace, any other's to a namespace admin. A purge that finished leaves "
        "the list; its receipt is in the namespace's audit log.",
    )
    extractor_defaults: list[ExtractorDefault] | None = Field(
        None,
        description="The reference extractors Loom ships, by id and version, sorted by id: "
        "a profile names one as {default: id}.",
    )
    # The facets the namespace's active sources declare, by field, each with the value
    # types they declare it as; empty when none does, null when they could not be read.
    facet_fields: list[FacetFieldDeclared] | None = Field(default_factory=list)
    facet_count_fields_max: int | None = Field(
        None,
        description="The most fields one facet_counts request may count: the setting "
        "knowledge_facet_count_max_fields.",
    )


_ITEMS_DESCRIPTION = (
    f"The things the source reads, each an object with a `type`: "
    f"1-{MAX_ITEMS} for gdrive and github, for linear 1-{MAX_PROJECTS} projects, "
    f"1-{MAX_TEAMS} teams or one workspace, for notion 1-{MAX_PAGE_STORE_IDS} pages and "
    f"databases or one workspace with up to {MAX_NOTION_EXCLUSIONS} exclusions, and "
    f"1-{MAX_SLACK_CHANNELS} for slack; gdrive: "
    f"{{type: folder, id, recursive (default false; subfolders to a depth of "
    f"{MAX_DEPTH}, at most {MAX_WALK_FOLDERS} subfolders per source)}}, "
    f"{{type: file, id}}, "
    f"{{type: shared_drive, id}} (a folder of the same id given beside it adds nothing), "
    f"{{type: filter, any of name_contains (the store matches it at the start of a word in "
    f"the name), kinds (as include), modified_after (YYYY-MM-DD), in (a folder id)}}; "
    f"github: {{type: repository, owner, name (or id `<owner>/<name>` alone), and any of "
    f"ignore_labels, ignore_issue_authors and ignore_comment_authors: lists of at most "
    f"{MAX_IGNORE_ENTRIES} labels or logins of 1 to {MAX_IGNORE_CHARS} characters, compared "
    f"without case, a bot's login matching with or without its [bot] suffix, and pulls "
    f"(default false: true also writes its pull requests, which the installation's "
    f"pull_requests read permission must cover)}}: an issue with an "
    f"ignored label or author is not written, and an ignored commenter's comments are "
    f"left out; an added item replaces the held item of its repository, so send the whole "
    f"held item with the field changed; "
    f"notion: {{type: page | database, id}}, or one {{type: workspace}} (every page and "
    f"data-source row shared with the integration, on a shared source and never beside "
    f"pages or databases) with {{type: exclude_data_source, id (a data source's id or a "
    f"link to it, answered as its dashed id)}} and {{type: exclude_creator, id (a person's "
    f"or an integration's id)}}, which keep out a data source's rows, the pages, databases "
    f"and data sources a creator made, and every page under any of them; "
    f"linear: {{type: project, id (a UUID) or slug_id (the 12 hex characters a project "
    f"link ends with)}}, or {{type: team, id (a UUID) or key (ENG in ENG-12), include}} "
    f"or one {{type: workspace, include}} (every team the credential sees, never beside "
    f"teams), on a shared source and never beside projects, where include lists the data "
    f"sets read, of {', '.join(LINEAR_DATA_SETS)} (default "
    f"{', '.join(LINEAR_DEFAULT_INCLUDE)}; customer_requests on a restricted namespace "
    f"alone); "
    f"slack: {{type: channel, id (C…)}}, and at most one {{type: follow, "
    f"include, exclude}}: lists of at most {MAX_FOLLOW_GLOBS} channel-name patterns of "
    f"a-z, 0-9, -, _, * and ? up to {MAX_GLOB_CHARS} characters, which reads every joined "
    f"public channel whose name an include pattern matches (every one without include) "
    f"and no exclude pattern does, each once a person confirms its notice "
    f"(knowledge.source.update confirm_channels); it counts as one item; and at most one "
    f"{{type: propose, include, exclude}} with the same patterns, at least one include, "
    f"which offers every public channel of the workspace whose name they match for an "
    f"admin to confirm: nothing is joined or read before a person confirms it and adds the "
    f"app; it counts as one item."
)
_LINKS_DESCRIPTION = (
    "Links to folders, files, documents, slides, pages, databases, projects or Slack "
    "channels, read as items (`knowledge.source.parse_links`); an unreadable link refuses "
    "the call (BAD_LINK)."
)


class KnowledgeSourceCrawlSubject(ClosedModel):
    """An explicitly selected Workspace person or group, resolved through Directory."""

    type: Literal["person", "group"] = Field(
        ...,
        description="`person`, or `group`, which the Directory expands to its members.",
    )
    email: str = Field(
        ...,
        max_length=512,
        description="The selected person's address, or a group's primary address.",
    )


class KnowledgeSourceCrawlOptions(ClosedModel):
    """Delegation identity and the complete bounded union of selected people."""

    directory_subject: str = Field(
        ..., max_length=512, description="The delegated Directory reader's address."
    )
    subjects: list[KnowledgeSourceCrawlSubject] = Field(
        ...,
        min_length=1,
        max_length=MAX_PEOPLE,
        description="The people and groups to expand, at most 2000 people in total.",
        fail_fast=True,
    )


class KnowledgeSourceCrawlProof(BaseModel):
    """The read-only delegation proof, without person addresses or credentials."""

    # Each configured subject as a keyed hash of `kind:address`, so the proof names no
    # address.
    subject_hashes: list[str]
    # The read-only scopes the delegation granted.
    read_scopes: list[str]
    # The write scopes the store refused the delegation.
    write_denials: list[str]
    # The eligible people the selection expanded to.
    members: int


MINING_SELECT_VALUES_MAX = 100  # not a setting: the wire contract, per field
MINING_EXCLUDE_RULES_MAX = 20  # not a setting: the wire contract
MINING_EXCLUDE_VALUES_MAX = 100  # not a setting: the wire contract, per rule
_SelectValue = Annotated[str, StringConstraints(min_length=1, max_length=256)]
_SelectValues = Annotated[
    list[_SelectValue], Field(min_length=1, max_length=MINING_SELECT_VALUES_MAX)
]
_FacetValue = Annotated[str, StringConstraints(min_length=1, max_length=FACET_VALUE_CHARS_MAX)]


class KnowledgeSourceMiningSelect(ClosedModel):
    """The containers whose documents are mined, by field: a document is mined only when,
    for every field named, it is in one of the containers listed. Each value is matched
    exactly as the source's documents record it. A field the source's kind does not carry
    is refused (422 `mining_select_field`)."""

    channels: _SelectValues | None = Field(
        None, description="Slack only: channel ids, as the source's items name them (C024BE91L)."
    )
    projects: _SelectValues | None = Field(
        None,
        description="Linear: project names; GitHub: repositories, as owner/name.",
    )
    labels: _SelectValues | None = Field(
        None, description="Linear and GitHub: label names; a document with any of them matches."
    )

    @model_validator(mode="after")
    def _names_a_field(self) -> KnowledgeSourceMiningSelect:
        if all(getattr(self, f) is None for f in type(self).model_fields):
            raise ValueError(
                'select names at least one field; send reset: ["select"] to mine every container'
            )
        return self


class KnowledgeSourceMiningExclusion(ClosedModel):
    """A document holding any of `values` for its facet `facet` is not mined."""

    facet: str = Field(pattern=FACET_FIELD_PATTERN, description="A facet field of the source.")
    values: list[_FacetValue] = Field(
        min_length=1,
        max_length=MINING_EXCLUDE_VALUES_MAX,
        description="Facet values, each matched exactly as stored.",
    )


class KnowledgeSourceMiningOptions(ClosedModel):
    """A source's decision mining options. Only what is sent changes: a field absent or
    null keeps its stored value, a value replaces it (`select` and `exclude` whole), and a
    field named in `reset` goes back to the deployment's default (`daily_budget_usd`,
    `quiet_period_s`) or to none (`select`: every container is mined; `exclude`: nothing is
    excluded). A field both sent and named in `reset` is refused (422
    `mining_reset_conflict`)."""

    daily_budget_usd: float | None = Field(
        None,
        ge=0,
        le=100_000,
        description="USD the source's mining may spend in a UTC day, its model calls and "
        "their lineage checks counted together; a document started under it finishes. Once "
        "spent, the source's documents are queued and mined from the next UTC day, none "
        "dropped. 0 pauses mining; reset takes "
        "knowledge_source_mining_daily_budget_usd.",
    )
    quiet_period_s: int | None = Field(
        None,
        ge=0,
        le=604_800,
        description="Seconds a chat, issue or email thread waits after its last message "
        "before it is mined; reset takes knowledge_mining_quiet_period_seconds.",
    )
    select: KnowledgeSourceMiningSelect | None = Field(
        None, description="Only these containers' documents are mined; unset mines every one."
    )
    exclude: list[KnowledgeSourceMiningExclusion] | None = Field(
        None,
        max_length=MINING_EXCLUDE_RULES_MAX,
        description="Facet rules: a document any rule matches is not mined. The rules apply "
        "from each document's next mining; decisions already mined stay.",
    )
    reset: list[Literal["daily_budget_usd", "quiet_period_s", "select", "exclude"]] = Field(
        default_factory=list,
        max_length=4,
        description="Fields set back to the deployment's default, or to none.",
    )

    @field_validator("exclude")
    @classmethod
    def _no_empty_exclude(
        cls, v: list[KnowledgeSourceMiningExclusion] | None
    ) -> list[KnowledgeSourceMiningExclusion] | None:
        if v is not None and not v:
            raise ValueError('send reset: ["exclude"] to clear the exclusions')
        return v

    def sent(self) -> dict[str, Any]:
        """The fields sent with a value, as stored."""
        return self.model_dump(exclude={"reset"}, exclude_none=True)


_DUPLICATE_REASON = (
    "Why the source is kept beside another registration of the same upstream (a second "
    f"permission path, a segment of its readers), at most {DUPLICATE_REASON_CHARS} "
    "characters, shown by inspect"
)
# A reason as sent, stripped before its length is checked, so blanks are never stored.
_Reason = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=DUPLICATE_REASON_CHARS)
]


_ACK_HASH = (
    "The ack_hash a dry run answered, which acknowledges what the source exposes to every "
    "reader of its collection and the readers it counted: a person's act over HTTP. A "
    "source that needs one is refused without it (422 acknowledgement_required) once every "
    "live process keeps acknowledgements, and with another hash (409 preview_changed)."
)
_UPSTREAM_RIGHTS = (
    "Of a worker, push or table source read by every reader of the namespace: whether its "
    "upstream restricts items per reader (`per_item`, which then needs collection_wide_ack) "
    "or not (`none`). A person's assignment without one is refused (422 "
    "upstream_rights_missing) once every live process keeps declarations. A source running "
    "a mapped spec takes none: it needs collection_wide_ack."
)


class KnowledgeSourceAddInput(PerItemInput, AudienceInput):
    """Register a document source on a namespace, read with a shared credential, the
    caller's connected account, or a delegated Workspace crawl. It names a kind and what
    it reads (items and links, or a config). A namespace admin may with a shared
    credential, and a writer with their own connected account. Access is probed (a check
    of every item, or of the 20 given last, and a listing) before anything is stored; a
    probe that fails stores nothing. A name is refused while documents the sync worker
    wrote for an earlier source of that name are live. A shared credential is stored
    encrypted and never returned; a connected source stores none. A crawl source
    requires current org and namespace administration, and its probe checks the
    delegation, not the items: each sync pass checks the items as each selected
    person. A source of another environment tier than the deployment's (`tier`) needs a
    namespace admin's `tier_override_reason`."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(
        ...,
        description=(
            "The namespace or collection the documents live in; a person's own "
            "(personal-…, single sign-on u-<name>-<hash>, col-me-…, or one claimed at "
            "sign-up) is refused."
        ),
    )
    name: str = Field(
        ...,
        description="Source name: 2-32 lower-case letters, digits, - or _, starting with a "
        "letter; trimmed and lower-cased.",
    )
    kind: str = Field(
        ...,
        description="The source kind: `gdrive` (a shared-folder store), `github` (the issues "
        "of repositories a read-only GitHub App installation reads), `linear` (a project "
        "tracker's project documents, or its teams' issues with their comments, projects, "
        "project updates, project documents and customer requests), `notion` (a page "
        "store's pages and databases), "
        "`recording` (Zoom recording transcripts) or `slack` (public Slack channels, read "
        "with an internal app's bot token). Meet transcripts and notes use `gdrive`.",
    )
    items: list[dict[str, Any]] | None = Field(
        None, max_length=MAX_ITEMS, description=_ITEMS_DESCRIPTION
    )
    links: list[_Link] | None = Field(None, max_length=MAX_ITEMS, description=_LINKS_DESCRIPTION)
    config: dict[str, Any] | None = Field(
        None,
        description="What the source reads in the form that names ids per kind, instead of "
        "items or links; gdrive: {folder_ids: [1-20 folder ids], include: [docs, slides, pdf, "
        "pptx, docx, sheets, xlsx, md, txt, csv, html, audio, video] (default docs, slides, "
        "pdf, pptx; audio and video files are transcribed)}; "
        "linear: {project_ids: [1-20 project ids, "
        "UUIDs]}; notion: {page_ids: [...], database_ids: [...]} (1-20 ids in all); "
        "recording (config only): {provider: zoom, scope: ids|users (default ids), ids: [1-20 "
        "meeting ids] (ids scope), users: [1-500 store user ids or emails] (users scope), "
        "exclude_users: [up to 500] (users scope), backfill_days: 1-3650 (users scope, "
        "default 30), participants_notified: true once the notice in detail.notice was given "
        "to the people whose meetings it reads (never stored), transcripts: all|cloud (default "
        "all: a meeting with no cloud transcript is read from its meeting transcript), "
        "summaries: true to copy the store's summary of each meeting as a machine-authored "
        "document derived from its transcript (default false), transcribe: true to "
        "transcribe from its audio a meeting that still has no transcript once it settled, "
        "by the deployment's speech-to-text service (default false)}; every recording option "
        "goes in config, none in kind_options.",
    )
    include: list[str] | None = Field(
        None,
        description="gdrive with items or links: the file kinds read, of docs, slides, pdf, "
        "pptx, docx, sheets (every tab of a native spreadsheet), xlsx, md, txt, csv, html, "
        "audio and video (transcribed by the deployment's speech-to-text service) (default "
        "docs, slides, pdf, pptx).",
        fail_fast=True,
    )
    credential_mode: Literal["shared", "connected", "crawl"] = Field(
        "shared",
        description=(
            "Use shared credentials, your connected account, or approved Workspace delegation."
        ),
    )
    access: Literal["namespace", "mirrored", "observed"] | None = Field(
        None,
        description="Who reads the copies, fixed at add: `namespace`, every reader of the "
        "namespace; `mirrored`, each copy only the readers its upstream permission list "
        "admits (with a shared credential, gdrive and recording only); or `observed`, each "
        "copy only the presenters whose own connected account's complete listing held it "
        "(with a shared credential, on a kind whose conformance run proves person_listing). "
        "Left out: `namespace`, but `mirrored` for a connected or crawl source or one whose "
        "kind options keep copies for members (private channels or teams with member "
        "access), which refuse `namespace`. A recording source's access follows its "
        "config.audience (`participants` is `mirrored`): send none or the matching one.",
    )
    # The crawl proof and the audit row keep its people only as keyed hashes, and the
    # ledger row nothing of it: a namespace admin reads that row through erasure.export
    # but not the selectors.
    crawl_options: Annotated[KnowledgeSourceCrawlOptions | None, LEDGER_HIDDEN] = Field(
        None,
        description="Crawl only: delegation identity and explicit people or groups; default none.",
    )
    credential: str = Field(
        "",
        description="The source's read-only credential (gdrive: a service account's JSON key, "
        "with the folders shared to the account read-only, or as Editor for `access: "
        "mirrored`, which reads who each file is shared with; github: a GitHub App's "
        "{app_id, installation_id, private_key}, its installation reading issues and "
        "metadata and nothing more; linear: a read-only API key of an account that sees "
        "the projects, or an app's {client_id, client_secret}, whose token Loom mints with "
        "the read scope alone and never stores; notion: an integration token with read content "
        "access, the pages and databases shared to it; recording: a server-to-server app's "
        "{account_id, client_id, client_secret} with read-only "
        "scopes; slack: the bot token (xoxb-…) of an internal app with channels:history and "
        "channels:read, optionally users:read, users:read.email and reactions:read, and no "
        'other scope, bare or as {"bot_token": "xoxb-…"}); stored encrypted, never returned.',
        json_schema_extra=CREDENTIAL,
    )
    mine_decisions: bool | None = Field(
        None,
        description="Shared credential only: whether decisions are mined from the source's "
        "documents, a mirrored or observed source's read only by the people each item's list "
        "admits; null takes the origin's default (reported in `applied`), off for a rolling "
        "gdrive source whatever its origin (reason rolling, no setting). true is refused "
        "(BAD_CONFIG) for a mirrored or observed rolling gdrive source; a native rolling "
        "gdrive source is mined only when sent true with a rolling_days window of at least 4 "
        "days, and its decisions, confirmed or not, and the rows derived from them are purged "
        "with that window. true for a mirrored or observed source answers 503 "
        "rollout_incomplete until every Loom process mines it.",
    )
    mining: KnowledgeSourceMiningOptions | None = Field(
        None,
        description="Shared credential only: the source's decision mining options, its daily "
        "budget, quiet period, the containers mined and the facet rules that exclude "
        "documents, stored as sent and changed later by knowledge.source.update. BAD_CONFIG "
        "with reason `mining` for a source whose documents are never mined; 503 "
        "rollout_incomplete until every Loom process mines with a budget.",
    )
    repo: RepoReference = Field(
        "",
        max_length=256,
        description="A shared source read by the namespace only, never a mirrored one: the "
        "repository the source's documents describe (a repository id, `owner/name` or a "
        "remote URL you read); each document is tagged with it, so the names it writes as "
        "code become anchors there. Default none.",
    )
    kind_options: KnowledgeSourceKindOptions | None = Field(
        default=None,
        description="Shared credential and a native kind only: the kind's options (BAD_CONFIG "
        "with reason `kind_options` for another source, a key the kind does not take, or a "
        "value its option refuses); default each kind's.",
    )
    members_notified: bool = Field(
        False,
        description="slack only: true says the person adding the source posted the notice (the "
        "dry run's `notice`) in each channel; required for a slack source with a channel item "
        "unless dry_run (a follow item reads nothing before each channel's notice is "
        "confirmed), recorded in the audit log with the caller and time.",
    )
    backfill_days: int | None = Field(
        None,
        ge=0,
        le=MAX_BACKFILL_DAYS,
        description="slack only: how many days before each channel is added its threads are "
        "also read, 0-3,650; default 30; used for channels added later, and changed with "
        "knowledge.source.update. Above 365 it waits until every Loom process knows the "
        "bound (503 until then). A thread is read when its first message is inside the "
        "window; one started earlier is never read, even when people reply to it later.",
    )
    retention: SourceRetentionInput | None = Field(
        None,
        description="Shared credential only: retention in force before the source's first "
        "sync pass; default none.",
    )
    rules: list[RuleInput] | None = Field(
        None,
        max_length=MAX_RULE_CHANGES,
        description="Shared credential only: exclusion rules in force before the source's "
        "first sync pass, at most 20; a document rule is refused (a new source holds no "
        "document yet); default none.",
    )
    recording_links: bool = Field(
        default=False,
        description="Recording source only: whether citations of its transcripts carry the "
        "meeting's Zoom share link with no passcode; default false. The dashboard's form "
        "sends true.",
    )
    description: CardDescriptionField = None
    tags: CardTagsField = None
    item_descriptions: ItemDescriptionsField = None
    item_tags: ItemTagsField = None
    authority: AuthorityField = None
    archived_on: ArchivedOnField = None
    preferred_sources: PreferredSourcesField = None
    rate_budget: KnowledgeSourceRateBudget | None = Field(
        None,
        description="Namespace admins only: the source's declared upstream rate; refused for "
        "a crawl source. Default none: each request runs at its documented rate.",
    )
    discover_org_wide: bool | None = Field(
        None, description=_DISCOVER_ORG_WIDE + "; default false."
    )
    profile: SourceProfile | None = Field(
        None,
        description=_PROFILE_IN + " Checked before the source is stored: a refused profile "
        "stores no source. With dry_run it is checked and nothing is stored.",
    )
    tier: Tier | None = Field(
        None,
        description="The source's environment tier: production, staging or development. "
        "Left out, the source takes the deployment's tier. A tier other than the "
        "deployment's is refused (422 tier_mismatch) without an override reason from a "
        "namespace admin.",
    )
    tier_override_reason: str | None = Field(
        None, min_length=1, max_length=REASON_CHARS, description=_TIER_OVERRIDE_REASON
    )
    duplicate_reason: _Reason | None = Field(
        None,
        min_length=1,
        description=_DUPLICATE_REASON + ". Shared credential only; default none.",
    )
    collection_wide_ack: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description=_ACK_HASH + " Shared credential only: a connected or crawl add, which "
        "is mirrored, is refused 422 nothing_to_acknowledge. A shared `notion` add that "
        "sends neither it nor `access: observed` is refused 422 permission_path_missing, "
        "which lists the offered paths in `paths`.",
    )
    dry_run: bool = Field(
        False,
        description="Probe and write nothing. The answer offers the Who reads paths "
        "(`paths`) and, where one needs the acknowledgement, the exposure, the reader count "
        "and the ack_hash to send as collection_wide_ack.",
    )


# The code of the warning an add answers when an active registration of its source's
# upstream tenant exists anywhere in the org.
ALREADY_REGISTERED: Final = "already_registered"


class KnowledgeSourceRegistration(BaseModel):
    """Another active registration of a source's upstream tenant, in a namespace the
    caller reads."""

    namespace: str
    name: str


class KnowledgeSourceWarning(BaseModel):
    """Something the add stored the source despite."""

    code: Literal["already_registered"] = Field(
        description="already_registered: an active registration of the same upstream "
        "tenant exists in the org, under this credential or another."
    )
    message: str = Field(
        description="What the warning says, naming no namespace the caller does not read."
    )
    registrations: list[KnowledgeSourceRegistration] = Field(
        default_factory=list,
        description="The other registrations in namespaces the caller reads.",
    )
    hidden: int = Field(
        0,
        description="The other registrations in namespaces the caller does not read, "
        "counted and never named.",
    )


class KnowledgeSourceOverlap(BaseModel):
    """The items a source and another registration of its upstream tenant both hold, as
    the source's last pass counted them."""

    # The other registration's namespace and name; both '' for one in a namespace the
    # caller does not read, shown as "another registration (an org admin can see where)".
    namespace: str = ""
    name: str = ""
    # The item addresses both hold copies of.
    items: int = 0


class KnowledgeSourceAddOutput(AudienceEcho):
    # Crawl only: checked scope and keyed-subject proof; None for another credential mode.
    crawl_proof: KnowledgeSourceCrawlProof | None = None
    # The registered source's name, normalised.
    name: str
    # The source kind, normalised.
    kind: str
    # The namespace the source was registered on.
    namespace: str
    # The items as stored; [] for a recording source.
    items: list[dict[str, Any]] = Field(default_factory=list)
    # The file kinds a gdrive source reads; [] for another kind.
    include: list[str] = Field(default_factory=list)
    # The config in the form that names ids per kind, or {} when an item has no place in it.
    config: dict[str, Any] = Field(default_factory=dict)
    # What the probe with the credential found.
    probe: KnowledgeSourceProbe = Field(default_factory=KnowledgeSourceProbe)
    # True when the call only probed.
    dry_run: bool = False
    # Who reads the source's copies; None from a build that does not state it.
    access_rule: KnowledgeSourceAccessRule | None = None
    # The repository id the source's documents are tagged `repo:<id>` with; '' none.
    repo: str = ""
    kind_options: KnowledgeSourceKindOptions | None = Field(default=None, description=_KIND_OPTIONS)
    author_tag_types: list[str] | None = Field(default=None, description=_AUTHOR_TAG_TYPES)
    # Slack only: each channel with its name and status; a real add also says when
    # reading started and its read floor. [] for other kinds.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack only: how many days before each channel is added its threads are also read;
    # None for other kinds.
    backfill_days: int | None = None
    notice: str = Field(
        default="",
        description="The notice to give before members_notified (slack) or "
        "participants_notified (recording read by scope) is sent: for slack, posted in each "
        "channel, it says what Loom reads, who can see it, how long it is kept and how to "
        "exclude a thread; for a recording source, it goes to the people whose meetings it "
        "reads; '' for other kinds and an id-list recording source, and when it could not be "
        "built.",
    )
    recording_links: bool = Field(default=False, description=_RECORDING_LINKS)
    card: SourceCardSummary | None = Field(default=None, description=_CARD_ADDED)
    profile: ProfileAnswer | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The link profile stored with the source; left out when none was sent, "
        "when the call only probed, and when the source was stored but its profile could "
        "not be (`degraded` names profile_not_stored; knowledge.source.update applies it).",
    )
    transcription: KnowledgeSourceTranscription | None = Field(
        default=None, description=f"A dry run's {_TRANSCRIPTION} Null on an add that stores."
    )
    transcription_unread: bool = Field(
        default=False, description=f"On a dry run, true when {_TRANSCRIPTION_UNREAD}"
    )
    tier_check: TierCheckView | None = Field(
        default=None,
        description="The source's tier against this deployment's: unchecked, inherited, "
        "match or override.",
    )
    applied: list[Applied] = Field(
        default_factory=list,
        description="What the add stored that the call did not ask for: the default it "
        "took, a `mine_decisions` entry with the switch stored (`served`) and the setting "
        "that chose it, or for a rolling source reason `rolling` with no setting; and an "
        "acknowledgement left due, `collection_wide_ack` with reason acknowledgement_due, "
        "when the source was added by a bot, a service token or over MCP, or before every "
        "live process keeps acknowledgements.",
    )
    mining_origin: str = Field(
        default="",
        description="What the source's documents are mined as (meeting, chat, email, issue or "
        "document); '' for a source whose documents are never mined.",
    )
    warnings: list[KnowledgeSourceWarning] = Field(
        default_factory=list,
        description="What the add stored the source despite, a dry run's included: "
        "already_registered when an active registration of the same upstream tenant "
        "exists in the org. [] for none.",
    )
    paths: list[KnowledgeSourcePathOffer] | None = Field(
        default=None,
        description="A dry run's Who reads offers, each an `access` value the add takes, "
        "offered once every live process stores it; null for a source whose credential "
        "mode or options set who reads it, and on an add that stores.",
    )
    exposure: KnowledgeSourceExposure | None = Field(
        default=None,
        description="A dry run's summary of what the source exposes, when an offer, or "
        "the source as the add would store it, needs the acknowledgement; null otherwise.",
    )
    reader_count: int | None = Field(
        default=None,
        description="With `exposure`: the people the collection's grants, and its "
        "ancestors', admit, each group counted through its members.",
    )
    ack_hash: str = Field(
        default="",
        description="With `exposure`: send it as collection_wide_ack to add the source "
        "collection-wide, whichever path the dry run was sent with; '' otherwise.",
    )


class KnowledgeSourceGroupEvidence(BaseModel):
    """Where a source's group entries find their members."""

    mode: Literal["source", "org"] = Field(
        description="source: the groups the source itself reads; org: the org identity "
        "source's, matched by the directory's stable group id. org widens who reads the "
        "source's copies to the members the directory holds."
    )
    authoritative_directory: bool = Field(
        False,
        description="With org: a group entry also matches a directory group by one of its "
        "addresses, for a source whose upstream names groups by the directory's addresses.",
    )


class KnowledgeSourceEvidenceGroup(BaseModel):
    # The group entry the source's access lists name.
    entry: str
    # The directory group it matches.
    group_id: str
    # `id`: by the directory's stable group id; `email`: by one of the group's addresses.
    matched_by: Literal["id", "email"]
    # The source's copies whose list names the entry.
    items: int
    # The members the directory holds for the group.
    members: int
    # Of those, the members the source's own evidence for the entry does not hold.
    added: int


class KnowledgeSourceGroupEvidencePreview(BaseModel):
    mode: Literal["source", "org"]
    authoritative_directory: bool
    # The org's designated identity source, as namespace and name; null when none is.
    identity_source: list[str] | None = None
    # With org: each match of a group entry the source's copies name with a directory
    # group, the most named first, at most 100 of `groups_matched`.
    groups: list[KnowledgeSourceEvidenceGroup] = Field(default_factory=list)
    # With org: how many such matches there are, all of which the confirm admits, those
    # past `groups` included: an entry matching two groups, or a group two entries match,
    # counts once per match.
    groups_matched: int = 0
    # What a confirm sends as preview_sha256.
    preview_sha256: str


class KnowledgeSourceGroupEvidenceShown(BaseModel):
    """Where a source's group entries find their members, as stored."""

    mode: Literal["source", "org"]
    authoritative_directory: bool = False
    # With org, answered to the namespace's admin: the org's designated identity source as
    # namespace and name, null when none is (every group entry then admits nobody) and to
    # any other caller, and when its last complete turn started, ISO UTC, '' before the
    # first.
    identity_source: list[str] | None = None
    identity_read_at: str = ""


_UnfurlHost = Annotated[str, Field(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9.\-\[\]:]+$")]
_KeyPattern = Annotated[str, Field(min_length=1, max_length=KEY_PATTERN_CHARS)]


class UnfurlInput(ClosedModel):
    """A source's unfurl option, whole: an update replaces the stored one."""

    hosts: list[_UnfurlHost] = Field(
        max_length=UNFURL_HOSTS_MAX,
        description="The hosts whose pages a link in this source's items is quoted from: "
        "exact host names or IP literals, with no scheme, port, path or wildcard; under "
        "outbound_hosts_mode=enforce, each on the deployment's outbound host allowlist. [] "
        "turns unfurl off.",
    )
    per_item: int | None = Field(
        default=None,
        ge=0,
        le=20,
        description="Links quoted per item; null takes LOOM_KNOWLEDGE_UNFURL_LINKS_PER_ITEM_MAX, "
        "and a value above it is refused.",
    )
    timeout_s: int | None = Field(
        default=None,
        ge=1,
        le=30,
        description="Seconds the fetches of one item may take together; null takes "
        "LOOM_KNOWLEDGE_UNFURL_TIMEOUT_S, and a value above it is refused.",
    )
    max_chars: int | None = Field(
        default=None,
        ge=1_000,
        le=100_000,
        description="Characters kept per quoted page; null takes LOOM_KNOWLEDGE_UNFURL_MAX_CHARS, "
        "and a value above it is refused.",
    )
    key_patterns: list[_KeyPattern] = Field(
        default_factory=list,
        max_length=KEY_PATTERNS_MAX,
        description="RE2 patterns: a link one matches may carry a key, and is never requested.",
    )


class KnowledgeSourceUpdateInput(PerItemInput, AudienceInput):
    """Add items to a registered document source or remove them, change a gdrive source's file
    kinds, patch a source's decision mining options (`mining`: daily budget, quiet period,
    selection and exclusions; sent with no other change but, for a source assigned to a
    worker subject or a mirrored or observed source, `mine_decisions`), turn its decision
    mining on or off (`mine_decisions`; for a source assigned to a worker subject or a
    mirrored or observed source, sent with no other change but `mining`), a
    recording source's recording links (`recording_links`, turned on with `confirm`), or a
    Slack source's opt-out reaction (`optout_reaction`, set with `confirm`) and backfill
    window (`backfill_days`: a wider one is read over the next sync passes, a narrower one
    removes nothing, and one over 365 days answers 503 until every Loom process knows the
    bound). A Slack source's follow item is set or replaced by a follow item in `add_items`
    and removed by one in `remove_items`, with no attestation; `confirm_channels`, with
    `members_notified` and nothing else, starts reading the follow item's channels that wait
    for their notice. A namespace admin may for a shared source, and its owner, with writer,
    for a connected one. The added items are probed with the source's credential or its
    owner's connection (every one, or the 20 given last) before anything is stored, and a
    changed `include` probes the file items the source keeps; a probe that fails stores
    nothing. Removing every item is refused: remove the source instead. A crawl update
    requires org and namespace administration and reapproves its exact selectors, items and
    credential for a fresh generation; it probes the delegation, not the items, which each
    sync pass checks as each selected person. `paused` pauses or resumes a source. A native
    source takes it alone, from a namespace admin (and for a crawl source its current
    operator): a paused one starts no sync turn, probe, backfill or live read, a live search
    or fresh read of it answering `unavailable`. A turn already running ends, a pass that
    read the registry before the pause may still ask, and an act that names the source (an
    item update's probe, `check`, `push_configure`, a rotation's probe) and a speaker
    erasure's preview still call its upstream. Its copies are served as their clocks allow:
    a mirrored source's are withheld once its last listing is older than
    `knowledge_source_acl_stale_seconds` (`copies` `withheld_after_acl_bound`), and a
    namespace source's follow its card's `deletion_lag_action`. A request or change
    notification meanwhile waits for the source's first sync after the resume, which goes on
    from its stored cursor. Beside `paused`, a worker source takes only its card and its
    secret policy and allow patterns (`secret_policy`, `secret_allow_patterns`), and one
    assigned to a worker subject also `rate_budget`, `discover_org_wide`, `group_evidence`,
    `profile`, which each copy takes when it is next written, and, where it is mirrored,
    `reads_as`. A source worker's registration is paused or resumed by its owner, with
    writer, or by a namespace admin, and a source assigned to a worker subject by the
    subject that assigned it (SOURCE_MANAGED_BY_REGISTRANT for anyone else), whose resume
    also needs admin and who alone, as a namespace admin, sets its `discover_org_wide` and
    `group_evidence`. The card fields (`description`, `tags`, `item_descriptions`,
    `item_tags`, `authority`, `examples`) set the source's card, of any kind, for a
    namespace admin, sent with no other change; a text that instructs agents or links to
    another origin, or a tag Loom sets itself, is refused and nothing is written. Changed
    `examples` are run at once, as a plain reader of the namespace, and the catalogue card
    shows the outcome. `modes`, `lag_bounds` and `terms` set the source's contract the same
    way, as card fields: a rung whose words the source has not proven, or above what its
    terms allow, is refused naming why (BAD_CONFIG `rung_unproven`, `terms_ceiling`),
    `delegated` is refused as not built (`mode_not_built`), and a bound or terms looser than
    the spec's are refused. `rate_budget` sets the source's declared upstream rate, for a
    namespace admin, and for a connected source its owner, sent with no other change but
    `paused` on a source assigned to a worker subject. `reads_as` maps bot identity labels
    to the principals a mirrored source's lists name, for a namespace admin, sent with no
    other change but `dry_run` or `preview_sha256`; the answer names each label no active
    bot of the org declares (`labels_without_bot`). A mapping names a service identity, a
    shared identity or a group, never a person: a `user:` target it adds that Loom knows as
    a person (a verified email or alias of an account) answers 422 VALIDATION_FAILED
    `reads_as_person`, since a bot reads as a person only through that person's consented
    delegation. A mapping that adds a target widens who reads the copies: `dry_run` answers,
    per label and target, the copies whose list names it (`reads_as_preview`) and the
    `preview_sha256` that confirms it; the change without that hash answers 409
    PRECONDITION_FAILED `preview_required`, and with one that no longer matches it
    `preview_changed`. A change that only removes targets needs none. `recheck_after_s`
    sets, for a namespace admin and sent with no other change, the age of a per-item copy's
    access list past which a read asks the source live before serving the copy, and
    withholds it when the source gives no answer.
    `audience_admission` enrols bots on a source read per item and binds each to the group
    audiences it may read the source's copies under, for a namespace admin's own act over
    HTTP (refused over MCP), sent with no other change but `dry_run` or `preview_sha256`;
    it replaces every enrolment the source holds, and [] clears them. A binding names a
    private conversation a chat source of the collection holds, or `host_enforced`, and
    an active accountable person, the caller by default: one that names neither answers
    422 VALIDATION_FAILED `binding_incomplete`, as does an accountable person who is not an
    active Loom person, and a conversation its source reports public, joinable or a group
    conversation answers `conversation_not_private`. `dry_run` answers, per binding, the
    group's members, the copies every member and the accountable person read, and per bot
    what its writes cost after an admitted read, with the `preview_sha256` a binding that
    adds needs (409 PRECONDITION_FAILED `preview_required`, `preview_changed`)."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    add_items: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description="Items to add, of the forms add takes; one of the same type and id "
        "replaces the stored one, and a folder of the id of a shared drive the source keeps "
        "or is given adds nothing.",
    )
    add_links: list[_Link] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description=(
            "Links to add, read as items; a link to something the source holds names it as "
            "held (a recursive folder, a drive at its root), and an add_items entry for the "
            "same thing wins."
        ),
    )
    remove_items: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description=(
            "Items to remove, matched by type and id (a filter by its fields); a folder "
            "entry also removes a shared drive of the same id the source holds. One the "
            "source does not hold is refused (BAD_CONFIG), so a retry after a timeout "
            "inspects the source first."
        ),
    )
    remove_links: list[_Link] = Field(
        default_factory=list,
        max_length=MAX_ITEMS,
        description=(
            "Links to remove, read as items; a folder link also removes a shared drive of "
            "the same id the source holds."
        ),
    )
    # The crawl proof and the audit row keep its people only as keyed hashes, and the
    # ledger row nothing of it: a namespace admin reads that row through erasure.export
    # but not the selectors.
    crawl_options: Annotated[KnowledgeSourceCrawlOptions | None, LEDGER_HIDDEN] = Field(
        None,
        description="Crawl only: replace the explicit delegation selectors; default unchanged.",
    )
    include: list[str] | None = Field(
        None,
        description="gdrive only: the file kinds read, of docs, slides, pdf, pptx, docx, "
        "sheets, xlsx, md, txt, csv, html, audio, video, replacing the stored ones; default "
        "unchanged.",
        fail_fast=True,
    )
    config: dict[str, Any] | None = Field(
        default=None,
        description="Recording only: the whole config, replacing the stored one and checked "
        "as on add (scope, ids, users, exclude_users, backfill_days, participants_notified, "
        "transcripts, summaries, transcribe); default unchanged.",
    )
    mine_decisions: bool | None = Field(
        None,
        description="Whether decisions are mined from the source's documents: a native "
        "source, one assigned to a worker (mapped, table and push sources included), and a "
        "mirrored or observed source, whose decisions only the people each item's list admits "
        "read. A person's connected account is never mined. Default unchanged; false stops "
        "mining from the next document and leaves the decisions already mined; true is "
        "refused (BAD_CONFIG) for a person's connected account, a mirrored or observed "
        "rolling gdrive source, and a mirrored source assigned to a worker whose terms in "
        "force bound how long its copies are kept. A native rolling gdrive source is mined "
        "only once true is sent for it, with a rolling_days window of at least 4 days: its "
        "decisions, confirmed or not, and the rows derived from them are purged with the "
        "window. For a source "
        "assigned to a worker, or a mirrored or observed one, it is sent with no other change "
        "but `mining`, by a namespace admin, and answers 503 rollout_incomplete until every "
        "Loom process mines it.",
    )
    mining: KnowledgeSourceMiningOptions | None = Field(
        None,
        description="The source's decision mining options: its daily budget, quiet period, "
        "the containers mined and the facet rules that exclude documents. Only the fields "
        "sent change. Sent with no other change but `mine_decisions` on a source assigned to "
        "a worker or a mirrored or observed source, by a namespace admin, for a source that "
        "may mine (BAD_CONFIG otherwise); "
        "503 rollout_incomplete until every Loom process mines with a budget. A changed "
        "selection or exclusion judges again, at their next mining, the documents the old "
        "ones left out.",
    )
    paused: bool | None = Field(
        None,
        description="true pauses the source's sync and false resumes it; default unchanged. "
        "Sent with no other change, beside `rate_budget` only for a source assigned to a "
        "worker subject: beside another change of a native source it is BAD_CONFIG "
        "`paused_alone`, or the other change's own reason when that change is one set alone.",
    )
    repo: OptionalRepoReference = Field(
        None,
        max_length=256,
        description="Shared source only: the repository its documents describe, as add takes "
        "it; '' clears it and None keeps it. Its live documents are tagged again over the "
        "next sync passes, their text untouched.",
    )
    kind_options: KnowledgeSourceKindOptions | None = Field(
        default=None,
        description="Shared source of a native kind only: the options to set, each null or "
        "absent kept as stored (BAD_CONFIG with reason `kind_options` for another source, a "
        "key the kind does not take, or a value its option refuses); default unchanged.",
    )
    members_notified: bool | None = Field(
        None,
        description="slack only: true says the caller posted the notice in each channel "
        "added, read again or confirmed, or in every channel when backfill_days widens the "
        "window; required with channels in add_items or add_links, read_again, "
        "confirm_channels or a wider backfill_days on a slack source (without it the call "
        "checks the channels and answers the notice, writing nothing), recorded in the audit "
        "log, and refused on MCP: a person gives it.",
    )
    backfill_days: int | None = Field(
        None,
        ge=0,
        le=MAX_BACKFILL_DAYS,
        description="slack only: a new backfill window, 0-3,650 days, default unchanged; a "
        "wider one needs members_notified.",
    )
    read_again: list[str] = Field(
        default_factory=list,
        max_length=MAX_SLACK_CHANNELS,
        description="slack only: channel ids the source holds to check and read again from "
        "now, each with its backfill_days before; after a channel turned private, was shared, "
        "deleted, archived or the app was removed. Needs members_notified.",
    )
    confirm_channels: list[str] = Field(
        default_factory=list,
        max_length=MAX_CONFIRM_CHANNELS,
        description="slack only: ids of the follow item's channels waiting for their notice "
        "(follow pending_notice) to start reading, after a person posted the source's notice "
        "in each; needs members_notified true and no other change in the call; a channel "
        "that no longer waits refuses the call (not_pending, naming it in detail.channels). "
        "Recorded in the audit log, and refused on MCP: a person gives it.",
    )
    expected_notice_sha256: str = Field(
        default="",
        max_length=64,
        description="With confirm_channels: the SHA-256 hex of the notice the person posted; "
        "a different current notice refuses the call (notice_changed) with the new text. '' "
        "checks nothing.",
    )
    optout_reaction: str | None = Field(
        None,
        max_length=100,
        description="slack only: an emoji name; a thread whose first message carries it from "
        "anyone is not read, and removed with its decisions if stored; an unthreaded message "
        "that carries it is left out of its day. A new non-empty name needs confirm = the "
        "source name. '' clears it; default unchanged. Needs the reactions:read scope. A "
        "non-empty name is refused on MCP: a person sets it.",
    )
    recording_links: bool | None = Field(
        default=None,
        description="Recording source only: whether citations of its transcripts carry the "
        "recording's Zoom share link with no passcode; default unchanged. Turning it on needs "
        "confirm equal to the source's name and adds links over the next sync passes; "
        "turning it off stops serving them at once.",
    )
    confirm: str = Field(
        default="",
        max_length=200,
        description="The source's name, to confirm a change that exposes or lets content "
        "back in (turning recording links on), or to set a Slack source's `optout_reaction`.",
    )
    description: CardDescriptionField = None
    tags: CardTagsField = None
    item_descriptions: ItemDescriptionsField = None
    item_tags: ItemTagsField = None
    authority: AuthorityField = None
    examples: ExamplesField = None
    archived_on: ArchivedOnField = None
    preferred_sources: PreferredSourcesField = None
    modes: ModesField = None
    lag_bounds: LagBoundsField = None
    terms: TermsField = None
    deletion_lag_action: DeletionLagActionField = None
    rate_budget: KnowledgeSourceRateBudget | None = Field(
        None,
        description="Namespace admins only, and for a connected source its owner, sent with "
        "no other change (beside `paused` for a source assigned to a worker): the source's "
        "declared upstream rate; {} clears it, null leaves it as stored. Refused for a "
        "crawl source.",
    )
    secret_policy: Literal["", "redact", "hold", "refuse"] | None = Field(
        None,
        description="Namespace admins only, sent with no other change but "
        "`secret_allow_patterns`, `exclude_authors` and `bot_threads`: what the source's "
        "document writes do with a credential-shaped value. redact masks it, hold keeps it "
        "out of search and fetch behind a placeholder, refuse stores no such document; '' "
        "uses the deployment default (`knowledge_secret_policy_default`); null leaves it as "
        "stored.",
    )
    secret_allow_patterns: (
        list[Annotated[str, Field(min_length=1, max_length=ALLOW_PATTERN_CHARS_MAX)]] | None
    ) = Field(
        None,
        max_length=ALLOW_PATTERNS_MAX,
        description="Namespace admins only, sent with no other change but `secret_policy`, "
        "`exclude_authors` and `bot_threads`: RE2 patterns of identifiers that look like "
        "credentials and are not; a detected value a pattern matches whole is kept as "
        "written. [] clears them; null leaves them as stored.",
    )
    exclude_authors: list[Annotated[str, Field(pattern=EXCLUDE_AUTHOR_RE.pattern)]] | None = Field(
        None,
        max_length=EXCLUDE_AUTHORS_MAX,
        description="Namespace admins only, for a chat source, sent with no other change but "
        "`secret_policy`, `secret_allow_patterns` and `bot_threads`: the member and bot ids "
        "whose messages the source leaves out of its copies, and `answer_app` for posts "
        "marked `loom_answer` (the default). [] keeps every message from the next pass; null "
        "leaves it as stored.",
    )
    bot_threads: KnowledgeSourceBotThreads | None = Field(
        None,
        description="Namespace admins only, for a chat source, sent with no other change but "
        "`secret_policy`, `secret_allow_patterns` and `exclude_authors`: whether the source "
        "leaves out the threads no person wrote in, and the channels, channel name prefixes "
        "and authors whose such threads it keeps. It replaces the stored rule, which is off "
        "by default, from the next pass; null leaves it as stored.",
    )
    discover_org_wide: bool | None = Field(
        None, description=_DISCOVER_ORG_WIDE + "; null leaves it as stored."
    )
    profile: SourceProfile | None = Field(
        None, description=_PROFILE_IN + " Sent with no other change."
    )
    reads_as: dict[str, Annotated[list[str], Field(max_length=READS_AS_MAX_PRINCIPALS)]] | None = (
        Field(
            None,
            max_length=READS_AS_MAX_LABELS,
            fail_fast=True,
            description=_READS_AS + ", sent with no other change but dry_run or preview_sha256; "
            "{} clears it and null leaves it as stored.",
        )
    )
    dry_run: bool = Field(
        False,
        description="With reads_as: answer reads_as_preview and the preview_sha256 that "
        "confirms the mapping; with group_evidence: answer what the change admits and its "
        "preview_sha256; with audience_admission: answer what each binding admits, each "
        "bot's write cost and the preview_sha256; with profile: preview the change over up "
        "to 200 stored items; "
        "alone, on a source read by every reader of its collection that needs an "
        "acknowledgement: answer its exposure, reader count and the ack_hash that renews "
        "it as collection_wide_ack; with a github source's private_repositories_attested "
        "and its item changes alone: answer the probe and, when the attestation makes the "
        "source need an acknowledgement, the exposure, reader count and ack_hash its "
        "confirm sends. Each writes nothing.",
    )
    collection_wide_ack: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="Namespace admins only, sent with no other change: "
        + _ACK_HASH
        + " It acknowledges or renews the source as it stands, at the reader count its "
        "collection has now. Beside a github source's private_repositories_attested and its "
        "item changes alone, it acknowledges the source as that update leaves it, which a "
        "source that read public repositories alone needs; such an update from anyone else "
        "stores the source withheld.",
    )
    upstream_rights: Literal["per_item", "none"] | None = Field(
        default=None,
        description="Namespace admins only, sent with no other change but "
        "collection_wide_ack, on a source assigned to a worker: "
        + _UPSTREAM_RIGHTS[0].lower()
        + _UPSTREAM_RIGHTS[1:]
        + " Either value is taken only from a person over HTTP (403 person_only).",
    )
    group_evidence: KnowledgeSourceGroupEvidence | None = Field(
        None,
        description="Namespace admins only, and on a crawl source one who also holds "
        "org_admin, and on a source assigned to a worker the subject that assigned it; sent "
        "with no other change but dry_run and preview_sha256: where the source's group "
        "entries find their members. A change to org, or to an authoritative directory, "
        "widens who reads the source's copies and needs the preview_sha256 of its dry run; "
        "null leaves it as stored.",
    )
    preview_sha256: str = Field(
        "",
        pattern=r"^([0-9a-f]{64})?$",
        description="With reads_as: the preview_sha256 of the dry run of this mapping, "
        "required when it adds a target; it holds while the source and the mapping sent are "
        "unchanged. With group_evidence, when it widens: the preview_sha256 of its dry run, "
        "which holds while the source's version and the org's designated identity source "
        "are unchanged. With audience_admission, when it adds a binding: the preview_sha256 "
        "of its dry run, which holds while the source and the enrolments sent are unchanged.",
    )
    audience_admission: list[KnowledgeSourceAudienceEnrolment] | None = Field(
        None,
        max_length=MAX_BOTS,
        description="Namespace admins only, by their own act over HTTP, on a source whose "
        "copies are read per item; sent with no other change but dry_run and "
        "preview_sha256: the bots enrolled on the source, each with the group audiences it "
        "reads the source's copies under. It replaces the stored enrolments; [] clears them "
        "and null leaves them as stored. A binding that adds needs the preview_sha256 of its "
        "dry run.",
    )
    recheck_after_s: int | None = Field(
        None,
        ge=0,
        description="Namespace admins only, sent with no other change, on a shared or "
        "connected source whose copies are read per item: seconds after a copy's access "
        "list was read past which it is rechecked live before it is served, and withheld "
        "when the source gives no answer; at most LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS. "
        "0 turns it off; null leaves it as stored.",
    )
    duplicate_reason: _Reason | None = Field(
        None,
        description="Namespace admins only, sent with no other change, on a source holding "
        f"its own credential: {_DUPLICATE_REASON[0].lower()}{_DUPLICATE_REASON[1:]}. '' clears "
        "it; null leaves it as stored.",
    )
    mailboxes: list[str] | None = Field(
        None,
        max_length=MAILBOXES_MAX,
        description="Of a mail source, a card field: " + _MAILBOXES,
    )
    mailbox_attestations: list[KnowledgeSourceMailboxAttestation] | None = Field(
        None,
        max_length=MAILBOXES_MAX,
        description="Of a mail source, a card field: " + _ATTESTATIONS,
        fail_fast=True,
    )
    mailbox_credential_ack: bool | None = Field(
        None, description="Of a mail source, a card field: " + _CREDENTIAL_ACK
    )
    external_senders: ExternalSenders | None = Field(
        None, description="Of a mail source, a card field: " + _EXTERNAL_SENDERS
    )
    sender_exclusions: list[SenderExclusion] | None = Field(
        None,
        max_length=SENDER_EXCLUSIONS_MAX,
        description="Of a mail source, a card field: " + _SENDER_EXCLUSIONS,
    )
    automated_senders: AutomatedSenders | None = Field(
        None, description="Of a mail source, a card field: " + _AUTOMATED_SENDERS
    )
    attachment_names: AttachmentNames | None = Field(
        None, description="Of a mail source, a card field: " + _ATTACHMENT_NAMES
    )
    derivation: Literal["cancel", "resume"] | None = Field(
        None,
        description="Cancel the re-derivation of the source's stored items that a profile "
        "apply started, or resume a cancelled one; a namespace admin's, sent with no other "
        "change.",
    )
    tier: Literal["", "production", "staging", "development"] | None = Field(
        None,
        description="Namespace admins only, sent with no other change: the source's "
        "environment tier, '' to take the deployment's; null leaves it as stored. A tier "
        "other than the deployment's with no override for the pair is stored, and the "
        "source does not sync until its tier matches (`tier_check` mismatch).",
    )
    tier_override_reason: str | None = Field(
        None, min_length=1, max_length=REASON_CHARS, description=_TIER_OVERRIDE_REASON
    )
    unfurl: UnfurlInput | None = Field(
        None,
        json_schema_extra=MCP_HIDDEN,
        description="Namespace admins only, sent with no other change, on a source Loom syncs "
        "into its namespace or one assigned to a worker: quote the pages that links in the "
        "source's items point to, from the listed hosts only, after each item's text, as "
        "external text. Replaces the stored option whole; hosts [] turns it off; null leaves "
        "it as stored. Applies to each item the next time it changes.",
    )
    disclosure: Literal["declassify_role", "off"] | None = Field(
        None,
        description="Namespace admins only, on a mirrored source, sent with no other change: "
        "whether a person who holds the declassify role on this collection and is on an "
        "item's list may publish a row drawn from the source's items to readers the list "
        "leaves out (declassify_role), or nobody may (off); null leaves it as stored.",
    )


# Why a user target the source already maps admits nothing: Loom knows it as a person
# (`reads_as_person`), or its lookup failed (`unchecked`) and it admits nothing until a
# lookup answers.
ReadsAsRefusal = Literal["reads_as_person", "unchecked"]


class ReadsAsTarget(BaseModel):
    # A principal the label maps to: user:<email> or group:<name>.
    target: str
    # The source's copies whose access list names the target, as of the dry run; a bot
    # declaring the label reads those whose list is current, and through a group only
    # while the source's members row of that group is current and not deleted, which the
    # dry run does not read: the source's next read of the group can change it. 0 for a
    # refused target; None when the copies were not counted, since the source's mirror
    # holds more of them than one dry run reads.
    items: int | None
    # Why a user the source already maps admits nothing: `reads_as_person` for one Loom now
    # knows as a person, `unchecked` for one whose lookup failed. Left out for a group, and
    # for a user that admits the copies counted.
    refused: ReadsAsRefusal | None = None

    @model_serializer(mode="wrap")
    def _omit_unrefused(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), ("refused",))


class ReadsAsLabel(BaseModel):
    # A bot identity label of the mapping.
    label: str
    # Each principal it maps to, with the copies whose list names it.
    targets: list[ReadsAsTarget]


class KnowledgeSourceUpdateOutput(AudienceEcho):
    # Crawl only: checked scope and keyed-subject proof; None for another credential mode.
    crawl_proof: KnowledgeSourceCrawlProof | None = None
    # A dry run sent alone on a source that needs an acknowledgement: what the source
    # exposes, the people its collection's grants admit now, and the hash to send as
    # collection_wide_ack; null, null and '' otherwise.
    exposure: KnowledgeSourceExposure | None = None
    reader_count: int | None = None
    ack_hash: str = ""
    # The source updated.
    name: str
    # The source's items as now stored; a Slack source's channel items as its channels are
    # shown; on a request narrowed to an audience no team item of a mirrored tracker source.
    items: list[dict[str, Any]] = Field(default_factory=list)
    # The file kinds a gdrive source reads; [] for another kind.
    include: list[str] = Field(default_factory=list)
    # The config in the form that names ids per kind, or {} when an item has no place in it;
    # on a request narrowed to an audience a recording source's people only as the call sent
    # them.
    config: dict[str, Any] = Field(default_factory=dict)
    # The items this call added, a Slack source's channel items as its channels are shown;
    # on a request narrowed to an audience no team item of a mirrored tracker source.
    added: list[dict[str, Any]] = Field(default_factory=list)
    # The items this call removed, as the source held them, a Slack source's channel items
    # as its channels are shown; on a request narrowed to an audience no team item of a
    # mirrored tracker source.
    removed: list[dict[str, Any]] = Field(default_factory=list)
    # Slack only, [] otherwise: the channels confirm_channels confirmed, on a request
    # narrowed to an audience those of them its view shows. Each waiting for its notice is
    # read from the next sync pass, and each the propose item offered once a person adds
    # the app.
    confirmed: list[str] = Field(default_factory=list)
    # Slack only: the channels of `confirmed` the propose item offered; [] otherwise.
    proposed_channels: list[str] = Field(default_factory=list)
    # The repository id the source's documents are tagged `repo:<id>` with; '' none.
    repo: str = ""
    kind_options: KnowledgeSourceKindOptions | None = Field(default=None, description=_KIND_OPTIONS)
    author_tag_types: list[str] | None = Field(default=None, description=_AUTHOR_TAG_TYPES)
    # What the probe of the added items found, or with none added, of the kept file items
    # a changed `include` probes; empty on a request narrowed to an audience for a mirrored
    # recording source or tracker source with member access. Nothing checked when neither
    # probe ran. A github attestation given in the call probes every repository the source
    # then holds, which it covers.
    probe: KnowledgeSourceProbe = Field(default_factory=KnowledgeSourceProbe)
    copies: str = Field(default="", description=_COPIES)
    copies_withheld_at: str = Field(
        default="",
        description="With `copies` `expiring`: when the paused source's copies stop being "
        "served unless it is resumed and verified first, ISO UTC; '' otherwise.",
    )
    copies_delete_at: str = Field(
        default="",
        description="With `copies` `expiring`: when the paused source's copies are deleted "
        "unless it is resumed and verified first, ISO UTC; '' otherwise.",
    )
    counts_withheld: bool = Field(
        default=False,
        description="True where your labels may hide a document of the namespace, or could "
        "not be read, so a count over every document was not made: with `copies` `expiring`, "
        "whether the paused source holds a copy you can read, and any copy it holds is "
        "withheld and deleted at the two times; with `derivation` of a source with a shared "
        "connection, the lap's counts and times, which read 0, empty and ''; with `channels` "
        "of a chat source with a shared connection, each channel's documents, oldest message "
        "and copies past the window, which read null, '' and 0; with `preview`, the "
        "backfill's items, which read 0. False otherwise.",
    )
    # Slack only: each channel as now stored, as the caller may see it
    # (docs/features/knowledge.md#channels-per-viewer), with `documents`,
    # `listing_state` and, to a caller shown the channel in full, `acl_state`; [] for
    # other kinds. Each has its name, status, when reading started, its read floor, the
    # oldest day Slack returned and the copies kept that Slack no longer returns.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack only: how many days before each channel was added its threads are read, as in
    # force after the call; None for other kinds.
    backfill_days: int | None = None
    # Slack only: the backfill window in days after the call, or the source retention when
    # shorter, which counts back from today, not from a channel's read_from; each
    # channel's read_floor is the day it reads back to. None for other kinds.
    read_floor_days: int | None = None
    # The notice as it reads after the update, so a client can tell when it changed: the
    # one a slack source posts in each channel, or the one a recording source's widened
    # scope needs, as add answers it; '' otherwise, and when it could not be built.
    notice: str = ""
    # Slack only: the step left after a call that turned decision mining on while read
    # channels wait for a notice that names it (status `mining_pending_notice` in
    # `channels`): post `notice` in each, then confirm them with confirm_channels; ''
    # otherwise.
    hint: str = ""
    optout_reaction: str | None = Field(
        default=None,
        description="Slack only: the opt-out reaction this call stored, '' when it cleared "
        "one; null when the call left the reaction as it was, and for other kinds.",
    )
    recording_links: bool = Field(
        default=False,
        description="Recording source only: whether citations of its transcripts carry the "
        "meeting's Zoom share link with no passcode, as in force after the call; false for "
        "other kinds.",
    )
    card: SourceCardSummary | None = Field(default=None, description=_CARD_WRITTEN)
    contract: ContractView | None = Field(
        default=None,
        description="The source's contract after the call; null when the call set no "
        "contract field.",
    )
    reads_as: dict[str, list[str]] | None = Field(
        default=None,
        description="The source's reads_as mapping as stored after a call that sent it, or "
        "as a dry run would store it; null for any other call.",
    )
    labels_without_bot: list[str] | None = Field(
        default=None,
        description="The labels of the reads_as mapping a call sent that no active bot of the "
        "org declares, sorted; null when the bots could not be read, and for any other call.",
    )
    reads_as_preview: list[ReadsAsLabel] | None = Field(
        default=None,
        description="A reads_as dry run: each label's targets with the source's copies whose "
        "access list names each (null when its mirror is too large to count); a user target "
        "that admits nothing has items 0 and refused reads_as_person (Loom knows it as a "
        "person) or unchecked (its lookup failed). A group target's copies admit a bot only "
        "while the source's last read of the group is recent and found it, which the dry run "
        "does not check. Null for any other call.",
    )
    preview_sha256: str = Field(
        default="",
        description="A reads_as dry run: send it with the same mapping to confirm it; '' "
        "otherwise. It covers the source and the mapping, never the counts.",
    )
    mailboxes: list[KnowledgeSourceMailbox] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Of a mail source whose mail fields the call set, to a namespace admin: "
        "each mailbox with its verdict; left out otherwise.",
    )
    applied: list[Applied] = Field(
        default_factory=list,
        description="What the call stored that it did not ask for: an acknowledgement left "
        "due, `collection_wide_ack` with reason acknowledgement_due, when a card edit names "
        "a mailbox the mail source's acknowledgement does not cover, or an attestation of a "
        "github source's private repositories from a bot or a service token makes the "
        "source need one, either of which withholds the source from every reader until a "
        "person acknowledges it, or before every live process keeps acknowledgements leaves "
        "it due with no deadline. Only these stamps are named: an item update that adds a "
        "root to an acknowledged source is not. [] when the call stamped nothing.",
    )
    profile: ProfileAnswer | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The link profile after an applied profile change; left out otherwise.",
    )
    preview: ProfilePreview | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With profile and dry_run: what the change would do to the source's "
        "stored items, answered with the source's name and nothing else of it; left out "
        "otherwise.",
    )
    group_evidence: KnowledgeSourceGroupEvidencePreview | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With group_evidence and dry_run: what the change admits; left out otherwise.",
    )
    audience_admission: KnowledgeSourceAudienceAdmission | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="With audience_admission: the enrolments as stored after the call, or "
        "with dry_run as it would store them, with what each binding admits; left out "
        "otherwise.",
    )
    derivation: KnowledgeSourceDerivation | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The re-derivation after a call that sent derivation, or after an "
        "applied profile change that started one; left out otherwise.",
    )
    tier_check: TierCheckView | None = Field(default=None, description=_TIER_CHECK_WRITTEN)
    boards_added: list[str] = Field(
        default_factory=list,
        description="github only: the boards the call selected that no item selected "
        "before, each `<owner>/<number>`, sorted; [] otherwise.",
    )
    boards_removed: list[str] = Field(
        default_factory=list,
        description="github only: the boards no item selects any more after the call, each "
        "`<owner>/<number>`, sorted; the next sync retracts their member links.",
    )


class KnowledgeSourceParseLinksInput(ReplyResume):
    """Read pasted links as a source's items, with no request to any store and
    nothing written: each link answers its kind and item, or why it is unreadable.
    Any reader of the namespace may."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source would live in.")
    links: list[_Link] = Field(
        ..., min_length=1, max_length=MAX_ITEMS, description=f"1-{MAX_ITEMS} links."
    )


class KnowledgeSourceParsedLink(BaseModel):
    # The link as given.
    link: str
    # The source kind that reads it (gdrive, notion, linear); '' when unreadable.
    kind: str = ""
    # The item it names; {} when unreadable.
    item: dict[str, Any] = Field(default_factory=dict)
    # Why the link names no item (another host, no id, a spreadsheet, a single
    # issue); '' when it does.
    unreadable: str = ""


class KnowledgeSourceParseLinksOutput(BaseModel):
    # Each link, in the order given.
    links: list[KnowledgeSourceParsedLink] = Field(default_factory=list)


class KnowledgeSourceInspectInput(ReplyResume, PerItemInput, AudienceInput):
    """One document source: its items, sync state, documents and who reads its copies.
    The documents are the 200 most recently ingested. Any reader of the namespace may;
    the credential is never returned."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")


class KnowledgeSourceDocument(BaseModel):
    # The document's address in loom.documents (the source's own link to it).
    source_uri: str
    # The document's title.
    title: str = ""
    # The class the document's text is read by: `imported` for a mirrored source's
    # document and for one that stores none or a class Loom does not know, else the class
    # the document stores. Over MCP the title and the revision stamp of a copied one are
    # fenced by it.
    source_class: str = ""
    # The source's own revision stamp of the ingested copy.
    source_revision: Annotated[str, CONTENT] = ""
    # When the copy was ingested, ISO UTC.
    ingested_at: str = ""
    # The upstream's id of the document, as an exclusion of it would keep it: the id
    # the copy's metadata names, else the address; '' for a mirrored source's document.
    document_id: str = ""
    # Whether a legal hold preserves the document, and which ("H-7"); namespace admins
    # only.
    on_hold: bool | None = None
    hold_ids: list[str] | None = None
    item_time: str = Field(
        default="",
        description="The document's source date, ISO UTC (a meeting's start, a file's last "
        "change); '' when unknown or, for a mirrored source, before its turn map exists.",
    )
    time_precision: str = Field(
        default="",
        description="Its turn map's precision: turn, marker or section (a page store's page, "
        "whose map holds its blocks' authors, is section); '' with no map (as for a document "
        "that is no meeting, chat or page) or for a caller not shown the source's details.",
    )

    @model_serializer(mode="wrap")
    def _omit_hold_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), HOLD_FIELDS)


class KnowledgeSourceExclusion(BaseModel):
    # The address of the copy that was excluded: what `remove` of
    # `knowledge.source.exclude` names to let the document back in.
    source_uri: str
    # The upstream's id of the document; for a source that reads the upstream itself,
    # the address.
    document_id: str = ""
    # The copy's title when it was excluded.
    title: str = ""


class RetirementCount(BaseModel):
    # How the documents' removal was decided: listing (absent from a complete listing),
    # lookup (the item's own answer), feed (a worker's or feed's report), scope_change,
    # retention, rule, privacy_exclusion, opt_out, source_removed, revocation or erasure;
    # '' for records written before removals named one.
    mechanism: str
    # Why the documents went, as their removal records name it.
    cause: str
    # The documents removed, purged or waiting on a legal hold with this mechanism and cause.
    count: int
    # When the newest of them was recorded, ISO UTC.
    last_at: str


class ListingDecision(BaseModel):
    # When the listing decided, ISO UTC.
    at: str
    # The sync pass that read the listing.
    pass_id: str
    # How many items the listing held.
    listing_count: int
    # The sha256 over the listing's distinct item ids, sorted, each followed by a newline.
    listing_digest: str
    # The reader profile digest the source ran under; '' for a source with none.
    profile_digest: str
    # The documents it retired.
    retired: int


class SourceRetirements(BaseModel):
    """How a source's documents were retired and removed over a window of days."""

    # The days counted, back from now.
    days: int
    # The retirements and removals by mechanism and cause.
    counts: list[RetirementCount] = Field(default_factory=list)
    # The newest retirement a listing decided in the window; None when there was none.
    last_listing: ListingDecision | None = None


class SourceDecisions(BaseModel):
    """Decisions mined from a source's live documents, by what a removal would do."""

    unfrozen: int = 0
    frozen: int = 0


class ProposedBoard(BaseModel):
    """A board a `board_rules` pattern matched that no repository item selects.

    Its items are read only once an admin adds its number to an item of its owner
    (`boards`)."""

    # The repository owner's login, lower-cased.
    owner: str
    # The board's number within the owner.
    number: int
    # Its title as last listed, cut to 256 characters.
    title: str
    # The pattern that matched it.
    rule: str
    # When it was first proposed, ISO UTC.
    first_seen: str


BoardStatus = Literal["ok", "pending", "no_permission", "no_access", "too_large", "failed"]


class BoardView(BaseModel):
    """One board the source's repository items select, as its last listing left it."""

    # `<owner>/<number>`.
    board: str
    # Its title as last listed; '' before the first complete listing.
    title: str = ""
    # ok: the last listing was complete and its links written; pending: not listed yet, or
    # listed while the links could not be written; no_permission: the installation lacks
    # organization projects read; no_access: the installation cannot see the board;
    # too_large: past the listing's page bound or one read of its links; failed: the
    # listing failed, or the link writer refused its links (`error`). Every status but ok
    # keeps the links already written.
    status: BoardStatus = "pending"
    # Why the last listing or its links failed; '' otherwise.
    error: str = ""
    # When the last complete listing started, ISO UTC; '' before the first.
    listed_at: str = ""
    # Each carried field's name by its id, as the board names it: a link carries the
    # Status field's value as `status` and every other one as `field.<id>`.
    fields: Annotated[dict[str, str], CONTENT] = Field(default_factory=dict)
    # The last complete listing's items: member, withheld (an item the installation may
    # not see, or one of a repository outside it), not_indexed, drafts and pending (listed,
    # not stored yet).
    counts: dict[str, int] = Field(default_factory=dict)
    # The withheld items of each repository outside the installation the board names.
    withheld_by_repository: dict[str, int] = Field(default_factory=dict)


class UnfurlStoredView(BaseModel):
    """A source's unfurl option as stored, so an edit starts from it."""

    hosts: list[str]
    # Null: the limit takes its setting.
    per_item: int | None = None
    timeout_s: int | None = None
    max_chars: int | None = None
    key_patterns: list[str] = Field(default_factory=list)


class UnfurlLimitsView(BaseModel):
    """This deployment's unfurl settings: the most a source may set."""

    per_item: int = Field(description="LOOM_KNOWLEDGE_UNFURL_LINKS_PER_ITEM_MAX.")
    timeout_s: int = Field(description="LOOM_KNOWLEDGE_UNFURL_TIMEOUT_S.")
    max_chars: int = Field(description="LOOM_KNOWLEDGE_UNFURL_MAX_CHARS.")


class UnfurlView(BaseModel):
    """A source's unfurl option as its writes apply it now."""

    hosts: list[str] = Field(description="The hosts whose pages the source's items quote.")
    per_item: int = Field(
        description="Links quoted per item, as in force (the lower of the source's and the "
        "setting); 0 when `active` is false."
    )
    timeout_s: int = Field(description="Seconds one item's fetches may take, as in force.")
    max_chars: int = Field(description="Characters kept per quoted page, as in force.")
    key_pattern_count: int = Field(
        description="How many key patterns the source holds; their text is a namespace admin's."
    )
    limits: UnfurlLimitsView
    readable: bool = Field(
        default=True,
        description="False when the stored option cannot be read: nothing is unfurled until "
        "an admin saves it again.",
    )
    active: bool = Field(
        default=True,
        description="False when the per-item limit in force is 0 (the source's or the "
        "setting's), so nothing is unfurled although hosts are set.",
    )
    stored: UnfurlStoredView | None = Field(
        default=None,
        description="The option as stored, nulls taking their setting; namespace admins only, "
        "null for anyone else and for an unreadable option.",
    )


class KnowledgeSourceInspectOutput(AudienceEcho):
    # The source's name.
    name: str
    # The source's kind.
    kind: str
    # The registration's credential class; never the credential or account identity.
    credential_mode: str = "shared"
    # Whether the caller is this source's canonical owner: a connected source's, or a
    # source worker's registration's in a declared session (the caller the answer shows
    # `worker.connection_id`). False when that cannot be verified and for a source
    # assigned to a worker subject. Its private details may still be withheld (no items,
    # empty sync).
    owned_by_caller: bool = False
    # Whether an admin paused the source: a native source starts no sync turn, probe or
    # live read (the exceptions: docs/architecture/document-sources.md, "A paused
    # source"), its copies served as their permission and deletion clocks allow; a worker
    # registration takes no sync pass and serves no copy; an assigned source is not
    # claimed by its worker subject.
    paused: bool = False
    # Namespace-wide or checked mirrored document access.
    access: str = "namespace"
    # Crawl selectors, only for a current org and namespace administrator.
    crawl_options: dict[str, Any] = Field(default_factory=dict)
    # Who connected a connected source: answered to its owner whose standing holds and
    # to an administrator of the namespace; '' to anyone else, with sign-in off, and
    # for every other source.
    owner_subject: str = ""
    # The things the source reads; [] for a recording source. A slack source of private
    # channels shows them as `KnowledgeSourceEntry.items` does.
    items: list[dict[str, Any]] = Field(default_factory=list)
    # The file kinds a gdrive source reads; [] for another kind.
    include: list[str] = Field(default_factory=list)
    # The source's config in the form that names ids per kind, or {} when an item
    # has no place in it; never a credential.
    config: dict[str, Any] = Field(default_factory=dict)
    # Token subject of whoever added it (a connected source's owner); '' with auth off.
    created_by: str = ""
    # When it was added, ISO UTC.
    created_at: str = ""
    # The source's sync state: a waiting request and the last pass.
    sync: KnowledgeSourceSync = Field(default_factory=KnowledgeSourceSync)
    # The source's live documents a read serves the caller, most recently ingested first,
    # at most 200: of a source every reader of the namespace reads, the 200 the sync most
    # recently wrote of those the caller's labels admit, less those a read withholds.
    documents: list[KnowledgeSourceDocument] = Field(default_factory=list)
    # Who reads the source's copies; None from a build that does not state it.
    access_rule: KnowledgeSourceAccessRule | None = None
    # Of a connected page store or tracker source, to its owner whose standing holds: the
    # items its last complete pass did not store because a central copy of the same
    # upstream holds them and admits the owner, who reads them there. None before such a
    # pass counted them, to anyone else and for any other source.
    covered: int | None = None
    # To a caller shown the source's details: the items it and each other registration of
    # its upstream tenant both hold, as its last pass counted them, the most first; a
    # registration in a namespace the caller does not read is shown unnamed. A count of
    # copies read per item, a shared source's own or the other registration's, goes to no
    # caller. None before a pass counted them, to anyone else, and for a source whose
    # tenant is unknown.
    overlaps: list[KnowledgeSourceOverlap] | None = None
    # To a caller shown the source's details: why an administrator keeps it beside another
    # registration of its upstream; '' none.
    duplicate_reason: str = ""
    observed: KnowledgeSourceObserved | None = Field(
        default=None,
        description="An observed source's presenters, cadence and listing requests, to an "
        "administrator of its namespace; null otherwise, and when unread, which `degraded` names.",
    )
    # Whether the read check holds a current listing of the provider's permissions
    # (`fresh`, `stale` or `unknown`), to a connected source's owner and, for a source no
    # person owns, the namespace's administrators; '' to anyone else. `stale`: it holds
    # none, so nobody reads the copies, one code for any cause; `unknown`: the state
    # could not be read. The owner is answered while their standing holds; an
    # administrator, for a shared or crawl source whose copies those permissions decide.
    # '' is also what sign-in off and a source with no such state answer, so it confirms
    # nothing.
    permission_evidence: str = ""
    # The subject whose token syncs a source assigned to a worker subject; '' for every
    # other source.
    worker_subject: str = ""
    # The reader an assigned source's worker subject runs; '' for every other source.
    reader: str = ""
    reader_options: dict[str, Any] | None = Field(
        default=None,
        description="The reader profile's options as the worker last reported them, on a "
        "source assigned to a worker subject; None for every other source, and before the "
        "first sync pass that reports them.",
    )
    # The subject that assigned the source, which alone changes it; '' for every other
    # source.
    managed_by: str = ""
    # The documents an assigned source keeps, at most; 0 for every other source.
    max_documents: int = 0
    # The start of the `source_uri` of every copy an assigned source keeps,
    # `source-doc:<source id>:`: a search's `uri_prefix` for that source alone, and with
    # the SHA-256 hex of a document id a copy's address; '' for every other source.
    uri_prefix: str = ""
    # Whether decisions are mined from the source's documents, with mining turned on: a
    # native source, one assigned to a worker (mapped, table and push sources included),
    # and a mirrored or observed source, whose decisions only the people each item's list
    # admits read. A native rolling Drive source mines only once an admin turned mining on
    # for it, and a mirrored or observed one never; a person's connected account is never
    # mined.
    mine_decisions: bool = False
    mining: KnowledgeSourceMiningView | None = Field(
        default=None,
        description="The source's decision mining state, as its card shows it, to a caller "
        "shown its sync block (null otherwise), whose counts, spend and discovery state read "
        "0 and false to every caller for a source whose copies are in a mirror.",
    )
    # Whether search and listing show the source's org-wide and link-shared copies to
    # every reader their access list admits (`discover_org_wide`); false while they show
    # them only to a reader the list names.
    discover_org_wide: bool = False
    # The bot identity labels the source maps to principals its lists name (`reads_as`),
    # answered to a namespace administrator alone; None for a source that maps none, and
    # to anyone else.
    reads_as: dict[str, list[str]] | None = None
    # The `user:` targets of `reads_as` Loom now knows as a person, which admit no bot:
    # a person is read as only through their own consented delegation. Answered with
    # `reads_as`; None where it is.
    reads_as_person: list[str] | None = None
    # The `user:` targets of `reads_as` whose lookup failed, which admit no bot until a
    # lookup answers; none of them is known as a person. Answered with `reads_as`; None
    # where it is.
    reads_as_unchecked: list[str] | None = None
    group_evidence: KnowledgeSourceGroupEvidenceShown | None = Field(
        default=None,
        description="Where the source's group entries find their members, with the org's "
        "identity source and its freshness when they read its; null for a source whose "
        "copies carry no access list.",
    )
    audience_admission: list[KnowledgeSourceAudienceEnrolmentStored] | None = Field(
        default=None,
        description="Null unless a namespace admin asks with sign-in on: the bots enrolled "
        "on the source and the group audiences each reads its copies under, [] for none; null "
        "too on a source that takes no enrolment and holds none.",
    )
    # Whether the worker of a source assigned to a worker subject also reads its users and
    # groups in identity turns (`identity_stream`, set by `worker_assign`); false for every
    # other source.
    identity_stream: bool = False
    # With `identity_stream`: the entity kind the source's users are recorded as; ''
    # otherwise.
    identity_kind: str = ""
    # The repository id the source's documents are tagged `repo:<id>` with; '' none.
    repo: str = ""
    kind_options: KnowledgeSourceKindOptions | None = Field(default=None, description=_KIND_OPTIONS)
    author_tag_types: list[str] | None = Field(default=None, description=_AUTHOR_TAG_TYPES)
    terms_attested_at: str = Field(default="", description=_TERMS_ATTESTED_AT)
    removal_purges: bool = Field(default=False, description=_REMOVAL_PURGES)
    # A source worker's registration: how it reads and what it runs on; None for every other
    # source.
    worker: KnowledgeSourceWorker | None = None
    # The assignment of a source assigned to a worker subject, as the subject that
    # assigned it wrote it; None for any other caller and every other source.
    assignment: KnowledgeSourceAssignment | None = None
    # The documents the source's exclusion list keeps out of it, in the order they
    # were excluded, at most 1,000; [] for a list that cannot be read, and for a mirrored
    # source, whose list is withheld. Its entries name copies only the readers each copy's
    # access admits may know of.
    exclusions: list[KnowledgeSourceExclusion] = Field(default_factory=list)
    # Slack only, to a caller shown the items: each channel the caller may see
    # (docs/features/knowledge.md#channels-per-viewer), with `documents`,
    # `listing_state` and, to a caller shown the channel in full, `acl_state`, then each
    # followed one; [] otherwise. Each has its name, status, when reading started, its
    # read floor, the oldest day Slack returned and the copies kept that Slack no longer
    # returns; a followed channel's `follow` names its state.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # A tracker source of team or workspace items only, to a caller shown the items: each
    # team, in name order, as far as the caller is shown it (a private team in full to a
    # member its copies admit, by its name and state to a namespace admin, to no one
    # else), at most 500; [] otherwise.
    teams: list[KnowledgeSourceTeam] = Field(default_factory=list)
    # How many teams the caller is shown, of which `teams` lists the first 500.
    teams_total: int = 0
    # Slack, to a caller shown the items, and assigned sources: how many days before each
    # channel (slack) or the source (assigned) was added its items are also read; 0 reads
    # nothing from before, null on an assigned source every item. None on other kinds.
    backfill_days: int | None = None
    # Slack only, to a caller shown the items: the backfill window in days, or the source
    # retention when shorter, which counts back from today, not from a channel's
    # read_from; each channel's read_floor is the day it reads back to. None otherwise.
    read_floor_days: int | None = None
    # Slack only, to a caller shown the items: the notice to post in each channel, as it
    # reads for the source now; '' otherwise, and when it could not be built.
    notice: str = ""
    follow: KnowledgeSourceFollow | None = Field(default=None, description=_FOLLOW)
    propose: KnowledgeSourcePropose | None = Field(default=None, description=_PROPOSE)
    # Legal holds, answered to a namespace admin only: whether a hold names the source
    # (its documents can't be deleted or moved), the holds that name it ("H-7"), how
    # many of the documents you read of it any hold preserves (by the source or by
    # address), and per cause the deletions of its documents that wait on a hold.
    on_hold: bool | None = None
    hold_ids: list[str] | None = None
    documents_on_hold: int | None = None
    deferred_deletions: dict[str, int] | None = None
    # True when your labels may hide a document of the namespace, so `deferred_deletions`,
    # which counts every document's records, is left out; absent otherwise.
    hold_counts_withheld: bool | None = None
    # The source's retirements and removals over the last 30 days, by mechanism and cause,
    # and its newest listing decision, for its namespace's admins; absent for other callers,
    # for a source whose copies live in a mirror, and, with `counts_withheld`, where your
    # labels may hide a document of the namespace or could not be read, since they count
    # every document the source's turns retired or listed.
    retirements: SourceRetirements | None = None
    # Source retention (docs/architecture/source-governance.md); a source whose copies live
    # elsewhere takes none and answers the defaults.
    retention_days: int = Field(
        0, description="Days after an item's own time its copy is deleted for good; 0: none."
    )
    retention_scope: str = Field(
        "",
        description="What retention reaches: discussions or all; '' for a source that takes "
        "no retention.",
    )
    effective_retention: EffectiveRetention | None = Field(
        None,
        description="The retention that deletes the source's documents first: its own, its "
        "namespace's or its org's; null: none.",
    )
    retention_unknown_time: int = Field(
        0,
        description="Documents in scope with no item time, which retention never deletes, "
        "as of the source's last governance pass; 0, not counted, where counts_withheld is "
        "true.",
    )
    retention_pending: int = Field(
        0,
        description="Documents past retention and not deleted yet, and held chat threads "
        "that lose their messages past it once the hold ends, as of the source's last "
        "governance pass; held ones count for namespace admins only. 0, not counted, where "
        "counts_withheld is true.",
    )
    pending_changes: list[PendingChange] = Field(
        default_factory=list,
        description="Confirmed changes that delete the source's documents when their hour "
        "has passed; previous, next and confirmed_by for namespace admins only, documents "
        "and by_type null where counts_withheld is true.",
    )
    retention_unreadable: bool = Field(False, description=_RETENTION_UNREADABLE)
    follow_store: bool = Field(False, description=_FOLLOW_STORE)
    store_check: StoreCheck | None = Field(None, description=_STORE_CHECK)
    recording_links: bool = Field(default=False, description=_RECORDING_LINKS)
    optout_reaction: str = Field(default="", description=_OPTOUT_REACTION)
    secret_policy: str = Field(default="", description=_SECRET_POLICY)
    secret_allow_pattern_count: int = Field(default=0, description=_SECRET_ALLOW_PATTERNS)
    exclude_authors: list[str] | None = Field(default=None, description=_EXCLUDE_AUTHORS_VIEW)
    bot_threads: KnowledgeSourceBotThreads | None = Field(
        default=None, description=_BOT_THREADS_VIEW
    )
    disclosure: str = Field(default="declassify_role", description=_DISCLOSURE)
    participants: _PARTICIPANTS = Field(default="", description=_SOURCE_PARTICIPANTS)
    missing_scope: str = Field(default="", description=_MISSING_SCOPE)
    missing_scopes: list[KnowledgeSourceMissingScope] = Field(
        default_factory=list, description=_MISSING_SCOPES
    )
    time_precision_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Meeting and chat documents of the source by the time precision of their "
        "turn map: turn, marker, section, and pending for those with no map (an older build's "
        "transcript the backfill has not reached, or a document whose map write failed); {} "
        "for a source with none, for a caller not shown its details, where counts_withheld "
        "is true, and for a mirrored source, whose documents are counted for nobody.",
    )
    rule_counts: dict[str, int] = Field(
        default_factory=dict,
        description="Active exclusion rules by kind; served to every reader.",
    )
    excluded_items: dict[str, int] = Field(
        default_factory=dict,
        description="Items exclusion rules kept out of the store's current listing window, "
        "by rule kind; {}, not counted, where counts_withheld is true.",
    )
    rules: list[RuleOut] | None = Field(
        None,
        description="The source's active exclusion rules with their values and notes, their "
        "removed, excluded and unchecked null where counts_withheld is true; namespace "
        "admins only, null otherwise.",
    )
    # Decisions mined from this source's documents that the cascade retired, deleted for
    # good or kept after their document was removed, of those whose row you can read, a
    # purged one by the label its purge recorded.
    cascade: CascadeCounts = Field(default_factory=CascadeCounts)
    # Decisions mined from this source's live documents: those a removal would retire or
    # delete, and those a person stands behind that would stay. Approximate: a row a
    # person edited counts as unfrozen here; knowledge.inspect `decisions_of` is exact.
    decisions: SourceDecisions = Field(default_factory=SourceDecisions)
    counts_withheld: bool | None = Field(default=None, description=_COUNTS_WITHHELD)
    card: SourceCardSummary | None = Field(default=None, description=_CARD_INSPECTED)
    contract: ContractView | None = Field(default=None, description=_CONTRACT)
    table_contract: KnowledgeSourceTableContract | None = Field(
        default=None, description=_TABLE_CONTRACT
    )
    mailboxes: list[KnowledgeSourceMailbox] | None = Field(
        default=None,
        description="Of a mail source, to a namespace admin: each mailbox it names with the "
        "guard's verdict as of the last check; absent otherwise.",
    )
    mail_terms_line: str | None = Field(
        default=None, description=_MAIL_TERMS_LINE + " To a namespace admin; absent otherwise."
    )
    external_senders_effective: ExternalSenders | None = Field(
        default=None,
        description=_EXTERNAL_EFFECTIVE + " To a namespace admin; absent otherwise.",
    )
    external_senders: ExternalSenders | None = Field(default=None, description=_EXTERNAL_STORED)
    sender_exclusions: list[str] | None = Field(default=None, description=_EXCLUSIONS_STORED)
    automated_senders: AutomatedSenders | None = Field(default=None, description=_AUTOMATED_STORED)
    attachment_names: AttachmentNames | None = Field(
        default=None, description=_ATTACHMENT_NAMES_STORED
    )
    rate_budget: KnowledgeSourceRateBudget | None = Field(
        default=None,
        description="The source's declared upstream rate as stored, with nulls for none, "
        "to a namespace admin for a source that takes one, and a connected source's only to "
        "an admin who owns it; absent otherwise.",
    )
    rate: KnowledgeSourceRate | None = Field(default=None, description=_RATE)
    progress: KnowledgeSourceProgress | None = Field(default=None, description=PROGRESS_DESCRIPTION)
    last_good_pass: list[KnowledgeSourcePass] = Field(
        default_factory=list, description=LAST_GOOD_DESCRIPTION
    )
    unread: KnowledgeSourceUnread | None = Field(default=None, description=UNREAD_DESCRIPTION)
    archive_imports: list[KnowledgeSourceArchiveImport] = Field(
        default_factory=list,
        description="Up to five of a chat source's archive import jobs, newest first: its "
        "open job, a preview waiting for its confirm and those that changed last; namespace "
        "admins only, [] for anyone else.",
    )
    access_missing: int | None = Field(default=None, description=_ACCESS_MISSING)
    access_stale: int | None = Field(default=None, description=_ACCESS_STALE)
    withheld_n1: int | None = Field(default=None, description=_WITHHELD_N1)
    profile: SourceProfile | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The source's stored link profile, every key of this server's profile "
        "with its defaults, in the form `profile` on knowledge.source.update takes; absent "
        "for a source worker's own registration, and when a stored profile could not be "
        "read (`degraded` names profile_unread).",
    )
    profile_version: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The stored link profile's version, 0 while none is stored; absent "
        "with `profile`.",
    )
    derivation: KnowledgeSourceDerivation | None = Field(default=None, description=_DERIVATION)
    tier: str | None = Field(default=None, description=_TIER)
    tier_check: TierCheckView | None = Field(default=None, description=_TIER_CHECK)
    proposed_boards: list[ProposedBoard] = Field(
        default_factory=list,
        description="github only, to a caller shown the source's details: the boards its "
        "`board_rules` propose, as the last listing of the owners' boards found them; [] "
        "otherwise.",
    )
    boards: list[BoardView] = Field(
        default_factory=list,
        description="github only, to a caller shown the source's details: each board its "
        "repository items select, in board order; [] otherwise.",
    )
    proposals_capped: int = Field(
        default=0,
        description="github only: the matching boards left out of `proposed_boards` past the "
        "room selection leaves under knowledge_boards_per_source_max; 0 otherwise.",
    )
    unfurl: UnfurlView | None = Field(
        default=None,
        description="The source's unfurl option, for a source that takes one: the hosts whose "
        "pages its items quote and the limits in force; absent when none is stored.",
    )

    @model_serializer(mode="wrap")
    def _omit_admin_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), (*_OMITTED, "unfurl"))


class KnowledgeSourceCheckInput(PerItemInput, AudienceInput):
    """Probe a registered document source with its stored credential or its owner's
    connection now (a check of every item, or of the 20 added last, and a listing). A
    namespace admin may; a connected owner may also check their own source. An
    administrator checking another person's connection receives source-level standing
    only. A crawl check requires org and namespace administration and proves delegated
    scope standing without returning item titles or counts. An API the upstream's admin
    turned off is answered `upstream_disabled`. Nothing is written but the release of a
    source in that status by a probe of the API its turns call; a check of standing
    alone says to sync such a source now."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")


class KnowledgeSourceCheckOutput(AudienceEcho):
    # The source checked.
    name: str
    # False when the probe failed; `summary` says why.
    reachable: bool = True
    # Documents the source lists now: the first page, 1000 at most, of the folders, of
    # each shared drive and of each filter, and each file item (gdrive); at most 1000
    # (recording; for a recording source read by scope, the meetings of the newest month
    # of the first person it reads, never the whole scope: `users` says how many people it
    # reads); each project's first page (linear); the listed pages and the first 100 pages
    # of each of up to three databases (notion); the issues among the five issues and pull
    # requests changed last of the first repository a turn reads (github).
    documents: int = 0
    # True when more documents match than were listed, so `documents` is a lower bound.
    more: bool = False
    # Up to five document titles, most recently changed first.
    sample: Annotated[list[str], CONTENT] = Field(default_factory=list)
    # Items the probe checked: every item while there are at most 20, else the 20
    # added last; every repository of a github source.
    checked: int = 0
    # True when the source holds more items than were checked.
    sampled: bool = False
    # One line: what was found, or why it failed; for slack how many channels are readable
    # and why the others are not, and for a recording source read by scope how many people
    # it reads, in words.
    summary: str = ""
    # When the probe ran, ISO UTC.
    checked_at: str = ""
    # Slack only: every channel probed, with the name and status Slack answered;
    # `read_from` ''. A channel's state never makes a slack source unreachable.
    channels: list[KnowledgeSourceChannel] = Field(default_factory=list)
    # Slack: `available` when the token holds users:read and users:read.email (members'
    # names and emails); recording: `available` when it reads past meetings'
    # participants; else `unavailable`; '' for other kinds.
    participants: _PARTICIPANTS = ""
    # With `participants` `unavailable`: the scope the token lacks (Slack: the first of
    # the two).
    missing_scope: str = ""
    missing_scopes: list[KnowledgeSourceMissingScope] = Field(
        default_factory=list, description=_MISSING_SCOPES
    )
    # Recording source read by scope: the people whose meetings it reads, exclusions
    # removed; null otherwise. For an account of more than one page of users, excluded
    # people past the first page are still counted (`users_estimated`).
    users: int | None = None
    # True when `users` may count excluded people past the account's first users page;
    # the dashboard and the check summary say "about".
    users_estimated: bool = False
    # github only: every repository item, with whether it is private and whether it is
    # the installation's (named by the pages of the installation's list the probe read,
    # or private); [] for other kinds.
    repositories: list[KnowledgeSourceRepository] = Field(default_factory=list)
    # The check's lines, in order, those it reached when it failed included; [] for a kind
    # that states none (every kind but github).
    checks: list[KnowledgeSourceCheck] = Field(default_factory=list, max_length=CHECKS_MAX)
    transcription: KnowledgeSourceTranscription | None = Field(
        default=None, description=f"The {_TRANSCRIPTION}"
    )
    transcription_unread: bool = Field(
        default=False, description=f"True when {_TRANSCRIPTION_UNREAD}"
    )


class KnowledgeSourceRotateInput(PerItemInput, AudienceInput):
    """Replace a registered document source's credential. A namespace admin may;
    the new credential is probed first, and a probe that fails stores nothing. A
    crawl credential requires current org and namespace administration and a
    fresh exact-source delegation approval."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    credential: str = Field(
        ...,
        description="The replacement credential, of the same form as add's; stored "
        "encrypted, never returned.",
        json_schema_extra=CREDENTIAL,
    )


class KnowledgeSourceRotateOutput(AudienceEcho):
    # Crawl only: checked scope and keyed-subject proof; None for another credential mode.
    crawl_proof: KnowledgeSourceCrawlProof | None = None
    # The source whose credential was replaced.
    name: str
    # What the probe with the new credential found.
    probe: KnowledgeSourceProbe = Field(default_factory=KnowledgeSourceProbe)
    # When the credential was replaced, ISO UTC.
    rotated_at: str = ""


class KnowledgeSourceRemoveInput(BaseModel):
    """Retire a registered document source: its registry row goes inactive and its
    credential is cleared. Without `delete_documents` a namespace source's documents stay,
    and a mirrored or assigned source's copies are retired restorably. With
    `delete_documents` true every copy of the source's documents is removed for good and
    cannot be restored: the call records `reason` and `requester` on the source's change
    row, removes copies for up to 20 seconds, answers how many are still live in
    `documents_pending` (no count for a caller whose labels may hide a document of the
    namespace: `documents_withheld`), and the sync worker removes the rest. A person gives
    it, so MCP refuses it, and it waits until every live server runs the version that
    records them (503 OVERLOADED, reason rollout_incomplete). With it the call also takes a
    source already retired (removed keeping its documents, or retired with its namespace),
    so those documents can still go; without it such a source answers SOURCE_NOT_FOUND. A
    namespace admin may, a connected or worker source's owner with writer, and for a crawl
    source only an admin who also holds the org-wide role; `confirm` must equal the name. A
    worker source keeps its stored registration. A mirrored source, a worker source
    included, always queues retirement of its own copies and answers no document count. A
    crawl source an offline restore retired answers CREDENTIAL_REFUSED: the restore already
    queued its copies. A source assigned to a worker subject is removed only by the subject
    that assigned it or by an org admin of the org (SOURCE_MANAGED_BY_REGISTRANT for anyone
    else, a namespace administrator included). Its copies always go: the call retires them
    for up to 20 seconds, answers how many are still live in `documents_pending`, and the
    retirement worker retires the rest. Removing a rolling Drive source (`removal_purges` on
    its entry) deletes every copy it wrote for good whatever `delete_documents` says, as its
    terms keep no copy once it is removed: the call queues their purge, answered `copies:
    purging`, and the governance worker finishes it within LOOM_ROLLING_REVOCATION_PURGE_S,
    filing its receipt (`knowledge.source.copies_purged`) in the namespace's audit log."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    confirm: str = Field(..., description="Type the source name to confirm.")
    delete_documents: bool = Field(
        False,
        description="Remove every copy of the source's documents for good (default false); "
        "MCP refuses it.",
    )
    # With `delete_documents` alone (`needs_delete_documents` otherwise).
    reason: Reason | None = _reason("privacy, with delete_documents only")
    requester: _KeyedRequester = _requester()


class KnowledgeSourceRemoveOutput(BaseModel):
    # The source retired.
    name: str
    # Live documents still to go that the call did not remove or retire itself: a
    # namespace source's with `delete_documents` (zero without it), and an assigned
    # source's copies; zero for a mirrored source that keeps its documents, a worker source
    # in a mirror included. Null when `documents_withheld`.
    documents_pending: int | None = 0
    # With `delete_documents`: the source's live documents a legal hold preserves. They
    # stay until the hold is released, then are removed. Zero without it, null when
    # `documents_withheld`.
    documents_on_hold: int | None = 0
    copies: str = Field(default="", description=_COPIES)
    # True when the answer counts no document: a removal for good of a mirrored source's
    # documents, whose counts are withheld, or a caller whose labels may hide a document
    # of the namespace, since the removal reaches every copy, those the caller is not
    # served included. The change row keeps what the removal found.
    documents_withheld: bool = False
    # With `delete_documents`: the source's change that records the removal, with its
    # reason, requester and the copies it found. '' without it.
    change_id: str = ""


class KnowledgeSourceExcludeInput(BaseModel):
    """Keep documents of one source out of it, or let them back in. `add` and `remove` name
    documents by address, the `source_uri` of the source's copy, 1 to 100 over both lists.
    Each address in `add` must hold a live copy of this source, or be on the list already:
    the copy is retired at once. `remove` drops entries and records a full sync request, so
    the documents return at the source's next full sync pass. The list holds at most 1,000
    documents and 256 KiB. A call on a list that cannot be read writes it again from `add`
    alone. It serves a source whose copies live in the namespace itself, and a mirrored
    source, whose copies live in the namespace's mirror. One assigned to a worker subject
    stores a listed document no more, and only the subject that assigned it or an org admin
    of the org may change its list (SOURCE_MANAGED_BY_REGISTRANT for anyone else). Any other
    is changed by whoever may remove it (a connected source's owner or a namespace admin, a
    crawl source's current operator, otherwise a namespace admin), and the sync worker
    stores a listed document no more. A mirrored source's list keeps each copy's address
    alone and is not shown by knowledge.source.inspect, and changing it waits until every
    live server enforces it (503 OVERLOADED, reason rollout_incomplete). It records why
    (`reason`) and who asked (`requester`); `mode: privacy` is refused: a removal for good
    is a document rule (knowledge.source.set_rules)."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    # The audit row holds each address only as a keyed hash (`removal_audit.address_hmac`).
    add: Annotated[list[_Link], LEDGER_HIDDEN] = Field(
        default_factory=list,
        max_length=MAX_ADDRESSES,
        description="Addresses (`source_uri`) of the source's copies to exclude; default none.",
    )
    remove: Annotated[list[_Link], LEDGER_HIDDEN] = Field(
        default_factory=list,
        max_length=MAX_ADDRESSES,
        description="Addresses of excluded documents to let back in; default none.",
    )
    mode: Literal["restorable", "privacy"] = Field(
        "restorable",
        description="restorable (default). privacy is refused here: a removal for good is a "
        "document rule (knowledge.source.set_rules) with its dry run and confirm.",
    )
    reason: Reason | None = _reason("other")
    requester: _KeyedRequester = _requester()


class KnowledgeSourceExcludeOutput(BaseModel):
    # The source the list belongs to.
    name: str
    # How many documents the list holds now; 0 for a mirrored source, whose list is
    # withheld as knowledge.source.list and inspect withhold it.
    excluded: int = 0
    # The addresses of the copies this call retired.
    retired: list[str] = Field(default_factory=list)


class KnowledgeSourceSyncNowInput(BaseModel):
    """Record a request to sync one document source in its sync state. Nothing is
    fetched on the request. The request worker starts the sync pass of a source shared
    with the whole namespace within a minute, once
    `knowledge_source_sync_request_gap_seconds` have passed since its last sync pass
    (`starts_after`); the sync worker starts its next round with every other source, and
    with one whose last sync pass did not end ok. The sync pass has finished once
    `sync.requested_at` is empty again. A
    namespace admin may, a connected source's owner with writer, and for a crawl source
    only an admin who also holds the org-wide role. A source assigned to a worker
    subject takes the request from any writer of the namespace, one waiting at a time:
    the worker's next claim starts the sync pass. A source worker's registration that
    keeps copies takes it from its owner, with writer, or a namespace admin, one waiting
    at a time: its next sync pass in the sync worker's round reads every selected
    resource once, `full` is ignored, and a `live` one stores nothing to refresh
    (BAD_CONFIG). A paused source of any kind answers SOURCE_PAUSED.
    `accept_absent` accepts the retirement an assigned source's sync pass held
    (`sync.absent_held`): it always records a request of its own, in place of one that
    waits, and only the subject that assigned the source or an org admin of the org may send
    it (SOURCE_MANAGED_BY_REGISTRANT for anyone else). `qualify`, from a namespace admin
    alone (AUTH_INSUFFICIENT for anyone else), asks the worker's next turn of a source
    assigned to a worker subject to qualify its spec, its access probe included for a
    mirrored source; it is pending (`contract.qualify_requested_at`) until that turn's
    report lands. It goes alone: BAD_CONFIG with `reason` `qualify_alone` beside `full` or
    `accept_absent`, and `qualify_not_applicable` for any other source, whose words its
    release proves or which no qualification turn reaches. With `profile_digest` it asks to
    qualify a revision of the spec mounted beside the assigned one instead
    (`contract.revision`), which `knowledge.source.worker_assign` approves once it
    qualifies; a later request names the one revision that waits. `profile_digest` without
    `qualify` is BAD_CONFIG `profile_digest_needs_qualify`."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(..., description="The namespace the source's documents live in.")
    name: str = Field(..., description="The source name.")
    full: bool = Field(
        False,
        description="Ask for a sync pass that lists every document, not only those changed "
        "since the last sync pass.",
    )
    accept_absent: bool = Field(
        False,
        description="Ask for a full sync pass that may retire every copy the source's "
        "listing no longer names, whatever share of the source they are: the one sync pass "
        "that starts with this request. Default false. A source that is not assigned to a "
        "worker subject holds no retirement and takes it as `full`.",
    )
    retry: list[Literal["item", "dependency"]] | None = Field(
        default=None,
        min_length=1,
        max_length=2,
        description="Give the source's items given up with these failure classes "
        "(`dependency`, `item`) one more try in the next full listing. Default null: no "
        "re-queue.",
    )
    qualify: bool = Field(
        False,
        description="Ask the worker's next turn of a source assigned to a worker subject to "
        "qualify its spec, its access probe included; namespace admins only, and sent "
        "without `full` or `accept_absent`. Default false.",
    )
    profile_digest: str = Field(
        "",
        pattern=r"^([0-9a-f]{64})?$",
        description="With `qualify`: the SHA-256 of a revision of the source's spec, mounted "
        "beside the assigned one on a worker that holds both, to qualify before "
        "`knowledge.source.worker_assign` approves it; '' or the assigned digest qualifies "
        "the assigned spec.",
    )

    @field_validator("retry")
    @classmethod
    def _retry_once(cls, v: list[str] | None) -> list[str] | None:
        if v is not None and len(set(v)) != len(v):
            raise ValueError("retry names each class once")
        return v


class KnowledgeSourceSyncNowOutput(BaseModel):
    # The source the request was recorded for.
    name: str
    # Whether this deployment runs the sync worker; false: the request waits until it does.
    # Always true for a source assigned to a worker subject, which that subject syncs. For
    # a source worker's registration it also needs the deployment to keep worker copies.
    enabled: bool = False
    starts_after: str = Field(
        "",
        description="The earliest time the request worker starts this source's sync pass, "
        "ISO UTC; empty when the request waits for the sync worker's next round (a source "
        "that is not shared with the whole namespace, or one whose last sync pass did not "
        "end ok).",
    )
    copies: str = Field(default="", description=_COPIES)
    requeued: dict[str, int] | None = Field(
        default=None,
        description="With `retry`: the items of each class asked for that get one more "
        "try, counted when the request was recorded. A class asked for while a retry "
        "request for another waits joins that request, and a full request already waiting "
        "tries them too. Null without `retry`, for a mirrored source, whose `sync` shows no "
        "counts, and where your labels may hide a document of the namespace.",
    )


class KnowledgeSourceAssignedItem(BaseModel):
    # The account host's opaque id of one document, or of the one container of a `listed`
    # source; shown to every reader of the namespace, so never a secret.
    id: str = Field(..., max_length=MAX_ITEM_ID_BYTES)


# not a setting: the wire bound on the kept decisions a narrowing's preview lists, which
# clients validate against
AFFECTED_DECISIONS_MAX = 100


class WorkerAssignFields(BaseModel):
    """What knowledge.source.worker_assign and its preview send."""

    org: str = Field(..., description="The org.")
    namespace: str = Field(
        ...,
        description="The namespace the copies live in: the agent's own, or a shared one "
        "for a subject that is no agent's.",
    )
    name: str = Field(..., max_length=64, description="The source name, unique in the namespace.")
    worker_subject: str = Field(
        ...,
        max_length=256,
        description="The subject whose token syncs the source: an agent's "
        "(sa:<trust>:<agent>), or a service account's that is no agent's.",
    )
    reader: str = Field(
        ...,
        max_length=32,
        description="The reader the worker runs: a lower-case letter, then letters, digits or _.",
    )
    ref: str = Field(
        ...,
        max_length=64,
        description="The host's id of the connection: lower-case letters, digits and -.",
    )
    generation: int = Field(..., description="The connection's generation at the host, from 1.")
    profile_digest: str = Field(
        ..., max_length=64, description="The approved reader profile's SHA-256, 64 hex digits."
    )
    selection: str = Field(
        ...,
        max_length=16,
        description="`selected`: the items are the documents; `listed`: the one item is a "
        "container the worker lists on each pass.",
    )
    changed_since: bool = Field(
        False, description="Ask the container only for what changed since the last pass."
    )
    items: list[KnowledgeSourceAssignedItem] = Field(
        ...,
        max_length=MAX_ASSIGNED_ITEMS,
        description=f"1-{MAX_ASSIGNED_ITEMS} distinct ids of at most {MAX_ITEM_ID_BYTES} bytes "
        "for `selected`, or one container id for `listed`; every reader of the namespace "
        "is shown them, so never a secret.",
    )
    max_documents: int = Field(
        DEFAULT_MAX_DOCUMENTS,
        description="The documents the source keeps, at most; from 1 to the deployment's "
        f"LOOM_KNOWLEDGE_SOURCE_MAX_DOCUMENTS, and never above {MAX_ASSIGNED_DOCUMENTS:,}.",
    )
    paused: bool = Field(False, description="Keep the assignment and stop its sync.")
    access: Literal["namespace", "mirrored"] | None = Field(
        None,
        description="`namespace`: every reader of the namespace reads the copies. "
        "`mirrored`: each copy is read only by the readers its upload's access list admits, "
        "through the namespace's mirror. Left out: `mirrored` for a new mail source "
        "(`shape: email_thread`), `namespace` for any other new source, and a held source "
        "keeps its own access and its permission_lag_bound_s. A new mail source sent "
        "`namespace`, and a held namespace source the call makes a mail source, need "
        "`preview_sha256`.",
    )
    permission_lag_bound_s: int | None = Field(
        None,
        ge=60,
        le=604_800,
        description="Seconds a copy's access list is trusted after the worker read it: at "
        "least twice the sync interval and at most "
        "LOOM_KNOWLEDGE_SOURCE_PERMISSION_LAG_MAX_SECONDS. Sent only with access=mirrored; "
        "access=mirrored without it resets the bound to the deployment's default, "
        "LOOM_KNOWLEDGE_SOURCE_ACL_STALE_SECONDS raised to twice the sync interval, and a "
        "call that leaves access out keeps the held source's bound.",
    )
    discover_org_wide: bool | None = Field(
        None, description=_DISCOVER_ORG_WIDE + "; null: off for a new source, kept for a held one."
    )
    identity_stream: bool | None = Field(
        None,
        description="Whether the worker also reads the source's users and groups, in identity "
        "turns of their own under the source's upstream budget: users become entity records "
        "of `identity_kind` in this namespace, and a mirrored source's group memberships "
        "admit their members to copies whose access list names the group while the "
        "memberships are within the source's permission_lag_bound_s. null: off for a new "
        "source, kept for a held one.",
    )
    identity_kind: str | None = Field(
        None,
        pattern=f"^{IDENTITY_KIND_PATTERN.pattern}$",
        description="The entity kind the source's users are recorded as, a kind the "
        "namespace's ontology defines. null: person for a new source, kept for a held one.",
    )
    owner_webhook: str | None = Field(
        None,
        max_length=64,
        description="Of a `table` or `push` source: the webhook_id of a webhook of this "
        "namespace that takes source.erasure_notice, told when an erasure removes documents of "
        "the source so the owner erases its own copy; '' clears it, null keeps the source's. "
        "Set only once every live process stores it (503 OVERLOADED `rollout_incomplete`).",
    )
    derived: bool | None = Field(
        None,
        description="Of a `table` or `push` source: its documents are produced from Loom "
        "reads, so an entry that sends neither labels nor derived_from_run is refused; null "
        "keeps the source's. Set only once every live process stores it (503 OVERLOADED "
        "`rollout_incomplete`).",
    )
    shape: Literal["email_thread"] | None = Field(
        None,
        description="`email_thread`: the source is a mail source, which names the mailboxes "
        "it reads in `mailboxes`, each thread one document. Sent with mailboxes; taken only "
        "once every live process reads mail sources (503 OVERLOADED `rollout_incomplete`).",
    )
    mailboxes: list[str] | None = Field(None, max_length=MAILBOXES_MAX, description=_MAILBOXES)
    mailbox_attestations: list[KnowledgeSourceMailboxAttestation] | None = Field(
        None, max_length=MAILBOXES_MAX, description=_ATTESTATIONS, fail_fast=True
    )
    mailbox_credential_ack: bool | None = Field(None, description=_CREDENTIAL_ACK)
    mine_decisions: bool | None = Field(
        None,
        description="Whether decisions are mined from the copies; null on the first "
        "assignment takes the default for the source's origin, reported in `applied`, and on "
        "a later change keeps the stored value. true is refused (BAD_CONFIG, the preview "
        "too) for a mirrored source whose terms in force bound how long its copies are kept, "
        "which is not mined under them; send null to keep the stored value on such a source.",
    )
    collection_wide_ack: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        description="Of a source read by every reader of the namespace that needs one: "
        + _ACK_HASH
        + " An assignment from a bot, a service token or over MCP stores the source due "
        "instead. Ignored by the preview.",
    )
    upstream_rights: Literal["per_item", "none"] | None = Field(
        default=None,
        description=_UPSTREAM_RIGHTS
        + " A source that does not hold `none` takes it only from a person over HTTP (403 "
        "person_only). Left out, a held source keeps its own.",
    )
    external_senders: ExternalSenders | None = Field(None, description=_EXTERNAL_SENDERS)
    sender_exclusions: list[SenderExclusion] | None = Field(
        None, max_length=SENDER_EXCLUSIONS_MAX, description=_SENDER_EXCLUSIONS
    )
    automated_senders: AutomatedSenders | None = Field(None, description=_AUTOMATED_SENDERS)
    attachment_names: AttachmentNames | None = Field(None, description=_ATTACHMENT_NAMES)
    preview_sha256: str = Field(
        "",
        pattern=r"^([0-9a-f]{64})?$",
        description="Required when the call widens who reads the copies: a switch from "
        "mirrored to namespace, a new mail source sent `access: namespace`, or a held "
        "namespace source the call makes a mail source. The preview_sha256 of "
        "knowledge.source.worker_assign_preview for the same call, which holds while the "
        "source's version (of a switch), the access and the live grants made on the "
        "namespace itself are unchanged, and of a mail source its worker_subject, "
        "profile_digest, mailboxes and sender fields. Ignored by the preview and by any "
        "other call.",
    )
    modes: ModesField = None
    lag_bounds: LagBoundsField = None
    terms: TermsField = None
    deletion_lag_action: DeletionLagActionField = None


# How an assignment switches a held source's access: `narrow`, namespace to mirrored;
# `widen`, mirrored to namespace; '' for none.
AccessSwitch = Literal["", "narrow", "widen"]
# The most grant subjects a narrowing's preview lists in `losing_reach`.
LOSING_REACH_MAX = 200  # not a setting: a wire bound clients validate against


class AffectedDecision(BaseModel):
    """A kept decision with a version a narrowing moves or states again, with its versions."""

    memory_key: str
    scenario: Annotated[str, CONTENT] = Field(
        "",
        description="'' for a sensitive decision, and for one whose row the caller does not read.",
    )
    moving: list[str] = Field(
        default_factory=list,
        description="Versions only the source's documents support: they move to decisions "
        "only each document's readers see.",
    )
    staying: list[str] = Field(
        default_factory=list,
        description="Versions another of the collection's sources supports, or no document "
        "of this one: they stay readable to every reader.",
    )
    rederive: list[str] = Field(
        default_factory=list,
        description="Of `staying`, those whose text a document of this source gave: their "
        "text is stated again from the collection's other sources, and moves when it cannot "
        "be.",
    )


class DecisionSwitchPreview(BaseModel):
    """The decisions mined from a source's copies that a switch of its access concerns.

    Counted from their lineage: only decisions the source's copies alone support, and one
    a person stands behind only while one of those copies is held. A widening moves the
    `move` decisions into the namespace with their ids and keys and removes the `retire`
    ones, which the namespace's copies are mined for again; a narrowing retires the
    `retire` ones, which the mirror's copies are mined for again, and splits by version
    every kept decision the source's copies support, the `move` ones among them. On a
    narrowing, `retire` also counts the unreviewed decisions another source supports that
    it retires, and `affected` lists the kept decisions with a version that moves or is
    stated again."""

    move: int = Field(
        0,
        ge=0,
        description="Decisions mined from the source's copies that a person confirmed, "
        "pinned or edited, or whose outcome was recorded.",
    )
    retire: int = Field(
        0,
        ge=0,
        description="Decisions mined from the source's copies that nobody reviewed.",
    )
    affected: list[AffectedDecision] = Field(
        default_factory=list,
        max_length=AFFECTED_DECISIONS_MAX,
        description="With a narrowing: the kept decisions with a version that moves or is "
        "stated again, by key, at most 100.",
    )
    affected_total: int = Field(
        0,
        ge=0,
        description="With a narrowing: how many kept decisions have a version that moves or "
        "is stated again, `affected` listing at most 100.",
    )


class KnowledgeSourceWorkerAssignInput(PerItemInput, WorkerAssignFields, AudienceInput):
    """Assign a document source to a worker subject, or change that assignment: the
    subject's own token then syncs the source into this namespace, where every reader of
    the namespace reads its copies, or with `access: mirrored` into the namespace's
    mirror, where each copy is read by the readers its upload's access list admits; a
    mirrored assignment answers 503 OVERLOADED `rollout_incomplete` until every live
    process stores access lists. A new mail source (`shape: email_thread`) sent no
    `access` is mirrored, each thread read by its mailbox's delegates or members
    (BAD_CONFIG `mirrored_sources_off` where mirrored sources are off); one sent
    `access: namespace` widens that, so it needs the `preview_sha256` of its preview as
    a switch to `namespace` does, and so does a held namespace source the call makes a
    mail source. Another `access` switches a held source: its copies at
    the previous home are retired and its next turn, once they are gone, sends every
    document again to the new one. A switch to `mirrored` applies at once: the decisions
    mined from the copies that nobody reviewed are removed, and each version of a kept
    decision only the copies support moves to a decision only each document's readers see.
    A switch to `namespace` widens who reads the copies, so it needs the `preview_sha256`
    of knowledge.source.worker_assign_preview for the switch (409 PRECONDITION_FAILED,
    `reason` `preview_required` without it, `preview_changed` when the preview no longer
    holds), and then moves the decisions people confirmed, pinned or edited into the
    namespace and removes the unreviewed ones (any later assignment moves those it left,
    named `decisions_left` in `degraded`); a switch while the previous one's copies are
    being retired answers SOURCE_RETIRING, and one that waits for every live process to
    read a switch answers 503 OVERLOADED `rollout_incomplete`. A namespace administrator
    other than the worker subject assigns, and the subject's kind decides the namespace
    (SOURCE_WORKER_NAMESPACE): an agent's subject syncs only the agent's own namespace;
    any other subject, a service account that runs a worker for a team, syncs only a
    shared namespace, one that is no agent's own and takes a shared source. Only a
    service account calling as itself is ever given a sync pass, so a source that names
    a person is accepted and never synced. The assignment names a reader, the host's id
    of a connection and the documents; its own fields hold no address, tool name or
    credential, which the host's tool channel adds, and an item id is the host's opaque
    id, shown to every reader of the namespace. A call that changes nothing writes
    nothing. Only the subject that assigned the source changes it
    (SOURCE_MANAGED_BY_REGISTRANT); another worker subject, reader or connection is a
    remove and a new assignment (SOURCE_REPLACED), under another name or, once the
    removed source's copies are retired, the same one: until then the name answers
    SOURCE_RETIRING. Refused while the agent has lent its namespace to another agent
    (SOURCE_WORKER_NAMESPACE_SHARED). A `push` source, whose documents the owner's own
    service sends on the worker turn protocol (the SDKs' PushSession), is assigned with
    the push contract's profile digest, selection `listed` and the one item `*`
    (BAD_CONFIG names each field that differs); its turn is full only when the owner
    asks for a full one. `modes`, `lag_bounds` and `terms` set the source's contract as
    knowledge.source.update does; a new profile digest has no qualification report yet,
    so any rung but `none` waits for one (BAD_CONFIG `rung_unproven`)."""


class KnowledgeSourceWorkerAssignOutput(AudienceEcho):
    # The source assigned.
    name: str
    # The registration's id: the same across changes, new after a remove.
    source_id: str
    # Whether this call made the source.
    created: bool = False
    # Whether this call wrote the source's registry row, its card or its mining switch,
    # false when the assignment was already as sent and it cleared nothing the source held;
    # a contract change shows in `contract`.
    changed: bool = False
    mailboxes: list[KnowledgeSourceMailbox] | None = Field(
        None,
        exclude_if=lambda value: value is None,
        description="Of a call that sends a mail field: each mailbox with the verdict decided "
        "now; left out otherwise.",
    )
    mail_terms_line: str | None = Field(
        None,
        exclude_if=lambda value: value is None,
        description=_MAIL_TERMS_LINE + " Of a call that sends a mail field; left out otherwise.",
    )
    external_senders_effective: ExternalSenders | None = Field(
        None,
        exclude_if=lambda value: value is None,
        description=_EXTERNAL_EFFECTIVE + " Of a call that sends a mail field; left out otherwise.",
    )
    switch: AccessSwitch = Field(
        "",
        description="How this call switched who reads the source's copies: `narrow` "
        "(namespace to mirrored) or `widen` (mirrored to namespace); '' for no switch. The "
        "copies at the previous home are being retired, and the next turn, once they are "
        "gone, sends every document again.",
    )
    contract: ContractView | None = Field(
        default=None,
        description="The source's contract after the call; null when the call set no "
        "contract field and approved no revision of the source's spec.",
    )
    applied: list[Applied] = Field(
        default_factory=list,
        description="What the call stored that it did not ask for: the default the call "
        "that made the source took, a `mine_decisions` entry with the switch stored "
        "(`served`) and the setting that chose it; and an acknowledgement or a declaration "
        "left due, `collection_wide_ack` with reason acknowledgement_due or `upstream_rights` "
        "with reason declaration_due, when the source was assigned by a bot, a service token "
        "or over MCP, or before every live process keeps them.",
    )
    mining_origin: str = Field(
        default="",
        description="What the documents of the source this call made are mined as (email or "
        "document); '' on a later call and for a source whose documents are never mined.",
    )


class KnowledgeSourceWorkerAssignPreviewInput(PerItemInput, WorkerAssignFields, AudienceInput):
    """Preview an assignment of a document source to a worker subject and write nothing.
    Send the exact input of knowledge.source.worker_assign: the call makes every check
    the assignment makes, answers the refusal the assignment would, and otherwise says
    who will read the source's copies, whether a copy is stored, whether documents that
    match later are included and how many items are named. For a switch of a held
    source's `access` it also says which way, the copies the source holds now and, for a
    switch to `namespace`, the `preview_sha256` the assignment confirms it with, and for
    either way the people who read the copies and the decisions mined from them that move
    with them or retire; a switch to `mirrored` also names the grant subjects who lose
    reach and the kept decisions whose versions move or are stated again. It takes no
    lease, so it describes the moment it read: the assignment makes every check again."""


class KnowledgeSourceWorkerAssignPreviewOutput(AudienceEcho):
    # The source's name as the assignment would store it.
    name: str
    # The stored source's id when the assignment would change it or leave it as it is;
    # '' when it would make the source, whose id the assignment makes.
    source_id: str = ""
    # Whether the assignment would make the source.
    created: bool
    # Whether the assignment would write a row; false when the stored assignment is
    # already as sent and the caller's assignment clears nothing it holds.
    changed: bool
    # Who will read the copies, as knowledge.source.list and knowledge.source.inspect
    # then answer it for the source.
    access_rule: KnowledgeSourceAccessRule
    # Whether a copy of each document is stored; true for an assigned source.
    stores_copy: bool
    # Whether documents the items do not name now are included later: true for `listed`,
    # whose container the worker lists on each pass; false for `selected`.
    includes_later_matches: bool
    # How many items the assignment names.
    item_count: int
    # For a mirrored assignment, the deployment's limits of `permission_lag_bound_s` in
    # seconds: its least (twice the sync interval), its most and the bound a copy's list
    # gets when none is sent; 0 each for a namespace assignment.
    permission_lag_bound_min_s: int = 0
    permission_lag_bound_max_s: int = 0
    permission_lag_bound_default_s: int = 0
    switch: AccessSwitch = Field(
        "",
        description="How the assignment switches a held source's access: `narrow` "
        "(namespace to mirrored: the copies stop being shown to every reader at once, and "
        "each document is sent again with its list), `widen` (mirrored to namespace: every "
        "reader of the namespace then reads the copies); '' for no switch.",
    )
    copies: int = Field(
        0,
        description="With a switch: the source's live copies now, where they live now; in the "
        "namespace, those the caller's labels let it read.",
    )
    access_stale: int = Field(
        0,
        description="With a switch of a mirrored source: of `copies`, those whose access list "
        "is past the source's bound now; 0 otherwise.",
    )
    # With a switch, a new mail source sent `access: namespace`, or a held namespace source
    # the call makes a mail source: the people who read the copies now (narrow) or will
    # (widen), through grants on the namespace and its ancestors, each group expanded
    # through its members, the count a collection-wide source's acknowledgement records; 0
    # otherwise.
    readers: int = 0
    losing_reach: list[str] = Field(
        default_factory=list,
        max_length=LOSING_REACH_MAX,
        description="With a narrowing: every reader of the collection: the subjects of live "
        "grants on it and on each parent above it you can see. A token's namespace claim "
        "reads an ordinary namespace without a grant and is not listed. After the switch "
        "each reads only the items whose list, sent by the worker's next full turn, names "
        "them.",
    )
    losing_reach_truncated: bool = Field(
        False,
        description="More readers than listed: over 200, or a parent you cannot see grants "
        "someone not listed.",
    )
    decisions: DecisionSwitchPreview | None = Field(
        None,
        description="With a switch: the decisions mined from the source's copies that move "
        "or retire and, with a narrowing, the kept decisions with a version that moves or is "
        "restated, outside `preview_sha256`; null otherwise or when your labels may hide a "
        "row.",
    )
    mailboxes: list[KnowledgeSourceMailbox] | None = Field(
        None,
        exclude_if=lambda value: value is None,
        description="Of a call that sends a mail field: each mailbox with the verdict decided "
        "now, as the assignment would answer it; left out otherwise.",
    )
    mail_terms_line: str | None = Field(
        None,
        exclude_if=lambda value: value is None,
        description=_MAIL_TERMS_LINE + " Of a call that sends a mail field, under the terms "
        "the call sends, or else the card's; left out otherwise.",
    )
    external_senders_effective: ExternalSenders | None = Field(
        None,
        exclude_if=lambda value: value is None,
        description=_EXTERNAL_EFFECTIVE + " Of a call that sends a mail field; left out otherwise.",
    )
    preview_sha256: str = Field(
        "",
        description="With a widening (a switch to namespace, a new mail source sent "
        "`access: namespace`, or a held namespace source the call makes a mail source): "
        "send it with knowledge.source.worker_assign to confirm the call; '' otherwise. It "
        "covers the source (its id and version for a switch; of a mail source, its worker "
        "subject, spec digest, mailboxes and sender fields), the access it takes and the "
        "live grants made on the namespace itself, never the counts.",
    )
    paths: list[KnowledgeSourcePathOffer] = Field(
        default_factory=list,
        description="The Who reads offers, each an `access` value the assignment takes, "
        "offered once every live process stores it.",
    )
    exposure: KnowledgeSourceExposure | None = Field(
        default=None,
        description="What the source exposes, when an offer, or the source as the "
        "assignment would store it, needs the acknowledgement; null otherwise.",
    )
    reader_count: int | None = Field(
        default=None, description="With `exposure`: the people the namespace's grants admit."
    )
    ack_hash: str = Field(
        default="",
        description="With `exposure`: send it as collection_wide_ack with the assignment; "
        "'' otherwise.",
    )
    spec: WorkerSpecSummary | None = Field(
        None,
        description="What the spec of `profile_digest` is proven to do, from the newest "
        "qualification report of that digest on a source of this namespace. Null when no "
        "source here holds one. The ceiling is judged for the source as this assignment "
        "would store it, its access included.",
    )


# The most registrations one consolidation retires, and the most people, grants, item
# addresses and sources one of its answers names.
CONSOLIDATE_RETIRING_MAX: Final = 10  # not a setting: wire bounds clients validate against
CONSOLIDATE_NAMED_MAX: Final = 200  # not a setting: a wire bound, as the one above
CONSOLIDATE_OFFERS_MAX: Final = 50  # not a setting: a wire bound, as the one above
CONSOLIDATE_OPENS_MAX: Final = 20  # not a setting: a wire bound, as the one above


class KnowledgeSourceConsolidateInput(BaseModel):
    """Consolidate registrations of one upstream tenant into one: `survivor` stays and each
    of `retiring` is retired once the survivor holds what it holds. For an org admin who
    administers every collection named, over HTTP; a person confirms. A dry run (the
    default) answers who would lose reach, the grants that keep it, the items only a
    retiring copy holds and the rows citing them, and the `preview_sha256` the confirm
    sends back. 409 consolidation_blocked while the survivor's items are stored more than
    1.05 times per item across the tenant's other registrations kept without a reason, or
    its permission clock has been past its bound for more than 7 days or is not known; 409
    copies_unresolved while a registration's copies cannot be found; 409
    labels_not_repointable while a labelled or kept row carries a per-item copy of an item
    a collection-wide survivor holds. Where a registration it counts is read per item, whose
    copies each item's list admits, a request with a principal, or narrowed to an audience,
    is answered no count (read_per_item). With neither extend nor keep_reason its dry run
    answers the hash and its confirm retires every registration named without counting:
    the survivor's copies per item are not checked, and the labels and decision edges
    citing every copy are re-pointed. Its confirm is refused 422
    per_item_into_collection_wide for a registration read per item retiring into a survivor
    read collection-wide, and otherwise 422 read_per_item with extend or keep_reason: pick a
    survivor read per item, or send neither option, or grant the readers who lose reach
    first, add the duplicate's items to a survivor that reads an item list with
    knowledge.source.update (add_items), then remove the duplicate with
    knowledge.source.remove, or record its duplicate_reason. A caller whose labels may hide
    a copy in a namespace it counts is answered no count, and its confirm is refused 422
    labels_leave_rows_out. While its removal entries cannot be judged (they or its label
    scope cannot be read, the gate check of a lapsed one cannot verify, or the org holds
    more than label_removals_max), it is answered no count and its confirm is refused 503
    label_state_unavailable: past the bound, again until the org holds fewer entries or an
    operator raises LOOM_LABEL_REMOVALS_MAX."""

    org: str = Field(..., description="The org.")
    survivor: KnowledgeSourceRegistration = Field(
        ..., description="The registration that stays: an active central source of the tenant."
    )
    retiring: list[KnowledgeSourceRegistration] = Field(
        ...,
        min_length=1,
        max_length=CONSOLIDATE_RETIRING_MAX,
        description="The registrations of the same tenant to retire, at most 10.",
    )
    dry_run: bool = Field(True, description="Answer what the confirm would do; change nothing.")
    preview_sha256: str = Field(
        "",
        pattern=r"^([0-9a-f]{64})?$",
        description="The confirm: the dry run's preview_sha256 for the same values.",
    )
    extend: bool = Field(
        False,
        description="Add the entries of each retiring registration's item list that the "
        "survivor's lacks, for each that holds items the survivor does not, and leave it in "
        "place; 422 not_extendable where none can be added.",
    )
    keep_reason: _Reason = Field(
        "",
        description="Keep each retiring registration that holds items the survivor does not, "
        "with this reason as its duplicate_reason; it stays in Duplicates.",
    )


class ConsolidateOpened(BaseModel):
    """Another source an offered grant opens, and its items."""

    namespace: str = Field(description="The source's namespace: the survivor's or one under it.")
    name: str = Field(description="The source's name.")
    items: int | None = Field(
        0,
        ge=0,
        description="Item addresses it holds a live copy of; null where your labels may hide "
        "a copy in its namespace.",
    )


class ConsolidateGrantOffer(BaseModel):
    """A grant that keeps readers of a retiring copy reading: confirm it with grants.create
    (its dry run first where `renewal` lists sources), then run the consolidation's dry run
    again."""

    namespace: str = Field(description="The survivor's namespace, never a child of it.")
    subject: str = Field(
        description="Who the grant is to: a person, a group, or everyone on a collection."
    )
    # The role granted: reader.
    role: Literal["viewer"] = "viewer"
    keeps: int = Field(
        0,
        ge=0,
        description="The people named in losing_reach the grant keeps reading; a grant to "
        "everyone also keeps the org's other people.",
    )
    opens: list[ConsolidateOpened] = Field(
        default_factory=list,
        max_length=CONSOLIDATE_OPENS_MAX,
        description="At most 20, by namespace and name, of the other sources the grant opens: "
        "those at and under the namespace that every reader of their namespace reads, each "
        "listed only where you read its namespace; a source read per item or by its owner "
        "alone is not listed.",
    )
    opens_truncated: bool = Field(
        False,
        description="More such sources than `opens` lists: past 20. A source in a namespace "
        "you do not read, or read per item or by its owner alone, is not counted.",
    )
    renewal: GrantRenewalPreview = Field(
        default_factory=GrantRenewalPreview,
        description="What grants.create renews with it: the acknowledgements it widens and "
        "the preview_sha256 that grant sends.",
    )


class ConsolidateRetiring(BaseModel):
    """One retiring registration: what it holds against the survivor and what the confirm
    does with it. Each count is null, and the answer's `counts_withheld` true, for a caller
    whose labels may hide a copy in a namespace the consolidation counts, and for a request
    with a principal, or narrowed to an audience, where a registration it counts is read
    per item."""

    namespace: str = Field(description="The registration's namespace.")
    name: str = Field(description="The registration's name.")
    items: int | None = Field(
        0, ge=0, description="Item addresses it holds a live copy of; null when counts_withheld."
    )
    shared: int | None = Field(
        0,
        ge=0,
        description="Of those, the items the survivor holds too; null when counts_withheld.",
    )
    only_here: int | None = Field(
        0, ge=0, description="Items only this registration holds; null when counts_withheld."
    )
    only_here_named: list[str] = Field(
        default_factory=list,
        max_length=CONSOLIDATE_NAMED_MAX,
        description="The addresses of items only it holds, each only where its list admits "
        "the caller and a read serves it, at most 200; the rest are counted in `only_here`. "
        "Empty when counts_withheld.",
    )
    only_here_named_truncated: bool | None = Field(
        False,
        description="More items only it holds than `only_here_named` names; null when "
        "counts_withheld.",
    )
    labelled_rows: int | None = Field(
        0,
        ge=0,
        description="Labelled and kept rows carrying a per-item copy of an item only it "
        "holds, among the first 2,000 of its copies, at most 1,000: served to nobody after "
        "it is retired, and listed label_item_gone; 0 for one read collection-wide. Null "
        "when counts_withheld, as it is for every request with a principal where a "
        "registration is read per item.",
    )
    labelled_rows_truncated: bool | None = Field(
        False,
        description="More such rows than counted: past 1,000, or among copies not read; null "
        "where labelled_rows is.",
    )
    decisions: int = Field(
        0, ge=0, description="Served decisions mined from its copies in its namespace."
    )
    decisions_kept: int = Field(
        0,
        ge=0,
        description="Of those, the decisions a person confirmed or pinned, or whose outcome "
        "was recorded: they stay, citing the survivor's copy where it holds the item.",
    )
    extendable: bool = Field(
        False,
        description="Whether `extend` can add its items to the survivor's: the survivor reads "
        "an item list that lacks an entry of its list.",
    )
    outcome: Literal["retire", "extend", "keep"] | None = Field(
        "retire",
        description="What the confirm does: retire it; extend the survivor's items and "
        "leave it until the survivor holds them; or keep it with keep_reason. Null when "
        "counts_withheld and extend or keep_reason is sent, which only_here decides for.",
    )
    done: bool = Field(False, description="A confirm: whether its outcome is in place.")


class KnowledgeSourceConsolidateOutput(BaseModel):
    org: str = Field(description="The org.")
    survivor: KnowledgeSourceRegistration = Field(description="The registration that stays.")
    dry_run: bool = Field(description="Whether this answers a dry run, which changed nothing.")
    retiring: list[ConsolidateRetiring] = Field(
        default_factory=list,
        description="Each registration named to retire: what it holds against the survivor "
        "and what the confirm does with it, in the order sent.",
    )
    losing_reach: list[str] = Field(
        default_factory=list,
        max_length=CONSOLIDATE_NAMED_MAX,
        description="A dry run: people who read a copy the confirm retires, or may retire "
        "where its outcome is null, not one it keeps or extends, through grants and would not "
        "read the survivor, each named only where "
        "you may list a grant that admits them, sorted, at most 200; `everyone` stands for "
        "the org's people when such a copy is granted to everyone, and `public` for a public "
        "grant on one.",
    )
    losing_reach_truncated: bool = Field(
        False,
        description="More lose reach than `losing_reach` names: past 200, or admitted only "
        "by a grant on a collection above a retiring one that you may not list.",
    )
    losing_reach_count: int = Field(
        0,
        ge=0,
        description="A dry run: how many people lose reach, named or not; with `everyone` in "
        "`losing_reach`, the org's people who would not read the survivor.",
    )
    offers: list[ConsolidateGrantOffer] = Field(
        default_factory=list,
        max_length=CONSOLIDATE_OFFERS_MAX,
        description="A dry run: the grants that keep `losing_reach` reading, at most 50.",
    )
    preview_sha256: str = Field(
        "",
        description="A dry run: send it back to confirm. It covers the registrations, the "
        "options and the live grants on every collection named and above, never the counts. "
        "'' when counts_withheld, except under read_per_item with neither extend nor "
        "keep_reason sent, whose confirm retires every registration named without counting, "
        "unless a registration read per item retires into a survivor read collection-wide.",
    )
    counts_withheld: bool = Field(
        False,
        description="True when a registration the consolidation counts is read per item "
        "(read_per_item), or your labels may hide a copy in a namespace it counts, or the "
        "org's removal entries could not be read or number more than label_removals_max: "
        "each retiring registration's counts are null and no item is named. The same "
        "caller's confirm is refused 422 labels_leave_rows_out where its labels may hide a "
        "copy, or 503 label_state_unavailable while the entries cannot be judged; under "
        "read_per_item it runs without counting where preview_sha256 is answered.",
    )
    read_per_item: bool = Field(
        False,
        description="True when the counts are withheld because a registration the "
        "consolidation counts is read per item, whose copies each item's list admits: only "
        "a request with no principal and not narrowed to an audience is answered them. With "
        "neither extend nor keep_reason the confirm retires every registration named without "
        "counting, except a registration read per item into a survivor read collection-wide "
        "(422 per_item_into_collection_wide); otherwise an option is refused 422 "
        "read_per_item. Else "
        "finish by hand: grant the readers who lose reach first, add the duplicate's items to "
        "a survivor that reads an item list with knowledge.source.update (add_items), then "
        "remove the duplicate with knowledge.source.remove, or record its duplicate_reason.",
    )
