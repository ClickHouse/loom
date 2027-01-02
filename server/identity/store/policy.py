"""Repository for loom.namespace_policies and the loom.policy_decisions ledger.

Rules are one row per (org, namespace, policy_id) under ReplacingMergeTree
on `version`; policy.set re-inserts, policy.delete re-inserts with
`tombstoned_at`. The decisions ledger is append-only and written
fire-and-forget by the gate; it is the shadow-mode instrument ("what would
enforce have denied").
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from server.core.ch_writes import batched_insert_settings, encodable_row
from server.core.event_source import (
    LABEL_HASH,
    ROW_LABELS,
    SERVED_PARAM,
    label_hash_sql,
    served_labelled_sql,
)
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.policy_rules import PolicyRule, parse_rule
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.observability import degradations
from server.observability.store.event_reads import LABELS_MAX, judged_rows

_RULE_COLUMNS = (
    "org",
    "namespace",
    "policy_id",
    "effect",
    "description",
    "actions",
    "condition",
    "enabled",
    "mode",
    "created_by",
    "created_at",
    "updated_at",
    "tombstoned_at",
)


def rule_to_row(
    org: str,
    namespace: str,
    rule: PolicyRule,
    *,
    created_by: str,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    now = datetime.now(UTC).replace(tzinfo=None)
    return {
        "org": org,
        "namespace": namespace,
        "policy_id": rule.policy_id,
        "effect": rule.effect,
        "description": rule.description,
        "actions": list(rule.actions),
        "condition": rule.condition.model_dump_json(),
        "enabled": bool(rule.enabled),
        "mode": rule.mode,
        "created_by": created_by,
        "created_at": (created_at or now).replace(tzinfo=None) if created_at else now,
        "updated_at": now,
        "tombstoned_at": None,
    }


def row_to_rule(row: dict[str, Any]) -> PolicyRule:
    cond = row["condition"]
    return parse_rule(
        {
            "policy_id": row["policy_id"],
            "effect": row["effect"],
            "actions": list(row["actions"]),
            "condition": json.loads(cond) if isinstance(cond, str) else cond,
            "description": row.get("description", "") or "",
            "enabled": bool(row.get("enabled", True)),
            "mode": row.get("mode") or "inherit",
        },
        stored=True,
    )


async def upsert_rule(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    ch = ch or _default_client()
    await ch.insert(
        "loom.namespace_policies",
        [row],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def get_rule_row(
    org: str,
    namespace: str,
    policy_id: str,
    *,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
        SELECT {", ".join(_RULE_COLUMNS)}
        FROM loom.namespace_policies FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND policy_id = {{pid:String}} AND tombstoned_at IS NULL
        LIMIT 1
        """,
        {"org": org, "ns": namespace, "pid": policy_id},
    )
    return rows[0] if rows else None


async def list_rules(
    org: str,
    namespace: str,
    *,
    include_disabled: bool = True,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    ch = ch or _default_client()
    enabled_clause = "" if include_disabled else " AND enabled = true"
    return await ch.query_all(
        f"""
        SELECT {", ".join(_RULE_COLUMNS)}
        FROM loom.namespace_policies FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND tombstoned_at IS NULL{enabled_clause}
        ORDER BY policy_id
        """,
        {"org": org, "ns": namespace},
    )


async def tombstone_rule(
    org: str,
    namespace: str,
    policy_id: str,
    *,
    removed_by: str,
    ch: _CHClient | None = None,
) -> bool:
    """Re-insert the live row with `tombstoned_at` set; RMT collapses it."""
    ch = ch or _default_client()
    existing = await get_rule_row(org, namespace, policy_id, ch=ch)
    if existing is None:
        return False
    now = datetime.now(UTC).replace(tzinfo=None)
    row = dict(existing)
    row["updated_at"] = now
    row["tombstoned_at"] = now
    row["created_by"] = existing.get("created_by") or removed_by
    await ch.insert(
        "loom.namespace_policies",
        [row],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )
    return True


_DECISION_COLUMNS = (
    "ts",
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "operation",
    "request_id",
    "mode",
    "decision",
    "enforced",
    "determining_rules",
    "errors",
    "detail",
    "latency_ms",
)


# Whether a decision row carries labels, which `policy_gate._record` writes as the first
# key of its detail, so no cut of the detail drops the key: a key nested deeper, or one the
# cut leaves, is no test. The labels themselves; a detail the cut left unparsed yields '',
# which no caller is served.
_LABELLED = f"startsWith(detail, '{{\"{ROW_LABELS}\": ')"
_DECISION_LABELS = f"JSONExtractString(detail, '{ROW_LABELS}')"
# The note a page of decisions carries when it lists none past the labelled decisions it
# judged and holds fewer than it was asked for: older decisions may be left out.
_PAST_REACH = ("policy", "decisions_left_out")


def decision_row(
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    operation: str,
    request_id: str,
    mode: str,
    decision: str,
    enforced: bool,
    determining_rules: list[str],
    errors: list[str],
    detail: dict[str, Any],
    latency_ms: int,
) -> dict[str, Any]:
    return encodable_row(
        {
            "ts": datetime.now(UTC),
            "org": org,
            "namespace": namespace,
            "agent": agent,
            "user_id": user_id,
            "session_id": session_id,
            "operation": operation,
            "request_id": request_id,
            "mode": mode,
            "decision": decision,
            "enforced": bool(enforced),
            "determining_rules": list(determining_rules),
            "errors": [e[:400] for e in errors][:8],
            "detail": json.dumps(detail, default=str)[:8000],
            "latency_ms": int(latency_ms),
        }
    )


async def insert_decision(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    ch = ch or _default_client()
    await ch.insert("loom.policy_decisions", [row], settings=batched_insert_settings())


async def list_decisions(
    org: str,
    namespace: str,
    *,
    limit: int = 100,
    decision: str | None = None,
    scope: ReadFilters,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit), "dec": decision or ""}
    clause = " AND decision = {dec:String}" if decision else ""
    clause += scope_and(scope, params)
    # A decision filed with labels (`policy_gate._record`) is listed, before the LIMIT, only
    # to a caller the row it was reached through is served to. The page judges the labels
    # of the newest `LABELS_MAX` labelled decisions, with those of the same instant as the
    # last (`event_reads.judged_rows`), and lists none older than the last of them when
    # there are that many (its reach), so every labelled decision it lists was judged and
    # the hashes fit one parameter. A page the reach cuts short says so.
    judged, params[SERVED_PARAM] = await judged_rows(
        org,
        f"SELECT ts, {_DECISION_LABELS} AS {ROW_LABELS}, "
        f"{label_hash_sql(_DECISION_LABELS)} AS {LABEL_HASH} FROM loom.policy_decisions "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}}{clause} AND {_LABELLED} "
        f"ORDER BY ts DESC LIMIT {LABELS_MAX} WITH TIES",
        params,
        ch=ch,
    )
    if len(judged) >= LABELS_MAX:
        params["reach"] = judged[-1]["ts"]
        clause += " AND ts >= {reach:DateTime64(3)}"
    rows = await ch.query_all(
        f"""
        SELECT {", ".join(_DECISION_COLUMNS)}
        FROM loom.policy_decisions
        WHERE org = {{org:String}} AND namespace = {{ns:String}}{clause}
          AND (NOT {_LABELLED} OR {served_labelled_sql(labels=_DECISION_LABELS)})
        ORDER BY ts DESC
        LIMIT {{lim:UInt32}}
        """,
        params,
    )
    if "reach" in params and len(rows) < int(limit):
        degradations.partial(*_PAST_REACH, f"older than the newest {LABELS_MAX} labelled ones")
    return list(rows)


__all__ = [
    "decision_row",
    "get_rule_row",
    "insert_decision",
    "list_decisions",
    "list_rules",
    "row_to_rule",
    "rule_to_row",
    "tombstone_rule",
    "upsert_rule",
]
