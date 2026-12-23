"""`loom.link_audit_labels`: audit samples of a source's reference extractors and their
labels, keyed by the extractor version a precision bound is computed over
(docs/architecture/links.md#tables-and-keys), and the draw of new samples from
`loom.item_links`.

A row's key prefix is one extractor version of one source, under the source's
registration namespace and name; its label counts are one aggregate over that prefix.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any, Final

from server.core.datetimes import utc_now
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.item_links import AUDIT_TABLE, LINK_TABLE

# Every column of loom.link_audit_labels, in schema order.
COLUMNS: Final = (
    "org",
    "namespace",
    "source_name",
    "extractor_id",
    "extractor_version",
    "sample_id",
    "owner_namespace",
    "owner_uri",
    "owner_revision",
    "relation",
    "from_address",
    "to_address",
    "span_start",
    "span_end",
    "label",
    "labelled_at",
    "removed",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "version",
)

# A link's sample id: its key in `item_links` hashed, 16 hex digits (`hex` drops leading
# zero bytes, so the text is padded back).
SAMPLE_ID_SQL: Final = (
    "leftPad(lower(hex(cityHash64(namespace, owner_uri, asserter, relation, to_key, "
    "from_key))), 16, '0')"
)
# A drawn sample's version. Every label's is above it, so a sample drawn again by a
# concurrent call never undoes a label.
SAMPLE_VERSION: Final = 1
# The columns a sample is shown and labelled from.
_SAMPLE_COLUMNS: Final = ", ".join(c for c in COLUMNS if c not in {"removed", "labelled_at"})
# One extractor version's rows: the key's prefix.
_VERSION: Final = (
    "org = {org:String} AND namespace = {ns:String} AND source_name = {src:String} "
    "AND extractor_id = {ext:String} AND extractor_version = {v:UInt32} AND removed = 0"
)


def _version_params(
    org: str, namespace: str, source: str, extractor: str, version: int
) -> dict[str, Any]:
    return {"org": org, "ns": namespace, "src": source, "ext": extractor, "v": version}


def _arm(i: int) -> str:
    """The `i`th arm of a draw: the live links of the asserter from one owner on, in key
    order, not yet drawn, each with the arm's number."""
    return (
        f"(SELECT {i} AS arm, owner_uri, asserted_revision, relation, from_address, "
        f"to_address, to_key, from_key, {SAMPLE_ID_SQL} AS sample_id FROM {LINK_TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        f"AND owner_uri >= {{s{i}:String}} "
        "AND asserter = {asserter:String} AND removed = 0 "
        f"AND {SAMPLE_ID_SQL} NOT IN {{drawn:Array(String)}} "
        "ORDER BY org, namespace, owner_uri, asserter, relation, to_key, from_key "
        "LIMIT {per:UInt32})"
    )


async def candidates(
    org: str,
    owner_namespace: str,
    asserter: str,
    starts: Sequence[str],
    drawn: Sequence[str],
    *,
    per: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `per` live links of `asserter` from each of `starts` on, past the sample ids
    in `drawn`, by start in the order given, then in key order: one key-range arm per
    start, joined in one statement, so no arm reads the namespace's whole key set. Arms
    from near starts may answer a link twice."""
    if not starts:
        return []
    params: dict[str, Any] = {
        "org": org,
        "ns": owner_namespace,
        "asserter": asserter,
        "drawn": list(drawn),
        "per": per,
    }
    params |= {f"s{i}": start for i, start in enumerate(starts)}
    # The arms' rows come back in no set order: the outer sort puts them back in order.
    arms = " UNION ALL ".join(_arm(i) for i in range(len(starts)))
    rows = await (ch or _default_client()).query_all(
        "SELECT owner_uri, asserted_revision, relation, from_address, to_address, sample_id "
        f"FROM ({arms}) ORDER BY arm, owner_uri, relation, to_key, from_key",
        params=params,
    )
    return [dict(r) for r in rows]


def sample_row(
    *,
    org: str,
    namespace: str,
    source: str,
    extractor: str,
    version: int,
    owner_namespace: str,
    link: Mapping[str, Any],
    span: tuple[int, int],
    actor: str,
) -> dict[str, Any]:
    """The unlabelled row of one drawn link, with the span of the match that asserted it
    in the owner's text at the revision the link was written at."""
    return {
        "org": org,
        "namespace": namespace,
        "source_name": source,
        "extractor_id": extractor,
        "extractor_version": version,
        "sample_id": str(link["sample_id"]),
        "owner_namespace": owner_namespace,
        "owner_uri": str(link["owner_uri"]),
        "owner_revision": int(link["asserted_revision"]),
        "relation": str(link["relation"]),
        "from_address": str(link["from_address"]),
        "to_address": str(link["to_address"]),
        "span_start": span[0],
        "span_end": span[1],
        "label": "unlabelled",
        "removed": 0,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": actor,
        "version": SAMPLE_VERSION,
    }


async def insert_samples(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    if rows:
        await (ch or _default_client()).insert(AUDIT_TABLE, rows)


async def samples(
    org: str,
    namespace: str,
    source: str,
    extractor: str,
    version: int,
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Every sample of one extractor version, labelled or not, by sample id: as many as
    its admins labelled and at most one draw more."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_SAMPLE_COLUMNS} FROM {AUDIT_TABLE} FINAL WHERE {_VERSION} ORDER BY sample_id",
        params=_version_params(org, namespace, source, extractor, version),
    )
    return [dict(r) for r in rows]


async def sample(
    org: str,
    namespace: str,
    source: str,
    extractor: str,
    version: int,
    sample_id: str,
    *,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """One sample of one extractor version, by its key; None when it is not stored."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT {_SAMPLE_COLUMNS} FROM {AUDIT_TABLE} FINAL "
        f"WHERE {_VERSION} AND sample_id = {{id:String}} LIMIT 1",
        params={**_version_params(org, namespace, source, extractor, version), "id": sample_id},
    )
    return dict(rows[0]) if rows else None


def label_row(
    row: Mapping[str, Any], label: str, *, agent: str, user_id: str, session_id: str, actor: str
) -> dict[str, Any]:
    """`row`, a stored sample, labelled by the caller: a new version above the stored
    one."""
    return {
        **{c: row[c] for c in COLUMNS if c in row},
        "label": label,
        "labelled_at": utc_now(),
        "removed": 0,
        "agent": agent,
        "user_id": user_id,
        "session_id": session_id,
        "actor": actor,
        "version": max(time.time_ns(), int(row["version"]) + 1),
    }


async def insert_label(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(AUDIT_TABLE, [row])


async def label_counts(
    org: str,
    namespace: str,
    source: str,
    extractor: str,
    version: int,
    *,
    ch: _CHClient | None = None,
) -> tuple[int, int, int]:
    """One extractor version's (correct, incorrect, unlabelled) samples."""
    rows = await (ch or _default_client()).query_all(
        "SELECT countIf(label = 'correct') AS correct, countIf(label = 'incorrect') AS incorrect, "
        f"countIf(label = 'unlabelled') AS unlabelled FROM {AUDIT_TABLE} FINAL WHERE {_VERSION}",
        params=_version_params(org, namespace, source, extractor, version),
    )
    r = rows[0] if rows else {}
    return int(r.get("correct", 0)), int(r.get("incorrect", 0)), int(r.get("unlabelled", 0))


_COUNTS: Final = (
    "countIf(label = 'correct') AS correct, countIf(label = 'incorrect') AS incorrect "
    f"FROM {AUDIT_TABLE} FINAL"
)


async def org_label_counts(org: str, *, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The labels of every extractor version of the org that has any, by (namespace,
    source, extractor, version)."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, source_name, extractor_id, extractor_version, {_COUNTS} "
        "WHERE org = {org:String} AND removed = 0 "
        "GROUP BY namespace, source_name, extractor_id, extractor_version",
        params={"org": org},
    )
    return [dict(r) for r in rows]


async def labelled_orgs(*, ch: _CHClient | None = None) -> list[str]:
    """The orgs that hold a label of any extractor version, sorted."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT org FROM {AUDIT_TABLE} FINAL "
        "WHERE removed = 0 AND label != 'unlabelled' ORDER BY org"
    )
    return [str(r["org"]) for r in rows]
