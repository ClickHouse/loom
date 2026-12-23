"""Row builders and statements for `loom.entity_pairs`: the suggestions the entity
suggestion pass writes and the decisions namespace admins make on entity addresses
(docs/architecture/entity-identity.md#the-suggestion-pass).

A pair's key is `(org, namespace, kind, left_address, right_address, decision_id)`, its
two canonical ends lesser first: `decision_id` '' is the pair's suggestion row, any other
one of its decisions. A read by either end is two branches under `UNION ALL`, the left
end on the sort key and the right on `idx_right`: an `OR` across the two columns would
use neither and read the whole kind. Every read takes FINAL. The pass's watermark is one
`loom.code_index_state` row per namespace (`STATE_KEY`). The builders take the time and
version from their caller.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.entity_suggest import PairCut, PairEvidence, PairRow

TABLE: Final = "loom.entity_pairs"
STATE_TABLE: Final = "loom.code_index_state"
STATE_KEY: Final = "entity_resolution:cursor"
PAIRS_READ_MAX: Final = 5_000  # not a setting: the rows one read by ends serves
DECISIONS_READ_MAX: Final = 1_000  # not a setting: the decisions one resolution reads
FORMS_READ_MAX: Final = 1_000  # not a setting: the addresses one suggestion probe serves

# Every column of a pair row, as `pair_row` builds it.
COLUMNS: Final = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "kind",
    "left_address",
    "right_address",
    "decision_id",
    "pair_kind",
    "state",
    "name_score",
    "shared_keys",
    "co_mentions",
    "person_keys",
    "keep",
    "reason",
    "opened_at",
    "decided_at",
    "revoked_at",
    "revoked_by",
    "revoke_reason",
    "version",
)

_PAIR: Final = (
    "namespace, kind, left_address, right_address, decision_id, "
    "toString(pair_kind) AS pair_kind, toString(state) AS state, name_score, shared_keys, "
    "co_mentions, person_keys, keep, reason, opened_at, decided_at, revoked_at, version"
)
_SCOPE: Final = "org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}"
_OPEN: Final = "decision_id = '' AND state = 'open'"


def _by_ends(where: str) -> str:
    """The rows matching `where` that name one of `{ends}`: the left branch on the sort
    key, the right on `idx_right` leaving out what the left one served."""
    return (
        f"SELECT * FROM (SELECT {_PAIR} FROM {TABLE} FINAL WHERE {where} "
        "AND left_address IN {ends:Array(String)} "
        "UNION ALL "
        f"SELECT {_PAIR} FROM {TABLE} FINAL WHERE {where} "
        "AND right_address IN {ends:Array(String)} AND left_address NOT IN {ends:Array(String)}) "
        f"LIMIT {PAIRS_READ_MAX}"
    )


PAIRS_OF: Final = _by_ends(_SCOPE)
OPEN_FOR_MENTIONS: Final = _by_ends(f"{_SCOPE} AND {_OPEN}")
DECISIONS_AMONG: Final = (
    f"SELECT {_PAIR} FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND kind = {kind:String} "
    "AND decision_id != '' AND revoked_at IS NULL "
    "AND left_address IN {ends:Array(String)} AND right_address IN {ends:Array(String)} "
    f"LIMIT {DECISIONS_READ_MAX}"
)
_FORMS_WHERE: Final = (
    "org = {org:String} AND namespace IN {nss:Array(String)} AND kind IN {kinds:Array(String)} "
    f"AND {_OPEN}"
)
OPEN_SUGGESTION_FORMS: Final = (
    "SELECT a, groupUniqArray(100)(namespace) AS nss FROM ("
    f"SELECT namespace, left_address AS a FROM {TABLE} FINAL WHERE {_FORMS_WHERE} "
    "AND left_address IN {forms:Array(String)} "
    "UNION ALL "
    f"SELECT namespace, right_address AS a FROM {TABLE} FINAL WHERE {_FORMS_WHERE} "
    "AND right_address IN {forms:Array(String)}"
    f") GROUP BY a LIMIT {FORMS_READ_MAX}"
)
OPEN_TOTAL: Final = (
    f"SELECT count() AS n FROM {TABLE} FINAL "
    f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {_OPEN}"
)
OLDEST_OPEN: Final = (
    f"SELECT {_PAIR} FROM {TABLE} FINAL "
    f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {_OPEN} "
    "ORDER BY opened_at ASC, kind, left_address, right_address LIMIT {n:UInt32}"
)
EXPIRED_DROPPED: Final = (
    f"SELECT kind, left_address, right_address, version FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND decision_id = '' AND state = 'dropped' "
    "AND version < toUInt64(toUnixTimestamp64Nano(now64(9) - toIntervalDay({days:UInt16}))) "
    "ORDER BY kind, left_address, right_address LIMIT {n:UInt32}"
)
# Every version of each aged suggestion row up to its own cut, so an older `open` version
# that has not merged cannot come back under FINAL; a decision row is never named.
DELETE_SUGGESTIONS: Final = (
    f"DELETE FROM {TABLE} "
    "WHERE org = {org:String} AND namespace = {ns:String} AND decision_id = '' "
    "AND (kind, left_address, right_address) IN {pairs:Array(Tuple(String, String, String))} "
    "AND version <= transform(concat(kind, '\\n', left_address, '\\n', right_address), "
    "{pair_keys:Array(String)}, {cuts:Array(UInt64)}, toUInt64(0)) "
    "SETTINGS lightweight_deletes_sync = 2"
)
READ_WATERMARK: Final = (
    f"SELECT detail FROM {STATE_TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}"
)


class Watermark(NamedTuple):
    """The newest `item_links` and `entity_records` versions a namespace's pass has
    read; 0 before its first pass."""

    links_version: int = 0
    records_version: int = 0


def pair_row(
    org: str,
    namespace: str,
    e: PairEvidence,
    *,
    co_mentions: int,
    opened_at: datetime,
    version: int,
    actor: str,
    source_class: str,
    state: str = "open",
    reason: str = "",
) -> dict[str, Any]:
    """One version of the suggestion row of the pair `e`."""
    return {
        "org": org,
        "namespace": namespace,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": actor,
        "source_class": source_class,
        "kind": e.kind,
        "left_address": e.left,
        "right_address": e.right,
        "decision_id": "",
        "pair_kind": e.pair_kind,
        "state": state,
        "name_score": e.name_score,
        "shared_keys": list(e.shared_keys),
        "co_mentions": co_mentions,
        "person_keys": list(e.person_keys),
        "keep": "",
        "reason": reason,
        "opened_at": opened_at,
        "decided_at": None,
        "revoked_at": None,
        "revoked_by": "",
        "revoke_reason": "",
        "version": version,
    }


def restated_row(
    org: str, row: PairRow, *, state: str, reason: str, version: int, actor: str, source_class: str
) -> dict[str, Any]:
    """A new version of the suggestion row `row` in `state`, its evidence kept."""
    evidence = PairEvidence(
        row.kind,
        row.left,
        row.right,
        "mention_record" if row.pair_kind == "mention_record" else "record_record",
        row.name_score,
        row.shared_keys,
        row.person_keys,
    )
    return pair_row(
        org,
        row.namespace,
        evidence,
        co_mentions=row.co_mentions,
        opened_at=row.opened_at,
        version=version,
        actor=actor,
        source_class=source_class,
        state=state,
        reason=reason,
    )


def _time(value: Any) -> datetime | None:
    return to_naive_utc(value) if value else None


def _row(r: Mapping[str, Any]) -> PairRow:
    return PairRow(
        namespace=str(r["namespace"]),
        kind=str(r["kind"]),
        left=str(r["left_address"]),
        right=str(r["right_address"]),
        decision_id=str(r["decision_id"]),
        pair_kind=str(r["pair_kind"]),
        state=str(r["state"]),
        name_score=round(float(r["name_score"]), 4),
        shared_keys=tuple(r["shared_keys"]),
        co_mentions=int(r["co_mentions"]),
        person_keys=tuple(r["person_keys"]),
        keep=str(r["keep"]),
        reason=str(r["reason"]),
        opened_at=to_naive_utc(r["opened_at"]),
        decided_at=_time(r["decided_at"]),
        revoked_at=_time(r["revoked_at"]),
        version=int(r["version"]),
    )


async def _by_end_chunks(
    sql: str, params: dict[str, Any], ends: Sequence[str], ch: _CHClient | None
) -> list[PairRow]:
    if not ends:
        return []
    client = ch or _default_client()
    out: list[PairRow] = []
    for part in ch_params.chunks(sorted(set(ends))):
        out += map(_row, await client.query_all(sql, params={**params, "ends": part}))
    return out


async def pairs_of(
    org: str, namespace: str, kind: str, ends: Sequence[str], *, ch: _CHClient | None = None
) -> list[PairRow]:
    """Every row, suggestion and decision, naming one of `ends` in the namespace's kind."""
    return await _by_end_chunks(PAIRS_OF, {"org": org, "ns": namespace, "kind": kind}, ends, ch)


async def open_for_mentions(
    org: str, namespace: str, kind: str, mentions: Sequence[str], *, ch: _CHClient | None = None
) -> list[PairRow]:
    """The open suggestion rows naming one of the name-only addresses `mentions`."""
    params = {"org": org, "ns": namespace, "kind": kind}
    return await _by_end_chunks(OPEN_FOR_MENTIONS, params, mentions, ch)


async def decisions_among(
    org: str,
    namespaces: Sequence[str],
    kind: str,
    ends: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """The unrevoked decisions of the kind in `namespaces` whose two ends are both among
    `ends`: one read."""
    if not namespaces or len(ends) < 2:
        return []
    rows = await (ch or _default_client()).query_all(
        DECISIONS_AMONG,
        params={
            "org": org,
            "nss": sorted(set(namespaces)),
            "kind": kind,
            "ends": sorted(set(ends)),
        },
    )
    return [_row(r) for r in rows]


async def open_suggestion_forms(
    org: str,
    namespaces: Sequence[str],
    kinds: Sequence[str],
    forms: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, list[str]]:
    """Each of the addresses `forms` that an open suggestion names in one of `namespaces`
    -> those namespaces: one read."""
    if not namespaces or not kinds or not forms:
        return {}
    rows = await (ch or _default_client()).query_all(
        OPEN_SUGGESTION_FORMS,
        params={
            "org": org,
            "nss": sorted(set(namespaces)),
            "kinds": sorted(set(kinds)),
            "forms": sorted(set(forms)),
        },
    )
    return {str(r["a"]): sorted(map(str, r["nss"])) for r in rows}


async def open_total(org: str, namespace: str, *, ch: _CHClient | None = None) -> int:
    """The namespace's open suggestions."""
    row = await (ch or _default_client()).query_one(
        OPEN_TOTAL, params={"org": org, "ns": namespace}
    )
    return int(row["n"]) if row else 0


async def oldest_open(
    org: str, namespace: str, n: int, *, ch: _CHClient | None = None
) -> list[PairRow]:
    """The namespace's `n` oldest open suggestions."""
    if n <= 0:
        return []
    rows = await (ch or _default_client()).query_all(
        OLDEST_OPEN, params={"org": org, "ns": namespace, "n": n}
    )
    return [_row(r) for r in rows]


async def expired_dropped(
    org: str, namespace: str, *, keep_days: int, limit: int, ch: _CHClient | None = None
) -> list[PairCut]:
    """Suggestion rows dropped more than `keep_days` ago, each with its version (the cut),
    at most `limit`."""
    rows = await (ch or _default_client()).query_all(
        EXPIRED_DROPPED, params={"org": org, "ns": namespace, "days": keep_days, "n": limit}
    )
    return [
        PairCut(str(r["kind"]), str(r["left_address"]), str(r["right_address"]), int(r["version"]))
        for r in rows
    ]


async def delete_suggestions(
    org: str, namespace: str, cuts: Sequence[PairCut], *, ch: _CHClient | None = None
) -> None:
    """Every version of each of `cuts`' suggestion rows up to its cut: one lightweight
    delete."""
    if not cuts:
        return
    await (ch or _default_client()).execute(
        DELETE_SUGGESTIONS,
        {
            "org": org,
            "ns": namespace,
            "pairs": [(c.kind, c.left, c.right) for c in cuts],
            "pair_keys": [f"{c.kind}\n{c.left}\n{c.right}" for c in cuts],
            "cuts": [c.version for c in cuts],
        },
    )


async def insert(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """One statement of rows built by `pair_row` or `restated_row`."""
    if rows:
        await (ch or _default_client()).insert(TABLE, list(rows))


async def read_watermark(org: str, namespace: str, *, ch: _CHClient | None = None) -> Watermark:
    """The namespace's pass watermark; zeros before its first pass or for a row this
    build cannot read."""
    row = await (ch or _default_client()).query_one(
        READ_WATERMARK, params={"org": org, "ns": namespace, "key": STATE_KEY}
    )
    try:
        doc = json.loads(str(row["detail"])) if row else {}
        return Watermark(int(doc.get("links_version", 0)), int(doc.get("records_version", 0)))
    except (ValueError, TypeError, AttributeError):
        return Watermark()


async def write_watermark(
    org: str, namespace: str, w: Watermark, *, ch: _CHClient | None = None
) -> None:
    """A new version of the namespace's watermark row."""
    detail = json.dumps(
        {"links_version": w.links_version, "records_version": w.records_version},
        separators=(",", ":"),
    )
    await (ch or _default_client()).insert(
        STATE_TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "state_key": STATE_KEY,
                "state_value": "",
                "detail": detail,
            }
        ],
    )
