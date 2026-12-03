-- Store optional player-facing deck nicknames and a stable link to the pilot.
-- Keep game_performance.player/deck/deck_owner as point-in-time snapshots.
BEGIN;

ALTER TABLE decks
    ADD COLUMN IF NOT EXISTS nickname TEXT NOT NULL DEFAULT '';

ALTER TABLE game_performance
    ADD COLUMN IF NOT EXISTS player_id INT
    REFERENCES players(id) ON DELETE SET NULL;

UPDATE game_performance AS gp
SET player_id = p.id
FROM players AS p
WHERE gp.player_id IS NULL
  AND p.name = gp.player;

CREATE INDEX IF NOT EXISTS idx_game_performance_player_id
    ON game_performance(player_id);

COMMIT;
