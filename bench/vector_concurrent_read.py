"""Vector scans of a scope smaller than ClickHouse's concurrent-read threshold, at the
engine's default and with `merge_tree_min_rows_for_concurrent_read`.

ClickHouse gives each reading thread at least `merge_tree_min_rows_for_concurrent_read`
rows, 163,840 by default, so a scan of a smaller scope reads on one thread. Every
vector-ranked statement sends the setting from `vector_scan_concurrent_read_min_rows`
(`server/core/vectors/search_settings.py`). This builds one table shaped like
`loom.memory_embeddings` (ReplacingMergeTree, 256 rows a granule, `BFloat16` under the
`rabitq` codec, merged into one part), reads it with `FINAL` as the exact scan and as the
codes-first read, each at the default and at `--min-rows`, and prints for each the
median server time and ClickHouse CPU time (`UserTimeMicroseconds +
SystemTimeMicroseconds` in `system.query_log`), how many different row sets its runs
returned and whether they are the default's. `--ties` rows hold one vector, the query's
nearest, so the LIMIT cuts a group of rows tied on distance, whose order ClickHouse leaves
undefined; `--ties 0` leaves none.

Needs ClickHouse 26.8 or later (the `Quantized` codec) that you started for this, and the
`clickhouse-connect` package. It writes `vc_scope` into `--database` (created if missing)
and drops it at the end, failed runs included, unless `--keep`.
`dev/ci_start_clickhouse.sh` starts a ClickHouse with user `loom`, password `loomdev`:

    LOOM_CH_CONTAINER=ch-vconc LOOM_CH_HOST_PORT=18434 LOOM_CH_NATIVE_HOST_PORT=19434 \
        bash dev/ci_start_clickhouse.sh
    PYTHONPATH=$PWD .venv/bin/python bench/vector_concurrent_read.py \
        --port 18434 --user loom --password loomdev --rows 100000 --dim 3072
    docker rm -f -v ch-vconc
"""

from __future__ import annotations

import argparse
import statistics
import uuid

import clickhouse_connect

# (label, settings): the codes-first read of the default LIMIT 10 rescores the default
# shortlist of 90 rows.
READS = [
    ("exact", {}),
    (
        "codes-first",
        {"vector_search_use_quantized_codes": 1, "vector_search_index_fetch_multiplier": 9},
    ),
]
SQL = (
    "SELECT memory_key FROM vc_scope FINAL PREWHERE org = 'o' AND namespace = 'ns'"
    " ORDER BY cosineDistance(embedding, {q:Array(Float32)}) ASC LIMIT {limit:UInt32}"
)


def build(ch, rows: int, dim: int, ties: int) -> None:
    ch.command("DROP TABLE IF EXISTS vc_scope SYNC")
    ch.command(
        "CREATE TABLE vc_scope (org LowCardinality(String), namespace LowCardinality(String),"
        " memory_key String, version UInt64,"
        f" embedding Array(BFloat16) CODEC(Quantized('rabitq', {dim}, 0)))"
        " ENGINE = ReplacingMergeTree(version) ORDER BY (org, namespace, memory_key)"
        " SETTINGS index_granularity = 256, min_bytes_for_wide_part = 0",
        settings={"enable_quantized_codec": 1},
    )
    # The tied rows are spread over the key range, so every thread's ranges hold some. Each
    # other row's places are uniform in [-1, 1) from a hash.
    step = max(rows // max(ties, 1), 1)
    ch.command(
        "INSERT INTO vc_scope SELECT 'o', 'ns', concat('k', leftPad(toString(number), 8, '0')),"
        f" 1, if(number % {step} = 0 AND number < {step * ties},"
        f" arrayWithConstant({dim}, toBFloat16(1)),"
        f" arrayMap(i -> toBFloat16((cityHash64(number, i) % 2000) / 1000 - 1), range({dim})))"
        f" FROM numbers({rows})",
        settings={"enable_quantized_codec": 1, "max_block_size": 1024, "max_threads": 8},
    )
    ch.command("OPTIMIZE TABLE vc_scope FINAL")


def measure(ch, args: argparse.Namespace) -> None:
    # Tags carry a run id: system.query_log keeps every earlier run's rows.
    run = uuid.uuid4().hex[:8]
    q = [1.0 + 0.01 * (i % 7) for i in range(args.dim)]
    thresholds = [0, args.min_rows]
    # The row sets each read returned at each threshold.
    kept: dict[tuple[str, int], set[tuple[str, ...]]] = {}
    for n in range(args.runs + 1):  # the first pass warms the page cache, untagged
        for label, read in READS:
            for rows in thresholds:
                tag = f"vc:{run}:{label}:{rows}"
                settings = {
                    "max_threads": args.threads,
                    # ClickHouse caps a query's threads at one per GiB of free memory, which
                    # in a container of a few GiB holds every read to one thread
                    "max_threads_min_free_memory_per_thread": 0,
                    **read,
                    **({"merge_tree_min_rows_for_concurrent_read": rows} if rows else {}),
                    **({"log_comment": tag} if n else {}),
                }
                got = ch.query(SQL, parameters={"q": q, "limit": args.limit}, settings=settings)
                if n:
                    kept.setdefault((label, rows), set()).add(tuple(r[0] for r in got.result_rows))
    ch.command("SYSTEM FLUSH LOGS")
    logged = {
        r[0]: (r[1], r[2], r[3])
        for r in ch.query(
            "SELECT log_comment, groupArray(query_duration_ms),"
            " groupArray((ProfileEvents['UserTimeMicroseconds']"
            " + ProfileEvents['SystemTimeMicroseconds']) / 1000), max(peak_threads_usage)"
            " FROM system.query_log WHERE type = 'QueryFinish'"
            " AND startsWith(log_comment, {run:String}) GROUP BY log_comment",
            parameters={"run": f"vc:{run}:"},
        ).result_rows
    }
    print(
        f"rows={args.rows} dim={args.dim} ties={args.ties} LIMIT {args.limit}"
        f" max_threads={args.threads} runs={args.runs} run={run}"
    )
    print(
        "| read | min rows for concurrent read | threads | server ms p50 | CPU ms p50"
        " | row sets | rows of the default |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- |")
    for label, _ in READS:
        for rows in thresholds:
            ms, cpu, threads = logged[f"vc:{run}:{label}:{rows}"]
            same = "same" if kept[(label, rows)] == kept[(label, 0)] else "differ"
            print(
                f"| {label} | {rows or 'default'} | {threads} | {statistics.median(ms):.0f}"
                f" | {statistics.median(cpu):.0f} | {len(kept[(label, rows)])} | {same} |"
            )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="localhost")
    ap.add_argument("--port", type=int, default=8123, help="HTTP port")
    ap.add_argument("--user", default="default")
    ap.add_argument("--password", default="")
    ap.add_argument("--database", default="loom_vbench", help="created if missing")
    ap.add_argument("--rows", type=int, default=100_000)
    ap.add_argument("--dim", type=int, default=3072)
    ap.add_argument("--ties", type=int, default=40, help="rows that hold the nearest vector")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--min-rows", type=int, default=1024, help="the threshold sent")
    ap.add_argument("--threads", type=int, default=8, help="max_threads")
    ap.add_argument("--runs", type=int, default=20, help="runs of each read")
    ap.add_argument("--keep", action="store_true", help="leave the table behind")
    args = ap.parse_args()
    admin = clickhouse_connect.get_client(
        host=args.host, port=args.port, username=args.user, password=args.password
    )
    admin.command(f"CREATE DATABASE IF NOT EXISTS {args.database}")
    ch = clickhouse_connect.get_client(
        host=args.host,
        port=args.port,
        username=args.user,
        password=args.password,
        database=args.database,
        send_receive_timeout=3600,
    )
    try:
        build(ch, args.rows, args.dim, args.ties)
        measure(ch, args)
    finally:
        if not args.keep:
            ch.command("DROP TABLE IF EXISTS vc_scope SYNC")


if __name__ == "__main__":
    main()
