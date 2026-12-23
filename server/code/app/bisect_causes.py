"""The pull requests an issue's `caused_by` causes name, by authority, for
code.bisect_candidates (docs/architecture/links.md#authority-in-cause-ranking).

A strong link names the culprit before any scan. A lead (a link no trusted asserter
wrote, or a tracker `caused_by` edge, which carries no provenance) is ranked by its scan
score and never above a hit it ties. The links are read as a fetch reads them, through
the paged end read (`item_links_read.node_links`) under the one authority rule, so a link
whose owner the caller cannot read is dropped and counted nowhere. Their other ends are
kept as stored, so a number counts only once the tracker answers it as a pull request
the caller reads.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from server.auth.machines import fleet_at_cached
from server.code.app.bisect_facts import _budget, _expired
from server.core.ch import plain_reads, query_tag
from server.knowledge.app import item_links_read
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.item_links import LINK_STORE_MIGRATION
from server.observability import degradations
from server.settings import settings
from server.tracker.domain import bisect as bi
from server.tracker.domain.errors import TrackerUnavailable

logger = logging.getLogger(__name__)

# Not settings: the links each of an issue's two reads gathers, the numbers one
# `items_by_number` read answers, and the strong causes and the leads kept.
CAUSES_READ: Final = 64
ROWS_READ: Final = 64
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
    source: Any, org: str, tracker_ns: str, issue: Mapping[str, Any], edge_leads: Sequence[int]
) -> IssueCauses:
    """The causes of `issue`, the tracker row of an issue read under `tracker_ns`: the
    pull requests its readable `caused_by` links name, each at its strongest authority,
    and `edge_leads`, those its tracker `caused_by` edges name, as leads where no link
    names them strong. One statement under `tracker_ns` reads their tracker rows, strong
    ones first, then the edges', then the leads of links, since the link read leaves each
    other end unchecked; of the numbers it answers as pull requests, CAUSES_MAX of each
    authority are kept."""
    linked = await _linked(org, tracker_ns, str(issue.get("url") or ""), source.repos())
    strong = [n for n, authority in linked.items() if authority == "strong"]
    leads = list(dict.fromkeys(n for n in (*edge_leads, *linked) if linked.get(n) != "strong"))
    if not strong and not leads:
        return IssueCauses()
    # A number the tracker answers with no pull request is dropped before the cut, so
    # none crowds out a cause it answers; one read answers ROWS_READ numbers.
    asked = [*strong, *leads][:ROWS_READ]
    try:
        rows = await source.items_by_number(org, tracker_ns, asked)
    except TrackerUnavailable as e:
        # an end the tracker cannot answer is not used: the scan runs as with no cause
        degradations.partial("tracker", "cause_rows_dropped", e)
        logger.info("bisect: cause rows unavailable (%s)", e)
        return IssueCauses()
    prs = {n for n in asked if n in rows and int(rows[n].get("is_pr") or 0) == 1}
    strong = [n for n in strong if n in prs][:CAUSES_MAX]
    leads = [n for n in leads if n in prs][:CAUSES_MAX]
    return IssueCauses(strong, leads, {n: dict(rows[n]) for n in (*strong, *leads)})


async def _linked(org: str, tracker_ns: str, url: str, repos: Sequence[str]) -> dict[int, str]:
    """PR number -> `strong` | `lead` of the visible `caused_by` links of the issue at
    `url` to pull requests of the tracker's `repos`, in the scope of a links read
    addressed to `tracker_ns`, whose row names the issue, within the bisect's budget.
    Two reads: the strong links alone, so no number of leads at the issue cuts one out,
    and every authority (a downgraded row as a lead, as a fetch with `authority: all`
    shows it). {} before every replica reads the link tables, for an address no link can
    name, and when the read fails or runs out of time."""
    if not url or not await fleet_at_cached(LINK_STORE_MIGRATION):
        return {}
    try:
        address = canonical(url)
    except ValueError:  # not an address a link can name
        return {}
    try:
        with query_tag("code.bisect.causes"), plain_reads():
            async with asyncio.timeout(_budget(settings.tracker_live_bisect_budget_ms / 1000)):
                ends = await _cause_ends(org, tracker_ns, address)
    except TimeoutError as e:
        if not _expired("causes"):
            degradations.partial("knowledge", "cause_links_timed_out", e)
        return {}
    except Exception as e:  # noqa: BLE001 — the links rank the culprit; the scan stands without them
        degradations.partial("knowledge", "cause_links_dropped", e)
        logger.info("bisect: cause links unread (%s)", e)
        return {}
    return bi.cause_numbers(ends, repos)


async def _cause_ends(org: str, tracker_ns: str, address: str) -> list[tuple[str, str]]:
    """The `(other end as stored, authority)` of each `caused_by` link at the issue's
    keys: its address, the address's lookup forms and the aliases of the item stored at
    it in the tracker's namespace. The strong read's first."""
    scope = await item_links_read.scope_for(org, tracker_ns)
    [keys] = await item_links_read.seed_keys(scope, [((tracker_ns, address), address)])
    if not keys:
        return []
    # The issue is the tracker's row, not a document the caller was served: the seed
    # names no stored item, so the owner of every link is checked.
    seed = item_links_read.SeedRef("", "", address, tracker_ns, tuple(keys))
    reads = await asyncio.gather(
        *(
            item_links_read.node_links(
                scope,
                [seed],
                _CAUSED_BY,
                item_links_read.authority_terms(scope, authority),
                CAUSES_READ,
                ends="stored",
            )
            for authority in ("strong", "all")
        )
    )
    return [(link.other_address, link.authority) for got in reads for link in got[seed].links]
