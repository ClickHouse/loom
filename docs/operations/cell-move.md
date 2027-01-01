# Move an org between cells

`loom cell move` moves one org from the cell that holds it (C1) to another cell (C2) of the
same deployment. How each step works, and what the org's users see, is in [moving an
org](../architecture/cells.md#moving-an-org).

Run every command with C2's own configuration (`LOOM_CELL` naming C2, its stores and the
router operator credential) and pass C1's env file with `--source-env`: a file of your own,
mode 0600, in a directory only you open. Both cells run the Postgres authority. A command
that exits 4 had an unknown outcome: run the same command again.

## Before you start

- Every live process of both cells runs a build that reads a move's states; `plan` names any
  that does not.
- C2 runs the same ClickHouse version as C1 and the same Postgres major or a newer one. On a
  newer major the copy runs in Postgres's text format, the one `pg_dump` writes, and checks
  each unit by reading it back; a table whose rows read back differently stops `precopy`
  (exit 5), naming the table, before any window.
- C2 is serving, open and has room under its quota.
- The org has no upload job (`code_scip`, `code_paths`) whose parts are in C1's document
  bucket: a move copies no object. `plan` names them; each leaves with the upload jobs'
  30-day retention sweep.
- Each end-user issuer whose `orgs` match the org is in C2's
  `LOOM_JWT_END_USER_ISSUERS_JSON` too, with the same entry (its JWKS URL, keys and required
  claims) and `orgs` that match the org: its tokens go by their `org` claim to the org's
  cell, so from the flip C2 verifies them. `plan` names an issuer C2 lacks, and `apply`
  checks again before its drain.
- Every content namespace of the org is `active`, and C2 holds under the same id each of the
  org's dedicated shards and each pooled shard its namespaces sit on, and has backed each up
  since C1 last restored it or moved one of the org's namespaces onto it. Register each at
  C2 under its id and C1's target size, with the services C1 holds for a warehouse C2 has
  not registered, or move a namespace off a pooled shard only C1 holds to one both cells
  hold, before `plan`:

  ```bash
  loom content shard add --shard 281474976710657 --warehouse pool-1 --database pool_1 \
    --writer pool-1-writer:9440 --search pool-1-search:9440 \
    --target-bytes 3675000000000 --apply                             # at C2
  loom content shard add --dedicated --org acme --shard 281474976710660 \
    --warehouse acme-1 --database acme_1 --writer acme-1-writer:9440 \
    --search acme-1-search:9440 --target-bytes 7350000000000 --apply # at C2
  loom content move --namespace acme/docs --to 281474976710657       # at C1
  ```

  A warehouse whose ClickHouse Cloud service backs it up also takes `--cloud-service`.
  `shard add` registers a warehouse with one writer replica, so record at C2 the least
  replicas its writer service keeps, or C2's compaction does not wait for one that is down:
  `loom content warehouse set --warehouse pool-1 --writer-replicas 2 --apply`. C2's content
  backups start the first backup of each at their next hourly look and the next one every
  `LOOM_CONTENT_BACKUP_HOURS`, so after a namespace move onto a shard `plan` can wait that
  long, unless a ClickHouse Cloud service backs its warehouse up. `plan` names each
  namespace or shard that is not ready, with the command that registers a missing shard
  ([content shards](../architecture/cells.md#content-shards)). Removal deletes C1's backups
  of the dedicated shards, at C1's `LOOM_CONTENT_BACKUP_DESTINATION`, with the credentials
  it runs with. C1's batch logs of the org written before its upgrade to this build name no
  org, and `plan` refuses until their 9-day TTL has dropped them.

- The org is not a configured org of the first cell, which keeps them. A later cell's
  configured org moves as [below](#a-configured-org-of-a-later-cell).
- Plan the backups: removal waits for a backup of each of C2's stores that started an hour
  or more after the flip.

## Move the org

1. Check the move, changing nothing:

   ```bash
   loom cell move plan --org acme --to c2 --source-env ~/cells/c1.env
   ```

2. Copy the org while C1 serves it. Run it again to catch up before the window:

   ```bash
   loom cell move precopy --org acme --to c2 --source-env ~/cells/c1.env
   ```

3. Fence, copy what changed and flip. Writes pause for the window; `--max-window` bounds it,
   and a run that cannot fit lifts and leaves C1 serving (exit 3):

   ```bash
   loom cell move apply --org acme --to c2 --source-env ~/cells/c1.env --max-window 120
   ```

4. Back up C2's Postgres and ClickHouse. Once each backup that started an hour or more after
   the flip has finished, record them, with the starts from each backup's own metadata:

   ```bash
   loom cell move backed-up --org acme --to c2 \
     --postgres-start 2026-01-05T13:10:00+00:00 --postgres-backup base-0042 \
     --clickhouse-start 2026-01-05T13:12:00+00:00
   ```

5. Delete the org's copy at C1 and end the move:

   ```bash
   loom cell move remove --org acme --to c2 --source-env ~/cells/c1.env
   ```

   `remove` prints the tables it emptied.

`loom cell move status --org acme` prints the org's moves and C2's copied units at any
point. Before the flip, `loom cell move abort` ends the move and deletes C2's copy.

## A configured org of a later cell

An org a later cell's configuration names (its `LOOM_OIDC_JIT_ORG`, its open sign-up org,
its `LOOM_CODE_ORG` or an org its operator code or tracker entries name) moves once C1's
configuration no longer names it, since after the flip C1's updates would refuse an org
placed on C2. `plan` and `precopy` accept it and name the step; the drain, the seal and the
flip refuse while C1's current or pending configuration names it.

1. `plan` and `precopy` as above.
2. Drop the org from C1's configuration, then finish the update. Its placement and its row
   stay, so C1 serves it as any other org until the flip:

   ```bash
   loom cell update --cell c1 --config c1-without-acme.yaml
   loom cell update --cell c1 --finish
   ```

3. `apply` as above.
4. Name the org in C2's configuration, then finish the update:

   ```bash
   loom cell update --cell c2 --config c2-with-acme.yaml
   loom cell update --cell c2 --finish
   ```

From C1's finish until C2's, no cell's configuration names the org, so its role is off for
the two updates and the apply, not the precopy:

- as `LOOM_OIDC_JIT_ORG`, a person signing in through the identity provider is not added to
  it;
- as the open sign-up org, a sign-up does not land in it;
- as `LOOM_CODE_ORG`, or named by an operator code or tracker entry, the workers those
  settings drive write nothing into it.

A first cell keeps its configured orgs: move its other orgs out instead.

## Retire a cell

Once every org a later cell held has moved away or been deleted, take the cell out of
service with its own configuration (`LOOM_CELL=c1`, its stores and the router operator
credential):

```bash
loom cell limit --cell c1 --closed
loom cell retire --cell c1
```

`retire` reads what c1 still holds and refuses, naming what clears it, while an org is
counted on c1 or placed on it and not deleted, a move names c1, c1's configuration names an
org, or rows or bucket objects of an org it held are left. A deleted org's rows and objects
go with its deletion, and a moved org's rows with its `loom cell move remove`. A moved org's
objects are deleted by hand: `remove` deletes none, and no row of c1 or c2 names them, since
a move refuses an org whose rows name an object in c1's bucket. `retire` prints the moved
and deleted orgs it counted.

Then stop c1's processes (uninstall its release), and delete c1's Postgres service and its
document bucket or its prefix in a shared one; keep its ClickHouse service until the moved
orgs' audit rows there reach their retention. A retired cell's name is not registered again,
and a first cell is never retired.

## When a cell is restored

A restore of either cell while a move names it stops the move: `loom cell restore` seals the
org's row at that cell and prints
`loom cell move recover --org acme --to c2 --source-env <file>`; run it with C1's env file
in place of `<file>`, as below. Give the restore the point of each store you restored, and
only those: a store given no point is taken as one the restore left as it was, with every
write it took. After a restore of C2's Postgres alone:

```bash
loom cell restore --cell c2 --postgres-point 2026-01-05T13:10:00+00:00
loom cell move recover --org acme --to c2 --source-env ~/cells/c1.env
```

`recover` ends a move that had not flipped as `abort` does. After the flip it makes C2 the
authority and copies the org from C1 again into each of C2's stores that may lack the copy,
and into no other; once `remove` has started it stops instead (exit 5) and names the backup
to restore that store from. A `recover` that stops partway runs again; once it answers that
no restore stopped the move, `abort` ends a move that had not flipped. After a copy again,
record new backups of C2 that started an hour or more after `recover` ended, then run
`backed-up` and `remove` as above.

A cell restored after its moves ended settles each org's row by its placement. It runs
removal's deletes again for each org that moved away, unless three things hold: the org's
row came back as removal leaves it, `moved` with no move; the row's last change lies an hour
or more past the opening of the org's last ended move that named the cell, `done` or
aborted, in either direction; and ClickHouse was not restored, or its backup started an hour
or more after that change ([restoring a cell a move
names](../architecture/cells.md#restoring-a-cell-a-move-names)). So give the points of the
stores you restored. Each org whose rows it deletes again lengthens the run, so give
`--wait` room for them. Its answer lists each org whose row it settled `moved` in
`orgs_moved_away`, and those whose rows it deleted again in `orgs_emptied_again`. It refuses
a backup that may lack the copy of an org moved to it less than an hour before the restored
points; restore from a later backup, or name each org whose writes since its move you accept
to lose with `--accept-loss acme`.

## What `loom doctor` reports

- `cell_move_sealed`: an org's row has stayed sealed past an `apply` window. Read
  `loom cell move status`, then run `apply`, `abort` or `recover`.
- `cell_move_removal`: a move flipped days ago and C1 still holds the copy. Record the
  backups and run `remove`.
- `cell_move_constraints`: a constraint of a move no row names is left on the cell's tables.
  Run the move's `abort` or `remove` again, or `loom cell restore`.
