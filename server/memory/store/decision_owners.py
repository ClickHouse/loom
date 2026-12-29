"""The open decisions a set of owners holds: one predicate over a decision's memory row and
the statement that counts its rows by owner (docs/architecture/decision-lineage.md, Owners
who left).

An owner is matched by the people tags its person keys ride (`decision:owner:<key>`), never
by a name: two people may share one. A decision is open while its row is active (not
deleted, superseded, rejected or conflicted), inside its time (not expired, nor past its
stated validity) and carries no known outcome, whatever its date and whether a person
confirmed it: the status every review kind reads, so the queue lists each decision counted
here. The owner tags are bound in as many parameters as one form field takes
(`ch_params`), so a directory of many people who left fails no read."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, NamedTuple

from server.core import ch_params, label_scope, pg, pg_registry
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.decision_schema import OUTCOME_KNOWN_TAG, OWNER_TAG
from server.memory.store.reads import CURRENT_ROWS

# not a setting: the orgs one read of the namespace directory takes
ORGS_READ: Final = 100_000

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


def open_owned_sql(params: dict[str, Any], owner_tags: Sequence[str]) -> str:
    """The predicate of an open decision row whose tags hold one of `owner_tags`: typed
    `decision`, active and inside its time (`CURRENT_ROWS`), with no known outcome
    (`decision_schema.outcome_open` states the same of an active row read). The tags are
    bound in `params` (`ch_params.has_one_of`), and the `tags` bloom index skips the parts
    that hold none."""
    held, bound = ch_params.has_one_of("tags", owner_tags, "owner_tags")
    params |= bound
    return (
        "memory_type = 'decision' AND tombstoned_at IS NULL AND status = 'active'"
        f" AND {CURRENT_ROWS} AND NOT has(tags, '{OUTCOME_KNOWN_TAG}') AND {held}"
    )


class OwnerCount(NamedTuple):
    namespace: str  # one namespace's read counts its shadow's rows in it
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
    ch: _CHClient | None = None,
) -> list[OwnerCount]:
    """The open decisions of each person among `owners` (an owner tag to the number of the
    person it names, each above 0), oldest first, under the request's label condition: in
    `namespace`, one count per person, or with None one per person and namespace of `org`.
    One namespace's condition also lets in the rows of its derived shadow the request
    reads, which count in the namespace's; an org-wide one reads no shadow. One statement;
    none for no owners."""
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
        .replace("/*open*/", open_owned_sql(params, tags))
        .replace("/*owners*/", pairs),
        params,
        org=org,
        targets=None if namespace is None else [namespace],
    )
    rows = await (ch or _default_client()).query_all(sql, params)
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
