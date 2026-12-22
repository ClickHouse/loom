"""The code half of a parked page's serve-time check: each `code.bisect_candidates`
candidate a reply budget cut, read again by its PR number where the bisect read it, while
the caller still reads that place.

A candidate drawn from a tracker (the one bound to the code namespace or a linked one) is
read in that tracker, which the caller must still reach through the code namespace's
binding (`authorized_tracker_namespaces`); one drawn from the repository's own PR ledger
is read in `loom.code_pr_history` of the code namespace, which the transport authorized
for the page's call. A candidate is served as the bisect ranked and marked it, with its
title as read now; one parked in another code namespace, whose tracker the caller no
longer reaches, or whose PR is not found, fails. No scan, rerank or model call runs. A
tracker that cannot answer raises (`tracker_records`), which fails the page's code leg.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

from server.code.store.index import CodeRepo
from server.tracker.api.models import ITEM_NUMBERS_MAX, TrackerItemInput

# A parked ref of a candidate, with its index in the parked list.
Ref = tuple[int, Mapping[str, Any]]
# The longest title a candidate serves (`bisect.Candidate.as_dict`).
_TITLE_CHARS = 160


async def serve_parked_candidates(
    org: str, namespace: str, refs: Sequence[Ref]
) -> tuple[list[tuple[int, Any]], int]:
    """The parked candidates `refs` of a bisect of the code namespace `namespace` that the
    caller reads now, each with its ref's index, in the order of `refs`; and how many refs
    failed. Each place is read once: a tracker `ITEM_NUMBERS_MAX` numbers at a time, the
    ledger in one statement."""
    from server.tracker.app.binding import authorized_tracker_namespaces

    places = {_place(ref) for _, ref in refs if _in(org, namespace, ref)}
    trackers = {t for t in places if t}
    reached = set(await authorized_tracker_namespaces(org, namespace)) if trackers else set()
    wanted: dict[str, list[int]] = {}
    for _, ref in refs:
        place, number = _place(ref), str(ref.get("item") or "")
        if _in(org, namespace, ref) and number.isdigit() and (not place or place in reached):
            wanted.setdefault(place, []).append(int(number))
    titles = await _titles(org, namespace, wanted)
    served: list[tuple[int, Any]] = []
    for i, ref in refs:
        title = titles.get((_place(ref), str(ref.get("item") or "")))
        if title is None or not _in(org, namespace, ref):
            continue
        served.append((i, {**(ref.get("reading") or {}), "title": title[:_TITLE_CHARS]}))
    return served, len(refs) - len(served)


async def _titles(
    org: str, namespace: str, wanted: Mapping[str, list[int]]
) -> dict[tuple[str, str], str]:
    """The title of each wanted PR found, by its place ("" for the ledger) and number."""
    from server.tracker.app.handlers import tracker_records

    reads = [
        (place, numbers[start : start + ITEM_NUMBERS_MAX])
        for place, numbers in wanted.items()
        if place
        for start in range(0, len(numbers), ITEM_NUMBERS_MAX)
    ]
    ledger = wanted.get("", [])
    outputs, prs = await asyncio.gather(
        asyncio.gather(
            *(
                tracker_records(TrackerItemInput(org=org, namespace=place, numbers=numbers))
                for place, numbers in reads
            )
        ),
        CodeRepo().prs_by_number(org, namespace, ledger) if ledger else _none(),
    )
    found = {
        (place, str(item["number"])): str(item.get("title") or "")
        for (place, _), items in zip(reads, outputs, strict=True)
        for item in items
        if item.get("kind") == "pr"
    }
    found.update({("", str(number)): str(row.get("title") or "") for number, row in prs.items()})
    return found


async def _none() -> dict[int, dict[str, Any]]:
    return {}


def _in(org: str, namespace: str, ref: Mapping[str, Any]) -> bool:
    """Whether `ref` was parked by a bisect of the code namespace the page's call reads."""
    return ref.get("org") == org and ref.get("ns") == namespace


def _place(ref: Mapping[str, Any]) -> str:
    """The tracker namespace a parked candidate was read from, "" for the PR ledger."""
    return str(ref.get("tracker") or "")


__all__ = ["serve_parked_candidates"]
