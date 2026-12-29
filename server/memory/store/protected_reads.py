"""What a read shows of the memory protection: whether a namespace's rule is on, as a read
may show it, and how many memories it covers. A write is judged by `protection_gate`,
which keeps no answer."""

from __future__ import annotations

from collections.abc import Collection
from typing import Final

from server.core import pg, pg_registry
from server.core.principals import HUMAN_PREFIX
from server.core.repo_base import _CHClient, _default_client
from server.core.ttl_cache import TtlCache
from server.memory.domain import protection
from server.memory.store import review_gate

# not a setting: how long a read may show a rule a person just changed
_rules: Final[TtlCache[tuple[str, str], bool]] = TtlCache(30.0, name="memory.protection_rule")
# not a setting: the keys a count reads the heads of at most
COUNTED_KEYS: Final = 10_000


async def guarded(org: str, namespaces: Collection[str]) -> set[str]:
    """Which of `namespaces`, targets and never derived shadows, have the protection on,
    each answer kept 30 seconds."""
    known = {n: _rules.get((org, n)) for n in namespaces}
    unread = [n for n, on in known.items() if on is None]
    if unread:
        before = _rules.generation
        found = await review_gate.read(_default_client(), org, unread, current=False)
        for namespace, rules in found.items():
            known[namespace] = on = protection.rule_on(rules.protection)
            _rules.put((org, namespace), on, generation=before)
    return {n for n, on in known.items() if on}


def forget(org: str, namespace: str) -> None:
    """Drop this replica's answer, once it has stored a change of the namespace's rule."""
    _rules.pop((org, namespace))


async def namespaces_with_rule(limit: int) -> list[str]:
    """`org/namespace` of the first `limit` active namespaces that have the protection on."""
    if pg.enabled():
        rows = await pg_registry.select(
            ("org", "namespace"),
            "memory_protection <> '' AND active",
            order=("org", "namespace"),
            limit=limit,
        )
    else:
        rows = await _default_client().query_all(
            "SELECT org, namespace FROM loom.namespaces FINAL "
            "WHERE memory_protection != '' AND active = true "
            "ORDER BY org, namespace LIMIT {limit:UInt32}",
            params={"limit": limit},
        )
    return [f"{r['org']}/{r['namespace']}" for r in rows]


async def counts(ch: _CHClient, org: str, namespace: str) -> tuple[int, int] | None:
    """The memories the protection covers in the namespace, whether or not it is on: those
    a person pinned, and the others a person verified. One answer is kept for every
    administrator, so a row that carries a removal entry, which some may not read, is left
    out. None when more than `COUNTED_KEYS` keys ever held a pin or a person's attestation.
    Read from ClickHouse under either storage authority. The keys come from every version,
    without FINAL, so only their heads are merged."""
    pinned = protection.pin_held_sql()
    row = await ch.query_one(
        f"""
        WITH held AS (
            SELECT DISTINCT agent, user_id, session_id, memory_key
            FROM loom.memory
            WHERE org = {{org:String}} AND namespace = {{ns:String}}
              AND (pinned = 1 OR startsWith(verified_by, '{HUMAN_PREFIX}'))
            LIMIT {{keys:UInt32}}
        )
        SELECT (SELECT count() FROM held) AS keys,
               countIf({pinned}) AS pins,
               countIf(NOT {pinned}) AS verified
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND (agent, user_id, session_id, memory_key) IN (SELECT * FROM held)
          AND empty(reach_removed) AND {protection.protected_sql()}
        SETTINGS max_execution_time = 2
        """,
        params={"org": org, "ns": namespace, "keys": COUNTED_KEYS + 1},
    )
    if row is None or int(row["keys"]) > COUNTED_KEYS:
        return None
    return int(row["pins"]), int(row["verified"])
