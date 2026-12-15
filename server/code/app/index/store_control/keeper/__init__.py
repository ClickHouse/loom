# ruff: noqa: E501  (the phase table is a table)
"""The store control on Keeper: one KeeperMap key per repository's store, changed by
compare-and-set.

`loom.control_state` holds, per repository, under the `code_store/` prefix, one key whose `body` is the store's whole
control state (`state`): the registry entry, the members with their pin and toggle state and
the move, unpin or join step each is in, and whether the store is being retired. Every change
is `registry.mutate` (the generic `server.core.control_state.mutate`): read the key's `rev` and `body`, decide the new body from them, write it
with one strict compare-and-set on that `rev` (the same statement raises `rev` by one), and
when the key moved on decide again from the new read. The fence is the key's `rev`: a
toggle's switch is one write whose `rev` the fleet reports reading (`snapshot`, `fleet`)
before the step that drops what only the old mapping reads, and the member's entry lease
(`fence`) is held until then. Where the content changes as well the order is the key's intent
first, the content idempotently, the key's completion last (`membership`, `move`, `pin`): a
crash between leaves a key that names the unfinished step, and the sweep finishes it.
`control.KeeperStoreControl` is the one door; nothing outside this package, and
`server/code/store/index/store_control.py` which holds its statements, names the control
tables.

What no longer exists: the registry row stamped with a clock, the barrier row after the
switch, the version floors, the state rows beside the registry, the version a process
reports as the highest it read, the lease around every read-modify-write and the half-made
creation. What stays is what orders content against content: the entry lease between an
ingest pass and a toggle, and the store's lease between the writers and the reclaims of one
store's rows.

The phase table of round 5 (`R5S`, 22 rows), as the same steps are now. "can't occur": the
step is not separate any more. "sweep": a crash leaves a key that names the step and the sweep
(or the call's retry) finishes it. "remains": the step is content work or an entry lease, as
before.

| # | Phase | Now |
| --- | --- | --- |
| M0 | move queued | remains: ingest passes of the member take the entry lease; the member names the store |
| M1 | toggle `copy` recorded (`move._begin`) | one write of the key, the move's intent; `_moving_out_of` reads it in the same read as the member's entry, so a last reader's purge cannot miss it |
| M2 | `_copy_fenced`: entry lease, key read under it | remains: the entry is read under the lease; an inactive entry clears the toggle, `being_erased` defers the copy |
| M3 | `store_member` flag cleared | remains: a write outside the key, before the switch; the flag is read after the key |
| M4 | switch row landed, state still `copy` | can't occur: the mapping and the `switched` toggle are one write |
| M5 | state `switched`, version None | can't occur: the toggle carries the switch's `rev` from the write |
| M6 | barrier inserted, `switch_written` | can't occur: there is no barrier; the fence knows the `rev` the write will have before it is sent |
| M7 | fleet read it; drop rows, recount, clear state | sweep: `move._finish` repeats the idempotent drop and clears the toggle |
| R1 | retry finds `copy` and an entry naming no store | can't occur: the entry names no store only in the write that sets `switched` |
| R2 | `switched` with no version | can't occur: see M5 |
| P1 | pin: copy | remains: the copy is idempotent; a retry copies again |
| P2 | pin: switch, barrier, `_restat`, settle | one write of the key, then `_restat`; the fence is held until the fleet reported its `rev`; statistics are recounted by the next release or sweep |
| U1 | unpin: `_require_shareable`, `_in_step` | remains: checks of content under the entry lease |
| U2 | unpin: switch row, then state | can't occur: one write sets the mapping and the toggle |
| U3 | unpin: write landed, answer lost, no state | can't occur: the toggle is in the write; `mutate` reads it back and `pin._resume` finds it |
| U4 | `_resume` with no barrier | can't occur: see M5; `_resume` arms the fence from the toggle's `rev` |
| J | `join_store` | can't occur as a window: one write decided from a read that shows the store live, retiring (refused) or retired |
| B | `backfill_members` | the same as J |
| V | revival of a tombstoned store | the same as J, and a creation is a strict insert of the key named for the repository: two creations meet and one lands |
| F | `forget_member` | sweep: one write makes the member inactive and the store `retiring`, then the content is purged and recounted, then a second write retires the repository; a crash between is finished by the forget's retry or `reap_memberless` |
| R | `release_member` | remains: content under the store's lease; the members and the toggles it compares are one read of the key |
| E | erasure of a member | remains: `being_erased` makes passes skip it; the saga's release then forget |
"""
