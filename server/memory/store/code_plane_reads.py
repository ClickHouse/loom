"""The memory rows the code plane reads: the memories linked to a symbol card, the files
a user's memories name, the decisions that touch a drafted document's files and the
undecided decisions read back from merged PRs. The code plane reaches them through
`server.memory.app.code_plane_reads`, never with its own SQL over memory tables. Each read
takes the request's namespace condition (`label_scope`) where versions are merged."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core import label_scope
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.decision_schema import DECISION_TAG, PR_SOURCE_TAG, SCHEMA_NAME
from server.memory.domain.fact_scope import SCOPED_SQL
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.memory_stage import UNDECIDED_SQL
from server.memory.domain.pr_block_select import SHOWABLE_SQL
from server.memory.domain.record_kinds import NOT_CURRENT_SQL
from server.memory.domain.temporal_sql import served_status_sql
from server.memory.store.code_links import StoredAt
from server.memory.store.sql import FILE_LISTING_VISIBLE


async def served_excerpts(
    org: str,
    namespaces: Sequence[str],
    memories: Sequence[StoredAt],
    *,
    limit: int,
    changed: Sequence[StoredAt] = (),
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The best `limit` served rows of `namespaces` among `memories` (live, unexpired,
    not `high`, not undecided, refuted or set aside, and not kept for one session, branch
    or person: a lesson shown on a symbol is standing guidance, the same for every
    session), each read by its identity, the table's sort key, and kept only while
    that identity still holds its memory_id; with the complete value as text (a JSON
    string value decoded) and when it was first written, for a code read's lessons. Best
    is a memory not in `changed` (its code still matches), then pinned, then the most
    confident: a file with many linked memories reads no more excerpts than the answer
    serves. `memories` and `changed` name each memory by its stored row
    (`code_links.stored_at`), so another row of its id, a person's kept version under the
    other name or a copy restored under another agent, ranks no row here. Each slice of
    `memories` keeps its own `limit`, so the caller ranks and cuts again, and binds the
    rows of `changed` in it alone, a part of a slice under the field cap. The caller's own
    rows are read (`own`), and no version an open publication request lets in
    (`label_scope.without_requested`): a lesson is read beside the code."""
    if not memories or not namespaces:
        return []
    params: dict[str, Any] = {"org": org, "limit": limit}
    names = await label_scope.where(
        params, org=org, targets=namespaces, table="loom.memory", requested=False
    )
    sql = f"""
        SELECT toString(memory_id) AS mid, memory_id, memory_key, namespace,
               agent, user_id, session_id, memory_type, version, tags, files,
               if(startsWith(value, '"'), JSONExtractString(value), value) AS excerpt,
               pinned, confidence, conflict_with, CAST(status AS String) AS status_text,
               source_trace, source_class, source_resource_id, requires_review,
               verified_by, verified_sha256, verified_at, confirmed_at, content_sha256, created_at
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names}
          AND (namespace, agent, user_id, session_id, memory_key, memory_id)
              IN {{memories:Array(Tuple(String, String, String, String, String, UUID))}}
          AND ({FILE_LISTING_VISIBLE}) AND status IN ('active', 'conflicted')
          AND NOT {UNDECIDED_SQL}
          AND NOT {NOT_CURRENT_SQL}
          AND NOT {SCOPED_SQL}
        ORDER BY (namespace, agent, user_id, session_id, memory_key, memory_id)
                 IN {{changed:Array(Tuple(String, String, String, String, String, UUID))}},
                 pinned DESC, confidence DESC
        LIMIT {{limit:UInt32}}
        """
    client, demoted = ch or _default_client(), set(changed)
    rows: list[dict[str, Any]] = []
    for part in chunks(sorted(set(memories))):
        mine = [m for m in part if m in demoted]
        rows += await client.query_all(sql, params | {"memories": part, "changed": mine})
    return rows


async def user_file_paths(
    org: str,
    user_id: str,
    namespaces: Sequence[str] | None,
    *,
    scope: ReadFilters,
    limit: int = 200,
    ch: _CHClient | None = None,
) -> list[str]:
    """The distinct files the user's live memories in `namespaces` and inside `scope`
    name, sorted, at most `limit`. `namespaces=None` reads every namespace of the org but
    the reserved ones (no caller to bound it). The user's own rows are read (`own`), and no
    version an open publication request lets in (`label_scope.without_requested`)."""
    if namespaces is not None and not namespaces:
        return []
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "uid": user_id, "lim": int(limit)}
    names = await label_scope.where(
        params, org=org, targets=namespaces, table="loom.memory", requested=False
    )
    in_scope = scope_and(scope, params)
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT arrayJoin(files) AS f FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names}
          AND user_id = {{uid:String}} AND notEmpty(files)
          AND tombstoned_at IS NULL{in_scope}
        ORDER BY f LIMIT {{lim:UInt32}}
        """,
        params,
    )
    return [str(r["f"]) for r in rows]


# A decision row (`decision_schema.is_decision`).
_DECISION_ROW = f"(memory_type = '{SCHEMA_NAME}' OR has(tags, '{DECISION_TAG}'))"


async def _in_scope(
    org: str, trunk: str, path: str, exact: str, prefix: str
) -> tuple[str, dict[str, Any]]:
    """The FROM and WHERE of the trunk's live decision rows that the request may read, a
    public description may show (`pr_block_select.SHOWABLE_SQL`), neither refuted nor set
    aside (`record_kinds.NOT_CURRENT_SQL`), and that name a file of a draft's scope, and
    their parameters. A row names a file in `files` (the scope's path, a path under it or an
    absolute path ending in either) or by a code link of the trunk made from that row (its
    name, writer and id, `code_links.stored_at`), so a copy restored under another agent is
    in the scope by its own links alone. A bare file name names none of a module's files for
    sure, so it is not read. Every filter sits after FINAL, so it judges each key's merged
    row, the request's namespace condition among them; the links, which hold no label
    column, take the namespace names alone."""
    params: dict[str, Any] = {
        "org": org,
        "ns": trunk,
        "path": path,
        "exact": exact,
        "prefix": prefix,
    }
    label = label_scope.without_requested(await label_scope.scope(org, [trunk]))
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    linked = label_scope.key_sql(label, params, table="loom.memory")
    rows = f"""
FROM loom.memory FINAL
WHERE org = {{org:String}} AND {names}
  AND ({FILE_LISTING_VISIBLE})
  AND status IN ('active', 'conflicted')
  AND {_DECISION_ROW}
  AND {SHOWABLE_SQL}
  AND NOT {NOT_CURRENT_SQL}
  AND (arrayExists(f -> f = {{path:String}} OR startsWith(f, {{prefix:String}})
                        OR (startsWith(f, '/') AND if({{exact:String}} = '',
                            position(f, concat('/', {{prefix:String}})) > 0,
                            endsWith(f, concat('/', {{exact:String}})))),
                   files)
       OR (namespace, agent, user_id, session_id, memory_key, memory_id) IN (
           SELECT namespace, agent, user_id, session_id, memory_key, memory_id
           FROM loom.memory_code_links FINAL
           WHERE org = {{org:String}} AND code_namespace = {{ns:String}}
             AND (path = {{path:String}} OR startsWith(path, {{prefix:String}}))
             AND {linked} AND tombstoned_at IS NULL))
"""
    return rows, params


async def scope_decided(
    org: str,
    trunk: str,
    *,
    path: str,
    exact: str,
    prefix: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The decided decision rows of the trunk `_in_scope` reads for a draft's scope
    (`draft_doc.Scope`'s `path`, `exact` and `prefix`), newest first, at most `limit`, each
    with the class it stores, which its decision is read by."""
    rows, params = await _in_scope(org, trunk, path, exact, prefix)
    sql = f"""
SELECT memory_key, memory_id, namespace, agent, user_id, session_id, version,
       content_sha256, memory_type, tags, pinned, verified_by, verified_sha256,
       sensitivity, files, source_class
{rows}
  AND NOT {UNDECIDED_SQL}
ORDER BY updated_at DESC
LIMIT {{lim:UInt32}}
"""
    return await (ch or _default_client()).query_all(sql, {**params, "lim": int(limit)})


async def scope_undecided_count(
    org: str,
    trunk: str,
    *,
    path: str,
    exact: str,
    prefix: str,
    ch: _CHClient | None = None,
) -> int:
    """How many keys hold an undecided decision row `_in_scope` reads; no limit, and one
    key written under two identities counts once."""
    rows, params = await _in_scope(org, trunk, path, exact, prefix)
    sql = f"""
SELECT uniqExact(memory_key) AS n
{rows}
  AND {UNDECIDED_SQL}
"""
    found = await (ch or _default_client()).query_all(sql, params)
    return int(found[0]["n"]) if found else 0


async def undecided_pr_decisions(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, int]:
    """Per namespace of `org`'s `namespaces` with any, the live undecided decisions the
    extractor wrote for merged PRs: its team rows (`EXTRACTOR_AGENT`, user and session
    `-`, the whole sort-key prefix) tagged `PR_SOURCE_TAG`, in the statuses `memory.list`
    serves, so that list of the tag's undecided rows shows every row counted. Reads no
    row text. The names prune before the merge, and the request's namespace condition
    judges each key's merged row: one statement per piece of the names that a form field
    carries (`label_scope.pieces`), under that piece's scope."""
    ch = ch or _default_client()
    counts: dict[str, int] = {}
    for piece in label_scope.pieces(namespaces):
        params: dict[str, Any] = {"org": org, "agent": EXTRACTOR_AGENT, "tag": PR_SOURCE_TAG}
        label = label_scope.without_requested(await label_scope.scope(org, piece))
        key = label_scope.key_sql(label, params, table="loom.memory")
        names = label_scope.namespaces_sql(label, params, table="loom.memory")
        rows = await ch.query_all(
            f"""
            SELECT namespace, count() AS n FROM loom.memory FINAL
            PREWHERE org = {{org:String}} AND {key}
              AND agent = {{agent:String}} AND user_id = '-' AND session_id = '-'
            WHERE {names}
              AND memory_type = 'decision' AND has(tags, {{tag:String}}) AND {UNDECIDED_SQL}
              AND tombstoned_at IS NULL AND {served_status_sql()}
            GROUP BY namespace
            """,
            params,
        )
        counts.update((str(r["namespace"]), int(r["n"])) for r in rows)
    return counts
