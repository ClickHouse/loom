"""Wire models of `erasure.speaker_preview`, where one person's words are in a
namespace's meetings and chats and what an erasure of them would change, and of
`erasure.suppressions_list` and `erasure.suppressions_remove`, the words a speaker erasure
keeps out of later writes (docs/architecture/speaker-erasure.md)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from server.core.hashing import valid_unicode
from server.core.input_bounds import ClosedModel
from server.erasure.domain.person_hash import name_tokens, strong_tokens
from server.erasure.domain.scopes import MAX_PREVIEW_DOCUMENTS, MAX_SPEAKER_NAMESPACES
from server.operations.reply_shape import ReplyChars

# How a document names the person, strongest first (`speaker_match.STRONG_BASES`, then a
# name alone).
MatchBasis = Literal["email", "uid", "slack_id", "name_only"]
UncheckedReason = Literal[
    "no_participant_emails",
    "no_participants_stored",
    "slack_email_scope_missing",
    "slack_unreachable",
    "names_only",
    "mirrored_source",
]
MAX_IDENTIFIERS = 20  # not a setting: wire contract, per identifier kind
# What an answer carried into a later preview holds. A namespace lists at most
# MAX_PREVIEW_DOCUMENTS live and as many deleted documents.
_MAX_ADDRESSES = 2 * MAX_PREVIEW_DOCUMENTS
_MAX_ADDRESS_CHARS = 2_048  # not a setting: wire contract, a document's source address
_MAX_NAMES = 200  # not a setting: wire contract, the matched names of one document
_MAX_NAME_CHARS = 1_024  # not a setting: wire contract, one speaker label
_MAX_TURNS = 50_000  # not a setting: wire contract, the selected turns of one document
_Address = Annotated[str, Field(max_length=_MAX_ADDRESS_CHARS)]
_Names = Annotated[
    list[Annotated[str, Field(max_length=_MAX_NAME_CHARS)]],
    Field(max_length=_MAX_NAMES, fail_fast=True),
]
_TurnHashes = Annotated[
    list[Annotated[str, Field(max_length=64)]], Field(max_length=_MAX_TURNS, fail_fast=True)
]
_AddressCount = Field(max_length=_MAX_ADDRESSES, fail_fast=True)
_NamesByAddress = Annotated[dict[_Address, _Names], _AddressCount]
_TurnsByAddress = Annotated[dict[_Address, _TurnHashes], _AddressCount]
_RevisionByAddress = Annotated[dict[_Address, Annotated[int, Field(ge=0)]], _AddressCount]


class SpeakerIdentifiersInput(ClosedModel):
    """One person's identifiers. Send at least one."""

    emails: list[Annotated[str, Field(min_length=3, max_length=320)]] = Field(
        default_factory=list,
        max_length=MAX_IDENTIFIERS,
        description="Email addresses of the person, the most precise identifier: they match "
        "Zoom participants and Slack members.",
    )
    slack_user_ids: list[Annotated[str, Field(pattern=r"^[UW][A-Z0-9]{2,20}$")]] = Field(
        default_factory=list,
        max_length=MAX_IDENTIFIERS,
        description="Slack member ids (U…); usually not needed, since Loom finds them from the "
        "email when the Slack app may read emails.",
    )
    speaker_names: list[Annotated[str, Field(min_length=2, max_length=120)]] = Field(
        default_factory=list,
        max_length=MAX_IDENTIFIERS,
        description="Names exactly as transcripts show them; a name can match other people "
        "of the same name.",
    )

    @model_validator(mode="after")
    def _checked(self) -> SpeakerIdentifiersInput:
        if not (self.emails or self.slack_user_ids or self.speaker_names):
            raise ValueError("identifiers: give at least one email, Slack member id or name")
        for email in self.emails:
            local, at, domain = email.strip().partition("@")
            if not at or not local or not domain or not valid_unicode(email):
                raise ValueError("identifiers.emails: each value is an email address")
        for name in self.speaker_names:
            if not valid_unicode(name) or not strong_tokens(name_tokens(name)):
                raise ValueError(
                    "identifiers.speaker_names: each name has at least 3 letters, as "
                    "transcripts show it"
                )
        return self


class ErasureSpeakerPreviewInput(ReplyChars):
    """Preview one person's words in the meetings and chats of one or more namespaces:
    the documents and turns that match, what could not be checked, names the person may
    appear under, titles that name them, documents on legal hold, and the decisions that
    quote or name them. Writes the preview record, which a confirmation reads by the
    answer's preview_id (addresses, revisions and hashes, kept 90 days), and an audit row
    with hashed identifiers. ["*"] over more namespaces with meetings or chats in the
    caller's view than erasure_preview_org_max_namespaces is refused 422
    preview_org_too_large. A later minor release stops serving it over MCP: a person
    previews on the dashboard's Erasures tab or with `loom erasure speaker preview`."""

    org: str
    namespaces: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        min_length=1,
        max_length=MAX_SPEAKER_NAMESPACES,
        description='Namespaces to search; ["*"] searches the first 500 namespaces, by name, '
        "that hold meetings or chats (org admin) and lists the rest in unchecked_namespaces.",
    )
    identifiers: SpeakerIdentifiersInput = Field(
        description="The person to look for: at least one email, Slack member id or name, "
        "at most 20 of each."
    )
    selection: dict[str, _NamesByAddress] = Field(
        default_factory=dict,
        max_length=MAX_SPEAKER_NAMESPACES,
        fail_fast=True,
        description="Names to erase per namespace and address (at most 2,000) of an earlier "
        "answer; [] leaves a document out, an address not named erases all its names. "
        "Default {}.",
    )
    earlier: dict[str, _TurnsByAddress] = Field(
        default_factory=dict,
        max_length=MAX_SPEAKER_NAMESPACES,
        fail_fast=True,
        description="Per namespace and address of an earlier answer, its turn_sha256s, which "
        "the answer's changes compare with. Default {}; at most 2,000 addresses a namespace.",
    )
    earlier_revisions: dict[str, _RevisionByAddress] = Field(
        default_factory=dict,
        max_length=MAX_SPEAKER_NAMESPACES,
        fail_fast=True,
        description="Per namespace and address of an earlier answer, its revision; a "
        "document still at it is not reported as changed. Default {}; at most 2,000 a "
        "namespace.",
    )

    @model_validator(mode="after")
    def _star_alone(self) -> ErasureSpeakerPreviewInput:
        if "*" in self.namespaces and self.namespaces != ["*"]:
            raise ValueError('namespaces: ["*"] stands alone')
        return self


class SpeakerPreviewDocument(BaseModel):
    source_uri: str
    title: str
    item_time: datetime | None = None
    item_type: str
    source_name: str = ""
    revision: int
    matched_names: list[str]  # every label matched
    selected_names: list[str]  # the labels an erasure removes; [] = left out
    match_basis: MatchBasis
    turns: int  # selected turns
    turn_sha256s: list[str]  # the selected turns' hashes, sorted
    participant_only: bool = False  # matched as a participant, with no turn
    on_hold: bool = False
    hold_ids: list[str] = Field(default_factory=list)  # "H-7"
    deleted: bool = False  # restorable until erased; an erasure purges it whole
    deleted_at: datetime | None = None  # the tombstone's superseded_at


class SpeakerUnchecked(BaseModel):
    source_name: str
    # None for mirrored_source: a mirror's documents are counted for nobody.
    documents: int | None = None
    reason: UncheckedReason
    hint: str


class SpeakerResolved(BaseModel):
    email: str
    workspace: str
    member_ids: list[str]


class SpeakerSuggestionSource(BaseModel):
    name: str
    items: int


class SpeakerNameSuggestion(BaseModel):
    label: str
    sources: list[SpeakerSuggestionSource]
    sample_turn: str


class SpeakerTitle(BaseModel):
    source_uri: str
    title: str
    matched_text: str
    can_retitle: bool  # False for Slack: Slack owns the channel name
    decisions_citing: int = 0


class SpeakerHeld(BaseModel):
    source_uri: str
    hold_ids: list[str]


class SpeakerQuotingDecision(BaseModel):
    memory_id: str
    namespace: str
    memory_key: str
    outcome: str  # its first 200 characters
    frozen: bool
    frozen_by: str = ""  # pinned | attested | edited | outcome | restored
    source_uri: str = ""


class SpeakerNamingDecision(BaseModel):
    memory_id: str
    namespace: str
    outcome: str


class SpeakerPreviewNamespace(BaseModel):
    namespace: str
    documents: list[SpeakerPreviewDocument]
    # The documents past the listed ones whose turn map names one of the person's keys.
    documents_more: int = 0
    unchecked: list[SpeakerUnchecked]
    resolved: list[SpeakerResolved]
    name_suggestions: list[SpeakerNameSuggestion]
    titles_naming: list[SpeakerTitle]
    held: list[SpeakerHeld]
    decisions_quoting: list[SpeakerQuotingDecision]
    decisions_naming: list[SpeakerNamingDecision]
    # Decisions that quote or name the person in namespaces the caller does not
    # administer: counted, never listed.
    decisions_outside_scope: int = 0
    mentions: int
    changes: list[str]


class ErasureSpeakerPreviewOutput(BaseModel):
    namespaces: list[SpeakerPreviewNamespace]
    # The preview record's id: the erasure request names it, with only the edits of the
    # selection; a request for a record more than 89 days old answers preview_stale.
    preview_id: str
    preview_sha256: str
    leads_with_unchecked: bool  # nothing matched and something could not be checked
    as_of: datetime
    truncated: bool = False  # more matches than listed, or namespaces left unchecked
    # Left unsearched: past the deadline, or past the 500 namespaces of ["*"].
    unchecked_namespaces: list[str] = Field(default_factory=list)


class ErasureSuppressionsListInput(BaseModel):
    """The words kept out after speaker erasures in one namespace: one entry per erased
    person, with counts and never an identifier."""

    org: str
    namespace: str
    limit: int = Field(
        default=50, ge=1, le=200, description="Entries per page, 1 to 200; default 50."
    )
    cursor: str | None = Field(default=None, description="next_cursor of the previous page.")
    person_email: str = Field(
        default="",
        max_length=320,
        description="List only the entry of the person with this email; Loom matches the "
        "email's hash and stores no email.",
    )

    @field_validator("person_email")
    @classmethod
    def _an_email(cls, value: str) -> str:
        if value and "@" not in value:
            raise ValueError("person_email: an email address")
        return value


class SuppressionIdentifierCounts(BaseModel):
    emails: int
    slack_user_ids: int
    speaker_names: int
    # The person's upstream author ids the entry keeps out (a login and a numeric id count
    # as two).
    upstream_ids: int = 0


class SuppressionEntryOut(BaseModel):
    entry_id: str
    identifiers: SuppressionIdentifierCounts
    erasure_id: str
    reference: str
    created_at: datetime
    # The erasure's requester as `erasure.status` answers it; '' once its record is past
    # the ledger's 90 days, or when the caller may not read that erasure.
    requester: str = ""
    # Each document counted once, at its largest drop; drops in a mirrored source's copies
    # are counted for nobody.
    turns_dropped: int
    # Change-history rows written without their text: a change's or an issue's own text
    # once, and its review comments, each counted at its largest drop. Not in
    # `documents_dropped`.
    comments_dropped: int = 0
    # The documents it kept turns out of.
    documents_dropped: int
    last_dropped_at: datetime | None = None
    retitle_later: bool


class ErasureSuppressionsListOutput(BaseModel):
    # Newest first.
    entries: list[SuppressionEntryOut]
    # Pass as `cursor` for the next page; None when this page is the last.
    next_cursor: str | None = None


class ErasureSuppressionsRemoveInput(BaseModel):
    """Stop keeping one erased person's words out of later syncs."""

    org: str
    namespace: str
    entry_id: str = Field(
        pattern=r"^sx_[0-9a-f]{12}$", description="The entry id from erasure.suppressions_list."
    )
    confirm: str = Field(default="", description="The entry id again; required.")


class ErasureSuppressionsRemoveOutput(BaseModel):
    removed: bool  # False: the entry was already removed
    # What removal changes: documents already rewritten stay as they are; later syncs and
    # uploads include the person's turns again.
    returns: str


__all__ = [
    "MAX_IDENTIFIERS",
    "ErasureSpeakerPreviewInput",
    "ErasureSpeakerPreviewOutput",
    "ErasureSuppressionsListInput",
    "ErasureSuppressionsListOutput",
    "ErasureSuppressionsRemoveInput",
    "ErasureSuppressionsRemoveOutput",
    "MatchBasis",
    "SpeakerHeld",
    "SpeakerIdentifiersInput",
    "SpeakerNameSuggestion",
    "SpeakerNamingDecision",
    "SpeakerPreviewDocument",
    "SpeakerPreviewNamespace",
    "SpeakerQuotingDecision",
    "SpeakerResolved",
    "SpeakerSuggestionSource",
    "SpeakerTitle",
    "SpeakerUnchecked",
    "SuppressionEntryOut",
    "SuppressionIdentifierCounts",
    "UncheckedReason",
]
