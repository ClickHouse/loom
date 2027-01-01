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
chunk delete is bound to the agent of its link to the turn it copies and the user of that
turn's evidence row, which deletes only the capture's own row. The chunks go before the
evidence rows, here and in a session erasure (`scopes.SESSION_SHADOW_ONLY_TABLES`); a turn
whose row is gone binds its chunks to the user of each fact that links it, the call's
unless that fact's label settled otherwise, so a census still counts a chunk stored after
the purge. The evidence links held for retry name turns too (`held_turns`). The reads
decide what goes or whether it is gone, so each is sequential.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, NamedTuple

from server.core.ch import sequential_reads
from server.core.ch_params import FIELD_BYTES, chunks_multi, pair_widths, rendered_width
from server.core.ch_params import chunks as slices
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.lineage import MemoryKey
from server.memory.store.redaction import CHUNKS_PURGE, Scrub

_EVIDENCE_PURGE = "DELETE FROM loom.memory_evidence"
_KEYS = "{keys:Array(Tuple(String, String, String, String, String))}"
_AT_KEYS = (
    f"org = {{org:String}} AND (namespace, agent, user_id, session_id, memory_key) IN {_KEYS}"
)
# The turns the links of each row's versions up to its bound name, in the shadow the row is
# in, each with the session and the user the row is stored under. A link names its row's
# memory id, which the row's versions hold; the links read are those of the rows' keys.
_LINKED = f"""
    SELECT DISTINCT namespace, session_id, user_id, toString(evidence_id) AS eid
    FROM (
        SELECT namespace, session_id, user_id, memory_key, memory_id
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
# A shadow's chunks of the turns, each under the agent and the user its capture stored it
# under, and its evidence rows of the turns, in their sessions.
_CHUNKS_AT = (
    "org = {org:String} AND namespace = {ns:String}"
    " AND (session_id, chunk_index, content_sha256, agent, user_id)"
    " IN {chunks:Array(Tuple(String, UInt32, FixedString(64), String, String))}"
)
_TURNS_AT = (
    "org = {org:String} AND namespace = {ns:String} AND session_id IN {sessions:Array(String)}"
    " AND (session_id, evidence_id) IN {turns:Array(Tuple(String, UUID))}"
)
# The chunks that copy one of those turns, in the sessions of the rows, each with the turn
# it copies, the agent of its link to it and the user that turn's evidence row is stored
# under, '' once it is gone.
_COPYING = f"""
    SELECT DISTINCT c.session_id AS session_id, c.chunk_index AS chunk_index,
        toString(c.content_sha256) AS sha, toString(c.evidence_id) AS eid, c.agent AS agent,
        e.user_id AS user_id
    FROM (
        SELECT session_id, chunk_index, content_sha256, evidence_id, agent
        FROM loom.memory_chunk_sources WHERE {_TURNS_AT}
    ) AS c
    LEFT JOIN (
        SELECT DISTINCT evidence_id, user_id FROM loom.memory_evidence WHERE {_TURNS_AT}
    ) AS e ON c.evidence_id = e.evidence_id
"""

# The turns the active failures of the evidence links in the namespaces and projections
# `{held}` name, every one, each with the failure's projection and the memory ids it names:
# a failure records its payload as JSON.
_HELD_TURNS = """
    SELECT eid, projection, JSONExtract(payload, 'memory_ids', 'Array(String)') AS ids
    FROM loom.memory_projection_failures
    ARRAY JOIN JSONExtract(payload, 'evidence_ids', 'Array(String)') AS eid
    WHERE org = {org:String} AND (namespace, projection) IN {held:Array(Tuple(String, String))}
      AND status = 'active'
"""


class Turns(NamedTuple):
    """The turns of the facts stored apart in one shadow: each (session, evidence id) the
    facts' links name, and the chunks that copy those turns, (session_id, chunk_index,
    content_sha256, agent, user_id) each, under the agent of the chunk's link to the turn
    and the user of the turn's evidence row, else of each fact that links the turn."""

    turns: list[tuple[str, str]]
    chunks: list[tuple[str, int, str, str, str]]


def _turn_widths(turn: tuple[str, str]) -> tuple[int, int]:
    """The bytes a (session, evidence id) adds to `sessions` and to `turns` of `_TURNS_AT`."""
    return rendered_width(turn[0]), rendered_width(turn)


def _turn_slices(turns: Sequence[tuple[str, str]]) -> list[dict[str, Any]]:
    """The `sessions` and `turns` of `_TURNS_AT` for each slice of `turns` the two
    parameters carry together, its sessions bound with its turns."""
    return [
        {"sessions": sorted({session for session, _ in part}), "turns": part}
        for part in chunks_multi(turns, widths=_turn_widths, limit=FIELD_BYTES)
    ]


async def linked(
    org: str, ends: Sequence[tuple[MemoryKey, int]], *, ch: _CHClient | None = None
) -> dict[str, Turns]:
    """namespace -> the turns the links of each row of `ends` name, of its versions up to
    the version paired with its key; a shadow whose links name no turn is left out. One read
    of the links and one of each shadow's chunks, for as many rows as a parameter carries."""
    client = ch or _default_client()
    # namespace -> evidence id -> the (session, user) of the rows that link it
    named: defaultdict[str, defaultdict[str, set[tuple[str, str]]]] = defaultdict(
        lambda: defaultdict(set)
    )
    with sequential_reads():
        for part in chunks_multi(sorted(set(ends)), widths=pair_widths):
            params = {"org": org, "keys": [k for k, _ in part], "ends": [int(e) for _, e in part]}
            for r in await client.query_all(_LINKED, params):
                turn = (str(r["session_id"]), str(r["user_id"]))
                named[str(r["namespace"])][str(r["eid"])].add(turn)
    return {ns: await copied(org, ns, by_turn, ch=client) for ns, by_turn in sorted(named.items())}


async def copied(
    org: str,
    namespace: str,
    named: Mapping[str, Iterable[tuple[str, str]]],
    *,
    ch: _CHClient | None = None,
) -> Turns:
    """The turns of the shadow `namespace` that `named` names (evidence id -> the session
    and user of each row that names it), with the chunks that copy them: each under the
    agent of its link to the turn and the user of the turn's evidence row, else under each
    user of the rows that name the turn.
    One read a slice of the turns, their sessions bound with them, sequential."""
    users: dict[str, set[str]] = {}
    pairs: set[tuple[str, str]] = set()
    for eid, naming in named.items():
        for session, user in naming:
            users.setdefault(eid, set()).add(user)
            pairs.add((session, eid))
    turns = sorted(pairs)
    client = ch or _default_client()
    copies: list[Any] = []
    with sequential_reads():
        for part in _turn_slices(turns):
            copies += await client.query_all(_COPYING, {"org": org, "ns": namespace, **part})
    copying = {
        (str(r["session_id"]), int(r["chunk_index"]), str(r["sha"]), str(r["agent"]), user)
        for r in copies
        for user in ((str(r["user_id"]),) if r["user_id"] else users[str(r["eid"])])
    }
    return Turns(turns, sorted(copying))


async def held_turns(
    org: str, held: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> list[Any]:
    """The evidence ids the active failures of each (namespace, projection) of `held` name,
    a row a failure and turn with the failure's `projection` and the memory `ids` it names,
    every failure read from `loom.memory_projection_failures`, sequentially consistent: a
    failure resolved since may still read as active. Under the Postgres authority its
    jobs answer instead (`pg_projection_repairs.held_turns`)."""
    with sequential_reads():
        params = {"org": org, "held": list(held)}
        return list(await (ch or _default_client()).query_all(_HELD_TURNS, params))


def scrubs(
    org: str,
    found: Mapping[str, Turns],
    *,
    reached: tuple[str, Mapping[str, Any]] | None = None,
) -> list[Scrub]:
    """The deletes of the turns `found` in each shadow, chunks first, a slice of them as a
    parameter carries to each, each with its count; none for no turn. A chunk delete asks
    for the purge of its shadow's chunk index copies (`redaction.run_scrubs`). `reached`, a
    condition on a chunk with its parameters, keeps the chunks that meet it, which their
    caller takes itself."""
    out: list[Scrub] = []
    chunks_at = _CHUNKS_AT if reached is None else f"{_CHUNKS_AT} AND NOT ({reached[0]})"
    for ns, turns in sorted(found.items()):
        at: dict[str, Any] = {"org": org, "ns": ns}
        reached_params = dict(reached[1]) if reached is not None else {}
        out += [
            Scrub(
                "loom.memory_chunks",
                CHUNKS_PURGE,
                chunks_at,
                reached_params | at | {"chunks": part},
            )
            for part in slices(turns.chunks, limit=FIELD_BYTES)
        ]
        out += [
            Scrub("loom.memory_evidence", _EVIDENCE_PURGE, _TURNS_AT, at | part)
            for part in _turn_slices(turns.turns)
        ]
    return out


__all__ = ["Turns", "copied", "held_turns", "linked", "scrubs"]
