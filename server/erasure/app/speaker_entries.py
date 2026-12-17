"""The speaker suppression entries a discussion write applies, read and decoded
(docs/architecture/speaker-erasure.md). The knowledge plane reads them through here: an
app module of another plane may not import the erasure store.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any

from server.erasure.domain.speaker_match import HashedPerson, SuppressionEntry
from server.erasure.store import speaker_suppressions as store

MAX_ACTIVE_ENTRIES = store.MAX_ACTIVE_ENTRIES


def entry_id_of(erasure_id: str, namespace: str) -> str:
    """The id of a saga's entry in `namespace`: the same on every run, so a resumed or
    replayed `speaker.suppress` writes the row again instead of adding one."""
    return "sx_" + hashlib.sha256(f"{erasure_id}:{namespace}".encode()).hexdigest()[:12]


def _flag(value: object) -> bool | None:
    return None if value is None else bool(value)


def decode(org: str, row: Mapping[str, Any]) -> SuppressionEntry:
    """One stored entry. ValueError for a row whose columns are not the stored shape:
    the caller fails closed."""
    selected = row.get("selected") or {}
    if not isinstance(selected, Mapping):
        raise ValueError("a suppression entry's selected column is a map")
    reach = row.get("decision_reach")
    return SuppressionEntry(
        entry_id=str(row["entry_id"]),
        erasure_id=str(row["erasure_id"]),
        reference=str(row.get("reference") or ""),
        person=HashedPerson.of_entry(org, row),
        retitle_later=bool(row.get("retitle_later")),
        retitled=frozenset(_strings(row.get("retitled_sha256", []))),
        selected={str(a): frozenset(_strings(h)) for a, h in selected.items()},
        kept_titles=frozenset(_strings(row.get("kept_titles", []))),
        decision_reach=None if reach is None else tuple(_strings(reach)),
        include_naming_decisions=_flag(row.get("include_naming_decisions")),
        state=str(row.get("state") or "active"),
    )


def _strings(value: object) -> list[str]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise ValueError("a suppression entry's hash column is a list of strings")
    return list(value)


async def active_entries(org: str, namespace: str) -> tuple[SuppressionEntry, ...]:
    """The namespace's active entries in creation order. ValueError on an undecodable row
    or more than MAX_ACTIVE_ENTRIES: a partial list would let a person's words back in."""
    rows = await store.active_entries(org, namespace)
    if len(rows) > MAX_ACTIVE_ENTRIES:
        raise ValueError(f"more than {MAX_ACTIVE_ENTRIES:,} active suppression entries")
    return tuple(decode(org, r) for r in rows)


async def entry(org: str, namespace: str, entry_id: str) -> SuppressionEntry | None:
    """One entry in any state, every column decoded; None when no row holds it."""
    row = await store.entry(org, namespace, entry_id)
    return None if row is None else decode(org, row)


async def active_count(org: str, namespace: str) -> int:
    return await store.active_count(org, namespace)


async def entry_ids(org: str, namespace: str) -> frozenset[str]:
    """The ids of the namespace's active entries. ValueError past MAX_ACTIVE_ENTRIES."""
    ids = await store.entry_ids(org, namespace)
    if len(ids) > MAX_ACTIVE_ENTRIES:
        raise ValueError(f"more than {MAX_ACTIVE_ENTRIES:,} active suppression entries")
    return frozenset(ids)
