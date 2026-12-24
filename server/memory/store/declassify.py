"""The statements of a declassification and of the labelled outputs a declassify-role holder
reviews (docs/architecture/labels.md, "Declassify").

A declassification rewrites rows of the labelled tables a write stores labelled rows in
(`TABLES`); the other labelled tables hold no such row, each for its reason
(`NOT_REWRITTEN`), and a census test keeps the two equal to `label_scope.LABELLED_TABLES`.
Every selection is one decision statement per table over a target and its derived shadow,
read with sequential consistency: what a confirm hashes and rewrites is what every replica
holds. Under the Postgres memory authority, memory heads and working-memory blocks are read
from Postgres, which holds them.

The labelled lists read rows a declassify-role holder may not read whole: they never serve
a title the caller's own label scope does not admit (`label_scope.admits`), and they count
the rest. The writes' declarations and cited items are read from their audit rows, always by
the namespace and a time bound: the audit log's sort key is `(org, namespace, event_type,
ts)`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from types import MappingProxyType
from typing import Any, Final

from server.core import ch, naming, pg, set_ids
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.memory.domain.labels import TITLE_MAX, ItemKind

# A selection reads every replica's acknowledged writes and no cached condition.
_DECISION: Final = {"select_sequential_consistency": 1, "use_query_condition_cache": 0}
# The label sets of one org that name a label namespace, read at most.
# not a setting: a statement bound
SETS_NAMING_MAX: Final = 10_000
# The audit rows one labelled list reads for a page at most.
# not a setting: a statement bound
AUDIT_READ_MAX: Final = 10_000


@dataclass(frozen=True, slots=True)
class Table:
    """A labelled table a declassification rewrites: its rows' kind, the columns beside
    `org` that name one row (namespace first), the column an item's id matches, its
    title, live and written-time terms, and the column each filter field matches (None:
    no row of the table can match it). `pg`: Postgres holds it under its authority."""

    table: str
    kind: ItemKind
    key: tuple[str, ...]
    id_column: str
    title_sql: str
    live_sql: str
    written_sql: str
    writer_sql: str
    columns: Mapping[str, str | None]
    pg: bool


TABLES: Final[Mapping[str, Table]] = MappingProxyType(
    {
        "loom.memory": Table(
            table="loom.memory",
            kind="memory",
            key=("namespace", "agent", "user_id", "session_id", "memory_key"),
            id_column="toString(memory_id)",
            title_sql="memory_key",
            live_sql="tombstoned_at IS NULL",
            written_sql="created_at",
            writer_sql="actor",
            columns={"tags": "tags", "source_class": "source_class", "writer": "actor"},
            pg=True,
        ),
        "loom.working_memory": Table(
            table="loom.working_memory",
            kind="working_memory",
            key=("namespace", "agent", "user_id", "session_id", "run_id", "block_key"),
            id_column="block_key",
            title_sql="block_key",
            live_sql="tombstoned_at IS NULL",
            written_sql="created_at",
            writer_sql="''",
            columns={"tags": None, "source_class": None, "writer": None},
            pg=True,
        ),
        "loom.documents": Table(
            table="loom.documents",
            kind="document",
            key=("namespace", "source_uri"),
            id_column="source_uri",
            title_sql="if(title != '', title, source_uri)",
            live_sql="superseded_at IS NULL",
            written_sql="ingested_at",
            writer_sql="actor",
            columns={"tags": "tags", "source_class": "source_class", "writer": "actor"},
            pg=False,
        ),
    }
)
TABLE_OF_KIND: Final[Mapping[str, Table]] = MappingProxyType({t.kind: t for t in TABLES.values()})

# The labelled tables no write stores a labelled row in, so no declassification reaches
# one: each keeps the label columns of the head it is built from, or the defaults.
_NO_LABELLED_WRITE = (
    "no write path stores a labelled row here: its rows keep the default label columns, so "
    "no selection finds one"
)
NOT_REWRITTEN: Final[Mapping[str, str]] = MappingProxyType(
    dict.fromkeys(
        (
            "loom.memory_records",
            "loom.conversations",
            "loom.session_briefs",
            "loom.skills",
            "loom.knowledge_reports",
        ),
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
    """One selected row: its table, the columns that name it, its version, its item id and
    title, its label columns, the run it was derived in, its writer and when it was
    written."""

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

    @property
    def namespace(self) -> str:
        return self.key[0]

    @property
    def hashed(self) -> tuple[Any, ...]:
        """What a preview hash takes of the row: its table, key and version."""
        return (self.table, *self.key, self.version)


def selector_sql(t: Table, sel: Selector, params: dict[str, Any]) -> str | None:
    """`sel`'s condition over `t`, each value bound in `params`; None when no row of `t`
    can match it (an item of another kind, a filter field the table lacks)."""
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
SELECT {key}, {t.id_column} AS item_id, substring({t.title_sql}, 1, {TITLE_MAX}) AS title,
       version, input_namespaces, reach_removed, label_set_id, derived_from_run,
       {t.writer_sql} AS writer, {t.written_sql} AS written_at
FROM {t.table} FINAL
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
        if t.pg and pg.enabled():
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
        with ch.query_tag("governance.declassify.select"):
            rows = await ch.get_client().query_all(
                select_sql(t, condition), params, settings=dict(_DECISION)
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
    )


# Postgres: memory heads hold their label fields in the row's jsonb, working-memory blocks
# in columns of their own (schemas/pg_migrations/145_label_state.sql).
_PG_MEMORY: Final = {
    "entries": "coalesce(row->'input_namespaces', '[]'::jsonb)",
    "removals": "coalesce(row->'reach_removed', '[]'::jsonb)",
}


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
    args: list[Any] = [org, [target, naming.shadow_of(target)], list(entries), list(removals)]

    def bind(value: Any) -> str:
        args.append(value)
        return f"${len(args)}"

    memory = t.table == "loom.memory"
    if memory:
        label = f"({_PG_MEMORY['entries']} ?| $3::text[] OR {_PG_MEMORY['removals']} ?| $4::text[])"
        removed_sql = _PG_MEMORY["removals"]
        live = "row->>'tombstoned_at' IS NULL"
        written = "(row->>'created_at')::timestamp"
        columns = {
            "id": "memory_id::text",
            "title": "memory_key",
            "entries": f"ARRAY(SELECT jsonb_array_elements_text({_PG_MEMORY['entries']}))",
            "removals": f"ARRAY(SELECT jsonb_array_elements_text({removed_sql}))",
            "set": "coalesce((row->>'label_set_id')::numeric, 0)",
            "run": "coalesce(row->>'derived_from_run', '')",
            "writer": "coalesce(row->>'actor', '')",
        }
        field = {
            "tags": "coalesce(row->'tags', '[]'::jsonb) ?& {v}::text[]",
            "source_class": "row->>'source_class' = {v}::text",
            "writer": "row->>'actor' = {v}::text",
        }
    else:
        label = "(input_namespaces && $3::text[] OR reach_removed && $4::text[])"
        live = "TRUE"  # a deleted block leaves no row
        written = "created_at"
        columns = {
            "id": "block_key",
            "title": "block_key",
            "entries": "input_namespaces",
            "removals": "reach_removed",
            "set": "label_set_id",
            "run": "derived_from_run",
            "writer": "''",
        }
        field = {}
    terms = [label, live]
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
        if name not in field:
            return []
        terms.append(field[name].format(v=bind(value)))
    # A memory head's time is the naive UTC text its row holds; a block's a timestamptz.
    at = to_naive_utc if memory else as_aware_utc
    if sel.since is not None:
        terms.append(f"{written} >= {bind(at(sel.since))}")
    if sel.until is not None:
        terms.append(f"{written} < {bind(at(sel.until))}")
    if sel.lapsed is not None:
        held = (
            _PG_MEMORY["removals"] + " ?| {v}::text[]" if memory else "reach_removed && {v}::text[]"
        )
        terms.append(held.format(v=bind(list(sel.lapsed))))
    key = ", ".join(t.key)
    rows = await pg.fetch_rows(
        f"SELECT {key}, {columns['id']} AS item_id, left({columns['title']}, {TITLE_MAX}) AS title,"
        f" version, {columns['entries']} AS input_namespaces,"
        f" {columns['removals']} AS reach_removed, {columns['set']} AS label_set_id,"
        f" {columns['run']} AS derived_from_run, {columns['writer']} AS writer,"
        f" {written} AS written_at"
        f" FROM {t.table} WHERE org = $1 AND namespace = ANY($2::text[])"
        f" AND {' AND '.join(terms)} ORDER BY {key} LIMIT {bind(cap)}",
        *args,
    )
    return [_selected(t, r) for r in rows]


# --- The declarations of writes, from their audit rows ----------------------------------

# The audit rows of a target's labelled writes: `memory.set` names a memory by its id and
# `knowledge.upsert` a document by its address; both carry the write's label fields.
_WRITES: Final = "('memory.set', 'knowledge.upsert')"
_DECLARED_SQL: Final = f"""
SELECT ts, event_type, actor, JSONExtractString(subject, 'memory_id') AS memory_id,
       JSONExtractString(subject, 'memory_key') AS memory_key,
       JSONExtractString(subject, 'source_uri') AS source_uri,
       JSONExtractString(subject, 'derived_from_run') AS run,
       JSONExtract(subject, 'excluded_reads', 'Array(String)') AS excluded
FROM loom.audit_log
WHERE org = {{org:String}} AND namespace IN ({{target:String}}, {{shadow:String}})
  AND event_type IN {_WRITES} AND ts >= {{since:DateTime64(3)}}
  AND JSONExtractString(subject, 'declaration') = {{declaration:String}}
  /*more*/
ORDER BY ts DESC, memory_id, source_uri
LIMIT {{cap:UInt32}}
"""


@dataclass(frozen=True, slots=True)
class Declared:
    """One labelled write's audit row: when, which op, by whom, the row it wrote (a
    memory id and key, or a document address), its run and the namespaces its runs read
    that its label leaves out."""

    ts: datetime
    op: str
    actor: str
    memory_id: str
    memory_key: str
    source_uri: str
    run: str
    excluded: tuple[str, ...]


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
    before: tuple[datetime, str, str] | None = None,
) -> list[Declared]:
    """The newest first of `target`'s writes declared `declaration` since `since`, at most
    `cap`: those of one writer on one day, or of one run, when named; those past the
    cursor `before` (ts, memory_id, source_uri) when given."""
    params: dict[str, Any] = {
        "org": org,
        "target": target,
        "shadow": naming.shadow_of(target),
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
        more.append("AND JSONExtractString(subject, 'derived_from_run') = {run:String}")
    if before is not None:
        params |= {"b_ts": before[0], "b_mid": before[1], "b_uri": before[2]}
        more.append(
            "AND (ts, JSONExtractString(subject, 'memory_id'),"
            " JSONExtractString(subject, 'source_uri'))"
            " < ({b_ts:DateTime64(3)}, {b_mid:String}, {b_uri:String})"
        )
    sql = _DECLARED_SQL.replace("/*more*/", " ".join(more))
    with ch.query_tag("governance.labelled.declared"):
        rows = await ch.get_client().query_all(sql, params, settings=dict(_DECISION))
    return [
        Declared(
            ts=r["ts"],
            op=str(r["event_type"]),
            actor=str(r["actor"]),
            memory_id=str(r["memory_id"]),
            memory_key=str(r["memory_key"]),
            source_uri=str(r["source_uri"]),
            run=str(r["run"]),
            excluded=tuple(str(n) for n in r["excluded"] or ()),
        )
        for r in rows
    ]


_EXTERNAL_SQL: Final = f"""
SELECT actor AS writer, toDate(ts) AS day, count() AS writes
FROM loom.audit_log
WHERE org = {{org:String}} AND namespace IN ({{target:String}}, {{shadow:String}})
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
    params = {
        "org": org,
        "target": target,
        "shadow": naming.shadow_of(target),
        "since": to_naive_utc(since),
        "cap": cap,
    }
    with ch.query_tag("governance.labelled.external"):
        rows = await ch.get_client().query_all(_EXTERNAL_SQL, params, settings=dict(_DECISION))
    return [(str(r["writer"]), r["day"], int(r["writes"])) for r in rows]


_CITED_SQL: Final = f"""
SELECT JSONExtractString(subject, 'memory_id') AS mid,
       JSONExtractString(subject, 'source_uri') AS uri,
       argMax(JSONExtract(subject, 'derived_from', 'Array(String)'), ts) AS refs
FROM loom.audit_log
WHERE org = {{org:String}} AND namespace IN {{targets:Array(String)}}
  AND event_type IN {_WRITES}
  AND ts >= {{oldest:DateTime64(3)}} - INTERVAL 1 MINUTE
  AND (mid IN {{memory_ids:Array(String)}} OR uri IN {{uris:Array(String)}})
GROUP BY mid, uri
LIMIT {{cap:UInt32}}
"""


async def cited(
    org: str,
    targets: Collection[str],
    *,
    memory_ids: Collection[str],
    uris: Collection[str],
    oldest: datetime,
) -> dict[tuple[str, str], tuple[str, ...]]:
    """The references the latest write of each memory id and document address sent in
    `derived_from`, by (memory id, address) with the other ''; read from `oldest` on. A
    write that sent none is absent."""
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
        rows = await ch.get_client().query_all(_CITED_SQL, params, settings=dict(_DECISION))
    return {
        (str(r["mid"]), str(r["uri"])): tuple(str(x) for x in r["refs"] or ())
        for r in rows
        if r["refs"]
    }


async def cited_titles(
    org: str, refs: Iterable[tuple[str, str, str]], condition: str, params: dict[str, Any]
) -> dict[tuple[str, str, str], tuple[str, str, int]]:
    """The stored namespace, title and version of each item `refs` names, (kind,
    namespace, key), that the live rows under `condition` (the caller's label scope over
    the items' namespaces, bound in `params`) hold; an item they do not hold is absent.
    One statement per kind."""
    by_kind: dict[str, list[tuple[str, str]]] = {}
    for kind, namespace, key in refs:
        # An item of a target may be stored in its shadow.
        by_kind.setdefault(kind, []).extend([(namespace, key), (naming.shadow_of(namespace), key)])
    out: dict[tuple[str, str, str], tuple[str, str, int]] = {}
    for kind, pairs in sorted(by_kind.items()):
        if kind == "memory":
            sql = (
                "SELECT namespace, memory_key AS key, memory_key AS title, version"
                " FROM loom.memory FINAL"
                " WHERE org = {org:String} AND (namespace, memory_key) IN"
                " {pairs:Array(Tuple(String, String))} AND tombstoned_at IS NULL"
            )
        else:
            sql = (
                "SELECT namespace, source_uri AS key, if(title != '', title, source_uri) AS title,"
                " version"
                " FROM loom.documents FINAL WHERE org = {org:String} AND (namespace, source_uri)"
                " IN {pairs:Array(Tuple(String, String))} AND superseded_at IS NULL"
            )
        bound = {**params, "org": org, "pairs": pairs}
        with ch.query_tag("governance.labelled.cited_titles"):
            rows = await ch.get_client().query_all(
                f"{sql} AND {condition} LIMIT {len(pairs) * 4}", bound
            )
        for r in rows:
            item = (kind, naming.target_of(str(r["namespace"])), str(r["key"]))
            held = (str(r["namespace"]), str(r["title"])[:TITLE_MAX], int(r["version"]))
            out.setdefault(item, held)
    return out


# --- Label sets -------------------------------------------------------------------------

_SETS_NAMING_SQL: Final = f"""
SELECT namespace, label_set_id, input_namespaces
FROM loom.label_sets FINAL
WHERE org = {{org:String}} AND hasAny(input_namespaces, {{entries:Array(String)}}) AND removed = 0
ORDER BY namespace, label_set_id
LIMIT {SETS_NAMING_MAX}
"""
_SETS_NAMING_PG: Final = f"""
SELECT namespace, label_set_id, input_namespaces
FROM loom.label_sets
WHERE org = $1 AND input_namespaces && $2::text[] AND NOT removed
ORDER BY namespace, label_set_id
LIMIT {SETS_NAMING_MAX}
"""


async def sets_naming(org: str, entries: Sequence[str]) -> dict[str, dict[int, tuple[str, ...]]]:
    """The org's live label sets that hold one of `entries`, by shadow and set id."""
    if not entries:
        return {}
    if pg.enabled():
        rows = await pg.fetch_rows(_SETS_NAMING_PG, org, list(entries))
    else:
        with ch.query_tag("governance.labelled.sets"):
            rows = await ch.get_client().query_all(
                _SETS_NAMING_SQL, {"org": org, "entries": list(entries)}, settings=dict(_DECISION)
            )
    out: dict[str, dict[int, tuple[str, ...]]] = {}
    for r in rows:
        set_id = set_ids.u64(int(r["label_set_id"]))
        out.setdefault(str(r["namespace"]), {})[set_id] = tuple(r["input_namespaces"] or ())
    return out


# --- Labelled rows ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Rows:
    """Which live rows a labelled list reads: those of `names` (a target, its shadow), of
    the label sets `sets` when given, and carrying one of `lapsed` when given."""

    names: tuple[str, ...]
    sets: tuple[int, ...] | None = None
    lapsed: tuple[str, ...] | None = None

    def where(self, params: dict[str, Any]) -> str:
        params["r_names"] = list(self.names)
        terms = ["namespace IN {r_names:Array(String)}"]
        if self.sets is not None:
            params["r_sets"] = list(self.sets)
            terms.append("has({r_sets:Array(UInt64)}, label_set_id)")
        if self.lapsed is not None:
            params["r_lapsed"] = list(self.lapsed)
            terms.append("hasAny(reach_removed, {r_lapsed:Array(String)})")
        return " AND ".join(terms)

    def where_pg(self, args: list[Any]) -> str:
        args.append(list(self.names))
        terms = [f"namespace = ANY(${len(args)}::text[])"]
        if self.sets is not None:
            args.append([set_ids.pg_int64(i) for i in self.sets])
            terms.append(f"label_set_id = ANY(${len(args)}::bigint[])")
        if self.lapsed is not None:
            args.append(list(self.lapsed))
            terms.append(f"reach_removed && ${len(args)}::text[]")
        return " AND ".join(terms)


def _in_clickhouse(t: Table) -> bool:
    """Whether ClickHouse holds `t`'s rows: Postgres alone holds working-memory blocks under
    its authority, while it publishes memory heads to ClickHouse."""
    return not (t.table == "loom.working_memory" and pg.enabled())


def _page_sql(t: Table, where: str) -> str:
    return f"""
SELECT {", ".join(t.key)}, {t.id_column} AS item_id,
       substring({t.title_sql}, 1, {TITLE_MAX}) AS title, version, input_namespaces,
       reach_removed, label_set_id, derived_from_run, {t.writer_sql} AS writer,
       {t.written_sql} AS written_at
FROM {t.table} FINAL
WHERE org = {{org:String}} AND {where} AND {t.live_sql}
  AND ({t.written_sql}, {{tname:String}}, {t.id_column}) < ({{c_at:DateTime64(3)}},
       {{c_table:String}}, {{c_id:String}})
ORDER BY {t.written_sql} DESC, {t.id_column} DESC
LIMIT {{cap:UInt32}}
"""


_BLOCKS_PG: Final = f"""
SELECT {", ".join(TABLES["loom.working_memory"].key)}, block_key AS item_id,
       left(block_key, {TITLE_MAX}) AS title, version, input_namespaces, reach_removed,
       label_set_id, derived_from_run, '' AS writer, created_at AS written_at
FROM loom.working_memory
WHERE org = $1 AND /*where*/
  AND (created_at, 'loom.working_memory', block_key) < ($2::timestamptz, $3::text, $4::text)
ORDER BY created_at DESC, block_key DESC
LIMIT $5
"""

# The cursor before every row: past any time a row is written at.
FIRST: Final = (datetime(2200, 1, 1), "", "")


async def page(
    org: str, rows: Rows, *, limit: int, after: tuple[datetime, str, str] = FIRST
) -> list[Selected]:
    """The newest first of the live `rows` of every rewritten table past the cursor
    `after` (written_at, table, id), merged: at most `limit` + 1."""
    merged: list[Selected] = []
    for t in TABLES.values():
        if not _in_clickhouse(t):
            args: list[Any] = [org, as_aware_utc(after[0]), after[1], after[2], limit + 1]
            sql = _BLOCKS_PG.replace("/*where*/", rows.where_pg(args))
            merged += [_selected(t, r) for r in await pg.fetch_rows(sql, *args)]
            continue
        params: dict[str, Any] = {
            "org": org,
            "tname": t.table,
            "c_at": after[0],
            "c_table": after[1],
            "c_id": after[2],
            "cap": limit + 1,
        }
        sql = _page_sql(t, rows.where(params))
        with ch.query_tag("governance.labelled.rows"):
            found = await ch.get_client().query_all(sql, params, settings=dict(_DECISION))
        merged += [_selected(t, r) for r in found]
    merged.sort(key=lambda s: (to_naive_utc(s.written_at), s.table, s.id), reverse=True)
    return merged[: limit + 1]


async def target_counts(
    org: str, target: str, *, readable: Sequence[int], unheld: Sequence[str]
) -> tuple[int, int]:
    """Of `target`'s live rows: the shadow rows whose label set is not among `readable`,
    and the rows carrying one of `unheld`."""
    shadow = naming.shadow_of(target)
    unreadable = lapsed = 0
    for t in TABLES.values():
        if not _in_clickhouse(t):
            row = await pg.fetchrow(
                "SELECT count(*) FILTER (WHERE namespace = $3 AND NOT label_set_id ="
                " ANY($4::bigint[])) AS unreadable,"
                " count(*) FILTER (WHERE reach_removed && $5::text[]) AS lapsed"
                " FROM loom.working_memory WHERE org = $1 AND namespace = ANY($2::text[])",
                org,
                [target, shadow],
                shadow,
                [set_ids.pg_int64(i) for i in readable],
                list(unheld),
            )
        else:
            params = {
                "org": org,
                "names": [target, shadow],
                "shadow": shadow,
                "readable": list(readable),
                "unheld": list(unheld),
            }
            with ch.query_tag("governance.labelled.counts"):
                found = await ch.get_client().query_all(
                    f"SELECT countIf(namespace = {{shadow:String}} AND NOT"
                    f" has({{readable:Array(UInt64)}}, label_set_id)) AS unreadable,"
                    f" countIf(hasAny(reach_removed, {{unheld:Array(String)}})) AS lapsed"
                    f" FROM {t.table} FINAL WHERE org = {{org:String}}"
                    f" AND namespace IN {{names:Array(String)}} AND {t.live_sql}",
                    params,
                    settings=dict(_DECISION),
                )
            row = found[0] if found else None
        unreadable += int((row or {}).get("unreadable") or 0)
        lapsed += int((row or {}).get("lapsed") or 0)
    return unreadable, lapsed


# --- The worklist's waiting runs ----------------------------------------------------------


async def waiting_runs(
    org: str, shadow: str, sets: Sequence[int]
) -> dict[tuple[str, int], datetime]:
    """Each (run, label set) of the live rows of `shadow` under one of `sets`, with the
    time its oldest row was written, over every rewritten table."""
    out: dict[tuple[str, int], datetime] = {}
    if not sets:
        return out
    for t in TABLES.values():
        if not _in_clickhouse(t):
            rows = await pg.fetch_rows(
                "SELECT derived_from_run AS run, label_set_id, min(created_at) AS since"
                " FROM loom.working_memory WHERE org = $1 AND namespace = $2"
                " AND label_set_id = ANY($3::bigint[]) GROUP BY derived_from_run, label_set_id",
                org,
                shadow,
                [set_ids.pg_int64(i) for i in sets],
            )
        else:
            sql = (
                f"SELECT derived_from_run AS run, label_set_id, min({t.written_sql}) AS since"
                f" FROM {t.table} FINAL WHERE org = {{org:String}}"
                " AND namespace = {shadow:String}"
                f" AND has({{sets:Array(UInt64)}}, label_set_id) AND {t.live_sql}"
                " GROUP BY run, label_set_id"
            )
            params = {"org": org, "shadow": shadow, "sets": list(sets)}
            with ch.query_tag("governance.labelled.waiting"), ch.sequential_reads():
                rows = await ch.get_client().query_all(sql, params, settings=dict(_DECISION))
        for r in rows:
            key = (str(r["run"]), set_ids.u64(int(r["label_set_id"])))
            since = to_naive_utc(r["since"])
            out[key] = min(out.get(key, since), since)
    return out


_DECLARED_RUNS_SQL: Final = f"""
SELECT d.run AS run, minIf(d.ts, d.ts > r.reviewed) AS since
FROM (SELECT JSONExtractString(subject, 'derived_from_run') AS run, ts
      FROM loom.audit_log
      WHERE org = {{org:String}} AND namespace = {{target:String}}
        AND event_type IN {_WRITES} AND ts >= {{bound:DateTime64(3)}}
        AND JSONExtractString(subject, 'declaration') = 'complete' /*run*/) AS d
LEFT JOIN (SELECT JSONExtractString(subject, 'run') AS run, max(ts) AS reviewed
           FROM loom.audit_log
           WHERE org = {{org:String}} AND namespace = {{target:String}}
             AND event_type = 'governance.declassified' AND ts >= {{bound:DateTime64(3)}}
             AND JSONExtractBool(subject, 'reviewed')
           GROUP BY run) AS r USING (run)
GROUP BY d.run
HAVING countIf(d.ts > r.reviewed) > 0
ORDER BY since, run
LIMIT {{cap:UInt32}}
SETTINGS join_use_nulls = 0
"""


async def declared_runs(
    org: str, target: str, *, bound: datetime, cap: int, run: str | None = None
) -> list[tuple[str, datetime]]:
    """`target`'s runs with a Declared complete write since `bound` and since the run's last
    review, the longest waiting first, each with its first unreviewed write: at most `cap`,
    or the one `run` when named. A write with no run groups under ''."""
    params: dict[str, Any] = {
        "org": org,
        "target": target,
        "bound": to_naive_utc(bound),
        "cap": cap,
    }
    sql = _DECLARED_RUNS_SQL
    if run is not None:
        params["run"] = run
        sql = sql.replace(
            "/*run*/", "AND JSONExtractString(subject, 'derived_from_run') = {run:String}"
        )
    with ch.query_tag("governance.labelled.declared_runs"), ch.sequential_reads():
        rows = await ch.get_client().query_all(sql, params, settings=dict(_DECISION))
    return [(str(r["run"]), r["since"]) for r in rows]


_REVIEW_SQL: Final = """
SELECT max(ts) AS reviewed
FROM loom.audit_log
WHERE org = {org:String} AND namespace = {target:String}
  AND event_type = 'governance.declassified' AND ts >= {bound:DateTime64(3)}
  AND JSONExtractBool(subject, 'reviewed') AND JSONExtractString(subject, 'run') = {run:String}
"""


async def last_review(org: str, target: str, run: str, *, bound: datetime) -> datetime:
    """When `run`'s Declared complete writes into `target` were last marked reviewed; the
    epoch when never since `bound`."""
    params = {"org": org, "target": target, "run": run, "bound": to_naive_utc(bound)}
    with ch.query_tag("governance.declassify.reviewed"), ch.sequential_reads():
        rows = await ch.get_client().query_all(_REVIEW_SQL, params, settings=dict(_DECISION))
    return (rows[0] if rows else {}).get("reviewed") or datetime(1970, 1, 1)


# not a setting: the orgs one backlog pass reads at most
REVIEW_ORGS_MAX: Final = 10_000
_REVIEW_ORGS_SQL: Final = f"""
SELECT DISTINCT org
FROM loom.namespace_label_settings FINAL
WHERE declassify_review = 1
ORDER BY org
LIMIT {REVIEW_ORGS_MAX}
"""


async def review_orgs() -> list[str]:
    """The orgs with a namespace whose settings ask for review of labelled outputs."""
    with ch.query_tag("label_upkeep.backlog"):
        rows = await ch.get_client().query_all(_REVIEW_ORGS_SQL, {}, settings=dict(_DECISION))
    return [str(r["org"]) for r in rows]


__all__ = [
    "FIRST",
    "NOT_REWRITTEN",
    "Rows",
    "TABLES",
    "TABLE_OF_KIND",
    "Declared",
    "Selected",
    "Selector",
    "Table",
    "cited",
    "cited_titles",
    "declared",
    "declared_runs",
    "external_counts",
    "last_review",
    "page",
    "review_orgs",
    "select",
    "select_sql",
    "selector_sql",
    "sets_naming",
    "target_counts",
    "waiting_runs",
]
