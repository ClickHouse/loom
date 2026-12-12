"""The line of work a request serves, and the scoped memories it leaves out or labels.

The automatic surfaces (the startup primer, `context.pack`, `memory.for_file`, the memory
stack and `loom_search` unless it asks for `include_scoped`) serve a row scoped to a
session, a branch or a person only on that line (`fact_scope.in_line`): in SQL where the
surface reads rows itself, here where it serves search hits. A hit whose row tags were not
read is left out and noted as a partial answer (`fact_scope_unverified`): a scoped row is
never served for want of its tags. The explicit reads serve every row, labelled.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.provenance import session_owner
from server.memory.app.search_tag_filter import tagged_row_hit
from server.memory.domain import fact_scope, served_label
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.request_repo import (
    current_request_branch,
    current_request_lineage,
    current_request_repo,
)
from server.memory.domain.search_types import is_shared_row
from server.observability import degradations
from server.observability.metrics import record_memory_drop


def _person(org: str) -> str:
    """The 16 hex digits of the session owner's person tag; "" with no owner."""
    owner = session_owner()
    return fact_scope.person_tag(org, owner)[len(fact_scope.PERSON_PREFIX) :] if owner else ""


async def current_serve_line(org: str, namespace: str) -> ServeLine:
    """The line of the request addressed to (`org`, `namespace`): its lineage, repository
    and branch headers (a branch only with a repository) and its session owner."""
    repo = current_request_repo()
    return ServeLine(
        lineage=current_request_lineage(),
        repo=repo,
        branch=current_request_branch() if repo else "",
        person=_person(org),
    )


def _get(hit: Any, name: str) -> Any:
    return hit.get(name) if isinstance(hit, Mapping) else getattr(hit, name, None)


def _stored_row(hit: Any) -> tuple[Sequence[str] | None, str] | None:
    """(tags, session id) of the memory row a hit serves, tags None when no read stamped
    them (`_row_tags`: a leg, or the `include_tags` point read); None for a hit that serves
    no memory row a scope can hold: a chunk, a digest or another derived hit, and a shared
    copy (`loom.shared` holds no tags). A listed row (`row`) and a memory.for_file row (a
    dict) carry their own. A search hit's wire `tags` are never read: a failed point read
    leaves them [], which would serve the row as unscoped."""
    if isinstance(hit, Mapping):
        return hit.get("tags"), str(hit.get("session_id") or "")
    row = getattr(hit, "row", None)
    if row is not None:
        return row.tags, row.session_id
    if not tagged_row_hit(hit) or is_shared_row(hit) or getattr(hit, "governed", None):
        return None
    identity = getattr(hit, "_row_identity", None)
    return (
        getattr(hit, "_row_tags", None),
        identity[2] if identity else str(getattr(hit, "session_id", "") or ""),
    )


def drop_out_of_line(hits: list[Any], line: ServeLine, *, op: str, surface: str) -> int:
    """Remove from `hits`, in place, the memories a request on `line` is not served, and
    a memory whose tags were not read; how many were removed. `surface` names the
    serving path in the drops metric."""
    kept: list[Any] = []
    unread = 0
    for hit in hits:
        stored = _stored_row(hit)
        if stored is None:
            kept.append(hit)
        elif stored[0] is None:
            unread += 1
        elif fact_scope.in_line(stored[0], stored[1], line):
            kept.append(hit)
    dropped = len(hits) - len(kept)
    if unread:
        degradations.partial(op, "fact_scope_unverified", f"{unread} hit(s) without tags")
    if dropped:
        hits[:] = kept
        record_memory_drop(stage="fact_scope", reason=surface, n=dropped)
    return dropped


def pack_hits(
    found: list[Any], taken_up: list[Any], line: ServeLine, *, top_k: int
) -> tuple[list[Any], list[Any]]:
    """context.pack's memory hits on `line`, the home ones cut to `top_k`: the search
    asked for a few more, so the hits left out do not leave the pack short."""
    drop_out_of_line(found, line, op="context.pack", surface="context_pack")
    drop_out_of_line(taken_up, line, op="context.pack", surface="context_pack")
    return found[:top_k], taken_up


async def drop_scoped_search(
    org: str, namespace: str, hits: list[Any], include_scoped: bool
) -> None:
    """`loom_search`'s memory hits, in place: the ones off the request's line leave
    unless the call asked for `include_scoped`, which serves them labelled."""
    if not include_scoped:
        line = await current_serve_line(org, namespace)
        drop_out_of_line(hits, line, op="search.query", surface="loom_search")


def _owner_label(tags: Sequence[str], actor: str, person: str) -> str:
    """The label of a person row: the caller's own when `person` (the caller's 16 hex)
    is the row's, else its writer's."""
    mine = bool(person) and fact_scope.PERSON_PREFIX + person in tags
    return served_label.scope_label(
        "person", here=mine, owner_is_caller=mine, owner=actor.removeprefix("human:")
    )


def person_label(org: str, tags: Sequence[str], actor: str) -> str:
    """The label of a person row read explicitly, "" for any other row: whose it is,
    which only the server can tell (the tag is a hash of the session owner)."""
    if fact_scope.fact_scope_of(tags) != "person":
        return ""
    return _owner_label(tags, actor, _person(org))


def _written(created_at: str) -> str:
    """`12 Dec` for an ISO time, "" when it reads as none."""
    try:
        at = datetime.fromisoformat(created_at)
    except ValueError:
        return ""
    return f"{at.day} {at:%b}"


def mark_hits(hits: Sequence[_MemorySearchHit], line: ServeLine) -> None:
    """Set the scope label each scoped search hit prints (`fact_scope_label`), on `line`.
    The transports print hits as dicts, so the label is computed here, where the line is
    known. Reads nothing: another person's row is named by the writer its head read gave
    (`_row_actor`), and reads `(applies to one person)` when no head was read."""
    for hit in hits:
        if hit.fact_scope == "everywhere":
            continue
        tags = hit._row_tags if hit._row_tags is not None else hit.tags or []
        if hit.fact_scope == "person":
            hit.fact_scope_label = _owner_label(tags, hit._row_actor or "", line.person)
            continue
        session = hit._row_identity[2] if hit._row_identity else hit.session_id
        hit.fact_scope_label = served_label.scope_label(
            hit.fact_scope,
            here=fact_scope.in_line(tags, session, line),
            branch=hit.fact_branch,
            written=_written(hit.created_at),
        )


def printed_scope_label(hit: Any) -> str:
    """The scope label a line of an automatic surface prints: the one `mark_hits` set,
    else that of the served row's tags. An automatic surface serves only rows on the
    request's line, so a session row is this session's and a person row the caller's."""
    if label := _get(hit, "fact_scope_label"):
        return str(label)
    row = getattr(hit, "row", None)
    tags = row.tags if row is not None else _get(hit, "tags")
    scope, branch = fact_scope.wire_of(tags or ())
    return served_label.scope_label(scope, here=True, branch=branch, owner_is_caller=True)
