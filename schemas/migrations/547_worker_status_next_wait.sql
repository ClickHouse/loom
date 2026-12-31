-- The wait a worker's loop chose after each pass (docs/reference/workers.md#how-workers-run):
-- its idle, behind, failed leg's, failure's or interval wait, 0 for a pass a stop cut that
-- was no rerun, the interval for a cut rerun. A restart runs the first pass that long after
-- the newest pass finished (status_store.LAST_PASSES_SQL). A row written before this file
-- reads the due time the restart counted until now: at once for a cut pass that was no
-- rerun, an interval after the finish for any other. No sort key changes and the table has
-- no projection: the ALTER changes metadata only.
ALTER TABLE loom.worker_status
    ADD COLUMN IF NOT EXISTS `next_wait_s` Float32
        DEFAULT if(status = 'cancelled' AND trigger != 'rerun', 0, interval_s);
