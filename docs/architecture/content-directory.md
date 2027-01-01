# Content directory

Under the Postgres authority, a deployment with content shards keeps documents in ClickHouse
databases apart from the cell's own service. The content directory maps each content
namespace to the shards that hold it, and each shard to the service that serves it. It lives
in the cell's Postgres; `server/core/content_directory.py` is its only writer, and
`server/core/content_placement.py` reads the shards' side.

ClickHouse-only and Loom Lite have no content shards: they read and write nothing here.
Every path that reaches the directory runs only under the Postgres authority. The server
registers no creation hook: no namespace gets a directory row until a deployment's switch to
content shards registers the hook below.

## The tables

| Table                     | Key                | Holds                                                                                                                                                                                                                                                                                                              |
| ------------------------- | ------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `loom.content_namespaces` | `(org, namespace)` | the namespace's numeric `ns_id`, its shard entries, its state, its generation, its writer-bucket count, the embedding models it serves, switches to and retires ([a change of model](content-shards.md#a-change-of-model)), whether an erasure is in its key step (`key_step`) and a version raised by every write |
| `loom.content_orgs`       | `(org)`            | the org's numeric `org_id`, which every shard key leads with                                                                                                                                                                                                                                                       |
| `loom.content_shards`     | `(org, shard)`     | a shard's kind, warehouse, database, state and target size; a dedicated shard's one org, `''` for a pooled one                                                                                                                                                                                                     |
| `loom.content_warehouses` | `(warehouse)`      | the endpoints of the warehouse's writer service and its search service, one endpoint twice for a single-service warehouse, the search service's least and most replicas, and the ClickHouse Cloud service whose backups hold it, `''` when Loom backs up its shards ([backups](content-shards.md#backups))         |

A content shard is a database in a warehouse. A warehouse holds pooled shards or one org's
dedicated shards, never both, and each of its shards has a database of its own.
`register_warehouse` registers a warehouse with its writer service and its search service
([warehouse services](#warehouse-services)); `register_shard` registers a shard and refuses
a dedicated shard without its org, a pooled shard with one, an unregistered warehouse, a
warehouse whose shards are of the other kind or of another org, and a database the warehouse
already holds.

A directory row's `shard` is a list of entries, each a range of writer buckets and the shard
that holds them. A new namespace has one entry covering its one bucket. A document's bucket
comes from the first 8 bytes of its 16-byte `doc_key`, read big-endian (`doc_bucket`):
buckets are equal ranges of that number, so doubling the count splits each range in two.
`check_ranges` refuses entries that do not cover the buckets once, in order, with one
contiguous entry a shard, and a count a namespace's shards cannot take: 1 to 16 on one
shard; spread over shards, a multiple of their count with at most 64 on any one and no cap
on the total ([a namespace larger than a
shard](content-shards.md#a-namespace-larger-than-a-shard)); `set_state` checks a move's
target with it. A change of count (`set_writer_buckets`, made while the namespace's [writers
are stopped](content-writers.md#a-change-of-bucket-count), and refused while a move of the
namespace is unfinished) rescales each entry over the same keys, so no document changes
shard, and inserts the new buckets' lease rows released. `loom content buckets --namespace
<org>/<namespace> --count <n>` runs it (`content_writer.change_buckets`); its dry run prints
the shard entries the new count gives, or the refusal the run would give before it stops a
writer (`bucket_plan`).

A row's `state` is `active`, `moving` (its `target` holds the move's entries, in `shard`'s
form), `restoring` or `dropping`; `target` is empty in every state but `moving`. A move's
target names shards the namespace may use: never another org's dedicated shard or one that
is not `active`. A [move](content-shards.md#moving-a-namespace) sets a row `moving` from
`active` at the ids, bucket count, shards and generation it read (`start_move`), flips it
`active` on its target at the generation its `placement` rows hold, unless a target shard is
not `active` or has an unfinished restore (`flip_move`), and a namespace erasure that aborts
it sets it `active` on its source again (`abort_move`). A shard is `active`, `closed` (it
takes no new namespace) or `replaced`: a [whole shard's restore](content-shards.md#restore)
moved its namespaces to the shard it registered, and no pass, backup or check reaches it
again. A row changes only with its namespace's placement: creation, a move, a split, a
change of writer buckets, a drop or a restore. A write batch never changes it.

## Ids

`org_id` and `ns_id` are 64-bit and unique in the fleet. The cell's number,
`LOOM_CELL_NUMBER` (unique among the fleet's cells), fills the bits above the low 48, and the
cell's Postgres sequence (`loom.content_org_ids`, `loom.content_ns_ids`) the low 48. A
sequence never goes back, so a cell never issues an id twice, and no two cells issue the same
one. An org moved to another cell keeps its ids. A cell behind a router (`LOOM_CELL` set)
issues no id while its number is 0, the default, since two cells left at 0 would issue the
same ids. A content shard's id is built the same way from `loom.content_shard_ids`, so one
id names one shard in the fleet. A shard that two cells reach is registered at the second
with `loom content shard add --shard <id>`, under the id the first gave it: an org moves
between two cells only over shards both hold under one id
([moving an org](cells.md#content-shards)). The registry refuses an id it holds, a drawn one
included, which a rewound sequence draws again, and a given one that carries the cell's own
number, which only its sequence draws.

A shard's `placement` rows outlive the directory rows that named them: a deleted org's rows,
and the row a namespace leaves on a shard it moved away from, stay as `dropped` rows with
their names cleared. `place` refuses an id that the chosen shard's `placement` already holds,
whatever its state, and so does a namespace erasure's fresh id (`renumber`), so a sequence
rewound by a Postgres restore cannot issue an id again.

## Placement at creation

A namespace is created by a registration (`pg_registry.put`), by a first write into an
unregistered name (`pg_registry.autoregister`) or as a document source's mirror
(`pg_knowledge_mirrors.write`). Each calls the creation hooks of
`server/core/namespace_creation.py` in its own transaction. With content shards the hook is
`content_placement.place_on_creation`, which calls `place`:

1. It draws `ns_id`, and `org_id` for an org with none.
2. It picks the shard: of the org's dedicated shards if it has any, else of the pooled ones,
   an active shard drawn at random, the less used the likelier. It never picks another
   org's dedicated shard, and a placement or a move that names one raises `ShardRefused`.
3. It refuses ids the shard's `placement` already holds.
4. It inserts the directory row, `active` at generation 1 under the content model
   (`settings.content_model()`), and a released row in
   `loom.leases` for each writer bucket, `content-writer:<org_id>:<ns_id>:<bucket>`: an
   empty holder, a random nonce, a token from `loom.lease_tokens` and an expiry already
   past. A writer's take reads it (`WRITER_STATE`) and replaces it (`WRITER_TAKEOVER`)
   with no holder to wait out ([content writers](content-writers.md#leases)). A creation
   raises no cache generation: no process caches a name that has no row, and an org's
   creations do not queue on its generation row, as a first write that registers a name
   moves none. A registration that rolls back leaves no row. Once the transaction commits,
   the hook inserts each new namespace's `placement` row on its shard. A `placement` row
   that fails to go in is logged; the namespace's writer inserts it before its first batch,
   and a read finds the namespace empty meanwhile.

Free capacity comes from the totals the [metering worker](content-shards.md#metering)
records once an hour on each shard's `loom.content_shards` row
(`content_directory.record_load`): the bytes on disk of its tables' rows, the text bytes its
namespaces wrote in the hour before, and the CPU of the newest hour of its search service's
statements. Step 2 reads them with the candidates' rows, in the creating transaction, so a
creation reaches no shard but the one it picks. The worker records a shard's totals only
when it reaches it, so a shard that stopped answering keeps its last record: step 2 leaves
out a candidate whose totals are more than an hour older than the newest candidate's. A
shard's use is the largest of its shares of the remaining metered candidates' stored bytes,
written bytes and search CPU, each over its share of their target bytes (`target_bytes`), so
1 is its fair share of each; a shard not yet metered counts as 1
(`server/core/content_load.py`). One candidate is drawn at random, from those under their
target size while any is, with weight 1 / (use + 0.1). The totals change once an hour, so a
choice of the least used would send every namespace created in that hour to one shard; the
weights spread them, the less used taking more, and two shards whose use is close take about
as many. While no candidate is metered, each is as likely as the next.

Step 3 reads the chosen shard inside the creating transaction, while the registry row's lock
is held. So a creation needs that shard to answer: while it does not, a registration, a
first write into a new name and a new mirror answer 503 and write nothing, as any read or
write of the namespace's documents would. This is intended: the check is what keeps a
rewound sequence from issuing a held id in the window before the reconcile advances the
sequences.

## Dedicated shards

An org whose chunks pass a tenth of a shard's (`content_shard_chunks`, by default an
estimate of 10^9) takes shards of its own. An operator provisions a warehouse for it, with
its writer and search services, which holds only that org's dedicated shards, and registers
each shard, a database in it:

```bash
loom content shard add --dedicated --org acme --warehouse acme-1 --database acme_1 \
  --writer acme-1-writer:9440 --search acme-1-search:9440 --apply
```

The command (`server/knowledge/app/content_shard_add.py`) checks a new warehouse and the
shard against the registry as `register_warehouse` and `register_shard` would, registers the
warehouse when it is new (`--writer`, `--search`, `--cloud-service`), makes the shard's
tables on the writer service and registers the shard last, `active`, at `--target-bytes` or
else `content_shard_target_bytes`. No namespace is placed on the shard before its tables
exist, and a run that stopped midway is run again as it was. Without `--dedicated` it
registers a pooled shard. It is a dry run until `--apply`: the dry run prints what it would
register, the warehouse's services included, and refuses what `--apply` would.

From then on the org's new namespaces start on its dedicated shards, and no other org's
namespace is placed on them or moved to them. Its namespaces placed before stay where they
are until `loom content move` moves each, by default to the shard a new namespace of the org
would go to ([moving a namespace](content-shards.md#moving-a-namespace)).

The metering worker writes each namespace's chunks, its `segments` rows, beside its stored
bytes. `loom content status` (`server/knowledge/app/content_capacity.py`) prints each shard
no restore replaced with its kind, org, state, target size and recorded totals, and the orgs
whose chunks over every shard that answered pass a tenth of a shard's while they hold chunks
on pooled shards, the most first, each with the active dedicated shards it has.
`loom doctor` warns of each such org with no dedicated shard in its `content_capacity` line,
and of a shard that did not answer, whose chunks it does not count; the status lists such
shards in `unread`. An org that has dedicated shards needs no more for its namespaces on
pooled shards, so the doctor leaves it out. Both also name the pooled shards, or an org's
dedicated ones, when none of the active ones step 2 draws from is under its target size:
placement then takes one past it, and the set needs another shard. And both name each active
shard step 2 leaves out because its totals trail the newest in its set by more than an hour,
with the hour of its totals: a shard that is down or whose metering stopped takes no new
namespace until the worker records it again. A namespace that holds more chunks on one shard
than a shard holds is named by both, to
[spread over shards](content-shards.md#a-namespace-larger-than-a-shard). Both read what the
worker last metered, so they lag a namespace's growth by at most an hour and a pass.

## The shards' `placement` rows

Each shard holds `placement(org_id, ns_id, generation, state, cell, org, namespace)`, a
ReplacingMergeTree by `generation`, one row per namespace it serves or served. `cell` names
the cell whose Postgres holds the namespace's directory row and writer leases; `org` and
`namespace` let a reconcile rebuild a lost directory row. Its states are `active`,
`draining` (a move's source after the flip), `restoring`, `dropping` and `dropped`. The
shard schema is `schemas/content_migrations/`, applied to each shard's database against that
database's own `_migrations` ledger (`server/core/schema/content_migrate.py`); the
[content shards](content-shards.md) page describes its tables.

A reader checks its directory entry against the shard's row (`content_placement.verdict`):

- `active` at the entry's generation or below: read.
- `draining`, `dropped`, or a generation above the entry's: moved. The reader drops its
  org's cached entries, reads the directory again and retries once. A second moved answers
  503 `BACKEND_UNAVAILABLE` with `reason: "namespace_moved"`, never an empty answer.
- `dropping`: a namespace erasure is under way and that id is left out whatever generation
  the reader holds. The reader reads the directory again once, and answers from the fresh id
  the erasure gave the name, or empty.
- `restoring`: left out of the read and named in `coverage`.
- No row at generation 1: the namespace was never written, and answers empty. No row past
  it raises `NamespaceNotPlaced`, which only a bug causes.

A namespace erasure inserts its `dropping` row one generation above the `active` one, so a
writer's idempotent `active` re-insert at the old generation never outranks it.
`content_placement.ADMITS` is the guard a writer's head insert carries: it passes only while
the namespace's row is `active` at the writer's generation. Every `placement` statement
sends `ch.decision_settings()` and reads under sequential consistency.

A move's or a restore's target shard is checked first (`check_target_shard`): it refuses a
target whose `placement` holds the namespace's ids under another org or another cell, or as
an id-only `dropped` row other than the one the same namespace left on moving away, whose
`cell` names this cell.

## Reads

`resolve(org, namespaces)` answers the rows of the token's org only, for namespaces the
caller reads. A name with neither a registry nor a mirror row was never created and answers
empty. A created name with no directory row raises `NamespaceNotPlaced`. A `restoring` or
`dropping` namespace is left out and named in the read's `coverage` block (`partial`,
reason `namespace_unavailable`), to a caller that reads it: its rows on the shard may be
masked or partly copied back. No answer, error or coverage entry names a shard, a database
or an id.

A writer reads its row from Postgres, not the cache, at a lease take and at a moved answer
(`read_for_write`). It refuses a `dropping` namespace with 409 `ERASURE_RUNNING` and a
`restoring` one with 503 `BACKEND_UNAVAILABLE` (`reason: "namespace_restoring"`).

A namespace erasure sets `key_step` in the Postgres transaction that reads the holds that
keep the namespace, under the directory row claim of the namespace they are placed on (a
shadow's target, a mirror's namespace, or itself). `renumber` clears it in the transaction
that deletes its source keys, and `end_key_step` once the erasure fails after setting it,
or a later attempt's hold read refuses it. Meanwhile a hold placement on that namespace,
which writes under the same claim, answers 409 `ERASURE_RUNNING`
(`pg_legal_holds.in_key_step`): a hold placed between the two would keep documents whose
keys the erasure deletes. A move of the namespace refuses to start then (`start_move`).
`begin_key_step` refuses a row whose `ns_id` or bucket count changed since it was read, or
that is not `active`, and answers the row as it is under its lock, a move's flip since
included.

A failed directory read refuses the request: under the Postgres authority nothing falls back
to the cell's own document tables.

## The cache

Each process caches the rows it found, per org, and the shard and warehouse rows whole, kept
as the grant cache keeps its rows ([storage authority](storage-authority.md)):

- A web process hears a change of an org's `content_directory` generation, or of the
  registry's `content_registry` generation on org `''`, on its listen session and drops what
  it read. A notice can be lost: it is sent best effort, and never by a process that dies at
  its commit. So the process still reads the generation itself once
  `acl_watermark_max_stale_seconds` passed since it last found it current.
- A process with no listener, the workers child or the CLI, reads the org's generation
  itself at most every `acl_watermark_poll_seconds`.
- Past `acl_watermark_max_stale_seconds` with no good read, nothing cached is served and
  each call reads Postgres.
- When a call names a namespace the cache lacks, the read covers every name the call names,
  and when the org's generation moved, its rows replace the cached ones.
- A name with no row is not cached: each call that names it reads Postgres, and finds a
  namespace created since at once.

A shard's statements go to its database on the warehouse service of their role ([warehouse
services](#warehouse-services)), through a `ContentShardClient` that keeps Loom's statement
settings, guards, query tags and quota key, and runs every statement with the query
condition cache off and under sequential consistency. A change of the warehouse's row is
heard within the same fence, and the next statement goes to the service it names.

The directory reads load the control cell's Postgres by the cache's misses: a read per org
whose generation moved, per namespace a process has not found yet, per call that names a
name with no row, per poll of a process with no listener, and per org in use every
`acl_watermark_max_stale_seconds` in a process with one. A write batch adds none.

## Warehouse services

A warehouse serves its shards from two services over one storage, each of its own role:

- Its writer service is read-write. It takes every insert, deletion, masking pass,
  compaction, mutation and schema change of its shards, runs their background merges, and
  answers the reads a write or a placement decides by: the held-id check of `place` and
  `renumber`, and a move's or a restore's target check.
- Its search service is read-only and takes every search statement, a read's `placement`
  check included. It merges nothing and loads a new part when a query first reads it.

A merge writes its output through the merging service's cache, and ClickHouse Cloud has no
control that keeps it out, so a merge on the search service would evict the parts its
searches keep warm. Each service scales by its replicas behind its one endpoint, so the loss
of one replica stops neither role. No statement of one role goes to the other service: while
the writer service is down, searches keep answering and writes fail until it returns; while
the search service is down, searches fail and writes keep going, since the writer service is
sized for the writes, not for the searches.

`register_warehouse` takes the writer service's endpoint and the search service's. A
single-service warehouse, such as a self-managed shard's one server, names its one endpoint
in both roles, and that service takes every statement and runs the merges beside the
searches. The registry row holds the writer service's endpoint, then the search service's.
`register_warehouse` refuses an endpoint that is not `host:port`. Where a row edited by hand
holds one, each statement routed to that service fails as one sent to a service that does
not answer does: a request answers 503, and a search leaves the shard out and answers
`partial`. A step that waits for a service that does not answer (an org deletion's
pooled-shard read, dedicated drop and cache drop, a set-back's source read) fails on it
instead, and the org deletion logs the shard or warehouse and the endpoint.

The row also records the search service's least and most replicas (`search_replicas`, one
and one by default), which `register_warehouse` refuses below one or with the most under the
least. They are a record of the bounds the service's own autoscaling is set to: no Loom
process reads them, and Loom runs no scaler. No statement names a replica, waits for one to
start or for its cache to fill, so no answer depends on which replica serves it.

It records how many replicas the writer service runs, too (`writer_replicas`, one when the
warehouse is registered), which `loom content warehouse set` changes
(`set_writer_replicas`, which refuses fewer than one). The compaction pass reads it: while
fewer of the writer's replicas answer, it starts no rewrite on the warehouse's shards
([content shards](content-shards.md#with-a-writer-replica-down)). A warehouse records the
least replicas its writer service's autoscaling keeps, a single-service warehouse its
`search_replicas` least: with more recorded, whenever autoscaling runs fewer, each of its
shards' rewrites waits to one interval past the shard's bound, and `loom doctor` warns.

Each replica's filesystem cache holds what its searches use and fills by use; the writer
service's cache also fills as it writes, since its profile keeps
`enable_filesystem_cache_on_write_operations` for its merges, which take the server's
settings rather than an insert's. Nothing is prewarmed. A statement that misses the cache
reads object storage and answers the same, only slower, so a replica that scaling adds,
restarts or replaces answers cold until its cache fills, and loses nothing. Content services
keep ClickHouse Cloud's distributed cache off: it can be cleared only whole, so an erasure
could not clear an erased document's parts from it.

`writer_route` and `writer_client` resolve the writer service, `search_route` and
`search_client` the search service. `tests/unit/test_content_directory.py` pins the role
each server function that reaches a shard resolves, and fails on a new caller until it is
pinned. Sizing the two roles is in [cell
administration](../operations/cell-administration.md#size-a-content-warehouses-services).

## Org deletion and the census

The four tables hold no memory content and are in `PG_NO_MEMORY_CONTENT`. Org deletion
deletes the org's rows of `content_namespaces`, its dedicated `content_shards`, the
warehouses they leave empty and `content_orgs` last (`forget_org`, `PG_ORG_CONTENT`), once
its rows on every content shard are gone ([deleting an
org](content-shards.md#deleting-an-org)): until then they name those rows. The released
lease rows of a namespace's old `ns_id` are deleted once its rows on the shards are gone
(`forget_leases`). The in-use check of a new name does not read `content_namespaces`: no
namespace has a row there before the switch to content shards. A namespace erasure gives
the erased name a fresh `ns_id` (`renumber`), so that a later owner reads none of the
earlier id's documents ([erasure](content-shards.md#erasure)). An instance export leaves the directory behind; the target
places each namespace the import creates. An instance absorb leaves it behind too, but
copies the source's namespaces without directory rows, so whatever switches content shards
on must place them or refuse the absorb.

The fault gate's `content` profile runs the directory's cases: a reader whose cached row is
a generation behind, a directory read cut mid-request, two orgs from two cells on one pooled
shard, and a rewound sequence ([failure and recovery](failure-and-recovery.md)).
