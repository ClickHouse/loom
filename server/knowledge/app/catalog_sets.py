"""A namespace's document sets as the catalogue lists them (docs/features/knowledge.md,
Catalogue): the repository document sets written into it and the sets pushed to it, its
largest tags over the documents no source or repository wrote. Each is counted over the
documents every reader of the namespace may read, with no access list and no user, so a
set never counts a restricted or a person's document.

A read never counts. `refresh` counts a namespace's sets in the background, at most once
every SETS_FRESH_S per namespace across replicas (a lease it leaves to expire), and keeps
them in `loom.knowledge_source_stats` as rows of no source: one `sets` row per refresh
naming the generation of `pushed` and `repo_set` rows that stands, those rows rewritten
only when they changed or daily, as a source's are (`catalog_stats`). `read` answers the
newest generation at once: a namespace with none, or one older than SETS_FRESH_S, starts
a refresh and the read does not wait for it, so the catalogue keeps its latency.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from server.code.domain.index.repo_documents import ADDRESS_ROOT
from server.core import leases
from server.core.background import create_deferred_task
from server.core.ch import set_query_tag, statement_timeout
from server.core.datetimes import as_aware_utc, parse_iso_aware, utc_now
from server.knowledge.app import catalog_stats
from server.knowledge.app.catalog_stats import Generation
from server.knowledge.domain.catalog_card import RESERVED_PREFIX_START, RESERVED_PREFIXES
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR, SYNC_WORKER_ACTOR, json_object
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store.catalog import SETS_SOURCE, ShownStat, StatRow, stat_row
from server.observability import degradations

OP = "knowledge.catalog"
SETS_FRESH_S = 900  # not a setting: the governance pass's cadence
SETS_TIMEOUT_S = 30  # not a setting: one count statement's bound
PUSHED_TOP = 20  # not a setting: the pushed sets one namespace lists
REPO_SETS_MAX = 1000  # not a setting: the repository sets one namespace lists
# A tag Loom writes on a copy itself, or a page property's facet: no pushed set.
RESERVED_RE = "^(" + "|".join(map(re.escape, (*RESERVED_PREFIXES, RESERVED_PREFIX_START))) + ")"
# The writers whose documents are a source's or a repository's, never a pushed set.
SOURCE_ACTORS = (SYNC_WORKER_ACTOR, REPO_DOCUMENTS_ACTOR)


@dataclass(frozen=True, slots=True)
class SetsRead:
    """The document sets of the namespaces a catalogue read."""

    # {namespace: its `pushed` and `repo_set` rows}, of the generation that stands.
    rows: dict[str, list[ShownStat]] = field(default_factory=dict)
    # The newest `sets` row read, the time a later page is pinned to; None for none.
    newest: datetime | None = None
    # Namespaces whose sets were never counted, or not within the table's TTL: their
    # refresh started, and a later read lists them.
    pending: tuple[str, ...] = ()
    # Namespaces whose sets could not be read.
    unread: tuple[str, ...] = ()


def _standing(body: str) -> Generation | None:
    raw = json_object(body).get("sets")
    if not isinstance(raw, dict) or (at := parse_iso_aware(raw.get("at"))) is None:
        return None
    return Generation(at, str(raw.get("digest") or ""))


async def read(org: str, namespaces: Sequence[str], *, at_or_before: datetime | None) -> SetsRead:
    """The sets of `namespaces` that stand: the newest generation, or the newest written
    `at_or_before` for a later page. An unpinned read starts a refresh of each namespace
    with no generation or one older than SETS_FRESH_S, and never waits for it."""
    if not namespaces:
        return SetsRead()
    try:
        markers = await catalog_store.newest_sets(org, namespaces, at_or_before=at_or_before)
    except Exception as e:  # noqa: BLE001 — the sets must not fail the cards
        degradations.partial(OP, "sets_unread", e)
        return SetsRead(unread=tuple(namespaces))
    now = utc_now()
    written_at = {ns: as_aware_utc(at) for ns, (at, _) in markers.items()}
    keys: list[catalog_store.GenerationKey] = []
    pending: list[str] = []
    for ns in namespaces:
        written = written_at.get(ns)
        standing = catalog_stats.stands(_standing(markers[ns][1]), now) if written else None
        if standing is None:
            pending.append(ns)
        else:
            keys += [
                (ns, SETS_SOURCE, "pushed", standing.at),
                (ns, SETS_SOURCE, "repo_set", standing.at),
            ]
        if at_or_before is None and (
            written is None or now - written >= timedelta(seconds=SETS_FRESH_S)
        ):
            create_deferred_task(refresh(org, ns), name="catalog-sets")
    try:
        rows = await catalog_store.read_stats(org, keys)
    except Exception as e:  # noqa: BLE001 — the sets must not fail the cards
        degradations.partial(OP, "sets_unread", e)
        counted = tuple(ns for ns in namespaces if ns not in pending)
        return SetsRead(pending=tuple(pending), unread=counted)
    out: dict[str, list[ShownStat]] = {}
    for r in rows:
        out.setdefault(r["namespace"], []).append(r)
    newest = max(written_at.values(), default=None)
    return SetsRead(out, newest, tuple(pending))


def _rows(
    org: str,
    namespace: str,
    kind: catalog_store.StatKind,
    found: Sequence[Mapping[str, Any]],
    at: datetime,
) -> list[StatRow]:
    return [
        stat_row(
            org,
            namespace,
            SETS_SOURCE,
            home_namespace=namespace,
            source_name="",
            kind=kind,
            computed_at=at,
            item_key=str(r["tag"]),
            documents=int(r["documents"]),
            newest_at=r["newest_at"],
        )
        for r in found
    ]


async def refresh(org: str, namespace: str) -> None:
    """Count the namespace's sets and keep them, once every replica runs the stats table's
    migration and no replica counted them within SETS_FRESH_S. A failed refresh keeps the
    generation that stands, and the next read starts one again."""
    set_query_tag("catalog.sets.refresh")
    try:
        if not await catalog_stats.require_stats_fleet():
            return
        # Never released: its TTL spaces one namespace's refreshes SETS_FRESH_S apart.
        if await leases.take(f"catalog-sets:{org}:{namespace}", ttl_s=SETS_FRESH_S) is None:
            return
        await _count(org, namespace)
    except Exception as e:  # noqa: BLE001 — a failed refresh keeps the previous generation served
        degradations.partial(OP, "sets_unread", e)


async def _count(org: str, namespace: str) -> None:
    now = utc_now()
    now = now.replace(microsecond=now.microsecond // 1000 * 1000)  # the column's precision
    with statement_timeout(SETS_TIMEOUT_S):
        pushed = await catalog_store.pushed_sets(
            org, namespace, reserved=RESERVED_RE, actors=SOURCE_ACTORS, top=PUSHED_TOP
        )
        repos = await catalog_store.repo_sets(
            org, namespace, root=ADDRESS_ROOT, actor=REPO_DOCUMENTS_ACTOR, limit=REPO_SETS_MAX
        )
        before = (await catalog_store.newest_sets(org, [namespace])).get(namespace)
    rows = [
        *_rows(org, namespace, "pushed", pushed, now),
        *_rows(org, namespace, "repo_set", repos, now),
    ]
    digest = catalog_stats.digest(rows)
    standing = _standing(before[1]) if before else None
    out: list[StatRow] = []
    if standing is None or catalog_stats.rewrite_due(standing, digest, now):
        out += rows
        standing = Generation(now, digest)
    body = {"sets": {"at": standing.at.isoformat(), "digest": standing.digest}}
    out.append(
        stat_row(
            org,
            namespace,
            SETS_SOURCE,
            home_namespace=namespace,
            source_name="",
            kind="sets",
            computed_at=now,
            body=json.dumps(body),
        )
    )
    await catalog_store.write_stats(out)
