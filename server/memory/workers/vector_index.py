"""Build, verify and drop the memory vector index of each memory scope whose method is
`hnsw`, and the memory chunk index of each namespace with such a scope, and fill, cluster
and keep the memory coded copies of each namespace with a scope whose method is `ivf`. A
pass with no such scope and none left to drop is two reads of the state table, one for
each index, and hourly a read of each copy's state and of the namespaces it holds."""

from server.core.ch import set_query_tag
from server.core.vectors.index.build import MAX_PASS_SECONDS as MAX_PASS_SECONDS
from server.memory.app.vector_index_build import WORKER, run_once
from server.workers import pass_context
from server.workers.status import record_pass


async def run_pass() -> dict[str, int]:
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER, trace_pass=False) as rec:
        outcome = await run_once()
        rec.outcome = dict(outcome)
    if not outcome:
        pass_context.mark_idle()
    return outcome
