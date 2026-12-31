"""The turns a capture stored apart beside the facts it stored apart (`extract.handler._turns`),
as a person erasure that erases a fact deletes them (`derived_erasure.purge_turns`), and a
label namespace's erasure those the rows it takes name (`derived_erasure.shadow_turns`): the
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
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NamedTuple

from server.core.ch import sequential_reads
from server.core.ch_params import chunks as slices
from server.core.ch_params import chunks_multi, pair_widths
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.memory.domain.lineage import MemoryKey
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
    with sequential_reads():
        for part in chunks_multi(sorted(set(ends)), widths=pair_widths):
            params = {"org": org, "keys": [k for k, _ in part], "ends": [int(e) for _, e in part]}
            for r in await client.query_all(_LINKED, params):
                users[str(r["namespace"])][str(r["eid"])].add(str(r["user_id"]))
    return {
        ns: await copied(org, ns, sessions[ns], by_turn, ch=client)
        for ns, by_turn in sorted(users.items())
    }


async def copied(
    org: str,
    namespace: str,
    sessions: Iterable[str],
    users: Mapping[str, Iterable[str]],
    *,
    ch: _CHClient | None = None,
) -> Turns:
    """The turns of the shadow `namespace` that `users` names (evidence id -> the users of
    the rows that name it), in `sessions`, with the chunks that copy them: each under the
    user of its turn's evidence row, else under each of the turn's `users`. One read, a
    slice of the turns at a time, sequential."""
    at, evidence_ids = sorted(set(sessions)), sorted(users)
    params = {"org": org, "ns": namespace, "sessions": at, "eids": evidence_ids}
    with sequential_reads():
        rows = await query_all_sliced(ch or _default_client(), _COPYING, params, "eids")
    copying = {
        (str(r["session_id"]), int(r["chunk_index"]), str(r["sha"]), user)
        for r in rows
        for user in ((str(r["user_id"]),) if r["user_id"] else users[str(r["eid"])])
    }
    return Turns(at, evidence_ids, sorted(copying))


def scrubs(
    org: str, found: Mapping[str, Turns], *, left: tuple[str, Mapping[str, Any]] | None = None
) -> list[Scrub]:
    """The deletes of the turns `found` in each shadow, chunks first, a slice of them as a
    parameter carries to each, each with its count; none for no turn. A chunk delete asks
    for the purge of its shadow's chunk index copies (`redaction.run_scrubs`). `left`, a
    condition on a chunk with its parameters, keeps the chunks that meet it."""
    out: list[Scrub] = []
    chunks_at = _CHUNKS_AT if left is None else f"{_CHUNKS_AT} AND NOT ({left[0]})"
    for ns, turns in sorted(found.items()):
        at: dict[str, Any] = {"org": org, "ns": ns}
        kept = dict(left[1]) if left is not None else {}
        out += [
            Scrub("loom.memory_chunks", CHUNKS_PURGE, chunks_at, kept | at | {"chunks": part})
            for part in slices(turns.chunks)
        ]
        at |= {"sessions": turns.sessions}
        out += [
            Scrub("loom.memory_evidence", _EVIDENCE_PURGE, _TURNS_AT, at | {"eids": part})
            for part in slices(turns.evidence_ids)
        ]
    return out


__all__ = ["Turns", "copied", "linked", "scrubs"]
