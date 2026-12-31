"""An email thread a source worker, a mapped or table reader or a push sends as one
structured record under `MEDIA_TYPE`, composed on the server by the mail composer
(`kinds.mail`) as every mail engine's thread is, so the text never depends on the
sender's release. Pure: no I/O.

The record is JSON (docs/guides/document-worker-as-a-service.md#shapes): the mailbox the
thread was read from, the upstream's conversation id, and the thread's messages, each
with its reply headers, sender, visible recipients, time, plain-text body, the headers
that mark automated mail and its attachments' names and sizes. A record is one thread
whatever its reply headers say: its messages are one conversation, the record's id or
else the document's. A thread past the message bound, or whose messages span more than
the thread window, is written as parts, part 0 at the document's address and part n at
`part_id(document_id, n)`, each citing the part before it.

The format refuses what the sender controls: an unknown key, a value of another type, a
missing required value, a time without an offset or past the range of a UTC time, a
mailbox that is no address and a link of another scheme. A value the upstream holds
never refuses the thread, so one a mail client wrote too long is not refused on every
send: a text past its bound is cut, a list keeps its first items (its last for the
references, of which the composer reads the newest), a person's email that is no address
is left out, and of the headers only those that mark automated mail are read.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Final, NamedTuple

from pydantic import BeforeValidator, ConfigDict, Field, StringConstraints
from pydantic import ValidationError as PydanticValidationError

from server.core import mail_domains
from server.core.input_bounds import ClosedModel
from server.knowledge.domain.kinds import author_tags, mail
from server.knowledge.domain.mail_guard import ExternalSenders
from server.knowledge.domain.source_fields import AUTHOR_KEY, CREATED_KEY, ITEM_TYPE_KEY, stamped
from server.knowledge.domain.thread_records import Address, UtcTime, cut, refusal

# The media type a put, or a put_batch entry, sends an email thread's record under.
MEDIA_TYPE: Final = "application/vnd.loom.email-thread+json"
# The copies' `ingested_format` and their item type, the composer's.
FORMAT: Final = mail.ITEM_TYPE
# The word a claim answers among `server_features` once every live process composes such
# a record: a worker sends one only then.
PUT_FEATURE: Final = "email_thread_put"
# schemas/migrations/487_email_thread_shape_gate.sql: a put of a record is taken only once
# every live process runs it, as an older build would store the record's JSON as text.
EMAIL_THREAD_SHAPE_MIGRATION: Final = 487
# The metadata keys of a thread's copies: the mailbox it was read from, the thread's key,
# the part a copy holds, and on part 0 how many parts the thread was written as.
MAILBOX_KEY: Final = "mailbox"
THREAD_KEY: Final = "thread_key"
PART_KEY: Final = "part"
PARTS_KEY: Final = "parts"
# The relation from each later part to the part before it.
CONTINUES: Final = "continues"
# Parts one record is composed into at most: each is a copy a put writes in turn, a
# screen, a read and an embedding each, so a record of more answers `too_large`.
MAX_PARTS: Final = 50  # not a setting: bounds the copy writes of one put

_Url = Annotated[str, StringConstraints(max_length=2048, pattern=r"^(https?://\S+)?$")]
_Mailbox = Annotated[str, StringConstraints(max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")]
_Id = Annotated[str, cut(998)]
_Name = Annotated[str, cut(256)]


def _automated(headers: Any) -> Any:
    """Of a message's headers, an object of names to values, those that mark automated
    mail, by lower-cased name: the composer reads no other, so no other can refuse the
    thread."""
    if not isinstance(headers, dict):
        return headers  # refused as a value of another type
    return {
        name: value
        for raw, value in headers.items()
        if (name := str(raw).strip().lower()) in mail.AUTOMATED_HEADERS
    }


class _Record(ClosedModel):
    """An object of the record. Only a refusal's first error is read, so an object of
    many unknown keys builds one error (`ClosedModel`) and a list stops at its first
    refused item (`fail_fast`), as in an issue record: a payload inflated to the live
    bound builds a few errors, never one for each key or item."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)


class MailPerson(_Record):
    """A sender or a visible recipient: a display name and an address, either '' when the
    header gives none or the address is no address; the address is stored lower-cased."""

    name: _Name = ""
    email: Address = ""


class Attachment(_Record):
    """An attachment's name and size; its content never leaves the sender."""

    name: _Name = ""
    bytes: int = Field(default=0, ge=0)


class EmailThreadMessage(_Record):
    message_id: _Id = Field(..., min_length=1)
    in_reply_to: _Id = ""
    references: Annotated[list[_Id], cut(200, last=True)] = Field(
        default_factory=list, fail_fast=True
    )
    subject: Annotated[str, cut(998)] = ""
    sender: MailPerson = MailPerson()
    to: Annotated[list[MailPerson], cut(500)] = Field(default_factory=list, fail_fast=True)
    cc: Annotated[list[MailPerson], cut(500)] = Field(default_factory=list, fail_fast=True)
    sent_at: UtcTime
    url: _Url = ""
    body_text: str = ""
    headers: Annotated[dict[str, _Id], BeforeValidator(_automated)] = Field(default_factory=dict)
    content_type: Annotated[str, cut(255)] = ""
    encrypted: bool = False
    attachments: Annotated[list[Attachment], cut(200)] = Field(default_factory=list, fail_fast=True)


class EmailThreadRecord(_Record):
    mailbox: _Mailbox  # the named mailbox the thread was read from
    conversation_id: _Id = ""
    messages: list[EmailThreadMessage] = Field(..., min_length=1, max_length=10_000, fail_fast=True)


def parse(text: str) -> EmailThreadRecord:
    """The record `text` holds; RecordInvalid naming the first field the format refuses."""
    try:
        return EmailThreadRecord.model_validate_json(text)
    except PydanticValidationError as e:
        raise refusal(e) from None


def mailbox_of(record: EmailThreadRecord) -> str:
    """The mailbox a record names, as a source names its mailboxes: lower-cased."""
    return record.mailbox.lower()


def _address(person: MailPerson) -> mail.EmailAddress:
    return mail.EmailAddress(person.name, person.email.lower())


def messages_of(record: EmailThreadRecord, conversation: str) -> tuple[mail.EmailMessage, ...]:
    """The composer's messages of `record`, every one in `conversation`: each address
    lower-cased, and of its headers those that mark automated mail, by lower-cased name,
    which are all the record keeps."""
    return tuple(
        mail.EmailMessage(
            message_id=m.message_id,
            conversation_id=conversation,
            in_reply_to=m.in_reply_to,
            references=tuple(m.references),
            subject=m.subject,
            sender=_address(m.sender),
            to=tuple(map(_address, m.to)),
            cc=tuple(map(_address, m.cc)),
            sent_at=m.sent_at,
            url=m.url,
            body_text=m.body_text,
            headers=dict(m.headers),
            content_type=m.content_type.strip().lower(),
            encrypted=m.encrypted,
            attachments=tuple((a.name, a.bytes) for a in m.attachments),
        )
        for m in record.messages
    )


def part_id(document_id: str, n: int) -> str:
    """The id the copy of part `n` of the thread `document_id` is addressed by: the
    document's own for part 0."""
    return document_id if n == 0 else f"{document_id}#part-{n}"


def parts_of(metadata: Mapping[str, Any]) -> int:
    """How many parts the first part of a thread, whose copy's metadata is `metadata`,
    says the thread was written as; 0 for any other copy."""
    parts = metadata.get(PARTS_KEY)
    first = metadata.get(PART_KEY) == 0 and metadata.get(ITEM_TYPE_KEY) == FORMAT
    return parts if first and type(parts) is int and parts > 0 else 0


def later_part(metadata: Mapping[str, Any]) -> bool:
    """Whether the copy whose metadata is `metadata` holds a part of a thread after its
    first."""
    part = metadata.get(PART_KEY)
    return metadata.get(ITEM_TYPE_KEY) == FORMAT and type(part) is int and part > 0


def mailbox_kept(metadata: Mapping[str, Any], removed: Collection[str]) -> dict[str, Any]:
    """A thread copy's metadata once the participants at the addresses `removed` left it:
    without its mailbox when that is one of them, as a person erasure of the owner of a
    mailbox later found to be theirs takes its address with their turns."""
    mailbox = metadata.get(MAILBOX_KEY)
    if not (isinstance(mailbox, str) and mailbox and mailbox in removed):
        return dict(metadata)
    return {k: v for k, v in metadata.items() if k != MAILBOX_KEY}


class Part(NamedTuple):
    """One part of a thread as its copy is written: its record and its composed text."""

    record: mail.EmailThreadRecord
    composed: mail.ComposedThread

    def names(self, address: str) -> bool:
        """Whether a participant of the part, a sender or a visible recipient, holds
        `address`."""
        return any(p.email == address for p in self.composed.participants)


def later_part_fields(
    part: Part, metadata: Mapping[str, Any], tags: Sequence[str]
) -> tuple[dict[str, Any], list[str]]:
    """The metadata and tags of a later part of a thread whose first part's copy holds
    `metadata` and `tags`: by the sender of the part's own first message, from when that
    was sent, and without the first part's author's tag when that is someone else. The
    first part's author may be nobody the later part names, and a person erasure finds a
    copy by its turn map alone."""
    first = part.record.messages[0]
    own = stamped(first.sent_at, first.sender.name)
    kept = {k: v for k, v in metadata.items() if k not in (CREATED_KEY, AUTHOR_KEY)} | own
    author = str(metadata.get(AUTHOR_KEY) or "")
    if own.get(AUTHOR_KEY) == author:
        return kept, list(tags)
    gone = author_tags(author, on=True)
    return kept, [t for t in tags if t not in gone]


class Thread(NamedTuple):
    """A record as its copies are written: the mailbox it names, its parts in order (none
    when every message is automated mail the composer leaves out or a sender rule drops),
    and the messages the sender rules left out: outside senders' under `exclude`, and
    those a sender exclusion names."""

    mailbox: str
    parts: tuple[Part, ...]
    external_left_out: int = 0
    excluded_left_out: int = 0


@dataclass(frozen=True, slots=True)
class SenderRules:
    """What a mail source keeps of each message, by its sender: `inside`, the org's
    verified domains, any other sender being outside; `external`, the rule in force for
    an outside sender (`mail_guard.external_senders_effective`); `exclusions`, addresses
    and `@domain`s whose messages are left out; whether automated mail is kept; and
    whether a message's turn lists its attachments' names and sizes. The domains and
    exclusions are in their normal form (`mail_domains.normalized`,
    `mail_guard.sender_exclusions_of`). No field has a default, so every caller states
    each rule (`mail_access.sender_rules`) and none keeps every body by omission."""

    inside: frozenset[str]
    external: ExternalSenders
    exclusions: frozenset[str]
    automated: mail.AutomatedSenders
    attachment_names: bool


def _sender(address: str) -> tuple[str, str]:
    """A sender's address and its domain in the form exclusions and verified domains are
    kept in: the local part at the domain's normal form (`mail_domains.of_email`), so a
    U-label and its A-label match; '' for each when the address has no such domain."""
    domain = mail_domains.of_email(address)
    return (f"{address.rpartition('@')[0]}@{domain}", domain) if domain else ("", "")


class Kept(NamedTuple):
    """A thread's messages as a source's sender rules keep them (`apply_senders`): those
    written, those left out, and how many were left out for an outside sender and for an
    exclusion."""

    messages: list[mail.EmailMessage]
    left_out: list[mail.EmailMessage]
    external: int
    excluded: int


def apply_senders(messages: Sequence[mail.EmailMessage], rules: SenderRules) -> Kept:
    """`messages` as `rules` keep them, before they are threaded: those a sender exclusion
    names left out, an outside sender's left out under `exclude` or kept with no body
    under `omit_bodies`, and the attachment list dropped when the source lists no
    attachment names. A message left out stays readable to the quote strip (`compose`),
    so a reply keeps none of its text."""
    kept: list[mail.EmailMessage] = []
    left_out: list[mail.EmailMessage] = []
    external = 0
    for m in messages:
        address, domain = _sender(m.sender.address)
        if address in rules.exclusions or f"@{domain}" in rules.exclusions:
            left_out.append(m)
            continue
        if not domain or domain not in rules.inside:
            if rules.external == "exclude":
                external += 1
                left_out.append(m)
                continue
            if rules.external == "omit_bodies":
                m = dataclasses.replace(m, body_omitted=True)
        if not rules.attachment_names and m.attachments:
            m = dataclasses.replace(m, attachments=())
        kept.append(m)
    return Kept(kept, left_out, external, len(left_out) - external)


def _quoting(
    record: mail.EmailThreadRecord, left_out: Sequence[mail.EmailMessage]
) -> mail.EmailThreadRecord:
    """`record` with the messages the sender rules left out among those its composer reads
    only to strip the copies its messages quote (`EmailThreadRecord.context`): a reply
    to a left-out message, or one sent after it, is read against it."""
    if not left_out:
        return record
    context = sorted((*record.context, *left_out), key=mail.sent_order)
    return dataclasses.replace(record, context=tuple(context))


def compose(
    record: EmailThreadRecord,
    document_id: str,
    *,
    window_days: int,
    per_thread_max: int,
    senders: SenderRules,
) -> Thread | None:
    """`record`, the thread `document_id`, as its parts: one conversation, the record's
    or else the document's, its messages kept as `senders` says (`apply_senders`), cut at
    `per_thread_max` messages and at `window_days` from a part's first, automated mail
    left out and counted unless the source includes it, each part composed by the mail
    composer, which strips the copies its messages quote of a message left out too. None
    for a record of more than MAX_PARTS parts, before any is composed: the composition is
    the costly step, and such a record is sent again at every full turn."""
    conversation = record.conversation_id or document_id
    return compose_messages(
        messages_of(record, conversation),
        mailbox_of(record),
        window_days=window_days,
        per_thread_max=per_thread_max,
        senders=senders,
    )


def compose_messages(
    messages: Sequence[mail.EmailMessage],
    mailbox: str,
    *,
    window_days: int,
    per_thread_max: int,
    senders: SenderRules,
) -> Thread | None:
    """`messages`, one conversation, as the parts of a thread of `mailbox` (`compose`): a
    source's record, or a thread of a mail upload. None for more than MAX_PARTS parts."""
    kept = apply_senders(messages, senders)
    records = mail.thread_records(
        kept.messages,
        window_days=window_days,
        per_thread_max=per_thread_max,
        automated_senders=senders.automated,
    ).records
    if len(records) > MAX_PARTS:
        return None
    return Thread(
        mailbox=mailbox,
        parts=tuple(Part(r, mail.compose_thread(_quoting(r, kept.left_out))) for r in records),
        external_left_out=kept.external,
        excluded_left_out=kept.excluded,
    )


__all__ = [
    "CONTINUES",
    "EMAIL_THREAD_SHAPE_MIGRATION",
    "FORMAT",
    "MAILBOX_KEY",
    "MAX_PARTS",
    "MEDIA_TYPE",
    "PARTS_KEY",
    "PART_KEY",
    "PUT_FEATURE",
    "THREAD_KEY",
    "Attachment",
    "EmailThreadMessage",
    "EmailThreadRecord",
    "Kept",
    "MailPerson",
    "Part",
    "SenderRules",
    "Thread",
    "apply_senders",
    "compose",
    "compose_messages",
    "later_part",
    "later_part_fields",
    "mailbox_kept",
    "mailbox_of",
    "messages_of",
    "parse",
    "part_id",
    "parts_of",
]
