"""`erasure.speaker_preview`: where one person's words are in the meetings and chats of
the namespaces an admin names, and what an erasure of them would change
(docs/architecture/speaker-erasure.md).

Each page of a namespace block hands its rows of the preview record to one writer
(`speaker_items.PreviewWriter`), which inserts them before the answer: what it listed,
under the answer's `preview_id`, as addresses, revisions, name, turn and run hashes and
decision keys, never text. A confirmation reads the record, so its request carries only
the admin's edits. The audit row holds hashed identifiers. One deadline bounds the whole
call: no namespace block starts after it, and a namespace not searched is answered in
`unchecked_namespaces`, never dropped. Blocks run PREVIEW_CONCURRENCY at a time, each over
pages of PAGE documents. A block holds one page, the documents its answer lists (at most
MAX_PREVIEW_DOCUMENTS live and as many deleted) and one entry per decision found, cut to
MAX_DECISIONS_LISTED of each kind for the answer; the writer holds at most one insert.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from server.auth import authz
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.core.background import bounded_gather
from server.core.datetimes import naive_utc_now
from server.core.errors import AuthInsufficientError, HoldsUnreadableError, ValidationError
from server.core.listed_names import quoted_name
from server.core.naming import RESERVED_REFUSED, is_reserved_name
from server.erasure.api.models_speaker import (
    ErasureSpeakerPreviewInput,
    ErasureSpeakerPreviewOutput,
    MatchBasis,
    SpeakerHeld,
    SpeakerNameSuggestion,
    SpeakerNamingDecision,
    SpeakerPreviewDocument,
    SpeakerPreviewNamespace,
    SpeakerQuotingDecision,
    SpeakerResolved,
    SpeakerSuggestionSource,
    SpeakerTitle,
    SpeakerUnchecked,
)
from server.erasure.app.speaker_authz import across_namespaces, admits_org_wide, org_wide_view
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import (
    SPEAKER_KINDS,
    label_hashes,
    person_hash,
    text_names_person,
    title_token_sequences,
)
from server.erasure.domain.scopes import MAX_PREVIEW_DOCUMENTS, MAX_SPEAKER_NAMESPACES
from server.erasure.store import speaker_items
from server.erasure.store.speaker_items import Item, dumps, key_text
from server.knowledge.app import legal_holds
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.discussion import normalize_name
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable, hold_label
from server.knowledge.domain.sources import json_object
from server.memory.app import speaker_decisions
from server.memory.app.speaker_decisions import FoundDecision
from server.memory.domain.lineage import MemoryKey, item_type_of
from server.operations.base import Role
from server.settings import settings

PAGE = 20  # not a setting: documents held in memory at once by one block
MAX_TITLES = 200  # not a setting: titles listed per namespace
MAX_DECISIONS_LISTED = 500  # not a setting: quoting and naming decisions listed, each
PREVIEW_CONCURRENCY = 4  # not a setting: namespace blocks at once (~25 MB each)
PREVIEW_DEADLINE_S = 20.0  # not a setting: no block starts after it
PENDING_SCAN = 2000  # not a setting: unmapped heads a names preview reads per namespace
LABEL_SCAN = 500  # not a setting: speaker labels a suggestion reads per unchecked source
_SLACK_ITEMS = ("slack_thread", "slack_channel_day")
_STORE_NAMES = {"recording": "Zoom", "slack": "Slack", "gdrive": "Google Drive"}
_ORG_TOO_LARGE = (
    "This organization has more namespaces than erasure_preview_org_max_namespaces allows in "
    "one person preview. Preview named namespaces (namespace.list lists them), 500 at a time, "
    "or ask a platform admin to raise the setting."
)
_HOLDS_UNREAD = "Loom couldn't read this namespace's legal holds; preview again in a moment."


async def handle_erasure_speaker_preview(
    input: ErasureSpeakerPreviewInput,
) -> ErasureSpeakerPreviewOutput:
    return await speaker_preview(input, caller=auth_context.current_auth())


def _needs_admin(ns: str) -> AuthInsufficientError:
    return AuthInsufficientError(f"Previewing an erasure needs admin on {quoted_name(ns)}.")


async def _authorized_namespaces(
    input: ErasureSpeakerPreviewInput, caller: AuthInfo | None
) -> tuple[list[str], list[str]]:
    """(the namespaces searched, those of `["*"]` past MAX_SPEAKER_NAMESPACES), both
    sorted. An org admin admitted by the org-wide view alone is refused a named
    restricted namespace hidden from it, a repository its reach does not cover, or a
    collection it may not read, with the text of a missing grant; under `["*"]` such
    namespaces are left out, and are not counted: S0 reads the caller's org-wide view, one
    row past `erasure_preview_org_max_namespaces`, and more rows refuse the preview 422
    `preview_org_too_large`, naming and counting none of them."""
    org, named = input.org, sorted(set(input.namespaces))
    star = named == ["*"]
    if not star and any(is_reserved_name(ns) for ns in named):
        raise AuthInsufficientError(f"{RESERVED_REFUSED}: no speaker erasure names one")
    view_needed = False
    if caller is not None:
        if star or len(named) > 1:
            if not authz.org_wide_admin(caller, org):
                raise AuthInsufficientError(across_namespaces(org))
            view_needed = True
        elif not await authz.row_in_scope(org, named[0], Role.ADMIN):
            if not authz.org_wide_admin(caller, org):
                raise _needs_admin(named[0])
            view_needed = True
    view = await org_wide_view(caller, org) if caller is not None and view_needed else None
    if view_needed and not star:
        for ns in named:
            if view is None or not admits_org_wide(ns, view):
                raise _needs_admin(ns)
    if not star:
        return named, []
    scope = await auth_context.every_namespace_scope(org)
    if (view_needed and view is None) or not scope.accessible:
        raise AuthInsufficientError(
            f"cannot preview {quoted_name(org)}: namespace classification unavailable"
        )
    cap = settings.erasure_preview_org_max_namespaces
    found = await docs.discussion_namespaces(
        org, limit=cap + 1, where=scope.where, params=scope.params
    )
    if len(found) > cap:
        raise ValidationError(_ORG_TOO_LARGE, reason="preview_org_too_large")
    if view is not None:
        found = [ns for ns in found if admits_org_wide(ns, view)]
    return found[:MAX_SPEAKER_NAMESPACES], found[MAX_SPEAKER_NAMESPACES:]


def _check_named(input: ErasureSpeakerPreviewInput, searched: Sequence[str]) -> None:
    named = set(input.selection) | set(input.earlier) | set(input.earlier_revisions)
    if named - set(searched):
        raise ValidationError("selection names a namespace the preview does not search")


@dataclass(frozen=True, slots=True)
class _Triage:
    full: frozenset[str]  # namespaces that get a full block
    counts: Mapping[str, Mapping[str, Mapping[str, int]]]  # S3m
    titles: Mapping[str, Sequence[docs.TitleHit]]  # S5m


async def _triage(
    input: ErasureSpeakerPreviewInput, namespaces: Sequence[str], person: sm.ClearPerson
) -> _Triage:
    """Three statements over every namespace: which may hold the person's turns (S1m),
    what cannot be checked (S3m), and which titles may name them (S5m)."""
    org = input.org
    matching = await docs.namespaces_matching(
        org, namespaces, person.speaker_keys(), limit=MAX_SPEAKER_NAMESPACES
    )
    counts = await docs.unchecked_counts_org(org, namespaces)
    needles = title_token_sequences(person.names, person.emails)
    titles = await docs.titles_naming_org(org, namespaces, needles, limit_by=MAX_TITLES)
    full = set(matching)
    for named in (input.selection, input.earlier, input.earlier_revisions):
        # A namespace whose map names no document compares nothing: it stays light.
        full |= {ns for ns, by_uri in named.items() if by_uri}
    if person.names:
        full |= {
            ns
            for ns, by_tag in counts.items()
            if any(c.get("no_map", 0) + c.get("no_turns", 0) for c in by_tag.values())
        }
    return _Triage(frozenset(full) & frozenset(namespaces), counts, titles)


@dataclass(frozen=True, slots=True)
class _Ctx:
    """What every namespace block of one preview shares."""

    input: ErasureSpeakerPreviewInput
    person: sm.ClearPerson
    needles: frozenset[tuple[str, ...]]  # the person's title token sequences
    given: list[tuple[str, ...]]  # what a similar label is compared with
    srcs: docs.SpeakerSources
    triage: _Triage
    may_admin: Callable[[str], Awaitable[bool]]
    record: speaker_items.PreviewWriter


async def speaker_preview(
    input: ErasureSpeakerPreviewInput,
    *,
    caller: AuthInfo | None,
    clock: Callable[[], float] = time.monotonic,
) -> ErasureSpeakerPreviewOutput:
    namespaces, past_cap = await _authorized_namespaces(input, caller)
    _check_named(input, namespaces)
    ids = input.identifiers
    person = sm.ClearPerson.of(ids.emails, ids.slack_user_ids, ids.speaker_names)
    deadline = clock() + PREVIEW_DEADLINE_S
    preview_id = str(uuid.uuid4())
    record = speaker_items.PreviewWriter(input.org, preview_id)
    srcs = await docs.sources_of(input.org, namespaces)
    slack = await docs.resolve_slack_org(srcs, sorted(person.emails))
    triage = await _triage(input, namespaces, person.with_slack(slack.all_resolved()))
    ctx = _Ctx(
        input=input,
        person=person,
        needles=title_token_sequences(person.names, person.emails),
        given=sm.given_tokens(sorted(person.names), sorted(person.emails)),
        srcs=srcs,
        triage=triage,
        may_admin=_admin_check(input.org, namespaces),
        record=record,
    )

    async def one(ns: str) -> SpeakerPreviewNamespace | None:
        if clock() > deadline:
            return None
        found, missed = slack.of_namespace(ns)
        resolved = [
            SpeakerResolved(email=f.email, workspace=f.workspace, member_ids=list(f.member_ids))
            for f in found
        ]
        person_ns = person.with_slack(m for f in found for m in f.member_ids)
        rows: list[Item] = []
        if ns not in triage.full:
            block = await _light_block(ctx, ns, missed, resolved)
        else:
            try:
                held = await legal_holds.held_set(input.org, ns)
                block, rows = await _namespace_block(ctx, ns, person_ns, held, missed, resolved)
            except HoldsUnreadable as e:
                # The hold set, or a page's source tags (`held_documents`): never list a
                # held document as erasable.
                raise HoldsUnreadableError(_HOLDS_UNREAD) from e
            except docs.OwedHeadsTooMany:
                return None
        await record.add([*rows, record.marker(ns)])
        return block

    blocks = await bounded_gather(PREVIEW_CONCURRENCY, [one(ns) for ns in namespaces])
    await record.close()
    answered = [b for b in blocks if b is not None]
    unchecked_ns = sorted(
        {ns for ns, b in zip(namespaces, blocks, strict=True) if b is None} | set(past_cap)
    )
    matched = any(b.documents for b in answered)
    return ErasureSpeakerPreviewOutput(
        namespaces=answered,
        preview_id=preview_id,
        preview_sha256=_preview_hash(input.org, answered),
        leads_with_unchecked=not matched
        and (any(b.unchecked for b in answered) or bool(unchecked_ns)),
        as_of=naive_utc_now(),
        truncated=any(b.documents_more for b in answered) or bool(unchecked_ns),
        unchecked_namespaces=unchecked_ns,
    )


def _preview_hash(org: str, blocks: Sequence[SpeakerPreviewNamespace]) -> str:
    return sm.preview_sha256(
        {
            b.namespace: sm.preview_namespace_sha256(
                {d.source_uri: label_hashes(org, d.selected_names) for d in b.documents},
                {d.source_uri: d.turn_sha256s for d in b.documents if d.selected_names},
            )
            for b in blocks
        }
    )


def _admin_check(org: str, authorized: Sequence[str]) -> Callable[[str], Awaitable[bool]]:
    """Whether the caller administers a decision's namespace: a namespace the preview
    authorized, else its gate's answer, asked once a namespace."""
    known: dict[str, bool] = dict.fromkeys(authorized, True)

    async def may(ns: str) -> bool:
        if ns not in known:
            known[ns] = await authz.row_in_scope(org, ns, Role.ADMIN, hides_answer=False)
        return known[ns]

    return may


# ============================================================
# One namespace
# ============================================================


@dataclass
class _Derived:
    """A decision the block found: its key, whether it quotes the person on any page, the
    documents it was found from, and whether its namespace is outside the caller's reach."""

    key: MemoryKey
    quoting: bool
    sources: set[str]
    outside: bool


@dataclass
class _Block:
    """One namespace block's lists as its pages fill them."""

    documents: list[SpeakerPreviewDocument] = field(default_factory=list)
    derived: dict[str, _Derived] = field(default_factory=dict)  # memory id ->
    more: int = 0
    held: list[SpeakerHeld] = field(default_factory=list)
    quoting: dict[str, SpeakerQuotingDecision] = field(default_factory=dict)
    naming: dict[str, SpeakerNamingDecision] = field(default_factory=dict)
    outside: set[str] = field(default_factory=set)
    mentions: int = 0
    labels_seen: set[str] = field(default_factory=set)  # normalized, of email or Slack matches
    change_docs: dict[str, sm.ChangeDoc] = field(default_factory=dict)
    live_listed: int = 0
    gone_listed: int = 0


async def _matching(org: str, ns: str, keys: list[str], *, deleted: bool) -> tuple[set[str], int]:
    """S1 (S1d with `deleted`) read one past MAX_PREVIEW_DOCUMENTS, and how many heads it
    holds in all: counted (S1c) only when the read is full, and never fewer than were
    read, since heads deleted between the two statements leave the count lower."""
    read = docs.deleted_candidate_uris if deleted else docs.candidate_uris
    uris = await read(org, ns, keys, limit=MAX_PREVIEW_DOCUMENTS + 1)
    if len(uris) <= MAX_PREVIEW_DOCUMENTS:
        return set(uris), len(uris)
    return set(uris), max(len(uris), await docs.candidate_count(org, ns, keys, deleted=deleted))


async def _candidates(
    ctx: _Ctx, ns: str, person: sm.ClearPerson
) -> tuple[list[str], list[str], int, bool]:
    """(live addresses, deleted addresses, matches past the cap, whether the unmapped
    heads were cut): S1 and S1d, the heads ClickHouse is still owed, and with names the
    heads no map places (S2). The heads past the cap are S1's and S1d's unread rows plus
    what the lists hold past it; an owed head is compared with the rows read."""
    org, keys = ctx.input.org, person.speaker_keys()
    owed = await docs.owed_heads(org, ns)
    live, live_total = await _matching(org, ns, keys, deleted=False)
    gone, gone_total = await _matching(org, ns, keys, deleted=True)
    unread = live_total - len(live) + gone_total - len(gone)
    for h in owed:
        if sm.key_basis(person, h.keys):
            (gone if h.deleted else live).add(h.source_uri)
            (live if h.deleted else gone).discard(h.source_uri)
    live_list, gone_list = sorted(live), sorted(gone - live)
    more = (
        unread
        + max(0, len(live_list) - MAX_PREVIEW_DOCUMENTS)
        + max(0, len(gone_list) - MAX_PREVIEW_DOCUMENTS)
    )
    live_list, gone_list = live_list[:MAX_PREVIEW_DOCUMENTS], gone_list[:MAX_PREVIEW_DOCUMENTS]
    cut = False
    if person.names:
        pending = await docs.pending_uris(org, ns, limit=PENDING_SCAN + 1)
        cut = len(pending) > PENDING_SCAN
        seen = set(live_list) | set(gone_list)
        for p in pending[:PENDING_SCAN]:
            if p.source_uri not in seen:
                (gone_list if p.deleted else live_list).append(p.source_uri)
    return live_list, gone_list, more, cut


async def _namespace_block(
    ctx: _Ctx,
    ns: str,
    person: sm.ClearPerson,
    held: HeldSet,
    missed: Sequence[docs.SlackMiss],
    resolved: list[SpeakerResolved],
) -> tuple[SpeakerPreviewNamespace, list[Item]]:
    """The namespace's answer, and its rows of the preview record its pages did not write:
    the decisions found, whose state needs the whole block."""
    live, gone, more, cut = await _candidates(ctx, ns, person)
    block = _Block(more=more)
    for deleted, uris in ((False, live), (True, gone)):
        for start in range(0, len(uris), PAGE):
            await _page(ctx, ns, person, held, block, uris[start : start + PAGE], deleted=deleted)
    unchecked = _unchecked(ctx, ns, person, missed, pending_cut=cut)
    suggestions = await _suggestions(ctx, ns, person, block.labels_seen, unchecked)
    quoting = sorted(block.quoting.values(), key=lambda d: (d.namespace, d.memory_key))
    naming = sorted(block.naming.values(), key=lambda d: (d.namespace, d.memory_id))
    quoting, naming = quoting[:MAX_DECISIONS_LISTED], naming[:MAX_DECISIONS_LISTED]
    titles = await _titles(ctx, ns, suggestions, {d.memory_id for d in block.quoting.values()})
    answer = SpeakerPreviewNamespace(
        namespace=ns,
        documents=block.documents,
        documents_more=block.more,
        unchecked=unchecked,
        resolved=resolved,
        name_suggestions=suggestions,
        titles_naming=titles,
        held=block.held,
        decisions_quoting=quoting,
        decisions_naming=naming,
        decisions_outside_scope=len(block.outside),
        mentions=block.mentions,
        changes=await _changes(ctx, ns, block.change_docs),
    )
    listed = {d.memory_id for d in quoting} | {d.memory_id for d in naming}
    return answer, _derived_rows(ns, block, listed)


def _derived_rows(ns: str, block: _Block, listed: set[str]) -> list[Item]:
    """One preview_derived row per decision the block found: listed, counted past its cap,
    or counted outside the caller's reach, with the documents it was found from."""
    rows: list[Item] = []
    for mid, f in sorted(block.derived.items()):
        state = "outside" if f.outside else "listed" if mid in listed else "past_cap"
        value = {
            "kind": "decision",
            "basis": "quotes" if f.quoting else "names",
            "state": state,
            "namespace": f.key[0],
            "source_keys": sorted(f.sources),
        }
        rows.append((speaker_items.PREVIEW_DERIVED, ns, key_text(f.key), dumps(value)))
    return rows


@dataclass
class _PageFacts:
    """What the decisions of one page are judged by, and the page's rows of the preview
    record, written at its end; dropped with the page."""

    rows: list[Item] = field(default_factory=list)
    runs: dict[str, set[tuple[str, ...]]] = field(default_factory=dict)
    labels: dict[str, frozenset[str]] = field(default_factory=dict)
    turn_ids: dict[str, tuple[int, frozenset[int]]] = field(default_factory=dict)


async def _page(
    ctx: _Ctx,
    ns: str,
    person: sm.ClearPerson,
    held: HeldSet,
    block: _Block,
    uris: Sequence[str],
    *,
    deleted: bool,
) -> None:
    """One page of documents: each matched one listed, then the decisions mined from
    the page that quote or name the person. Nothing of the page outlives it but the
    listed facts."""
    org = ctx.input.org
    loaded = await (docs.load_deleted if deleted else docs.load_current)(org, ns, uris)
    on_hold = (
        await legal_holds.held_documents(org, ns, list(loaded), held=held)
        if not held.empty()
        else {}
    )
    facts = _PageFacts()
    for uri, d in loaded.items():
        _take(ctx, ns, person, block, facts, d, on_hold.get(uri, ()), deleted=deleted)
    if facts.runs:
        found = await speaker_decisions.find_decisions(
            org,
            ns,
            facts.runs,
            person_labels=facts.labels,
            person_turn_ids=facts.turn_ids,
            needles=ctx.needles,
            include_naming=True,
        )
        await _keep_decisions(ctx, block, found)
    await ctx.record.add(facts.rows)


def _take(
    ctx: _Ctx,
    ns: str,
    person: sm.ClearPerson,
    block: _Block,
    facts: _PageFacts,
    d: docs.LoadedDoc,
    hold_nos: Sequence[int],
    *,
    deleted: bool,
) -> None:
    """List one loaded document when the person is in it, and keep what its decisions
    and the change lines are judged by."""
    m_all = sm.match_turn_map(person, d.turn_map, d.text, selected=None)
    if not m_all.basis:
        return
    if (block.gone_listed if deleted else block.live_listed) >= MAX_PREVIEW_DOCUMENTS:
        block.more += 1
        return
    chosen = ctx.input.selection.get(ns, {}).get(d.source_uri)
    m, names = m_all, list(m_all.labels)
    if chosen is not None:
        # The selection narrows the document to the matched labels it names; a name it
        # names that does not occur here selects nothing.
        keys = frozenset(person.selection_key(c) for c in chosen)
        m = sm.match_turn_map(person, d.turn_map, d.text, selected=keys)
        names = [n for n in m_all.labels if person.selection_key(n) in keys]
    holds = [hold_label(n) for n in hold_nos]
    block.documents.append(_document(d, m_all, m, names, holds, deleted=deleted))
    if deleted:
        block.gone_listed += 1
    else:
        block.live_listed += 1
    if holds:
        block.held.append(SpeakerHeld(source_uri=d.source_uri, hold_ids=holds))
    if m_all.basis in ("email", "slack_id"):
        block.labels_seen.update(normalize_name(label) for label in m_all.labels)
    bodies = {t.turn_id: sm.turn_body(d.text, t) for t in d.turn_map.turns}
    said = [bodies[i] for i in m.turn_ids]
    org = ctx.input.org
    value = {
        "rev": d.row.revision,
        "deleted": deleted,
        "held": bool(holds),
        "matched": label_hashes(org, m_all.labels),
        "turns": [{"hash": h} for h in m.turn_hashes],
    }
    facts.rows.append((speaker_items.PREVIEW_DOC, ns, d.source_uri, dumps(value)))
    runs = facts.runs[d.source_uri] = sm.quote_runs(said)
    if runs:
        # A row of its own: no confirmation reads them, and they outweigh the rest.
        runs_value = dumps({"runs": sorted(sm.quote_run_hashes(org, runs))})
        facts.rows.append((speaker_items.PREVIEW_RUNS, ns, d.source_uri, runs_value))
    facts.labels[d.source_uri] = frozenset(person.selection_key(n) for n in names)
    facts.turn_ids[d.source_uri] = (d.row.revision, frozenset(m.turn_ids))
    matched = frozenset(m_all.turn_ids)
    block.mentions += sm.mention_count(d.turn_map, d.text, matched, ctx.needles)
    block.change_docs[d.source_uri] = sm.ChangeDoc(
        title=d.row.title,
        kind=d.turn_map.kind,
        revision=d.row.revision,
        labels={
            sm.turn_sha256(t.speaker, bodies[t.turn_id]): normalize_name(t.speaker)
            for t in d.turn_map.turns
            if t.turn_id in matched
        },
        selected=frozenset(m.turn_hashes),
    )


def _document(
    d: docs.LoadedDoc,
    m_all: sm.DocMatch,
    m: sm.DocMatch,
    names: list[str],
    holds: list[str],
    *,
    deleted: bool,
) -> SpeakerPreviewDocument:
    return SpeakerPreviewDocument(
        source_uri=d.source_uri,
        title=d.row.title,
        item_time=d.item_time,
        item_type=d.item_type,
        source_name=d.source_name,
        revision=d.row.revision,
        matched_names=list(m_all.labels),
        selected_names=names,
        match_basis=cast(MatchBasis, m_all.basis),  # a document with no basis is never listed
        turns=len(m.turn_ids),
        turn_sha256s=list(m.turn_hashes),
        participant_only=not m_all.turn_ids,
        on_hold=bool(holds),
        hold_ids=holds,
        deleted=deleted,
        deleted_at=d.row.superseded_at if deleted else None,
    )


async def _keep_decisions(ctx: _Ctx, block: _Block, found: Sequence[FoundDecision]) -> None:
    """List the decisions in namespaces the caller administers, one that quotes the person
    on any page as quoting only; count the others."""
    for f in found:
        ns = f.key[0]
        seen = block.derived.get(f.memory_id)
        if seen is None:
            seen = block.derived[f.memory_id] = _Derived(f.key, False, set(), False)
        seen.quoting |= f.quoting
        if f.source_uri:
            seen.sources.add(f.source_uri)
        if not await ctx.may_admin(ns):
            seen.outside = True
            block.outside.add(f.memory_id)
        elif f.quoting:
            block.naming.pop(f.memory_id, None)
            block.quoting.setdefault(
                f.memory_id,
                SpeakerQuotingDecision(
                    memory_id=f.memory_id,
                    namespace=ns,
                    memory_key=f.key[4],
                    outcome=f.outcome,
                    frozen=bool(f.frozen_by),
                    frozen_by=f.frozen_by,
                    source_uri=f.source_uri,
                ),
            )
        elif f.naming and f.memory_id not in block.quoting:
            block.naming.setdefault(
                f.memory_id,
                SpeakerNamingDecision(memory_id=f.memory_id, namespace=ns, outcome=f.outcome),
            )


async def _changes(ctx: _Ctx, ns: str, now: Mapping[str, sm.ChangeDoc]) -> list[str]:
    earlier = ctx.input.earlier.get(ns, {})
    revisions = ctx.input.earlier_revisions.get(ns, {})
    if not earlier and not revisions:
        return []
    lost = sorted((set(earlier) | set(revisions)) - set(now))
    gone: dict[str, sm.GoneDoc | None] = dict.fromkeys(lost)
    for uri, h in (await docs.heads_of(ctx.input.org, ns, lost)).items():
        gone[uri] = sm.GoneDoc(h.title, h.revision, h.item_time, h.deleted)
    return sm.change_lines(earlier, revisions, now, gone)


# ============================================================
# What could not be checked
# ============================================================


def _plural(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _source_label(ctx: _Ctx, ns: str, name: str) -> str:
    shown = name or "Uploads"
    store = _STORE_NAMES.get(ctx.srcs.kinds.get((ns, name), ""))
    return f"{shown} ({store})" if store else shown


def _masked(email: str) -> str:
    local, _, domain = email.partition("@")
    return f"{local[:1]}…@{domain}" if domain else "…"


def _unchecked(
    ctx: _Ctx,
    ns: str,
    person: sm.ClearPerson,
    missed: Sequence[docs.SlackMiss],
    *,
    pending_cut: bool = False,
) -> list[SpeakerUnchecked]:
    """What the identifiers given could not check in the namespace, per source, from
    S3m's counts; a mirrored Drive source, and a source assigned to a worker whose copies
    live in the mirror, is always one line with no count."""
    out: list[SpeakerUnchecked] = []
    by_tag = ctx.triage.counts.get(ns, {})
    keyed = bool(person.emails or person.slack_ids)
    for tag, c in sorted(by_tag.items()):
        name = tag.removeprefix("source:")
        label = _source_label(ctx, ns, name)
        if person.emails and (n := c.get("no_emails", 0)):
            out.append(_no_emails(ctx, ns, name, label, n))
        if (keyed or pending_cut) and (c.get("no_map", 0) + c.get("no_participants", 0)):
            out.append(_no_participants(ctx, ns, name, label, c))
        if keyed and (n := c.get("names_only", 0)):
            out.append(
                SpeakerUnchecked(
                    source_name=name,
                    documents=n,
                    reason="names_only",
                    hint=f"{label}: {_plural(n, 'Meet export carries', 'Meet exports carry')} "
                    "names only. Add the name as it appears in them to search them.",
                )
            )
    out.extend(_slack_lines(ctx, ns, person, missed))
    out.extend(_mirrored_lines(ctx, ns))
    return out


def _scope_missing(ctx: _Ctx, ns: str, name: str) -> bool:
    return (ns, name) in ctx.srcs.participants_unavailable


def _no_participants(
    ctx: _Ctx, ns: str, name: str, label: str, c: Mapping[str, int]
) -> SpeakerUnchecked:
    """A Zoom credential without the participants scope stores no participant list, so
    its transcripts land here rather than under no_participant_emails; a head with no
    map yet is waiting for its turn times."""
    n, pending = c.get("no_map", 0) + c.get("no_participants", 0), c.get("no_map", 0)
    if not _scope_missing(ctx, ns, name):
        why = "(the store no longer had it, or turn times are still being added)"
    elif pending:
        why = "(the app lacks the participants scope, or turn times are still being added)"
    else:
        why = "because the app lacks the participants scope"
    return SpeakerUnchecked(
        source_name=name,
        documents=n,
        reason="no_participants_stored",
        hint=f"{label}: {_plural(n, 'transcript has', 'transcripts have')} no participant "
        f"list {why}. Add the name as it appears in transcripts to search them.",
    )


def _no_emails(ctx: _Ctx, ns: str, name: str, label: str, n: int) -> SpeakerUnchecked:
    why = " because the app lacks the participants scope" if _scope_missing(ctx, ns, name) else ""
    return SpeakerUnchecked(
        source_name=name,
        documents=n,
        reason="no_participant_emails",
        hint=f"{label}: {_plural(n, 'transcript has', 'transcripts have')} no attendee emails"
        f"{why}. Add the name as it appears in transcripts, or pick one Loom suggests, to "
        "search them.",
    )


def _slack_lines(
    ctx: _Ctx, ns: str, person: sm.ClearPerson, missed: Sequence[docs.SlackMiss]
) -> list[SpeakerUnchecked]:
    out: list[SpeakerUnchecked] = []
    by_tag = ctx.triage.counts.get(ns, {})
    first = _masked(min(person.emails)) if person.emails else "the email"
    for miss in missed:
        n = by_tag.get(f"source:{miss.source_name}", {}).get("chat", 0)
        if not n:
            continue
        label = f"{miss.source_name} (Slack)"
        if miss.reason == "slack_email_scope_missing":
            hint = (
                f"{label}: the Slack app may not read emails (users:read.email), so {first} was "
                "not resolved to a member. Add the Slack member id, or the name as Slack shows it."
            )
        else:
            hint = (
                f"{label}: Slack did not answer the email lookup. Preview again, or add the "
                "Slack member id."
            )
        out.append(
            SpeakerUnchecked(
                source_name=miss.source_name, documents=n, reason=miss.reason, hint=hint
            )
        )
    return out


def _mirrored_lines(ctx: _Ctx, ns: str) -> list[SpeakerUnchecked]:
    drive = [
        SpeakerUnchecked(
            source_name=name,
            documents=None,
            reason="mirrored_source",
            hint=f"{name} (Google Drive, shared per file): Loom keeps this source's files apart "
            "for the people each file is shared with, so the preview does not search the Meet "
            "exports it may hold and a speaker erasure does not change them. Later syncs of it "
            "drop this person's turns. Erasing the namespace removes its copies.",
        )
        for name in ctx.srcs.mirrored.get(ns, ())
    ]
    # A worker's upload carries no turns to drop: its later uploads are stored as sent.
    assigned = [
        SpeakerUnchecked(
            source_name=name,
            documents=None,
            reason="mirrored_source",
            hint=f"{name} (synced by a worker, read per document): Loom keeps this source's "
            "copies apart for the people each copy's access list names, so the preview does "
            "not search them, and a speaker erasure changes neither them nor the worker's "
            "later uploads. Removing the source or erasing the namespace removes its copies.",
        )
        for name in ctx.srcs.assigned_mirrored.get(ns, ())
    ]
    return [*drive, *assigned]


# ============================================================
# Names the person may appear under, and titles that name them
# ============================================================


async def _suggestions(
    ctx: _Ctx,
    ns: str,
    person: sm.ClearPerson,
    labels_seen: set[str],
    unchecked: Sequence[SpeakerUnchecked],
) -> list[SpeakerNameSuggestion]:
    """Labels the person's email or Slack matches carry that the names given lack, and
    labels of unchecked sources that resemble the person; each with its item count per
    source and a sample turn. A suggestion matches nothing until it is added as a name."""
    org = ctx.input.org
    candidates = {k for k in labels_seen if k not in person.names}
    names = sorted({u.source_name for u in unchecked if u.documents})
    if names:
        for key in await docs.top_labels(org, ns, source_names=names, per_source=LABEL_SCAN):
            label = key.removeprefix("name:")
            if label not in person.names and sm.resembles(label, ctx.given):
                candidates.add(label)
    if not candidates:
        return []
    counted = await docs.label_counts(org, ns, sorted(f"name:{c}" for c in candidates))
    by_label: dict[str, list[docs.LabelCount]] = {}
    for row in counted:
        by_label.setdefault(row.label.removeprefix("name:"), []).append(row)
    ranked = sorted(by_label.items(), key=lambda kv: (-sum(r.items for r in kv[1]), kv[0]))
    ranked = ranked[: sm.MAX_SUGGESTIONS]
    samples = await _samples(org, ns, {label: rows[0] for label, rows in ranked})
    return [
        SpeakerNameSuggestion(
            label=samples.get(label, (label, ""))[0],
            sources=[
                SpeakerSuggestionSource(name=r.source_tag.removeprefix("source:"), items=r.items)
                for r in sorted(rows, key=lambda r: (-r.items, r.source_tag))
            ],
            sample_turn=samples.get(label, ("", ""))[1],
        )
        for label, rows in ranked
    ]


async def _samples(
    org: str, ns: str, picked: Mapping[str, docs.LabelCount]
) -> dict[str, tuple[str, str]]:
    """normalized label -> (the label as a turn writes it, that turn's first words),
    from one sampled document a label; where the label only attends there, its spelling
    on the participant list and no words."""
    loaded = await docs.load_current(org, ns, sorted({r.sample_uri for r in picked.values()}))
    out: dict[str, tuple[str, str]] = {}
    for label, row in picked.items():
        d = loaded.get(row.sample_uri)
        if d is None:
            continue
        turn = next((t for t in d.turn_map.turns if normalize_name(t.speaker) == label), None)
        if turn is not None:
            out[label] = (turn.speaker, sm.turn_body(d.text, turn)[: sm.SAMPLE_CHARS])
        elif p := next(
            (p for p in d.turn_map.participants if normalize_name(p.name) == label), None
        ):
            out[label] = (p.name, "")
    return out


async def _titles(
    ctx: _Ctx, ns: str, suggestions: Sequence[SpeakerNameSuggestion], quoting: set[str]
) -> list[SpeakerTitle]:
    """The live titles that name the person by a name given, a suggested label or an
    email's local part (S5m, and S5 for the suggestions)."""
    org = ctx.input.org
    hits = {h.source_uri: h for h in ctx.triage.titles.get(ns, ())}
    labels = [s.label for s in suggestions]
    if labels:
        suggested = title_token_sequences(labels, [])
        for h in await docs.titles_naming(org, ns, suggested, limit=MAX_TITLES):
            hits.setdefault(h.source_uri, h)
    needles = title_token_sequences([*ctx.person.names, *labels], sorted(ctx.person.emails))
    named: list[tuple[docs.TitleHit, str]] = []
    for uri in sorted(hits):
        h = hits[uri]
        found = text_names_person(h.title, needles) or text_names_person(h.topic, needles)
        if found:
            named.append((h, found))
    named = named[:MAX_TITLES]
    citing = await speaker_decisions.citing_counts(
        org, ns, [h.source_uri for h, _ in named], excluding=quoting
    )
    return [
        SpeakerTitle(
            source_uri=h.source_uri,
            title=h.title,
            matched_text=found,
            can_retitle=_item_type(h) not in _SLACK_ITEMS,
            decisions_citing=citing.get(h.source_uri, 0),
        )
        for h, found in named
    ]


def _item_type(hit: docs.TitleHit) -> str:
    return item_type_of(json_object(hit.metadata))


async def _light_block(
    ctx: _Ctx, ns: str, missed: Sequence[docs.SlackMiss], resolved: list[SpeakerResolved]
) -> SpeakerPreviewNamespace:
    """A namespace no turn map of which names the person: what could not be checked,
    suggestions when something could not, and the titles that may name them."""
    unchecked = _unchecked(ctx, ns, ctx.person, missed)
    suggestions = await _suggestions(ctx, ns, ctx.person, set(), unchecked) if unchecked else []
    return SpeakerPreviewNamespace(
        namespace=ns,
        documents=[],
        unchecked=unchecked,
        resolved=resolved,
        name_suggestions=suggestions,
        titles_naming=await _titles(ctx, ns, suggestions, set()),
        held=[],
        decisions_quoting=[],
        decisions_naming=[],
        mentions=0,
        changes=[],
    )


# ============================================================
# Audit
# ============================================================


def _response_value(response: Any, key: str) -> Any:
    if isinstance(response, Mapping):
        return response.get(key)
    return getattr(response, key, None)


def preview_audit_subject(input: ErasureSpeakerPreviewInput, response: Any) -> dict[str, Any]:
    """What the audit row keeps: counts and salted hashes, never a clear identifier."""
    ids = input.identifiers
    given = {"email": ids.emails, "slack_id": ids.slack_user_ids, "name": ids.speaker_names}
    # The input model refuses a blank identifier, so each one hashes.
    hashes = sorted(
        {person_hash(input.org, kind, v) for kind in SPEAKER_KINDS for v in given[kind]}
    )
    blocks = _response_value(response, "namespaces") or []
    listed = sum(len(_response_value(b, "documents") or []) for b in blocks)
    return {
        "namespaces": list(input.namespaces),
        "identifiers": {
            "emails": len(ids.emails),
            "slack_user_ids": len(ids.slack_user_ids),
            "speaker_names": len(ids.speaker_names),
        },
        "person_sha256": hashes,
        "documents": listed,
        "preview_sha256": _response_value(response, "preview_sha256") or "",
    }


def preview_audit_namespace(input: ErasureSpeakerPreviewInput, response: Any) -> str:
    """The one namespace previewed, else '-'."""
    named = sorted(set(input.namespaces))
    return named[0] if len(named) == 1 and named != ["*"] else "-"


__all__ = [
    "MAX_PREVIEW_DOCUMENTS",
    "PAGE",
    "PREVIEW_CONCURRENCY",
    "PREVIEW_DEADLINE_S",
    "handle_erasure_speaker_preview",
    "preview_audit_namespace",
    "preview_audit_subject",
    "speaker_preview",
]
