"""`entity.suggestions`: a namespace admin lists the namespace's entity suggestions with their
evidence and what each end is, and the worklist's `entity_suggestion` kind counts them
(docs/features/entity-graph.md#entity-suggestions-and-decisions-on-addresses).

The list, its count and the worklist's count read one statement shape
(`entity_pairs.list_sql`, `counts_sql`, `OPEN_BY_KIND`): an open suggestion whose pair a
decision in force holds is neither listed nor counted, even after a decision whose
suggestion row was not settled. Each reads with sequential consistency while the
namespace's identity key landed within the window, so a decision just made shows on any
replica.

What each end of a page is takes reads bounded by the page's entity kinds and the
namespaces of its example items, never one a pair: one record read per entity kind on the
page, `KINDS_AT_ONCE` at once, and for the name-only mentions a read of at most three
mentioning items each, one statement per `item_links.END_ARMS_MAX` ends, then their heads,
one read per namespace they sit in, filtered to those the caller may read. Only an end
none of whose three items the caller may read reads on past them, a page at a time.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from datetime import datetime
from typing import Final, cast

from server.auth.context import current_caller
from server.core import cursor_envelope, cursors, request_work
from server.core.background import bounded_gather
from server.core.ch import sequential_reads
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.diagnostics import codes_only
from server.knowledge.app import entity_link_reads, item_links_read
from server.knowledge.domain.addresses import key
from server.memory.api.models_entity import (
    AddressDecisionKind,
    AddressDecisionView,
    EntitySuggestionsInput,
    EntitySuggestionsOutput,
    PairEndView,
    PairEvidenceView,
    PairKind,
    RecordState,
    SuggestedPair,
    SuggestionState,
)
from server.memory.app import identity as identity_app
from server.memory.domain.entity_kinds import parse_address
from server.memory.domain.entity_suggest import PairRow
from server.memory.domain.worklist import ENTITY_SUGGESTION, Caller, Entry
from server.memory.store import entity_pairs
from server.memory.store import entity_records as records_store
from server.settings import settings

OP: Final = "entity.suggestions"
NAMES_SHOWN: Final = 3  # not a setting: the names a record end shows
KINDS_AT_ONCE: Final = 4  # not a setting: the record reads of a page's kinds run at once
# not a setting: it bounds what is decoded; a position of two of the longest addresses fits
CURSOR_CHARS_MAX: Final = 8192
_POSITION: Final = {
    "at": cursor_envelope.is_text,
    "kind": cursor_envelope.is_text,
    "left": cursor_envelope.is_text,
    "right": cursor_envelope.is_text,
}

# A pair's key within a namespace.
PairKey = tuple[str, str, str]


def address_decision_view(row: PairRow) -> AddressDecisionView:
    """A decision row on two entity addresses as a reply shows it."""
    revoked = row.revoked_at is not None
    return AddressDecisionView(
        decision_id=row.decision_id,
        decision=cast(AddressDecisionKind, row.state),
        left=row.left,
        right=row.right,
        pair_kind=cast(PairKind, row.pair_kind),
        keep=row.keep or None,
        reason=row.reason,
        actor=row.actor,
        decided_at=row.decided_at or row.opened_at,
        revoked_by=row.revoked_by if revoked else None,
        revoked_at=row.revoked_at,
        revoke_reason=row.revoke_reason if revoked else None,
    )


async def _examples(
    org: str, namespace: str, mentions: Sequence[str]
) -> dict[str, tuple[str, str]]:
    """Each of the name-only addresses `mentions` -> (namespace, address) the links read
    shows for the first item in key order the caller may read that mentions it: one read
    of at most three mentioning items a key under the caller's label condition over the
    namespaces its links read reads (`LinkScope.label_targets`), so an item of a label set
    it lacks takes no place, then their heads and the links read's visibility check; a key
    none of whose items that check admits reads on past them
    (`entity_link_reads.mention_examples`), so an item it refuses, a mirrored copy its
    access list leaves the caller out of among them, takes no place either. A mention no
    readable item names is absent. The pages read follow the items refused, so a page
    with a name-only end holds its request's store parts out of `Server-Timing`, refused
    item or none. A labelled item is shown under its target to a reader of its label set,
    and the row of each item shown is noted on the run's record of the caller's reads
    (`item_links_read.note_served`)."""
    if not mentions:
        return {}
    if not codes_only():  # a private check changes no diagnostics of its outer request
        request_work.withhold_store_parts()
    scope = await item_links_read.scope_for(org, namespace)
    keys = {key(org, a): a for a in mentions}
    check = item_links_read.OwnerCheck(org, scope)
    found = await entity_link_reads.mention_examples(org, list(keys), check)
    out: dict[str, tuple[str, str]] = {}
    rows: list[item_links_read.ServedRow] = []
    for k, e in found.items():
        head = check.heads[(e.namespace, e.owner_uri)]
        out[keys[k]] = item_links_read.shown_item(scope, head)
        rows.append(item_links_read.served_row(scope, head))
    item_links_read.note_served(rows)
    return out


async def end_views(org: str, namespace: str, pairs: Sequence[PairRow]) -> dict[str, PairEndView]:
    """Each end of `pairs` -> what it is: a record of the namespace (its first names, origin,
    partition and state), or else a name-only mention (its text, and one readable item that
    mentions it). For the page: one record read per entity kind, KINDS_AT_ONCE at once; a
    mention read of up to `item_links.END_ARMS_MAX` ends a statement; and one head read
    per namespace of the example items."""
    ends = sorted({a for p in pairs for a in p.ends})
    refs = {a: ref for a in ends if (ref := parse_address(a)) is not None}
    keys_of: dict[str, list[str]] = defaultdict(list)
    for ref in refs.values():
        keys_of[ref.kind].append(ref.key)
    found = await bounded_gather(
        KINDS_AT_ONCE,
        (
            records_store.by_keys(
                org,
                [namespace],
                kind,
                keys,
                history_days=settings.knowledge_entity_catalog_history_days,
            )
            for kind, keys in keys_of.items()
        ),
    )
    records = {r.address: r for kind_records in found for r in kind_records}
    examples = await _examples(org, namespace, [a for a in refs if a not in records])
    views: dict[str, PairEndView] = {}
    for a in ends:
        if (r := records.get(a)) is not None:
            views[a] = PairEndView(
                end="record",
                names=list(r.names[:NAMES_SHOWN]),
                origin=r.origin,
                partition=r.partition,
                state=cast(RecordState, r.state),
            )
            continue
        ref = refs.get(a)
        shown_ns, item = examples.get(a, (None, None))
        views[a] = PairEndView(
            end="mention",
            text=ref.key if ref is not None else a,
            example_item=item,
            example_namespace=shown_ns,
        )
    return views


async def suggested_pairs(
    org: str,
    namespace: str,
    rows: Sequence[PairRow],
    decisions: Mapping[PairKey, PairRow] | None = None,
) -> list[SuggestedPair]:
    """The suggestion rows `rows` as a reply lists them, each with its ends' views and,
    from `decisions`, the decision in force on it, which makes it decided whatever state
    a commit that failed before settling its suggestion row left."""
    views = await end_views(org, namespace, rows)
    out = []
    for r in rows:
        decision = (decisions or {}).get((r.kind, r.left, r.right))
        out.append(
            SuggestedPair(
                kind=r.kind,
                left=r.left,
                right=r.right,
                left_view=views[r.left],
                right_view=views[r.right],
                pair_kind=cast(PairKind, r.pair_kind),
                evidence=PairEvidenceView(
                    shared_keys=list(r.shared_keys),
                    name_score=r.name_score,
                    co_mentions=r.co_mentions,
                ),
                state="decided" if decision is not None else cast(SuggestionState, r.state),
                opened_at=r.opened_at,
                dropped_reason=(r.reason or None) if r.state == "dropped" else None,
                decision=address_decision_view(decision) if decision is not None else None,
            )
        )
    return out


async def decisions_in_force(
    org: str, namespace: str, rows: Sequence[PairRow]
) -> dict[PairKey, PairRow]:
    """Each pair of `rows` a decision in force holds -> its newest such decision, with its
    principals: one read by the pairs' keys, none for no row."""
    if not rows:
        return {}
    pairs = [(r.kind, r.left, r.right) for r in rows]
    out: dict[PairKey, PairRow] = {}
    for d in sorted(
        await entity_pairs.in_force_on(org, namespace, pairs),
        key=lambda d: (d.decided_at or d.opened_at, d.decision_id),
    ):
        out[(d.kind, d.left, d.right)] = d
    return out


def _cursor_scope(org: str) -> tuple[str, ...]:
    """What a cursor is bound to: the op, the org and the caller."""
    return (OP, org, current_caller()[0])


def _cursor(org: str, row: PairRow, digest: str) -> str:
    position = {
        "at": as_aware_utc(row.opened_at).isoformat(),
        "kind": row.kind,
        "left": row.left,
        "right": row.right,
    }
    return cursors.encode_bound_key(_cursor_scope(org), cursor_envelope.pack(position, digest))


def _after(cursor: str, org: str, digest: str) -> entity_pairs.ListPosition:
    """The position `cursor` continues after; refused as `cursor_envelope.unpack` refuses,
    and as not issued when it is not this op's for this caller."""
    packed = cursors.decode_bound_key(cursor, _cursor_scope(org))
    fields = cursor_envelope.unpack(
        packed, _POSITION, digest, CURSOR_CHARS_MAX, position="at, kind, left and right"
    )
    try:
        at = to_naive_utc(datetime.fromisoformat(fields["at"]))
    except ValueError:
        raise cursors.not_issued() from None
    return (at, fields["kind"], fields["left"], fields["right"])


async def handle_entity_suggestions(input: EntitySuggestionsInput) -> EntitySuggestionsOutput:
    org, ns = input.org, input.namespace
    digest = cursor_envelope.filters_digest(
        {"org": org, "namespace": ns, "kind": input.kind, "state": input.state}
    )
    after = _after(input.cursor, org, digest) if input.cursor else None
    fresh = await identity_app.decisions_in_window(org, ns)
    with sequential_reads() if fresh else nullcontext():
        rows, (open_total, dropped_total) = await asyncio.gather(
            entity_pairs.list_page(
                org, ns, state=input.state, kind=input.kind, after=after, limit=input.limit + 1
            ),
            entity_pairs.counts(org, ns, kind=input.kind),
        )
        page = rows[: input.limit]
        decisions = await decisions_in_force(org, ns, page) if input.state == "decided" else {}
    more = len(rows) > input.limit
    return EntitySuggestionsOutput(
        pairs=await suggested_pairs(org, ns, page, decisions),
        open_total=open_total,
        dropped_total=dropped_total,
        next_cursor=_cursor(org, page[-1], digest) if more else None,
        truncated=more,
    )


class EntitySuggestionRead(tuple[int, bool, list[Entry]]):
    """The kind's answer with its open suggestions across every entity kind
    (`Counted.open_total`), as `UpstreamRead` carries `groups`."""

    open_total: int


async def entity_suggestions_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> EntitySuggestionRead:
    """One entry per entity kind with open suggestions, oldest first, each with its open
    count (`open_count`) and when its oldest opened: the number of kinds is the total,
    and the open suggestions of them all `open_total`. A `limit` of 0 counts only. One
    read, the list's own predicate; every admin of the namespace gets the same answer."""
    with (
        sequential_reads()
        if await identity_app.decisions_in_window(org, namespace)
        else nullcontext()
    ):
        kinds = await entity_pairs.open_by_kind(org, namespace)
    entries = [
        Entry(
            kind=ENTITY_SUGGESTION,
            target_kind="entity_kind",
            target_key=kind,
            agent="-",
            ref="",
            revision=None,
            state="open",
            label=kind,
            waiting_since=oldest,
            open_count=n,
        )
        for kind, n, oldest in kinds[:limit]
    ]
    answer = EntitySuggestionRead((len(kinds), len(kinds) >= entity_pairs.KINDS_READ_MAX, entries))
    answer.open_total = sum(n for _, n, _ in kinds)
    return answer
