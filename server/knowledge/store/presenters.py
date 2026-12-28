"""The statements on `loom.knowledge_source_presenters`: one row per (org, source id,
person), replaced by a higher version, of each person who presents their own connected
account to an observed source (docs/architecture/document-sources.md, Observed access).

`presenter_row` builds every column of a row, the one builder a write goes through. A
read takes a person's own rows (`own_rows`), or counts the people who present to one
source (`joined_count`); both decide what a person may do, so they run as decision reads
with sequential consistency, which finds a row a write committed a moment ago on another
replica. A source's rows leave with it (`delete_of_source`)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from server.core.ch import decision_reads, mutate_org, own_write_reads, query_tag
from server.core.ch_writes import committed_insert_settings
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.observed import JOINED_STATES, FirstListingState, PresenterState

TABLE: Final = "loom.knowledge_source_presenters"
# What `last_complete_listing_at` holds before a presenter's first complete listing.
NEVER: Final = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class PresenterRow:
    """Every column of a presenter row but the identity tuple's agent, user and session,
    which `_columns` fills. `namespace` is the source's, `person` the person's login
    handle."""

    org: str
    namespace: str
    source_id: str
    person: str
    connection_id: str
    consented_at: datetime
    notice_version: int
    state: str
    version: int
    single_presenter_opt_in: bool = False
    opt_in_spaces: tuple[str, ...] = field(default_factory=tuple)
    first_listing_state: str = FirstListingState.IN_PROGRESS
    complete_pass: str = ""
    last_complete_listing_at: datetime = NEVER
    listing_failed_at: datetime | None = None


def presenter_row(
    org: str,
    namespace: str,
    source_id: str,
    person: str,
    *,
    connection_id: str,
    consented_at: datetime,
    notice_version: int,
    version: int,
    state: str = PresenterState.PRESENTING,
    single_presenter_opt_in: bool = False,
    opt_in_spaces: Sequence[str] = (),
) -> PresenterRow:
    """A presenter row of `person` on the source, as a present writes it: no listing yet
    (`first_listing_state` in progress, never listed), its opt-in spaces sorted without
    repeats."""
    return PresenterRow(
        org=org,
        namespace=namespace,
        source_id=source_id,
        person=person,
        connection_id=connection_id,
        consented_at=consented_at,
        notice_version=notice_version,
        state=str(state),
        version=version,
        single_presenter_opt_in=single_presenter_opt_in,
        opt_in_spaces=tuple(sorted(set(opt_in_spaces))),
    )


def _columns(row: PresenterRow) -> dict[str, Any]:
    """Every column of the table for `row`; `user_id` names its person, as the identity
    tuple does, and no agent or session writes one."""
    values = asdict(row)
    values["opt_in_spaces"] = list(row.opt_in_spaces)
    values["single_presenter_opt_in"] = int(row.single_presenter_opt_in)
    values["state"] = str(row.state)
    values["first_listing_state"] = str(row.first_listing_state)
    return {**values, "agent": "-", "user_id": row.person, "session_id": "-"}


async def write(rows: Sequence[PresenterRow], *, ch: _CHClient | None = None) -> None:
    """Store `rows`, committed before this returns, so the next read on any replica finds
    them."""
    if not rows:
        return
    await (ch or _default_client()).insert(
        TABLE, [_columns(r) for r in rows], settings=committed_insert_settings()
    )


_SELECTED: Final = (
    "namespace, source_id, person, connection_id, consented_at, notice_version, state, "
    "version, single_presenter_opt_in, opt_in_spaces, first_listing_state, complete_pass, "
    "last_complete_listing_at, listing_failed_at"
)


def _row(org: str, r: dict[str, Any]) -> PresenterRow:
    return PresenterRow(
        org=org,
        namespace=str(r["namespace"]),
        source_id=str(r["source_id"]),
        person=str(r["person"]),
        connection_id=str(r["connection_id"]),
        consented_at=r["consented_at"],
        notice_version=int(r["notice_version"]),
        state=str(r["state"]),
        version=int(r["version"]),
        single_presenter_opt_in=bool(r["single_presenter_opt_in"]),
        opt_in_spaces=tuple(r["opt_in_spaces"] or ()),
        first_listing_state=str(r["first_listing_state"]),
        complete_pass=str(r["complete_pass"]),
        last_complete_listing_at=r["last_complete_listing_at"],
        listing_failed_at=r["listing_failed_at"],
    )


async def own_rows(
    org: str,
    source_ids: Collection[str],
    persons: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, PresenterRow]:
    """The latest row of each of `source_ids` that one of `persons` holds, by source id:
    a person's own rows, read on the sort key. None of either reads nothing."""
    if not source_ids or not persons:
        return {}
    with query_tag("knowledge.presenters.own"), decision_reads(), own_write_reads():
        found = await (ch or _default_client()).query_all(
            f"SELECT {_SELECTED} FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND source_id IN {ids:Array(String)} AND person IN {persons:Array(String)} "
            "ORDER BY source_id, version DESC LIMIT 1 BY source_id",
            params={"org": org, "ids": sorted(source_ids), "persons": sorted(persons)},
        )
    return {str(r["source_id"]): _row(org, r) for r in found}


async def joined_count(
    org: str, source_id: str, *, besides: str, ch: _CHClient | None = None
) -> int:
    """How many people other than `besides` present to the source: rows in one of
    `JOINED_STATES`, read on the sort key's prefix."""
    with query_tag("knowledge.presenters.count"), decision_reads(), own_write_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT count() AS n FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND source_id = {id:String} AND person != {besides:String} "
            "AND state IN {joined:Array(String)}",
            params={
                "org": org,
                "id": source_id,
                "besides": besides,
                "joined": sorted(str(s) for s in JOINED_STATES),
            },
        )
    return int(row["n"]) if row else 0


async def delete_of_source(org: str, source_id: str, *, ch: _CHClient | None = None) -> None:
    """Delete every version of the source's presenter rows: who presented to it, their
    connection ids and listing times leave with the source. A lightweight delete on the
    sort key's prefix, applied on every replica before this returns."""
    await mutate_org(
        [org],
        f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND source_id = {{id:String}}",
        params={"org": org, "id": source_id},
        settings={"lightweight_deletes_sync": 2},
        client=ch or _default_client(),
    )


__all__ = [
    "NEVER",
    "TABLE",
    "PresenterRow",
    "delete_of_source",
    "joined_count",
    "own_rows",
    "presenter_row",
    "write",
]
