"""Each org's share of a cell's bill (docs/operations/billing.md, "Cost per org").

Under the Postgres authority the hourly rollup (`server/insights/workers/usage_cost_rollup.py`)
turns one hour of ClickHouse's own record of its work into meters per org (`allocate`):
each statement's CPU, read bytes, reads and inserts under the org of its quota key, the
publication lanes' statements, which carry no org, by each org's published revisions,
and each table's merges by the rows each org wrote into it. `usage.month` then turns a
month of meters into each org's share of each line of the cell's bill (`line_weights`),
splitting what no org's meter names in proportion, so every line adds up to the bill.
Pure: the reads and writes are the store's.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

# The meters the rollup and its daily gauges write, beside the request and spend meters
# every process counts (`server.observability.usage_meter`).
CPU = "ch.cpu_us"
READ_MIB = "ch.read_mib"
READS = "ch.reads"
INSERTS = "ch.inserts"
# The part of `ch.cpu_us` that worker passes ran (`log_comment` `worker.<name>`).
WORKER_CPU = "ch.worker_cpu_us"
HELD_PG = "held.pg_bytes"
HELD_CH = "held.ch_bytes"
HELD_BUCKET = "held.bucket_bytes"
ROLLUP_METERS = (CPU, READ_MIB, READS, INSERTS, WORKER_CPU)
HELD_METERS = (HELD_PG, HELD_CH, HELD_BUCKET)

# The org of work no org's meter names: statements with no quota key, merges of a table
# no org wrote to in the hour. Its `ch.cpu_us` row is written every hour, even at 0, and
# its `held.ch_bytes` row every day: each marks its hour or day as rolled up.
UNATTRIBUTED = "-"
# Not an org, as `server.llm.customer.NOT_AN_ORG` names them.
_NO_ORG = ("", "-", "*")

# A statement's kind, beside its org: a publication lane's or a worker pass's.
LANE = "lane"
WORKER = "worker"

# Hour H is rolled up once ClickHouse has flushed its logs for it, well after the 7.5 s
# flush of query_log and part_log.
DUE_AFTER = timedelta(hours=1, minutes=10)

# The lines of a cell's invoice that `usage.month` splits, and those whose split rule is
# not yet measured against each org's real use.
LINES = (
    "clickhouse_compute",
    "clickhouse_storage",
    "postgres",
    "loom_workers",
    "loom_web",
    "bucket",
    "network",
)
UNPROVEN = ("loom_workers", "loom_web", "bucket", "network")

_MIB = 1 << 20


@dataclass(frozen=True)
class LogRow:
    """One group of an hour's `system.query_log` rows."""

    org: str  # the quota key's org; '' when the statements carried none
    kind: str  # LANE, WORKER or ''
    table: str  # an insert's one target table, `db.table`; '' otherwise
    cpu_us: int
    read_bytes: int
    reads: int
    inserts: int
    written_rows: int


@dataclass(frozen=True)
class Law:
    """The ClickHouse server CPU no log row records, charged per read statement, per MiB
    read and per insert (`usage_cost_ch_*_us`)."""

    read_statement_us: float
    read_mib_us: float
    insert_us: float


def _split(total: float, weights: Mapping[str, float]) -> dict[str, float]:
    """`total` in proportion to `weights`; all of it to UNATTRIBUTED when they sum to 0."""
    whole = sum(weights.values())
    if whole <= 0:
        return {UNATTRIBUTED: total}
    return {org: total * w / whole for org, w in weights.items() if w > 0}


def _add_work(into: defaultdict[str, float], r: LogRow) -> None:
    into[CPU] += r.cpu_us
    into[READ_MIB] += r.read_bytes / _MIB
    into[READS] += r.reads
    into[INSERTS] += r.inserts


def allocate(
    rows: Iterable[LogRow], merges: Mapping[str, float], published: Mapping[str, int]
) -> dict[str, dict[str, int]]:
    """One hour's meters per org from its query_log groups (`rows`), its merge CPU by
    table (`merges`) and each org's published revisions (`published`, `pub.rows`).

    A statement counts under its quota key's org, or UNATTRIBUTED. The lanes' statements
    carry no org: their CPU, reads, read bytes, inserts and written rows go by
    `published`. Each table's merge CPU goes by the rows each org wrote into it, the
    lanes' included. UNATTRIBUTED always has a `ch.cpu_us` entry, the hour's mark."""
    out: defaultdict[str, defaultdict[str, float]] = defaultdict(lambda: defaultdict(float))
    written: defaultdict[str, defaultdict[str, float]] = defaultdict(lambda: defaultdict(float))
    lane: defaultdict[str, float] = defaultdict(float)
    lane_written: defaultdict[str, float] = defaultdict(float)
    for r in rows:
        if r.kind == LANE and r.org in _NO_ORG:
            _add_work(lane, r)
            if r.table:
                lane_written[r.table] += r.written_rows
            continue
        org = UNATTRIBUTED if r.org in _NO_ORG else r.org
        _add_work(out[org], r)
        if r.kind == WORKER:
            out[org][WORKER_CPU] += r.cpu_us
        if r.table:
            written[r.table][org] += r.written_rows
    shares = _split(1.0, {o: float(n) for o, n in published.items() if o not in _NO_ORG})
    for org, share in shares.items():
        for meter, value in lane.items():
            out[org][meter] += value * share
        for table, n in lane_written.items():
            written[table][org] += n * share
    for table, cpu in merges.items():
        for org, part in _split(cpu, written.get(table, {})).items():
            out[org][CPU] += part
    out[UNATTRIBUTED][CPU] += 0
    meters_by_org: dict[str, dict[str, int]] = {}
    for org, meters in out.items():
        kept = {m: round(v) for m, v in meters.items() if round(v) > 0}
        if org == UNATTRIBUTED:
            kept.setdefault(CPU, 0)
        if kept:
            meters_by_org[org] = kept
    return meters_by_org


def hour_key(hour: datetime) -> uuid.UUID:
    """The process key of the rollup's rows for `hour`: a rerun of the hour replaces
    them, the newer version winning."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"loom.usage_meter/rollup/{hour:%Y-%m-%dT%H}")


def held_key(day: date) -> uuid.UUID:
    """The process key of the daily byte gauges for `day`."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"loom.usage_meter/held/{day.isoformat()}")


def due_hours(since: datetime, now: datetime) -> list[datetime]:
    """The hours from `since` that are due by `now` (DUE_AFTER), oldest first."""
    hour = since.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    out = []
    while hour + DUE_AFTER <= now:
        out.append(hour)
        hour += timedelta(hours=1)
    return out


def month_bounds(month: str) -> tuple[date, date]:
    """The first day of `month` (`YYYY-MM`) and of the month after; ValueError when it
    names none."""
    year, _, mm = month.partition("-")
    if len(year) != 4 or len(mm) != 2 or not (year + mm).isdigit():
        raise ValueError(month)
    first = date(int(year), int(mm), 1)
    after = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    return first, after


def missing_hours(first: date, after: date, now: datetime, rolled: set[uuid.UUID]) -> list[str]:
    """The hours of [first, after) due by `now` whose rollup is not in `rolled`, as
    `YYYY-MM-DDTHH:00:00Z`."""
    since = datetime(first.year, first.month, first.day, tzinfo=UTC)
    end = datetime(after.year, after.month, after.day, tzinfo=UTC)
    return [
        f"{h:%Y-%m-%dT%H}:00:00Z"
        for h in due_hours(since, min(now, end + DUE_AFTER))
        if h < end and hour_key(h) not in rolled
    ]


def compute_weight(meters: Mapping[str, int], law: Law) -> float:
    """ClickHouse compute: the CPU the logs record plus the law for what they do not."""
    return (
        meters.get(CPU, 0)
        + law.read_statement_us * meters.get(READS, 0)
        + law.read_mib_us * meters.get(READ_MIB, 0)
        + law.insert_us * meters.get(INSERTS, 0)
    )


def requests(meters: Mapping[str, int]) -> int:
    """Requests billed, of every SLO class."""
    return sum(v for m, v in meters.items() if m.startswith("requests."))


def line_weights(meters: Mapping[str, int], law: Law) -> dict[str, float]:
    """What splits each line among orgs: ClickHouse compute by its weight, the stores by
    bytes held (summed over days, so byte-days), the workers pods by worker-tagged
    ClickHouse CPU, the web pods and the network by billed requests, the bucket by
    originals' bytes."""
    served = float(requests(meters))
    return {
        "clickhouse_compute": compute_weight(meters, law),
        "clickhouse_storage": float(meters.get(HELD_CH, 0)),
        "postgres": float(meters.get(HELD_PG, 0)),
        "loom_workers": float(meters.get(WORKER_CPU, 0)),
        "loom_web": served,
        "bucket": float(meters.get(HELD_BUCKET, 0)),
        "network": served,
    }


def shares(
    meters: Mapping[str, int], whole: Mapping[str, int], unattributed: Mapping[str, int], law: Law
) -> dict[str, float]:
    """An org's share of each line: its weight over every org's (`whole` less
    `unattributed`, the cell's meters and UNATTRIBUTED's), so what no org's meter names
    is split in proportion. 0 for a line no org has a weight in."""
    own = line_weights(meters, law)
    total = line_weights(whole, law)
    none = line_weights(unattributed, law)
    out = {}
    for line in LINES:
        orgs = total[line] - none[line]
        out[line] = own[line] / orgs if orgs > 0 else 0.0
    return out


def unattributed_fraction(
    whole: Mapping[str, int], unattributed: Mapping[str, int], law: Law
) -> float:
    """The part of ClickHouse compute no org's meter names."""
    total = compute_weight(whole, law)
    return compute_weight(unattributed, law) / total if total > 0 else 0.0
