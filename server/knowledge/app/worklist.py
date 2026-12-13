"""What the knowledge plane lists in a namespace's worklist: the open problem reports,
to its admins, and the corrections that stopped or whose change plan waits for review,
to its writers."""

from __future__ import annotations

from typing import Any

from server.knowledge.app import copy_freshness
from server.knowledge.app.report_counts import open_report_counts
from server.knowledge.domain.correction_plan import PARTLY_APPLIED
from server.knowledge.domain.reports import OPEN_STATES
from server.knowledge.store import corrections as corrections_store
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import reports as reports_store
from server.memory.app.provenance import acting_actor
from server.memory.domain.provenance import is_pipeline_actor
from server.memory.domain.worklist import LISTING_ROLES, Caller, Entry


def _target(row: dict[str, Any], known: set[str]) -> tuple[str, str]:
    """What the entry of a report names as its target: a memory's key, the address of the
    namespace's own document in `known`, and no address for any other document or for a
    report with no target."""
    if not row["target_kind"]:
        return "report", ""
    if row["target_kind"] == "memory":
        return "memory", str(row["target_key"])
    own = not row["target_copy"] and row["target_key"] in known
    return "document", str(row["target_key"]) if own else ""


async def open_reports(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The namespace's reports that are open, taken or wait for evidence: the whole
    count, which is the knowledge plane's one open-report count, and at most `limit` of
    them, the oldest filed first. The kind's listing role already asked the caller for
    admin, the role of the report queue. An entry holds the report's id, kind, state and
    filing time, and no word of the report, its reporter or its assignee.

    A document's address is named only for a document of the namespace itself that the
    namespace still holds, deleted ones included, and that a read of the namespace
    serves: not for an assigned source's copy nobody verified within the bound. A
    mirrored copy's address belongs to the readers its source admits and is served with
    a proof of that access; this answer carries none, so it names no mirrored copy, and
    the read prepares no mirror plan."""
    total = (await open_report_counts(org, namespace)).total
    if limit == 0:
        return total, False, []
    rows = await reports_store.list_reports(
        org,
        namespace,
        states=list(OPEN_STATES),
        kinds=[],
        target_kind="",
        target_key="",
        assignee="",
        reporter="",
        limit=limit,
        oldest_first=True,
    )
    own = [
        str(r["target_key"])
        for r in rows
        if r["target_kind"] == "document" and not r["target_copy"]
    ]
    # A withheld copy is not looked up: its report lists with no address.
    own = await copy_freshness.served(org, namespace, own)
    known = await documents_repo.known_uris(org, namespace, own) if own else set()
    entries = []
    for row in rows:
        target_kind, target_key = _target(row, known)
        entries.append(
            Entry(
                kind="report",
                target_kind=target_kind,
                target_key=target_key,
                agent="-",
                # The id the settling op takes.
                ref=str(row["report_id"]),
                revision=None,
                state=str(row["state"]),
                label=str(row["kind"]),
                waiting_since=row["created_at"],
            )
        )
    return total, False, entries


async def corrections_waiting(
    org: str, namespace: str, limit: int, caller: Caller
) -> tuple[int, bool, list[Entry]]:
    """The corrections that wait for a person: the ones that stopped before they ended,
    and the ones whose change plan waits for review or is applied in part. The whole
    count, and at most `limit` of them, the oldest change first. An admin of the
    namespace is answered the namespace's; anyone else the ones the request's principal
    opened, as the correction list answers them, and none, with no statement sent, when
    no principal names the caller or the principal is spelled as a pipeline's actor. The
    read has no scan cap, so the count is exact. An
    entry holds the correction's id, its state and its plan's two counts, and no input,
    reason, plan text or opener."""
    opener = None
    if caller.role != LISTING_ROLES[-1]:
        opener = acting_actor()
        if not opener or is_pipeline_actor(opener):
            return 0, False, []
    # A count-only call asks for one row: the first row carries the count.
    rows = await corrections_store.waiting_corrections(
        org, namespace, opened_by=opener, limit=max(limit, 1)
    )
    entries = [
        Entry(
            kind="correction",
            target_kind="correction",
            target_key=str(row["correction_id"]),
            agent="-",
            # The id the correction ops take, and the address of its record.
            ref=str(row["correction_id"]),
            revision=None,
            state="interrupted" if row["interrupted"] else str(row["plan_state"]),
            label=(
                f"{int(row['applied_items'])} of {int(row['plan_items'])} plan items applied"
                if not row["interrupted"] and row["plan_state"] == PARTLY_APPLIED
                else ""
            ),
            waiting_since=row["updated_at"],
        )
        for row in rows[:limit]
    ]
    return (int(rows[0]["total"]) if rows else 0), False, entries
