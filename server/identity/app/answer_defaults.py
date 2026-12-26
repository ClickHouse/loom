"""A namespace's default answer set (`server.identity.domain.answer_defaults`): set through
`namespace.register` and `collection.settings_set`, served by `namespace.get` and
`collection.list`, and read by an assistant answer whose request names no namespaces.

The set is stored as its admin wrote it, and `@me` is refused: it names the asker's
personal collection in a request alone. A reader who does not administer the namespace,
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
from server.auth.sharing import PERSONAL_ALIAS
from server.core.ch import own_write_reads
from server.core.errors import ValidationError
from server.identity.api.models import NamespaceRegisterInput
from server.identity.api.models_collections import CollectionSettingsSetInput
from server.identity.app import namespace_lifecycle
from server.identity.domain.answer_defaults import ANSWER_DEFAULTS_MIGRATION, normalized
from server.identity.store import namespaces as namespaces_repo
from server.settings import settings

FIELD: Final = "assistant_default_namespaces"


def sent(request: NamespaceRegisterInput | CollectionSettingsSetInput) -> list[str] | None:
    """The set `request` sends for its namespace, as stored (`normalized`, bounded by
    `assistant_max_namespaces`); None when it sends none, which keeps the stored set.
    `@me` refuses, 422: stored, it would name no namespace, and every answer would count
    it unread."""
    value = request.assistant_default_namespaces
    if value is None:
        return None
    limit = int(settings.assistant_max_namespaces)
    names = normalized(value, namespace=request.namespace, limit=limit)
    if PERSONAL_ALIAS in names:
        raise ValidationError(
            f"{PERSONAL_ALIAS} names the asker's personal collection only in a request; "
            "a default answer set names namespaces"
        )
    return names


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
    rows: Mapping[str, Mapping[str, Any]],
    administered: Iterable[str],
    caller_reach: namespace_lifecycle.Reach,
) -> dict[str, list[str]]:
    """{namespace: its set as the caller is served it} of each registry row of `rows`
    ({namespace: its row, FIELD at least}), whole for those in `administered` but under a
    narrowed audience (as `served`); each member reached once through `caller_reach`."""
    held = {ns: stored_of(row) for ns, row in rows.items()}
    whole = frozenset() if reach.narrowed() else frozenset(administered)
    others = (n for ns, names in held.items() if ns not in whole for n in names)
    reachable = await namespace_lifecycle.reached_names(others, caller_reach)
    return {
        ns: names if ns in whole else [n for n in names if n in reachable]
        for ns, names in held.items()
    }


async def stored(org: str, namespace: str) -> list[str]:
    """The set (org, namespace) holds, for an answer that names no namespaces; [] for
    none. A failed read raises: an answer never reads its home alone in its place."""
    with own_write_reads():  # a set saved on another replica a moment ago
        rows = await namespaces_repo.answer_defaults(org, [namespace])
    return rows.get(namespace, [])


__all__ = ["FIELD", "admit", "sent", "served", "served_rows", "stored", "stored_of"]
