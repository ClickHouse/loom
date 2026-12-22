"""Runs ingestion jobs (`server/knowledge/app/ingest_run.py`).

A pass runs one due job, one source's jobs in order and namespaces in turn
(`ingest_jobs.due`), under the job's own lease:
extraction and embedding are the expensive parts, and one source at a time
keeps a large file from starving the embedder's other callers, and gives the
job the whole pass deadline (`knowledge_ingest_max_pass_seconds`). A job
another process holds is skipped for the next due one. A job a crashed or
cancelled pass left `processing` is due again once no worker has updated it for
its lease's TTL, and runs from its first stage (the artifact is
content-addressed, vectors are reused, and a publish its own earlier run made is
found and not repeated); each such run counts toward its attempts. While an embedder or
store outage holds this process's passes (`dependency_holds`), a pass takes no job. A
candidate whose extractor service is held is passed over with no lease, read or write
(`ingest_jobs.offered`), and the pass takes the next one: the queue offers it no more
until the hold ends, and its namespace's next job, another route's, takes its place. A
read that offers only such jobs is followed by another at once, so the pass reaches
another namespace's job however many wait for a held route; its outcome counts the jobs
passed over and names the held routes' hosts.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass

from server.core import org_registry
from server.knowledge.app import dependency_holds, ingest_jobs, ingest_run
from server.knowledge.store.ingestions import Lane
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

# Due jobs one pass's first read takes to find one it can take, past one more a namespace
# that holds a job passed over for its held route; a read that offers only such jobs is
# followed by one of twice as many (`ingest_jobs.offered`).
_CANDIDATES = 8  # not a setting: the only other job skipped is another process's


@dataclass(frozen=True)
class IngestResult:
    state: str | None  # the state the pass's job ended in; None when it ran none


async def run_pass() -> IngestResult:
    state = None
    with record_pass("knowledge_ingest") as rec:
        if (hold := dependency_holds.held_shared()) is not None:
            rec.outcome = {"held": hold.dependency, "until": hold.until.isoformat()}
            pass_context.mark_idle()
            return IngestResult(state=None)
        refused = await org_registry.work_refused()
        passed: Counter[str] = Counter()
        if refused is not None:
            offer = await ingest_jobs.offered(
                _CANDIDATES,
                stale_after_s=ingest_run.JOB_LEASE_S,
                refused=refused,
                lane=Lane.INGEST,
                route_of=ingest_run.route_of,
            )
            passed = offer.passed
            for job in offer.jobs:
                pass_context.check_stop()
                if not org_registry.takes_work(job["org"], refused):
                    continue
                state = await ingest_run.take_and_run(job)
                if state is not None:
                    break
        rec.outcome = {
            "ran": int(state is not None),
            "state": state or "",
            **ingest_jobs.held_outcome(passed),
        }
    if state is None:
        pass_context.mark_idle()
    return IngestResult(state=state)
