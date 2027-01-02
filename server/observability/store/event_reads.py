"""Marked event columns for readers that retain their own authorization scope.

A reader that serves the participation of ledger rows (who called, which op, when, how
often) reads `MASKED_EVENTS`, which leaves out each row whose labels
(`event_source.ROW_LABELS`) the request is not served: the row of a call filed under the
namespace of the row it acts on, which it reached through a per-item decision or a
labelled row (`audit_label.held_fields`). So a count, a timestamp or a name it answers
depends on no row the caller may not read. The statement binds the hashes of the labels
the request is served (`SERVED_PARAM`), which `served_labels` reads and judges before it:
the distinct labels of the rows under the reader's own condition, with their hashes,
judged at once as `audit_label.served` judges audit rows, with no round trip for a row. A
statement that binds none fails.

Every read that judges holds the request's store figures back
(`request_work.withhold_store_parts`) before it reads anything, whatever its window holds:
the rows and bytes a statement reads grow with each row it tests, one it leaves out too.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from server.core import audit_label, request_work
from server.core.diagnostics import private_work
from server.core.event_source import (
    LABEL_HASH,
    LABELLED_EVENTS,
    ROW_LABELS,
    SERVED_PARAM,
    label_hash_sql,
    labelled_sql,
    served_sql,
)
from server.core.naming import not_reserved_sql
from server.core.repo_base import _CHClient, _default_client
from server.observability import degradations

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

# Scope and result predicates belong outside this projection; its fields are masked first,
# and a row whose labels the request is not served is left out.
MASKED_EVENTS = (
    f"(SELECT {MASKED_EVENT_COLUMNS} FROM {LABELLED_EVENTS} AS raw "
    f"WHERE {served_sql('raw')} AND {not_reserved_sql('raw.namespace')})"
)


def hold_serving_none() -> dict[str, list[int]]:
    """Hold the request's store figures back (`judging`), and answer `{SERVED_PARAM: []}`,
    what a statement over `MASKED_EVENTS` binds when it serves no labelled row: a worker's
    read, and a read kept for more than one caller or run on past its caller (the mentor's
    profile). Its statement tests each row for labels as a judged one does, so the hold
    is as a judged read's; outside a request it holds nothing."""
    judging()
    return {SERVED_PARAM: []}


# not a setting: the most distinct labels a reader judges. Past it, it serves none of them,
# as a check that cannot finish serves nothing, and its answer says so (`_PAST_CAP`).
LABELS_MAX: Final = 2_000
# The note an answer carries when its reader found more labels than it judges: its counts,
# times and names leave out every labelled call, served or not.
_PAST_CAP: Final = ("ledger", "labelled_calls_left_out")


async def served_labels(
    org: str, where: str, params: Mapping[str, Any], *, ch: _CHClient | None = None
) -> dict[str, list[int]]:
    """`{SERVED_PARAM: hashes}` for a statement over `MASKED_EVENTS` in `org` under the
    condition `where` (with `params`, over its columns): of the distinct labels of the rows
    that carry them under that condition, at most `LABELS_MAX`, the hashes of those the
    request is served (`judged`)."""
    return {SERVED_PARAM: await judged(org, _labels_sql(where), params, ch=ch)}


def _labels_sql(where: str) -> str:
    """The distinct labels of the ledger rows under `where` that carry them, with their
    hashes, in order, one past `LABELS_MAX` at most."""
    return (
        f"SELECT DISTINCT {ROW_LABELS}, {label_hash_sql()} AS {LABEL_HASH} "
        f"FROM {LABELLED_EVENTS} AS raw "
        f"WHERE {labelled_sql('raw')} AND {not_reserved_sql('raw.namespace')} AND ({where}) "
        f"ORDER BY {ROW_LABELS} LIMIT {LABELS_MAX + 1}"
    )


async def judged(
    org: str, sql: str, params: Mapping[str, Any], *, ch: _CHClient | None = None
) -> list[int]:
    """Of the labels `sql` reads (a `row_labels` column and its `label_hash`, one row each,
    at most one past `LABELS_MAX`) for rows of `org`, the hashes of those the request is
    served, for a statement to bind (`SERVED_PARAM`). The request's store figures
    are held back first (`judging`), and the read runs as private work; none is read
    outside a request. For `served_labels`, and a reader of the session's rows
    (`session_cost`)."""
    if not request_work.bound():
        return []
    judging()
    with private_work():
        rows = await (ch or _default_client()).query_all(sql, dict(params))
    return await _judged_hashes(org, rows)


async def judged_rows(
    org: str, sql: str, params: Mapping[str, Any], *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], list[int]]:
    """The rows `sql` reads, each with a `row_labels` column (empty on a row that carries
    none) and its `label_hash`, and the hashes of their labels the request is served,
    every one of them judged: for a listing whose `sql` reads its first `LABELS_MAX` rows,
    or labelled rows, and which lists no row past the last of them when there are that
    many, so every row it lists was judged and the hashes fit one parameter. As `judged`,
    the figures are held back first, the read runs as private work, and none is read
    outside a request."""
    if not request_work.bound():
        return [], []
    judging()
    with private_work():
        rows = await (ch or _default_client()).query_all(sql, dict(params))
    # Its statement bounds the rows, so every label they carry is judged, however many.
    return rows, await _judged_hashes(org, rows, capped=False)


async def _judged_hashes(org: str, rows: list[dict[str, Any]], *, capped: bool = True) -> list[int]:
    """The hashes (`LABEL_HASH`) of the labels (`ROW_LABELS`) of `rows` that carry them the
    request is served (`_judge`), each label judged once."""
    hashes = {str(r[ROW_LABELS]): int(r[LABEL_HASH]) for r in rows if r.get(ROW_LABELS)}
    served = await _judge(org, sorted(hashes), capped=capped)
    return [hashes[label] for label in served]


def judging() -> None:
    """Hold the request's store figures back (`request_work.withhold_store_parts`), as
    every reader that judges ledger labels does before its first read: its statements test
    each row of their window for labels, so the rows and bytes they read grow with a row
    the caller is not served. Decided by the read alone, never by what its window holds."""
    request_work.withhold_store_parts()


async def _judge(org: str, labels: list[str], *, capped: bool) -> list[str]:
    """Those of `labels`, ledger rows' labels of `org`, the request is served, judged at
    once as audit rows are (`audit_label.served`), as private work; none for a request with
    no caller, where no label scope admits one. `capped`: past `LABELS_MAX` labels, none
    either, and the answer carries a note that its counts leave out every labelled call
    (`_PAST_CAP`), so no served row drops out unseen. Its callers held the store figures
    back before their read (`judging`)."""
    if not labels:
        return []
    if capped and len(labels) > LABELS_MAX:
        degradations.partial(*_PAST_CAP, f"more than {LABELS_MAX} label sets")
        return []
    with private_work():
        shown = await audit_label.served(org, labels)
    return [label for label, kept in zip(labels, shown, strict=True) if kept]
