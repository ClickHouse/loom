"""A mail upload: an `.eml` or `.mbox` file a `knowledge.ingest` job threads into one
document a thread (docs/guides/mail-sources.md, "Uploading mail"). Pure: no I/O.

An upload either names a mailbox of a mail source, and each thread is written as that
source's copy under the mailbox's list, or names none, and each thread the uploader takes
part in is written as the uploader's own, which only they read. A thread's address comes
from the upload's `source_uri` and its thread key, never from the job, so the same file
uploaded again under the same `source_uri` writes the same documents.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime
from typing import Any, Final, NamedTuple

from pydantic import BaseModel, ConfigDict

from server.core.datetimes import parse_iso_aware
from server.core.hashing import sha256_text
from server.knowledge.domain.document_access import fresh
from server.knowledge.domain.email_thread import MAX_PARTS, SenderRules, apply_senders
from server.knowledge.domain.extract.artifact import Coverage, Failure
from server.knowledge.domain.ingest_states import JobFailed
from server.knowledge.domain.kinds import mail
from server.knowledge.domain.kinds.mail import EmailMessage

# The migration whose build first threads a mail upload; the number is the file's. An
# older build reads an `.eml` file's name as text, and a job declared `mail` as a format
# it does not know, so an upload is taken only once every live process runs it.
MAIL_UPLOAD_MIGRATION: Final = 526
# not a setting: bounds the documents one job writes, and how long it holds its mail
# source's turn lease; past it the job ends `partial` and names how many it left
MAX_MBOX_THREADS: Final = 1_000
# The metadata key of a mail source's copy an upload wrote: its mailbox's hash. The
# worker's listing of the source's copies leaves such a copy out, since no upstream holds
# it, and its list is renewed from the mailbox's at a turn's end (`UploadedLists`).
MAIL_UPLOAD_KEY: Final = "mail_upload_mailbox"
# The key of a mirrored mail source's sync state that names the mailboxes mail uploads
# wrote copies for, set before the first copy is written, each with what every one of
# its copies' lists holds (`UploadedLists`). A turn's end reads nothing for a source that
# names none, and no longer names a mailbox the card no longer names or one with no copy
# left.
UPLOADED_MAILBOXES_KEY: Final = "mail_uploaded_mailboxes"
# The longest suffix the id of a mailbox's thread adds to the upload's `source_uri`:
# `#thread-<16 hex>`, then a later part's `#part-<n>` within MAX_PARTS. The id is the
# source's item id, which MAX_ITEM_ID_BYTES bounds.
MAILBOX_SUFFIX_BYTES: Final = len(f"#thread-{'0' * 16}#part-{MAX_PARTS - 1}")
# What a person's own thread keeps of each message: every sender's body, attachment names,
# and no automated mail. A person's own mail has no source, so no source's terms apply.
OWN_SENDERS: Final = SenderRules(
    inside=frozenset(),
    external="include",
    exclusions=frozenset(),
    automated="exclude",
    attachment_names=True,
)

# The job's failure codes and the words a person reads.
INVALID: Final = "mail_invalid"
REFUSED: Final = "mailbox_refused"
MEMBERS_UNKNOWN: Final = "mailbox_members_unknown"
NOT_OWN: Final = "mail_not_own"
NO_THREADS: Final = "no_threads"
SOURCE_GONE: Final = "mail_source_gone"
# A job declared `mail` with no mail options: an older build queued a format it did not
# know, and fails it `unsupported_format`, as this one does.
UNQUEUED_TEXT: Final = "a mail job queued without its mail options; upload the file again"
NOT_OWN_TEXT: Final = (
    "None of these threads has one of your verified addresses as sender or recipient. "
    "To upload a team mailbox's mail, choose the mailbox it came from."
)
NO_THREADS_TEXT: Final = (
    "No thread of this file holds a message Loom keeps: each one is automated mail, or a "
    "message the source's sender rules leave out"
)
NO_OWN_THREADS_TEXT: Final = (
    "No thread of yours in this file holds a message Loom keeps: each one is automated mail"
)
CANCELLED_TEXT: Final = "cancelled before its next thread; the threads written before it stay"
# An own upload whose uploader's login handle the directory's read did not answer
# (`aliases.TooManySpellings`), worded as for a directory that cannot be read.
HANDLE_UNREAD_TEXT: Final = (
    "The uploader's login handle could not be read from the directory, so no thread was written."
)


def members_unknown_text(mailbox: str) -> str:
    return (
        f"the members of {mailbox} are not known yet: upload again after the source's "
        "next sync of the mailbox"
    )


def refused_text(mailbox: str, rule: str) -> str:
    return f"{mailbox} is refused under the rule {rule}; nothing of the upload was written"


def source_gone_text(name: str) -> str:
    return (
        f"the mail source {name} was removed or replaced since the upload was submitted; "
        "upload the file again"
    )


class MailOptions(BaseModel):
    """What a mail job's options hold beside its format (`options.mail`): the mailbox and
    the mail source an upload for a mailbox names with that source's id when submitted, or
    for a person's own thread the person it is written for ('' for a caller with none)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    mailbox: str = ""
    mail_source: str = ""
    source_id: str = ""
    person: str = ""

    @classmethod
    def of(cls, options: Mapping[str, Any]) -> MailOptions | None:
        """The mail options of a job's `options`; None for options that hold none, which
        no build that threads mail queues (`UNQUEUED_TEXT`)."""
        raw = options.get("mail")
        return cls.model_validate(raw) if isinstance(raw, dict) else None


def older(a: str, b: str) -> str:
    """The earlier of two times a list was read, as an access list stores them; '' when
    either is none, or no time with an offset."""
    at, bt = parse_iso_aware(a), parse_iso_aware(b)
    if at is None or bt is None:
        return ""
    return a if at <= bt else b


class UploadedLists(NamedTuple):
    """What every list of a mailbox's uploaded copies holds, as the sync state records it
    (`UPLOADED_MAILBOXES_KEY`): the hash of their members (`mail_access.members_sha256`),
    '' when they may not all name the same, and when the oldest of them was read, '' when
    that is not known."""

    members: str
    checked_at: str

    @classmethod
    def of(cls, value: Any) -> UploadedLists:
        """The record a sync state holds; one this build cannot read holds nothing known,
        so the next turn's end reads the mailbox's copies."""
        if not isinstance(value, Mapping):
            return cls("", "")
        members, checked_at = value.get("members"), value.get("checked_at")
        return cls(
            members if isinstance(members, str) else "",
            checked_at if isinstance(checked_at, str) else "",
        )

    def as_json(self) -> dict[str, str]:
        return {"members": self.members, "checked_at": self.checked_at}

    def current(self, reported: str, *, bound_s: int, now: datetime) -> bool:
        """Whether a turn's end leaves every copy as it is, reading none: each list names
        `reported`, the members hash of its mailbox's latest report, when that listing was
        complete, and the oldest is within half the source's bound on a list (`bound_s`),
        past which a worker reads a copy's list again too."""
        read = parse_iso_aware(self.checked_at)
        return bool(reported) and self.members == reported and fresh(read, now, bound_s // 2)

    def uploaded(self, members: str, checked_at: str) -> UploadedLists:
        """The record once an upload wrote copies whose lists hold the members hashed as
        `members`, read at `checked_at`."""
        return UploadedLists(
            self.members if self.members == members else "", older(self.checked_at, checked_at)
        )


class UploadThread(NamedTuple):
    """One thread of an upload: its key (`c:<conversation id>` or `r:<root message id>`),
    its messages, oldest first, and its place among the file's threads (1-based), which a
    refusal names it by."""

    key: str
    messages: tuple[EmailMessage, ...]
    place: int


def threads_of(messages: Iterable[EmailMessage], *, window_days: int) -> list[UploadThread]:
    """`messages` as threads, in the order each began (`mail.thread_records`, automated
    mail included: the source's or the person's rules leave it out when the thread is
    composed). A thread's parts are joined again, since each thread is composed alone."""
    records = mail.thread_records(
        messages, window_days=window_days, automated_senders="include"
    ).records
    found: dict[str, list[EmailMessage]] = {}
    for record in records:
        found.setdefault(record.thread_key, []).extend(record.messages)
    return [UploadThread(key, tuple(kept), n) for n, (key, kept) in enumerate(found.items(), 1)]


def thread_hex(key: str) -> str:
    """The part of a thread's address that names it: 16 hex characters of its key's hash."""
    return sha256_text(key)[:16]


def mailbox_document_id(source_uri: str, key: str) -> str:
    """The id of the mail source's copy of the thread `key` an upload under `source_uri`
    writes for a mailbox (`assigned_uri` builds its address)."""
    return f"{source_uri}#thread-{thread_hex(key)}"


def own_address(source_uri: str, actor: str, key: str) -> str:
    """The address of a person's own thread `key` uploaded under `source_uri` by `actor`:
    two people uploading one thread under one `source_uri` each keep their own copy."""
    return f"{source_uri}#own-{sha256_text(actor)[:12]}-thread-{thread_hex(key)}"


def in_conversation(messages: Iterable[EmailMessage], conversation: str) -> list[EmailMessage]:
    """`messages` as one conversation, `conversation`, as a source's record names it, so the
    composer keeps them one thread (`email_thread.compose_messages`)."""
    return [dataclasses.replace(m, conversation_id=conversation) for m in messages]


def own_messages(
    messages: Iterable[EmailMessage], addresses: Collection[str]
) -> list[EmailMessage]:
    """The messages of `messages` one of `addresses` (lower-cased verified addresses) sent,
    or received as a visible recipient: a blind copy is never read."""
    return [
        m
        for m in messages
        if m.sender.address in addresses or any(who.address in addresses for who in (*m.to, *m.cc))
    ]


def html_only(m: EmailMessage) -> bool:
    """Whether `m`'s body was sent only as HTML, which the writer reads as text through the
    document extractor before the thread is composed."""
    return bool(m.body_html) and not m.body_text.strip()


class Reading(NamedTuple):
    """What composing a thread reads (`email_thread.compose_messages`), decided before any
    body is read: the ids of its messages whose body, sent only as HTML, it reads, and the
    time of the last message it keeps, the date of its copy (None when it keeps none, and
    the thread is composed with no part)."""

    html: frozenset[str]
    last_at: datetime | None


def reading_of(
    thread: UploadThread, senders: SenderRules, *, window_days: int, per_thread_max: int
) -> Reading | None:
    """What composing `thread` under `senders` reads (`Reading`): the messages the sender
    rules and the automated mail rule keep, and those the sender rules leave out, whose
    text the quote strip reads so no reply keeps it. An automated message left out and a
    body the rules omit are read by nothing. None for a thread past the composer's parts
    bound, which is composed from no body."""
    kept = apply_senders(in_conversation(thread.messages, thread.key), senders)
    records = mail.thread_records(
        kept.messages,
        window_days=window_days,
        per_thread_max=per_thread_max,
        automated_senders=senders.automated,
    ).records
    if len(records) > MAX_PARTS:
        return None
    read = (*kept.left_out, *(m for r in records for m in r.messages))
    html = frozenset(m.message_id for m in read if html_only(m) and not m.body_omitted)
    return Reading(html, records[-1].messages[-1].sent_at if records else None)


@dataclasses.dataclass
class Counts:
    """What a job made of its file's threads: those found, those written or held as they
    were, those of other people a person's own upload left out, those every message of
    which is automated mail or left out by the sender rules, those refused (with why), and
    those past `MAX_MBOX_THREADS`; and the bodies sent only as HTML that no extractor read,
    kept with no text."""

    found: int = 0
    kept: int = 0
    not_own: int = 0
    skipped_automated: int = 0
    refused: list[Failure] = dataclasses.field(default_factory=list)
    past_bound: int = 0
    html_unread: int = 0

    def coverage(self) -> dict[str, Any]:
        """The job's coverage, in threads, with the counts a mail job's status reads."""
        lost = ("threads_past_bound",) if self.past_bound else ()
        covered = Coverage(
            unit="threads",
            total=self.found - self.not_own - self.skipped_automated,
            extracted=self.kept,
            failed=tuple(self.refused),
            lost=lost,
        )
        return {
            **covered.to_dict(),
            "threads": self.kept,
            "not_own": self.not_own,
            "skipped_automated": self.skipped_automated,
            "html_unread": self.html_unread,
        }

    def warnings(self) -> list[str]:
        said = []
        if self.past_bound:
            said.append(
                f"{self.past_bound:,} threads past the {MAX_MBOX_THREADS:,} a job writes were "
                "not written; upload them in another file"
            )
        if self.html_unread:
            said.append(
                f"{self.html_unread:,} messages sent only as HTML could not be read as text "
                "and are kept with no body"
            )
        return said

    @property
    def complete(self) -> bool:
        return not self.refused and not self.past_bound


class Cancelled(JobFailed):
    """A cancel read before a thread: the job ends `cancelled`, and `counts` says what it
    made of the threads before it, which stay."""

    def __init__(self, counts: Counts) -> None:
        super().__init__("cancelled", CANCELLED_TEXT)
        self.counts = counts


def refusal(thread: UploadThread, reason: str) -> Failure:
    """`thread`, which the job did not write, by its place in the file and why."""
    return Failure(unit=f"thread {thread.place}", reason=reason)


__all__ = [
    "CANCELLED_TEXT",
    "INVALID",
    "MAILBOX_SUFFIX_BYTES",
    "MAIL_UPLOAD_KEY",
    "MAIL_UPLOAD_MIGRATION",
    "MAX_MBOX_THREADS",
    "MEMBERS_UNKNOWN",
    "NOT_OWN",
    "NOT_OWN_TEXT",
    "NO_OWN_THREADS_TEXT",
    "NO_THREADS",
    "NO_THREADS_TEXT",
    "OWN_SENDERS",
    "REFUSED",
    "SOURCE_GONE",
    "UNQUEUED_TEXT",
    "UPLOADED_MAILBOXES_KEY",
    "Cancelled",
    "Counts",
    "MailOptions",
    "Reading",
    "UploadThread",
    "UploadedLists",
    "html_only",
    "in_conversation",
    "mailbox_document_id",
    "members_unknown_text",
    "older",
    "own_address",
    "own_messages",
    "reading_of",
    "refusal",
    "refused_text",
    "source_gone_text",
    "thread_hex",
    "threads_of",
]
