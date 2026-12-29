# Moving a deployment to other stores

`loom deployment move` copies every row of a deployment onto other stores and verifies
it: Loom Lite onto a ClickHouse server, a self-managed ClickHouse onto ClickHouse Cloud,
a ClickHouse deployment onto ClickHouse and Postgres, and a ClickHouse and Postgres
deployment onto ClickHouse Cloud and ClickHouse Managed Postgres. Loom moves the data
itself, table by table, with no dump files and no client tools of the databases. The
design is in [deployment moves](../architecture/deployment-moves.md).

A move keeps the deployment as it is: its orgs, users, tokens, keys, history and settings,
and the service-level minutes in `loom_telemetry` the SLO dashboards read.
To bring two installations together, merge one into the other with
[`loom instance merge`](consolidation.md#merge-another-installation-in-one-command).

## The shapes a deployment takes

| Shape                 | Stores                                                                                  |
| --------------------- | --------------------------------------------------------------------------------------- |
| `lite`                | Loom Lite: embedded chDB in one data directory                                          |
| `clickhouse`          | a ClickHouse server: the bundled container, a self-managed server or ClickHouse Cloud   |
| `clickhouse+postgres` | ClickHouse beside the [Postgres memory authority](postgres.md), self-managed or managed |

A deployment moves up this list or sideways (to another ClickHouse, another Postgres or
both), never down: no move takes a deployment from Postgres back to ClickHouse alone, or
from a server back to Lite.

| From                  | To                                     | Command                                 |
| --------------------- | -------------------------------------- | --------------------------------------- |
| `lite`                | `clickhouse`                           | `--to-clickhouse URL`                   |
| `lite`                | `clickhouse+postgres`                  | `--to-clickhouse URL --to-postgres DSN` |
| `clickhouse`          | another ClickHouse (ClickHouse Cloud)  | `--to-clickhouse URL`                   |
| `clickhouse`          | `clickhouse+postgres`, same ClickHouse | `--to-postgres DSN`                     |
| `clickhouse`          | `clickhouse+postgres`, new ClickHouse  | `--to-clickhouse URL --to-postgres DSN` |
| `clickhouse+postgres` | new ClickHouse and new Postgres        | `--to-clickhouse URL --to-postgres DSN` |
| `clickhouse+postgres` | new Postgres, same ClickHouse          | `--to-postgres DSN`                     |

## Where a deployment stands

`loom deployment status` prints the deployment's shape, each store (its address and version,
never a credential), where live memory is kept, the moves and absorbs its stores took part
in, the absorbs begun here that have not landed, the moves open to it, and the ways to
bring another installation into it ([absorb or merge](consolidation.md)), each with its
command. A platform admin reads the
same in the dashboard under
**Deployment › Stores and moves**, and over the API as
[`deployment.status`](../reference/operations/deployment.md#deploymentstatus); with auth
off, as on Loom Lite, the page and the op answer the one user. No page or op starts a move: it
runs from the CLI with every process of the deployment stopped. An absorb also runs from the
dashboard and the API ([absorb from the dashboard](consolidation.md#absorb-from-the-dashboard-or-the-api)).

## Before you move

- **Upgrade first, then move.** An upgrade keeps a deployment's type and a move changes
  it, never both at once. The move runs with the build the deployment already runs: it
  reads each store's migration ledger and refuses stores at another version, and it
  prepares the target with the same build. A deployment on an older release is
  [upgraded](upgrades.md) in place first, on the type it has. For example, a ClickHouse
  deployment on the previous release line upgrades on ClickHouse, and then moves to
  ClickHouse and Postgres. A table rebuild that upgrade ran leaves its rollback copy,
  `loom.<table>_pre_rebuild`, on the source: the move copies the table and leaves the
  copy there.
- **Stop every process of the source.** The move refuses while one serves (it reads
  `loom.instances`, in the source's Postgres too under the Postgres authority, where its
  processes beat), and Loom Lite's lock refuses while Lite runs. A `loom` command writes
  no heartbeat there, so the check cannot see one: run none that writes to the source
  until the move ends (the chart's analytics export only reads). A pre-copy pass made
  while the source serves shortens the stop (below).
- **Give it empty targets.** The target ClickHouse database and the target Postgres
  database hold no Loom deployment: the move refuses one that holds memory, documents,
  namespaces or an audit log, since that is another deployment. A database a previous run
  of the same move left half copied is resumed.
- **Pass passwords in the environment.** `LOOM_MOVE_CH_PASSWORD` holds the target
  ClickHouse password when the URL carries none, and `LOOM_MOVE_PG_DSN` the target DSN, so
  neither shows in the process list.
- **Let the target user prepare its server.** The move runs `loom ch-setup` on the target,
  which creates Loom's reader and analyst users and their row policies: name a user that
  can (on ClickHouse Cloud, the service's `default` user).

Every move below (`loom deployment move`, `clickhouse-loom-lite --move`) prints its plan
and writes nothing without `--apply`, except the release (`--release-source`), which
writes at once and takes no `--apply`.

## Loom Lite to a ClickHouse server

Stop Lite, then move its data directory with `clickhouse-loom-lite --move`
(`loom lite --move` with the `loom` CLI), which runs the move under Lite's own settings
file and root secret:

```bash
LOOM_MOVE_CH_PASSWORD=... \
  clickhouse-loom-lite --move --to-clickhouse https://default@abc123.us-east-1.aws.clickhouse.cloud --apply
```

Add `--to-postgres DSN` (or set `LOOM_MOVE_PG_DSN`) to move straight to ClickHouse with
the Postgres memory authority, and `--path` for a data directory other than the default.
`loom deployment move` run against Lite's directory without Lite's key refuses and names
this command.

A ClickHouse URL reads `https://user@host[:port][/database]`: `https` is TLS on port 8443
by default (ClickHouse Cloud), `http` plain on 8123; the database defaults to `loom`. For
the bundled container of the standalone install, the URL is
`http://loom@localhost:8123/loom`.

At the end the move prints the settings that start Loom on the target, in place of Lite's.
The root secret is the one in Lite's `loom.key` (unless `LOOM_JWT_SECRET` was set for
Lite): set it as `LOOM_JWT_SECRET`, so every token Lite issued still verifies. Lite with
auth off and no `LOOM_SEALING_SECRET` seals the credentials saved in it under that root
secret, so the settings name it as `LOOM_SEALING_SECRET` too, and the target opens them;
to turn auth on there, keep `LOOM_SEALING_SECRET`, give `LOOM_JWT_SECRET` a new value and
run `loom signing-key record-root && loom deployment publish --yes` with it, as for any
[new root secret](deployment.md#identity-and-authentication), before the target starts;
the tokens Lite issued stop verifying. A Lite that set a sealing root names that one.

## A self-managed ClickHouse to ClickHouse Cloud

Stop the deployment (with Docker Compose, `docker compose stop loom`, which leaves the
bundled ClickHouse running), then run the move from a process configured as the
deployment is, for example inside the Loom container:

```bash
LOOM_MOVE_CH_PASSWORD=... \
  loom deployment move --to-clickhouse https://default@abc123.us-east-1.aws.clickhouse.cloud --apply
```

Then point the deployment at the printed settings (`LOOM_CH_HOST`, `LOOM_CH_PORT`,
`LOOM_CH_USER`, `LOOM_CH_PASSWORD`, `LOOM_CH_SECURE`) and start it. A
`LOOM_CH_ANALYST_HOST` names a second compute on the source's storage: the move's own
steps run with it empty, and the printed settings say to clear it, or to name a compute
on the target's storage. The root secret and the embedding model stay as they were: the
target holds the deployment's published configuration, and a process with another one
refuses to start. The sealing root (`LOOM_SEALING_SECRET`, or `LOOM_SEALING_KMS_KEY` with
its command) stays as it was too, and so does `LOOM_SEALING_SECRET_PREVIOUS` while a
reseal is unfinished: a stored credential opens only under the root that sealed it.

## Adding Postgres

A ClickHouse deployment takes the Postgres memory authority with the move: on the
deployment's own ClickHouse, name the Postgres alone; to move ClickHouse at the same time,
name both.

```bash
LOOM_MOVE_PG_DSN=postgres://loom:...@pg.example.com:5432/loom \
  loom deployment move --apply
```

The schema changes with the authority. Postgres becomes the authority for live memory,
the knowledge heads, refusals, idempotency answers, the erasure ledger and the state the
first Postgres boot carries over (signing keys, working memory, queues and jobs), and
ClickHouse keeps history, projections, vectors and analytics
([storage authority](../architecture/storage-authority.md)). The move runs the offline
switch, `loom authority switch`
([the offline switch](../architecture/authority-migration.md#the-offline-switch)): it
refuses while an erasure will still run or a document ingestion is unfinished (start the
deployment until they end), and while the deployment's own org directory holds an org
suspended, being deleted or deleted, which the Postgres authority does not read (the
refusals below say what settles each; a deleted one takes `--forget-deleted-orgs` once
its tokens are revoked). It copies and verifies every scope's memory, writes what
Postgres holds, and then records the Postgres authority in both stores. The ClickHouse
tables keep the partitions they had.

A deleted org's tokens are revoked by subject in that org, before the move:
`loom revoke-token --subject <name> --org <org>`. For a stopped Loom Lite directory, run
it on the directory with the settings file Lite reads and the sealing root Lite starts
with, which opens the model settings saved in the dashboard: the `LOOM_SEALING_SECRET`,
or `LOOM_SEALING_KMS_KEY` with its `LOOM_SEALING_KMS_COMMAND`, that Lite is given, in
`loom.env` or its environment, or with auth off and neither given, its signing root
(`LOOM_JWT_SECRET`, else the directory's `loom.key`). The `loom` command
comes with Lite, and uvx runs it as
`uvx --python 3.13 --from clickhouse-loom-lite==<version> loom`, at the version Lite
runs:

```bash
export LOOM_STORAGE=chdb LOOM_CHDB_PATH=<dir> LOOM_ENV_FILE=<dir>/loom.env
# Auth off, no sealing root and no LOOM_JWT_SECRET given: the root is loom.key.
export LOOM_SEALING_SECRET="$(cat <dir>/loom.key)"
loom revoke-token --subject <name> --org <org>
```

Then move again with `--forget-deleted-orgs`, which `clickhouse-loom-lite --move` and
`loom lite --move` take too.

For the [SQL views](../reference/sql-surface.md), ClickHouse also needs a route to
Postgres. When Loom runs on the host and connects to a published port on
`127.0.0.1`, that address inside the ClickHouse container leads back to ClickHouse.
On a shared Compose network with a service named `postgres`, set
`LOOM_SQL_SURFACE_PG_HOST=postgres:5432` for the move and keep it on the target.
If the move reports that the SQL surface admits no row, correct the address or
grants and run `loom migrate` on the target. The authority switch can succeed
while the views remain closed.

Start the deployment again with `LOOM_STORAGE_AUTHORITY=postgres` and `LOOM_PG_DSN`. A
Postgres with no synchronous standby needs `LOOM_PG_DURABILITY=local`
([durability](postgres.md)); ClickHouse Managed Postgres with its HA standbys keeps the
default. A process without the Postgres settings then refuses to start.

## ClickHouse and Postgres to ClickHouse Cloud and ClickHouse Managed Postgres

Name both targets; Postgres alone moves only Postgres:

```bash
LOOM_MOVE_CH_PASSWORD=... \
LOOM_MOVE_PG_DSN='postgres://loom:...@<managed host>:5432/loom?sslmode=verify-full&sslrootcert=ca.crt' \
  loom deployment move --to-clickhouse https://default@abc123.us-east-1.aws.clickhouse.cloud --apply
```

The target Postgres is prepared with this build's Postgres migrations, then every table of
schema `loom` is copied with `COPY` and checked, and every sequence takes the source's
value. The Postgres major versions may differ. The copied authority record then takes the
next epoch on the target: a process whose `LOOM_PG_DSN` still names the source Postgres
finds another epoch than its ClickHouse records and refuses to start, and so does a move
of those stores.

The copy turns each table's triggers off while it empties and fills it, which only the
table's owner may do, so the move's role owns the target's tables. That includes the
governance journal, whose triggers refuse every other change: give the journal to its own
owner role ([governance journal store](backup-and-recovery.md#governance-journal-store))
after the move, as on the source.

## A large deployment

- **Pre-copy while it serves.** `--allow-live` copies every ClickHouse table while the
  source still serves, and records each partition with the parts it was read from. Stop
  the source, then run the same command without `--allow-live`: it copies again only the
  partitions whose parts changed since, then completes the move. Run the pre-copy as often
  as you like; each pass copies what changed. A move that keeps the ClickHouse
  (`--to-postgres` alone) copies no ClickHouse table and refuses `--allow-live`.
- **Resume.** A run that stops (a lost connection, a full disk) is run again with the same
  arguments: it finds the move under one id in the source's record and the target's, and
  copies only what it did not verify. The record names the target Postgres by the port the
  driver connects to, which for a URL that names none is `PGPORT`, else 5432: run it again
  with the same `PGPORT`, or a run naming the same URL is refused as another target.
  Postgres is copied whole on each run until the move gives the target its next epoch; it
  holds the live state and is small beside ClickHouse. Once the targets took the move over
  (the next epoch on both, or a switch to Postgres begun on the target ClickHouse), they
  are the deployment's, and a rerun copies nothing into them; before that, a rerun refuses
  while a process serves from what it copies into, and refuses a target Postgres that
  records another deployment. A move that keeps the ClickHouse resumes past the authority
  record it already wrote there: a switch to Postgres frozen or done, or the next epoch of
  a move of the Postgres alone. The source's ClickHouse records the move from before its
  first copy: until it finishes, a run naming another target is refused.
- **Abandon.** A move whose target is gone, or turned out to be the wrong one, is
  forgotten with `loom deployment move --abandon --apply` (`--move --abandon --apply` for
  Loom Lite), which deletes its record on the source's ClickHouse; without `--apply` it
  lists the move. It is refused once the move wrote the record it moves to there (a
  switch frozen, the next epoch of a move of the Postgres alone): the target serves the
  deployment from then on, and the move finishes with a run naming it. It is refused too
  while a switch to Postgres has marked a copy of the memory (`loom.authority_copy`,
  which `loom authority switch --abort` keeps): run `loom authority switch --abort` if
  ClickHouse records `migrating`, then `loom authority migrate --abort` with
  `LOOM_PG_DSN` naming the copy's Postgres, which empties the copy and deletes the mark,
  as for an abandoned pre-copy. Both need that Postgres: when it is gone, delete the
  marker's row and record `clickhouse` above the freeze by hand, as the
  [authority migration](../architecture/authority-migration.md#--apply) describes for a
  copy whose Postgres is gone.
  What the move copied stays on its target: start nothing on it, and empty or drop it
  before a move names it again, which refuses it until then.
- **Parallelism.** `--parallel N` copies N tables at once (default 4). Each partition is
  read from the source and written to the target as it arrives, compressed; the move's
  host holds no copy.
- **Verification.** Each partition is checked by its row count and a sum of row hashes on
  both sides (`--verify hash`, the default). `--verify count` checks counts alone, for a
  table whose hash takes too long to read.

## After the move

The source keeps its copy: nothing is deleted from it. It records the move and refuses to
serve that copy from then on, naming the target, so two copies of one deployment never
serve at once. A build without `loom deployment move` does not read that record: keep the
source's servers stopped rather than start an older image on its stores. To serve the
source again (the target was thrown away, say):

```bash
loom deployment move --release-source
```

A Loom Lite source is released under Lite's own settings, while Lite is stopped:
`clickhouse-loom-lite --move --release-source` (`loom lite --move --release-source` with
the `loom` CLI), with the `--path` Lite runs on when it is not the default. Lite's refusal
and the move's last line name that command with the directory.

A move onto another ClickHouse server or database (`--to-clickhouse`) leaves the users of
the [SQL surface](../reference/sql-surface.md) behind: they are ClickHouse users of the
source's server, which no table holds, so their grants move with the rows while the users
stay on that server, still reading the source's copy, which no later erasure on the
target reaches. A move that keeps the ClickHouse (`--to-postgres` alone) keeps the
users, and its `loom migrate` step points their views at the target Postgres, through a
Postgres role of the surface's own. Loom makes that role there when its own role can
create roles; otherwise the step reports the surface closed, every user reading no row,
with the statements an admin runs on the target before `LOOM_SQL_SURFACE_PG_PASSWORD` is
set to the role's password and `loom migrate` runs again. The move's steps take this
process's environment, where a variable wins over the settings file, so before it set
`LOOM_SQL_SURFACE_PG_HOST` and `LOOM_SQL_SURFACE_PG_CA_PEM` for the target Postgres, or
set them empty. A `LOOM_SQL_SURFACE_PG_PASSWORD` is the password of a role an admin made
on the source, which Loom never makes: an admin makes that role on the target with the
same password, or set it empty for Loom to make its own there. Before a move to
another ClickHouse, `loom sql-access list` on the source names each user
with its views. After it, `loom sql-access revoke --user <user>` with the source's
settings takes the user's grants there and drops the user, also when the target is on
the same server, and then
`loom sql-access grant --user <user> --org <org> --namespaces <namespaces> --views <views>`
on the target makes it again, with a new password it prints once. On a server another
Loom deployment also uses, a SQL user of that name may be that deployment's, which the
grant would give the org: pick a name it does not use.

Document originals held in ClickHouse (`loom.document_blobs`, with the default
`LOOM_DOCUMENT_OBJECT_STORE=clickhouse`) move with the rows. A deployment that keeps them in
an S3 bucket (`LOOM_DOCUMENT_OBJECT_STORE=s3`) keeps that bucket: start the target with the
same bucket settings.

## What a move refuses

| Refusal                                                                                                          | What to do                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| ---------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `this deployment moved to <target> at <time>`                                                                    | run the move with the target's settings, or `--release-source` first if the target is gone                                                                                                                                                                                                                                                                                                                                                                                                     |
| `this deployment's orgs were absorbed into the deployment on <target> at <time>`                                 | an absorb took every org of the source, which that deployment serves: retire the source. One deployment serves each org: under the ClickHouse authority with auth on, whose fence suspends the orgs there, `--release-source` to reuse it, then delete them with `org.delete`, or once that deployment no longer serves them (`org.update`, then `org.delete` there), then reactivate them with `org.update`; under the Postgres authority or with auth off, only once that deployment is gone |
| `this deployment's Postgres records deployment <id> epoch <n>, its ClickHouse ...`                               | name the Postgres the deployment's servers use now; the refusal says when a move of the Postgres alone left this one behind                                                                                                                                                                                                                                                                                                                                                                    |
| `this deployment's memory authority is <authority>`                                                              | set `LOOM_STORAGE_AUTHORITY` (and `LOOM_PG_DSN`) as the deployment's servers have them                                                                                                                                                                                                                                                                                                                                                                                                         |
| `this deployment's memory authority is being moved to Postgres`                                                  | a `loom authority switch` run outside a move stopped part way: finish it with `loom authority switch --apply`, or undo it with `--abort`                                                                                                                                                                                                                                                                                                                                                       |
| `a move of this deployment to <target> stopped part way`                                                         | run the move again naming that target: it resumes there; if that target is gone or wrong, `--abandon --apply` first                                                                                                                                                                                                                                                                                                                                                                            |
| `the move to <target> already wrote the record it moves to`                                                      | `--abandon` refuses: the target serves the deployment, so run the move again naming it, which finishes it                                                                                                                                                                                                                                                                                                                                                                                      |
| `processes serve from the target`                                                                                | stop them: the resumed move copies into the target again, until the target takes the move over                                                                                                                                                                                                                                                                                                                                                                                                 |
| `the target Postgres records deployment <id>, and this deployment is <id>`                                       | the resume names another deployment's Postgres: name the one the move began with                                                                                                                                                                                                                                                                                                                                                                                                               |
| `the target ClickHouse holds what the move <id> from <source> copied`                                            | an abandoned move, or another deployment's under way: give the move an empty database                                                                                                                                                                                                                                                                                                                                                                                                          |
| `a switch to Postgres marked a copy of this deployment's memory`                                                 | `--abandon` refuses: `loom authority switch --abort` if ClickHouse records `migrating`, then `loom authority migrate --abort` against the copy's Postgres, then abandon                                                                                                                                                                                                                                                                                                                        |
| `the move's target Postgres cannot be read`                                                                      | bring it back, or `--abandon --apply` the move                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `name the target Postgres by a URL with its host and database`                                                   | give the host and the database in the URL, or a local socket's directory as `?host=`, and no `service`                                                                                                                                                                                                                                                                                                                                                                                         |
| `PGPORT (…) is not a port, nor one port for each host of the target Postgres`                                    | unset `PGPORT` or set it to one port, or one per host: the driver reads it even where each host in the URL has its port. Or name the port in the query: `postgresql:///loom?host=pg&port=5432`                                                                                                                                                                                                                                                                                                 |
| `the source still serves`                                                                                        | stop every process, or pass `--allow-live` for a pre-copy pass                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `this move keeps the ClickHouse`                                                                                 | stop every process of the source and run the move without `--allow-live`                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `this deployment is not on this command's Loom version`                                                          | upgrade it in place first ([upgrades](upgrades.md)), then move it with the same build                                                                                                                                                                                                                                                                                                                                                                                                          |
| `this deployment runs a newer Loom version than this command`                                                    | run the move with the build the deployment runs                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `the target ClickHouse holds another deployment`                                                                 | give an empty database, or bring the two together with [`loom instance absorb`](consolidation.md)                                                                                                                                                                                                                                                                                                                                                                                              |
| `the target Postgres holds another deployment`                                                                   | give an empty database                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `no move goes from clickhouse+postgres down to clickhouse`                                                       | the ladder goes up only                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `erasures still to run`                                                                                          | start the deployment until they end, then stop it and move                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `this deployment's org directory holds <org> (<state>), ..., which the Postgres authority does not read`         | the Postgres authority reads no org directory, so each org suspended or being deleted there would serve again. With auth on (the org ops refuse with auth off), delete each suspended org with `org.delete`, or reactivate it with `org.update` only when no other deployment serves it (one an absorb gave away is served there), and serve the deployment until each deleting one reads `deleted` (`org.get`). Ten orgs are named and the rest counted (`org.list` with a `state`)           |
| `this deployment's org directory holds <org> (deleted), ..., whose refusal the Postgres authority does not keep` | a deleted org stays deleted, but Loom keeps no list of the tokens it minted, so an unexpired token of one would serve again: revoke them (`loom revoke-token`, [on Loom Lite too](#adding-postgres)), then run again with `--forget-deleted-orgs`                                                                                                                                                                                                                                              |
| `document ingestion jobs unfinished`                                                                             | let them end, or cancel them                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `the source Postgres belongs to a cell`                                                                          | a cell moves with `loom cell`                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `partition ... kept changing while it was read`                                                                  | a process still writes to the source: stop it                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `a table rebuild runs on the source, or stopped part way`                                                        | finish or clear it with the tool that made it (its `--dry-run` names the step)                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `the SLI roll-ups of ... all fold ...'s ledger`                                                                  | drop `sli_minute_refresh` in each database `LOOM_CH_TELEMETRY_DATABASE` does not name                                                                                                                                                                                                                                                                                                                                                                                                          |
| `an absorb begun here has not landed`                                                                            | land it with its last run, or abandon it ([consolidation](consolidation.md#absorb-a-whole-installation))                                                                                                                                                                                                                                                                                                                                                                                       |

## Where to use it

Where a person or a program reaches each operation of this page that is not served the same
way everywhere: the dashboard, the command line and MCP. HTTP and the five SDKs serve every
operation.

- `deployment.status` ([reference](../reference/operations/deployment.md#deploymentstatus)):
  in the dashboard under Deployment › Stores and moves; `loom deployment status`, which reads
  the stores itself, or `loom call deployment.status`. Not served over MCP: a platform admin
  reads it outside the chat.

## Related

- [Upgrades](upgrades.md), [backup and recovery](backup-and-recovery.md)
- [ClickHouse Cloud and Managed Postgres](clickhouse-cloud.md), [Postgres memory authority](postgres.md)
- [Moving orgs into another deployment](consolidation.md)
- [Deployment moves, the design](../architecture/deployment-moves.md)
