"""An org admin's ledger reads, and the other org-wide reads of tables whose mirrors, code
stores and derived shadows hold rows, skip those namespaces' granules. Their scope leaves
those namespaces out by the form of their names (`naming.not_reserved_sql`), a term the
sort key cannot narrow to, so each such table carries a minmax skip index on the same
expression, and the rows a read counts do not grow with those namespaces' rows. The reads
run on clickhouse-local against the production table definitions."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest

from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.core import naming
from server.erasure.store import exports, writes_left
from server.insights.app import audit as audit_app
from server.insights.store import admin as admin_store
from server.insights.store import audit as audit_store
from server.insights.store import cost as cost_store
from server.knowledge.store import speaker_matches, vector_index
from server.memory.app import owner_report
from server.memory.store import decision_owners, records
from server.observability.store.event_reads import hold_serving_none
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, external_tables, rows_read

sql_test = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# The tables an org-wide scope reads the ledger from: both event streams, the cost
# roll-up and the turn ledger.
LEDGER_TABLES = (
    "agent_events",
    "agent_events_private",
    "agent_cost_rollup_daily",
    "agent_turn_usage",
)
# The other tables an org-wide read leaves the reserved namespaces out of by the same term,
# whose reserved namespaces hold rows: the documents, turn maps, chunks and conversation
# turns that mirrors and derived shadows hold, the memory, usage and decision records of
# the shadows and the org layer, and their audit rows.
ORG_READ_TABLES = (
    "documents",
    "discussion_turns",
    "chunks",
    "conversations",
    "memory",
    "memory_usage_totals",
    "memory_records",
    "audit_log",
)
ORG = "acme"
# The rows of a granule, as each ledger table declares it.
GRANULE = 8192
# A mirror, a code store and a derived shadow, each of many granules.
RESERVED = ("acl-0123456789abcdef01234567", "crs-0123456789abcdef01234567", "team-a~derived")
RESERVED_GRANULES = 16
# What the admin reads: a namespace, and one whose name starts as a mirror's does but is
# not of its form, which sorts between the mirror and the code store.
SHOWN = {"team-a": 50, "acl-team": 7}
# A namespace the admin is not shown, as a restricted one it holds no grant for.
HIDDEN = ("team-hidden",)
ADMIN = AuthInfo(
    subject="owner", org=ORG, namespaces=("*",), roles=(Role.ORG_ADMIN,), is_service_account=False
)
# Every row's day, the summary's window and the month the roll-up's marks name: the
# statements read no clock.
DAY = date(2026, 6, 10)
WINDOW = (date(2026, 6, 1), date(2026, 6, 30))


# The tables read under `FINAL` in a statement that sends `naming.FINAL_SKIPS_RESERVED`,
# whose settings apply to each such read, without exact mode and with every skip index of
# the table: the turn ledger (`cost.agent_summary_rows`), the decision records
# (`records.namespaces_holding`), and the label sets, service accounts and namespaces the
# memory reads' scope terms, writer list and namespace list read.
FINAL_INEXACT_TABLES = (
    "agent_turn_usage",
    "memory_records",
    "label_sets",
    "service_accounts",
    "namespaces",
)


def _sort_key(table: str) -> set[str]:
    """The columns of `table`'s sort key."""
    (key,) = re.findall(r"^ORDER BY \((.+)\)$", ddl(table), re.M)
    return {column.strip() for column in key.split(",")}


def _skip_index_columns(table: str) -> dict[str, set[str]]:
    """The columns each skip index of `table` reads, by the index's name: the column names
    its expression holds outside string literals."""
    text = ddl(table)
    columns = set(re.findall(r"^    `(\w+)` ", text, re.M))
    return {
        name: columns & set(re.findall(r"\w+", re.sub(r"'(?:[^'\\]|\\.)*'", "", expression)))
        for name, expression in re.findall(r"^    INDEX (\w+) (.+) TYPE ", text, re.M)
    }


def test_each_table_read_org_wide_indexes_the_reserved_name_term() -> None:
    """Fails when a ledger table or another table an org-wide read leaves the reserved
    namespaces out of loses its index, or the index's expression drifts from the term
    `not_reserved_sql` negates: ClickHouse matches an index to a condition by its
    expression, so a different text is an index no read uses. Fails too when a table read
    under `FINAL` without exact mode gains a skip index on a column outside its sort key
    that the read does not leave out, which could skip the granule of a key's newest
    version and keep an older one: one of `FINAL_INEXACT_TABLES`, or `loom.memory` with
    an index `naming.MEMORY_UNKEYED_INDEXES` does not name. A name the list holds that the
    table lacks passes, as the list names a new index one release before its migration;
    a keyed index on the list fails, since the reads would ignore it."""
    for table in (*LEDGER_TABLES, *ORG_READ_TABLES):
        indexes = re.findall(
            r"INDEX reserved_namespace_minmax (.+) TYPE (\w+) GRANULARITY (\d+)", ddl(table)
        )
        assert indexes == [(naming.reserved_name_sql(), "minmax", "1")], table
    assert naming.not_reserved_sql() == f"NOT {naming.reserved_name_sql()}"
    for table in FINAL_INEXACT_TABLES:
        indexed = _skip_index_columns(table)
        assert all(indexed.values()), (table, indexed)
        outside = {name: cols - _sort_key(table) for name, cols in indexed.items()}
        assert {name: cols for name, cols in outside.items() if cols} == {}, (
            f"{table}: an index outside the sort key lands one release after every read that"
            " sends FINAL_SKIPS_RESERVED ignores it (rolling-upgrades.md#the-rules)"
        )
    indexed = _skip_index_columns("memory")
    assert all(indexed.values()), indexed
    unkeyed = {name for name, cols in indexed.items() if cols - _sort_key("memory")}
    listed = set(naming.MEMORY_UNKEYED_INDEXES)
    assert unkeyed - listed == set(), (
        "an unkeyed loom.memory index is named in naming.MEMORY_UNKEYED_INDEXES one release"
        " before the migration that adds it lands, on main before the previous release line"
        " is cut, since ClickHouse ignores a listed name the table lacks; listing it in the"
        " migration's own release lets the build before it read the index"
        " (rolling-upgrades.md#the-rules)"
    )
    assert listed & (set(indexed) - unkeyed) == set(), "a keyed index is one the reads use"


def _rows(table: str, namespace: str, n: int) -> str:
    """`n` rows of `namespace` in `table` on `DAY`, each its own key."""
    at = f"toDateTime64('{DAY} 12:00:00', 3)"
    if table.startswith("agent_events"):
        return (
            f"INSERT INTO loom.{table} (ts, org, namespace, agent, operation, ingested_at, "
            f"upstream_cost_usd) SELECT {at}, '{ORG}', '{namespace}', toString(number), "
            f"'memory.ask', {at}, 0.001 FROM numbers({n})"
        )
    if table == "agent_cost_rollup_daily":
        return (
            f"INSERT INTO loom.{table} (org, namespace, agent, day, operation, ops_state) "
            f"SELECT '{ORG}', '{namespace}', toString(number), toDate('{DAY}'), 'memory.ask', "
            f"countState() FROM numbers({n}) GROUP BY number"
        )
    return (
        f"INSERT INTO loom.{table} (org, namespace, session_id, message_id, turn_at, version) "
        f"SELECT '{ORG}', '{namespace}', 's', toString(number), {at}, 1 FROM numbers({n})"
    )


class CountedCH(KeptCH):
    """The ledger tables, each holding `SHOWN` and `reserved` rows of each of `RESERVED`,
    merged into one part, read as a KeptCH that keeps the rows ClickHouse read for each
    statement it answers, under a profile that turns `use_skip_indexes_if_final` off below
    the settings the statement sends, and for a `FINAL` statement also the rows it reads
    with the skip off whatever it sends. agent_events refuses a mirror's rows, which go to
    agent_events_private."""

    # A `FINAL` read skips a granule by an index only when it sends the setting, and reads
    # in exact mode unless it sends that off.
    PROFILE: ClassVar[dict[str, int]] = {
        "use_skip_indexes_if_final": 0,
        "use_skip_indexes_if_final_exact_mode": 1,
    }

    def __init__(self, path: Path, reserved: int) -> None:
        setup = [ddl(table) for table in LEDGER_TABLES]
        for table in LEDGER_TABLES:
            setup += [_rows(table, ns, n) for ns, n in SHOWN.items()]
            setup += [
                _rows(table, ns, reserved)
                for ns in RESERVED
                if not (table == "agent_events" and naming.is_mirror_name(ns))
            ]
            setup.append(f"OPTIMIZE TABLE loom.{table} FINAL")
        super().__init__(path, *setup)
        self.read: list[int] = []
        # What each `FINAL` statement reads with the skip off; None for any other statement.
        self.unskipped: list[int | None] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        kw["settings"] = {**self.PROFILE, **(kw.get("settings") or {})}
        self.read.append(self.rows_read(sql, params, settings=kw["settings"]))
        off = {**kw["settings"], "use_skip_indexes_if_final": 0}
        final = re.search(r"\bFINAL\b", sql) is not None
        self.unskipped.append(self.rows_read(sql, params, settings=off) if final else None)
        return await super().query_all(sql, params, **kw)


async def _admin_reads(ch: CountedCH) -> list[dict[str, int]]:
    """What each counted ledger read of an org admin answers by namespace: the ops of
    `cost.summary`'s roll-up and scan, then the turns of `cost.agent_summary`'s turn
    ledger, under the scope both ops build (`resolve_org_scope`)."""
    scope = await auth_context.resolve_org_scope(ORG)
    assert naming.not_reserved_sql() in scope.where and scope.hidden == HIDDEN
    assert scope.params["col_readable"] == []
    where, params = cost_store.summary_where(
        ORG, *WINDOW, scope_where=scope.where, scope_params=dict(scope.params), filters={}
    )
    params.update(hold_serving_none())  # the summary binds the ledger labels it serves
    answers = []
    for scan in (False, True):
        rows = await cost_store.summary_rows(
            where,
            params,
            dims=["namespace"],
            scan=scan,
            include_cache=False,
            include_marked=True,
            unpriced_marked=True,
            groups=None,
            ch=ch,
        )
        answers.append({r["namespace"]: int(r["ops"]) for r in rows})
    turns = await cost_store.agent_summary_rows(
        ORG,
        *WINDOW,
        dims=["namespace"],
        namespace=None,
        scope_where=scope.where,
        scope_params=dict(scope.params),
        agent=None,
        consumer=None,
        ch=ch,
    )
    answers.append({r["namespace"]: int(r["turns"]) for r in turns})
    return answers


@sql_test
def test_an_org_admins_ledger_reads_read_only_the_reserved_rows_at_a_shown_namespaces_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org admin's counted ledger read reads a mirror's, a code store's or a
    derived shadow's rows past the granules at the edges of a shown namespace's key range,
    or when the read drops a shown row, a namespace whose name only starts as a reserved
    one does included. The admin's scope also leaves out a namespace it is not shown and
    the collections it cannot read."""

    async def hidden(org: str) -> list[str]:
        return list(HIDDEN)

    async def no_collections(org: str) -> list[str]:
        return []

    async def no_marks(ch: Any) -> tuple[date, cost_store.Marks]:
        """The roll-up's marks with no fold yet: none, in the month of `DAY`."""
        return DAY.replace(day=1), {}

    monkeypatch.setattr(auth_context, "current_auth", lambda: ADMIN)
    monkeypatch.setattr(auth_context, "org_wide_read_hidden", hidden)
    monkeypatch.setattr(auth_context, "readable_collections", no_collections)
    monkeypatch.setattr(cost_store, "rollup_marks", no_marks)
    ch = CountedCH(tmp_path, RESERVED_GRANULES * GRANULE)
    # With no marks the roll-up counts its own rows and both streams' rows, which it has
    # not folded; the scan counts both streams' rows, the turn ledger its own.
    assert asyncio.run(_admin_reads(ch)) == [
        {ns: 3 * n for ns, n in SHOWN.items()},
        {ns: 2 * n for ns, n in SHOWN.items()},
        SHOWN,
    ]
    # In each table every shown namespace meets a reserved one at both ends of its key
    # range. The granule at each edge can hold reserved rows, and under FINAL ClickHouse
    # also reads the granule past it, for the versions of the keys at the edge.
    edges = 2 * len(SHOWN)
    # The roll-up reads its table and both event streams, the scan both streams, the turn
    # ledger its table under FINAL.
    for read, tables in zip(ch.read, (3, 2, 1), strict=True):
        assert read <= 2 * edges * GRANULE * tables, ch.read
    # The turn ledger's is the one `FINAL` read, and it sends the setting.
    assert ch.unskipped[:2] == [None, None]
    assert ch.unskipped[2] is not None and ch.read[2] < ch.unskipped[2], ch.unskipped


# The reserved namespaces each table an org-wide read reads below holds: `RESERVED`, and a
# shadow and a second code store between the shown namespaces, so a read by key, which reads
# about a granule of each, reads more of them than of the shown ones.
ORG_READ_RESERVED = (*RESERVED, "acl-team~derived", "crs-fedcba9876543210fedcba98")
# The granules of each of those in each table.
ORG_READ_GRANULES = 4
# A row each of a shown namespace, the derived shadow after it and the next shown
# namespace, written after the merge as one small part, as a partition that takes writes
# holds: its one granule spans every reserved namespace between the two shown ones.
FRESH = ("acl-team", "acl-team~derived", "team-a")
# The statements that read in exact mode with every index: the org-wide owners' count,
# which only the gauge's pass runs. With the small part it reads every reserved granule
# between the shown namespaces, past the edge bound.
EXACT_READS = frozenset({"decision owners' counts, statement 1"})
# The statements whose `FINAL` read the sort key bounds to the names an earlier read of the
# statement found, leaving the skip no granule to skip: the owner report's reads, which read
# every row of the owner's keys under their target's name and its shadow's.
KEYED_FINAL_READS = frozenset({"owner report, statement 2"})
# The user whose rows the reads look for, the writer the erasure's count names, and the
# owner tag the decision count reads: every row below is theirs.
USER, WRITER, OWNER_TAG = "u1", "alice", "decision:owner:p1"
# A day before the vector index's cutoff and the conversation export's `as_of`: the rows'
# times are fixed, but the audit log's and the exposures', which their reads bound by the
# clock.
ROW_TIME, AS_OF = datetime(2026, 6, 10, 12), datetime(2026, 6, 11, tzinfo=UTC)


def _granule(table: str) -> int:
    """The rows of a granule, as `table` declares it."""
    return int(re.findall(r"index_granularity = (\d+)", ddl(table))[0])


def _held(table: str) -> int:
    """The rows `OrgReadsCH` holds in `table`'s merged part: the exposures and the service
    accounts hold no reserved namespace's."""
    reserved = len(ORG_READ_RESERVED) * ORG_READ_GRANULES * _granule(table)
    return sum(SHOWN.values()) + (reserved if table in ORG_READ_TABLES else 0)


def _org_rows(table: str, namespace: str, n: int) -> str:
    """`n` rows of `namespace` in `table`, each its own key, that each org-wide read below
    keeps but for its reserved-name term: `USER`'s, written by `WRITER`, open decisions
    of `OWNER_TAG`'s owner."""
    ns, at = f"'{namespace}'", f"toDateTime64('{ROW_TIME}', 3)"
    rows = f"FROM numbers({n})"
    if table == "documents":
        return (
            "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, metadata,"
            f" version) SELECT '{ORG}', {ns}, toString(number), '', [],"
            f" '{json.dumps({'source_kind': 'slack'})}', 1 {rows}"
        )
    if table == "discussion_turns":
        return (
            "INSERT INTO loom.discussion_turns (org, namespace, source_uri, revision, doc_id,"
            " kind, item_type, time_precision, turn_speaker, turn_speaker_ref, turn_start_ms,"
            " turn_end_ms, turn_file, turn_said_at, turn_char_start, turn_char_end,"
            f" turn_permalink, turn_confidence, version) SELECT '{ORG}', {ns},"
            " toString(number), 1, generateUUIDv4(), 'chat', 'thread', 'ms', [], [], [], [],"
            f" [], [], [], [], [], [], 1 {rows}"
        )
    if table == "chunks":
        return (
            "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags,"
            f" embedding_model, embedding, created_at, user_id) SELECT '{ORG}', {ns},"
            f" toString(number), 0, '', [], 'm', [], {at}, '{USER}' {rows}"
        )
    if table == "conversations":
        return (
            "INSERT INTO loom.conversations (org, namespace, agent, user_id, thread_id, msg_id,"
            f" role, content, ts) SELECT '{ORG}', {ns}, 'a', '{USER}', toString(number), '1',"
            f" 'user', '', {at} {rows}"
        )
    if table == "memory":
        return (
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            " memory_id, memory_type, value, version, status, tags, actor)"
            f" SELECT '{ORG}', {ns}, 'a', '{USER}', '-', toString(number), generateUUIDv4(),"
            f" 'decision', '', 1, 'active', ['{OWNER_TAG}'], 'human:{WRITER}' {rows}"
        )
    if table == "memory_usage_totals":
        # A shown namespace's rows count the use of `n` of its memory rows; a reserved
        # one's many rows are read whether or not they match one.
        ids = "generateUUIDv4()" if naming.is_reserved_name(namespace) else "memory_id"
        source = (
            rows
            if naming.is_reserved_name(namespace)
            else f"FROM loom.memory WHERE org = '{ORG}' AND namespace = {ns} LIMIT {n}"
        )
        return (
            "INSERT INTO loom.memory_usage_totals (memory_id, org, namespace, evidence_count,"
            f" recall_count, used_count, harm_count) SELECT {ids}, '{ORG}', {ns}, 0, 1, 1, 0"
            f" {source}"
        )
    if table == "memory_records":
        return (
            "INSERT INTO loom.memory_records (record_id, org, namespace, schema_id, schema_name,"
            f" memory_key, status, version) SELECT generateUUIDv4(), '{ORG}', {ns},"
            f" generateUUIDv4(), 'decision', toString(number % 1000), 'active', 1 {rows}"
        )
    if table == "audit_log":
        return (
            "INSERT INTO loom.audit_log (event_type, org, namespace, actor, subject, request_id)"
            f" SELECT 'memory.revision', '{ORG}', {ns}, 'human:{WRITER}',"
            f" '{json.dumps({'user_id': USER})}', toString(number) {rows}"
        )
    # memory_exposures: a read of a shown namespace's memory rows, each by its key.
    return (
        "INSERT INTO loom.memory_exposures (org, namespace, actor, agent, operation,"
        f" returned_keys) SELECT '{ORG}', {ns}, 'human:bob', 'a', 'memory.search',"
        f" [toString(number)] {rows}"
    )


def _fresh_part(table: str) -> str:
    """One INSERT, so one part, of a row of each of `FRESH` in `table`."""
    head, _ = _org_rows(table, FRESH[0], 1).split(" SELECT ", 1)
    selects = [_org_rows(table, ns, 1).split(" SELECT ", 1)[1] for ns in FRESH]
    return f"{head} SELECT * FROM ({' UNION ALL '.join(f'(SELECT {s})' for s in selects)})"


class OrgReadsCH(KeptCH):
    """`ORG_READ_TABLES`, each holding `SHOWN` and `ORG_READ_GRANULES` granules of each of
    `ORG_READ_RESERVED` merged into one part, and the small part of `FRESH`, with the
    exposures of the shown memory rows and no service account: a KeptCH that keeps the
    rows ClickHouse read for each statement under `PROFILE` and the settings the statement
    sends, and for a `FINAL` statement also the rows it reads with
    `use_skip_indexes_if_final` off whatever it sends, and its answers both ways."""

    PROFILE: ClassVar[dict[str, int]] = {
        # A `FINAL` read skips a granule by an index only when it sends the setting, and
        # reads in exact mode unless it sends that off.
        "use_skip_indexes_if_final": 0,
        "use_skip_indexes_if_final_exact_mode": 1,
        # No join's read narrows by the keys of its other side, as past
        # `join_runtime_filter_exact_values_limit` keys none does.
        "enable_join_runtime_filters_index_analysis": 0,
        # A `FINAL` read in sort-key order on several threads reads the granules at the edge
        # of each layer it splits its ranges into once per layer, as many as the cores.
        "max_threads": 1,
    }

    def __init__(self, path: Path) -> None:
        setup = [ddl(t) for t in (*ORG_READ_TABLES, "memory_exposures", "service_accounts")]
        for table in ORG_READ_TABLES:
            setup += [_org_rows(table, ns, n) for ns, n in SHOWN.items()]
            setup += [
                _org_rows(table, ns, ORG_READ_GRANULES * _granule(table))
                for ns in ORG_READ_RESERVED
            ]
            setup.append(f"OPTIMIZE TABLE loom.{table} FINAL")
            setup.append(_fresh_part(table))
        setup += [_org_rows("memory_exposures", ns, n) for ns, n in SHOWN.items()]
        super().__init__(path, *setup)
        self.read: list[int] = []
        # What each `FINAL` statement reads with the skip off; None for any other statement.
        self.unskipped: list[int | None] = []
        # Each `FINAL` statement's answer as sent and with the skip off, each row as sorted
        # JSON in sorted order; None for any other statement.
        self.answers: list[tuple[list[str], list[str]] | None] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        kw["settings"] = {**self.PROFILE, **(kw.get("settings") or {})}
        tables = external_tables(kw.get("external_data"), self.path)
        answer, read = rows_read(sql, params, path=self.path, settings=kw["settings"], setup=tables)
        self.read.append(read)
        if re.search(r"\bFINAL\b", sql) is None:
            self.unskipped.append(None)
            self.answers.append(None)
        else:
            off = {**kw["settings"], "use_skip_indexes_if_final": 0}
            unskipped, read_off = rows_read(sql, params, path=self.path, settings=off)
            self.unskipped.append(read_off)
            self.answers.append((_unordered(answer), _unordered(unskipped)))
        return await super().query_all(sql, params, **kw)


def _unordered(rows: list[dict[str, Any]]) -> list[str]:
    """`rows` as sorted JSON each, in sorted order: an answer whatever its row order."""
    return sorted(json.dumps(row, sort_keys=True) for row in rows)


async def _org_reads(ch: OrgReadsCH) -> list[tuple[str, set[str], tuple[tuple[str, ...], ...]]]:
    """Each org-wide read, run in order: its name, the namespaces it answers, and the
    tables each of its statements reads, in the order it sends them."""
    scope = await auth_context.every_namespace_scope(ORG, labelled=True)
    assert scope.label is not None and scope.label.targets is None
    reads: list[tuple[str, set[str], tuple[tuple[str, ...], ...]]] = []
    owners = await owner_report.owner_report(org=ORG, user_id=USER, scope=scope, ch=ch)
    # The reads read the owner's keys, then every row of those keys under `FINAL`.
    reads.append(
        (
            "owner report",
            {r["namespace"] for part in owners.values() for r in part},
            (
                ("memory",),
                ("memory_exposures", "memory", "memory"),
                ("memory_usage_totals", "memory"),
            ),
        )
    )
    found = await speaker_matches.discussion_namespaces(ORG, limit=100, ch=ch)
    reads.append(("speaker preview's namespaces", set(found), (("discussion_turns", "documents"),)))
    found = await vector_index.namespace_sizes(ORG, model="m", rows=1, ch=ch)
    reads.append(("vector index's namespace sizes", set(found), (("chunks",),)))
    found = await vector_index.namespaces_before(ORG, int(AS_OF.timestamp()), ch=ch)
    reads.append(("vector index's namespaces before", set(found), (("chunks",),)))
    chunks = await exports.export_knowledge(ORG, "user_id", USER, limit=1000, ch=ch)
    reads.append(("erasure export's chunks", {r["namespace"] for r in chunks}, (("chunks",),)))
    memory = await exports.export_memory(
        ORG, "user_id", USER, include_tombstoned=False, limit=1000, ch=ch
    )
    reads.append(("erasure export's memory", {r["namespace"] for r in memory}, (("memory",),)))
    turns, _ = await exports.export_conversations(
        ORG,
        "user_id",
        USER,
        include_tombstoned=False,
        limit=1000,
        max_bytes=1 << 20,
        as_of=AS_OF,
        ch=ch,
    )
    reads.append(
        (
            "erasure export's conversations",
            {r["namespace"] for r in turns},
            (("conversations",), ("conversations",)),
        )
    )
    audit = await exports.export_audit_by_subject_substring(ORG, USER, limit=1000, ch=ch)
    reads.append(
        ("erasure export's audit rows", {r["namespace"] for r in audit}, (("audit_log",),))
    )
    written, _ = await writes_left.memories_written_left(
        ORG, "nobody", [WRITER], shown=exports.Shown(), ch=ch
    )
    reads.append(("erasure's writes left", {ns for ns, _ in written}, (("memory",),)))
    owned = await decision_owners.count_by_owner(ORG, None, {OWNER_TAG: 1}, with_high=True, ch=ch)
    reads.append(("decision owners' counts", {c.namespace for c in owned}, (("memory",),)))
    found = await records.decision_namespaces(ORG, ch=ch)
    reads.append(("decision namespaces", set(found), (("memory_records",),)))
    found = await records.namespaces_holding(ORG, "5", limit=100, ch=ch)
    reads.append(("namespaces holding a decision", set(found), (("memory_records",),)))
    audit_scope = await audit_app.org_wide_scope(ORG)
    assert audit_scope is not None
    where, params = audit_scope
    listed = await audit_store.list_page(
        ORG, scope_where=where, scope_params=params, limit=1000, ch=ch
    )
    reads.append(("audit list", {r.namespace for r in listed}, (("audit_log",),)))
    # The operator's summary reads every org: the label lists of its rows, then one row
    # for the org's one event type over the rows of those lists.
    lists = await admin_store.audit_label_lists(3600, ch=ch)
    served = [(str(r["org"]), str(r["labels"])) for r in lists]
    summary = await admin_store.audit_summary(3600, served, ch=ch)
    tables = (("audit_log",), ("audit_log",))
    reads.append(("audit summary", {str(int(r["cnt"])) for r in summary}, tables))
    return reads


@sql_test
def test_org_wide_reads_read_only_the_reserved_rows_at_a_shown_namespaces_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an org-wide read of a table whose reserved namespaces hold rows reads more
    rows than the granules at the edges of a shown namespace's key range hold, summed over
    the tables a statement reads, when a `FINAL` statement reads no fewer rows than it does
    with `use_skip_indexes_if_final` off (it does not send the setting) or answers
    otherwise, or when the read drops a shown namespace, one whose name only starts as a
    reserved one does included. The org-wide owners' count, a worker read with no caller,
    reads in exact mode and is not held to the edge bound."""

    async def nothing(org: str) -> list[str]:
        return []

    monkeypatch.setattr(auth_context, "current_auth", lambda: ADMIN)
    monkeypatch.setattr(auth_context, "org_wide_read_hidden", nothing)
    monkeypatch.setattr(auth_context, "readable_collections", nothing)
    ch = OrgReadsCH(tmp_path)
    parts = asyncio.run(
        KeptCH.query_all(
            ch,
            "SELECT table, count() AS n FROM system.parts WHERE database = 'loom' AND active"
            " GROUP BY table",
        )
    )
    assert {p["table"]: p["n"] for p in parts if p["table"] in ORG_READ_TABLES} == dict.fromkeys(
        ORG_READ_TABLES, 2
    )
    reads = asyncio.run(_org_reads(ch))
    shown = {name: set(SHOWN) for name, _, _ in reads}
    fresh_shown = sum(not naming.is_reserved_name(ns) for ns in FRESH)
    shown["audit summary"] = {str(sum(SHOWN.values()) + fresh_shown)}
    assert {name: answer for name, answer, _ in reads} == shown
    # Every shown namespace meets a reserved one at both ends of its key range in the
    # merged part: the granule at each edge can hold reserved rows, and the granule past
    # it is allowed for too. The small part's one granule is read whole: a read that took
    # in the merged part's granules whose key range meets it, as exact mode does, would read
    # every reserved granule between the shown namespaces.
    edges = 2 * len(SHOWN)

    def bound(table: str) -> int:
        fresh = len(FRESH) if table in ORG_READ_TABLES else 0
        return min(2 * edges * _granule(table), _held(table)) + fresh

    bounds = [
        (f"{name}, statement {i}", sum(bound(t) for t in tables))
        for name, _, statements in reads
        for i, tables in enumerate(statements, 1)
    ]
    assert len(bounds) == len(ch.read)
    over = {
        statement: (read, bound)
        for (statement, bound), read in zip(bounds, ch.read, strict=True)
        if read > bound and statement not in EXACT_READS
    }
    assert over == {}
    # A bound summed over a statement's tables can hold one table's full read inside
    # another's larger granules, and a read by key reads about a granule of each
    # namespace: each `FINAL` statement must read fewer rows as sent than with the skip off,
    # and one the sort key bounds no more.
    unskipped = {
        statement: (read, off)
        for (statement, _), read, off in zip(bounds, ch.read, ch.unskipped, strict=True)
        if off is not None
    }
    assert set(unskipped) == {
        "owner report, statement 1",
        "owner report, statement 2",
        "owner report, statement 3",
        "erasure export's memory, statement 1",
        "erasure's writes left, statement 1",
        "decision owners' counts, statement 1",
        "namespaces holding a decision, statement 1",
    }
    assert {
        statement: rows
        for statement, rows in unskipped.items()
        if (rows[0] > rows[1] if statement in KEYED_FINAL_READS else rows[0] >= rows[1])
    } == {}
    # Each `FINAL` statement answers the same rows with the skip on and off.
    changed = {
        statement: answers
        for (statement, _), answers in zip(bounds, ch.answers, strict=True)
        if answers is not None and answers[0] != answers[1]
    }
    assert changed == {}


class VersionsCH(KeptCH):
    """`loom.memory` holding one key of `SHOWN`'s first namespace in two parts: an active
    version of `OWNER_TAG`'s decision, then a superseded version without the tag; a read
    of the key and its usage totals. Read under a profile that turns
    `use_skip_indexes_if_final_exact_mode` off below the settings a statement sends."""

    def __init__(self, path: Path) -> None:
        ns, memory_id = next(iter(SHOWN)), "toUUID('00000000-0000-0000-0000-000000000001')"
        versions = [(1, "active", OWNER_TAG), (2, "superseded", "")]
        rows = [
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            " memory_id, memory_type, value, version, status, tags, actor) SELECT"
            f" '{ORG}', '{ns}', 'a', '{USER}', '-', 'k', {memory_id}, 'decision', '',"
            f" {version}, '{status}', arrayFilter(t -> t != '', ['{tag}']), 'human:{WRITER}'"
            for version, status, tag in versions
        ]
        rows += [
            "INSERT INTO loom.memory_exposures (org, namespace, actor, agent, operation,"
            f" returned_keys) VALUES ('{ORG}', '{ns}', 'human:bob', 'a', 'memory.search', ['k'])",
            "INSERT INTO loom.memory_usage_totals (memory_id, org, namespace, evidence_count,"
            f" recall_count, used_count, harm_count) SELECT {memory_id}, '{ORG}', '{ns}', 0, 1,"
            " 1, 0",
        ]
        tables = ("memory", "memory_exposures", "memory_usage_totals")
        super().__init__(path, *(ddl(t) for t in tables), *rows)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        settings = {"use_skip_indexes_if_final_exact_mode": 0, **(kw.get("settings") or {})}
        if "ignore_data_skipping_indices" in settings:
            # A name the table lacks, as the list holds one a release before its migration:
            # ClickHouse ignores it.
            ignored = settings["ignore_data_skipping_indices"]
            settings["ignore_data_skipping_indices"] = f"{ignored},index_of_a_later_migration"
        return await super().query_all(sql, params, settings=settings)


@sql_test
def test_a_memory_read_that_skips_reserved_names_under_final_reads_each_keys_newest_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a `FINAL` read of `loom.memory` that sends `use_skip_indexes_if_final`
    without exact mode reads by a skip index on a column outside the sort key: the
    table's indexes on `status` and `tags` skip the part of a key's newest version, which
    is no longer active and no longer holds the owner's tag, and the read counts the older
    one, its reads and its usage. `naming.MEMORY_FINAL_SKIPS_RESERVED` leaves them out,
    and the owners' count, which keeps them, reads in exact mode. Fails too when ClickHouse
    refuses an ignored index name the table lacks, which the list holds a release early."""

    async def nothing_hidden(org: str) -> list[str]:
        return []

    monkeypatch.setattr(auth_context, "org_wide_read_hidden", nothing_hidden)
    ch = VersionsCH(tmp_path)

    async def reads() -> dict[str, list[Any]]:
        scope = await auth_context.every_namespace_scope(ORG, labelled=True)
        owners = await owner_report.owner_report(org=ORG, user_id=USER, scope=scope, ch=ch)
        owned = await decision_owners.count_by_owner(
            ORG, None, {OWNER_TAG: 1}, with_high=True, ch=ch
        )
        return {**owners, "decision owners": owned}

    assert asyncio.run(reads()) == {"rows": [], "reads": [], "usage": [], "decision owners": []}
