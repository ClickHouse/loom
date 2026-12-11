"""The integrity census: invariants of the stored data that read 0 unless a write path or a
repair is broken, and the embed backlog (docs/operations/monitoring.md, "Integrity
invariants").

The census walks every org on the process that holds the census lease, one bounded step per
`otel_invariants_step_s`. In an org it first reads the memory keys, one slice of
`repair_slice_rows` keys a step (the repair walks' slice bound), then the namespaces, a
range of `otel_invariants_namespaces_per_step` registered namespaces a step. Every statement
fixes the org and bounds its key or namespace range, so a step costs what its range holds,
not what the deployment holds. A new walk starts once `otel_invariants_probe_s` has passed
since the last one started.

The walk is kept in `loom.worker_status` under WORKER, one row a step: where it stands, the
running totals of the walk in progress and the totals and duration of the last finished
walk. A restart, a deploy or a lease move goes on from the last row. The row never names a
user, session or memory key, which would outlive an erasure of that user: a resumed walk
finds its key again as its agent's `passed`-th, as the repair walks do.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from server.observability.instance import stamps
from server.observability.state_inputs import SliceKey, state_inputs
from server.settings import settings

log = logging.getLogger(__name__)

WORKER = "integrity_census"

# Read from the memory slices: per memory identity, so a slice holds every row of the
# identities it covers on both tables.
SLICE_COUNTS = (
    "embed_pending",
    "divergent_entities",
    "orphan_vectors",
    "dim0_with_vector",
    "tombstone_status_drift",
    "active_past_valid_to",
    "high_with_embedding",
)
# Read from the namespace pass: per namespace.
NAMESPACE_COUNTS = ("live_ns_unregistered", "live_rows_unregistered", "orphan_graph_namespaces")
COUNTS = SLICE_COUNTS + NAMESPACE_COUNTS

# Parallel FINAL splits intersecting part ranges into layers and reads the granules at
# every layer boundary again: 1.3-1.5x the rows on unmerged parts, measured. Off, a FINAL
# reads each row once; the result is the same, the read is only less parallel.
FINAL_SINGLE_PASS = "split_intersecting_parts_ranges_into_layers_final = 0"

# The census's next org: the least org above {after} that holds memory, vectors or entity
# edges, with no admission or filter, so a suspended org and an org whose memory is all
# erased while its vectors or edges remain are walked too. Each arm reads one key.
NEXT_ORG_SQL = """
SELECT org FROM (
    (SELECT org FROM loom.memory WHERE org > {after:String} ORDER BY org LIMIT 1)
    UNION ALL
    (SELECT org FROM loom.memory_embeddings WHERE org > {after:String} ORDER BY org LIMIT 1)
    UNION ALL
    (SELECT org FROM loom.entity_edges WHERE org > {after:String} ORDER BY org LIMIT 1)
)
ORDER BY org LIMIT 1
"""


def slice_sql(where: str) -> str:
    """The counts of one slice of an org's memory keys, `where` its key range on both
    tables (` AND org = ... AND ...`).

    The rows are grouped by the full tenancy identity (org, namespace, agent, user_id,
    session_id, memory_key): the same memory_key under two agents, users or sessions is
    two memories. loom.memory_embeddings sorts scope and model between the session and the
    memory key, so the range prunes its index by the five-column prefix and filters the
    rest. The per-invariant statements the CLIs run (`integrity-repair`,
    `erasure-re-verify`) are their own, and an integration test holds a finished walk's
    totals equal to them.
    """
    return f"""
        SELECT
            -- Memories that search should find and cannot: live rows of an embedded
            -- type and sensitivity (the memory plane's `is_embedded`) with no live
            -- vector, whether an `embedding_dim = 0` row waits or no embedding row
            -- exists. Episodic, profile and `high` rows never get a vector.
            sum(pending) AS embed_pending,
            -- INVARIANTS, not levels: 0 is the only right reading for every one below.
            -- A live vector whose sorted entities differ from its live memory's.
            sum(div) AS divergent_entities,
            -- A live vector whose memory is gone: a search hit that resolves to nothing.
            sum(orphan_vec) AS orphan_vectors,
            -- A live vector row with `embedding_dim = 0` and a vector (never returned); a
            -- tombstoned memory whose status is not `tombstoned`; an active memory past
            -- its own `valid_to`; a live `high` memory with a live embedding row.
            sum(dim0_vec) AS dim0_with_vector,
            sum(drift) AS tombstone_status_drift,
            sum(past) AS active_past_valid_to,
            sum(high_emb) AS high_with_embedding
        FROM (
            SELECT org, namespace, agent, user_id, session_id, memory_key,
                   sum(is_m AND live) AS m_live,
                   sum(is_m AND NOT live AND st != 'tombstoned') AS drift,
                   sum(is_m AND live AND st = 'active' AND valid_to IS NOT NULL
                       AND assumeNotNull(valid_to) < now()) AS past,
                   sum(is_e AND dim > 0) AS e_vec,
                   sum(is_e AND dim = 0 AND vlen > 0) AS dim0_vec,
                   if(m_live > 0,
                      arrayCount(x -> x != anyIf(ents, is_m), groupArrayIf(ents, is_e)),
                      0) AS div,
                   if(m_live = 0, e_vec, 0) AS orphan_vec,
                   if(e_vec = 0, sum(is_m AND live AND embeds), 0) AS pending,
                   if(m_live > 0 AND maxIf(high, is_m) = 1, countIf(is_e), 0) AS high_emb
            FROM (
                -- Every memory row after FINAL (the drift count reads the tombstoned
                -- ones) and the live vector rows. `entities` is an unordered set: both
                -- sides arraySort()ed. `embedding.size0` is length(embedding) without
                -- reading the vectors.
                SELECT org, namespace, agent, user_id, session_id, memory_key,
                       1 AS is_m, 0 AS is_e,
                       tombstoned_at IS NULL AS live, toString(status) AS st,
                       valid_to, sensitivity = 'high' AS high,
                       memory_type NOT IN {{unembedded:Array(String)}}
                           AND sensitivity != 'high' AS embeds,
                       arraySort(entities) AS ents, 0 AS dim, 0 AS vlen
                FROM loom.memory FINAL
                WHERE 1{where}
                UNION ALL
                SELECT org, namespace, agent, user_id, session_id, memory_key,
                       0, 1, 1, '', NULL, 0, 0, arraySort(entities),
                       embedding_dim, embedding.size0
                FROM loom.memory_embeddings FINAL
                WHERE tombstoned_at IS NULL{where}
            )
            GROUP BY org, namespace, agent, user_id, session_id, memory_key
        )
        SETTINGS {FINAL_SINGLE_PASS}
    """


def namespace_end_sql(namespaces: str) -> str:
    """The `{n}`-th registered namespace of an org above the pass's cursor (`namespaces`:
    ` AND namespace > ...` or nothing) and the one after it: one row when the `{n}`-th is
    the org's last, none when the org has fewer, so the step runs to the org's end.

    The registry bounds the ranges. A namespace of memory or entity edges with no registry
    row falls in the range that spans it. Enumerating loom.memory or loom.entity_edges
    instead would read the rest of the org at every step: ClickHouse does not stop a
    DISTINCT read early (11 namespaces read 180,000 of 200,000 rows, measured)."""
    return f"""
SELECT DISTINCT namespace FROM loom.namespaces
WHERE org = {{org:String}}{namespaces}
ORDER BY namespace LIMIT 2 OFFSET {{skip:UInt32}}
"""


def namespace_sql(namespaces: str) -> str:
    """The namespace counts of one range of an org's namespaces (`namespaces`: its bounds,
    ` AND namespace > ... AND namespace <= ...`): live memory with no registry row, and
    namespaces holding entity edges with neither live memory nor live chunks. Only the
    namespaces of the range that hold edges are looked for in loom.chunks."""
    live_chunk_sql = state_inputs().live_chunk_sql
    scope = f"org = {{org:String}}{namespaces}"
    return f"""
        SELECT
            -- Registry census: live memory in a namespace with no loom.namespaces row.
            countIf(m.live_rows > 0 AND r.registered = 0) AS live_ns_unregistered,
            sumIf(m.live_rows, r.registered = 0) AS live_rows_unregistered,
            -- Erasure residue: a namespace with graph rows and neither live memory nor
            -- live chunks.
            countIf(g.has_graph = 1 AND m.live_rows = 0 AND c.has_chunks = 0)
                AS orphan_graph_namespaces
        FROM (
            SELECT namespace, countIf(tombstoned_at IS NULL) AS live_rows
            FROM loom.memory FINAL WHERE {scope}
            GROUP BY namespace
        ) AS m
        FULL OUTER JOIN (
            SELECT namespace, 1 AS has_graph FROM loom.entity_edges WHERE {scope}
            GROUP BY namespace
        ) AS g USING (namespace)
        LEFT JOIN (
            SELECT namespace, 1 AS registered FROM loom.namespaces WHERE {scope}
            GROUP BY namespace
        ) AS r USING (namespace)
        LEFT JOIN (
            SELECT namespace, 1 AS has_chunks FROM loom.chunks
            WHERE {scope} AND {live_chunk_sql}
              AND namespace IN (SELECT namespace FROM loom.entity_edges WHERE {scope})
            GROUP BY namespace
        ) AS c USING (namespace)
        SETTINGS join_use_nulls = 0, {FINAL_SINGLE_PASS}
    """


# The walk's state, the newest row of WORKER whichever process wrote it.
STATE_SQL = f"""
SELECT argMax(detail, version) FROM loom.worker_status WHERE worker = '{WORKER}'
"""


@dataclass
class Walk:
    """Where the walk that began at `started` (Unix seconds) stands. In `org`, the memory
    slices run until `namespaces`, then the namespace pass; `org` None once the walk
    ended. `agent` is the namespace and agent of the last memory key read (None: none of
    the org's yet) and `passed` counts the agent's keys up to it; `after` is the last
    namespace the pass read (None: none yet). `totals` sums the walk so far; `last` and
    `last_seconds` are the totals and the duration of the last finished walk."""

    started: int
    org: str | None = None
    agent: tuple[str, str] | None = None
    passed: int = 0
    namespaces: bool = False
    after: str | None = None
    totals: dict[str, int] = field(default_factory=dict)
    last: dict[str, int] | None = None
    last_seconds: int | None = None


def _text(walk: Walk) -> str:
    return json.dumps(asdict(walk), ensure_ascii=False, separators=(",", ":"))


def _parse(text: str) -> Walk | None:
    """The walk `text` holds; None for no walk, or a text `_text` did not write."""
    if not text:
        return None
    try:
        walk = Walk(**json.loads(text))
        if walk.agent is not None:
            namespace, agent = walk.agent
            walk.agent = (str(namespace), str(agent))
        return walk
    except (ValueError, TypeError) as e:
        log.warning("integrity census: walk state not readable (%s); a new walk starts", e)
        return None


@dataclass
class _Held:
    """What this process last wrote, with the exact memory key it reached, which the row
    does not hold; and when it last took a step."""

    text: str | None = None
    key: SliceKey | None = None
    stepped_at: float = 0.0
    walk: Walk | None = None


_HELD = _Held()


def forget() -> None:
    """Drop what this process holds of the walk: it no longer holds the census lease."""
    global _HELD
    _HELD = _Held()


def _key(row: Any) -> SliceKey:
    namespace, agent, user_id, session_id, memory_key = (str(v) for v in row)
    return (namespace, agent, user_id, session_id, memory_key)


def _first_row(client: Any, sql: str, params: dict[str, Any]) -> Any:
    rows = client.query(sql, parameters=params).result_rows
    return rows[0] if rows else None


def _next_org(client: Any, after: str) -> str | None:
    row = _first_row(client, NEXT_ORG_SQL, {"after": after})
    return str(row[0]) if row else None


def _add(walk: Walk, names: tuple[str, ...], row: Any) -> None:
    for name, value in zip(names, row, strict=True):
        walk.totals[name] = walk.totals.get(name, 0) + int(value or 0)


def _finish(walk: Walk, now: int) -> None:
    walk.last = {name: walk.totals.get(name, 0) for name in COUNTS}
    walk.last_seconds = max(now - walk.started, 0)
    walk.totals, walk.org, walk.agent, walk.passed = {}, None, None, 0
    walk.namespaces, walk.after = False, None


def _resume_key(client: Any, walk: Walk, text: str) -> SliceKey | None:
    """The memory key the walk's next slice starts after. This process's own key when the
    row is the one it wrote; else the agent's `passed`-th key, or the agent's start when
    the agent has fewer keys now."""
    if walk.agent is None:
        return None
    if text == _HELD.text:
        return _HELD.key
    org = str(walk.org)
    namespace, agent = walk.agent
    if walk.passed > 0:
        params = {"org": org, "ns": namespace, "agent": agent, "skip": walk.passed - 1}
        row = _first_row(client, state_inputs().memory_key_slices.AGENT_KEY_AT_SQL, params)
        if row is not None:
            return _key(row)
    walk.passed = 0
    return (namespace, agent, "", "", "")


def _memory_step(client: Any, walk: Walk, text: str) -> SliceKey | None:
    """Read the org's next slice of memory keys; returns the last key it read, None once
    the org's last slice is read and its namespace pass is next."""
    slices = state_inputs().memory_key_slices
    org = str(walk.org)
    after = _resume_key(client, walk, text)
    params: dict[str, Any] = {}
    row = _first_row(
        client, slices.slice_end_sql(org, after, settings.repair_slice_rows, params), params
    )
    upto = _key(row) if row is not None else None
    params = {"unembedded": list(state_inputs().unembedded_memory_types)}
    where = slices.range_where(org, after, upto, params)
    _add(walk, SLICE_COUNTS, client.query(slice_sql(where), parameters=params).result_rows[0])
    if upto is None:
        walk.agent, walk.passed, walk.namespaces = None, 0, True
        return None
    params = {}
    row = _first_row(client, slices.agent_keys_through_sql(org, after, upto, params), params)
    passed = int(row[0]) if row is not None else 0
    if after is not None and after[:2] == upto[:2]:
        passed += walk.passed
    walk.agent, walk.passed = (upto[0], upto[1]), passed
    return upto


def _namespace_step(client: Any, walk: Walk, now: int) -> None:
    """Read the counts of the org's next namespaces; past its last, move to the next org,
    or end the walk."""
    org = str(walk.org)
    n = settings.otel_invariants_namespaces_per_step
    params: dict[str, Any] = {"org": org, "skip": n - 1}
    namespaces = ""
    if walk.after is not None:
        namespaces, params["after"] = " AND namespace > {after:String}", walk.after
    found = client.query(namespace_end_sql(namespaces), parameters=params).result_rows
    # The org's namespaces go on past this step only when an (n + 1)-th follows.
    end = str(found[0][0]) if len(found) == 2 else None
    if end is not None:
        namespaces, params["end"] = namespaces + " AND namespace <= {end:String}", end
    _add(
        walk,
        NAMESPACE_COUNTS,
        client.query(namespace_sql(namespaces), parameters=params).result_rows[0],
    )
    if end is not None:
        walk.after = end
        return
    walk.org = _next_org(client, org)
    walk.namespaces, walk.after = False, None
    if walk.org is None:
        _finish(walk, now)


# One row a step. Its times and version are the server's clock: the gauges' client does
# not go through ch.py, and would read a naive datetime as the host's local time.
STORE_SQL = f"""
INSERT INTO loom.worker_status (pass_id, worker, instance_label, process, build_commit,
                                pass_started, pass_finished, status, interval_s, detail,
                                version)
SELECT generateUUIDv4(), '{WORKER}', {{instance_label:String}}, {{instance:String}},
       {{build_commit:String}}, now64(3), now64(3), 'ok', {{interval_s:Float32}},
       {{detail:String}}, toUInt64(toUnixTimestamp64Nano(now64(9)))
"""


def _store(client: Any, walk: Walk, key: SliceKey | None) -> None:
    text = _text(walk)
    params = {**stamps(), "interval_s": settings.otel_invariants_step_s, "detail": text}
    client.command(STORE_SQL, parameters=params)
    _HELD.text, _HELD.key, _HELD.walk = text, key, walk


def step(client: Any) -> Walk | None:
    """Take the walk's next step, from the newest stored state, and store where it stands;
    start a new walk once the last one started `otel_invariants_probe_s` ago. Returns the
    walk, None while there has never been one."""
    row = _first_row(client, STATE_SQL, {})
    text = str(row[0]) if row is not None and row[0] else ""
    walk = _parse(text)
    now = int(time.time())
    if walk is None or walk.org is None:
        if walk is not None and now - walk.started < settings.otel_invariants_probe_s:
            _HELD.walk = walk
            return walk
        last = walk or Walk(started=now)
        walk = Walk(started=now, last=last.last, last_seconds=last.last_seconds)
        walk.org = _next_org(client, "")
        if walk.org is None:
            _finish(walk, now)
            _store(client, walk, None)
            return walk
    key = None
    if walk.namespaces:
        _namespace_step(client, walk, now)
    else:
        key = _memory_step(client, walk, text)
    _store(client, walk, key)
    return walk


def step_when_due(client: Any) -> Walk | None:
    """The walk as this process last saw it, after a step when `otel_invariants_step_s`
    has passed since its last one. A failed step keeps that walk: the next refresh tries
    again."""
    now_m = time.monotonic()
    if _HELD.stepped_at and now_m - _HELD.stepped_at < settings.otel_invariants_step_s:
        return _HELD.walk
    ended = _HELD.walk
    if ended is not None and ended.org is None:
        if time.time() - ended.started < settings.otel_invariants_probe_s:
            return ended  # the next walk is not due: no read until it is
    _HELD.stepped_at = now_m
    try:
        return step(client)
    except Exception as e:  # noqa: BLE001 — a failed census step must not drop the fast readings
        log.warning("integrity census: step failed (%s: %s)", type(e).__name__, str(e)[:200])
        return _HELD.walk


def readings(walk: Walk | None) -> dict[str, int]:
    """The gauges' readings. Each invariant reads the greater of the last walk's total and
    the running one, so a breach shows on the step that finds it; the embed backlog drains,
    so it reads the last walk's. Before the first walk finishes, a count reads only once it
    is above 0: never a 0 the census has not read."""
    if walk is None:
        return {}
    out: dict[str, int] = {}
    for name in COUNTS:
        running = walk.totals.get(name, 0)
        if walk.last is None:
            if running > 0:
                out[name] = running
        elif name == "embed_pending":
            out[name] = walk.last.get(name, 0)
        else:
            out[name] = max(walk.last.get(name, 0), running)
    if walk.last_seconds is not None:
        out["census_walk_seconds"] = walk.last_seconds
    return out
