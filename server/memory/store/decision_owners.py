"""The open decisions a set of owners holds: one predicate over a decision's memory row and
the statement that counts its rows by owner (docs/architecture/decision-lineage.md, Owners
who left).

An owner is matched by the people tags its person keys ride (`decision:owner:<key>`), never
by a name: two people may share one. A decision is open while its row is active (not
deleted, superseded, rejected or conflicted), inside its time (not expired, nor past its
stated validity) and carries no known outcome, whatever its date and whether a person
confirmed it: the status every review kind reads, so the queue's `owner_inactive` kind
lists each decision the worklist kind counts. No count or listing names a decision stored
in its namespace's derived shadow, since decision.review corrects no decision stored
there. The owner tags are bound in as many parameters as one form field takes
(`ch_params`), so a directory of many people who left fails no read.

Each read says whether it takes `high` decisions (`with_high`, which has no default). A
read that tells a caller a decision's owner left takes none, since it serves no people of
a `high` decision: the worklist kind's count and the review queue's `owner_inactive` kind.
The gauge's count, which names nobody, reads them all, and so does the `owner_unadmitted`
review kind, which judges an owner by its item's list and reads which rows are `high`
(`OwnedRow.high`): it judges the owner of a `high` decision whether or not they left."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import ch_params, label_scope, pg, pg_registry
from server.core.naming import shadow_name_sql
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.decision_filters import not_high_sql
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG, OWNER_TAG
from server.memory.store.reads import CURRENT_ROWS

# not a setting: the orgs one read of the namespace directory takes
ORGS_READ: Final = 100_000
# The settings of the org-wide count, which only the gauge's pass runs (`aged_open`): a
# worker read with no caller keeps the indexes, so it reads under `FINAL` by every index,
# `tags` among them, in exact mode, which keeps each key's newest version whatever the
# index's column. One namespace's count sends none.
_ORG_WIDE_SETTINGS: Final = {
    "use_skip_indexes_if_final": 1,
    "use_skip_indexes_if_final_exact_mode": 1,
}

# Each open row's owner tags joined to the bound (tag, person) pairs, by place (the bound
# namespace, or each namespace of an org-wide read: `count_by_owner`): a row counts once per
# person (`uniqExact` over its sort key), however many of the person's keys it holds, and
# the oldest by said time names the person's entry, ties broken by key then id, with its
# whole writer, since rows of one key from other writers may name other owners, and the
# class that row stores, which its decision is read by. FINAL keeps each row's newest
# version, so a tag a later write replaced matches nothing.
_COUNT: Final = f"""
SELECT /*place*/ AS place, o.person AS person,
       uniqExact(m.namespace, m.agent, m.user_id, m.session_id, m.memory_key) AS open,
       min(m.said) AS oldest_at,
       argMin(m.memory_key, (m.said, m.memory_key, m.memory_id)) AS oldest_key,
       argMin(m.memory_id, (m.said, m.memory_key, m.memory_id)) AS oldest_id,
       argMin(m.agent, (m.said, m.memory_key, m.memory_id)) AS oldest_agent,
       argMin(m.user_id, (m.said, m.memory_key, m.memory_id)) AS oldest_user,
       argMin(m.session_id, (m.said, m.memory_key, m.memory_id)) AS oldest_session,
       argMin(m.source_class, (m.said, m.memory_key, m.memory_id)) AS oldest_class
FROM (
  SELECT namespace, agent, user_id, session_id, memory_key, memory_id, source_class,
         ifNull(valid_at, created_at) AS said,
         arrayJoin(arrayFilter(t -> startsWith(t, '{OWNER_TAG}'), tags)) AS tag
  FROM loom.memory FINAL
  WHERE org = {{org:String}} AND /*label*/ AND /*open*/
) AS m
INNER JOIN (/*owners*/) AS o ON o.tag = m.tag
GROUP BY place, person
ORDER BY oldest_at, person, place"""


def open_owned_sql(
    params: dict[str, Any], owner_tags: Sequence[str] | None, *, with_high: bool
) -> str:
    """The predicate of an open decision row whose tags hold one of `owner_tags`, or with
    None any owner tag: typed `decision`, active and inside its time (`CURRENT_ROWS`),
    with no known outcome (`decision_schema.outcome_open` states the same of an active row
    read), stored under the namespace itself, never its derived shadow, since
    decision.review corrects no decision stored there (`decision_trust.owners_left` leaves
    the same rows out), and not `high` unless `with_high`. Named tags are bound in
    `params` (`ch_params.has_one_of`), and the `tags` bloom index then skips the parts
    that hold none; any owner tag is a prefix match, which no index serves, so that read
    scans the namespace's decision rows."""
    if owner_tags is None:
        held = f"arrayExists(t -> startsWith(t, '{OWNER_TAG}'), tags)"
    else:
        held, bound = ch_params.has_one_of("tags", owner_tags, "owner_tags")
        params |= bound
    held = (
        "memory_type = 'decision' AND tombstoned_at IS NULL AND status = 'active'"
        f" AND {CURRENT_ROWS} AND NOT has(tags, '{OUTCOME_KNOWN_TAG}') AND {held}"
        f" AND NOT {shadow_name_sql('namespace')}"
    )
    return held if with_high else f"{held} AND {not_high_sql()}"


# A row's said time, else its write time, to the millisecond: what the review queue orders,
# windows and pages a decision by (`store.review_queue`), and what the owned rows below are
# paged by, so a read of them that stops at a row bounds the queue's page there.
SAID_AT: Final = "toDateTime64(ifNull(valid_at, created_at), 3, 'UTC')"
# The open owned rows of one mirror, newest said first, each with its owner tags and
# whether it is `high`, after the position the cursor binds when the read continues one.
# `is_high` negates `not_high_sql()`, the term a read that takes no `high` row adds
# (`open_owned_sql`), so the column and that term hold one spelling of a `high` row.
# The label condition alone names the mirror: a reserved name, so no shadow of it is read.
_OWNED_ROWS: Final = f"""
SELECT memory_key, toString(memory_id) AS mid, agent, user_id, session_id, source_class,
       {SAID_AT} AS said, arrayFilter(t -> startsWith(t, '{OWNER_TAG}'), tags) AS owners,
       NOT ({not_high_sql()}) AS is_high
FROM loom.memory FINAL
WHERE org = {{org:String}} AND /*label*/ AND /*open*/ /*after*/
ORDER BY said DESC, memory_key, mid
LIMIT {{limit:UInt32}}"""
_OWNED_AFTER: Final = (
    f"AND ({SAID_AT} < {{ct:DateTime64(3, 'UTC')}} OR ({SAID_AT} = {{ct:DateTime64(3, 'UTC')}}"
    " AND (memory_key > {ck:String}"
    " OR (memory_key = {ck:String} AND toString(memory_id) > {cm:String}))))"
)


class OwnedRow(NamedTuple):
    memory_key: str
    memory_id: str
    writer: tuple[str, str, str]  # (agent, user_id, session_id)
    said: datetime  # its said time, else its write time
    owner_tags: tuple[str, ...]
    source_class: str  # the class its row stores
    high: bool  # its sensitivity is `high`


async def open_owned_rows(
    org: str,
    mirror: str,
    owner_tags: Sequence[str] | None,
    *,
    limit: int,
    with_high: bool,
    after: tuple[datetime, str, str] | None = None,
    ch: _CHClient | None = None,
) -> list[OwnedRow]:
    """The open decision rows of `mirror` whose tags hold one of `owner_tags`, or with None
    any owner tag, newest said first (then by key and id, the review queue's order), after
    the `(said, memory_key, memory_id)` position `after`, at most `limit`, under the
    request's label condition; the `high` ones among them only `with_high`, each named so
    (`OwnedRow.high`). A mirror has a reserved name, so no shadow of it is read and every
    row is the mirror's own. One statement; none for an empty `owner_tags`."""
    if owner_tags is not None and not owner_tags:
        return []
    params: dict[str, Any] = {"org": org, "limit": limit}
    if after is not None:
        params |= {"ct": after[0], "ck": after[1], "cm": after[2]}
    sql = _OWNED_ROWS.replace("/*open*/", open_owned_sql(params, owner_tags, with_high=with_high))
    sql = sql.replace("/*after*/", _OWNED_AFTER if after is not None else "")
    sql = await label_scope.filled(
        sql, params, org=org, targets=[mirror], table="loom.memory", requested=False
    )
    rows = await (ch or _default_client()).query_all(sql, params)
    return [
        OwnedRow(
            str(r["memory_key"]),
            str(r["mid"]),
            (str(r["agent"]), str(r["user_id"]), str(r["session_id"])),
            r["said"],
            tuple(str(t) for t in r["owners"]),
            str(r["source_class"]),
            bool(r["is_high"]),
        )
        for r in rows
    ]


class OwnerCount(NamedTuple):
    namespace: str
    person: int  # the number `owners` gives the person's tags
    open: int
    oldest_at: datetime  # the oldest counted decision's said time, else its write time
    oldest_key: str  # that decision's key and id
    oldest_id: str
    oldest_writer: tuple[str, str, str]  # and its writer's (agent, user_id, session_id)
    oldest_class: str  # the class that decision's row stores


async def count_by_owner(
    org: str,
    namespace: str | None,
    owners: Mapping[str, int],
    *,
    with_high: bool,
    ch: _CHClient | None = None,
) -> list[OwnerCount]:
    """The open decisions of each person among `owners` (an owner tag to the number of the
    person it names, each above 0), oldest first, under the request's label condition: in
    `namespace`, one count per person, or with None one per person and namespace of `org`.
    A `high` decision counts, and can be the oldest a count names, only `with_high`. No
    row of a derived shadow counts (`open_owned_sql`). One statement; none for no
    owners."""
    if not owners:
        return []
    params: dict[str, Any] = {"org": org}
    if namespace is None:
        place = "m.namespace"
    else:
        params["place"] = namespace
        place = "{place:String}"
    tags = sorted(owners)
    pairs = ch_params.bound_rows(
        params, "owners", ("tag", "person"), ("String", "UInt32"), [(t, owners[t]) for t in tags]
    )
    sql = await label_scope.filled(
        _COUNT.replace("/*place*/", place)
        .replace("/*open*/", open_owned_sql(params, tags, with_high=with_high))
        .replace("/*owners*/", pairs),
        params,
        org=org,
        targets=None if namespace is None else [namespace],
        table="loom.memory",
        requested=False,
    )
    settings = _ORG_WIDE_SETTINGS if namespace is None else None
    rows = await (ch or _default_client()).query_all(sql, params, settings=settings)
    return [
        OwnerCount(
            str(r["place"]),
            int(r["person"]),
            int(r["open"]),
            r["oldest_at"],
            str(r["oldest_key"]),
            str(r["oldest_id"]),
            (str(r["oldest_agent"]), str(r["oldest_user"]), str(r["oldest_session"])),
            str(r["oldest_class"]),
        )
        for r in rows
    ]


async def directory_orgs(*, ch: _CHClient | None = None) -> list[str]:
    """Every org of the namespace directory, in order, whatever its state: each org an
    account of a person who left can key decisions in. At most ORGS_READ under
    ClickHouse; under Postgres, every org of the registry head."""
    if pg.enabled():
        return await pg_registry.orgs()
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT org FROM loom.namespaces ORDER BY org LIMIT {n:UInt32}",
        {"n": ORGS_READ},
    )
    return [str(r["org"]) for r in rows]
