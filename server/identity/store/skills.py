"""Repository for loom.skills: one row per act on a namespace's skill
(schemas/migrations/128_skills.sql).

The rows record acts, never a state: `server.identity.domain.skill_state.fold` reads
them. No statement here filters, counts or orders by a rule of the fold:
`last_acts_but` leaves out the acts its caller names and the rows below each skill's
highest `seq` among the rest, which the fold's choice of the served revision never
reads. None but `body` selects `content` or `files`.
`remove_below` is the one statement that removes rows: its caller names them, and it
is a mutation nobody waits for.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Any

from server.core.ch_names import split_table
from server.core.repo_base import _CHClient, _default_client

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


async def namespace_acts(
    org: str, namespaces: list[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every act on every skill of `namespaces`, without text, by namespace, name and
    `seq`."""
    if not namespaces:
        return []
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {_LIST_COLUMNS} FROM loom.skills "
        "WHERE org = {org:String} AND namespace IN {ns:Array(String)} "
        "ORDER BY namespace, name, seq",
        params={"org": org, "ns": namespaces},
    )
    return rows


async def last_acts_but(
    org: str, namespaces: list[str], skipped: Sequence[str], *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Of the acts on each skill of `namespaces` that are none of `skipped`, every row at
    the skill's highest `seq`, without text, author or time, by namespace and name. The
    answer holds a row or a few for each skill, however many revisions it has. Each
    namespace is a prefix of the table's key, so the read touches the rows of
    `namespaces` alone. A row written while the statement runs can leave a skill
    without its rows in this one answer, never with an older row in their place."""
    if not namespaces:
        return []
    ch = ch or _default_client()
    kept = (
        "org = {org:String} AND namespace IN {ns:Array(String)} "
        "AND act NOT IN {skipped:Array(String)}"
    )
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {_LINE_COLUMNS} FROM loom.skills WHERE {kept} "
        "AND (namespace, name, seq) IN ("
        f"SELECT namespace, name, max(seq) FROM loom.skills WHERE {kept} "
        "GROUP BY namespace, name) "
        "ORDER BY namespace, name, seq",
        params={"org": org, "ns": namespaces, "skipped": list(skipped)},
    )
    return rows


async def skill_acts(
    org: str, namespace: str, name: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every act on one skill, without its text, by `seq`."""
    ch = ch or _default_client()
    rows: list[dict[str, Any]] = await ch.query_all(
        f"SELECT {_SKILL_COLUMNS} FROM loom.skills "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
        "ORDER BY seq",
        params={"org": org, "ns": namespace, "name": name},
    )
    return rows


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
    row: dict[str, Any] | None = await ch.query_one(
        "SELECT content, files FROM loom.skills "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
        "AND seq = {seq:UInt32} AND revision = {rev:UInt32} AND content_sha256 = {sha:String} "
        "LIMIT 1",
        params={
            "org": org,
            "ns": namespace,
            "name": name,
            "seq": seq,
            "rev": revision,
            "sha": content_sha256,
        },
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
    await ch.execute(
        "ALTER TABLE loom.skills DELETE "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
        f"AND seq < {{seq:UInt32}} {only}"
        "AND ({tag:String} = {tag:String}) "
        "SETTINGS mutations_sync = 0",
        params=params,
    )
