"""Superseded rows are served only when asked.

A later write that replaces a fact retires the earlier row as
`status='superseded'` with `superseded_by` naming the successor; the read
predicates do not admit those rows (the served set is `active` +
`conflicted`). That is right for "what is X" and wrong for "what did we use
before" and "why did X change", where the only other read that sees a retired
value is `memory.history`, by key.

This module is the read-side rule, the mirror of `served_duplicates`: a
search, ask or list carries no `superseded` row unless the call asks
(`include_superseded`); when it does, each superseded hit names its successor
(`superseded_by`, the key when the successor row is live, else its id when the caller
may read that row, deleted or not, and '' when it may not) and
the moment it was retired (`superseded_at`), read by key from the memory
authority's heads (`loom.memory_current` under Postgres, `loom.memory` under
ClickHouse). `memory.get`, `memory.bulk_get` and `memory.statuses` name a superseded row's
successor by id under the same rule (`shown_successors`). The mirror's own `status` is
trusted for the predicate: the supersession write re-emits both tables
(`supersede_duplicates` in the repository), so the `memory_embeddings` rows behind
superseded memories carry `superseded` and every superseded row names a successor. The
successor read stays inside the request's read scope, like `served_duplicates`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any, TypedDict

from server.core.naming import named
from server.identity.app.request_scope import request_scope
from server.memory.domain import code_change
from server.memory.domain.search_types import hit_row_key, names_row, record_row_key
from server.observability import degradations

log = logging.getLogger(__name__)


class ServedFlags(TypedDict):
    """The widening flags a leg predicate takes."""

    include_duplicates: bool
    include_superseded: bool
    include_proposed: bool


def hide_superseded(input: Any) -> bool:
    """Whether this read hides `superseded` rows: always, unless the caller
    asked for them (`include_superseded`)."""
    return not bool(getattr(input, "include_superseded", False))


def served_flags(input: Any) -> ServedFlags:
    """The two widening flags a leg predicate takes, from one request: the
    keyword form `served_status_sql` / `SearchQuery` accept."""
    from server.memory.app.served_duplicates import hide_duplicates

    return ServedFlags(
        include_duplicates=not hide_duplicates(input),
        include_superseded=not hide_superseded(input),
        # Proposals are served only to a read that asks; no
        # deployment switch serves them to everyone.
        include_proposed=bool(getattr(input, "include_proposed", False)),
    )


def _is_superseded_fact(h: Any) -> bool:
    return (
        str(getattr(h, "status", "") or "") == "superseded"
        and (getattr(h, "source", "fact") or "fact") == "fact"
        and not str(getattr(h, "memory_key", "") or "").startswith("chunk:")
    )


def named_successor(m: Any) -> str:
    """The row that replaced a superseded hit, as the hit carries it (`superseded_by`): what
    its line names (`superseded_label`). '' for a hit that is not superseded and for one
    that names none."""
    if str(getattr(m, "status", "") or "") != "superseded":
        return ""
    return str(getattr(m, "superseded_by", "") or "")


def superseded_label(m: Any, *, label: Callable[[str], str] = str) -> str:
    """The inline note a superseded memory line carries so a reader states
    the value as history, never as current: `[superseded <date>; replaced by
    <key>]` — the date and the successor only when the row knows them. A hit of a search
    at another time (`matched_on`) shows no date: its `superseded_at` is when the key's
    next version was committed, not when the fact was replaced. `m` is a hit or its dump.
    `label` is how the successor's key prints: as stored for a reader that reads the
    successor by it, and by the fence's label rule (`prompt_fence.printed_key`) on a
    line of a prompt, where a key is its writer's text outside every fence."""
    if isinstance(m, Mapping):
        m = SimpleNamespace(**m)
    if str(getattr(m, "status", "") or "") != "superseded":
        return ""
    at = "" if getattr(m, "matched_on", None) else str(getattr(m, "superseded_at", "") or "")[:10]
    by = named_successor(m)
    parts = ["superseded" + (f" {at}" if at else "")]
    if by:
        parts.append(f"replaced by {label(by)}")
    return "[" + "; ".join(parts) + "]"


def supports_history(
    hit: Any, check: Callable[[Any, float, bool], bool], *, explain: bool | None
) -> bool:
    """A predecessor kept only for its link still needs a current answer.
    Explain keeps low scores. A section of weak evidence keeps its warnings."""
    warned = hit.below_threshold and not hit._kept_warning
    if hit.governed or (explain and (hit.status == "active" or not warned)):
        return True
    named = bool(hit.score_components.get("named_match")) and not (
        hit._code_settled or code_change.moved_for_stale_code(hit)
    )
    return check(hit, 1.0 if warned else 0.0, named)


def replaced_facts[RowT](
    rows: Sequence[RowT], kept: Sequence[RowT], beside: Sequence[Any] = ()
) -> list[RowT]:
    """The replaced facts of `rows` a similarity step serves although it does not pass them,
    in their order: each whose successor is in `kept`, the rows the step passes, or in
    `beside`, the page's rows it does not judge. A question that names only the new value is
    far from the old one, and the stored link says the old one is about it. A fact found
    this way speaks for the one it replaced in turn. The successor is a row of the key
    `superseded_by` names, in the fact's namespace and, for a fact of one user, of that
    user. Rows are hits or their dumps. A step puts these after `kept`, so that a later cut
    to the first rows (`verdict_leads`) takes them before a current fact."""
    found = _replaced_by(rows, kept, beside)
    return [h for h in rows if id(h) in found]


def after_successors[RowT](
    rows: list[RowT], kept: Sequence[RowT], beside: Sequence[Any]
) -> list[RowT]:
    """A weak fact may rank above the decision that qualifies it. Delay
    just that fact until the reader has seen its successor, even on a page
    of one. Independent matches and unrelated rows keep their order."""
    links = _replaced_by(rows, kept, beside)
    if not links:
        return rows
    order = {id(row): (i, 0) for i, row in enumerate(rows)}
    # Parents enter the walk before their children, including in a chain.
    for old, newer in links.items():
        if newer in order and order[old] < order[newer]:
            position, depth = order[newer]
            order[old] = (position, depth + 1)
    return sorted(rows, key=lambda row: order[id(row)])


def _replaced_by[RowT](
    rows: Sequence[RowT], kept: Sequence[RowT], beside: Sequence[Any]
) -> dict[int, int]:
    """The identity of the first qualifying successor of each weak hit."""
    passed = {id(h) for h in kept}
    behind: dict[tuple[str, str], list[RowT]] = {}
    for h in rows:
        if id(h) not in passed and (successor := _text(h, "superseded_by")):
            behind.setdefault((_text(h, "namespace"), successor), []).append(h)
    if not behind:
        return {}
    found: dict[int, int] = {}
    staying: list[Any] = [*beside, *kept]
    for h in staying:  # grows as it is read: a fact found below may have replaced another
        for old in behind.get((_text(h, "namespace"), _text(h, "memory_key")), ()):
            if id(old) not in found and speaks_for(h, old):
                found[id(old)] = id(h)
                staying.append(old)
    return found


def speaks_for(successor: Any, old: Any) -> bool:
    """Whether `old` may be served because `successor`, the fact that replaced it, was found:
    a fact kept for one user, only for a fact of that user."""
    return named(_user(old)) in (None, _user(successor))


def _text(row: Any, name: str) -> str:
    value = row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)
    return str(value or "")


def _user(row: Any) -> str:
    """The user a hit's row, or its dump's, is kept for; '' when it was not read."""
    return hit_row_key(row).user_id or _text(row, "user_id")


async def annotate_pool_superseded(ctx: Any) -> None:
    """Name the successor on every superseded hit in the pool that names its row (a keyed
    read of the heads, only when the call asked for superseded rows and one is in the pool)
    and count them in `retrieval_work` as `superseded_served`. A hit that names no row could
    match none. Fail-open: a failed read leaves the hits with their `status` and nothing
    else."""
    input = ctx.input
    if hide_superseded(input):
        return
    old = [h for h in ctx.all_hits if _is_superseded_fact(h) and names_row(h)]
    if not old:
        return
    ctx.actual_work["superseded_served"] = len(old)
    ns_default = str(input.namespace)
    scope = request_scope()
    try:
        import server.memory.store as memory_repo

        rows = await memory_repo.superseded_successors(
            input.org, [hit_row_key(h, ns_default) for h in old], scope=scope
        )
    except Exception as e:  # noqa: BLE001 — naming the successor never fails a search
        degradations.partial("memory.search", "successor_unread", e)
        log.warning("memory.search: superseded successor read failed: %s", e)
        return
    by_row = {record_row_key(r): r for r in rows}
    for h in old:
        r = by_row.get(hit_row_key(h, ns_default))
        if r is None:
            continue
        # The raw id only of a successor the read resolved inside its scope and the
        # caller's label scope, deleted or not: otherwise the id may name another user's
        # row or one the caller's labels hide, which answers as one no row holds.
        h.superseded_by = r.successor_key or (r.superseded_by if r.successor_read else "")
        h.superseded_at = r.superseded_at


async def shown_successors(org: str, namespace: str, rows: list[Any]) -> dict[str, str]:
    """memory_id -> the `superseded_by` id a read may show for each row: the id of a
    successor whose newest row, live or deleted and of any status, resolves inside the
    read's scope and the request's label scope (`read_ids_in_scope`), '' otherwise, as a
    search names a superseded hit's successor. An id outside them may name another user's
    row or one the caller's labels hide, so one no row holds reads alike. One read, none
    when no row names a successor."""
    ids = {str(r.memory_id): str(getattr(r, "superseded_by", "") or "") for r in rows}
    if not any(ids.values()):
        return ids
    import server.memory.store as memory_repo

    seen = await memory_repo.read_ids_in_scope(
        org, [namespace], [s for s in ids.values() if s], scope=request_scope()
    )
    return {mid: (s if s in seen else "") for mid, s in ids.items()}
