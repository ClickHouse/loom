"""The reads, writes and answers of a mail source's personal-mailbox guard
(`server.knowledge.domain.mail_guard`): the person stores' facts about the mailboxes, the
verdicts `knowledge.source.worker_assign`, its preview, `knowledge.source.update` and every
claim decide, the evidence a turn's last commit reports, and the journal records of a person
admin's attestations and acknowledgement (docs/guides/mail-sources.md).

The facts are read fresh at every decision, from every store that holds or held a person's
address: the provisioning store's users in any state, the account registry's login handles
and verified emails with those a released account keeps, the org identity source's people
in any state (the read `org_identity.known_address` makes), which hold the spellings a
user erasure writes `erased`, the alias rows in any state, the address history, which
keeps the address of each alias row a user erasure deletes, and the erasure keep-out
entries. A store that cannot be read refuses a call that sends mail fields with a
retryable 503, and at a claim refuses every mailbox `person_stores_unread`, which the
claim names withheld: nothing is admitted on a partial read.

The sync state keeps, per mailbox, the evidence the worker last reported, the verdict of
the last commit and whether that commit read every person store (`mail_mailboxes`), never
a person's address: a card or a list decides again from it with the card's attestations,
so an attestation shows at once, and a person found since shows at the next pass."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.auth import alias_rows, machines, scim
from server.core import ch, governance_journal, instances
from server.core.datetimes import utc_now
from server.core.errors import OverloadedError, ValidationError
from server.core.governance_fields import Effect
from server.erasure.app import speaker_entries
from server.knowledge.api.models_contract import TermsInput
from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerMailbox,
    KnowledgeSourceWorkerMailboxEvidence,
    KnowledgeSourceWorkerMailboxMembers,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceMailbox,
    KnowledgeSourceMailboxEvidence,
)
from server.knowledge.app import mail_access
from server.knowledge.domain import mail_guard as rules
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.email_thread import SenderRules
from server.knowledge.domain.mail_guard import (
    UNREADABLE,
    Facts,
    MailboxEvidence,
    MailConfig,
    Verdict,
)
from server.knowledge.domain.org_identity import address_hash
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store import person_addresses
from server.memory.app.provenance import writer_actor
from server.observability.metrics import record_mail_mailbox_refused
from server.settings import settings

log = logging.getLogger(__name__)

# The word a claim answers among `server_features` once every live process reads mail
# sources: a turn names its `mailboxes`, and a commit's `mailbox_evidence` is stored.
FEATURE: Final = "mail_sources"
STATE_KEY: Final = "mail_mailboxes"  # the sync state's per-mailbox entries
JOURNAL_KIND: Final = "mailbox_attestations"
REFUSED_PREFIX: Final = "mailbox_refused:"
FACTS_RETRY_S: Final = 5  # not a setting: a hint, after a person store could not be read
ROLLOUT_RETRY_S: Final = 30  # not a setting: a hint while a later build's mail fields are unread
# The mail fields of `knowledge.source.update`'s card, and with `shape` those of
# `knowledge.source.worker_assign` and its preview. The sender fields are taken once every
# live process runs `MAIL_TERMS_MIGRATION`.
MAIL_CARD_FIELDS: Final = (
    "mailboxes",
    "mailbox_attestations",
    "mailbox_credential_ack",
    *rules.SENDER_FIELDS,
)
FIELDS: Final = ("shape", *MAIL_CARD_FIELDS)
# The message of a mail change narrowed to an audience that is refused for mailboxes its
# call did not send: it names no mailbox and no rule.
UNSENT_REFUSED: Final = (
    "The mail source's mailboxes are not all admitted, and this call names none of the "
    "refused ones. Nothing was written."
)


async def require_fleet(sent: Mapping[str, Any] | None = None) -> None:
    """503 `rollout_incomplete` until every live process reads mail sources, and while
    `sent`, the mail fields of a call, holds a sender field, until every live process
    reads those too. Every caller asks before it writes anything, so the refusal is
    resendable on an op that is not idempotent too (`retryable`)."""
    await _require_at(rules.MAIL_SOURCES_MIGRATION)
    if sent and any(f in sent for f in rules.SENDER_FIELDS):
        await _require_at(rules.MAIL_TERMS_MIGRATION)


async def require_terms_fleet(terms: TermsInput | None) -> None:
    """503 `rollout_incomplete` for terms that state `outside_bodies` until every live
    process reads it: an older build would drop the field and store bodies its terms
    leave out."""
    if terms is not None and terms.outside_bodies is not None:
        await _require_at(rules.MAIL_TERMS_MIGRATION)


async def _require_at(migration: int) -> None:
    """503 `rollout_incomplete`, `retryable`, until every live process runs `migration`."""
    if not await machines.fleet_at(ch.get_client(), migration):
        raise machines.rollout_refusal(stored_nothing=True)


# -- facts ------------------------------------------------------------------------------------


async def facts_for(org: str, addresses: Collection[str]) -> Facts:
    """What the person stores of `org` hold of every form of `addresses`: each store read
    once over the whole form set, side by side. A store that cannot be read answers
    `UNREADABLE`, which refuses every mailbox. The reads are private work inside a request
    (`ch.uncounted_in_request`): every store holds other people's addresses, and under
    ClickHouse-only the accounts and the aliases at an address are read from every one
    of the org (`alias_rows`), the provisioning store's users from every part that may
    hold one, so the request that decides counts none of them."""
    from server.knowledge.app import org_identity  # it imports sources, which imports this module

    forms = sorted(rules.forms_of(addresses))
    if not forms:
        return Facts()
    by_hash = {address_hash(org, f): f for f in forms}
    cell = {address_hash(scim.CELL, f): f for f in forms}
    try:
        with ch.uncounted_in_request():
            async with asyncio.TaskGroup() as group:
                provisioned = group.create_task(scim.addresses_held(org, forms))
                accounts = group.create_task(alias_rows.held_by_accounts(org, forms))
                released = group.create_task(alias_rows.released_by_accounts(org, forms))
                aliases = group.create_task(alias_rows.addresses_named(org, forms))
                directory = group.create_task(org_identity.known_address(org, sorted(by_hash)))
                history = group.create_task(
                    person_addresses.held(
                        [*((org, h) for h in by_hash), *((scim.CELL, h) for h in cell)]
                    )
                )
                kept_out = group.create_task(speaker_entries.emails_held(org, sorted(by_hash)))
    except ExceptionGroup as e:  # every failed read, whatever it raised: none admits a mailbox
        failed = sorted({type(x).__name__ for x in e.exceptions})
        log.warning("mail guard facts unavailable: %s", ", ".join(failed))
        return UNREADABLE
    found = {*provisioned.result(), *accounts.result(), *released.result(), *aliases.result()}
    found |= {by_hash[h] for h in directory.result() | kept_out.result() if h in by_hash}
    recorded = history.result()
    found |= {by_hash[h] for o, h in recorded if o == org and h in by_hash}
    found |= {cell[h] for o, h in recorded if o == scim.CELL and h in cell}
    return Facts(frozenset(found & set(forms)))


async def require_facts(org: str, addresses: Collection[str]) -> Facts:
    """`facts_for` for a call that sends mail fields (the assignment, its preview, the
    update): 503 OVERLOADED `person_stores_unread` when a store cannot be read, so the call
    decides and writes nothing and can be retried. Every caller asks before it writes
    anything, so the refusal is resendable on an op that is not idempotent too
    (`retryable`). A claim refuses every mailbox `person_stores_unread` instead."""
    facts = await facts_for(org, addresses)
    if not facts.readable:
        raise OverloadedError(
            "could not read every store of people's addresses to check the mailboxes; "
            f"nothing was written. Retry in {FACTS_RETRY_S} s.",
            retry_after_s=FACTS_RETRY_S,
            reason="person_stores_unread",
            retryable=True,
        )
    return facts


async def keep_alias_addresses(org: str, addresses: Collection[str]) -> int:
    """Record `addresses`, those of the alias rows a user erasure is about to delete, in the
    address history: a mailbox at any of them stays refused once the rows are gone. How
    many rows."""
    return await person_addresses.record(org, addresses, person_addresses.ALIAS)


# -- the stored evidence ------------------------------------------------------------------------


def stored_entries(detail: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The sync state's entry of each mailbox, by address; {} before the first report."""
    entries = detail.get(STATE_KEY)
    return {str(a): dict(e) for a, e in entries.items()} if isinstance(entries, dict) else {}


def _evidence(entry: Mapping[str, Any] | None) -> MailboxEvidence | None:
    raw = (entry or {}).get("evidence")
    return MailboxEvidence.of(raw) if isinstance(raw, dict) else None


def _unmapped(entry: Mapping[str, Any] | None) -> bool:
    return entry is not None and entry.get("mapped") is False


def _verdict(
    config: MailConfig, entry: Mapping[str, Any] | None, facts: Facts, address: str
) -> Verdict:
    """The verdict of the mailbox `address` that `config` names, on its stored evidence
    (`entry`, the sync state's) and `facts`: one decision for a claim and a put."""
    return rules.decide(
        address,
        _evidence(entry),
        config.attestations.get(address),
        facts,
        wide_ack=config.credential_ack,
        unmapped=_unmapped(entry),
    )


def decide_all(
    config: MailConfig, entries: Mapping[str, Mapping[str, Any]], facts: Facts
) -> dict[str, Verdict]:
    """The verdict of every mailbox `config` names, on its stored evidence and `facts`."""
    return {
        address: _verdict(config, entries.get(address), facts, address)
        for address in config.mailboxes
    }


def last_facts(entries: Mapping[str, Mapping[str, Any]]) -> Facts:
    """The facts as the last check found them, from its stored verdicts: what a card shows
    between passes, a person found since shown at the next pass. `UNREADABLE` when that
    check could not read every person store, so the card shows every mailbox not checked
    (`person_stores_unread`), as that check stored it, and never decides again on facts
    nobody read."""
    if any(e.get("facts_read") is False for e in entries.values()):
        return UNREADABLE
    return Facts(frozenset(a for a, e in entries.items() if e.get("rule") == "person_address"))


def shown(
    config: MailConfig, entries: Mapping[str, Mapping[str, Any]], verdicts: Mapping[str, Verdict]
) -> list[KnowledgeSourceMailbox]:
    """Each mailbox as an answer shows it: its verdict, the card's line, the evidence and
    the attestation."""
    out = []
    for address in config.mailboxes:
        verdict = verdicts[address]
        evidence = _evidence(entries.get(address))
        attestation = config.attestations.get(address)
        lines = rules.card_lines(verdict, evidence, attestation)
        out.append(
            KnowledgeSourceMailbox(
                address=address,
                verdict=verdict.state,
                rule=verdict.rule,
                text=lines[0],
                scope_text=lines[1] if len(lines) > 1 else "",
                refusal=rules.refusal_text(verdict, address) if verdict.state == "refused" else "",
                credential_scope_verified=verdict.scope_verified,
                evidence=(
                    KnowledgeSourceMailboxEvidence(**evidence.as_json())
                    if evidence is not None
                    else None
                ),
                purpose=attestation.purpose if attestation is not None else "",
                owner=attestation.owner if attestation is not None else "",
            )
        )
    return out


def sent_addresses(sent: Mapping[str, Any]) -> frozenset[str]:
    """The mailbox addresses a call's mail fields name, as the guard keys them: those of
    `mailboxes` and of each entry of `mailbox_attestations`, a withdrawal included."""
    named = [*(sent.get("mailboxes") or ())]
    named += [a.address for a in sent.get("mailbox_attestations") or ()]
    return frozenset(a.strip().lower() for a in named)


def require_none_refused(
    config: MailConfig, verdicts: Mapping[str, Verdict], *, sent: frozenset[str] | None = None
) -> None:
    """422 VALIDATION_FAILED when the guard refuses any mailbox: `reason` the first refused
    mailbox's, the message its text, and `mailboxes` each refused one's address, rule and
    text, never whose address matched. A pending mailbox is accepted. Given the addresses a
    call sent (`sent`, of a change narrowed to an audience), it names the refused mailboxes
    among them, with the `reason` and the message of the first of them, and with none of
    them refused answers `reason` `mailboxes` and a message that names no mailbox."""
    refused = [(a, verdicts[a]) for a in config.mailboxes if verdicts[a].state == "refused"]
    if not refused:
        return
    if sent is not None:
        refused = [(a, v) for a, v in refused if a in sent]
        if not refused:
            raise ValidationError(UNSENT_REFUSED, reason="mailboxes")
    first, verdict = refused[0]
    raise ValidationError(
        rules.refusal_text(verdict, first),
        reason=verdict.reason,
        mailboxes=[
            {"address": a, "rule": v.rule, "text": rules.refusal_text(v, a)} for a, v in refused
        ],
    )


# -- a write's mail fields ----------------------------------------------------------------------


def person_acts(sent: Mapping[str, Any]) -> bool:
    """Whether `sent` takes a person admin's act: an attestation, a withdrawal or the
    acknowledgement."""
    return "mailbox_attestations" in sent or "mailbox_credential_ack" in sent


def _config_from_sent(
    stored: MailConfig | None, sent: Mapping[str, Any], *, at: datetime
) -> MailConfig:
    """The mail fields after a call that sent `sent`, the wire's models, over `stored`."""
    attestations = sent.get("mailbox_attestations")
    return rules.config_after(
        stored,
        shape=sent.get("shape"),
        mailboxes=sent.get("mailboxes"),
        attestations=None if attestations is None else [a.model_dump() for a in attestations],
        credential_ack=sent.get("mailbox_credential_ack"),
        at=at.isoformat(),
        most=_most(),
        senders=rules.SenderFields(**{f: sent[f] for f in rules.SENDER_FIELDS if f in sent}),
    )


def _most() -> int:
    return int(settings.knowledge_mail_mailboxes_per_source_max)


def stored_config(raw: str) -> MailConfig | None:
    """A card's `mail` column as this build reads it. A column a later build wrote, which
    this build cannot read, answers 503 `rollout_incomplete`, as any call that waits for
    every process to run that build does: never read as a source with no mailbox. Every
    caller reads the column before it writes anything, so the refusal is resendable on an
    op that is not idempotent too (`retryable`)."""
    try:
        return rules.mail_config(raw)
    except rules.MailUnreadable as e:
        raise OverloadedError(
            "this source's mail fields were written by a later Loom build, which not every "
            f"Loom server runs yet; nothing was written. Retry in {ROLLOUT_RETRY_S} s.",
            retry_after_s=ROLLOUT_RETRY_S,
            reason="rollout_incomplete",
            retryable=True,
        ) from e


@dataclass(frozen=True, slots=True)
class MailContext:
    """What a write of a mail source's fields decides on, under the sources lease: the mail
    fields before and after the call, the sync state's mailbox entries and each kept
    mailbox's verdict on them and on the person stores' facts."""

    before: MailConfig | None
    after: MailConfig
    entries: Mapping[str, Mapping[str, Any]]
    verdicts: Mapping[str, Verdict]


async def decide_sent(
    org: str,
    stored: catalog_store.CardRow | None,
    sent: Mapping[str, Any],
    detail: Mapping[str, Any],
) -> MailContext:
    """The mail fields of a source of `org` after a call that sends `sent` over its card
    `stored`, merged and checked first, so BAD_CONFIG `mail_shape` or a 422 of the sent list
    reads no person store; then the mailbox entries of its sync state `detail` and the
    facts about the mailboxes kept, read past every committed write (503 when a person
    store cannot be read), and each one's verdict."""
    before = stored_config(stored["mail"] if stored else "")
    after = _config_from_sent(before, sent, at=utc_now())
    entries = stored_entries(detail)
    facts = await require_facts(org, after.mailboxes)
    return MailContext(before, after, entries, decide_all(after, entries, facts))


# -- the journal ------------------------------------------------------------------------------


def _change(
    src: KnowledgeSource, effect: Effect, body: Mapping[str, Any]
) -> governance_journal.Change:
    return governance_journal.Change(
        kind=JOURNAL_KIND,
        effect=effect,
        org=src.org,
        namespace=src.namespace,
        filed_on="namespace",
        body={"source": src.name, "source_id": src.source_id, **body},
        actor=writer_actor(),
    )


def journal_changes(
    src: KnowledgeSource, before: MailConfig | None, after: MailConfig
) -> tuple[list[governance_journal.Change], list[governance_journal.Change]]:
    """The journal records of what a call changed of the person admins' acts: (the
    restrictive ones, recorded before the card write: each withdrawal and a cleared
    acknowledgement; the widening ones, recorded after it: each attestation added or
    replaced and a given acknowledgement). Who acted is each record's sealed `actor`,
    never a key of its body, which the journal keeps in clear."""
    changes = rules.attestation_changes(before, after)
    old = before.attestations if before is not None else {}
    restrictive = [
        _change(
            src,
            "restrictive",
            {
                "address_sha256": address_hash(src.org, a),
                "attested": False,
                **governance_journal.text_field("purpose", old[a].purpose),
                **governance_journal.text_field("owner", old[a].owner),
            },
        )
        for a in changes.withdrawn
    ]
    widening = []
    for a in changes.added:
        t = after.attestations[a]
        widening.append(
            _change(
                src,
                "widening",
                {
                    "address_sha256": address_hash(src.org, a),
                    "attested": True,
                    "at": t.at,
                    **governance_journal.text_field("purpose", t.purpose),
                    **governance_journal.text_field("owner", t.owner),
                },
            )
        )
    if changes.ack is not None:
        ack = _change(
            src,
            "widening" if changes.ack else "restrictive",
            {"credential_ack": changes.ack},
        )
        (widening if changes.ack else restrictive).append(ack)
    return restrictive, widening


# -- a pass ------------------------------------------------------------------------------------


async def _card_mail(src: KnowledgeSource) -> str:
    """The `mail` column of `src`'s card as stored, '' for none; a decision read."""
    raw = await catalog_store.read_mail(src.org, src.namespace, [(src.name, src.source_id)])
    return raw.get((src.name, src.source_id), "")


async def config_of(src: KnowledgeSource) -> MailConfig | None:
    """`src`'s mail fields as its card stores them, None for a source that is no mail
    source; a card a later build wrote answers 503 `rollout_incomplete` (`stored_config`)."""
    return stored_config(await _card_mail(src))


async def claim_mailboxes(
    src: KnowledgeSource, detail: Mapping[str, Any]
) -> list[KnowledgeSourceWorkerMailbox] | None:
    """The mailboxes a claimed turn of `src` names, each with why it is withheld, decided on
    the evidence of the last commit and on fresh facts; None for a source that is no mail
    source, and with no card read before every live process reads mail sources, since no
    source names a mailbox before then. A card this build cannot read raises
    MailUnreadable, which blocks that source alone: its turn would withhold no mailbox the
    card names."""
    if not await instances.fleet_at_cached(rules.MAIL_SOURCES_MIGRATION):
        return None
    config = rules.mail_config(await _card_mail(src))
    if config is None:
        return None
    entries = stored_entries(detail)
    verdicts = decide_all(config, entries, await facts_for(src.org, config.mailboxes))
    out = []
    for address in config.mailboxes:
        verdict = verdicts[address]
        if verdict.state == "refused":
            record_mail_mailbox_refused(rule=verdict.rule)
        out.append(KnowledgeSourceWorkerMailbox(address=address, withheld=_withheld(verdict)))
    return out


class ThreadGate:
    """The guard of one call's email thread puts of `src`, deciding each thread's mailbox as
    a claim does: on the card's mail fields, read once, the evidence `detail` (the turn's
    sync state) holds and the person stores' facts about it, read fresh once a mailbox,
    so a put racing a claim that withholds a mailbox is refused too. `terms` answers the
    terms in force, which the turn reads once (`source_worker_turns.turn_terms`).
    `members`: the turn's claim listed `mail_access.MEMBERS_FEATURE`
    (`mail_access.members_declared`)."""

    def __init__(
        self,
        src: KnowledgeSource,
        detail: Mapping[str, Any],
        terms: Callable[[], Awaitable[Terms]],
        *,
        members: bool,
    ) -> None:
        self._src = src
        self._entries = stored_entries(detail)
        self._terms = terms
        self._members = members
        self._card_read = False
        self._config: MailConfig | None = None  # None too for a source with no mail fields
        self._rules: dict[str, str] = {}
        self._senders: SenderRules | None = None

    async def _mail(self) -> MailConfig | None:
        """The card's mail fields, read once; a card a later build wrote answers 503
        `rollout_incomplete` (`stored_config`)."""
        if not self._card_read:
            self._config, self._card_read = stored_config(await _card_mail(self._src)), True
        return self._config

    async def access_status(self, mailbox: str, access: AccessList | None) -> str:
        """'' when a thread of `mailbox` carrying `access` may be written, else its put
        status: `access_missing` with no list, else `mail_access.check_access`'s. A source
        every reader of its namespace reads holds its puts to no list. A mirrored source's
        put of a turn whose claim listed `mail_access.MEMBERS_FEATURE` is held to its
        mailbox's report once every live process runs `MAIL_TERMS_MIGRATION`: before that
        no worker reports a mailbox's members, and the put is held to its list as any
        upload is. So is a put of a turn whose claim did not list the word, at any time:
        its worker reports no member and knows none of the check's statuses. While the
        live processes cannot be read, 503 (`mail_access.fleet_unread`): the check is
        never skipped on a read that failed."""
        if self._src.access != MIRRORED_ACCESS or not self._members:
            return ""
        gate = await mail_access.mail_terms_state()
        if gate is None:
            raise mail_access.fleet_unread()
        if not gate:
            return ""
        if access is None:
            # Answered as its list was read (`source_worker_turns.put_home`, `upload_home`).
            return "access_missing"
        return mail_access.check_access(self._entries, mailbox, access)

    async def senders(self) -> SenderRules:
        """What a thread keeps of each message by its sender, from the card's mail fields
        and the terms in force, read once for the call (`mail_access.sender_rules`). Asked
        only once `rule` admitted the thread's mailbox (`worker_mail.thread_of`), which a
        source with no mail fields never is."""
        if self._senders is None:
            config = await self._mail()
            if config is None:
                raise RuntimeError("sender rules of a source with no mail fields")
            terms = await self._terms()
            self._senders = await mail_access.sender_rules(self._src.org, config, terms)
        return self._senders

    async def rule(self, mailbox: str) -> str:
        """'' when the guard admits `mailbox` (lower-cased), else the rule a put of a thread
        from it is refused under (`PUT_RULES`): `mailbox_unnamed` for one the source does not
        name, a source with no mail fields included, else the pending or refused rule. A
        card a later build wrote answers 503 `rollout_incomplete` (`stored_config`)."""
        if (known := self._rules.get(mailbox)) is not None:
            return known
        config = await self._mail()
        if config is None or mailbox not in config.mailboxes:
            rule = rules.MAILBOX_UNNAMED
        else:
            facts = await facts_for(self._src.org, [mailbox])
            verdict = _verdict(config, self._entries.get(mailbox), facts, mailbox)
            rule = "" if verdict.state == "ok" else verdict.rule
        self._rules[mailbox] = rule
        return rule


def _withheld(verdict: Verdict) -> str:
    if verdict.state == "ok":
        return ""
    if verdict.state == "pending":
        return verdict.rule
    return f"{REFUSED_PREFIX}{verdict.rule}"


# The keys of a mailbox's entry that the last member report wrote: the list's hash, its
# size, whether it was complete and when it came. Never an address: each thread's list
# lives in its copy's `access_json`, which the person erasure reaches.
MEMBER_KEYS: Final[tuple[str, ...]] = ("members_sha256", "members_n", "complete", "reported_at")


def _members_of(report: KnowledgeSourceWorkerMailboxMembers | None, now: str) -> dict[str, Any]:
    """A mailbox's member keys from a last commit's member report, in place of those an
    earlier report stored: a mailbox the report leaves out, or lists incompletely, keeps
    no hash, so no earlier report stands for it."""
    if report is None:
        return {"members_sha256": "", "members_n": 0, "complete": False, "reported_at": now}
    complete = report.complete and bool(report.members_sha256)
    return {
        "members_sha256": report.members_sha256 if complete else "",
        "members_n": report.members_n,
        "complete": complete,
        "reported_at": now,
    }


async def reported(
    src: KnowledgeSource,
    detail: Mapping[str, Any],
    evidence: Sequence[KnowledgeSourceWorkerMailboxEvidence] | None,
    members: Sequence[KnowledgeSourceWorkerMailboxMembers] | None,
) -> dict[str, dict[str, Any]] | None:
    """The sync state's mailbox entries once a turn's last commit reported `evidence` and
    `members`: each mailbox the evidence names with it (a failed read keeps the stored
    one), one it leaves out as unmapped, and each with its member report's hash, size and
    completeness (`MEMBER_KEYS`), each decided on fresh facts. A None report keeps what
    the entries hold of it. None for a source that is no mail source, whose state keeps no
    entry. A card a later build wrote answers 503 `rollout_incomplete` (`stored_config`),
    as the calls that write mail fields do."""
    config = stored_config(await _card_mail(src))
    if config is None:
        return None
    before = stored_entries(detail)
    now = utc_now().isoformat()
    sent = {e.address.strip().lower(): e for e in evidence or ()}
    listed = {m.address.strip().lower(): m for m in members or ()}
    entries: dict[str, dict[str, Any]] = {}
    for address in config.mailboxes:
        old = before.get(address, {})
        kept_members = {k: old[k] for k in MEMBER_KEYS if k in old}
        report = sent.get(address)
        if evidence is None:
            entries[address] = dict(old)
        elif report is None:
            entries[address] = {**old, "mapped": False}
        elif report.failed:
            entries[address] = {**old, "mapped": True}
        else:
            found = MailboxEvidence.of({**report.model_dump(), "reported_at": now})
            kept = _evidence(old)
            if kept is not None and kept.sha256() == found.sha256():
                found = kept  # the same evidence keeps when it was first reported
            entries[address] = {
                "evidence": found.as_json(),
                "evidence_sha256": found.sha256(),
                "mapped": True,
                **kept_members,
            }
        if members is not None:
            entries[address] |= _members_of(listed.get(address), now)
    facts = await facts_for(src.org, config.mailboxes)
    verdicts = decide_all(config, entries, facts)
    for address, verdict in verdicts.items():
        entries[address] |= {
            "verdict": verdict.state,
            "rule": verdict.rule,
            "scope_verified": verdict.scope_verified,
            "facts_read": facts.readable,
            "checked_at": now,
        }
    return entries
