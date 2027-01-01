"""`governance.declassify`: remove namespaces from the labels of selected rows of a target,
first as a dry run, then as a confirm of the dry run's preview hash
(docs/architecture/labels.md, "Declassify").

A declassification is a person's decision. It drops a namespace only for a caller who reads
it and holds its declassify role (the namespace's admin role, or membership of the group
its settings name). Only the current incarnation's entries go: an entry of an earlier
incarnation, and a person's entry, stay. The dry run shows a title only for a row the
caller's own label scope admits, and counts the rest by how many of their label namespaces
the caller does not read. Its `preview_sha256` covers the selected rows' versions, so a
confirm whose selection changed since is refused `preview_changed`. A filter whose tags
name a people tag of a decision selects no `high` memory, on the dry run and the confirm
alike (`store.selector_sql`), and its answer reports no store figures; `items` name such
a memory.

A confirm rewrites each row through its table's writer, under the name its new label
selects: the target's derived shadow while the label names a namespace, the target once
it is empty. A rewritten row keeps its writer as its actor. It is not atomic across rows:
a failure part-way leaves the rows written so far declassified, a row that changed after
the confirm's selection was read is left as it was (`declassified` then counts fewer
rows than `count`), and the next dry run shows the rest under a new hash. The audit row
and the journal record count the rows written, and are written for those rows even when
a later row fails. A journal record that cannot be written is logged and counted
(`governance_journal.record_widening`), as for any widening record written after its
change: the rows stand, and the answer, or a row's refusal, is what the caller gets.

`Reader` and `note_read` are what this op and the labelled lists share: what the caller
reads, decided once per request, the title an answer gives a row, a document's as a read
of the document serves it, and the read receipt of a row whose title an answer carries.
"""

from __future__ import annotations

import functools
import logging
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, get_args

from server.auth import authz, namespace_labels
from server.auth.context import caller_in, current_auth
from server.auth.fail_closed import note_answered_unverified
from server.core import ch, governance_journal, label_scope, naming, request_work
from server.core.datetimes import as_aware_utc, iso_utc_ms, to_naive_utc
from server.core.error_summary import error_summary
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    PreconditionFailedError,
    ScopeTooLargeError,
)
from server.core.field_classes import Cut
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope, RemovalRule
from server.core.listed_names import quoted_name
from server.identity.domain import widening
from server.knowledge.app import copy_freshness, field_masking
from server.memory.api.models_declassify import (
    LISTS_DAYS_MAX,
    DeclassifyTitle,
    GovernanceDeclassifyInput,
    GovernanceDeclassifyOutput,
    UnreadableGroup,
)
from server.memory.app import declassify_places, labels, read_receipts, run_reads, webhooks
from server.memory.app.provenance import writer_actor
from server.memory.domain import labels as label_rules
from server.memory.domain.decision_filters import names_people
from server.memory.domain.labels import TITLE_MAX, ItemKind
from server.memory.store import declassify as store
from server.memory.store import label_removals
from server.memory.store.rows import MemoryRow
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
# How long after its time stamp a write's audit row has surely landed: an op's audit row
# is an unawaited insert, flushed within `ch_batched_insert_wait_max_ms` (at most 1 s), and
# the replica that stamped it may run ahead of this one's clock.
# not a setting: the flush bound plus a margin for clock skew
LANDED_S: Final = 60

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


def is_bot() -> bool:
    """Whether the request runs under the bot rules: a declassify role is a person's."""
    auth = current_auth()
    return auth is not None and label_rules.writer_of(run_reads.claims_of(auth))[0] == "bot"


def refuse_bots() -> None:
    """403 for a request under the bot rules."""
    if is_bot():
        raise AuthInsufficientError(BOT_TEXT)


def _reach(org: str) -> namespace_labels.ReachAt:
    """The caller's reach of a namespace at a role, as the declassify role's checks take
    it: each refuses or hides on anything but True, so a verdict whose grant could not be
    read marks the request the server's."""

    async def reach(namespace: str, role: Role) -> bool | None:
        verdict = await authz.row_reach(org, namespace, role)
        if verdict is None:
            note_answered_unverified()
        return verdict

    return reach


async def holds_role(org: str, namespace: str, role: str) -> bool:
    """Whether the caller holds `namespace`'s declassify role `role`."""
    return await namespace_labels.holds_declassify_role(
        org, namespace, role, subject=caller_in(org), reach=_reach(org)
    )


async def declassifies(org: str, namespace: str) -> bool:
    """Whether the caller reads `namespace` and holds its declassify role, with no
    refusal."""
    return await namespace_labels.declassifies_namespace(
        org, namespace, subject=caller_in(org), reach=_reach(org)
    )


async def authorize_drop(org: str, names: Iterable[str]) -> None:
    """Each of `names` is read by the caller, else 404 as a missing namespace, and its
    declassify role is held, else 403 naming the role. The roles come from the org's
    cached settings: the confirm reads the names' incarnations once, after this check."""
    wanted = sorted(set(names))
    for name in wanted:
        verdict = await authz.row_reach(org, name, Role.VIEWER)
        if verdict is not True:
            if verdict is None:
                note_answered_unverified()
            raise NotFoundError(f"namespace {quoted_name(name)} not found")
    roles = await namespace_labels.settings_of(org, wanted)
    for name in wanted:
        role = roles[name].declassify_role
        if not await holds_role(org, name, role):
            raise AuthInsufficientError(
                f"Declassifying {quoted_name(name)} needs its declassify role ({role})."
            )


async def answers_for_target(org: str, target: str) -> bool:
    """Whether the caller administers `target` or holds its declassify role: the readers of
    its Declared complete and External content writes. A refusal an admin check that could
    not be read decided marks the request the server's."""
    verdict = await authz.row_reach(org, target, Role.ADMIN)
    if verdict is True:
        return True
    held = await declassifies(org, target)
    if not held and verdict is None:
        note_answered_unverified()
    return held


# --- What the caller reads ------------------------------------------------------------


def _cut_title(title: str) -> bool:
    """Whether a statement may have cut `title` at TITLE_MAX characters, so that it can end
    inside a value."""
    return len(title) >= TITLE_MAX


@dataclass
class Reader:
    """What the caller reads in one request, each fact decided once: the namespaces it
    reads, those whose declassify role it holds, its label scope of each target, and the
    document addresses a read leaves out; and the title an answer gives a row it reads
    whole, a document's as a read of the document serves it (`titles`)."""

    org: str
    _reads: dict[str, bool] = field(default_factory=dict)
    _roles: dict[str, bool] = field(default_factory=dict)
    _scopes: dict[str, LabelScope] = field(default_factory=dict)
    _hidden: dict[tuple[str, str], bool] = field(default_factory=dict)

    async def viewer(self, namespace: str) -> bool:
        """Whether the caller reads `namespace`; a namespace hidden because its grant could
        not be read marks the request the server's."""
        if namespace not in self._reads:
            verdict = await authz.row_reach(self.org, namespace, Role.VIEWER)
            if verdict is None:
                note_answered_unverified()
            self._reads[namespace] = verdict is True
        return self._reads[namespace]

    async def declassifies(self, namespace: str) -> bool:
        if namespace not in self._roles:
            self._roles[namespace] = await declassifies(self.org, namespace)
        return self._roles[namespace]

    async def scope(self, target: str) -> LabelScope:
        if target not in self._scopes:
            self._scopes[target] = await label_scope.scope(self.org, [target])
        return self._scopes[target]

    async def _labels_admit(self, row: store.Selected | store.Head) -> bool:
        """Whether the caller's label scope of the row's target admits `row`, judged by its
        label set, its entries (a capped shadow's sets are judged by them) and its
        removals. A memory row, listed or a declared write's head, is judged with its writer
        on the memory rows' terms, so the caller reads a row it wrote under a set it reads
        on its own rows alone (`LabelScope.own_only`), and no version an open publication
        request lets in, as the cited memories' heads are read
        (`labelled_list._memory_heads`); a document names no writer."""
        scope = await self.scope(naming.target_of(row.namespace))
        cols = {
            "namespace": row.namespace,
            "label_set_id": row.label_set_id,
            "input_namespaces": row.input_namespaces,
            "reach_removed": row.reach_removed,
        }
        if row.table == "loom.memory":
            cols["actor"] = row.writer
            return label_scope.admits(
                cols, label_scope.without_requested(scope), table="loom.memory"
            )
        return label_scope.admits(cols, scope)

    async def served(self, rows: Iterable[store.Selected | store.Head]) -> None:
        """Decide at once, for the documents of `rows` the caller's label scope admits and
        not yet decided, whether a read serves their address (`copy_freshness.kept_at`: one
        read of what is withheld, then at most one tags read a namespace), so `admits`
        reads nothing for them."""
        asked = {
            (r.namespace, r.item_key)
            for r in rows
            if r.table == "loom.documents" and await self._labels_admit(r)
        }
        asked.difference_update(self._hidden)
        if asked:
            kept = set(await copy_freshness.kept_at(self.org, sorted(asked)))
            self._hidden.update((at, at not in kept) for at in asked)

    async def admits(self, row: store.Selected | store.Head) -> bool:
        """Whether the caller reads `row` whole: its label scope of the row's target admits
        it, and a document's address is one a read serves (`served`: a copy whose
        connection nobody verified within the bound, or a document of a native source while
        its withhold applies, is served by no read). A row it does not read whole is listed
        with no title, as one of a namespace the caller does not read. A list decides its
        documents with one `served` call first."""
        if not await self._labels_admit(row):
            return False
        if row.table != "loom.documents":
            return True
        await self.served([row])
        return not self._hidden[(row.namespace, row.item_key)]

    async def titles(self, rows: Sequence[store.Selected | store.Head]) -> list[str]:
        """The title an answer gives each of `rows`, which the caller reads whole: a
        document's as a read of the document serves it, each spelling of a value it holds
        under a field class hidden from the request reading MASKED, under the namespace
        that stores it; a memory's or a block's key as stored, which holds no facet value.
        A statement cuts a title at TITLE_MAX characters, so one that long is masked as a
        text cut at its end. At most two reads of values (`field_masking.masked_texts`):
        one for the titles under the bound and one for those at it, each of the documents
        stored where a name is hidden, none elsewhere. Raises `FieldClassesUnavailable`
        where the classes cannot be read: a list and a dry run store nothing, so they
        serve nothing. The `loom.read.masked_values` counter counts the titles masked,
        those of a call that is refused afterwards included."""
        out = [r.title for r in rows]
        documents = [i for i, r in enumerate(rows) if r.table == "loom.documents"]
        for cut in (Cut.NONE, Cut.END):
            at = [i for i in documents if _cut_title(rows[i].title) == bool(cut)]
            texts = [((rows[i].namespace, rows[i].item_key), rows[i].title) for i in at]
            masked = await field_masking.masked_texts(self.org, texts, "list", cut=cut)
            for i, m in zip(at, masked, strict=True):
                out[i] = m.text
        return out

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

    async def unread(self, entries: Iterable[str]) -> int:
        """How many namespaces of `entries` (label entries, removal entries) the caller does
        not read; a person's entry counts as one."""
        names: set[str] = set()
        persons = 0
        for e in entries:
            if label_scope.is_person_entry(e):
                persons = 1
                continue
            removal = label_scope.removal_key(e)
            names.add(removal[0] if removal is not None else label_scope.entry_namespace(e))
        return (await self.split(names))[1] + persons


def note_read(row: store.Selected | store.Head) -> None:
    """Record a row whose title an answer carries as read, with its label columns."""
    set_id, removed = row.label_set_id, row.reach_removed
    if row.table == "loom.memory":
        read_receipts.note_memory(
            row.namespace,
            row.item_key,
            version=row.version,
            label_set_id=set_id,
            reach_removed=removed,
        )
    elif row.table == "loom.documents":
        read_receipts.note_document(
            row.namespace,
            row.item_key,
            revision=row.revision,
            doc_version=row.version,
            label_set_id=set_id,
            reach_removed=removed,
        )
    else:
        request_work.note_served_row(row.namespace, label_set_id=set_id, reach_removed=removed)


# --- Selection ------------------------------------------------------------------------


def drop_terms(incarnations: Mapping[str, int]) -> tuple[list[str], list[str]]:
    """The label entries and removal entries a drop of each namespace (at its current
    incarnation) removes."""
    entries = sorted(f"{n}#{i}" for n, i in incarnations.items())
    removals = sorted(f"{e}:{rule}" for e in entries for rule in RULES)
    return entries, removals


async def _lapsed_entries(org: str, target: str, rule: str | None) -> list[label_scope.Removal]:
    """The target's removal entries that lapsed, of `rule` when named, from its entries as
    stored now."""
    entries = await namespace_labels.entries_of(org, [target])
    lapsed = await namespace_labels.lapsed_of(org, entries)
    return [r for r, _ in lapsed.values() if rule is None or r.rule == rule]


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


async def _view(
    org: str, rows: Sequence[store.Selected]
) -> tuple[list[DeclassifyTitle], bool, list[UnreadableGroup]]:
    """The dry run's titles of the rows the caller reads whole (`Reader.titles`), whether
    more were left out, and the rest grouped by how many of their namespaces the caller
    does not read."""
    reader = Reader(org)
    await reader.served(rows)
    titled: list[store.Selected] = []
    truncated = False
    groups: Counter[int] = Counter()
    for row in rows:
        if await reader.admits(row):
            if len(titled) < DRY_RUN_TITLES_MAX:
                titled.append(row)
            else:
                truncated = True
            continue
        unread = await reader.unread([*row.input_namespaces, *row.reach_removed])
        groups[max(1, unread)] += 1
    titles: list[DeclassifyTitle] = []
    for row, title in zip(titled, await reader.titles(titled), strict=True):
        titles.append(DeclassifyTitle(kind=_kind(row), id=row.id, title=title))
        note_read(row)
    unreadable = [
        UnreadableGroup(unreadable_namespaces=u, rows=n) for u, n in sorted(groups.items())
    ]
    return titles, truncated, unreadable


def _carries_items(row: store.Selected) -> bool:
    """Whether `row`'s label carries per-item entries: its id is not that of its entries
    alone (`label_scope.label_identity`). A narrowed label holds entries only, so it would
    serve the row to readers its items refuse: a declassification never selects such a row."""
    return row.label_set_id != label_scope.label_identity(row.input_namespaces, 0)


def _kind(row: store.Selected) -> ItemKind:
    return store.TABLES[row.table].kind


# --- The handler ----------------------------------------------------------------------


@read_receipts.records_receipts()
async def handle_governance_declassify(
    input: GovernanceDeclassifyInput,
) -> GovernanceDeclassifyOutput:
    """Dry run or confirm a declassification of `input.namespace`'s rows (module
    docstring). The transport checked viewer on the target. The selection reads every live
    row of the target and its derived shadow whatever the caller reads, and its condition
    on the label columns prunes nothing by the tables' sort keys, so the rows and bytes it
    reads grow with rows that carry no dropped entry, which it neither lists nor counts,
    those of label sets the caller does not read among them; a confirm's writes read the
    rows at each key under both names. The request holds its store figures back first,
    where the org may hold a labelled row (`request_work.withhold_store_parts_in`)."""
    refuse_bots()
    org, target = input.org, input.namespace
    await request_work.withhold_store_parts_in(org)
    if input.reviewed:
        return await _reviewed(input)
    if input.filter is not None and names_people(input.filter.tags):
        # A read that names a person reports no store figures.
        request_work.withhold_store_parts()
    # The selection reads the target's and its shadow's rows whatever the caller is served,
    # and the rows it passes over count in its figures: decide by the org first.
    await request_work.withhold_store_parts_in(org)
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
    rows = [r for r in rows if not _carries_items(r)]
    preview = preview_hash(input, drop_entries, (r.hashed for r in rows))
    if input.dry_run:
        titles, truncated, unreadable = await _view(org, rows)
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
    written: list[_Written] = []
    try:
        await _rewrite(org, target, rows, drop_entries, written)
    finally:
        # Every row written widens what its readers are served: its audit row and journal
        # record are written for it even when a later row refused, before the estimate.
        if written:
            await _record(input, preview, drop=drop, written=written)
            await _lower_summary(org, target, [w.row for w in written], drop_removals)
    return _answer(
        input,
        count=len(rows),
        preview=preview,
        dropped=drop,
        declassified=len(written),
        moved=_moved(written),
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


def lists_bound() -> datetime:
    """The oldest time the lists and a review read the audit log from: 90 days back."""
    return datetime.now(UTC) - timedelta(days=LISTS_DAYS_MAX)


async def reviewed_writes(org: str, target: str, run: str, *, cap: int) -> list[store.Declared]:
    """The oldest first of `target`'s Declared complete writes of `run` ('' for none) since
    the run's last review, stamped at least `LANDED_S` before the read, at most `cap`:
    what a reviewed confirm marks, read as a decision with sequential consistency. Every
    write stamped that early has landed, so the newest one marked covers no write the
    read missed; a later one waits for the next review."""
    bound = lists_bound()
    landed = to_naive_utc(datetime.now(UTC) - timedelta(seconds=LANDED_S))
    with ch.sequential_reads(), ch.decision_reads():
        reviewed = as_aware_utc(await store.last_review(org, target, run, bound=bound))
        # The writes after the newest one marked, in the statement: a write stamped at that
        # time was marked, and an audit time holds milliseconds. A page of `cap` is then
        # whole, so a cut at its end is seen.
        return await store.declared(
            org,
            target,
            "complete",
            since=max(reviewed + timedelta(milliseconds=1), bound),
            cap=cap,
            run=run,
            before=(landed, "", ""),  # a cursor at `landed`: the writes stamped before it
            oldest_first=True,
        )


async def _reviewed(input: GovernanceDeclassifyInput) -> GovernanceDeclassifyOutput:
    """Mark one run's Declared complete writes into the target reviewed as they are, at
    most `REVIEWED_WRITES_MAX` of them, the oldest first: its `labelled_output` item
    settles once a review marks the last, until a later declared write of the run.
    Rewrites nothing."""
    org, target = input.org, input.namespace
    if not await answers_for_target(org, target):
        raise AuthInsufficientError(
            f"Reviewing the Declared complete writes of {quoted_name(target)} needs admin or its "
            "declassify role."
        )
    cap = store.REVIEWED_WRITES_MAX
    writes = await reviewed_writes(org, target, input.run or "", cap=cap + 1)
    if len(writes) > cap:
        # The oldest `cap`, less those stamped at the time of the first one left out: a
        # review marks through a time, so it takes every write of that time or none. The
        # next review marks the rest.
        cut = writes[cap].ts
        writes = [w for w in writes[:cap] if w.ts < cut]
    preview = preview_hash(
        input, [], ([w.ts.isoformat(), w.memory_id or w.source_uri, w.revision] for w in writes)
    )
    if input.dry_run:
        return _answer(input, count=len(writes), preview=preview)
    if input.preview_sha256 != preview:
        raise PreconditionFailedError(CHANGED_TEXT, reason="preview_changed")
    # The review hashes only writes that have surely landed (`reviewed_writes`) and marks
    # them up to the newest one it hashed, never up to its own time (`store.last_review`):
    # a later write still waits. Its audit row alone settles the run, so a failure to
    # write it answers an error.
    body = _body(input, preview, drop=[], count=len(writes), moved=0)
    body["reviewed_through"] = iso_utc_ms(max((w.ts for w in writes), default=None))
    await _audit(input, body, strict=True)
    return _answer(input, count=len(writes), preview=preview)


# --- The confirm ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Written:
    """A row a confirm rewrote, and whether it moved from the shadow to the target."""

    row: store.Selected
    moved: bool


def _moved(written: Sequence[_Written]) -> int:
    return sum(w.moved for w in written)


def _ids(written: Sequence[_Written]) -> dict[str, list[str]]:
    """The ids of the rows written, by kind, each sorted."""
    out: dict[str, list[str]] = {}
    for w in written:
        out.setdefault(_kind(w.row), []).append(w.row.id)
    return {kind: sorted(ids) for kind, ids in sorted(out.items())}


async def _rewrite(
    org: str,
    target: str,
    rows: Sequence[store.Selected],
    drop_entries: Sequence[str],
    written: list[_Written],
) -> None:
    """Rewrite each row with the drop applied, each new label set stored first, adding each
    row rewritten to `written` once its new version is stored, before what follows it can
    fail: a row that moved since the selection is left, and a refusal stops at the row it
    refused."""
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
    for _, label in planned:
        # A set this process stored already is not written again (`record_write`). The
        # rows keep every entry but the dropped ones as stored, an earlier incarnation's
        # too, which no reader holds.
        await labels.record_write(org, target, label, actor=actor, as_stored=True)
    for row, label in planned:
        moved = not label.entries and naming.is_shadow(row.namespace)
        await declassify_places.place(
            org, target, row, label, functools.partial(written.append, _Written(row, moved))
        )


def drop_items_label(row: MemoryRow) -> label_rules.LabelSet:
    """The label `drop_items` stores `row` with: the row's label, written by a person, as a
    disclosure stores it, with the row's run (`label_rules.disclosed_by_person`)."""
    entries, removed = label_rules.row_label(row)
    return label_rules.disclosed_by_person(entries, removed, derived_from_run=row.derived_from_run)


async def drop_items(org: str, target: str, row: MemoryRow) -> label_rules.LabelSet | None:
    """A labelled memory row of `target`'s shadow disclosed in place: rewritten through
    this op's writer (`declassify_places.place`) with its label's namespace entries and
    removals as they are, and neither its item set nor a kept entry, its new label set
    stored first. Once the label names nothing, the row moves to the target, read by every
    reader of it, and is announced to the target's webhooks as a write there is. The label
    the new version is stored with; None when the row moved since it was read, which
    leaves it as it was."""
    selected = store.Selected(
        table="loom.memory",
        key=(row.namespace, row.agent, row.user_id, row.session_id, row.memory_key),
        version=int(row.version),
        id=str(row.memory_id),
        title=row.memory_key,
        input_namespaces=tuple(row.input_namespaces),
        reach_removed=tuple(row.reach_removed),
        label_set_id=int(row.label_set_id),
        run=row.derived_from_run,
        writer=row.actor,
        written_at=row.updated_at or row.created_at,
        first_written_at=row.created_at,
    )
    label = drop_items_label(row)
    await labels.record_write(org, target, label, actor=writer_actor() or "")
    landed: list[bool] = []
    moved = await declassify_places.place(org, target, selected, label, lambda: landed.append(True))
    if moved is not None:
        await webhooks.announce([moved])
    return label if landed else None


async def _lower_summary(
    org: str, target: str, written: Sequence[store.Selected], drop_removals: Sequence[str]
) -> None:
    """Lower the estimate of each dropped removal entry by the rows rewritten that carried
    it. An entry is never cleared here: the label upkeep worker's count clears one. A
    failure is logged and leaves the estimate: it plans the recount and decides no read."""
    dropped = set(drop_removals)
    carried = Counter(e for r in written for e in r.reach_removed if e in dropped)
    if not carried:
        return
    try:
        entries = await namespace_labels.entries_of(org, [target])
        lowered = [
            replace(e, est_rows=max(0, e.est_rows - carried[e.entry]))
            for e in entries
            if carried.get(e.entry) and not e.cleared
        ]
        await label_removals.write_entries(org, lowered)
    except Exception as e:  # noqa: BLE001 — the rows and their audit row stand; the recount corrects the estimate
        log.warning("declassify: removal estimates left as they were: %s", error_summary(e))


async def _audit(
    input: GovernanceDeclassifyInput, subject: dict[str, Any], *, strict: bool = False
) -> None:
    """The confirm's `governance.declassified` audit row; `strict` raises when it is not
    written."""
    emit = audit.emit_strict if strict else audit.emit
    await emit(
        EVENT,
        org=input.org,
        namespace=input.namespace,
        actor=writer_actor() or "",
        subject=subject,
    )


def _body(
    input: GovernanceDeclassifyInput, preview: str, *, drop: Sequence[str], count: int, moved: int
) -> dict[str, Any]:
    """What the audit row and the journal record hold: the selector's digest, the dropped
    namespaces and counts, never a title."""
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
    input: GovernanceDeclassifyInput,
    preview: str,
    *,
    drop: Sequence[str],
    written: Sequence[_Written],
) -> None:
    """The confirm's audit row, then its widening record in the governance journal, each
    counting the rows written. The audit row also names each row written by its kind and
    id, which names no content: at most `declassify_rows_max` ids, more than a journal
    record holds. A record that fails is logged and counted and leaves the rows rewritten
    (`governance_journal.record_widening`), so the confirm answers what it wrote, or the
    refusal that stopped it."""
    count, moved = len(written), _moved(written)
    body = _body(input, preview, drop=drop, count=count, moved=moved)
    await _audit(input, {**body, "rows": _ids(written)})
    body.pop("reason")
    change = governance_journal.Change(
        kind=OP,
        effect="widening",
        org=input.org,
        namespace=input.namespace,
        filed_on="namespace",
        body=body,
        actor=writer_actor() or "",
    )
    await governance_journal.record_widening(change, what=OP)


__all__ = [
    "BOT_TEXT",
    "CHANGED_TEXT",
    "DRY_RUN_TITLES_MAX",
    "EVENT",
    "LANDED_S",
    "Reader",
    "answers_for_target",
    "authorize_drop",
    "declassifies",
    "drop_items",
    "drop_terms",
    "handle_governance_declassify",
    "holds_role",
    "is_bot",
    "lists_bound",
    "note_read",
    "preview_hash",
    "refuse_bots",
    "reviewed_writes",
    "selector_value",
]
