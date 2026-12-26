"""`audit.reads`: the read receipts of the namespaces the caller administers, newest first,
a page at a time through `next`.

Required role: VIEWER at the transport. The handler admits a namespace's admin to its
ordinary receipts, an org-wide admin to the namespaces its org-wide view administers, and a
platform admin also to the org's private receipts, shown as codes and ids.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from server.core.input_bounds import ClosedModel
from server.core.read_envelope import Envelope, NextCall
from server.operations.reply_shape import ReplyChars

# As audit.list pages (models_audit.py).
# not a setting: the wire bound of a page of receipts
_MAX_LIMIT = 500
_DEFAULT_LIMIT = 50  # not a setting: the wire default of a page's `limit`
_MAX_ACTORS = 20  # not a setting: the bound of one bound array of exact values


class ItemFilter(ClosedModel):
    # A receipt kind (`memory`, `document`, `list_entry`, `live_op`, ...).
    kind: str = Field(min_length=1, max_length=32)
    # The item's key as the receipt stores it.
    key: str = Field(min_length=1, max_length=2048)


class AuditReadsInput(ReplyChars):
    """List the read receipts of the namespaces the caller administers, a page at a time."""

    org: str
    # The one namespace to read; unset, every namespace the caller administers in the org.
    namespace: str | None = None
    actor: list[Annotated[str, Field(min_length=1, max_length=512)]] | None = Field(
        default=None,
        min_length=1,
        max_length=_MAX_ACTORS,
        description="Only receipts whose reader is exactly one of these principals, at most"
        " 20; unset: every reader.",
    )
    # Only the reads behind this bot, by its name.
    bot: str | None = Field(default=None, min_length=1, max_length=128)
    person: str | None = Field(
        default=None,
        min_length=1,
        max_length=512,
        description="Only receipts naming this person as the reader, the person read for or"
        " a member of the audience: a subject or an email address, matched under every"
        " spelling the directory ties to it.",
    )
    # Only the items of this source.
    source_id: str | None = Field(default=None, min_length=1, max_length=128)
    # Only the receipts of one item.
    item: ItemFilter | None = None
    # Only the receipts of one request.
    request_id: str | None = Field(default=None, min_length=1, max_length=128)
    # Only the receipts of one run. Not `run_id`: the SDKs send that identity key on every
    # call (`-` outside a run), which would filter each agent's call by its own run.
    run: str | None = Field(default=None, min_length=1, max_length=128)
    since: datetime | None = Field(
        default=None,
        description="The window's start, inclusive; unset: 24 hours before `until`. One"
        " earlier than the receipt retention is read from the oldest receipt kept, and the"
        " answer's `since` says so.",
    )
    # The window's end, exclusive; unset: now.
    until: datetime | None = None
    # At most this many receipts a page, newest first; 1 to 500.
    limit: int = Field(default=_DEFAULT_LIMIT, ge=1, le=_MAX_LIMIT)
    # The continuation an earlier page's `next` names; send it with that call's arguments.
    cursor: str | None = Field(default=None, min_length=1, max_length=1024)


class ReceiptRow(BaseModel):
    ts: datetime
    receipt_id: str
    # `private`: a receipt of a mirror leg, of private work or of a reserved name.
    store: Literal["ordinary", "private"]
    request_id: str
    operation: str
    # `mirror` or `private` on a private receipt.
    namespace: str
    kind: str
    item_key: str
    # None on a private receipt.
    version: int | None = None
    # None on a private receipt.
    content_sha256: str | None = None
    chunk_idx: int = -1
    source_id: str = ""
    leg: str = "indexed"
    credential_mode: str = ""
    op_digest: str = ""
    rows: int = 0
    bytes: int = 0
    # The reader.
    actor: str = ""
    # The bot behind the read, by its name.
    bot: str = ""
    # The person the read was made for.
    person: str = ""
    # The one principal the answer was addressed to (`user:<handle>`, `group:<id>`,
    # `everyone` or `public`); empty when the caller read for itself.
    audience: list[str] = Field(default_factory=list)
    agent: str = "-"
    user_id: str = "-"
    session_id: str = "-"
    run_id: str = ""
    token_id: str = ""
    consumer: str = ""


class AuditReadsOutput(Envelope):
    # The page of receipts, newest first (ties broken by `receipt_id`).
    rows: list[ReceiptRow] = Field(max_length=_MAX_LIMIT)
    # The window read, as resolved: every later page reads the same one.
    since: datetime
    # The window's end, exclusive, as resolved.
    until: datetime
    # Whether the page read the org's private receipts.
    private_read: bool = False
    # The call that reads the next, older page; None on the last page.
    next: NextCall | None = None
