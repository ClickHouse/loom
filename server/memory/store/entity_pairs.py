"""Row builders and statements for `loom.entity_pairs`: the suggestions the entity
suggestion pass writes and the decisions namespace admins make on entity addresses
(docs/architecture/entity-identity.md#the-suggestion-pass).

A pair's key is `(org, namespace, kind, left_address, right_address, decision_id)`, its
two canonical ends lesser first: `decision_id` '' is the pair's suggestion row, any other
one of its decisions. A read of known pairs takes the sort key by both ends. A read by
either end is two branches under `UNION ALL`, the left end on the sort key and the right
on `idx_right`: an `OR` across the two columns would use neither and read the whole kind.
Every read takes FINAL. The pass's watermark is one `loom.code_index_state` row per
namespace (`STATE_KEY`), which also holds where its check of the open suggestions stands.
The builders take the time and version from their caller.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from itertools import batched
from typing import Any, Final, NamedTuple

from server.core import ch_params
from server.core.background import bounded_gather
from server.core.datetimes import to_naive_utc
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.entity_suggest import PAIRS_PER_END_PAGE, PairCut, PairEvidence, PairRow
from server.memory.domain.trust import fold_principal

TABLE: Final = "loom.entity_pairs"
STATE_TABLE: Final = "loom.code_index_state"
STATE_KEY: Final = "entity_resolution:cursor"
PAIRS_READ_MAX: Final = 2_000  # not a setting: the pairs one read of known pairs binds
# not a setting: the rows one pair's read serves, its suggestion and every decision on it
PAIR_ROWS_MAX: Final = 1_000
DECISIONS_READ_MAX: Final = 1_000  # not a setting: the decisions one page of a read serves
FORMS_READ_MAX: Final = 1_000  # not a setting: the addresses one suggestion probe serves
NAMESPACES_AT_ONCE: Final = 4  # not a setting: the namespaces one decision read reads at once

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
# A decision row as one is served or written again: the pair columns and its principals.
_DECISION: Final = f"{_PAIR}, actor, source_class, revoked_by, revoke_reason"
# The names `_PAIR` selects, for a statement over a subquery that selected them.
_PAIR_NAMES: Final = (
    "namespace, kind, left_address, right_address, decision_id, pair_kind, state, name_score, "
    "shared_keys, co_mentions, person_keys, keep, reason, opened_at, decided_at, revoked_at, "
    "version"
)
_SCOPE: Final = "org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}"
_PAIR_HASH: Final = "cityHash64(left_address, right_address)"
_OPEN: Final = "decision_id = '' AND state = 'open'"
# A row that holds its pair shut: a decision in force, or a decided or dropped suggestion.
_SHUT: Final = (
    "((decision_id = '' AND state != 'open') OR (decision_id != '' AND revoked_at IS NULL))"
)
_IN_FORCE: Final = "decision_id != '' AND revoked_at IS NULL"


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


def _by_either_end(source: str, columns: str, where: str) -> str:
    """The rows of `source` matching `where` that name one of `{ends}`, in two branches of
    one `UNION ALL`: the left on the sort key, the right on `idx_right` leaving out what
    the left one served. Its caller's outer `SELECT` carries any `LIMIT`, since one
    written after `UNION ALL` binds its last branch alone."""
    return (
        f"SELECT {columns} FROM {source} WHERE {where} "
        "AND left_address IN {ends:Array(String)} "
        "UNION ALL "
        f"SELECT {columns} FROM {source} WHERE {where} "
        "AND right_address IN {ends:Array(String)} AND left_address NOT IN {ends:Array(String)}"
    )


def _naming(columns: str, where: str) -> str:
    """A page of the rows matching `where` naming one of `{ends}`, by ends, past the pair
    `({al}, {ar})` (`_by_either_end`)."""
    branches = _by_either_end(f"{TABLE} FINAL", columns, f"{_SCOPE} AND {where} AND {_PAST}")
    return f"SELECT * FROM ({branches}) ORDER BY left_address, right_address LIMIT {{n:UInt32}}"


OPEN_NAMING: Final = _naming(_PAIR, _OPEN)
# Each pair once: a pair with a dropped suggestion and a decision is one shut pair.
SHUT_NAMING: Final = _naming("DISTINCT left_address, right_address", _SHUT)
# One pair's suggestion row and every decision on it, with their principals: a point read
# on the sort key, what a decision on two entity addresses is judged on.
ONE_PAIR_ROWS: Final = (
    f"SELECT {_DECISION} FROM {TABLE} FINAL WHERE {_SCOPE} "
    "AND left_address = {left:String} AND right_address = {right:String} "
    f"LIMIT {PAIR_ROWS_MAX}"
)
# The decisions in force on the given pairs, with their principals: the pairs' keys are a
# prefix of the sort key.
IN_FORCE_ON: Final = (
    f"SELECT {_DECISION} FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} "
    "AND (kind, left_address, right_address) IN {pairs:Array(Tuple(String, String, String))} "
    f"AND {_IN_FORCE} LIMIT {PAIR_ROWS_MAX}"
)
# The decisions in force on two records of the kind that name one of the ends.
RECORD_DECISIONS_NAMING: Final = _naming(_PAIR, f"{_IN_FORCE} AND pair_kind = 'record_record'")
# Every version of every row of the kinds in several namespaces that names one of the
# ends (`_by_either_end`, with no FINAL): what a person erasure plans from, since a
# version a merge has not replaced yet names the person too.
_KINDS_IN: Final = (
    "org = {org:String} AND namespace IN {nss:Array(String)} AND kind IN {kinds:Array(String)}"
)
PAIRS_NAMING: Final = (
    f"SELECT * FROM ({_by_either_end(TABLE, _PAIR, _KINDS_IN)}) LIMIT {{limit:UInt32}}"
)
BY_DECISION_ID: Final = (
    f"SELECT {_DECISION} FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND decision_id = {id:String} LIMIT 1"
)
KINDS_READ_MAX: Final = 1_000  # not a setting: the entity kinds one worklist read counts
_DECIDED_AT: Final = "ifNull(decided_at, opened_at)"
# A page of the decisions naming `{a}` continues before this (epoch milliseconds, id).
_DECIDED_BEFORE: Final = (
    f" AND (toUnixTimestamp64Milli({_DECIDED_AT}), decision_id) < ({{b_ms:Int64}}, {{b_id:String}})"
)
_OF_KIND: Final = " AND kind = {kind:String}"
_LIST_AFTER: Final = (
    " AND (opened_at, kind, left_address, right_address) > "
    "({a_t:DateTime64(3)}, {a_k:String}, {a_l:String}, {a_r:String})"
)
_LIST_ORDER: Final = "opened_at, kind, left_address, right_address"


def _open_rows(where: str, of_kind: str, *, held: bool = False) -> str:
    """A FROM clause: the namespace's open suggestion rows matching `where` whose pair no
    decision in force holds, or with `held`, those one holds. The list, its count and the
    worklist's count all read it, so they agree even after a commit that failed between
    its decision row and its suggestion row; the decided list reads such a row with
    `held`."""
    join = "LEFT SEMI JOIN" if held else "LEFT ANTI JOIN"
    return (
        f"(SELECT {_PAIR} FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {_OPEN}{where}) AS s "
        f"{join} (SELECT DISTINCT kind, left_address, right_address FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {_IN_FORCE}{of_kind}) AS d "
        "USING (kind, left_address, right_address)"
    )


def list_sql(state: str, *, kind: bool, after: bool) -> str:
    """The suggestion rows of a namespace in `state` (of `{kind}` with `kind`), past the
    position `{a_*}` with `after`, by when they opened: an open one only while no
    decision in force holds its pair, and one a decision holds among the decided ones."""
    of_kind = _OF_KIND if kind else ""
    where = of_kind + (_LIST_AFTER if after else "")
    stored = (
        f"SELECT {_PAIR} FROM {TABLE} FINAL WHERE org = {{org:String}} "
        f"AND namespace = {{ns:String}} AND decision_id = '' AND state = {{state:String}}{where}"
    )
    if state == "open":
        source = _open_rows(where, of_kind)
    elif state == "decided":
        held = _open_rows(where, of_kind, held=True)
        source = f"({stored} UNION ALL SELECT {_PAIR_NAMES} FROM {held})"
    else:
        source = f"({stored})"
    return f"SELECT {_PAIR_NAMES} FROM {source} ORDER BY {_LIST_ORDER} LIMIT {{limit:UInt32}}"


def counts_sql(*, kind: bool) -> str:
    """The namespace's open suggestions no decision in force holds, and its dropped ones
    (of `{kind}` with `kind`)."""
    of_kind = _OF_KIND if kind else ""
    return (
        f"SELECT (SELECT count() FROM {_open_rows(of_kind, of_kind)}) AS open_total, "
        f"(SELECT count() FROM {TABLE} FINAL WHERE org = {{org:String}} "
        f"AND namespace = {{ns:String}} AND decision_id = '' AND state = 'dropped'{of_kind}) "
        "AS dropped_total"
    )


def _naming_address(where: str, columns: str, order: str) -> str:
    """The rows of the kind matching `where` that name the address `{a}`, by `order`, at
    most `{limit}`: the left branch on the sort key, the right on `idx_right` leaving out
    what the left one served."""
    return (
        f"SELECT * FROM (SELECT {columns} FROM {TABLE} FINAL WHERE {_SCOPE} "
        f"AND left_address = {{a:String}}{where} "
        "UNION ALL "
        f"SELECT {columns} FROM {TABLE} FINAL WHERE {_SCOPE} "
        f"AND right_address = {{a:String}} AND left_address != {{a:String}}{where}) "
        f"ORDER BY {order} LIMIT {{limit:UInt32}}"
    )


def history_sql(*, include_revoked: bool, before: bool) -> str:
    """The decisions naming the address `{a}`, newest first, only those in force unless
    `include_revoked`, before the position `{b_*}` with `before`."""
    where = " AND decision_id != ''" + ("" if include_revoked else " AND revoked_at IS NULL")
    where += _DECIDED_BEFORE if before else ""
    return _naming_address(where, _DECISION, f"{_DECIDED_AT} DESC, decision_id DESC")


# The suggestion rows naming the address `{a}`, the open ones first, then newest first.
SUGGESTIONS_NAMING: Final = _naming_address(
    " AND decision_id = ''",
    _PAIR,
    "state != 'open', opened_at DESC, left_address, right_address",
)


# A page of the namespace's open suggestions no decision in force holds, by kind and the
# hash of their ends, past the position `({ak}, {ah})`: what the pass checks again of its
# counts and mentions. A hash orders them so the stored position names no address.
OPEN_AFTER: Final = (
    f"SELECT {_PAIR_NAMES}, {_PAIR_HASH} AS pair_hash FROM "
    + _open_rows(
        f" AND kind >= {{ak:String}} AND (kind, {_PAIR_HASH}) > ({{ak:String}}, {{ah:UInt64}})",
        "",
    )
    + " ORDER BY kind, pair_hash LIMIT {n:UInt32}"
)
# Each kind's open suggestions no decision in force holds, and when its oldest opened.
OPEN_BY_KIND: Final = (
    f"SELECT kind, count() AS n, min(opened_at) AS oldest FROM {_open_rows('', '')} "
    f"GROUP BY kind ORDER BY oldest, kind LIMIT {KINDS_READ_MAX}"
)


def _decisions_among_sql(left: str, right: str) -> str:
    """A page of the unrevoked decisions of a kind in some namespaces whose two ends are
    among the ends bound, in sort key order past the decision `({dn}, {dl}, {dr}, {dd})`:
    `left` and `right` hold where `left_address` and `right_address` are."""
    return (
        f"SELECT {_PAIR} FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace IN {nss:Array(String)} AND kind = {kind:String} "
        f"AND decision_id != '' AND revoked_at IS NULL AND {left} AND {right} "
        "AND (namespace, left_address, right_address, decision_id) "
        "> ({dn:String}, {dl:String}, {dr:String}, {dd:String}) "
        "ORDER BY namespace, left_address, right_address, decision_id LIMIT {n:UInt32}"
    )


_FORMS_WHERE: Final = (
    "org = {org:String} AND namespace IN {nss:Array(String)} AND kind IN {kinds:Array(String)} "
    f"AND {_OPEN}"
)


def _forms_sql(where: str) -> str:
    """Each of the addresses `{forms}` an open suggestion matching `where` names."""
    return (
        "SELECT DISTINCT a FROM ("
        f"SELECT left_address AS a FROM {TABLE} FINAL WHERE {_FORMS_WHERE}{where} "
        "AND left_address IN {forms:Array(String)} "
        "UNION ALL "
        f"SELECT right_address AS a FROM {TABLE} FINAL WHERE {_FORMS_WHERE}{where} "
        "AND right_address IN {forms:Array(String)}"
        f") LIMIT {FORMS_READ_MAX}"
    )


OPEN_SUGGESTION_FORMS: Final = _forms_sql("")
# The same, leaving out the suggestion rows of the pairs `{skip}`: a dry run reads them as
# its decision leaves them.
OPEN_SUGGESTION_FORMS_BUT: Final = _forms_sql(
    " AND (namespace, kind, left_address, right_address) NOT IN "
    "{skip:Array(Tuple(String, String, String, String))}"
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
    """Where a namespace's pass has read to: the `(version, hash of the address)` of the
    last mention address and the `(version, kind, hash of the key)` of the last record it
    read, zeros before its first pass; and the `(kind, hash of the ends)` of the last open
    suggestion it checked again, empty before its first check and after a check reached
    the last. A hash stands in for each address or key, so the row names no entity an
    erasure would have to reach. `rewrite` is whether the stored row holds a position
    other than the one read, an address or key an earlier build stored or a position this
    build cannot read, which the pass writes again on its window though nothing moved; it
    is not stored."""

    links: tuple[int, int] = (0, 0)
    records: tuple[int, str, int] = (0, "", 0)
    recheck: tuple[str, int] = ("", 0)
    rewrite: bool = False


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


def decision_row(
    org: str,
    namespace: str,
    *,
    kind: str,
    left: str,
    right: str,
    decision_id: str,
    pair_kind: str,
    decision: str,
    keep: str,
    reason: str,
    actor: str,
    source_class: str,
    person_keys: Sequence[str],
    decided_at: datetime,
    version: int,
    revoked_at: datetime | None = None,
    revoked_by: str = "",
    revoke_reason: str = "",
) -> dict[str, Any]:
    """One version of a decision row: `decision` (`same` or `different`) on the pair
    `left`, `right`, `keep` the address a `same` shows. `actor` and `revoked_by` are stored
    case-folded, the form a user erasure matches; `user_id` and `session_id` are '-', so
    the principals are the only people a decision row names."""
    return {
        "org": org,
        "namespace": namespace,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "actor": fold_principal(actor),
        "source_class": source_class,
        "kind": kind,
        "left_address": left,
        "right_address": right,
        "decision_id": decision_id,
        "pair_kind": pair_kind,
        "state": decision,
        "name_score": 0.0,
        "shared_keys": [],
        "co_mentions": 0,
        "person_keys": sorted(set(person_keys)),
        "keep": keep,
        "reason": reason,
        "opened_at": decided_at,
        "decided_at": decided_at,
        "revoked_at": revoked_at,
        "revoked_by": fold_principal(revoked_by) if revoked_by else "",
        "revoke_reason": revoke_reason,
        "version": version,
    }


def revoked_row(
    org: str, row: PairRow, *, at: datetime, by: str, reason: str, version: int
) -> dict[str, Any]:
    """A new version of the decision row `row` (read with its principals), revoked."""
    return decision_row(
        org,
        row.namespace,
        kind=row.kind,
        left=row.left,
        right=row.right,
        decision_id=row.decision_id,
        pair_kind=row.pair_kind,
        decision=row.state,
        keep=row.keep,
        reason=row.reason,
        actor=row.actor,
        source_class=row.source_class,
        person_keys=row.person_keys,
        decided_at=row.decided_at or row.opened_at,
        version=version,
        revoked_at=at,
        revoked_by=by,
        revoke_reason=reason,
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
        actor=str(r.get("actor", "")),
        source_class=str(r.get("source_class", "")),
        revoked_by=str(r.get("revoked_by", "")),
        revoke_reason=str(r.get("revoke_reason", "")),
    )


def as_read(row: Mapping[str, Any]) -> PairRow:
    """A row a builder made, as a read serves it."""
    return _row(row)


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


async def pair_rows(
    org: str, namespace: str, kind: str, left: str, right: str, *, ch: _CHClient | None = None
) -> list[PairRow]:
    """The pair's suggestion row and every decision on it, with their principals: one
    point read on the sort key."""
    rows = await (ch or _default_client()).query_all(
        ONE_PAIR_ROWS,
        params={"org": org, "ns": namespace, "kind": kind, "left": left, "right": right},
    )
    return [_row(r) for r in rows]


async def in_force_on(
    org: str,
    namespace: str,
    pairs: Sequence[tuple[str, str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """The decisions in force, with their principals, on the namespace's pairs `pairs`
    (kind, left, right): one read by the pairs' keys per parameter's worth of them."""
    client = ch or _default_client()
    out: list[PairRow] = []
    for part in ch_params.chunks(sorted(set(pairs))):
        rows = await client.query_all(
            IN_FORCE_ON, params={"org": org, "ns": namespace, "pairs": part}
        )
        out += map(_row, rows)
    return out


async def history_rows(
    org: str,
    namespace: str,
    kind: str,
    address: str,
    *,
    include_revoked: bool,
    before: tuple[int, str] | None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """At most `limit` decisions naming `address`, with their principals, newest first:
    only those in force unless `include_revoked`, and those before `before` (epoch
    milliseconds of the decision, id) when given (`history_sql`)."""
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "kind": kind,
        "a": address,
        "limit": limit,
    }
    if before is not None:
        params |= {"b_ms": before[0], "b_id": before[1]}
    sql = history_sql(include_revoked=include_revoked, before=before is not None)
    return [_row(r) for r in await (ch or _default_client()).query_all(sql, params=params)]


async def suggestions_naming(
    org: str, namespace: str, kind: str, address: str, *, limit: int, ch: _CHClient | None = None
) -> list[PairRow]:
    """At most `limit` suggestion rows naming `address`, the open ones first, then newest
    first."""
    rows = await (ch or _default_client()).query_all(
        SUGGESTIONS_NAMING,
        params={"org": org, "ns": namespace, "kind": kind, "a": address, "limit": limit},
    )
    return [_row(r) for r in rows]


async def record_decisions_naming(
    org: str,
    kind: str,
    groups: Mapping[str, Sequence[str]],
    *,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """The decisions in force on two records of the kind that name, in a namespace of
    `groups`, one of its record addresses: per namespace, read by ends in pages
    (`_by_ends`), `NAMESPACES_AT_ONCE` namespaces at once."""
    pages = await bounded_gather(
        NAMESPACES_AT_ONCE,
        (
            _by_ends(RECORD_DECISIONS_NAMING, org, ns, kind, ends, PAIRS_PER_END_PAGE, ch)
            for ns, ends in groups.items()
        ),
    )
    return [_row(r) for rows in pages for r in rows]


async def pairs_naming(
    org: str,
    namespaces: Sequence[str],
    kinds: Sequence[str],
    ends: Sequence[str],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """Every version of every row, suggestion and decision, of `kinds` in `namespaces`
    that names one of `ends`, each once; past `limit` rows, `limit + 1` of them, so the
    caller can tell the bound was passed. One read per chunk of ends."""
    if not namespaces or not kinds or not ends:
        return []
    client = ch or _default_client()
    params = {
        "org": org,
        "nss": sorted(set(namespaces)),
        "kinds": sorted(set(kinds)),
        "limit": limit + 1,
    }
    out: dict[tuple[str, str, str, str, str, int], PairRow] = {}
    for part in ch_params.chunks(sorted(set(ends))):
        for r in map(_row, await client.query_all(PAIRS_NAMING, params={**params, "ends": part})):
            out[(r.namespace, r.kind, r.left, r.right, r.decision_id, r.version)] = r
        if len(out) > limit:
            break
    return list(out.values())[: limit + 1]


async def by_decision_id(
    org: str, namespace: str, decision_id: str, *, ch: _CHClient | None = None
) -> PairRow | None:
    """The namespace's decision row of `decision_id`, with its principals; None when no
    decision on entity addresses has that id. One read on `idx_decision`."""
    row = await (ch or _default_client()).query_one(
        BY_DECISION_ID, params={"org": org, "ns": namespace, "id": decision_id}
    )
    return _row(row) if row else None


# Where a page of suggestions continues: the last row's (opened_at, kind, left, right).
ListPosition = tuple[datetime, str, str, str]


async def list_page(
    org: str,
    namespace: str,
    *,
    state: str,
    kind: str | None,
    after: ListPosition | None,
    limit: int,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """At most `limit` of the namespace's suggestion rows in `state` (of `kind` when
    given) past `after`, by when they opened (`list_sql`)."""
    params: dict[str, Any] = {"org": org, "ns": namespace, "state": state, "limit": limit}
    if kind:
        params["kind"] = kind
    if after is not None:
        params |= dict(zip(("a_t", "a_k", "a_l", "a_r"), after, strict=True))
    sql = list_sql(state, kind=bool(kind), after=after is not None)
    return [_row(r) for r in await (ch or _default_client()).query_all(sql, params=params)]


async def counts(
    org: str, namespace: str, *, kind: str | None, ch: _CHClient | None = None
) -> tuple[int, int]:
    """The namespace's open suggestions no decision in force holds, and its dropped ones,
    of `kind` when given: one read."""
    params: dict[str, Any] = {"org": org, "ns": namespace}
    if kind:
        params["kind"] = kind
    row = await (ch or _default_client()).query_one(counts_sql(kind=bool(kind)), params=params)
    return (int(row["open_total"]), int(row["dropped_total"])) if row else (0, 0)


async def open_by_kind(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[tuple[str, int, datetime]]:
    """Each kind with open suggestions no decision in force holds: its count and when
    its oldest opened, oldest first."""
    rows = await (ch or _default_client()).query_all(
        OPEN_BY_KIND, params={"org": org, "ns": namespace}
    )
    return [(str(r["kind"]), int(r["n"]), to_naive_utc(r["oldest"])) for r in rows]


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


async def decisions_among(
    org: str,
    kind: str,
    groups: Sequence[tuple[str, Sequence[str]]],
    *,
    ch: _CHClient | None = None,
) -> list[PairRow]:
    """The unrevoked decisions of the kind between two ends of one of `groups`, each a
    namespace and the addresses whose decisions there are asked, each decision once: one
    read, the ends bound in as many parameters as they need (`ch_params.one_of`), which
    both ends' terms share, in pages of DECISIONS_READ_MAX, each read on from the last
    decision the one before served, so none is cut. The read may also serve a decision
    between the ends of two groups."""
    ends = sorted({e for _, group in groups for e in group})
    if len(ends) < 2:
        return []
    left, bound = ch_params.one_of("left_address", ends, "ends")
    right, _ = ch_params.one_of("right_address", ends, "ends")
    sql = _decisions_among_sql(left, right)
    nss = sorted({namespace for namespace, _ in groups})
    scope = {"org": org, "nss": nss, "kind": kind, "n": DECISIONS_READ_MAX, **bound}
    client = ch or _default_client()
    out: list[PairRow] = []
    last = ("", "", "", "")
    while True:
        dn, dl, dr, dd = last
        rows = await client.query_all(sql, params={**scope, "dn": dn, "dl": dl, "dr": dr, "dd": dd})
        out += map(_row, rows)
        if len(rows) < DECISIONS_READ_MAX:
            return out
        last = (out[-1].namespace, out[-1].left, out[-1].right, out[-1].decision_id)


async def open_suggestion_forms(
    org: str,
    namespaces: Sequence[str],
    kinds: Sequence[str],
    forms: Sequence[str],
    *,
    skip: Sequence[tuple[str, str, str, str]] = (),
    ch: _CHClient | None = None,
) -> set[str]:
    """Those of the addresses `forms` that an open suggestion names in one of
    `namespaces`, leaving out the suggestion rows of the pairs `skip` (namespace, kind,
    left, right): one read per FORMS_READ_MAX forms, or fewer where they outgrow a form
    field, so no form is cut."""
    if not namespaces or not kinds:
        return set()
    client = ch or _default_client()
    scope: dict[str, Any] = {
        "org": org,
        "nss": sorted(set(namespaces)),
        "kinds": sorted(set(kinds)),
    }
    if skip:
        scope["skip"] = sorted(set(skip))
    statement = OPEN_SUGGESTION_FORMS_BUT if skip else OPEN_SUGGESTION_FORMS
    out: set[str] = set()
    for batch in batched(sorted(set(forms)), FORMS_READ_MAX):
        for part in ch_params.chunks(batch):
            rows = await client.query_all(statement, params={**scope, "forms": part})
            out.update(str(r["a"]) for r in rows)
    return out


async def open_after(
    org: str,
    namespace: str,
    after: tuple[str, int],
    n: int,
    *,
    ch: _CHClient | None = None,
) -> list[tuple[PairRow, int]]:
    """At most `n` of the namespace's open suggestions no decision in force holds, past the
    `(kind, hash of the ends)` position `after`, in that order, each with the hash of its
    ends."""
    kind, h = after
    rows = await (ch or _default_client()).query_all(
        OPEN_AFTER, params={"org": org, "ns": namespace, "ak": kind, "ah": h, "n": n}
    )
    return [(_row(r), int(r["pair_hash"])) for r in rows]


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
    """One statement of rows built by this module's builders."""
    if rows:
        await (ch or _default_client()).insert(TABLE, list(rows))


async def read_watermark(org: str, namespace: str, *, ch: _CHClient | None = None) -> Watermark:
    """The namespace's pass watermark, each position read on its own: one absent, or one
    this build cannot read, is its zero, so a bad check position costs a lap of the check
    and no window. A position whose last part is text, an address or key an earlier build
    stored, reads as hash 0, before every row of its version, so the window reads that
    version's rows again rather than skip one. A position holding text where a hash goes,
    or one this build cannot read, marks the row `rewrite`, as does a detail that is no
    JSON object; an absent position does not."""
    row = await (ch or _default_client()).query_one(
        READ_WATERMARK, params={"org": org, "ns": namespace, "key": STATE_KEY}
    )
    try:
        doc: Any = json.loads(str(row["detail"])) if row else {}
    except ValueError:
        doc = None
    rewrite = not isinstance(doc, dict)
    if rewrite:
        doc = {}
    zero = Watermark()

    def read(name: str, parse: Callable[..., Any], default: Any) -> Any:
        nonlocal rewrite
        if name not in doc:
            return default
        parts = doc[name]
        try:
            if not isinstance(parts, list):
                raise TypeError(name)
            position = parse(*parts)
        except (ValueError, TypeError):
            rewrite = True
            return default
        # an address or key in the hash's place reads as hash 0 and differs
        rewrite = rewrite or list(position) != parts
        return position

    return Watermark(
        read("links", lambda v, h: (int(v), _hash(h)), zero.links),
        read("records", lambda v, kind, h: (int(v), str(kind), _hash(h)), zero.records),
        read("recheck", lambda kind, h: (str(kind), _hash(h)), zero.recheck),
        rewrite,
    )


def _hash(value: object) -> int:
    """A position's hash as stored; 0 for an address or key an earlier build stored there
    as text."""
    if isinstance(value, str):
        return 0
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    raise TypeError("a position's hash")


async def write_watermark(
    org: str, namespace: str, w: Watermark, *, ch: _CHClient | None = None
) -> None:
    """A new version of the namespace's watermark row."""
    detail = json.dumps(
        {"links": w.links, "records": w.records, "recheck": w.recheck}, separators=(",", ":")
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
