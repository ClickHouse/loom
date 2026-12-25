"""The board step of a `github` source's sync turn (`source_sync_github.turn`): the boards
its repository items select become `member_of` links from each board item the source
stores to the board, and its board rules' matches are proposed for approval
(`server.knowledge.domain.kinds.github_boards`).

A selected board is listed whole, every BOARD_REFRESH_S at most, whether or not its last
listing ended, the board whose last listing started longest ago first, while the pass has
time. A complete listing plans its items (`github_boards.plan`) and writes each changed
member's link, its status and field values as attributes, and tombstones the link of each
item gone from it, as the source's asserter of that board, which owns neither another
board's rows nor those another source of the namespace writes for the same board
(`item_links_write.assert_batch`); a board whose links the writer refused reads `failed`.
A listing a failed page, a rate limit, the page bound or the pass cut short writes nothing
and removes nothing, and a board whose item count is past the bound is not read past its
first page; an item listed but not stored yet keeps its live link. A board no item selects
any more has its links retracted and its entry dropped. A proposal lists the owners'
boards, titles only, every PROPOSAL_REFRESH_S at most and at the first turn after the
rules change: a proposed board's items are never read. Without the installation's
organization projects read, no board is read, every selected board reads `no_permission`,
and nothing is removed but the links of a board no item selects any more.

The state of the boards is the source's own row (`store.source_boards`), read on every
replica's writes and written only when the step changed it, under the namespace's sources
lease while the source is still registered, so a turn still running when its source is
removed writes nothing back over the emptied state; whether it holds anything is kept in
the sync state (HELD), so a source with no board reads no row.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Any, Final

from server.clients import github_issues
from server.clients.github_issues import Installation
from server.core.ch import query_step_tag, sequential_reads
from server.core.datetimes import parse_iso_aware, utc_now
from server.core.errors import OverloadedError
from server.knowledge.app import item_links_read, item_links_write, link_targets
from server.knowledge.app import source_sync as sync
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import kinds
from server.knowledge.domain.item_links import (
    INVALIDS,
    REFUSALS,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    WriteCounts,
    Writer,
)
from server.knowledge.domain.kinds import github, github_boards
from server.knowledge.domain.kinds.github_boards import BoardId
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
    inside: frozenset[str],
    detail: Mapping[str, Any],
    run: sync.Pass,
    result: sync.TurnResult,
    *,
    complete: bool,
) -> None:
    """The turn's board step, after its repositories: `inside` are the repositories known
    inside the installation, the source's own not withdrawn and those the installation's
    list named, `owner/name` lower-cased, `complete` whether that list named every
    repository of the installation, and `detail` the sync state. Its statements are
    tagged as the turn's, with the step after the turn's id."""
    chosen = github_boards.selected(src.items)
    rules: tuple[str, ...] = tuple(kinds.option(src, github.BOARD_RULES.key) or ())
    if not chosen and not rules and not detail.get(HELD):
        return
    with query_step_tag("knowledge.github_boards"):
        with sequential_reads():  # a replica behind the last turn's write would undo it
            state = await source_boards.read(src.org, src.namespace, src.name, src.source_id)
        before = source_boards.encoded(state)
        boards = state["boards"]
        for b in chosen:
            boards.setdefault(b.text(), {"status": "pending", "listed_at": ""})
        state["proposed"] = github_boards.open_proposals(state["proposed"], chosen)
        if not rules:
            state.update(
                BoardsState(
                    proposed=[], capped_by_owner={}, proposal_rules=[], proposals_tried_at=""
                )
            )
        if not github.boards_readable(inst.permissions):
            for b in chosen:
                boards[b.text()]["status"] = "no_permission"
            result.note = "; ".join(filter(None, [result.note, NO_PERMISSION_NOTE]))
        else:
            await _read(src, inst, inside, chosen, rules, state, run, result, complete=complete)
        await _deselected(src, set(boards) - {b.text() for b in chosen}, state)
        if source_boards.encoded(state) != before:
            await _save(src, state)
    result.kind_state[HELD] = bool(state["boards"] or state["proposed"])


async def _save(src: KnowledgeSource, state: BoardsState) -> None:
    """Write the board state under the namespace's sources lease while the source is still
    registered: a removal empties the state under that lease once it retired the row
    (`source_boards.forget`), so a turn still running then writes none of it back. A lease
    or a store busy past its wait writes nothing: the next turn lists the boards again,
    and writes their links only where they changed."""
    try:
        async with source_ops.sources_lease(src.org, src.namespace):
            with sequential_reads():
                if await source_ops.current_native_source(src) is None:
                    return
            await source_boards.write(src.org, src.namespace, src.name, state)
    except OverloadedError:
        log.info("github boards: %s/%s: state not written, busy", src.namespace, src.name)


async def _read(
    src: KnowledgeSource,
    inst: Installation,
    inside: frozenset[str],
    chosen: Sequence[BoardId],
    rules: Sequence[str],
    state: BoardsState,
    run: sync.Pass,
    result: sync.TurnResult,
    *,
    complete: bool,
) -> None:
    """The proposals when due, then each selected board due a listing, the one whose last
    listing started longest ago first, while the pass has time and no rate limit ended
    the step."""
    now = utc_now()
    # Rules changed since the last listing list the owners' boards again at once.
    if rules and (
        state["proposal_rules"] != list(rules)
        or due(state["proposals_tried_at"], github_boards.PROPOSAL_REFRESH_S, now)
    ):
        if not await _propose(src, inst, chosen, rules, state, run, result):
            return
    boards = state["boards"]
    order = sorted(chosen, key=lambda b: (str(boards[b.text()].get("tried_at") or ""), b))
    for b in order:
        if run.cut_by():
            return
        if due(boards[b.text()].get("tried_at"), github_boards.BOARD_REFRESH_S, now):
            entry = boards[b.text()]
            if not await _refresh(src, inst, b, inside, entry, run, result, complete=complete):
                return


async def _propose(
    src: KnowledgeSource,
    inst: Installation,
    chosen: Sequence[BoardId],
    rules: Sequence[str],
    state: BoardsState,
    run: sync.Pass,
    result: sync.TurnResult,
) -> bool:
    """Propose each open board of the repositories' owners whose title a rule matches and
    that no item selects, titles only, up to the room selection leaves
    (`knowledge_boards_per_source_max`); the rest are counted by owner in
    `capped_by_owner`. A board kept proposed keeps its `first_seen`. An owner the
    installation cannot see proposes nothing, and one with more boards than
    OWNER_LIST_PAGES pages proposes none past them. An owner whose list fails, or that the
    pass's time leaves unlisted, keeps the stored proposals the rules still match and its
    count of capped boards, and a listing the pass cut short leaves `proposal_rules` as
    they were, so changed rules list the owners again at the next turn.
    `proposals_tried_at` is stamped once an owner is asked, so a pass already cut leaves
    the proposals due. False when a rate limit ended the step."""
    now = utc_now().isoformat()
    taken = set(chosen)
    found: list[tuple[BoardId, str, str]] = []
    kept: set[str] = set()  # owners whose stored proposals stay
    unlisted = 0
    cut = False
    owners = github_boards.owners(src.items)
    for i, owner in enumerate(owners):
        if run.cut_by():
            cut = True
            kept.update(owners[i:])
            break
        state["proposals_tried_at"] = now
        try:
            matched, more = await _owner_proposals(inst, owner, rules, taken)
        except github_issues.NotFound:
            continue
        except github_issues.RateLimited:
            result.fail("rate_limited", "rate_limited")
            return False
        except github_issues.VendorError as e:
            log.info("github boards: %s/%s proposals of %s: %s", src.namespace, src.name, owner, e)
            kept.add(owner)
            continue
        found += matched
        unlisted += more
    if unlisted:
        log.info(
            "github boards: %s/%s proposals: %d owners hold boards past the listing's bound",
            src.namespace,
            src.name,
            unlisted,
        )
    for p in state["proposed"]:
        b = BoardId(p["owner"], p["number"])
        if b.owner in kept and (rule := github_boards.matching_rule(rules, p["title"])):
            found.append((b, p["title"], rule))
    seen = {(p["owner"], p["number"]): p["first_seen"] for p in state["proposed"]}
    room = max(0, int(settings.knowledge_boards_per_source_max) - len(chosen))
    ranked = sorted(found)
    state["proposed"] = [
        {
            "owner": b.owner,
            "number": b.number,
            "title": title,
            "rule": rule,
            "first_seen": seen.get((b.owner, b.number)) or now,
        }
        for b, title, rule in ranked[:room]
    ]
    # A kept owner's capped matches were not listed again: its stored count stays.
    capped = Counter(b.owner for b, _, _ in ranked[room:])
    capped.update({o: n for o, n in state["capped_by_owner"].items() if o in kept})
    state["capped_by_owner"] = dict(sorted(capped.items()))
    if not cut:
        state["proposal_rules"] = list(rules)
    return True


async def _owner_proposals(
    inst: Installation, owner: str, rules: Sequence[str], taken: Collection[BoardId]
) -> tuple[list[tuple[BoardId, str, str]], bool]:
    """The open boards of `owner` a rule matches that no item selects, each (board,
    title, rule), and whether the owner holds boards past OWNER_LIST_PAGES pages. Raises
    the client's errors."""
    found: list[tuple[BoardId, str, str]] = []
    after = ""
    for _ in range(github_boards.OWNER_LIST_PAGES):
        page = await github_issues.board_list(inst, owner, after=after)
        for ref in page.boards:
            b = BoardId(owner, ref.number)
            rule = github_boards.matching_rule(rules, ref.title)
            if rule and not ref.closed and b not in taken:
                found.append((b, ref.title, rule))
        if not (after := page.next_cursor):
            break
    return found, bool(after)


async def _listing(
    inst: Installation, b: BoardId, entry: dict[str, Any], run: sync.Pass
) -> github_issues.BoardPage | None:
    """Every page of the board, as one page holding every item; None when the listing
    ended incomplete, with the board's status set (`no_access`, `failed`, `too_large`)
    unless the pass cut it, which leaves the entry as it was. A board whose item count is
    past the pages' bound is `too_large` at its first page. RateLimited goes on."""
    bound = github_boards.BOARD_ITEM_PAGES * github_issues.BOARD_ITEM_PAGE
    items: list[github_issues.BoardItem] = []
    after = ""
    try:
        for _ in range(github_boards.BOARD_ITEM_PAGES):
            page = await github_issues.board_page(inst, b.owner, b.number, after=after)
            if page.total > bound:
                break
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
    inside: frozenset[str],
    entry: dict[str, Any],
    run: sync.Pass,
    result: sync.TurnResult,
    *,
    complete: bool,
) -> bool:
    """List the board whole and write its members' links (`_written`); False when a rate
    limit ended the step. The listing's start is the entry's `tried_at` however it ends,
    so a board whose listing never completes is asked for no more often than one that
    does. A repository not `inside` is outside the installation when its list was
    `complete`; after a list that stopped early, only one the board's last listing
    counted so is, and the others are `not_indexed`, so the counts do not move between
    turns that read the list whole and turns that do not."""
    started = utc_now()
    entry["tried_at"] = started.isoformat()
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
    wanted = github_boards.candidates(page.items, inside, indexed)
    heads = await link_targets.document_heads(src.org, [(src.namespace, u) for u in wanted])
    revisions = {uri: h.revision for (_, uri), h in heads.items()}
    planned = github_boards.plan(
        page.items,
        fields=page.fields,
        inside=inside,
        indexed=indexed,
        stored=frozenset(revisions),
        attribute_cap=settings.knowledge_relation_attributes_max,
        outside=None if complete else frozenset(entry.get("withheld_by_repository") or ()),
    )
    try:
        counts = await _written(src, b, planned, revisions)
    except OverloadedError:
        _log_closed()
        entry.update(status="pending", error="")
        return True
    if counts is None:
        entry.update(status="too_large", error="")
        return True
    carried = {
        fid: name
        for fid, (name, data_type) in page.fields.items()
        if data_type in github_boards.CARRIED_TYPES
    }
    # Links the writer refused, such as attributes a namespace's own `member_of` does not
    # declare, fail the board, naming why, though the listing was complete.
    refused = _refused(counts)
    entry.update(
        title=page.title,
        status="failed" if refused else "ok",
        error=f"links refused: {refused}" if refused else "",
        listed_at=started.isoformat(),
        fields=carried,
        counts=dict(planned.counts),
        withheld_by_repository=dict(planned.withheld_by_repository),
    )
    record_board_items("member", planned.counts["member"])
    record_board_items("withheld", planned.counts["withheld"])
    log.info(
        "github boards: %s/%s board %s: %d members, %d withheld, %d written, %d retracted%s",
        src.namespace,
        src.name,
        b.text(),
        planned.counts["member"],
        planned.counts["withheld"],
        counts.written,
        counts.retracted,
        f", refused: {refused}" if refused else "",
    )
    return True


def _refused(counts: WriteCounts) -> str:
    """The reasons the link writer refused assertions for, sorted and comma separated;
    '' when it refused none."""
    return ", ".join(sorted(r for r in counts.reasons if r in INVALIDS or r in REFUSALS))


async def _written(
    src: KnowledgeSource,
    b: BoardId,
    planned: github_boards.Plan,
    revisions: Mapping[str, int],
) -> WriteCounts | None:
    """Write the members whose link is new or whose attributes changed, and tombstone the
    live links of items the listing no longer holds, an item listed but not stored yet
    (`pending`) excepted: the writer's counts. None, writing nothing, when the board holds
    more live links than one read returns (`too_large`)."""
    board, cls = github_boards.board_address(b), github_boards.asserter(src.name, b)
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
    return await item_links_write.assert_batch(owned, writer=BOARD_WRITER, asserters=cls)


async def _live(src: KnowledgeSource, board: str, cls: str) -> dict[str, Mapping[str, str]] | None:
    """The attributes of each live link of the source's asserter of the board, by owner;
    None when the board holds as many as one read returns, so not every one was read."""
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
        board, cls = github_boards.board_address(b), github_boards.asserter(src.name, b)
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
