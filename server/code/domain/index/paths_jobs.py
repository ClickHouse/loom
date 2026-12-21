"""Under the Postgres authority a shipped index (`code.paths_ingest`'s batch) is a job
(`loom.jobs`) of kind `code_paths`, with a hash row per recorded part
(`loom.job_part_hashes`) and its header in `loom.job_headers`. Its id is
`scip_jobs.job_id(KIND, batch_id, namespace)`, so it never meets a `code_scip` job of the
same batch id. Its store and the retention sweep name both. Pure."""

from __future__ import annotations

KIND = "code_paths"
# The TTL of loom.code_paths_batches under the ClickHouse authority: a job is deleted this
# long after its enqueue, whatever its state.
RETENTION_DAYS = 30  # not a setting: ClickHouse-only keeps the same TTL
# How long a stored part lasts: the TTL of loom.code_paths_parts, and the bucket's lifecycle
# rule for a part kept there. A left job's parts count against its org's bound this long
# after its last part.
PARTS_LIFE_DAYS = 7  # not a setting: ClickHouse-only keeps the same TTL
