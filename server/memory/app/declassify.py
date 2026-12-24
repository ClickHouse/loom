"""`governance.declassify`: remove namespaces from the labels of selected rows of a target,
first as a dry run, then as a confirm of the dry run's preview hash
(docs/architecture/labels.md, "Declassify").

A declassification is a person's decision. It drops a namespace only for a caller who reads
it and holds its declassify role (the namespace's admin role, or membership of the group
its settings name). Only the current incarnation's entries go: an entry of an earlier
incarnation, and a person's entry, stay. The dry run shows a title only for a row the
caller's own label scope admits, and counts the rest by how many of their label namespaces
the caller does not read. Its `preview_sha256` covers the selected rows' versions, so a
confirm whose selection changed since is refused `preview_changed`.

A confirm rewrites each row through its table's writer, under the name its new label
selects: the target's derived shadow while the label names a namespace, the target once
it is empty. It is not atomic across rows: a failure part-way leaves the rows written so
far declassified, and the next dry run shows the rest under a new hash. The audit row and
the journal record are written once every row landed.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, get_args

from server.auth import authz, namespace_labels, sharing
from server.auth.context import current_auth
from server.core import governance_journal, label_scope, naming, request_work
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    PreconditionFailedError,
    ScopeTooLargeError,
)
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope, RemovalRule
from server.identity.domain import widening
from server.memory.api.models_declassify import (
    LISTS_DAYS_MAX,
    DeclassifyTitle,
    GovernanceDeclassifyInput,
    GovernanceDeclassifyOutput,
    UnreadableGroup,
)
from server.memory.app import labels, read_receipts, run_reads
from server.memory.app.provenance import writer_actor
from server.memory.domain import labels as label_rules
from server.memory.store import declassify as store
from server.memory.store import label_removals
from server.observability import audit
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

OP: Final = "governance.declassify"
EVENT: Final = "governance.declassified"
# The readable titles a dry run lists at most.
# not a setting: a page
DRY_RUN_TITLES_MAX: Final = 50
RULES: Final[tuple[RemovalRule, ...]] = get_args(RemovalRule)

BOT_TEXT: Final = (
    "Declassifying is a person's decision; a bot or service token cannot hold the declassify role."
)
CHANGED_TEXT: Final = (
    "The selection changed since the dry run; run the dry run again and confirm its new "
    "preview hash."
)


def _too_large(n: int) -> ScopeTooLargeError:
    return ScopeTooLargeError(
        f"The selection holds more than {n} rows (declassify_rows_max); narrow it by time "
        "range or run."
    )


# --- Authorization --------------------------------------------------------------------


def refuse_bots() -> None:
    """403 for a request under the bot rules: a declassify role is a person's."""
    auth = current_auth()
    if auth is not None and label_rules.writer_of(run_reads.claims_of(auth))[0] == "bot":
        raise AuthInsufficientError(BOT_TEXT)


async def holds_role(org: str, namespace: str, role: str) -> bool:
    """Whether the caller holds `namespace`'s declassify role `role`: its admin role
    ('admin'), or membership of the group `role` names ('group:<id>')."""
    if role == "admin":
        return await authz.row_reach(org, namespace, Role.ADMIN) is True
    auth = current_auth()
    subject = str(getattr(auth, "subject", "") or "")
    return bool(subject) and role in await sharing.groups_of(org, subject)


async def declassifies(org: str, namespace: str) -> bool:
    """Whether the caller reads `namespace` and holds its declassify role, with no
    refusal."""
    if await authz.row_reach(org, namespace, Role.VIEWER) is not True:
        return False
    role = (await namespace_labels.facts(org, [namespace]))[namespace].declassify_role
    return await holds_role(org, namespace, role)


async def authorize_drop(org: str, names: Iterable[str]) -> None:
    """Each of `names` is read by the caller, else 404 as a missing namespace, and its
    declassify role is held, else 403 naming the role."""
    wanted = sorted(set(names))
    for name in wanted:
        if await authz.row_reach(org, name, Role.VIEWER) is not True:
            raise NotFoundError(f"namespace {name} not found")
    roles = await namespace_labels.facts(org, wanted)
    for name in wanted:
        role = roles[name].declassify_role
        if not await holds_role(org, name, role):
            raise AuthInsufficientError(f"Declassifying {name} needs its declassify role ({role}).")


async def answers_for_target(org: str, target: str) -> bool:
    """Whether the caller administers `target` or holds its declassify role: the readers of
    its Declared complete and External content writes."""
    if await authz.row_reach(org, target, Role.ADMIN) is True:
        return True
    return await declassifies(org, target)


# --- Selection ------------------------------------------------------------------------


def drop_terms(incarnations: Mapping[str, int]) -> tuple[list[str], list[str]]:
    """The label entries and removal entries a drop of each namespace (at its current
    incarnation) removes."""
    entries = sorted(f"{n}#{i}" for n, i in incarnations.items())
    removals = sorted(f"{e}:{rule}" for e in entries for rule in RULES)
    return entries, removals


async def _lapsed_entries(org: str, target: str, rule: str | None) -> list[label_scope.Removal]:
    """The target's removal entries that lapsed, of `rule` when named."""
    entries = await namespace_labels.entries_of(org, [target])
    facts = await namespace_labels.grant_facts(org, target, {e.namespace for e in entries})
    gone = label_scope.lapsed(entries, facts)
    return [e for e in entries if e.entry in gone and (rule is None or e.rule == rule)]


async def _drop_set(input: GovernanceDeclassifyInput) -> tuple[list[str], list[str] | None]:
    """The namespaces the call drops and, for a lapsed filter, the lapsed removal entries a
    row must carry one of. A lapsed filter with no namespace named drops the lapsed
    namespaces whose declassify role the caller holds, none when it holds no such role."""
    lapsed_filter = input.filter is not None and input.filter.lapsed
    if not lapsed_filter:
        await authorize_drop(input.org, input.drop_namespaces)
        return sorted(set(input.drop_namespaces)), None
    assert input.filter is not None
    gone = await _lapsed_entries(input.org, input.namespace, input.filter.lapsed_rule)
    if input.drop_namespaces:
        await authorize_drop(input.org, input.drop_namespaces)
        drop = sorted(set(input.drop_namespaces))
    else:
        drop = sorted(
            [n for n in sorted({e.namespace for e in gone}) if await declassifies(input.org, n)]
        )
    return drop, sorted(e.entry for e in gone if e.namespace in drop)


def _selector(input: GovernanceDeclassifyInput, lapsed: list[str] | None) -> store.Selector:
    if input.items:
        return store.Selector(items=tuple((i.kind, i.id) for i in input.items))
    if input.run is not None:
        return store.Selector(run=input.run)
    f = input.filter
    assert f is not None
    return store.Selector(
        run=f.run,
        tags=tuple(f.tags),
        source_class=f.source_class,
        writer=f.writer,
        since=f.since,
        until=f.until,
        lapsed=tuple(lapsed) if lapsed is not None else None,
    )


def selector_value(input: GovernanceDeclassifyInput) -> dict[str, Any]:
    """The call's selector as canonical JSON values: what the preview hash and the audit
    row's digest take."""
    if input.items:
        return {"items": sorted([i.kind, i.id] for i in input.items)}
    if input.run is not None:
        return {"run": input.run, "reviewed": input.reviewed}
    assert input.filter is not None
    return {"filter": input.filter.model_dump(mode="json")}


def preview_hash(
    input: GovernanceDeclassifyInput, drop_entries: Sequence[str], rows: Iterable[Sequence[Any]]
) -> str:
    """The preview hash of a selection: the call's target and selector, the entries it
    drops, and each selected row's table, key and version. Counts and titles are not
    hashed, so a title edited since the dry run does not refuse its confirm; a new row, a
    new version or another drop does."""
    return widening.decision_hash(
        {
            "op": OP,
            "org": input.org,
            "namespace": input.namespace,
            "selector": selector_value(input),
            "drop": sorted(drop_entries),
            "rows": sorted([list(r) for r in rows], key=repr),
        },
        grants=(),
    )


# --- The dry run's view ---------------------------------------------------------------


def _admitted(row: store.Selected, scope: LabelScope) -> bool:
    """Whether the caller reads `row` whole: the label scope admits it, or its set is one
    the caller reads that the request's audience does not."""
    if label_scope.admits(
        {
            "namespace": row.namespace,
            "label_set_id": row.label_set_id,
            "reach_removed": row.reach_removed,
        },
        scope,
    ):
        return True
    return row.label_set_id in scope.withhold.get(row.namespace, ())


class Readable:
    """The caller's reach of label namespaces, each decided once per request."""

    def __init__(self, org: str) -> None:
        self.org = org
        self._known: dict[str, bool] = {}

    async def reads(self, namespace: str) -> bool:
        if namespace not in self._known:
            self._known[namespace] = await authz.row_reach(self.org, namespace, Role.VIEWER) is True
        return self._known[namespace]

    async def unread(self, entries: Iterable[str]) -> int:
        """How many namespaces of `entries` (label entries, removal entries) the caller does
        not read; a person's entry counts as one."""
        names: set[str] = set()
        persons = 0
        for e in entries:
            if label_scope.is_person_entry(e):
                persons = 1
                continue
            names.add(label_scope.entry_namespace(e.rpartition(":")[0] if ":" in e else e))
        missing = [n for n in sorted(names) if not await self.reads(n)]
        return len(missing) + persons


def _note(row: store.Selected) -> None:
    """Record a row whose title the answer carries as read."""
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
        request_work.note_served_row(
            row.namespace, label_set_id=row.label_set_id, reach_removed=row.reach_removed
        )


async def _view(
    org: str, target: str, rows: Sequence[store.Selected]
) -> tuple[list[DeclassifyTitle], bool, list[UnreadableGroup]]:
    """The dry run's titles of the rows the caller reads whole, whether more were left out,
    and the rest grouped by how many of their namespaces the caller does not read."""
    scope = await label_scope.scope(org, [target])
    readable = Readable(org)
    titles: list[DeclassifyTitle] = []
    truncated = False
    groups: Counter[int] = Counter()
    for row in rows:
        if _admitted(row, scope):
            if len(titles) < DRY_RUN_TITLES_MAX:
                titles.append(DeclassifyTitle(kind=_kind(row), id=row.id, title=row.title))
                _note(row)
            else:
                truncated = True
            continue
        unread = await readable.unread([*row.input_namespaces, *row.reach_removed])
        groups[max(1, unread)] += 1
    unreadable = [
        UnreadableGroup(unreadable_namespaces=u, rows=n) for u, n in sorted(groups.items())
    ]
    return titles, truncated, unreadable


def _kind(row: store.Selected) -> Any:
    return store.TABLES[row.table].kind


# --- The handler ----------------------------------------------------------------------


@read_receipts.records_receipts()
async def handle_governance_declassify(
    input: GovernanceDeclassifyInput,
) -> GovernanceDeclassifyOutput:
    """Dry run or confirm a declassification of `input.namespace`'s rows (module
    docstring). The transport checked viewer on the target."""
    refuse_bots()
    org, target = input.org, input.namespace
    if input.reviewed:
        return await _reviewed(input)
    drop, lapsed = await _drop_set(input)
    if not drop:
        # A lapsed filter with no role to drop on answers as an empty selection: the answer
        # never says whether lapsed rows exist.
        empty = preview_hash(input, [], [])
        return _answer(input, count=0, preview=empty)
    incarnations = {n: f.incarnation for n, f in (await namespace_labels.facts(org, drop)).items()}
    drop_entries, drop_removals = drop_terms(incarnations)
    cap = int(settings.declassify_rows_max)
    rows = await store.select(
        org,
        target,
        _selector(input, lapsed),
        entries=drop_entries,
        removals=drop_removals,
        cap=cap + 1,
    )
    if len(rows) > cap:
        raise _too_large(cap)
    preview = preview_hash(input, drop_entries, (r.hashed for r in rows))
    if input.dry_run:
        titles, truncated, unreadable = await _view(org, target, rows)
        return _answer(
            input,
            count=len(rows),
            preview=preview,
            titles=titles,
            truncated=truncated,
            unreadable=unreadable,
            dropped=drop,
        )
    if input.preview_sha256 != preview:
        raise PreconditionFailedError(CHANGED_TEXT, reason="preview_changed")
    written, moved = await _rewrite(org, target, rows, drop_entries)
    await _lower_summary(org, target, written, drop_removals)
    await _record(input, preview, drop=drop, count=len(rows), moved=moved)
    return _answer(
        input,
        count=len(rows),
        preview=preview,
        dropped=drop,
        declassified=len(written),
        moved=moved,
    )


def _answer(
    input: GovernanceDeclassifyInput,
    *,
    count: int,
    preview: str,
    titles: list[DeclassifyTitle] | None = None,
    truncated: bool = False,
    unreadable: list[UnreadableGroup] | None = None,
    dropped: Sequence[str] = (),
    declassified: int = 0,
    moved: int = 0,
) -> GovernanceDeclassifyOutput:
    return GovernanceDeclassifyOutput(
        audience=input.audience,
        dry_run=input.dry_run,
        count=count,
        titles=titles or [],
        titles_truncated=truncated,
        unreadable=unreadable or [],
        dropped_namespaces=list(dropped),
        preview_sha256=preview,
        declassified=declassified,
        moved_to_target=moved,
    )


async def _reviewed(input: GovernanceDeclassifyInput) -> GovernanceDeclassifyOutput:
    """Mark one run's Declared complete writes into the target reviewed as they are: its
    `labelled_output` item settles until a later declared write of the run. Rewrites
    nothing."""
    org, target, run = input.org, input.namespace, input.run or ""
    if not await answers_for_target(org, target):
        raise AuthInsufficientError(
            f"Reviewing the Declared complete writes of {target} needs admin or its "
            "declassify role."
        )
    bound = datetime.now(UTC) - timedelta(days=LISTS_DAYS_MAX)
    since = await store.last_review(org, target, run, bound=bound)
    cap = int(settings.declassify_rows_max)
    writes = await store.declared(
        org, target, "complete", since=max(_aware(since), bound), cap=cap + 1, run=run
    )
    writes = [w for w in writes if _aware(w.ts) > _aware(since)]
    if len(writes) > cap:
        raise _too_large(cap)
    preview = preview_hash(
        input, [], ([w.ts.isoformat(), w.memory_id or w.source_uri] for w in writes)
    )
    if input.dry_run:
        return _answer(input, count=len(writes), preview=preview)
    if input.preview_sha256 != preview:
        raise PreconditionFailedError(CHANGED_TEXT, reason="preview_changed")
    await _audit(input, preview, drop=[], count=len(writes), moved=0)
    return _answer(input, count=len(writes), preview=preview)


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


# --- The confirm ----------------------------------------------------------------------


async def _rewrite(
    org: str, target: str, rows: Sequence[store.Selected], drop_entries: Sequence[str]
) -> tuple[list[store.Selected], int]:
    """Rewrite each row with the drop applied, each new label set stored first. Returns
    the rows rewritten (a row that moved since the selection is left) and how many moved
    to the target."""
    from server.memory.app import declassify_places

    drop = frozenset(drop_entries)
    planned: list[tuple[store.Selected, label_rules.LabelSet]] = []
    for row in rows:
        entries, removed = label_rules.declassified(row.input_namespaces, row.reach_removed, drop)
        planned.append(
            (
                row,
                label_rules.LabelSet(
                    entries=entries,
                    reach_removed=removed,
                    writer_rule="person",
                    writer_kind="person",
                    derived_from_run=row.run,
                ),
            )
        )
    actor = writer_actor() or ""
    stored: set[int] = set()
    for _, label in planned:
        if labels.carries_label(label) and label.label_set_id not in stored:
            stored.add(label.label_set_id)
            await labels.record_write(org, target, label, actor=actor)
    written: list[store.Selected] = []
    moved = 0
    for row, label in planned:
        if not await declassify_places.place(org, target, row, label):
            continue
        written.append(row)
        if not label.entries and naming.is_shadow(row.namespace):
            moved += 1
    return written, moved


async def _lower_summary(
    org: str, target: str, written: Sequence[store.Selected], drop_removals: Sequence[str]
) -> None:
    """Lower the estimate of each dropped removal entry by the rows rewritten that carried
    it. An entry is never cleared here: the label upkeep worker's count clears one."""
    dropped = set(drop_removals)
    carried = Counter(e for r in written for e in r.reach_removed if e in dropped)
    if not carried:
        return
    entries = await namespace_labels.entries_of(org, [target])
    lowered = [
        replace(e, est_rows=max(0, e.est_rows - carried[e.entry]))
        for e in entries
        if carried.get(e.entry) and not e.cleared
    ]
    await label_removals.write_entries(org, lowered)


async def _audit(
    input: GovernanceDeclassifyInput, preview: str, *, drop: Sequence[str], count: int, moved: int
) -> None:
    await audit.emit(
        EVENT,
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor() or "",
        subject=_body(input, preview, drop=drop, count=count, moved=moved),
    )


def _body(
    input: GovernanceDeclassifyInput, preview: str, *, drop: Sequence[str], count: int, moved: int
) -> dict[str, Any]:
    """What the audit row and the journal record hold: ids, the selector's digest and
    counts, never a title."""
    return {
        "target": input.namespace,
        "selector_sha256": sha256_value(selector_value(input)),
        "run": input.run or "",
        "reviewed": input.reviewed,
        "dropped": list(drop),
        "count": count,
        "moved": moved,
        "preview_sha256": preview,
        "reason": input.reason,
    }


async def _record(
    input: GovernanceDeclassifyInput, preview: str, *, drop: Sequence[str], count: int, moved: int
) -> None:
    """The confirm's audit row, then its widening record in the governance journal."""
    await _audit(input, preview, drop=drop, count=count, moved=moved)
    body = _body(input, preview, drop=drop, count=count, moved=moved)
    body.pop("reason")
    await governance_journal.record(
        governance_journal.Change(
            kind=OP,
            effect="widening",
            org=input.org,
            namespace=input.namespace,
            filed_on="namespace",
            body=body,
            actor=writer_actor() or "",
        )
    )


__all__ = [
    "BOT_TEXT",
    "CHANGED_TEXT",
    "DRY_RUN_TITLES_MAX",
    "EVENT",
    "answers_for_target",
    "authorize_drop",
    "declassifies",
    "drop_terms",
    "handle_governance_declassify",
    "holds_role",
    "preview_hash",
    "refuse_bots",
    "selector_value",
]
