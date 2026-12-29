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
- C2 runs the same ClickHouse version as C1 and the same Postgres major or a newer one.
- C2 is serving, open and has room under its quota.
- The org has no upload job (`code_scip`, `code_paths`) whose parts are in C1's document
  bucket: a move copies no object. `plan` names them; each leaves with the upload jobs'
  30-day retention sweep.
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

## When a cell is restored

A restore of either cell while a move names it stops the move: `loom cell restore` seals the
org's row at that cell and prints `loom cell move recover --org acme --to c2`. Give the
restore the point of each store you restored, and only those: a store given no point is
taken as one the restore left as it was, with every write it took. After a restore of C2's
Postgres alone:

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

A cell restored after its moves ended settles each org's row by its placement, and deletes
again the rows of each org that moved away unless no move into the cell came after the org's
removal there and ClickHouse was not restored or its backup started an hour or more after
that removal, so give the points of the stores you restored. Each org whose rows it deletes
again lengthens the run, so give `--wait` room for them. It refuses a backup that may lack
the copy of an org moved to it less than an hour before the restored points; restore from a
later backup, or name each org whose writes since its move you accept to lose with
`--accept-loss acme`.

## What `loom doctor` reports

- `cell_move_sealed`: an org's row has stayed sealed past an `apply` window. Read
  `loom cell move status`, then run `apply`, `abort` or `recover`.
- `cell_move_removal`: a move flipped days ago and C1 still holds the copy. Record the
  backups and run `remove`.
- `cell_move_constraints`: a constraint of a move no row names is left on the cell's tables.
  Run the move's `abort` or `remove` again, or `loom cell restore`.
