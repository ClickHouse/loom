"""`governance.labelled_list`, the `labelled_output` worklist kind and the backlog of
labelled outputs waiting for review (docs/architecture/labels.md, "Labelled outputs").

The lists serve a declassify-role holder what it decides on without serving it what it
may not read: a row's title only when the caller's own label scope admits the row, a
label namespace or a cited item by name only when the caller reads it, and the rest as
counts. The audit log is read by one target (or the page's targets) and a time bound of
at most 90 days, by its sort key's prefix; the `namespaces` view, opened by any viewer,
reads no audit row.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any, Final

from server.auth import authz, namespace_labels
from server.core import label_scope, naming, request_work
from server.core.datetimes import to_naive_utc
from server.core.errors import AuthInsufficientError, ValidationError
from server.core.label_scope import LabelScope, Removal
from server.memory.api.models_declassify import (
    LIST_LIMIT_MAX,
    LISTS_DAYS_DEFAULT,
    LISTS_DAYS_MAX,
    DeclaredRow,
    DerivedItem,
    ExternalCount,
    GovernanceLabelledListInput,
    GovernanceLabelledListOutput,
    LabelledCount,
    LabelledNamespace,
    LabelledRow,
    LapsedEntry,
)
from server.memory.app import read_receipts
from server.memory.app.declassify import answers_for_target, declassifies
from server.memory.app.labels import parse_ref
from server.memory.domain.worklist import LABELLED_OUTPUT, Caller, Entry
from server.memory.store import declassify as store
from server.operations.base import Role

log = logging.getLogger(__name__)

# The namespaces of each role the `namespaces` view lists at most.
# not a setting: a page
NAMESPACES_MAX: Final = 200
# The audit rows a page of a declared view reads past its rows, for its cursor.
_RIGHT_AFTER: Final = 1


def _refused_label(namespace: str) -> AuthInsufficientError:
    return AuthInsufficientError(f"Labelled outputs of {namespace} need its declassify role.")


def _refused_target(namespace: str) -> AuthInsufficientError:
    return AuthInsufficientError(
        f"Labelled outputs of {namespace} need admin or the declassify role on {namespace}."
    )


def _since(at: datetime | None) -> datetime:
    """A list's time bound: `at`, 30 days back by default, never past 90 days back."""
    now = datetime.now(UTC)
    floor = now - timedelta(days=LISTS_DAYS_MAX)
    if at is None:
        return now - timedelta(days=LISTS_DAYS_DEFAULT)
    aware = at if at.tzinfo is not None else at.replace(tzinfo=UTC)
    return max(aware, floor)


def _encode(parts: Sequence[Any]) -> str:
    text = json.dumps([p.isoformat() if isinstance(p, datetime) else p for p in parts])
    return base64.urlsafe_b64encode(text.encode()).decode()


def _decode(cursor: str | None) -> tuple[datetime, str, str] | None:
    """A cursor as (time, text, text); None for no cursor. A cursor this op did not answer
    is 422."""
    if not cursor:
        return None
    try:
        at, a, b = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        return to_naive_utc(datetime.fromisoformat(at)), str(a), str(b)
    except (ValueError, TypeError, binascii.Error) as e:
        raise ValidationError("cursor is not a next_cursor of this list") from e


# --- What the caller reads ------------------------------------------------------------


@dataclass
class _Reader:
    """The caller's reads in one request: namespaces, label scopes by target and lapse
    facts by target, each decided once."""

    org: str
    reads: dict[str, bool] = field(default_factory=dict)
    scopes: dict[str, LabelScope] = field(default_factory=dict)

    async def viewer(self, namespace: str) -> bool:
        if namespace not in self.reads:
            self.reads[namespace] = await authz.row_reach(self.org, namespace, Role.VIEWER) is True
        return self.reads[namespace]

    async def scope(self, target: str) -> LabelScope:
        if target not in self.scopes:
            self.scopes[target] = await label_scope.scope(self.org, [target])
        return self.scopes[target]

    async def admits(self, row: store.Selected) -> bool:
        """Whether the caller reads `row` whole (a set its audience alone does not read
        counts as read: the caller decides on it, the audience is not served it)."""
        scope = await self.scope(naming.target_of(row.namespace))
        cols = {
            "namespace": row.namespace,
            "label_set_id": row.label_set_id,
            "reach_removed": row.reach_removed,
        }
        return label_scope.admits(cols, scope) or row.label_set_id in scope.withhold.get(
            row.namespace, ()
        )

    async def split(self, names: Iterable[str]) -> tuple[list[str], int]:
        """`names` the caller reads, sorted, and how many others."""
        named: list[str] = []
        other = 0
        for n in sorted(set(names)):
            if await self.viewer(n):
                named.append(n)
            else:
                other += 1
        return named, other


@dataclass(frozen=True)
class _Lapses:
    """The lapsed removal entries of some targets, each with the removal it names and why
    it lapsed."""

    reasons: Mapping[str, tuple[Removal, str]]

    @classmethod
    async def of(cls, org: str, entries: Sequence[Removal]) -> _Lapses:
        by_target: dict[str, list[Removal]] = {}
        for r in entries:
            if not r.cleared:
                by_target.setdefault(r.target, []).append(r)
        if not by_target:
            return cls({})
        names = set(by_target) | {r.namespace for rs in by_target.values() for r in rs}
        p = await namespace_labels.primitives(org, names)
        out: dict[str, tuple[Removal, str]] = {}
        for target, rs in by_target.items():
            facts = label_scope.grant_facts(target, {r.namespace for r in rs}, p)
            gone = label_scope.lapsed(rs, facts)
            for r in rs:
                if r.entry in gone:
                    out[r.entry] = (r, label_scope.lapse_reason(r, facts, p))
        return cls(out)

    async def of_row(self, row: store.Selected, reader: _Reader) -> list[LapsedEntry]:
        """The row's lapsed entries whose namespace the caller reads."""
        out: list[LapsedEntry] = []
        for e in sorted(set(row.reach_removed)):
            held = self.reasons.get(e)
            if held is not None and await reader.viewer(held[0].namespace):
                out.append(LapsedEntry(namespace=held[0].namespace, reason=held[1]))  # type: ignore[arg-type]
        return out


# --- The handler ----------------------------------------------------------------------


@read_receipts.records_receipts()
async def handle_governance_labelled_list(
    input: GovernanceLabelledListInput,
) -> GovernanceLabelledListOutput:
    """One view of the labelled outputs (module docstring). The transport checked viewer
    on `namespace`."""
    from server.memory.app.declassify import refuse_bots

    refuse_bots()
    view = input.view
    reader = _Reader(input.org)
    out = GovernanceLabelledListOutput(audience=input.audience, view=view)
    if view == "namespaces":
        out.namespaces = await _namespaces(input, reader)
    elif view in ("rows", "removal_lapsed"):
        if not await declassifies(input.org, input.namespace):
            raise _refused_label(input.namespace)
        rows, cursor = await (_rows if view == "rows" else _removal_lapsed)(input, reader)
        out.rows, out.next_cursor = rows, cursor
    elif view == "target_counts":
        if await authz.row_reach(input.org, input.namespace, Role.ADMIN) is not True:
            raise _refused_target(input.namespace)
        out.counts = [await _target_counts(input, reader)]
    else:
        if not await answers_for_target(input.org, input.namespace):
            raise _refused_target(input.namespace)
        if view == "external_content" and input.writer is None:
            out.external = await _external(input)
        else:
            out.declared, out.next_cursor = await _declared(input, reader)
    return out


async def _namespaces(
    input: GovernanceLabelledListInput, reader: _Reader
) -> list[LabelledNamespace]:
    """The label namespaces whose declassify role the caller holds, and the targets it
    administers or holds the declassify role of, each role's first `NAMESPACES_MAX` by
    name."""
    org = input.org
    names = await namespace_labels.review_names(org)
    out: list[LabelledNamespace] = []
    held = 0
    for name in sorted(names.label_namespaces):
        if held >= NAMESPACES_MAX:
            break
        if await declassifies(org, name):
            held += 1
            total, _, _ = await labelled_outputs_waiting(org, name, 0, None)
            out.append(LabelledNamespace(namespace=name, role="declassify", pending=total))
    targets = names.targets | await namespace_labels.lapsed_targets(org) | {input.namespace}
    counts = {"target_admin": 0, "target_declassify": 0}
    for target in sorted(targets):
        if naming.is_shadow(target) or naming.is_reserved_name(target):
            continue
        if await authz.row_reach(org, target, Role.ADMIN) is True:
            role = "target_admin"
        elif await declassifies(org, target):
            role = "target_declassify"
        else:
            continue
        if counts[role] >= NAMESPACES_MAX:
            continue
        counts[role] += 1
        pending = None
        if target in names.review:
            pending = (await labelled_outputs_waiting(org, target, 0, None))[0]
        out.append(LabelledNamespace(namespace=target, role=role, pending=pending))  # type: ignore[arg-type]
    del reader
    return out


async def _rows(
    input: GovernanceLabelledListInput, reader: _Reader
) -> tuple[list[LabelledRow], str | None]:
    """The live rows labelled with the label namespace, in the targets the caller reads,
    the newest first."""
    org, name = input.org, input.namespace
    incarnation = (await namespace_labels.facts(org, [name]))[name].incarnation
    sets = await store.sets_naming(org, [f"{name}#{incarnation}"])
    shadows = [s for s in sorted(sets) if await reader.viewer(naming.target_of(s))]
    if not shadows:
        return [], None
    ids = sorted({i for s in shadows for i in sets[s]})
    rows = store.Rows(names=tuple(shadows), sets=tuple(ids))
    return await _page(input, reader, rows, lapses=_Lapses({}), cited=True)


async def _removal_lapsed(
    input: GovernanceLabelledListInput, reader: _Reader
) -> tuple[list[LabelledRow], str | None]:
    """The live rows that carry a lapsed removal entry of the namespace, in the targets
    the caller reads, the newest first."""
    org, name = input.org, input.namespace
    entries = await namespace_labels.entries_naming(org, [name])
    lapses = await _Lapses.of(org, [e for e in entries if e.namespace == name])
    targets = sorted({r.target for r, _ in lapses.reasons.values()})
    kept = [t for t in targets if await reader.viewer(t)]
    if not kept:
        return [], None
    names = tuple(n for t in kept for n in (t, naming.shadow_of(t)))
    lapsed = tuple(sorted(e for e, (r, _) in lapses.reasons.items() if r.target in kept))
    return await _page(input, reader, store.Rows(names=names, lapsed=lapsed), lapses=lapses)


async def _page(
    input: GovernanceLabelledListInput,
    reader: _Reader,
    rows: store.Rows,
    *,
    lapses: _Lapses,
    cited: bool = False,
) -> tuple[list[LabelledRow], str | None]:
    limit = min(input.limit, LIST_LIMIT_MAX)
    after = _decode(input.cursor) or store.FIRST
    found = await store.page(input.org, rows, limit=limit, after=after)
    more = len(found) > limit
    found = found[:limit]
    derived = await _derived(input.org, found, reader) if cited and found else {}
    out: list[LabelledRow] = []
    for row in found:
        named, other = await reader.split(
            label_scope.entry_namespace(e)
            for e in row.input_namespaces
            if not label_scope.is_person_entry(e)
        )
        persons = any(label_scope.is_person_entry(e) for e in row.input_namespaces)
        whole = await reader.admits(row)
        if whole:
            _note(row)
        items, unread = derived.get((row.table, row.id), ([], 0))
        out.append(
            LabelledRow(
                kind=store.TABLES[row.table].kind,
                id=row.id,
                target=naming.target_of(row.namespace),
                title=row.title if whole else None,
                label_namespaces=named,
                unreadable_namespaces=other + int(persons and not whole),
                lapsed=await lapses.of_row(row, reader),
                run=row.run,
                writer=row.writer,
                written_at=row.written_at,
                derived_from=items,
                derived_from_unreadable=unread,
            )
        )
    last = found[-1] if more and found else None
    cursor = None if last is None else _encode([last.written_at, last.table, last.id])
    return out, cursor


def _note(row: store.Selected) -> None:
    if row.table == "loom.memory":
        read_receipts.note_memory(
            row.namespace,
            row.title,
            version=row.version,
            label_set_id=row.label_set_id,
            reach_removed=row.reach_removed,
        )
    elif row.table == "loom.documents":
        read_receipts.note_document(
            row.namespace,
            row.id,
            revision=0,
            doc_version=row.version,
            label_set_id=row.label_set_id,
            reach_removed=row.reach_removed,
        )
    else:
        request_work.note_served(row.namespace)


async def _derived(
    org: str, rows: Sequence[store.Selected], reader: _Reader
) -> dict[tuple[str, str], tuple[list[DerivedItem], int]]:
    """Each row's cited items: those a read of the item would serve the caller, with
    their titles, and how many others (unreadable, deleted or never stored), which are
    never named. At most three statements for the page: the writes' audit rows, then one
    title read per item kind."""
    memory_ids = {r.id for r in rows if r.table == "loom.memory"}
    uris = {r.id for r in rows if r.table == "loom.documents"}
    if not memory_ids and not uris:
        return {}
    targets = {naming.target_of(r.namespace) for r in rows}
    oldest = min(to_naive_utc(r.written_at) for r in rows)
    refs = await store.cited(org, targets, memory_ids=memory_ids, uris=uris, oldest=oldest)
    parsed = {k: [parse_ref(x) for x in v] for k, v in refs.items()}
    wanted: set[tuple[str, str, str]] = set()
    for cited in parsed.values():
        for ref in cited:
            if ref.namespace and ref.key and await reader.viewer(ref.namespace):
                wanted.add((ref.kind, ref.namespace, ref.key))
    titles: dict[tuple[str, str, str], tuple[str, str, int]] = {}
    if wanted:
        params: dict[str, Any] = {}
        condition = await label_scope.where(
            params, org=org, targets=sorted({n for _, n, _ in wanted})
        )
        titles = await store.cited_titles(org, sorted(wanted), condition, params)
    out: dict[tuple[str, str], tuple[list[DerivedItem], int]] = {}
    for r in rows:
        key = (r.id, "") if r.table == "loom.memory" else ("", r.id)
        items: list[DerivedItem] = []
        unread = 0
        for ref in parsed.get(key, []):
            held = titles.get((ref.kind, ref.namespace, ref.key))
            if held is None:
                unread += 1
                continue
            stored_in, title, version = held
            if ref.kind == "memory":
                read_receipts.note_memory(stored_in, ref.key, version=version)
            else:
                read_receipts.note_document(stored_in, ref.key, revision=0, doc_version=version)
            items.append(
                DerivedItem(kind=ref.kind, namespace=ref.namespace, id=ref.key, title=title)
            )
        out[(r.table, r.id)] = (items, unread)
    return out


async def _target_counts(input: GovernanceLabelledListInput, reader: _Reader) -> LabelledCount:
    """The target's rows the caller does not read: shadow rows of a label set it does not
    read, and rows carrying a lapsed entry it does not hold. Numbers only."""
    target = input.namespace
    scope = await reader.scope(target)
    shadow = naming.shadow_of(target)
    readable = sorted({*scope.shadows.get(shadow, ()), *scope.withhold.get(shadow, ())})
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
    input: GovernanceLabelledListInput, reader: _Reader
) -> tuple[list[DeclaredRow], str | None]:
    """The target's writes declared complete, or one writer's writes of external content
    on one day, the newest first; a title only for a row the caller reads whole."""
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
        cap=limit + _RIGHT_AFTER,
        writer=None if complete else input.writer,
        day=None if complete else input.day,
        before=_decode(input.cursor),
    )
    more = len(writes) > limit
    writes = writes[:limit]
    refs = {
        ("memory" if w.memory_id else "knowledge", target, w.memory_key or w.source_uri)
        for w in writes
        if w.memory_key or w.source_uri
    }
    titles: dict[tuple[str, str, str], tuple[str, str, int]] = {}
    if refs:
        params: dict[str, Any] = {}
        condition = await label_scope.where(params, org=org, targets=[target])
        titles = await store.cited_titles(org, sorted(refs), condition, params)
    out: list[DeclaredRow] = []
    for w in writes:
        kind = "memory" if w.memory_id else "knowledge"
        held = titles.get((kind, target, w.memory_key or w.source_uri))
        named, other = await reader.split(w.excluded)
        out.append(
            DeclaredRow(
                kind="memory" if w.memory_id else "document",
                id=w.memory_id or w.source_uri,
                title=None if held is None else held[1],
                writer=w.actor,
                written_at=w.ts,
                run=w.run,
                excluded_namespaces=named,
                excluded_unreadable=other,
            )
        )
    last = writes[-1] if more and writes else None
    cursor = None if last is None else _encode([last.ts, last.memory_id, last.source_uri])
    return out, cursor


# --- The worklist kind and the backlog ------------------------------------------------


def _bound() -> datetime:
    return datetime.now(UTC) - timedelta(days=LISTS_DAYS_MAX)


async def labelled_outputs_waiting(
    org: str, namespace: str, limit: int, caller: Caller | None
) -> tuple[int, bool, list[Entry]]:
    """The `labelled_output` items of `namespace`, the longest waiting first: as a label
    namespace whose declassify role the caller holds, one per run and label set of its
    rows in each target that asks for review and that the caller reads; as such a target
    whose admin or declassify-role holder the caller is, one per run with a Declared
    complete write since the run's last review. An entry holds no count and no title."""
    del caller  # the role checks read the request's caller
    names = await namespace_labels.review_names(org)
    entries: list[Entry] = []
    if names.review:
        entries += await _labelled_rows(org, namespace, names)
        if namespace in names.review and await answers_for_target(org, namespace):
            entries += await _declared_complete(org, namespace)
    entries.sort(key=lambda e: (to_naive_utc(e.waiting_since), e.target_key, e.ref))
    return len(entries), False, entries[: max(0, limit)]


async def _labelled_rows(org: str, name: str, names: namespace_labels.ReviewNames) -> list[Entry]:
    if name not in names.label_namespaces or not await declassifies(org, name):
        return []
    incarnation = (await namespace_labels.facts(org, [name]))[name].incarnation
    sets = await store.sets_naming(org, [f"{name}#{incarnation}"])
    out: list[Entry] = []
    for shadow in sorted(sets):
        target = naming.target_of(shadow)
        if target not in names.review:
            continue
        if await authz.row_reach(org, target, Role.VIEWER) is not True:
            continue
        waiting = await store.waiting_runs(org, shadow, sorted(sets[shadow]))
        for (run, _), since in sorted(waiting.items()):
            out.append(_entry("labelled_rows", target, run, since))
    return out


async def _declared_complete(org: str, target: str) -> list[Entry]:
    runs = await store.declared_runs(org, target, bound=_bound(), cap=LIST_LIMIT_MAX)
    return [_entry("declared_complete", target, run, since) for run, since in runs]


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
    waiting: every run and label set of the shadow rows of a target that asks for review,
    and every run with a Declared complete write into one since its last review."""
    names = await namespace_labels.review_names(org)
    items = 0
    oldest: datetime | None = None
    for target in sorted(names.review):
        shadow = naming.shadow_of(target)
        sets = await namespace_labels.shadow_sets(org, [shadow])
        ids = sorted({set_id for set_id, _ in sets.get(shadow, ())})
        waiting = list((await store.waiting_runs(org, shadow, ids)).values())
        runs = await store.declared_runs(org, target, bound=_bound(), cap=LIST_LIMIT_MAX)
        waiting += [to_naive_utc(since) for _, since in runs]
        items += len(waiting)
        if waiting:
            first = min(waiting)
            oldest = first if oldest is None else min(oldest, first)
    return items, oldest


__all__ = [
    "NAMESPACES_MAX",
    "backlog",
    "handle_governance_labelled_list",
    "labelled_outputs_waiting",
]
