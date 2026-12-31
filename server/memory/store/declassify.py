"""The statements of a declassification and of the labelled outputs a declassify-role holder
reviews (docs/architecture/labels.md, "Declassify").

A declassification rewrites rows of the labelled tables a write stores labelled rows in
(`TABLES`); the other labelled tables are not rewritten, each for its reason
(`NOT_REWRITTEN`), and a census test keeps the two equal to `label_scope.LABELLED_TABLES`.
Every selection is one decision statement per table over a target and its derived shadow,
read with sequential consistency: what a confirm hashes and rewrites is what every replica
holds. Under the Postgres memory authority, memory heads, working-memory blocks and document
heads are read from Postgres, which holds them: a rewrite holds each row to the version its
head shows. The lists decide nothing and read with the default settings, but the reads of
the label sets a confirm moves rows to and of what waits for review read with sequential
consistency (`sets_naming`, `waiting_runs`, `declared_runs`).

A filter whose tags name a people tag of a decision selects no `high` memory, under either
authority (`Table.not_high`, `_PgTable.not_high`): a selection answers a count and titles,
and serves no people of a `high` decision.

A row's id never names its content: a memory's `memory_id`, a document's address hash (the
SHA-256 of its `source_uri`) and a working-memory block's hash of its key, so a list can
name a row whose title it withholds.

The labelled lists read rows a declassify-role holder may not read whole: they never serve
a title the caller's own label scope does not admit (`label_scope.admits`), and they count
the rest. The writes' declarations and cited items are read from their audit rows, always by
the namespace and a time bound: the audit log's sort key is `(org, namespace, event_type,
ts)`. A write's audit row names its target, never the shadow its row is stored in, so every
audit read takes the target alone. The one read past a namespace is the first boot's under
the Postgres memory authority, of the item sets every disclosure names (`disclosed_sets`).
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, Final

from server.core import ch, naming, pg, set_ids
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.memory.domain.decision_filters import names_people, not_high_sql
from server.memory.domain.labels import TITLE_MAX, ItemKind

# The label sets of one org that name a label namespace, read at most.
# not a setting: a statement bound
SETS_NAMING_MAX: Final = 10_000
# The Declared complete writes one reviewed confirm marks at most, the oldest first: it
# rewrites nothing, so it is bound by its read of their audit rows, not by
# `declassify_rows_max`. A run with more is settled by one more confirm per bound.
# not a setting: a statement bound
REVIEWED_WRITES_MAX: Final = 10_000


# A document's id: its address hash, as `removal_audit.address_sha256` takes it.
ADDRESS_SQL: Final = "lower(hex(SHA256(source_uri)))"
# A working-memory block's id: the SHA-256 of the hashes of its key's parts beside the
# namespace, so no part runs into the next. Blocks of one key under other agents, users,
# sessions or runs are other rows; the key itself is the block's title.
_BLOCK_PARTS: Final = ("agent", "user_id", "session_id", "run_id", "block_key")
BLOCK_ID_SQL: Final = (
    "lower(hex(SHA256(concat(" + ", ".join(f"SHA256({c})" for c in _BLOCK_PARTS) + "))))"
)
BLOCK_ID_PG: Final = (
    "encode(sha256("
    + " || ".join(f"sha256(convert_to({c}, 'UTF8'))" for c in _BLOCK_PARTS)
    + "), 'hex')"
)


@dataclass(frozen=True, slots=True)
class Table:
    """A labelled table a declassification rewrites: its rows' kind, the columns beside
    `org` that name one row (namespace first), its rows' id, title, revision, live,
    written-time and first-written terms, the column each filter field matches (None: no row
    of the table can match it), and the term that keeps its `high` rows out of a selection
    by a people tag (None: no row of the table holds a sensitivity). A row's written time is
    its version's write; its first write is that of what the row holds, which no later
    version moves: a memory's or a block's key (`created_at`, carried by each version), a
    document's revision (`ingested_at`, carried by its relabel). Postgres holds each under
    its authority (`_PG_TABLES`). The census of labelled reads (`tests/unit/label_reads.py`)
    reads `table` as what every statement over `TABLES` reads."""

    table: str
    kind: ItemKind
    key: tuple[str, ...]
    id_column: str
    title_sql: str
    revision_sql: str
    live_sql: str
    written_sql: str
    first_written_sql: str
    writer_sql: str
    columns: Mapping[str, str | None]
    not_high: str | None

    @property
    def source(self) -> str:
        """The clause a statement reads the table's merged rows from."""
        return f"FROM {self.table} FINAL"


TABLES: Final[Mapping[str, Table]] = MappingProxyType(
    {
        "loom.memory": Table(
            table="loom.memory",
            kind="memory",
            key=("namespace", "agent", "user_id", "session_id", "memory_key"),
            id_column="toString(memory_id)",
            title_sql="memory_key",
            revision_sql="0",
            live_sql="tombstoned_at IS NULL",
            written_sql="updated_at",
            first_written_sql="created_at",
            writer_sql="actor",
            columns={"tags": "tags", "source_class": "source_class", "writer": "actor"},
            not_high=not_high_sql(),
        ),
        "loom.working_memory": Table(
            table="loom.working_memory",
            kind="working_memory",
            key=("namespace", "agent", "user_id", "session_id", "run_id", "block_key"),
            id_column=BLOCK_ID_SQL,
            title_sql="block_key",
            revision_sql="0",
            live_sql="tombstoned_at IS NULL",
            written_sql="updated_at",
            first_written_sql="created_at",
            writer_sql="''",
            columns={"tags": None, "source_class": None, "writer": None},
            not_high=None,  # a block holds no tags: a filter by tags selects none
        ),
        "loom.documents": Table(
            table="loom.documents",
            kind="document",
            key=("namespace", "source_uri"),
            id_column=ADDRESS_SQL,
            title_sql="if(title != '', title, source_uri)",
            revision_sql="revision",
            live_sql="superseded_at IS NULL",
            written_sql="ingested_at",
            first_written_sql="ingested_at",
            writer_sql="actor",
            columns={"tags": "tags", "source_class": "source_class", "writer": "actor"},
            # A document is no decision and its row holds no sensitivity: the people tags
            # are written on a decision's memory row alone, so one on a document names
            # the people of no `high` decision.
            not_high=None,
        ),
    }
)
TABLE_OF_KIND: Final[Mapping[str, Table]] = MappingProxyType({t.kind: t for t in TABLES.values()})

# The labelled tables no declassification reaches, each with its reason: those no write
# stores a labelled row in keep the label columns of the head they are built from, or the
# defaults.
_NO_LABELLED_WRITE = (
    "no write path stores a labelled row here: its rows keep the default label columns, so "
    "no selection finds one"
)
# A record's versions carry the label of its writer's memory row (every version a write, a
# close or a reconcile publishes under the Postgres authority, where a restamp keeps the
# label of the version it rewrites; a decision's removals in both modes), and a
# declassification rewrites the row alone.
_RECORD_VERSIONS = (
    "a record's versions carry the label of its writer's memory row, which a "
    "declassification rewrites (memory_current under the Postgres authority, whose head "
    "reads then serve the record); memory.record.query and memory.record.history leave its "
    "published versions out until the record is written again, so the record stays hidden "
    "and is never served sooner than its row"
)
NOT_REWRITTEN: Final[Mapping[str, str]] = MappingProxyType(
    {
        "loom.memory_records": _RECORD_VERSIONS,
        "loom.conversations": (
            "a turn carries no namespace entry: one drawn from per-item reads holds its "
            "items' label set (`labels.turn_label`), with its reader's kept entry when it is "
            "kept for that reader, which only its items' lists and its reader decide, so no "
            "declassification lifts it"
        ),
    }
    | dict.fromkeys(
        ("loom.session_briefs", "loom.skills", "loom.knowledge_reports"),
        _NO_LABELLED_WRITE,
    )
)


@dataclass(frozen=True, slots=True)
class Selector:
    """Which rows of a target a declassification selects beside its label terms: the
    items by (kind, id), a run, or a filter's fields. `lapsed` holds the lapsed removal
    entries a row must carry one of; None for a selection that asks for none."""

    items: tuple[tuple[str, str], ...] = ()
    run: str | None = None
    tags: tuple[str, ...] = ()
    source_class: str | None = None
    writer: str | None = None
    since: datetime | None = None
    until: datetime | None = None
    lapsed: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class Selected:
    """One selected row: its table, the columns that name it, its version and revision, its
    id and title, its label columns, the run it was derived in, its writer, when its version
    was written and when what it holds was first written (`Table`)."""

    table: str
    key: tuple[str, ...]
    version: int
    id: str
    title: str
    input_namespaces: tuple[str, ...]
    reach_removed: tuple[str, ...]
    label_set_id: int
    run: str
    writer: str
    written_at: datetime
    first_written_at: datetime
    revision: int = 0

    @property
    def namespace(self) -> str:
        return self.key[0]

    @property
    def item_key(self) -> str:
        """The key its table names it by: a memory key, a block key or a document's address."""
        return self.key[-1]

    @property
    def hashed(self) -> tuple[Any, ...]:
        """What a preview hash takes of the row: its table, key and version."""
        return (self.table, *self.key, self.version)


def selector_sql(t: Table, sel: Selector, params: dict[str, Any]) -> str | None:
    """`sel`'s condition over `t`, each value bound in `params`; None when no row of `t`
    can match it (an item of another kind, a filter field the table lacks). Tags that
    name a people tag of a decision select no `high` row (`Table.not_high`)."""
    terms: list[str] = []
    if sel.items:
        ids = sorted({i for kind, i in sel.items if kind == t.kind})
        if not ids:
            return None
        params["sel_ids"] = ids
        terms.append(f"{t.id_column} IN {{sel_ids:Array(String)}}")
    if sel.run is not None:
        params["sel_run"] = sel.run
        terms.append("derived_from_run = {sel_run:String}")
    for field, value, sql in (
        ("tags", list(sel.tags), "hasAll({col}, {{sel_tags:Array(String)}})"),
        ("source_class", sel.source_class, "{col} = {{sel_source_class:String}}"),
        ("writer", sel.writer, "{col} = {{sel_writer:String}}"),
    ):
        if not value:
            continue
        column = t.columns.get(field)
        if column is None:
            return None
        params[f"sel_{field}"] = value
        terms.append(sql.format(col=column))
        if field == "tags" and t.not_high is not None and names_people(sel.tags):
            terms.append(t.not_high)
    if sel.since is not None:
        params["sel_since"] = to_naive_utc(sel.since)
        terms.append(f"{t.written_sql} >= {{sel_since:DateTime64(3)}}")
    if sel.until is not None:
        params["sel_until"] = to_naive_utc(sel.until)
        terms.append(f"{t.written_sql} < {{sel_until:DateTime64(3)}}")
    if sel.lapsed is not None:
        params["sel_lapsed"] = list(sel.lapsed)
        terms.append("hasAny(reach_removed, {sel_lapsed:Array(String)})")
    return " AND ".join(terms) or "1"


def select_sql(t: Table, condition: str) -> str:
    """The selection statement of `t`: its live rows of the target and its shadow that
    carry a dropped entry, under `condition`."""
    key = ", ".join(t.key)
    return f"""
SELECT {key}, {t.id_column} AS item_id, substringUTF8({t.title_sql}, 1, {TITLE_MAX}) AS title,
       version, {t.revision_sql} AS revision, input_namespaces, reach_removed, label_set_id,
       derived_from_run, {t.writer_sql} AS writer, {t.written_sql} AS written_at,
       {t.first_written_sql} AS first_written_at
{t.source}
WHERE org = {{org:String}} AND namespace IN ({{target:String}}, {{shadow:String}})
  AND (hasAny(input_namespaces, {{entries:Array(String)}})
       OR hasAny(reach_removed, {{removals:Array(String)}}))
  AND {t.live_sql}
  AND {condition}
ORDER BY {key}
LIMIT {{cap:UInt32}}
"""


async def select(
    org: str,
    target: str,
    sel: Selector,
    *,
    entries: Sequence[str],
    removals: Sequence[str],
    cap: int,
) -> list[Selected]:
    """The live rows of `target` and its shadow that carry one of `entries` in their label
    or one of `removals`, and that `sel` selects, at most `cap` over every table, in table
    and key order."""
    out: list[Selected] = []
    for t in TABLES.values():
        left = cap - len(out)
        if left <= 0:
            break
        if pg.enabled():
            out += await _select_pg(org, target, t, sel, entries, removals, left)
            continue
        params: dict[str, Any] = {
            "org": org,
            "target": target,
            "shadow": naming.shadow_of(target),
            "entries": list(entries),
            "removals": list(removals),
            "cap": left,
        }
        condition = selector_sql(t, sel, params)
        if condition is None:
            continue
        with ch.query_tag("governance.declassify.select"), ch.sequential_reads():
            rows = await ch.get_client().query_all(
                select_sql(t, condition), params, settings=ch.decision_settings()
            )
        out += [_selected(t, r) for r in rows]
    return out


def _selected(t: Table, r: Mapping[str, Any]) -> Selected:
    return Selected(
        table=t.table,
        key=tuple(str(r[c]) for c in t.key),
        version=int(r["version"]),
        id=str(r["item_id"]),
        title=str(r.get("title") or ""),
        input_namespaces=tuple(str(e) for e in r.get("input_namespaces") or ()),
        reach_removed=tuple(str(e) for e in r.get("reach_removed") or ()),
        label_set_id=set_ids.u64(int(r.get("label_set_id") or 0)),
        run=str(r.get("derived_from_run") or ""),
        writer=str(r.get("writer") or ""),
        written_at=r["written_at"],
        first_written_at=r["first_written_at"],
        revision=int(r.get("revision") or 0),
    )


@dataclass(frozen=True, slots=True)
class _PgTable:
    """How `select` reads a table Postgres holds under its memory authority: the clause it
    reads it from, its label and live terms, written-time and first-written terms (and
    whether they are naive UTC text), the selected columns, the term each filter field
    matches (absent: no row can match it), the term a lapsed selection holds a row to
    (`{v}` the bound entries) and the term that keeps its `high` rows out of a selection
    by a people tag (None where `Table.not_high` is)."""

    source: str
    label: str
    live: str
    written: str
    first_written: str
    naive: bool
    columns: Mapping[str, str]
    field: Mapping[str, str]
    lapsed: str
    not_high: str | None


# A head's label fields are in its row's jsonb (`loom.memory_current`, `loom.knowledge_heads`),
# a working-memory block's in columns of its own (schemas/pg_migrations/145_label_state.sql).
_ROW_ENTRIES: Final = "coalesce(row->'input_namespaces', '[]'::jsonb)"
_ROW_REMOVALS: Final = "coalesce(row->'reach_removed', '[]'::jsonb)"
_ROW_LABEL: Final = {
    "entries": f"ARRAY(SELECT jsonb_array_elements_text({_ROW_ENTRIES}))",
    "removals": f"ARRAY(SELECT jsonb_array_elements_text({_ROW_REMOVALS}))",
    "set": "coalesce((row->>'label_set_id')::numeric, 0)",
    "run": "coalesce(row->>'derived_from_run', '')",
    "writer": "coalesce(row->>'actor', '')",
}
_ROW_FIELDS: Final = {
    "tags": "coalesce(row->'tags', '[]'::jsonb) ?& {v}::text[]",
    "source_class": "row->>'source_class' = {v}::text",
    "writer": "row->>'actor' = {v}::text",
}
_ROW_HELD: Final = f"({_ROW_ENTRIES} ?| $3::text[] OR {_ROW_REMOVALS} ?| $4::text[])"
# `not_high_sql()` over a memory head: one that states no sensitivity is not `high`.
_ROW_NOT_HIGH: Final = "row->>'sensitivity' IS DISTINCT FROM 'high'"
_PG_TABLES: Final[Mapping[str, _PgTable]] = MappingProxyType(
    {
        "loom.memory": _PgTable(
            source="FROM loom.memory_current",
            label=_ROW_HELD,
            live="row->>'tombstoned_at' IS NULL",
            written="coalesce(row->>'updated_at', row->>'created_at')::timestamp",
            first_written="(row->>'created_at')::timestamp",
            naive=True,
            columns={"id": "memory_id::text", "title": "memory_key", "revision": "0", **_ROW_LABEL},
            field=_ROW_FIELDS,
            lapsed=_ROW_REMOVALS + " ?| {v}::text[]",
            not_high=_ROW_NOT_HIGH,
        ),
        "loom.working_memory": _PgTable(
            source="FROM loom.working_memory",
            label="(input_namespaces && $3::text[] OR reach_removed && $4::text[])",
            live="TRUE",  # a deleted block leaves no row
            written="updated_at",
            first_written="created_at",
            naive=False,
            columns={
                "id": BLOCK_ID_PG,
                "title": "block_key",
                "revision": "0",
                "entries": "input_namespaces",
                "removals": "reach_removed",
                "set": "label_set_id",
                "run": "derived_from_run",
                "writer": "''",
            },
            field={},
            lapsed="reach_removed && {v}::text[]",
            not_high=None,
        ),
        # The source's head, which a relabel holds the selected version to: ClickHouse's
        # row may not be published yet. A title Postgres keeps encoded reads as its source.
        "loom.documents": _PgTable(
            source="FROM loom.knowledge_heads",
            label=_ROW_HELD,
            live="NOT deleted AND row->>'superseded_at' IS NULL",
            written="(row->>'ingested_at')::timestamp",
            first_written="(row->>'ingested_at')::timestamp",
            naive=True,
            columns={
                "id": "encode(sha256(convert_to(source_uri, 'UTF8')), 'hex')",
                "title": (
                    "coalesce(nullif(CASE WHEN jsonb_typeof(row->'title') = 'string'"
                    " THEN row->>'title' END, ''), source_uri)"
                ),
                "revision": "revision",
                **_ROW_LABEL,
            },
            field=_ROW_FIELDS,
            lapsed=_ROW_REMOVALS + " ?| {v}::text[]",
            not_high=None,
        ),
    }
)


async def _select_pg(
    org: str,
    target: str,
    t: Table,
    sel: Selector,
    entries: Sequence[str],
    removals: Sequence[str],
    cap: int,
) -> list[Selected]:
    """`select` of a table Postgres holds under its memory authority."""
    spec = _PG_TABLES[t.table]
    columns = spec.columns
    args: list[Any] = [org, [target, naming.shadow_of(target)], list(entries), list(removals)]

    def bind(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    terms = [spec.label, spec.live]
    if sel.items:
        ids = sorted({i for kind, i in sel.items if kind == t.kind})
        if not ids:
            return []
        terms.append(f"{columns['id']} = ANY({bind(ids)}::text[])")
    if sel.run is not None:
        terms.append(f"{columns['run']} = {bind(sel.run)}::text")
    for name, value in (
        ("tags", list(sel.tags)),
        ("source_class", sel.source_class),
        ("writer", sel.writer),
    ):
        if not value:
            continue
        if name not in spec.field:
            return []
        terms.append(spec.field[name].format(v=bind(value)))
        if name == "tags" and spec.not_high is not None and names_people(sel.tags):
            terms.append(spec.not_high)
    # A head's time is the naive UTC text its row holds; a block's a timestamptz.
    at = to_naive_utc if spec.naive else as_aware_utc
    if sel.since is not None:
        terms.append(f"{spec.written} >= {bind(at(sel.since))}")
    if sel.until is not None:
        terms.append(f"{spec.written} < {bind(at(sel.until))}")
    if sel.lapsed is not None:
        terms.append(spec.lapsed.format(v=bind(list(sel.lapsed))))
    key = ", ".join(t.key)
    rows = await pg.fetch_rows(
        f"SELECT {key}, {columns['id']} AS item_id, left({columns['title']}, {TITLE_MAX}) AS title,"
        f" version, {columns['revision']} AS revision, {columns['entries']} AS input_namespaces,"
        f" {columns['removals']} AS reach_removed, {columns['set']} AS label_set_id,"
        f" {columns['run']} AS derived_from_run, {columns['writer']} AS writer,"
        f" {spec.written} AS written_at, {spec.first_written} AS first_written_at"
        f" {spec.source} WHERE org = $1 AND namespace = ANY($2::text[])"
        f" AND {' AND '.join(terms)} ORDER BY {key} LIMIT {bind(cap)}",
        *args,
    )
    return [_selected(t, r) for r in rows]


# --- The declarations of writes, from their audit rows ----------------------------------

# The audit rows of a target's labelled writes: `memory.set` names a memory by its id and
# `knowledge.upsert` a document by its address; both carry the write's label fields.
_WRITES: Final = "('memory.set', 'knowledge.upsert')"
# A write's row, address and run, filtered on as these expressions, never on their aliases.
_MEMORY_ID: Final = "JSONExtractString(subject, 'memory_id')"
_SOURCE_URI: Final = "JSONExtractString(subject, 'source_uri')"
_ADDRESS: Final = f"if({_SOURCE_URI} = '', '', lower(hex(SHA256({_SOURCE_URI}))))"
_RUN: Final = "JSONExtractString(subject, 'derived_from_run')"
_DECLARED_SQL: Final = f"""
SELECT ts, event_type, actor, {_MEMORY_ID} AS memory_id,
       JSONExtractString(subject, 'memory_key') AS memory_key,
       {_SOURCE_URI} AS source_uri,
       {_ADDRESS} AS address,
       {_RUN} AS run,
       JSONExtract(subject, 'excluded_reads', 'Array(String)') AS excluded,
       JSONExtractUInt(subject, 'revision') AS revision
FROM loom.audit_log
WHERE org = {{org:String}} AND namespace = {{target:String}}
  AND event_type IN {_WRITES} AND ts >= {{since:DateTime64(3)}}
  AND JSONExtractString(subject, 'declaration') = {{declaration:String}}
  /*more*/
ORDER BY /*order*/
LIMIT {{cap:UInt32}}
"""
_NEWEST_FIRST: Final = "ts DESC, memory_id DESC, address DESC"
_OLDEST_FIRST: Final = "ts, memory_id, address"


@dataclass(frozen=True, slots=True)
class Declared:
    """One labelled write's audit row: when, which op, by whom, the row it wrote (a
    memory id and key, or a document address and its hash), its run, the namespaces its
    runs read that its label leaves out, and the document revision it stored (0 for a
    memory, whose write names none)."""

    ts: datetime
    op: str
    actor: str
    memory_id: str
    memory_key: str
    source_uri: str
    address: str
    run: str
    excluded: tuple[str, ...]
    revision: int = 0


async def declared(
    org: str,
    target: str,
    declaration: str,
    *,
    since: datetime,
    cap: int,
    writer: str | None = None,
    day: date | None = None,
    run: str | None = None,
    before: Sequence[Any] | None = None,
    oldest_first: bool = False,
) -> list[Declared]:
    """The newest first (`oldest_first`: the oldest first) of `target`'s writes declared
    `declaration` since `since`, at most `cap`: those of one writer on one day, or of one
    run ('' for none), when named; those stamped before the cursor `before` (ts,
    memory_id, address hash) when given."""
    params: dict[str, Any] = {
        "org": org,
        "target": target,
        "since": to_naive_utc(since),
        "declaration": declaration,
        "cap": cap,
    }
    more: list[str] = []
    if writer is not None and day is not None:
        params |= {"writer": writer, "day": day}
        more.append("AND actor = {writer:String} AND toDate(ts) = {day:Date}")
    if run is not None:
        params["run"] = run
        more.append(f"AND {_RUN} = {{run:String}}")
    if before is not None:
        params |= {"b_ts": before[0], "b_mid": before[1], "b_addr": before[2]}
        more.append(
            f"AND (ts, {_MEMORY_ID}, {_ADDRESS})"
            " < ({b_ts:DateTime64(3)}, {b_mid:String}, {b_addr:String})"
        )
    order = _OLDEST_FIRST if oldest_first else _NEWEST_FIRST
    sql = _DECLARED_SQL.replace("/*more*/", " ".join(more)).replace("/*order*/", order)
    with ch.query_tag("governance.labelled.declared"):
        rows = await ch.get_client().query_all(sql, params)
    return [
        Declared(
            ts=r["ts"],
            op=str(r["event_type"]),
            actor=str(r["actor"]),
            memory_id=str(r["memory_id"]),
            memory_key=str(r["memory_key"]),
            source_uri=str(r["source_uri"]),
            address=str(r["address"]),
            run=str(r["run"]),
            excluded=tuple(str(n) for n in r["excluded"] or ()),
            revision=int(r["revision"]),
        )
        for r in rows
    ]


_DISCLOSURES_SQL: Final = """
SELECT ts, actor, JSONExtractString(subject, 'op') AS op,
       JSONExtractString(subject, 'memory_id') AS memory_id,
       JSONExtractString(subject, 'from_memory_id') AS from_memory_id,
       JSONExtractString(subject, 'person') AS person,
       JSONExtractUInt(subject, 'item_count') AS item_count,
       toUInt64OrZero(JSONExtractString(subject, 'item_set')) AS item_set,
       row_hash
FROM loom.audit_log
WHERE org = {org:String} AND namespace = {target:String}
  AND event_type = 'memory.disclosed' AND ts >= {since:DateTime64(3)}
  /*more*/
ORDER BY ts DESC, row_hash DESC
LIMIT {cap:UInt32}
"""


@dataclass(frozen=True, slots=True)
class Disclosed:
    """One disclosure's audit row: when, by whom (the actor and the person), through which
    op, the row its target's readers now read and the row it was published from, how many
    items it published and the id of the stored item set that holds them. `row_hash`
    orders rows of one instant for the cursor."""

    ts: datetime
    actor: str
    op: str
    memory_id: str
    from_memory_id: str
    person: str
    item_count: int
    item_set: int
    row_hash: str


async def disclosures(
    org: str, target: str, *, since: datetime, cap: int, before: Sequence[Any] | None = None
) -> list[Disclosed]:
    """The newest first of the disclosures published to `target` since `since`, at most
    `cap`, past the cursor `before` (ts, row hash) when given: by the audit log's sort key
    prefix, one namespace and a time bound."""
    params: dict[str, Any] = {
        "org": org,
        "target": target,
        "since": to_naive_utc(since),
        "cap": cap,
    }
    more = ""
    if before is not None:
        params |= {"b_ts": before[0], "b_hash": before[1]}
        more = "AND (ts, row_hash) < ({b_ts:DateTime64(3)}, {b_hash:String})"
    with ch.query_tag("governance.labelled.disclosures"):
        rows = await ch.get_client().query_all(_DISCLOSURES_SQL.replace("/*more*/", more), params)
    return [
        Disclosed(
            ts=r["ts"],
            actor=str(r["actor"]),
            op=str(r["op"]),
            memory_id=str(r["memory_id"]),
            from_memory_id=str(r["from_memory_id"]),
            person=str(r["person"]),
            item_count=int(r["item_count"]),
            item_set=int(r["item_set"]),
            row_hash=str(r["row_hash"]),
        )
        for r in rows
    ]


# The copy of its items each disclosure's audit row names, in every org: a one-time read.
_DISCLOSED_SETS_SQL: Final = """
SELECT DISTINCT org, toUInt64OrZero(JSONExtractString(subject, 'item_set')) AS item_set
FROM loom.audit_log
WHERE event_type = 'memory.disclosed'
"""


async def disclosed_sets(client: Any) -> set[tuple[str, int]]:
    """The (org, item set id) of the copy of its items each disclosure's audit row names,
    read by `client`: sets no label set carries (`labels.record_opaque_item_set`), which the
    first boot under the Postgres memory authority copies beside the label sets."""
    with ch.query_step_tag("memory.disclosed_sets"):
        rows = await client.query_all(_DISCLOSED_SETS_SQL, params={})
    return {(str(r["org"]), int(r["item_set"])) for r in rows if int(r["item_set"])}


_EXTERNAL_SQL: Final = f"""
SELECT actor AS writer, toDate(ts) AS day, count() AS writes
FROM loom.audit_log
WHERE org = {{org:String}} AND namespace = {{target:String}}
  AND event_type IN {_WRITES} AND ts >= {{since:DateTime64(3)}}
  AND JSONExtractString(subject, 'declaration') = 'external'
GROUP BY writer, day
ORDER BY day DESC, writer
LIMIT {{cap:UInt32}}
"""


async def external_counts(
    org: str, target: str, *, since: datetime, cap: int
) -> list[tuple[str, date, int]]:
    """`target`'s writes of external content since `since`, by writer and day, the
    newest day first: at most `cap` groups."""
    params = {"org": org, "target": target, "since": to_naive_utc(since), "cap": cap}
    with ch.query_tag("governance.labelled.external"):
        rows = await ch.get_client().query_all(_EXTERNAL_SQL, params)
    return [(str(r["writer"]), r["day"], int(r["writes"])) for r in rows]


# A document's address names it within its target alone: two targets may each hold one.
_CITED_SQL: Final = f"""
SELECT namespace AS target, JSONExtractString(subject, 'memory_id') AS mid,
       JSONExtractString(subject, 'source_uri') AS uri,
       argMax(JSONExtract(subject, 'derived_from', 'Array(String)'), ts) AS refs
FROM loom.audit_log
WHERE org = {{org:String}} AND namespace IN {{targets:Array(String)}}
  AND event_type IN {_WRITES}
  AND ts >= {{oldest:DateTime64(3)}} - INTERVAL 1 MINUTE
  AND (JSONExtractString(subject, 'memory_id') IN {{memory_ids:Array(String)}}
       OR (namespace, JSONExtractString(subject, 'source_uri'))
          IN {{uris:Array(Tuple(String, String))}})
GROUP BY target, mid, uri
LIMIT {{cap:UInt32}}
"""


async def cited(
    org: str,
    targets: Collection[str],
    *,
    memory_ids: Collection[str],
    uris: Collection[tuple[str, str]],
    oldest: datetime,
) -> dict[tuple[str, str, str], tuple[str, ...]]:
    """The references the latest write of each memory id and of each (target, document
    address) sent in `derived_from`, by (target, memory id, address) with the other '';
    read from `oldest` on. A write that sent none answers none; an id with no write since
    `oldest` is absent."""
    if not memory_ids and not uris:
        return {}
    params = {
        "org": org,
        "targets": sorted(targets),
        "oldest": to_naive_utc(oldest),
        "memory_ids": sorted(memory_ids),
        "uris": sorted(uris),
        "cap": len(memory_ids) + len(uris),
    }
    with ch.query_tag("governance.labelled.cited"):
        rows = await ch.get_client().query_all(_CITED_SQL, params)
    return {
        (str(r["target"]), str(r["mid"]), str(r["uri"])): tuple(str(x) for x in r["refs"] or ())
        for r in rows
    }


@dataclass(frozen=True, slots=True)
class Head:
    """The live row of an item a list names: its table, where it is stored, its key, title,
    version and revision, its label columns, and a memory's writer, by which a caller's own
    row of a set it reads on its own rows alone is judged ('' for a document, which names no
    writer a read judges by)."""

    table: str
    namespace: str
    item_key: str
    title: str
    version: int
    revision: int
    label_set_id: int
    input_namespaces: tuple[str, ...]
    reach_removed: tuple[str, ...]
    writer: str = ""


@dataclass(frozen=True, slots=True)
class _HeadOf:
    """How a head of an item kind is read: its table, the column that keys it beside the
    namespace, and the columns of each live row: its key, the id its write's audit row
    names it by (a memory's own id, a document's source), its title, version, revision,
    label columns and writer (`Head.writer`); a read adds its terms (`_heads_sql`)."""

    table: str
    key: str
    columns: str

    @property
    def sql(self) -> str:
        t = TABLES[self.table]
        return f"SELECT {self.columns} {t.source} WHERE org = {{org:String}} AND {t.live_sql}"


# The census of labelled reads sees `heads` and `write_heads` read each `table` here.
_HEAD_OF: Final = {
    "memory": _HeadOf(
        table="loom.memory",
        key="memory_key",
        columns="namespace, memory_key AS item_key, toString(memory_id) AS item_id,"
        f" substringUTF8(memory_key, 1, {TITLE_MAX}) AS title, version, 0 AS revision,"
        " label_set_id, input_namespaces, reach_removed, actor AS writer",
    ),
    "knowledge": _HeadOf(
        table="loom.documents",
        key="source_uri",
        columns="namespace, source_uri AS item_key, source_uri AS item_id,"
        f" substringUTF8(if(title != '', title, source_uri), 1, {TITLE_MAX}) AS title, version,"
        " revision, label_set_id, input_namespaces, reach_removed, '' AS writer",
    ),
}


def _heads_sql(
    h: _HeadOf, match: str, condition: str, by: str, newest: str = "version DESC"
) -> str:
    """The live rows of `h` that `match` names under `condition`, one row for each value
    of `by` (its first by `newest`: its newest version), in a fixed order and at most
    `cap`."""
    return (
        f"{h.sql} AND {match} AND {condition}"
        f" ORDER BY {by}, {newest} LIMIT 1 BY {by} LIMIT {{cap:UInt32}}"
    )


def _head(h: _HeadOf, r: Mapping[str, Any]) -> Head:
    return Head(
        table=h.table,
        namespace=str(r["namespace"]),
        item_key=str(r["item_key"]),
        title=str(r["title"])[:TITLE_MAX],
        version=int(r["version"]),
        revision=int(r["revision"] or 0),
        label_set_id=set_ids.u64(int(r["label_set_id"] or 0)),
        input_namespaces=tuple(str(e) for e in r["input_namespaces"] or ()),
        reach_removed=tuple(str(e) for e in r["reach_removed"] or ()),
        writer=str(r.get("writer") or ""),
    )


async def heads(
    org: str,
    refs: Iterable[tuple[str, str, str]],
    condition: str,
    params: Mapping[str, Any],
) -> dict[tuple[str, str, str], Head]:
    """The live row of each cited item `refs` names, (kind, target, key), under
    `condition` (bound in `params`), the caller's label scope over the items' namespaces:
    a reference names an item by its key alone, so the one row the caller reads at the
    key answers. An item stored in the target's shadow counts; one not held is absent.
    One statement per kind."""
    by_kind: dict[str, list[tuple[str, str]]] = {}
    for kind, namespace, key in refs:
        # An item of a target may be stored in its shadow.
        by_kind.setdefault(kind, []).extend([(namespace, key), (naming.shadow_of(namespace), key)])
    out: dict[tuple[str, str, str], Head] = {}
    for kind, pairs in sorted(by_kind.items()):
        h = _HEAD_OF[kind]
        match = f"(namespace, {h.key}) IN {{pairs:Array(Tuple(String, String))}}"
        bound = {**params, "org": org, "pairs": pairs, "cap": len(pairs)}
        with ch.query_tag("governance.labelled.heads"):
            rows = await ch.get_client().query_all(
                _heads_sql(h, match, condition, "namespace, item_key"), bound
            )
        for r in rows:
            item = (kind, naming.target_of(str(r["namespace"])), str(r["item_key"]))
            out.setdefault(item, _head(h, r))
    return out


def _uuid(text: str) -> str | None:
    try:
        return str(uuid.UUID(text))
    except ValueError:
        return None


async def write_heads(
    org: str, target: str, *, memory_ids: Collection[str], uris: Collection[str]
) -> dict[str, Head]:
    """The live row each write of a declared list wrote, in `target` or its shadow, by the
    id its audit row names it by: a memory by its own id, which names one row of the
    identity tuple, a document by its source. Read under no label condition: the caller
    titles a row only when its own scope admits it. A row since replaced or deleted is
    absent. Of the target's row and its shadow's at one version, the target's own, whose
    name sorts first, as the read by id answers that tie (`reads._row_by_id`). One
    statement per kind."""
    names = [target, naming.shadow_of(target)]
    canonical = {u: i for i in memory_ids if (u := _uuid(i)) is not None}
    out: dict[str, Head] = {}
    for h, ids, match in (
        (_HEAD_OF["memory"], sorted(canonical), "memory_id IN {ids:Array(UUID)}"),
        (_HEAD_OF["knowledge"], sorted(set(uris)), "source_uri IN {ids:Array(String)}"),
    ):
        if not ids:
            continue
        params = {"org": org, "names": names, "ids": ids, "cap": len(ids)}
        named = f"namespace IN {{names:Array(String)}} AND {match}"
        sql = _heads_sql(h, named, "1", "item_id", "version DESC, namespace")
        with ch.query_tag("governance.labelled.heads"):
            rows = await ch.get_client().query_all(sql, params)
        for r in rows:
            found = str(r["item_id"])
            out[canonical.get(found, found)] = _head(h, r)
    return out


# --- Label sets -------------------------------------------------------------------------

_SETS_NAMING_SQL: Final = """
SELECT namespace, label_set_id, input_namespaces
FROM loom.label_sets FINAL
WHERE org = {org:String} AND hasAny(input_namespaces, {entries:Array(String)}) AND removed = 0
  /*shadows*/
ORDER BY namespace, label_set_id
LIMIT {cap:UInt32}
"""
_SETS_NAMING_PG: Final = """
SELECT namespace, label_set_id, input_namespaces
FROM loom.label_sets
WHERE org = $1 AND input_namespaces && $2::text[] AND NOT removed
  AND ($3::text[] IS NULL OR namespace = ANY($3::text[]))
ORDER BY namespace, label_set_id
LIMIT $4
"""


async def sets_naming(
    org: str, entries: Sequence[str], *, shadows: Collection[str] | None = None
) -> tuple[dict[str, dict[int, tuple[str, ...]]], bool]:
    """The org's live label sets that hold one of `entries`, in `shadows` when given, by
    shadow and set id, and whether there were more than `SETS_NAMING_MAX` (the first by
    shadow and id are answered). Read with sequential consistency: a confirm writes the sets
    it moves rows to, and the lists are read again right after it."""
    if not entries or (shadows is not None and not shadows):
        return {}, False
    names = None if shadows is None else sorted(shadows)
    cap = SETS_NAMING_MAX + 1
    if pg.enabled():
        rows = await pg.fetch_rows(_SETS_NAMING_PG, org, list(entries), names, cap)
    else:
        params: dict[str, Any] = {"org": org, "entries": list(entries), "cap": cap}
        where = ""
        if names is not None:
            params["shadows"] = names
            where = "AND namespace IN {shadows:Array(String)}"
        sql = _SETS_NAMING_SQL.replace("/*shadows*/", where)
        with ch.query_tag("governance.labelled.sets"), ch.sequential_reads():
            rows = await ch.get_client().query_all(sql, params)
    out: dict[str, dict[int, tuple[str, ...]]] = {}
    for r in rows[:SETS_NAMING_MAX]:
        set_id = set_ids.u64(int(r["label_set_id"]))
        out.setdefault(str(r["namespace"]), {})[set_id] = tuple(r["input_namespaces"] or ())
    return out, len(rows) > SETS_NAMING_MAX


# --- Labelled rows ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Rows:
    """Which live rows a labelled list reads: those of `names` (a target, its shadow), of
    the label sets `sets` when given, and, when `lapsed` is given, carrying an entry it
    pairs with the row's own namespace, (namespace, entry): an entry that lapsed in one
    target may still hold in another."""

    names: tuple[str, ...]
    sets: tuple[int, ...] | None = None
    lapsed: tuple[tuple[str, str], ...] | None = None

    def where(self, params: dict[str, Any]) -> str:
        params["r_names"] = list(self.names)
        terms = ["namespace IN {r_names:Array(String)}"]
        if self.sets is not None:
            params["r_sets"] = list(self.sets)
            terms.append("has({r_sets:Array(UInt64)}, label_set_id)")
        if self.lapsed is not None:
            params["r_lapsed"] = list(self.lapsed)
            terms.append(
                "arrayExists(e -> has({r_lapsed:Array(Tuple(String, String))}, (namespace, e)),"
                " reach_removed)"
            )
        return " AND ".join(terms)

    def where_pg(self, args: list[Any]) -> str:
        args.append(list(self.names))
        terms = [f"namespace = ANY(${len(args)}::text[])"]
        if self.sets is not None:
            args.append([set_ids.pg_int64(i) for i in self.sets])
            terms.append(f"label_set_id = ANY(${len(args)}::bigint[])")
        if self.lapsed is not None:
            args += [[n for n, _ in self.lapsed], [e for _, e in self.lapsed]]
            terms.append(
                f"EXISTS (SELECT 1 FROM unnest(${len(args) - 1}::text[], ${len(args)}::text[])"
                " AS l(ns, entry) WHERE l.ns = namespace AND l.entry = ANY(reach_removed))"
            )
        return " AND ".join(terms)


def _in_clickhouse(t: Table) -> bool:
    """Whether ClickHouse holds `t`'s rows: Postgres alone holds working-memory blocks under
    its authority, while it publishes memory heads to ClickHouse."""
    return not (t.table == "loom.working_memory" and pg.enabled())


# A page is ordered by (written_at, table, namespace, id), newest first: the id names one
# row of a namespace, and the namespace tells apart rows of one key in two targets.
def _page_sql(t: Table, where: str) -> str:
    return f"""
SELECT {", ".join(t.key)}, {t.id_column} AS item_id,
       substringUTF8({t.title_sql}, 1, {TITLE_MAX}) AS title, version,
       {t.revision_sql} AS revision, input_namespaces, reach_removed, label_set_id,
       derived_from_run, {t.writer_sql} AS writer, {t.written_sql} AS written_at,
       {t.first_written_sql} AS first_written_at
{t.source}
WHERE org = {{org:String}} AND {where} AND {t.live_sql}
  AND ({t.written_sql}, {{tname:String}}, namespace, {t.id_column})
      < ({{c_at:DateTime64(3)}}, {{c_table:String}}, {{c_ns:String}}, {{c_id:String}})
ORDER BY {t.written_sql} DESC, namespace DESC, {t.id_column} DESC
LIMIT {{cap:UInt32}}
"""


_BLOCKS_PG: Final = f"""
SELECT {", ".join(TABLES["loom.working_memory"].key)}, {BLOCK_ID_PG} AS item_id,
       left(block_key, {TITLE_MAX}) AS title, version, 0 AS revision, input_namespaces,
       reach_removed, label_set_id, derived_from_run, '' AS writer, updated_at AS written_at,
       created_at AS first_written_at
FROM loom.working_memory
WHERE org = $1 AND /*where*/
  AND (updated_at, 'loom.working_memory', namespace, {BLOCK_ID_PG})
      < ($2::timestamptz, $3::text, $4::text, $5::text)
ORDER BY updated_at DESC, namespace DESC, item_id DESC
LIMIT $6
"""

# The cursor before every row: past any time a row is written at.
FIRST: Final = (datetime(2200, 1, 1), "", "", "")


async def page(org: str, rows: Rows, *, limit: int, after: Sequence[Any] = FIRST) -> list[Selected]:
    """The newest first of the live `rows` of every rewritten table past the cursor
    `after` (written_at, table, namespace, id), merged: at most `limit` + 1."""
    merged: list[Selected] = []
    for t in TABLES.values():
        if not _in_clickhouse(t):
            at = as_aware_utc(after[0])
            args: list[Any] = [org, at, after[1], after[2], after[3], limit + 1]
            sql = _BLOCKS_PG.replace("/*where*/", rows.where_pg(args))
            merged += [_selected(t, r) for r in await pg.fetch_rows(sql, *args)]
            continue
        params: dict[str, Any] = {
            "org": org,
            "tname": t.table,
            "c_at": after[0],
            "c_table": after[1],
            "c_ns": after[2],
            "c_id": after[3],
            "cap": limit + 1,
        }
        sql = _page_sql(t, rows.where(params))
        with ch.query_tag("governance.labelled.rows"):
            found = await ch.get_client().query_all(sql, params)
        merged += [_selected(t, r) for r in found]
    merged.sort(
        key=lambda s: (to_naive_utc(s.written_at), s.table, s.namespace, s.id), reverse=True
    )
    return merged[: limit + 1]


async def target_counts(
    org: str, target: str, *, readable: Sequence[int], unheld: Sequence[str]
) -> tuple[int, int]:
    """Of `target`'s live rows: the shadow rows whose label set is not among `readable`,
    and the rows carrying one of `unheld`. With no `unheld`, only the shadow is read."""
    shadow = naming.shadow_of(target)
    names = [target, shadow] if unheld else [shadow]
    unreadable = lapsed = 0
    for t in TABLES.values():
        if not _in_clickhouse(t):
            row = await pg.fetchrow(
                "SELECT count(*) FILTER (WHERE namespace = $3 AND NOT label_set_id ="
                " ANY($4::bigint[])) AS unreadable,"
                " count(*) FILTER (WHERE reach_removed && $5::text[]) AS lapsed"
                " FROM loom.working_memory WHERE org = $1 AND namespace = ANY($2::text[])",
                org,
                names,
                shadow,
                [set_ids.pg_int64(i) for i in readable],
                list(unheld),
            )
        else:
            params = {
                "org": org,
                "names": names,
                "shadow": shadow,
                "readable": list(readable),
                "unheld": list(unheld),
            }
            with ch.query_tag("governance.labelled.counts"):
                found = await ch.get_client().query_all(
                    f"SELECT countIf(namespace = {{shadow:String}} AND NOT"
                    f" has({{readable:Array(UInt64)}}, label_set_id)) AS unreadable,"
                    f" countIf(hasAny(reach_removed, {{unheld:Array(String)}})) AS lapsed"
                    f" {t.source} WHERE org = {{org:String}}"
                    f" AND namespace IN {{names:Array(String)}} AND {t.live_sql}",
                    params,
                )
            row = found[0] if found else None
        unreadable += int((row or {}).get("unreadable") or 0)
        lapsed += int((row or {}).get("lapsed") or 0)
    return unreadable, lapsed


# --- The worklist's waiting runs ----------------------------------------------------------
# The worklist is read again right after a confirm settles an item, so its two statements
# read with sequential consistency, as a read after the caller's own write does. Each
# carries a bound, the longest waiting first, and says when it reached it: past it a count
# is a floor.

# The (shadow, run, label set) groups one waiting read takes at most.
# not a setting: a bound on one count
WAITING_MAX: Final = 1_000


async def waiting_runs(
    org: str, sets: Mapping[str, Sequence[int]], *, cap: int = WAITING_MAX
) -> tuple[dict[tuple[str, str, int], datetime], bool]:
    """Each (shadow, run, label set) of the live rows of each shadow of `sets` under one of
    its sets, with the time its oldest row was written, over every rewritten table: one
    statement per table for every shadow. At most the `cap` longest waiting, and whether
    there were more."""
    wanted = {shadow: frozenset(ids) for shadow, ids in sets.items() if ids}
    out: dict[tuple[str, str, int], datetime] = {}
    if not wanted:
        return out, False
    shadows = sorted(wanted)
    ids = sorted({i for held in wanted.values() for i in held})
    capped = False
    for t in TABLES.values():
        if not _in_clickhouse(t):
            rows = await pg.fetch_rows(
                "SELECT namespace, derived_from_run AS run, label_set_id,"
                " min(updated_at) AS since FROM loom.working_memory WHERE org = $1"
                " AND namespace = ANY($2::text[]) AND label_set_id = ANY($3::bigint[])"
                " GROUP BY namespace, derived_from_run, label_set_id"
                " ORDER BY since, namespace, run, label_set_id LIMIT $4",
                org,
                shadows,
                [set_ids.pg_int64(i) for i in ids],
                cap + 1,
            )
        else:
            sql = (
                f"SELECT namespace, derived_from_run AS run, label_set_id,"
                f" min({t.written_sql}) AS since {t.source} WHERE org = {{org:String}}"
                " AND namespace IN {shadows:Array(String)}"
                f" AND has({{sets:Array(UInt64)}}, label_set_id) AND {t.live_sql}"
                " GROUP BY namespace, run, label_set_id"
                " ORDER BY since, namespace, run, label_set_id LIMIT {cap:UInt32}"
            )
            params = {"org": org, "shadows": shadows, "sets": ids, "cap": cap + 1}
            with ch.query_tag("governance.labelled.waiting"), ch.sequential_reads():
                rows = await ch.get_client().query_all(sql, params)
        capped = capped or len(rows) > cap
        for r in rows:
            shadow, set_id = str(r["namespace"]), set_ids.u64(int(r["label_set_id"]))
            if set_id not in wanted.get(shadow, ()):
                continue  # a set id of another shadow
            key = (shadow, str(r["run"]), set_id)
            since = to_naive_utc(r["since"])
            out[key] = min(out.get(key, since), since)
    if len(out) > cap:
        capped = True
        out = dict(sorted(out.items(), key=lambda kv: (kv[1], kv[0]))[:cap])
    return out, capped


# What a review marked: the Declared complete writes up to the newest one its preview hashed
# (`reviewed_through`), never up to the review's own time. A review hashes only the writes
# stamped long enough before its read to have landed (`app.declassify.reviewed_writes`), so
# a later write, landed or not, still waits. A review that hashed none marks nothing.
_REVIEWED_THROUGH: Final = (
    "parseDateTime64BestEffortOrZero(JSONExtractString(subject, 'reviewed_through'), 3, 'UTC')"
)

# Each target's runs with a Declared complete write since the run's last review. A write's
# audit row and a review's both name the target.
_DECLARED_RUNS_SQL: Final = f"""
SELECT d.namespace AS target, d.run AS run, minIf(d.ts, d.ts > r.reviewed) AS since
FROM (SELECT namespace, JSONExtractString(subject, 'derived_from_run') AS run, ts
      FROM loom.audit_log
      WHERE org = {{org:String}} AND namespace IN {{targets:Array(String)}}
        AND event_type IN {_WRITES} AND ts >= {{bound:DateTime64(3)}}
        AND JSONExtractString(subject, 'declaration') = 'complete') AS d
LEFT JOIN (SELECT namespace, JSONExtractString(subject, 'run') AS run,
                  max({_REVIEWED_THROUGH}) AS reviewed
           FROM loom.audit_log
           WHERE org = {{org:String}} AND namespace IN {{targets:Array(String)}}
             AND event_type = 'governance.declassified' AND ts >= {{bound:DateTime64(3)}}
             AND JSONExtractBool(subject, 'reviewed')
           GROUP BY namespace, run) AS r USING (namespace, run)
GROUP BY d.namespace, d.run
HAVING countIf(d.ts > r.reviewed) > 0
ORDER BY since, target, run
LIMIT {{cap:UInt32}} BY target
SETTINGS join_use_nulls = 0
"""


async def declared_runs(
    org: str, targets: Collection[str], *, bound: datetime, cap: int
) -> tuple[list[tuple[str, str, datetime]], bool]:
    """Each of `targets`' runs with a Declared complete write since `bound` and since the
    run's last review, the longest waiting first, with its first unreviewed write: at
    most `cap` a target, and whether a target had more. A write with no run groups under
    ''."""
    if not targets:
        return [], False
    params = {"org": org, "targets": sorted(targets), "bound": to_naive_utc(bound), "cap": cap + 1}
    with ch.query_tag("governance.labelled.declared_runs"), ch.sequential_reads():
        rows = await ch.get_client().query_all(_DECLARED_RUNS_SQL, params)
    kept: list[tuple[str, str, datetime]] = []
    taken: Counter[str] = Counter()
    for r in rows:
        target = str(r["target"])
        taken[target] += 1
        if taken[target] <= cap:
            kept.append((target, str(r["run"]), r["since"]))
    return kept, any(n > cap for n in taken.values())


# A run's last review, read by its confirm: a decision statement.
_REVIEW_SQL: Final = f"""
SELECT max({_REVIEWED_THROUGH}) AS reviewed
FROM loom.audit_log
WHERE org = {{org:String}} AND namespace = {{target:String}}
  AND event_type = 'governance.declassified' AND ts >= {{bound:DateTime64(3)}}
  AND JSONExtractBool(subject, 'reviewed') AND JSONExtractString(subject, 'run') = {{run:String}}
"""


async def last_review(org: str, target: str, run: str, *, bound: datetime) -> datetime:
    """The time of the newest of `run`'s Declared complete writes into `target` a review
    marked (`_REVIEWED_THROUGH`); the epoch when none since `bound`."""
    params = {"org": org, "target": target, "run": run, "bound": to_naive_utc(bound)}
    with ch.query_tag("governance.declassify.reviewed"), ch.sequential_reads():
        rows = await ch.get_client().query_all(_REVIEW_SQL, params, settings=ch.decision_settings())
    return (rows[0] if rows else {}).get("reviewed") or datetime(1970, 1, 1)


# not a setting: the orgs one backlog pass reads at most
REVIEW_ORGS_MAX: Final = 10_000
_REVIEW_ORGS_SQL: Final = f"""
SELECT DISTINCT org
FROM loom.namespace_label_settings FINAL
WHERE declassify_review = 1 AND org NOT IN {{refused:Array(String)}}
ORDER BY org
LIMIT {REVIEW_ORGS_MAX}
"""


async def review_orgs(*, refused: Collection[str]) -> list[str]:
    """The orgs with a namespace whose settings ask for review of labelled outputs, but
    those `refused` names."""
    with ch.query_tag("label_upkeep.backlog"):
        rows = await ch.get_client().query_all(_REVIEW_ORGS_SQL, {"refused": sorted(refused)})
    return [str(r["org"]) for r in rows]


__all__ = [
    "ADDRESS_SQL",
    "BLOCK_ID_PG",
    "BLOCK_ID_SQL",
    "FIRST",
    "NOT_REWRITTEN",
    "REVIEWED_WRITES_MAX",
    "Rows",
    "TABLES",
    "TABLE_OF_KIND",
    "WAITING_MAX",
    "Declared",
    "Disclosed",
    "Head",
    "Selected",
    "Selector",
    "Table",
    "cited",
    "declared",
    "declared_runs",
    "disclosed_sets",
    "disclosures",
    "external_counts",
    "heads",
    "last_review",
    "page",
    "review_orgs",
    "select",
    "select_sql",
    "selector_sql",
    "sets_naming",
    "target_counts",
    "waiting_runs",
    "write_heads",
]
