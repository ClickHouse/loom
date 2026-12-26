"""The daily recount's fault case (cases.py), run in a child under the cell's own environment
(child.py `recount`) against the run's shard containers. It judges R, that the counts agree
with the rows they count, and answers the problems it found, which the runner reports as
violations.

recount-killed-midway  a recount pass killed after it inserts its corrections and before it
                       clears the mark leaves the namespace marked; the next pass repeats
                       it, inserts nothing and clears the mark, and `term_df` equals the
                       recount from live postings

The case names its org apart (`fg-recount-*`), so it runs again on the same stores.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Mapping, Sequence
from unittest import mock

from scripts.gates.testsupport.fault_gate import directory_cases
from scripts.gates.testsupport.fault_gate.directory_cases import ShardCases
from server.core import content_directory
from server.knowledge.app import content_recount
from server.knowledge.domain import content_postings as postings
from server.knowledge.store import content_postings as store
from server.settings import settings
from tests.integration import _content_documents as documents

# The pass's wait for batches in flight, short for the case: its writes end before it.
_SETTLE_S = 1.0


class Killed(BaseException):
    """The kill, raised where the pass would clear its mark: a process that dies there runs
    none of its exception handlers, so it is no `Exception`."""


async def recount_killed_midway(shard: int) -> list[str]:
    """The case on shard `shard`: a namespace with a delta counted twice, marked, recounted
    by a pass killed before it clears the mark, then by a whole pass."""
    org = f"fg-recount-{secrets.token_hex(4)}"
    entry = await directory_cases.place(org, "ns-1", shard)
    c = await content_directory.client(shard)
    ns = documents.Ns(org, "ns-1", entry.org_id, entry.ns_id)
    await documents.group(c, ns, "", 0, wide=True)
    live = await documents.write(c, ns, "doc-a", ["alpha beta gamma", "beta delta beta"])
    ended = await documents.write(c, ns, "doc-b", ["gamma epsilon"])
    live += await documents.write(c, ns, "doc-c", ["delta zeta"])
    await documents.end(c, ns, "doc-b", ended)
    # A delta retried past the deduplication window: counted twice.
    again = postings.term_counts(live[-1:], chunk_sign=1, posting_sign=1)
    await store.insert_term_counts(c, again, f"{org}:retried")
    await store.mark_recount(c, org_id=ns.org_id, ns_id=ns.ns_id, org=org, namespace="ns-1")
    want = documents.expected((live, True))
    problems: list[str] = []
    if await documents.term_df(c, ns) == want:
        problems.append("setup: the counts were exact before the recount")
    kept = settings.knowledge_content_recount_settle_s
    settings.knowledge_content_recount_settle_s = _SETTLE_S
    try:
        # The heads the writes inserted are older than the settle time at the pass's read.
        await asyncio.sleep(_SETTLE_S * 2)
        with mock.patch.object(store, "clear_mark", side_effect=Killed):
            try:
                await content_recount.recount([shard])
                problems.append("the pass ran past the kill")
            except Killed:
                pass
        if not _marked(await store.marks(c), ns):
            problems.append("a pass killed before it cleared the mark left no mark")
        if await documents.term_df(c, ns) != want:
            problems.append("the killed pass's corrections did not bring term_df to the recount")
        result = await content_recount.recount([shard])
        if _marked(await store.marks(c), ns):
            problems.append("the next pass left the namespace marked")
        if result.unsettled:
            problems.append(f"the next pass found {result.unsettled} namespace(s) unsettled")
        if await documents.term_df(c, ns) != want:
            problems.append("after the next pass term_df is not the recount from live postings")
        if await store.recount(c, ns.org_id, ns.ns_id):
            problems.append("after the next pass the recount still finds corrections")
    finally:
        settings.knowledge_content_recount_settle_s = kept
    return problems


def _marked(marks: Sequence[store.Mark], ns: documents.Ns) -> bool:
    return any((m.org_id, m.ns_id) == (ns.org_id, ns.ns_id) for m in marks)


async def _killed_midway(shards: Mapping[str, int]) -> list[str]:
    return await recount_killed_midway(shards["pooled-1"])


CASES: ShardCases = {"recount-killed-midway": ("R", _killed_midway)}
