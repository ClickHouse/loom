"""The pull requests an issue's `caused_by` causes name, by authority, for
code.bisect_candidates (docs/architecture/links.md#authority-in-cause-ranking).

A strong link names the culprit before any scan. A lead (a link no trusted asserter
wrote, or a tracker `caused_by` edge, which carries no provenance) is ranked by its scan
score and never above a hit it ties. The links are read as a fetch reads them: one paged
end read (`item_links_read.node_links`) under the one authority rule, so a link whose
owner the caller cannot read is dropped and counted nowhere. Their other ends are kept as
stored, so a number counts only once the tracker answers it as a pull request the caller
reads.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from server.auth.machines import fleet_at_cached
from server.core.ch import plain_reads, query_tag
from server.knowledge.app import item_links_read
from server.knowledge.domain.addresses import canonical
from server.knowledge.domain.item_links import LINK_STORE_MIGRATION
from server.observability import degradations
from server.tracker.domain import bisect as bi
from server.tracker.domain.errors import TrackerUnavailable

logger = logging.getLogger(__name__)

# Not settings: the links one issue's read gathers, and the strong causes and the leads
# it keeps of them.
CAUSES_READ: Final = 64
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
    names them. At most CAUSES_MAX of each, strong ones first, newest first; then only
    those the tracker answers as a pull request row, read in one statement under
    `tracker_ns`: the link read leaves each other end unchecked."""
    url = str(issue.get("url") or "")
    numbers = await _linked(org, tracker_ns, url, source.repos())
    for n in edge_leads:
        numbers.setdefault(n, "lead")
    strong = [n for n, authority in numbers.items() if authority == "strong"][:CAUSES_MAX]
    leads = [n for n, authority in numbers.items() if authority == "lead"][:CAUSES_MAX]
    if not strong and not leads:
        return IssueCauses()
    try:
        rows = await source.items_by_number(org, tracker_ns, [*strong, *leads])
    except TrackerUnavailable as e:
        # an end the tracker cannot answer is not used: the scan runs as with no cause
        degradations.partial("tracker", "cause_rows_dropped", e)
        logger.info("bisect: cause rows unavailable (%s)", e)
        return IssueCauses()
    prs = {n: dict(r) for n, r in rows.items() if int(r.get("is_pr") or 0) == 1}
    return IssueCauses(
        [n for n in strong if n in prs],
        [n for n in leads if n in prs],
        {n: prs[n] for n in (*strong, *leads) if n in prs},
    )


async def _linked(org: str, tracker_ns: str, url: str, repos: Sequence[str]) -> dict[int, str]:
    """PR number -> `strong` | `lead` of the visible `caused_by` links of the issue at
    `url` to pull requests of the tracker's `repos`, read with every authority (a
    downgraded row as a lead, as a fetch with `authority: all` shows it) in the scope of
    a links read addressed to `tracker_ns`, whose row names the issue. {} before every
    replica reads the link tables, for an address no link can name, and when the read
    fails."""
    if not url or not await fleet_at_cached(LINK_STORE_MIGRATION):
        return {}
    try:
        address = canonical(url)
    except ValueError:  # not an address a link can name
        return {}
    try:
        with query_tag("code.bisect.causes"), plain_reads():
            scope = await item_links_read.scope_for(org, tracker_ns)
            # The issue's keys: its address, the address's lookup forms and the aliases of
            # the item stored at it in the tracker's namespace.
            [keys] = await item_links_read.seed_keys(scope, [((tracker_ns, address), address)])
            if not keys:
                return {}
            # The issue is the tracker's row, not a document the caller was served: the
            # seed names no stored item, so the owner of every link is checked.
            seed = item_links_read.SeedRef("", "", address, tracker_ns, tuple(keys))
            got = await item_links_read.node_links(
                scope,
                [seed],
                _CAUSED_BY,
                item_links_read.authority_terms(scope, "all"),
                CAUSES_READ,
                ends="stored",
            )
    except Exception as e:  # noqa: BLE001 — the links rank the culprit; the scan stands without them
        degradations.partial("knowledge", "cause_links_dropped", e)
        logger.info("bisect: cause links unread (%s)", e)
        return {}
    return bi.cause_numbers(
        ((link.other_address, link.authority) for link in got[seed].links), repos
    )
