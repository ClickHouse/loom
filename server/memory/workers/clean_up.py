"""The automatic clean-up worker: once a day, one pass over the namespaces that turned it
on (`server.memory.app.clean_up_pass`). Always registered: `clean_up_auto` is the opt-in."""

from __future__ import annotations

from server.core.ch import set_query_tag
from server.memory.app import clean_up_pass
from server.workers.status import record_pass

WORKER = clean_up_pass.WORKER


async def run_pass() -> dict[str, int]:
    """One pass; its outcome is what `clean_up_pass.run` counts."""
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        done = rec.outcome = await clean_up_pass.run()
    return done
