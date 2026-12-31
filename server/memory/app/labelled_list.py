"""`governance.labelled_list`, the `labelled_output` worklist kind and the backlog of
labelled outputs waiting for review (docs/architecture/labels.md, "Labelled outputs").

The lists serve a declassify-role holder what it decides on without serving it what it
may not read: a row's title only when the caller's own label scope admits the row, a
document's as a read of the document answers it (`Reader.titles`), a label namespace or a
cited item by name only when the caller reads it, and the rest as counts. A row's id
never names its content (`store.declassify`). The audit log is read by namespace and a
time bound of at most 90 days, by its sort key's prefix, never by the org alone: one
target in the target views, the page's targets for cited items, and in the `namespaces`
view the review targets it lists, whose Declared complete runs its `pending` counts. The
`namespaces` view runs a fixed number of statements whatever it lists.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any, Final, Literal

from server.auth import authz, namespace_labels
from server.auth.fail_closed import note_answered_unverified
from server.core import cursor_envelope, label_scope, naming, request_work
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import AuthInsufficientError
from server.core.label_scope import LapseReason, Removal
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.knowledge.app import copy_freshness, item_check
from server.memory.api.models_declassify import (
    CURSOR_MAX_CHARS,
    LIST_LIMIT_MAX,
    LISTS_DAYS_DEFAULT,
    DeclaredRow,
    DerivedItem,
    DisclosedItem,
    DisclosedSource,
    DisclosureRow,
    ExternalCount,
    GovernanceLabelledListInput,
    GovernanceLabelledListOutput,
    LabelledCount,
    LabelledNamespace,
    LabelledRow,
    LapsedEntry,
)
from server.memory.api.models_labels import DISCLOSE_ITEMS_MAX
from server.memory.app import disclosure, publish_requests, read_receipts
from server.memory.app.declassify import (
    Reader,
    answers_for_target,
    declassifies,
    is_bot,
    lists_bound,
    note_read,
    refuse_bots,
)
from server.memory.app.labels import parse_ref
from server.memory.domain.worklist import LABELLED_OUTPUT, Caller, Entry
from server.memory.store import declassify as store
from server.observability import degradations
from server.operations.base import Role

log = logging.getLogger(__name__)

# The namespaces of each role the `namespaces` view lists at most.
# not a setting: a page
NAMESPACES_MAX: Final = 200
# A page's position, as its cursor names it: a labelled row's written time, table, stored
# namespace and id; a declared write's time, memory id and address hash; a disclosure's
# time and audit row hash.
_ROW_AT: Final = ("at", "table", "ns", "id")
_WRITE_AT: Final = ("at", "mid", "addr")
_DISCLOSED_AT: Final = ("at", "hash")
# How a caller answers for a target the `namespaces` view lists.
_TargetRole = Literal["target_admin", "target_declassify"]
# The items one page of disclosures reads at most: the most one disclosure names, so a
# page of any one disclosure reads it whole.
# not a setting: the bound of one page's item reads, fixed by the wire list's bound
DISCLOSED_ITEMS_PAGE: Final = DISCLOSE_ITEMS_MAX
# The tables whose rows' writes cite items: a memory's `memory.set`, a document's
# `knowledge.upsert`.
_CITING: Final = frozenset({"loom.memory", "loom.documents"})


def _refused_label(namespace: str) -> AuthInsufficientError:
    return AuthInsufficientError(
        f"Labelled outputs of {quoted_name(namespace)} need its declassify role."
    )


def _refused_target(namespace: str) -> AuthInsufficientError:
    name = quoted_name(namespace)
    return AuthInsufficientError(
        f"Labelled outputs of {name} need admin or the declassify role on {name}."
    )


def _since(at: datetime | None) -> datetime:
    """A list's time bound: `at`, 30 days back by default, never past 90 days back."""
    if at is None:
        return datetime.now(UTC) - timedelta(days=LISTS_DAYS_DEFAULT)
    return max(as_aware_utc(at), lists_bound())


def _filters(input: GovernanceLabelledListInput) -> str:
    """The digest of the list a page continues: a cursor sent with another view, namespace
    or filter is refused (`CURSOR_FILTERS_CHANGED`), never read as a place in this one."""
    return cursor_envelope.filters_digest(
        input.model_dump(mode="json", include={"view", "namespace", "since", "writer", "day"})
    )


def _instant(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _cursor(input: GovernanceLabelledListInput, fields: Sequence[str], *at: Any) -> str:
    """The cursor of the position `at` (a time, then texts) named by `fields`."""
    when, *rest = at
    position = dict(zip(fields, (to_naive_utc(when).isoformat(), *rest), strict=True))
    return cursor_envelope.pack(position, _filters(input))


def _after(input: GovernanceLabelledListInput, fields: Sequence[str]) -> tuple[Any, ...] | None:
    """The position the request's cursor names by `fields`, as (time, then texts); None
    for no cursor. Refused as `cursor_envelope.unpack` refuses."""
    if not input.cursor:
        return None
    checks = {name: _instant if name == "at" else cursor_envelope.is_text for name in fields}
    got = cursor_envelope.unpack(
        input.cursor, checks, _filters(input), CURSOR_MAX_CHARS, position=", ".join(fields)
    )
    return (datetime.fromisoformat(got["at"]), *(got[name] for name in fields[1:]))


@dataclass(frozen=True)
class _Lapses:
    """The lapsed removal entries of some targets, by (target, entry), each with the
    removal it names and why it lapsed: an entry that lapsed in one target may still hold
    in another, as a default label narrowed there alone."""

    reasons: Mapping[tuple[str, str], tuple[Removal, LapseReason]]

    @classmethod
    async def of(cls, org: str, entries: Sequence[Removal]) -> _Lapses:
        return cls(await namespace_labels.lapsed_of(org, entries))

    async def of_row(self, row: store.Selected, reader: Reader) -> list[LapsedEntry]:
        """The row's entries that lapsed in its own target, whose namespace the caller
        reads."""
        target = naming.target_of(row.namespace)
        out: list[LapsedEntry] = []
        for e in sorted(set(row.reach_removed)):
            held = self.reasons.get((target, e))
            if held is not None and await reader.viewer(held[0].namespace):
                out.append(LapsedEntry(namespace=held[0].namespace, reason=held[1]))
        return out


# --- The handler ----------------------------------------------------------------------


@read_receipts.records_receipts()
async def handle_governance_labelled_list(
    input: GovernanceLabelledListInput,
) -> GovernanceLabelledListOutput:
    """One view of the labelled outputs (module docstring). The transport checked viewer
    on `namespace`. The views read label sets and labelled rows of the org's shadows
    whatever the caller reads and list or count only part of them: the label sets that
    name the namespace are read across every shadow before those of targets the caller
    does not read are dropped, and a page or a count of waiting runs reads every row of
    each shadow it names, since its condition on the label columns prunes nothing by the
    tables' sort keys. So the request holds its store figures back first, where the org
    may hold a labelled row (`request_work.withhold_store_parts_in`)."""
    refuse_bots()
    await request_work.withhold_store_parts_in(input.org)
    view = input.view
    reader = Reader(input.org)
    out = GovernanceLabelledListOutput(audience=input.audience, view=view)
    if view == "namespaces":
        out.namespaces = await _namespaces(input, reader)
    elif view in ("rows", "removal_lapsed"):
        if not await declassifies(input.org, input.namespace):
            raise _refused_label(input.namespace)
        rows, cursor = await (_rows if view == "rows" else _removal_lapsed)(input, reader)
        out.rows, out.next_cursor = rows, cursor
    elif view == "requests":
        out.requests = await publish_requests.requests_view(input.org)
    elif view == "target_counts":
        verdict = await authz.row_reach(input.org, input.namespace, Role.ADMIN)
        if verdict is not True:
            if verdict is None:
                note_answered_unverified()
            raise _refused_target(input.namespace)
        out.counts = [await _target_counts(input, reader)]
    else:
        if not await answers_for_target(input.org, input.namespace):
            raise _refused_target(input.namespace)
        if view == "disclosures":
            out.disclosures, out.next_cursor = await _disclosures(input)
        elif view == "external_content" and input.writer is None:
            out.external = await _external(input)
        else:
            out.declared, out.next_cursor = await _declared(input, reader)
    return out


async def _namespaces(
    input: GovernanceLabelledListInput, reader: Reader
) -> list[LabelledNamespace]:
    """The label namespaces whose declassify role the caller holds, and the targets it
    administers or holds the declassify role of, each role's first `NAMESPACES_MAX` by
    name, each with what waits for the caller's review there: counted for every listed
    namespace at once."""
    org = input.org
    names = await namespace_labels.review_names(org)
    held: list[str] = []
    for name in sorted(names.label_namespaces):
        if len(held) >= NAMESPACES_MAX:
            break
        if await reader.declassifies(name):
            held.append(name)
    targets: list[tuple[str, _TargetRole]] = []
    counts: dict[_TargetRole, int] = {"target_admin": 0, "target_declassify": 0}
    candidates = names.targets | await namespace_labels.lapsed_targets(org) | {input.namespace}
    for target in sorted(candidates):
        if naming.is_shadow(target) or naming.is_reserved_name(target):
            continue
        role: _TargetRole
        if await authz.row_reach(org, target, Role.ADMIN) is True:
            role = "target_admin"
        elif await reader.declassifies(target):
            role = "target_declassify"
        else:
            continue
        if counts[role] < NAMESPACES_MAX:
            counts[role] += 1
            targets.append((target, role))
    # Each role counts the items its segments review: a label namespace its labelled rows'
    # runs, a target its runs of Declared complete writes.
    waiting, _ = await _labelled_entries(org, held, names, reader)
    declared, _ = await _declared_entries(org, [t for t, _ in targets if t in names.review])
    out = [
        LabelledNamespace(namespace=n, role="declassify", pending=len(waiting.get(n, ())))
        for n in held
    ]
    for target, role in targets:
        pending = len(declared.get(target, ())) if target in names.review else None
        out.append(LabelledNamespace(namespace=target, role=role, pending=pending))
    return out


async def _rows(
    input: GovernanceLabelledListInput, reader: Reader
) -> tuple[list[LabelledRow], str | None]:
    """The live rows labelled with the label namespace, in the targets the caller reads,
    the newest first."""
    org, name = input.org, input.namespace
    incarnation = (await namespace_labels.facts(org, [name]))[name].incarnation
    sets, cut = await store.sets_naming(org, [f"{name}#{incarnation}"])
    if cut:
        log.info("labelled rows of %s read to the label sets' bound", log_value(name))
    shadows = [s for s in sorted(sets) if await reader.viewer(naming.target_of(s))]
    if not shadows:
        return [], None
    ids = sorted({i for s in shadows for i in sets[s]})
    rows = store.Rows(names=tuple(shadows), sets=tuple(ids))
    return await _page(input, reader, rows, lapses=_Lapses({}), cited=True)


async def _removal_lapsed(
    input: GovernanceLabelledListInput, reader: Reader
) -> tuple[list[LabelledRow], str | None]:
    """The live rows that carry a lapsed removal entry of the namespace, in the targets
    the caller reads, the newest first."""
    org, name = input.org, input.namespace
    entries = await namespace_labels.entries_naming(org, [name])
    lapses = await _Lapses.of(org, [e for e in entries if e.namespace == name])
    targets = sorted({t for t, _ in lapses.reasons})
    kept = {t for t in targets if await reader.viewer(t)}
    if not kept:
        return [], None
    # A row is listed for an entry that lapsed in its own target, stored there or in its
    # shadow.
    lapsed = tuple(
        sorted((n, e) for t, e in lapses.reasons if t in kept for n in (t, naming.shadow_of(t)))
    )
    names = tuple(sorted({n for n, _ in lapsed}))
    return await _page(input, reader, store.Rows(names=names, lapsed=lapsed), lapses=lapses)


async def _page(
    input: GovernanceLabelledListInput,
    reader: Reader,
    rows: store.Rows,
    *,
    lapses: _Lapses,
    cited: bool = False,
) -> tuple[list[LabelledRow], str | None]:
    limit = min(input.limit, LIST_LIMIT_MAX)
    after = _after(input, _ROW_AT) or store.FIRST
    found = await store.page(input.org, rows, limit=limit, after=after)
    more = len(found) > limit
    found = found[:limit]
    await reader.served(found)
    read = [i for i, row in enumerate(found) if await reader.admits(row)]
    titles = dict(zip(read, await reader.titles([found[i] for i in read]), strict=True))
    derived = await _derived(input.org, found, reader) if cited and found else {}
    out: list[LabelledRow] = []
    for i, row in enumerate(found):
        names, person = label_scope.label_names(row.input_namespaces)
        named, other = await reader.split(names)
        whole = i in titles
        if whole:
            note_read(row)
        items, unread = derived.get((row.table, row.namespace, row.id), ([], 0))
        out.append(
            LabelledRow(
                kind=store.TABLES[row.table].kind,
                id=row.id,
                target=naming.target_of(row.namespace),
                title=titles.get(i),
                label_namespaces=named,
                unreadable_namespaces=other + int(person and not whole),
                lapsed=await lapses.of_row(row, reader),
                run=row.run,
                writer=row.writer,
                written_at=row.written_at,
                derived_from=items,
                derived_from_unreadable=unread,
            )
        )
    last = found[-1] if more and found else None
    cursor = (
        None
        if last is None
        else _cursor(input, _ROW_AT, last.written_at, last.table, last.namespace, last.id)
    )
    return out, cursor


def _write_of(r: store.Selected) -> tuple[str, str, str]:
    """How `store.cited` names a row's write: (target, memory id, '') for a memory,
    (target, '', source) for a document, whose address names it within its target alone."""
    target = naming.target_of(r.namespace)
    return (target, r.id, "") if r.table == "loom.memory" else (target, "", r.item_key)


async def _cited(
    org: str, rows: Sequence[store.Selected]
) -> dict[tuple[str, str, str], tuple[str, ...]]:
    """What the last `memory.set` or `knowledge.upsert` of each of `rows` sent in
    `derived_from`, by `_write_of`. Read first from the page's oldest version, which holds
    the write of every row such a write last wrote; then, for the rows whose write was not
    found there, from the oldest first write of what they hold, which no later version (a
    declassify, a lock, neither writing such an audit row) moves. Neither read reaches past
    the lists' bound, so a write before it shows none."""
    bound = to_naive_utc(lists_bound())
    since = max(min(to_naive_utc(r.written_at) for r in rows), bound)
    found = await _writes_since(org, rows, since)
    left = [r for r in rows if _write_of(r) not in found]
    if left:
        oldest = max(min(to_naive_utc(r.first_written_at) for r in left), bound)
        if oldest < since:
            found |= await _writes_since(org, left, oldest)
    return found


async def _writes_since(
    org: str, rows: Sequence[store.Selected], oldest: datetime
) -> dict[tuple[str, str, str], tuple[str, ...]]:
    return await store.cited(
        org,
        {naming.target_of(r.namespace) for r in rows},
        memory_ids={r.id for r in rows if r.table == "loom.memory"},
        uris={
            (naming.target_of(r.namespace), r.item_key) for r in rows if r.table == "loom.documents"
        },
        oldest=oldest,
    )


async def _derived(
    org: str, rows: Sequence[store.Selected], reader: Reader
) -> dict[tuple[str, str, str], tuple[list[DerivedItem], int]]:
    """Each row's cited items, by (table, namespace, id): a document's id, its address,
    is the same in every target. Those a read of the item would serve the caller, with
    their titles, and how many others (unreadable, deleted or never stored), which are
    never named. At most six statements for the page: two reads of the writes' audit
    rows (`_cited`), one title read per item kind, then the values reads of
    `Reader.titles`, one for the cited documents' titles under the statements' bound and
    one for those at it, each made only where a namespace hides a name from the request
    and a title of its kind is on the page. A cited document whose address a read leaves
    out (`copy_freshness.kept_at`) is counted, never read."""
    citing = [r for r in rows if r.table in _CITING]
    if not citing:
        return {}
    parsed = {k: [parse_ref(x) for x in v] for k, v in (await _cited(org, citing)).items()}
    wanted: set[tuple[str, str, str]] = set()
    for cited in parsed.values():
        for ref in cited:
            if ref.namespace and ref.key and await reader.viewer(ref.namespace):
                wanted.add((ref.kind, ref.namespace, ref.key))
    documents = sorted((n, k) for kind, n, k in wanted if kind == "knowledge")
    if documents:
        served = set(await copy_freshness.kept_at(org, documents))
        wanted = {w for w in wanted if w[0] != "knowledge" or (w[1], w[2]) in served}
    heads: dict[tuple[str, str, str], store.Head] = {}
    if wanted:
        targets = sorted({n for _, n, _ in wanted})
        if memory_refs := sorted(w for w in wanted if w[0] == "memory"):
            heads |= await _memory_heads(org, memory_refs, targets)
        if document_refs := sorted(w for w in wanted if w[0] != "memory"):
            heads |= await _document_heads(org, document_refs, targets)
    # Each head under where its item is stored, a shadow included, not its reference's target.
    titles = dict(zip(heads, await reader.titles(list(heads.values())), strict=True))
    out: dict[tuple[str, str, str], tuple[list[DerivedItem], int]] = {}
    for r in citing:
        items: list[DerivedItem] = []
        unread = 0
        for ref in parsed.get(_write_of(r), []):
            cited_as = (ref.kind, ref.namespace, ref.key)
            head = heads.get(cited_as)
            if head is None:
                unread += 1
                continue
            note_read(head)
            title = titles[cited_as]
            items.append(
                DerivedItem(kind=ref.kind, namespace=ref.namespace, id=ref.key, title=title)
            )
        out[(r.table, r.namespace, r.id)] = (items, unread)
    return out


async def _memory_heads(
    org: str, refs: Sequence[tuple[str, str, str]], targets: Sequence[str]
) -> dict[tuple[str, str, str], store.Head]:
    """The live head of each cited memory of `refs` (`store.heads`), under the request's
    label scope of `targets` rendered for the memory rows: a memory the caller wrote under a
    set it reads on its own rows alone (`LabelScope.own_only`) is read, and another writer's
    of that set is not. No version an open publication request lets in is read: the list
    reports on a namespace's labelled outputs."""
    params: dict[str, Any] = {}
    condition = await label_scope.where(
        params, org=org, targets=targets, table="loom.memory", requested=False
    )
    return await store.heads(org, refs, condition, params)


async def _document_heads(
    org: str, refs: Sequence[tuple[str, str, str]], targets: Sequence[str]
) -> dict[tuple[str, str, str], store.Head]:
    """The live head of each cited document of `refs` (`store.heads`), under the request's
    label scope of `targets`, the scope `_memory_heads` reads, which the request loads once.
    A document names no writer, so no row is read on the caller's own rows alone."""
    params: dict[str, Any] = {}
    condition = await label_scope.where(params, org=org, targets=targets)
    return await store.heads(org, refs, condition, params)


async def _target_counts(input: GovernanceLabelledListInput, reader: Reader) -> LabelledCount:
    """The target's rows the caller does not read: shadow rows of a label set it does not
    read, and rows carrying a lapsed entry it does not hold. Numbers only."""
    target = input.namespace
    scope = await reader.scope(target)
    shadow = naming.shadow_of(target)
    readable = sorted(scope.shadows.get(shadow, ()))
    unreadable, lapsed = await store.target_counts(
        input.org, target, readable=readable, unheld=scope.unheld.get(target, ())
    )
    return LabelledCount(target=target, unreadable_rows=unreadable, lapsed_rows=lapsed)


async def _external(input: GovernanceLabelledListInput) -> list[ExternalCount]:
    groups = await store.external_counts(
        input.org, input.namespace, since=_since(input.since), cap=min(input.limit, LIST_LIMIT_MAX)
    )
    return [ExternalCount(writer=w, day=d, writes=n) for w, d, n in groups]


async def _declared(
    input: GovernanceLabelledListInput, reader: Reader
) -> tuple[list[DeclaredRow], str | None]:
    """The target's writes declared complete, or one writer's writes of external content
    on one day, the newest first: a title only for a row the caller reads whole, and the
    namespaces of its label whose declassify role the caller holds, which Declassify
    drops."""
    org, target = input.org, input.namespace
    limit = min(input.limit, LIST_LIMIT_MAX)
    complete = input.view == "declared_complete"
    since = _since(input.since)
    if not complete and input.day is not None:
        since = max(since, datetime.combine(input.day, time(), tzinfo=UTC))
    writes = await store.declared(
        org,
        target,
        "complete" if complete else "external",
        since=since,
        cap=limit + 1,  # one more than a page: another page follows
        writer=None if complete else input.writer,
        day=None if complete else input.day,
        before=_after(input, _WRITE_AT),
    )
    more = len(writes) > limit
    writes = writes[:limit]
    # The rows as stored, under no label condition: a title is given only below, for a row
    # the caller's own scope admits.
    heads = await store.write_heads(
        org,
        target,
        memory_ids={w.memory_id for w in writes if w.memory_id},
        uris={w.source_uri for w in writes if not w.memory_id and w.source_uri},
    )
    await reader.served(heads.values())
    read = [key for key, head in heads.items() if await reader.admits(head)]
    titles = dict(zip(read, await reader.titles([heads[key] for key in read]), strict=True))
    out: list[DeclaredRow] = []
    for w in writes:
        wrote = w.memory_id or w.source_uri
        head = heads.get(wrote)
        droppable: list[str] = []
        if head is not None:
            if wrote in titles:
                note_read(head)
            droppable = [
                n
                for n in label_scope.label_names(head.input_namespaces)[0]
                if await reader.declassifies(n)
            ]
        named, other = await reader.split(w.excluded)
        out.append(
            DeclaredRow(
                kind="memory" if w.memory_id else "document",
                id=w.memory_id or w.address,
                title=titles.get(wrote),
                writer=w.actor,
                written_at=w.ts,
                run=w.run,
                excluded_namespaces=named,
                excluded_unreadable=other,
                declassifiable=droppable,
            )
        )
    last = writes[-1] if more and writes else None
    cursor = (
        None if last is None else _cursor(input, _WRITE_AT, last.ts, last.memory_id, last.address)
    )
    return out, cursor


async def _disclosures(
    input: GovernanceLabelledListInput,
) -> tuple[list[DisclosureRow], str | None]:
    """The disclosures published to the target, the newest first, from their audit rows,
    which name no item: each row's items are read through the item set it names, and
    listed by id and title only when that set is whole and every item's list admits the
    caller, else counted by source name. An item an erasure took, and one whose source
    cannot be read, is counted under ''. A page stops before the row that would take its
    items past `DISCLOSED_ITEMS_PAGE` (it always holds one), so each page reads the lists,
    documents and sources of a bounded number of items."""
    org = input.org
    limit = min(input.limit, LIST_LIMIT_MAX)
    found = await store.disclosures(
        org,
        input.namespace,
        since=_since(input.since),
        cap=limit + 1,  # one more than a page: another page follows
        before=_after(input, _DISCLOSED_AT),
    )
    page = _disclosure_page(found, limit)
    sets = await namespace_labels.item_sets(org, {r.item_set for r in page})
    every = sorted({i for r in page for i in sets.get(r.item_set, ())})
    admitted = await namespace_labels.items_admitted(org, every)
    try:
        sources = await item_check.sources_of(org, every)
    except Exception as e:  # noqa: BLE001 — titles and source names unread: the page is noted
        log.warning(
            "disclosures of %s listed without sources: %s", log_value(org), error_summary(e)
        )
        degradations.partial("governance.labelled_list", "disclosure_sources_unread", e)
        sources = {}
    out: list[DisclosureRow] = []
    for r in page:
        items = sets.get(r.item_set, ())
        whole = bool(items) and len(items) == r.item_count and admitted.issuperset(items)
        held = [sources.get(i) for i in items]
        counts = Counter(h.source if h is not None else "" for h in held)
        if gone := r.item_count - len(items):
            counts[""] += gone
        out.append(
            DisclosureRow(
                memory_id=r.memory_id,
                from_memory_id=r.from_memory_id,
                op=r.op,
                person=r.person or r.actor,
                disclosed_at=r.ts,
                item_count=r.item_count,
                items=[
                    DisclosedItem(id=disclosure.item_id(i), title=h.title if h else "")
                    for i, h in zip(items, held, strict=True)
                ]
                if whole
                else None,
                sources=[]
                if whole
                else [DisclosedSource(source=name, count=n) for name, n in sorted(counts.items())],
            )
        )
    last = page[-1] if len(page) < len(found) else None
    return out, None if last is None else _cursor(input, _DISCLOSED_AT, last.ts, last.row_hash)


def _disclosure_page(found: Sequence[store.Disclosed], limit: int) -> list[store.Disclosed]:
    """The rows of `found` one page answers: at most `limit`, and while their items stay
    within `DISCLOSED_ITEMS_PAGE`; the first row always."""
    page: list[store.Disclosed] = []
    items = 0
    for r in found[:limit]:
        if page and items + r.item_count > DISCLOSED_ITEMS_PAGE:
            break
        page.append(r)
        items += r.item_count
    return page


# --- The worklist kind and the backlog ------------------------------------------------


async def labelled_outputs_waiting(
    org: str, namespace: str, limit: int, caller: Caller | None
) -> tuple[int, bool, list[Entry]]:
    """The `labelled_output` items of `namespace`, the longest waiting first: as a label
    namespace whose declassify role the caller holds, one per run of its rows in each
    target that asks for review and that the caller reads; as such a target
    whose admin or declassify-role holder the caller is, one per run with a Declared
    complete write since the run's last review. None for a caller under the bot rules,
    which reviews nothing. An entry holds no count and no title. The count is a floor when
    a read reached its bound (`capped`), the read of the org's review names included. Its
    reads of the label sets and of the waiting runs read as the `namespaces` view's do, so
    the request holds its store figures back first, where the org may hold a labelled row
    (`request_work.withhold_store_parts_in`)."""
    del caller  # the role checks read the request's caller
    if is_bot():
        return 0, False, []
    await request_work.withhold_store_parts_in(org)
    names = await namespace_labels.review_names(org)
    if not names.review:
        return 0, False, []
    reader = Reader(org)
    labelled, capped = await _labelled_entries(org, [namespace], names, reader)
    capped = capped or names.cut
    entries = labelled.get(namespace, [])
    if namespace in names.review and await answers_for_target(org, namespace):
        declared, cut = await _declared_entries(org, [namespace])
        entries += declared.get(namespace, [])
        capped = capped or cut
    entries.sort(key=lambda e: (to_naive_utc(e.waiting_since), e.target_key, e.ref))
    return len(entries), capped, entries[: max(0, limit)]


async def _labelled_entries(
    org: str, label_namespaces: Iterable[str], names: namespace_labels.ReviewNames, reader: Reader
) -> tuple[dict[str, list[Entry]], bool]:
    """The labelled-rows items of each of `label_namespaces` whose declassify role the
    caller holds, in the targets that ask for review and that the caller reads
    (`_labelled_items`), and whether the read reached its bound. None while no target
    asks for review."""
    if not names.review:
        return {}, False
    held = [
        n
        for n in sorted(set(label_namespaces))
        if n in names.label_namespaces and await reader.declassifies(n)
    ]
    if not held:
        return {}, False
    items, capped = await _labelled_items(org, held, names.review, reader)
    out: dict[str, list[Entry]] = {n: [] for n in held}
    for (name, target, run), since in sorted(items.items()):
        out[name].append(_entry("labelled_rows", target, run, since))
    return out, capped


async def _labelled_items(
    org: str, label_namespaces: Collection[str], review: Collection[str], reader: Reader | None
) -> tuple[dict[tuple[str, str, str], datetime], bool]:
    """Each (label namespace, target, run) of the live rows of the shadows of `review` under
    a label set that holds the namespace's current incarnation, waiting since the oldest of
    them under any such set, and whether a read (of the label sets or of the waiting runs)
    reached its bound: an entry of an earlier incarnation, or a person's, is no item, as no
    declassification drops it. With a `reader`, only the targets it reads. One label-set
    read of the review shadows and one statement per table for them all."""
    facts = await namespace_labels.facts(org, label_namespaces)
    name_of = {f"{n}#{facts[n].incarnation}": n for n in label_namespaces}
    shadows = [naming.shadow_of(t) for t in review]
    sets, cut = await store.sets_naming(org, sorted(name_of), shadows=shadows)
    wanted: dict[str, list[int]] = {}
    for shadow, by_id in sorted(sets.items()):
        if reader is None or await reader.viewer(naming.target_of(shadow)):
            wanted[shadow] = sorted(by_id)
    waiting, capped = await store.waiting_runs(org, wanted)
    # A run's rows under two label sets that both hold a namespace are one item of it.
    first: dict[tuple[str, str, str], datetime] = {}
    for (shadow, run, set_id), since in waiting.items():
        for entry in sets[shadow][set_id]:
            name = name_of.get(entry)
            if name is not None:
                item = (name, naming.target_of(shadow), run)
                first[item] = min(first.get(item, since), since)
    return first, cut or capped


async def _declared_entries(
    org: str, targets: Collection[str]
) -> tuple[dict[str, list[Entry]], bool]:
    """The Declared complete items of each of `targets`: one per run with a Declared
    complete write since the run's last review, in one statement, and whether a target
    had more than the read takes."""
    runs, capped = await store.declared_runs(org, targets, bound=lists_bound(), cap=LIST_LIMIT_MAX)
    out: dict[str, list[Entry]] = {}
    for target, run, since in runs:
        out.setdefault(target, []).append(_entry("declared_complete", target, run, since))
    return out, capped


def _entry(target_kind: str, target: str, run: str, since: datetime) -> Entry:
    return Entry(
        kind=LABELLED_OUTPUT,
        target_kind=target_kind,
        target_key=target,
        agent="-",
        ref=run,
        revision=None,
        state="waiting",
        label=run,
        waiting_since=since,
    )


async def backlog(org: str) -> tuple[int, datetime | None]:
    """The org's `labelled_output` items whoever reviews them, and when the oldest began
    waiting: the items each label namespace's holders are listed, one per run of its rows
    in each target that asks for review, and one per run with a Declared complete write
    into such a target since its last review. The count is a floor when a read reached its
    bound, which is logged. The reads of the waiting runs take the longest waiting first,
    so the oldest is exact unless the review names or the label sets were cut: those are
    cut by name, an item past the cut is not seen, and the oldest's age is a floor too."""
    names = await namespace_labels.review_names(org)
    if not names.review:
        return 0, None
    labelled, capped = await _labelled_items(org, names.label_namespaces, names.review, None)
    runs, cut = await store.declared_runs(
        org, names.review, bound=lists_bound(), cap=LIST_LIMIT_MAX
    )
    if names.cut or capped or cut:
        log.info("labelled backlog of %s counted to its read bound", log_value(org))
    since = [*labelled.values(), *(to_naive_utc(at) for _, _, at in runs)]
    return len(labelled) + len(runs), min(since, default=None)


__all__ = [
    "NAMESPACES_MAX",
    "backlog",
    "handle_governance_labelled_list",
    "labelled_outputs_waiting",
]
