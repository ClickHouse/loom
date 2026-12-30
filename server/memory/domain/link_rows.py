"""The order in which a read judges a key's rows in the link and turn tables.

`loom.memory_belief_sources` and `loom.memory_evidence` are `ReplacingMergeTree(created_at)`
tables read with no `FINAL`. A read takes a key's newest row (`argMax` or `LIMIT 1 BY`) and
judges the key by that row's tombstone flag. `created_at` is whole seconds. Of two rows in
one second, `argMax` keeps the first it meets, a sort leaves them in no set order, and a
merge keeps the one written last. So the order itself has to break a tie (clickhouse.md).
"""

from __future__ import annotations

# A key's rows by second, with a tombstone above the live row of its second. A served read
# hides a tie until a merge keeps one row. A read that decides what to retire breaks a tie
# the other way, `(tombstoned_at IS NULL)`, since failing closed there means retiring.
TIE_TO_TOMBSTONE = "toUInt64(created_at) * 2 + (tombstoned_at IS NOT NULL)"
