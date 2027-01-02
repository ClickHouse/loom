"""`loom.speaker_suppressions`: one person's hashed identifiers per namespace, which every
later discussion write of the namespace reads (docs/architecture/speaker-erasure.md).
Every statement of the table is here."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.core import governance_journal, label_scope, request_work
from server.core.ch import decision_reads, sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.mutations import delete_scoped
from server.erasure.store.predicates import NS_EQ

TABLE = "loom.speaker_suppressions"
_INSERT_SETTINGS = {"async_insert": 0, "wait_for_async_insert": 1}
# Every column a decoder reads: the suppressor's columns, then the release's.
_ACTIVE = (
    "entry_id, toString(erasure_id) AS erasure_id, reference, email_sha256, slack_id_sha256,"
    " name_sha256, title_token_sha256, retitled_sha256, selected, kept_titles, retitle_later,"
    " state, created_at, uid_sha256, added_sha256, form_sha256, unit_sha256, limited"
)
# `version` too: an entry's next version is stamped past the row it is built from.
_EVERY = f"{_ACTIVE}, decision_reach, include_naming_decisions, counts, version"
# What a listed entry answers: never a hash of the person, only how many upstream ids, and
# the address hashes of the documents it keeps out whole, which the list counts.
_LISTED = (
    "entry_id, toString(erasure_id) AS erasure_id, reference, counts, retitle_later,"
    " created_at, length(uid_sha256) AS upstream_ids, added_sha256, limited"
)
# The `speaker.suppressed` audit rows of the page's entries, filed under the namespace.
_DROPS = (
    " FROM loom.audit_log"
    " WHERE org = {org:String} AND namespace = {ns:String}"
    " AND event_type = 'speaker.suppressed'"
    " AND JSONExtractString(subject, 'entry_id') IN {ids:Array(String)}"
)
# Each entry's figures over the largest drop of each of its documents and kinds of row,
# up to the outer level, where a WHERE may keep some of those drops before the sums.
_DROPPED = (
    "SELECT e, sum(t) AS turns, sum(c) AS comments, countIf(t > 0) AS documents,"
    " max(last) AS last FROM ("
    " SELECT JSONExtractString(subject, 'entry_id') AS e,"
    " JSONExtractString(subject, 'address_sha256') AS a,"
    " JSONExtractString(subject, 'kind') AS k,"
    " max(JSONExtractUInt(subject, 'turns')) AS t,"
    f" max(JSONExtractUInt(subject, 'comments')) AS c, max(ts) AS last{_DROPS}"
    " GROUP BY e, a, k)"
)


class Dropped(NamedTuple):
    """What one entry kept out of a namespace's writes."""

    turns: int
    comments: int  # change-history rows written without their text
    documents: int  # the documents it kept turns out of; a change is not one
    last: datetime | None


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
    uids: Collection[str] = (),
    added: Collection[str] = (),
    forms: Collection[str] = (),
    units: Collection[str] = (),
    limited: bool = False,
    ch: _CHClient | None = None,
) -> None:
    """One `active` entry, its identity the namespace's (`-` for agent, user, session).
    `uids`, `added`, `forms` and `units` hold hashes, as their columns do."""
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
        "uid_sha256": sorted(uids),
        "added_sha256": sorted(added),
        "form_sha256": sorted(forms),
        "unit_sha256": sorted(units),
        "limited": int(limited),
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
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's active entries in creation order, at most `limit`: the caller reads
    one past its bound and fails closed past it."""
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_ACTIVE} FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " ORDER BY created_at, entry_id LIMIT {cap:UInt32}",
            {"org": org, "ns": namespace, "cap": limit},
        )


async def created_at_of(
    org: str, namespace: str, entry_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, datetime]:
    """When each active entry of `entry_ids` was created, by id: an id with no active row
    (an entry removed since) is absent. Reads no hash of the person."""
    ids = sorted(set(entry_ids))
    if not ids:
        return {}
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT entry_id, created_at FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " AND entry_id IN {ids:Array(String)} LIMIT {n:UInt32}",
            {"org": org, "ns": namespace, "ids": ids, "n": len(ids)},
        )
    return {str(r["entry_id"]): r["created_at"] for r in rows}


async def entries_erased_whole_at(
    org: str, namespace: str, address_sha256: str, *, limit: int, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The namespace's active entries that erased the document at `address_sha256` whole
    (`added_sha256`), in creation order, at most `limit`: what one write's content test
    reads when it applies no suppressor (`entries_erased_whole_among`)."""
    return await entries_erased_whole_among(org, namespace, [address_sha256], limit=limit, ch=ch)


async def entries_erased_whole_among(
    org: str,
    namespace: str,
    address_sha256s: Sequence[str],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The active entries that erased any of the documents at `address_sha256s` whole
    (`added_sha256`), in creation order, at most `limit`, from one statement: a batch of
    writes reads the entries once. The inner read finds their ids from the narrow columns
    alone, and the outer reads every column of those ids by the sort key, so a
    namespace's other entries cost no hash column but `added_sha256`."""
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_ACTIVE} FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active' AND entry_id IN ("
            f" SELECT entry_id FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " AND hasAny(added_sha256, {at:Array(String)}))"
            " ORDER BY created_at, entry_id LIMIT {cap:UInt32}",
            {"org": org, "ns": namespace, "at": sorted(set(address_sha256s)), "cap": limit},
        )


async def email_hashes_held(
    org: str, hashes: Sequence[str], *, ch: _CHClient | None = None
) -> set[str]:
    """Of `hashes` (`person_hash(org, "email", ...)`), those an entry of any namespace of
    the org holds, in any state: an erased person's addresses, which a mail source's
    personal-mailbox guard refuses. Every version of an entry holds the same hashes, so the
    answer needs no latest one. One decision statement, read past every committed write."""
    wanted = sorted(set(hashes))
    if not wanted:
        return set()
    with sequential_reads(), decision_reads():
        rows = await (ch or _default_client()).query_all(
            "SELECT DISTINCT arrayJoin(arrayIntersect(email_sha256, {h:Array(String)})) AS h"
            f" FROM {TABLE} WHERE org = {{org:String}}"
            " AND hasAny(email_sha256, {h:Array(String)})",
            {"org": org, "h": wanted},
        )
    return {str(r["h"]) for r in rows}


async def entries_holding(
    org: str,
    namespace: str,
    address_sha256s: Sequence[str],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The namespace's active entries that hold any of the documents at
    `address_sha256s`, oldest first, at most `limit`: each with the hashes its
    `added_sha256` holds (`whole_hits`, the document kept out whole) and those its
    `unit_sha256` holds (`unit_hits`, the person's turns kept out of it). Never a hash of
    the person."""
    if not address_sha256s:
        return []
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            "SELECT entry_id, created_at,"
            " arrayFilter(h -> has(added_sha256, h), {at:Array(String)}) AS whole_hits,"
            " arrayFilter(h -> has(unit_sha256, h), {at:Array(String)}) AS unit_hits"
            f" FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " AND (hasAny(added_sha256, {at:Array(String)})"
            " OR hasAny(unit_sha256, {at:Array(String)}))"
            " ORDER BY created_at, entry_id LIMIT {cap:UInt32}",
            {"org": org, "ns": namespace, "at": sorted(set(address_sha256s)), "cap": limit},
        )


async def active_count(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    with sequential_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'",
            {"org": org, "ns": namespace},
        )
    return int((row or {}).get("n") or 0)


async def entry_ids(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[str]:
    """The ids of the namespace's active entries, at most `limit`."""
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(
            f"SELECT entry_id FROM {TABLE} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND state = 'active'"
            " ORDER BY entry_id LIMIT {cap:UInt32}",
            {"org": org, "ns": namespace, "cap": limit},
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


def _next_version(
    org: str, namespace: str, row: Mapping[str, Any], **changes: Any
) -> dict[str, Any]:
    """The next version of `row` (every column `entry` read, carried as read), its
    identity the namespace's, with `changes` applied: a column a later release reads is
    carried with no change here. Under FINAL the higher version wins, so it passes the
    row's own even on a server whose clock is behind the one that wrote it."""
    return {
        **row,
        "org": org,
        "namespace": namespace,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "erasure_id": uuid.UUID(str(row["erasure_id"])),
        **changes,
        "version": max(time.time_ns(), int(row["version"]) + 1),
    }


async def mark_removed(
    org: str, namespace: str, row: Mapping[str, Any], *, by: str, ch: _CHClient | None = None
) -> None:
    """The next version of `row` (as `entry` read it): `removed` by `by`, now. Every other
    column is the row's, so the erasure's release still reads what it recorded."""
    removed = _next_version(
        org, namespace, row, state="removed", removed_by=by, removed_at=naive_utc_now_ms()
    )
    await _write(removed, ch, stored=row)


async def remove_address(
    org: str,
    namespace: str,
    row: Mapping[str, Any],
    address_sha256: str,
    *,
    by: str,
    ch: _CHClient | None = None,
) -> None:
    """The next version of `row` (as `entry` read it) without one `added_sha256` hash,
    every other column carried: the document at that address is stored again at its next
    sync. A limited entry left holding no address ends in the same version, `removed` by
    `by`, now."""
    added = [h for h in row["added_sha256"] if h != address_sha256]
    changes: dict[str, Any] = {"added_sha256": added}
    if row["limited"] and not added and not row["unit_sha256"]:
        changes |= {"state": "removed", "removed_by": by, "removed_at": naive_utc_now_ms()}
    await _write(_next_version(org, namespace, row, **changes), ch, stored=row)


async def _write(
    row: dict[str, Any], ch: _CHClient | None, *, stored: Mapping[str, Any] | None = None
) -> None:
    """Insert `row` through `governed_write`. `stored` is the entry's row as `entry`'s
    sequential read just returned it, which every next version is built from, compared
    instead of a read of its own; that read selects no org or namespace, so the row's are
    its key. A new entry has none, and `governed_write` reads the key itself."""
    client = ch or _default_client()
    held = (
        None if stored is None else [{**stored, "org": row["org"], "namespace": row["namespace"]}]
    )
    await governance_journal.governed_write(
        TABLE,
        [row],
        lambda: client.insert(TABLE, [row], settings=_INSERT_SETTINGS),
        stored=held,
    )


async def dropped_counts(
    org: str, namespace: str, entry_ids: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, Dropped]:
    """Per entry id, the turns it kept out and of how many documents, the change-history
    rows it wrote without their text, and when it last kept anything out, from the
    namespace's `speaker.suppressed` audit rows: each document, and each kind of row of a
    change (its own text, its review comments), counted once at its largest drop (a
    thread written again writes a row each time; a change's own text is written by its
    history row and its item row). A drop in a mirrored source's copy is filed under the
    mirror, so no namespace counts it. Where the request's label scope leaves rows of the
    namespace out, only the drops in a document its condition admits count
    (`_admitted_documents`), and the request's store figures are held back first: that
    statement reads documents and audit rows the caller is not served."""
    if not entry_ids:
        return {}
    params: dict[str, Any] = {"org": org, "ns": namespace, "ids": list(entry_ids)}
    scope = label_scope.without_shadows(await label_scope.scope(org, [namespace]))
    judged = ""
    if scope.leaves_out(namespace):
        await request_work.withhold_store_parts_under(org, scope)
        judged = _admitted_documents(scope, params)
    with sequential_reads():
        rows = await (ch or _default_client()).query_all(f"{_DROPPED}{judged} GROUP BY e", params)
    return {
        str(r["e"]): Dropped(int(r["turns"]), int(r["comments"]), int(r["documents"]), r["last"])
        for r in rows
    }


def _admitted_documents(scope: label_scope.LabelScope, params: dict[str, Any]) -> str:
    """' WHERE …' over `_DROPPED`'s drops, keeping the change-history rows, which are in no
    document, and the drops in a document of the namespace `scope`'s condition admits. An
    audit row carries no label, so the newest row of its document decides, a deleted one
    too, read at the addresses the entries' rows name; a purged document leaves no row, so
    its drops count for no such scope."""
    admitted = label_scope.namespaces_sql(scope, params, prefix="sd")
    return (
        " WHERE k != '' OR a IN (SELECT lower(hex(SHA256(source_uri))) FROM loom.documents"
        f" FINAL WHERE org = {{org:String}} AND {admitted} AND hex(SHA256(source_uri)) IN"
        f" (SELECT upper(JSONExtractString(subject, 'address_sha256')){_DROPS}))"
    )


async def delete_entries_by_namespace(
    org: str, namespace: str | Sequence[str], *, ch: _CHClient | None = None
) -> int:
    """A namespace erasure's step: every entry of the namespace, any state."""
    return await delete_scoped(TABLE, org=org, scope_where=NS_EQ, params={"ns": namespace}, ch=ch)


__all__ = [
    "TABLE",
    "Dropped",
    "active_count",
    "active_entries",
    "delete_entries_by_namespace",
    "dropped_counts",
    "entries_erased_whole_among",
    "entries_erased_whole_at",
    "entry",
    "entry_ids",
    "insert_entry",
    "mark_removed",
    "page",
    "remove_address",
]
