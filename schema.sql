-- Neon Postgres schema for EDH Tracker.
-- Run this once against a fresh Neon database before running
-- scripts/backfill_postgres.py.

CREATE TABLE players (
    id SERIAL PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    pfp_url TEXT NOT NULL DEFAULT ''
);

CREATE TABLE decks (
    id SERIAL PRIMARY KEY,
    owner_id INT NOT NULL CONSTRAINT decks_owner_id_fkey REFERENCES players(id) ON DELETE RESTRICT,
    deck_name TEXT NOT NULL,
    nickname TEXT NOT NULL DEFAULT '',
    art_url TEXT NOT NULL DEFAULT '',
    art_url_partner TEXT NOT NULL DEFAULT '',
    color_id TEXT NOT NULL DEFAULT '',
    exclude BOOLEAN NOT NULL DEFAULT FALSE,
    archived BOOLEAN NOT NULL DEFAULT FALSE,
    is_manual BOOLEAN NOT NULL DEFAULT TRUE,
    archidekt_deck_id TEXT,
    archidekt_created_at TIMESTAMPTZ,
    commander_options JSONB NOT NULL DEFAULT '[]'::jsonb,
    selected_commander_id TEXT NOT NULL DEFAULT '',
    row_order INT NOT NULL
);

CREATE INDEX idx_decks_owner_id ON decks(owner_id);
CREATE UNIQUE INDEX idx_decks_owner_archidekt_id
    ON decks(owner_id, archidekt_deck_id)
    WHERE archidekt_deck_id IS NOT NULL;

CREATE TABLE player_archidekt_folders (
    id SERIAL PRIMARY KEY,
    player_id INT NOT NULL REFERENCES players(id) ON DELETE CASCADE,
    folder_id TEXT NOT NULL,
    folder_name TEXT NOT NULL DEFAULT '',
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

CREATE TABLE games (
    id TEXT PRIMARY KEY,
    winner_performance_id INT,
    turn_count INT,
    played_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE game_performance (
    id SERIAL PRIMARY KEY,
    game_id TEXT NOT NULL REFERENCES games(id) ON DELETE CASCADE,
    -- Stable identities first; both can be NULL for guests/untracked entries.
    player_id INT REFERENCES players(id) ON DELETE SET NULL,
    -- NULL means "not a tracked deck" (an ad hoc "Other"/proxy deck typed in at
    -- game time, or a legacy row that couldn't be matched during backfill).
    -- ON DELETE RESTRICT keeps this stable reference attached to its deck.
    -- Decks are archived, not hard-deleted, so later game history can't merge
    -- with a recreated same-named deck.
    deck_id INT REFERENCES decks(id) ON DELETE RESTRICT,
    -- Outcome and seat, then the resource measurements for this game.
    seat_position TEXT,
    turn_died TEXT,
    start_lands INT,
    lands INT,
    other_mana_sources INT,
    -- TRUE = that count "went infinite" this game; the count itself is then NULL,
    -- so a huge number never lands in the integer column and skews averages.
    lands_infinite BOOLEAN NOT NULL DEFAULT FALSE,
    other_mana_sources_infinite BOOLEAN NOT NULL DEFAULT FALSE,
    -- Point-in-time labels and visual/color snapshots.
    player TEXT NOT NULL,
    deck TEXT NOT NULL,
    deck_owner TEXT NOT NULL,
    colors TEXT NOT NULL DEFAULT '',
    art_url TEXT NOT NULL DEFAULT '',
    CONSTRAINT game_performance_game_id_id_key UNIQUE (game_id, id)
);

-- The winner is one of this game's performance rows. Keeping a single reference
-- avoids copying winner name, deck, and seat into the games row.
ALTER TABLE games
    ADD CONSTRAINT games_winner_performance_same_                 gc  game_fkey
    FOREIGN KEY (id, winner_performance_id)
    REFERENCES game_performance(game_id, id)
    DEFERRABLE INITIALLY DEFERRED;

CREATE INDEX idx_game_performance_deck_id ON game_performance(deck_id);
CREATE INDEX idx_game_performance_player_id ON game_performance(player_id);
