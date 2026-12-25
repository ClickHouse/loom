"""Namespace webhook events: their types, the change `announce` takes and the body sent.

The event types are fixed. A memory event's body names what changed — the event, the
memory's key, id and version, its identity tuple, who changed it, when and in which
request — and never what it says: no value, tags text or evidence. A source event's
body names the source by id and its two states, never its name, an error or a
document. The receiver fetches what it needs with its own token, so what it may read
is decided at read time, as for any other read.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol, get_args

EventType = Literal[
    "memory.written",
    "memory.revised",
    "memory.tombstoned",
    "memory.restored",
    "memory.redacted",
    "memory.erased",
    "source.state_changed",
]
EVENT_TYPES: tuple[EventType, ...] = get_args(EventType)
# What a registration that names no events takes: every memory event.
MEMORY_EVENT_TYPES: tuple[EventType, ...] = tuple(e for e in EVENT_TYPES if e.startswith("memory."))
SOURCE_EVENT_TYPES: tuple[EventType, ...] = ("source.state_changed",)
# The migration that adds the outbox's source columns: webhook.register accepts a source
# event type only once every live replica runs it. tests/unit/test_source_notice_migration.py
# ties it to the file.
SOURCE_NOTICE_MIGRATION = 409
# The memory fields of an event that names no memory (an erasure, a source's state
# notice): the identity tuple at its defaults ('-'), no key or id, version 0.
NO_MEMORY: Final[Mapping[str, Any]] = {
    "agent": "-",
    "user_id": "-",
    "session_id": "-",
    "memory_key": "",
    "memory_id": "",
    "version": 0,
}


def backoff_seconds(attempts: int, steps: tuple[float, ...], ceiling: float) -> float:
    """Seconds until the next try after `attempts` failed attempts (at least 1):
    the n-th of `steps`, never more than `ceiling`, and `ceiling` once past them."""
    n = max(attempts, 1)
    step = steps[n - 1] if n <= len(steps) else ceiling
    return min(step, ceiling)


def _iso(ts: datetime) -> str:
    """`ts` (naive UTC, or aware) as ISO 8601 UTC with milliseconds and a Z."""
    if ts.tzinfo is not None:
        ts = ts.astimezone(UTC).replace(tzinfo=None)
    return ts.isoformat(timespec="milliseconds") + "Z"


def event_body(row: Mapping[str, Any]) -> bytes:
    """The JSON body for one outbox row (its columns, by name)."""
    if row["event_type"] in SOURCE_EVENT_TYPES:
        return _json(
            {
                "type": row["event_type"],
                "event_id": row["event_id"],
                "org": row["org"],
                "namespace": row["namespace"],
                "source_id": row["source_id"],
                "state": row["source_state"],
                "previous_state": row["previous_state"],
                "actor": row["actor"],
                "request_id": row["request_id"],
                "occurred_at": _iso(row["occurred_at"]),
            }
        )
    body = {
        "type": row["event_type"],
        "event_id": row["event_id"],
        "org": row["org"],
        "namespace": row["namespace"],
        "agent": row["agent"],
        "user_id": row["user_id"],
        "session_id": row["session_id"],
        "memory_key": row["memory_key"],
        "memory_id": row["memory_id"],
        "version": int(row["memory_version"]),
        "actor": row["actor"],
        "request_id": row["request_id"],
        "erasure_id": row["erasure_id"],
        "occurred_at": _iso(row["occurred_at"]),
    }
    return _json(body)


def _json(body: Mapping[str, Any]) -> bytes:
    return json.dumps(body, separators=(",", ":")).encode("utf-8")


class MemoryRef(Protocol):
    """What names a memory version for an event: a memory row, a history target."""

    @property
    def org(self) -> str: ...

    @property
    def namespace(self) -> str: ...

    @property
    def agent(self) -> str: ...

    @property
    def user_id(self) -> str: ...

    @property
    def session_id(self) -> str: ...

    @property
    def memory_key(self) -> str: ...

    @property
    def memory_id(self) -> str: ...


def memory_change(memory: MemoryRef, version: int) -> dict[str, Any]:
    """The change `announce` takes, for a memory row object at `version`."""
    return {
        "org": memory.org,
        "namespace": memory.namespace,
        "agent": memory.agent,
        "user_id": memory.user_id,
        "session_id": memory.session_id,
        "memory_key": memory.memory_key,
        "memory_id": memory.memory_id,
        "version": version,
    }


def source_change(
    *, org: str, namespace: str, source_id: str, previous: str, state: str, at: str
) -> dict[str, Any]:
    """The change `announce` takes for a source's state notice: no memory (`NO_MEMORY`),
    and `at`, the transition's time, which the event id is made from."""
    return {
        "org": org,
        "namespace": namespace,
        **NO_MEMORY,
        "source_id": source_id,
        "previous_state": previous,
        "source_state": state,
        "at": at,
    }
