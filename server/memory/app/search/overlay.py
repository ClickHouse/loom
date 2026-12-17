"""The search overlay: under the Postgres authority, memory.search reads its namespaces'
gap, the revisions ClickHouse may not hold yet or, on self-managed replicas, may not show
on every replica yet, from Postgres before any leg (`pg_memory.gap`), and the fact leg
scores their search documents beside its own rows (`server.memory.app.retrieval.gap_leg`)
instead of waiting for the publication lanes or the confirm.
docs/architecture/storage-authority.md, "Search".
"""

from __future__ import annotations

from collections.abc import Sequence

from server.core import pg, unconfirmed
from server.memory.app.pg_delivery import search_document, served_row
from server.memory.app.retrieval import gap_leg
from server.memory.app.search import pg_validation
from server.memory.domain.search_types import Overlay
from server.memory.store import pg_memory
from server.memory.store.rows import KeyInNamespace, key_in_namespace
from server.settings import settings

# The targets that change what a key's search document is: a new one, or the retirement
# of the vectors below a revision that has none.
_DOCUMENT = pg_memory.SEARCH_DOC | pg_memory.OLD_VECTORS


async def admit(
    org: str, namespaces: Sequence[str], cap_s: float | None
) -> tuple[dict[str, Overlay], bool]:
    """Each namespace's overlay, for those whose gap changes a search document, and whether
    the rest of the pass reads sequentially. The gap read captures, as the barrier's
    statement does, the newest unconfirmed marker of the namespaces on a replicated
    ClickHouse, and on self-managed replicas reads the revisions whose clear left one as
    owed ones. A namespace whose gap is longer than LOOM_PG_SEARCH_OVERLAY_ROWS is not
    overlaid: while it holds an owed delivery it is waited for as at the barrier, and when
    all of its deliveries are parked it is only probed for a parked live head. The wait
    and the markers go as the barrier's do (`pg_validation.admit_seen`, no longer than
    `cap_s` when set): a marker makes the read sequential, and on self-managed replicas the
    markers of a namespace the overlay does not stand for are confirmed first: one past
    the cap, one holding a direct write's marker, and one with a marked revision the
    overlay has no document of (`_marked_unscored`). A parked revision that is its key's
    live head and gets no document from the overlay is named in `degraded`, as the barrier
    names it. Under ClickHouse alone nothing is read."""
    if not pg.enabled():
        return {}, False
    listing = await unconfirmed.listing()
    gap = await pg_memory.gap(org, namespaces, settings.pg_search_overlay_rows, listing)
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
    seen = pg_memory.Barrier(gap.over, marked=max((gap.markers[n] for n in confirm), default=0))
    waited = await pg_validation.admit_seen(
        org, sorted(confirm | gap.over.keys()), seen, listing, cap_s, parked="heads"
    )
    if gap.parked and await pg_memory.parked_in(org, gap.parked, pg_memory.SEARCHED, "heads"):
        pg_validation.note_parked()
    return overlays, waited or bool(gap.markers)


def overlay_of(rows: Sequence[pg_memory.GapRow]) -> Overlay:
    """A namespace's overlay from its gap rows. For each key, the newest revision owing a
    document change replaces the key's stored documents below its version. One owing its
    search document adds the document a lane will build for it, from the row its key's head
    still serves (`served_row`: its own, or a newer copy of it such as a pin, a touch or a
    status) when that row is live and embedded and its writer staged vectors under the
    embedder's model; the document replaces through its version. A stub, which the
    embedding worker fills later, adds nothing, as it ranks nowhere once published, and
    neither does a revision whose head serves no document; ClickHouse's row at its
    version, which its writer may have inserted itself, is kept. A revision owing only its
    memory row changes no document. A marked target counts as owed: its staged vectors
    stay while its marker stands."""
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
    """Whether a revision whose search document's clear left a marker has no staged
    vectors while its key's head serves a live embedded row from it: a replica may not
    show ClickHouse's document yet, and the overlay has none to score in its place (the
    stage was lost, or the revision was marked before the clear that emptied its
    delivery)."""
    for g in rows:
        if not g.marked & pg_memory.SEARCH_DOC or g.staged is not None:
            continue
        row = served_row(g.row, g.head)
        if row is not None and row.get("tombstoned_at") is None and pg_memory.embedded(row):
            return True
    return False


def _version(g: pg_memory.GapRow) -> int:
    return int(g.row["version"])
