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
