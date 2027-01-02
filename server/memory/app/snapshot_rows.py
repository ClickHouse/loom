"""The memory rows a namespace snapshot reads and a restore writes back.

A snapshot selects every persisted loom.memory column except the identity of the
namespace it came from (org/namespace are the payload's); a restore re-emits each
snapshot row through the version-row builder (the single loom.memory writer) and
commits them with the typed insert, which refuses a row that is not a full version
row. Both column lists derive from the persisted columns, so a new column lands in
both at once (the registry test compares them to the schema).

A snapshot holds the labelled rows of the namespace's derived shadow its caller may read,
each with its label entries and removals; a restore stores a row with entries in the
target's shadow, as the write that labelled it did, and its label set and removal entries
before the rows (`record_labels`), so a restore serves no row to a reader its label
leaves out (docs/architecture/labels.md). A row whose label carries items or a person's
kept entry is a per-item row: a snapshot holds those its request's per-item scope serves,
apart, each with its items, and counts the kept rows it leaves out. Every row carries the
deployment's seal. A restore reinstates a row with the entries of the stored version it
matches in a namespace its caller administers, else with those its seal covers, and writes
any other row as its caller's content, settled by the caller's per-item reads
(`restore_plan`). It leaves out a decision's or another kind's row whose label is stored
apart, which no typed record would pair with in the shadow (`labels.kind_row_apart`), and
one matched to a stored version its caller is not served, wherever that version lies. A
restore that reads the stored versions holds its store figures back, as what it reads
follows versions its caller may not read (`_by_version`)."""

from __future__ import annotations

import functools
import json
from collections.abc import Collection, Container, Hashable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from typing import Any, Final, NamedTuple
from uuid import UUID

from pydantic import BaseModel

import server.memory.store as store
from server.auth import authz, machines, namespace_labels
from server.core import (
    label_scope,
    naming,
    per_item_scope,
    pg,
    pg_lease,
    request_work,
    secrets_at_rest,
    usage_counters,
)
from server.core.ch import uncounted_in_request
from server.core.datetimes import fits_datetime_column, to_naive_utc
from server.core.errors import (
    ChecksRequiredError,
    DerivationPendingError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.hashing import hash_text, served_row_value, sha256_value
from server.core.label_scope import ItemRef
from server.core.nesting import MAX_NESTING, nests_past, repeats_a_path
from server.core.per_item_scope import Rows
from server.identity.app.request_scope import request_narrowed
from server.knowledge.app import item_check
from server.memory.app import labels, suite_holds
from server.memory.domain import labels as label_rules
from server.memory.domain import protection
from server.memory.domain.delete_marks import copied_trace, set_aside_marked
from server.memory.domain.labels import LabelSet
from server.memory.domain.proposal_review import other_name
from server.memory.domain.redaction_lineage import is_content_hash
from server.memory.domain.refused_rows import RefusedRows
from server.memory.domain.review_policy import holds_fact
from server.memory.store import pg_memory, protection_gate, refusals
from server.memory.store.history import HistoryTarget
from server.memory.store.lifecycle import hear_new_rows
from server.memory.store.rows import (
    IdentityKey,
    KeyInNamespace,
    identity_key,
    json_column,
    key_in_namespace,
    parse_memory_value,
)
from server.settings import settings


def persisted_columns() -> tuple[str, ...]:
    """Every loom.memory column a version row carries, in schema order."""
    return store.MEMORY_PERSISTED_COLS


SNAPSHOT_COLUMNS: tuple[str, ...] = tuple(
    c
    for c in persisted_columns()
    # Capture provenance holds only for a write this deployment verified: a restored row
    # is the restorer's import, of no captured origin, and answers no idempotency key. A
    # label travels as its entries and removals: the set id is computed from the entries
    # again, and the cited run is one of the deployment that wrote the row.
    # A timer requested by a capture applies only to the original observation.
    if c
    not in (
        "org",
        "namespace",
        "memory_id",
        "capture_origin",
        "capture_sha256",
        "capture_demote_days",
        "client_op_id",
        "label_set_id",
        "derived_from_run",
    )
)
# Columns a snapshot selects as other than themselves: the usage counters a read serves
# (a statement selecting them joins `usage_counters.usage_join`), and ids and JSON as text.
_SELECTED_AS = {
    **{c: f"{expr} AS {c}" for c, expr in usage_counters.COUNTER_COLUMNS.items()},
    "cross_promoted_from_memory_id": (
        "toString(cross_promoted_from_memory_id) AS cross_promoted_from_memory_id"
    ),
    "conflict_with": "arrayMap(x -> toString(x), conflict_with) AS conflict_with",
    # The JSON column comes back as a dict from the client; the payload carries its text,
    # as the repository projection does (`toString(value_json)`).
    "value_json": "toString(value_json) AS value_json",
}
# The label columns the payload leaves out too, which `read_namespace` reads to refuse a
# labelled row until every build restores labels.
SNAPSHOT_SELECT = ",\n            ".join(
    _SELECTED_AS.get(c, c)
    for c in (
        *SNAPSHOT_COLUMNS,
        *(c for c in label_scope.HEAD_COLUMNS if c not in SNAPSHOT_COLUMNS),
    )
)
# Columns a restore sets itself; the rest are the source row's.
RESTORE_IDENTITY_OVERRIDES: frozenset[str] = frozenset(
    {
        "org",
        "namespace",
        "agent",
        "actor",
        "source_class",
        "version",
        "tombstoned_at",
        "content_sha256",
        # A restored row is the restorer's import, of no captured origin (`SNAPSHOT_COLUMNS`).
        "capture_origin",
        "capture_sha256",
        "capture_demote_days",
    }
)

_INT_COLUMNS = frozenset(
    {"version", "evidence_count", "recall_count", "reinforcement_count", "char_limit"}
)
_LIST_COLUMNS = frozenset(
    {
        "tags",
        "entities",
        "conflict_with",
        "files",
        "concepts",
        "applies_when",
        "readers",
        "input_namespaces",
        "reach_removed",
    }
)


# What a snapshot row's seal is made for (`secrets_at_rest.mac`).
SEAL_PURPOSE: Final = "namespace-snapshot"


@dataclass(frozen=True, slots=True)
class NamespaceRows:
    """What a snapshot reads of a namespace: the rows whose label carries no item and no
    kept entry (`rows`), the per-item rows the request serves, each with its items
    (`labelled`), and how many rows of the namespace kept for a person it leaves out
    (`kept_left_out`). Each list oldest first."""

    rows: list[dict[str, Any]]
    labelled: list[tuple[dict[str, Any], tuple[ItemRef, ...]]] = field(default_factory=list)
    kept_left_out: int = 0


async def read_namespace(ch: Any, *, org: str, namespace: str) -> NamespaceRows:
    """The live loom.memory rows of the namespace and of each derived shadow it reads,
    with every column `snapshot_fields` reads. Under Postgres, the heads the authority
    holds (every persisted column): ClickHouse may not have a committed delete yet, or may
    never (a parked delivery). Only the rows the request's label scope admits: a snapshot
    exports what its caller may read. Until every live build restores a row with its label
    (`labels.derivation_gated`), a row that carries a label, a removal or a cited run
    refuses the snapshot, as an older build's snapshot refuses it: that build would restore
    the row without its label, readable by every reader of the target.

    The per-item rows are read under the caller's own per-item check, every one it admits
    with no collection limit (`per_item_scope.checking_rows`), then served as the request's
    per-item scope says (`per_item_scope.current`): none, the caller's own (those its
    writer actor wrote), or every one, less the others' rows carrying an item of a
    collection whose limit refuses the caller (`per_item_scope.refusing`, named in
    `applied`). What it leaves out is counted by the documents of the caller's label sets,
    each once, under the key a left-out document is counted by
    (`per_item_scope.left_out_key`, as `namespace_labels._note_taken` counts it),
    whichever rows carry it: those a limit refuses, and under a rows mode that leaves rows
    of them out, every one; a row kept for a person that carries no document counts by its
    memory id. The label sets of the per-item rows served are noted for the run's record
    of its reads, which a read that checks rows alone leaves to it. A call with no scope
    bound (a worker, a test) reads no per-item row, a kept one included, checks no item and
    counts nothing."""
    scope = per_item_scope.current()
    if scope.rows is Rows.NONE and not scope.counts:
        with label_scope.per_item_ceiling(Rows.NONE):
            read = await _namespace_rows(ch, org=org, namespace=namespace)
        return NamespaceRows([r for r in read.rows if not _kept(r)])
    with per_item_scope.checking_rows():
        found, label, kept = await _namespace_rows(ch, org=org, namespace=namespace, kept=True)
    shadow = naming.shadow_of(namespace)
    per_item = label.per_item.get(shadow, frozenset())
    rows: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for r in found:
        (held if _per_item_row(r, per_item) else rows).append(r)
    sets = {*per_item, *(int(r.get("label_set_id") or 0) for r in held)} - {0}
    carried = await labels.items_of_sets(org, [(shadow, s) for s in sorted(sets)])
    items = {s: found_items for (_, s), (_, found_items) in carried.items()}
    # Decided by the label sets the caller reads, not by the rows found.
    refused = await item_check.refused_mirrors(
        org, {i.mirror for s in per_item for i in items.get(s, ())}
    )
    # A rows mode narrower than `admitted` leaves rows of every set out.
    withheld = scope.rows is not Rows.ADMITTED
    left: set[Hashable] = {
        per_item_scope.left_out_key(i.mirror, i.source_uri)
        for s in per_item
        for i in items.get(s, ())
        if withheld or i.mirror in refused
    }
    served: list[tuple[dict[str, Any], tuple[ItemRef, ...]]] = []
    for r in held:
        its = items.get(int(r.get("label_set_id") or 0), ())
        own = bool(scope.own_actor) and str(r.get("actor") or "") == scope.own_actor
        clamped = any(i.mirror in refused for i in its)
        if (own and scope.rows is not Rows.NONE) or (scope.rows is Rows.ADMITTED and not clamped):
            served.append((r, its))
        elif not its:
            left.add(str(r["memory_id"]))
    for limit in sorted(set(refused.values())):
        per_item_scope.note_clamped(limit)
    per_item_scope.note_left_out(left)
    if served_sets := {int(r.get("label_set_id") or 0) for r, _ in served} - {0}:
        request_work.note_admitted({shadow: served_sets}, {})
    kept -= sum(1 for r, _ in served if _kept(r))
    return NamespaceRows(rows, served, max(kept, 0))


def _per_item_row(row: Mapping[str, Any], per_item: Container[int]) -> bool:
    """Whether a row read is a per-item row: its label set carries items, or its label holds
    a person's kept entry."""
    return int(row.get("label_set_id") or 0) in per_item or _kept(row)


def _kept(row: Mapping[str, Any]) -> bool:
    return any(label_scope.is_kept_entry(str(e)) for e in row.get("input_namespaces") or ())


class _Read(NamedTuple):
    """What `_namespace_rows` read: the rows the request's label scope admits, oldest
    first, that scope, and with `kept` asked, how many live rows of the derived shadow
    hold a person's kept entry, whoever may read them (else 0)."""

    rows: list[dict[str, Any]]
    label: label_scope.LabelScope
    kept: int


async def _namespace_rows(ch: Any, *, org: str, namespace: str, kept: bool = False) -> _Read:
    """The rows under the request's label condition. The request holds its store figures
    back by the scope and the org, decided before any row is read
    (`request_work.withhold_store_parts_under`): the ClickHouse scan reads the names whole
    and judges the rows after the merge, and a Postgres page takes the next heads by key
    and tests the condition on them alone (`pg_memory.served_heads_page`), so under either
    authority the rows and bytes read, the time and the pages taken grow with a row the
    condition leaves out. The kept count reads every row of the shadow, and runs apart
    from the request (`_kept_rows`)."""
    label = label_scope.without_requested(await label_scope.scope(org, [namespace]))
    await request_work.withhold_store_parts_under(org, label)
    shadow = naming.shadow_of(namespace)
    counted = await _kept_rows(ch, org, shadow) if kept else 0
    if pg.enabled():
        heads: list[dict[str, Any]] = []
        for name in label_scope.read_names(label, table="loom.memory"):
            after: IdentityKey | None = None
            while True:
                page, after = await pg_memory.served_heads_page(org, name, label, after=after)
                heads += page
                if after is None:
                    break
        rows = sorted(heads, key=lambda r: r["created_at"])
    else:
        # `ns` names the namespace of the usage totals joined to the rows.
        params: dict[str, Any] = {"org": org, "ns": namespace}
        where = label_scope.namespaces_sql(label, params, alias="memory", table="loom.memory")
        rows = list(
            await ch.query_all(
                f"""
                SELECT
                    toString(memory_id) AS memory_id,
                    {SNAPSHOT_SELECT}
                FROM loom.memory FINAL
                {usage_counters.usage_join("namespace")}
                WHERE org = {{org:String}}
                  AND {where}
                  AND tombstoned_at IS NULL
                ORDER BY created_at
                """,
                params=params,
            )
        )
    if any(label_scope.is_labelled(r) for r in rows) and not await labels.derivation_gated():
        raise PreconditionFailedError(
            "The namespace holds a memory with a label, a removal or a cited run, which a "
            "snapshot does not carry until every replica runs this release; nothing was "
            "exported. Take the snapshot once the upgrade is complete.",
            reason="labels_not_in_release",
        )
    return _Read(rows, label, counted)


async def _kept_rows(ch: Any, org: str, shadow: str) -> int:
    """How many live rows of the derived shadow `shadow` hold a person's kept entry, whoever
    may read them, in one statement counted in none of the request's figures
    (`ch.uncounted_in_request`), even where the request keeps them: the count reads every
    row of the shadow, so its cost follows rows the caller is not served."""
    with uncounted_in_request():
        if pg.enabled():
            return await pg_memory.kept_head_count(org, shadow)
        return await store.kept_row_count(org, shadow, ch=ch)


def seal_text(org: str, source_namespace: str, row: BaseModel) -> str:
    """The text a payload row's seal covers: the row as its model reads it, less the seal
    and the version number, which a JavaScript client rounds (`version_text` holds it
    exactly), and less every field at its default, so a payload a client wrote back with
    or without the defaults, or with a later build's default fields, reads the same, with
    the payload's org and source namespace. Times are read as UTC."""
    body = row.model_dump(exclude={"seal", "version"}, exclude_defaults=True)
    return json.dumps(
        {"org": org, "source_namespace": source_namespace, "row": body},
        sort_keys=True,
        separators=(",", ":"),
        default=_seal_value,
    )


def _seal_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return to_naive_utc(value).isoformat()
    raise TypeError(f"{type(value).__name__} is not part of a snapshot row")


def seal_rows(org: str, source_namespace: str, rows: Iterable[Any]) -> None:
    """Set each payload row's `seal` (`seal_text`), under the deployment's sealing root;
    none where the deployment holds none. 503 `sealing_unavailable` while the key manager
    has not unwrapped a configured root: a payload taken then would hold rows no restore
    can verify after their namespace is gone."""
    if not secrets_at_rest.configured():
        return
    for row in rows:
        row.seal = secrets_at_rest.mac(SEAL_PURPOSE, seal_text(org, source_namespace, row))


def snapshot_fields(r: Mapping[str, Any], keep: Container[str]) -> dict[str, Any]:
    """One loom.memory row (as `read_namespace` returns it) as payload fields: the
    columns in `keep` (the payload model's fields), None dropped, each coerced to
    its payload type."""
    data: dict[str, Any] = {"memory_id": str(r["memory_id"])}
    if "version_text" in keep and r.get("version") is not None:
        data["version_text"] = str(int(r["version"]))
    for c in SNAPSHOT_COLUMNS:
        if c not in keep:
            continue
        v = r.get(c)
        if v is None:
            continue
        if c == "content_sha256":
            v = hash_text(v)
        elif c == "cross_promoted_from_memory_id":
            v = store.uuid_or_none(v) or ""
        elif c == "pinned":
            v = bool(v)
        elif c in _LIST_COLUMNS:
            v = [str(x) for x in (v or [])]
        elif c in ("confidence", "temporal_confidence"):
            v = float(v)
        elif c in _INT_COLUMNS:
            v = int(v)
        elif isinstance(v, bytes):
            v = v.decode("utf-8", errors="replace")
        data[c] = v
    return data


@dataclass(frozen=True, slots=True)
class RestoredRow:
    """A payload row as a restore writes it: the label it is stored with, and the user and
    tags it is stored under where they are not the payload's. `new_items`: the label's
    items are stored as an item set before it (a row its seal verified, whose items the
    org may not hold yet)."""

    memory: Any
    label: LabelSet
    user_id: str | None = None
    tags: tuple[str, ...] | None = None
    new_items: bool = False
    # Written as its caller's content: no stored version or seal verified it.
    content: bool = False

    @classmethod
    def as_sent(cls, memory: Any) -> RestoredRow:
        """The row with the label its payload names (`row_label`)."""
        return cls(memory, row_label(memory))


@dataclass
class RestoreCounts:
    """What a restore's answer counts of the payload rows it could not verify: those it
    wrote as its caller's content, of them those kept in the caller's own scope or
    labelled by the caller's per-item reads, and those it did not write because an entry
    names another person; and of every payload row, the kind's or decision's rows it did
    not write because their label would store them apart (`labels.kind_row_apart`) or the
    stored version they matched is not served to the caller."""

    written_as_content: int = 0
    kept: int = 0
    labelled: int = 0
    skipped_foreign_person: int = 0
    skipped_kind_row_apart: int = 0

    def count(self, row: RestoredRow) -> None:
        """Count `row`, which the restore wrote."""
        if not row.content:
            return
        self.written_as_content += 1
        if _kept_label(row.label):
            self.kept += 1
        elif row.label.items:
            self.labelled += 1

    def nonzero(self) -> dict[str, int]:
        return {k: v for k, v in asdict(self).items() if v}


def restored_tag(snapshot_id: str) -> str:
    """The tag a restore adds to the rows it wrote as its caller's content and kept or
    labelled, which the dashboard's Memories list filters by."""
    return f"restored:{snapshot_id}"


async def restore_plan(
    memories: Sequence[Any],
    *,
    org: str,
    target: str,
    payload_org: str,
    source_namespace: str,
    snapshot_id: str,
    ch: Any,
) -> tuple[list[RestoredRow], RestoreCounts]:
    """Each payload row a restore into `target` writes, in payload order, with the label it
    is stored with, decided before the first write. Without recall phrases, a row whose
    id, version and text match a version in a namespace the caller administers takes its
    entries, removals and items (`_by_version`); else a row whose seal verifies
    (`seal_text`) takes its own; neither attributes nor refuses anything. Any other row is
    written as the caller's content: its namespace entries and removals, its items dropped,
    joined with what the caller's reads label a write of content into the target with and
    settled by its per-item reads (`labels.restore_reads`, `labels.restored_label`),
    keeping a person entry of the caller's own, filed under that person, and tagged
    (`restored_tag`) when kept or labelled. Such a row with a person entry, plain or kept,
    that names anyone else is not written. Nor is a decision's or another kind's row whose
    label is stored apart (`labels.kind_row_apart`), which would lie in the target's
    derived shadow beside no typed record, judged by the row and the label it was given
    alone; nor one matched to a stored version the caller is not served, wherever that
    version lies (`_unserved_kind_rows`). The counts it answers hold those alone: the
    caller counts each row once it is written (`RestoreCounts.count`). Raises 503 when a
    grant, the sealing root, the caller's reads or the label state cannot be read, and
    refuses as a write's label does (422 `label_too_wide` or `per_item_label_over_limit`)."""
    by_version = await _by_version(org, memories, ch=ch)
    unserved = await _unserved_kind_rows(org, memories, by_version)
    out: list[RestoredRow | None] = []
    content: list[tuple[int, Any]] = []
    # The id of each item set the sealed rows carry, read once per set.
    set_ids: dict[tuple[ItemRef, ...], int] = {(): 0}
    for i, m in enumerate(memories):
        # A stored answer hash cannot verify recall phrases. They need the seal
        # over the whole row or the same attribution as new caller content.
        if not m.applies_when and (hit := by_version.get(i)) is not None:
            out.append(RestoredRow(m, hit.label))
        elif m.seal and secrets_at_rest.mac_ok(
            SEAL_PURPOSE, seal_text(payload_org, source_namespace, m), m.seal
        ):
            items = _payload_items(m)
            if items not in set_ids:
                set_ids[items] = await labels.item_set_for(org, items)
            label = replace(row_label(m), items=items, item_set_id=set_ids[items])
            out.append(RestoredRow(m, label, new_items=bool(items)))
        else:
            out.append(None)
            content.append((i, m))
    counts = RestoreCounts()
    if content:
        ctx = labels.WriteContext.current(org, target, "namespace.restore")
        with labels.one_call():
            read, found = await labels.restore_reads(ctx)
            for i, m in content:
                out[i] = await _as_content(ctx, m, read, found, snapshot_id, counts)
    planned = [
        r
        for i, r in enumerate(out)
        if r is not None and i not in unserved and not _kind_row_apart(r)
    ]
    counts.skipped_kind_row_apart = sum(r is not None for r in out) - len(planned)
    return planned, counts


def _kind_row_apart(row: RestoredRow) -> bool:
    """Whether `row` would be a kind's or a decision's row stored in the target's derived
    shadow (`labels.kind_row_apart`), under the tags it is stored with."""
    tags = row.memory.tags if row.tags is None else row.tags
    return labels.kind_row_apart(row.label, row.memory.memory_type, tags)


async def _unserved_kind_rows(
    org: str, memories: Sequence[Any], matched: Mapping[int, _Matched]
) -> frozenset[int]:
    """The payload indexes of the decision's or other kind's rows (`labels.is_kind_row`, by
    the payload row's type and tags) whose matched stored version the caller is not
    served (`labels.served_by`, under its label scope of the version's namespace). A
    restore leaves each out whatever that version's label, so whether such a row is
    counted `skipped_kind_row_apart` says nothing of where a version the caller does not
    read lies: only whether the caller is served it, which a read of it answers. No scope
    is read when no kind's row matched."""
    kinds: dict[str, dict[int, list[HistoryTarget]]] = {}
    for i, hit in matched.items():
        m = memories[i]
        if labels.is_kind_row(m.memory_type, m.tags):
            kinds.setdefault(naming.target_of(hit.version.namespace), {})[i] = [hit.version]
    unserved: set[int] = set()
    for target, versions in sorted(kinds.items()):
        scope = await label_scope.scope(org, [target])
        served = await labels.served_by(org, versions, scope)
        unserved |= {i for i, version in served.items() if version is None}
    return frozenset(unserved)


async def _as_content(
    ctx: labels.WriteContext,
    m: Any,
    read: LabelSet,
    found: Any,
    snapshot_id: str,
    counts: RestoreCounts,
) -> RestoredRow | None:
    """`restore_plan`'s row for a payload row Loom could not verify, labelled as a write of
    content is by its caller's reads `read` and `found` (`labels.restore_reads`); None for
    one it does not write: one whose person entry names anyone but its caller, which would
    file the row in that person's scope."""
    sent = row_label(m)
    people = [e for e in sent.entries if label_scope.is_person_entry(e)]
    if not all(labels.held_by_writer(ctx, e) for e in people):
        counts.skipped_foreign_person += 1
        return None
    kept = [e for e in people if label_scope.is_kept_entry(e)]
    own = tuple(e for e in sent.entries if e not in kept)
    label = await labels.restored_label(ctx, (own, sent.reach_removed), read, found)
    if kept and not _kept_label(label):
        # The payload keeps the row for its caller alone, and so does the restore.
        label = replace(label, entries=tuple(sorted({*label.entries, *kept})))
    user = await labels.person_user(ctx, label, "-")
    if user:
        label = labels.stored_under(label, user)
    if not _kept_label(label) and not label.items:
        return RestoredRow(m, label, user_id=user or None, content=True)
    tags = tuple(dict.fromkeys((*m.tags, restored_tag(snapshot_id))))
    return RestoredRow(m, label, user_id=user or None, tags=tags, content=True)


def _payload_items(m: Any) -> tuple[ItemRef, ...]:
    """The items a payload's labelled row names, each once, sorted as a label holds them."""
    return tuple(sorted({ItemRef(i.mirror, i.source_uri) for i in getattr(m, "items", ())}))


# The largest integer a double holds exactly: a version above it, which a client that
# reads JSON numbers as doubles (JSON.parse) sends back, comes rounded.
_EXACT_IN_DOUBLE: Final = 2**53  # not a setting: the double's 53-bit significand


def _version_span(m: Any) -> tuple[int, int, int]:
    """The version a payload row names, and the first and last stored version it can stand
    for: its exact text; else its number, and past `_EXACT_IN_DOUBLE` every version within
    two of a double's units in the last place around it. A client that parsed the number
    as a double moved it by half a unit at most, and printing that double in its shortest
    digits by half a unit more, of a unit twice as wide past a power of two."""
    if m.version_text:
        v = int(m.version_text)
        return v, v, v
    v = int(m.version)
    slack = 1 << (v.bit_length() - 52) if v > _EXACT_IN_DOUBLE else 0
    return v, v - slack, v + slack


class _Matched(NamedTuple):
    """The stored version a payload row matched (`_by_version`), and the label it takes."""

    label: LabelSet
    version: HistoryTarget


async def _by_version(org: str, memories: Sequence[Any], *, ch: Any) -> dict[int, _Matched]:
    """By payload index, the stored version each row's memory id and version name, of `org`
    and whose content hash its text gives, in a namespace (or its derived shadow) the
    caller administers, with the label it takes: that version's entries and removals, and
    the items its label set carries, as stored. A row with no exact version takes the
    stored version of its text nearest the number it sends (`_version_span`). A stored
    version the caller does not administer verifies nothing; a grant that cannot be read
    refuses the restore (503), so no row is written as the caller's content for want of
    it.

    The read finds the versions wherever they lie, in a namespace the caller cannot read
    and under a label it is not served too, and the reads after it follow what it found:
    the reach check of each namespace holding one, the item sets of a matched shadow
    version's label, and the label scope of a matched kind's row's namespace
    (`_unserved_kind_rows`). So a payload with a row holds the request's store figures
    back (`request_work.withhold_store_parts`), decided before the read: `Server-Timing`
    and the ledger row tell no version from one the caller may not read, wherever it
    lies."""
    from server.operations.base import Role  # handlers import lazily: operations import us

    if memories:
        request_work.withhold_store_parts()
    spans = [_version_span(m) for m in memories]
    wanted = [(str(m.memory_id), lo, hi) for m, (_, lo, hi) in zip(memories, spans, strict=True)]
    of_id: dict[str, list[HistoryTarget]] = {}
    for t in await store.find_history_targets(org, wanted, ch=ch):
        of_id.setdefault(t.memory_id, []).append(t)
    matched = {
        i: hit
        for i, (m, span) in enumerate(zip(memories, spans, strict=True))
        if (hit := _stored_match(m, span, of_id.get(str(m.memory_id), ()))) is not None
    }
    homes = {naming.target_of(t.namespace) for t in matched.values()}
    admin = await authz.reach_among(org, homes, Role.ADMIN)
    if admin is None:
        raise DerivationPendingError(labels.DERIVATION_PENDING_TEXT)
    matched = {i: t for i, t in matched.items() if naming.target_of(t.namespace) in admin}
    sets = {
        (t.namespace, t.label_set_id) for t in matched.values() if naming.is_shadow(t.namespace)
    }
    try:
        carried = await labels.items_of_sets(org, {p for p in sets if p[1]})
    except Exception as e:  # any failure refuses (503): no version is reinstated without its items
        raise DerivationPendingError(labels.DERIVATION_PENDING_TEXT) from e
    out: dict[int, _Matched] = {}
    for i, t in matched.items():
        item_set, items = carried.get((t.namespace, t.label_set_id), (0, ()))
        label = _label(t.input_namespaces, t.reach_removed)
        out[i] = _Matched(replace(label, items=items, item_set_id=item_set), t)
    return out


def _stored_match(
    m: Any, span: tuple[int, int, int], stored: Iterable[HistoryTarget]
) -> HistoryTarget | None:
    """The stored version of `m`'s memory within its version's `span` (`_version_span`)
    whose content its text is, the nearest to the version it names; None for none."""
    sent, first, last = span
    held = [t for t in stored if first <= t.version <= last and _same_text(m, t.content_sha256)]
    return min(held, key=lambda t: (abs(t.version - sent), t.version), default=None)


def _same_text(m: Any, stored: str) -> bool:
    """Whether a payload row's text is the content a stored version's hash names, read as
    the text itself or as the value it serves."""
    held = hash_text(stored)
    if not held or held == "0":
        return False
    value = served_row_value({"value": m.value, "value_json": m.value_json})
    return held in {sha256_value(m.value), sha256_value(value)}


def restore_rows(
    restored: Sequence[RestoredRow],
    *,
    org: str,
    target_namespace: str,
    rebind_agent: str | None,
    version_base: int,
    actor: str,
) -> list[dict[str, Any]]:
    """The loom.memory version rows a restore writes: each snapshot row on every column
    (created_at included — a payload without one lands the restore time), with the
    identity a restore owns (target namespace, agent, restoring actor, an `imported`
    source class, a fresh version, no tombstone). Restore is an import by the restorer;
    the row keeps its attestation and provenance, less a `source_trace` only the server
    writes: a payload does not say that a copy rule's run wrote a row. A set-aside
    decision's trace takes memory.set_aside's prefix (`set_aside_marked`), which tells the
    upstream rule to read its state. A row is stored with the label `restore_plan` gave it,
    or a payload row given as it is with the label it names (`RestoredRow.as_sent`): one
    with entries or items in the target's derived shadow, under the set id of both. One row
    for each of `restored`, in order, each at a version of its own above `version_base`,
    which `row_key` tells apart."""
    rows: list[dict[str, Any]] = []
    for i, r in enumerate(restored):
        m = r.memory
        agent = rebind_agent or m.agent
        namespace = labels.store_namespace(target_namespace, r.label)
        held: dict[str, Any] = {}
        if r.user_id is not None:
            held["user_id"] = r.user_id
        if r.tags is not None:
            held["tags"] = list(r.tags)
        source = store.MemoryRow.from_snapshot(
            m, org=org, namespace=namespace, agent=agent, value=m.value, **held
        )
        rows.append(
            store.build_memory_version_row(
                source,
                org=org,
                namespace=namespace,
                **labels.label_columns(r.label),
                agent=agent,
                actor=actor or m.actor,
                source_class="imported",
                source_trace=set_aside_marked(
                    copied_trace(source.source_trace), source.memory_type, source.tags
                ),
                version=version_base + i,
                tombstoned_at=None,
                # As the payload holds it: `checked_rows` judges the column a restore stores.
                value_json=source.value_json,
                content_sha256=m.content_sha256 or "0",
                # Not nullable: a payload without one lands the memory's created_at.
                updated_at=m.updated_at or source.created_at,
                last_reinforced_at=m.last_reinforced_at or source.created_at,
            )
        )
    return rows


def row_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    """A version row's place in the store: its identity key and version."""
    return (*identity_key(row), int(row["version"]))


def row_label(m: Any) -> LabelSet:
    """A payload row's label: its entries and removals, as the write that stored it
    computed them."""
    return _label(m.input_namespaces, m.reach_removed)


def version_label(row: Mapping[str, Any]) -> LabelSet:
    """The label of a version row `restore_rows` built: the entries and removals its columns
    hold."""
    return _label(row["input_namespaces"], row["reach_removed"])


def _label(entries: Iterable[str], removed: Iterable[str]) -> LabelSet:
    # The writer rule and kind are no part of a stored label: only the audit row names them.
    return LabelSet(tuple(sorted(set(entries))), tuple(sorted(set(removed))), "person", "person")


def removals(entries: Iterable[str]) -> LabelSet:
    """The label of stored rows that carry the removal `entries` and name no entry."""
    return _label((), entries)


async def record_labels(
    org: str,
    target: str,
    stored: Iterable[LabelSet],
    *,
    actor: str,
    new_items: Collection[int] = (),
) -> None:
    """Store, before a restore's rows, each label set they carry (`stored`, a row's each)
    under the target's shadow and each removal entry in the target's summary
    (`labels.record_write`, as stored rows carry them: an entry of an earlier incarnation
    is stored as it is, and its row is read by no one), and before those the item set of
    a label whose `item_set_id` is in `new_items`, the sets a seal brought: a row whose
    entry the summary lacks would be served to the readers its removal leaves out. A
    labelled row waits for every live build to store labelled rows, a removal for every
    build to apply removals, and a row carrying items or a kept entry for every build to
    read them (`labels.per_item_ready`): 503 `rollout_incomplete` until then, with nothing
    written."""
    found: dict[tuple[Any, ...], LabelSet] = {}
    for label in stored:
        found.setdefault((label.entries, label.reach_removed, label.item_set_id), label)
    carried = [label for _, label in sorted(found.items()) if labels.carries_label(label)]
    entries = any(label.entries for label in carried)
    removed = any(label.reach_removed for label in carried)
    per_item = any(label.items or _kept_label(label) for label in carried)
    if (
        (entries and not await namespace_labels.label_writes_ready())
        or (removed and not await namespace_labels.removals_ready())
        or (per_item and not await labels.per_item_ready())
    ):
        raise machines.rollout_refusal()
    for label in carried:
        if label.item_set_id in new_items:
            await labels.record_item_set(org, label.items)
        await labels.record_write(org, target, label, actor=actor, as_stored=True)


def _kept_label(label: LabelSet) -> bool:
    return any(label_scope.is_kept_entry(e) for e in label.entries)


async def supersede_other_names(rows: Sequence[Mapping[str, Any]], *, ch: Any = None) -> None:
    """After a restore's `rows` are in: the live head of each restored key under the other
    name than its newest restored row's (the target's derived shadow for a row stored in
    the target, the target for one stored in the shadow), tombstoned with its vectors and
    chunks as a keyed write's is (`handlers.tombstone_unannounced`), so the key has one
    current version across both names, the restored one. The heads are read whatever the
    caller may read and split by the request's label scope of their target, which is read
    whatever they hold: those the caller is served are tombstoned on the request, and the
    rest the same way as private work (`labels.supersede_unserved`), so the request sends
    and counts what the same restore of keys with none of them does. A head only a person
    may change stays, as the restore leaves such a head's own name. A kept version,
    restored or live, is neither: it sits beside the shared one (`label_rules.holds_kept`).
    A failure to tombstone a served head fails the restore; one of a head the caller is
    not served is logged from no request and leaves that head for the key's next write."""
    from server.memory.app.handlers import tombstone_unannounced
    from server.memory.domain.labels import SUPERSEDED_TRACE

    newest: dict[tuple[str, str, KeyInNamespace], Mapping[str, Any]] = {}
    for r in rows:
        if label_rules.holds_kept(r):
            continue
        key = (str(r["org"]), naming.target_of(str(r["namespace"])), key_in_namespace(r))
        if key not in newest or int(r["version"]) > int(newest[key]["version"]):
            newest[key] = r
    if not newest:
        return
    others = [other_name(identity_key(r)) for r in newest.values()]
    heads = await store.memory_rows_by_identity_keys(others, ch=ch, sequential=True)
    scopes = {
        (org, target): await label_scope.scope(org, [target])
        for org, target in sorted({key[:2] for key in newest})
    }
    served: list[store.MemoryRow] = []
    hidden: list[store.MemoryRow] = []
    for (org, namespace, *_), h in heads.items():
        if protection.is_protected(h) or label_rules.holds_kept(h):
            continue
        # As the key's own read judges a row: the caller's own version is served under the
        # per-item mode `own` too.
        current = scopes[(org, naming.target_of(namespace))]
        (served if label_scope.admits(h, current, table="loom.memory") else hidden).append(h)
    if served:
        await tombstone_unannounced(
            served, trace=SUPERSEDED_TRACE, op="namespace.restore", superseded=True
        )
    await labels.supersede_unserved(hidden, "namespace.restore")


# The columns of a head a restore judges a row's links by (`ShadowHeads`).
_HEAD_COLUMNS = (
    "org",
    "namespace",
    "memory_key",
    "memory_id",
    "version",
    "input_namespaces",
    "reach_removed",
    "label_set_id",
    "tombstoned_at",
)


@dataclass
class ShadowHeads:
    """The heads of the ids a restore writes in derived shadows, at every identity and key,
    deleted ones too, by (org, namespace, id) and identity key: read once, before its
    first batch (`read`), read again for a batch's rows a judgement on them keeps that
    hold no head at their own identity, and kept as each batch lands (`landed`), so a
    batch is judged by what the batches before it wrote. Only the columns a judgement
    reads are kept. The reads and judgements depend on versions the request may not be
    served, so they run as private work (`labels.privately`)."""

    held: dict[tuple[str, str, str], dict[IdentityKey, dict[str, Any]]]
    # The id each identity key's head holds, so a row that gives a key another id takes
    # that head from the id it held.
    owner: dict[IdentityKey, tuple[str, str, str]]
    # Whether the heads were read since the last batch was judged: `read` reads every id
    # of the restore, so the batch right after it reads none again.
    fresh: bool = False

    @classmethod
    async def read(cls, rows: Sequence[Mapping[str, Any]], *, ch: Any = None) -> ShadowHeads:
        """The heads of the ids of `rows` stored in derived shadows, in one read per
        shadow (`labels.heads_of_ids`), from the authority, on ClickHouse with sequential
        consistency and the decision settings; none for a restore that stores no row in
        a shadow."""
        heads = cls({}, {})
        shadowed = [r for r in rows if naming.is_shadow(str(r["namespace"]))]
        await heads._read(shadowed, ch=ch)
        heads.fresh = True
        return heads

    async def widened(
        self, rows: Sequence[Mapping[str, Any]], *, ch: Any = None
    ) -> list[Mapping[str, Any]]:
        """Of a restore batch's `rows`, those stored in a derived shadow whose links to
        turns stored there may reach readers the turns were not read for
        (`labels.links_wider_than_heads`, where only a live head keeps them). A row over a
        head of its id held at its own identity, a deleted one too, is judged by that head
        alone: a version another writer stores at that identity after the heads were read is
        drawn above the restore's, drawn before its first read (`namespace_snapshot`), and
        outranks it. A row with none there is judged by every head of its id under its key
        there, at the other identities: links name a key and an id, not an identity, so
        every such head reads them. Where `labels.landings_wider` takes a head of another id
        at a row's identity as reading them wider, this judges the row by its own id's
        heads, since a restore holds every head of its ids. The rows are judged on the heads
        held first; a row with no head at its identity that this keeps is judged again on
        its id's heads read now, since a capture may have linked one of them since they were
        read, before the row was there for its recheck to judge. One that this retires, on
        heads however stale, needs no read: retiring takes evidence, not readers. A batch
        judged right after `read` reads nothing again. Nothing else is read but the items of
        label sets the entries and removals leave open."""
        shadowed = [r for r in rows if naming.is_shadow(str(r["namespace"]))]
        wider = await self._judged(shadowed)
        kept = [
            i
            for i, (r, w) in enumerate(zip(shadowed, wider, strict=True))
            if not (w or self.fresh) and self._own(r) is None
        ]
        self.fresh = False
        if kept:
            again = [shadowed[i] for i in kept]
            await self._read(again, ch=ch)
            for i, w in zip(kept, await self._judged(again), strict=True):
                wider[i] = w
        return [row for row, w in zip(shadowed, wider, strict=True) if w]

    async def _judged(self, rows: Sequence[Mapping[str, Any]]) -> list[bool]:
        with labels.privately(True):
            return await labels.links_wider_than_heads([(r, self._judging(r)) for r in rows])

    def landed(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Hold `rows`, a batch the restore wrote, as the heads of their keys."""
        self._hold(
            sorted(
                (r for r in rows if naming.is_shadow(str(r["namespace"]))),
                key=lambda r: int(r["version"]),
            )
        )

    async def _read(self, rows: Sequence[Mapping[str, Any]], *, ch: Any) -> None:
        """Read the heads of the ids of `rows` again, in place of those held."""
        if not rows:
            return
        with labels.privately(True):
            found = await labels.heads_of_ids(rows, ch=ch)
        for held in {_id_of(r) for r in rows}:
            for at in self.held.pop(held, {}):
                if self.owner.get(at) == held:
                    del self.owner[at]
        for heads in found.values():
            self._hold(heads)

    def _own(self, row: Mapping[str, Any]) -> dict[str, Any] | None:
        return self.held.get(_id_of(row), {}).get(identity_key(row))

    def _judging(self, row: Mapping[str, Any]) -> list[dict[str, Any]]:
        if (own := self._own(row)) is not None:
            return [own]
        key = str(row["memory_key"])
        return [h for h in self.held.get(_id_of(row), {}).values() if h["memory_key"] == key]

    def _hold(self, heads: Iterable[Any]) -> None:
        for head in heads:
            kept = {c: label_rules.column(head, c) for c in _HEAD_COLUMNS}
            kept |= {c: str(kept[c]) for c in ("org", "namespace", "memory_key", "memory_id")}
            at, held = identity_key(head), _id_of(kept)
            if (was := self.owner.get(at)) is not None and was != held:
                self.held[was].pop(at, None)
            self.owner[at] = held
            self.held.setdefault(held, {})[at] = kept


def _id_of(row: Mapping[str, Any]) -> tuple[str, str, str]:
    return (str(row["org"]), str(row["namespace"]), str(row["memory_id"]))


async def without_erased(
    org: str, namespace: str, memories: Sequence[Any]
) -> tuple[list[Any], int]:
    """The snapshot's memories a restore into `namespace` writes, and how many it leaves
    out: under Postgres, those an erasure removed from it or from its derived shadow while
    their deletion evidence is kept, whose rows cannot be told from a stale writer's."""
    if not pg.enabled() or not memories:
        return list(memories), 0
    ids = [m.memory_id for m in memories]
    erased = await pg_memory.erased_ids(org, namespace, ids)
    erased |= await pg_memory.erased_ids(org, naming.shadow_of(namespace), ids)
    kept = [m for m in memories if m.memory_id not in erased]
    return kept, len(memories) - len(kept)


async def without_protected[R: Mapping[str, Any]](
    rows: Sequence[R], *, ch: Any
) -> tuple[list[R], int]:
    """A restore's rows less those over a memory of its target only a person may change,
    held under either of the key's names, and how many it left out. A target whose rule
    does not judge the call, as one the restore creates, reads no head."""
    if not [t for t in protection_gate.asked(rows) if await protection_gate.of(*t, ch=ch)]:
        return list(rows), 0
    own = [identity_key(r) for r in rows]
    heads = await store.memory_rows_by_identity_keys(
        [*own, *map(other_name, own)], ch=ch, sequential=True
    )
    kept = [
        r
        for r, k in zip(rows, own, strict=True)
        if not protection.is_protected(head := heads.get(k))
        and not (holds_fact(r) and protection.held_apart(head, heads.get(other_name(k))))
    ]
    if left := len(rows) - len(kept):
        protection_gate.count_skipped("text", left)
    return kept, len(rows) - len(kept)


async def refuse_held(rows: Sequence[Mapping[str, Any]], *, ch: Any) -> None:
    """Refuse a restore whose rows a required regression suite holds, with the 409
    `CHECKS_REQUIRED` of a direct write, before the restore changes anything: its
    batches would otherwise stop at the held row with the earlier ones written. The
    payload carried every value, so the hash of a row graded `high` is served. Only the
    heads of the rows the suites would hold are read: a row that restates what its key
    serves is not held, and a namespace with no required suite costs one statement."""
    held = await suite_holds.held_now(rows, ch=ch)
    if held:
        raise ChecksRequiredError(held, narrowed=request_narrowed()).mark_value_carried()


def _batch_rows() -> int:
    """The rows one batch of a restore checks and commits."""
    return settings.pg_restore_batch_rows if pg.enabled() else settings.ch_restore_batch_rows


async def refuse_forgotten(rows: Sequence[Mapping[str, Any]], *, ch: Any) -> None:
    """Refuse a restore whose rows hold a value the target's writers deleted, naming
    those rows, before its first batch. The write fence refuses such a value at the
    batch that holds it, naming no row, once the batches before it are in. The ledger
    is read a batch at a time, as the fence reads it; the fence still refuses a deletion
    that lands after this read."""
    refused = RefusedRows()
    step = _batch_rows()
    for start in range(0, len(rows), step):
        batch = rows[start : start + step]
        _, gone = await refusals.without_forgotten(ch, batch, batch)
        for row in gone:
            refused.add(row)
    if refused.total:
        raise refused.forgotten()


async def require_restore_support(rows: Sequence[Mapping[str, Any]]) -> None:
    """Check every retained row before a restore creates the target or writes a batch."""
    from server.memory.app.memory_readers import gate_readers
    from server.memory.store.inserts import require_cue_support

    await gate_readers(rows)
    await require_cue_support(rows)


async def insert_version_rows(
    rows: Sequence[Mapping[str, Any]], *, ch: Any
) -> tuple[bool, list[Mapping[str, Any]]]:
    """Commit restored version rows; whether some are not yet published, and those left
    because their memory turned protected since the restore judged them. Under Postgres
    they commit in batches of LOOM_PG_RESTORE_BATCH_ROWS; once one's publication is
    pending, the rest are only committed, and the delivery worker publishes them.
    ClickHouse batches keep Keeper admission within a holder's work budget. A restore
    writes no vector: each batch that reached ClickHouse is queued for the embedding
    worker, and the delivery worker queues a batch it publishes
    (`pg_delivery._rows_to_queue`). Once a batch is in, its experiment and hypothesis rows
    set the status of the hypotheses they change (`hear_new_rows`). A batch's rows that
    put an id back in a derived shadow over a deleted head at their identity there, or
    wider than the live one, or, with none there, wider than every live head of the id
    under their key, or where it has none (`ShadowHeads.widened`: the heads read once
    before the first batch, kept as each lands, and read again for rows with no head at
    their identity that the heads held keep), have their links to turns stored there
    retired around the batch's insert or commit (`labels.links_retired`), each pass of
    it: a retirement that fails before it refuses the restore with the batches before it
    in, and one after it runs once the batch was sent, whatever a later batch does,
    recording a failure for repair when it fails or the batch is not confirmed in."""
    from server.memory.app import blacklist_guard
    from server.memory.app.embed_queue import queue_written

    await require_restore_support(rows)
    policy = await blacklist_guard.enforce_named(rows)
    step = _batch_rows()
    publish_now = True
    left: list[Mapping[str, Any]] = []
    heads = await ShadowHeads.read(rows, ch=ch)

    async def commit(batch: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
        """One pass over a batch: the rows of it that went in."""
        nonlocal publish_now
        kept, _ = await without_protected(batch, ch=ch)
        wider = await heads.widened(kept, ch=ch)
        async with labels.links_retired(wider, op="namespace.restore", ch=ch) as landing:
            try:
                await store.insert_memory_versions(
                    kept,
                    ch=ch,
                    publish_now=publish_now,
                    policy=policy,
                    on_send=landing.send,
                    on_inserted=landing.confirm,
                )
            except pg_lease.PublicationPending:
                publish_now = False
            except pg_memory.MemoryErased:
                raise PreconditionFailedError(
                    "an erasure that removed some of the snapshot's memories from this "
                    "namespace landed while it was restored; restore it again to leave them out"
                ) from None
        heads.landed(kept)
        return kept

    for start in range(0, len(rows), step):
        batch = rows[start : start + step]
        kept = await protection_gate.rejudged(functools.partial(commit, batch))
        if len(kept) < len(batch):
            written = {row_key(r) for r in kept}
            left += [r for r in batch if row_key(r) not in written]
        if publish_now:
            await queue_written(kept, ch=ch)
        await hear_new_rows(kept)
    return not publish_now, left


def checked_rows(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A restore's rows with every memory id in the server's UUID spelling, refused with
    422 where a loom.memory column cannot hold a value, or the `value` text nests deeper
    than a write accepts or a read parses (`refuse_unreadable_value`): checked before the
    restore writes anything. Under Postgres, text and floats the authority cannot store are
    refused too (`pg_memory.encode_row`); a duplicate_of that is not an id stays as
    ClickHouse keeps it. The JSON column of an object it cannot hold becomes `{}`, or the
    row is refused where `value` holds no object to serve (`_json_object`).
    """
    out = []
    for row in rows:
        r = dict(row)
        r["conflict_with"] = [_uuid("conflict_with", i) for i in r.get("conflict_with") or []]
        if r.get("cross_promoted_from_memory_id"):
            r["cross_promoted_from_memory_id"] = _uuid(
                "cross_promoted_from_memory_id", r["cross_promoted_from_memory_id"]
            )
        if r.get("duplicate_of"):
            try:
                r["duplicate_of"] = str(UUID(str(r["duplicate_of"])))
            except ValueError:
                if pg.enabled():  # the authority follows it as a memory id
                    raise ValidationError("duplicate_of is not a memory id") from None
        sha = r.get("content_sha256") or ""
        if sha not in ("", "0") and not is_content_hash(sha):
            raise ValidationError("content_sha256 is not 64 lowercase hex characters")
        refuse_unreadable_value(r["value"], memory_id=r["memory_id"], memory_key=r["memory_key"])
        r["value_json"] = _json_object(
            r.get("value_json"),
            value=r["value"],
            memory_id=r["memory_id"],
            memory_key=r["memory_key"],
        )
        for col, v in r.items():
            if isinstance(v, datetime) and not fits_datetime_column(v):
                raise ValidationError(f"{col} is outside 1970-2106, which loom.memory cannot hold")
        if pg.enabled():
            pg_memory.encode_row(r)  # as the commit encodes it: refuses what Postgres cannot store
        out.append(r)
    return out


def _uuid(col: str, value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise ValidationError(f"{col} is not a memory id") from None


# not a setting: a lower margin stores a text a read further down the stack cannot parse
_READ_HEADROOM = 64


def refuse_unreadable_value(value: str, *, memory_id: str, memory_key: str) -> None:
    """Refuse with 422 a `value` text a read cannot serve whole, naming its memory. A text
    that is JSON is parsed as a read parses it, and refused when it nests more than
    `MAX_NESTING` arrays and objects, the bound of a `memory.set` argument, or deeper than
    the parser reads. A text that is not JSON is served as it is, and passes, with one
    exception. The depth the reads' parser accepts is what the interpreter's recursion
    budget leaves at the call, so a read made further down the stack can run out of depth
    before it finds that the text is not JSON. Such a text is parsed once more inside
    `_READ_HEADROOM` more arrays: one accepted here still parses that many calls further
    down the stack. Where the text starts with a complete value, `]` that close some of
    the arrays, or both, a read stops there, but inside the arrays a comma after them
    starts another member and the parser reads on: such a text is refused when what
    follows the comma is nested that deep."""
    try:
        parsed = store.parse_memory_value(value)
        if parsed is value:  # not JSON: a read serves the text itself
            store.parse_memory_value("[" * _READ_HEADROOM + value + "]" * _READ_HEADROOM)
    except RecursionError:
        raise _nested_too_deep(memory_id, memory_key, "value") from None
    if nests_past(parsed, MAX_NESTING):
        raise _nested_too_deep(memory_id, memory_key, "value")


def _nested_too_deep(memory_id: str, memory_key: str, column: str) -> ValidationError:
    return ValidationError(
        f"memory {memory_id} ({memory_key!r}): its {column} is nested deeper than Loom reads"
    )


def _json_object(column: Any, *, value: str, memory_id: str, memory_key: str) -> str:
    """The text the JSON column stores for `column`. It holds an object, the value's own
    text for an object value, so it nests no deeper than a value, and one that does is
    refused naming its memory; NaN and Infinity are not JSON to it. A row whose object gives
    one path two values, or a value and members, is served from `value` (`json_column`), and
    refused when `value` holds no object."""
    # ClickHouse renders such an object, stored by an earlier build, with one name twice.
    named_twice = False

    def members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        nonlocal named_twice
        named = dict(pairs)
        named_twice = named_twice or len(named) < len(pairs)
        return named

    try:
        parsed = json.loads(column, parse_constant=_not_json, object_pairs_hook=members)
    except RecursionError:
        raise _nested_too_deep(memory_id, memory_key, "value_json") from None
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        raise ValidationError("value_json is not a JSON object")
    if nests_past(parsed, MAX_NESTING):
        raise _nested_too_deep(memory_id, memory_key, "value_json")
    held = parse_memory_value(value)
    if isinstance(held, dict):
        return "{}" if named_twice or repeats_a_path(held) else json_column(parsed, column)
    if named_twice or repeats_a_path(parsed):
        raise ValidationError(
            f"memory {memory_id} ({memory_key!r}): its value_json gives one path two values, "
            "and its value holds no object to serve"
        )
    return str(column)


def _not_json(token: str) -> Any:
    raise ValueError(token)
