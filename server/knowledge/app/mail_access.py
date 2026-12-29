"""Who reads a mail source's threads, and what of a message it keeps by its sender
(docs/guides/mail-sources.md).

A mail source is read per thread: each thread's access list is its mailbox's delegates (a
shared mailbox) or members (a group or a list). The worker sends that list with every put
of a thread, from its own listing of the mailbox, and reports in its last commit only the
list's hash, its size and whether the listing was complete (`mail_guard.reported`), so the
server keeps no member list of its own: the list lives in each thread copy's
`access_json`, where the person erasure reaches it. A put is written only when its list
hashes to the mailbox's latest report, when that listing was complete (`check_access`), so
every thread written since that report carries the same list. The check applies once
every live process runs `MAIL_TERMS_MIGRATION`, and only to a turn whose claim listed
`mail_members` among its `features` (`members_declared`): a worker that does not list it
reports no member and sends each thread with the list its mapping reads, which is written
unchecked, as every thread is before every process runs the check. The worker sends a
thread only when it changed upstream or its list is due, half the source's
`permission_lag_bound_s` after the list was read, so after a member change a thread that
did neither keeps the list it was written with until then. A put checked against the
report of the pass before a member change is refused and sent again at the next pass,
since the refused put left its held copy as it was: its revision still differs, or its
list is still due.

A message from a sender outside the org's verified domains is kept as the source's
`external_senders` says, and its body only when the terms in force say
`outside_bodies: allow` (`sender_rules`): a spec states that in its contract's terms, and
until its declared contract is stored no outside body is stored. A deployment with no
cell router verifies no domain, so there every sender is outside; a router that does not
answer refuses the put (`inside_domains`).

A mail source every reader of its namespace reads needs a person's acknowledgement of
what it exposes: its mailboxes, each with its member count and the threads it holds
(`exposure`).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from server.auth import identity_index
from server.core import instances, mail_domains
from server.core.ch import sequential_reads
from server.core.errors import BackendUnavailableError
from server.core.hashing import sha256_text
from server.core.ttl_cache import MISS, TtlCache
from server.knowledge.app import conformance
from server.knowledge.domain import access_list
from server.knowledge.domain import exposure as exposure_rules
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.email_thread import SenderRules
from server.knowledge.domain.kinds.base import Exposure
from server.knowledge.domain.mail_guard import (
    MAIL_TERMS_MIGRATION,
    MailConfig,
    external_senders_effective,
    member_report,
    terms_line,
)
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import sources as store

log = logging.getLogger(__name__)

# The word a claim answers among `server_features` once every live process runs
# `MAIL_TERMS_MIGRATION`: a worker then reports each mailbox's members, sends each
# thread's list from its own listing of the mailbox, and declares `outside_bodies`.
FEATURE: Final = "mail_terms"
# The word of a claim's `features` that says the worker reports each mailbox's members at
# its last commit and sends each thread of a mirrored source with its own listing of the
# mailbox: only such a turn's threads are held to their mailbox's report.
MEMBERS_FEATURE: Final = "mail_members"
# {holder}: the turn of a mirrored mail source whose claim listed `MEMBERS_FEATURE`; the
# source's next claim drops it.
MEMBERS_TURN_KEY: Final = "mail_members_turn"
# The put statuses of a thread the member check refuses, beside `access_missing`.
MEMBERS_UNKNOWN: Final = "mailbox_members_unknown"
MISMATCH: Final = "access_mismatch"
# The put status of a thread whose list is past the deployment's entry cap, answered as
# the list is read, before the member check.
TOO_LARGE: Final = "acl_too_large"
# not a setting: how long a process keeps an org's verified domains
DOMAINS_CACHE_S: Final = 300.0
# not a setting: how long a process refuses an org's puts once the router did not answer
# for its domains, so a router that does not answer is not asked again by every put
DOMAINS_RETRY_S: Final = 30
DOMAINS_UNREAD: Final = (
    "the org's verified mail domains could not be read; send the thread again later"
)
# not a setting: the wait a put refused while the live processes cannot be read asks for
FLEET_RETRY_S: Final = 5
FLEET_UNREAD: Final = (
    "the Loom servers' versions could not be read, so the thread's list could not be "
    "checked; send the thread again later"
)
# An org's verified domains, None while its router did not answer.
_domains: TtlCache[str, frozenset[str] | None] = TtlCache(
    DOMAINS_CACHE_S, name="knowledge.mail_org_domains", maxsize=256
)


async def mail_terms_state() -> bool | None:
    """Whether every live process runs `MAIL_TERMS_MIGRATION`, read at most once per
    `instances.FLEET_CACHE_S` per process; None while the processes cannot be read, which
    the member check refuses on rather than skips (`mail_guard.ThreadGate.access_status`)."""
    return await instances.fleet_state_cached(MAIL_TERMS_MIGRATION)


async def mail_terms_open() -> bool:
    """Whether every live process runs `MAIL_TERMS_MIGRATION`, False while the processes
    cannot be read: what the claim's `mail_terms` word and `acl_too_large`, a status only
    a worker that lists `MEMBERS_FEATURE` knows, wait for."""
    return await instances.fleet_at_cached(MAIL_TERMS_MIGRATION)


def members_declared(detail: Mapping[str, Any], holder: str) -> bool:
    """Whether the turn of `holder` is one whose claim listed `MEMBERS_FEATURE`, as the
    claim recorded it in the sync state's `detail` (`MEMBERS_TURN_KEY`)."""
    held = detail.get(MEMBERS_TURN_KEY)
    return isinstance(held, Mapping) and held.get("holder") == holder


def fleet_unread() -> BackendUnavailableError:
    """503 `fleet_unread` for a thread whose list the member check would hold to its
    mailbox's report, refused while the live processes cannot be read rather than written
    unchecked; nothing is written and the worker sends it again."""
    return BackendUnavailableError(
        FLEET_UNREAD, reason="fleet_unread", retry_after_s=FLEET_RETRY_S, retryable=True
    )


def members_sha256(emails: Iterable[str]) -> str:
    """The SHA-256 of a member list's addresses in an access list's own form (stripped,
    lower-cased, distinct and sorted), joined by newlines: what a worker reports of a
    mailbox and what each thread's list is held to. The worker keeps a copy of this form,
    and a shared fixture holds both equal."""
    return sha256_text("\n".join(AccessList(emails=tuple(emails)).emails))


def _report(entries: Mapping[str, Mapping[str, Any]], mailbox: str) -> str:
    """The members hash of `mailbox`'s latest report, when that listing was complete; ''
    otherwise."""
    report = member_report(entries.get(mailbox))
    return report.sha256 if report is not None else ""


def _matches(access: AccessList, reported: str) -> bool:
    """Whether a list names addresses alone (no group, domain, owner or anyone) and they
    hash to `reported`, a mailbox's members hash."""
    more = access.groups or access.domains or access.owner or access.anyone or access.unread
    return not more and members_sha256(access.emails) == reported


def check_access(entries: Mapping[str, Mapping[str, Any]], mailbox: str, access: AccessList) -> str:
    """The put status of a thread of `mailbox` carrying `access` on a mirrored source
    whose sync state's mailbox entries are `entries`; '' when it may be written. As the
    guide orders them: a put with no list, or one past the deployment's entry cap, was
    answered `access_missing` or `acl_too_large` as its list was read
    (`worker_mail.list_past_cap`), and nothing is truncated; then `mailbox_members_unknown`
    with no report or an incomplete one, and `access_mismatch` for a list that names more
    than addresses, or whose addresses hash otherwise than the report."""
    reported = _report(entries, mailbox)
    if not reported:
        return MEMBERS_UNKNOWN
    return "" if _matches(access, reported) else MISMATCH


async def list_for(
    src: KnowledgeSource, home: str, entries: Mapping[str, Mapping[str, Any]], mailbox: str
) -> AccessList | None:
    """The list a thread of `mailbox` uploaded to `src` is stored with: that of the newest
    live thread of the mailbox the source holds at `home` (one read), when its addresses
    hash to the mailbox's latest report and that listing was complete. None with no report,
    an incomplete one, no thread of the mailbox stored, or a newest thread whose list
    hashes otherwise: a member change the worker has not sent again yet."""
    reported = _report(entries, mailbox)
    if not reported:
        return None
    raw = await store.mailbox_access(src.org, home, src.source_id, mailbox)
    if raw is None:
        return None
    access = access_list.from_json(raw)
    return access if _matches(access, reported) else None


async def exposure(src: KnowledgeSource, mailboxes: Sequence[str], *, adding: bool) -> Exposure:
    """What the mail source `src` naming `mailboxes` exposes read collection-wide, as its
    acknowledgement shows and hashes it (`exposure.mailbox_exposure`): each mailbox, with
    the member count of its worker's latest report when that listing was complete, from
    the source's sync state, and the threads a stored source every reader of its
    namespace reads holds from it (not counted while `adding`). A sequential read of
    each; one that fails raises."""
    # Both import this module.
    from server.knowledge.app.mail_guard import stored_entries
    from server.knowledge.app.sources import sync_detail

    detail = await sync_detail(src)
    threads = None
    if not adding and src.access == NAMESPACE_ACCESS:
        with sequential_reads():
            threads = await store.count_mailbox_threads(src.org, src.namespace, src.source_id)
    return exposure_rules.mailbox_exposure(mailboxes, stored_entries(detail), threads)


def terms_answer(
    config: MailConfig, declared: Terms | None, admin: Terms | None, *, mirrored: bool
) -> dict[str, Any]:
    """What a mail source's answers carry of its terms, so no client computes them: the
    Terms line (`mail_guard.terms_line`, `mirrored` for a source a window keeps from being
    mined, `mining.window_refuses`) and the rule its outside senders are kept under, under
    its declared terms and the admin's."""
    return {
        "mail_terms_line": terms_line(declared, admin, mirrored=mirrored),
        "external_senders_effective": external_senders_effective(
            config, conformance.terms_in_force(declared, admin)
        ),
    }


async def inside_domains(org: str) -> frozenset[str]:
    """The mail domains `org` verified, each in its normal form (`mail_domains.normalized`,
    as a sender's domain is read), kept `DOMAINS_CACHE_S` per process from before the read;
    an empty set on a deployment with no cell router, which verifies no domain. When the
    router does not answer, 503 `mail_domains_unread`, and so for `DOMAINS_RETRY_S` with
    no new read, which its `retry_after_s` asks the worker to wait: a thread composed as
    if every sender were outside would leave out what the source keeps of its inside
    senders, so nothing is written and the worker sends the thread again."""
    if not identity_index.on():
        return frozenset()
    found = _domains.get(org, MISS)
    if found is MISS:
        started = time.monotonic()
        try:
            rows = await identity_index.domains(org)
        except Exception as e:  # re-raised: an unread domain list refuses the put
            log.info("mail sender rules: verified domains unread: %s", type(e).__name__)
            _domains.put(org, None, ttl_s=DOMAINS_RETRY_S)
            raise _domains_unread() from e
        found = frozenset(mail_domains.normalized(r.get("domain")) for r in rows) - {""}
        _domains.put(org, found, started=started)
    if found is None:
        raise _domains_unread()
    return found


def _domains_unread() -> BackendUnavailableError:
    return BackendUnavailableError(
        DOMAINS_UNREAD, reason="mail_domains_unread", retry_after_s=DOMAINS_RETRY_S, retryable=True
    )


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
    "DOMAINS_UNREAD",
    "FEATURE",
    "FLEET_UNREAD",
    "MEMBERS_FEATURE",
    "MEMBERS_TURN_KEY",
    "MEMBERS_UNKNOWN",
    "MISMATCH",
    "TOO_LARGE",
    "check_access",
    "exposure",
    "fleet_unread",
    "inside_domains",
    "list_for",
    "mail_terms_open",
    "mail_terms_state",
    "members_declared",
    "members_sha256",
    "sender_rules",
    "terms_answer",
]
