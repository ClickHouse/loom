"""The line of work a request serves, and the scoped memories it leaves out or labels.

The automatic surfaces (the startup primer, `context.pack`, `memory.for_file`, the memory
stack, the procedures a pack or the stack matches, and `loom_search` unless it asks for
`include_scoped`) serve a row scoped to a session, a branch or a person only on that line
(`fact_scope.in_line`): in SQL where the surface reads rows itself, here where it serves
search hits. A hit whose row tags were not read is left out and noted as a partial answer
(`fact_scope_unverified`): a scoped row is never served for want of its tags. A branch row
written before its branch merged is off the line (`scope_ended.branch_merged_at`). The
explicit reads serve every row, labelled.

Every automatic surface but `loom_search` also leaves out an undecided memory and one
tagged only with repositories the request does not name (`drop_unsettled`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import Any

from server.core.datetimes import parse_iso_dt
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app import scope_ended
from server.memory.app.provenance import session_owner
from server.memory.app.search_tag_filter import stored_row
from server.memory.domain import fact_scope, memory_stage, served_label
from server.memory.domain.context_block import is_tier0
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.request_repo import (
    current_request_branch,
    current_request_lineage,
    current_request_repo,
)
from server.observability import degradations
from server.observability.metrics import record_memory_drop

# The hits a pack's search is asked for beyond its limit, so the ones dropped after the cut
# do not leave it short: the undecided ones, and at session start the refuted and set-aside
# ones.
UNSETTLED_SLACK = 5  # not a setting: a few more rows scored by the same search
# And for the ones off the request's line. A read that drops both after its cut asks for both.
OUT_OF_LINE_SLACK = 5  # not a setting: room for scoped hits a pack drops


def _person(org: str) -> str:
    """The 16 hex digits of the session owner's person tag; "" with no owner."""
    owner = session_owner()
    return fact_scope.person_tag(org, owner)[len(fact_scope.PERSON_PREFIX) :] if owner else ""


async def current_serve_line(org: str, namespace: str) -> ServeLine:
    """The line of the request addressed to (`org`, `namespace`): its lineage, repository
    and branch headers (a branch only with a repository), when that branch merged, and its
    session owner."""
    repo = current_request_repo()
    branch = current_request_branch() if repo else ""
    return ServeLine(
        lineage=current_request_lineage(),
        repo=repo,
        branch=branch,
        person=_person(org),
        branch_merged_at=(
            await scope_ended.branch_merged_at(org, namespace, repo, branch) if branch else None
        ),
    )


def _get(hit: Any, name: str) -> Any:
    return hit.get(name) if isinstance(hit, Mapping) else getattr(hit, name, None)


def on_line(hit: Any, line: ServeLine) -> bool | None:
    """Whether a request on `line` is served `hit`: None when the tags of its memory row
    were not read, True for a hit that serves no memory row a scope can hold."""
    stored = stored_row(hit)
    if stored is None:
        return True
    if stored[0] is None:
        return None
    return fact_scope.in_line(stored[0], stored[1], line, created_at=stored[2])


def drop_out_of_line(hits: list[Any], line: ServeLine, *, op: str, surface: str) -> int:
    """Remove from `hits`, in place, the memories a request on `line` is not served, and
    a memory whose tags were not read; how many were removed. `surface` names the
    serving path in the drops metric."""
    kept: list[Any] = []
    unread = 0
    for hit in hits:
        served = on_line(hit, line)
        if served:
            kept.append(hit)
        elif served is None:
            unread += 1
    dropped = len(hits) - len(kept)
    if unread:
        degradations.partial(op, "fact_scope_unverified", f"{unread} hit(s) without tags")
    if dropped:
        hits[:] = kept
        record_memory_drop(stage=fact_scope.DROP_STAGE, reason=surface, n=dropped)
    return dropped


def settled(hit: Any, repo_tags: Collection[str]) -> bool:
    """Whether `hit` is decided, or needs no decision, and holds for the repositories
    `repo_tags`. A row (a dict) is judged by its columns, a search hit by its `stage`."""
    stage = memory_stage.row_stage(hit) if isinstance(hit, Mapping) else _get(hit, "stage")
    stored = stored_row(hit)
    tags = (stored[0] if stored else None) or ()
    return stage != "undecided" and fact_scope.same_repository(tags, repo_tags)


def drop_unsettled(hits: list[Any], repo_tags: Collection[str], *, surface: str) -> None:
    """Remove from `hits`, in place, the undecided memories and the ones tagged only with
    repositories other than `repo_tags`, counted as `drop_out_of_line` counts its own."""
    kept = [hit for hit in hits if settled(hit, repo_tags)]
    if dropped := len(hits) - len(kept):
        hits[:] = kept
        record_memory_drop(stage=fact_scope.DROP_STAGE, reason=surface, n=dropped)


def pack_hits(
    found: list[Any],
    taken_up: list[Any],
    line: ServeLine,
    *,
    repo_tags: Collection[str],
    top_k: int,
) -> tuple[list[Any], list[Any]]:
    """context.pack's memory hits on `line`, decided and of the repositories `repo_tags`.
    The search asked for a few more, so the hits left out do not leave the pack short, and
    the home hits are cut back to `top_k`, in order. A computed or derived row is not
    counted (`is_tier0`): the search serves those on top of its `top_k` rows. The
    search dropped the undecided home hits before its verdict, judged the taken-up hits
    before it cut them (`MemorySearchInput._serve_line`), and every hit's repository in its
    statements (`_repo_tags`); they are judged again here, on the tags the head read
    gave."""
    for hits in (found, taken_up):
        drop_out_of_line(hits, line, op="context.pack", surface="context_pack")
        drop_unsettled(hits, repo_tags, surface="context_pack")
    kept: list[Any] = []
    ranked = 0
    for hit in found:
        if is_tier0(hit):
            kept.append(hit)
        elif ranked < top_k:
            kept.append(hit)
            ranked += 1
    return kept, taken_up


async def drop_off_line_search_hits(
    org: str, namespace: str, hits: list[Any], include_scoped: bool
) -> None:
    """`loom_search`'s memory hits, in place: the ones off the request's line leave
    unless the call asked for `include_scoped`, which serves them labelled, an ended one
    as ended."""
    if include_scoped:
        await mark_ended(org, namespace, hits, op="search.query")
    else:
        line = await current_serve_line(org, namespace)
        drop_out_of_line(hits, line, op="search.query", surface="loom_search")


async def mark_ended(org: str, namespace: str, items: Sequence[Any], *, op: str) -> bool:
    """`scope_ended.mark_ended` on the request's line, which is read (its branch's merge
    with it) only when an item is kept for a session or a branch, the only items marked.
    Whether it set a label."""
    if not any(item.fact_scope in ("session", "branch") for item in items):
        return False
    line = await current_serve_line(org, namespace)
    return await scope_ended.mark_ended(org, namespace, items, line, op=op)


def _owner_label(org: str, tags: Sequence[str], actor: str, person: str) -> str:
    """The label of a person row: the caller's own when `person` (the caller's 16 hex)
    is the row's, else named by its writer `actor` when the writer is the row's person.
    A caller's revision records the reviser as `actor`, so a row a teammate revised reads
    `(applies to one person)`."""
    if person and fact_scope.PERSON_PREFIX + person in tags:
        return served_label.scope_label("person", here=True, owner_is_caller=True)
    owner = actor if actor and fact_scope.person_tag(org, actor) in tags else ""
    return served_label.scope_label("person", here=False, owner=owner.removeprefix("human:"))


def person_label(org: str, tags: Sequence[str], actor: str) -> str:
    """The label of a person row read explicitly, "" for any other row: whose it is,
    which only the server can tell (the tag is a hash of the session owner)."""
    if fact_scope.fact_scope_of(tags) != "person":
        return ""
    return _owner_label(org, tags, actor, _person(org))


def mark_hits(org: str, hits: Sequence[_MemorySearchHit], line: ServeLine) -> None:
    """Set the scope label each scoped or private search hit of `org` prints
    (`fact_scope_label`), on `line`. The transports print hits as dicts, so the label is
    computed here, where the line is known. Reads nothing: the label is judged on the stored
    tags `fact_scope` came from (`_scope_tags`), never the wire `tags`, and another person's
    row is named by the writer its head read gave (`_row_actor`, `_owner_label`), reading
    `(applies to one person)` when no head was read."""
    for hit in hits:
        tags = hit._scope_tags
        if tags is None:
            continue
        if hit.fact_scope == "person":
            hit.fact_scope_label = _owner_label(org, tags, hit._row_actor or "", line.person)
        elif hit.fact_scope != "everywhere":
            session = hit._row_identity[2] if hit._row_identity else hit.session_id
            hit.fact_scope_label = served_label.scope_label(
                hit.fact_scope,
                here=fact_scope.in_line(tags, session, line),
                branch=hit.fact_branch,
                written=served_label.written_day(parse_iso_dt(hit.created_at)),
            )
        hit.fact_scope_label = served_label.note_label(hit.fact_scope_label, private=hit.private)


def line_scope_label(tags: Sequence[str]) -> str:
    """The scope label a line of an automatic surface prints for a row with `tags`. An
    automatic surface serves only rows on the request's line, so a session row is this
    session's and a person row the caller's; a private note's label ends in `private`."""
    scope, branch = fact_scope.wire_of(tags)
    label = served_label.scope_label(scope, here=True, branch=branch, owner_is_caller=True)
    return served_label.note_label(label, private=bool(fact_scope.private_to(tags)))


def printed_scope_label(hit: Any) -> str:
    """The scope label a line of an automatic surface prints for a hit: the one
    `mark_hits` set, else that of the tags the line was served on (`line_scope_label`): a
    listed row's, a memory.for_file row's, or a search hit's `stored_row` tags, never its
    wire `tags`, which can lag the head."""
    if label := _get(hit, "fact_scope_label"):
        return str(label)
    row = getattr(hit, "row", None)
    if row is not None:
        return line_scope_label(row.tags or ())
    stored = stored_row(hit)
    return line_scope_label(stored[0]) if stored and stored[0] is not None else ""
