-- Give each configured Archidekt folder a player-facing label.
BEGIN;

ALTER TABLE player_archidekt_folders
    ADD COLUMN folder_name TEXT NOT NULL DEFAULT '';

UPDATE player_archidekt_folders
SET folder_name = 'Folder ' || folder_id
WHERE btrim(folder_name) = '';

COMMIT;
