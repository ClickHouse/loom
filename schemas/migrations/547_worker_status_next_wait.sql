-- The wait a worker's loop chose after each pass (supervisor._record_status_row names each
-- kind). A restart counts the first pass from the newest pass's wait
-- (docs/reference/workers.md#how-workers-run, supervisor._delay_until_due). A row written
-- before this file takes the wait the restart counted until now, 0 for a cut pass that was
-- no rerun and the row's interval for any other, except a private row, which kept no
-- interval and reads 0. No sort key changes and the table has no projection: the ALTER
-- changes metadata only.
ALTER TABLE loom.worker_status
    ADD COLUMN IF NOT EXISTS `next_wait_s` Float32
        DEFAULT if(status = 'cancelled' AND trigger != 'rerun', 0, interval_s);
