-- Each reader row's quiet bound, its writer's own `org_registry.quiet_s()`: how long it may
-- leave the row unwritten while it keeps reading, so a move judges a row by the settings of
-- its writer, as it judges `window_s` (migration 192), not by the mover's. NULL: written by
-- an earlier build.
ALTER TABLE loom.cell_readers ADD COLUMN IF NOT EXISTS quiet_s double precision;
