"""The absorbs begun in this deployment that have not landed (`loom instance absorb`). An
absorb claims the orgs it brings in `loom.move_partitions` before it checks them and
copies a row of them, and until its cutover lands (its `loom.deployment_moves` row as
target reads `moved`) each of its passes deletes those orgs' rows here as its own copies.
A row of one of those orgs that anything else writes here is deleted by its next pass, so
an import into one, an org created or signed up under one's name, a start's row or an org
admin row written for one and another absorb of one refuse, as does an absorb of
`self_signup_org` while auth is off (every call without a token writes in it), and under
the ClickHouse authority a person's first account in one (a sign-up, a first single
sign-on sign-in, a personal namespace) and a security canary round wait
(`org_admins.absorb_brings`); a token of one issued elsewhere is otherwise not refused
(docs/architecture/deployment-moves.md). The absorb's own checks and the server's read
the claims with the one statement below."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from server.core.ch import decision_settings, sequential_reads
from server.core.ch_names import quote
from server.core.errors import OrgExistsError
from server.core.listed_names import quoted_name

# The start of every absorb's record key: `absorb:<source deployment id>:<orgs>`.
ABSORB_PREFIX = "absorb:"
# The row of an absorb's record in `move_partitions` that lists, as JSON in `source_parts`,
# the orgs it claims here: each pass writes it before it checks an org new to it, and
# keeps it to the orgs whose checks passed (`consolidate_ch.ORGS_RECORD`) once they ran.
# Table '' names no table.
ORGS_CLAIM = ("", "claim")
_PARAMS = {"prefix": ABSORB_PREFIX, "t": ORGS_CLAIM[0], "i": ORGS_CLAIM[1]}


@dataclass(frozen=True)
class Unlanded:
    """An absorb begun here and not landed: its record key, the orgs it claims, and the
    source's address as its pass recorded it (no password; '' before a pass wrote it)."""

    key: str
    orgs: tuple[str, ...]
    source: str

    @property
    def deployment(self) -> str:
        return deployment_of(self.key)


def deployment_of(key: str) -> str:
    """The source deployment's id in an absorb's record key."""
    return key.removeprefix(ABSORB_PREFIX).partition(":")[0]


def _statement(database: str) -> str:
    """The absorbs of `database` not landed. `ifNull`: with `join_use_nulls` on, a LEFT
    JOIN reads a missing row's columns as NULL."""
    db = quote(database)
    return (
        "SELECT p.move_id AS move_id, p.source_parts AS orgs, ifNull(m.source, '') AS source "
        f"FROM (SELECT move_id, source_parts FROM {db}.move_partitions FINAL "
        "WHERE startsWith(move_id, {prefix:String}) AND table_name = {t:String} "
        "AND partition_id = {i:String}) AS p "
        f"LEFT JOIN (SELECT move_id, source, state FROM {db}.deployment_moves FINAL "
        "WHERE role = 'target') AS m USING (move_id) "
        "WHERE ifNull(m.state, '') != 'moved'"
    )


def _parsed(key: Any, orgs: Any, source: Any) -> Unlanded:
    return Unlanded(str(key), tuple(str(o) for o in json.loads(str(orgs))), str(source))


def unlanded_in(client: Any, database: str) -> list[Unlanded]:
    """The absorbs of `database` not landed, read through a `clickhouse_connect` client: an
    absorb's checks, run against the database its operator names. Each read sees what
    another replica took (exact on SharedMergeTree and on one server), as an absorb's check
    once its claim is written must see another absorb's claim."""
    settings = {**decision_settings(), "select_sequential_consistency": 1}
    rows = client.query(_statement(database), parameters=_PARAMS, settings=settings)
    return [_parsed(*row) for row in rows.result_rows]


async def begun(ch: Any) -> list[Unlanded]:
    """Every absorb begun here and not landed, read as `unlanded` reads: what
    `deployment.status` lists, and an abandon names."""
    with sequential_reads():
        rows = await ch.query_all(_statement("loom"), params=_PARAMS, settings=decision_settings())
    return sorted(
        (_parsed(r["move_id"], r["orgs"], r["source"]) for r in rows), key=lambda a: a.key
    )


async def unlanded(ch: Any, orgs: list[str]) -> dict[str, tuple[str, str]]:
    """Each of `orgs` an absorb begun here and not landed claims, with the id of the
    deployment it comes from and that deployment's address as the absorb recorded it. Read
    with sequential consistency, so a claim another replica took is seen."""
    if not orgs:
        return {}
    with sequential_reads():
        rows = await ch.query_all(_statement("loom"), params=_PARAMS, settings=decision_settings())
    asked, out = set(orgs), dict[str, tuple[str, str]]()
    for absorb in (_parsed(r["move_id"], r["orgs"], r["source"]) for r in rows):
        for org in set(absorb.orgs) & asked:
            out.setdefault(org, (absorb.deployment, absorb.source))
    return out


async def refuse_unlanded(ch: Any, org: str) -> None:
    """OrgExistsError naming the deployment an absorb begun here and not landed brings `org`
    from: each of its passes deletes the org's rows here as its own copies, and its
    directory row lands last."""
    if absorbed := await unlanded(ch, [org]):
        raise OrgExistsError(
            f"org {quoted_name(org)} exists: an absorb from deployment {absorbed[org][0]} "
            "brings it here and has not landed",
            org,
        )
