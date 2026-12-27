"""A collection's limits on the per-item content a clamped read serves
(`server.core.per_item_scope`): the limits each of a read's collections sets, its own or the
deployment default (`limits_for`), and when `collection.settings_set` may change them
(`admit`). Read once per request and never kept past it: a wider limit kept after an
administrator narrowed it would serve the content."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

from server.auth import machines
from server.core import per_item_scope
from server.core.ch import CHClient
from server.core.per_item_scope import (
    BULK_LIMIT,
    LIMIT_NAMES,
    LIMITS_MIGRATION,
    RECALL_LIMIT,
    Limit,
    StoredLimit,
    limit_of,
    served_limit,
)
from server.identity.store import namespaces as namespaces_repo
from server.settings import settings


def stored_of(row: Mapping[str, Any] | None) -> dict[str, StoredLimit]:
    """The limits a registry row holds as they are served, by name: '' for none, and for
    no row."""
    return {name: served_limit((row or {}).get(name, "")) for name in LIMIT_NAMES}


async def limits_for(org: str, collections: Sequence[str]) -> dict[str, Mapping[str, Limit]]:
    """{collection: {limit name: the limit it sets}} for each of `collections`: its own,
    else the deployment default, which also binds a name with no directory row. A request
    reads each collection's once, the plans that read at once sharing one read
    (`per_item_scope.limits_read`); outside a request each call reads. A failed read
    raises, for every plan of the request that waits on it: the caller serves no per-item
    content."""
    held = per_item_scope.limits_read()
    if held is None:
        return dict(await _read(org, collections))
    wanted = list(dict.fromkeys(collections))
    if missing := [ns for ns in wanted if (org, ns) not in held]:
        read = asyncio.ensure_future(_read(org, missing))
        keys = [(org, ns) for ns in missing]
        held.update(dict.fromkeys(keys, read))
        read.add_done_callback(lambda done: _forget_cancelled(held, keys, done))
    # Shielded: another plan may still await the read when this one is cancelled.
    return {ns: (await asyncio.shield(held[(org, ns)]))[ns] for ns in wanted}


def _forget_cancelled(
    held: dict[tuple[str, str], per_item_scope.LimitsRead],
    keys: Sequence[tuple[str, str]],
    done: per_item_scope.LimitsRead,
) -> None:
    """Forget a cancelled read, so the next plan reads again; a failed one stays, and
    fails every plan of the request. Its failure is retrieved here, so the loop never logs
    it unretrieved."""
    if not done.cancelled():
        done.exception()
        return
    for key in keys:
        if held.get(key) is done:
            del held[key]


async def _read(org: str, collections: Sequence[str]) -> Mapping[str, Mapping[str, Limit]]:
    """`limits_for`'s read, from a replica that has every change of the rows."""
    stored = await namespaces_repo.per_item_limits(org, collections)
    defaults: dict[str, Limit] = {
        RECALL_LIMIT: settings.knowledge_recall_per_item_default,
        BULK_LIMIT: settings.knowledge_bulk_per_item_default,
    }
    return {
        ns: {
            name: limit_of(stored.get(ns, {}).get(name, ""), defaults[name]) for name in LIMIT_NAMES
        }
        for ns in collections
    }


async def admit(
    sent: Mapping[str, StoredLimit | None], existing: Mapping[str, Any] | None, ch: CHClient
) -> dict[str, StoredLimit]:
    """The limits among `sent` (None: not sent) that change what `existing` holds. A
    change is refused, 503 `rollout_incomplete`, until every live replica runs
    LIMITS_MIGRATION: a replica below it serves per-item content with no limit. Nothing is
    read for a call that sends none or the stored values."""
    held = stored_of(existing)
    changes = {
        name: value for name, value in sent.items() if value is not None and value != held[name]
    }
    if changes:
        await machines.require_fleet(ch, LIMITS_MIGRATION)
    return changes
