-- Person identities of turn-map participants: the person keys of each participant's own
-- verified identifiers, under the entity hash key (docs/architecture/entity-identity.md).
-- The column is the sorted union of the participants' keys; a speaker preview reads it to
-- find every participant whose stored identity names the person. Keys are written only
-- once every live replica runs this file (`person_identity.PERSON_IDENTITY_MIGRATION`),
-- so no older part holds one and the index needs no materializing.
ALTER TABLE loom.discussion_turns ADD COLUMN IF NOT EXISTS `person_keys` Array(String) DEFAULT [];
ALTER TABLE loom.discussion_turns ADD INDEX IF NOT EXISTS idx_person_keys person_keys TYPE bloom_filter(0.01) GRANULARITY 4;
