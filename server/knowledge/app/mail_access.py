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
until its declared contract is stored no outside body is stored.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any, Final

from server.auth import identity_index
from server.core import instances
from server.core.ch import decision_reads
from server.core.errors import BadConfigError
from server.core.hashing import sha256_text
from server.core.ttl_cache import MISS, TtlCache
from server.knowledge.app import conformance
from server.knowledge.domain import access_list
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.contract_choice import card_contract
from server.knowledge.domain.email_thread import SenderRules
from server.knowledge.domain.mail_guard import (
    MAIL_TERMS_MIGRATION,
    MailConfig,
    external_senders_effective,
    terms_line,
)
from server.knowledge.domain.source_contract import Terms, tighter_terms
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import sources as store
from server.settings import settings

log = logging.getLogger(__name__)

# The word a claim answers among `server_features` once every live process runs
# `MAIL_TERMS_MIGRATION`: a worker then reports each mailbox's members, sends each
# thread's list from its own listing of the mailbox, and declares `outside_bodies`.
FEATURE: Final = "mail_terms"
# The put statuses of a thread the member check refuses, beside `access_missing`.
MEMBERS_UNKNOWN: Final = "mailbox_members_unknown"
MISMATCH: Final = "access_mismatch"
TOO_LARGE: Final = "acl_too_large"
# not a setting: how long a process keeps an org's verified domains
DOMAINS_CACHE_S: Final = 300.0
_domains: TtlCache[str, frozenset[str]] = TtlCache(
    DOMAINS_CACHE_S, name="knowledge.mail_org_domains", maxsize=256
)


async def mail_terms_open() -> bool:
    """Whether every live process runs `MAIL_TERMS_MIGRATION`, read at most once per
    `instances.FLEET_CACHE_S` per process; False on a read error."""
    return await instances.fleet_at_cached(MAIL_TERMS_MIGRATION)


def default_access() -> str:
    """The access a new mail source takes when its assignment sends none: `mirrored`, each
    thread read by its mailbox's delegates or members. A mail source never defaults to
    every reader of its namespace: one sent `access: namespace` is confirmed as a widening,
    and a deployment that stores no mirrored source refuses one sent without it
    (BAD_CONFIG `mirrored_disabled`)."""
    if not settings.knowledge_mirrored_sources_enabled:
        raise BadConfigError(
            "a mail source is read per thread by its mailbox's delegates or members, and "
            "this deployment stores no mirrored source: send access=namespace, confirmed "
            "with its preview's preview_sha256, for every reader of the namespace to read "
            "its threads",
            reason="mirrored_disabled",
        )
    return MIRRORED_ACCESS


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
    addresses hash otherwise than the report; `acl_too_large` past the deployment's entry
    cap. Nothing is truncated."""
    if src.access != MIRRORED_ACCESS:
        return ""
    reported = _report(entries, mailbox)
    if not reported:
        return MEMBERS_UNKNOWN
    if access is None:
        return "access_missing"
    if _names_more(access) or members_sha256(access.emails) != reported:
        return MISMATCH
    if access_list.entry_count(access) > int(settings.knowledge_source_acl_max_entries):
        return TOO_LARGE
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


def declared_terms(src: KnowledgeSource, detail: Mapping[str, Any]) -> Terms | None:
    """The terms of the contract a done commit stored for the source's assigned digest
    (`conformance.declared_of`): those of a spec that declares none allow copies; None
    before the worker's first done commit and under another digest."""
    declared = conformance.declared_of(detail, conformance.spec_digest(src))
    if declared is None:
        return None
    return declared.terms.terms() if declared.terms is not None else Terms("allowed")


async def admin_terms(src: KnowledgeSource) -> Terms | None:
    """The terms the source's card holds (`terms_override`); None for none. A decision
    read: the terms decide what of a thread is stored."""
    card = (src.namespace, src.name, src.source_id)
    with decision_reads():
        row = (await catalog_store.read_cards(src.org, [card])).get(card)
    return card_contract(row).terms


def effective_terms(declared: Terms | None, admin: Terms | None) -> Terms:
    """The terms in force: the declared ones, or before they are stored the default that
    allows copies and states no `outside_bodies`, tightened by the admin's."""
    return tighter_terms(declared if declared is not None else Terms("allowed"), admin)


def terms_answer(config: MailConfig, declared: Terms | None, admin: Terms | None) -> dict[str, Any]:
    """What a mail source's answers carry of its terms, so no client computes them: the
    Terms line (`mail_guard.terms_line`) and the rule its outside senders are kept under,
    under its declared terms and the admin's."""
    return {
        "mail_terms_line": terms_line(declared, admin),
        "external_senders_effective": external_senders_effective(
            config, effective_terms(declared, admin)
        ),
    }


async def inside_domains(org: str) -> frozenset[str]:
    """The mail domains `org` verified, kept `DOMAINS_CACHE_S` per process. None can be
    read where the deployment keeps no domain claims, or while its router does not answer:
    then every sender is outside, so an unread list stores no more than the terms allow."""
    if not identity_index.on():
        return frozenset()  # a deployment with no router holds no verified domain
    found = _domains.get(org, MISS)
    if found is not MISS:
        return found
    try:
        rows = await identity_index.domains(org)
    except Exception as e:  # noqa: BLE001 — an unread domain list reads every sender as outside
        log.info("mail sender rules: verified domains unread: %s", type(e).__name__)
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
    "admin_terms",
    "check_access",
    "declared_terms",
    "default_access",
    "effective_terms",
    "inside_domains",
    "list_for",
    "mail_terms_open",
    "members_sha256",
    "sender_rules",
    "terms_answer",
]
