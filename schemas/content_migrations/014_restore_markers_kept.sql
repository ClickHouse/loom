-- The restores' markers, `pass_sets` partition 0, leave only with their namespace's drop: a
-- masking run that starts after a legal hold of any length still finds the marker of a
-- restore that did not land (docs/architecture/content-shards.md#the-masking-pass). The TTL
-- still removes an abandoned run's keys. The new TTL removes fewer rows than the old one, so
-- no part is rewritten for it.
ALTER TABLE pass_sets MODIFY TTL toDateTime(ins_time) + toIntervalDay(30) DELETE WHERE run != 0
SETTINGS materialize_ttl_after_modify = 0;
