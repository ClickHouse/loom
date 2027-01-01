"""Wire models of `erasure.speaker_preview`, where one person's words and items are across
a namespace's sources and what an erasure of them would change, and of
`erasure.suppressions_list` and `erasure.suppressions_remove`, the words a speaker erasure
keeps out of later writes (docs/architecture/speaker-erasure.md)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from server.core.content_tag import CONTENT
from server.core.hashing import valid_unicode
from server.core.input_bounds import ClosedModel
from server.core.read_envelope import AudienceEcho, AudienceInput, NextCall
from server.erasure.domain.added_rows import (
    ADDED_PAGE_KEYS,
    MAX_ADDED_PAGES,
    AddedKind,
    Unrecorded,
)
from server.erasure.domain.added_rows import Label as AddedLabel
from server.erasure.domain.keep_out import FormKind
from server.erasure.domain.person_hash import name_tokens, strong_tokens
from server.erasure.domain.scopes import (
    MAX_PREVIEW_DOCUMENTS,
    MAX_SPEAKER_NAMESPACES,
    UUID_PATTERN,
    DecisionReach,
)
from server.erasure.domain.speaker_match import (
    ITEM_ID_FORMS,
    UPSTREAM_KINDS,
    DocRole,
    Step,
    item_id,
    keys_items,
)
from server.knowledge.domain.source_locate import ENTRY_MAX_CHARS
from server.operations.arguments import PerItemInput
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
    "directory_unreadable",
    "no_author_ids",
    "edits_unattributed",
]
# A row of a repository's change history: a merged change, a review comment, an issue, or
# a change's description read back for decisions.
CodeRowKind = Literal["change", "review_comment", "issue", "read_back"]
MAX_IDENTIFIERS = 20  # not a setting: wire contract, per identifier kind
_MAX_UPSTREAM_ID_CHARS = 256  # not a setting: wire contract, one `<kind>:<id>`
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
_SlackId = Annotated[str, Field(pattern=r"^[UW][A-Z0-9]{2,20}$")]
_MAX_MEMORY_ID_CHARS = 64  # not a setting: wire contract, one memory id


class SpeakerIdentifiersInput(ClosedModel):
    """One person's identifiers. Send at least one."""

    emails: list[Annotated[str, Field(min_length=3, max_length=320)]] = Field(
        default_factory=list,
        max_length=MAX_IDENTIFIERS,
        description="Email addresses of the person, the most precise identifier: they match "
        "Zoom participants and Slack members.",
    )
    slack_user_ids: list[_SlackId] = Field(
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
    upstream_ids: list[Annotated[str, Field(min_length=3, max_length=_MAX_UPSTREAM_ID_CHARS)]] = (
        Field(
            default_factory=list,
            max_length=MAX_IDENTIFIERS,
            description="The person's accounts in sources that name authors by an account, each "
            "KIND:ID as the source writes it, at most 20: a code-host login (github:octo) "
            f"finds their change-history rows, and a user id ({', '.join(ITEM_ID_FORMS)}) "
            "their issues, comments and pages. Default [].",
        )
    )
    left_out_slack_user_ids: list[_SlackId] = Field(
        default_factory=list,
        max_length=MAX_IDENTIFIERS,
        description="Slack member ids the preview found from an email that are not this "
        "person's, such as another member's account under a reused email: they match no "
        "document, though one that stores the email beside them still matches by the email, "
        "and an erasure built from the answer leaves them out. Default [].",
    )

    @field_validator("upstream_ids")
    @classmethod
    def _upstream_ids_stored(cls, values: list[str]) -> list[str]:
        return _stored_upstream_ids(values)

    @model_validator(mode="after")
    def _checked(self) -> SpeakerIdentifiersInput:
        if not (self.emails or self.slack_user_ids or self.speaker_names or self.upstream_ids):
            raise ValueError(
                "identifiers: give at least one email, Slack member id, name or upstream id"
            )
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
        if set(self.slack_user_ids) & set(self.left_out_slack_user_ids):
            raise ValueError(
                "identifiers: a Slack member id is given in slack_user_ids or left out in "
                "left_out_slack_user_ids, not both"
            )
        return self


def _stored_upstream_ids(values: list[str]) -> list[str]:
    """The values, each `<kind>:<id>` of a kind a preview searches, a user id written as its
    kind's maps store it (`speaker_match.item_id`): the preview keys the person by that
    form and answers it in `matched_ids`. A user id no map can store would match no one,
    and is refused, as is a code-host login with a `:`, which no login holds."""
    out: list[str] = []
    for value in values:
        kind, sep, ident = value.partition(":")
        ident = ident.strip()
        if not sep or kind not in UPSTREAM_KINDS or not ident or not valid_unicode(value):
            raise ValueError(
                "identifiers.upstream_ids: each is KIND:ID, KIND one of "
                f"{', '.join(UPSTREAM_KINDS)}; give a chat member id as slack_user_ids"
            )
        if not keys_items(kind, ident) and ":" not in ident:
            out.append(value)
        elif stored := item_id(kind, ident):
            out.append(f"{kind}:{stored}")
        else:
            raise ValueError(
                f"identifiers.upstream_ids: a user id is one of {', '.join(ITEM_ID_FORMS)}, "
                "the id as the source's API answers it"
            )
    return out


class AddedRowsPage(ClosedModel):
    """One page of the rows the identifier search found: the documents of one namespace,
    or memory ids, at most 500 of each."""

    namespace: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description="The namespace of the page's documents; null for memory ids from "
        "memory.list answers, each found in the one namespace holding it that you read.",
    )
    documents: list[_Address] = Field(
        default_factory=list,
        max_length=ADDED_PAGE_KEYS,
        fail_fast=True,
        description="Document addresses (source_uri) a knowledge.grep answer listed. Default [].",
    )
    memories: list[Annotated[str, Field(min_length=1, max_length=_MAX_MEMORY_ID_CHARS)]] = Field(
        default_factory=list,
        max_length=ADDED_PAGE_KEYS,
        fail_fast=True,
        description="Memory ids a memory.list answer listed. Default [].",
    )

    @model_validator(mode="after")
    def _documents_name_a_namespace(self) -> AddedRowsPage:
        if self.documents and self.namespace is None:
            raise ValueError("added_rows: a page of documents names their namespace")
        return self


class ErasureSpeakerPreviewInput(ReplyChars, PerItemInput, AudienceInput):
    """Preview one person's words and items across the sources of one or more namespaces:
    the meeting, chat and issue documents and turns that match, each upstream id
    matched with the step that found it, a repository's change-history rows by the
    person's login, the mirrors of per-item sources, what could not be checked, names the
    person may appear under, titles that name them, documents on legal hold, the
    decisions that quote or name them, and the documents, memories and shadow rows built
    from the person's items that quote or name them. Writes the preview record, which a
    confirmation reads by the answer's preview_id (addresses, revisions and hashes, kept
    90 days), and an audit row with hashed identifiers. ["*"] over more namespaces with
    meetings, chats or the person's change history in the caller's view than
    erasure_preview_org_max_namespaces is refused 422 preview_org_too_large. MCP does not
    serve it: a person previews on the dashboard's Erasures tab or with `loom erasure
    speaker preview`."""

    org: str
    namespaces: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        min_length=1,
        max_length=MAX_SPEAKER_NAMESPACES,
        description='Namespaces to search; ["*"] searches the first 500 namespaces, by name, '
        "that hold meetings, chats or the person's change history (org admin) and lists the "
        "rest in unchecked_namespaces.",
    )
    identifiers: SpeakerIdentifiersInput = Field(
        description="The person to look for: at least one email, Slack member id, name or "
        "upstream id, at most 20 of each kind."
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
    preview_id: str | None = Field(
        default=None,
        pattern=UUID_PATTERN,
        description="An earlier answer's preview_id: add the added_rows pages to that "
        "preview's record, or list its added rows from added_cursor, without previewing "
        "again; send the same identifiers. Default null.",
    )
    added_rows: list[AddedRowsPage] = Field(
        default_factory=list,
        max_length=MAX_ADDED_PAGES,
        description="Pages of the documents and memories the identifier search found, at "
        "most 20: each is read again and listed with the lines that name the person, or "
        "answered missing. Default [].",
    )
    added_cursor: str | None = Field(
        default=None,
        description="added_next's cursor: the next page of the added rows listed. Default null.",
    )
    from_erasure: str | None = Field(
        default=None,
        pattern=UUID_PATTERN,
        description="A completed person erasure's id, requested less than 89 days ago, "
        "whose namespaces you administer: this preview of the namespaces sent carries its "
        "added rows and their leave-outs, as many pages as added_rows leaves of 20 a call; "
        "carried_next carries the rest. The documents it left out of its selection are not "
        "carried. Default null.",
    )
    carried_cursor: str | None = Field(
        default=None,
        description="carried_next's cursor: carry the next added rows of the completed "
        "erasure from_erasure named into preview_id's record. Default null.",
    )

    @model_validator(mode="after")
    def _star_alone(self) -> ErasureSpeakerPreviewInput:
        if "*" in self.namespaces and self.namespaces != ["*"]:
            raise ValueError('namespaces: ["*"] stands alone')
        if self.preview_id and self.from_erasure:
            raise ValueError("send preview_id or from_erasure, not both")
        if self.added_cursor and not self.preview_id:
            raise ValueError("added_cursor continues a preview: send its preview_id")
        if self.carried_cursor and not self.preview_id:
            raise ValueError("carried_cursor continues a preview: send its preview_id")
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
    # spoke: a meeting or chat; authored or commented: a written item's body or comments;
    # participant: listed with no turn of the person's (participant_only).
    role: DocRole = "spoke"


class SpeakerUnchecked(BaseModel):
    source_name: str
    # None where the source's documents are not counted: no_author_ids, directory_unreadable.
    documents: int | None = None
    reason: UncheckedReason
    hint: str


class SpeakerMatchedId(BaseModel):
    """One of the person's upstream ids, answered to the requester only.

    The clear id is never stored: the preview record and the saga's ledger detail keep its
    kind, hash and step."""

    kind: str
    id: str  # as the stored items write it
    # person_hash(org, "uid", "<kind>:<id>"): how a keep-out entry's upstream ids hold it.
    # The audit row hashes only the identifiers given, a member id given as a "slack_id".
    id_sha256: str
    # How it was found; `resolved` names the workspace whose lookup found a `slack_id` one.
    step: Step
    # A chat member id's speaker labels in the turns this preview lists.
    display_names: list[str] = Field(default_factory=list)
    # The account's name as its source shows it now: a chat member's, or the login or name
    # a source's user directory holds for an id it found; '' when not read.
    current_name: str = ""
    # A chat member id with no display name in the listed turns and no current name.
    no_display_name: bool = False


class SpeakerCodeRow(BaseModel):
    repository: str
    number: int  # the change's or issue's number
    row_kind: CodeRowKind
    time: datetime | None = None  # merged, commented, opened or queued


class SpeakerMirrorLine(BaseModel):
    """A mirror that keeps copies of a namespace's per-item sources.

    Answered whether or not the person has items there. A person erasure erases the
    person's words in those copies when its request includes the line (`mirrors`), and
    leaves them otherwise. The copies of a source no longer at `mirrored` access are being
    retired by the switch and need no action."""

    code: str  # the mirror's namespace
    sources: list[str]  # the namespace's sources whose copies it holds
    # Of `sources`, those no longer at `mirrored` access, whose copies the switch is retiring.
    retiring: list[str] = Field(default_factory=list)
    count: int | None = None  # the person's live documents there: with auth off only
    # The rows derived from the person's items behind this mirror that the caller may not
    # see listed (a row stored in a mirror, or one whose label carries, or whose sources
    # hold, an item the caller's list check does not admit): with auth off only.
    derived: int | None = None


class SpeakerResolved(BaseModel):
    """The chat member ids found from one of the person's emails.

    Every block the chat member ids key lists them all."""

    email: str
    # The workspace whose lookup found them; '' for the ids only a chat map stores beside
    # the email (S8) or on a participant whose identity holds its key (S10).
    workspace: str
    member_ids: list[str]


class SpeakerSuggestionSource(BaseModel):
    name: str
    items: int


class SpeakerNameSuggestion(BaseModel):
    label: Annotated[str, CONTENT]
    sources: list[SpeakerSuggestionSource]
    sample_turn: Annotated[str, CONTENT]
    # The user id the sampled participant holds, as `identifiers.upstream_ids` takes it
    # (`<kind>:<id>`), which finds that account's items once given; '' for none.
    upstream_id: str = ""


class SpeakerTitle(BaseModel):
    source_uri: str
    title: str
    matched_text: Annotated[str, CONTENT]
    can_retitle: bool  # False for Slack: Slack owns the channel name
    decisions_citing: int = 0


class SpeakerHeld(BaseModel):
    source_uri: str
    hold_ids: list[str]


class SpeakerQuotingDecision(BaseModel):
    memory_id: str
    namespace: str
    memory_key: str
    # Its first 200 characters; '' for a decision whose sensitivity is high.
    outcome: Annotated[str, CONTENT]
    frozen: bool
    frozen_by: str = ""  # pinned | attested | edited | outcome | restored
    source_uri: str = ""
    # `imported` or `external` for a decision whose row or record was copied from outside
    # Loom, `imported` too for one whose row stores no class Loom knows or whose record
    # stores one Loom does not know, so that a reader can fence its outcome as data; ''
    # otherwise.
    source_class: str = ""
    # Kept: only earlier versions or pending proposals quote the person, and an erasure
    # removes their words from them.
    scrub_only: bool = False
    # Kept whatever it quotes: another writer than the decision extractor holds it, and an
    # erasure deletes the extractor's alone. Without `scrub_only` its current version
    # quotes the person and stays as written; their words leave its earlier versions and
    # pending proposals.
    kept: bool = False


class SpeakerNamingDecision(BaseModel):
    memory_id: str
    namespace: str
    # As `SpeakerQuotingDecision.outcome`.
    outcome: Annotated[str, CONTENT]
    # As `SpeakerQuotingDecision.source_class`.
    source_class: str = ""
    # A stored record or a pending proposal links the person as owner or decision maker.
    by_field: bool = False
    # Kept whatever `include_naming_decisions` asks: another writer than the decision
    # extractor holds it, and an erasure deletes the extractor's alone; the person is
    # removed from it instead.
    kept: bool = False


class SpeakerDerivedRow(BaseModel):
    """A document, memory or shadow row built from the person's items, found through the
    provenance it records: a document's `derived_from` source, or a memory's
    `derived_from` edge to an item's address."""

    kind: Literal["document", "memory", "shadow"]
    # The namespace it is served from: a shadow row's target namespace.
    namespace: str
    # A document's address, or a memory's key.
    key: str
    memory_id: str = ""  # a memory's or shadow row's
    # `quotes`: its text holds a run of the person's words from one of its sources;
    # `names`: it names the person and quotes none of their words.
    basis: Literal["quotes", "names"]
    # How it links to the person: the relation and the item address it names.
    path: str
    summary: Annotated[str, CONTENT]  # a document's title or a memory's value, cut to 200


# The kinds of row an erasure leaves outside its reach: a decision, or a derived row.
OutsideKind = Literal["decision", "document", "memory", "shadow"]


class SpeakerOutsideRow(BaseModel):
    """A row an earlier erasure of this person left outside its reach.

    A decision, document, memory or shadow row it found quoting or naming the person in a
    namespace it did not reach. This preview's confirmation judges it against the
    person's words its sources held when it was left, and erases it while it quotes them
    (or names them, when names are included)."""

    kind: OutsideKind
    # The namespace it is served from: a shadow row's target namespace.
    namespace: str
    # A decision's or memory's key, or a document's address.
    key: str
    # A decision's, memory's or shadow row's agent, user and session, which with its
    # namespace and key name it; '' for a document.
    agent: str = ""
    user_id: str = ""
    session_id: str = ""
    # `quotes`: it quoted the person's words when it was left; `names`: it named them.
    basis: Literal["quotes", "names"]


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
    # Decisions that quote or name the person in namespaces the caller administers that
    # are not listed: past the 500 of their list, or a row the caller's label scope leaves
    # out. Counted, never listed; an erasure judges them as it does the listed ones.
    decisions_more: int = 0
    mentions: int
    changes: Annotated[list[str], CONTENT]
    matched_ids: list[SpeakerMatchedId] = Field(default_factory=list)
    # The person's rows of this repository's change history, newest first, by the matched
    # logins; past MAX_PREVIEW_DOCUMENTS the rest are counted in code_rows_more.
    code_rows: list[SpeakerCodeRow] = Field(default_factory=list)
    code_rows_more: int = 0
    mirrors: list[SpeakerMirrorLine] = Field(default_factory=list)
    # The documents, memories and shadow rows built from the person's items listed here
    # that quote or name them, within the erasure's reach and where the caller may read
    # them, at most 500 of each kind, each listed once across the blocks. The extractor's
    # decisions are listed above.
    derived_rows: list[SpeakerDerivedRow] = Field(default_factory=list)
    # Derived rows within the erasure's reach that are not listed: past the 500 of their
    # kind, in a namespace the caller does not administer, or a shadow row whose label the
    # caller cannot read. Counted, never listed.
    derived_more: int = 0
    # Derived rows that quote or name the person outside the erasure's reach (another
    # namespace, for an admin who is not an org admin): counted and left in place.
    derived_outside_scope: int = 0


class SpeakerAddedLine(BaseModel):
    line: int  # from 1, as knowledge.get `lines` counts it
    text: Annotated[str, CONTENT]  # cut past 500 characters, marked with "…"
    # How the line writes the person, the first form found on it: an identifier (an
    # email, a login or a raw mention), a mention of a display name, or a name.
    kind: FormKind


class SpeakerAddedRow(BaseModel):
    """A row the requester added from the identifier search, as the preview record keeps
    it: its label decides what the erasure does with it."""

    namespace: str
    key: str  # a document's address, or a memory's id
    kind: AddedKind
    # The preview's label (`label_for`); the receipt's `head_clear` is the erasure's.
    label: AddedLabel
    # The label's fixed words: the same on the dashboard, the CLI and `loom call`.
    words: str
    # Whether the erasure changes the row by its label (`added_rows.ERASING`): only such
    # a row is worth leaving out with `added_left_out`.
    erases: bool = False
    synced: bool = False  # a document a source syncs
    held: bool = False  # under a legal hold now: erased when the hold is released
    repo_file: bool = False  # a repository's document, which its repository writes again
    # In a namespace this preview did not search (the answer's not_searched_line).
    not_searched: bool = False
    # The lines that name the person, read from its current text now.
    lines: list[SpeakerAddedLine] = Field(default_factory=list)
    # Lines that named the person when it was added and are no longer in its current
    # text.
    lines_gone: int = 0
    # What the row says of them, the same words on the dashboard, the CLI and `loom call`:
    # how many are no longer in its current text, or that no line that matched is still
    # there; '' when none is gone.
    gone_line: str = ""
    # A high-sensitivity memory: matched by its key alone and listed without its value.
    value_withheld: bool = False


class SpeakerAddedUnrecorded(BaseModel):
    """A key this call did not add: one you cannot read or that does not exist (one
    answer for both), or whose current text names the person on no line."""

    namespace: str = ""  # '' for a memory id sent with no namespace
    key: str
    reason: Unrecorded
    words: str


class ErasureSpeakerPreviewOutput(AudienceEcho):
    namespaces: list[SpeakerPreviewNamespace]
    # The preview record's id: the erasure request names it, with only the edits of the
    # selection; a request for a record more than 89 days old answers preview_stale.
    preview_id: str
    # The hash the erasure request sends: '' on a call that only lists a later page of
    # the added rows from added_cursor, whose earlier call answered it.
    preview_sha256: str
    # Nothing matched and something could not be checked: an unchecked line, a namespace
    # left unsearched, or a mirror line whose count the caller may not see.
    leads_with_unchecked: bool
    as_of: datetime
    truncated: bool = False  # more matches than listed, or namespaces left unchecked
    # Left unsearched: past the deadline, past the 500 namespaces of ["*"], holding more
    # chat member ids stored beside the person's emails than one read answers a namespace,
    # holding more than 100 accounts whose identity names the person's email (a shared address),
    # holding more documents waiting for delivery to ClickHouse than one read lists,
    # holding a mirror past the 200 whose copies one preview counts, or
    # whose chat member ids, or other upstream ids, would take the person's past the 20 of
    # a kind an erasure request takes.
    unchecked_namespaces: list[str] = Field(default_factory=list)
    # Every form a text may name the person by, each once: what an identifier search
    # reads. The emails, then each upstream id's forms, then each chat member id's display
    # and current names and mention forms, then the names given. Answered to the requester
    # only and never stored.
    search_forms: list[str] = Field(default_factory=list)
    # How the erasure judges derived rows, the same words on every preview and receipt.
    derived_line: str = ""
    # What your confirmation of this preview reaches of the decisions and derived rows
    # counted outside your reach: `org` (an org-wide admin's), every one wherever it is,
    # those in namespaces you cannot read included; `scope`, only those in the namespaces
    # it names, leaving the rest recorded for a later preview.
    decisions_reach: DecisionReach = "scope"
    # The rows earlier erasures of this person left outside their reach, in the namespaces
    # you administer (a row stored in a derived shadow only where you read every
    # namespace of its label), at most 500; a confirmation of this preview erases those
    # its reach holds.
    outside_rows: list[SpeakerOutsideRow] = Field(default_factory=list)
    # Those rows not listed: past the 500, a shadow row whose label you cannot read, and,
    # for an org-wide admin, those in namespaces it does not administer.
    outside_rows_more: int = 0
    # Who erases a copy an erasure leaves outside its reach: the same words on every
    # preview and receipt.
    outside_line: str = ""
    # True on a call with preview_id: the answer carries the added rows and, unless it
    # only lists a later page, the hash; the namespaces of the earlier answer stand.
    continued: bool = False
    # The rows the requester added from the identifier search, a page from added_cursor
    # (at most 500), each read from its current text now; added_next reads the next page.
    added_rows: list[SpeakerAddedRow] = Field(default_factory=list)
    # Every row the preview record holds as added.
    added_rows_total: int = 0
    added_next: NextCall | None = None
    # The keys of this call's pages it did not add, each with why.
    added_unrecorded: list[SpeakerAddedUnrecorded] = Field(default_factory=list)
    # The added rows an erasure built from this answer leaves, as NS/KEY: those a
    # completed erasure left, carried by from_erasure, of every row carried so far.
    added_left_out: list[str] = Field(default_factory=list)
    # The call that carries the next added rows of the erasure from_erasure named into
    # this record, 20 pages a call; null once every one is carried. Follow it before
    # confirming: the last call's hash and added_left_out cover every row.
    carried_next: NextCall | None = None
    # Beside an added row in a namespace this preview did not search.
    not_searched_line: str = ""
    # Beside a repository's document whose current text keeps the person's forms.
    follow_up_line: str = ""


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
    # The documents it keeps out whole that Loom does not store: each added to its erasure
    # and left out while its source's version holds the person's identifiers or names. One
    # stored again once a version held none is not counted, unless the label condition
    # hides it from the caller; a copy in the namespace's mirror, whose state is not read,
    # counts while the entry holds it. None when the count could not be read within
    # `erasure_held_out_read_s` (noted in `degraded`).
    documents_held_out: int | None = 0
    # Written in a namespace its erasure's preview did not search: it keeps the person out
    # only of the documents added from here, and `limited_line` says so.
    limited_to_added_rows: bool = False
    limited_line: str = ""


class ErasureSuppressionsListOutput(BaseModel):
    # Newest first.
    entries: list[SuppressionEntryOut]
    # Pass as `cursor` for the next page; None when this page is the last.
    next_cursor: str | None = None


class ErasureSuppressionsRemoveInput(BaseModel):
    """Let one erased person's words back into later syncs, or, with `address`, one document.

    With `address` the entry stays: only the document it keeps out whole at that address is
    stored again, at its next sync."""

    org: str
    namespace: str
    entry_id: str = Field(
        pattern=r"^sx_[0-9a-f]{12}$", description="The entry id from erasure.suppressions_list."
    )
    address: str | None = Field(
        default=None,
        min_length=1,
        max_length=ENTRY_MAX_CHARS,
        description="A link or a stored address: let only this document back, resolved as "
        "Check a link resolves it; omitted, the whole entry is removed.",
    )
    confirm: str = Field(
        default="",
        description="The entry id again; with address, the address again, never the entry "
        "id: a server a release behind ignores address and would remove the whole entry.",
    )


class ErasureSuppressionsRemoveOutput(BaseModel):
    removed: bool  # False: the entry was already removed
    # What comes back: after removal, later syncs and uploads include the person's turns
    # again and documents already rewritten stay as they are; with `address`, that one
    # document is stored again at its next sync.
    returns: str
    # With `address`: the document's address as Loom stores it, which the link resolved to
    # and the entry no longer holds; '' otherwise.
    address: str = ""


__all__ = [
    "MAX_IDENTIFIERS",
    "AddedRowsPage",
    "CodeRowKind",
    "ErasureSpeakerPreviewInput",
    "ErasureSpeakerPreviewOutput",
    "ErasureSuppressionsListInput",
    "ErasureSuppressionsListOutput",
    "ErasureSuppressionsRemoveInput",
    "ErasureSuppressionsRemoveOutput",
    "MatchBasis",
    "OutsideKind",
    "SpeakerAddedLine",
    "SpeakerAddedRow",
    "SpeakerAddedUnrecorded",
    "SpeakerCodeRow",
    "SpeakerDerivedRow",
    "SpeakerHeld",
    "SpeakerIdentifiersInput",
    "SpeakerMatchedId",
    "SpeakerMirrorLine",
    "SpeakerNameSuggestion",
    "SpeakerNamingDecision",
    "SpeakerOutsideRow",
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
