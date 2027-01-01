"""The search overlay: under the Postgres authority, memory.search reads its namespaces'
gap, the revisions ClickHouse may not hold yet or, on self-managed replicas, may not show on
every replica yet, from Postgres before any leg (`pg_memory.gap`), and the fact leg scores
their search documents beside its own rows (`server.memory.app.retrieval.gap_leg`) instead
of waiting for the publication lanes or the confirm. A namespace whose rows the caller's
label scope may leave out is not overlaid: the search waits there for the revisions the
caller reads, and in each derived shadow whose label sets it reads, for the caller's own
(`admit`). docs/architecture/storage-authority.md, "Search".
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext
from typing import TYPE_CHECKING

from server.core import request_work, unconfirmed
from server.core.diagnostics import private_work
from server.identity.app.request_scope import request_scope
from server.memory.app.pg_delivery import search_document, served_row
from server.memory.app.retrieval import gap_leg
from server.memory.app.search import pg_validation
from server.memory.domain.search_types import Overlay
from server.memory.store import pg_memory
from server.memory.store.rows import KeyInNamespace, key_in_namespace
from server.settings import settings

if TYPE_CHECKING:
    from server.core.label_scope import LabelScope
    from server.identity.domain.read_scope import ReadFilters

# The targets that change what a key's search document is: a new one, or the retirement
# of the vectors below a revision that has none.
_DOCUMENT = pg_memory.SEARCH_DOC | pg_memory.OLD_VECTORS


async def admit(
    org: str, namespaces: Sequence[str], cap_s: float | None
) -> tuple[dict[str, Overlay], bool]:
    """Each namespace's overlay, for those whose gap changes a search document, and whether
    the rest of the pass reads sequentially, which any marker the gap read saw makes it. A
    namespace past the cap that holds an owed delivery is waited for, within `cap_s` when
    set, and on self-managed replicas the markers of the namespaces in `gap.unread` or with
    a marked revision the overlay cannot score are confirmed (`pg_validation.admit_seen`).
    A parked live head the overlay does not serve is named in `degraded`. Under ClickHouse
    alone nothing is read. storage-authority.md, "Search".

    The caller's label scope (`pg_validation.caller_scope`) decides, before any read, which
    namespaces have a gap read. One whose rows it may leave out (`LabelScope.leaves_out`)
    has none: which of its deliveries the caller reads is told by their journal rows, which
    the gap statement does not read, so its cap would count, and its wait wait for, writes
    the caller may not read. The search waits there for the revisions the caller reads
    alone (`pg_validation.admit_readable`, as private work), on one deadline with the
    namespaces it overlays, and names a parked live head the caller reads.

    The legs also serve the rows of each derived shadow of its namespaces that the scope
    reads a label set of (`split_by_scope`'s `own`), where a labelled write is stored, and
    which has no gap read either: the search waits there for the caller's own revisions
    alone, found by their writer (`pg_validation.admit_own`, as private work), on the same
    deadline, so a search right after the caller's labelled write reads it, and names a
    parked live head of the caller's there. Another writer's revision there holds nothing,
    whoever may read it, as in every other read made for a caller. Past the deadline the
    wait answers 503 PROJECTION_BEHIND, as the others do.

    The request's read scope (`request_scope`) narrows the gap and the wait over the
    revisions the caller reads too: under `own_user` or `own_session` the gap, its cap, its
    markers and the parked heads it names are the caller's user's or session's revisions
    alone (`pg_memory.gap`'s `read`), and that wait follows those alone (`admit_readable`'s
    `read`), so another user's or session's write neither pushes a namespace past the cap
    nor names `writes_parked`."""
    scope = await pg_validation.caller_scope(org, namespaces)
    if scope is None:  # no Postgres authority
        return {}, False
    read = request_scope()
    split = pg_validation.split_by_scope(namespaces, scope)
    if not split.apart and not split.own:
        return await _overlaid(org, namespaces, cap_s, scope=scope, read=read)
    deadline = pg_validation.wait_deadline(None, cap_s)
    whole = split.whole
    overlays, sequential = (
        await _overlaid(org, whole, cap_s, deadline, scope=scope, read=read)
        if whole
        else ({}, False)
    )
    readable = await pg_validation.admit_readable(
        org,
        split.apart,
        owed=pg_memory.SEARCHED,
        scope=scope,
        deadline=deadline,
        parked="heads",
        read=read,
    )
    own = await pg_validation.admit_own(
        org, split.own, owed=pg_memory.SEARCHED, deadline=deadline, parked="heads"
    )
    return overlays, readable or own or sequential


async def _overlaid(
    org: str,
    namespaces: Sequence[str],
    cap_s: float | None,
    deadline: float | None = None,
    *,
    scope: LabelScope,
    read: ReadFilters,
) -> tuple[dict[str, Overlay], bool]:
    """`admit` over namespaces the caller reads whole, from their gap; `deadline`, as
    `pg_validation.admit_seen` takes it. The gap read takes every one of `namespaces` by its
    name, with no label condition and no scope, so the request holds its store figures back
    first wherever the org may hold a labelled row (`request_work.withhold_store_parts_in`).
    Under a narrowed read scope (`read`) its statements pass over every delivery of those
    namespaces to find the caller's, so they run as private work, as a wait over the
    revisions a caller reads does; a namespace past the cap, or whose deliveries past it are
    all parked, is waited for by the caller's revisions alone, under `scope` and `read`
    (`pg_validation.admit_readable`), not at its barrier, once the markers of the
    namespaces it does not overlay are confirmed, on the same deadline."""
    await request_work.withhold_store_parts_in(org)
    listing = await unconfirmed.listing()
    with private_work(logs_after=True) if read.narrowed else nullcontext():
        gap = await pg_memory.gap(
            org, namespaces, settings.pg_search_overlay_rows, listing, read=read
        )
    overlays = {}
    confirm = set(gap.unread)
    for namespace, rows in gap.rows.items():
        overlay = overlay_of(rows)
        if _parked_unserved(rows, overlay):
            pg_validation.note_parked()
        if _marked_unscored(rows):
            confirm.add(namespace)
        if overlay.replaced:
            overlays[namespace] = overlay
    behind = {} if read.narrowed else gap.over
    apart = sorted(gap.over.keys() | set(gap.parked)) if read.narrowed else []
    if apart:
        deadline = pg_validation.wait_deadline(deadline, cap_s)
    # The confirm goes first: the wait over the caller's revisions reads the markers again,
    # and a namespace holding more than it reads, which this confirm deletes, holds it.
    seen = pg_memory.Barrier(behind, marked=max((gap.markers[n] for n in confirm), default=0))
    waited = await pg_validation.admit_seen(
        org,
        sorted(confirm | behind.keys()),
        seen,
        listing,
        cap_s,
        parked="heads",
        deadline=deadline,
    )
    readable = bool(apart) and await pg_validation.admit_readable(
        org,
        apart,
        owed=pg_memory.SEARCHED,
        scope=scope,
        deadline=pg_validation.wait_deadline(deadline, cap_s),  # the one taken above
        parked="heads",
        read=read,
    )
    if gap.parked and not read.narrowed:
        if await pg_memory.parked_in(org, gap.parked, pg_memory.SEARCHED, "heads"):
            pg_validation.note_parked()
    return overlays, readable or waited or bool(gap.markers)


def overlay_of(rows: Sequence[pg_memory.GapRow]) -> Overlay:
    """A namespace's overlay from its gap rows. For each key, the newest revision owing a
    document change replaces the key's stored documents below its version. One owing its
    search document adds the document a lane will build for it, from the row its key's head
    still serves (`served_row`: its own, or a newer copy of it such as a pin, a touch or a
    status) when that row is live and embedded and its writer staged vectors under the
    embedder's model; the document replaces through its version. A stub, which the embedding
    worker fills later, adds nothing, as it ranks nowhere once published, and neither does a
    revision whose head serves no document; ClickHouse's row at its version, which its
    writer may have inserted itself, is kept. A revision owing only its memory row changes
    no document. A marked target counts as owed: its staged vectors stay while its marker
    stands."""
    from server.embedding import get_embedder

    model = get_embedder().model_name
    by_key: dict[KeyInNamespace, list[pg_memory.GapRow]] = {}
    for g in rows:
        by_key.setdefault(key_in_namespace(g.row), []).append(g)
    documents = []
    replaced = {}
    for key, revisions in by_key.items():
        owing = [g for g in revisions if g.targets & _DOCUMENT]
        if not owing:
            continue
        last = max(owing, key=_version)
        replaced[key] = _version(last) - 1
        if not last.targets & pg_memory.SEARCH_DOC or last.staged is None:
            continue
        row = served_row(last.row, last.head)
        if row is None or row.get("tombstoned_at") is not None or not pg_memory.embedded(row):
            continue
        document = search_document(row, last.staged, model)
        if document["embedding"]:
            documents.append(document)
            replaced[key] = int(document["version"])
    return gap_leg.overlay(documents, replaced)


def _parked_unserved(rows: Sequence[pg_memory.GapRow], overlay: Overlay) -> bool:
    """Whether a parked revision is its key's live head and the overlay adds no document of
    its key: ClickHouse may hold an older version of the key, or none."""
    served = {key_in_namespace(d) for d in overlay.documents}
    return any(
        g.parked
        and g.head is not None
        and int(g.head["version"]) == _version(g)
        and g.row.get("tombstoned_at") is None
        and key_in_namespace(g.row) not in served
        for g in rows
    )


def _marked_unscored(rows: Sequence[pg_memory.GapRow]) -> bool:
    """Whether a revision whose search document's clear left a marker has no staged vectors
    while its key's head serves a live embedded row from it: a replica may not show
    ClickHouse's document yet, and the overlay has none to score in its place. The stage was
    lost (a crash empties the UNLOGGED table; a redaction deletes it), or the clear that
    left the marker deleted it, as a build that keeps no stage for a marker does."""
    for g in rows:
        if not g.marked & pg_memory.SEARCH_DOC or g.staged is not None:
            continue
        row = served_row(g.row, g.head)
        if row is not None and row.get("tombstoned_at") is None and pg_memory.embedded(row):
            return True
    return False


def _version(g: pg_memory.GapRow) -> int:
    return int(g.row["version"])
