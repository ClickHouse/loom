"""The grant subjects of collections besides Loom's own accounts
(server/auth/gateway.py): an end user `user:<id>`, a group `group:<id>`, an
agent `agent:<id>`, and `everyone`, which every request acting in the org
holds. An id is lowercase: each principal has exactly one spelling.

A platform admin acting in another org is `platform:<subject>` there, as a grant subject,
as an actor and as the person it stands for (`subject_in`, `actor_in`, `in_org`)."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from server.core.naming import SENTINEL

USER, GROUP, AGENT = "user:", "group:", "agent:"
PRINCIPAL_PREFIXES = (USER, GROUP, AGENT)
EVERYONE = "everyone"
# The grant subjects that name every person of the org: `everyone` and its wildcard.
ORG_WIDE = frozenset({EVERYONE, "*"})
# The public principal: every caller holds it, as every caller holds `everyone`, but its
# grant opens only the shared collection it names, at most to read (server/auth/sharing.py).
# No grant is written under it but such a public grant, no Loom token or trusted caller's
# assertion carries it as its subject, and no sign-up takes it as a login handle.
PUBLIC = "public"
SERVICE_ACCOUNT = "sa:"
# The kinds of credential a Loom token names in its `ck` claim: what holds it, which decides
# the label rules its writes follow (server/memory/domain/labels.py). A bot's credentials
# follow the bot rules, a person's the person rules.
BOT_CREDENTIALS = ("registered_bot", "agent", "service_account", "minted", "workload")
PERSON_CREDENTIALS = ("person", "personal_agent", "public_client")
CREDENTIAL_KINDS = frozenset((*BOT_CREDENTIALS, *PERSON_CREDENTIALS))
# How a receipt or a ledger row names an upstream user a trusted caller reported as no Loom
# user (`X-Loom-Unmapped-Person`): never a Loom user id, so no token subject spells it.
UNMAPPED = "unmapped:"
# A platform admin in an org other than its token's: the subject of the org's platform
# grants to it, and the actor of what it does there (`subject_in`). No token, account or
# sign-up takes it, so no member of the org shares the spelling.
PLATFORM = "platform:"
# What no Loom token's subject starts with (`is_reserved_subject`).
RESERVED_PREFIXES = (*PRINCIPAL_PREFIXES, UNMAPPED, PLATFORM)
# Subjects with one spelling: service accounts, these principals and an operator's.
ONE_SPELLING = (SERVICE_ACCOUNT, *PRINCIPAL_PREFIXES, PLATFORM)
# The kinds of an actor string (`actor_for`): a person's, a program's.
HUMAN_PREFIX = "human:"
PROCESS_PREFIX = "process:"
# The form of a principal id, for the readers that match it in a statement too.
ID_PATTERN = r"[a-z0-9][a-z0-9._@-]{0,127}"
_ID = re.compile(ID_PATTERN)


# An identity label a bot declares (`reads_as`), which a namespace administrator maps, on
# a mirrored source, to principals the source's lists name; at most READS_AS_MAX_LABELS
# on a bot and in a source's mapping.
READS_AS_LABEL = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
READS_AS_LABEL_RULE = "lower-case letters, digits, '.', '_' or '-', at most 64 characters"
READS_AS_MAX_LABELS = 16  # not a setting: the bot and mapping wire contract


def is_principal_id(ident: str) -> bool:
    """Whether `ident` is a well-formed principal id (lowercase, as `_ID`)."""
    return _ID.fullmatch(ident) is not None


def principal_id(value: str, prefix: str) -> str:
    """The id of `value` when it is `prefix<id>` with a well-formed id, else ''."""
    if not value.startswith(prefix):
        return ""
    ident = value[len(prefix) :]
    return ident if is_principal_id(ident) else ""


# Why a Loom token refuses a subject `is_reserved_subject` holds.
RESERVED_SUBJECT = (
    "a token subject may not be a grant principal (user:, group:, agent:, everyone), "
    "the reserved subject public, an unmapped person (unmapped:) or an operator "
    "(platform:), nor end in one after a '/'"
)
# Why a Loom token refuses a subject that is empty or blank, or that starts or ends with
# whitespace: the subject is who a row's `actor` and a subject revocation name, and a
# name holds a character and has no whitespace around it.
BLANK_SUBJECT = "a token subject may not be empty or blank, nor start or end with whitespace"
# Why a Loom token refuses a subject that holds a NUL: revocation keys an operator's
# cutoffs by a NUL a subject never has.
NUL_SUBJECT = "a token subject may not contain a NUL character"
# Why a Loom token refuses the subject `-`: a row and the run ledger hold it where no
# caller is known, so a caller under it would be read as none.
SENTINEL_SUBJECT = f"a token subject may not be {SENTINEL!r}, which stands for no caller"


def bot_of(subject: str) -> str:
    """The registered name of the bot whose subject `subject` is, or one of whose agents
    (`x` for `sa:x` and `sa:x:<agent>`), the inverse of `machines.subject`; '' for a
    subject that is no bot's."""
    if not subject.startswith(SERVICE_ACCOUNT):
        return ""
    return subject.removeprefix(SERVICE_ACCOUNT).partition(":")[0]


def has_aliases(subject: str) -> bool:
    """Whether `subject` may be a person's spelling the directory ties to others:
    not empty, `*`, a one-spelling principal (`ONE_SPELLING`) or `everyone`."""
    return subject not in ("", "*", EVERYONE) and not subject.startswith(ONE_SPELLING)


def is_reserved_subject(subject: str) -> bool:
    """True for anything spelled like a grant principal, `public`, an unmapped person or
    an operator, in any case, or ending in one after a `/` (an end user's revocation key,
    `<org>/user:<id>`): only an end-user issuer's token may produce a grant principal's
    (not a Loom token, not a trusted caller), and `everyone`, `public`, `unmapped:` and
    `platform:` none at all, so the erasure statements read an `unmapped:` value as no
    Loom user id."""
    lowered = subject.lower().rpartition("/")[2]
    return lowered.startswith(RESERVED_PREFIXES) or lowered in (EVERYONE, PUBLIC)


def is_public(subject: str) -> bool:
    """Whether `subject` spells the reserved subject `public`, the public principal, in
    any case or padding: the one test of every writer that refuses or leaves out a grant
    under it, and of every reader that tells the public principal's rows from a
    person's."""
    return subject.strip().lower() == PUBLIC


def subject_refusal(subject: str) -> str | None:
    """Why no Loom token carries `subject` and no trusted caller acts for it, or None:
    the one rule of the mint, of verification and of `X-Loom-On-Behalf-Of`. Every other
    string is a subject as given: any case, whitespace inside the name, any length."""
    if not subject or subject != subject.strip():
        return BLANK_SUBJECT
    if "\x00" in subject:
        return NUL_SUBJECT
    if is_reserved_subject(subject):  # only an end-user issuer's tokens carry these
        return RESERVED_SUBJECT
    if subject == SENTINEL:
        return SENTINEL_SUBJECT
    return None


# Why an account's address is never a string `has_aliases` holds no person spells: the
# directory would tie the account's owner to a subject that has one spelling.
ONE_SPELLING_ADDRESS = (
    "an account's address may not be a subject with one spelling (a service account's, sa:)"
)


def account_address_refusal(address: str) -> str | None:
    """Why `address` is no address of an account, or None. An account's address is a
    spelling of its owner, so never a string no token subject may spell
    (`subject_refusal`), nor one that is no person's spelling in any case
    (`has_aliases`: a service account's subject, `sa:`). The rule of the link, of an
    identity provider's address and of the readers that tie a stored address. An address
    `public` an account took before stays its owner's for erasure, revocation and the
    readers of the directory's tie, while a grant row under `public` is the public
    principal's (`server/auth/sharing.py`, `grant_cache._read`)."""
    refusal = subject_refusal(address)
    if refusal == RESERVED_SUBJECT and address.lower().rpartition("/")[2] == PUBLIC:
        refusal = None
    if refusal:
        return refusal
    return None if has_aliases(address.lower()) else ONE_SPELLING_ADDRESS


def is_principal(subject: str) -> bool:
    """True for `everyone`, and a `user:`, `group:` or `agent:` subject with a
    well-formed id."""
    return subject == EVERYONE or any(principal_id(subject, p) for p in PRINCIPAL_PREFIXES)


# A collection's name starts with this (server/auth/sharing.py).
COLLECTION_PREFIX = "col-"
# A user's personal collection: named from the org and the user, so its name
# says whose it is.
PERSONAL_PREFIX = "col-me-"


def personal_name(org: str, subject: str) -> str:
    """The personal collection of the end user `subject` in `org`."""
    return PERSONAL_PREFIX + hashlib.sha256(f"{org}\0{subject}".encode()).hexdigest()[:24]


def end_user_revocation_subject(org: str, subject: str) -> str:
    """The subject an end user's tokens are revoked by: `<org>/user:<id>`. A
    user id holds no `/`, so the last `/` ends the org: no other org's user
    spells the same key."""
    return f"{org}/{subject}"


def org_of_end_user_revocation(subject: str) -> str:
    """The org of `subject` when it is `end_user_revocation_subject(org,
    user:<id>)` exactly as a token's check builds it (a lowercase id), else ''."""
    org, _, user = subject.rpartition("/")
    return org if org and principal_id(user, USER) else ""


def revocation_refusal(subject: str) -> str | None:
    """Why revoking `subject` would end no token, or None."""
    if not subject.strip():
        return "a subject is required"
    if "\x00" in subject:  # the prefixed keys are an operator cutoff's and SCIM's
        return "a subject may not contain a NUL character"
    stripped = subject.strip()  # as `subject_revocation.record` keys it
    # `public` is reserved for writes alone: the tokens of an account an older build gave
    # that handle stay revocable by it, as `account_address_refusal` keeps its address.
    if (
        is_reserved_subject(stripped)
        and not org_of_end_user_revocation(stripped)
        and not is_public(stripped)
    ):
        # No token's sub is a bare principal, and an end user's key is built from
        # a lowercase id under a named org: any other spelling cuts off no one.
        return (
            "no token is revoked by that subject; revoke an end user as "
            "<org>/user:<id>, the id as its issuer signs it (lowercase)"
        )
    return None


def is_platform(subject: str) -> bool:
    """Whether `subject` is an operator's spelling in an org (`platform:<subject>`), in any
    case: a grant under it is a platform grant."""
    return subject.lower().startswith(PLATFORM)


def actor_for(subject: str, *, is_service_account: bool) -> str:
    """Actor string for a verifying caller: kind from the token, never the body."""
    return f"{PROCESS_PREFIX if is_service_account else HUMAN_PREFIX}{subject}"


def process_caller(auth: Any) -> bool:
    """Whether a program, not a person, makes `auth`'s calls: a service account's token,
    and a delegation token, which its bot (`act`) carries for the person in `subject`.
    Such a caller writes and decides as a process (`actor_in`), so no check that tells a
    person from an agent takes a bot for the person it reads as."""
    return bool(auth.is_service_account or auth.act)


def subject_in(auth: Any, org: str) -> str:
    """Who `auth` is in `org`, for its grants, aliases and standing there and for the rows
    that name it: `platform:<subject>` for a token that wields platform_admin in an org
    other than its own (it acts for no subject: `wields_platform_admin` holds only on a
    token its principal uses itself), the token's subject everywhere else. Subject names
    are unique only within an org, so the operator never reads as a member of the org who
    shares its name."""
    if auth.wields_platform_admin and org != auth.org:
        return PLATFORM + str(auth.subject)
    return str(auth.subject)


def in_org(auth: Any, org: str, name: str) -> str:
    """`name`, the person `auth` stands for, as `auth` is in `org`: `platform:<subject>`
    where `subject_in` gives it, so an operator in another org is never the member who
    shares its handle; `name` everywhere else, '' (no person) included."""
    if name and is_platform(acting := subject_in(auth, org)):
        return acting
    return name


def actor_in(auth: Any, org: str) -> str:
    """The actor `auth` writes as in `org`: `platform:<subject>` where `subject_in` gives
    it, else `human:` or `process:` before the subject (`actor_for`)."""
    subject = subject_in(auth, org)
    if is_platform(subject):
        return subject
    return actor_for(subject, is_service_account=process_caller(auth))
