"""A namespace's default answer set (`server.identity.domain.answer_defaults`): set through
`namespace.register` and `collection.settings_set`, served by `namespace.get` and
`collection.list`, and read by an assistant answer whose request names no namespaces.

The set is stored as its admin wrote it. A reader who does not administer the namespace
is served only the members they reach, so a setting never names a namespace its reader
cannot read; an answer applies its asker's reach itself (`server.assistant.app.answer_set`).
An older build's `namespace.register` writes the registry row without the column, which
resets it, so a change waits for every live replica to run the migration (`admit`)."""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from server.auth import machines
from server.identity.app import namespace_lifecycle
from server.identity.domain.answer_defaults import ANSWER_DEFAULTS_MIGRATION, normalized
from server.identity.store import namespaces as namespaces_repo
from server.settings import settings

FIELD: Final = "assistant_default_namespaces"


def sent(request: Any, namespace: str) -> list[str] | None:
    """The set `request` sends for `namespace`, as stored (`normalized`, bounded by
    `assistant_max_namespaces`); None when it sends none, which keeps the stored set."""
    value = getattr(request, FIELD)
    if value is None:
        return None
    return normalized(value, namespace=namespace, limit=int(settings.assistant_max_namespaces))


def stored_of(row: Mapping[str, Any] | None) -> list[str]:
    """The set a registry row holds; [] for none, or for no row."""
    return list((row or {}).get(FIELD) or [])


async def admit(written: list[str] | None, existing: Mapping[str, Any] | None, ch: Any) -> None:
    """Refuse a write that changes the stored set until every live replica runs the
    migration: 503 `rollout_incomplete`, as an unread fleet refuses too. A write that
    sends no set, or the one stored, waits for nothing."""
    if written is None or written == stored_of(existing):
        return
    await machines.require_fleet(ch, ANSWER_DEFAULTS_MIGRATION)


async def _reachable(org: str, names: Collection[str]) -> frozenset[str]:
    """The `names` the caller reaches as a viewer, each asked once and all at once."""
    reach = namespace_lifecycle.reach_of(org)
    distinct = list(dict.fromkeys(names))
    answers = await asyncio.gather(*map(reach, distinct))
    return frozenset(n for n, ok in zip(distinct, answers, strict=True) if ok)


async def served(org: str, stored: Sequence[str], *, admin: bool) -> list[str]:
    """`stored` as the caller is served it: whole to an admin of the namespace, else only
    the members the caller reaches, in order."""
    if admin or not stored:
        return list(stored)
    reachable = await _reachable(org, stored)
    return [n for n in stored if n in reachable]


async def served_rows(
    org: str, namespaces: Sequence[str], administered: Collection[str]
) -> dict[str, list[str]]:
    """{namespace: its set as the caller is served it} of each of `namespaces` that has a
    registry row, whole for those in `administered`; one read, and each member reached
    once."""
    rows = await namespaces_repo.answer_defaults(org, namespaces)
    others = [n for ns, held in rows.items() if ns not in administered for n in held]
    reachable = await _reachable(org, others)
    return {
        ns: held if ns in administered else [n for n in held if n in reachable]
        for ns, held in rows.items()
    }


async def stored(org: str, namespace: str) -> list[str]:
    """The set (org, namespace) holds, for an answer that names no namespaces; [] for
    none. A failed read raises: an answer never reads its home alone in its place."""
    return (await namespaces_repo.answer_defaults(org, [namespace])).get(namespace, [])


__all__ = ["FIELD", "admit", "sent", "served", "served_rows", "stored", "stored_of"]
