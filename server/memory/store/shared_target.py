"""Serialize publication and retirement of one shared key across embedding models."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from server.core import lease_writes
from server.core.repo_base import _CHClient


@dataclass
class _Holder:
    name: str
    task: asyncio.Task[object] | None
    mark: Callable[[bool], None]
    uncertain: set[object] = field(default_factory=set)
    active: bool = True


_holders: ContextVar[tuple[_Holder, ...]] = ContextVar("shared_target_holders", default=())


def _name(org: str, namespace: str, target_key: str) -> str:
    encoded = json.dumps([org, namespace, target_key], separators=(",", ":"))
    return "memory_shared_target/" + hashlib.sha256(encoded.encode()).hexdigest()


@asynccontextmanager
async def _scope(holder: _Holder) -> AsyncIterator[Callable[[bool], None]]:
    scope = object()

    def mark_uncertain(value: bool) -> None:
        if value:
            holder.uncertain.add(scope)
        else:
            holder.uncertain.discard(scope)
        holder.mark(bool(holder.uncertain))

    yield mark_uncertain
    # An unresolved nested send stays in the set even after its scope exits.


@asynccontextmanager
async def shared_target(
    ch: _CHClient, org: str, namespace: str, target_key: str
) -> AsyncIterator[Callable[[bool], None]]:
    """Hold the target before source/consent fences; a definition claim comes first.

    Mark True before sending and False only once every send in this scope has a
    determinate outcome. Never clear in a finally after a timeout or cancellation:
    an unresolved send retains the durable lease until its safe expiry. Each nested
    scope owns its marker, so clearing an outer scope cannot clear an inner send.
    Reentrancy belongs to the current task, not children inheriting its context.
    """
    # Share the publication fence's client and admission budget.
    from server.memory.store import refusals

    name = _name(org, namespace, target_key)
    task = asyncio.current_task()
    for holder in _holders.get():
        if holder.name == name and holder.task is task and holder.active:
            async with _scope(holder) as mark:
                yield mark
            return

    async with lease_writes.fenced_many(
        [name], ch=refusals._lease_client(ch), wait_s=refusals._admission_wait_s()
    ) as leased_mark:
        holder = _Holder(name, task, leased_mark)
        token = _holders.set((*_holders.get(), holder))
        try:
            async with _scope(holder) as mark:
                yield mark
        finally:
            holder.active = False
            _holders.reset(token)
