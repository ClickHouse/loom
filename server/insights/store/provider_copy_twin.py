"""The twin of a vector copy (`COPY_TWINS`): each page of the copied table's rebuild
writes the copy rows of its new vectors into the copy's staging target, and the copy's
verification counts them against the copied table's staged vectors, a row whose vector
the page then emptied among them.

A copy row is one of `loom.chunk_ivf`'s rows of the fresh tier: `set_id`, `cid` and
`band` 0, every other column the chunk row's own but a column the chunk does not carry
(the partition key), which takes the live table's default expression of it. A derived
shadow's chunks take none (`vector_copy.holds`). A copy row takes its chunk row's
ordinal, so a page written again replaces its rows under FINAL.
"""

from uuid import UUID

from server.core import naming
from server.core.repo_base import _CHClient, _default_client
from server.insights.domain.provider_rebuild import COPY_TWINS
from server.insights.store.provider_staging import (
    _ORDINAL,
    SourceSchema,
    StagingNames,
    _identifier,
    _owned_snapshot,
    completion_marker,
)
from server.insights.store.provider_target import _identity, _target, target_marker

# The columns that place a copy row in the fresh tier.
_FRESH_TIER = ("set_id", "cid", "band")
# A chunk row of the copied table's target that has a copy row: it carries a vector,
# and its namespace is not a derived shadow.
_COPIED = (
    f"embedding_dim > 0 AND length(embedding) = embedding_dim AND NOT {naming.shadow_name_sql()}"
)
# The same row once its page wrote it again without the vector its copy row holds
# (`provider_rebuild_page`): its width stays the vector's. A row the rebuild left without
# a vector has none.
_COUNTED = f"embedding_dim > 0 AND NOT {naming.shadow_name_sql()}"

_DEFAULTS = (
    "SELECT name, default_expression FROM system.columns "
    "WHERE database = currentDatabase() AND table = {table:String} AND default_kind = 'DEFAULT'"
)

COPY_TWIN_SHORT = (
    "the {copy} twin holds {copies} rows for {vectors} chunk vectors: the rebuild has not "
    "finished writing the copy"
)


async def _owned(
    names: StagingNames,
    schema: SourceSchema,
    snapshot_uuid: UUID,
    target_uuid: UUID,
    fingerprint: str,
    client: _CHClient,
) -> None:
    """Refuse unless `names` is a copy's twin whose completed snapshot and target are the
    plan's own."""
    if names.table not in COPY_TWINS:
        raise ValueError("Only a vector copy's twin is filled from another table's rows")
    source = await _owned_snapshot(names, schema.table_uuid, client)
    if UUID(str(source["uuid"])) != snapshot_uuid or source["comment"] != completion_marker(
        names, schema
    ):
        raise ValueError("A copy twin requires its completed snapshot")
    marker = target_marker(names, snapshot_uuid, fingerprint)
    if _identity(await _target(names, client), marker) != target_uuid:
        raise ValueError("The copy twin's target identity changed")


async def copy_columns(
    names: StagingNames, schema: SourceSchema, copied: tuple[str, ...], client: _CHClient
) -> list[tuple[str, str]]:
    """Each column of the copy's twin with the expression over a row of the copied table's
    target that fills it. A column the copied rows do not carry and the live table gives
    no default refuses."""
    defaults = {
        str(r["name"]): str(r["default_expression"])
        for r in await client.query_all(_DEFAULTS, {"table": names.table})
    }
    out = []
    for column in schema.columns:
        if column in _FRESH_TIER:
            expression = "0"
        elif column in copied:
            expression = _identifier(column)
        elif column in defaults:
            expression = defaults[column]
        else:
            raise ValueError(f"The copy twin's column {column} has no source in the copied rows")
        out.append((column, expression))
    return out


async def write_copy_page(
    names: StagingNames,
    schema: SourceSchema,
    snapshot_uuid: UUID,
    target_uuid: UUID,
    fingerprint: str,
    copied: tuple[str, ...],
    *,
    after: int,
    rows: int,
    ch: _CHClient | None = None,
) -> None:
    """Write the copy rows of the copied table's target rows at ordinals `after` + 1 to
    `after` + `rows`, which their page has just written. `copied` is that table's
    columns."""
    if type(after) is not int or after < 0 or not 1 <= rows <= 512:
        raise ValueError("Invalid copy page bounds")
    client = ch or _default_client()
    await _owned(names, schema, snapshot_uuid, target_uuid, fingerprint, client)
    columns = await copy_columns(names, schema, copied, client)
    source = StagingNames(names.job_id, COPY_TWINS[names.table])
    listed = ", ".join(_identifier(c) for c in (_ORDINAL, *(c for c, _ in columns)))
    selected = ", ".join([_identifier(_ORDINAL), *(f"{e} AS {_identifier(c)}" for c, e in columns)])
    await client.execute(
        f"INSERT INTO loom.{names.target} ({listed}) SELECT {selected} "
        f"FROM loom.{source.target} FINAL "
        f"WHERE {_ORDINAL} > {{after:UInt64}} AND {_ORDINAL} <= {{last:UInt64}} AND {_COPIED} "
        "SETTINGS async_insert = 0",
        {"after": after, "last": after + rows},
    )


async def verify_copy_twin(
    names: StagingNames,
    schema: SourceSchema,
    snapshot_uuid: UUID,
    target_uuid: UUID,
    fingerprint: str,
    *,
    ch: _CHClient | None = None,
) -> int:
    """The copy twin's rows, once it holds one for each vector the copied table's target
    holds; refuses (`COPY_TWIN_SHORT`) otherwise, as for a row still waiting for its
    vector. A rebuild whose pages a build that wrote no copy rows staged is refused here,
    and is discarded and saved again."""
    client = ch or _default_client()
    await _owned(names, schema, snapshot_uuid, target_uuid, fingerprint, client)
    source = StagingNames(names.job_id, COPY_TWINS[names.table])
    row = await client.query_one(
        f"SELECT (SELECT count() FROM loom.{source.target} FINAL WHERE {_COUNTED}) AS vectors, "
        f"(SELECT count() FROM loom.{names.target} FINAL) AS copies"
    )
    if row is None or any(type(row.get(k)) is not int for k in ("vectors", "copies")):
        raise ValueError("The copy twin's count is incomplete or unknown")
    if row["vectors"] != row["copies"]:
        raise ValueError(
            COPY_TWIN_SHORT.format(copy=names.table, copies=row["copies"], vectors=row["vectors"])
        )
    return int(row["copies"])
