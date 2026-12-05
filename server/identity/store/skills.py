"""Repository for loom.skills: one row per act on a namespace's skill
(schemas/migrations/128_skills.sql).

The rows record acts, never a state: `server.identity.domain.skill_state.fold` reads
them. No statement here filters, counts or orders by a rule of the fold, and none but
`body` selects `content` or `files`.
"""

from __future__ import annotations

from typing import Any

from server.core.repo_base import _CHClient, _default_client

# What a listing folds and answers: the fold's four columns, the frontmatter values a
# row carries, and who wrote it and when.
_LIST_COLUMNS = (
    "namespace, name, seq, act, revision, content_sha256, description, listed, "
    "actor, source_class, at"
)
# One skill's rows as a read of it answers them.
_SKILL_COLUMNS = (
    "seq, act, revision, content_sha256, description, listed, op_names, contributors, "
    "note, origin, actor, source_class, at"
)


async def insert_row(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """Write one act, committed before it returns: the next read must see it."""
    ch = ch or _default_client()
    await ch.insert(
        "loom.skills",
        [row],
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
