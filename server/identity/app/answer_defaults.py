"""A namespace's default answer set (`server.identity.domain.answer_defaults`): set through
`namespace.register` and `collection.settings_set`, served by `namespace.get` and
`collection.list`, and read by an assistant answer whose request names no namespaces.

The set is stored as its admin wrote it. A reader who does not administer the namespace,
and an admin under an audience that narrows the request (`server.auth.reach`), is served
only the members they reach, so the setting names to them no namespace they cannot read;
an answer applies its asker's reach itself (`server.assistant.app.answer_set`). Under the
ClickHouse authority an older build's `namespace.register` writes the registry row without
the column, which resets it (the Postgres authority's upsert keeps a column the build does
not name), so a change waits for every live replica to run the migration (`admit`)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from server.auth import machines, reach
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import namespace_lifecycle
from server.identity.domain.answer_defaults import ANSWER_DEFAULTS_MIGRATION, normalized
from server.identity.store import namespaces as namespaces_repo
from server.settings import settings

FIELD: Final = "assistant_default_namespaces"


def sent(request: NamespaceRegisterInput | CollectionSettingsSetInput) -> list[str] | None:
    """The set `request` sends for its namespace, as stored (`normalized`, bounded by
    `assistant_max_namespaces`); None when it sends none, which keeps the stored set."""
    value = request.assistant_default_namespaces
    if value is None:
        return None
    limit = int(settings.assistant_max_namespaces)
    return normalized(value, namespace=request.namespace, limit=limit)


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


async def served(
    stored: Sequence[str], caller_reach: namespace_lifecycle.Reach, *, admin: bool
) -> list[str]:
    """`stored` as the caller is served it: whole to an admin of the namespace, else only
    the members `caller_reach` admits, in order. Under a narrowed audience an admin is
    served as any reader: the audience reads only the members it reaches too."""
    if (admin and not reach.narrowed()) or not stored:
        return list(stored)
    reachable = await namespace_lifecycle.reached_names(stored, caller_reach)
    return [n for n in stored if n in reachable]


async def served_rows(
    org: str, namespaces: Sequence[str], administered: Iterable[str]
) -> dict[str, list[str]]:
    """{namespace: its set as the caller is served it} of each of `namespaces` that has a
    registry row: whole for those in `administered`, unless an audience narrows the
    request, and otherwise only the members the caller reaches (as `served`); one read,
    and each member reached once."""
    rows = await namespaces_repo.answer_defaults(org, namespaces)
    whole = frozenset() if reach.narrowed() else frozenset(administered)
    others = (n for ns, held in rows.items() if ns not in whole for n in held)
    reachable = await namespace_lifecycle.reached_names(others, namespace_lifecycle.reach_of(org))
    return {
        ns: held if ns in whole else [n for n in held if n in reachable]
        for ns, held in rows.items()
    }


async def stored(org: str, namespace: str) -> list[str]:
    """The set (org, namespace) holds, for an answer that names no namespaces; [] for
    none. A failed read raises: an answer never reads its home alone in its place."""
    return (await namespaces_repo.answer_defaults(org, [namespace])).get(namespace, [])


async def stored_sets(org: str, namespaces: Sequence[str]) -> dict[str, list[str]]:
    """{namespace: the set it holds} of each of `namespaces` with a registry row, as
    stored, unchecked against any reach; one read. A failed read raises."""
    return await namespaces_repo.answer_defaults(org, namespaces)


__all__ = [
    "FIELD",
    "admit",
    "sent",
    "served",
    "served_rows",
    "stored",
    "stored_of",
    "stored_sets",
]
