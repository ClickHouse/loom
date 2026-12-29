"""A content shard's `metering` rows (docs/architecture/content-shards.md#unembedded-chunks),
one builder for each writer of them: the content writer, the embedding drain, a change of
model and the recall check. A usage row counts what happened in its hour, or in its minute
for the queue rows the drain settled, which a backlog read sums from a given minute; a
running count, such as a namespace's chunks without a vector, keeps every delta under one
fixed hour, so the shard sums it into one row a namespace and a read of it is a read by key,
however long it has counted. ClickHouse-only and Lite have no content shard."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Final

# The hour of every row of a running count.
COUNT_HOUR: Final = datetime(2000, 1, 1)


def this_hour() -> datetime:
    """The current hour, as a usage row holds it."""
    return datetime.now(UTC).replace(minute=0, second=0, microsecond=0, tzinfo=None)


def this_minute() -> datetime:
    """The current minute, as a row of the drain's settled queue rows holds it."""
    return datetime.now(UTC).replace(second=0, microsecond=0, tzinfo=None)


def row(
    org_id: int,
    ns_id: int,
    org: str,
    namespace: str,
    metric: str,
    value: int,
    *,
    hour: datetime | None = None,
) -> dict[str, Any]:
    """A `metering` row of the namespace: `value` of `metric` in `hour`, by default the
    current one."""
    return {
        "org_id": org_id,
        "ns_id": ns_id,
        "org": org,
        "namespace": namespace,
        "hour": this_hour() if hour is None else hour,
        "metric": metric,
        "value": value,
    }


def count_row(
    org_id: int, ns_id: int, org: str, namespace: str, metric: str, delta: int
) -> dict[str, Any]:
    """A `delta` to the namespace's running count `metric`, under `COUNT_HOUR`."""
    return row(org_id, ns_id, org, namespace, metric, delta, hour=COUNT_HOUR)
