"""The fold worker's mutation check: whether a partition's patch parts were folded
(`APPLY PATCHES`, `server/core/patch_parts.py`) since they were written, submitting the
fold when none was.

The mutation log is the worker's state: a fold is found by its command and its creation
time, so a second copy of the worker, or a pass after a crash, finds the first one's fold
instead of submitting another.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core import patch_parts
from server.erasure.store.mutations import MutationFailed, kill_mutation, latest_mutation


def _fold_tag(partition_id: str) -> str:
    return f"APPLY PATCHES IN PARTITION ID '{partition_id}'"


async def check_or_submit_fold(
    table: str, partition_id: str, *, since: datetime, ch: Any = None
) -> bool:
    """True once a fold of the partition created at or after `since` is done. With none
    since, this submits one and answers False: the next pass looks again. A failing one is
    killed, since it would hold back every later mutation of the table, erasure's
    included, and raises MutationFailed; the next pass submits it again."""
    row = await latest_mutation(table, _fold_tag(partition_id), since=since, ch=ch)
    if row is None:
        await patch_parts.fold(table, partition_id, wait=False, ch=ch)
        return False
    if int(row.get("is_done") or 0):
        return True
    reason = str(row.get("latest_fail_reason") or "")
    if reason:
        await kill_mutation(table, str(row.get("mutation_id") or ""), ch=ch)
        raise MutationFailed(f"mutation {row.get('mutation_id')} on {table} failed: {reason}")
    return False
