-- Archidekt deck links are derived from archidekt_deck_id and need not be stored.
-- Run after 003_archidekt_folders.sql has backfilled IDs from existing URLs.
BEGIN;

-- 003 assigns an ID only to the canonical row when legacy data contains the
-- same owner's deck more than once. Give duplicate retained rows distinct,
-- archived labels before their old URLs disappear; game snapshots keep their
-- original names and remain linked to their original deck rows.
WITH ranked AS (
    SELECT id,
           row_number() OVER (
               PARTITION BY owner_id, substring(archidekt FROM '/decks/([0-9]+)')
               ORDER BY row_order, id
           ) AS duplicate_number
    FROM decks
    WHERE archidekt ~* '(^|/)decks/[0-9]+'
)
UPDATE decks AS d
SET deck_name = d.deck_name || ' [archived duplicate ' || d.id || ']',
    archived = TRUE
FROM ranked AS r
WHERE d.id = r.id
  AND r.duplicate_number > 1
  AND d.archidekt_deck_id IS NULL;

ALTER TABLE decks
    DROP COLUMN IF EXISTS archidekt;

COMMIT;
