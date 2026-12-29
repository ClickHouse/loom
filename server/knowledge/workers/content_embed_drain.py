"""The embedding drain: each pass sends the content shards' queued chunks to the content
embedder and returns their vectors to their namespaces' writers
(`server.knowledge.app.embed_drain`), after stepping every namespace that changes embedding
model (`server.knowledge.app.model_switch.step_all`). Postgres authority only: only content
shards queue chunks. The steps run first, so a drain that spends the pass leaves them their
time, and steps that fail never keep the drain from its shards. Each shard's drain holds a
lease of its own, and so do the steps."""

from __future__ import annotations

from typing import Any

from server.core.ch import set_query_tag
from server.workers import pass_context
from server.workers.status import record_pass

WORKER = "content_embed_drain"


async def run_pass() -> dict[str, Any]:
    from server.knowledge.app import embed_drain, model_switch

    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        try:
            steps = await model_switch.step_all()
        except Exception as e:  # noqa: BLE001 — the steps' lease or directory failing must not stop the drain
            pass_context.note_failure(e, "content model switch")
            steps = 0
        outcome = {**(await embed_drain.drain()).as_dict(), "switch_steps": steps}
        rec.outcome = outcome
    return outcome
