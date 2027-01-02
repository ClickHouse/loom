"""Erasure plane wire models: subject-scoped delete and export.

Ops:
  - `erasure.request`  — run a delete saga over one scope
  - `erasure.status`   — a saga's progress and step results
  - `erasure.export`   — the subject's data as JSON (data portability)
  - `erasure.list`     — recent sagas the caller may see

Scopes (`ScopeType`): `user_id` (one user across the org's namespaces),
`namespace` (one namespace), `namespace_list` (several, one saga), `session` (one
session's raw turns in one namespace) and `speaker` (one person's words in the meetings
and chats of some namespaces, and the decisions and derived rows that quote them, from a
speaker preview).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from server.core.hashing import valid_unicode
from server.core.naming import RESERVED_REFUSED, is_reserved_name
from server.core.read_envelope import AudienceEcho, AudienceInput, NextCall
from server.erasure.domain.receipts import store_label
from server.erasure.domain.scopes import (
    IdentifiedHashes,
    parse_namespace_list,
    parse_session_scope,
    parse_speaker_scope,
)
from server.knowledge.api.models_legal_holds import omit_none
from server.operations.arguments import PerItemInput
from server.operations.base import MCP_HIDDEN
from server.operations.reply_shape import ReplyResume

ScopeType = Literal["user_id", "namespace", "namespace_list", "session", "speaker"]
# An export reads a user, namespaces or a person from a preview, never one session.
ExportScopeType = Literal["user_id", "namespace", "namespace_list", "speaker"]
ErasureStatus = Literal["in_progress", "completed", "failed"]


# ============================================================
# erasure.request
# ============================================================


# The most namespaces one `namespace_list` erasure names.
# not a setting: the wire reference states it; code.repo.remove_all's request schema too
NAMESPACE_LIST_MAX = 500


class ErasureRequestInput(BaseModel):
    """Erase one scope's rows everywhere Loom keeps them (the audit trail is kept)."""

    org: str
    # What `scope_value` names: `user_id` (the rows filed under one user id, the end user an
    # agent or an end-user token named, across the org's namespaces, org admin only; what a
    # person writes under their own account is filed under another user id, usually `-`,
    # and stays),
    # `namespace` (one namespace, admin on it), `namespace_list` (several, org admin only) or
    # `session` (one session's raw turns and its queued extraction, admin on its namespace)
    # or `speaker` (one person's turns in meetings and chats, from a speaker preview: admin
    # on its one namespace, org admin for several). MCP serves `session` only.
    scope_type: ScopeType
    # The user id, namespace, (for `namespace_list`) a JSON array of 1–500 names or
    # {"namespaces": [...], "external": bool}, or (for `session`) {"namespace": ...,
    # "session_id": ...}, whose session id is never "-"; no caller names a mirror, a code
    # store or a derived shadow (`acl-` or `crs-` and 24 hex digits, or a name ending in
    # `~derived`). A list is one saga, one mutation per table. For `speaker`, the JSON the
    # preview's answer builds (`loom.erasure.speaker_request_from_preview`): preview_id,
    # namespaces, identifiers, selection (only the documents left out or narrowed; every
    # other document the preview listed keeps the names it selected), titles,
    # include_naming_decisions and retitle_later; the ledger stores it hashed. A
    # preview_turns key is accepted, never read, and named in `ignored_args`. A later minor
    # release changes the `speaker` JSON further
    # (docs/operations/upgrades.md#the-speaker-erasure-request).
    scope_value: str
    requester: str = Field(..., description="email or service account that requested the erasure")
    # `normal` or `urgent`; recorded on the saga's ledger row, the saga runs the same either way.
    urgency: Literal["normal", "urgent"] = "normal"
    # Removed, as every erasure deletes its scope's rows and none tombstones them: accepted,
    # unused and named in `ignored_args`, as is a `purge` key of a namespace list's object.
    purge: bool = Field(default=False, json_schema_extra=MCP_HIDDEN)
    # External backends (Langfuse traces by tag, ClickStack OTel rows, …) run
    # for every namespace of the scope and fail the saga closed. A
    # `namespace_list` erasure of throwaway namespaces may skip them; a
    # `user_id` or single `namespace` erasure never can (right to be
    # forgotten spans the backends). Kept in the ledger's scope_value, so a
    # resumed saga honours it. A session saga runs no backend, so MCP, which serves that
    # scope alone, lists neither this field nor the two a speaker scope takes.
    external: bool = Field(default=True, json_schema_extra=MCP_HIDDEN)
    preview_sha256: str = Field(
        default="",
        pattern=r"^([0-9a-f]{64})?$",
        description="For scope_type speaker: the preview_sha256 erasure.speaker_preview "
        "answered for this selection; required there, refused for every other scope.",
        json_schema_extra=MCP_HIDDEN,
    )
    reference: str = Field(
        default="",
        max_length=100,
        description="The request's ticket id, never a name or an email: erasure.list shows it, and "
        "a legal hold that keeps a document of the erasure shows it to its admins.",
    )
    report_id: str = Field(
        default="",
        max_length=64,
        description="For scope_type speaker: the removal request this erasure answers; it "
        "reads taken until the erasure finishes. Refused for every other scope.",
        json_schema_extra=MCP_HIDDEN,
    )
    # The hashes of the upstream ids a speaker request's preview found by the person's
    # stored identity, set by `speaker_saga.prepare` once it has read them: the ledger's
    # stored scope holds them beside the request's, and so does the audit row.
    _identified: IdentifiedHashes = PrivateAttr(default_factory=IdentifiedHashes)

    @model_validator(mode="after")
    def _speaker_scope_is_valid(self) -> ErasureRequestInput:
        if self.scope_type == "speaker":
            scope = parse_speaker_scope(self.scope_value)  # its ValueError names the field
            if not scope.hashed and not self.preview_sha256:
                raise ValueError("scope_type speaker needs the preview_sha256 its preview answered")
        elif self.preview_sha256:
            raise ValueError("preview_sha256 is only sent with scope_type speaker")
        elif self.report_id:
            raise ValueError("report_id is only sent with scope_type speaker")
        if any(c in self.reference for c in "@\n\r") or not self.reference.isprintable():
            raise ValueError("reference is a ticket id: printable, one line, no email")
        return self

    @model_validator(mode="after")
    def _list_scope_is_a_json_array(self) -> ErasureRequestInput:
        _check_encodable_scope(self.scope_value)
        _check_user_scope(self.scope_type, self.scope_value)
        if self.scope_type == "namespace_list":
            _check_namespace_list(self.scope_value)
        elif not self.external:
            raise ValueError("external=false is only allowed for scope_type namespace_list")
        return self

    @model_validator(mode="after")
    def _session_scope_is_valid(self) -> ErasureRequestInput:
        # `external` is not read: a session saga runs no backend, so it keeps the default,
        # which every path that rebuilds the input from a ledger row also takes.
        if self.scope_type == "session":
            scope = parse_session_scope(self.scope_value)  # its ValueError names the field
            if is_reserved_name(scope.namespace):
                raise ValueError(f"session scope_value: {RESERVED_REFUSED}")
        return self


# The user ids no person has: a row written by no end user carries `-` (or, from
# older writers, ''), so a scope of one of them would reach every such row.
_NO_USER = frozenset({"", "-", "*"})


def _check_user_scope(scope_type: str, scope_value: str) -> None:
    if scope_type == "user_id" and scope_value.strip() in _NO_USER:
        raise ValueError(f"user_id scope_value {scope_value!r} names no user")


def _check_namespace_list(scope_value: str) -> list[str]:
    """The names a `namespace_list` scope value holds; ValueError when it names none,
    too many, or is no list."""
    try:
        names = parse_namespace_list(scope_value)
    except ValueError as e:
        raise ValueError(f"namespace_list scope_value: {e}") from None
    if not names:
        raise ValueError("namespace_list scope_value names no namespace")
    if len(names) > NAMESPACE_LIST_MAX:
        raise ValueError(
            f"namespace_list scope_value names more than {NAMESPACE_LIST_MAX} namespaces"
        )
    return names


def _check_encodable_scope(scope_value: str) -> None:
    # No stored row holds a lone surrogate and no statement can bind one, so a saga of
    # such a scope could not finish. A name spelled as an escape inside a scope's own
    # JSON passes here, as a stored saga's scope must: `erasure.request` refuses it.
    if not valid_unicode(scope_value):
        raise ValueError(
            "scope_value holds a lone surrogate, which no user id, namespace or session id can"
        )


class _ErasureStepResult(BaseModel):
    step: str
    rows_affected: int
    notes: str = ""


# The legal-hold fields of an erasure, answered only to the admins of the namespaces
# holding its skipped documents and dropped when None.
ERASURE_HOLD_FIELDS = ("held_skipped", "waiting_on_holds", "holds_partial", "hold_counts_withheld")


class WaitingOnHold(BaseModel):
    # The hold that keeps the documents, as "H-7"; null when no active hold keeps them any
    # more: their hold was released, and the release leg erases them on its next pass.
    hold_id: str | None
    # The namespace of the hold and its documents.
    namespace: str
    # Documents of the erasure the hold keeps, not erased yet; 0 where the receipt's
    # `counts_withheld` is true and tells no scope counts, the hold still named.
    documents: int
    # Turns of a speaker erasure the hold keeps.
    turns: int = 0


class HeldDerived(BaseModel):
    # A document built from the person's items that the erasure erases once the legal hold
    # that keeps it is released: whole while its head is the revision judged, else only
    # the revisions up to that one.
    namespace: str
    source_uri: str


class AddedOutcome(BaseModel):
    # A row the requester added from the identifier search, as the erasure left it:
    # `erased` (with every version), `units_removed` (the person's item: only their units),
    # `head_kept` (a repository's document: its current text kept, versions below it
    # purged), `held` (until its legal hold is released) or `already_removed`.
    namespace: str
    key: str  # a document's address, or a memory's id
    kind: str  # document | memory
    # The preview's label, or `head_clear`: a repository's document whose head no longer
    # names the person, purged below it and recorded `erased` while its current text stays.
    label: str
    outcome: str
    # The outcome's fixed words, `head_clear`'s by its label: the same on the dashboard
    # and the CLI.
    words: str
    repo_file: bool = False
    # Beside a repository's document whose current text keeps the person's forms.
    follow_up: str = ""
    # The source a synced document came from: it holds the item upstream.
    source: str = ""


class MemoriesWrittenLeft(BaseModel):
    # A namespace holding memories the erased user wrote under their own account.
    namespace: str
    # How many there, deleted ones included.
    memories: int


class CopyReachedOut(BaseModel):
    # The store's census key (`loom.<table>`, `pg:<table>`, `objects.document_originals`,
    # ...), or `objects.noncurrent_versions`, `process_caches` or `mirrors`.
    store: str
    # The store in words, as the dashboard and the CLI show it.
    label: str = ""
    # Rows or objects left in the store; `None` when they are not counted (`note` says why)
    # and where the receipt's `counts_withheld` is true, but for a store of its scope
    # counts.
    residue: int | None
    # Rows the owning step removed in this run, when it owns this store alone; for
    # `mirrors`, how many mirrors the erasure reached. `None` where `counts_withheld` is true,
    # but for a store of the receipt's scope counts.
    rows: int | None = None
    # The saga step that owns the store; `""` when none does.
    step: str = ""
    # When a copy that expires by itself is gone at the latest (UTC): the noncurrent
    # versions under a lifecycle rule, the process caches.
    gone_by: datetime | None = None
    # Why the store is counted as it is: `noncurrent_days:<n>` (a lifecycle rule of n days
    # expires the noncurrent versions), `no_noncurrent_expiry`, `not_versioned`,
    # `lifecycle_unreadable`, `keys_not_listed` (not counted: a user scope's deleted keys
    # cannot be listed again, nor a run's that stopped before its census),
    # `ttl` or `codes_only` (mirrors); `""` for a count.
    note: str = ""

    @classmethod
    def of(cls, entry: Mapping[str, Any]) -> CopyReachedOut:
        """A stored record with its label."""
        return cls.model_validate({**entry, "label": store_label(str(entry.get("store", "")))})


class ErasureRequestOutput(BaseModel):
    # Id of the saga; pass it to `erasure.status`.
    erasure_id: str
    # `completed`, `failed` when a step or the residue check failed (the recovery worker
    # retries a failed saga), or `in_progress` when another run of the saga is still at work
    # or the call stopped it a minute before its write deadline or could not write its row,
    # or when an import holding the org's import lease, which other orgs share, has not
    # ended or that lease cannot be read, for the recovery worker to resume once its row is
    # stale.
    status: ErasureStatus
    # Per-step row counts; empty for a withheld mirror receipt, disclosing no failed stage,
    # and each 0 where `counts_withheld` is true but for a step of the scope counts, each
    # other step then noted `withheld`. A step done by an earlier attempt reads
    # `rows_affected` 0 and a `skipped` note.
    steps: list[_ErasureStepResult]
    # When the saga was registered (UTC).
    requested_at: datetime
    # When the saga reached its terminal state (UTC); `None` while it runs.
    completed_at: datetime | None = None
    # Rows left in scope; zero where `counts_withheld` is true, so zero alone does not
    # prove absence.
    residue_count: int = 0
    # Nonzero counts by substrate; `{}` where `counts_withheld` is true does not prove
    # absence. Postgres tables use `pg:<table>`, bucket objects
    # `objects.document_originals` and `objects.code_scip_parts`, and a `loom authority
    # migrate` pre-copy's tables `copy:<table>` while it exists.
    residue: dict[str, int] = Field(default_factory=dict)
    # Census completion time (UTC), or `None` when incomplete, never run or withheld, as a
    # marked (mirror) receipt is from every caller.
    verified_at: datetime | None = None
    # Complete census counts including zeros, or `None` when unavailable or withheld
    # (`counts_withheld`).
    census: dict[str, int] | None = None
    # Every store the saga reached, with what it left: one entry per census key, then the
    # document bucket's noncurrent versions, the process caches and the mirrors, each
    # without `residue` and `rows` where `counts_withheld` is true, but for those of the
    # scope counts; `None` without a complete census, `[]` for a withheld mirror receipt.
    copies_reached: list[CopyReachedOut] | None = None
    # Documents the erasure skipped because a legal hold covered them, as `erasure.status`
    # answers them; namespace admins of their namespaces and org admins, less the
    # restricted namespaces and collections an org admin may not read; `None` where
    # `counts_withheld` is true and tells no scope counts, and absent where
    # `hold_counts_withheld` is true.
    held_skipped: int | None = None
    # Those not erased yet, by the hold that keeps them; the same readers, and absent
    # where `hold_counts_withheld` is true.
    waiting_on_holds: list[WaitingOnHold] | None = None
    # True when the erasure's scope reaches namespaces whose legal holds you may not read,
    # so the two fields above may leave some out; the same readers.
    holds_partial: bool | None = None
    # True when the organization may hold a document some reader's labels hide, so
    # `held_skipped` and `waiting_on_holds` are left out: they count documents in any
    # namespace the erasure reached, read or not. Absent otherwise; the same readers.
    hold_counts_withheld: bool | None = None
    # Always true: every erasure deletes its scope's rows and never tombstones them.
    purge: bool = True
    # Failure reason, or `""` on success; withheld mirror receipts use `ERASURE_FAILED`
    # for every cause, and a residue failure names no count where `counts_withheld` is
    # true. Ordinary reasons name the step and exception kind or Loom error.
    failure_reason: str = ""
    # Names of the steps finished so far, sorted; empty for a withheld mirror receipt.
    steps_completed: list[str] = Field(default_factory=list)
    # True when the answer leaves the receipt's counts out (each above, as zero, `{}` or
    # `None`): a mirror's and a session erasure's for every caller, and a namespace,
    # namespace-list or user erasure's for a caller with a principal; with auth off they
    # stay. Those counts take rows no caller is served whole: the org's idempotency and
    # instance-transfer rows, the derived shadow's rows of every label set, and rows of
    # other namespaces that quote the scope's. A completed namespace or namespace-list
    # erasure still tells an org admin its scope counts where its run recorded that the
    # org held no labelled row, and the admin reads each restricted namespace, collection,
    # repository or labelled namespace it erased: the steps and stores that hold only rows
    # of the erased namespaces an org admin is served (not the conversation turns; and for
    # a platform admin the instance transfers), the held documents and the sources'
    # copies.
    counts_withheld: bool = False
    # Request fields the server did not apply: the removed `purge`.
    ignored_args: list[str] = Field(default_factory=list)
    # For a `user_id` erasure, the memories the user wrote under their own account (as a
    # person, a service account whose subject is one of the user's spellings, or a token
    # the person made, directly or below a token of theirs, revoked or expired ones
    # included), deleted ones included, and filed under
    # another user id, usually '-', by namespace, at most 100: outside the scope, so the
    # erasure left them; a namespace erasure removes them. `[]` for none or another scope,
    # `None` when it could not be read. Read at the call, less the namespaces the caller
    # may not read; no part of the receipt.
    memories_written_left: list[MemoriesWrittenLeft] | None = Field(default_factory=list)
    # True when more namespaces hold such memories than the list names.
    memories_written_left_truncated: bool = False

    @model_serializer(mode="wrap")
    def _omit_hold_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), ERASURE_HOLD_FIELDS)


# ============================================================
# erasure.status
# ============================================================


class ErasureStatusInput(ReplyResume):
    # Id returned by `erasure.request`.
    erasure_id: str


class SourceWithoutReader(BaseModel):
    # The collection that holds the source.
    namespace: str
    # The source's name in that collection, as `knowledge.source.remove` takes it.
    name: str
    # The source's kind, as `knowledge.source.list` answers it (`mcp` for a worker source).
    kind: str


class SpeakerReceiptId(BaseModel):
    """One upstream id a person erasure's preview matched."""

    # The source kind: `github` for a code-host login or user id, `linear` or `notion` for a
    # tracker or wiki user id, `slack` for a chat member id
    kind: str
    id_sha256: str  # person_hash(org, "uid", "<kind>:<id>")
    step: str  # how the preview found it: `email`, `directory`, `slack_id` or `supplied`


class SpeakerReceiptMirror(BaseModel):
    """A mirror line of a person erasure: the mirror's copies are erased when included."""

    code: str  # the mirror's namespace
    choice: Literal["include", "leave"]
    # The person's documents erased there, each rewritten, removed, or purged of every
    # version that named them below a head that no longer does: with auth off only.
    count: int | None = None
    # The rows derived from the person's items behind this mirror that the erasure erased,
    # scrubbed of the person's words or left outside its reach: rows stored in a mirror,
    # or whose label carries items, and the decisions stored in the mirror it purged or
    # kept with the person removed, which no other figure of the receipt counts. With auth
    # off only.
    derived: int | None = None


class OwnerNotice(BaseModel):
    # A table or push source whose copies the erasure reached, by its name in its own
    # namespace.
    source: str
    namespace: str
    # How its owner is told: the owner webhook its card names, an email to the account that
    # assigned it, or `none` when neither reaches anyone.
    channel: Literal["webhook", "mail", "none"]
    # `pending` until the saga sends it, `enqueued` while a webhook delivery is under way,
    # `delivered` once the receiver or the mail server took it, else `failed`.
    state: Literal["pending", "enqueued", "delivered", "failed"]
    # Why it failed, '' otherwise: `no_channel`, `webhook_missing` (removed, or it no longer
    # takes the notice), `webhook_dead` (the delivery was given up), `webhook_unknown` (no
    # outcome before the delivery records expired), `mail_off` or `mail_refused`.
    reason: str = ""
    # The source's copies the erasure reached; None on a receipt whose counts are withheld
    # and that tells no scope counts (`counts_withheld`).
    documents: int | None = None
    # The owner keeps the raw records the source copied: Loom erases only its copies.
    raw_copy: Literal["owner_managed"] = "owner_managed"


class ErasureStatusOutput(BaseModel):
    # False for an unknown id and for a saga the caller may not read (the two look alike).
    found: bool
    # The saga id asked about.
    erasure_id: str
    org: str | None = None
    # The saga's scope kind (`user_id`, `namespace`, `namespace_list`, `session` or
    # `speaker`); `None` when not found.
    scope_type: str | None = None
    # The saga's scope (user id, namespace, the JSON list, the session's JSON object, or a
    # speaker scope's namespaces and identifier counts, never its hashes); a list never
    # shows a reserved name (`acl-`, `crs-`, `~derived`).
    scope_value: str | None = None
    # Who asked for the erasure, as given in the request.
    requester: str | None = None
    # `in_progress`, `completed` or `failed`; `None` when not found.
    status: ErasureStatus | None = None
    # How many steps have finished; 99 once completed, zero for a withheld mirror receipt.
    current_step: int | None = None
    # When the saga was registered (UTC).
    requested_at: datetime | None = None
    # When the saga reached its terminal state (UTC); `None` while in progress.
    completed_at: datetime | None = None
    # Failure reason, or `None` without a failure; withheld mirror receipts use
    # `ERASURE_FAILED` for every cause, and a residue failure names no count where
    # `counts_withheld` is true. Ordinary reasons name the step, error or recovery limit.
    failure_reason: str | None = None
    # Rows left in scope; zero where `counts_withheld` is true, so zero alone does not
    # prove absence.
    residue_count: int = 0
    # Nonzero counts by substrate; `{}` where `counts_withheld` is true does not prove
    # absence. Postgres tables use `pg:<table>`, bucket objects
    # `objects.document_originals` and `objects.code_scip_parts`, and a `loom authority
    # migrate` pre-copy's tables `copy:<table>` while it exists.
    residue: dict[str, int] = Field(default_factory=dict)
    # Census completion time (UTC), or `None` when incomplete, never run or withheld, as a
    # marked (mirror) receipt is from every caller.
    verified_at: datetime | None = None
    # Complete census counts including zeros, or `None` when unavailable or withheld
    # (`counts_withheld`).
    census: dict[str, int] | None = None
    # Every store the saga reached, with what it left: one entry per census key, then the
    # document bucket's noncurrent versions, the process caches and the mirrors, each
    # without `residue` and `rows` where `counts_withheld` is true, but for those of the
    # scope counts. `None` while the saga
    # runs, without a complete census, for a receipt written without it or rebuilt from
    # the Postgres ledger, and when a run of an older build ended the saga after it was
    # written; `[]` for a withheld mirror receipt.
    copies_reached: list[CopyReachedOut] | None = None
    # True when the answer leaves the receipt's counts out: its residue, census, the rows
    # and residue of each store reached, `derived_outside_scope`, owner notices' and held
    # documents and a residue failure's counts. A mirror's and a session erasure's are
    # left out for every caller, a namespace, namespace-list or user erasure's for a caller
    # with a principal; with auth off they stay. Those counts take rows no caller is served
    # whole: the org's idempotency and instance-transfer rows, the derived shadow's rows of
    # every label set, and rows of other namespaces that quote the scope's. A completed
    # namespace or namespace-list erasure still tells an org admin its scope counts where
    # its run recorded that the org held no labelled row, and the admin reads each
    # restricted namespace, collection, repository or labelled namespace it erased: the
    # rows and residue of the stores that hold only rows of the erased namespaces an org
    # admin is served (not the conversation turns; and for a platform admin the instance
    # transfers), the held documents and the owner notices' documents.
    counts_withheld: bool = False
    # When the rows the saga deleted had left every active ClickHouse part (UTC): the first
    # time the compaction pass found every table the saga deletes rewritten since the saga
    # completed. Backups taken before it may still hold them. `None` until then, when
    # withheld, and always where `purge` is false. A content erasure leaves the sealed
    # rows whose key it deleted (`segments`) unreadable, not rewritten: they may stay in
    # active parts until a merge or the space pass.
    storage_clear_at: datetime | None = None
    # Under the Postgres authority, once the saga completed: whether every content key and
    # answer key it deleted is out of Postgres's files (its org's wrap retired and the
    # tables of keys rewritten since), so the ciphertext its deletes left cannot be opened.
    # Backups and WAL archived before then may still hold the keys. `None` under ClickHouse
    # alone, while the saga runs, when withheld or unread, once its Postgres ledger row is
    # swept (`LOOM_ERASURE_LEDGER_DAYS` after its request), and once its org's deletion
    # deleted the wraps of the content keys it deleted.
    keys_retired: bool | None = None
    # Whether the saga deleted its scope's rows: true for every saga this build runs; false
    # for one an older build may have tombstoned (`loom erasure-re-verify --purge`).
    purge: bool = False
    # For a `user_id` erasure, the org's active sources (at most 100) in collections no person,
    # group, agent or everyone grant reads now; `[]` for none or another scope, `None` when it
    # could not be read. The org's state at the call and no part of the receipt: a service
    # account's grant is no reader, and the sources keep syncing.
    sources_without_reader: list[SourceWithoutReader] | None = Field(default_factory=list)
    # True when the list is not whole: the org's collections hold more than the 1000 sources
    # examined, or more than 100 of those have no reader.
    sources_without_reader_truncated: bool = False
    # For a `user_id` erasure, the memories the user wrote under their own account (as a
    # person, a service account whose subject is one of the user's spellings, or a token
    # the person made, directly or below a token of theirs, revoked or expired ones
    # included), deleted ones included, and filed under
    # another user id, usually '-', by namespace, at most 100: outside the scope, so the
    # erasure left them; a namespace erasure removes them. `[]` for none or another scope,
    # `None` when it could not be read. Read at the call, less the namespaces the caller
    # may not read; no part of the receipt.
    memories_written_left: list[MemoriesWrittenLeft] | None = Field(default_factory=list)
    # True when more namespaces hold such memories than the list names.
    memories_written_left_truncated: bool = False
    # Documents the erasure skipped because a legal hold covered them; namespace admins of
    # their namespaces and org admins, less the restricted namespaces and collections an
    # org admin may not read; `None` where `counts_withheld` is true and tells no scope
    # counts, and absent where `hold_counts_withheld` is true.
    held_skipped: int | None = None
    # Those not erased yet, by the hold that keeps them; the same readers, and absent
    # where `hold_counts_withheld` is true.
    waiting_on_holds: list[WaitingOnHold] | None = None
    # True when the erasure's scope reaches namespaces whose legal holds you may not read,
    # so the two fields above may leave some out; the same readers.
    holds_partial: bool | None = None
    # True when the organization may hold a document some reader's labels hide, so
    # `held_skipped` and `waiting_on_holds` are left out: they count documents in any
    # namespace the erasure reached, read or not. Absent otherwise; the same readers.
    hold_counts_withheld: bool | None = None
    # The request's ticket id; '' when none was given.
    reference: str = ""
    # The counts of a `speaker` erasure, None for other scopes: documents rewritten, turns
    # removed, titles rewritten and kept, decisions deleted, decisions that quote the person
    # in namespaces the erasure could not reach (left in place), documents found after the
    # preview (erased: they match by email or Slack id), documents that match by name only
    # and were not erased (preview again to include them), and deleted documents purged for
    # good.
    documents_rewritten: int | None = None
    turns_removed: int | None = None
    titles_rewritten: int | None = None
    titles_kept: int | None = None
    decisions_purged: int | None = None
    decisions_outside_scope: int | None = None
    # kept decisions this erasure removed the person from (an earlier version scrubbed, a
    # proposal deleted or the person's keys cleared), each counted once
    decisions_person_removed: int | None = None
    found_after_preview: int | None = None
    name_only_not_erased: int | None = None
    deleted_documents_purged: int | None = None
    # More counts of a `speaker` erasure: documents whose head no longer held the person
    # while an older version or a deleted head did (every version purged), listed or found
    # by an older version naming them by email, Slack id or upstream id, listed documents
    # no copy held the person's words in any more, listed documents the request left out,
    # and the code plane's rows by the person's code-host logins written again without
    # their text.
    copies_purged: int | None = None
    already_removed: int | None = None
    left_out: int | None = None
    code_rows_stripped: int | None = None
    # The upstream ids the preview matched, each as its hash, never in clear.
    matched_ids: list[SpeakerReceiptId] | None = None
    # One line per mirror the request named, included or left; with auth off, also one
    # `leave` line for each mirror it did not name whose line counts a derived row.
    mirror_lines: list[SpeakerReceiptMirror] | None = None
    # The kinds of the sources the erasure covered, whose upstream system keeps its own
    # original of what Loom erased.
    upstream_holders: list[str] | None = None
    # The copies of the person's words Loom keeps no record of, which no erasure reaches:
    # a table source owner's raw copy, a chat app's posted answers, conversations a
    # browser assistant keeps, results a caller kept.
    held_outside: list[str] | None = None
    # What the erasure leaves inside a message, comment or block credited to another
    # author; the same words on every receipt.
    unattributed: str | None = None
    # What the erasure covered, worded for the kind of view its requester confirmed it
    # from; the same words on every receipt of that kind.
    scope_sentence: str | None = None
    # A `speaker` erasure's documents, memories and shadow rows built from the person's
    # items that it erased with every version, by kind; a held document counts once its
    # hold is released, in a namespace you administer. None for other scopes, and until
    # the erasure has judged its derived rows (these six fields alike).
    derived_erased: dict[str, int] | None = None
    # A `speaker` erasure's derived rows it kept whose earlier versions it scrubbed of the
    # person's words, by kind. None for other scopes.
    derived_scrubbed: dict[str, int] | None = None
    # A `speaker` erasure's derived rows that quote or name the person outside its reach,
    # left in place; a `namespace` or `namespace_list` erasure's rows of other namespaces
    # labelled with an erased name, or carrying a removal of one, that it left in place,
    # outside its requester's reach, each version its table keeps once merged counted.
    # None for other scopes and where `counts_withheld` is true.
    derived_outside_scope: int | None = None
    # The derived documents a legal hold keeps from this erasure, in namespaces you
    # administer, until the hold is released: the first 500, in (namespace, source_uri)
    # order, with no cursor.
    held_derived: list[HeldDerived] | None = None
    # Every such document, listed or not: the CLI and the dashboard print how many
    # held_derived does not list.
    held_derived_total: int | None = None
    # A `speaker` erasure's rows its requester added from the identifier search (None
    # for other scopes): the first 500 it kept that you read, in (namespace, key) order,
    # with no cursor.
    added_rows: list[AddedOutcome] | None = None
    # Every added row it kept, listed or not: the CLI and the dashboard print how many
    # added_rows does not list.
    added_rows_total: int | None = None
    # The added rows erased by kind (`document`, `memory`; a held document once its hold
    # is released).
    added_erased: dict[str, int] | None = None
    # The namespaces its preview did not search where it erased an added row, under
    # added_namespaces_label.
    added_namespaces: list[str] | None = None
    added_namespaces_label: str | None = None
    # What a legal hold keeps of the derived documents and when the census covers them:
    # the same words on every person receipt.
    held_sentence: str | None = None
    # How the erasure judges derived rows: the same words on every person preview and
    # receipt.
    derived_line: str | None = None
    # A `speaker` erasure's namespaces reached (None for other scopes): those its scope
    # names, and each other one in your view where it erased or scrubbed a decision or
    # derived row. An admin of any of them whose view reaches every namespace of its scope
    # may read this receipt.
    reached_namespaces: list[str] | None = None
    # The decisions and derived rows it found quoting or naming the person outside its
    # reach, left and recorded so a later preview lists them (a decision found there by its
    # key alone is counted in `decisions_outside_scope` only): 0 when it recorded none;
    # None for other scopes and for a `speaker` erasure whose steps ran on a build that
    # records no copies.
    outside_left: int | None = None
    # Who erases those rows: the same words on every person receipt that answers
    # `outside_left`.
    outside_line: str | None = None
    # A `speaker` erasure's words for what a user erasure erases, which no person erasure
    # does: the same bytes on every person receipt and export, and on `erasure.list`.
    user_erasure_sentence: str | None = None
    # The owners of the table and push sources whose copies a `namespace`,
    # `namespace_list` or `speaker` erasure reached, one entry a source, each told the
    # raw records it keeps are its own to erase; [] when it reached none. A person
    # receipt lists the sources of the namespaces in your view.
    owner_notices: list[OwnerNotice] = Field(default_factory=list)
    # The sources it reached past the 1000 an erasure tells, whose owners were not told;
    # 0 for none. A person receipt counts those of the namespaces in your view.
    owner_notices_cut: int = 0

    @model_serializer(mode="wrap")
    def _omit_hold_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), ERASURE_HOLD_FIELDS)


# ============================================================
# erasure.export — the rows about a user, a namespace or a namespace list, as one dump
# ============================================================


class ErasureExportInput(PerItemInput, AudienceInput):
    org: str
    # `user_id` exports one user's rows across the org (org admin only); `namespace` exports
    # one namespace (admin on it); `namespace_list` exports several (org admin only);
    # `speaker` exports what a person erasure's preview found of one person (who may
    # preview those namespaces may export it; MCP refuses it, as a person exports it from
    # the preview they read). There is no session export.
    scope_type: ExportScopeType
    # The user id, the namespace, (for `namespace_list`) a JSON array of 1–500 names or
    # {"namespaces": [...]}, never a mirror's, code store's or derived shadow's name (`acl-`
    # or `crs-` and 24 hex digits, or a name ending in `~derived`), or (for `speaker`) the
    # request a preview's answer builds (`loom.erasure.speaker_request_from_preview`),
    # whose `preview_id` names the record.
    scope_value: str
    requester: str = Field(..., description="email or service account requesting the export")
    include_tombstoned: bool = Field(
        default=True,
        description="Include tombstoned memory and conversation rows. Default True: subject "
        "has the right to know what was held about them, even if pending deletion.",
    )
    # Rows per section on one page; a section with more names the call that reads its next
    # page in its `next`.
    section_limit: int = Field(default=10_000, ge=1, le=100_000)
    # A section's `next.arguments.cursor`: the call then answers that section's next page
    # alone, as of the first page. Unset: the first page of every section. It carries the
    # key the section's next page reads past, so only the request size bounds it.
    cursor: str = ""
    # With `cursor`: the `cursor` this export's call before sent. A continuation expires
    # `search_page_ttl_s` after the newer of the pages that issued the two, so a later
    # section's cursor from the first page stays alive while the sections before it are
    # walked.
    last_cursor: str = ""

    @model_validator(mode="after")
    def _scope_is_valid(self) -> ErasureExportInput:
        if self.last_cursor and not self.cursor:
            raise ValueError("last_cursor is sent with a cursor")
        _check_encodable_scope(self.scope_value)
        _check_user_scope(self.scope_type, self.scope_value)
        if self.scope_type == "namespace_list":
            # A name the list's JSON spells as an escape UTF-8 cannot encode is no stored
            # namespace, and no statement can bind it. A stored saga's scope may hold one,
            # so the shared check lets it through and the export refuses it here.
            if not all(valid_unicode(n) for n in _check_namespace_list(self.scope_value)):
                raise ValueError(
                    "namespace_list scope_value names a namespace holding a lone surrogate "
                    "(half of a UTF-16 pair), which UTF-8 cannot encode"
                )
        elif self.scope_type == "speaker":
            scope = parse_speaker_scope(self.scope_value)  # its ValueError names the field
            if scope.hashed or not scope.preview_id:
                raise ValueError(
                    "speaker scope_value is the request a preview's answer builds, with its "
                    "preview_id"
                )
        return self


class ErasureExportSection(BaseModel):
    rows: list[dict[str, object]]
    count: int
    # More rows follow: `next` reads them.
    truncated: bool = False
    # The call that answers this section's next page; None on its last page.
    next: NextCall | None = None


class ExportMatchedId(BaseModel):
    """One of the person's upstream ids the preview matched, as its hash: never in clear."""

    kind: str
    id_sha256: str
    # How the preview found it.
    step: str


class ExportPersonScope(BaseModel):
    # The namespaces the preview searched that this export read.
    namespaces: list[str]
    # The Loom user ids of the person's emails (an account's login handle where a
    # verified email ties one), whose own rows the per-user sections hold in an export by
    # an org-wide admin; [] for a person who is no Loom user, or for another requester.
    user_ids: list[str] = Field(default_factory=list)


class ErasureExportOutput(AudienceEcho):
    """One page of an export.

    A first page holds every section of its scope; a continuation holds only the section
    its cursor names, every other section null.

    The per-user sections (`memory` to `audit_log`) are in a `user_id`, `namespace` or
    `namespace_list` export, and in an org-wide admin's `speaker` export of a person who
    is a Loom user. A `speaker` export's own sections are `items`, `derived_rows`,
    `decisions` and `added_rows`, with `matched_ids`, `unchecked`, `scope` and the two
    sentences beside them on its first page. Every export holds `read_receipts`."""

    # When this page was read (UTC).
    exported_at: datetime
    # The first page's read, the same on every page: no row of `conversations`,
    # `agent_events`, `audit_log` or `read_receipts` stamped after it is in any page. The
    # other sections read each row as it is held when its page is read: a head keeps no
    # earlier state, and a row erased between pages is not served.
    as_of: datetime
    org: str
    # Echo of the requested scope kind.
    scope_type: ExportScopeType
    # Echo of the requested user id, namespace, namespace list or person request.
    scope_value: str
    # Echo of who asked for the export.
    requester: str
    # Rows this page returns per section it holds: at most `section_limit` each, more only
    # where rows tie on the section's key at the page's end.
    counts: dict[str, int]
    # `loom.memory` rows in scope (under the Postgres authority, its heads); tombstoned rows
    # too when `include_tombstoned`.
    memory: ErasureExportSection | None = None
    # `loom.memory_records` typed record rows in scope, decisions included, with their field
    # values in `record_json` and `sensitivity` (under the Postgres authority, its active
    # keyed heads merged with ClickHouse's unkeyed and historical rows); tombstoned rows too
    # when `include_tombstoned`.
    memory_records: ErasureExportSection | None = None
    # Knowledge chunk rows of the namespaces, or every one the user wrote for a `user_id` scope.
    knowledge: ErasureExportSection | None = None
    # Turns and saved messages in scope with their `sensitivity`, up to
    # `erasure_export_conversation_max_bytes` of text a page plus the turn that crosses it.
    # `is_saved` marks a saved message, 'high' marks text that reads as high, and
    # tombstoned rows come too when `include_tombstoned`.
    conversations: ErasureExportSection | None = None
    # Threads in scope with their title, metadata and `sensitivity`.
    conversation_threads: ErasureExportSection | None = None
    # Per-request ledger rows in scope, by namespace, agent and time.
    agent_events: ErasureExportSection | None = None
    # Audit rows in scope, by namespace, event type and time; for `user_id`, rows whose
    # subject mentions the user id. A row that names a labelled row is served only when the
    # caller's label scope admits its label, the read of a per-item decision only when the
    # item's current list admits the caller, and no subject carries the labels
    # (`row_labels`).
    audit_log: ErasureExportSection | None = None
    # The read receipts the requester may see (as `audit.reads` shows them) of the scope's
    # namespaces, or naming the user or the person, kept within the receipt retention
    # before `as_of`; a private receipt with auth off only, as codes and ids.
    read_receipts: ErasureExportSection | None = None
    # Each document the preview listed with only the person's passages, read from its
    # current text, up to `erasure_export_conversation_max_bytes` of text a page plus the
    # row that crosses it.
    items: ErasureExportSection | None = None
    # The documents, memories and shadow rows built from the person's items that quote or
    # name them, which the requester administers, with their current text, up to
    # `erasure_export_conversation_max_bytes` a page plus the row that crosses it.
    derived_rows: ErasureExportSection | None = None
    # The decisions that quote the person, which the requester administers, with their
    # text, up to `erasure_export_conversation_max_bytes` of it a page plus the row that
    # crosses it.
    decisions: ErasureExportSection | None = None
    # The rows the requester added from the identifier search and kept, each marked
    # `added` with the lines that matched, as the requester reads them now, up to
    # `erasure_export_conversation_max_bytes` of text a page plus the row that crosses it.
    added_rows: ErasureExportSection | None = None
    # The person's upstream ids the preview matched, as hashes with the step that found each.
    matched_ids: list[ExportMatchedId] | None = None
    # The namespaces of the request the preview record no longer holds: nothing of them is
    # in this export.
    unchecked: list[str] | None = None
    # The namespaces a `speaker` export read and the person's Loom user ids.
    scope: ExportPersonScope | None = None
    # What the export covers, for the requester's kind of view, and what it leaves out.
    scope_sentence: str | None = None
    # What a user erasure erases, which no person erasure does.
    user_erasure_sentence: str | None = None


class ErasureListInput(ReplyResume):
    org: str
    # Sagas per page, newest first; 1 to 500.
    limit: int = Field(default=50, ge=1, le=500)
    status: ErasureStatus | None = None  # filter to one status if needed
    # Resume after the previous page with the same status; unset for the first page.
    cursor: str | None = None
    person_email: str = Field(
        default="",
        max_length=320,
        description="Find speaker erasures of the person with this email (admins; Loom "
        "matches the email's hash and stores no email). Anyone else gets no rows.",
    )


class ErasureListRow(BaseModel):
    erasure_id: str
    scope_type: str
    # As `erasure.status` answers it: a list never shows a reserved name (`acl-`, `crs-`,
    # `~derived`).
    scope_value: str
    requester: str
    status: ErasureStatus
    requested_at: datetime
    completed_at: datetime | None = None
    # Why a failed saga failed, `""` otherwise; the shapes `erasure.status` names, a
    # residue failure without its counts where `counts_withheld` is true.
    failure_reason: str = ""
    # Zero for a withheld mirror receipt, regardless of the failed stage.
    steps_completed_count: int = 0
    # Rows tombstoned here but later memory.restore'd; non-zero means
    # "completed" is partially un-true, so the UI surfaces it alongside status. Zero where
    # `counts_withheld` is true.
    reversals_count: int = 0
    # Census residue on the terminal row; zero with `verified_at` None when the
    # mirror receipt is withheld, as it is from every caller, and zero where
    # `counts_withheld` is true.
    residue_count: int = 0
    verified_at: datetime | None = None
    # True when the row leaves the receipt's counts out, as `erasure.status` does; false
    # where `erasure.status` tells the caller the scope counts, which hold every count a
    # row carries.
    counts_withheld: bool = False
    # Documents the erasure skipped because a legal hold covered them; namespace admins of
    # their namespaces and org admins, less the restricted namespaces and collections an
    # org admin may not read; `None` where `counts_withheld` is true, and absent where
    # `hold_counts_withheld` is true.
    held_skipped: int | None = None
    # Those not erased yet, by the hold that keeps them; the same readers, and absent
    # where `hold_counts_withheld` is true.
    waiting_on_holds: list[WaitingOnHold] | None = None
    # True when the erasure's scope reaches namespaces whose legal holds you may not read,
    # so the two fields above may leave some out; the same readers.
    holds_partial: bool | None = None
    # True when the organization may hold a document some reader's labels hide, so
    # `held_skipped` and `waiting_on_holds` are left out: they count documents in any
    # namespace the erasure reached, read or not. Absent otherwise; the same readers.
    hold_counts_withheld: bool | None = None
    # The request's ticket id; '' when none was given.
    reference: str = ""
    # A `speaker` erasure's counts (None for other scopes), as `erasure.status` answers them.
    documents_rewritten: int | None = None
    turns_removed: int | None = None
    decisions_purged: int | None = None
    # kept decisions this erasure removed the person from (an earlier version scrubbed, a
    # proposal deleted or the person's keys cleared), each counted once
    decisions_person_removed: int | None = None
    # Its documents, memories and shadow rows built from the person's items erased with
    # every version, by kind; a held document counts once its hold is released, in a
    # namespace you administer.
    derived_erased: dict[str, int] | None = None
    # Its derived rows kept whose earlier versions it scrubbed of the person's words, by
    # kind.
    derived_scrubbed: dict[str, int] | None = None
    # Its derived rows that quote or name the person outside its reach, left in place.
    derived_outside_scope: int | None = None
    # Its mirror lines that count a derived row behind a mirror, each with the request's
    # choice and `derived` alone: with auth off only.
    mirror_lines: list[SpeakerReceiptMirror] | None = None

    @model_serializer(mode="wrap")
    def _omit_hold_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return omit_none(handler(self), ERASURE_HOLD_FIELDS)


class ErasureListOutput(BaseModel):
    # Recent sagas, newest first: org-wide for an org admin, otherwise only `namespace`
    # sagas on namespaces the caller belongs to and the caller's own `session` sagas there,
    # and the `speaker` sagas of namespaces it administers. A `session` saga shows for 6
    # days.
    rows: list[ErasureListRow]
    # Pass as `cursor` for the next page; None when this page is the last.
    next_cursor: str | None = None
    # True when more sagas follow this page (`next_cursor` is set).
    truncated: bool = False
    # What a user erasure (`scope_type` `user_id`) erases, which no person erasure does:
    # the words a person reads before asking for one, the same bytes as a person receipt's.
    # Set on every answer of this build; None from a build that serves none.
    user_erasure_sentence: str | None = None
