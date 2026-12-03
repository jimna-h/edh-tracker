-- Allow multiple folders per player and track each folder's deck membership.
-- Manual decks remain independently managed and aren't archived by folder sync.
BEGIN;

ALTER TABLE decks
    ADD COLUMN is_manual BOOLEAN NOT NULL DEFAULT TRUE;

CREATE TABLE player_archidekt_folders (
    id SERIAL PRIMARY KEY,
    player_id INT NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    folder_id TEXT NOT NULL,
    UNIQUE (player_id, folder_id)
);

CREATE INDEX idx_player_archidekt_folders_player_id
    ON player_archidekt_folders(player_id);

CREATE TABLE archidekt_folder_decks (
    folder_config_id INT NOT NULL REFERENCES player_archidekt_folders(id) ON DELETE CASCADE,
    deck_id INT NOT NULL REFERENCES decks(id) ON DELETE RESTRICT,
    PRIMARY KEY (folder_config_id, deck_id)
);

CREATE INDEX idx_archidekt_folder_decks_deck_id
    ON archidekt_folder_decks(deck_id);

-- Move the existing single configured folder to the new relation.
INSERT INTO player_archidekt_folders (player_id, folder_id)
SELECT id,
       CASE
           WHEN btrim(archidekt_folder_id) ~ '^\d+$' THEN btrim(archidekt_folder_id)
           ELSE substring(archidekt_folder_id FROM '/folders/([0-9]+)')
       END
FROM players
WHERE btrim(archidekt_folder_id) ~ '^\d+$'
   OR archidekt_folder_id ~* '/folders/[0-9]+';

-- Existing Archidekt-linked decks were managed by that configured folder.
INSERT INTO archidekt_folder_decks (folder_config_id, deck_id)
SELECT f.id, d.id
FROM player_archidekt_folders AS f
JOIN decks AS d ON d.owner_id = f.player_id
WHERE d.archidekt_deck_id IS NOT NULL;

UPDATE decks AS d
SET is_manual = FALSE
WHERE EXISTS (
    SELECT 1 FROM archidekt_folder_decks AS fd WHERE fd.deck_id = d.id
);

ALTER TABLE players
    DROP COLUMN archidekt_folder_id;

COMMIT;
