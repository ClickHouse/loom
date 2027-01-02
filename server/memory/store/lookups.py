"""Targeted finders behind memory.ask's injections: exact identifiers over
facts and chunks, session dates, key facets, key prefixes and content terms.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Any

from server.core import label_scope, pg, request_work
from server.core.ch import decision_reads
from server.core.repo_base import _CHClient, _default_client, _Reads, query_all_sliced
from server.memory.domain import probation
from server.memory.domain.search_sql import EMBEDDINGS, run_bound, user_session_bounds
from server.memory.domain.search_types import split_chunk_key
from server.memory.domain.set_chunk_session import CAPTURE_SOURCE, set_chunk_session_id
from server.memory.store.sql import _SEQUENTIAL, read_your_writes_enabled

if TYPE_CHECKING:
    from server.memory.store.pg_memory import Writer

# --- The cosine-ordered fact read reaches the vector through a keyed re-read ---
#
# The identifier reads order their matches by cosine to the question, and
# the `position()` OR-list that selects them is not a sorting-key predicate,
# so as one plain FINAL statement ClickHouse never moves it ahead of the 6 KB
# `embedding` column: every granule of the namespace is materialised before
# the filter runs (on a large tenant, 384 MB per fact read for eight rows).
#
# Facts: an identity subquery (no FINAL, text and sorting-key columns only)
# feeds a keyed FINAL re-read with the same predicate, the cosine order and
# the LIMIT; `optimize_move_to_prewhere_if_final = 1` moves the identity IN
# (sorting-key columns only) ahead of the vector (379 -> 14 MB per read). Exact
# by construction: the subquery sees every version, so an identity whose
# current version matches is always in it; the outer read re-applies the
# predicate under FINAL, so a superseded version cannot resurrect and a stale
# match drops. The length and recency orders never read `embedding` and stay
# one plain statement.
# Chunks: the read has no FINAL, and without FINAL the planner already moves
# the whole predicate, position() included, ahead of the vector; its bytes
# are the vector of the granules that hold a match (a hand-written PREWHERE
# reads identical bytes in the same time).


def _fact_identifier_one_trip_sql(where_sql: str, order: str) -> str:
    """The cosine-ordered fact read: the identity pass is the subquery of the
    keyed FINAL re-read (see the note at the top of this module). The
    restriction names the whole sorting key in key order (a partial tuple
    breaks the prefix and the primary index cannot prune); skip indexes are
    off because this is a primary-key read."""
    return f"""
        SELECT namespace, agent, user_id, session_id, memory_key, memory_type,
               content_excerpt,
               toString(created_at) AS created_at,
               toString(valid_at) AS valid_at, version, source_class, verified,
               label_set_id, reach_removed
        FROM loom.memory_embeddings FINAL
        WHERE {where_sql}
          AND (org, namespace, agent, user_id, session_id, scope, embedding_model, memory_key)
              IN (
                  SELECT DISTINCT org, namespace, agent, user_id, session_id,
                         scope, embedding_model, memory_key
                  FROM loom.memory_embeddings
                  WHERE {where_sql}
              )
        ORDER BY {order}
        LIMIT {{lim:UInt32}}
        SETTINGS use_skip_indexes = 0, optimize_move_to_prewhere_if_final = 1
        """


async def find_by_identifier(
    *,
    org: str,
    namespace: str,
    identifiers: list[str],
    limit: int = 6,
    query_embedding: list[float] | None = None,
    scope: str = "private",
    agent: str,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    run_id: str | None,
    ch: _CHClient | None = None,
    case_insensitive: bool = False,
    order: str = "cosine",
) -> list[dict[str, Any]]:
    """Exact-substring lookup for memories citing a salient identifier.

    Loom's lexical/BM25 leg only indexes alpha tokens >=3 chars, so bare
    PR/issue numbers ("109741") are invisible to both lexical AND (often)
    semantic recall — a "what do we know about PR 109741" query then misses
    the very memories that name it. This backs memory.ask's identifier
    injection: a guaranteed exact-substring match over active heads in the
    namespace, so those memories reach the synthesis window.

    Ordering: when `query_embedding` is given, by cosine RELEVANCE to the query
    — a heavily-referenced entity (e.g. a reviewer with 160 memories) has many
    facts, and the ones useful for THIS query are the on-topic ones, not the
    longest; length-only ordering injects long-but-irrelevant facts that dilute
    the synthesis pool. Falls back to content length (most substantive first),
    NOT recency, when no query vector is supplied — every row already cites the
    identifier, so length beats the one-line status pings a newest-first order
    surfaces.

    Each row carries the class it stores and whether an attestation binds its text
    (`verified`): the hit memory.ask makes of it names that class
    (`provenance.fenced_class`), and its probation reads both. The completion reads
    below select them too.
    """
    _order_mode = str(order or "cosine")
    ch = ch or _default_client()
    # Strip a leading "@" from @handles: the substring match must land on every
    # mention form (bare "octocat", glued "@octocat", space-broken "@ octocat"
    # all contain the bare run). Bare numeric idents are unaffected.
    ids = [str(i).strip().lstrip("@") for i in (identifiers or []) if str(i).strip().lstrip("@")][
        :8
    ]
    if not ids:
        return []
    # A long number is matched on digits alone: the question writes
    # 20202201042, the memory "202-022-01042" (otherwise the person behind a
    # phone number is never found).
    fn = "positionCaseInsensitive" if case_insensitive else "position"
    conds = " OR ".join(
        (
            f"position(replaceRegexpAll(content_excerpt, '[^0-9]', ''), {{id{i}:String}}) > 0"
            if v.isdigit() and len(v) >= 7
            else f"{fn}(content_excerpt, {{id{i}:String}}) > 0"
        )
        for i, v in enumerate(ids)
    )
    params: dict[str, Any] = {"org": org, "lim": int(limit), "scope": scope}
    for i, v in enumerate(ids):
        params[f"id{i}"] = v
    # Identity eligibility MUST match the main vector leg (_build_where): this
    # feeds memory.ask synthesis at rank 1.0, so a missing scope/agent/user/session
    # predicate would inject another agent's, user's or session's memories into a
    # grounded answer on a shared namespace. Scope `private` is per-agent (agent
    # '*'/'-' = cross-agent read); shared rows carry the sentinel agent, so the scope
    # predicate alone is right there. The user, the session and the session set are the
    # fact leg's terms (`user_session_bounds`), and the run is its run term (`run_bound`).
    # TTL drop mirrors the main leg too.
    ident_where = [
        "org = {org:String}",
        await label_scope.where(
            params, org=org, targets=[namespace], table="loom.memory_embeddings"
        ),
        "scope = {scope:String}",
        "tombstoned_at IS NULL",
        "embedding_dim > 0",
        "status IN ('active', 'duplicate', 'conflicted')",
        "(expires_at IS NULL OR expires_at > now())",
    ]
    if scope == "private" and agent not in ("*", "-"):
        ident_where.append("agent = {agent:String}")
        params["agent"] = agent
    ident_where.extend(user_session_bounds(user_id, session_id, session_ids, params, alias=""))
    ident_where.extend(run_bound(run_id, params, alias=""))
    ident_where.append(f"({conds})")
    where_sql = " AND ".join(ident_where)
    qv = [float(x) for x in (query_embedding or []) if isinstance(x, (int, float))]
    if qv:
        params["qv"] = qv
        order = "cosineDistance(embedding, {qv:Array(Float32)}) ASC"
    else:
        order = "length(content_excerpt) DESC, created_at DESC"
    if _order_mode == "recency":  # The latest word on the identifier
        order = "valid_at DESC, created_at DESC"
    # Only a cosine-ordered read touches the vector; the length and recency
    # orders never materialise `embedding` and keep one statement.
    if qv and _order_mode != "recency":
        return await ch.query_all(_fact_identifier_one_trip_sql(where_sql, order), params=params)
    return await ch.query_all(
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key, memory_type,
               content_excerpt,
               toString(created_at) AS created_at,
               toString(valid_at) AS valid_at, version, source_class, verified,
               label_set_id, reach_removed
        FROM loom.memory_embeddings FINAL
        WHERE {where_sql}
        ORDER BY {order}
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# loom.memory_chunks' sorting key: one chunk's identity across its versions.
_CHUNK_KEY = "org, namespace, session_id, chunk_index, content_sha256"


async def with_parent_classes(
    rows: list[dict[str, Any]],
    *,
    org: str,
    namespace: str,
    scope: str = "private",
    agent: str,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    run_id: str | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """`rows`, chunk rows that name their `parent_memory_key`, each with `parent_classes`:
    the classes the live rows of its parent key store in `namespace` inside the bounds
    the chunks were read under (`provenance.chunk_class`), `[]` for a chunk with no parent
    key or none the read finds, and `parent_unattested_external`: whether one of those
    rows is an `external` row no attestation covers (`verified`), which memory.ask's
    probation reads for the chunk, as the chunk leg names it. For a chunk whose parent the
    read finds no row of it is false.
    While the ask's pool holds such rows out it is also true for a chunk the hold takes by
    the class its own row stores or by the turns it copies (`held_by_copied_turns`). One
    keyed read over the parent keys `rows` name, after the chunk reads: the parent keys
    bound as constants let the `memory_key` skip index prune, where a join keyed by a
    chunk read's subquery would run its scan of the chunks' text a second time.

    The bounds are the finders': the agent under scope `private` with an agent named, the
    user when one is named, the session and the session set (`user_session_bounds`) and
    the run (`run_bound`). A row of the key outside them classes and holds no chunk, and a
    read that names none of them reads the key's rows under any identity. Each of them
    is required, so no caller reads every agent, user, session or run by leaving one out.

    Under the Postgres authority the read is of the heads (`pg_memory.parent_heads`), as
    the chunk leg's is: a long `memory.set` value's chunks reach ClickHouse once the write
    commits, before its row is published to `loom.memory_embeddings`, where a read finds no
    row of a first write, so its chunks name `imported` (`chunk_class`), and after a
    revision the classes of the version before; neither holds them."""
    keys = sorted({str(r.get("parent_memory_key") or "") for r in rows} - {""})
    parents: dict[str, tuple[list[str], bool]] = {}
    bound_agent = agent if scope == "private" and agent not in ("*", "-") else None
    if keys and pg.enabled():
        from server.memory.store import pg_memory

        read = await pg_memory.parent_heads(
            org,
            namespace,
            [],
            keys,
            agent=bound_agent,
            user_id=user_id,
            session_id=session_id,
            session_ids=session_ids,
            run_id=run_id,
        )
        parents = {
            k: (list(h.classes), bool(h.unattested_external)) for k, h in read.key_heads.items()
        }
    elif keys:
        ch = ch or _default_client()
        params: dict[str, Any] = {"org": org, "keys": keys}
        names = await label_scope.where(params, org=org, targets=[namespace], table=EMBEDDINGS)
        reach = ["memory_key IN {keys:Array(String)}"]
        if bound_agent is not None:
            reach.append("agent = {agent:String}")
            params["agent"] = bound_agent
        reach += user_session_bounds(user_id, session_id, session_ids, params, alias="")
        reach += run_bound(run_id, params, alias="")
        found = await ch.query_all(
            f"""
            SELECT memory_key, groupUniqArray(source_class) AS parent_classes,
                   countIf(source_class = 'external' AND verified = 0) > 0
                       AS parent_unattested_external
            FROM loom.memory_embeddings FINAL
            WHERE org = {{org:String}}
              AND {names}
              AND tombstoned_at IS NULL
              AND {" AND ".join(reach)}
            GROUP BY memory_key
            """,
            params=params,
        )
        parents = {
            str(p["memory_key"]): (list(p["parent_classes"]), bool(p["parent_unattested_external"]))
            for p in found
        }
    out: list[dict[str, Any]] = []
    for r in rows:
        classes, unattested = parents.get(str(r.get("parent_memory_key") or ""), ([], False))
        out.append({**r, "parent_classes": classes, "parent_unattested_external": unattested})
    return await held_by_copied_turns(out, org=org, namespace=namespace, ch=ch)


# A link that names a turn: the link of an imported chunk with no user names its chunk in
# its place, the first half of the chunk's hash (`chunk_links.chunk_link_id`), and copies
# no turn, so a read of turns leaves it out whether or not the caller reads its chunk.
_NAMES_A_TURN = (
    "evidence_id IS NOT NULL"
    " AND replaceAll(toString(evidence_id), '-', '') != substring(toString(content_sha256), 1, 32)"
)
# The chunks among `{chunks}`, those whose own row stores no class, each with what the
# read found of the turns its links name: whether the evidence row of one of them stores
# the class memory.ask's probation holds (`held`), how many of its links name a turn
# (`links`) and how many of those turns were found (`found`). A link names its chunk by
# the lead of its table's sorting key and is read under FINAL, where a retired link's
# tombstone wins; one that names no turn is left out: the turn's id is selected as
# `turn`, since under the column's own name the alias would shadow it in this filter. A
# turn the read did not find joins a row of defaults, whose id is no turn's and whose
# class holds nothing: the statement pins `join_use_nulls = 0`, so it answers the same
# types under any server profile. A capture stores its turns under the agent, the user
# and the session of its chunks, which lead the evidence table's sorting key after the
# namespace, so the turns are read by id under `{writers}`, those three of each chunk's
# own row: the read opens the granules of those sessions, where an id alone would read
# the id of every turn of the namespace. They are read with no FINAL, each by the class
# of its latest version. No text column is read: the statement serves no row.
_COPIED_TURNS_SQL = f"""
    SELECT s.namespace AS namespace, s.session_id AS session_id,
           s.chunk_index AS chunk_index, max(t.held) AS held,
           count() AS links, countIf(t.evidence_id = s.turn) AS found
    FROM (
        SELECT namespace, session_id, chunk_index, assumeNotNull(evidence_id) AS turn
        FROM loom.memory_chunk_sources FINAL
        WHERE org = {{org:String}}
          AND namespace IN {{nss:Array(String)}}
          AND (session_id, chunk_index) IN {{chunks:Array(Tuple(String, UInt32))}}
          AND tombstoned_at IS NULL
          AND {_NAMES_A_TURN}
    ) AS s
    LEFT JOIN (
        SELECT namespace, evidence_id,
               argMax(source_class, created_at) = '{probation.HELD_TURN_CLASS}' AS held
        FROM loom.memory_evidence
        WHERE org = {{org:String}}
          AND namespace IN {{nss:Array(String)}}
          AND (agent, user_id, session_id)
              IN {{writers:Array(Tuple(String, String, String))}}
          AND evidence_id IN (
              SELECT evidence_id
              FROM loom.memory_chunk_sources
              WHERE org = {{org:String}}
                AND namespace IN {{nss:Array(String)}}
                AND (session_id, chunk_index) IN {{chunks:Array(Tuple(String, UInt32))}}
                AND {_NAMES_A_TURN}
          )
        GROUP BY namespace, evidence_id
    ) AS t
    ON t.namespace = s.namespace AND t.evidence_id = s.turn
    GROUP BY namespace, session_id, chunk_index
    SETTINGS join_use_nulls = 0
"""
# The chunks among `{chunks}` that copy a held turn, each turn read by its id alone, which
# reads the id of every turn of the namespaces. It is the read of the chunks the
# statement above left a turn of unfound: a link names a turn stored under another
# agent, user or session than its chunk's row.
_COPIED_HELD_SQL = f"""
    SELECT namespace, session_id, chunk_index
    FROM loom.memory_chunk_sources FINAL
    WHERE org = {{org:String}}
      AND namespace IN {{nss:Array(String)}}
      AND (session_id, chunk_index) IN {{chunks:Array(Tuple(String, UInt32))}}
      AND tombstoned_at IS NULL
      AND evidence_id IN (
          SELECT evidence_id
          FROM loom.memory_evidence
          WHERE org = {{org:String}}
            AND namespace IN {{nss:Array(String)}}
            AND evidence_id IN (
                SELECT evidence_id
                FROM loom.memory_chunk_sources
                WHERE org = {{org:String}}
                  AND namespace IN {{nss:Array(String)}}
                  AND (session_id, chunk_index) IN {{chunks:Array(Tuple(String, UInt32))}}
                  AND {_NAMES_A_TURN}
            )
          GROUP BY evidence_id
          HAVING argMax(source_class, created_at) = '{probation.HELD_TURN_CLASS}'
      )
    GROUP BY namespace, session_id, chunk_index
"""


def _chunk_of(row: dict[str, Any]) -> probation.CopiedChunk:
    return (str(row["namespace"]), str(row["session_id"]), int(row["chunk_index"]))


async def held_by_copied_turns(
    rows: list[dict[str, Any]], *, org: str, namespace: str, ch: _Reads | None = None
) -> list[dict[str, Any]]:
    """`rows`, chunk rows that carry the class their own row stores (`source_class`) and
    their `parent_classes`, as memory.ask's probation reads them while its pool holds
    `external` rows out (`probation.held_out`): `parent_unattested_external` is set on
    each chunk the hold takes that its parent's read did not. With the hold off the rows
    stay as they are and nothing is read.

    A chunk is read by its own row first (`probation.chunk_held_by_row`). A chunk of a
    conversation whose row stores `external` is held with no further read, whatever rows
    its parent key has, as the turns it copies are held on every other path. One that
    stores another class Loom knows, and a chunk of a long value, stay as their parent's
    read left them, except that a chunk of a long value that stores `external` is held
    when that read found no live row of its parent. One whose row stores no class, or
    one this build does not know, is read by the turns it copies, also when its parent
    key has a live row: it is held when the evidence row of one of them stores
    `external`. That is one keyed read over those chunks of `rows` the parent's read did
    not hold and no earlier read of the same ask answered
    (`probation.copied_turn_holds`), in ClickHouse under both authorities, where the
    chunks, their links and the turns are stored; none when `rows` hold no such chunk.
    The turns are read under the agent, the user and the session of the chunk's own row
    (`agent`, `user_id`, which every read of a chunk for memory.ask selects), where its
    capture stored them. A chunk with a turn that read did not find, and that it does
    not hold, is read once more, by the ids of its turns alone: a build without the
    column that cut a failed write's chunks again stored them under the first field of
    their session, and under no user when their turns had several. A row that names no
    `namespace` is one of `namespace`. A chunk of a long value is one stored in the
    session of its parent key (`set_chunk_session_id`) whose source is no capture's
    (`CAPTURE_SOURCE`): a capture that names such a session still writes chunks of a
    conversation.

    The turns a chunk copies are known only from its links
    (`loom.memory_chunk_sources`), so a chunk whose row stores no class is kept while no
    live link of it names an `external` turn's evidence row: one served before its links
    are readable (they are written after the chunk and their insert is not waited for),
    and one whose links name no turn, as when its request's evidence rows were not
    written. A link names its chunk by session and index, and every request numbers its
    chunks from 0, so such a chunk is held by the turns any chunk of its session and
    index copies in its namespace: an `external` request holds the chunks without a
    class the same session's other requests wrote at its indexes, under any writer, and
    those cut again for requests of no session share the session `-`. That only adds
    holds, and the second read is theirs too: a link another writer's request stored
    names a turn that is not under the row's own. The link of an import with no user names
    its chunk in place of a turn and copies none, so both reads leave it out
    (`_NAMES_A_TURN`): a chunk the caller may not read neither holds one nor brings on the
    second read. A chunk whose row stores a class has neither limit: its hold reads no
    link. A key whose last field is no `UInt32`, the type of a chunk's index, names no
    chunk: its row is a memory row keyed as a chunk is, which copies no turn and is held
    as a fact is, when it stores `external` and nobody attested it
    (`probation.read_row_is_probationary`)."""
    if not probation.held_out():
        return rows
    known = probation.copied_turn_holds()
    unclassed: dict[probation.CopiedChunk, list[dict[str, Any]]] = {}
    writers: set[tuple[str, str, str]] = set()
    for r in rows:
        session, index = split_chunk_key(str(r.get("memory_key") or ""))
        if index is None or not 0 <= index < 2**32:
            # A memory row keyed as a chunk is: it copies no turn, and is held as a fact is.
            if probation.read_row_is_probationary(r):
                r["parent_unattested_external"] = True
            continue
        if r.get("parent_unattested_external"):
            continue
        parent = str(r.get("parent_memory_key") or "")
        held = probation.chunk_held_by_row(
            str(r.get("source_class") or ""),
            # A capture may name its session as a key's chunks are named: its source
            # tells its chunks, the text of its turns, from a long value's.
            long_value=bool(parent)
            and session == set_chunk_session_id(parent)
            and not str(r.get("source_url") or "").startswith(CAPTURE_SOURCE),
            parent_found=bool(r.get("parent_classes")),
        )
        if held is None:
            # A read that selects no writer fails here: the chunk leg then serves none of
            # its rows, and a read by identifier or by session date holds its chunks.
            writer = (str(r["agent"]), str(r["user_id"]), session)
            chunk = (str(r.get("namespace") or namespace), session, index)
            if (held := known.get(chunk)) is None:
                unclassed.setdefault(chunk, []).append(r)
                writers.add(writer)
        if held:
            r["parent_unattested_external"] = True
    if not unclassed:
        return rows
    ch = ch or _default_client()
    turns = await ch.query_all(
        _COPIED_TURNS_SQL,
        params={
            "org": org,
            "nss": sorted({stored for stored, _, _ in unclassed}),
            "chunks": sorted({(session, index) for _, session, index in unclassed}),
            "writers": sorted(writers),
        },
    )
    held_chunks = {_chunk_of(t) for t in turns if t["held"]}
    # The read answers every namespace of the call for each session and index: a chunk
    # the call did not ask about costs no read by id.
    short = {_chunk_of(t) for t in turns if int(t["found"]) < int(t["links"])}
    unfound = (short & unclassed.keys()) - held_chunks
    if unfound:
        by_id = await ch.query_all(
            _COPIED_HELD_SQL,
            params={
                "org": org,
                "nss": sorted({stored for stored, _, _ in unfound}),
                "chunks": sorted({(session, index) for _, session, index in unfound}),
            },
        )
        held_chunks |= {_chunk_of(c) for c in by_id}
    for chunk, chunk_rows in unclassed.items():
        known[chunk] = chunk in held_chunks
        if known[chunk]:
            for r in chunk_rows:
                r["parent_unattested_external"] = True
    return rows


# The writers among `{writers}`, each a (namespace, agent, user_id, memory_key), that hold
# a live `high` head under some session. The tuple prunes by the namespace, the agent and
# the user of loom.memory's sort key.
_HIGH_WRITERS_SQL = """
    SELECT DISTINCT namespace, agent, user_id, memory_key
    FROM loom.memory FINAL
    WHERE org = {org:String}
      AND /*key*/
      AND (namespace, agent, user_id, memory_key)
          IN {writers:Array(Tuple(String, String, String, String))}
      AND tombstoned_at IS NULL
      AND sensitivity = 'high'
"""


async def _high_writers(
    org: str,
    writers: Collection[Writer],
    label: label_scope.LabelScope,
    *,
    strong: bool = False,
    ch: _Reads | None = None,
) -> set[Writer]:
    """Those of `writers` that hold a live `high` head under some session: one keyed read
    of the heads under the namespace names of `label`, with `strong` under sequential
    consistency; under the Postgres authority, of the authority's heads
    (`pg_memory.high_writers`). Every head of a writer counts, one the request may not
    read too, so the read holds the request's store figures back by the scope
    (`request_work.withhold_store_parts_under`), and it is a decision read, since its
    answer decides which chunks are served or kept. A failed read raises."""
    await request_work.withhold_store_parts_under(org, label)
    if pg.enabled():
        from server.memory.store import pg_memory

        return await pg_memory.high_writers(org, sorted(writers))
    params: dict[str, Any] = {"org": org, "writers": sorted(writers)}
    sql = label_scope.fill(_HIGH_WRITERS_SQL, label, params, table="loom.memory")
    if strong and read_your_writes_enabled():
        sql += _SEQUENTIAL
    with decision_reads():
        found = await query_all_sliced(ch or _default_client(), sql, params, "writers")
    return {
        (str(r["namespace"]), str(r["agent"]), str(r["user_id"]), str(r["memory_key"]))
        for r in found
    }


async def holds_high_head(org: str, writer: Writer, *, ch: _Reads | None = None) -> bool:
    """Whether `writer` holds a live `high` head of its key under some session, read with
    sequential consistency and whatever its caller may read: what a chunk writer checks
    after its insert (`set_chunks.write_set_chunks`), so it keeps a long value's chunks
    only while none of its heads of the key is `high`, the one it wrote or one of another
    session. They are the heads a read of a chunk's text refuses by
    (`without_chunks_under_high`) and the invariant counts (`integrity.HIGH_WITH_CHUNK_SQL`)."""
    label = label_scope.every_row(writer[0])
    return bool(await _high_writers(org, [writer], label, strong=True, ch=ch))


def _long_value_writer(
    row: Mapping[str, Any], session_id: str | None, namespace: str
) -> Writer | None:
    """The writer of the chunk `row` when it is a chunk of a long value, None for any other
    chunk. A long value's chunk is stored in the chunk session of its parent key
    (`set_chunk_session_id`), which is how a `high` write finds the chunks it retires. The
    session is `session_id`, or with None the one the row's chunk key names. A row that
    names no `namespace` is one of `namespace`. A row without `parent_memory_key`, or
    without `memory_key` when its session is read from it, raises, and so does a long
    value's chunk without `agent` or `user_id`: a read that selects no parent key or no
    writer serves no long value's chunk."""
    parent = str(row["parent_memory_key"] or "")
    if session_id is None:
        session_id = split_chunk_key(str(row["memory_key"]))[0]
    if not parent or session_id != set_chunk_session_id(parent):
        return None
    return (str(row.get("namespace") or namespace), str(row["agent"]), str(row["user_id"]), parent)


async def without_chunks_under_high(
    rows: list[dict[str, Any]],
    *,
    org: str,
    namespace: str,
    session_id: str | None = None,
    ch: _Reads | None = None,
) -> list[dict[str, Any]]:
    """`rows`, chunk rows read in `namespace`, without the chunks of a long value whose
    writer holds a live `high` head of the key: the read that serves a chunk's text fails
    closed on a chunk a `high` write left live. `session_id` is the session every row was
    read in; None reads each row's from its chunk key (`memory_key`).

    A `high` value is cut into no chunk, a `high` write retires its key's chunks and a
    chunk writer reads its heads of the key again after its insert, so such a chunk is a
    broken invariant (`integrity.HIGH_WITH_CHUNK_SQL`), which the sensitivity sweep
    repairs. The head is the chunk's writer's, its `agent` and `user_id` at the parent key
    under any session, as the retirement reads it: the chunk session of a key is shared by
    every writer, and another writer's `high` head holds back no chunk. Only a live head
    counts, here as in the invariant: the read is of the writers' live heads, and a
    tombstoned head holds back no chunk.

    One keyed read of the heads over the writers of the long values' chunks among `rows`
    (`_high_writers`, under the request's label scope of `namespace`), none when `rows`
    hold no such chunk. A failed read raises."""
    writers = {w for r in rows if (w := _long_value_writer(r, session_id, namespace)) is not None}
    if not writers:
        return rows
    label = await label_scope.scope(org, [namespace])
    high = await _high_writers(org, writers, label, ch=ch)
    if not high:
        return rows
    return [r for r in rows if _long_value_writer(r, session_id, namespace) not in high]


async def find_chunks_by_identifier(
    *,
    org: str,
    namespace: str,
    identifiers: list[str],
    limit: int = 4,
    query_embedding: list[float] | None = None,
    scope: str = "private",
    agent: str,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    run_id: str | None,
    ch: _CHClient | None = None,
    case_insensitive: bool = False,
    markers: list[str] | None = None,
    order: str = "cosine",
) -> list[dict[str, Any]]:
    """`find_by_identifier` over the verbatim-chunk plane.

    `markers` keeps only chunks that also carry one of the given substrings,
    case-insensitively — the fix / cause vocabulary that marks the decisive
    chunk of a bug thread. `order="recency"` returns the newest chunks
    instead of the closest — the latest word
    on an identifier for a disposition or premise question.

    The fact rows of an agent-operational namespace are one-line summaries;
    the root cause, file:line and fix PR sit in the chunk the fact was cut
    from. Same exact-substring predicate, same identity eligibility as the
    chunk leg (org, namespace, agent under scope `private` with an agent named,
    user when one is named — a chunk stamped '-' is then excluded — and the session,
    the session set and the run the read is bounded to; chunks carry no scope column),
    ordered by cosine relevance to the question when a vector is given, else
    longest first. Rows come back in the hit shape the injector reads: `memory_key`
    is the chunk key `chunk:{session}:{idx}`, `content_excerpt` the chunk text,
    with the namespace the chunk is stored in, its trace (`source_url`), the class
    its row stores (`source_class`, which memory.ask's probation reads first) and
    its `parent_memory_key`, whose classes `with_parent_classes` reads once over
    every chunk an answer took (`provenance.chunk_class`)."""
    ch = ch or _default_client()
    ids = [str(i).strip().lstrip("@") for i in (identifiers or []) if str(i).strip().lstrip("@")][
        :8
    ]
    if not ids or int(limit) <= 0:
        return []
    fn = "positionCaseInsensitive" if case_insensitive else "position"
    conds = " OR ".join(
        (
            f"position(replaceRegexpAll(content, '[^0-9]', ''), {{id{i}:String}}) > 0"
            if v.isdigit() and len(v) >= 7
            else f"{fn}(content, {{id{i}:String}}) > 0"
        )
        for i, v in enumerate(ids)
    )
    params: dict[str, Any] = {"org": org, "lim": int(limit)}
    for i, v in enumerate(ids):
        params[f"id{i}"] = v
    condition, names = await label_scope.terms(
        params, org=org, targets=[namespace], table="loom.memory_chunks"
    )
    where = ["tombstoned_at IS NULL", "embedding_dim > 0"]
    if scope == "private" and agent not in ("*", "-"):
        where.append("agent = {agent:String}")
        params["agent"] = agent
    where.extend(user_session_bounds(user_id, session_id, session_ids, params, alias=""))
    where.extend(run_bound(run_id, params, alias=""))
    where.append(f"({conds})")
    marks = [str(m) for m in (markers or []) if str(m).strip()][:16]
    if marks:
        params["marks"] = marks
        where.append("multiSearchAnyCaseInsensitive(content, {marks:Array(String)}) > 0")
    qv = [float(x) for x in (query_embedding or []) if isinstance(x, (int, float))]
    if order == "recency":
        order_by = "created_at DESC, length(content) DESC"
    elif qv:
        params["qv"] = qv
        order_by = "cosineDistance(embedding, {qv:Array(Float32)}) ASC"
    else:
        order_by = "length(content) DESC, created_at DESC"
    # A chunk's versions can sit in two monthly partitions (a re-set written in a
    # later month), which background merges never collapse, so the rows are read
    # under FINAL — keyed: the subquery finds the matching chunk identities
    # without FINAL (every version, the planner moving position() ahead of the
    # wide columns) by the namespace's names alone, and the outer read re-applies the
    # predicate to those keys only, with the whole namespace condition, where the
    # tombstone of a retired chunk wins.
    where_sql = " AND ".join(["org = {org:String}", condition, *where])
    keyed_sql = " AND ".join(["org = {org:String}", names, *where])
    return await ch.query_all(
        f"""
        SELECT concat('chunk:', session_id, ':', toString(chunk_index)) AS memory_key,
               namespace, parent_memory_key, label_set_id, reach_removed,
               'episodic' AS memory_type,
               content AS content_excerpt,
               toString(created_at) AS created_at,
               toString(created_at) AS valid_at,
               source_url, source_class, agent, user_id
        FROM loom.memory_chunks FINAL
        WHERE {where_sql}
          AND ({_CHUNK_KEY}) IN (
              SELECT DISTINCT {_CHUNK_KEY} FROM loom.memory_chunks WHERE {keyed_sql}
          )
        ORDER BY {order_by}
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def find_chunks_by_session_date(
    *,
    org: str,
    namespace: str,
    start_date: str,
    end_date: str,
    limit: int = 4,
    query_embedding: list[float] | None = None,
    scope: str = "private",
    agent: str,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    run_id: str | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Verbatim chunks whose SESSION date (the session digest's valid_at, the
    conversation's observation date, the chunk clock) falls in
    [start_date, end_date], ordered by cosine to the question.

    A fact row carries the EVENT date its anchor pass resolved ("baked a cake
    last weekend" -> the weekend); a question about what was MENTIONED on a
    day needs the transcript clock instead. Same identity eligibility as the
    chunk leg (agent under scope `private` with an agent named, user when one
    is named, and the session, the session set and the run the read is bounded to), and
    the digests that date the chunks are that agent's and that user's. Rows
    come back in the injector's hit shape: `memory_key` = `chunk:{session}:{idx}`,
    with the namespace the chunk is stored in, its `source_url`, its `source_class`
    and its `parent_memory_key`, as `find_chunks_by_identifier` gives them."""
    ch = ch or _default_client()
    if int(limit) <= 0 or not start_date or not end_date:
        return []
    params: dict[str, Any] = {
        "org": org,
        "lim": int(limit),
        "d0": str(start_date)[:10],
        "d1": str(end_date)[:10],
    }
    label = await label_scope.scope(org, [namespace])
    # The session digests hold no label column: they take the namespace names alone, and
    # the chunks they date take the whole condition. The digests take the read's agent and
    # user too: one another agent or user wrote for a session of the same name dates no
    # chunk. A session's own digest can be such a row, stored under the request's user
    # while chunks kept for a person are stored under that person: a read bounded to the
    # chunks' user then finds none of them by the session's date.
    names = label_scope.key_sql(label, params, table="loom.memory_chunks")
    digest_terms = ["org = {org:String}", names]
    chunk_terms = ["c.tombstoned_at IS NULL", "c.embedding_dim > 0"]
    if scope == "private" and agent not in ("*", "-"):
        digest_terms.append("agent = {agent:String}")
        chunk_terms.append("c.agent = {agent:String}")
        params["agent"] = agent
    digest_terms.extend(user_session_bounds(user_id, None, [], params, alias=""))
    digests = " AND ".join(digest_terms)
    chunk_terms.extend(user_session_bounds(user_id, session_id, session_ids, params, alias="c"))
    chunk_terms.extend(run_bound(run_id, params, alias="c"))
    where = [
        "c.org = {org:String}",
        label_scope.namespaces_sql(label, params, alias="c", table="loom.memory_chunks"),
        *chunk_terms,
        "toDate(ss.session_date) BETWEEN toDate({d0:String}) AND toDate({d1:String})",
    ]
    # The subquery runs before FINAL: the chunks' names alone, and no digest's date.
    chunk_where = [
        "c.org = {org:String}",
        label_scope.key_sql(label, params, alias="c", table="loom.memory_chunks"),
        *chunk_terms,
    ]
    qv = [float(x) for x in (query_embedding or []) if isinstance(x, (int, float))]
    if qv:
        params["qv"] = qv
        order = "cosineDistance(c.embedding, {qv:Array(Float32)}) ASC"
    else:
        order = "length(c.content) DESC"
    # Read under FINAL, keyed to the identities the subquery finds without it
    # (see find_chunks_by_identifier); the subquery keeps to the sessions with
    # a digest dated in range, a superset of the join's max(valid_at) rule.
    return await ch.query_all(
        f"""
        SELECT concat('chunk:', c.session_id, ':', toString(c.chunk_index)) AS memory_key,
               c.namespace AS namespace, c.parent_memory_key AS parent_memory_key,
               c.label_set_id AS label_set_id, c.reach_removed AS reach_removed,
               'episodic' AS memory_type,
               c.content AS content_excerpt,
               toString(ss.session_date) AS created_at,
               toString(ss.session_date) AS valid_at,
               c.source_url AS source_url, c.source_class AS source_class,
               c.agent AS agent, c.user_id AS user_id
        FROM loom.memory_chunks AS c FINAL
        INNER JOIN (
            SELECT session_id AS ss_session_id, max(valid_at) AS session_date
            FROM loom.session_summaries FINAL
            WHERE {digests}
              AND tombstoned_at IS NULL
              AND valid_at IS NOT NULL
            GROUP BY session_id
        ) AS ss ON ss.ss_session_id = c.session_id
        WHERE {" AND ".join(where)}
          AND (c.org, c.namespace, c.session_id, c.chunk_index, c.content_sha256) IN (
              SELECT DISTINCT {_CHUNK_KEY} FROM loom.memory_chunks AS c
              WHERE {" AND ".join(chunk_where)}
                AND c.session_id IN (
                    SELECT session_id FROM loom.session_summaries
                    WHERE {digests}
                      AND toDate(valid_at) BETWEEN toDate({{d0:String}}) AND toDate({{d1:String}})
                )
          )
        ORDER BY {order}
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# Suffixes a row may carry for an attribute facet the extractor did not
# canonicalise to the key on the left (see memory_extract.normalize_attribute_keys).
FACET_SUFFIX_SYNONYMS: dict[str, tuple[str, ...]] = {
    "birthday": ("birthdate", "born"),
    "duration": ("length",),
    "location": ("venue", "city", "place"),
    "hometown": ("origin",),
    "attendance": ("scale", "capacity", "size", "crowd", "attendees", "turnout"),
}


async def find_by_key_facet(
    *,
    org: str,
    namespace: str,
    facets: list[str],
    limit: int = 60,
    scope: str = "private",
    agent: str,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    run_id: str | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every active memory whose key ends in one of `facets` ("_age",
    "_location", "_duration") — the extractor names keys `<entity>_<attribute>`,
    so the suffix is the attribute facet. Backs memory.ask's facet
    completion: a count or list question needs the WHOLE set of one
    attribute in the window, and top-k similarity returns the top k of it.

    Identity eligibility mirrors `find_by_identifier` and the main vector leg
    (scope / agent / user_id / session_id / session_ids / run_id / TTL / status): these
    rows reach synthesis, so a missing predicate would leak another agent's, user's,
    session's or run's facts on a shared namespace. Ordered by key so one entity's facts sit
    together and a truncated list is deterministic.
    """
    ch = ch or _default_client()
    fs = []
    for f in facets or []:
        f = str(f).strip().strip("_").lower()
        if f and re.fullmatch(r"[a-z][a-z0-9]{1,31}", f):
            fs.append(f)
    fs = fs[:6]
    if not fs:
        return []
    # A row may carry a synonym (`_venue`, `_city` for location); match
    # those too.
    suffixes: list[str] = []
    for f in fs:
        for alt in (f, *FACET_SUFFIX_SYNONYMS.get(f, ())):
            if alt not in suffixes:
                suffixes.append(alt)
    suffixes = suffixes[:12]
    conds = " OR ".join(f"endsWith(memory_key, {{fx{i}:String}})" for i in range(len(suffixes)))
    params: dict[str, Any] = {"org": org, "lim": int(limit), "scope": scope}
    for i, f in enumerate(suffixes):
        params[f"fx{i}"] = f"_{f}"
    where = [
        "org = {org:String}",
        await label_scope.where(
            params, org=org, targets=[namespace], table="loom.memory_embeddings"
        ),
        "scope = {scope:String}",
        "tombstoned_at IS NULL",
        "embedding_dim > 0",
        "status IN ('active', 'duplicate', 'conflicted')",
        "(expires_at IS NULL OR expires_at > now())",
    ]
    if scope == "private" and agent not in ("*", "-"):
        where.append("agent = {agent:String}")
        params["agent"] = agent
    where.extend(user_session_bounds(user_id, session_id, session_ids, params, alias=""))
    where.extend(run_bound(run_id, params, alias=""))
    where.append(f"({conds})")
    return await ch.query_all(
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key, memory_type,
               content_excerpt,
               toString(created_at) AS created_at,
               toString(valid_at) AS valid_at, version, source_class, verified,
               label_set_id, reach_removed
        FROM loom.memory_embeddings FINAL
        WHERE {" AND ".join(where)}
        ORDER BY memory_key ASC
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


# RE2 (ClickHouse) has no lookaround: the connective is replaced together
# with its underscores by one underscore, twice, so `_of_the_` also folds.
_KEY_CONNECTIVES_RE = re.compile(r"_(?:and|the|of|for|at|in|a|an)_")


_KEY_ACTOR_PREFIX_RE = re.compile(r"^(?:user|the)_")


# The `user_` the extractor sometimes leads with names the speaker, not the
# entity: "The capital of Italy is Duluth" keyed `user_italy_capital` would
# miss the chain's `italy_` prefix. Both sides drop it before comparing.
_KEY_NORM_SQL = (
    "replaceRegexpAll(replaceRegexpAll(replaceRegexpOne(memory_key, '^(user|the)_', ''),"
    " '_(and|the|of|for|at|in|a|an)_', '_'), '_(and|the|of|for|at|in|a|an)_', '_')"
)


def normalize_key_prefix(prefix: str) -> str:
    """`serve_and_connect` → `serve_connect`: the connective segments the
    extractor sometimes keeps and the relation backfill drops; a leading
    `user_` / `the_` names the speaker or an article, not the entity."""
    out = _KEY_ACTOR_PREFIX_RE.sub("", prefix or "")
    for _ in range(2):
        out = _KEY_CONNECTIVES_RE.sub("_", out)
    return out


async def find_by_key_prefix(
    *,
    org: str,
    namespace: str,
    prefixes: list[str],
    limit: int = 48,
    per_prefix: int = 6,
    scope: str = "private",
    agent: str,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    run_id: str | None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every active memory whose key starts with one of `prefixes` followed
    by "_" — the extractor names keys `<entity>_<attribute>`, so the prefix
    is the entity and its siblings are that entity's other attributes. Backs
    memory.ask's bridge completion: a question that names an entity by one
    attribute ("the event that lasts one day")
    retrieves that attribute's row and needs the entity's OTHER attributes
    (its location, its time) to answer.

    Identity eligibility mirrors `find_by_key_facet`; ordered by key so one
    entity's facts sit together and a truncated list is deterministic.
    """
    ch = ch or _default_client()
    ps: list[str] = []
    for pf in prefixes or []:
        pf = str(pf).strip().strip("_").lower()
        if pf and re.fullmatch(r"[a-z][a-z0-9_]{1,63}", pf) and pf not in ps:
            ps.append(pf)
    ps = ps[:12]
    if not ps:
        return []
    # The extractor and the relation backfill spell one entity two ways —
    # `user_serve_and_connect_duration` and `serve_connect_locat_in_location`
    # — so both sides are compared with the connective segments removed.
    conds = " OR ".join(f"startsWith({_KEY_NORM_SQL}, {{px{i}:String}})" for i in range(len(ps)))
    params: dict[str, Any] = {"org": org, "lim": int(limit), "scope": scope}
    for i, pf in enumerate(ps):
        params[f"px{i}"] = f"{normalize_key_prefix(pf)}_"
    where = [
        "org = {org:String}",
        await label_scope.where(
            params, org=org, targets=[namespace], table="loom.memory_embeddings"
        ),
        "scope = {scope:String}",
        "tombstoned_at IS NULL",
        "embedding_dim > 0",
        "status IN ('active', 'duplicate', 'conflicted')",
        "(expires_at IS NULL OR expires_at > now())",
    ]
    if scope == "private" and agent not in ("*", "-"):
        where.append("agent = {agent:String}")
        params["agent"] = agent
    where.extend(user_session_bounds(user_id, session_id, session_ids, params, alias=""))
    where.extend(run_bound(run_id, params, alias=""))
    where.append(f"({conds})")
    # Rows are shared out per prefix (LIMIT n BY): with twelve prefixes and one
    # cap ordered by key, the entities late in the alphabet would lose every
    # slot. Each entity gets up to `per_prefix` rows,
    # the whole read stays under `limit`.
    idx_expr = (
        "multiIf("
        + ", ".join(f"startsWith({_KEY_NORM_SQL}, {{px{i}:String}}), {i}" for i in range(len(ps)))
        + f", {len(ps)})"
    )
    params["per"] = max(1, int(per_prefix))
    # A key written from two sessions is two rows here (the table's identity
    # carries the session); the key names one attribute and its newest row is
    # the live one, so only that row is read, with its write stamp.
    return await ch.query_all(
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key, memory_type,
               content_excerpt, created_at, valid_at, version, status,
               source_class, verified, label_set_id, reach_removed
        FROM (
            SELECT namespace, agent, user_id, session_id, memory_key, memory_type,
                   content_excerpt,
                   toString(created_at) AS created_at,
                   toString(valid_at) AS valid_at,
                   version, toString(status) AS status, source_class, verified,
                   label_set_id, reach_removed
            FROM loom.memory_embeddings FINAL
            WHERE {" AND ".join(where)}
            ORDER BY memory_key ASC, version DESC
            LIMIT 1 BY memory_key
        )
        ORDER BY memory_key ASC
        LIMIT {{per:UInt32}} BY {idx_expr}
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )


async def find_by_content_terms(
    *,
    org: str,
    namespace: str,
    terms: list[str],
    limit: int = 12,
    per_term: int = 3,
    scope: str = "private",
    agent: str,
    user_id: str | None,
    session_id: str | None,
    session_ids: list[str],
    run_id: str | None,
    cues: list[str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Active memories whose text names one of `terms` (case-insensitive
    substring), up to `per_term` each — the fallback behind
    `find_by_key_prefix` for an entity the extractor did not put first in the
    key ("The capital of Soviet Union is Russellville" keyed
    `capital_of_soviet`). One
    namespace range on the primary key, the excerpt column read once; the
    caller sends the few prefixes that matched no key, never the whole list.
    `cues` — the question's own content words ("capital") — order each
    term's share so the row that answers comes before the rows that merely
    name the entity (e.g. six rows name "Italy" and the capital row sorts
    fourth by key). Identity eligibility mirrors `find_by_key_facet`."""
    ch = ch or _default_client()
    ts: list[str] = []
    for t in terms or []:
        t = " ".join(str(t).replace("_", " ").split()).strip().lower()
        if len(t) >= 3 and t not in ts:
            ts.append(t)
    ts = ts[:4]
    if not ts:
        return []
    params: dict[str, Any] = {
        "org": org,
        "lim": int(limit),
        "per": max(1, int(per_term)),
        "scope": scope,
    }
    for i, t in enumerate(ts):
        params[f"t{i}"] = t
    conds = " OR ".join(
        f"positionCaseInsensitive(content_excerpt, {{t{i}:String}}) > 0" for i in range(len(ts))
    )
    idx_expr = (
        "multiIf("
        + ", ".join(
            f"positionCaseInsensitive(content_excerpt, {{t{i}:String}}) > 0, {i}"
            for i in range(len(ts))
        )
        + f", {len(ts)})"
    )
    where = [
        "org = {org:String}",
        await label_scope.where(
            params, org=org, targets=[namespace], table="loom.memory_embeddings"
        ),
        "scope = {scope:String}",
        "tombstoned_at IS NULL",
        "embedding_dim > 0",
        "status IN ('active', 'duplicate', 'conflicted')",
        "(expires_at IS NULL OR expires_at > now())",
    ]
    if scope == "private" and agent not in ("*", "-"):
        where.append("agent = {agent:String}")
        params["agent"] = agent
    where.extend(user_session_bounds(user_id, session_id, session_ids, params, alias=""))
    where.extend(run_bound(run_id, params, alias=""))
    where.append(f"({conds})")
    cue_list = [
        " ".join(str(c).split()).strip().lower() for c in (cues or []) if len(str(c).strip()) >= 3
    ][:8]
    order = "memory_key ASC"
    if cue_list:
        params["cues"] = cue_list
        order = (
            "multiSearchAnyCaseInsensitive(content_excerpt, {cues:Array(String)}) DESC, "
            "memory_key ASC"
        )
    return await ch.query_all(
        f"""
        SELECT namespace, agent, user_id, session_id, memory_key, memory_type,
               content_excerpt,
               toString(created_at) AS created_at,
               toString(valid_at) AS valid_at, version, source_class, verified,
               label_set_id, reach_removed
        FROM loom.memory_embeddings FINAL
        WHERE {" AND ".join(where)}
        ORDER BY {order}
        LIMIT {{per:UInt32}} BY {idx_expr}
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
