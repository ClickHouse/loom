"""What the two copy commands share: `loom authority migrate`'s pre-copy
(`server/cli/authority_mover.py`) and `loom cell move`'s copy between cells
(`server/cli/cell_move_copy.py`). Each records a copy unit with its ClickHouse fingerprint
in the current form (`FORM`) and the part set of its partition, reads every fingerprint and
copy of a pass on one ClickHouse server (`ServerPin`), and reads a partition again only once
its part set changed or a record in it is not in the current form."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core.cell_ch import WHOLE_SETTINGS


class Refused(Exception):
    """A precondition does not hold: the command writes nothing more and says why."""


# The fingerprint's form, which prefixes each recorded one: a partition holding one in
# another form is read again even when its part set did not change.
FORM = "f1"
# A recorded fingerprint not yet verified: written with the copy, made the fingerprint
# once the copy verifies. Its partitions are read again and its scope counts as changed
# until then, so a copy cut short or failing verification is copied again.
PENDING = "pending:"
# A pass's reads: its thread cap; on a replicated table, the inserts written with a
# quorum (on SharedMergeTree, every committed insert); and FINAL folding a key's rows
# across partitions, as a delete and a later write of the key put its heads in two
# months. The server pin keeps every read of a pass on one server.
READ_SETTINGS = (
    "max_threads = {threads:UInt32}, select_sequential_consistency = 1, "
    f"do_not_merge_across_partitions_select_final = 0, {WHOLE_SETTINGS}"
)
# Each row a pass read selects, 0 on the row naming the server when there is none
# (`pinned_read`); not a constant ClickHouse could carry through the outer join.
MOVER_ROW = "materialize(1) AS mover_row"


class ServerPin:
    """The ClickHouse server a pass reads from. Each read names its server
    (`hostName()`), and a pass whose reads land on two servers refuses: a fingerprint
    read on one replica and a copy read on another that lags it would record a write the
    copy never read."""

    def __init__(self) -> None:
        self.host: str | None = None

    def check(self, host: Any) -> None:
        host = str(host)
        if self.host is None:
            self.host = host
        elif host != self.host:
            raise Refused(
                f"the mover's reads reached two ClickHouse servers ({self.host}, {host}): "
                "point LOOM_CH_HOST at one server of the cluster"
            )


async def pinned_read(
    ch: Any,
    pin: ServerPin,
    sql: str,
    order: str,
    params: Mapping[str, Any],
    settings: str = READ_SETTINGS,
) -> list[dict[str, Any]]:
    """The rows of `sql`, a read selecting `MOVER_ROW`, in `order`, on the pass's server.
    Joined to a row naming the server, the read answers that row alone when `sql` finds none
    (`mover_row` 0), so an empty answer names its server too: a lagging replica lacking a
    unit's rows answers that way. The join holds the server's row in memory, not the page,
    and is `ALL` whatever the session's `join_default_strictness` (`ANY` would keep one row
    of the page)."""
    answer = await ch.query_all(
        f"SELECT * FROM ({sql}) AS mover_read ALL RIGHT JOIN "
        "(SELECT hostName() AS mover_host) AS mover_server ON true "
        f"ORDER BY {order} SETTINGS {settings}",
        params=params,
    )
    pin.check(answer[0]["mover_host"])
    return [r for r in answer if r["mover_row"]]


def row_count(fingerprint: str) -> int:
    """The rows a fingerprint (`<form>:<count>:<keys>:<hash>`) counted."""
    return int(fingerprint.split(":")[1])


async def part_sets(
    ch: Any, table: str, pin: ServerPin, database: str = "currentDatabase()"
) -> dict[str, str]:
    """Each partition's active part set. A lightweight update writes its patch parts
    under a partition of their own, `patch-<hash>-<partition>`; they count in the data
    partition's set, whose own parts it does not rename."""
    rows = await pinned_read(
        ch,
        pin,
        "SELECT replaceRegexpOne(partition_id, '^patch-[0-9a-f]+-', '') AS partition, "
        f"toString(cityHash64(arraySort(groupArray(name)))) AS parts, {MOVER_ROW} "
        f"FROM system.parts WHERE database = {database} AND table = {{t:String}} AND active "
        "GROUP BY partition",
        "partition",
        {"t": table},
        settings=WHOLE_SETTINGS,
    )
    return {str(r["partition"]): str(r["parts"]) for r in rows}
