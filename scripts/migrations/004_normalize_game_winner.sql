-- Store the winner once by pointing at their game_performance row. Winner names,
-- deck names, and seat numbers remain point-in-time snapshots on that row.
BEGIN;

ALTER TABLE games
    ADD COLUMN IF NOT EXISTS winner_performance_id INT;

UPDATE games AS g
SET winner_performance_id = (
    SELECT p.id
    FROM game_performance AS p
    WHERE p.game_id = g.id
      AND lower(btrim(p.player)) = lower(btrim(g.winner_player))
      AND (
          g.winner_deck IS NULL
          OR btrim(g.winner_deck) = ''
          OR lower(btrim(p.deck)) = lower(btrim(g.winner_deck))
      )
    ORDER BY CASE
        WHEN btrim(p.seat_position) = btrim(g.winner_seat_position) THEN 0
        ELSE 1
    END, p.id
    LIMIT 1
)
WHERE g.winner_player IS NOT NULL
  AND btrim(g.winner_player) <> ''
  AND g.winner_performance_id IS NULL;

DO $$
BEGIN
    IF EXISTS (
        SELECT g.id
        FROM games AS g
        JOIN game_performance AS p ON p.game_id = g.id
        WHERE g.winner_player IS NOT NULL
          AND btrim(g.winner_player) <> ''
          AND lower(btrim(p.player)) = lower(btrim(g.winner_player))
          AND (
              g.winner_deck IS NULL
              OR btrim(g.winner_deck) = ''
              OR lower(btrim(p.deck)) = lower(btrim(g.winner_deck))
          )
        GROUP BY g.id
        HAVING count(*) > 1
           AND count(*) FILTER (
               WHERE btrim(p.seat_position) = btrim(g.winner_seat_position)
           ) <> 1
    ) THEN
        RAISE EXCEPTION
            'Winner rows are ambiguous for one or more games; no columns were removed';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM games
        WHERE winner_player IS NOT NULL
          AND btrim(winner_player) <> ''
          AND winner_performance_id IS NULL
    ) THEN
        RAISE EXCEPTION
            'Could not match every recorded winner to a game_performance row; no columns were removed';
    END IF;
END
$$;

ALTER TABLE game_performance
    ADD CONSTRAINT game_performance_game_id_id_key UNIQUE (game_id, id);

-- The unique index above starts with game_id and replaces this narrower index.
DROP INDEX IF EXISTS idx_game_performance_game_id;

ALTER TABLE games
    ADD CONSTRAINT games_winner_performance_same_game_fkey
    FOREIGN KEY (id, winner_performance_id)
    REFERENCES game_performance(game_id, id)
    DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE games
    DROP COLUMN winner_seat_position,
    DROP COLUMN winner_player,
    DROP COLUMN winner_deck;

COMMIT;
