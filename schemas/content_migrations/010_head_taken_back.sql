-- `taken_back`: the head state of a version its writer took back, which leaves its document
-- with no head (docs/architecture/content-writers.md#epochs). Appending an enum value is a
-- metadata change, and `state` is in no key.
ALTER TABLE heads MODIFY COLUMN `state` Enum8('live' = 1, 'superseded' = 2, 'deleted' = 3, 'withdrawn' = 4, 'erased' = 5, 'taken_back' = 6);
