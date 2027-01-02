"""The complete event-row source shared by scoped compilers and trusted stores.

The explicit columns keep an added private field out of shared projections until its
readers classify it. This module builds SQL fragments and performs no I/O.
"""

from __future__ import annotations

EVENT_COLUMNS = (
    "ts",
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "run_id",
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
    "transport",
    "slo_class",
    "budget_ms",
    "ingested_at",
    "mirror_marked",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "embedding_tokens",
    "upstream_cost_usd",
    "bytes_written",
    "success",
    "error_code",
    "args",
    "model",
    "llm_calls",
    "response_tokens",
    "status_class",
    "prompt_id",
    "tool_call_id",
    "bot",
    "unpriced_calls",
    "cost_by_model",
)


def event_source(db: str = "loom", *, extra: tuple[str, ...] = ()) -> str:
    """Both physical streams; `db` is a quoted internal database, never caller SQL. `extra`
    names columns past `EVENT_COLUMNS` a reader that classified them selects too, such as
    the `call_tag` `cost.summary`'s compute joins by."""
    selected = ", ".join((*EVENT_COLUMNS, *extra))
    return (
        f"(SELECT {selected} FROM {db}.agent_events UNION ALL "
        f"SELECT {selected} FROM {db}.agent_events_private)"
    )


ALL_EVENTS = event_source()

# The `args` entry, valued "true", of a request's row whose arguments are withheld
# (`request_work.args_withheld`, `ledger.emit_agent_event`): its call touched a labelled
# row or repeats one that did, it was refused before anything could tell, or its arguments,
# the answer fields it copies or its error message hold a per-item decision's key
# (`withhold_args`). A history policy leaf that compares arguments counts such rows in its
# window as calls it may ask about (`policy_rules.compile_leaf`).
ARGS_WITHHELD = "args_withheld"

# The column of a request's row filed under the namespace of the row its call acts on,
# which the call reached through that row (`audit_label.held_fields`): a per-item decision
# read through its collection, or a row held in the namespace's derived shadow. It holds the
# JSON of the fields an audit subject carries to be judged by (`memory_key` and
# `audit_label.FIELD`), written with sorted keys, so a reader of the ledger serves the row's
# participation only to a caller `audit_label.served` serves that subject
# (`server.observability.store.event_reads`); '' on every other row. Both streams have it,
# outside `EVENT_COLUMNS`, so no projection of them publishes it: a reader that judges it
# selects it (`LABELLED_EVENTS`).
ROW_LABELS = "row_labels"

# Both streams with `ROW_LABELS`, for a reader that judges it.
LABELLED_EVENTS = event_source(extra=(ROW_LABELS,))

# The parameter a statement binds to the labels of the rows its request is served
# (`event_reads.served_labels`): an array of `ROW_LABELS` values.
SERVED_PARAM = "ledger_labels"


def _column(alias: str) -> str:
    return f"{alias}.{ROW_LABELS}" if alias else ROW_LABELS


def labelled_sql(alias: str = "") -> str:
    """Whether a ledger row of the table aliased `alias` ('' for none) carries labels."""
    return f"{_column(alias)} != ''"


def unlabelled_sql(alias: str = "") -> str:
    """Whether a ledger row of the table aliased `alias` ('' for none) carries no labels:
    what a reader that judges no caller keeps."""
    return f"{_column(alias)} = ''"


def served_sql(alias: str = "", param: str = SERVED_PARAM) -> str:
    """The condition a ledger row of the table aliased `alias` ('' for none) meets to be
    served: it carries no labels, or labels the request is served (`param`, an array of
    them)."""
    return f"({unlabelled_sql(alias)} OR {_column(alias)} IN {{{param}:Array(String)}})"


# The `args` entry, valued "true", of a request's row whose request held its store parts
# back (`request_work.withhold_store_parts`): its statements' cost depends on rows its
# caller may not be admitted to, so the row keeps none of their figures
# (`event_args.request_work_columns`) and `cost.summary` counts their compute only for an
# org admin (`insights.store.usage_measures.compute_sql`).
STORE_PARTS_WITHHELD = "store_parts_withheld"


def not_egress_sql(column: str = "kind") -> str:
    """A WHERE term that leaves out the deployment's outbound host refusal rows (org '',
    kind 'egress', `server/observability/egress.py`), which no tenant made: a read across
    orgs that counts rows as operations, errors or usage adds it. A read scoped to an org
    never meets them."""
    return f"{column} != 'egress'"
