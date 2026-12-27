"""Who reads a mail source's threads, and what of a message it keeps by its sender
(docs/guides/mail-sources.md).

A mail source is read per thread: each thread's access list is its mailbox's delegates (a
shared mailbox) or members (a group or a list). The worker sends that list with every put
of a thread, from its own listing of the mailbox, and reports in its last commit only the
list's hash, its size and whether the listing was complete (`mail_guard.reported`), so the
server keeps no member list of its own: the list lives in each thread copy's
`access_json`, where the person erasure reaches it. A put is written only when its list
hashes to the mailbox's latest complete report (`check_access`), so every thread of a
mailbox carries the same list; a put checked against the report of the pass before a
member change is refused and sent again at the next pass, since a mirrored source's turns
list every document.

A message from a sender outside the org's verified domains is kept as the source's
`external_senders` says, and its body only when the terms in force say
`outside_bodies: allow` (`sender_rules`): a spec states that in its contract's terms, and
until its declared contract is stored no outside body is stored. A deployment with no
cell router verifies no domain, so there every sender is outside.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any, Final

from server.auth import identity_index
from server.core import instances
from server.core.hashing import sha256_text
from server.core.ttl_cache import MISS, TtlCache
from server.knowledge.app import conformance
from server.knowledge.domain import access_list
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.email_thread import SenderRules
from server.knowledge.domain.mail_guard import (
    MAIL_TERMS_MIGRATION,
    MailConfig,
    external_senders_effective,
    terms_line,
)
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import sources as store

log = logging.getLogger(__name__)

# The word a claim answers among `server_features` once every live process runs
# `MAIL_TERMS_MIGRATION`: a worker then reports each mailbox's members, sends each
# thread's list from its own listing of the mailbox, and declares `outside_bodies`.
FEATURE: Final = "mail_terms"
# The put statuses of a thread the member check refuses, beside `access_missing`.
MEMBERS_UNKNOWN: Final = "mailbox_members_unknown"
MISMATCH: Final = "access_mismatch"
# The put status of a thread whose list is past the deployment's entry cap, answered as
# the list is read, before the member check.
TOO_LARGE: Final = "acl_too_large"
# not a setting: how long a process keeps an org's verified domains
DOMAINS_CACHE_S: Final = 300.0
# not a setting: how long a process keeps none after a failed read of them, so a router
# that does not answer is not asked again by every put
DOMAINS_RETRY_S: Final = 30.0
_domains: TtlCache[str, frozenset[str]] = TtlCache(
    DOMAINS_CACHE_S, name="knowledge.mail_org_domains", maxsize=256
)


async def mail_terms_open() -> bool:
    """Whether every live process runs `MAIL_TERMS_MIGRATION`, read at most once per
    `instances.FLEET_CACHE_S` per process; False on a read error."""
    return await instances.fleet_at_cached(MAIL_TERMS_MIGRATION)


def members_sha256(emails: Iterable[str]) -> str:
    """The SHA-256 of a member list's addresses in an access list's own form (stripped,
    lower-cased, distinct and sorted), joined by newlines: what a worker reports of a
    mailbox and what each thread's list is held to. The worker keeps a copy of this form,
    and a shared fixture holds both equal."""
    return sha256_text("\n".join(AccessList(emails=tuple(emails)).emails))


def _report(entries: Mapping[str, Mapping[str, Any]], mailbox: str) -> str:
    """The members hash of `mailbox`'s latest complete report; '' for none."""
    entry = entries.get(mailbox) or {}
    sha = entry.get("members_sha256")
    return sha if entry.get("complete") is True and isinstance(sha, str) else ""


def _names_more(access: AccessList) -> bool:
    """Whether a list names anything but addresses: a group, a domain, an owner, anyone."""
    return bool(access.groups or access.domains or access.owner or access.anyone or access.unread)


def check_access(
    src: KnowledgeSource,
    entries: Mapping[str, Mapping[str, Any]],
    mailbox: str,
    access: AccessList | None,
) -> str:
    """The put status of a thread of `mailbox` carrying `access` on `src`, whose sync
    state's mailbox entries are `entries`; '' when it may be written. A source every
    reader of its namespace reads sends no list and is never refused here. Else, in
    order: `mailbox_members_unknown` with no report or an incomplete one; `access_missing`
    with no list; `access_mismatch` for a list that names more than addresses, or whose
    addresses hash otherwise than the report. A list past the deployment's entry cap was
    answered `acl_too_large` as it was read (`worker_mail.over_cap`), and nothing is
    truncated."""
    if src.access != MIRRORED_ACCESS:
        return ""
    reported = _report(entries, mailbox)
    if not reported:
        return MEMBERS_UNKNOWN
    if access is None:
        return "access_missing"
    if _names_more(access) or members_sha256(access.emails) != reported:
        return MISMATCH
    return ""


async def list_for(
    src: KnowledgeSource, home: str, entries: Mapping[str, Mapping[str, Any]], mailbox: str
) -> AccessList | None:
    """The list a thread of `mailbox` uploaded to `src` is stored with: that of the newest
    live thread of the mailbox the source holds at `home` (one read), when its addresses
    hash to the mailbox's latest complete report. None with no such report, no thread of
    the mailbox stored, or a newest thread whose list hashes otherwise: a member change
    the worker has not sent again yet."""
    reported = _report(entries, mailbox)
    if not reported:
        return None
    raw = await store.mailbox_access(src.org, home, src.source_id, mailbox)
    if raw is None:
        return None
    access = access_list.from_json(raw)
    if _names_more(access) or members_sha256(access.emails) != reported:
        return None
    return access


def terms_answer(config: MailConfig, declared: Terms | None, admin: Terms | None) -> dict[str, Any]:
    """What a mail source's answers carry of its terms, so no client computes them: the
    Terms line (`mail_guard.terms_line`) and the rule its outside senders are kept under,
    under its declared terms and the admin's."""
    return {
        "mail_terms_line": terms_line(declared, admin),
        "external_senders_effective": external_senders_effective(
            config, conformance.terms_in_force(declared, admin)
        ),
    }


async def inside_domains(org: str) -> frozenset[str]:
    """The mail domains `org` verified, kept `DOMAINS_CACHE_S` per process. None on a
    deployment with no cell router, which verifies no domain, and for `DOMAINS_RETRY_S`
    after its router did not answer: then every sender is outside, so an unread list
    stores no more than the terms allow."""
    if not identity_index.on():
        return frozenset()
    found = _domains.get(org, MISS)
    if found is not MISS:
        return found
    try:
        rows = await identity_index.domains(org)
    except Exception as e:  # noqa: BLE001 — an unread domain list reads every sender as outside
        log.info("mail sender rules: verified domains unread: %s", type(e).__name__)
        _domains.put(org, frozenset(), ttl_s=DOMAINS_RETRY_S)
        return frozenset()
    found = frozenset(str(r.get("domain") or "").strip().lower() for r in rows) - {""}
    _domains.put(org, found)
    return found


async def sender_rules(org: str, config: MailConfig, terms: Terms) -> SenderRules:
    """What a source of `org` with the mail fields `config` keeps of each message under
    the terms in force `terms`: `external_senders` raised to `omit_bodies` unless the
    terms say `outside_bodies: allow`, its exclusions, automated mail and attachment
    names."""
    return SenderRules(
        inside=await inside_domains(org),
        external=external_senders_effective(config, terms),
        exclusions=frozenset(config.sender_exclusions),
        automated=config.automated_senders,
        attachment_names=config.attachment_names == "on",
    )


__all__ = [
    "FEATURE",
    "MEMBERS_UNKNOWN",
    "MISMATCH",
    "TOO_LARGE",
    "check_access",
    "inside_domains",
    "list_for",
    "mail_terms_open",
    "members_sha256",
    "sender_rules",
    "terms_answer",
]
