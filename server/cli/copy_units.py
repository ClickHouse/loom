"""What the two copy commands share: `loom authority migrate`'s pre-copy
(`server/cli/authority_mover.py`) and `loom cell move`'s copy between cells
(`server/cli/cell_move_copy.py`). Each records a ClickHouse unit's fingerprint in the
current form (`FORM`) and reads its units under `READ_SETTINGS`."""

from __future__ import annotations

from server.core.cell_ch import WHOLE_SETTINGS

# The fingerprint's form, which prefixes each recorded one: a partition holding one in
# another form is read again even when its part set did not change.
FORM = "f1"
# A copy's reads: its thread cap; on a replicated table, the inserts written with a quorum
# (on SharedMergeTree, every committed insert); FINAL folding a key's rows across
# partitions, as a delete and a later write of the key put its heads in two months; and the
# whole result, whatever a profile sets (`cell_ch.WHOLE`).
READ_SETTINGS = (
    "max_threads = {threads:UInt32}, select_sequential_consistency = 1, "
    f"do_not_merge_across_partitions_select_final = 0, {WHOLE_SETTINGS}"
)
