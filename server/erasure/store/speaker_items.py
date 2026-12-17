"""`loom.speaker_erasure_items` and its Postgres copy: a speaker saga's write-ahead lists
(the documents with the revision it read, held documents, decision keys, kept titles),
one row per item, written before the write each guards and read as the union of both
stores (docs/architecture/speaker-erasure.md). Addresses, revisions and keys only."""

from __future__ import annotations

import json
import time
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from server.core import pg
from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient, _default_client
from server.erasure.domain.scopes import SpeakerScopeTooLarge
from server.memory.domain.lineage import MemoryKey

TABLE = "loom.speaker_erasure_items"
# The most items one saga records: documents and deleted documents 10,000, held 10,000,
# decisions 20,000, kept titles 10,000.
MAX_ITEMS = 50_000  # not a setting: the sum of the bounds above
KINDS = ("document", "deleted", "held", "decision", "title_kept")
# (kind, namespace, key, value)
Item = tuple[str, str, str, str]


@dataclass(frozen=True, slots=True)
class SpeakerItems:
    documents: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(default_factory=dict)
    deleted: Mapping[str, Mapping[str, Mapping[str, Any]]] = field(default_factory=dict)
    held: Mapping[str, frozenset[str]] = field(default_factory=dict)
    decisions: tuple[MemoryKey, ...] = ()
    titles_kept: Mapping[str, frozenset[str]] = field(default_factory=dict)

    def with_rows(self, rows: Sequence[Item]) -> SpeakerItems:
        """These items and `rows` (a later document value wins)."""
        return of_rows([*self.rows(), *rows])

    def rows(self) -> list[Item]:
        out: list[Item] = []
        for kind, by_ns in (("document", self.documents), ("deleted", self.deleted)):
            for ns, docs in by_ns.items():
                out += [(kind, ns, uri, _dumps(v)) for uri, v in docs.items()]
        for kind, sets in (("held", self.held), ("title_kept", self.titles_kept)):
            out += [(kind, ns, uri, "") for ns, uris in sets.items() for uri in uris]
        out += [decision_item(k) for k in self.decisions]
        return out


def key_text(key: MemoryKey) -> str:
    """A decision key as an item and a wait row store it: the JSON list of its parts."""
    return json.dumps(list(key))


def key_of(text: str) -> MemoryKey:
    k = json.loads(text)
    return (str(k[0]), str(k[1]), str(k[2]), str(k[3]), str(k[4]))


def decision_item(key: MemoryKey) -> Item:
    return ("decision", key[0], key_text(key), "")


def _dumps(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), sort_keys=True, separators=(",", ":"))


def _rev(value: str) -> int:
    try:
        return int(json.loads(value or "{}").get("rev") or 0)
    except (ValueError, AttributeError):
        return 0


def of_rows(rows: Sequence[Item]) -> SpeakerItems:
    """The lists the rows hold; of two values of one document the larger `rev` wins."""
    values: dict[tuple[str, str, str], str] = {}
    for kind, ns, key, value in rows:
        old = values.get((kind, ns, key))
        if old is None or _rev(value) >= _rev(old):
            values[(kind, ns, key)] = value
    docs: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(lambda: defaultdict(dict))
    sets: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    decisions: set[MemoryKey] = set()
    for (kind, ns, key), value in values.items():
        if kind in ("document", "deleted"):
            docs[kind][ns][key] = json.loads(value or "{}")
        elif kind in ("held", "title_kept"):
            sets[kind][ns].add(key)
        elif kind == "decision":
            decisions.add(key_of(key))
    return SpeakerItems(
        documents={ns: dict(d) for ns, d in docs["document"].items()},
        deleted={ns: dict(d) for ns, d in docs["deleted"].items()},
        held={ns: frozenset(u) for ns, u in sets["held"].items()},
        decisions=tuple(sorted(decisions)),
        titles_kept={ns: frozenset(u) for ns, u in sets["title_kept"].items()},
    )


_PG_INSERT = (
    "INSERT INTO loom.speaker_erasure_items (org, erasure_id, kind, namespace, key, value) "
    "SELECT $1, $2::uuid, k, n, key, v FROM unnest($3::text[], $4::text[], $5::text[], "
    "$6::text[]) AS t(k, n, key, v) "
    "ON CONFLICT (org, erasure_id, kind, namespace, key) DO UPDATE SET value = EXCLUDED.value"
)


async def _insert_pg(org: str, erasure_id: str, rows: Sequence[Item]) -> None:
    kinds, nss, keys, values = (list(col) for col in zip(*rows, strict=True))
    await pg.execute(_PG_INSERT, org, erasure_id, kinds, nss, keys, values)


async def _insert_ch(
    org: str, erasure_id: str, requested_at: datetime, rows: Sequence[Item], ch: _CHClient
) -> None:
    version = time.time_ns()
    await ch.insert(
        TABLE,
        [
            {
                "org": org,
                "erasure_id": uuid.UUID(erasure_id),
                "kind": kind,
                "namespace": ns,
                "key": key,
                "value": value,
                "requested_at": requested_at,
                "version": version,
            }
            for kind, ns, key, value in rows
        ],
        settings={"async_insert": 0},
    )


async def insert_items(
    org: str,
    erasure_id: str,
    requested_at: datetime,
    rows: Sequence[Item],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Postgres first under its authority, then ClickHouse; either failure raises before
    the write the items guard. Idempotent."""
    if not rows:
        return
    if pg.enabled():
        await _insert_pg(org, erasure_id, rows)
    await _insert_ch(org, erasure_id, requested_at, rows, ch or _default_client())


async def _read_ch(org: str, erasure_id: str, ch: _CHClient) -> list[Item]:
    with sequential_reads():
        found = await ch.query_all(
            f"SELECT kind, namespace, key, value FROM {TABLE} FINAL"
            " WHERE org = {org:String} AND erasure_id = {id:UUID} LIMIT {cap:UInt32}",
            {"org": org, "id": erasure_id, "cap": MAX_ITEMS + 1},
        )
    return [(str(r["kind"]), str(r["namespace"]), str(r["key"]), str(r["value"])) for r in found]


async def _read_pg(org: str, erasure_id: str) -> list[Item]:
    found = await pg.fetch(
        "SELECT kind, namespace, key, value FROM loom.speaker_erasure_items"
        " WHERE org = $1 AND erasure_id = $2::uuid LIMIT $3",
        org,
        erasure_id,
        MAX_ITEMS + 1,
    )
    return [(str(r["kind"]), str(r["namespace"]), str(r["key"]), str(r["value"])) for r in found]


async def read_items(
    org: str, erasure_id: str, requested_at: datetime, *, ch: _CHClient | None = None
) -> SpeakerItems:
    """The union of both stores' items; the items one store lacks are written back to it
    before the answer, so a replay after a restore of either finds them in both."""
    client = ch or _default_client()
    ch_rows = await _read_ch(org, erasure_id, client)
    pg_rows = await _read_pg(org, erasure_id) if pg.enabled() else ch_rows
    if max(len(ch_rows), len(pg_rows)) > MAX_ITEMS:
        raise SpeakerScopeTooLarge("a speaker erasure records more items than it may")
    items = of_rows([*pg_rows, *ch_rows])
    union = items.rows()
    if pg.enabled() and (missing := sorted(set(union) - set(pg_rows))):
        await _insert_pg(org, erasure_id, missing)
    if missing := sorted(set(union) - set(ch_rows)):
        await _insert_ch(org, erasure_id, requested_at, missing, client)
    return items


__all__ = [
    "KINDS",
    "MAX_ITEMS",
    "TABLE",
    "Item",
    "SpeakerItems",
    "decision_item",
    "insert_items",
    "key_of",
    "key_text",
    "of_rows",
    "read_items",
]
