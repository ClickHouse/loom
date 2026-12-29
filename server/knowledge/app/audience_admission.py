"""Audience admission: a collection admin's enrolment of bots on a source whose copies are
read per item, each bot bound to the group audiences it may read them under
(docs/architecture/security.md, "Per-item content under an audience bound to a bot").

`resolve` reads what an update sends into the enrolments the source stores. Each added
binding names an active bot of the source's org, a group audience (`group:<id>`), the
private conversation it answers the group's members in, as a chat source of the
collection holds it, or `host_enforced` when the bot's host keeps its answers to the group,
and an active Loom person accountable for it, the caller by default. A binding the source
holds as sent is kept without these checks, so a removal is never refused for another
binding's person or conversation. `dry_run` answers what each binding admits now: the
group's members as the source's group evidence holds them within its bound, the copies
whose stored list admits every member and the accountable person, an observed source's
presenting members, and each bot's write cost once it reads an admitted item.
`preview_hash` is what a confirm of an added binding sends.

At read, a bot's request under a group audience (`audience_read`) reads a per-item copy
only through the bindings of the copy's source that name the bot and that group, every
one of them holding (`bind`): the group resolves within the source's bound to between
`knowledge_audience_admission_min_members` and `_max_members` members, each binding's
conversation's synced member list identifies every member and lies within the group
unless the binding is host-enforced, and each binding's accountable person is an active
person of the org. `admit` then serves a copy only when its list admits every member,
every accountable person and the person the bot acts for, judged per hit set in one
batch.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final

from server.auth import authz, reach, reader_identity, scim
from server.auth.context import current_auth
from server.core import request_work
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import as_aware_utc, parse_iso_aware
from server.core.diagnostics import private_work
from server.core.errors import BackendUnavailableError, BadConfigError, ValidationError
from server.core.principals import GROUP
from server.core.ttl_cache import MISS, TtlCache
from server.identity.domain import widening
from server.knowledge.api.models_audience_admission import (
    BindingWarning,
    ConversationState,
    KnowledgeSourceAudienceAdmission,
    KnowledgeSourceAudienceBindingPreview,
    KnowledgeSourceAudienceBindingStored,
    KnowledgeSourceAudienceBotPreview,
    KnowledgeSourceAudienceEnrolment,
    KnowledgeSourceAudienceEnrolmentStored,
)
from server.knowledge.app import item_check, slack_sources, source_access
from server.knowledge.app.mirrors import live_mirror
from server.knowledge.domain import audience_admission as admission
from server.knowledge.domain import observed
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import AccessList, from_json, named_only
from server.knowledge.domain.audience_admission import Binding, BindingCode, Enrolment
from server.knowledge.domain.document_access import fresh
from server.knowledge.domain.org_identity import as_declared
from server.knowledge.domain.refusal_text import shown
from server.knowledge.domain.sources import GroupEvidence, KnowledgeSource
from server.knowledge.store import presenters as presenter_store
from server.knowledge.store import source_access as access_store
from server.knowledge.store import sources as source_store
from server.settings import settings

# not a setting: the distinct access lists one dry run judges, past which it counts no copy
LISTS_MAX: Final = 5_000
# not a setting: the judgements one dry run makes, its lists times the people, the group
# members and the bindings it judges them for, and apart its people times the lists and
# the group rows the list check reads (`item_check.lists_admitting`), past which it counts
# no copy: the CPU one admin's check spends on a replica. An audience read's list check
# past it refuses (`people_admitted`).
JUDGED_MAX: Final = 2_000_000
_FIELD: Final = "audience_admission"
# A chat source's channel statuses that say the conversation is not private: a public
# channel, or a group conversation.
_NOT_PRIVATE: Final = frozenset({"channel_public", "not_a_channel"})
_MEMBER_STATES: Final[Mapping[str, ConversationState]] = {
    "ok": "private",
    "unread": "members_unread",
    "members_over_limit": "members_over_limit",
}
# A private chat source's states of a conversation, the most read first: its member list,
# then a member list that did not read, then a channel it could not read, then none read.
_MOST_READ: Final[tuple[ConversationState, ...]] = (
    "private",
    "members_over_limit",
    "members_unread",
    "not_readable",
    "not_read_yet",
)


@dataclass(frozen=True, slots=True)
class Resolved:
    """The enrolments an update stores, and the state of each conversation they name."""

    enrolments: tuple[Enrolment, ...]
    conversations: Mapping[str, ConversationState]


@dataclass(frozen=True, slots=True)
class _Group:
    # The verified addresses the group's evidence holds within the source's bound; None
    # when it holds none current, or more than a binding admits.
    members: tuple[str, ...] | None
    # How many; None when the group does not resolve.
    count: int | None
    # When the oldest of the rows it resolved from leaves the source's bound.
    until: datetime | None = None


def _not_admitting(src: KnowledgeSource) -> str:
    """Why `src` takes no enrolment; '' when it takes one. An enrolment belongs to a source
    whose copies are read per item (mirrored or observed), shared by its collection or
    assigned to a worker subject: a namespace-wide source is read by every reader of its
    collection, and a connected, crawl or source worker's own source through its owner."""
    if src.access not in domain.MIRROR_ACCESS:
        return (
            "audience_admission applies to a source whose copies are read per item: a "
            "namespace-wide source is read by every reader of its collection"
        )
    if not domain.is_assigned(src) and (
        src.credential_mode != "shared" or domain.is_worker_source(src)
    ):
        return "audience_admission applies to a shared source or one assigned to a worker subject"
    return ""


def admits(src: KnowledgeSource) -> bool:
    """Whether `src` takes an enrolment (`require_admits`)."""
    return not _not_admitting(src)


def require_admits(src: KnowledgeSource) -> None:
    """Refuse an enrolment on a source that takes none (`admits`): 422 BAD_CONFIG
    `audience_admission_source`."""
    if refusal := _not_admitting(src):
        raise BadConfigError(refusal, reason="audience_admission_source")


def _incomplete(message: str) -> ValidationError:
    return ValidationError(message, reason="binding_incomplete", field=_FIELD)


def _group(text: str) -> str:
    """The audience a binding names, as its requests name it: `group:<id>`."""
    audience = reach.parse_audience(text, field=_FIELD)
    if audience.kind != "group":
        raise ValidationError(
            "a binding's audience is a group: group:<id>", reason="binding_not_group", field=_FIELD
        )
    return audience.wire()


def _sent(
    sent: Sequence[KnowledgeSourceAudienceEnrolment], caller: str
) -> list[tuple[str, Binding]]:
    """Each (bot, binding) sent, its shape checked: a conversation or `host_enforced`,
    never both, and an accountable person as sent, the caller when none is named."""
    out: list[tuple[str, Binding]] = []
    for enrolment in sent:
        bot = enrolment.bot.strip()
        if not bot:
            raise ValidationError("a bot is named", reason="bot_unknown", field=_FIELD)
        for b in enrolment.bindings:
            group = _group(b.group)
            if b.host_enforced and b.conversation:
                raise ValidationError(
                    f"{group}: a host-enforced binding names no conversation",
                    reason="binding_conflict",
                    field=_FIELD,
                )
            if not b.host_enforced and not b.conversation:
                raise _incomplete(
                    f"{group}: a binding names the private conversation the bot answers the "
                    "group in, or host_enforced when the bot's host keeps its answers to it"
                )
            accountable = caller if b.accountable is None else b.accountable.strip()
            if not accountable:
                raise _incomplete(
                    f"{group}: a binding names its accountable person"
                    + (": the caller is no person, so name one" if b.accountable is None else "")
                )
            out.append((bot, Binding(group, b.conversation, b.host_enforced, accountable)))
    return out


async def resolve(
    src: KnowledgeSource, sent: Sequence[KnowledgeSourceAudienceEnrolment], *, preview: bool
) -> Resolved:
    """The enrolments `sent` stores on `src`, normalized (`admission.normalized`), each
    bot with at most MAX_BINDINGS bindings (422 `too_many_bindings`, before any read), and
    with `preview` each conversation's state, else only the added bindings', which alone
    can refuse. An added binding's bot is an active bot of the source's org (422
    `bot_unknown`), its accountable person an active Loom person of the org, stored by
    login handle (422 `binding_incomplete`), and its conversation one a private chat
    source of the collection holds and does not report public or a group conversation
    (422 `conversation_not_private`; `conversation_unverified` when no private chat source
    holds it). A binding the source holds as sent is not checked again."""
    # An operator in another org is `platform:<subject>` there, never the member who
    # shares its handle, so it names the accountable person.
    bindings = _sent(sent, reader_identity.reader_in(current_auth(), src.org))
    _require_within_bound(bindings)
    held = admission.pairs(src.audience_admission)
    added = [(bot, b) for bot, b in bindings if (bot, b) not in held]
    for bot in sorted({bot for bot, _ in added}):
        await _require_bot(src.org, bot)
    persons = await _accountable(src.org, {b.accountable for _, b in added})
    asked = bindings if preview else added
    conversations = await conversation_states(src, {b.conversation for _, b in asked} - {""})
    for _, b in added:
        if b.conversation and (refusal := conversations[b.conversation][1]):
            raise _conversation_refused(b.conversation, refusal)
    enrolments = admission.normalized(
        Enrolment(bot, (replace(b, accountable=persons.get(b.accountable, b.accountable)),))
        for bot, b in bindings
    )
    return Resolved(enrolments, {c: state for c, (state, _) in conversations.items()})


def _require_within_bound(bindings: Iterable[tuple[str, Binding]]) -> None:
    """Refuse a bot that holds more than MAX_BINDINGS bindings as sent, its entries merged,
    before any read: resolving an accountable person to their handle only merges two
    spellings of one person, so the bound holds of what is stored too. 422
    `too_many_bindings`."""
    held = admission.normalized(Enrolment(bot, (b,)) for bot, b in bindings)
    if crowded := [e.bot for e in held if len(e.bindings) > admission.MAX_BINDINGS]:
        raise ValidationError(
            f"bot {shown(crowded[0])} holds at most {admission.MAX_BINDINGS} bindings on a "
            "source, across every entry that names it",
            reason="too_many_bindings",
            field=_FIELD,
        )


async def _require_bot(org: str, name: str) -> None:
    row = await authz.bot_row(name)
    if row is None or row["org"] != org:
        raise ValidationError(
            f"no active bot {shown(name)} in the org", reason="bot_unknown", field=_FIELD
        )


async def _accountable(org: str, spellings: Iterable[str]) -> dict[str, str]:
    """Each of `spellings` -> the login handle of the active person it names
    (`active_people`, the rule every read checks the binding by). Any other answers 422
    `binding_incomplete`; a directory that cannot be read refuses."""
    out: dict[str, str] = {}
    for spelling, identity in (await active_people(org, spellings)).items():
        if identity is None:
            raise _incomplete(
                f"accountable person {shown(spelling)} is no active Loom person of the org"
            )
        out[spelling] = identity.subject
    return out


def _conversation_refused(conversation: str, reason: str) -> ValidationError:
    if reason == "conversation_not_private":
        text = (
            f"conversation {shown(conversation)} is public, joinable or a group conversation: "
            "a binding names a private conversation"
        )
    else:
        text = (
            f"no private chat source of the collection holds conversation {shown(conversation)}, "
            "so its members are not read: add it to one, or bind with host_enforced"
        )
    return ValidationError(text, reason=reason, field=_FIELD)


async def conversation_states(
    src: KnowledgeSource, conversations: Iterable[str]
) -> dict[str, tuple[ConversationState, str]]:
    """Each of `conversations` -> its state in the chat sources of `src`'s collection that
    hold it, and the reason a binding may not name it ('' when it may):
    `conversation_not_private` when one reports it public or a group conversation, or a
    source that reads public channels reads it; `conversation_unverified` when no source
    that reads private channels holds it."""
    wanted = sorted(set(conversations))
    if not wanted:
        return {}
    held: dict[str, list[tuple[KnowledgeSource, dict[str, str] | None]]] = {}
    for chat in await _chat_sources(src):
        entries = await slack_sources.channel_entries(chat)
        items = {str(i.get("id") or "") for i in domain.channel_items(chat.items)}
        for c in wanted:
            if c in entries or c in items:
                held.setdefault(c, []).append((chat, entries.get(c)))
    return {c: _judged(held.get(c, [])) for c in wanted}


async def _chat_sources(src: KnowledgeSource) -> list[KnowledgeSource]:
    """The active chat sources of `src`'s collection, which hold its conversations."""
    with sequential_reads():
        return [
            s
            for s in await source_store.list_sources(src.org, src.namespace)
            if s.kind == domain.CHAT_KIND and s.active
        ]


def _reported_public(chat: KnowledgeSource, entry: Mapping[str, str] | None) -> bool:
    """Whether the chat source `chat` reports the conversation of `entry` (None: no entry
    yet) public or a group conversation: a source that reads private channels finds it
    not private, or one that reads public channels reads it."""
    status = entry["status"] if entry is not None else ""
    return status in _NOT_PRIVATE if domain.private_slack(chat) else status == "ok"


def _judged(
    held: Sequence[tuple[KnowledgeSource, dict[str, str] | None]],
) -> tuple[ConversationState, str]:
    """A conversation's state in the chat sources that hold it: of the private ones, the
    one that read most of it (`_MOST_READ`), so a source that has not read it yet never
    hides another's member list."""
    for chat, entry in held:
        if _reported_public(chat, entry):
            return "not_readable", "conversation_not_private"
    states = [_private_state(entry) for chat, entry in held if domain.private_slack(chat)]
    if not states:
        return "not_readable", "conversation_unverified"
    return min(states, key=_MOST_READ.index), ""


def _private_state(entry: Mapping[str, str] | None) -> ConversationState:
    """A conversation's state in one private chat source, from its channel entry."""
    if entry is None or (entry["status"] == "ok" and not entry["acl_state"]):
        return "not_read_yet"
    if entry["status"] != "ok":
        return "not_readable"
    return _MEMBER_STATES.get(entry["acl_state"], "not_read_yet")


def preview_hash(src: KnowledgeSource, enrolments: tuple[Enrolment, ...]) -> str:
    """The `preview_sha256` of storing `enrolments` on `src`: the source, by its id, and
    the enrolments; never the counts, which ingestion moves between the dry run and the
    confirm."""
    return widening.decision_hash(
        {
            "op": "knowledge.source.update",
            "org": src.org,
            "namespace": src.namespace,
            "name": src.name,
            "source_id": src.source_id,
            "audience_admission": admission.stored(enrolments),
        },
        grants=(),
    )


def stored_shown(enrolments: Iterable[Enrolment]) -> list[KnowledgeSourceAudienceEnrolmentStored]:
    """`enrolments` as the wire shows them stored."""
    return [
        KnowledgeSourceAudienceEnrolmentStored(
            bot=e.bot,
            bindings=[KnowledgeSourceAudienceBindingStored(**b.stored()) for b in e.bindings],
        )
        for e in admission.normalized(enrolments)
    ]


def answer(enrolments: tuple[Enrolment, ...]) -> KnowledgeSourceAudienceAdmission:
    """The answer of a stored change: the enrolments and the group bounds."""
    return KnowledgeSourceAudienceAdmission(
        enrolments=stored_shown(enrolments),
        min_members=int(settings.knowledge_audience_admission_min_members),
        max_members=int(settings.knowledge_audience_admission_max_members),
    )


async def dry_run(src: KnowledgeSource, resolved: Resolved) -> KnowledgeSourceAudienceAdmission:
    """What storing `resolved` on `src` admits now, per binding and per bot, and the hash a
    confirm sends. The copies are counted from the lists the source holds, on a request
    marked as reading a mirror (503 otherwise, which no op call meets); the counts leave
    the private work, never a list or a member. A group past the most a binding admits
    is counted without reading its members back. No binding reads nothing."""
    least = int(settings.knowledge_audience_admission_min_members)
    most = int(settings.knowledge_audience_admission_max_members)
    answered = KnowledgeSourceAudienceAdmission(
        enrolments=stored_shown(resolved.enrolments),
        min_members=least,
        max_members=most,
        preview_sha256=preview_hash(src, resolved.enrolments),
    )
    if not resolved.enrolments:
        return answered
    if not request_work.mark_mirrored():
        raise BackendUnavailableError("the source's copies cannot be counted here")
    pairs = [(e.bot, b) for e in resolved.enrolments for b in e.bindings]
    judged = {(b.group, b.accountable) for _, b in pairs}
    mirror = await live_mirror(src.org, src.namespace)
    bound = source_access.membership_bound_s(src)
    with private_work():
        groups = await _groups(src, mirror, {group for group, _ in judged}, most, bound)
        members = {m for g in groups.values() for m in g.members or ()}
        # The word a user erasure leaves in a person's place is no one to judge.
        people = sorted((members | {a for _, a in judged}) - {admission.ERASED})
        presence = await _presence(src, people) if src.access == domain.OBSERVED_ACCESS else None
        work = len(people) + sum(len(g.members or ()) for g in groups.values()) + len(judged)
        counted = await _counted(src, mirror, people, bound, presence, work)
    tallies = {(g, a): _tally(groups[g], a, counted) for g, a in judged}
    previews = [
        _preview(
            bot,
            b,
            groups[b.group],
            tallies[b.group, b.accountable],
            presence,
            resolved,
            least,
            most,
        )
        for bot, b in pairs
    ]
    bots = [await _bot_preview(src.org, e.bot) for e in resolved.enrolments]
    return answered.model_copy(update={"bindings": previews, "bots": bots})


async def _groups(
    src: KnowledgeSource, mirror: str, groups: Iterable[str], most: int, bound_s: int
) -> dict[str, _Group]:
    """Each group audience of `groups` with the members the source's group evidence holds
    for its id within `bound_s`: the source's own memberships, or the org identity
    source's for a source that declares `group_evidence: org`, matched as a read matches
    them (`source_access.evidence_asked`). A group with no current row does not
    resolve."""
    names = {g: g.removeprefix(GROUP) for g in groups}
    if not names or not mirror or bound_s <= 0:
        return {g: _Group(None, None) for g in names}
    key = (mirror, src.source_id)
    wanted = sorted({(*key, name) for name in names.values()})
    declared = {key: src.group_evidence} if src.group_evidence.org else {}
    asked, routes = await source_access.evidence_asked(src.org, wanted, declared)
    read = await access_store.group_member_lists(src.org, asked, most=most)
    at = source_access.now()
    by_name: dict[str, list[Mapping[str, Any]]] = {}
    for r in as_declared(read, routes, declared.keys()):
        if (r["namespace"], r["source_id"]) == key and not r["deleted"]:
            if fresh(r["read_at"], at, bound_s):
                by_name.setdefault(r["group"], []).append(r)
    out: dict[str, _Group] = {}
    for group, name in names.items():
        current = by_name.get(name, [])
        if not current:
            out[group] = _Group(None, None)
            continue
        listed = sorted({str(m) for r in current for m in r["members"]})
        whole = all(int(r["n"]) <= most for r in current)
        count = len(listed) if whole else max(int(r["n"]) for r in current)
        reads = [t for r in current if (t := as_aware_utc(r["read_at"])) is not None]
        until = min(reads) + timedelta(seconds=bound_s) if reads else None
        out[group] = _Group(tuple(listed) if whole else None, count, until)
    return out


@dataclass(frozen=True, slots=True)
class _Presence:
    """An observed source's presenters as a dry run or a bound read reads them: the
    spellings each person asked about is named by, none for a person not resolved to one
    account, and when the fresh listing of each spelling of a person who presents with one
    ended."""

    spellings: Mapping[str, tuple[str, ...]]
    ended: Mapping[str, datetime]

    def presents(self, person: str) -> bool:
        return not self.ended.keys().isdisjoint(self.spellings.get(person, ()))


async def _presence(src: KnowledgeSource, people: Sequence[str]) -> _Presence:
    """The `_Presence` of `people` on the observed `src`, from the presenter rows of
    their spellings alone."""
    identities = await reader_identity.resolve_readers(src.org, people)
    spellings = {
        p: tuple(source_access.person_spellings(r.subject)) if (r := identities.get(p)) else ()
        for p in people
    }
    rows = await presenter_store.people_rows(
        src.org, src.source_id, {s for held in spellings.values() for s in held}
    )
    bound = int(settings.knowledge_source_acl_stale_seconds)
    at = source_access.now()
    ended = {
        s: r.last_complete_listing_at
        for r in rows
        if observed.fresh(r, bound, at)
        for s in source_access.person_spellings(r.person)
    }
    return _Presence(spellings, ended)


# Each distinct list of the source's copies, with how many copies hold it and whom of
# the people asked it admits; None when the lists were not counted.
_Counted = list[tuple[int, frozenset[str]]] | None


async def _counted(
    src: KnowledgeSource,
    mirror: str,
    people: Sequence[str],
    bound_s: int,
    presence: _Presence | None,
    work: int,
) -> _Counted:
    """The source's distinct lists, each with whom of `people` it admits; None past
    LISTS_MAX lists, or past JUDGED_MAX judgements of `work` each."""
    if not mirror:
        return []
    rows = await access_store.distinct_lists(src.org, mirror, src.source_id, most=LISTS_MAX)
    if rows is None or len(rows) * work > JUDGED_MAX:
        return None
    lists: list[AccessList] = [from_json(str(r.get("list_json") or "")) for r in rows]
    counts = [int(r["n"]) for r in rows]
    admitted: list[frozenset[str]] | None
    if presence is not None:
        admitted = await _observed_admitted(src, mirror, lists, people, presence)
    else:
        admitted = await item_check.lists_admitting(
            src.org,
            (mirror, src.source_id),
            lists,
            people,
            evidence=src.group_evidence,
            bound_s=bound_s,
            most=JUDGED_MAX,
        )
    if admitted is None:
        return None
    return list(zip(counts, admitted, strict=True))


async def _observed_admitted(
    src: KnowledgeSource,
    mirror: str,
    lists: Sequence[AccessList],
    people: Sequence[str],
    presence: _Presence,
) -> list[frozenset[str]]:
    """For each observed list, which of `people` it admits: a person its presenter set
    names who presents with a fresh listing, as a read admits an observed copy."""
    presenting = frozenset(p for p in people if presence.presents(p))
    return await _set_admitted(src.org, mirror, lists, presence.spellings, presenting)


async def _set_admitted(
    org: str,
    mirror: str,
    lists: Sequence[AccessList],
    spellings: Mapping[str, Sequence[str]],
    presenting: frozenset[str],
) -> list[frozenset[str]]:
    """For each observed list, which of the `presenting` people the presenter set it names
    holds by one of their `spellings`, read in one statement (`presenters.sets_holding`).
    Each list costs the spellings its set names, never the people asked."""
    sets = await presenter_store.sets_holding(
        org,
        mirror,
        {a.presenters for a in lists if a.presenters},
        {s for p in presenting for s in spellings.get(p, ())},
    )
    named_by: dict[str, set[str]] = {}
    for person in presenting:
        for spelling in spellings.get(person, ()):
            named_by.setdefault(spelling, set()).add(person)
    return [
        frozenset(p for s in sets.get(access.presenters, ()) for p in named_by.get(s, ()))
        for access in lists
    ]


@dataclass(frozen=True, slots=True)
class _Tally:
    """What one group and accountable person admit of the counted copies: every copy,
    those whose list admits every member, the accountable person, and both; None when
    the copies were not counted, or the members not read."""

    items: int | None
    members: int | None
    accountable: int | None
    both: int | None


def _tally(group: _Group, accountable: str, counted: _Counted) -> _Tally:
    if counted is None:
        return _Tally(None, None, None, None)
    items = sum(n for n, _ in counted)
    # `in` is false for ERASED, whom no list's admitted people hold.
    on = sum(n for n, admitted in counted if accountable in admitted)
    if group.members is None:
        return _Tally(items, None, on, None)
    everyone = frozenset(group.members)
    held = [(n, admitted) for n, admitted in counted if everyone <= admitted]
    return _Tally(
        items,
        sum(n for n, _ in held),
        on,
        sum(n for n, admitted in held if accountable in admitted),
    )


def _preview(
    bot: str,
    binding: Binding,
    group: _Group,
    tally: _Tally,
    presence: _Presence | None,
    resolved: Resolved,
    least: int,
    most: int,
) -> KnowledgeSourceAudienceBindingPreview:
    warnings: list[BindingWarning] = []
    members = group.members
    within = members is not None and group.count is not None and least <= group.count <= most
    if group.count is None:
        warnings.append("group_unresolved")
    elif group.count < least:
        warnings.append("group_too_small")
    elif group.count > most:
        warnings.append("group_too_large")
    state: ConversationState = (
        "" if binding.host_enforced else resolved.conversations.get(binding.conversation, "")
    )
    if state == "not_read_yet":
        warnings.append("conversation_not_read_yet")
    elif state not in ("", "private"):
        # Its synced member list did not read, so no read finds it within the group.
        warnings.append("conversation_unreadable")
    if binding.accountable == admission.ERASED:
        warnings.append("accountable_erased")
    if tally.items is None:
        warnings.append("items_uncounted")
    elif tally.both is not None and tally.members is not None and tally.both < tally.members:
        warnings.append("accountable_reads_fewer")
    items_admitted = None if tally.items is None else tally.both if within else 0
    members_presenting = accountable_presenting = None
    if presence is not None:
        accountable_presenting = presence.presents(binding.accountable)
        if not accountable_presenting:
            warnings.append("accountable_not_presenting")
        if members is not None:
            members_presenting = sum(presence.presents(m) for m in members)
            if members_presenting < len(members):
                warnings.append("members_not_presenting")
    return KnowledgeSourceAudienceBindingPreview(
        bot=bot,
        **binding.stored(),
        conversation_state=state,
        members=group.count,
        members_within_bounds=within,
        members_presenting=members_presenting,
        accountable_presenting=accountable_presenting,
        items=tally.items,
        items_admitted=items_admitted,
        items_members=tally.members,
        items_accountable=tally.accountable,
        warnings=warnings,
    )


async def _bot_preview(org: str, bot: str) -> KnowledgeSourceAudienceBotPreview:
    """A bot's write cost once it reads an admitted item: a per-item label on each write of
    its run, or the person's own scope, as the write asks; narrower when its host keeps
    the people and audiences it reads for apart (`isolates_contexts`), which a platform
    admin registers."""
    row = await authz.bot_row(bot)
    isolates = bool(row is not None and row["org"] == org and row.get("isolates_contexts"))
    window = int(settings.labels_token_run_window_s)
    context = (
        "of the same person and audience"
        if isolates
        else "of its run, reads it made for other people and audiences included"
    )
    cost = (
        f"After the bot reads an admitted item, each write it makes within {window} seconds "
        f"{context} carries a per-item label naming the items read, so only the readers "
        "every item admits read it, or is kept in the person's own scope, as the write's "
        "per_item_outcome asks."
    )
    remedy = (
        ""
        if isolates
        else "A platform admin registers the bot with isolates_contexts once its host keeps "
        "the people and audiences it reads for apart, so a write counts only the reads of "
        "its own context."
    )
    return KnowledgeSourceAudienceBotPreview(
        bot=bot, isolates_contexts=isolates, write_cost=cost, remedy=remedy
    )


# ------------------------------------------------- the check at read


@dataclass(frozen=True, slots=True)
class AudienceRead:
    """A bot's read under a group audience: the bot by name, the audience as `group:<id>`
    and the person the bot acts for, '' for none."""

    bot: str
    group: str
    asker: str


def audience_read() -> AudienceRead | None:
    """The bound request's read under a group audience, when a bot makes it
    (`reach.Reach.bot_for_group`): the one read under an audience that may serve a
    per-item copy, through the bindings of the copy's source. None for any other: no
    audience, the caller alone, a person or the whole-org audience, or no bot behind the
    call."""
    r = reach.current()
    if r is None or not r.bot_for_group:
        return None
    return AudienceRead(r.bot, r.audience.wire(), r.person)


def row_binds(row: Mapping[str, Any], read: AudienceRead) -> bool:
    """Whether an `active_sources` row read with its options (`mappings`) binds the bot of
    `read` to its audience: a shared or assigned source's, as an enrolment is stored
    only on one. False for options that do not read."""
    mode = row.get("credential_mode")
    if not (mode == "shared" or (mode == "worker" and row.get("worker_subject"))):
        return False  # an enrolment belongs to a shared or assigned source (`require_admits`)
    options = domain.json_object(str(row.get("options_json") or ""))
    enrolments = admission.parse(options.get(admission.AUDIENCE_ADMISSION)) or ()
    return bool(admission.bound_for(enrolments, read.bot, read.group))


async def bound_source(
    org: str, namespace: str, name: str, source_id: str
) -> KnowledgeSource | None:
    """The latest registration of the source `name` in `namespace` while it is still the
    source `source_id`, active, and one that takes an enrolment (`admits`): what a bot's
    read under a group audience binds (`bind`). None otherwise, whose bindings admit
    nothing."""
    src = await source_store.latest_source(org, namespace, name)
    if src is None or src.source_id != source_id or not src.active or not admits(src):
        return None
    return src


@dataclass(slots=True)
class BindReads:
    """What `bind` reads that depends only on a collection of the org and its people, kept
    across the sources one request binds: each conversation's member list
    (`conversation_members`) by (collection, conversation), and each accountable person's
    identity by login handle, None for one who is no active person of the org
    (`active_people`), which the plan's discovery keys read too."""

    conversations: dict[tuple[str, str], tuple[frozenset[str], datetime] | None] = field(
        default_factory=dict
    )
    people: dict[str, reader_identity.ReaderIdentity | None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Bound:
    """How a bot's read under a group audience reads one source's per-item copies while
    its bindings hold: the people every copy's list must admit (the group's members, each
    binding's accountable person and the person the bot acts for), the digest of the
    group's member set its receipts record, and when its evidence leaves the source's
    bound. On an observed source, the spellings each person's presenter sets name them by
    and those of them who present with a fresh listing. With `code`, why the bindings
    admit no copy."""

    people: tuple[str, ...] = ()
    members: frozenset[str] = frozenset()
    accountable: frozenset[str] = frozenset()
    digest: str = ""
    until: datetime | None = None
    code: BindingCode | None = None
    spellings: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    presenting: frozenset[str] | None = None

    def current(self, at: datetime) -> bool:
        """Whether the bindings admit at `at`: they hold and their evidence is within
        the source's bound."""
        return self.code is None and self.until is not None and at < self.until


async def bind(
    src: KnowledgeSource, mirror: str, read: AudienceRead, reads: BindReads | None = None
) -> Bound:
    """The `Bound` of the bindings of `src` (its copies in `mirror`) that name the bot and
    the audience of `read`, read now. Every binding must hold: the group's members as the
    source's group evidence holds them within the source's bound (`_groups`), between the
    bounds a binding admits; each binding's conversation's member list as the
    collection's chat source last synced it within the bound (`conversation_members`),
    every member in the group (`_outside_group`), unless the binding is host-enforced; and
    each binding's accountable person an active person of the org. On an observed source
    it reads who of the people present with a fresh listing. `reads` keeps the
    conversations and accountable people read for an earlier source of the request. A
    read that fails raises."""
    if reads is None:
        reads = BindReads()
    bindings = admission.bound_for(src.audience_admission, read.bot, read.group)
    if not bindings:
        return Bound(code="audience_unbound")
    least = int(settings.knowledge_audience_admission_min_members)
    most = int(settings.knowledge_audience_admission_max_members)
    bound_s = source_access.membership_bound_s(src)
    group = (await _groups(src, mirror, {read.group}, most, bound_s))[read.group]
    if code := admission.group_size_code(group.count, least, most):
        return Bound(code=code)
    members = frozenset(group.members or ())
    until = group.until
    stale_s = timedelta(seconds=int(settings.knowledge_source_acl_stale_seconds))
    for conversation in sorted({b.conversation for b in bindings if not b.host_enforced}):
        key = (src.namespace, conversation)
        if key not in reads.conversations:
            reads.conversations[key] = await conversation_members(src, conversation)
        held = reads.conversations[key]
        if held is None:
            return Bound(code="conversation_unverified")
        listed, read_at = held
        if await _outside_group(src.org, listed - members, members):
            return Bound(code="conversation_member_outside_group")
        until = min(filter(None, (until, read_at + stale_s)))
    accountable = frozenset(b.accountable for b in bindings)
    if unread := sorted(accountable - reads.people.keys()):
        reads.people.update(await active_people(src.org, unread))
    if any(reads.people[handle] is None for handle in accountable):
        return Bound(code="accountable_person_inactive")
    people = tuple(sorted(members | accountable | ({read.asker} if read.asker else set())))
    bound = Bound(people, members, accountable, admission.members_digest(members), until)
    if src.access != domain.OBSERVED_ACCESS:
        return bound
    return await _presenting_bound(src, bound)


async def _outside_group(org: str, unmatched: frozenset[str], members: frozenset[str]) -> bool:
    """Whether a conversation member whose address is none of the group's `members`
    (`unmatched`) is someone else: one whose address resolves to no person, or to a person
    no member's address resolves to (`reader_identity.resolve_readers`), as a copy's check
    matches a member by every verified address of theirs. One resolution of them all, only
    when an address is unmatched. A directory that cannot be read raises."""
    if not unmatched:
        return False
    found = await reader_identity.resolve_readers(org, sorted(unmatched | members))
    people = {who.subject for m in members if (who := found.get(m)) is not None}
    return any((who := found.get(a)) is None or who.subject not in people for a in unmatched)


async def _presenting_bound(src: KnowledgeSource, bound: Bound) -> Bound:
    """`bound` of the observed `src`, with who of its people present with a fresh listing
    and the spellings their presenter sets name them by (`_presence`); its evidence leaves
    the bound with the oldest of their listings."""
    presence = await _presence(src, bound.people)
    presenting = frozenset(p for p in bound.people if presence.presents(p))
    ends = [e for p in presenting for s in presence.spellings[p] if (e := presence.ended.get(s))]
    until = bound.until
    if presenting == set(bound.people) and ends:
        # The bound `observed.fresh` judges a listing by, at most LISTING_BOUND_MAX_S.
        stale_s = min(
            int(settings.knowledge_source_acl_stale_seconds), observed.LISTING_BOUND_MAX_S
        )
        until = min(filter(None, (until, min(ends) + timedelta(seconds=stale_s))))
    return replace(bound, until=until, spellings=presence.spellings, presenting=presenting)


async def active_people(
    org: str, handles: Iterable[str]
) -> dict[str, reader_identity.ReaderIdentity | None]:
    """Each of `handles` -> the identity of the active person of the org it names, None
    when it names none: no account with a verified address, or one an address of which
    SCIM deactivated. The handles resolve in one batch and their addresses are checked
    together; only when one is deactivated are they checked person by person. A
    directory that cannot be read raises."""
    wanted = sorted(set(handles))
    # The word a user erasure writes in a person's place names no one.
    asked = [h for h in wanted if h != admission.ERASED]
    identities = await reader_identity.resolve_readers(org, asked) if asked else {}
    out = {h: i if (i := identities.get(h)) is not None and i.emails else None for h in wanted}
    emails = sorted({e for i in out.values() if i is not None for e in i.emails})
    if emails and await scim.any_deactivated(emails, org=org):
        deactivated = [
            h
            for h, i in out.items()
            if i is not None and await scim.any_deactivated(sorted(i.emails), org=org)
        ]
        # Reactivated between the two reads: none counts as active, never let through.
        for handle in deactivated or out:
            out[handle] = None
    return out


async def inactive_people(org: str, handles: Iterable[str]) -> frozenset[str]:
    """Those of `handles` that name no active person of the org (`active_people`)."""
    return frozenset(h for h, who in (await active_people(org, handles)).items() if who is None)


async def conversation_members(
    src: KnowledgeSource, conversation: str
) -> tuple[frozenset[str], datetime] | None:
    """The member list of `conversation`, as the chat sources of `src`'s collection that
    read private channels into its mirror last synced it, with when it was read (the
    oldest of their reads): the lower-cased addresses of its human members, the union of
    its copies' lists as the storage authority holds them while a turn rewrites them
    (`_copies_members`). None when its members are not known: no such source holds it
    with a list read within `knowledge_source_acl_stale_seconds`; a source of the
    collection reports it public or a group conversation; the last read of its members
    left one unidentified (`slack.identified`), which a list leaves out, left a copy's
    list unwritten (the sync stamps a read only once every copy holds its list), or was
    an older build's, which does not say; or its copies' lists do not read as one list of
    addresses within the rows one read takes (`access_store.conversation_lists`)."""
    chats = await _chat_sources(src)
    mirror = await live_mirror(src.org, src.namespace)
    at = source_access.now()
    stale_s = int(settings.knowledge_source_acl_stale_seconds)
    members: set[str] = set()
    oldest: datetime | None = None
    for chat in chats:
        detail = domain.json_object((await slack_sources.state_of(chat)).get("detail", ""))
        entry = slack_sources.entries_of(detail).get(conversation)
        if entry is None:
            continue
        if _reported_public(chat, entry):
            return None
        read_at = parse_iso_aware(entry["members_read_at"])
        team = str(slack_sources.config_of(chat, detail).get("team_id") or "")
        if read_at is None or not (
            domain.slack_mirrored(chat)
            and domain.private_slack(chat)
            and entry["status"] == "ok"
            and entry["acl_state"] == "ok"
            and fresh(read_at, at, stale_s)
            and team
            and mirror
        ):
            continue
        if entry["members_identified_at"] != entry["members_read_at"]:
            return None
        prefix = slack_domain.channel_prefix(team, conversation)
        left_s = stale_s - (at - read_at).total_seconds()
        listed = await _copies_members(src.org, mirror, chat.source_id, prefix, read_at, left_s)
        if listed is None:
            return None
        members |= listed
        oldest = read_at if oldest is None else min(oldest, read_at)
    return None if oldest is None else (frozenset(members), oldest)


# The addresses a chat source's copies of one conversation list after one members read, by
# (org, mirror, chat source id, the conversation's address prefix, the read's time); None
# when they do not read as one list of addresses. A sync stamps a read only once every copy
# holds its list, so an entry holds the list of a members read within the bound until the
# read leaves `knowledge_source_acl_stale_seconds`, past which no binding takes it: each
# process reads a conversation's copies once a members read, not once an answer.
_COPIES_MEMBERS: TtlCache[tuple[str, str, str, str, datetime], frozenset[str] | None] = TtlCache(
    lambda: float(settings.knowledge_source_acl_stale_seconds),
    name="knowledge.conversation_members",
)


async def _copies_members(
    org: str, mirror: str, source_id: str, prefix: str, read_at: datetime, left_s: float
) -> frozenset[str] | None:
    """The addresses the lists of the chat source `source_id`'s copies of the conversation
    at `prefix` hold (`access_store.conversation_lists`), as they stand after the members
    read at `read_at`, kept for `left_s` (`_COPIES_MEMBERS`); None when there are none or
    a list holds anything but addresses. A read that fails raises and keeps nothing."""
    key = (org, mirror, source_id, prefix, read_at)
    held = _COPIES_MEMBERS.get(key, MISS)
    if held is not MISS:
        return held
    started = time.monotonic()
    found = _addresses(await access_store.conversation_lists(org, mirror, source_id, prefix))
    _COPIES_MEMBERS.put(key, found, ttl_s=left_s, started=started)
    return found


def _addresses(lists: list[str] | None) -> frozenset[str] | None:
    """The lower-cased addresses the stored access lists `lists` name; None when there are
    none, or a list admits anyone else: unread, open, by domain, group or owner."""
    if not lists:
        return None
    members: set[str] = set()
    for raw in lists:
        listed = from_json(raw)
        if listed.unread or listed.anyone or listed.domains or listed.groups or listed.owner:
            return None
        members.update(e.lower() for e in listed.emails)
    return frozenset(members)


# A list's admission for a source the plan reads: (mirror, source id, the list).
ListKey = tuple[str, str, AccessList]


async def admit(
    plan: source_access.ReadPlan, evidence: Iterable[source_access.AccessEvidence]
) -> dict[ListKey, bool]:
    """Whether each distinct list of `evidence`, copies of sources `plan` reads under a
    bound group audience (`ReadPlan.admission`), admits every person its source's
    bindings name, and the same of the readers it names by owner, email and group alone
    (`access_list.named_only`), which search and listing ask; for each list the plan has
    not judged yet (`ReadPlan.audience_lists`). One check per source and hit set: every
    person and owner resolved in one batch and the groups read once for all of them
    (`item_check.lists_admitting`), an observed source's presenter sets in one statement.
    No list of a source whose bindings do not hold is judged. Evidence that cannot be read
    raises, and the plan fails."""
    held = plan.admission or {}
    wanted: dict[tuple[str, str], dict[AccessList, None]] = {}
    for e in evidence:
        key = (e.namespace, e.source_id)
        bound = held.get(key)
        if bound is None or bound.code is not None:
            continue
        unjudged = wanted.setdefault(key, {})
        for access in (e.access, named_only(e.access)):
            if (*key, access) not in plan.audience_lists:
                unjudged[access] = None
    out: dict[ListKey, bool] = {}
    for key in sorted(wanted):
        lists = list(wanted[key])
        if not lists:
            continue
        bound = held[key]
        admitted = await people_admitted(
            plan.org,
            key,
            lists,
            bound,
            observed=key in plan.observed,
            evidence=plan.org_evidence.get(key, GroupEvidence()),
            bound_s=plan.group_bound_s(key) if plan.trusts_memberships(key) else 0,
            identities=plan.audience_identities,
        )
        everyone = set(bound.people)
        out.update({(*key, a): everyone <= who for a, who in zip(lists, admitted, strict=True)})
    return out


async def people_admitted(
    org: str,
    key: tuple[str, str],
    lists: list[AccessList],
    bound: Bound,
    *,
    observed: bool,
    evidence: GroupEvidence,
    bound_s: int,
    identities: dict[str, reader_identity.ReaderIdentity | None],
) -> list[frozenset[str]]:
    """Which of `bound`'s people each list of the source `key` (its mirror and source id)
    admits. On an observed source: a person who presents with a fresh listing and whom
    the list's presenter set names. On any other, as a fetch of its copy admits a reader:
    by owner, email, domain, or a group whose membership was read within `bound_s` (0
    trusts none), every person resolved in one batch into `identities`
    (`item_check.lists_admitting`). They decide what the read serves, so they run as
    decision reads. Evidence that cannot be read, or past JUDGED_MAX judgements, raises."""
    with decision_reads():
        if observed:
            presenting = bound.presenting or frozenset()
            return await _set_admitted(org, key[0], lists, bound.spellings, presenting)
        found = await item_check.lists_admitting(
            org,
            key,
            lists,
            bound.people,
            evidence=evidence,
            bound_s=bound_s,
            most=JUDGED_MAX,
            identities=identities,
        )
    if found is None:
        raise BackendUnavailableError("the access evidence of an audience read could not be read")
    return found


__all__ = [
    "LISTS_MAX",
    "AudienceRead",
    "BindReads",
    "Bound",
    "ListKey",
    "Resolved",
    "active_people",
    "admit",
    "admits",
    "answer",
    "audience_read",
    "bind",
    "bound_source",
    "conversation_members",
    "conversation_states",
    "dry_run",
    "inactive_people",
    "people_admitted",
    "preview_hash",
    "require_admits",
    "resolve",
    "row_binds",
    "stored_shown",
]
