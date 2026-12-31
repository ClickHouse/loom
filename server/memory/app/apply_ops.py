"""memory.apply and memory.sweep_expired: the writes that can touch more than one
row (wire models in server/memory/api/models_crud.py)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from server.core import label_scope, request_work
from server.core.shielded import finish_cleanup
from server.memory.api.models_apply import MemoryApplyInput, MemoryApplyOutput
from server.memory.api.models_crud import MemorySweepExpiredInput, MemorySweepExpiredOutput
from server.memory.domain import protection
from server.memory.store import protection_gate


async def handle_memory_sweep_expired(inp: MemorySweepExpiredInput) -> MemorySweepExpiredOutput:
    """One expiry pass over the namespace's own rows the caller is served: the answer
    counts and names only those. The read prunes by the namespace's name and applies the
    caller's removal entries to the rows it reads, so its store figures are held back
    first, by the scope and the org (`request_work.withhold_store_parts_under`)."""
    from server.memory.app.expiry import ExpiryConfig, run_pass
    from server.settings import settings as _settings

    label = label_scope.without_requested(await label_scope.scope(inp.org, [inp.namespace]))
    await request_work.withhold_store_parts_under(inp.org, label)
    res = await run_pass(
        ExpiryConfig(
            batch_size=inp.limit,
            demote_factor=_settings.memory_expiry_demote_factor,
            demote_floor=_settings.memory_expiry_demote_floor,
            org_filter=inp.org,
            namespace_filter=inp.namespace,
            dry_run=inp.dry_run,
            label=label,
        )
    )
    return MemorySweepExpiredOutput(**res.as_dict())


def apply_audit_subject(input: MemoryApplyInput, response: Any) -> dict[str, Any]:
    """What a memory.apply's audit row records: the input as the default subject shapes
    it, a search target's query as its length alone, with `target.rows` kept as sent (each
    key and its version as decimal text). The default keeps a list of objects as its length
    whole, which would name no row."""
    from server.observability import audit

    subject = audit.input_subject(input)
    if input.target.rows:
        subject["target"]["rows"] = [
            {"memory_key": ref.memory_key, "version": str(ref.version)} for ref in input.target.rows
        ]
    return subject


async def handle_memory_apply(inp: MemoryApplyInput) -> MemoryApplyOutput:
    from server.memory.app.apply import PROTECTED_FROM, apply_named, apply_one, resolve
    from server.memory.app.expiry import FailedMirrors

    rows, truncated = await resolve(inp)
    change = PROTECTED_FROM.get(inp.action)
    leaves: Callable[[Any], bool] = (
        await protection_gate.skipper(inp.org, inp.namespace, change)
        if change
        else lambda _row: False
    )
    out = MemoryApplyOutput(
        action=inp.action,
        dry_run=inp.dry_run,
        target=inp.target.kind,
        matched=len(rows),
        truncated=truncated,
    )
    # The rows' failed search mirrors, recorded once for the call, to its end through a
    # cancellation (anyio cancels again at each await of a cancelled call).
    failed = FailedMirrors("memory.apply")
    try:
        if inp.target.rows:
            # Every row named, in the order sent, a key with no live head included.
            heads = {row.memory_key: row for row in rows}
            for ref in inp.target.rows:
                head = heads.get(ref.memory_key)
                out.rows.append(await apply_named(head, ref, inp, leaves=leaves, failed=failed))
        else:
            for row in rows:
                out.rows.append(await apply_one(row, inp, leaves=leaves, failed=failed))
    finally:
        await finish_cleanup(failed.record(), name="memory.apply.mirror_failures")
    for r in out.rows:
        if r.status == "applied":
            out.applied += 1
        elif r.status == "would_apply":
            out.would_apply += 1
        elif r.status == "refused":
            out.refused += 1
            out.skipped_protected += r.detail == protection.REASON
        elif r.status == "noop":
            out.noop += 1
        else:
            out.failed += 1
        out.protected.pinned += r.pinned
        out.protected.verified += r.verified
        out.protected.has_files += r.has_files
    return out
