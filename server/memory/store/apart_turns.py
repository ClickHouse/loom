"""The turns a capture stored apart beside the facts it stored apart (`extract.handler._turns`),
as a declassification retires a fact's links to them (`retire_links`) and as a person
erasure that erases a fact deletes them (`derived_erasure.purge_turns`): the
evidence rows the links of the fact's versions name (`loom.memory_belief_sources`, by memory
id), and the raw-turn chunks that copy one of those turns (`loom.memory_chunk_sources`),
whichever fact a chunk names as its parent. A turn another fact of the capture links goes
too, and that fact keeps its links with no turn text. A capture stores its facts and turns
under one session, which binds the turns' reads and deletes to the session of each erased
fact. It stores its turns' evidence rows and chunks under one user, the call's
(`labels.attribution_of`), and each fact under its own, which differs when the fact's label
settles otherwise than the call's, as one that revises a person's kept row can. A chunk is
keyed by its session, its place in the write and its text's hash, so captures that chunk the
same text in one session write rows of one key, of which a merge keeps the last written: a
chunk delete is bound to the user of the evidence row of the turn it copies, which deletes
only the capture's own row. The chunks go before the evidence rows, here and in a session
erasure (`scopes.SESSION_SHADOW_ONLY_TABLES`); a turn whose row is gone binds its chunks to
the user of each fact that links it, the call's unless that fact's label settled otherwise,
so a census still counts a chunk stored after the purge. The reads decide what goes or
whether it is gone, so each is sequential.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from server.core.ch import decision_reads, sequential_reads
from server.core.ch_params import chunks as slices
from server.core.ch_params import chunks_multi, pair_widths
from server.core.ch_writes import batched_insert_settings
from server.core.datetimes import naive_utc_now_seconds, to_naive_utc
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.lineage import MemoryKey
from server.memory.store.conflict_resolver import under_erasure
from server.memory.store.redaction import CHUNKS_PURGE, Scrub

_EVIDENCE_PURGE = "DELETE FROM loom.memory_evidence"
_KEYS = "{keys:Array(Tuple(String, String, String, String, String))}"
_AT_KEYS = (
    f"org = {{org:String}} AND (namespace, agent, user_id, session_id, memory_key) IN {_KEYS}"
)
# The turns the links of each row's versions up to its bound name, in the shadow the row is
# in, each with the user the row is stored under. A link names its row's memory id, which
# the row's versions hold; the links read are those of the rows' keys.
_LINKED = f"""
    SELECT DISTINCT namespace, user_id, toString(evidence_id) AS eid
    FROM (
        SELECT namespace, user_id, memory_key, memory_id
        FROM (
            SELECT namespace, agent, user_id, session_id, memory_key, memory_id, version
            FROM loom.memory_versions WHERE {_AT_KEYS}
            UNION ALL
            SELECT namespace, agent, user_id, session_id, memory_key, memory_id, version
            FROM loom.memory WHERE {_AT_KEYS}
        )
        WHERE version <= arrayElement({{ends:Array(UInt64)}},
            indexOf({_KEYS}, (namespace, agent, user_id, session_id, memory_key)))
    ) AS v
    INNER JOIN (
        SELECT namespace, memory_key, memory_id, evidence_id
        FROM loom.memory_belief_sources
        WHERE org = {{org:String}}
          AND (namespace, memory_key) IN (SELECT k.1, k.5 FROM (SELECT arrayJoin({_KEYS}) AS k))
    ) AS l USING (namespace, memory_key, memory_id)
"""
# A shadow's chunks of the turns, each under the user its capture stored it under, and its
# evidence rows of the turns, in their sessions.
_CHUNKS_AT = (
    "org = {org:String} AND namespace = {ns:String}"
    " AND (session_id, chunk_index, content_sha256, user_id)"
    " IN {chunks:Array(Tuple(String, UInt32, FixedString(64), String))}"
)
_TURNS_AT = (
    "org = {org:String} AND namespace = {ns:String} AND session_id IN {sessions:Array(String)}"
    " AND evidence_id IN {eids:Array(UUID)}"
)
# The chunks that copy one of those turns, in the sessions of the rows, each with the turn
# it copies and the user that turn's evidence row is stored under, '' once it is gone.
_COPYING = f"""
    SELECT DISTINCT c.session_id AS session_id, c.chunk_index AS chunk_index,
        toString(c.content_sha256) AS sha, toString(c.evidence_id) AS eid, e.user_id AS user_id
    FROM (
        SELECT session_id, chunk_index, content_sha256, evidence_id
        FROM loom.memory_chunk_sources WHERE {_TURNS_AT}
    ) AS c
    LEFT JOIN (
        SELECT DISTINCT evidence_id, user_id FROM loom.memory_evidence WHERE {_TURNS_AT}
    ) AS e ON c.evidence_id = e.evidence_id
"""
# The live links of memories stored in a shadow, by key and id, each as its latest version
# holds it, with the time that version was written. Liveness is the latest version's:
# `argMax` skips NULL values, so `argMax(tombstoned_at, ...)` would read a link written
# again after its tombstone as gone, and no retirement would take it.
_LIVE_LINKS = """
    SELECT memory_key AS key, toString(memory_id) AS mid, toString(evidence_id) AS eid,
           argMax(support_type, created_at) AS support_type,
           argMax(char_start, created_at) AS char_start,
           argMax(char_end, created_at) AS char_end,
           max(created_at) AS at,
           argMax(tombstoned_at IS NULL, created_at) AS live
    FROM loom.memory_belief_sources
    WHERE org = {org:String} AND namespace = {ns:String}
      AND (memory_key, memory_id) IN {rows:Array(Tuple(String, UUID))}
    GROUP BY memory_key, memory_id, evidence_id
    HAVING live
"""
# Those of the links' evidence ids that name a turn stored in the shadow, in any version.
# A link carries neither the user nor the session its turn is stored under, so the read
# goes by the ids alone, through the `evidence_id_bloom` skip index.
_STORED_TURNS = """
    SELECT DISTINCT toString(evidence_id) AS eid
    FROM loom.memory_evidence
    WHERE org = {org:String} AND namespace = {ns:String} AND evidence_id IN {eids:Array(UUID)}
"""
# Those of the tombstones a retirement wrote that are still stored, each by (memory_key,
# memory_id, evidence_id, created_at, tombstoned_at).
_TOMBS_LEFT = """
    SELECT memory_key, toString(memory_id) AS mid, toString(evidence_id) AS eid, created_at
    FROM loom.memory_belief_sources
    WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NOT NULL
      AND (memory_key, memory_id, evidence_id, created_at, assumeNotNull(tombstoned_at))
          IN {tombs:Array(Tuple(String, UUID, UUID, DateTime, DateTime))}
"""


class Turns(NamedTuple):
    """The turns of the facts stored apart in one shadow: the facts' sessions, the evidence
    ids their links name and the chunks that copy those turns, (session_id, chunk_index,
    content_sha256, user_id) each, under the user of the turn's evidence row, else of each
    fact that links the turn."""

    sessions: list[str]
    evidence_ids: list[str]
    chunks: list[tuple[str, int, str, str]]


async def linked(
    org: str, ends: Sequence[tuple[MemoryKey, int]], *, ch: _CHClient | None = None
) -> dict[str, Turns]:
    """namespace -> the turns the links of each row of `ends` name, of its versions up to
    the version paired with its key; a shadow whose links name no turn is left out. One read
    of the links and one of each shadow's chunks, for as many rows as a parameter carries."""
    client = ch or _default_client()
    sessions: defaultdict[str, set[str]] = defaultdict(set)
    for (namespace, _agent, _user, session_id, _key), _through in ends:
        sessions[namespace].add(session_id)
    # namespace -> evidence id -> the users of the rows that link it
    users: defaultdict[str, defaultdict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    out: dict[str, Turns] = {}
    with sequential_reads():
        for part in chunks_multi(sorted(set(ends)), widths=pair_widths):
            params = {"org": org, "keys": [k for k, _ in part], "ends": [int(e) for _, e in part]}
            for r in await client.query_all(_LINKED, params):
                users[str(r["namespace"])][str(r["eid"])].add(str(r["user_id"]))
        for ns, by_turn in sorted(users.items()):
            at, evidence_ids = sorted(sessions[ns]), sorted(by_turn)
            params = {"org": org, "ns": ns, "sessions": at, "eids": evidence_ids}
            rows = await query_all_sliced(client, _COPYING, params, "eids")
            copying = {
                (str(r["session_id"]), int(r["chunk_index"]), str(r["sha"]), user)
                for r in rows
                for user in ((str(r["user_id"]),) if r["user_id"] else by_turn[str(r["eid"])])
            }
            out[ns] = Turns(at, evidence_ids, sorted(copying))
    return out


async def retire_links(
    org: str,
    shadow: str,
    memory_key: str,
    memory_id: str,
    *,
    only: Collection[str] | None = None,
    through: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Tombstone the live links of the memory `memory_id`, stored in `shadow` under
    `memory_key`, that name a turn stored in `shadow` (`retire_links_of`). With `only`,
    just the links to those evidence ids: a capture or repair that links the row retires
    its own links again when the row's head no longer stands for the version it linked
    (`evidence.unlink_moved`, `labels.stands_for`)."""
    await retire_links_of(org, shadow, [(memory_key, memory_id)], only=only, through=through, ch=ch)


async def retire_links_of(
    org: str,
    shadow: str,
    rows: Sequence[tuple[str, str]],
    *,
    only: Collection[str] | None = None,
    through: datetime | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Tombstone the live links of the memories `rows`, (memory_key, memory_id) each,
    stored in `shadow`, that name a turn stored in `shadow`: the turns a capture stored
    apart beside a row, under the label the row had then. A read judges such a turn by the
    label of the memory version whose link it follows, so a write that stores a row's id
    under a label that admits more readers retires them, before its insert and again once
    the insert is sent (`labels.links_retired`, `labels.retire_narrowed_links`). With
    `through`, a link whose latest version was written after it stays: the repair of a
    retirement that failed retires the links written before it, not a later capture's of
    a version that stands (`projection_failures.LINKS_RETIRE`). A link to a turn of the
    target, which every reader of the shadow reads, stays, and so does a consolidation's
    link to a source memory, which names no turn. Each tombstone is written above its
    link's latest version, in one waited insert; a person erasure still finds the turns
    through them (`linked` reads every version). One read of the links and one of their
    turns for as many rows as a parameter carries. The reads decide what readers are
    served, so they read with sequential consistency and the decision settings. Returns the
    tombstones written, which `restore_turn_links` takes back."""
    wanted = sorted({(str(key), str(mid)) for key, mid in rows})
    if not wanted:
        return []
    client = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": shadow, "rows": wanted}
    with sequential_reads(), decision_reads():
        links = await query_all_sliced(client, _LIVE_LINKS, params, "rows")
        if only is not None:
            links = [r for r in links if str(r["eid"]) in only]
        if through is not None:
            links = [r for r in links if to_naive_utc(r["at"]) <= through]
        eids = sorted({str(r["eid"]) for r in links})
        at = {"org": org, "ns": shadow, "eids": eids}
        found = await query_all_sliced(client, _STORED_TURNS, at, "eids")
    stored = {str(r["eid"]) for r in found}
    now = naive_utc_now_seconds()
    tombstones = [
        {
            "org": org,
            "namespace": shadow,
            "memory_key": str(r["key"]),
            "memory_id": str(r["mid"]),
            "evidence_id": str(r["eid"]),
            "support_type": str(r["support_type"]),
            "char_start": int(r["char_start"]),
            "char_end": int(r["char_end"]),
            # Above the link's latest version even within its second, so a read's argMax
            # and a merge keep the tombstone.
            "created_at": max(now, to_naive_utc(r["at"]) + timedelta(seconds=1)),
            "tombstoned_at": now,
        }
        for r in links
        if str(r["eid"]) in stored
    ]
    if tombstones:
        await client.insert(
            "loom.memory_belief_sources", tombstones, settings=batched_insert_settings()
        )
    return tombstones


async def restore_turn_links(
    org: str, shadow: str, retired: Sequence[Mapping[str, Any]], *, ch: _CHClient | None = None
) -> bool:
    """Make live again each link `retire_links_of` retired whose tombstone is still stored,
    `retired` being the tombstones it returned: a rollback batch whose write landed nothing
    leaves its memories' heads as they were, which served those links. A link an erasure
    deleted since is not written again, where no census would find it. Nothing is written
    while an erasure of the org is queued, running or due a retry (`under_erasure`, read
    right before the insert, as the link repair reads it): its delete of the links does not
    reach a part inserted after it started, and a user erasure's census counts them by the
    user's keys, which it deletes next, so the links stay retired. Each is written live a
    second above its tombstone, the latest row the readers take
    (`named_memories.latest_links_sql`) and the one a merge keeps; a link another write
    retired or linked again since keeps that write's later row. One read of the tombstones,
    a slice at a time, with sequential consistency and the decision settings, the erasure
    read, and one waited insert. Returns whether it wrote the links."""
    tombs = [
        (
            str(r["memory_key"]),
            str(r["memory_id"]),
            str(r["evidence_id"]),
            to_naive_utc(r["created_at"]),
            to_naive_utc(r["tombstoned_at"]),
        )
        for r in retired
    ]
    if not tombs:
        return False
    client = ch or _default_client()
    params: dict[str, Any] = {"org": org, "ns": shadow, "tombs": tombs}
    with sequential_reads(), decision_reads():
        found = await query_all_sliced(client, _TOMBS_LEFT, params, "tombs")
    left = {
        (str(r["memory_key"]), str(r["mid"]), str(r["eid"]), to_naive_utc(r["created_at"]))
        for r in found
    }
    live = [
        {**r, "created_at": t[3] + timedelta(seconds=1), "tombstoned_at": None}
        for r, t in zip(retired, tombs, strict=True)
        if t[:4] in left
    ]
    if not live or await under_erasure(org, ch=client):
        return False
    await client.insert("loom.memory_belief_sources", live, settings=batched_insert_settings())
    return True


def scrubs(org: str, found: Mapping[str, Turns]) -> list[Scrub]:
    """The deletes of the turns `found` in each shadow, chunks first, a slice of them as a
    parameter carries to each, each with its count; none for no turn. A chunk delete asks
    for the purge of its shadow's chunk index copies (`redaction.run_scrubs`)."""
    out: list[Scrub] = []
    for ns, turns in sorted(found.items()):
        at: dict[str, Any] = {"org": org, "ns": ns}
        out += [
            Scrub("loom.memory_chunks", CHUNKS_PURGE, _CHUNKS_AT, at | {"chunks": part})
            for part in slices(turns.chunks)
        ]
        at |= {"sessions": turns.sessions}
        out += [
            Scrub("loom.memory_evidence", _EVIDENCE_PURGE, _TURNS_AT, at | {"eids": part})
            for part in slices(turns.evidence_ids)
        ]
    return out


__all__ = ["Turns", "linked", "restore_turn_links", "retire_links", "retire_links_of", "scrubs"]
