-- loom.run_checks gains the commit each check ran against: the sha its client sent, else
-- the head the reporting call or the run's live state named, lower-cased hex; '' when none
-- was known, as on every row stored before this column. A requirement's coverage reads it
-- to say whether its newest passing check ran on the run's current head. No memory content.
ALTER TABLE loom.run_checks
    ADD COLUMN IF NOT EXISTS `commit_sha` String DEFAULT '';
