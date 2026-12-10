# Org quotas

An org can be held to a limit on what it holds: its live memories, its live knowledge sources
and its code repository indexes. This page covers the limits, which writes are refused, how
usage is counted under each storage authority, how far usage can pass a limit, and how to
watch the count. The code is `server/core/org_quota.py`.

## Units and limits

| Unit         | Counts                                                                      | Default limit                                  |
| ------------ | --------------------------------------------------------------------------- | ---------------------------------------------- |
| `memories`   | live memory heads: the newest row of each key, not tombstoned               | `LOOM_ORG_DEFAULT_MAX_MEMORIES` (0: no limit)  |
| `documents`  | live knowledge sources: the newest row of each `source_uri`, not superseded | `LOOM_ORG_DEFAULT_MAX_DOCUMENTS` (0: no limit) |
| `code_repos` | active self-service repository indexes, branches included                   | `LOOM_CODE_SELF_SERVICE_MAX_REPOS`             |

A platform admin replaces the default for one org with `POST /v1/admin/tenant_quota.set`:
`{org, unit, limit}` installs a limit of at least 1, `{org, unit, clear: true}` removes it. The
limit is a runtime override of kind `tenant.quota`, which every process adopts with the other
overrides ([runtime settings](../operations/runtime-settings.md)); the process that took the
call applies it at once.

The limits bound rows, not bytes. A source's size is bounded by
`LOOM_KNOWLEDGE_INGEST_MAX_CHUNKS`, which every knowledge writer applies: `knowledge.add`,
`knowledge.upsert` and `knowledge.bulk_add` refuse a source past it with 422 and reason
`too_large` before anything is embedded, as an ingest job does. Other tables (conversations,
tracker records, traces) are not bounded here.

## What is refused

A write that adds live heads past the org's limit answers 409 `QUOTA_EXCEEDED` with `unit`,
`limit`, `usage`, `adding` (the heads the write adds) and `measured_at` (when the count it was
checked against was taken), and writes nothing. A revision of a live memory or source, a delete
and an erasure are never refused: an org at its limit deletes what it no longer needs, or a
platform admin raises the limit. A self-service repository add past `code_repos` answers 409
`REPO_QUOTA`.

The check is made at the two insert sites, so no writer passes it by another route: the memory
write fence (`server/memory/store/write_fence.py`), which counts the keys whose newest row turns
live from its own read of the heads, and the knowledge document insert
(`server/knowledge/store/documents.py`), whose every caller names how many live sources it adds
or deletes. `tests/unit/test_org_quota_census.py` fails for a new insert into `loom.memory` or
`loom.documents` that bypasses both.

Writers that would spend work first are refused earlier, at the same rule: `memory.set` before
it embeds, a bulk write or an import before its first entry, a knowledge write before it stores
the blob or embeds, `knowledge.ingest` before the job is queued and the job before it
extracts, and a run that commits in batches (`namespace.restore`, a copy rule run, an instance
import's check) whole before its first batch. An instance import whose target org's usage is
not counted yet names that as a problem rather than counting from zero. A connected source's
sync holds new files back while the org has no room (`quota_exceeded` in the source's state)
and goes on with changes to the files it holds. The curator drafts no answer for an org with no
room, and the extraction queue holds a queued `memory.set_from_messages` request, with no model
call, until a count shows room. A request that extracts more facts than the room left is refused
after the model call and spends an attempt, as any failed replay does.

A write that retires the heads it replaces counts them against the ones it adds: a
consolidation of k memories into one and a move without a redirect add none, and are admitted
whatever the org holds, so an org over its limit can always get back under it.

## Usage under the ClickHouse authority

No request reads a store for usage. The `org_usage_measure` worker, while any memories or
documents limit is set, counts every org's live heads with sequentially consistent reads and
writes the counts to `loom.org_usage`, timed by the ClickHouse clock at the start of the pass.
It writes a row for each org that holds a live head, a zero row for an org whose last row held
some, and one row with org `''` that marks the pass: an org with no row of that pass held none
as of it. Of two passes that overlap, the newer one's rows win.

Every process reads the rows newer than its cursor every `LOOM_ORG_USAGE_REFRESH_S` and adds
what it admitted since: its tally, in 10-second buckets. A refresh drops the buckets the count
covers, with one bucket of margin for clock skew between hosts, so a head is counted twice
for a moment (an early refusal) rather than not at all.

### How far usage can pass a limit

A process sees its own admissions at once and another process's only once a count includes
them. Within one process two writes never pass on one place: the check and the count are made
with no await between them. Across processes, an org can pass its limit by what the other
processes admitted since the last count they all read: at most one
`LOOM_ORG_USAGE_MEASURE_INTERVAL_S` plus one `LOOM_ORG_USAGE_REFRESH_S` of writes. A process
that restarts loses its tally, so the writes it admitted since the last count are invisible
for the same window. Usage drifts the other way where a delete is not counted by the process
that made it (a namespace delete, a retention sweep, an erasure): the org is refused early
until the next count.

When the measure stops, the counts age and the overshoot window grows with them, which is
what `loom.org_usage.measure_age_s` reports ([monitoring](../operations/monitoring.md#org-usage-measure-behind)).

With no limit set, nothing is counted, measured or read.

## Under the Postgres authority

The memories and documents limits are not enforced under the Postgres authority: they wait
for usage counters kept by Postgres itself, and the ClickHouse-only measure is not used there.
`tenant_quota.set` for those units answers 409 `PRECONDITION_FAILED` with reason
`quota_not_enforced` and stores nothing, and a process that finds the defaults set logs one
warning. `code_repos` is enforced under both authorities.

## Self-service sign-up

With no router, org sign-up answers 503 `ORG_SIGNUP_NEEDS_QUOTA` until both default limits are
set, so every signed-up org is held to a limit ([cells](cells.md#self-service-sign-up)).

## Tables and upgrades

`loom.org_usage` (migration `177_org_usage.sql`) holds counts, no content: erasure has nothing
to remove in it ([storage layout](storage-layout.md)). A build that predates the limits skips
the `tenant.quota` overrides and checks nothing; the next count includes what it wrote.
