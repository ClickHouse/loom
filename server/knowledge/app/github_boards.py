"""The board step of a `github` source's sync turn (`source_sync_github.turn`): the boards
its repository items select become `member_of` links from each board item the source
stores to the board, and its board rules' matches are proposed for approval
(`server.knowledge.domain.kinds.github_boards`).

A selected board is listed whole, every BOARD_REFRESH_S at most, oldest listing first,
while the pass has time. A complete listing plans its items (`github_boards.plan`) and
writes each changed member's link, its status and field values as attributes, and
tombstones the link of each item gone from it, as the board's own asserter class, which
owns no other board's rows (`item_links_write.assert_batch`). A listing a failed page, a
rate limit, the page bound or the pass cut short writes nothing and removes nothing, and
an item listed but not stored yet keeps its live link. A board no item selects any more
has its links retracted and its entry dropped. A proposal lists the owners' boards, titles
only, every PROPOSAL_REFRESH_S at most and at the first turn after the rules change: a
proposed board's items are never read. Without the installation's organization projects
read, no board is read, every selected board reads `no_permission`, and nothing is
removed but the links of a board no item selects any more.

The state of the boards is the source's own row (`store.source_boards`); whether it holds
anything is kept in the sync state (HELD), so a source with no board reads no row.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.clients import github_issues
from server.clients.github_issues import Installation
from server.core.ch import query_step_tag
from server.core.datetimes import parse_iso_aware, utc_now
from server.core.errors import OverloadedError
from server.knowledge.app import item_links_read, item_links_write, link_targets
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import kinds
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    Writer,
)
from server.knowledge.domain.kinds import github, github_boards
from server.knowledge.domain.kinds.github_boards import BoardId, ListedItem
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import source_boards
from server.knowledge.store.source_boards import BoardsState
from server.observability.metrics import record_board_items
from server.settings import settings

log = logging.getLogger("loom.knowledge.source_sync")

# The sync, as it writes the source's documents: what every board link is written as.
BOARD_WRITER: Final = Writer(actor=SYNC_WORKER_ACTOR, source_class="imported")
# The sync-state key of whether the board state holds a board or a proposal.
HELD: Final = "github_boards_held"
NO_PERMISSION_NOTE: Final = "boards: organization projects read missing"
_closed_logged = False  # the links' write gate read closed: logged once a process


def due(at: Any, interval_s: int, now: datetime) -> bool:
    """Whether a listing started at `at` (ISO, '' for none) is `interval_s` old."""
    started = parse_iso_aware(at) if isinstance(at, str) else None
    return started is None or (now - started).total_seconds() >= interval_s


async def step(
    src: KnowledgeSource,
    inst: Installation,
    installed: frozenset[str],
    detail: Mapping[str, Any],
    run: sync.Pass,
    result: sync.TurnResult,
) -> None:
    """The turn's board step, after its repositories: `installed` are the repositories
    the source reads, `owner/name` lower-cased, and `detail` the sync state. Its
    statements are tagged as the turn's, with the step after the turn's id."""
    chosen = github_boards.selected(src.items)
    rules: tuple[str, ...] = tuple(kinds.option(src, github.BOARD_RULES.key) or ())
    if not chosen and not rules and not detail.get(HELD):
        return
    with query_step_tag("knowledge.github_boards"):
        state = await source_boards.read(src.org, src.namespace, src.name)
        boards = state.setdefault("boards", {})
        for b in chosen:
            boards.setdefault(b.text(), {"status": "pending", "listed_at": ""})
        # An approved board leaves the proposals now, not at their next listing.
        taken = {b.text() for b in chosen}
        state["proposed"] = [p for p in state["proposed"] if _proposal_key(p) not in taken]
        if not rules:
            state.update(
                BoardsState(
                    proposed=[], proposals_capped=0, proposal_rules=[], proposals_listed_at=""
                )
            )
        if not github.boards_readable(inst.permissions):
            for b in chosen:
                boards[b.text()]["status"] = "no_permission"
            result.note = "; ".join(filter(None, [result.note, NO_PERMISSION_NOTE]))
        else:
            await _read(src, inst, installed, chosen, rules, state, run, result)
        await _deselected(src, set(boards) - taken, state)
        await source_boards.write(src.org, src.namespace, src.name, state)
    result.kind_state[HELD] = bool(state["boards"] or state.get("proposed"))


def _proposal_key(p: Mapping[str, Any]) -> str:
    """A stored proposal's board, `<owner>/<number>`."""
    return f"{p.get('owner')}/{p.get('number')}"


async def _read(
    src: KnowledgeSource,
    inst: Installation,
    installed: frozenset[str],
    chosen: Sequence[BoardId],
    rules: Sequence[str],
    state: BoardsState,
    run: sync.Pass,
    result: sync.TurnResult,
) -> None:
    """The proposals when due, then each selected board due a listing, oldest first,
    while the pass has time and no rate limit ended the step."""
    now = utc_now()
    # Rules changed since the last listing list the owners' boards again at once.
    listed = state.get("proposals_listed_at")
    if rules and (
        state.get("proposal_rules") != list(rules)
        or due(listed, github_boards.PROPOSAL_REFRESH_S, now)
    ):
        if not await _propose(src, inst, chosen, rules, state, result):
            return
    boards = state["boards"]
    order = sorted(chosen, key=lambda b: (str(boards[b.text()].get("listed_at") or ""), b))
    for b in order:
        if run.cut_by():
            return
        if due(boards[b.text()].get("listed_at"), github_boards.BOARD_REFRESH_S, now):
            if not await _refresh(src, inst, b, installed, boards[b.text()], run, result):
                return


async def _propose(
    src: KnowledgeSource,
    inst: Installation,
    chosen: Sequence[BoardId],
    rules: Sequence[str],
    state: BoardsState,
    result: sync.TurnResult,
) -> bool:
    """Propose each open board of the repositories' owners whose title a rule matches and
    that no item selects, titles only, up to the room selection leaves
    (`knowledge_boards_per_source_max`); the rest are counted in `proposals_capped`. A
    board kept proposed keeps its `first_seen`. An owner the installation cannot see
    proposes nothing, and one with more boards than OWNER_LIST_PAGES pages proposes none
    past them; a failed list keeps the stored proposals for the next turn. False when a
    rate limit ended the step."""
    taken = set(chosen)
    found: list[tuple[BoardId, str, str]] = []
    unlisted = 0
    for owner in github_boards.owners(src.items):
        after = ""
        try:
            for _ in range(github_boards.OWNER_LIST_PAGES):
                page = await github_issues.board_list(inst, owner, after=after)
                for ref in page.boards:
                    b = BoardId(owner, ref.number)
                    rule = github_boards.matching_rule(rules, ref.title)
                    if rule and not ref.closed and b not in taken:
                        found.append((b, ref.title, rule))
                if not (after := page.next_cursor):
                    break
        except github_issues.NotFound:
            continue
        except github_issues.RateLimited:
            result.fail("rate_limited", "rate_limited")
            return False
        except github_issues.VendorError as e:
            log.info("github boards: %s/%s proposals: %s", src.namespace, src.name, e)
            return True
        unlisted += bool(after)
    if unlisted:
        log.info(
            "github boards: %s/%s proposals: %d owners hold boards past the listing's bound",
            src.namespace,
            src.name,
            unlisted,
        )
    seen = {(p.get("owner"), p.get("number")): p.get("first_seen") for p in state["proposed"]}
    now = utc_now().isoformat()
    room = max(0, int(settings.knowledge_boards_per_source_max) - len(chosen))
    state["proposed"] = [
        {
            "owner": b.owner,
            "number": b.number,
            "title": title,
            "rule": rule,
            "first_seen": seen.get((b.owner, b.number)) or now,
        }
        for b, title, rule in sorted(found)[:room]
    ]
    state["proposals_capped"] = max(0, len(found) - room)
    state["proposals_listed_at"], state["proposal_rules"] = now, list(rules)
    return True


async def _listing(
    inst: Installation, b: BoardId, entry: dict[str, Any], run: sync.Pass
) -> github_issues.BoardPage | None:
    """Every page of the board, as one page holding every item; None when the listing
    ended incomplete, with the board's status set (`no_access`, `failed`, `too_large`)
    unless the pass cut it, which leaves the entry as it was. RateLimited goes on."""
    items: list[github_issues.BoardItem] = []
    after = ""
    try:
        for _ in range(github_boards.BOARD_ITEM_PAGES):
            page = await github_issues.board_page(inst, b.owner, b.number, after=after)
            items += page.items
            if not (after := page.next_cursor):
                return github_issues.BoardPage(page.title, page.fields, items, "", page.total)
            if run.cut_by():
                return None
    except github_issues.NotFound:
        entry.update(status="no_access", error="")
        return None
    except github_issues.RateLimited:
        raise
    except github_issues.VendorError as e:
        entry.update(status="failed", error=sync.client_error(e))
        return None
    entry.update(status="too_large", error="")
    return None


async def _refresh(
    src: KnowledgeSource,
    inst: Installation,
    b: BoardId,
    installed: frozenset[str],
    entry: dict[str, Any],
    run: sync.Pass,
    result: sync.TurnResult,
) -> bool:
    """List the board whole and write its members' links (`_written`); False when a rate
    limit ended the step."""
    started = utc_now()
    try:
        page = await _listing(inst, b, entry, run)
    except github_issues.RateLimited:
        result.fail("rate_limited", "rate_limited")
        return False
    if page is None:
        return True
    readable = github.pulls_readable(inst.permissions)
    indexed = {
        key: readable and github.takes_pulls(item)
        for key, item in github.repositories_of(src).items()
    }
    listed = [ListedItem(i.kind, i.full_name, i.number, i.archived, i.values) for i in page.items]
    wanted = github_boards.candidates(listed, installed, indexed)
    heads = await link_targets.document_heads(src.org, [(src.namespace, u) for u in wanted])
    revisions = {uri: h.revision for (_, uri), h in heads.items()}
    planned = github_boards.plan(
        listed,
        fields=page.fields,
        installed=installed,
        indexed=indexed,
        stored=frozenset(revisions),
        attribute_cap=settings.knowledge_relation_attributes_max,
    )
    try:
        written = await _written(src, b, planned, revisions)
    except OverloadedError:
        _log_closed()
        entry.update(status="pending", error="")
        return True
    if written is None:
        entry.update(status="too_large", error="")
        return True
    carried = {
        fid: name
        for fid, (name, data_type) in page.fields.items()
        if data_type in github_boards.CARRIED_TYPES
    }
    entry.update(
        title=page.title,
        status="ok",
        error="",
        listed_at=started.isoformat(),
        fields=carried,
        counts=dict(planned.counts),
        withheld_by_repository=dict(planned.withheld_by_repository),
    )
    record_board_items("member", planned.counts["member"])
    record_board_items("withheld", planned.counts["withheld"])
    log.info(
        "github boards: %s/%s board %s: %d members, %d withheld, %d written, %d retracted",
        src.namespace,
        src.name,
        b.text(),
        planned.counts["member"],
        planned.counts["withheld"],
        written[0],
        written[1],
    )
    return True


async def _written(
    src: KnowledgeSource,
    b: BoardId,
    planned: github_boards.Plan,
    revisions: Mapping[str, int],
) -> tuple[int, int] | None:
    """Write the members whose link is new or whose attributes changed, and tombstone the
    live links of items the listing no longer holds, an item listed but not stored yet
    (`pending`) excepted: the rows written and retracted. None, writing nothing, when the
    board holds more live links than one read returns (`too_large`)."""
    board, cls = github_boards.board_address(b), github_boards.asserter(b)
    live = await _live(src, board, cls)
    if live is None:
        return None
    owned = [
        item_links_write.Asserted(
            _owner(src, uri, revisions),
            [
                LinkAssertion(
                    github_boards.RELATION,
                    uri,
                    board,
                    Basis.DECLARED,
                    Authority.STRONG,
                    cls,
                    attrs,
                    authority_rule=github_boards.AUTHORITY_RULE,
                )
            ],
        )
        for uri, attrs in planned.members.items()
        if live.get(uri) != attrs
    ]
    owned += [
        item_links_write.Asserted(_owner(src, uri, revisions), ())
        for uri in live
        if uri not in planned.members and uri not in planned.pending
    ]
    counts = await item_links_write.assert_batch(owned, writer=BOARD_WRITER, asserters=cls)
    return counts.written, counts.retracted


async def _live(src: KnowledgeSource, board: str, cls: str) -> dict[str, Mapping[str, str]] | None:
    """The attributes of each live link of the board's class, by owner; None when the
    board holds as many as one read returns, so not every one was read."""
    found = await item_links_read.owned_ends(
        src.org,
        src.namespace,
        [board],
        relation=github_boards.RELATION,
        direction="in",
        asserters=cls,
    )
    rows = found.get(board, [])
    if len(rows) >= item_links_read.OWNED_ENDS_MAX:
        return None
    return {r.owner_uri: r.attributes for r in rows}


def _owner(src: KnowledgeSource, uri: str, revisions: Mapping[str, int]) -> ItemRef:
    """The item that owns a board link, at its stored revision (0 for one not stored)."""
    return ItemRef(src.org, src.namespace, uri, revisions.get(uri, 0), src.name)


async def _deselected(src: KnowledgeSource, gone: set[str], state: BoardsState) -> None:
    """Retract the links of each board no item selects any more, and drop its entry; one
    whose links cannot be written yet, or that holds more than one read returns, keeps
    its entry for a later turn."""
    for text in sorted(gone):
        b = github_boards.board_of(text)
        if b is None:
            state["boards"].pop(text)
            continue
        board, cls = github_boards.board_address(b), github_boards.asserter(b)
        live = await _live(src, board, cls)
        if live is None:
            continue
        owned = [item_links_write.Asserted(_owner(src, uri, {}), ()) for uri in live]
        try:
            await item_links_write.assert_batch(owned, writer=BOARD_WRITER, asserters=cls)
        except OverloadedError:
            _log_closed()
            continue
        state["boards"].pop(text)


def _log_closed() -> None:
    global _closed_logged
    if not _closed_logged:
        _closed_logged = True
        log.info("github boards: links are not written until every replica runs their writers")


__all__ = ["BOARD_WRITER", "HELD", "NO_PERMISSION_NOTE", "due", "step"]
