"""The widening side of `loom reconcile` (`server/cli/journal_replay.py`): every widening
change the governance journal holds from the governance tables' replay start that the
restored store lacks is listed, each row of it as one `governance.restore_not_reapplied`
audit event filed where the change's own record was filed and naming what makes it again
(`governance_fields.REDO`). A restore never makes a widening change again: an admin decides
whether it still should hold.

Whether the restored store holds a change is decided from its rows as restored, read before
any restrictive record is made again: a replay writes a newer version of a row, which would
read as holding a lost widening of another of its fields. A row written after the change was
recorded holds it or a later change of the row; an older one holds it when it holds the
change's values. The outbox is never asked: a backup copies its tables one after another, so
a restored outbox row says nothing about the table the change was made in.

A change's event is filed on its namespace, its org (`-` namespace) or the deployment (`-`,
`-`), as its record was, so `audit.list` shows it to whoever may read that scope; one filed
on a namespace the restore lacks is filed on its org, naming the namespace. Its request id is
the restore's id (`restore_id`) and the row's place, so a second run of the same restore
finds the events the first wrote and writes none again. The subject names ids only: the
row's key, the members a set gained, the record and its change, never a value.

A change the deployment's configuration made (its record carries the configuration
generation, `governance_journal.configuration`) gets no event: the configuration writes it
again at the next start, and the report lists it as re-applied from configuration.

It also names the windows in which a change may be in no record: a governed field that
joined the journal after its table group's replay start (`coverage`).
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import islice
from typing import TYPE_CHECKING, Any, Final

from server.cli.journal_replay import (
    GroupPoint,
    Opened,
    earliest,
    family,
    replay_start,
)
from server.cli.restore_report import ConfigurationHeld, NotReapplied, ScimSummary, Uncovered
from server.core import governance_journal_store as journal_store
from server.core import governance_replay
from server.core.backup_groups import group_of
from server.core.ch import query_tag, sequential_reads
from server.core.error_summary import error_with_code
from server.core.governance_fields import (
    GOVERNED_FIELDS,
    REDO,
    TABLE_KEYS,
    holds,
    redo_key,
    widened,
)

if TYPE_CHECKING:
    from server.cli.journal_replay import JournalRun

EVENT: Final = "governance.restore_not_reapplied"
# Keys one head read names, per table.
HEADS_BATCH: Final = 1_000
# The most characters of a set's members one event names; the rest are counted.
MEMBERS_SHOWN: Final = 300
_DIRECTORY: Final = frozenset({"principal_groups", "scim_users"})
_WRITTEN_SQL: Final = (
    "SELECT request_id FROM loom.audit_log "
    "WHERE org IN {orgs:Array(String)} AND event_type = {event:String} "
    "AND ts >= {since:DateTime64(3)} AND startsWith(request_id, {prefix:String})"
)

Heads = dict[tuple[str, tuple[Any, ...]], dict[str, Any]]


def selected(record: Opened, points: Sequence[GroupPoint]) -> bool:
    """A widening record a restore may have lost: committed at or after the governance
    tables' replay start, whatever its own table's group."""
    return record.committed_at >= replay_start(points, "governance")


def restore_id(restored: str, points: Sequence[GroupPoint]) -> str:
    """The same for every run of one restore: the store and its points."""
    doc = {"restored": restored, "points": sorted([p.group, p.point.isoformat()] for p in points)}
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _rows(record: Opened) -> list[Mapping[str, Any]]:
    return [e for e in record.body.get("rows") or () if isinstance(e, Mapping)]


def _key(table: str, entry: Mapping[str, Any]) -> Mapping[str, Any] | None:
    key = entry.get("key")
    names = TABLE_KEYS[table].names
    return key if isinstance(key, Mapping) and key.keys() >= set(names) else None


def _readable(table: str) -> bool:
    """Whether the table's head is read by its key here: a Postgres head keyed apart from
    its record is not."""
    return governance_replay.head_store(table) == "clickhouse" or governance_replay.pg_writable(
        table
    )


def checkable(table: str, entry: Mapping[str, Any]) -> bool:
    """Whether the restored row of a record's entry is read by its key: one that is not is
    listed unchecked, for an admin to confirm before redoing it."""
    return _key(table, entry) is not None and _readable(table)


async def read_heads(records: Iterable[Opened], restored: str, *, ch: Any) -> Heads | None:
    """The restored row of every key the records name in the restored store, read once per
    table in batches, before any record is made again. None when a read failed, which it
    prints: no widening change is then listed, and the run fails once."""
    keys: dict[str, dict[tuple[Any, ...], Mapping[str, Any]]] = defaultdict(dict)
    for record in records:
        table = f"loom.{record.kind}"
        if family(record.kind) != "field" or governance_replay.head_store(table) != restored:
            continue
        for entry in _rows(record):
            if checkable(table, entry):
                keys[table][governance_replay.key_of(table, entry["key"])] = entry["key"]
    heads: Heads = {}
    try:
        for table, named in keys.items():
            listed = list(named.values())
            for i in range(0, len(listed), HEADS_BATCH):
                found = await governance_replay.heads(
                    table, listed[i : i + HEADS_BATCH], ch=ch, tag="reconcile.journal.widening"
                )
                heads.update({(table, k): row for k, row in found.items()})
    except Exception as e:  # noqa: BLE001 — a listing must not stop the restrictive replay after it
        _not_listed(e)
        return None
    return heads


def _not_listed(e: Exception) -> None:
    print(
        f"  widening changes: not listed, a read failed: {error_with_code(e)}; run again",
        file=sys.stderr,
    )


def held(
    table: str, entry: Mapping[str, Any], heads: Heads, *, restored: str, at: datetime
) -> bool:
    """Whether the restored store holds one row of a widening record committed at `at`:
    always where its head is in a store that was not restored; never where its row cannot
    be read by its key (`checkable`), so an admin checks it."""
    if governance_replay.head_store(table) != restored:
        return True
    if not checkable(table, entry):
        return False
    head = heads.get((table, governance_replay.key_of(table, entry["key"])))
    if head is not None:
        drawn = governance_replay.written_at(head.get(governance_replay.version_column(table), 0))
        if drawn is not None and drawn > at:
            return True
    return holds(table, entry, head)


def filing(record: Opened, restored: set[tuple[str, str]]) -> tuple[str, str, str]:
    """The (org, namespace) a record's event is filed on, and the namespace it was filed on
    when the restore lacks it ('' otherwise): an event on a namespace that does not exist
    would be read by no one."""
    filed_on = record.doc.get("filed_on")
    org = record.org or "-"
    if filed_on == "deployment":
        return "-", "-", ""
    if filed_on == "org" or not record.namespace:
        return org, "-", ""
    if (record.org, record.namespace) not in restored:
        return org, "-", record.namespace
    return org, record.namespace, ""


def _shown(members: Sequence[str]) -> str:
    out: list[str] = []
    for i, m in enumerate(members):
        if out and len(", ".join([*out, m])) > MEMBERS_SHOWN:
            return f"{', '.join(out)} and {len(members) - i} more"
        out.append(m)
    return ", ".join(out)


def ids(table: str, entry: Mapping[str, Any], namespace: str) -> dict[str, str]:
    """The ids an event names: the row's key, but its org and the namespace it is filed on,
    and the members each set gained, counted where they are digests."""
    key = entry.get("key")
    out = {
        str(k): str(v)
        for k, v in (key if isinstance(key, Mapping) else {}).items()
        if k != "org" and not (k == "namespace" and v == namespace)
    }
    for name, fragment in (entry.get("fields") or {}).items():
        rule = GOVERNED_FIELDS.get((table, name))
        if rule is None or rule.kind != "set_diff" or not isinstance(fragment, Mapping):
            continue
        side = widened(rule)
        if listed := [str(m) for m in fragment.get(side) or ()]:
            hashed = rule.items == "jwks" or name.endswith("_sha256")
            out[name] = f"{len(listed)} {side}" if hashed else _shown(listed)
    return dict(islice(out.items(), 20))


@dataclass(frozen=True)
class _Edit:
    """One row a restrictive record changed."""

    at: tuple[datetime, int]
    record_id: str
    change_id: str
    fields: frozenset[str]


def _edits(records: Iterable[Opened]) -> dict[tuple[str, tuple[Any, ...]], list[_Edit]]:
    out: dict[tuple[str, tuple[Any, ...]], list[_Edit]] = defaultdict(list)
    for r in records:
        table = f"loom.{r.kind}"
        if family(r.kind) != "field":
            continue
        for entry in _rows(r):
            if (key := _key(table, entry)) is not None:
                edit = _Edit(
                    (r.committed_at, r.seq),
                    r.record_id,
                    _change_id(r),
                    frozenset(entry.get("fields") or ()),
                )
                out[(table, governance_replay.key_of(table, key))].append(edit)
    return out


def _related(edits: Sequence[_Edit], record: Opened, fields: frozenset[str]) -> tuple[str, str]:
    """The restrictive record of the same row and field just before the widening one,
    which it reverses, and the one just after, which supersedes it; '' for none. A change's
    own restrictive part is neither, and a row's creation or removal touches every field."""
    change_id = _change_id(record)
    at = (record.committed_at, record.seq)
    same = [
        e
        for e in edits
        if e.change_id != change_id and (e.fields & fields or "row" in e.fields | fields)
    ]
    before = max((e for e in same if e.at < at), key=lambda e: e.at, default=None)
    after = min((e for e in same if e.at > at), key=lambda e: e.at, default=None)
    return (before.record_id if before else ""), (after.record_id if after else "")


async def restored_namespaces(records: Iterable[Opened], *, ch: Any) -> set[tuple[str, str]]:
    """The namespaces the records were filed on that the restored registry holds."""
    from server.identity.store import namespaces as namespaces_repo

    wanted: dict[str, set[str]] = defaultdict(set)
    for r in records:
        if r.doc.get("filed_on") == "namespace" and r.namespace:
            wanted[r.org].add(r.namespace)
    found: set[tuple[str, str]] = set()
    for org, names in wanted.items():
        held = await namespaces_repo.classifications(org, sorted(names), ch=ch)
        found |= {(org, ns) for ns in held}
    return found


async def written(prefix: str, orgs: Iterable[str], since: datetime, *, ch: Any) -> set[str]:
    """The request ids of the events already written for this restore."""
    with sequential_reads():
        rows = await ch.query_all(
            _WRITTEN_SQL,
            params={"orgs": sorted(set(orgs)), "event": EVENT, "since": since, "prefix": prefix},
        )
    return {str(r["request_id"]) for r in rows}


async def report_widening(
    run: JournalRun, restored: str, heads: Heads | None, *, apply: bool, ch: Any
) -> int:
    """Each widening change from the governance replay start the restored store lacks, in
    the report and, with `apply`, as its audit event: how many failed. `heads` is None
    when their read failed, which fails the run once."""
    if heads is None:
        return 1
    lacking = [
        (record, n, entry)
        for record in sorted(run.widening, key=lambda r: (r.committed_at, r.seq))
        if family(record.kind) == "field" and selected(record, run.points)
        for n, entry in enumerate(_rows(record))
        if not held(f"loom.{record.kind}", entry, heads, restored=restored, at=record.committed_at)
    ]
    for record, n, entry in lacking:
        if generation := configured(record):
            _configured(run, record, n, entry, generation)
    lacking = [(r, n, e) for r, n, e in lacking if not configured(r)]
    if not lacking:
        return 0
    restore = restore_id(run.report.restored, run.points)
    with query_tag("reconcile.journal.widening"):
        try:
            places = await restored_namespaces((r for r, _, _ in lacking), ch=ch)
            filed = {r.record_id: filing(r, places) for r, _, _ in lacking}
            orgs = {org for org, _, _ in filed.values()}
            done = await written(f"{restore}:", orgs, earliest(run.points), ch=ch)
        except Exception as e:  # noqa: BLE001 — a listing must not stop the reconcile steps after it
            _not_listed(e)
            return 1
        return await _listed(run, restore, lacking, filed, done, apply=apply, ch=ch)


def configured(record: Opened) -> str:
    """The configuration generation a change the deployment's configuration made carries,
    '' for any other change."""
    return str(record.doc.get("config_generation") or "")


def _configured(
    run: JournalRun, record: Opened, n: int, entry: Mapping[str, Any], generation: str
) -> None:
    table = f"loom.{record.kind}"
    run.report.configuration.append(
        ConfigurationHeld(
            record_id=record.record_id,
            entry=n,
            kind=record.kind,
            committed_at=record.committed_at,
            org=record.org,
            namespace=record.namespace,
            fields=sorted(entry.get("fields") or ()),
            ids=ids(table, entry, record.namespace),
            generation=generation,
        )
    )
    print(
        f"  {record.kind} {record.record_id}#{n}: re-applied from configuration at "
        f"generation {generation}"
    )


async def _listed(
    run: JournalRun,
    restore: str,
    lacking: list[tuple[Opened, int, Mapping[str, Any]]],
    filed: Mapping[str, tuple[str, str, str]],
    done: set[str],
    *,
    apply: bool,
    ch: Any,
) -> int:
    """`lacking` in the report and, with `apply`, each as an audit event of the restore
    `restore` filed where `filed` says (`filing`), unless `done` holds its request id: how
    many events failed."""
    from server.erasure.app.replay import REPLAY_ACTOR
    from server.observability import audit

    report = run.report
    # The changes that also restrict: a widening record of one is its widening part.
    parts = {_change_id(r) for r in run.records} - {""}
    edits = _edits(run.records)
    scim: dict[str, ScimSummary] = {}
    failed = 0
    for record, n, entry in lacking:
        table = f"loom.{record.kind}"
        org, namespace, missing = filed[record.record_id]
        fields = frozenset(entry.get("fields") or ())
        redo = REDO[redo_key(record.kind, entry.get("key") or {})]
        key = _key(table, entry)
        row_edits = edits.get((table, governance_replay.key_of(table, key)), []) if key else []
        reverses, superseded_by = _related(row_edits, record, fields)
        request_id = f"{restore}:{record.record_id}:{n}"
        out = NotReapplied(
            restore_id=restore,
            record_id=record.record_id,
            entry=n,
            seq=record.seq,
            kind=record.kind,
            change_id=_change_id(record),
            committed_at=record.committed_at,
            fields=sorted(fields),
            ids=ids(table, entry, namespace),
            label=redo.label,
            control=redo.control,
            redo=redo.how,
            self_service=redo.self_service,
            part="widening part" if _change_id(record) in parts else "whole",
            checked=checkable(table, entry),
            reverses=reverses,
            superseded_by=superseded_by,
            namespace_missing=missing,
            filed=(org, namespace),
            event="already written" if request_id in done else "would write",
        )
        if apply and out.event == "would write":
            try:
                await audit.emit_strict(
                    EVENT,
                    org=org,
                    namespace=namespace,
                    actor=REPLAY_ACTOR,
                    subject=out.model_dump(mode="json", exclude={"filed", "event"}),
                    request_id=request_id,
                    ch=ch,
                )
                out.event = "written"
            except Exception as e:  # noqa: BLE001 — one event's failure must not strand the rest
                out.event = "failed"
                failed += 1
                print(f"  failed: {error_with_code(e)}", file=sys.stderr)
        report.widening.append(out)
        if superseded_by and record.record_id not in report.superseded:
            report.superseded.append(record.record_id)
        if reverses and (pair := (record.record_id, reverses)) not in report.reversals:
            report.reversals.append(pair)
        if record.kind in _DIRECTORY:
            _count_directory(scim, record, entry)
        print(f"  {record.kind} {record.record_id}#{n}: not re-applied, event {out.event}")
    report.widening_by_kind = dict(Counter(w.kind for w in report.widening))
    report.scim = list(scim.values())
    return failed


def _change_id(record: Opened) -> str:
    return str(record.doc.get("change_id") or "")


def _count_directory(
    scim: dict[str, ScimSummary], record: Opened, entry: Mapping[str, Any]
) -> None:
    """A directory change counted for its org's re-provisioning: a group's added members,
    or a user."""
    summary = scim.setdefault(record.org, ScimSummary(org=record.org, groups={}, users=0))
    if record.kind == "scim_users":
        summary.users += 1
        return
    group = str((entry.get("key") or {}).get("group_id") or "")
    added = (entry.get("fields") or {}).get("members") or {}
    summary.groups[group] = summary.groups.get(group, 0) + len(added.get("added") or ())


# -- coverage ---------------------------------------------------------------------------------


async def coverage(run: JournalRun, st: journal_store.JournalStore) -> None:
    """The window of each governed field that joined the journal after its table group's
    replay start: until every replica ran the build that journals it, a change of it was in
    no record, and the recovery target is not met."""
    for record in await st.coverage():
        body = journal_store.control_body(record)
        try:
            fleet_at = journal_store.parse_time(str(body.get("fleet_at")))
        except ValueError:
            continue
        late = [
            (replay_start(run.points, group_of(str(table))), f"{table}.{name or 'row'}")
            for table, name in body.get("fields") or ()
        ]
        late = [(start, what) for start, what in late if start < fleet_at]
        if not late:
            continue
        start = min(s for s, _ in late)
        what = ", ".join(sorted(w for _, w in late))
        run.report.not_met(f"changes of {what} before {fleet_at.isoformat()} are in no record")
        run.report.uncovered.append(
            Uncovered(
                start=start,
                end=fleet_at,
                what=f"journalled only from {fleet_at.isoformat()}: {what}",
                checklist=[
                    f"Make again each change of {what} made from {start.isoformat()} to "
                    f"{fleet_at.isoformat()}."
                ],
            )
        )
