"""What a caller is shown of a chat source's channels and a tracker source's teams in the
answers of `knowledge.source.list`, `inspect` and `update`
(docs/architecture/document-sources.md, A private container in listings): each channel
or team is judged by `catalog_card.visible_item`, the rule the catalogue judges its items
by, and counted from the catalogue's count rows.

A reader whose access list admits a mirrored channel's copies sees the channel in full,
counted over the copies that admit it; a platform admin sees every channel, counted over
every copy; a namespace admin the copies do not admit sees a private channel's name and
state alone (`listing_visibility.NAME_ONLY_FIELDS`), and anyone else nothing of it. A
source shown to every reader of its namespace shows them each channel it reads, counted
over every copy; a followed channel whose copies a source of private channels does not
keep (waiting for its notice, left out by the follow limit before it was read, read by an
older source, stopped) is private. The items and the follow block name channels too: a
channel item is projected as its channel is, and the follow item and the channel names of
the follow block of a source of private channels go only to an admin. A channel a propose
item offered, until a turn reads it, goes only to an admin of the namespace or a platform
admin, by name and state alone: an offer is an admin's to confirm.

A tracker team is judged as a channel is: a team of a mirrored source in full to a
reader its copies admit, counted over those copies, and to a platform admin, by name and
state alone (`listing_visibility.TEAM_NAME_ONLY_FIELDS`) to a namespace admin they do not
admit, and to no one else; on a source shown to every reader of its namespace a public
team, and a private one it reads for them, in full to every reader, counted as its last
turn counted it, and a private team it withholds or no longer sees (`linear.team_held`)
in full to a platform admin and by name to a namespace admin alone. A team item is
projected as its team is, and on a mirrored source one whose team no turn listed as a
team whose copies admit no one.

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

from server.auth import authz, reach
from server.auth.context import current_auth
from server.core.diagnostics import private_work
from server.core.request_work import mark_mirrored
from server.knowledge.api.models_sources import KnowledgeSourceChannel, KnowledgeSourceTeam
from server.knowledge.app import source_access
from server.knowledge.app.source_access import AccessSet, ReadPlan
from server.knowledge.domain import listing_visibility, slack_follow
from server.knowledge.domain.catalog_card import (
    CHANNEL_ITEM,
    TEAM_ITEM,
    Viewer,
    Visibility,
    counted_per_item,
    private_item,
    visible_item,
)
from server.knowledge.domain.kinds.linear import team_held
from server.knowledge.domain.sources import (
    CHAT_KIND,
    NAMESPACE_ACCESS,
    KnowledgeSource,
    channel_items,
    linear_mirrored,
    private_slack,
    propose_item,
    reads_issues,
)
from server.knowledge.store import sources as store
from server.knowledge.store.catalog import ShownStat
from server.observability import degradations
from server.settings import settings


@dataclass(frozen=True, slots=True)
class ItemsView:
    """What one caller is shown of one chat source's channels or one tracker source's
    teams, by id: how much of each (`visibility`; one it does not hold is hidden), the
    copies of each it may count (`documents`), the listing state of a mirrored source's
    access lists ('' for another source), whether its follow item and follow block may
    name channels and patterns (`shows_follow_names`), whether it is shown the channels a
    propose item offered and their count (`proposals`), and how much it is shown of the
    team items whose team no turn listed (`unlisted`)."""

    visibility: Mapping[str, Visibility]
    documents: Mapping[str, int]
    listing_state: str
    shows_follow_names: bool
    proposals: bool = False
    unlisted: Visibility = "full"


@dataclass(frozen=True, slots=True)
class Seen:
    """What one caller may see of the channels of its namespace's chat sources and the
    teams of its tracker sources: whether it reads as a platform admin, the sources whose
    channels or teams it reads as an admin of the namespace (`admin_of`, by source id),
    the op whose answer it is (which names a degraded read), the mirror plan that judged
    its counts, and each source's copies per channel or team key that it may count
    (`catalog.may_count`), by source id, absent for one whose copies were not counted or
    could not be read, whether it is shown the channels a propose item offered
    (`proposals`), and each mirrored tracker source's own sync state in the mirror, which
    holds its teams (`team_states`, by source id, absent while there is none or when it
    could not be read)."""

    platform_admin: bool
    admin_of: frozenset[str]
    op: str
    plan: ReadPlan | None = None
    counts: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    proposals: bool = False
    team_states: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def view(self, src: KnowledgeSource, channels: Sequence[KnowledgeSourceChannel]) -> ItemsView:
        """What the caller is shown of `src`'s `channels`, as `channels_answer` built them."""
        mirrored = src.access != NAMESPACE_ACCESS
        private_source = private_slack(src)
        counts = self.counts.get(src.source_id)
        viewer = Viewer(
            namespace_admin=src.source_id in self.admin_of, platform_admin=self.platform_admin
        )
        visibility: dict[str, Visibility] = {}
        documents: dict[str, int] = {}
        for c in channels:
            if c.origin == slack_follow.PROPOSE and c.follow in slack_follow.UNREAD_OFFER_STATES:
                # No copy yet, and an admin's to confirm, waiting for its notice again
                # included: its name and state alone.
                visibility[c.id] = "name_only" if self.proposals else "hidden"
                continue
            copies = None if counts is None else counts.get(CHANNEL_ITEM + c.id, 0)
            private = private_item(mirrored=mirrored, private_source=private_source, held=_held(c))
            shown = visibility[c.id] = visible_item(private, mirrored, bool(copies), viewer)
            if shown == "full" and copies is not None:
                documents[c.id] = copies
        return ItemsView(
            visibility,
            documents,
            source_access.listing_state(self.plan, src) if mirrored else "",
            shows_follow_names=(
                not private_source or viewer.namespace_admin or viewer.platform_admin
            ),
            proposals=self.proposals,
        )

    def team_view(self, src: KnowledgeSource, teams: Sequence[KnowledgeSourceTeam]) -> ItemsView:
        """What the caller is shown of tracker source `src`'s `teams`: a mirrored source's
        counted from the rows that admit the caller, another's as its last turn counted
        them. A team item of a mirrored source whose team no turn listed, or whose state
        could not be read, is private and admits no one, so it is shown as such a team
        is."""
        mirrored = src.access != NAMESPACE_ACCESS
        counts = self.counts.get(src.source_id)
        viewer = Viewer(
            namespace_admin=src.source_id in self.admin_of, platform_admin=self.platform_admin
        )
        visibility: dict[str, Visibility] = {}
        documents: dict[str, int] = {}
        for t in teams:
            copies = None if counts is None else counts.get(TEAM_ITEM + t.id, 0)
            held = team_held(t.status, t.private)
            private = private_item(mirrored=mirrored, private_source=True, held=held)
            shown = visibility[t.id] = visible_item(private, mirrored, bool(copies), viewer)
            figure = copies if mirrored else t.documents
            if shown == "full" and figure is not None:
                documents[t.id] = figure
        return ItemsView(
            visibility,
            documents,
            source_access.listing_state(self.plan, src) if mirrored else "",
            shows_follow_names=True,
            unlisted=visible_item(mirrored, mirrored, False, viewer),
        )


async def read(
    org: str,
    namespace: str,
    sources: Sequence[KnowledgeSource],
    *,
    admin: Callable[[KnowledgeSource], Awaitable[bool]],
    admin_role: Callable[[KnowledgeSource], Awaitable[bool]],
    plan: ReadPlan | None = None,
    op: str,
) -> Seen:
    """What the caller may see of the channels of the chat sources and the teams of the
    tracker sources among `sources`, all of `namespace`: whether it reads as a platform
    admin, which no request narrowed to an audience does, which of them it reads as an
    admin of the namespace (`admin`, asked of each source of private channels and each
    tracker source of teams, the sources it changes anything for), whether it is shown
    the offers of a propose item (`admin_role`, the admin grant alone, asked only of a
    source that holds one), and their copies counted per channel or team: a tracker
    source's only when mirrored, another's teams being counted by its turns, with a
    mirrored tracker source's own sync state, which holds its teams. A mirrored source's
    counts are judged by `plan`, prepared here when the caller holds none. `op` names a
    degraded read."""
    chat = [s for s in sources if s.kind == CHAT_KIND]
    tracker = [s for s in sources if reads_issues(s)]
    platform_admin = (
        settings.auth_actually_required()
        and not reach.narrowed()
        and authz.is_platform_admin(current_auth())
    )
    judged = [s for s in chat if private_slack(s)] + tracker
    admin_of = frozenset([s.source_id for s in judged if await admin(s)])
    counted = chat + [s for s in tracker if s.access != NAMESPACE_ACCESS]
    if not counted:
        return Seen(platform_admin, admin_of, op, plan)
    proposing = next((s for s in chat if propose_item(s.items) is not None), None)
    proposals = proposing is not None and (platform_admin or await admin_role(proposing))
    if plan is None and any(s.access != NAMESPACE_ACCESS for s in counted):
        plan = await source_access.prepare(org, [namespace])
    counts = await _counts(org, namespace, counted, platform_admin, plan, op=op)
    team_states = await _team_states(org, namespace, [s for s in tracker if linear_mirrored(s)], op)
    return Seen(platform_admin, admin_of, op, plan, counts, proposals, team_states)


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

    async def admin_role(s: KnowledgeSource) -> bool:
        return True  # the update itself asked for the namespace's admin grant

    seen = await read(
        src.org,
        src.namespace,
        [src],
        admin=admin,
        admin_role=admin_role,
        op="knowledge.source.update",
    )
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
        figures = {"documents": view.documents.get(c.id), "listing_state": view.listing_state}
        if shown == "full":
            out.append(c.model_copy(update=figures))
        elif (entry := listing_visibility.project(c.model_dump() | figures, shown)) is not None:
            out.append(KnowledgeSourceChannel.model_validate(entry))
    return out


def apply_teams(teams: Sequence[KnowledgeSourceTeam], view: ItemsView) -> list[KnowledgeSourceTeam]:
    """`teams` as `view`'s caller is shown them, each with its count and its source's
    listing state; a hidden one is left out."""
    out = []
    for t in teams:
        shown = view.visibility.get(t.id, "hidden")
        figures = {"documents": view.documents.get(t.id), "listing_state": view.listing_state}
        if shown == "full":
            out.append(t.model_copy(update=figures))
        elif (
            entry := listing_visibility.project_team(t.model_dump() | figures, shown)
        ) is not None:
            out.append(KnowledgeSourceTeam.model_validate(entry))
    return out


def apply_team_items(items: Sequence[Mapping[str, Any]], view: ItemsView) -> list[dict[str, Any]]:
    """A tracker source's `items` as `view`'s caller is shown them: each team item as its
    team is, one whose team no turn has listed yet as `view.unlisted` says, and every
    other item whole."""
    out = []
    for item in items:
        if item.get("type") != "team":
            out.append(dict(item))
            continue
        visibility = view.visibility.get(str(item.get("id") or ""), view.unlisted)
        if (shown := listing_visibility.project_item(item, visibility)) is not None:
            out.append(shown)
    return out


def apply_items(items: Sequence[Mapping[str, Any]], view: ItemsView) -> list[dict[str, Any]]:
    """A chat source's `items` as `view`'s caller is shown them: each channel item as its
    channel is, and the follow item, whose patterns name channels, only where
    `shows_follow_names`."""
    out = []
    for item in items:
        if item.get("type") != "channel":
            if view.shows_follow_names:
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


async def _team_states(
    org: str, namespace: str, sources: Sequence[KnowledgeSource], op: str
) -> Mapping[str, Mapping[str, str]]:
    """{source id: its own sync state in the namespace's mirror, without its maps} of the
    mirrored tracker `sources`, all read in one statement; {} while the namespace has no
    mirror, and when the read fails, which `op` names, so their teams show as their items
    name them."""
    from server.knowledge.app import mirrors  # it imports sources, which imports this module

    if not sources:
        return {}
    try:
        with private_work():
            mirror = await mirrors.live_mirror(org, namespace)
            if not mirror:
                return {}
            return await store.read_states(org, mirror, {s.source_id: s.source_id for s in sources})
    except Exception:  # noqa: BLE001 — a mirror state read must not fail the source answer
        # No error text: it may name the mirror.
        degradations.partial(op, "container_state_unread")
        return {}


def _summed(rows: Iterable[ShownStat]) -> dict[str, int]:
    """{channel or team key: copies} over `rows`, count rows of one source."""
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
) -> dict[str, dict[str, int]]:
    """{source id: its copies per channel or team that the caller may count} of `sources`,
    by the catalogue's rule (`catalog.may_count`): a source shown to every reader of the
    namespace from its rows there; a mirrored one from its rows in the namespace's mirror
    (`catalog.read_mirrored`), read for a platform admin and for a source `plan` binds. A
    failed read leaves its sources out, and access lists the plan fails to judge admit
    nobody; `op` names both."""
    from server.knowledge.app import catalog  # it reaches this module through catalog_stats

    rows: dict[str, list[ShownStat]] = {}
    shared = [s.source_id for s in sources if s.access == NAMESPACE_ACCESS]
    try:
        rows.update(await catalog.counted_rows(org, namespace, shared))
    except Exception as e:  # noqa: BLE001 — unread counts must not fail the source answer
        degradations.partial(op, "container_counts_unread", e)
    mirrored = {s.source_id for s in sources if s.access != NAMESPACE_ACCESS}
    admitted: frozenset[AccessSet] = frozenset()
    if mirrored and plan is not None:
        found = await catalog.read_mirrored(
            org,
            namespace,
            sorted(mirrored),
            ("count",),
            platform_admin=platform_admin,
            plan=plan,
            shows=lambda sid: platform_admin,
            op=op,
            code="container_counts_unread",
        )
        rows.update(found.counted())
        admitted = found.admitted
    return {
        sid: _summed(
            r
            for r in own
            if catalog.may_count(
                r, mirrored=sid in mirrored, platform_admin=platform_admin, admitted=admitted
            )
        )
        for sid, own in rows.items()
    }
