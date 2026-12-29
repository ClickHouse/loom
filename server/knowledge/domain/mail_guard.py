"""The personal-mailbox guard of a mail source: a source assigned to a worker with the shape
`email_thread` names the mailboxes and list archives it reads, and every mailbox is decided
on the facts of the org's person stores, the evidence the worker reports of it and a person
admin's attestation. Pure: no I/O. The reads are `server.knowledge.app.mail_guard`'s.

A mailbox is refused when any form of its address (the address lower-cased, and without a
`+tag` sub-address) is or was a person's address in any store; when the worker reports it
as a user mailbox, or converted from one; when the credential the worker reads it with
reaches more than the named mailboxes, or its reach cannot be stated and no person admin
acknowledged that; and when the directory reports no type and nobody attested its purpose
and owner. A mailbox the worker has not reported yet is pending, and one the worker's
mapping does not name is unmapped: both are stored, and each claim names them withheld
until the evidence comes. When a person store cannot be read, every mailbox is refused
`person_stores_unread`, as not checked. Each refusal names its rule, never a person
(docs/guides/mail-sources.md).
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, get_args

from server.core import mail_domains
from server.core.errors import BadConfigError, ValidationError
from server.core.hashing import sha256_value
from server.core.keyed_hash import CONTACT_RE
from server.knowledge.domain.kinds.mail import AutomatedSenders
from server.knowledge.domain.modes import terms_ceiling
from server.knowledge.domain.source_contract import Terms, tighter_terms

# The migration whose build reads mail sources: no mail field is taken until every live
# process runs it, so an older build never holds a mail source it would sync unguarded.
MAIL_SOURCES_MIGRATION: Final = 437
# schemas/migrations/525_mail_terms_gate.sql: the sender fields and the terms field
# `outside_bodies` are taken, and the member report checked, only once every live process
# runs it.
MAIL_TERMS_MIGRATION: Final = 525
SHAPE: Final = "email_thread"
# How a mail source treats a sender outside the org's verified domains: as any sender,
# with no body stored, or left out.
ExternalSenders = Literal["include", "omit_bodies", "exclude"]
EXTERNAL_SENDERS: Final[tuple[ExternalSenders, ...]] = get_args(ExternalSenders)
AttachmentNames = Literal["on", "off"]
ATTACHMENT_NAMES: Final[tuple[AttachmentNames, ...]] = get_args(AttachmentNames)
AUTOMATED_SENDERS: Final[tuple[AutomatedSenders, ...]] = get_args(AutomatedSenders)
# not a setting: the wire's bound on a source's sender exclusions
SENDER_EXCLUSIONS_MAX: Final = 500
# The rules in the order `decide` tries them.
RULES: Final = (
    "person_stores_unread",
    "person_address",
    "mailbox_unmapped",
    "mailbox_pending",
    "user_mailbox",
    "converted_mailbox",
    "credential_too_wide",
    "mailbox_evidence_missing",
)
# The rules that store a mailbox, which each claim names withheld until its evidence comes.
PENDING_RULES: Final = frozenset({"mailbox_unmapped", "mailbox_pending"})
# The rule of an email thread put from a mailbox the source does not name, a source with
# no mail fields included.
MAILBOX_UNNAMED: Final = "mailbox_unnamed"
# The rules a put of an email thread is refused under (`mailbox_refused`): the mailbox is
# not the source's, or the guard does not admit it, pending or refused.
PUT_RULES: Final = (MAILBOX_UNNAMED, *RULES)
# The refusal `reason` a call answers for each refusing rule; a call answers
# `person_stores_unread` as a retryable 503, deciding nothing.
REASONS: Final[Mapping[str, str]] = {
    "person_stores_unread": "person_stores_unread",
    "person_address": "personal_mailbox",
    "user_mailbox": "personal_mailbox",
    "converted_mailbox": "personal_mailbox",
    "credential_too_wide": "credential_too_wide",
    "mailbox_evidence_missing": "mailbox_evidence_missing",
}
# The text key of a credential the provider cannot scope (or the mapping did not report),
# which `credential_too_wide` refuses with a text of its own.
CREDENTIAL_UNSCOPED: Final = "credential_unscoped"
# The 422 message of each refusal, by text key; `{address}` is the mailbox. Held equal to
# sdk/testdata/refusals/mail_guard.json, which the dashboard tests read.
REFUSAL_TEXT: Final[Mapping[str, str]] = {
    "person_stores_unread": (
        "Mailbox {address} was not checked: a store of people's addresses could not be "
        "read. The next pass checks it again."
    ),
    "person_address": (
        "Mailbox {address} is refused: its address is or was a person's address or alias. "
        "Use a mailbox address no person holds."
    ),
    "user_mailbox": (
        "Mailbox {address} is refused: the directory reports it as a user mailbox. Shared, "
        "group, list and resource mailboxes can be read."
    ),
    "converted_mailbox": (
        "Mailbox {address} is refused: it was converted from a user mailbox. Shared, group, "
        "list and resource mailboxes can be read."
    ),
    "mailbox_evidence_missing": (
        "Mailbox {address} has no type evidence from the directory and no attestation; "
        "attest its purpose and owner, or map its type."
    ),
    "credential_too_wide": (
        "The credential reaches more than the named mailboxes; scope it to them."
    ),
    CREDENTIAL_UNSCOPED: (
        "The credential's reach cannot be checked against the named mailboxes; scope it to "
        "them, or have a person admin acknowledge the wide credential."
    ),
}
# The card and dialog line of each verdict, by text key; `{type}` and `{purpose}` fill
# the two `ok` lines. Held equal to sdk/testdata/refusals/mail_guard.json.
CARD_TEXT: Final[Mapping[str, str]] = {
    "ok_directory": "Reading: {type} mailbox, from the directory",
    "ok_attested": "Reading: attested ({purpose})",
    "scope_unverified": "Credential scope unverified",
    "mailbox_pending": "Waiting for the worker's evidence",
    "mailbox_unmapped": "The worker's mapping does not name this mailbox",
    "person_stores_unread": (
        "Not checked: a store of people's addresses could not be read; the next pass checks again"
    ),
    "person_address": "Refused: its address is or was a person's address or alias",
    "user_mailbox": "Refused: the directory reports a user mailbox",
    "converted_mailbox": "Refused: converted from a user mailbox",
    "credential_too_wide": "Refused: the credential reaches more than the named mailboxes",
    CREDENTIAL_UNSCOPED: "Refused: the credential's reach cannot be checked",
    "mailbox_evidence_missing": "Refused: no type evidence and no attestation",
}
ATTESTATION_TEXT_MAX: Final = 200  # not a setting: the wire bound of purpose and owner
ADDRESS_MAX: Final = 254  # not a setting: the longest address a mail path carries
# The reason a claim names a mail source blocked whose card a later build wrote.
MAIL_UNREADABLE: Final = "mail_unreadable"

MailboxType = Literal["shared", "group", "list", "resource", "user", ""]
CredentialScope = Literal["mailboxes", "wider", "unscoped", ""]
TYPES: Final = ("shared", "group", "list", "resource", "user")
SCOPES: Final = ("mailboxes", "wider", "unscoped")


@dataclass(frozen=True, slots=True)
class MailboxEvidence:
    """What the worker last reported of one mailbox."""

    type: MailboxType = ""  # '' when the upstream reports none
    converted_from: Literal["user", ""] = ""
    # 'mailboxes': the provider scoped the credential to the named set; 'wider': the
    # provider scopes credentials and this one reaches more; 'unscoped': the provider
    # cannot scope one; '' when the mapping reports none.
    credential_scope: CredentialScope = ""
    reported_at: str = ""  # ISO UTC

    def as_json(self) -> dict[str, str]:
        return {
            "type": self.type,
            "converted_from": self.converted_from,
            "credential_scope": self.credential_scope,
            "reported_at": self.reported_at,
        }

    @classmethod
    def of(cls, raw: Mapping[str, Any]) -> MailboxEvidence:
        """Evidence as a state or a report holds it. A type or scope this build does not
        know reads as unreported: a mailbox of unreported type is read only with an
        attestation, and one of unreported scope only with the acknowledgement. Any
        `converted_from` but `user` reads as not converted."""
        kind = str(raw.get("type") or "")
        scope = str(raw.get("credential_scope") or "")
        return cls(
            type=kind if kind in TYPES else "",  # type: ignore[arg-type]
            converted_from="user" if raw.get("converted_from") == "user" else "",
            credential_scope=scope if scope in SCOPES else "",  # type: ignore[arg-type]
            reported_at=str(raw.get("reported_at") or ""),
        )

    def sha256(self) -> str:
        """The evidence's hash, its report time left out, so a pass that reports the same
        evidence keeps it."""
        body = {k: v for k, v in self.as_json().items() if k != "reported_at"}
        return sha256_value(body)


@dataclass(frozen=True, slots=True)
class MemberReport:
    """A mailbox's latest member report, when that listing was complete, as its sync-state
    entry keeps it: the hash of the list (`members_sha256`) and its size. Never an
    address."""

    sha256: str
    count: int


def member_report(entry: Mapping[str, Any] | None) -> MemberReport | None:
    """The latest member report a mailbox's sync-state entry holds, when that listing was
    complete; None before any report, and after one whose listing did not finish, which
    replaced the earlier report."""
    entry = entry or {}
    sha, count = entry.get("members_sha256"), entry.get("members_n")
    if entry.get("complete") is not True or not isinstance(sha, str) or not sha:
        return None
    return MemberReport(sha, count) if type(count) is int else None


class MailUnreadable(ValueError):
    """A card's `mail` column this build does not read: a later build wrote it."""


@dataclass(frozen=True, slots=True)
class Attestation:
    """A person admin's statement of a mailbox's purpose and owner. Who attested is the
    actor of its journal record, which seals it; the card keeps no admin's subject."""

    purpose: str
    owner: str
    at: str  # ISO UTC

    def as_json(self) -> dict[str, str]:
        return {"purpose": self.purpose, "owner": self.owner, "at": self.at}


@dataclass(frozen=True, slots=True)
class MailConfig:
    """A mail source's fields, the card's `mail` column as JSON."""

    shape: Literal["email_thread"]
    mailboxes: tuple[str, ...]  # lower-cased, unique, in the order sent
    attestations: Mapping[str, Attestation] = field(default_factory=dict)
    credential_ack: bool = False
    external_senders: ExternalSenders = "include"
    # Addresses and `@domain`s whose messages are left out, in the form
    # `sender_exclusions_of` keeps them, in the order sent.
    sender_exclusions: tuple[str, ...] = ()
    automated_senders: AutomatedSenders = "exclude"
    attachment_names: AttachmentNames = "on"

    def as_json(self) -> str:
        """The column's JSON; a sender field only when it is not its default, so a source
        that sets none keeps the form an earlier build wrote."""
        body: dict[str, Any] = {
            "shape": self.shape,
            "mailboxes": list(self.mailboxes),
            "attestations": {a: t.as_json() for a, t in sorted(self.attestations.items())},
            "credential_ack": self.credential_ack,
        }
        for key, default in _SENDER_DEFAULTS.items():
            if (value := getattr(self, key)) != default:
                body[key] = list(value) if isinstance(value, tuple) else value
        return json.dumps(body, sort_keys=True)


@dataclass(frozen=True, slots=True)
class Facts:
    """What the person stores hold of the forms of a set of mailboxes: every form
    (`address_forms`) found in any of them. `readable` False when a store could not be
    read: then every mailbox is refused `person_stores_unread`."""

    person_forms: frozenset[str] = frozenset()
    readable: bool = True


UNREADABLE: Final = Facts(readable=False)


@dataclass(frozen=True, slots=True)
class Verdict:
    state: Literal["ok", "pending", "refused"]
    rule: str = ""  # the refused or pending rule; '' when ok
    scope_verified: bool = True  # False when admitted on the acknowledgement
    text: str = ""  # the text key of REFUSAL_TEXT and CARD_TEXT; '' when ok

    @property
    def reason(self) -> str:
        """The refusal `reason` a call answers; '' for a verdict that refuses nothing."""
        return REASONS.get(self.rule, "") if self.state == "refused" else ""


def mailbox_refusal(address: str) -> str | None:
    """Why `address` names no mailbox, or None: a mailbox is one email address, at most
    ADDRESS_MAX characters."""
    if len(address) > ADDRESS_MAX or not CONTACT_RE.fullmatch(address):
        return "a mailbox is one email address"
    return None


def address_forms(address: str) -> tuple[str, ...]:
    """The address lower-cased, and with any `+tag` sub-address removed from its local part:
    the forms a person store may hold it by."""
    lowered = address.strip().lower()
    local, at, domain = lowered.rpartition("@")
    base = local.partition("+")[0]
    if at and base and base != local:
        return (lowered, f"{base}@{domain}")
    return (lowered,)


def forms_of(addresses: Collection[str]) -> set[str]:
    """Every form of `addresses`; a blank address has none, as no store holds it."""
    return {f for a in addresses for f in address_forms(a) if f}


def decide(
    address: str,
    evidence: MailboxEvidence | None,
    attestation: Attestation | None,
    facts: Facts,
    *,
    wide_ack: bool,
    unmapped: bool,
) -> Verdict:
    """The verdict of one mailbox, by the first rule that holds:
    1. person_stores_unread: a person store could not be read (refused), so no mailbox is
       admitted on a partial read;
    2. person_address: any form is in `facts` (refused);
    3. mailbox_unmapped: the last report listed the mailboxes the worker's mapping names
       and this one is not among them (pending);
    4. mailbox_pending: no evidence yet, attested or not, since only the worker reports the
       type and the credential's scope (pending);
    5. user_mailbox: type `user` (refused);
    6. converted_mailbox: converted from a user mailbox (refused);
    7. credential_too_wide: scope `wider`, always (refused);
    8. credential_too_wide: scope `unscoped` or unreported without the acknowledgement
       (refused); with it, ok and `scope_verified` False;
    9. mailbox_evidence_missing: no type and no attestation (refused).
    Else ok. An attestation answers rule 9 alone."""
    if not facts.readable:
        return _refused("person_stores_unread")
    if any(f in facts.person_forms for f in address_forms(address)):
        return _refused("person_address")
    if unmapped:
        return Verdict("pending", "mailbox_unmapped", text="mailbox_unmapped")
    if evidence is None:
        return Verdict("pending", "mailbox_pending", text="mailbox_pending")
    if evidence.type == "user":
        return _refused("user_mailbox")
    if evidence.converted_from == "user":
        return _refused("converted_mailbox")
    if evidence.credential_scope == "wider":
        return _refused("credential_too_wide")
    verified = evidence.credential_scope == "mailboxes"
    if not verified and not wide_ack:
        return Verdict("refused", "credential_too_wide", text=CREDENTIAL_UNSCOPED)
    if not evidence.type and attestation is None:
        return _refused("mailbox_evidence_missing")
    return Verdict("ok", scope_verified=verified)


def _refused(rule: str) -> Verdict:
    return Verdict("refused", rule, text=rule)


def refusal_text(verdict: Verdict, address: str) -> str:
    return REFUSAL_TEXT[verdict.text].format(address=address)


def card_lines(
    verdict: Verdict, evidence: MailboxEvidence | None, attestation: Attestation | None
) -> list[str]:
    """The card's and the dialog's lines of one mailbox."""
    if verdict.state != "ok":
        return [CARD_TEXT[verdict.text]]
    if evidence is not None and evidence.type:
        lines = [CARD_TEXT["ok_directory"].format(type=evidence.type)]
    else:
        purpose = attestation.purpose if attestation is not None else ""
        lines = [CARD_TEXT["ok_attested"].format(purpose=purpose)]
    if not verdict.scope_verified:
        lines.append(CARD_TEXT["scope_unverified"])
    return lines


def mail_config(raw: str) -> MailConfig | None:
    """The card's `mail` column parsed; None when it is '' (the source is no mail source).
    A column this build cannot read raises MailUnreadable: the caller refuses, never
    reading the source as one with no mailbox."""
    if not raw:
        return None
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.get("shape") != SHAPE:
        raise MailUnreadable("the card's mail column is not a mail source this build reads")
    mailboxes, attested = body.get("mailboxes") or [], body.get("attestations") or {}
    if not (
        isinstance(mailboxes, list)
        and all(isinstance(m, str) for m in mailboxes)
        and isinstance(attested, dict)
        and all(isinstance(t, dict) for t in attested.values())
    ):
        raise MailUnreadable("the card's mail fields are not in a form this build reads")
    attestations = {
        str(a): Attestation(
            purpose=str(t.get("purpose") or ""),
            owner=str(t.get("owner") or ""),
            at=str(t.get("at") or ""),
        )
        for a, t in attested.items()
    }
    # A sender field the column leaves out takes `MailConfig`'s default.
    senders = {f: body[f] for f in SENDER_FIELDS if body.get(f) is not None}
    exclusions = senders.get("sender_exclusions", [])
    if not (
        senders.get("external_senders") in (None, *EXTERNAL_SENDERS)
        and senders.get("automated_senders") in (None, *AUTOMATED_SENDERS)
        and senders.get("attachment_names") in (None, *ATTACHMENT_NAMES)
        and isinstance(exclusions, list)
        and all(isinstance(e, str) for e in exclusions)
    ):
        raise MailUnreadable("the card's sender fields are not in a form this build reads")
    if "sender_exclusions" in senders:
        senders["sender_exclusions"] = tuple(exclusions)
    return MailConfig(
        shape=SHAPE,
        mailboxes=tuple(mailboxes),
        attestations=attestations,
        credential_ack=bool(body.get("credential_ack")),
        **senders,
    )


def named_mailboxes(config: MailConfig | None) -> tuple[str, ...]:
    """The mailboxes a source's mail fields `config` name; none for a source with none."""
    return config.mailboxes if config is not None else ()


def mailboxes_of(sent: Sequence[str], *, most: int) -> tuple[str, ...]:
    """The sent mailboxes lower-cased, each once in the order sent: 1 to `most`, each one
    email address; 422 otherwise."""
    if not sent:
        raise ValidationError("mailboxes: name at least one mailbox", reason="mailboxes")
    found = tuple(dict.fromkeys(a.strip().lower() for a in sent))
    if len(found) > most:
        raise ValidationError(
            f"mailboxes: at most {most} mailboxes a source", reason="too_many_mailboxes"
        )
    for address in found:
        if why := mailbox_refusal(address):
            raise ValidationError(f"mailboxes: {address!r}: {why}", reason="mailboxes")
    return found


def merge_attestations(
    stored: Mapping[str, Attestation],
    sent: Sequence[Mapping[str, Any]] | None,
    *,
    at: str,
) -> dict[str, Attestation]:
    """The attestations after a call, by address: None keeps `stored`; [] withdraws all; an
    entry adds or replaces its address's attestation, and one sent again with the same
    purpose and owner keeps the stored one, its time with it, so a retry changes nothing;
    `{address, withdraw: true}` removes it; every address not sent keeps its attestation."""
    if sent is None:
        return dict(stored)
    if not sent:
        return {}
    merged = dict(stored)
    for entry in sent:
        address = str(entry["address"]).strip().lower()
        if entry.get("withdraw"):
            merged.pop(address, None)
            continue
        purpose, owner = str(entry["purpose"]), str(entry["owner"])
        held = merged.get(address)
        if held is None or (held.purpose, held.owner) != (purpose, owner):
            merged[address] = Attestation(purpose=purpose, owner=owner, at=at)
    return merged


def sender_exclusions_of(sent: Sequence[str]) -> tuple[str, ...]:
    """The sent exclusions each once in the order sent, in the form a sender is matched in
    (`email_thread.apply_senders`): an address as its local part lower-cased at its
    domain's normal form, an `@domain` as `@` and that form (`mail_domains.normalized`:
    NFKC, lower-cased, its IDNA A-label, no trailing dot), so either spelling of a domain
    matches; BAD_CONFIG for an entry that is neither. The wire holds the list to
    `SENDER_EXCLUSIONS_MAX`."""
    found: dict[str, None] = {}
    for entry in sent:
        local, at, domain = entry.strip().rpartition("@")
        normal = mail_domains.normalized(domain)
        if not at or not normal or any(c.isspace() or c == "@" for c in local):
            raise BadConfigError(
                f"sender_exclusions: {entry.strip()!r} is neither an address nor an @domain",
                reason="sender_exclusions",
            )
        found[f"{local.lower()}@{normal}"] = None
    return tuple(found)


@dataclass(frozen=True, slots=True)
class SenderFields:
    """The sender fields one call sends; None for each it leaves as stored."""

    external_senders: ExternalSenders | None = None
    sender_exclusions: Sequence[str] | None = None
    automated_senders: AutomatedSenders | None = None
    attachment_names: AttachmentNames | None = None


NO_SENDER_FIELDS: Final = SenderFields()
# The sender fields of a mail source, and their defaults (`MailConfig`'s), which the
# card's column leaves out.
SENDER_FIELDS: Final = tuple(f.name for f in dataclasses.fields(SenderFields))
_SENDER_DEFAULTS: Final[Mapping[str, object]] = {
    f.name: f.default for f in dataclasses.fields(MailConfig) if f.name in SENDER_FIELDS
}


def config_after(
    stored: MailConfig | None,
    *,
    shape: str | None,
    mailboxes: Sequence[str] | None,
    attestations: Sequence[Mapping[str, Any]] | None,
    credential_ack: bool | None,
    at: str,
    most: int,
    senders: SenderFields = NO_SENDER_FIELDS,
) -> MailConfig:
    """The mail fields after a call that sent at least one of them, over `stored`: a source
    with none takes them only with `shape` and `mailboxes` (BAD_CONFIG `mail_shape`); a new
    list of mailboxes replaces the stored one, and the attestation of an address it leaves
    out goes with it; an attestation of an address the list does not name is refused. A
    sender field sent replaces the stored one; one left out keeps it."""
    if stored is None and shape is None:
        raise BadConfigError(
            "mailboxes: this source is not a mail source; give it shape email_thread with "
            "knowledge.source.worker_assign",
            reason="mail_shape",
        )
    if stored is None and mailboxes is None:
        raise ValidationError(
            "mailboxes: a mail source names the mailboxes it reads", reason="mailboxes"
        )
    if mailboxes is not None:
        boxes = mailboxes_of(mailboxes, most=most)
    else:
        boxes = stored.mailboxes if stored is not None else ()
    merged = merge_attestations(
        stored.attestations if stored is not None else {}, attestations, at=at
    )
    given = {str(e["address"]).strip().lower() for e in attestations or () if not e.get("withdraw")}
    if strays := sorted(given - set(boxes)):
        raise ValidationError(
            f"mailbox_attestations: {', '.join(strays)} is not among the source's mailboxes",
            reason="mailboxes",
        )
    base = stored if stored is not None else MailConfig(shape=SHAPE, mailboxes=())
    return MailConfig(
        shape=SHAPE,
        mailboxes=boxes,
        attestations={a: t for a, t in merged.items() if a in boxes},
        credential_ack=credential_ack if credential_ack is not None else base.credential_ack,
        external_senders=senders.external_senders or base.external_senders,
        sender_exclusions=(
            sender_exclusions_of(senders.sender_exclusions)
            if senders.sender_exclusions is not None
            else base.sender_exclusions
        ),
        automated_senders=senders.automated_senders or base.automated_senders,
        attachment_names=senders.attachment_names or base.attachment_names,
    )


@dataclass(frozen=True, slots=True)
class AttestationChanges:
    """What a call changed of the person admins' acts: the addresses whose attestation it
    added or replaced, those it withdrew, and the acknowledgement it set or cleared (None
    when unchanged)."""

    added: tuple[str, ...] = ()
    withdrawn: tuple[str, ...] = ()
    ack: bool | None = None


def attestation_changes(before: MailConfig | None, after: MailConfig) -> AttestationChanges:
    old = before.attestations if before is not None else {}
    old_ack = before.credential_ack if before is not None else False
    return AttestationChanges(
        added=tuple(a for a, t in sorted(after.attestations.items()) if old.get(a) != t),
        withdrawn=tuple(a for a in sorted(old) if a not in after.attestations),
        ack=after.credential_ack if after.credential_ack != old_ack else None,
    )


# -- the terms line ----------------------------------------------------------------------------

# The Terms line's sentences, which the dialog, the card and `inspect` print as the server
# answers them (`terms_line`).
TERMS_UNKNOWN: Final = "Terms: known after the worker's first pass"
TERMS_ADMIN_ONLY: Final = (
    "At most {days} days (your limit); the provider's terms are known after the worker's first pass"
)
TERMS_ADMIN_NONE_ONLY: Final = (
    "No copies kept (your limit); the provider's terms are known after the worker's first pass"
)
TERMS_ROLLING_PROVIDER: Final = (
    "Copies kept {days} days under the provider's terms; mined decisions purge with them"
)
TERMS_ROLLING_ADMIN: Final = "Copies kept {days} days (your limit); mined decisions purge with them"
# Of a mirrored source, which mines nothing under a window (`mining.window_refuses`).
TERMS_ROLLING_MIRRORED_PROVIDER: Final = (
    "Copies kept {days} days under the provider's terms; no decisions are mined from them"
)
TERMS_ROLLING_MIRRORED_ADMIN: Final = (
    "Copies kept {days} days (your limit); no decisions are mined from them"
)
TERMS_LIVE_PROVIDER: Final = "No copies kept under the provider's terms"
TERMS_LIVE_ADMIN: Final = "No copies kept (your limit)"
TERMS_NO_LIMIT: Final = "No terms limit"
OUTSIDE_DENIED: Final = "Outside senders' bodies are not stored under the provider's terms"
OUTSIDE_UNSTATED: Final = (
    "Outside senders' bodies are not stored: the worker's spec does not say the provider's "
    "terms allow them"
)
OUTSIDE_ADMIN: Final = "Outside senders' bodies are not stored (your limit)"


def terms_line(declared: Terms | None, admin: Terms | None, *, mirrored: bool) -> str:
    """The line a mail source's Add dialog, its card and `inspect` show for its terms:
    `declared`, the terms its spec's contract declares under the assigned digest (None
    before the worker's first done commit, and under another digest), tightened by
    `admin`, the card's terms or a preview's. A limit is named the provider's only when
    the declared terms set it. A rolling line says what becomes of the decisions mined
    from the copies: they purge with them, or, for a `mirrored` source, which mines
    nothing under a window (`mining.window_refuses`), none are mined. Once declared terms
    exist, a second sentence says when outside senders' bodies are not stored, and why;
    before then, only when the admin's terms deny them, as nothing else is known of
    them."""
    if declared is None:
        if admin is not None and admin.storage == "bounded":
            line = TERMS_ADMIN_ONLY.format(days=admin.bounded_days)
        elif admin is not None and admin.storage == "forbidden":
            line = TERMS_ADMIN_NONE_ONLY
        else:
            line = TERMS_UNKNOWN
        denied = admin is not None and admin.outside_bodies == "deny"
        return f"{line}. {OUTSIDE_ADMIN}" if denied else line
    effective = tighter_terms(declared, admin)
    ceiling = terms_ceiling(effective)
    if ceiling.name == "rolling":
        provider = declared.storage == "bounded" and declared.bounded_days == ceiling.days
        if mirrored:
            sentence = TERMS_ROLLING_MIRRORED_PROVIDER if provider else TERMS_ROLLING_MIRRORED_ADMIN
        else:
            sentence = TERMS_ROLLING_PROVIDER if provider else TERMS_ROLLING_ADMIN
        line = sentence.format(days=ceiling.days)
    elif ceiling.name == "live":
        line = TERMS_LIVE_PROVIDER if declared.storage == "forbidden" else TERMS_LIVE_ADMIN
    else:
        line = TERMS_NO_LIMIT
    if effective.outside_bodies == "allow":
        return line
    if declared.outside_bodies == "deny":
        outside = OUTSIDE_DENIED
    elif declared.outside_bodies is None:
        outside = OUTSIDE_UNSTATED
    else:
        outside = OUTSIDE_ADMIN
    return f"{line}. {outside}"


def external_senders_effective(config: MailConfig, effective: Terms) -> ExternalSenders:
    """The rule a source applies to outside senders: its `external_senders`, raised to
    `omit_bodies` from `include` unless the terms in force (`effective`) say
    `outside_bodies: allow`."""
    if config.external_senders == "include" and effective.outside_bodies != "allow":
        return "omit_bodies"
    return config.external_senders
