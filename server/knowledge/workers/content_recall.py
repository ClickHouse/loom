"""The daily recall check of content vector search (`server.knowledge.app.recall_check`):
it raises the probes of each slice whose sampled recall@10 fell below the floor. Postgres
authority only: only content shards hold the counts. It holds no lease of its own: two
runners at a handover of the workers lease write the same marks."""

from __future__ import annotations

from server.workers.status import record_pass


async def run_pass() -> dict[str, int]:
    from server.knowledge.app import recall_check

    with record_pass("content_recall") as rec:
        result = await recall_check.adjust()
        rec.outcome = result.as_dict()
    return result.as_dict()


async def first_pass_due() -> bool:
    """Always: a daily pass on processes that live hours would otherwise wait out the boot
    stagger, and a pass reads only each shard's recall counts. A pass run again writes no
    second mark: a raise starts the slice's window again."""
    return True


__all__ = ["first_pass_due", "run_pass"]
