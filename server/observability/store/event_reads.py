"""Marked event columns for readers that retain their own authorization scope.

A reader that serves the participation of ledger rows (who called, which op, when, how
often) reads `MASKED_EVENTS`, which leaves out each row that carries labels
(`event_source.ROW_LABELS`) the request is not served: the row of a call filed under the
namespace of the row it acts on, which it reached through a per-item decision or a
labelled row (`audit_label.held_fields`). So a count, a timestamp or a name it answers
depends on no row the caller may not read. The statement binds the labels the request is
served (`SERVED_PARAM`), which `served_labels` reads and judges before it: the distinct
labels of the rows under the reader's own condition, judged at once as `audit_label.served`
judges audit rows, with no round trip for a row. A statement that binds none fails.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from server.core import audit_label, request_work
from server.core.diagnostics import private_work
from server.core.event_source import EVENT_COLUMNS, ROW_LABELS, SERVED_PARAM
from server.core.naming import not_reserved_sql
from server.core.repo_base import _CHClient, _default_client

# This explicit projection never publishes an added column by default.
_PARTICIPATION = (
    "ts",
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "run_id",
    "prompt_id",
    "tool_call_id",
    "operation",
    "request_id",
    "trace_id",
    "memory_key",
    "impersonated_by",
    "kind",
    "build_commit",
    "instance",
    "instance_label",
    "consumer",
    "traffic_class",
    "subject",
    # The bot behind the call, from the caller's token: who called, never what a mirror held.
    "bot",
    "transport",
    "slo_class",
    "budget_ms",
    "ingested_at",
    "mirror_marked",
)

_PROTECTED = (
    ("latency_ms", "UInt32", "0"),
    ("input_tokens", "UInt32", "0"),
    ("output_tokens", "UInt32", "0"),
    ("embedding_tokens", "UInt32", "0"),
    ("upstream_cost_usd", "Decimal(18, 6)", "0"),
    ("bytes_written", "UInt64", "0"),
    ("success", "Bool", "false"),
    ("error_code", "LowCardinality(String)", "''"),
    ("args", "Map(LowCardinality(String), String)", "map()"),
    ("model", "LowCardinality(String)", "''"),
    ("llm_calls", "UInt16", "0"),
    ("response_tokens", "UInt32", "0"),
    ("status_class", "LowCardinality(String)", "''"),
)

MASKED_EVENT_COLUMNS = ", ".join(
    (
        *(f"raw.{name} AS {name}" for name in _PARTICIPATION),
        *(
            f"CAST(if(raw.mirror_marked != 0, CAST({neutral}, '{kind}'), raw.{name}), "
            f"'{kind}') AS {name}"
            for name, kind, neutral in _PROTECTED
        ),
    )
)

# A row's labels and whether it carries any, over the physical union aliased `raw`.
_LABELS: Final = f"raw.args['{ROW_LABELS}']"
_HAS_LABELS: Final = f"has(raw.args.keys, '{ROW_LABELS}')"


# Both streams as `event_source.ALL_EVENTS` reads them, less each row that carries labels
# the request is not served. Each stream is read twice: its rows that carry no labels, a
# test of the map's keys alone, and those whose labels are served, whose labels are read
# only where the keys hold them, and not at all when none is served. An `OR` of the two in
# one read would read every row's labels once any is served.
_SERVED_STREAMS: Final = (
    "("
    + " UNION ALL ".join(
        f"SELECT {', '.join(EVENT_COLUMNS)} FROM loom.{table} WHERE {held}"
        for table in ("agent_events", "agent_events_private")
        for held in (
            f"NOT has(args.keys, '{ROW_LABELS}')",
            f"has(args.keys, '{ROW_LABELS}') AND args['{ROW_LABELS}'] IN "
            f"{{{SERVED_PARAM}:Array(String)}}",
        )
    )
    + ")"
)

# Scope and result predicates belong outside this projection; its fields are masked first,
# and a row whose labels the request is not served is left out.
MASKED_EVENTS = (
    f"(SELECT {MASKED_EVENT_COLUMNS} FROM {_SERVED_STREAMS} AS raw "
    f"WHERE {not_reserved_sql('raw.namespace')})"
)


def none_served() -> dict[str, list[str]]:
    """`{SERVED_PARAM: []}`: what a statement over `MASKED_EVENTS` binds when it serves no
    labelled row: a worker's read, and a read kept for more than one caller or run on past
    its caller (the mentor's profile)."""
    return {SERVED_PARAM: []}


# not a setting: the most distinct labels a reader judges. Past it, it serves none of them,
# as a check that cannot finish serves nothing.
LABELS_MAX: Final = 2_000


async def labelled_and_served(
    org: str, where: str, params: Mapping[str, Any], *, ch: _CHClient | None = None
) -> tuple[bool, dict[str, list[str]]]:
    """Whether a row under `where` carries labels, and `served_labels`, from one read: for a
    reader that reads a roll-up, which cannot leave such a row out, only where none is
    there. The read runs as private work whatever it finds."""
    with private_work():
        rows = await (ch or _default_client()).query_all(_labels_sql(where), dict(params))
    labels = [str(r["row_labels"]) for r in rows if r.get("row_labels")]
    return bool(labels), {SERVED_PARAM: await judge(org, labels)}


async def served_labels(
    org: str, where: str, params: Mapping[str, Any], *, ch: _CHClient | None = None
) -> dict[str, list[str]]:
    """`{SERVED_PARAM: labels}` for a statement over `MASKED_EVENTS` in `org` under the
    condition `where` (with `params`, over its columns): the distinct labels of the rows
    that carry them under that condition, at most `LABELS_MAX`, those the request is served
    (`judge`)."""
    return {SERVED_PARAM: await judged(org, _labels_sql(where), params, ch=ch)}


def _labels_sql(where: str) -> str:
    """The distinct labels of the ledger rows under `where` that carry them, in order, one
    past `LABELS_MAX` at most. Each stream is read on its own, so the test of whether a row
    carries labels, over the map's keys, runs first and the labels are read only where it
    passes (`event_source.event_source` names the streams)."""
    branches = " UNION ALL ".join(
        f"SELECT {_LABELS} AS row_labels FROM loom.{table} AS raw "
        f"WHERE {_HAS_LABELS} AND {not_reserved_sql('raw.namespace')} AND ({where})"
        for table in ("agent_events", "agent_events_private")
    )
    return (
        f"SELECT DISTINCT row_labels FROM ({branches}) ORDER BY row_labels LIMIT {LABELS_MAX + 1}"
    )


async def judged(
    org: str, sql: str, params: Mapping[str, Any], *, ch: _CHClient | None = None
) -> list[str]:
    """Of the labels `sql` reads (a `row_labels` column, one row each, at most
    `LABELS_MAX + 1`) for rows of `org`, those the request is served (`judge`). The read
    runs as private work, so the answer's `Server-Timing` does not tell whether labelled
    rows were there; none is read outside a request. For `served_labels`, and a reader of
    another table whose rows carry such labels (a policy decision's)."""
    if not request_work.bound():
        return []
    with private_work():
        rows = await (ch or _default_client()).query_all(sql, dict(params))
    return await judge(org, [str(r["row_labels"]) for r in rows if r.get("row_labels")])


async def judge(org: str, labels: list[str]) -> list[str]:
    """Those of `labels`, ledger rows' labels of `org`, the request is served, judged at
    once as audit rows are (`audit_label.served`), as private work; none past
    `LABELS_MAX`, outside a request, and for a request with no caller, where no label
    scope admits one."""
    if not labels or len(labels) > LABELS_MAX or not request_work.bound():
        return []
    with private_work():
        shown = await audit_label.served(org, labels)
    return [label for label, kept in zip(labels, shown, strict=True) if kept]
