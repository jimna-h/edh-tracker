-- Combine end-of-game mana rocks and dorks into one "other mana sources" count.
-- Preserve existing history by summing the two counts. If either old category was
-- infinite, the combined category is infinite as well and its numeric count is NULL.
BEGIN;

ALTER TABLE game_performance
    ADD COLUMN other_mana_sources INT,
    ADD COLUMN other_mana_sources_infinite BOOLEAN NOT NULL DEFAULT FALSE;

UPDATE game_performance
SET other_mana_sources_infinite = rocks_infinite OR dorks_infinite,
    other_mana_sources = CASE
        WHEN rocks_infinite OR dorks_infinite THEN NULL
        WHEN rocks IS NULL AND dorks IS NULL THEN NULL
        ELSE COALESCE(rocks, 0) + COALESCE(dorks, 0)
    END;

ALTER TABLE game_performance
    DROP COLUMN rocks,
    DROP COLUMN dorks,
    DROP COLUMN rocks_infinite,
    DROP COLUMN dorks_infinite;

COMMIT;
