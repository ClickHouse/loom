"""Repository for loom.skills: one row per act on a namespace's skill
(schemas/migrations/128_skills.sql).

The rows record acts, never a state: `server.identity.domain.skill_state.fold` reads
them. No statement here filters, counts or orders by a rule of the fold:
`last_acts_but` takes from its caller the acts it answers every row of and the acts
it leaves out, and answers the rest at each skill's highest `seq`; `first_acts` takes
the act it dates; `origins` takes the rows it reads by name and `seq`. None but `body`
selects `content` or `files`.
`remove_below` is the one statement that removes rows: its caller names them, and it
is a mutation nobody waits for.

A read whose answer is folded reads the acts of each skill by the namespace names alone
and answers only the skills whose every act the request's label scope admits: a fold over
the acts left after a hidden `publish` or `delete` would serve the revision before it. A
read of every act tests them after the read (`_readable`); `last_acts_but`, which reads a
few acts of each skill, leaves out in its statement each skill with an act the condition
hides. Both name a label column only while the condition reads one
(`LabelScope.reads_labels`), so under a scope with nothing to leave out no statement does.
A read of the rows a fold named (`origins`, `contents`, `body`) and `first_acts` take the
condition on each row. A write's reads (`held_namespace_acts`, `held_skill_acts`) read
every act, so the act it writes follows the last one stored.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core import ch as clickhouse
from server.core import label_scope, request_work
from server.core.ch_names import split_table
from server.core.repo_base import _CHClient, _default_client, query_all_sliced

# What a listing folds and answers: the fold's four columns, the frontmatter values a
# row carries, and who wrote it and when.
_LIST_COLUMNS = (
    "namespace, name, seq, act, revision, content_sha256, description, listed, "
    "actor, source_class, at"
)
# What a session's listing folds and prints: the fold's four columns and the two
# frontmatter values a line is made of.
_LINE_COLUMNS = "namespace, name, seq, act, revision, content_sha256, description, listed"
# One skill's rows as a read of it answers them.
_SKILL_COLUMNS = (
    "seq, act, revision, content_sha256, description, listed, op_names, contributors, "
    "note, origin, actor, source_class, at"
)


async def insert_rows(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write the acts of one call in one insert, committed before it returns: the next
    read must see them, and no read sees one of them without the others."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.skills",
        rows,
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def approvals(
    org: str, namespace: str, name: str, revision: int, sha: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """One approval per person, with administrator approvals first."""
    ch = ch or _default_client()
    with clickhouse.decision_reads():
        rows: list[dict[str, Any]] = await ch.query_all(
            "SELECT actor, admin, at FROM loom.skill_reviews "
            "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
            "AND revision = {rev:UInt32} AND content_sha256 = {sha:String} "
            "ORDER BY admin DESC, at, actor LIMIT 1 BY actor LIMIT 100",
            params={"org": org, "ns": namespace, "name": name, "rev": revision, "sha": sha},
        )
    return rows


async def insert_approval(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    ch = ch or _default_client()
    await ch.insert(
        "loom.skill_reviews", [row], settings={"async_insert": 0, "wait_for_async_insert": 1}
    )


async def namespace_acts(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every act on every skill of `namespaces`, without text, by namespace, name and
    `seq`; none of a skill an act of which the request's label scope hides."""
    if not namespaces:
        return []
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = await label_scope.scope(org, namespaces)
    sql = (
        f"SELECT {_LIST_COLUMNS}/*label_columns*/ FROM loom.skills "
        "WHERE org = {org:String} AND /*key*/ ORDER BY namespace, name, seq"
    )
    rows: list[dict[str, Any]] = await ch.query_all(
        label_scope.fill(sql, label, params), params=params
    )
    return _readable(rows, label)


def _keys(label: label_scope.LabelScope, *keys: str) -> str:
    """The key columns `_readable` reads beside the label columns (`/*label_columns*/`),
    for a statement's select list: `keys`, those of `namespace` and `name` the statement
    does not select already, each after a comma; none while `label` reads no label column,
    as the label columns then render none."""
    return "".join(f", {k}" for k in keys) if label.reads_labels else ""


def _readable(rows: list[dict[str, Any]], label: label_scope.LabelScope) -> list[dict[str, Any]]:
    """`rows`, every act read of some skills, less those of each skill an act of which
    `label` hides: such a skill reads as missing to the request, as one whose newest
    version is hidden does. A scope that reads no label column hides none."""
    if not label.reads_labels:
        return rows
    hidden = {(r["namespace"], r["name"]) for r in rows if not label_scope.admits(r, label)}
    return [r for r in rows if (r["namespace"], r["name"]) not in hidden] if hidden else rows


async def held_namespace_acts(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every act on every skill of one namespace, as a write decides on them: without
    text, by name and `seq`."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {_LIST_COLUMNS} FROM loom.skills "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "ORDER BY name, seq",
        params={"org": org, "ns": namespace},
    )
    return rows


async def usage_acts(
    org: str, namespace: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every act on every skill of one namespace, as a usage report folds it: what a
    listing reads, and the operation names each row stored. Without text, by name and
    `seq`; none of a skill an act of which the request's label scope hides."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org}
    label = await label_scope.scope(org, [namespace])
    sql = (
        f"SELECT {_LIST_COLUMNS}, op_names/*label_columns*/ FROM loom.skills "
        "WHERE org = {org:String} AND /*key*/ ORDER BY name, seq"
    )
    rows: list[dict[str, Any]] = await ch.query_all(
        label_scope.fill(sql, label, params), params=params
    )
    return _readable(rows, label)


async def origins(
    org: str, namespace: str, pairs: Sequence[tuple[str, int]], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The `origin` of the rows of one namespace that `pairs` names, each by its
    skill's name and its `seq`: a read by the table's whole key, a row a pair, of the
    rows the request's label scope admits. Its caller takes each pair from a fold, so a
    row removed since is not answered."""
    if not pairs:
        return []
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "pairs": [tuple(pair) for pair in pairs]}
    names = await label_scope.where(params, org=org, targets=[namespace])
    rows: list[dict[str, Any]] = await ch.query_all(
        "SELECT name, seq, origin FROM loom.skills "
        f"WHERE org = {{org:String}} AND {names} "
        "AND (name, seq) IN {pairs:Array(Tuple(String, UInt32))}",
        params=params,
    )
    return rows


async def last_acts_but(
    org: str,
    namespaces: list[str],
    skipped: Sequence[str],
    *,
    every: Sequence[str],
    names: Sequence[str] | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Of the acts on each skill of `namespaces`: every row whose act is one of `every`,
    and of the rows whose act is none of `skipped`, every row at the skill's highest
    `seq`. With `names`, of the skills of those names alone. Without text, author or
    time, by namespace, name and `seq`. The answer holds a row or a few for each skill
    and one for each row of `every`, however many revisions the skill has. Each
    namespace, and each name under it, is a prefix of the table's key, so the read
    touches the rows of `namespaces` alone, and with `names` those of the named skills.
    A row written while the statement runs can leave a skill without the rows of its
    highest `seq` in this one answer, never with an older row in their place. A skill
    an act of which the request's label scope hides, answered or not, is left out."""
    if not namespaces:
        return []
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "skipped": list(skipped), "every": list(every)}
    # Every level reads the acts by the namespace names: a skill's highest `seq` is that
    # of all its acts.
    label = await label_scope.scope(org, namespaces)
    scope = "org = {org:String} AND " + label_scope.key_sql(label, params)
    if names is not None:
        scope += " AND name IN {names:Array(String)}"
        params["names"] = list(names)
    hidden = ""
    if label.reads_labels:
        # The names read an act the condition leaves out: the skills that hold one are
        # left out whichever act it is, as the reads that fold every act leave them out
        # (`_readable`).
        hidden = (
            " AND (namespace, name) NOT IN (SELECT namespace, name FROM loom.skills "
            f"WHERE {scope} AND NOT {label_scope.namespaces_sql(label, params)})"
        )
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {_LINE_COLUMNS} FROM loom.skills WHERE {scope}{hidden} "
        "AND (act IN {every:Array(String)} OR (act NOT IN {skipped:Array(String)} "
        "AND (namespace, name, seq) IN ("
        f"SELECT namespace, name, max(seq) FROM loom.skills WHERE {scope} "
        "AND act NOT IN {skipped:Array(String)} GROUP BY namespace, name))) "
        "ORDER BY namespace, name, seq",
        params=params,
    )
    return rows


async def first_acts(
    org: str, namespace: str, act: str, *, ch: _CHClient | None = None
) -> tuple[datetime | None, datetime | None]:
    """When the oldest stored act on any skill of the namespace was recorded, and when
    the oldest of the acts named `act` was; None where there is none. No text is
    read. The statement tests the label condition on each act of the namespace's range,
    so the request's store figures are held back by the scope first
    (`request_work.withhold_store_parts_under`)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "act": act}
    await request_work.withhold_store_parts_under(org, await label_scope.scope(org, [namespace]))
    names = await label_scope.where(params, org=org, targets=[namespace])
    row: dict[str, Any] | None = await ch.query_one(
        "SELECT minOrNull(at) AS first, minOrNullIf(at, act = {act:String}) AS first_of_act "
        f"FROM loom.skills WHERE org = {{org:String}} AND {names}",
        params=params,
    )
    if row is None:
        return None, None
    return row["first"], row["first_of_act"]


async def skill_acts(
    org: str, namespace: str, name: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every act on one skill, without its text, by `seq`; none when the request's label
    scope hides one of them."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "name": name}
    label = await label_scope.scope(org, [namespace])
    sql = (
        f"SELECT {_SKILL_COLUMNS}{_keys(label, 'namespace', 'name')}/*label_columns*/ "
        "FROM loom.skills WHERE org = {org:String} AND /*key*/ AND name = {name:String} "
        "ORDER BY seq"
    )
    rows: list[dict[str, Any]] = await ch.query_all(
        label_scope.fill(sql, label, params), params=params
    )
    return _readable(rows, label)


async def held_skill_acts(
    org: str, namespace: str, name: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every act on one skill, as a write decides on them: without its text, by `seq`."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {_SKILL_COLUMNS} FROM loom.skills "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
        "ORDER BY seq",
        params={"org": org, "ns": namespace, "name": name},
    )
    return rows


async def acts_of(
    org: str, namespace: str, names: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Every act on each of `names`, without its text, by `seq`: one statement for
    them all. A name with no act is absent, and so is one an act of which the request's
    label scope hides."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "names": list(names)}
    label = await label_scope.scope(org, [namespace])
    sql = (
        f"SELECT name, {_SKILL_COLUMNS}{_keys(label, 'namespace')}/*label_columns*/ "
        "FROM loom.skills WHERE org = {org:String} AND /*key*/ "
        "AND name IN {names:Array(String)} ORDER BY name, seq"
    )
    rows = await query_all_sliced(ch, label_scope.fill(sql, label, params), params, "names")
    out: dict[str, list[dict[str, Any]]] = {}
    for row in _readable(rows, label):
        out.setdefault(str(row["name"]), []).append(row)
    return out


async def contents(
    org: str,
    namespace: str,
    revisions: Sequence[tuple[str, int, int, str]],
    *,
    ch: _CHClient | None = None,
) -> dict[tuple[str, int], str]:
    """The `SKILL.md` text of each of `revisions`, a (name, seq, revision number,
    content hash) the fold named as a `save` row, by name and revision number: one
    statement for them all. A revision no row holds is absent."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "revisions": [tuple(r) for r in revisions]}
    names = await label_scope.where(params, org=org, targets=[namespace])
    rows = await query_all_sliced(
        ch,
        "SELECT name, revision, content FROM loom.skills "
        f"WHERE org = {{org:String}} AND {names} "
        "AND (name, seq, revision, content_sha256) "
        "IN {revisions:Array(Tuple(String, UInt32, UInt32, String))} "
        "LIMIT 1 BY name, revision",
        params,
        "revisions",
    )
    return {(str(r["name"]), int(r["revision"])): str(r["content"]) for r in rows}


async def body(
    org: str,
    namespace: str,
    name: str,
    seq: int,
    revision: int,
    content_sha256: str,
    *,
    ch: _CHClient | None = None,
) -> dict[str, Any] | None:
    """The text of one revision, `SKILL.md` and the files beside it, from the row the
    fold named as its `save` row: the one at `seq` that holds both the number and the
    hash. None when no row does."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "name": name,
        "seq": seq,
        "rev": revision,
        "sha": content_sha256,
    }
    names = await label_scope.where(params, org=org, targets=[namespace])
    row: dict[str, Any] | None = await ch.query_one(
        "SELECT content, files FROM loom.skills "
        f"WHERE org = {{org:String}} AND {names} AND name = {{name:String}} "
        "AND seq = {seq:UInt32} AND revision = {rev:UInt32} AND content_sha256 = {sha:String} "
        "LIMIT 1",
        params=params,
    )
    return row


def _removal_tag(org: str, namespace: str, name: str, seq: int, revision: int) -> str:
    """Names one removal's command in `system.mutations`, so a repeat of the call finds
    it there instead of starting a second one."""
    key = json.dumps([org, namespace, name, seq, revision])
    return "skill_delete:" + hashlib.sha256(key.encode()).hexdigest()[:32]


async def removal_unfinished(
    org: str,
    namespace: str,
    name: str,
    seq: int,
    *,
    revision: int = 0,
    ch: _CHClient | None = None,
) -> bool:
    """Whether the removal `remove_below` starts for these arguments is on the table
    and not done."""
    ch = ch or _default_client()
    db, table = split_table("loom.skills")
    row: dict[str, Any] | None = await ch.query_one(
        "SELECT count() AS n FROM system.mutations "
        "WHERE database = {db:String} AND table = {t:String} AND is_done = 0 "
        "AND position(command, {tag:String}) > 0",
        params={"db": db, "t": table, "tag": _removal_tag(org, namespace, name, seq, revision)},
    )
    return bool(row and int(row["n"]))


async def remove_below(
    org: str,
    namespace: str,
    name: str,
    seq: int,
    *,
    revision: int = 0,
    acts: Sequence[str] = (),
    ch: _CHClient | None = None,
) -> None:
    """Start removing the rows of one skill below `seq`: every one of them, or with
    `revision` only that revision's rows whose act is in `acts`. Not waited for: the
    statement returns once the mutation is queued, and the rows leave each part that
    holds one when ClickHouse rewrites it. The command carries `_removal_tag`, which
    `removal_unfinished` reads."""
    ch = ch or _default_client()
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "name": name,
        "seq": seq,
        "tag": _removal_tag(org, namespace, name, seq, revision),
    }
    only = ""
    if revision:
        only = "AND revision = {rev:UInt32} AND act IN {acts:Array(String)} "
        params |= {"rev": revision, "acts": list(acts)}
    await clickhouse.mutate_org(
        [org],
        "ALTER TABLE loom.skills DELETE "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
        f"AND seq < {{seq:UInt32}} {only}"
        "AND ({tag:String} = {tag:String}) "
        "SETTINGS mutations_sync = 0",
        params=params,
        client=ch,
    )
