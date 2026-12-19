"""`loom.speaker_suppressions`: one person's hashed identifiers per namespace, which every
later discussion write of the namespace reads (docs/architecture/speaker-erasure.md).
Every statement of the table is here."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core import governance_journal
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ

TABLE = "loom.speaker_suppressions"
# The most active entries one namespace keeps: past it a speaker request is refused (409
# suppressions_full) and a read fails closed, never a partial list.
MAX_ACTIVE_ENTRIES = 10_000  # not a setting: the documented bound
_INSERT_SETTINGS = {"async_insert": 0, "wait_for_async_insert": 1}
# Every column a decoder reads: the suppressor's columns, then the release's.
_ACTIVE = (
    "entry_id, toString(erasure_id) AS erasure_id, reference, email_sha256, slack_id_sha256,"
    " name_sha256, title_token_sha256, retitled_sha256, selected, kept_titles, retitle_later,"
    " state, created_at"
)
_EVERY = f"{_ACTIVE}, decision_reach, include_naming_decisions, counts"
# What a listed entry answers: never a hash of the person.
_LISTED = (
    "entry_id, toString(erasure_id) AS erasure_id, reference, counts, retitle_later, created_at"
)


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
    await _write(row, ch)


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


async def page(
    org: str,
    namespace: str,
    *,
    limit: int,
    after: tuple[datetime, str] | None,
    email_hash: str = "",
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's active entries newest first, from just past `after` (the
    `created_at` and entry id of the last one read); with `email_hash`, only the entry
    whose emails hold that hash."""
    where = "org = {org:String} AND namespace = {ns:String} AND state = 'active'"
    params: dict[str, Any] = {"org": org, "ns": namespace, "lim": int(limit)}
    if email_hash:
        where += " AND has(email_sha256, {h:String})"
        params["h"] = email_hash
    if after is not None:
        where += " AND (created_at, entry_id) < ({at:DateTime64(3)}, {id:String})"
        params |= {"at": after[0], "id": after[1]}
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_LISTED} FROM {TABLE} FINAL WHERE {where}"
            " ORDER BY created_at DESC, entry_id DESC LIMIT {lim:UInt32}",
            params,
        )


async def mark_removed(
    org: str, namespace: str, row: Mapping[str, Any], *, by: str, ch: _CHClient | None = None
) -> None:
    """The next version of `row` (as `entry` read it): `removed` by `by`, now. Every other
    column is the row's, so the erasure's release still reads what it recorded."""
    removed: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "entry_id": row["entry_id"],
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "erasure_id": uuid.UUID(str(row["erasure_id"])),
        "reference": row["reference"],
        "email_sha256": list(row["email_sha256"]),
        "slack_id_sha256": list(row["slack_id_sha256"]),
        "name_sha256": list(row["name_sha256"]),
        "title_token_sha256": list(row["title_token_sha256"]),
        "retitled_sha256": list(row["retitled_sha256"]),
        "selected": {a: list(h) for a, h in dict(row["selected"]).items()},
        "kept_titles": list(row["kept_titles"]),
        "decision_reach": list(row["decision_reach"]),
        "include_naming_decisions": int(row["include_naming_decisions"]),
        "retitle_later": int(row["retitle_later"]),
        "counts": row["counts"],
        "created_at": row["created_at"],
        "state": "removed",
        "removed_by": by,
        "removed_at": naive_utc_now_ms(),
        "version": time.time_ns(),
    }
    await _write(removed, ch)


async def _write(row: dict[str, Any], ch: _CHClient | None) -> None:
    client = ch or _default_client()
    await governance_journal.governed_write(
        TABLE, [row], lambda: client.insert(TABLE, [row], settings=_INSERT_SETTINGS)
    )


async def dropped_counts(
    org: str, namespace: str, entry_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, tuple[int, int, datetime | None]]:
    """Per entry id, the turns it kept out, of how many documents, and when it last did,
    from the namespace's `speaker.suppressed` audit rows: each document counted once, at
    its largest drop (a thread written again writes a row each time). A drop in a mirrored
    source's copy is filed under the mirror, so no namespace counts it."""
    if not entry_ids:
        return {}
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT e, sum(turns) AS turns, count() AS documents, max(last) AS last FROM ("
            " SELECT JSONExtractString(subject, 'entry_id') AS e,"
            " JSONExtractString(subject, 'address_sha256') AS a,"
            " max(JSONExtractUInt(subject, 'turns')) AS turns, max(ts) AS last"
            " FROM loom.audit_log"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND event_type = 'speaker.suppressed'"
            " AND JSONExtractString(subject, 'entry_id') IN {ids:Array(String)}"
            " GROUP BY e, a"
            ") GROUP BY e",
            {"org": org, "ns": namespace, "ids": list(entry_ids)},
        )
    return {str(r["e"]): (int(r["turns"]), int(r["documents"]), r["last"]) for r in rows}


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
    "dropped_counts",
    "entry",
    "entry_ids",
    "insert_entry",
    "mark_removed",
    "page",
]
