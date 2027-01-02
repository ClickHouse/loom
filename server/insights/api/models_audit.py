"""Audit plane — query `loom.audit_log` scoped to (org, namespace).

The audit log carries a per-row SHA-256 tamper-evident hash (NOT a
hash chain — see `server/observability/audit.py` header for the
rationale). This op surfaces rows for the caller's tenancy with
optional filtering and keyset pagination. Hash re-verification runs
in the `audit_verifier` worker, not here.

Required role: VIEWER — the handler self-scopes (org admins see org-wide; everyone else only
their accessible namespaces). `audit.mirror_purges` is a platform admin's: the purges in a
namespace's mirrors, for purging backups, each naming its document by a keyed hash of its
address in that mirror (an earlier build's by its sha256), which `document` matches.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, Field

from server.identity.api.models_namespace_catalog import OntologyKind
from server.operations.base import LEDGER_HIDDEN
from server.operations.read_projection import ProjectedRow
from server.operations.reply_shape import ReplyResume

_MAX_LIMIT = 500
_DEFAULT_LIMIT = 50
# As many actors as one page filters on: a principal has two spellings, the bare
# subject an audited op's row holds and the `kind:subject` of a memory write's row.
_MAX_ACTORS = 20  # not a setting: the bound of one bound array of exact values


class AuditListInput(ReplyResume):
    org: str
    # None: every namespace the caller may read; naming one it cannot read gives an empty page.
    namespace: str | None = None
    event_type: str | None = None  # exact match
    resolver_memory_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        fail_fast=True,
        description="Only conflict resolver rows whose judged memory is one of these IDs,"
        " up to 500. Omit for every event.",
    )
    actor: list[Annotated[str, Field(min_length=1, max_length=512)]] | None = Field(
        default=None,
        min_length=1,
        max_length=_MAX_ACTORS,
        description="Only rows whose actor is exactly one of these (a subject, or"
        " `human:<subject>` or `process:<subject>` on a memory write's row), at most 20;"
        " unset: every actor.",
    )
    since: datetime | None = None  # only rows ts >= since
    until: datetime | None = None  # only rows ts < until
    # At most this many rows per page, newest first; 1 to 500.
    limit: int = Field(default=_DEFAULT_LIMIT, ge=1, le=_MAX_LIMIT)
    # The `next_cursor` of the previous page, sent with the same `since`, `until` and filters
    # as that page, else refused 422 `CURSOR_INVALID`; unset, the newest page.
    cursor: str | None = None
    # The output fields the caller reads (a whitelist
    # resolved against the row model; an unknown name is a 422); unset, every
    # field. Every list operation is projectable.
    fields: list[str] | None = Field(default=None, fail_fast=True)
    # Hidden from the ledger: its digest would be an unkeyed hash of the address, which
    # audit rows hold only keyed (`removal_audit.address_hmac`).
    document: Annotated[str | None, LEDGER_HIDDEN] = Field(
        None,
        min_length=1,
        max_length=2048,
        description="Only the rows about one document: its address, or a Drive or Slack link"
        " to it; needs `namespace` and a namespace admin; default all rows.",
    )
    document_source: str | None = Field(
        None,
        min_length=1,
        max_length=32,
        description="With document_day: only the rows about this source's documents whose"
        " item time (a meeting's start) falls on that UTC day, at most 100 documents; needs"
        " `namespace` and a namespace admin; not with `document`; default none.",
    )
    document_day: date | None = Field(
        None,
        description="The UTC day document_source's documents started on, YYYY-MM-DD; default none.",
    )
    # Two fields, not one `kind/name`: an entity type's name may hold a `/`.
    term_kind: OntologyKind | None = Field(
        None, description="Only ontology audit rows of terms of this kind; default every row."
    )
    term_name: str | None = Field(
        None,
        min_length=1,
        max_length=200,
        description=(
            "Only ontology audit rows of the term with this exact name; needs term_kind;"
            " default every term of term_kind."
        ),
    )


class AuditMirrorPurgesInput(ReplyResume):
    org: str
    namespace: str = Field(
        min_length=1,
        description="The namespace whose mirrors' `knowledge.document.purged` rows to list.",
    )
    since: datetime | None = None  # only rows ts >= since
    until: datetime | None = None  # only rows ts < until
    # At most this many rows per page, newest first; 1 to 500.
    limit: int = Field(default=_DEFAULT_LIMIT, ge=1, le=_MAX_LIMIT)
    # The `next_cursor` of the previous page, sent with the same `namespace`, `since`,
    # `until` and `document` as that page, else refused 422 `CURSOR_INVALID`; unset, the
    # newest page.
    cursor: str | None = None
    # The output fields the caller reads, as audit.list's; unset, every field.
    fields: list[str] | None = Field(default=None, fail_fast=True)
    # Hidden from the ledger, as audit.list's `document` is.
    document: Annotated[str | None, LEDGER_HIDDEN] = Field(
        None,
        min_length=1,
        max_length=2048,
        description="Only the purges of one document: the address a mirror stores"
        " (`<address>#<source id>`), its forms taken with that source's id; a link of a"
        " source kind, each form taken with the id of every source of that kind, no worker"
        " source among them; or any other value (an address, or a link on another host),"
        " taken with the id of every source; hashed in each mirror; default every purge.",
    )


class AuditListRow(ProjectedRow):
    ts: datetime
    event_type: str
    org: str
    namespace: str
    actor: str
    # JSON string; caller decides whether to deserialize. An `erasure.failed` `error` or
    # `erasure.abandoned` `last_error` is cut by `failure_reason.shown_reason` to the
    # forms the saga writes, or to a fixed sentence when it holds text in none of them:
    # no driver's text. A `memory.copy_rule.run` row's counts of the rule's source
    # namespace are withheld from a caller who does not read that source or does not hold
    # every removal entry of it, and the subject then carries `source_counts:
    # "withheld"`. An erasure's `erasure.completed`, `erasure.failed` and
    # `erasure.abandoned` subjects leave its counts out for a caller with a principal, as
    # its receipt does, and so does a `knowledge.source.copies_purged` subject, its copies
    # removed, purged and deferred null and its `hold_ids` left out. The labels of the
    # labelled rows a subject names (`row_labels`) are never returned, and a row whose
    # labels the caller's label scope does not admit is not listed, nor the read of a
    # per-item decision by a caller the item's current list does not admit. `row_hash`
    # covers the stored row, not the returned one: the stored subject, and for a `mirror`
    # row the mirror's own name, which no answer carries.
    subject: str
    request_id: str
    # '' beside a subject that leaves a name, a count or an error's text out; a row
    # answered without its labels alone keeps the stored hash.
    row_hash: str
    # True for a row of `audit.mirror_purges`: a purge in one of the namespace's mirrors,
    # answered under `namespace`, the namespace that mirror holds documents of.
    mirror: bool = False


class AuditListOutput(BaseModel):
    # The page of audit rows, newest first (ties broken by `request_id`).
    rows: list[AuditListRow]
    # Pass back as `cursor` for the next, older page; None when this page is the last.
    next_cursor: str | None = None
    # With `document`, or `document_source` with `document_day`: the keyed hash of each
    # address the rows were matched on, as a row names it, so a client tells which list of
    # an exclusion row (`address_hmacs` or `released_hmacs`) names the document and groups
    # a document's rows; null otherwise.
    document_hmacs: list[str] | None = None
    # As `document_hmacs`, for the rows an earlier build wrote, which name an address by
    # its sha256 (`address_sha256`, `address_sha256s` or `released_sha256s`); null
    # otherwise.
    document_sha256s: list[str] | None = None
    # With either document check: for each keyed hash in `document_hmacs` whose address's
    # sha256 is known, that sha256, so a client pairs one document's rows of both forms
    # and tells the documents one check value names apart; null otherwise.
    document_sha256_of: dict[str, str] | None = None
    # True when a document check of one namespace left out the delete rows that list their
    # documents (a retirement page's, a released hold's), or the rows that each name one
    # document by its keyed hash (`removals.ONE_DOCUMENT_EVENTS`), as the caller's labels
    # may hide a document of the namespace or could not be read; a check by day then
    # matches no document. Null otherwise.
    documents_withheld: bool | None = None
