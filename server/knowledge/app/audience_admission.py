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
`preview_hash` is what a confirm of an added binding sends. Storing a binding serves
nothing by itself: a read under an audience serves a per-item copy only where the read's
own admission check admits it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from server.auth import authz, reach, reader_identity, scim
from server.auth.context import current_auth
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.core.ch import sequential_reads
from server.core.diagnostics import private_work
from server.core.errors import BackendUnavailableError, BadConfigError, ValidationError
from server.core.principals import GROUP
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
from server.knowledge.domain import sources as domain
from server.knowledge.domain.access_list import AccessList, from_json
from server.knowledge.domain.audience_admission import Binding, Enrolment
from server.knowledge.domain.document_access import fresh
from server.knowledge.domain.org_identity import as_declared
from server.knowledge.domain.refusal_text import shown
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import presenters as presenter_store
from server.knowledge.store import source_access as access_store
from server.knowledge.store import sources as source_store
from server.settings import settings

# not a setting: the distinct access lists one dry run judges, past which it counts no copy
LISTS_MAX: Final = 5_000
# not a setting: the judgements one dry run makes, its lists times the people, the group
# members and the bindings it judges them for, and apart its people times the lists and
# the group rows the list check reads (`item_check.lists_admitting`), past which it counts
# no copy: the CPU one admin's check spends on a replica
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
    bindings = _sent(sent, reader_identity.reader_subject(current_auth()))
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
    """Each of `spellings` -> the login handle of the active person it names: an account
    of the org with a verified address, none of whose addresses SCIM deactivated. Any
    other answers 422 `binding_incomplete`; a directory that cannot be read refuses. The
    spellings resolve in one batch and their addresses are checked together; only a
    deactivated one is looked for person by person, to name them."""
    wanted = sorted(set(spellings))
    if not wanted:
        return {}
    # The word a user erasure writes in a person's place names no one.
    asked = [s for s in wanted if s != admission.ERASED]
    found = await reader_identity.resolve_readers(org, asked) if asked else {}
    people: dict[str, ReaderIdentity] = {}
    for spelling in wanted:
        identity = found.get(spelling)
        if identity is None or not identity.emails:
            raise _not_active(spelling)
        people[spelling] = identity
    emails = sorted({e for p in people.values() for e in p.emails})
    if await scim.any_deactivated(emails, org=org):
        for spelling, identity in people.items():
            if await scim.any_deactivated(sorted(identity.emails), org=org):
                raise _not_active(spelling)
        # Reactivated between the two reads: refused all the same, never let through.
        raise _incomplete("an accountable person is no active Loom person of the org")
    return {spelling: identity.subject for spelling, identity in people.items()}


def _not_active(spelling: str) -> ValidationError:
    return _incomplete(f"accountable person {shown(spelling)} is no active Loom person of the org")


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
    with sequential_reads():
        chats = [
            s
            for s in await source_store.list_sources(src.org, src.namespace)
            if s.kind == domain.CHAT_KIND and s.active
        ]
    for chat in chats:
        entries = await slack_sources.channel_entries(chat)
        items = {str(i.get("id") or "") for i in domain.channel_items(chat.items)}
        for c in wanted:
            if c in entries or c in items:
                held.setdefault(c, []).append((chat, entries.get(c)))
    return {c: _judged(held.get(c, [])) for c in wanted}


def _judged(
    held: Sequence[tuple[KnowledgeSource, dict[str, str] | None]],
) -> tuple[ConversationState, str]:
    """A conversation's state in the chat sources that hold it: of the private ones, the
    one that read most of it (`_MOST_READ`), so a source that has not read it yet never
    hides another's member list."""
    for chat, entry in held:
        status = entry["status"] if entry is not None else ""
        private_source = domain.private_slack(chat)
        if (private_source and status in _NOT_PRIVATE) or (not private_source and status == "ok"):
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
        out[group] = _Group(tuple(listed) if whole else None, count)
    return out


@dataclass(frozen=True, slots=True)
class _Presence:
    """An observed source's presenters as one dry run reads them: the spellings each person
    asked about is named by, none for a person not resolved to one account, and those of
    every person who presents with a fresh listing."""

    spellings: Mapping[str, Sequence[str]]
    fresh: frozenset[str]

    def presents(self, person: str) -> bool:
        return not self.fresh.isdisjoint(self.spellings.get(person, ()))


async def _presence(src: KnowledgeSource, people: Sequence[str]) -> _Presence:
    identities = await reader_identity.resolve_readers(src.org, people)
    spellings = {
        p: source_access.person_spellings(r.subject) if (r := identities.get(p)) else []
        for p in people
    }
    rows = await presenter_store.source_rows(src.org, src.source_id)
    bound = int(settings.knowledge_source_acl_stale_seconds)
    at = source_access.now()
    presenting = frozenset(
        s
        for r in rows
        if observed.fresh(r, bound, at)
        for s in source_access.person_spellings(r.person)
    )
    return _Presence(spellings, presenting)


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
    names who presents with a fresh listing, as a read admits an observed copy. Each list
    costs the spellings its set names, never the people asked."""
    sets = await presenter_store.sets_holding(
        src.org,
        mirror,
        {a.presenters for a in lists if a.presenters},
        {s for named in presence.spellings.values() for s in named},
    )
    named_by: dict[str, set[str]] = {}
    for person in people:
        if presence.presents(person):
            for spelling in presence.spellings[person]:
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


__all__ = [
    "LISTS_MAX",
    "Resolved",
    "admits",
    "answer",
    "conversation_states",
    "dry_run",
    "preview_hash",
    "require_admits",
    "resolve",
    "stored_shown",
]
