"""Row builders and statements for `loom.entity_pairs`: the suggestions the entity
suggestion pass writes and the decisions namespace admins make on entity addresses
(docs/architecture/entity-identity.md#the-suggestion-pass).

A pair's key is `(org, namespace, kind, left_address, right_address, decision_id)`, its
two canonical ends lesser first: `decision_id` '' is the pair's suggestion row, any other
one of its decisions. A read of known pairs takes the sort key by both ends. A read by
either end is two branches under `UNION ALL`, the left end on the sort key and the right
on `idx_right`: an `OR` across the two columns would use neither and read the whole kind.
Every read takes FINAL. The pass's watermark is one `loom.code_index_state` row per
namespace (`STATE_KEY`). The builders take the time and version from their caller.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from itertools import batched
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.entity_suggest import PairCut, PairEvidence, PairRow

TABLE: Final = "loom.entity_pairs"
STATE_TABLE: Final = "loom.code_index_state"
STATE_KEY: Final = "entity_resolution:cursor"
PAIRS_READ_MAX: Final = 2_000  # not a setting: the pairs one read of known pairs binds
DECISIONS_READ_MAX: Final = 1_000  # not a setting: the decisions one page of a read serves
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
# A row that holds its pair shut: a decision in force, or a decided or dropped suggestion.
_SHUT: Final = (
    "((decision_id = '' AND state != 'open') OR (decision_id != '' AND revoked_at IS NULL))"
)


# Of each of `pairs`, its suggestion row and one decision in force, if it has them: the
# sort key by both ends, so the answer is bounded by the pairs asked and none is cut.
PAIR_ROWS: Final = (
    f"SELECT {_PAIR} FROM {TABLE} FINAL WHERE {_SCOPE} "
    "AND (left_address, right_address) IN {pairs:Array(Tuple(String, String))} "
    "AND (decision_id = '' OR revoked_at IS NULL) "
    "ORDER BY left_address, right_address, decision_id "
    "LIMIT 2 BY left_address, right_address LIMIT {n:UInt32}"
)
_PAST: Final = "(left_address, right_address) > ({al:String}, {ar:String})"


def _naming(columns: str, where: str) -> str:
    """A page of the rows matching `where` naming one of `{ends}`, by ends, past the pair
    `({al}, {ar})`: the left branch on the sort key, the right on `idx_right` leaving out
    what the left one served."""
    return (
        f"SELECT * FROM (SELECT {columns} FROM {TABLE} FINAL WHERE {_SCOPE} AND {where} "
        f"AND left_address IN {{ends:Array(String)}} AND {_PAST} "
        "UNION ALL "
        f"SELECT {columns} FROM {TABLE} FINAL WHERE {_SCOPE} AND {where} "
        "AND right_address IN {ends:Array(String)} AND left_address NOT IN {ends:Array(String)} "
        f"AND {_PAST}) "
        "ORDER BY left_address, right_address LIMIT {n:UInt32}"
    )


OPEN_NAMING: Final = _naming(_PAIR, _OPEN)
# Each pair once: a pair with a dropped suggestion and a decision is one shut pair.
SHUT_NAMING: Final = _naming("DISTINCT left_address, right_address", _SHUT)
# A page of the unrevoked decisions among `{ends}`, in sort key order past the decision
# `({dn}, {dl}, {dr}, {dd})`.
DECISIONS_AMONG: Final = (
    f"SELECT {_PAIR} FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND kind = {kind:String} "
    "AND decision_id != '' AND revoked_at IS NULL "
    "AND left_address IN {ends:Array(String)} AND right_address IN {ends:Array(String)} "
    "AND (namespace, left_address, right_address, decision_id) "
    "> ({dn:String}, {dl:String}, {dr:String}, {dd:String}) "
    "ORDER BY namespace, left_address, right_address, decision_id LIMIT {n:UInt32}"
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
    """Where a namespace's pass has read to: the `(version, address)` of the last mention
    address and the `(version, kind, key)` of the last record it read; zeros before its
    first pass."""

    links: tuple[int, str] = (0, "")
    records: tuple[int, str, str] = (0, "", "")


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


async def rows_of_pairs(
    org: str,
    namespace: str,
    kind: str,
    pairs: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """Of each of `pairs` (`pair_ends` keys) in the namespace's kind, its suggestion row
    and one unrevoked decision, where it has them: one read per PAIRS_READ_MAX pairs, or
    fewer where they outgrow a form field. Bounded by the pairs, so a pair is never cut."""
    client = ch or _default_client()
    out: list[PairRow] = []
    for batch in batched(sorted(set(pairs)), PAIRS_READ_MAX):
        for part in ch_params.chunks(batch):
            params = {"org": org, "ns": namespace, "kind": kind, "pairs": part, "n": 2 * len(part)}
            out += map(_row, await client.query_all(PAIR_ROWS, params=params))
    return out


async def _by_ends(
    statement: str,
    org: str,
    namespace: str,
    kind: str,
    ends: Sequence[str],
    per_end: int,
    ch: _CHClient | None,
) -> list[Mapping[str, Any]]:
    """Every row a `_naming` statement serves for `ends`: per form field's worth of ends,
    pages of `per_end` rows an end, each read on from the last pair the one before
    served, so no row is cut."""
    client = ch or _default_client()
    out: list[Mapping[str, Any]] = []
    for part in ch_params.chunks(sorted(set(ends))):
        n = per_end * len(part)
        al = ar = ""
        while True:
            rows = await client.query_all(
                statement,
                params={
                    "org": org,
                    "ns": namespace,
                    "kind": kind,
                    "ends": part,
                    "al": al,
                    "ar": ar,
                    "n": n,
                },
            )
            out += rows
            if len(rows) < n:
                break
            al, ar = str(rows[-1]["left_address"]), str(rows[-1]["right_address"])
    return out


async def open_naming(
    org: str,
    namespace: str,
    kind: str,
    ends: Sequence[str],
    *,
    per_end: int,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """Every open suggestion row naming one of `ends` in the namespace's kind, read by
    ends in pages (`_by_ends`). The namespace's open cap bounds them."""
    return [_row(r) for r in await _by_ends(OPEN_NAMING, org, namespace, kind, ends, per_end, ch)]


async def shut_naming(
    org: str,
    namespace: str,
    kind: str,
    ends: Sequence[str],
    *,
    per_end: int,
    ch: _CHClient | None = None,
) -> set[tuple[str, str]]:
    """The pairs naming one of `ends` in the namespace's kind that a decision in force,
    or a decided or dropped suggestion, holds shut, as `pair_ends` keys, read by ends in
    pages (`_by_ends`). A dropped suggestion is kept DROPPED_KEEP_DAYS, so they are
    bounded."""
    rows = await _by_ends(SHUT_NAMING, org, namespace, kind, ends, per_end, ch)
    return {(str(r["left_address"]), str(r["right_address"])) for r in rows}


def _group_widths(group: tuple[str, Sequence[str]]) -> tuple[int, int]:
    """What one group adds to the decisions read's `nss` and `ends`, counted whole though
    another group may name the same namespace or address."""
    namespace, ends = group
    return ch_params.rendered_width(namespace), sum(map(ch_params.rendered_width, ends))


async def decisions_among(
    org: str,
    kind: str,
    groups: Sequence[tuple[str, Sequence[str]]],
    *,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """The unrevoked decisions of the kind between two ends of one of `groups`, each a
    namespace and the addresses whose decisions there are asked, each decision once: one
    read per form field's worth of groups, in pages of DECISIONS_READ_MAX, each read on
    from the last decision the one before served, so none is cut. A read may also serve
    a decision between the ends of two groups it binds."""
    client = ch or _default_client()
    out: dict[tuple[str, str, str, str], PairRow] = {}
    for part in ch_params.chunks_multi(groups, widths=_group_widths):
        scope = {
            "org": org,
            "nss": sorted({namespace for namespace, _ in part}),
            "kind": kind,
            "ends": sorted({e for _, ends in part for e in ends}),
            "n": DECISIONS_READ_MAX,
        }
        last = ("", "", "", "")
        while True:
            dn, dl, dr, dd = last
            rows = await client.query_all(
                DECISIONS_AMONG, params={**scope, "dn": dn, "dl": dl, "dr": dr, "dd": dd}
            )
            for d in map(_row, rows):
                last = (d.namespace, d.left, d.right, d.decision_id)
                out[last] = d
            if len(rows) < DECISIONS_READ_MAX:
                break
    return list(out.values())


async def open_suggestion_forms(
    org: str,
    namespaces: Sequence[str],
    kinds: Sequence[str],
    forms: Sequence[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, list[str]]:
    """Each of the addresses `forms` that an open suggestion names in one of `namespaces`
    -> those namespaces: one read per FORMS_READ_MAX forms, or fewer where they outgrow a
    form field, so no form is cut."""
    if not namespaces or not kinds:
        return {}
    client = ch or _default_client()
    scope = {"org": org, "nss": sorted(set(namespaces)), "kinds": sorted(set(kinds))}
    out: dict[str, list[str]] = {}
    for batch in batched(sorted(set(forms)), FORMS_READ_MAX):
        for part in ch_params.chunks(batch):
            rows = await client.query_all(OPEN_SUGGESTION_FORMS, params={**scope, "forms": part})
            out |= {str(r["a"]): sorted(map(str, r["nss"])) for r in rows}
    return out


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


def _cut_key(c: PairCut) -> str:
    return f"{c.kind}\n{c.left}\n{c.right}"


def _cut_widths(c: PairCut) -> tuple[int, int, int]:
    """What one cut adds to the delete's `pairs`, `pair_keys` and `cuts`."""
    return (
        ch_params.rendered_width((c.kind, c.left, c.right)),
        ch_params.rendered_width(_cut_key(c)),
        ch_params.rendered_width(c.version),
    )


async def delete_suggestions(
    org: str, namespace: str, cuts: Sequence[PairCut], *, ch: _CHClient | None = None
) -> None:
    """Every version of each of `cuts`' suggestion rows up to its cut: one lightweight
    delete per form field's worth of cuts."""
    client = ch or _default_client()
    for part in ch_params.chunks_multi(cuts, widths=_cut_widths):
        await client.execute(
            DELETE_SUGGESTIONS,
            {
                "org": org,
                "ns": namespace,
                "pairs": [(c.kind, c.left, c.right) for c in part],
                "pair_keys": [_cut_key(c) for c in part],
                "cuts": [c.version for c in part],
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
        v, address = doc.get("links", Watermark().links)
        rv, kind, key = doc.get("records", Watermark().records)
        return Watermark((int(v), str(address)), (int(rv), str(kind), str(key)))
    except (ValueError, TypeError, AttributeError):
        return Watermark()


async def write_watermark(
    org: str, namespace: str, w: Watermark, *, ch: _CHClient | None = None
) -> None:
    """A new version of the namespace's watermark row."""
    detail = json.dumps({"links": w.links, "records": w.records}, separators=(",", ":"))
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
