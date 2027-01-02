"""What a caller is shown of a chat source's channels and a tracker source's teams in the
answers of `knowledge.source.list`, `inspect` and `update`
(docs/architecture/document-sources.md, A private container in listings): each channel
or team is judged by `catalog_card.visible_item`, the rule the catalogue judges its items
by, and counted from the catalogue's count rows.

A reader whose access list admits a mirrored channel's copies sees the channel in full,
counted over the copies that admit it; a namespace admin the copies do not admit sees a
private channel's name and state alone (`listing_visibility.NAME_ONLY_FIELDS`), and anyone
else nothing of it. A source shown to every reader of its namespace shows them each channel
it reads, counted over every copy; a followed channel whose copies a source of private
channels does not keep (waiting for its notice, left out by the follow limit before it was
read, read by an older source, stopped) is private. The items and the follow block name
channels too: a channel item is projected as its channel is, and the follow item and the
channel names of the follow block of a source of private channels go only to an admin. An
add's or an update's audit row, which any viewer of the namespace reads, names that follow
item, and each channel or team item of a source of member access, only by its type
(`audit_items`). A channel a propose item offered, until a turn reads it, goes only to an
admin of the namespace, by name and state alone: an offer is an admin's to confirm.

A tracker team is judged as a channel is: a team of a mirrored source in full to a
reader its copies admit, counted over those copies, by name and state alone
(`listing_visibility.TEAM_NAME_ONLY_FIELDS`) to a namespace admin they do not admit, and to
no one else; on a source shown to every reader of its namespace a public team, and a
private one it reads for them, in full to every reader, counted as its last turn counted
it, and a private team it withholds or no longer sees (`linear.team_held`) by name to a
namespace admin alone. A team item is
projected as its team is, and on a mirrored source one whose team no turn listed as a
team whose copies admit no one. An update narrowed to an audience answers a mirrored
source's team items as to a reader no copy admits: none (`update_team_items`), and its
probe, as the probe of a recording source in the mirror, empty (`update_probe`).

A mirrored source's counts live in its namespace's mirror. They are read as the catalogue
reads them (`catalog.read_mirrored`): once the request's mirror plan is prepared, which
marks the request, only for a source the plan binds, inside the private scope, each access
list judged by `ReadPlan.admits`. A count that cannot be read, or an access list that cannot
be judged, admits nobody and counts nothing (`container_counts_unread`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from server.auth import reach
from server.auth.context import current_auth
from server.core.diagnostics import private_work
from server.core.request_work import mark_mirrored
from server.knowledge.api.models_sources import (
    KnowledgeSourceChannel,
    KnowledgeSourceProbe,
    KnowledgeSourceTeam,
)
from server.knowledge.app import source_access, source_passes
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
    ITEM_FIELDS,
    NAMESPACE_ACCESS,
    PRIVATE_OPTION,
    KnowledgeSource,
    channel_items,
    linear_mirrored,
    mirror_synced,
    names_teams,
    private_access,
    private_slack,
    propose_item,
    reads_issues,
)
from server.knowledge.store import sources as store
from server.knowledge.store.catalog import ShownStat
from server.observability import degradations


@dataclass(frozen=True, slots=True)
class ItemsView:
    """What one caller is shown of one chat source's channels or one tracker source's
    teams, by id: how much of each (`visibility`; one it does not hold is hidden), the
    copies of each it may count (`documents`), the listing state of a mirrored source's
    access lists ('' for another source), whether its follow item and follow block may
    name channels and patterns (`shows_follow_names`), whether it is shown the channels a
    propose item offered and their count (`proposals`), how much it is shown of the
    team items whose team no turn listed (`unlisted`), and whether it is shown what the
    source's walks counted of each channel (`walked`: `oldest_seen`, `beyond_api_window`),
    given by every view, so a new one cannot show them by default.
    """

    visibility: Mapping[str, Visibility]
    documents: Mapping[str, int]
    listing_state: str
    shows_follow_names: bool
    proposals: bool = False
    unlisted: Visibility = "full"
    walked: bool = field(kw_only=True)


@dataclass(frozen=True, slots=True)
class Seen:
    """What one caller may see of the channels of its namespace's chat sources and the
    teams of its tracker sources: the sources whose channels or teams it reads as an admin
    of the namespace (`admin_of`, by source id), the op whose answer it is (which names a
    degraded read), the mirror plan that judged its counts, and each source's copies per
    channel or team key that it may count (`catalog.may_count`), by source id, absent for
    one whose copies were not counted or could not be read, whether it is shown the
    channels a propose item offered (`proposals`), each mirrored tracker source's own
    sync state in the mirror, which holds its teams (`team_states`, by source id, absent
    while there is none or when it could not be read), and whether the read counts over
    every document of the namespace (`counted`, `source_passes.counts_decided`; every
    constructor gives it): where it does not, a source whose copies live in the namespace
    shows no figure counted over its documents of a channel or team, by its turns or by
    the catalogue, since a document they counted can carry a removal entry the caller does
    not hold."""

    admin_of: frozenset[str]
    op: str
    plan: ReadPlan | None = None
    counts: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    proposals: bool = False
    team_states: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    counted: bool = field(kw_only=True)

    def turns_shown(self, src: KnowledgeSource) -> bool:
        """Whether the caller is shown what was counted over every document of `src`'s
        channels or teams, by its turns or by the catalogue: always for a source whose
        copies live in a mirror, where its items are judged by the copies that admit the
        caller, and for any source whose copies live in the namespace only where the read
        is `counted`, whatever its credential mode."""
        return self.counted or src.access != NAMESPACE_ACCESS

    def view(self, src: KnowledgeSource, channels: Sequence[KnowledgeSourceChannel]) -> ItemsView:
        """What the caller is shown of `src`'s `channels`, as `channels_answer` built them."""
        mirrored = src.access != NAMESPACE_ACCESS
        private_source = private_slack(src)
        counts = self.counts.get(src.source_id)
        viewer = Viewer(namespace_admin=src.source_id in self.admin_of)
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
            # A namespace source's copies are counted whole, a hidden one's included.
            if shown == "full" and copies is not None and self.turns_shown(src):
                documents[c.id] = copies
        return ItemsView(
            visibility,
            documents,
            source_access.listing_state(self.plan, src) if mirrored else "",
            shows_follow_names=not private_source or viewer.namespace_admin,
            proposals=self.proposals,
            walked=self.turns_shown(src),
        )

    def team_view(self, src: KnowledgeSource, teams: Sequence[KnowledgeSourceTeam]) -> ItemsView:
        """What the caller is shown of tracker source `src`'s `teams`: a mirrored source's
        counted from the rows that admit the caller, another's as its last turn counted
        them, and a namespace one's only where the read is `counted` (`turns_shown`). A team
        item of a mirrored source whose team no turn listed, or whose state could not be
        read, is private and admits no one, so it is shown as such a team is."""
        mirrored = src.access != NAMESPACE_ACCESS
        counts = self.counts.get(src.source_id)
        viewer = Viewer(namespace_admin=src.source_id in self.admin_of)
        visibility: dict[str, Visibility] = {}
        documents: dict[str, int] = {}
        for t in teams:
            copies = None if counts is None else counts.get(TEAM_ITEM + t.id, 0)
            held = team_held(t.status, t.private)
            private = private_item(mirrored=mirrored, private_source=True, held=held)
            shown = visibility[t.id] = visible_item(private, mirrored, bool(copies), viewer)
            figure = copies if mirrored else (t.documents if self.turns_shown(src) else None)
            if shown == "full" and figure is not None:
                documents[t.id] = figure
        return ItemsView(
            visibility,
            documents,
            source_access.listing_state(self.plan, src) if mirrored else "",
            shows_follow_names=True,
            unlisted=visible_item(mirrored, mirrored, False, viewer),
            walked=self.turns_shown(src),
        )


async def read(
    org: str,
    namespace: str,
    sources: Sequence[KnowledgeSource],
    *,
    admin: Callable[[KnowledgeSource], Awaitable[bool]],
    admin_role: Callable[[KnowledgeSource], Awaitable[bool]],
    plan: ReadPlan | None = None,
    counted: bool,
    op: str,
) -> Seen:
    """What the caller may see of the channels of the chat sources and the teams of the
    tracker sources among `sources`, all of `namespace`: which of them it reads as an admin
    of the namespace (`admin`, asked of each source of private channels and each tracker
    source of teams, the sources it changes anything for), whether it is shown the offers
    of a propose item (`admin_role`, the admin grant alone, asked only of a source that
    holds one), and their copies counted per channel or team: a tracker source's only when
    mirrored, another's teams being counted by its turns, with a mirrored tracker source's
    own sync state, which holds its teams. A mirrored source's counts are judged by `plan`,
    prepared here when the caller holds none. `counted`: the read's one decision on the
    counts made over every document (`Seen.counted`). `op` names a degraded read."""
    chat = [s for s in sources if s.kind == CHAT_KIND]
    tracker = [s for s in sources if reads_issues(s)]
    judged = [s for s in chat if private_slack(s)] + tracker
    admin_of = frozenset([s.source_id for s in judged if await admin(s)])
    tallied = chat + [s for s in tracker if s.access != NAMESPACE_ACCESS]
    if not tallied:
        return Seen(admin_of, op, plan, counted=counted)
    proposing = next((s for s in chat if propose_item(s.items) is not None), None)
    proposals = proposing is not None and await admin_role(proposing)
    # The rows of a source whose copies live in the namespace count every copy, shown only
    # to a read `counted` (`Seen.turns_shown`), and its items' visibility reads no copy:
    # otherwise they are not read at all.
    tallied = [s for s in tallied if counted or s.access != NAMESPACE_ACCESS]
    if plan is None and any(s.access != NAMESPACE_ACCESS for s in tallied):
        plan = await source_access.prepare(org, [namespace])
    counts = await _counts(org, namespace, tallied, plan, op=op) if tallied else {}
    team_states = await _team_states(org, namespace, [s for s in tracker if linear_mirrored(s)], op)
    return Seen(admin_of, op, plan, counts, proposals, team_states, counted=counted)


async def update_view(
    src: KnowledgeSource, channels: Sequence[KnowledgeSourceChannel], *, figures: bool = True
) -> ItemsView:
    """What the admin who sent an update of `src` is shown of its `channels` and the items
    that name them, as list and inspect show them to an admin (`sources._channel_admin`):
    the update asked for the admin grant, so a source every reader of the namespace reads
    shows its channels to that admin, sign-in off included, and a mirrored one where an
    admin may read a listing at all (`source_access.admin_reads_listing`), on a request
    that can be marked. An update narrowed to an audience is shown the channels as a
    reader who is no admin is; a mirrored source's still marks its request. The walk
    figures of a source whose copies live in the namespace go to that admin where the
    count decision lets them (`source_passes.counts_decided`, as list and inspect decide),
    which is made for a source `passes.counts_shown` names, a shared or assigned one, and
    reads that admin's label scope for it; an answer that carries none of them (`figures`
    False, as `apply_items` reads the items' visibility alone) makes no decision, loads no
    scope and is shown none."""
    narrowed = reach.narrowed()

    async def admin(s: KnowledgeSource) -> bool:
        if s.access == NAMESPACE_ACCESS:
            return not narrowed
        # Marked before the verdict, as a list marks its request (`sources._admin_reads`).
        marked = source_access.admin_reads_listing(current_auth(), s) and mark_mirrored()
        return marked and not narrowed

    async def admin_role(s: KnowledgeSource) -> bool:
        return not narrowed  # the update itself asked for the namespace's admin grant

    op = "knowledge.source.update"
    counted = src.access != NAMESPACE_ACCESS or (
        figures and await source_passes.counts_decided(src.org, src.namespace, [src], op=op)
    )
    seen = await read(
        src.org, src.namespace, [src], admin=admin, admin_role=admin_role, counted=counted, op=op
    )
    return seen.view(src, channels)


def walk_withheld(view: ItemsView) -> bool:
    """Whether `view` leaves out what the source's walks and the catalogue counted of its
    channels (`Seen.turns_shown`): a shared source's, to a caller whose labels may hide a
    document of the namespace. An update answer that carries the channels says so in
    `counts_withheld`, so their nulls, '' and zeros are not read as counts."""
    return not view.walked


def item_channels(items: Iterable[Mapping[str, Any]]) -> list[KnowledgeSourceChannel]:
    """The channel items of `items` as channels a view judges, by id: an answer that names
    a channel item with no entry of its own (one a card update leaves, one an update
    removes) projects it as list and inspect project the channel."""
    return [KnowledgeSourceChannel(id=str(i["id"])) for i in channel_items(items)]


def refusal_channels(
    sent: Sequence[Mapping[str, Any]], beside: Sequence[Mapping[str, Any]] = ()
) -> list[dict[str, Any]]:
    """The `channels` a refusal of an update names: `beside`, the channels the source
    reads that the call did not send, then `sent`, each as given. On a request narrowed
    to an audience each of `sent` alone, by its id and, where the entry has one, the
    `reason` that id is refused for."""
    if not reach.narrowed():
        return [dict(c) for c in (*beside, *sent)]
    return [{k: c[k] for k in ("id", "reason") if k in c} for c in sent]


def apply_channels(
    channels: Sequence[KnowledgeSourceChannel], view: ItemsView
) -> list[KnowledgeSourceChannel]:
    """`channels` as `view`'s caller is shown them, each with its count and its source's
    listing state, and what its walks counted only where `view.walked`; a hidden one is
    left out."""
    out = []
    unwalked = {} if view.walked else {"oldest_seen": "", "beyond_api_window": 0}
    for c in channels:
        shown = view.visibility.get(c.id, "hidden")
        figures = {
            "documents": view.documents.get(c.id),
            "listing_state": view.listing_state,
            **unwalked,
        }
        if shown == "full":
            out.append(c.model_copy(update=figures))
        elif (entry := listing_visibility.project(c.model_dump() | figures, shown)) is not None:
            out.append(KnowledgeSourceChannel.model_validate(entry))
    return out


def audience_ids(ids: Iterable[str], view: ItemsView) -> list[str]:
    """The channel `ids` an update's answer names, in the order given: on a request
    narrowed to an audience those of the channels `view` shows in full, and every one
    otherwise."""
    if not reach.narrowed():
        return list(ids)
    return [i for i in ids if view.visibility.get(i, "hidden") == "full"]


def audience_channels(
    channels: Sequence[KnowledgeSourceChannel], view: ItemsView
) -> list[KnowledgeSourceChannel]:
    """The `channels` an update's probe names and its mining hint counts: on a request
    narrowed to an audience those `view` shows in full, each as given, and every one
    otherwise (`audience_ids`)."""
    named = set(audience_ids((c.id for c in channels), view))
    return [c for c in channels if c.id in named]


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


def update_team_items(
    src: KnowledgeSource, items: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """`items` of `src`, or the items an update of it added or removed, as that update
    answers them. A request that is not narrowed is answered them whole. An update
    narrowed to an audience answers them as a list shows them to a reader who is no admin
    and whom no copy admits, over no team a turn has listed (`Seen.team_view`): no team
    item of a mirrored source, and every other item whole. It reads nothing and marks no
    request. No team is listed, so nothing counted is shown (`counted` False)."""
    if not reach.narrowed():
        return [dict(item) for item in items]
    view = Seen(frozenset(), "knowledge.source.update", counted=False).team_view(src, [])
    return apply_team_items(items, view)


def update_probe(src: KnowledgeSource, probe: KnowledgeSourceProbe) -> KnowledgeSourceProbe:
    """What the probe of an update of `src` found, as that update answers it: whole on a
    request that is not narrowed and for a source its namespace reads. An update
    narrowed to an audience answers the probe of a mirrored source the tail of
    `sources._update` serves, a tracker or a recording one, as it answers its team items
    (`update_team_items`), as to a reader no copy admits: empty. It reads nothing and
    marks no request."""
    if reach.narrowed() and mirror_synced(src):
        return KnowledgeSourceProbe()
    return probe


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


# Every item type of the chat kind but the channel item (`domain.sources.ITEM_FIELDS`): one
# the kind takes later is in the set until its author decides how a row names it.
_PATTERN_ITEMS = frozenset(ITEM_FIELDS[CHAT_KIND]) - {"channel"}
# The item types that name one container, which a list shows of a source of member
# access only to the readers its copies admit and to a namespace admin: a chat channel,
# a tracker team.
_CONTAINER_ITEMS = frozenset({"channel", "team"})


def audit_items(answer: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    """The items an add's or an update's dumped `answer` names under `key`, as its audit
    row names them. Any viewer of the namespace reads the row (`audit.list`). A list
    shows a channel or a team of a source of member access only to the readers its copies
    admit and to a namespace admin (`Seen.view`, `Seen.team_view`), so the row names its
    channel and team items by their type; the patterns of a follow item of a source of
    private channels go to a namespace admin alone, so the row names that item by its
    type, and a propose item with it. The row of an answer that states no `kind_options`
    names all four by their type, and one whose `items` name no team and no workspace,
    which states none of the team options (`kinds.items_take`), a team item. Every other
    item is named as the answer names it."""
    options = answer.get("kind_options")
    by_type: set[str] = set()
    if options is None or private_access(CHAT_KIND, options):
        by_type |= _PATTERN_ITEMS
    if options is None or any(private_access(k, options) == "members" for k in PRIVATE_OPTION):
        by_type |= _CONTAINER_ITEMS
    if not names_teams(answer.get("items") or ()):
        by_type.add("team")
    return [
        {"type": item["type"]} if item.get("type") in by_type else dict(item)
        for item in answer[key]
    ]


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
    plan: ReadPlan | None,
    *,
    op: str,
) -> dict[str, dict[str, int]]:
    """{source id: its copies per channel or team that the caller may count} of `sources`,
    by the catalogue's rule (`catalog.may_count`): a source shown to every reader of the
    namespace from its rows there; a mirrored one from its rows in the namespace's mirror
    (`catalog.read_mirrored`), read for a source `plan` binds. A failed read leaves its
    sources out, and access lists the plan fails to judge admit nobody; `op` names both."""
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
            plan=plan,
            shows=lambda sid: False,
            op=op,
            code="container_counts_unread",
        )
        rows.update(found.counted())
        admitted = found.admitted
    return {
        sid: _summed(
            r for r in own if catalog.may_count(r, mirrored=sid in mirrored, admitted=admitted)
        )
        for sid, own in rows.items()
    }
