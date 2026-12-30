"""The pull requests an issue's `caused_by` causes name, by authority, for
code.bisect_candidates (docs/architecture/links.md#authority-in-cause-ranking).

A strong link names the culprit before any scan. A lead (a link no trusted asserter
wrote, or a tracker `caused_by` edge, which carries no provenance) is ranked by its scan
score and never above a hit it ties. The links are read as a fetch reads them, through
the paged end read (`item_links_read.node_links`) under the one authority rule, so a link
whose owner the caller cannot read is dropped and counted nowhere. Their other ends are
kept as stored, so a pull request counts only once the tracker answers its `repo#number`
as one the caller reads. A cause served notes the rows of the items asserting the links
that name it on the run's record of the caller's reads.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from server.code.app.bisect_facts import STAGE_MIN_S, _budget, _expired, _short
from server.core.ch import plain_reads, query_tag
from server.core.instances import fleet_at_cached
from server.identity.app.namespace_ontology import load_relations
from server.knowledge.app import item_links_read
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.item_links import LINK_STORE_MIGRATION
from server.observability import degradations
from server.settings import settings
from server.tracker.domain import bisect as bi
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.namespaces import REFS_READ, ref_of

logger = logging.getLogger(__name__)

# not a setting: the links each read of an issue's causes gathers.
CAUSES_READ: Final = 64
# not a setting: the strong causes and the leads kept of one issue, each, which the
# bisect ranking reads whole.
CAUSES_MAX: Final = 8
# The stored pair a cause is read at: a `caused_by` link from the issue, which is also how
# a `causes` link to the issue is stored.
_CAUSED_BY: Final = (("caused_by", "out"),)


@dataclass(frozen=True)
class IssueCauses:
    """The pull requests an issue's causes name, each one the caller reads in the
    tracker: `strong` names the culprit, `leads` rank by the scan, and `rows` holds the
    tracker row of each."""

    strong: list[int] = field(default_factory=list)
    leads: list[int] = field(default_factory=list)
    rows: dict[int, dict[str, Any]] = field(default_factory=dict)


async def issue_causes(
    source: Any,
    org: str,
    tracker_ns: str,
    issue: Mapping[str, Any],
    edge_leads: Sequence[tuple[str, int]],
) -> IssueCauses:
    """The causes of `issue`, the tracker row of an issue read under `tracker_ns`: the
    pull requests its readable `caused_by` links name, each at its strongest authority,
    and `edge_leads`, the `(repository, number)` its tracker `caused_by` edges name, as
    leads where no link names them strong. One `items_by_ref` read under `tracker_ns`
    reads the row at each `repo#number`, strong links' first, then the edges', then the
    leads of links, since the link read leaves each other end unchecked: a cause counts
    only when the tracker answers its ref as a pull request. Of the numbers it answers so,
    CAUSES_MAX of each authority are kept, and the rows of the items asserting the links
    that name each kept one at the authority it is held at are noted on the run's record
    of the caller's reads (`item_links_read.note_served`), so a write drawn from the
    answer carries a labelled row's label set."""
    linked, drawn = await _linked(
        org, tracker_ns, str(issue.get("url") or ""), await source.repos()
    )
    asked_first = [pr for pr, authority in linked.items() if authority == "strong"]
    # A ref the tracker answers with no pull request is dropped before the cut, so none
    # crowds out a cause it answers. One read answers REFS_READ refs, the lowest past
    # that, so the cut is made here, in the order asked.
    asked = list(dict.fromkeys([*asked_first, *edge_leads, *linked]))[:REFS_READ]
    if not asked:
        return IssueCauses()
    try:
        rows = await source.items_by_ref(org, tracker_ns, [ref_of(*pr) for pr in asked])
    except TrackerUnavailable as e:
        # an end the tracker cannot answer is not used: the scan runs as with no cause
        degradations.partial("tracker", "cause_rows_dropped", e)
        logger.info("bisect: cause rows unavailable (%s)", e)
        return IssueCauses()

    def held_as(pr: tuple[str, int]) -> str:
        row = rows.get(ref_of(*pr))
        if row is None or int(row.get("is_pr") or 0) != 1:
            return ""
        if linked.get(pr) == "strong":
            return "strong"
        return "lead"  # a lead link or a tracker edge

    # The pool keys candidates by number: of two repositories' pull requests of one
    # number, the first asked holds it, a strong one before any lead.
    kept: dict[int, tuple[str, tuple[str, int]]] = {}
    for pr in asked:
        if held := held_as(pr):
            kept.setdefault(pr[1], (held, pr))
    strong = [n for n, (held, _) in kept.items() if held == "strong"][:CAUSES_MAX]
    leads = [n for n, (held, _) in kept.items() if held == "lead"][:CAUSES_MAX]
    served = {n: kept[n][1] for n in (*strong, *leads)}
    item_links_read.note_served(r for pr in served.values() for r in drawn.get(pr, ()))
    return IssueCauses(strong, leads, {n: dict(rows[ref_of(*pr)]) for n, pr in served.items()})


# (repository, PR number) -> `strong` | `lead`, and the rows of the items asserting the
# links that name it at that authority (`item_links_read.asserting_rows`).
Linked = tuple[dict[tuple[str, int], str], dict[tuple[str, int], list[item_links_read.ServedRow]]]


async def _linked(org: str, tracker_ns: str, url: str, repos: Sequence[str]) -> Linked:
    """(repository, PR number) -> `strong` | `lead` of the visible `caused_by` links of
    the issue at `url` to pull requests of the tracker's `repos`, in the scope of a links
    read addressed to `tracker_ns`, whose row names the issue, within the bisect's
    budget, with the rows each draws on (`Linked`). Empty before every replica reads the
    link tables, for an address no link can name, when too little is left of the call's
    deadline to start (the cut names `cause_links`), and when the read fails or runs out
    of time."""
    if not url or not await fleet_at_cached(LINK_STORE_MIGRATION):
        return {}, {}
    try:
        address = canonical(url)
    except ValueError:  # not an address a link can name
        return {}, {}
    if _short(STAGE_MIN_S, "cause_links"):
        return {}, {}
    try:
        with query_tag("code.bisect.causes"), plain_reads():
            async with asyncio.timeout(_budget(settings.tracker_live_bisect_budget_ms / 1000)):
                ends = await _cause_ends(org, tracker_ns, address)
    except TimeoutError as e:
        if not _expired("cause_links"):
            degradations.partial("knowledge", "cause_links_timed_out", e)
        return {}, {}
    except Exception as e:  # noqa: BLE001 — the links rank the culprit; the scan stands without them
        degradations.partial("knowledge", "cause_links_dropped", e)
        logger.info("bisect: cause links unread (%s)", e)
        return {}, {}
    linked = bi.cause_numbers(((other, authority) for other, authority, _ in ends), repos)
    drawn: dict[tuple[str, int], list[item_links_read.ServedRow]] = {}
    for other, authority, rows in ends:
        for pr, held in bi.cause_numbers([(other, authority)], repos).items():
            if held == linked[pr]:
                drawn.setdefault(pr, []).extend(rows)
    return linked, drawn


async def _cause_ends(
    org: str, tracker_ns: str, address: str
) -> list[tuple[str, str, tuple[item_links_read.ServedRow, ...]]]:
    """The `(other end as stored, authority, its asserting items' rows)` of each
    `caused_by` link at the issue's keys: its address, the address's lookup forms and the
    aliases of the item stored at it in the tracker's namespace, the rows as
    `item_links_read.asserting_rows` gives them. One read takes every authority (a
    downgraded row as a lead, as a fetch with `authority: all` shows it). A read cut short
    keeps its first links in key order, so leads at the issue could cut a strong link out
    of it: only then does a second read take the strong links alone, and its links come
    first. No row stored under a derived rule's name of the tracker's namespace is read: a
    rule's links are computed at read."""
    scope = await item_links_read.scope_for(org, tracker_ns)
    skip = (await load_relations(org, tracker_ns)).derived_names
    at = item_links_read.SeedRef(tracker_ns, address, address, tracker_ns, ())
    # No check admitted the issue, so its alias read, which reads the aliases of whatever
    # item is stored at its address, runs uncounted.
    [keyed] = await item_links_read.uncounted(item_links_read.with_keys(org, [at]))
    if not keyed.keys:
        return []
    # The issue is the tracker's row, not a document the caller was served: the seed
    # names no stored item, so the owner of every link is checked.
    seed = dataclasses.replace(keyed, namespace="", source_uri="")
    hub_degree = settings.knowledge_links_hub_degree

    async def read(authority: Literal["strong", "all"]) -> item_links_read.NodeLinks:
        terms = item_links_read.authority_terms(scope, authority)
        got = await item_links_read.node_links(
            scope,
            [seed],
            _CAUSED_BY,
            terms,
            CAUSES_READ,
            hub_degree=hub_degree,
            skip=skip,
            ends="stored",
        )
        return got[seed]

    every = await read("all")
    reads = [await read("strong"), every] if every.degree_bounded else [every]
    return [
        (link.other_address, link.authority, item_links_read.asserting_rows(got, link))
        for got in reads
        for link in got.links
    ]
