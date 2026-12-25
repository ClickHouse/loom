"""The originals a knowledge document commit still owes ClickHouse names, and those an
open ingestion job reads, as Postgres fragments for the originals sweep, a user
erasure's shared-originals check, and a user's release runner's read of the user's writes
not yet stored (`steps_pg.users_unstored_originals`). The last two read the three hashes
a job names. `INGESTION_SHAS` alone is a ClickHouse fragment: the same three hashes of
the job's row in `loom.knowledge_ingestions`.

`loom.knowledge_deliveries` holds each unpublished commit's row as JSON. A row needs
what it names while it is a live document whose original is not erased (a JSON null or
an absent key reads as NULL); a pending delete's tombstone needs none. Each row names up
to two: its original and its extraction artifact, the empty ones left out, so a live
row with no original still keeps its artifact. `LIVE_ORIGINAL_SQL`, which the sweep
applies to published rows, also requires an original (`blob_path != ''`) before it
counts the artifact; this fragment does not copy that condition.
"""

from __future__ import annotations

# FROM loom.knowledge_deliveries, <this> AS sha: one row per sha a delivery names.
OWED_SHAS = (
    "unnest(array_remove(array_remove("
    "ARRAY[row->>'blob_path', row->>'artifact_sha256'], ''), NULL))"
)
# WHERE ... AND <this>: the deliveries whose row still needs what it names.
NEEDS_ORIGINAL = "NOT settled AND row->>'superseded_at' IS NULL AND row->>'blob_erased_at' IS NULL"
# FROM loom.knowledge_jobs WHERE ... AND <this>: the open ingestion jobs, each of which
# reads its original (`row->>'sha256'`).
OPEN_JOB = "state IN ('pending', 'processing')"
# FROM loom.knowledge_jobs, <this> AS sha: one row per sha a job names: the file it was
# uploaded with, the transcript it reads and the artifact it stored, the empty and the
# absent ones left out.
JOB_SHAS = (
    "unnest(array_remove(array_remove(ARRAY[row->>'sha256', row->>'transcript_sha256', "
    "row->>'artifact_sha256'], ''), NULL))"
)
# SELECT namespace, <this> AS sha FROM loom.knowledge_ingestions FINAL: the same three in
# ClickHouse, one row each, '' for one the job does not name: no original is ''.
INGESTION_SHAS = "arrayJoin([toString(sha256), transcript_sha256, artifact_sha256])"
# ... AND <this>: the ended jobs, which no longer read their audio or video upload.
ENDED_JOB = "state NOT IN ('pending', 'processing')"
