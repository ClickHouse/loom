-- A question asked after a per-item read names its readers when it is kept: its person and
-- the token subject that asked it (docs/architecture/labels.md, "Questions"). A task row
-- or event whose `readers` is set is served, listed and counted only to a request whose
-- identities it names; `[]`, every other row's value, leaves the row to its line alone.
-- A question's events carry the question's readers.
--
-- This file's number is the question line gate (label_scope.QUESTION_READERS_MIGRATION):
-- a build that predates it serves a question's text with no check of its line, so no
-- question, and no answer, carries an item until every live process runs it.
ALTER TABLE loom.tasks
    ADD COLUMN IF NOT EXISTS `readers` Array(String) DEFAULT [];

ALTER TABLE loom.task_events
    ADD COLUMN IF NOT EXISTS `readers` Array(String) DEFAULT [];
