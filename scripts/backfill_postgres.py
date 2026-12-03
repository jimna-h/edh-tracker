"""
One-time backfill: copies current Google Sheets data into a fresh Neon
Postgres database (schema.sql must already be applied).

Truncates and reloads on every run, so it's safe to re-run against an
empty/staging DB while iterating, but must NOT be run against a DB that
already has real production data you want to keep.

The backfill-only dependencies are an optional project extra. Install them with:
    uv sync --extra backfill

Usage:
    uv run --extra backfill python scripts/backfill_postgres.py
"""

import json
import os
import re
import sys
from datetime import datetime

import gspread
import psycopg
import pytz
from google.oauth2.service_account import Credentials

PLAYERS_ID = "1HfTUoLol3h1DmDeWTDsUqYTjq99SV9NGi-CmB3Wk89g"
STATS_ID = "18_9UkJ3MAsNw4ByOGFDqOBE2u1gnpxQSR3tPi-_9i3I"


def get_gspread_client():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    google_json = os.environ.get("GOOGLE_JSON")
    if google_json:
        creds_dict = json.loads(google_json)
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    else:
        creds = Credentials.from_service_account_file(
            "service_account.json", scopes=scopes
        )
    return gspread.authorize(creds)


def get_db_connection():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("DATABASE_URL is required.", file=sys.stderr)
        sys.exit(1)
    return psycopg.connect(database_url)


def parse_timestamp(raw_ts):
    try:
        dt = datetime.fromisoformat(raw_ts)
        local_tz = pytz.timezone("America/Denver")
        if dt.tzinfo is None:
            return local_tz.localize(dt)
        return dt.astimezone(local_tz)
    except Exception:
        return datetime.now(pytz.timezone("America/Denver"))


def parse_archidekt_deck_id(value):
    match = re.search(r"(?:^|/)decks/(\d+)(?:[/?#]|$)", value or "", re.IGNORECASE)
    return match.group(1) if match else None


def backfill_players(gs_client, conn):
    sh = gs_client.open_by_key(PLAYERS_ID)
    with conn.cursor() as cur:
        for ws in sh.worksheets():
            rows = ws.get_all_values()
            pfp_url = ""
            deck_rows = []

            for row in rows[1:]:
                deck_name = row[0] if len(row) > 0 else ""
                art_url = row[1] if len(row) > 1 else ""
                art_url_partner = row[2] if len(row) > 2 else ""
                color_id = row[3] if len(row) > 3 else ""
                exclude = (row[4] if len(row) > 4 else "").strip().upper() == "TRUE"
                archidekt_deck_id = parse_archidekt_deck_id(row[5] if len(row) > 5 else "")

                if deck_name.upper() == "PFP":
                    pfp_url = art_url
                elif deck_name:
                    deck_rows.append(
                        (
                            deck_name,
                            art_url,
                            art_url_partner,
                            color_id,
                            exclude,
                            archidekt_deck_id,
                        )
                    )

            cur.execute(
                "INSERT INTO players (name, pfp_url) VALUES (%s, %s) RETURNING id",
                (ws.title, pfp_url),
            )
            owner_id = cur.fetchone()[0]

            for row_order, (
                deck_name,
                art_url,
                art_url_partner,
                color_id,
                exclude,
                archidekt_deck_id,
            ) in enumerate(deck_rows):
                cur.execute(
                    """
                    INSERT INTO decks (owner_id, deck_name, art_url, art_url_partner, color_id, exclude, archidekt_deck_id, row_order)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                    (
                        owner_id,
                        deck_name,
                        art_url,
                        art_url_partner,
                        color_id,
                        exclude,
                        archidekt_deck_id,
                        row_order,
                    ),
                )

            print(f"  {ws.title}: {len(deck_rows)} decks")
    conn.commit()


def backfill_games(gs_client, conn):
    sh = gs_client.open_by_key(STATS_ID)
    summary_ws = sh.worksheet("Game_Summary")
    performance_ws = sh.worksheet("Player_Performance")

    summary_rows = summary_ws.get_all_values()[1:]
    performance_rows = performance_ws.get_all_values()[1:]
    winner_by_game = {}
    winner_candidates_by_game = {}

    with conn.cursor() as cur:
        for row in summary_rows:
            if len(row) < 1 or not row[0]:
                continue
            game_id = row[0]
            winner_seat_position = row[2] if len(row) > 2 else None
            winner_player = row[3] if len(row) > 3 else None
            winner_deck = row[4] if len(row) > 4 else None
            turn_count = (
                int(row[5]) if len(row) > 5 and row[5].strip().isdigit() else None
            )
            played_at = (
                parse_timestamp(row[6])
                if len(row) > 6
                else datetime.now(pytz.timezone("America/Denver"))
            )
            winner_by_game[game_id] = {
                "player": winner_player or "",
                "deck": winner_deck or "",
                "seat": winner_seat_position or "",
            }

            cur.execute(
                """
                INSERT INTO games (id, turn_count, played_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (id) DO NOTHING
            """,
                (
                    game_id,
                    turn_count,
                    played_at,
                ),
            )

        for row in performance_rows:
            if len(row) < 1 or not row[0]:
                continue

            def col(i):
                return row[i] if len(row) > i and row[i] != "" else None

            def col_int(i):
                v = col(i)
                return (
                    int(v)
                    if v is not None and v.strip().lstrip("-").isdigit()
                    else None
                )

            deck_owner = col(3) or ""
            deck_name = col(2) or ""
            cur.execute(
                """
                SELECT d.id FROM decks d
                JOIN players pl ON pl.id = d.owner_id
                WHERE pl.name = %s AND LOWER(TRIM(d.deck_name)) = LOWER(TRIM(%s))
            """,
                (deck_owner, deck_name),
            )
            deck_row = cur.fetchone()
            deck_id = deck_row[0] if deck_row else None
            cur.execute("SELECT id FROM players WHERE name = %s", (col(1) or "",))
            player_row = cur.fetchone()
            player_id = player_row[0] if player_row else None

            cur.execute(
                """
                INSERT INTO game_performance
                    (game_id, player_id, deck_id, seat_position, turn_died,
                    start_lands, lands, other_mana_sources, player, deck, deck_owner, colors, art_url)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
            """,
                (
                    col(0),
                    player_id,
                    deck_id,
                    col(9),
                    col(8),
                    col_int(4),
                    col_int(5),
                    (col_int(6) or 0) + (col_int(7) or 0)
                    if col_int(6) is not None or col_int(7) is not None
                    else None,
                    col(1) or "",
                    deck_name,
                    deck_owner,
                    col(10) or "",
                    col(11) or "",
                ),
            )
            performance_id = cur.fetchone()[0]
            winner = winner_by_game.get(col(0), {})
            player_matches = (col(1) or "").strip().casefold() == winner.get("player", "").strip().casefold()
            deck_matches = not winner.get("deck") or (deck_name or "").strip().casefold() == winner["deck"].strip().casefold()
            seat_matches = not winner.get("seat") or (col(9) or "").strip().casefold() == winner["seat"].strip().casefold()
            if winner.get("player") and player_matches and deck_matches:
                winner_candidates_by_game.setdefault(col(0), []).append((performance_id, seat_matches))

        winner_performance_by_game = {}
        ambiguous_winners = []
        for game_id, winner in winner_by_game.items():
            if not winner["player"]:
                continue
            candidates = winner_candidates_by_game.get(game_id, [])
            seat_matches = [performance_id for performance_id, matched in candidates if matched]
            if len(seat_matches) == 1:
                winner_performance_by_game[game_id] = seat_matches[0]
            elif len(candidates) == 1:
                winner_performance_by_game[game_id] = candidates[0][0]
            else:
                ambiguous_winners.append(game_id)
        if ambiguous_winners:
            raise ValueError(
                "Could not uniquely match recorded winners to performance rows for game(s): "
                + ", ".join(ambiguous_winners[:10])
            )
        for game_id, performance_id in winner_performance_by_game.items():
            cur.execute(
                "UPDATE games SET winner_performance_id = %s WHERE id = %s",
                (performance_id, game_id),
            )

    conn.commit()
    print(f"  {len(summary_rows)} games, {len(performance_rows)} performance rows")


def main():
    gs_client = get_gspread_client()
    conn = get_db_connection()

    with conn.cursor() as cur:
        cur.execute(
            "TRUNCATE game_performance, games, decks, players RESTART IDENTITY CASCADE"
        )
    conn.commit()

    print("Backfilling players + decks...")
    backfill_players(gs_client, conn)

    print("Backfilling games + performance...")
    backfill_games(gs_client, conn)

    conn.close()
    print("Done.")


if __name__ == "__main__":
    main()
