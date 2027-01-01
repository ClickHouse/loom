"""The run's scratchpad on memory.search and context.pack.

An agent needs two stores: a searchable memory and a scratchpad it re-reads on
EVERY step. `loom.working_memory` is that scratchpad. `memory.ask` puts the
run's blocks in front of its synthesizer (`render_run_blocks`); this module does
the same for `memory.search` and widens `context.pack`.
`load` returns the blocks in scope, rendered as markdown and bounded by
`max_chars`, so a search response can carry them.

Scope: a run's blocks come first, read by `(org, namespace, run_id)` — the
run id is unique to one execution and the reader (search
with `agent="*"`) does not know the writer's agent. Then the blocks written
without a run (`run_id = '-'`) for the same session axis follow; the plugin
writes its "where was I" note there and its per-turn conclusions at run
scope, so a pack for the run sees both. Identity axes the caller left open
(`agent="*"`, no `user_id`) are not filtered on. Every read also carries the
request's read scope, so a token bounded to one user never reads another
user's run by naming its run id.

Inert by construction when no block exists for the scope: indexed point
reads on the `working_memory` primary key, no LLM call. Under the Postgres
authority the same reads go to Postgres's `loom.working_memory`, through its
run and session indexes.

A block has one head across its namespace and the namespace's derived shadow:
each read keeps the newest row of a block the request's label scope admits. The
blocks a rendering carries, in part or whole, are noted for the run's record
(`note_served_blocks`); a block a read drops or the cut leaves out is not.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.core import label_scope, pg, request_work
from server.core.naming import SENTINEL, named
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import scope_and
from server.memory.store import pg_working_memory

TRUNCATED_MARK = "\n(truncated)"


@dataclass
class ScratchpadBlocks:
    rendered: str = ""
    block_count: int = 0
    total_chars: int = 0
    truncated: bool = False
    block_keys: list[str] = field(default_factory=list)
    # "run" when at least one block came from the run scope, else "session".
    scope: str = ""
    # The rows whose text `rendered` carries, in part or whole: those a read notes for the
    # run's record.
    served: list[dict[str, Any]] = field(default_factory=list)


def _real(value: Any) -> str:
    return named(str(value or "").strip(), wildcard=True) or ""


def render(blocks: list[dict[str, Any]], *, max_chars: int) -> ScratchpadBlocks:
    """Markdown `## key\\ncontent` per block, cut at `max_chars` with a
    marker. Pure; the unit under test."""
    parts: list[str] = []
    keys: list[str] = []
    kept: list[dict[str, Any]] = []
    total = 0
    for row in blocks:
        key = str(row.get("block_key") or "").strip()
        content = str(row.get("content") or "").strip()
        if not key or not content:
            continue
        parts.append(f"## {key}\n{content}")
        keys.append(key)
        kept.append(row)
        total += len(content)
    if not parts:
        return ScratchpadBlocks()
    text = "\n\n".join(parts)
    truncated = False
    if max_chars > 0 and len(text) > max_chars:
        cut = max(0, max_chars - len(TRUNCATED_MARK))
        text = text[:cut].rstrip() + TRUNCATED_MARK
        truncated = True
        kept = carried(kept, parts, cut)
    return ScratchpadBlocks(
        rendered=text,
        block_count=len(parts),
        total_chars=total,
        truncated=truncated,
        block_keys=keys,
        served=kept,
    )


def carried[R](rows: Sequence[R], parts: Sequence[str], cut: int, *, sep: str = "\n\n") -> list[R]:
    """The rows of `parts`, one part each, whose part begins before `cut` once the parts
    are joined by `sep`: the blocks a text cut there carries, in part or whole."""
    out: list[R] = []
    start = 0
    for row, part in zip(rows, parts, strict=True):
        if start >= cut:
            break
        out.append(row)
        start += len(part) + len(sep)
    return out


def note_served_blocks(rows: Iterable[Mapping[str, Any]]) -> None:
    """Note each served block with its label columns for the run's record
    (`request_work.note_served_row`): a block from the derived shadow adds its label set,
    and every block the removals it carries."""
    for row in rows:
        request_work.note_served_row(
            str(row["namespace"]),
            label_set_id=row.get("label_set_id"),
            reach_removed=row.get("reach_removed"),
        )


async def _held_scope(org: str, namespace: str) -> label_scope.LabelScope:
    """The request's label scope over `namespace`, with the request's store figures held
    back by it (`request_work.withhold_store_parts_under`) before a read of blocks, under
    either authority: a run's blocks are read by run id and a session's with the agent or
    user the caller left open, neither a prefix of the sort key past the namespace, so the
    read scans the namespace by its names."""
    label = await label_scope.scope(org, [namespace])
    await request_work.withhold_store_parts_under(org, label)
    return label


async def _select(
    ch: Any,
    org: str,
    label: label_scope.LabelScope,
    where: str,
    params: dict[str, Any],
    limit: int,
) -> list[dict[str, Any]]:
    """The live blocks of `label`'s namespace matching `where`, newest first, inside the
    request's read scope: per block the newest live row `label` admits under either name
    (after FINAL, so each name's newest version decides, and a tombstone retires the row
    of its own name alone: a person's kept block and the shared one each outlive a delete
    of the other)."""
    params = {**params, "org": org, "lim": int(limit)}
    names = label_scope.namespaces_sql(label, params)
    where = f"org = {{org:String}} AND {names} AND {where}"
    where += scope_and(request_scope(), params)
    block = "agent, user_id, session_id, run_id, block_key"
    rows = await ch.query_all(
        f"""
        SELECT block_key, content, version, updated_at, namespace, label_set_id,
               reach_removed
        FROM (
            SELECT {block}, content, version, updated_at, namespace, label_set_id,
                   reach_removed
            FROM loom.working_memory FINAL
            WHERE {where} AND tombstoned_at IS NULL
            ORDER BY {block}, version DESC
            LIMIT 1 BY {block}
        )
        ORDER BY updated_at DESC, block_key
        LIMIT {{lim:UInt32}}
        """,
        params=params,
    )
    return [dict(r) for r in (rows or [])]


async def run_rows(
    ch: Any, org: str, namespace: str, run_id: str, *, limit: int
) -> list[dict[str, Any]]:
    """The run's blocks. The run id is unique to one execution: it IS the scope."""
    label = await _held_scope(org, namespace)
    if pg.enabled():
        return await pg_working_memory.run_blocks(
            org, namespace, run_id, scope=request_scope(), limit=limit
        )
    return await _select(ch, org, label, "run_id = {run:String}", {"run": run_id}, limit)


async def _session_rows(
    ch: Any,
    org: str,
    namespace: str,
    *,
    agent: str,
    user_id: str,
    session_id: str,
    limit: int,
) -> list[dict[str, Any]]:
    """The session axis's blocks written without a run, on the identity axes the
    caller named."""
    label = await _held_scope(org, namespace)
    if pg.enabled():
        return await pg_working_memory.session_blocks(
            org,
            namespace,
            session_id,
            agent=agent,
            user_id=user_id,
            scope=request_scope(),
            limit=limit,
        )
    clauses = ["session_id = {sid:String}", "run_id = {norun:String}"]
    params: dict[str, Any] = {"sid": session_id, "norun": SENTINEL}
    if agent:
        clauses.append("agent = {agent:String}")
        params["agent"] = agent
    if user_id:
        clauses.append("user_id = {uid:String}")
        params["uid"] = user_id
    return await _select(ch, org, label, " AND ".join(clauses), params, limit)


async def load(
    org: str,
    namespace: str,
    agent: Any,
    user_id: Any,
    session_id: Any,
    run_id: Any,
    *,
    max_chars: int,
    ch: Any = None,
    limit: int = 20,
) -> ScratchpadBlocks | None:
    """Blocks for the identity, run scope first then session scope. None
    when the request names neither a session nor a run (no scope to read
    a scratchpad for) or when nothing is stored. The blocks the rendering
    carries are noted for the run's record."""
    sid = _real(session_id)
    rid = _real(run_id)
    if not sid and not rid:
        return None
    ag = _real(agent)
    uid = _real(user_id)
    if ch is None:
        from server.core.ch import get_client

        ch = get_client()
    sid_axis = sid or SENTINEL
    rows: list[dict[str, Any]] = []
    scope = ""
    if rid:
        rows = await run_rows(ch, org, namespace, rid, limit=limit)
        if rows:
            scope = "run"
    # Widen to the blocks written without a run (run_id '-') for the same
    # session axis: always when no run was named, and when the run's blocks
    # did not fill the scope on their own. With no session named the axis is
    # '-' too, which is where the plugin's agent-scope note lives.
    if len(rows) < limit:
        seen = {str(r.get("block_key")) for r in rows}
        session_rows = await _session_rows(
            ch, org, namespace, agent=ag, user_id=uid, session_id=sid_axis, limit=limit
        )
        rows.extend(r for r in session_rows if str(r.get("block_key")) not in seen)
        if session_rows and not scope:
            scope = "session"
    if not rows:
        return None
    out = render(rows, max_chars=max_chars)
    if not out.block_count:
        return None
    note_served_blocks(out.served)
    out.scope = scope
    return out
