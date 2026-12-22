"""What a caller is shown of a chat source's channels in the answers of
`knowledge.source.list`, `inspect` and `update` (docs/architecture/document-sources.md,
A private container in listings): each channel is judged by `catalog_card.visible_item`,
the rule the catalogue judges its items by, and counted from the catalogue's count rows.

A reader whose access list admits a mirrored channel's copies sees the channel in full,
counted over the copies that admit it; a platform admin sees every channel, counted over
every copy; a namespace admin the copies do not admit sees a private channel's name and
state alone (`listing_visibility.NAME_ONLY_FIELDS`), and anyone else nothing of it. A
source shown to every reader of its namespace shows them each channel it reads, counted
over every copy; a followed channel whose copies a source of private channels does not
keep (waiting for its notice, left out by the follow limit before it was read, read by an
older source, stopped) is private. The items and the follow block name channels too: a
channel item is projected as its channel is, and the follow item and the channel names of
the follow block of a source of private channels go only to an admin.

A mirrored source's counts live in its namespace's mirror. They are read as the catalogue
reads them (`catalog.read_mirrored`): once the request's mirror plan is prepared, which
marks the request, only for a platform admin or a source the plan binds, inside the
private scope, each access list judged by `ReadPlan.admits`. A count that cannot be read,
or an access list that cannot be judged, admits nobody and counts nothing
(`container_counts_unread`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.auth import authz
from server.auth.context import current_auth
from server.core.request_work import mark_mirrored
from server.knowledge.api.models_sources import KnowledgeSourceChannel
from server.knowledge.app import source_access
from server.knowledge.app.source_access import ReadPlan
from server.knowledge.domain import listing_visibility, slack_follow
from server.knowledge.domain.catalog_card import (
    CHANNEL_ITEM,
    Viewer,
    Visibility,
    counted_per_item,
    private_item,
    visible_item,
)
from server.knowledge.domain.sources import (
    CHAT_KIND,
    NAMESPACE_ACCESS,
    KnowledgeSource,
    channel_items,
    private_slack,
)
from server.knowledge.store.catalog import ShownStat
from server.observability import degradations
from server.settings import settings


@dataclass(frozen=True, slots=True)
class ItemsView:
    """What one caller is shown of one chat source's channels, by channel id: how much of
    each (`visibility`; a channel it does not hold is hidden), the copies of each it may
    count (`documents`), the listing state of a mirrored source's access lists ('' for
    another source), and whether its follow item and follow block may name channels and
    patterns (`names`)."""

    visibility: Mapping[str, Visibility]
    documents: Mapping[str, int]
    listing_state: str
    names: bool


@dataclass(frozen=True, slots=True)
class _Counts:
    """One source's copies per channel key: over every count row, and over the rows whose
    access list admits the caller."""

    every: Mapping[str, int]
    admitted: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class Seen:
    """What one caller may see of the channels of its namespace's chat sources: whether it
    reads as a platform admin, the sources whose channels it reads as an admin of the
    namespace (`admin_of`, by source id), the op whose answer it is (which names a
    degraded read), the mirror plan that judged its counts, and each source's counts by
    source id, absent for one whose copies were not counted or could not be read."""

    platform_admin: bool
    admin_of: frozenset[str]
    op: str
    plan: ReadPlan | None = None
    counts: Mapping[str, _Counts] = field(default_factory=dict)

    def view(self, src: KnowledgeSource, channels: Sequence[KnowledgeSourceChannel]) -> ItemsView:
        """What the caller is shown of `src`'s `channels`, as `channels_answer` built them."""
        mirrored = src.access != NAMESPACE_ACCESS
        private_source = private_slack(src)
        counts = self.counts.get(src.source_id)
        viewer = Viewer(
            namespace_admin=src.source_id in self.admin_of, platform_admin=self.platform_admin
        )
        every_row = viewer.platform_admin or not mirrored
        visibility: dict[str, Visibility] = {}
        documents: dict[str, int] = {}
        for c in channels:
            key = CHANNEL_ITEM + c.id
            admitted = counts is not None and counts.admitted.get(key, 0) > 0
            private = private_item(mirrored=mirrored, private_source=private_source, held=_held(c))
            shown = visibility[c.id] = visible_item(private, mirrored, admitted, viewer)
            if shown == "full" and counts is not None:
                documents[c.id] = (counts.every if every_row else counts.admitted).get(key, 0)
        return ItemsView(
            visibility,
            documents,
            source_access.listing_state(self.plan, src) if mirrored else "",
            names=not private_source or viewer.namespace_admin or viewer.platform_admin,
        )


async def read(
    org: str,
    namespace: str,
    sources: Sequence[KnowledgeSource],
    *,
    admin: Callable[[KnowledgeSource], Awaitable[bool]],
    plan: ReadPlan | None = None,
    op: str,
) -> Seen:
    """What the caller may see of the channels of the chat sources among `sources`, all of
    `namespace`: whether it reads as a platform admin, which of them it reads as an admin
    of the namespace (`admin`, asked of each source of private channels, the one kind it
    changes anything for), and their copies counted per channel. A mirrored source's
    counts are judged by `plan`, prepared here when the caller holds none. `op` names a
    degraded read."""
    chat = [s for s in sources if s.kind == CHAT_KIND]
    platform_admin = settings.auth_actually_required() and authz.is_platform_admin(current_auth())
    admin_of = frozenset([s.source_id for s in chat if private_slack(s) and await admin(s)])
    if not chat:
        return Seen(platform_admin, admin_of, op, plan)
    if plan is None and any(s.access != NAMESPACE_ACCESS for s in chat):
        plan = await source_access.prepare(org, [namespace])
    counts = await _counts(org, namespace, chat, platform_admin, plan, op=op)
    return Seen(platform_admin, admin_of, op, plan, counts)


async def update_view(
    src: KnowledgeSource, channels: Sequence[KnowledgeSourceChannel]
) -> ItemsView:
    """What the admin who sent an update of `src` is shown of its `channels` and the items
    that name them, as list and inspect show them to an admin (`sources._channel_admin`):
    the update asked for the admin grant, so a source every reader of the namespace reads
    shows its channels to that admin, sign-in off included, and a mirrored one where an
    admin may read a listing at all (`source_access.admin_reads_listing`), on a request
    that can be marked."""

    async def admin(s: KnowledgeSource) -> bool:
        if s.access == NAMESPACE_ACCESS:
            return True
        return source_access.admin_reads_listing(current_auth(), s) and mark_mirrored()

    seen = await read(src.org, src.namespace, [src], admin=admin, op="knowledge.source.update")
    return seen.view(src, channels)


def item_channels(items: Iterable[Mapping[str, Any]]) -> list[KnowledgeSourceChannel]:
    """The channel items of `items` as channels a view judges, by id: an answer that names
    a channel item with no entry of its own (one a card update leaves, one an update
    removes) projects it as list and inspect project the channel."""
    return [KnowledgeSourceChannel(id=str(i["id"])) for i in channel_items(items)]


def apply_channels(
    channels: Sequence[KnowledgeSourceChannel], view: ItemsView
) -> list[KnowledgeSourceChannel]:
    """`channels` as `view`'s caller is shown them, each with its count and its source's
    listing state; a hidden one is left out."""
    out = []
    for c in channels:
        shown = view.visibility.get(c.id, "hidden")
        counted = {"documents": view.documents.get(c.id), "listing_state": view.listing_state}
        if shown == "full":
            out.append(c.model_copy(update=counted))
        elif (entry := listing_visibility.project(c.model_dump() | counted, shown)) is not None:
            out.append(KnowledgeSourceChannel.model_validate(entry))
    return out


def apply_items(items: Sequence[Mapping[str, Any]], view: ItemsView) -> list[dict[str, Any]]:
    """A chat source's `items` as `view`'s caller is shown them: each channel item as its
    channel is, and the follow item, whose patterns name channels, only where `names`."""
    out = []
    for item in items:
        if item.get("type") != "channel":
            if view.names:
                out.append(dict(item))
            continue
        visibility = view.visibility.get(str(item.get("id") or ""), "hidden")
        if (shown := listing_visibility.project_item(item, visibility)) is not None:
            out.append(shown)
    return out


def _held(c: KnowledgeSourceChannel) -> bool:
    """Whether the source keeps channel `c`'s copies: a channel item, or a followed
    channel it reads or read before the follow limit left it out
    (`slack_follow.holds_copies`)."""
    return not c.follow or slack_follow.holds_copies(
        {"follow": c.follow, "confirmed_at": c.confirmed_at}
    )


def _summed(rows: Iterable[ShownStat]) -> dict[str, int]:
    """{channel key: copies} over `rows`, count rows of one source."""
    out: dict[str, int] = {}
    for r in rows:
        if counted_per_item(key := r["item_key"]):
            out[key] = out.get(key, 0) + int(r["documents"])
    return out


async def _counts(
    org: str,
    namespace: str,
    sources: Sequence[KnowledgeSource],
    platform_admin: bool,
    plan: ReadPlan | None,
    *,
    op: str,
) -> dict[str, _Counts]:
    """{source id: its copies per channel} of `sources`: a source shown to every reader of
    the namespace counted from its rows there, every row admitting the caller; a mirrored
    one from its rows in the namespace's mirror (`catalog.read_mirrored`), read for a
    platform admin (every row counted) and for a source `plan` binds (its rows counted
    when their access list admits the caller). A failed read leaves its sources out, and
    access lists the plan fails to judge admit nobody; `op` names both."""
    from server.knowledge.app import catalog  # it reaches this module through catalog_stats

    out: dict[str, _Counts] = {}
    shared = [s.source_id for s in sources if s.access == NAMESPACE_ACCESS]
    try:
        for sid, rows in (await catalog.counted_rows(org, namespace, shared)).items():
            every = _summed(rows)
            out[sid] = _Counts(every, every)
    except Exception as e:  # noqa: BLE001 — unread counts must not fail the source answer
        degradations.partial(op, "container_counts_unread", e)
    mirrored = [s.source_id for s in sources if s.access != NAMESPACE_ACCESS]
    if not mirrored or plan is None:
        return out
    found = await catalog.read_mirrored(
        org,
        namespace,
        mirrored,
        # The mirror read asks the platform role alone.
        Viewer(namespace_admin=False, platform_admin=platform_admin),
        ("count",),
        plan=plan,
        shows=lambda sid: platform_admin,
        op=op,
        code="container_counts_unread",
    )
    for sid, rows in found.counted().items():
        shown = [
            r for r in rows if (r["namespace"], r["source_id"], r["access_json"]) in found.admitted
        ]
        out[sid] = _Counts(_summed(rows), _summed(shown))
    return out
