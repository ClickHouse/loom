"""ops.* handlers: the operator health checks, the projection-failure queue
and the deployment catalogue (server/insights/api/models_ops.py has the wire models)."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from server.core import capacity_class, label_scope, request_work
from server.core.errors import caller_text
from server.core.paths import SCHEMA_SQL
from server.core.read_envelope import NextCall
from server.core.vectors.index import budget as part_limits
from server.insights.api.models_ops import (
    ExtractorRoute,
    OpCapability,
    OpsCapabilitiesInput,
    OpsCapabilitiesOutput,
    OpsHealthCheck,
    OpsHealthInput,
    OpsHealthOutput,
    OrgRead,
    ProjectionFailureListInput,
    ProjectionFailureListOutput,
    ProjectionFailureResolveInput,
    ProjectionFailureResolveOutput,
    ProjectionFailureRetryInput,
    ProjectionFailureRetryOutput,
    ProjectionFailureRetryRow,
    ProjectionFailureRow,
)
from server.insights.app import capacity_class as capacity_class_app
from server.insights.app.incidents import org_whole_read
from server.insights.store import ops as ops_store
from server.knowledge.app import mirror_readiness
from server.knowledge.domain.session_refs import GAP_EXTRACTION_OFF
from server.memory.app.projection_failures import ABANDONED_SEP, TEXT_REASON

if TYPE_CHECKING:
    from server.embedding.embedder import SavedEmbedder

log = logging.getLogger(__name__)

# The parts check fails before inserts do. ClickHouse refuses an INSERT into a partition
# at parts_to_throw_insert active parts in it, and into a table at max_parts_in_total
# active parts in all its partitions: each the table's own, else the server's default,
# read from ClickHouse (`_insert_limits`). A partition or a table at 90 % of its limit is
# already in trouble, and half of it is `warn`.
PARTS_FAIL_SHARE = 0.9
PARTS_WARN_SHARE = 0.5
# The limits a table is judged by when ClickHouse's cannot be read: the engine's defaults.
PARTS_THROW_DEFAULT = 3000
PARTS_TOTAL_DEFAULT = 100_000
# How long a process keeps the limits it read: the server's configuration changes on a
# reload or a restart, and the check should not read system.tables on every call.
# not a setting: it decides how soon a changed limit is read again, not how a table is judged
LIMITS_SECONDS = 300.0
# The tables `clickhouse_parts` lists to a caller that reads the figures.
PARTS_TOP_TABLES = 20

# What a check whose figures count every org's rows says to a caller that does not read
# them (`_figures_shown`); its `data.figures` is `withheld`.
FIGURES_WITHHELD = "the figures that count every org's rows are withheld"

REQUIRED_SCHEMA_COLUMNS: dict[str, tuple[str, ...]] = {
    "memory_embeddings": (
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "memory_key",
        "memory_type",
        "scope",
        "content_excerpt",
        "embedding_model",
        "embedding_dim",
        "embedding",
        "memory_key_embedding",
        "memory_key_embedding_dim",
        "content_excerpt_lc",
        "content_excerpt_stem",
        "content_excerpt_lemma",
        "tags",
        "status",
        "confidence",
        "temporal_anchor",
        "valid_at",
        "reinforcement_count",
        "last_reinforced_at",
        "mentioned_at",
        "source_resource_id",
    ),
    "memory_chunks": (
        "org",
        "namespace",
        "agent",
        "session_id",
        "chunk_index",
        "content_sha256",
        "content",
        "embedding",
        "embedding_model",
        "embedding_dim",
        "parent_memory_key",
        "line_start",
        "line_end",
        "modality",
        "caption",
        "source_url",
        "source_local_path",
    ),
    "memory_chunk_sources": (
        "org",
        "namespace",
        "agent",
        "session_id",
        "chunk_index",
        "content_sha256",
        "memory_key",
        "evidence_id",
        "line_start",
        "line_end",
        "created_at",
        "tombstoned_at",
    ),
    "entity_edges": (
        "org",
        "namespace",
        "entity_a",
        "entity_b",
        "co_occur",
        "last_seen",
        "valid_from",
        "valid_to",
    ),
    "entity_canonical_map": (
        "org",
        "namespace",
        "mention_text",
        "canonical_text",
        "confidence",
        "strategy",
        "evidence_count",
        "created_at",
        "updated_at",
        "tombstoned_at",
        "version",
    ),
    "entity_triples": (
        "org",
        "namespace",
        "subject",
        "relation",
        "object",
        "co_occur",
        "last_seen",
        "confidence",
        "adapter_name",
        "valid_from",
        "valid_to",
    ),
    "derived_facts": (
        "org",
        "namespace",
        "agent",
        "user_id",
        "memory_key",
        "subject",
        "predicate",
        "object",
        "category",
        "numeric_value",
        "unit",
        "occurred_at",
        "session_id",
        "confidence",
        "created_at",
        "content_sha256",
    ),
    "categories": (
        "org",
        "namespace",
        "category_id",
        "name",
        "description",
        "summary",
        "embedding",
        "embedding_model",
        "embedding_dim",
        "version",
        "created_at",
        "tombstoned_at",
    ),
    "memory_categories": (
        "org",
        "namespace",
        "memory_key",
        "category_id",
        "created_at",
        "tombstoned_at",
    ),
    "memory_evidence": (
        "evidence_id",
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "run_id",
        "source_type",
        "role",
        "actor",
        "content",
        "content_sha256",
        "source_resource_id",
        "observed_at",
        "created_at",
        "metadata",
        "tombstoned_at",
    ),
    "memory_belief_sources": (
        "org",
        "namespace",
        "memory_key",
        "memory_id",
        "evidence_id",
        "support_type",
        "char_start",
        "char_end",
        "created_at",
        "tombstoned_at",
    ),
    "working_memory": (
        "org",
        "namespace",
        "agent",
        "user_id",
        "session_id",
        "run_id",
        "block_key",
        "content",
        "char_limit",
        "created_at",
        "updated_at",
        "tombstoned_at",
        "version",
    ),
    "memory_schemas": (
        "schema_id",
        "org",
        "namespace",
        "name",
        "description",
        "status",
        "version",
        "created_at",
        "created_by",
        "tombstoned_at",
    ),
    "memory_schema_fields": (
        "org",
        "namespace",
        "schema_id",
        "field_name",
        "field_type",
        "required",
        "enum_values",
        "description",
        "version",
        "created_at",
        "tombstoned_at",
    ),
    "memory_records": (
        "record_id",
        "org",
        "namespace",
        "schema_id",
        "schema_name",
        "memory_key",
        "memory_id",
        "identity_agent",
        "user_id",
        "session_id",
        "record_json",
        "status",
        "valid_at",
        "valid_to",
        "version",
        "created_at",
        "updated_at",
        "tombstoned_at",
    ),
    "memory_record_conflicts": (
        "org",
        "namespace",
        "schema_name",
        "memory_key",
        "field_name",
        "prior_value",
        "incoming_value",
        "prior_record_id",
        "incoming_record_id",
        "prior_memory_id",
        "incoming_memory_id",
        "detected_at",
        "resolved_at",
        "version",
        "tombstoned_at",
    ),
    "memory_record_fields": (
        "org",
        "namespace",
        "schema_name",
        "record_id",
        "field_name",
        "field_type",
        "value_string",
        "value_number",
        "value_bool",
        "value_state",
        "evidence_id",
        "version",
        "created_at",
        "tombstoned_at",
    ),
    "memory_projection_failures": (
        "failure_id",
        "org",
        "namespace",
        "agent",
        "projection",
        "source_operation",
        "source_resource_id",
        "memory_keys",
        "error_type",
        "error_message",
        "payload",
        "status",
        "created_at",
        "resolved_at",
    ),
}


def _schema_columns(schema: str, table: str) -> set[str]:
    """Extract column names for one `loom.<table>` block in schema.sql."""

    marker = f"-- loom.{table}\n"
    start = schema.find(marker)
    if start < 0:
        return set()
    engine = schema.find("\nENGINE =", start)
    if engine < 0:
        return set()
    block = schema[start:engine]
    columns: set[str] = set()
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("`"):
            columns.add(stripped.split("`", 2)[1])
    return columns


def _read_schema_sql() -> str:
    """Read the canonical schema dump. Sync; callers wrap in asyncio.to_thread."""

    return SCHEMA_SQL.read_text()


_MERGE_REPAIR = (
    "merges are failing: read system.part_log for the exception; a skip index the "
    "server cannot build is excluded with ALTER TABLE … MODIFY SETTING "
    "exclude_materialize_skip_indexes_on_merge (for loom.chunks' content_text or "
    "context_text, set LOOM_KNOWLEDGE_TEXT_INDEX_MERGES=false and run loom "
    "migrate); parts near the insert limit refuse writes with TOO_MANY_PARTS"
)


def _at(entry: tuple[str, int, int], share: float) -> bool:
    """Whether `entry` (a table, its active parts in its fullest partition or in all, and
    the limit ClickHouse refuses an insert at, 0 for none) holds `share` of its limit."""
    _, parts, limit = entry
    return bool(limit) and parts >= int(limit * share)


def _parts_failure(
    worst: dict[str, Any] | None,
    fullest: tuple[str, int, int],
    largest: tuple[str, int, int],
    *,
    shown: bool,
) -> str:
    """The `fail` detail: the failed merge first, then the partition, then the table at its
    limit. A caller not `shown` the figures reads the table and the limit, no count."""
    (hot, max_parts, throw), (big, max_total, limit) = fullest, largest
    if worst:
        code = int(worst["error_code"])
        if shown:
            return (
                f"{int(worst['failures'])} failed merges on loom.{worst['table']} in 15 min "
                f"(error code {code})"
            )
        return f"merges on loom.{worst['table']} are failing (error code {code})"
    if _at(fullest, PARTS_FAIL_SHARE):
        if shown:
            return (
                f"{hot} has {max_parts} active parts in one partition (inserts refused at {throw})"
            )
        return (
            f"a partition of {hot} has reached 90% of the {throw} active parts at which "
            "inserts are refused"
        )
    if shown:
        return f"{big} has {max_total} active parts in all (inserts refused at {limit})"
    return (
        f"{big} has reached 90% of the {limit} active parts in one table at which "
        "inserts are refused"
    )


def _parts_within(
    fullest: tuple[str, int, int], largest: tuple[str, int, int], *, shown: bool
) -> tuple[Literal["ok", "warn"], str, str]:
    """Status, detail and repair below both limits' 90 %: half of either limit is `warn`.
    A caller not `shown` the figures reads the table and the limit, no count."""
    (hot, max_parts, throw), (big, max_total, limit) = fullest, largest
    in_partition = _at(fullest, PARTS_WARN_SHARE)
    in_table = _at(largest, PARTS_WARN_SHARE)

    def refused(at: int, setting: str) -> str:
        return f"inserts refused at {at}" if at else f"no {setting}"

    if shown:
        detail = (
            f"max active parts in one partition of a loom table = {max_parts} ({hot}, "
            f"{refused(throw, 'parts_to_throw_insert')}), in one table = {max_total} "
            f"({big}, {refused(limit, 'max_parts_in_total')})"
        )
    elif in_partition:
        detail = (
            f"a partition of {hot} holds more than half of the {throw} "
            "active parts at which inserts are refused"
        )
    elif in_table:
        detail = (
            f"{big} holds more than half of the {limit} active parts "
            "in one table at which inserts are refused"
        )
    else:
        detail = (
            "every partition holds fewer than half of its parts_to_throw_insert, and every "
            "table fewer than half of its max_parts_in_total, the active parts at which "
            "inserts are refused"
        )
    if not (in_partition or in_table):
        return "ok", detail, ""
    what = f"parts_to_throw_insert ({throw})" if in_partition else f"max_parts_in_total ({limit})"
    repair = (
        f"half-way to {what}: review insert batching / async inserts for "
        "high-part tables, and check system.part_log for merges that fail"
    )
    return "warn", detail, repair


# Each table's (parts_to_throw_insert, max_parts_in_total) as this process last read them,
# and when (monotonic).
_LIMITS: dict[str, tuple[float, tuple[int, int]]] = {}


def _limits_of(row: dict[str, Any]) -> tuple[int, int]:
    """(parts_to_throw_insert, max_parts_in_total) of an `insert_limits` row: each the
    table's own, else the server's default for its engine (`budget.limit_of`)."""
    engine = str(row.get("engine") or "")

    def limit(kind: str) -> int:
        own, plain = str(row.get(f"own_{kind}") or ""), int(row.get(f"plain_{kind}") or 0)
        return part_limits.limit_of(engine, own, plain, int(row.get(f"replicated_{kind}") or 0))

    return limit("throw"), limit("total")


async def _insert_limits(tables: set[str], ch: Any) -> tuple[dict[str, tuple[int, int]], list[str]]:
    """The (parts_to_throw_insert, max_parts_in_total) ClickHouse applies to each of
    `tables`, 0 for none, kept for `LIMITS_SECONDS`, read in one statement for the tables
    not kept; and the tables whose limits were not read, which are judged at the engine's
    defaults so the check still judges them."""
    now = time.monotonic()
    out = {
        t: kept[1] for t in tables if (kept := _LIMITS.get(t)) and now - kept[0] < LIMITS_SECONDS
    }
    if unread := sorted(tables - out.keys()):
        try:
            rows = await ops_store.insert_limits(unread, ch=ch)
        except Exception as e:  # noqa: BLE001 — an unread limit is judged at the default, never fails the check
            log.info("ops.health: insert limits of %s not read: %s", unread, type(e).__name__)
            rows = []
        for row in rows:
            table = str(row["table"])
            out[table] = _limits_of(row)
            _LIMITS[table] = (now, out[table])
    defaults = (PARTS_THROW_DEFAULT, PARTS_TOTAL_DEFAULT)
    return {t: out.get(t, defaults) for t in tables}, sorted(tables - out.keys())


async def _clickhouse_parts_check(ch: Any, *, shown: bool) -> OpsHealthCheck:
    """Parts and the merges that should be shrinking them.
    A merge that failed in the last quarter hour, a partition within 10 % of
    parts_to_throw_insert, which ClickHouse applies to each partition, or a table within
    10 % of max_parts_in_total, which it applies to all of a table's partitions, is `fail`
    with the error code and the repair; half of either limit is `warn`; a quiet store is
    `ok`. The partition judged is the fullest and the table the one with the most active
    parts, each against the limit ClickHouse applies to its table (`_insert_limits`): no
    Loom table sets its own. A limit that cannot be read is judged at the engine's
    default, and the detail, naming its table, and `data.limits_read` say so. `top_tables`
    holds the fullest partitions' tables and the table with the most active parts. A read
    failure of system.parts
    is `fail` too — the check that cannot run is not a
    check. system.part_log is replica-local and does not exist on a fresh server
    until its first flush, so its read is guarded on its own: absent means
    "no failures seen", said in `data["part_log"]`, never a failure. A table partitioned
    by org or namespace holds a part per partition, so its parts count them, its rows
    count every org's, and so do its failed merges, which run per partition: a caller
    that does not read those figures (`shown` false) gets the status, the failed merges
    without their count and the repair, with no table's parts or rows."""

    try:
        parts = await ops_store.active_parts_by_table(ch=ch)
        # Most parts in one partition first; most parts in one table, over every table.
        top = parts[0] if parts else None
        most = max(parts, key=lambda r: int(r["parts"])) if parts else None
        tables = {str(r["table"]) for r in (top, most) if r is not None}
        limits, unread = await _insert_limits(tables, ch)
        fullest = (
            (f"loom.{top['table']}", int(top["partition_parts"]), limits[top["table"]][0])
            if top
            else ("", 0, 0)
        )
        largest = (
            (f"loom.{most['table']}", int(most["parts"]), limits[most["table"]][1])
            if most
            else ("", 0, 0)
        )
        # A merge that keeps failing is the failure, the part count is its
        # symptom: merges dying on a skip index the server cannot build only
        # show up as a part-count "warn" until every INSERT is refused. Failed merges in
        # the last quarter hour, or a partition or a table within reach of its insert
        # limit, fail here.
        part_log = "read"
        try:
            failed = await ops_store.failed_merges_15m(ch=ch)
        except Exception as e:  # noqa: BLE001 — a fresh server has no part_log yet (UNKNOWN_TABLE 60)
            failed = []
            log.info("ops.health: system.part_log not read: %s: %s", type(e).__name__, e)
            part_log = f"absent: {caller_text(e)}"
        status: Literal["ok", "warn", "fail"]
        if failed or _at(fullest, PARTS_FAIL_SHARE) or _at(largest, PARTS_FAIL_SHARE):
            worst = failed[0] if failed else None
            status = "fail"
            repair = _MERGE_REPAIR
            detail = _parts_failure(worst, fullest, largest, shown=shown)
        else:
            status, detail, repair = _parts_within(fullest, largest, shown=shown)
        data: dict[str, Any] = {
            "failed_merges": failed,
            "part_log": part_log,
            "limits_read": not unread,
        }
        if unread:
            # Only these tables: the other's limits, kept or read, are the detail's.
            named = " and ".join(f"loom.{t}" for t in unread)
            detail = (
                f"{detail}; insert limits of {named} not read, judged at "
                f"{PARTS_THROW_DEFAULT} in a partition and {PARTS_TOTAL_DEFAULT} in a table"
            )
        if shown:
            # The fullest partitions first, and the table nearest max_parts_in_total, which
            # a table of many small partitions can leave out of them.
            listed = parts[:PARTS_TOP_TABLES]
            data["top_tables"] = listed if most is None or most in listed else [*listed, most]
        else:
            data["failed_merges"] = [
                {k: v for k, v in row.items() if k != "failures"} for row in failed
            ]
            data["figures"] = "withheld"
            detail = f"{detail}; {FIGURES_WITHHELD}"
        return OpsHealthCheck(
            name="clickhouse_parts", status=status, detail=detail, data=data, repair=repair
        )
    except Exception as e:  # noqa: BLE001 — an unreadable system.parts is a fail check, never raised
        return OpsHealthCheck(
            name="clickhouse_parts",
            status="fail",
            detail=_probe_error("clickhouse_parts", e),
            repair="check system.parts permissions",
        )


async def _backups_check(ch: Any) -> OpsHealthCheck:
    """Whether every table group has a native backup `loom backup restore` can take within
    its recovery point (`backup_groups.backups_check`). Deployment-wide, with no tenant
    data. A failed read of loom.backup_points is `fail`. Loom Lite takes no native backup:
    its data directory is its backup."""
    from server.core import backup_groups, backup_points
    from server.core.datetimes import naive_utc_now
    from server.settings import settings

    if settings.storage == "chdb":
        return OpsHealthCheck(name="backups", status="ok", detail=backup_groups.LITE)
    try:
        reading = await backup_points.restorable(ch)
    except Exception as e:  # noqa: BLE001 — an unread backup record is a fail check, never raised
        return OpsHealthCheck(
            name="backups",
            status="fail",
            detail=_probe_error("backups", e),
            repair="check that loom migrate created loom.backup_points",
        )
    status, detail, repair = backup_groups.backups_check(reading, naive_utc_now())
    data = {
        "head": reading.head,
        "newest_head": reading.newest_head,
        "points": {g: t.isoformat() for g, t in reading.points.items()},
        "behind": list(reading.behind),
    }
    return OpsHealthCheck(name="backups", status=status, detail=detail, data=data, repair=repair)


async def _capacity_class_check(ch: Any, *, shown: bool) -> OpsHealthCheck:
    """The deployment's size against `capacity_class`: `warn` past 80% of the admitted
    class's bound, naming the run the next class needs; `ok` within it and with no class
    admitted. Every count in it is the deployment's, every org's rows, so a caller that
    does not read those figures (`shown` false) gets the status, the class, the state and
    the SLO marks, and the bound used and the next class only where the readiness reason
    names them to any caller (`capacity_class.uncounted_summary`)."""
    try:
        j = await capacity_class_app.judge_now(ch)
    except Exception as e:  # noqa: BLE001 — a failing probe is a fail check; the others still run
        return OpsHealthCheck(
            name="capacity_class",
            status="fail",
            detail=_probe_error("capacity class", e),
            repair=(
                "check SELECT on system.parts and loom.namespaces, and under the Postgres "
                "authority that Postgres answers"
            ),
        )
    warn = capacity_class.warns(j)
    if shown:
        detail, data = capacity_class.detail(j), capacity_class.summary(j)
    else:
        detail = f"{capacity_class.uncounted_detail(j)}; {FIGURES_WITHHELD}"
        data = {**capacity_class.uncounted_summary(j), "figures": "withheld"}
    return OpsHealthCheck(
        name="capacity_class",
        status="warn" if warn else "ok",
        detail=detail,
        data=data,
        repair=capacity_class.next_run(j) if warn else "",
    )


# Memory search's text indexes (migration 275). Parts written before it lack them until
# scripts/ops/materialize_partitions.py builds them.
MEMORY_TEXT_INDEXES = {
    "content_excerpt_text": "content_excerpt_lc",
    "content_excerpt_stem_text": "content_excerpt_stem",
    "content_excerpt_lemma_text": "content_excerpt_lemma",
}
MEMORY_TEXT_BUILD_COMMAND = (
    "python -P -m scripts.ops.materialize_partitions --table memory_embeddings"
    " --index content_excerpt_text --index content_excerpt_stem_text"
    " --index content_excerpt_lemma_text --yes"
)


async def _text_index_check(
    ch: Any,
    name: str,
    table: str,
    indexes: dict[str, str],
    *,
    migration: int,
    impact: str,
    covered: str,
    build: str,
) -> OpsHealthCheck:
    """`warn` while an active part of loom.<table> lacks one of `indexes` (name -> the
    expression it indexes): the search that reads them reads such a part's indexed columns
    instead of the index. `impact` heads the warning, `covered` is the detail when every
    part carries them, `build` the command that builds them out of band."""
    try:
        lacking = await ops_store.parts_lacking(table, indexes, ch=ch)
    except Exception as e:  # noqa: BLE001 — a failing probe is a fail check; the others still run
        return OpsHealthCheck(
            name=name,
            status="fail",
            detail=_probe_error(name, e),
            repair=f"check SELECT on loom.{table} and migration {migration}",
        )
    gaps = {index: n for index, n in lacking.items() if n}
    return OpsHealthCheck(
        name=name,
        status="warn" if gaps else "ok",
        detail=(
            f"{impact} — old parts of loom.{table} lack "
            + ", ".join(f"{index} ({n})" for index, n in gaps.items())
            if gaps
            else covered
        ),
        data={"parts_lacking": lacking},
        repair=f"build them out of band: {build}" if gaps else "",
    )


async def _memory_text_index_check(ch: Any) -> OpsHealthCheck:
    """memory.search's lexical pool reads a part without its text indexes whole."""
    return await _text_index_check(
        ch,
        "memory_text_indexes",
        "memory_embeddings",
        MEMORY_TEXT_INDEXES,
        migration=275,
        impact="partial: memory word search",
        covered="every part of loom.memory_embeddings carries memory search's text indexes",
        build=MEMORY_TEXT_BUILD_COMMAND,
    )


# code.search's lexical leg answers its token lookups from this index (migration 413). Parts
# written before it lack it until scripts/ops/materialize_partitions.py builds it.
CODE_TEXT_INDEXES = {"idx_code_chunks_lexeme_tokens": "lexemes"}
CODE_TEXT_BUILD_COMMAND = (
    "python -P -m scripts.ops.materialize_partitions --table code_chunks"
    " --index idx_code_chunks_lexeme_tokens --yes"
)


async def _code_text_index_check(ch: Any) -> OpsHealthCheck:
    """code.search's lexical leg reads the lexemes of a part without its text index, several
    times slower."""
    return await _text_index_check(
        ch,
        "code_text_indexes",
        "code_chunks",
        CODE_TEXT_INDEXES,
        migration=413,
        impact="slow: code lexical search",
        covered="every part of loom.code_chunks carries code search's text index",
        build=CODE_TEXT_BUILD_COMMAND,
    )


# Session search's text indexes (migration 199), per table. Parts written before it lack
# them until scripts/ops/materialize_partitions.py builds them.
SESSION_TEXT_INDEXES = {
    "conversations": {"content_text": "lowerUTF8(content)"},
    "memory_evidence": {"content_lc_text": "content_lc"},
}
SESSION_BUILD_COMMANDS = (
    "python -P -m scripts.ops.materialize_partitions --table conversations"
    " --index content_text --yes",
    "python -P -m scripts.ops.materialize_partitions --table memory_evidence"
    " --index content_lc_text --yes",
)


def unopened_gap() -> tuple[str, str]:
    """Where the saved configuration serves and does not open: what the session line says,
    naming the roots tried (`secrets_at_rest.root_names`)."""
    from server.core.secrets_at_rest import root_names

    return (
        "not checked: session search by meaning — the configuration saved in Settings → "
        f"Models & keys serves, and it does not open with {root_names()}",
        "run loom doctor with the sealing root that configuration was sealed under, which a "
        "server needs to start too, or run `loom secrets reseal` on the release that saved it",
    )


# Where which configuration serves could not be read and the settings read here embed:
# the line's detail names what stopped the read.
UNREAD_REPAIR = "run loom doctor again once it can read the saved model configurations"


def sealed_hold_gap() -> tuple[str, str]:
    """Where a server holds model work while its committed configuration is sealed under a
    root it does not hold, the line gives the fix the `sealing_root` problem gives in the
    same state. While the sealing configuration is refused (`sealing.configuration_refusal`,
    such as a root equal to LOOM_JWT_SECRET), the line names that refusal and its fix, as
    `sealing_root` does; otherwise the key manager has not unwrapped the root, and the
    refresh loop applies that configuration once the root opens."""
    from server.auth import sealing
    from server.observability.problems import SEALING_REFUSAL_FIX, SEALING_ROOT_UNWRAP_FIX

    if refusal := sealing.configuration_refusal():
        return (
            "unavailable: session search by meaning — model work is held while the sealing "
            f"configuration is refused (sealing_root: {refusal}) and the configuration saved "
            "in Settings → Models & keys is sealed under a sealing root this process does "
            "not hold",
            SEALING_REFUSAL_FIX,
        )
    return (
        "unavailable: session search by meaning — model work is held until the key manager "
        "unwraps the sealing root the configuration saved in Settings → Models & keys is "
        "sealed under (sealing_root), and that configuration applies once it does",
        SEALING_ROOT_UNWRAP_FIX,
    )


def unopened_hold_gap() -> tuple[str, str]:
    """Where a server holds model work as the committed configuration it held sealed opens
    under none of its sealing roots now one answered
    (`provider_runtime.held_configuration_unopened`): the line names the roots tried. The
    fix restarts the replicas, as a reseal under the Postgres authority moves no cache
    generation a held server's refresh waits on. The doctor's line for an envelope it
    cannot open is `unopened_gap`."""
    from server.core.secrets_at_rest import root_names

    return (
        "unavailable: session search by meaning — model work is held, as the configuration "
        f"saved in Settings → Models & keys does not open with {root_names()}",
        "set LOOM_SEALING_SECRET_PREVIOUS to the root that configuration was sealed under, "
        "run `loom secrets reseal`, then restart the replicas",
    )


def _meaning_gap(
    models_served: bool | None,
    saved: SavedEmbedder | None,
    *,
    unread: str,
    refused: str,
    held_sealed: bool,
    held_unopened: bool,
) -> tuple[str, str] | None:
    """The `session_search` line's detail and repair for no search by meaning, graded on
    the embedder that serves, with the fix of the problem that names the cause; None when
    it embeds by meaning. A server's model work held, by the gateway check's refusal,
    while the committed configuration is sealed under a sealing root it does not hold
    (`held_sealed`), or once that configuration opens under no root (`held_unopened`), is
    the cause whatever the embedder. Unread (`models_served` None), the line is not
    checked whatever the settings read here embed, as a saved configuration may replace
    them."""
    from server.embedding.embedder import saved_embedder_gap
    from server.observability.problems import MODEL_CONFIGURATION_REFUSED_FIX

    if refused:
        return (
            "unavailable: session search by meaning — the configuration saved in Settings → "
            "Models & keys is not applied, and model work is held "
            "(model_configuration_refused)",
            MODEL_CONFIGURATION_REFUSED_FIX,
        )
    if held_sealed:
        return sealed_hold_gap()
    if held_unopened:
        return unopened_hold_gap()
    if saved is not None:
        if (gap := saved_embedder_gap(saved)) is None:
            return None
        _, cause, fix = gap
        return f"unavailable: session search by meaning — {cause}", fix
    if models_served is False:
        return unopened_gap()
    found = _no_meaning()
    if models_served is None:
        why = f": {unread}" if unread else ""
        return (
            "not checked: session search by meaning — which model configuration serves could "
            f"not be read{why}",
            f"see the problem:{found[0]} line" if found else UNREAD_REPAIR,
        )
    if found is None:
        return None
    _, cause, fix = found
    return f"unavailable: session search by meaning — {cause}", fix


def _no_meaning() -> tuple[str, str, str] | None:
    """Why the configured embedder does not embed by meaning, as the code of the problem
    that names it, the cause and that problem's fix: the fake serves (`embedder_is_fake`),
    or it cannot embed (`cannot_embed`). None when it does, and for a model name no
    provider serves, whose build fails with its own error."""
    from server.embedding.embedder import (
        FAKE_EMBEDDER_FIX,
        cannot_embed,
        embedder_gap,
        embedder_is_fake,
        provider_for,
    )
    from server.settings import settings

    model = settings.embedding_model
    if embedder_is_fake():
        stub = "the fake n-gram stub, which ranks by character overlap"
        return "fake_embedder", f"LOOM_EMBEDDING_MODEL={model} is {stub}", FAKE_EMBEDDER_FIX
    try:
        reason = cannot_embed(provider_for(model))
    except ValueError:
        return None
    return None if reason is None else embedder_gap(model, reason)


async def session_search_checks(
    ch: Any,
    *,
    models_served: bool | None = True,
    saved_embedder: SavedEmbedder | None = None,
    models_unread: str = "",
    refused: str = "",
    held_sealed: bool = False,
    held_unopened: bool = False,
) -> list[OpsHealthCheck]:
    """The gaps in past-session search, a `warn` check named `session_search` each: the
    extraction worker is off (it writes the turns a client sends with `defer`, the only
    ones a namespace keeps with recording off; a fake LLM still writes them), no search by
    meaning, or old parts without the text indexes (word search reads them whole). One
    `ok` check when there is none. `ops.health` and `loom doctor` print them. The keywords
    say which model configuration serves (`_meaning_gap`); a running server can serve an
    embedder that cannot embed, as only the boot refuses one."""
    from server.settings import settings

    def gap(detail: str, repair: str, **data: Any) -> OpsHealthCheck:
        return OpsHealthCheck(
            name="session_search", status="warn", detail=detail, data=data, repair=repair
        )

    checks = []
    if not settings.extraction_queue_enabled:
        checks.append(gap(GAP_EXTRACTION_OFF, "set LOOM_EXTRACTION_QUEUE_ENABLED=true"))
    if meaning := _meaning_gap(
        models_served,
        saved_embedder,
        unread=models_unread,
        refused=refused,
        held_sealed=held_sealed,
        held_unopened=held_unopened,
    ):
        checks.append(gap(*meaning))
    try:
        lacking = {
            table: await ops_store.parts_lacking(table, indexes, ch=ch)
            for table, indexes in SESSION_TEXT_INDEXES.items()
        }
    except Exception as e:  # noqa: BLE001 — a failing probe is a fail check; the others still run
        checks.append(
            OpsHealthCheck(
                name="session_search",
                status="fail",
                detail=_probe_error("session_search", e),
                repair="check SELECT on "
                + ", ".join(f"loom.{table}" for table in SESSION_TEXT_INDEXES)
                + " and migration 199",
            )
        )
        return checks
    old_parts = sum(n for by_index in lacking.values() for n in by_index.values())
    if old_parts:
        checks.append(
            gap(
                f"partial: session word search — {old_parts} old parts not indexed yet; "
                "the Loom operator runs scripts/ops/materialize_partitions.py",
                "build them out of band: " + "; then ".join(SESSION_BUILD_COMMANDS),
                parts_lacking=lacking,
            )
        )
    if checks:
        return checks
    return [
        OpsHealthCheck(
            name="session_search",
            status="ok",
            detail="session search reads recorded and kept turns by words and by meaning",
        )
    ]


async def _served_session_search_checks(ch: Any) -> list[OpsHealthCheck]:
    """`session_search_checks` for the model configuration this server applied: the saved
    one's embedder (`applied_saved_embedder`), why the gateway check refuses it, and
    whether the committed one is held sealed (`sealed_configuration_held`) or was and
    opens under no root (`held_configuration_unopened`), each of which holds model work as
    that refusal does."""
    from server.embedding.embedder import applied_saved_embedder
    from server.insights.app.provider_runtime import (
        held_configuration_unopened,
        refused_configuration,
        sealed_configuration_held,
    )

    return await session_search_checks(
        ch,
        saved_embedder=applied_saved_embedder(),
        refused=refused_configuration(),
        held_sealed=sealed_configuration_held(),
        held_unopened=held_configuration_unopened(),
    )


def _probe_error(check: str, e: Exception) -> str:
    """A failed probe's detail: `caller_text(e)`. The driver's text can carry a
    statement or the server's address, so it is logged."""
    log.warning("ops.health: the %s probe failed: %s: %s", check, type(e).__name__, e)
    return caller_text(e)


async def _figures_shown(org: str, whole: OrgRead | None) -> bool:
    """Whether the caller reads the figures that count every org's rows: with auth off,
    whatever token it sends, for a platform admin, and for a caller that reads `org`
    whole (`whole`, `org_whole_read` as the handler read it, None to read it here), in an
    org that may hold no labelled row (`label_scope.may_hold_labelled_rows`), and that
    every org admits (`every_org_admits`, which also decides who reads a pass's text in
    `/v1/admin/workers.status`). With one org the figures are that org's, so a caller
    that reads part of it, by its grants or its labels, could subtract what it reads; no
    label scope can cut a figure of part metadata. False while the org's reach or label
    state, the orgs or one org's decision cannot be read, and for a request with no
    principal while auth is on."""
    from server.auth.authz import is_platform_admin
    from server.auth.context import current_auth
    from server.insights.app.admin_routes import every_org_admits
    from server.settings import settings

    if not settings.auth_actually_required():
        return True
    auth = current_auth()
    if auth is None:
        return False
    if is_platform_admin(auth):
        return True
    if whole is None:
        whole = (await org_whole_read(org))[0]
    if whole != "read":
        return False
    try:
        if await label_scope.may_hold_labelled_rows(org):
            return False
        return await every_org_admits(auth)
    except Exception as e:  # noqa: BLE001 — the health answers with the figures withheld
        # The 503 of an org list or a decision that cannot be read lands here too, and a
        # label state that cannot be read.
        log.warning("ops.health: deployment figures withheld (%s)", type(e).__name__)
        return False


def _not_counted(name: str, read: OrgRead) -> OpsHealthCheck:
    """A whole-org count left out for a caller that does not read the org whole
    (`not_permitted`), or whose reach could not be told (`unread`)."""
    return OpsHealthCheck(
        name=name,
        status="warn",
        detail=f"not counted for the whole org ({read})",
        data={"read": read},
        repair="name a namespace" if read == "not_permitted" else "retry",
    )


def _label_unread(name: str) -> OpsHealthCheck:
    """A count left out because the caller's label scope could not be read, as one whose
    reach could not be told is (`_not_counted`, `unread`)."""
    return OpsHealthCheck(
        name=name,
        status="warn",
        detail="not counted: the label scope could not be read",
        data={"read": "unread"},
        repair="retry",
    )


async def _label_scope(org: str, namespace: str | None) -> label_scope.LabelScope | None:
    """The caller's label scope over `namespace`, or with None over the whole org, with no
    version an open publication request lets in (`without_requested`), as a read that
    reports on a namespace's rows takes it: what the embedding stubs and the procedures are
    counted under. The org-wide scope reads no derived shadow, so those counts take none of
    a shadow's rows. The request's store figures are decided by the scope first
    (`request_work.decided_scope`): both reads apply the condition after the merge, so the
    rows they read grow with rows the caller is not served. None where the scope cannot be
    read, and then nothing is counted."""
    try:
        scope = await request_work.decided_scope(org, [namespace] if namespace else None)
    except Exception as e:  # noqa: BLE001 — an unread label scope withholds the counts, not the answer
        log.warning("ops.health: the label scope could not be read: %s", type(e).__name__)
        return None
    return label_scope.without_requested(scope)


async def _schema_checks() -> list[OpsHealthCheck]:
    """The schema dump against the memory mirror's persisted columns and the high-risk
    tables' columns."""
    import asyncio

    from server.memory.app.snapshot_rows import persisted_columns

    checks: list[OpsHealthCheck] = []
    # Schema contract: canonical dump must include every RMT mirror column.
    schema = await asyncio.to_thread(_read_schema_sql)
    memory_columns = _schema_columns(schema, "memory")
    missing = [c for c in persisted_columns() if c not in memory_columns]
    checks.append(
        OpsHealthCheck(
            name="memory_schema_contract",
            status="ok" if not missing else "fail",
            detail="loom.memory persisted columns match schema dump"
            if not missing
            else "schema dump is missing memory mirror columns",
            data={"missing_columns": missing},
            repair="run make schema-dump && make schema-check" if missing else "",
        )
    )

    missing_by_table: dict[str, list[str]] = {}
    for table, columns in REQUIRED_SCHEMA_COLUMNS.items():
        present = _schema_columns(schema, table)
        if not present:
            missing_by_table[table] = list(columns)
            continue
        missing_cols = [c for c in columns if c not in present]
        if missing_cols:
            missing_by_table[table] = missing_cols
    checks.append(
        OpsHealthCheck(
            name="schema_contracts",
            status="ok" if not missing_by_table else "fail",
            detail="high-risk tables/columns match schema dump"
            if not missing_by_table
            else "schema dump is missing high-risk tables or columns",
            data={"missing_by_table": missing_by_table},
            repair="run migrations, then make schema-dump && make schema-check"
            if missing_by_table
            else "",
        )
    )
    return checks


async def handle_ops_health(input: OpsHealthInput) -> OpsHealthOutput:
    """Run the deployment's self-checks (schema contracts, embedding stubs, ClickHouse parts,
    capacity class, op mix, procedure plane, workers) and report each as ok, warn or fail.
    With a `namespace`, its counts are that namespace's: read only where the gate admits
    the caller there, so a restricted namespace or a repository needs its own grant. With
    none, they are the whole org's, counted only for a caller that reads the org whole
    (`incidents.org_whole_read`): one that reads part of it could subtract the namespaces
    it reads. Any other caller gets each as not counted (`_not_counted`), which `overall`
    leaves out when the caller may not read the org (`not_permitted`), since its own reach
    is no health problem, and counts as a warning when its reach could not be told
    (`unread`), a read that failed. The embedding stubs and the procedures count only the
    rows the caller's label scope over the same admits (`_label_scope`), and a scope that
    cannot be read leaves both out as `unread`. The figures that count every org's rows
    (the capacity class's size, each table's parts and rows, each worker's outcome) go
    only to a caller that reads them (`_figures_shown`); any other gets those checks with
    `data.figures` `withheld`."""
    from server.auth.authz import check_authorized, is_platform_admin
    from server.auth.context import current_auth
    from server.core.ch import get_client
    from server.core.errors import AuthInsufficientError
    from server.operations.base import Role
    from server.workers.status import figureless_worker_row, get_registry, shown_worker_row

    if input.namespace:
        try:
            await check_authorized(current_auth(), Role.VIEWER, input.org, input.namespace)
        except PermissionError as e:
            raise AuthInsufficientError(str(e)) from e
    whole = None if input.namespace else (await org_whole_read(input.org))[0]
    counted: OrgRead = "read" if whole is None else whole
    shown = await _figures_shown(input.org, whole)
    ch = get_client()
    checks: list[OpsHealthCheck] = await _schema_checks()
    labels = await _label_scope(input.org, input.namespace) if counted == "read" else None

    if counted != "read":
        checks.append(_not_counted("embedding_stubs", counted))
    elif labels is None:
        checks.append(_label_unread("embedding_stubs"))
    else:
        try:
            n_stubs = await ops_store.embedding_stub_count(input.org, labels, ch=ch)
            checks.append(
                OpsHealthCheck(
                    name="embedding_stubs",
                    status="ok" if n_stubs == 0 else "warn",
                    detail=f"{n_stubs} memory embedding stubs pending",
                    data={"pending": n_stubs},
                    repair="check embedding_worker status or run a backfill pass"
                    if n_stubs
                    else "",
                )
            )
        except Exception as e:  # noqa: BLE001 — a failing probe is a fail check; the others still run
            checks.append(
                OpsHealthCheck(
                    name="embedding_stubs",
                    status="fail",
                    detail=_probe_error("embedding_stubs", e),
                    repair="check loom.memory_embeddings schema and worker logs",
                )
            )

    checks += [
        await _clickhouse_parts_check(ch, shown=shown),
        await _backups_check(ch),
        await _capacity_class_check(ch, shown=shown),
    ]
    checks.append(await _memory_text_index_check(ch))
    checks.append(await _code_text_index_check(ch))
    checks.extend(await _served_session_search_checks(ch))

    if counted != "read":
        checks.append(_not_counted("op_mix", counted))
    else:
        try:
            from server.insights.app import op_mix as _op_mix
            from server.settings import settings as _settings

            mix = await _op_mix.op_mix(
                ch,
                org=input.org,
                namespace=input.namespace,
                window_days=_settings.ops_op_mix_window_days,
            )
            status, detail, repair = _op_mix.assess(
                mix,
                reads_per_write_warn=_settings.ops_op_mix_reads_per_write_warn,
                update_share_warn=_settings.ops_op_mix_update_share_warn,
                min_writes=_settings.ops_op_mix_min_writes,
            )
            checks.append(
                OpsHealthCheck(
                    name="op_mix", status=status, detail=detail, data=mix.as_data(), repair=repair
                )
            )
        except Exception as e:  # noqa: BLE001 — a failing probe is a fail check; the others still run
            checks.append(
                OpsHealthCheck(
                    name="op_mix",
                    status="fail",
                    detail=_probe_error("op_mix", e),
                    repair="check loom.agent_events (operation, success, agent columns)",
                )
            )

    if counted != "read":
        checks.append(_not_counted("procedure_plane", counted))
    elif labels is None:
        checks.append(_label_unread("procedure_plane"))
    else:
        try:
            from server.memory.app import procedure_plane_health as _pp
            from server.settings import settings as _settings

            plane = await _pp.procedure_plane(
                ch,
                org=input.org,
                scope=labels,
                namespace=input.namespace,
                window_days=_settings.ops_procedure_plane_window_days,
            )
            status, detail, repair = _pp.assess(
                plane,
                min_packs=_settings.ops_procedure_plane_min_packs,
                retention_warn=_settings.ops_procedure_plane_retention_warn,
                min_pairs=_settings.ops_procedure_plane_min_pairs,
            )
            checks.append(
                OpsHealthCheck(
                    name="procedure_plane",
                    status=status,
                    detail=detail,
                    data=plane.as_data(),
                    repair=repair,
                )
            )
        except Exception as e:  # noqa: BLE001 — a failing probe is a fail check; the others still run
            checks.append(
                OpsHealthCheck(
                    name="procedure_plane",
                    status="fail",
                    detail=_probe_error("procedure_plane", e),
                    repair="check loom.procedure_runs and agent_events out_procedure_keys",
                )
            )

    # The registry is the process's, every org's passes in it: an org admin reads each
    # worker's error kind, and its outcome's counts only where it reads every org's figures,
    # never an error's text or a string that names another org (`/v1/admin/workers.status`
    # has those).
    worker_status = {name: shown_worker_row(row) for name, row in get_registry().snapshot().items()}
    if not shown:
        worker_status = {name: figureless_worker_row(row) for name, row in worker_status.items()}
    checks.append(_workers_check(worker_status, shown=shown))

    if is_platform_admin(current_auth()):
        checks += [_governance_bypass_check(), await _governance_journal_check()]

    # A caller's own reach is no health problem: a count it may not read stays out.
    graded = [c for c in checks if c.data.get("read") != "not_permitted"]
    if any(c.status == "fail" for c in graded):
        overall: Literal["ok", "warn", "fail"] = "fail"
    elif any(c.status == "warn" for c in graded):
        overall = "warn"
    else:
        overall = "ok"
    return OpsHealthOutput(checks=checks, worker_status=worker_status, overall=overall)


def _workers_check(worker_status: dict[str, dict[str, Any]], *, shown: bool) -> OpsHealthCheck:
    """`warn` naming the workers of this process's registry with a failure streak. A worker
    held for an LLM is left out, as `ops.incidents` leaves it out: it runs no pass that
    could end its streak. With `shown` false the rows carry no outcome, which the check's
    data marks `withheld`."""
    from server.workers.registry import llm_held_worker_names

    held = llm_held_worker_names()
    failed = [
        name
        for name, row in worker_status.items()
        if row.get("consecutive_failures", 0) and name not in held
    ]
    detail = "workers healthy" if not failed else "workers have recent failures"
    data: dict[str, Any] = {"failed_workers": failed}
    if not shown:
        detail = f"{detail}; {FIGURES_WITHHELD}"
        data["figures"] = "withheld"
    return OpsHealthCheck(
        name="workers",
        status="ok" if not failed else "warn",
        detail=detail,
        data=data,
        repair="inspect worker logs and rerun the failed worker pass" if failed else "",
    )


def _governance_bypass_check() -> OpsHealthCheck:
    """This process's governance writes outside `governance_journal.governed_write`, and
    fields and values the inventory does not classify: code sites, table names and enum
    words of every org, so a platform admin's alone."""
    from server.core import governance_journal

    sites = governance_journal.bypasses()
    return OpsHealthCheck(
        name="governance_journal_bypass",
        status="fail" if sites else "ok",
        detail=(
            f"{len(sites)} governance write site(s) bypass the journal or write an "
            "unclassified field or value"
            if sites
            else "every governance write went through the journal"
        ),
        data={"sites": sites},
        repair=(
            "route each site's write through governance_journal.governed_write, or classify "
            "the field in server/core/governance_fields.py; for a value a per_value field "
            "does not list, add it to the field's values with its effect"
            if sites
            else ""
        ),
    )


async def _governance_journal_check() -> OpsHealthCheck:
    """The governance journal's store, drain and recovery target: deployment-wide, so a
    platform admin's alone."""
    from server.workers import governance_journal_health

    h = await governance_journal_health.health()
    data = {k: v.isoformat() if isinstance(v, datetime) else v for k, v in asdict(h).items()}
    return OpsHealthCheck(
        name="governance_journal",
        status=h.status(),
        detail=h.detail(),
        data=data,
        repair=h.repair,
    )


def _shown_error_message(message: str, status: str, error_type: str) -> str:
    """A projection failure's message as the list shows it: a reason Loom recorded as
    text (`error_type` "-") whole, else only the reason a retry abandoned it with,
    so `""` on a row that is not abandoned. An exception's text can carry a statement
    or the server's address; `error_type` names its kind."""
    if error_type == TEXT_REASON:
        return message
    _, sep, reason = message.rpartition(ABANDONED_SEP)
    if sep and status == "abandoned":
        return f"abandoned: {reason}"
    return ""


def _projection_failure_row(row: Any) -> ProjectionFailureRow:
    return ProjectionFailureRow(
        failure_id=row.failure_id,
        org=row.org,
        namespace=row.namespace,
        agent=row.agent,
        projection=row.projection,
        source_operation=row.source_operation,
        source_resource_id=row.source_resource_id,
        memory_keys=row.memory_keys,
        error_type=row.error_type,
        error_message=_shown_error_message(row.error_message, row.status, row.error_type),
        payload=row.payload,
        status=row.status,
        created_at=row.created_at.isoformat() if row.created_at else None,
        resolved_at=row.resolved_at.isoformat() if row.resolved_at else None,
    )


async def handle_projection_failures_list(
    input: ProjectionFailureListInput,
) -> ProjectionFailureListOutput:
    """List recorded projection failures: derived rows (embeddings, graph edges, summaries) a write
    could not produce."""
    from server.auth.context import resolve_org_scope
    from server.memory.app.projection_failures import list_projection_failures

    # The op skips the transport's namespace gate, so the caller's org scope decides
    # which namespaces it reads: a restricted one it cannot read stays out, admins too.
    scope = await resolve_org_scope(input.org)
    rows = (
        await list_projection_failures(
            org=input.org,
            namespace=input.namespace,
            projection=input.projection,
            status=input.status,
            limit=input.limit,
            scope=scope,
        )
        if scope.accessible
        else []
    )
    out = [_projection_failure_row(row) for row in rows]
    return ProjectionFailureListOutput(rows=out, total=len(out))


async def handle_projection_failures_resolve(
    input: ProjectionFailureResolveInput,
) -> ProjectionFailureResolveOutput:
    """Mark projection failures resolved by id without retrying them."""
    from server.auth.context import resolve_org_scope
    from server.memory.app.projection_failures import mark_projection_failures_resolved

    scope = await resolve_org_scope(input.org)
    resolved = (
        await mark_projection_failures_resolved(
            org=input.org,
            failure_ids=input.failure_ids,
            scope=scope,
        )
        if scope.accessible
        else 0
    )
    return ProjectionFailureResolveOutput(resolved=resolved)


async def handle_projection_failures_retry(
    input: ProjectionFailureRetryInput,
) -> ProjectionFailureRetryOutput:
    """Retry open projection failures for a namespace, optionally one projection kind."""
    from server.auth.context import resolve_org_scope
    from server.memory.app.projection_failures import retry_projection_failures

    scope = await resolve_org_scope(input.org)
    results = (
        await retry_projection_failures(
            org=input.org,
            namespace=input.namespace,
            projection=input.projection,
            limit=input.limit,
            scope=scope,
        )
        if scope.accessible
        else []
    )
    rows = [
        ProjectionFailureRetryRow(
            failure_id=r.failure_id,
            projection=r.projection,
            retried=r.retried,
            resolved=r.resolved,
            abandoned=r.abandoned,
            reason=r.reason,
            error=r.error,
        )
        for r in results
    ]
    return ProjectionFailureRetryOutput(
        results=rows,
        retried=sum(1 for r in rows if r.retried),
        resolved=sum(1 for r in rows if r.resolved),
        abandoned=sum(1 for r in rows if r.abandoned),
    )


async def handle_ops_capabilities(input: OpsCapabilitiesInput) -> OpsCapabilitiesOutput:
    from server.auth import bot_flags, namespace_labels, reach
    from server.knowledge.app import assigned_sources, extractors
    from server.observability import egress
    from server.observability.budgets import held_budget_ms
    from server.observability.consumer import current_consumer
    from server.operations.capabilities import capability_snapshot
    from server.settings import settings

    snap = capability_snapshot()
    routes = extractors.hidden_text_routes() or ()
    # the consumer this request resolves to (token claim, else the body's `consumer`, else
    # the subject class), as enforcement resolves it for every request
    consumer = current_consumer()

    def held(name: str, spec: dict[str, Any]) -> dict[str, Any]:
        shapes = spec["shape_budgets_p99_ms"]
        return {
            "held_budget_ms": held_budget_ms(name, spec["budget_p99_ms"], consumer=consumer),
            "held_shape_budgets_ms": {
                shape: held_budget_ms(name, ms, consumer=consumer) for shape, ms in shapes.items()
            },
        }

    after = input.cursor
    return OpsCapabilitiesOutput(
        build_commit=snap["build_commit"],
        schema_version=snap["schema_version"],
        ops=[
            OpCapability(name=name, **spec, **held(name, spec))
            for name, spec in snap["ops"].items()
            if after is None or name > after
        ],
        extractors=[
            ExtractorRoute(setting=r.setting, formats=list(r.formats), hidden_text=r.hidden_text)
            for r in routes
        ],
        hidden_text_unchecked=sorted(
            {f for r in routes if r.hidden_text is False for f in r.formats}
        ),
        egress=await egress.egress_state(),
        access_lists="enforced" if await assigned_sources.access_lists_stored() else "pending",
        mirrored_sources=await mirror_readiness.serving(),
        bot_flags=await bot_flags.state(),
        audience=await reach.state(),
        assistant_audience="enforced",
        write_labels=await namespace_labels.capability(),
        audit_reads_required=settings.audit_reads_required,
    )


def capabilities_resume(
    args: Mapping[str, Any], out: OpsCapabilitiesOutput, kept: int
) -> NextCall | None:
    """The `ops.capabilities` call that lists the ops after the first `kept` of `out`, for a
    reply cut to its budget; None when none was kept."""
    if kept < 1:
        return None
    return NextCall(op="ops.capabilities", arguments={**args, "cursor": out.ops[kept - 1].name})
