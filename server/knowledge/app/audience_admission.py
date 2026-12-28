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
from dataclasses import dataclass
from typing import Final

from server.auth import authz, reach, reader_identity, scim
from server.auth.context import current_auth
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.core.ch import sequential_reads
from server.core.diagnostics import private_work
from server.core.errors import BackendUnavailableError, BadConfigError, ValidationError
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
from server.knowledge.domain.audience_admission import GROUP_PREFIX, Binding, Enrolment
from server.knowledge.domain.document_access import fresh
from server.knowledge.domain.org_identity import (
    ORG_NAMESPACE,
    ORG_SOURCE_ID,
    as_declared,
    evidence_routes,
)
from server.knowledge.domain.refusal_text import shown
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import org_identity as org_store
from server.knowledge.store import presenters as presenter_store
from server.knowledge.store import source_access as access_store
from server.knowledge.store import sources as source_store
from server.settings import settings

# not a setting: the distinct access lists one dry run judges, past which it counts no copy
LISTS_MAX: Final = 5_000
_FIELD: Final = "audience_admission"
# A chat source's channel statuses that say the conversation is not private: a public
# channel, or a group conversation.
_NOT_PRIVATE: Final = frozenset({"channel_public", "not_a_channel"})
_MEMBER_STATES: Final[Mapping[str, ConversationState]] = {
    "ok": "private",
    "unread": "members_unread",
    "members_over_limit": "members_over_limit",
}


@dataclass(frozen=True, slots=True)
class Resolved:
    """The enrolments an update stores, and the state of each conversation they name."""

    enrolments: tuple[Enrolment, ...]
    conversations: Mapping[str, ConversationState]


@dataclass(frozen=True, slots=True)
class _Sent:
    bot: str
    group: str
    conversation: str
    host_enforced: bool
    accountable: str  # as sent, or the caller's handle


@dataclass(frozen=True, slots=True)
class _Group:
    # The verified addresses the group's evidence holds within the source's bound; None
    # when it holds none current, or more than a binding admits.
    members: tuple[str, ...] | None
    # How many; None when the group does not resolve.
    count: int | None


def require_admits(src: KnowledgeSource) -> None:
    """An enrolment belongs to a source whose copies are read per item (mirrored or
    observed), shared by its collection or assigned to a worker subject: a namespace-wide
    source is read by every reader of its collection, and a connected, crawl or source
    worker's own source through its owner."""
    if src.access not in (domain.MIRRORED_ACCESS, domain.OBSERVED_ACCESS):
        raise BadConfigError(
            "audience_admission applies to a source whose copies are read per item: a "
            "namespace-wide source is read by every reader of its collection",
            reason="audience_admission_source",
        )
    if not domain.is_assigned(src) and (
        src.credential_mode != "shared" or domain.is_worker_source(src)
    ):
        raise BadConfigError(
            "audience_admission applies to a shared source or one assigned to a worker subject",
            reason="audience_admission_source",
        )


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


def _sent(sent: Sequence[KnowledgeSourceAudienceEnrolment], caller: str) -> list[_Sent]:
    """Each binding sent, its shape checked: a conversation or `host_enforced`, never
    both, and an accountable person, the caller when none is named."""
    out: list[_Sent] = []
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
            out.append(_Sent(bot, group, b.conversation, b.host_enforced, accountable))
    return out


def _held(src: KnowledgeSource, b: _Sent) -> bool:
    """Whether the source holds `b` as sent, its accountable person as stored."""
    binding = Binding(b.group, b.conversation, b.host_enforced, b.accountable)
    return (b.bot, binding) in admission.pairs(src.audience_admission)


async def resolve(
    src: KnowledgeSource, sent: Sequence[KnowledgeSourceAudienceEnrolment]
) -> Resolved:
    """The enrolments `sent` stores on `src`, normalized (`admission.normalized`), with each
    conversation's state. An added binding's bot is an active bot of the source's org
    (422 `bot_unknown`), its accountable person an active Loom person of the org, stored
    by login handle (422 `binding_incomplete`), and its conversation one a private chat
    source of the collection holds and does not report public or a group conversation
    (422 `conversation_not_private`; `conversation_unverified` when no private chat
    source holds it). A binding the source holds as sent is not checked again."""
    bindings = _sent(sent, reader_identity.reader_subject(current_auth()))
    added = [b for b in bindings if not _held(src, b)]
    for bot in sorted({b.bot for b in added}):
        await _require_bot(src.org, bot)
    persons = await _accountable(src.org, {b.accountable for b in added})
    conversations = await conversation_states(src, {b.conversation for b in bindings} - {""})
    for b in added:
        if b.conversation and (refusal := conversations[b.conversation][1]):
            raise _conversation_refused(b.conversation, refusal)
    enrolments = admission.normalized(
        Enrolment(
            b.bot,
            (
                Binding(
                    b.group,
                    b.conversation,
                    b.host_enforced,
                    persons.get(b.accountable, b.accountable),
                ),
            ),
        )
        for b in bindings
    )
    return Resolved(enrolments, {c: state for c, (state, _) in conversations.items()})


async def _require_bot(org: str, name: str) -> None:
    row = await authz.bot_row(name)
    if row is None or row["org"] != org:
        raise ValidationError(
            f"no active bot {shown(name)} in the org", reason="bot_unknown", field=_FIELD
        )


async def _accountable(org: str, spellings: Iterable[str]) -> dict[str, str]:
    """Each of `spellings` -> the login handle of the active person it names: an account
    of the org with a verified address, none of whose addresses SCIM deactivated. Any
    other answers 422 `binding_incomplete`; a directory that cannot be read refuses."""
    out: dict[str, str] = {}
    for spelling in sorted(set(spellings)):
        identity = await reader_identity.resolve_reader(org, spelling)
        if (
            identity is None
            or not identity.emails
            or await scim.any_deactivated(sorted(identity.emails), org=org)
        ):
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
    with sequential_reads():
        chats = [
            s
            for s in await source_store.list_sources(src.org, src.namespace)
            if s.kind == "slack" and s.active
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
    for chat, entry in held:
        status = entry["status"] if entry is not None else ""
        private_source = domain.private_slack(chat)
        if (private_source and status in _NOT_PRIVATE) or (not private_source and status == "ok"):
            return "not_readable", "conversation_not_private"
    for chat, entry in held:
        if not domain.private_slack(chat):
            continue
        if entry is None or (entry["status"] == "ok" and not entry["acl_state"]):
            return "not_read_yet", ""
        if entry["status"] != "ok":
            return "not_readable", ""
        return _MEMBER_STATES.get(entry["acl_state"], "not_read_yet"), ""
    return "not_readable", "conversation_unverified"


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
    is counted without reading its members back."""
    if not request_work.mark_mirrored():
        raise BackendUnavailableError("the source's copies cannot be counted here")
    least = int(settings.knowledge_audience_admission_min_members)
    most = int(settings.knowledge_audience_admission_max_members)
    pairs = [(e.bot, b) for e in resolved.enrolments for b in e.bindings]
    mirror = await live_mirror(src.org, src.namespace)
    bound = source_access.membership_bound_s(src)
    with private_work():
        groups = await _groups(src, mirror, {b.group for _, b in pairs}, most, bound)
        members = {m for g in groups.values() for m in g.members or ()}
        people = sorted(members | {b.accountable for _, b in pairs})
        identities: dict[str, ReaderIdentity | None] = {}
        counted = await _counted(src, mirror, people, bound, identities)
        presenting = await _presenting(src, people, identities)
    previews = [
        _preview(bot, b, groups[b.group], counted, presenting, resolved, least, most)
        for bot, b in pairs
    ]
    return KnowledgeSourceAudienceAdmission(
        enrolments=stored_shown(resolved.enrolments),
        min_members=least,
        max_members=most,
        bindings=previews,
        bots=[await _bot_preview(src.org, e.bot) for e in resolved.enrolments],
        preview_sha256=preview_hash(src, resolved.enrolments),
    )


async def _groups(
    src: KnowledgeSource, mirror: str, groups: Iterable[str], most: int, bound_s: int
) -> dict[str, _Group]:
    """Each group audience of `groups` with the members the source's group evidence holds
    for its id within `bound_s`: the source's own memberships, or the org identity
    source's for a source that declares `group_evidence: org`, matched as a read matches
    them (`org_identity.evidence_routes`). A group with no current row does not resolve."""
    names = {g: g.removeprefix(GROUP_PREFIX) for g in groups}
    if not names or not mirror or bound_s <= 0:
        return {g: _Group(None, None) for g in names}
    key = (mirror, src.source_id)
    wanted = sorted({(*key, name) for name in names.values()})
    asked = wanted
    routes: dict[str, set[tuple[str, str, str]]] = {}
    evidence = src.group_evidence
    if evidence.org:
        authoritative = {key} if evidence.authoritative_directory else set()
        addresses = {t[2] for t in wanted if authoritative and "@" in t[2]}
        by_email = await org_store.groups_by_email(src.org, addresses) if addresses else {}
        routes = evidence_routes(wanted, authoritative, by_email)
        asked = sorted((ORG_NAMESPACE, ORG_SOURCE_ID, g) for g in routes)
    rows = await access_store.group_member_lists(src.org, asked, most=most)
    if evidence.org:
        rows = as_declared(rows, routes, [key])
    at = source_access.now()
    out: dict[str, _Group] = {}
    for group, name in names.items():
        current = [
            r
            for r in rows
            if (r["namespace"], r["source_id"], r["group"]) == (*key, name)
            and not r["deleted"]
            and fresh(r["read_at"], at, bound_s)
        ]
        if not current:
            out[group] = _Group(None, None)
            continue
        listed = sorted({str(m) for r in current for m in r["members"]})
        whole = all(int(r["n"]) <= most for r in current)
        count = len(listed) if whole else max(int(r["n"]) for r in current)
        out[group] = _Group(tuple(listed) if whole else None, count)
    return out


# Each distinct list of the source's copies, with how many copies hold it and whom of
# the people asked it admits; None when the lists were not counted.
_Counted = list[tuple[int, frozenset[str]]] | None


async def _counted(
    src: KnowledgeSource,
    mirror: str,
    people: Sequence[str],
    bound_s: int,
    identities: dict[str, ReaderIdentity | None],
) -> _Counted:
    if not mirror:
        return []
    rows = await access_store.distinct_lists(src.org, mirror, src.source_id, most=LISTS_MAX)
    if rows is None:
        return None
    lists: list[AccessList] = [from_json(str(r.get("access_json") or "")) for r in rows]
    counts = [int(r["n"]) for r in rows]
    admitted: list[frozenset[str]] | None
    if src.access == domain.OBSERVED_ACCESS:
        admitted = await _observed_admitted(src, mirror, lists, people, identities)
    else:
        admitted = await item_check.lists_admitting(
            src.org,
            (mirror, src.source_id),
            lists,
            people,
            evidence=src.group_evidence,
            bound_s=bound_s,
            identities=identities,
        )
    if admitted is None:
        return None
    return list(zip(counts, admitted, strict=True))


async def _spellings(
    org: str, people: Sequence[str], identities: dict[str, ReaderIdentity | None]
) -> dict[str, list[str]]:
    """Each of `people` -> the spellings their presenter rows and sets name them by; none
    for a person not resolved to one account."""
    if missing := [p for p in people if p not in identities]:
        identities.update(await reader_identity.resolve_readers(org, missing))
    return {
        p: source_access.person_spellings(r.subject) if (r := identities.get(p)) else []
        for p in people
    }


async def _observed_admitted(
    src: KnowledgeSource,
    mirror: str,
    lists: Sequence[AccessList],
    people: Sequence[str],
    identities: dict[str, ReaderIdentity | None],
) -> list[frozenset[str]]:
    """For each observed list, which of `people` it admits: a person its presenter set
    names who presents with a fresh listing, as a read admits an observed copy."""
    spellings = await _spellings(src.org, people, identities)
    fresh_presenters = await _fresh_presenters(src)
    sets = await presenter_store.sets_holding(
        src.org,
        mirror,
        {a.presenters for a in lists if a.presenters},
        {s for named in spellings.values() for s in named},
    )
    out: list[frozenset[str]] = []
    for access in lists:
        named = sets.get(access.presenters, set()) if access.presenters else set()
        out.append(
            frozenset(
                p
                for p in people
                if named.intersection(spellings[p]) and fresh_presenters.intersection(spellings[p])
            )
        )
    return out


async def _fresh_presenters(src: KnowledgeSource) -> set[str]:
    """The spellings of every person who presents to the observed `src` with a fresh
    listing."""
    rows = await presenter_store.source_rows(src.org, src.source_id)
    bound = int(settings.knowledge_source_acl_stale_seconds)
    at = source_access.now()
    return {
        s
        for r in rows
        if observed.fresh(r, bound, at)
        for s in source_access.person_spellings(r.person)
    }


# Of an observed source, the people of those asked who present with a fresh listing; None
# for another source.
_Presenting = frozenset[str] | None


async def _presenting(
    src: KnowledgeSource, people: Sequence[str], identities: dict[str, ReaderIdentity | None]
) -> _Presenting:
    if src.access != domain.OBSERVED_ACCESS:
        return None
    spellings = await _spellings(src.org, people, identities)
    fresh_presenters = await _fresh_presenters(src)
    return frozenset(p for p in people if fresh_presenters.intersection(spellings[p]))


def _preview(
    bot: str,
    binding: Binding,
    group: _Group,
    counted: _Counted,
    presenting: _Presenting,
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
    accountable = binding.accountable
    items = items_members = items_accountable = items_admitted = None
    if counted is None:
        warnings.append("items_uncounted")
    else:
        items = sum(n for n, _ in counted)
        items_accountable = sum(n for n, admitted in counted if accountable in admitted)
        if members is not None:
            everyone = set(members)
            items_members = sum(n for n, admitted in counted if everyone <= admitted)
            both = sum(n for n, admitted in counted if everyone | {accountable} <= admitted)
            if both < items_members:
                warnings.append("accountable_reads_fewer")
            items_admitted = both if within else 0
        else:
            items_admitted = 0
    members_presenting = accountable_presenting = None
    if presenting is not None:
        accountable_presenting = accountable in presenting
        if not accountable_presenting:
            warnings.append("accountable_not_presenting")
        if members is not None:
            members_presenting = sum(m in presenting for m in members)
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
        items=items,
        items_admitted=items_admitted,
        items_members=items_members,
        items_accountable=items_accountable,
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
    "answer",
    "conversation_states",
    "dry_run",
    "preview_hash",
    "require_admits",
    "resolve",
    "stored_shown",
]
