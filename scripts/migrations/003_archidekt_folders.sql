-- Store each player's Archidekt folder and sync decks by their stable Archidekt ID.
-- Existing deck URLs are parsed into IDs so folder sync can match current records
-- without changing their database IDs or game history.
BEGIN;

ALTER TABLE players
    ADD COLUMN IF NOT EXISTS archidekt_folder_id TEXT NOT NULL DEFAULT '';

ALTER TABLE decks
    ADD COLUMN IF NOT EXISTS archidekt_deck_id TEXT,
    ADD COLUMN IF NOT EXISTS archidekt_created_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS commander_options JSONB NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS selected_commander_id TEXT NOT NULL DEFAULT '';

WITH parsed AS (
    SELECT id,
           substring(archidekt FROM '/decks/([0-9]+)') AS archidekt_id,
           row_number() OVER (
               PARTITION BY owner_id, substring(archidekt FROM '/decks/([0-9]+)')
               ORDER BY row_order, id
           ) AS duplicate_number
    FROM decks
    WHERE archidekt_deck_id IS NULL
      AND archidekt ~* '(^|/)decks/[0-9]+'
)
UPDATE decks AS d
SET archidekt_deck_id = p.archidekt_id
FROM parsed AS p
WHERE d.id = p.id
  AND p.duplicate_number = 1;

CREATE UNIQUE INDEX IF NOT EXISTS idx_decks_owner_archidekt_id
    ON decks(owner_id, archidekt_deck_id)
    WHERE archidekt_deck_id IS NOT NULL;

COMMIT;
