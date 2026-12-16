"""`loom.speaker_suppressions`: one person's hashed identifiers per namespace, which every
later discussion write of the namespace reads (docs/architecture/speaker-erasure.md).
Every statement of the table is here."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ

TABLE = "loom.speaker_suppressions"
# The most active entries one namespace keeps. Not a setting: past it a speaker request is
# refused (409 suppressions_full) and a read fails closed, never a partial list.
MAX_ACTIVE_ENTRIES = 10_000
_INSERT_SETTINGS = {"async_insert": 0, "wait_for_async_insert": 1}
# Every column a decoder reads: the suppressor's columns, then the release's.
_ACTIVE = (
    "entry_id, toString(erasure_id) AS erasure_id, reference, email_sha256, slack_id_sha256,"
    " name_sha256, title_token_sha256, retitled_sha256, selected, kept_titles, retitle_later,"
    " state, created_at"
)
_EVERY = f"{_ACTIVE}, decision_reach, include_naming_decisions, counts"


async def insert_entry(
    org: str,
    namespace: str,
    *,
    entry_id: str,
    erasure_id: str,
    reference: str,
    emails: Collection[str],
    slack_ids: Collection[str],
    names: Collection[str],
    title_tokens: Collection[str],
    retitled: Collection[str],
    kept_titles: Collection[str],
    selected: Mapping[str, Sequence[str]],
    decision_reach: Sequence[str],
    include_naming_decisions: bool,
    retitle_later: bool,
    counts: Mapping[str, int],
    ch: _CHClient | None = None,
) -> None:
    """One `active` entry, its identity the namespace's (`-` for agent, user, session)."""
    row: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "entry_id": entry_id,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "erasure_id": uuid.UUID(erasure_id),
        "reference": reference,
        "email_sha256": sorted(emails),
        "slack_id_sha256": sorted(slack_ids),
        "name_sha256": sorted(names),
        "title_token_sha256": sorted(title_tokens),
        "retitled_sha256": sorted(retitled),
        "selected": {a: sorted(h) for a, h in selected.items()},
        "kept_titles": sorted(kept_titles),
        "decision_reach": list(decision_reach),
        "include_naming_decisions": int(include_naming_decisions),
        "retitle_later": int(retitle_later),
        "counts": json.dumps(dict(counts), sort_keys=True),
        "state": "active",
        "version": time.time_ns(),
    }
    await (ch or _default_client()).insert(TABLE, [row], settings=_INSERT_SETTINGS)


async def entry(
    org: str, namespace: str, entry_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """One entry in any state, every column: a resumed suppress must not revive a removed
    entry, and a removed entry still finishes its erasure on release."""
    with sequential_reads():
        return await (ch or _default_client()).query_one(
            f"SELECT {_EVERY} FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND entry_id = {id:String} LIMIT 1",
            {"org": org, "ns": namespace, "id": entry_id},
        )


async def active_entries(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's active entries in creation order, at most MAX_ACTIVE_ENTRIES + 1:
    the caller fails closed past the cap."""
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_ACTIVE} FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " ORDER BY created_at, entry_id LIMIT {cap:UInt32}",
            {"org": org, "ns": namespace, "cap": MAX_ACTIVE_ENTRIES + 1},
        )


async def active_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    with sequential_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'",
            {"org": org, "ns": namespace},
        )
    return int((row or {}).get("n") or 0)


async def entry_ids(org: str, namespace: str, *, ch: _CHClient | None = None) -> list[str]:
    """The ids of the namespace's active entries, at most MAX_ACTIVE_ENTRIES + 1."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT entry_id FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " ORDER BY entry_id LIMIT {cap:UInt32}",
            {"org": org, "ns": namespace, "cap": MAX_ACTIVE_ENTRIES + 1},
        )
    return [str(r["entry_id"]) for r in rows]


async def delete_entries_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """A namespace erasure's step: every entry of the namespace, any state."""
    return await delete_scoped(TABLE, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)


__all__ = [
    "MAX_ACTIVE_ENTRIES",
    "TABLE",
    "active_count",
    "active_entries",
    "delete_entries_by_namespace",
    "entry",
    "entry_ids",
    "insert_entry",
]
