-- Player display order now follows the stable players.id primary key.
BEGIN;

ALTER TABLE players
    DROP COLUMN IF EXISTS sort_order;

COMMIT;
