-- Mulligan types are no longer collected or displayed.
-- Existing historical values in this column are intentionally removed.
BEGIN;

ALTER TABLE games
    DROP COLUMN IF EXISTS mulligan_type;

COMMIT;
