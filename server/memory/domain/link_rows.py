"""The order in which a read judges a key's rows in the link and turn tables.

`loom.memory_belief_sources` and `loom.memory_evidence` are `ReplacingMergeTree(created_at)`
tables read with no `FINAL`. A read takes a key's newest row (`argMax` or `LIMIT 1 BY`) and
judges the key by that row's tombstone flag. `created_at` is whole seconds. Of two rows in
one second, `argMax` keeps the first it meets, a sort leaves them in no set order, and a
merge keeps the one written last. So the order itself breaks a tie, in one of two
directions (clickhouse.md).

A read that serves what it finds, or writes from it, takes `TIE_TO_TOMBSTONE`. A tie reads
as deleted, and a live row written last in its tombstone's second stays hidden until a
merge. A read for which a tie read as deleted would do what cannot be undone takes
`TIE_TO_LIVE`. A retirement would leave a link unretired, which a merge that kept the live
row would then serve. A label erasure would delete a turn that a link written again in its
retirement's second still names. A turn it keeps that a merge then leaves with no live link
is not found by its census or a rerun; an erasure that reaches the link's memory, by its
writer or its label, or an erasure of the namespace takes it.
"""

from __future__ import annotations

# A key's rows by second, the tombstone above the live row of its second.
TIE_TO_TOMBSTONE = "toUInt64(created_at) * 2 + (tombstoned_at IS NOT NULL)"
# A key's rows by second, the live row above the tombstone of its second.
TIE_TO_LIVE = "toUInt64(created_at) * 2 + (tombstoned_at IS NULL)"
