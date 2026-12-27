"""Repository for `loom.stored_advice` and `loom.scoped_advice`: context.pack's advice, one
row per (org, namespace, kind, agent, window) that every process reads, and for advice
counted under a label scope that is not plain, per scope as well. The newest `computed_at`
of a key is its row."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.ch import get_client


@dataclass(frozen=True)
class AdviceKey:
    org: str
    namespace: str
    kind: str
    agent: str
    window_seconds: int
    # The digest of the label scope the advice was counted under (`LabelScope.digest`); ''
    # for a plain one, whose advice every reader of the namespace shares.
    scope: str


COLUMNS = ("org", "namespace", "kind", "agent", "window_seconds", "computed_at", "body")
SCOPED_COLUMNS = (
    "org",
    "namespace",
    "kind",
    "agent",
    "window_seconds",
    "scope",
    "computed_at",
    "body",
)


def row(key: AdviceKey, computed_at: datetime, body: dict[str, Any]) -> dict[str, Any]:
    """The key's row of its table: `loom.scoped_advice`, with the scope, for a key with one."""
    values = {
        "org": key.org,
        "namespace": key.namespace,
        "kind": key.kind,
        "agent": key.agent,
        "window_seconds": key.window_seconds,
        "computed_at": computed_at,
        "body": json.dumps(body, sort_keys=True),
    }
    if key.scope:
        values["scope"] = key.scope
    return values


async def write(key: AdviceKey, computed_at: datetime, body: dict[str, Any]) -> None:
    # Each insert names its table where it is written: the insert censuses read it there.
    values = [row(key, computed_at, body)]
    if key.scope:
        await get_client().insert("loom.scoped_advice", values)
    else:
        await get_client().insert("loom.stored_advice", values)


# Each table's whole sort key: one row.
_READ_SQL = """
    SELECT computed_at, body FROM loom.stored_advice FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
      AND agent = {agent:String} AND window_seconds = {win:UInt32}
    LIMIT 1
"""
_SCOPED_READ_SQL = """
    SELECT computed_at, body FROM loom.scoped_advice FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
      AND agent = {agent:String} AND window_seconds = {win:UInt32} AND scope = {scope:String}
    LIMIT 1
"""


async def read(key: AdviceKey) -> tuple[datetime, dict[str, Any]] | None:
    """The key's newest row: when it was computed and its body; None when there is none."""
    sql = _READ_SQL
    params: dict[str, Any] = {
        "org": key.org,
        "ns": key.namespace,
        "kind": key.kind,
        "agent": key.agent,
        "win": key.window_seconds,
    }
    if key.scope:
        sql = _SCOPED_READ_SQL
        params["scope"] = key.scope
    found = await get_client().query_one(sql, params=params)
    if not found:
        return None
    return found["computed_at"], json.loads(found["body"])
