"""Statements of the re-derivation of a source's stored items after a profile change
(`server.knowledge.app.item_derive`): its state and control rows in
`loom.code_index_state`, the pages of a source's live document keys it walks in address
order, the lap's total, the lap-end check for records still behind, the repair's check
for a record behind on one class alone, and the alias catch-up's pages of a namespace's
documents. No page reads text; the state rows are written by
`sources.write_backfill_state`."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core import ch_params, pg, pg_registry
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.item_links import DERIVATION_TABLE
from server.knowledge.domain.sources import (
    DERIVE_ALIAS_REPAIR_KEY,
    DERIVE_ALIASES_KEY,
    SYNC_WORKER_ACTOR,
    json_object,
)
from server.knowledge.store.sources import STATE_TABLE

# not a setting: the re-derivation rows one pass reads, a state and a control row a source
# and an alias row an org, so a deployment of 100,000 sources fits
STATES_READ: Final = 300_000
# not a setting: the orgs one alias round reads from the namespace directory, as many as
# the org alias rows STATES_READ leaves room for beside 100,000 sources' rows
ORGS_READ: Final = 100_000
# A source's live documents, as the sync wrote them: those its lap derives.
_LIVE_COPIES: Final = (
    "FROM loom.documents FINAL WHERE org = {org:String} AND namespace = {ns:String} "
    "AND superseded_at IS NULL AND has(tags, {tag:String}) AND actor = {actor:String}"
)
_KEY_COLUMNS: Final = "SELECT source_uri, revision "
# The records of the namespace's items that read `current` with every class digest of
# `digests` and no part of a class of `absent`.
_CURRENT_RECORDS: Final = (
    f"SELECT source_uri, revision FROM {DERIVATION_TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND state = 'current' "
    "AND arrayAll(c -> has(splitByChar(';', profile_digest), c), {digests:Array(String)}) "
    "AND NOT arrayExists(p -> has({absent:Array(String)}, splitByChar('=', p)[1]), "
    "splitByChar(';', profile_digest))"
)


class KeyRow(NamedTuple):
    """One live document as a page reads it: its address and revision."""

    source_uri: str
    revision: int


class NamespaceKey(NamedTuple):
    """One live document of a namespace as the alias catch-up reads it."""

    source_uri: str
    actor: str
    tags: tuple[str, ...]


def _key(r: Mapping[str, Any]) -> KeyRow:
    return KeyRow(str(r["source_uri"]), int(r["revision"]))


async def read_states(*, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """Every source's re-derivation state and control row and every org's alias
    catch-up row (namespace ''), of every org: one statement a pass. A namespace's alias
    and alias repair rows are read for their org alone (`alias_position`, `read_keyed`),
    so the rows grow with the sources and orgs, not the namespaces. The prefix prunes no
    granule (`state_key` is the key's third column), so it reads the table's key columns
    once. Each row's `detail` comes back decoded without its failure entries and with
    the first of its addresses to try again alone: what decides whether a source has page
    work (`due`, `repair_due`); a page reads its source's rows whole (`read_keyed`)."""
    rows = await (ch or _default_client()).query_all(
        "SELECT org, namespace, state_key, "
        "arrayFilter(f -> NOT has({bulky:Array(String)}, f.1), "
        "JSONExtractKeysAndValuesRaw(detail)) AS fields, "
        "arraySlice(JSONExtractArrayRaw(detail, 'retry'), 1, 1) AS retry "
        f"FROM {STATE_TABLE} FINAL WHERE startsWith(state_key, 'item_derive') "
        "AND (namespace = '' OR state_key NOT IN {by_namespace:Array(String)}) LIMIT {n:UInt32}",
        params={
            "by_namespace": [DERIVE_ALIASES_KEY, DERIVE_ALIAS_REPAIR_KEY],
            "bulky": ["failures", "retry"],
            "n": STATES_READ,
        },
    )
    return [
        {
            "org": r["org"],
            "namespace": r["namespace"],
            "state_key": r["state_key"],
            "detail": {str(k): json.loads(v) for k, v in r["fields"]}
            | {"retry": [json.loads(u) for u in r["retry"]]},
        }
        for r in rows
    ]


async def alias_position(
    org: str, *, ch: _CHClient | None = None
) -> tuple[str, dict[str, Any]] | None:
    """The org's alias catch-up row of the greatest namespace, (namespace, detail), None
    before the first: the namespace under way when it is not done, else the last one
    done, since the catch-up walks the namespaces in name order and never writes a row
    of an earlier one again. One read of the org's rows by the table's key."""
    row = await (ch or _default_client()).query_one(
        f"SELECT namespace, detail FROM {STATE_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace != '' AND state_key = {key:String} "
        "ORDER BY namespace DESC LIMIT 1",
        params={"org": org, "key": DERIVE_ALIASES_KEY},
    )
    if row is None:
        return None
    return str(row["namespace"]), json_object(str(row["detail"] or ""))


async def read_keyed(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], dict[str, Any]]:
    """{(namespace, state_key): detail} of the rows of `keys` that exist: one statement
    over the table's key per list of keys a parameter carries."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    client = ch or _default_client()
    for part in ch_params.chunks(sorted(set(keys))):
        rows = await client.query_all(
            f"SELECT namespace, state_key, detail FROM {STATE_TABLE} FINAL "
            "WHERE org = {org:String} "
            "AND (namespace, state_key) IN {keys:Array(Tuple(String, String))} LIMIT {n:UInt32}",
            params={"org": org, "keys": part, "n": len(part)},
        )
        out |= {
            (str(r["namespace"]), str(r["state_key"])): json_object(str(r["detail"] or ""))
            for r in rows
        }
    return out


async def page_keys(
    org: str, namespace: str, tag: str, *, after: str, n: int, ch: _CHClient | None = None
) -> list[KeyRow]:
    """Up to `n` of the source's live documents past `after`, in address order: a range of
    the table's key."""
    rows = await (ch or _default_client()).query_all(
        _KEY_COLUMNS + _LIVE_COPIES + " AND source_uri > {after:String} "
        "ORDER BY source_uri LIMIT {n:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "tag": tag,
            "actor": SYNC_WORKER_ACTOR,
            "after": after,
            "n": n,
        },
    )
    return [_key(r) for r in rows]


async def keys_at(
    org: str, namespace: str, tag: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> list[KeyRow]:
    """The source's live documents among `uris`, in address order."""
    if not uris:
        return []
    rows = await (ch or _default_client()).query_all(
        _KEY_COLUMNS + _LIVE_COPIES + " AND source_uri IN {uris:Array(String)} "
        "ORDER BY source_uri LIMIT {n:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "tag": tag,
            "actor": SYNC_WORKER_ACTOR,
            "uris": list(uris),
            "n": len(uris),
        },
    )
    return [_key(r) for r in rows]


async def live_count(org: str, namespace: str, tag: str, *, ch: _CHClient | None = None) -> int:
    """How many live documents the source holds: a lap's total."""
    row = await (ch or _default_client()).query_one(
        "SELECT count() AS n " + _LIVE_COPIES,
        params={"org": org, "ns": namespace, "tag": tag, "actor": SYNC_WORKER_ACTOR},
    )
    return int((row or {}).get("n") or 0)


async def behind_uris(
    org: str,
    namespace: str,
    tag: str,
    wanted: Mapping[str, str],
    *,
    after: str,
    n: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, int]]:
    """Up to `n` (address, revision) of the source's live documents past `after`, in
    address order, with no `current` record at their revision holding every non-empty
    class digest of `wanted` and no part of a class `wanted` digests to '' (no rule of
    it: a record that holds one was written while the item had rows of it). Run at a
    lap's end, which has read every key of the source already, one page past the last:
    never on a timer."""
    digests = [f"{c}={d}" for c, d in sorted(wanted.items()) if d]
    absent = sorted(c for c, d in wanted.items() if not d)
    rows = await (ch or _default_client()).query_all(
        "SELECT d.source_uri AS source_uri, d.revision AS revision "
        "FROM (SELECT source_uri, revision " + _LIVE_COPIES + " AND source_uri > {after:String}"
        ") AS d "
        f"LEFT ANTI JOIN ({_CURRENT_RECORDS} AND source_uri > {{after:String}}) AS r "
        "ON d.source_uri = r.source_uri AND d.revision = r.revision "
        "ORDER BY d.source_uri LIMIT {n:UInt32}",
        params={
            "org": org,
            "ns": namespace,
            "tag": tag,
            "actor": SYNC_WORKER_ACTOR,
            "digests": digests,
            "absent": absent,
            "after": after,
            "n": n,
        },
    )
    return [(str(r["source_uri"]), int(r["revision"])) for r in rows]


async def behind_on_alone(
    org: str,
    namespace: str,
    tag: str,
    wanted: Mapping[str, str],
    cls: str,
    *,
    ch: _CHClient | None = None,
) -> bool:
    """Whether a live document of the source has a `current` record at its revision that
    `behind_uris` reads behind on the class `cls` alone: it holds every other non-empty
    class digest of `wanted` and no part of a class `wanted` digests to '', and not
    `cls`'s part. A lap of `wanted` derives such an item and stamps the part; an item
    behind on another class too, such as one whose rewrite the lap gave up on, is not
    one. The namespace's current records are read whole, and the live documents up to
    the first such item."""
    digests = [f"{c}={d}" for c, d in sorted(wanted.items()) if d and c != cls]
    absent = sorted(c for c, d in wanted.items() if not d)
    row = await (ch or _default_client()).query_one(
        "SELECT 1 AS held FROM (SELECT source_uri, revision " + _LIVE_COPIES + ") AS d "
        f"INNER JOIN ({_CURRENT_RECORDS} "
        "AND NOT has(splitByChar(';', profile_digest), {part:String})) AS r "
        "ON d.source_uri = r.source_uri AND d.revision = r.revision LIMIT 1",
        params={
            "org": org,
            "ns": namespace,
            "tag": tag,
            "actor": SYNC_WORKER_ACTOR,
            "digests": digests,
            "absent": absent,
            "part": f"{cls}={wanted[cls]}",
        },
    )
    return row is not None


async def directory_orgs(*, ch: _CHClient | None = None) -> list[str]:
    """Every org of the namespace directory, in order, whatever its state: the orgs whose
    documents the alias catch-up may visit. Under Postgres, from the registry head."""
    if pg.enabled():
        return await pg_registry.orgs()
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT org FROM loom.namespaces ORDER BY org LIMIT {n:UInt32}",
        params={"n": ORGS_READ},
    )
    return [str(r["org"]) for r in rows]


async def next_namespace(org: str, after: str, *, ch: _CHClient | None = None) -> str:
    """The first namespace of the org past `after` that holds a document row, '' for none:
    a read of the documents key's (org, namespace) prefix."""
    row = await (ch or _default_client()).query_one(
        "SELECT namespace FROM loom.documents WHERE org = {org:String} "
        "AND namespace > {after:String} ORDER BY namespace LIMIT 1",
        params={"org": org, "after": after},
    )
    return str((row or {}).get("namespace") or "")


async def page_all_keys(
    org: str, namespace: str, *, after: str, n: int, ch: _CHClient | None = None
) -> list[NamespaceKey]:
    """Up to `n` of the namespace's live documents past `after`, in address order, with
    who wrote each and its tags."""
    rows = await (ch or _default_client()).query_all(
        "SELECT source_uri, actor, tags FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL "
        "AND source_uri > {after:String} ORDER BY source_uri LIMIT {n:UInt32}",
        params={"org": org, "ns": namespace, "after": after, "n": n},
    )
    return [
        NamespaceKey(str(r["source_uri"]), str(r["actor"]), tuple(r["tags"] or ())) for r in rows
    ]


async def pending_unsourced(
    org: str, *, after: tuple[str, str], n: int, ch: _CHClient | None = None
) -> list[tuple[str, str]]:
    """Up to `n` (namespace, source_uri) past `after` in key order of the org's items no
    source wrote whose record a failed wave left `pending`. No FINAL: the set index on
    `state` skips every granule with no pending version, so the caller checks each by
    its keyed record, which may have been written `current` since in another part, and
    pages past what it read, so stale versions never hide the ones behind them."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT namespace, source_uri FROM {DERIVATION_TABLE} "
        "WHERE org = {org:String} AND state = 'pending' AND source_name = '' "
        "AND (namespace > {ns:String} OR (namespace = {ns:String} AND source_uri > {uri:String})) "
        "ORDER BY namespace, source_uri LIMIT {n:UInt32}",
        params={"org": org, "ns": after[0], "uri": after[1], "n": n},
    )
    return [(str(r["namespace"]), str(r["source_uri"])) for r in rows]
