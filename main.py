from flask import Flask, jsonify, request
from flask_cors import CORS
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg.errors import RestrictViolation, UniqueViolation
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import hmac
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

app = Flask(__name__)

# All game times are recorded in the group's local timezone.
LOCAL_TZ = ZoneInfo('America/Denver')

# The frontend sends this string instead of a number when a deck "went infinite" on
# lands/other mana sources. Stored as count NULL + <field>_infinite TRUE, so a huge sentinel
# number never ends up in the integer column and skews averages.
INFINITE = 'infinite'

def is_link_or_blank(value):
    """Art/profile URLs must be real http(s) links or blank. A deck once had its name
    saved as its art URL, which rendered as a broken relative image everywhere."""
    if not isinstance(value, str):
        return False
    v = value.strip()
    return v == '' or re.fullmatch(r'https?://\S+', v, re.IGNORECASE) is not None


def bad_url_response(field):
    return jsonify({"error": f"{field} must be a link starting with https:// (or blank)."}), 400


def server_error():
    """Generic 500 body - the real exception is printed to the Render log by the caller;
    raw database/driver errors shouldn't be sent to whoever made the request."""
    return jsonify({"error": "Something went wrong on the server."}), 500


def split_mana_count(raw):
    """Returns (count, is_infinite) for a mana-source value from /submit."""
    if isinstance(raw, str) and raw.strip().lower() == INFINITE:
        return None, True
    return raw, False


def submitted_other_mana_sources(stats):
    """Read the current field, while accepting locally queued pre-change games."""
    if 'otherManaSources' in stats:
        return stats.get('otherManaSources')
    rocks, dorks = stats.get('rocks'), stats.get('dorks')
    if any(isinstance(value, str) and value.strip().lower() == INFINITE for value in (rocks, dorks)):
        return INFINITE
    if rocks is None and dorks is None:
        return None
    try:
        return int(rocks or 0) + int(dorks or 0)
    except (TypeError, ValueError):
        return None


def parse_archidekt_folder_id(value):
    """Accept a numeric folder ID or a normal Archidekt folder URL."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r"\d+", value):
        return value
    match = re.search(r"(?:^|/)folders/(\d+)(?:[/?#]|$)", value, re.IGNORECASE)
    if not match:
        return None
    parsed = urlparse(value if "://" in value else f"https://{value}")
    if parsed.netloc and parsed.netloc.lower() not in {"archidekt.com", "www.archidekt.com"}:
        return None
    return match.group(1)


def parse_archidekt_deck_id(value):
    if not isinstance(value, str):
        return None
    match = re.search(r"(?:^|/)decks/(\d+)(?:[/?#]|$)", value, re.IGNORECASE)
    return match.group(1) if match else None


def fetch_json(url, allowed_hosts):
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in allowed_hosts:
        raise ValueError("Unexpected upstream URL")
    req = Request(url, headers={"User-Agent": "EDH-Tracker/1.0 (public deck sync)", "Accept": "application/json"})
    opener = build_opener(AllowedHostRedirectHandler(allowed_hosts))
    for attempt in range(3):
        try:
            with opener.open(req, timeout=18) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            if error.code not in {429, 500, 502, 503, 504} or attempt == 2:
                raise
            retry_after = error.headers.get("Retry-After") if error.headers else None
            try:
                delay = float(retry_after) if retry_after else 0.75 * (2 ** attempt)
            except (TypeError, ValueError):
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    delay = (retry_at - datetime.now(timezone.utc)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    delay = 0.75 * (2 ** attempt)
            time.sleep(min(max(delay, 0), 8))
        except (URLError, TimeoutError, json.JSONDecodeError):
            if attempt == 2:
                raise
            time.sleep(0.75 * (2 ** attempt))


class AllowedHostRedirectHandler(HTTPRedirectHandler):
    def __init__(self, allowed_hosts):
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname not in self.allowed_hosts:
            raise URLError("Upstream redirected outside its allowed host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class DeckLinkParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.title_parts = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "title":
            self.in_title = True
        if tag != "a":
            return
        href = attributes.get("href", "")
        match = re.match(r"^(?:https?://(?:www\.)?archidekt\.com)?/decks/(\d+)(?:[/?#]|$)", href, re.IGNORECASE)
        if match and match.group(1) not in self.ids:
            self.ids.append(match.group(1))

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)

    @property
    def folder_name(self):
        title = " ".join(" ".join(self.title_parts).split())
        return re.sub(r"\s+-\s+Archidekt\s*$", "", title, flags=re.IGNORECASE).strip()


def fetch_archidekt_folder_deck_ids(folder_id, include_name=False):
    """Fetch direct deck IDs and, when requested, the folder's Archidekt name."""
    url = f"https://archidekt.com/api/decks/folders/{folder_id}/"
    ids = []
    folder_name = ""
    seen_pages = set()
    try:
        while url:
            if url in seen_pages or len(seen_pages) >= 100:
                raise ValueError("Archidekt folder pagination did not finish")
            seen_pages.add(url)
            data = fetch_json(url, {"archidekt.com", "www.archidekt.com"})
            if not isinstance(data, dict):
                raise ValueError("Unexpected folder response")
            folder_name = folder_name or (data.get("name", "").strip() if isinstance(data.get("name"), str) else "")
            decks = data.get("decks")
            if isinstance(decks, dict):
                page_decks = decks.get("results")
                next_url = decks.get("next")
            else:
                page_decks = decks
                next_url = data.get("next")
            if not isinstance(page_decks, list):
                raise ValueError("Unexpected folder deck list")
            for deck in page_decks:
                deck_id = str(deck.get("id", "")) if isinstance(deck, dict) else ""
                if not deck_id.isdigit():
                    raise ValueError("Archidekt returned a deck without a valid ID")
                if deck_id not in ids:
                    ids.append(deck_id)
            url = urljoin(url, next_url) if next_url else None
        return (ids, folder_name) if include_name else ids
    except (HTTPError, URLError, TimeoutError, ValueError, json.JSONDecodeError):
        # Public folder pages link direct decks and subfolders differently. Only
        # collect /decks/<id> links so nested folders are not followed.
        try:
            page_url = f"https://archidekt.com/folders/{folder_id}"
            req = Request(page_url, headers={"User-Agent": "EDH-Tracker/1.0"})
            opener = build_opener(AllowedHostRedirectHandler({"archidekt.com", "www.archidekt.com"}))
            with opener.open(req, timeout=18) as response:
                parser = DeckLinkParser()
                parser.feed(response.read().decode("utf-8", errors="replace"))
            if not parser.ids:
                raise ValueError("No decks found; the folder may be private, empty, or unavailable")
            return (parser.ids, parser.folder_name) if include_name else parser.ids
        except Exception as error:
            raise ValueError("Could not read this public Archidekt folder") from error


def scryfall_art_crop(card_id):
    """Build Scryfall's stable art-crop URL from the printing UUID in Archidekt."""
    card_id = str(card_id or "").lower()
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", card_id):
        return ""
    return f"https://cards.scryfall.io/art_crop/front/{card_id[0]}/{card_id[1]}/{card_id}.jpg"


def fetch_archidekt_deck(deck_id):
    data = fetch_json(f"https://archidekt.com/api/decks/{deck_id}/", {"archidekt.com", "www.archidekt.com"})
    if not isinstance(data, dict) or not data.get("name"):
        raise ValueError(f"Deck {deck_id} returned incomplete data")

    categories = data.get("categories") or []
    premier = {c.get("name") for c in categories if isinstance(c, dict) and c.get("isPremier")}
    if not premier:
        premier = {"Commander"}
    commanders = []
    color_codes = {"WHITE": "W", "BLUE": "U", "BLACK": "B", "RED": "R", "GREEN": "G"}
    colors = set()
    for entry in data.get("cards") or []:
        if not isinstance(entry, dict):
            continue
        entry_categories = entry.get("categories") or []
        category = entry.get("category")
        if not ((entry_categories and entry_categories[0] in premier) or category in premier):
            continue
        card = entry.get("card") or {}
        oracle = card.get("oracleCard") or {}
        commander_id = str(card.get("uid") or "")
        name = oracle.get("name") or card.get("name") or ""
        if not name:
            continue
        for color in oracle.get("colorIdentity") or []:
            key = str(color).upper()
            if key in color_codes:
                colors.add(color_codes[key])
            elif key in set("WUBRG"):
                colors.add(key)
        commanders.append({"id": commander_id, "name": name, "artUrl": scryfall_art_crop(commander_id)})
    if not commanders:
        raise ValueError(f"Deck {deck_id} has no commander in its premier category")

    # Respect Archidekt's featured commander when it matches an actual commander card.
    featured = data.get("customFeatured") or data.get("featured") or ""
    match = re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", featured)
    if match:
        preferred = next((i for i, c in enumerate(commanders) if c["id"].lower() == match.group(0).lower()), None)
        if preferred is not None:
            commanders.insert(0, commanders.pop(preferred))

    created_at = data.get("createdAt")
    if created_at:
        try:
            created_at = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            if created_at.tzinfo is None:
                created_at = created_at.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            created_at = None

    return {
        "id": str(deck_id),
        "name": data["name"].strip(),
        "created_at": created_at,
        "commanders": commanders,
        "colors": "".join(color for color in "WUBRG" if color in colors),
    }


def folder_sync_snapshot(folder_id, include_name=False):
    listing = fetch_archidekt_folder_deck_ids(folder_id, include_name=True)
    if isinstance(listing, tuple) and len(listing) == 2:
        deck_ids, folder_name = listing
    else:  # Keep simple patched/mocked callers compatible.
        deck_ids, folder_name = listing, ""
    if not deck_ids:
        return (deck_ids, [], [], folder_name) if include_name else (deck_ids, [], [])
    decks, errors = [], []
    for deck_id in deck_ids:
        try:
            decks.append(fetch_archidekt_deck(deck_id))
        except Exception as error:
            print(f"Archidekt sync: deck {deck_id} could not be read: {error}")
            errors.append({"id": deck_id, "error": str(error)[:180]})
    return (deck_ids, decks, errors, folder_name) if include_name else (deck_ids, decks, errors)


FOLDER_SYNC_PREVIEWS = {}
FOLDER_SYNC_PREVIEW_TTL_SECONDS = 600


def cache_folder_sync_preview(player_name, folder_id, listed_ids, imported, failures, folder_name=""):
    now = time.monotonic()
    for token, snapshot in list(FOLDER_SYNC_PREVIEWS.items()):
        if snapshot["expires_at"] <= now:
            FOLDER_SYNC_PREVIEWS.pop(token, None)
    token = uuid.uuid4().hex
    FOLDER_SYNC_PREVIEWS[token] = {
        "player_name": player_name,
        "folder_id": folder_id,
        "folder_name": folder_name,
        "listed_ids": list(listed_ids),
        "imported": imported,
        "failures": failures,
        "expires_at": now + FOLDER_SYNC_PREVIEW_TTL_SECONDS,
    }
    return token


def get_folder_sync_preview(token):
    snapshot = FOLDER_SYNC_PREVIEWS.get(token)
    if snapshot and snapshot["expires_at"] > time.monotonic():
        return snapshot
    FOLDER_SYNC_PREVIEWS.pop(token, None)
    return None


def selected_commander_for(deck, previous_id=""):
    commanders = deck["commanders"]
    selected = next((c for c in commanders if c["id"] == previous_id), None)
    return selected or commanders[0]


def folder_deck_name_conflicts(existing, existing_by_archidekt_id, imported):
    """Find name collisions while allowing legacy duplicate rows for one source deck."""
    by_name = {}
    source_id_by_record = {}
    for row in existing:
        by_name.setdefault(row['deck_name'].strip().casefold(), []).append(row)
        source_id_by_record[row['id']] = row['archidekt_deck_id']

    conflicts = []
    imported_names = {}
    for deck in imported:
        name_key = deck['name'].strip().casefold()
        imported_names.setdefault(name_key, []).append(deck['name'])
        matched = existing_by_archidekt_id.get(deck['id'])
        collisions = [
            row for row in by_name.get(name_key, [])
            if (matched is None or row['id'] != matched['id'])
            and source_id_by_record.get(row['id']) != deck['id']
        ]
        if collisions:
            conflicts.append(deck['name'])
    conflicts.extend(names[0] for names in imported_names.values() if len(names) > 1)
    return sorted(set(conflicts))


CORS(app, resources={r"/*": {"origins": "*"}})

# Every POST (game submission + all player/deck edits) requires the shared write
# passcode, sent by the frontend as an X-Write-Passcode header (URI-encoded so a
# non-ASCII passcode can't make fetch() throw client-side). Reads stay open.
# A missing/wrong passcode is a 401, which the frontend treats as "keep it queued
# and ask for the passcode" - never as success, never silently dropped.
# If WRITE_PASSCODE isn't set on the server, writes fail closed with a 503 rather
# than quietly going unprotected; 503 isn't 401, so clients just keep the write
# queued without prompting anyone for a passcode that couldn't work anyway.
@app.before_request
def require_write_passcode():
    if request.method != 'POST':
        return None
    expected = os.environ.get("WRITE_PASSCODE", "").strip()
    if not expected:
        print("Rejected write: WRITE_PASSCODE is not configured on the server.")
        return jsonify({"error": "Server write passcode not configured", "code": "passcode_not_configured"}), 503
    provided = unquote(request.headers.get("X-Write-Passcode", "")).strip()
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        return jsonify({"error": "passcode_required", "code": "passcode_required"}), 401
    return None

def get_db_connection():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        # Fallback for local laptop dev
        database_url = "postgresql://postgres:postgres@localhost:5432/edh_tracker"
    return psycopg.connect(database_url, row_factory=dict_row)

@app.route('/health', methods=['GET'])
def health():
    """Keep-warm target. Deliberately DB-free: pinging it keeps Render's free instance
    awake without also keeping Neon compute running (and burning its monthly hours)."""
    return jsonify({"status": "ok"})


@app.route('/players', methods=['GET'])
def get_players():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, name, pfp_url FROM players ORDER BY id")
                players = cur.fetchall()

                cur.execute("SELECT player_id, folder_id, folder_name FROM player_archidekt_folders ORDER BY player_id, id")
                folders = cur.fetchall()
                cur.execute("""
                    SELECT f.player_id, fd.deck_id
                    FROM player_archidekt_folders f
                    JOIN archidekt_folder_decks fd ON fd.folder_config_id = f.id
                """)
                folder_deck_memberships = cur.fetchall()

                cur.execute("""
                    SELECT id, owner_id, deck_name, nickname, art_url, art_url_partner, color_id, exclude, archived,
                           archidekt_deck_id, archidekt_created_at, commander_options, selected_commander_id,
                           is_manual
                    FROM decks
                    ORDER BY owner_id, archidekt_created_at ASC NULLS LAST, row_order, id
                """)
                decks = cur.fetchall()

        decks_by_owner = {}
        for d in decks:
            decks_by_owner.setdefault(d['owner_id'], []).append({
                "id": d['id'],
                "deck": d['deck_name'],
                "nickname": d['nickname'],
                "artUrl": d['art_url'],
                "artUrlPartner": d['art_url_partner'],
                "colors": d['color_id'],
                "exclude": d['exclude'],
                "archived": d['archived'],
                "archidektId": d['archidekt_deck_id'],
                "createdAt": d['archidekt_created_at'].isoformat() if d['archidekt_created_at'] else None,
                "commanders": d['commander_options'] or [],
                "selectedCommanderId": d['selected_commander_id'] or '',
                "isManual": d['is_manual'],
            })

        folders_by_player = {}
        for folder in folders:
            folders_by_player.setdefault(folder['player_id'], []).append({
                "folderId": folder['folder_id'],
                "name": folder['folder_name'] or f"Folder {folder['folder_id']}",
            })
        folder_decks_by_player = {}
        for membership in folder_deck_memberships:
            folder_decks_by_player.setdefault(membership['player_id'], set()).add(membership['deck_id'])
        for player_id, owner_decks in decks_by_owner.items():
            for deck in owner_decks:
                deck['inArchidektFolder'] = deck['id'] in folder_decks_by_player.get(player_id, set())

        ordered_data = [{
            "player_name": p['name'],
            "playerId": p['id'],
            "decks": decks_by_owner.get(p['id'], []),
            "pfp": p['pfp_url'],
            "archidektFolders": folders_by_player.get(p['id'], []),
        } for p in players]

        return jsonify(ordered_data)
    except Exception as e:
        print(f"Error fetching players: {e}")
        return server_error()

@app.route('/stats/data', methods=['GET'])
def get_stats_data():
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT g.id, g.winner_performance_id,
                           winner.seat_position AS winner_seat_position,
                           winner.player AS winner_player,
                           winner.deck AS winner_deck,
                           g.turn_count, g.played_at
                    FROM games AS g
                    LEFT JOIN game_performance AS winner
                      ON winner.id = g.winner_performance_id
                """)
                games = cur.fetchall()

                cur.execute("""
                    SELECT id, game_id, player_id, deck_id, seat_position, turn_died,
                           start_lands, lands, other_mana_sources,
                           lands_infinite, other_mana_sources_infinite,
                           player, deck, deck_owner, colors, art_url
                    FROM game_performance
                """)
                performance = cur.fetchall()

        games_out = [{
            "GameID": g['id'],
            "Winner_Seat": g['winner_seat_position'],
            "Winner_Player": g['winner_player'],
            "Winner_Deck": g['winner_deck'],
            "Winner_Performance_ID": g['winner_performance_id'],
            "Timestamp": g['played_at'].isoformat() if g['played_at'] else '',
            "End_Turn": g['turn_count'],
        } for g in games]

        performance_out = [{
            "PerformanceId": p['id'],
            "GameID": p['game_id'],
            "DeckId": p['deck_id'],
            "PlayerId": p['player_id'],
            "Player": p['player'],
            "Deck": p['deck'],
            "Owner": p['deck_owner'],
            "Opening_Lands": p['start_lands'],
            "End_Lands": p['lands'],
            "End_Other_Mana_Sources": p['other_mana_sources'],
            "Lands_Infinite": p['lands_infinite'],
            "Other_Mana_Sources_Infinite": p['other_mana_sources_infinite'],
            "Turn_Died": p['turn_died'],
            "SeatNum": p['seat_position'],
            "Color_ID": p['colors'],
            "ArtURL": p['art_url'],
        } for p in performance]

        return jsonify({"games": games_out, "performance": performance_out})
    except Exception as e:
        print(f"Error fetching stats data: {e}")
        return server_error()

@app.route('/submit', methods=['POST'])
def submit_stats():
    try:
        data = request.json

        raw_ts = data.get('timestamp', '')
        try:
            played_at = datetime.fromisoformat(raw_ts.replace('Z', '+00:00')).astimezone(LOCAL_TZ)
        except (ValueError, TypeError, AttributeError):
            played_at = datetime.now(LOCAL_TZ)
        submission_id = data.get('submission_id')
        if submission_id is not None:
            try:
                submission_id = uuid.UUID(str(submission_id)).hex
            except (ValueError, AttributeError, TypeError):
                return jsonify({"error": "submission_id must be a UUID"}), 400
        # Date part from the game's own local time - the server clock is UTC, which used
        # to stamp evening games with the next day's date.
        game_id = f"G-{played_at.strftime('%Y%m%d')}-{submission_id or uuid.uuid4().hex}"

        # Find the winner (turn_died == 'win')
        winner = next((p for p in data['players'] if p['turn_died'] == 'win'), data['players'][0])

        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                INSERT INTO games (id, turn_count, played_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    RETURNING id
                """, (
                    game_id,
                    data.get('turn', 0),
                    played_at,
                ))
                if cur.fetchone() is None:
                    return jsonify({"status": "success", "game_id": game_id, "duplicate": True})

                winner_performance_id = None
                for p in data['players']:
                    stats = p.get('stats', {})
                    deck_name = p.get('deck', '')
                    deck_owner = p.get('deck_owner', p.get('player', ''))

                    # Resolve deck_id when this row matches a real tracked deck.
                    # Stays NULL for ad hoc "Other"/proxy decks, which never have
                    # a decks row to match.
                    requested_deck_id = p.get('deck_id')
                    deck_row = None
                    if isinstance(requested_deck_id, int) and not isinstance(requested_deck_id, bool):
                        cur.execute("""
                            SELECT d.id FROM decks d
                            JOIN players pl ON pl.id = d.owner_id
                            WHERE d.id = %s AND pl.name = %s
                        """, (requested_deck_id, deck_owner))
                    elif 'deck_id' not in p:
                        # Older queued submissions predate stable IDs, so retain the
                        # name-based fallback only for those legacy payloads. An
                        # explicit null means this is an ad hoc "Other" entry.
                        cur.execute("""
                            SELECT d.id FROM decks d
                            JOIN players pl ON pl.id = d.owner_id
                            WHERE pl.name = %s AND LOWER(TRIM(d.deck_name)) = LOWER(TRIM(%s))
                        """, (deck_owner, deck_name))
                    deck_row = cur.fetchone()
                    deck_id = deck_row['id'] if deck_row else None

                    requested_player_id = p.get('player_id')
                    player_row = None
                    if isinstance(requested_player_id, int) and not isinstance(requested_player_id, bool):
                        cur.execute("SELECT id FROM players WHERE id = %s AND name = %s", (requested_player_id, p.get('player', '')))
                        player_row = cur.fetchone()
                    elif 'player_id' not in p:
                        # Resolve by name only for locally queued games from before
                        # player IDs were added. Explicit null identifies a guest.
                        cur.execute("SELECT id FROM players WHERE name = %s", (p.get('player', ''),))
                        player_row = cur.fetchone()
                    if player_row is None and isinstance(requested_player_id, int) and not isinstance(requested_player_id, bool):
                        cur.execute("SELECT id FROM players WHERE name = %s", (p.get('player', ''),))
                        player_row = cur.fetchone()
                    player_id = player_row['id'] if player_row else None

                    lands, lands_inf = split_mana_count(stats.get('lands'))
                    other_mana_sources, other_mana_sources_inf = split_mana_count(
                        submitted_other_mana_sources(stats)
                    )

                    cur.execute("""
                        INSERT INTO game_performance
                            (game_id, player_id, deck_id, seat_position, turn_died,
                             start_lands, lands, other_mana_sources,
                             lands_infinite, other_mana_sources_infinite,
                             player, deck, deck_owner, colors, art_url)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                    """, (
                        game_id,
                        player_id,
                        deck_id,
                        p.get('seat_position'),
                        p.get('turn_died'),
                        stats.get('startLands'),
                        lands,
                        other_mana_sources,
                        lands_inf,
                        other_mana_sources_inf,
                        p.get('player', ''),
                        deck_name,
                        deck_owner,
                        p.get('colors', ''),
                        p.get('art_url', ''),
                    ))
                    performance_id = cur.fetchone()['id']
                    if p is winner:
                        winner_performance_id = performance_id

                if winner_performance_id is None:
                    raise ValueError("The winner did not produce a game performance row")
                cur.execute("""
                    UPDATE games SET winner_performance_id = %s WHERE id = %s
                """, (winner_performance_id, game_id))
            conn.commit()

        print(f"Game {game_id} successfully logged with Seat Positions.")
        return jsonify({"status": "success", "game_id": game_id})

    except Exception as e:
        print(f"Error submitting game: {e}")
        return server_error()

@app.route('/players/add_player', methods=['POST'])
def add_player():
    try:
        data = request.json or {}
        player_name = data.get('player_name', '')
        if not isinstance(player_name, str):
            return jsonify({"error": "player_name must be text"}), 400
        player_name = player_name.strip()
        if not player_name:
            return jsonify({"error": "player_name required"}), 400
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM players WHERE lower(btrim(name)) = lower(btrim(%s)) LIMIT 1", (player_name,))
                if cur.fetchone():
                    return jsonify({"error": "A player with this name already exists."}), 409
                cur.execute(
                    "INSERT INTO players (name, pfp_url) VALUES (%s, '')",
                    (player_name,),
                )
            conn.commit()
        return jsonify({"status": "success"})
    except UniqueViolation:
        return jsonify({"error": "A player with this name already exists."}), 409
    except Exception as e:
        print(f"Error adding player: {e}")
        return server_error()


@app.route('/players/sync_folder', methods=['POST'])
def sync_player_folder():
    """Preview or apply a complete sync from one player's public Archidekt folder."""
    data = request.json or {}
    player_name = (data.get('player_name') or '').strip()
    folder_id = parse_archidekt_folder_id(data.get('folder_id') or '')
    confirm = data.get('confirm') is True
    sync_token = (data.get('sync_token') or '').strip()
    if not player_name:
        return jsonify({"error": "player_name required"}), 400
    if not folder_id:
        return jsonify({"error": "Enter an Archidekt folder ID or a URL like https://archidekt.com/folders/359477"}), 400
    if confirm and not sync_token:
        return jsonify({"error": "Preview this folder before applying a sync."}), 400
    try:
        folder_name = ""
        cached_preview = get_folder_sync_preview(sync_token) if confirm and sync_token else None
        if confirm and cached_preview is None:
            return jsonify({"error": "This sync preview expired or is unavailable. Preview the folder again."}), 409
        if cached_preview:
            if cached_preview['player_name'] != player_name or cached_preview['folder_id'] != folder_id:
                return jsonify({"error": "This sync preview belongs to a different player or folder. Preview again."}), 400
            # Recheck folder membership, but reuse the already fetched deck details.
            # This halves detail requests across preview + apply and avoids applying
            # a stale membership list if the folder changed while confirmation was open.
            current_listing = fetch_archidekt_folder_deck_ids(folder_id, include_name=True)
            if isinstance(current_listing, tuple) and len(current_listing) == 2:
                current_ids, folder_name = current_listing
            else:
                current_ids = current_listing
            if set(current_ids) != set(cached_preview['listed_ids']):
                return jsonify({"error": "This folder changed after the preview. Preview it again before syncing."}), 409
            folder_name = folder_name or cached_preview.get('folder_name', '')
            listed_ids = cached_preview['listed_ids']
            imported = cached_preview['imported']
            failed_ids = cached_preview['failures']
        else:
            snapshot = folder_sync_snapshot(folder_id, include_name=True)
            if len(snapshot) == 4:
                listed_ids, imported, failed_ids, folder_name = snapshot
            else:
                listed_ids, imported, failed_ids = snapshot
    except Exception as error:
        print(f"Archidekt folder sync failed for {player_name}: {error}")
        return jsonify({"error": str(error) or "Could not read this public Archidekt folder"}), 502

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM players WHERE name = %s FOR UPDATE", (player_name,))
                player = cur.fetchone()
                if player is None:
                    return jsonify({"error": "Player not found"}), 404
                owner_id = player['id']

                cur.execute("SELECT id FROM player_archidekt_folders WHERE player_id = %s AND folder_id = %s", (owner_id, folder_id))
                folder_config = cur.fetchone()
                folder_config_id = folder_config['id'] if folder_config else None
                current_folder_deck_ids = set()
                if folder_config_id:
                    cur.execute("SELECT deck_id FROM archidekt_folder_decks WHERE folder_config_id = %s", (folder_config_id,))
                    current_folder_deck_ids = {row['deck_id'] for row in cur.fetchall()}
                cur.execute("""
                    SELECT fd.deck_id FROM archidekt_folder_decks AS fd
                    JOIN player_archidekt_folders AS f ON f.id = fd.folder_config_id
                    WHERE f.player_id = %s AND f.folder_id <> %s
                """, (owner_id, folder_id))
                other_folder_deck_ids = {row['deck_id'] for row in cur.fetchall()}

                cur.execute("""
                    SELECT id, row_order, deck_name, archidekt_deck_id, archived,
                           exclude, commander_options, selected_commander_id, is_manual
                    FROM decks
                    WHERE owner_id = %s
                    ORDER BY id
                """, (owner_id,))
                existing = cur.fetchall()

                # The stored Archidekt ID is the only source identity. If legacy data
                # contains duplicate records, only the oldest is canonical; extras
                # are archived and retain their history.
                existing_by_archidekt_id = {}
                protected_record_ids = set()
                for row in existing:
                    source_id = row['archidekt_deck_id']
                    if source_id in listed_ids and source_id not in existing_by_archidekt_id:
                        existing_by_archidekt_id[source_id] = row
                        protected_record_ids.add(row['id'])

                conflicts = folder_deck_name_conflicts(
                    existing, existing_by_archidekt_id, imported
                )
                if conflicts:
                    return jsonify({
                        "error": "Deck names must be unique for a player. Resolve these conflicts before syncing: " + ", ".join(conflicts)
                    }), 409

                to_add = [d['name'] for d in imported if d['id'] not in existing_by_archidekt_id]
                to_update = [d['name'] for d in imported if d['id'] in existing_by_archidekt_id]
                to_restore = [
                    row['deck_name'] for deck_id, row in existing_by_archidekt_id.items()
                    if deck_id in listed_ids and row['archived']
                ]
                to_archive_record_ids = [
                    row['id'] for row in existing
                    if not row['is_manual']
                    and row['id'] in current_folder_deck_ids
                    and row['id'] not in protected_record_ids
                    and row['id'] not in other_folder_deck_ids
                ]
                to_archive = [row['deck_name'] for row in existing if row['id'] in to_archive_record_ids and not row['archived']]
                to_restore_record_ids = {
                    row['id'] for deck_id, row in existing_by_archidekt_id.items()
                    if deck_id in listed_ids
                } | (other_folder_deck_ids - {row['id'] for row in existing if row['is_manual']})
                preview = {
                    "preview": not confirm,
                    "folder_id": folder_id,
                    "folder_name": folder_name,
                    "listed": len(listed_ids),
                    "added": to_add,
                    "updated": to_update,
                    "restored": to_restore,
                    "archived": to_archive,
                    "failed": len(failed_ids),
                    "failed_decks": failed_ids,
                }
                if not confirm:
                    preview['sync_token'] = cache_folder_sync_preview(
                        player_name, folder_id, listed_ids, imported, failed_ids, folder_name
                    )
                    return jsonify(preview)

                # Apply the folder ID and deck reconciliation in one transaction.
                if folder_config_id is None:
                    cur.execute("""
                        INSERT INTO player_archidekt_folders (player_id, folder_id, folder_name)
                        VALUES (%s, %s, %s) ON CONFLICT (player_id, folder_id) DO NOTHING
                    """, (owner_id, folder_id, folder_name or f"Folder {folder_id}"))
                    cur.execute("SELECT id FROM player_archidekt_folders WHERE player_id = %s AND folder_id = %s", (owner_id, folder_id))
                    folder_config_id = cur.fetchone()['id']
                elif folder_name:
                    cur.execute("UPDATE player_archidekt_folders SET folder_name = %s WHERE id = %s", (folder_name, folder_config_id))
                cur.execute("DELETE FROM archidekt_folder_decks WHERE folder_config_id = %s AND deck_id = ANY(%s)",
                            (folder_config_id, list(current_folder_deck_ids - {row['id'] for deck_id, row in existing_by_archidekt_id.items() if deck_id in listed_ids})))
                cur.execute("""
                    UPDATE decks SET archived = FALSE
                    WHERE owner_id = %s AND id = ANY(%s) AND archived = TRUE
                """, (owner_id, list(to_restore_record_ids)))
                next_order = max((row['row_order'] for row in existing), default=-1)
                for deck in imported:
                    old = existing_by_archidekt_id.get(deck['id'])
                    previous_choice = old['selected_commander_id'] if old else ''
                    selected = selected_commander_for(deck, previous_choice)
                    partner = next((c for c in deck['commanders'] if c['id'] != selected['id']), None)
                    image_url = selected.get('artUrl') or ''
                    partner_url = (partner or {}).get('artUrl') or ''
                    commanders_json = Jsonb(deck['commanders'])
                    if old:
                        cur.execute("""
                            UPDATE decks
                            SET deck_name = %s, art_url = %s, art_url_partner = %s,
                                color_id = %s, archived = FALSE,
                                archidekt_created_at = %s,
                                commander_options = %s, selected_commander_id = %s
                            WHERE id = %s
                        """, (
                            deck['name'], image_url, partner_url, deck['colors'],
                            deck['created_at'], commanders_json, selected['id'], old['id'],
                        ))
                    else:
                        next_order += 1
                        cur.execute("""
                            INSERT INTO decks
                                (owner_id, deck_name, art_url, art_url_partner, color_id,
                                exclude, archived, is_manual, archidekt_deck_id,
                                 archidekt_created_at, commander_options, selected_commander_id, row_order)
                            VALUES (%s, %s, %s, %s, %s, FALSE, FALSE, FALSE, %s, %s, %s, %s, %s)
                        """, (
                            owner_id, deck['name'], image_url, partner_url, deck['colors'],
                            deck['id'], deck['created_at'], commanders_json, selected['id'], next_order,
                        ))

                cur.execute("""
                    INSERT INTO archidekt_folder_decks (folder_config_id, deck_id)
                    SELECT %s, d.id
                    FROM decks AS d
                    WHERE d.owner_id = %s AND d.archidekt_deck_id = ANY(%s)
                    ON CONFLICT DO NOTHING
                """, (folder_config_id, owner_id, list(listed_ids)))

                cur.execute("""
                    UPDATE decks SET archived = TRUE
                    WHERE owner_id = %s AND id = ANY(%s)
                      AND archived = FALSE AND is_manual = FALSE
                """, (owner_id, to_archive_record_ids))
            conn.commit()

        if cached_preview:
            FOLDER_SYNC_PREVIEWS.pop(sync_token, None)
        return jsonify({
            **preview,
            "preview": False,
            "status": "success",
            "message": f"Synced {len(imported)} deck(s) from folder {folder_id}.",
        })
    except Exception as error:
        print(f"Error syncing Archidekt folder for {player_name}: {error}")
        return server_error()


@app.route('/players/remove_folder', methods=['POST'])
def remove_player_folder():
    data = request.json or {}
    player_name = (data.get('player_name') or '').strip()
    folder_id = parse_archidekt_folder_id(data.get('folder_id') or '')
    if not player_name or not folder_id:
        return jsonify({"error": "player_name and a valid folder_id are required"}), 400
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM players WHERE name = %s FOR UPDATE", (player_name,))
                player = cur.fetchone()
                if player is None:
                    return jsonify({"error": "Player not found"}), 404
                cur.execute("""
                    SELECT id FROM player_archidekt_folders WHERE player_id = %s AND folder_id = %s
                """, (player['id'], folder_id))
                folder = cur.fetchone()
                if folder is None:
                    return jsonify({"error": "Folder not found"}), 404
                cur.execute("SELECT deck_id FROM archidekt_folder_decks WHERE folder_config_id = %s", (folder['id'],))
                member_ids = [row['deck_id'] for row in cur.fetchall()]
                cur.execute("DELETE FROM player_archidekt_folders WHERE id = %s", (folder['id'],))
                cur.execute("""
                    UPDATE decks AS d SET archived = TRUE
                    WHERE d.owner_id = %s AND d.id = ANY(%s)
                      AND d.is_manual = FALSE AND d.archived = FALSE
                      AND NOT EXISTS (SELECT 1 FROM archidekt_folder_decks fd WHERE fd.deck_id = d.id)
                """, (player['id'], member_ids))
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as error:
        print(f"Error removing Archidekt folder for {player_name}: {error}")
        return server_error()


@app.route('/players/merge_decks', methods=['POST'])
def merge_player_decks():
    """Move selected out-of-folder deck history to one active folder deck."""
    data = request.json or {}
    player_name = (data.get('player_name') or '').strip()
    target_deck_id = data.get('target_deck_id')
    source_deck_ids = data.get('source_deck_ids')
    if (not player_name or not isinstance(target_deck_id, int) or isinstance(target_deck_id, bool)
            or not isinstance(source_deck_ids, list) or not source_deck_ids
            or any(not isinstance(deck_id, int) or isinstance(deck_id, bool) for deck_id in source_deck_ids)):
        return jsonify({"error": "player_name, target_deck_id, and source_deck_ids are required"}), 400
    if target_deck_id in source_deck_ids or len(set(source_deck_ids)) != len(source_deck_ids):
        return jsonify({"error": "Choose a distinct target deck and unique source decks"}), 400

    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM players WHERE name = %s FOR UPDATE", (player_name,))
                player = cur.fetchone()
                if player is None:
                    return jsonify({"error": "Player not found"}), 404
                owner_id = player['id']

                cur.execute("""
                    SELECT d.id, d.deck_name, d.archived, d.is_manual,
                           EXISTS (SELECT 1 FROM archidekt_folder_decks fd WHERE fd.deck_id = d.id) AS in_folder
                    FROM decks d
                    WHERE d.id = %s AND d.owner_id = %s
                    FOR UPDATE OF d
                """, (target_deck_id, owner_id))
                target = cur.fetchone()
                if target is None:
                    return jsonify({"error": "Target deck not found for this player"}), 404
                if not target['in_folder'] or target['archived']:
                    return jsonify({"error": "The deck to keep must be an active deck currently managed by an Archidekt folder"}), 409

                cur.execute("""
                    SELECT d.id, d.deck_name, d.is_manual,
                           EXISTS (SELECT 1 FROM archidekt_folder_decks fd WHERE fd.deck_id = d.id) AS in_folder
                    FROM decks d
                    WHERE d.owner_id = %s AND d.id = ANY(%s)
                    FOR UPDATE OF d
                """, (owner_id, source_deck_ids))
                sources = cur.fetchall()
                if len(sources) != len(source_deck_ids):
                    return jsonify({"error": "One or more source decks do not belong to this player"}), 404
                if any(source['in_folder'] for source in sources):
                    return jsonify({"error": "Source decks must be outside all Archidekt folders"}), 409

                history_rows = 0
                source_names = []
                for source in sources:
                    cur.execute("UPDATE game_performance SET deck_id = %s WHERE deck_id = %s", (target_deck_id, source['id']))
                    history_rows += cur.rowcount
                    cur.execute("DELETE FROM decks WHERE id = %s AND owner_id = %s", (source['id'], owner_id))
                    if cur.rowcount != 1:
                        raise RuntimeError("A source deck could not be removed after its history was moved")
                    source_names.append(source['deck_name'])
            conn.commit()
        return jsonify({
            "status": "success",
            "target_deck": target['deck_name'],
            "merged_decks": source_names,
            "history_rows": history_rows,
        })
    except Exception as error:
        print(f"Error merging decks for {player_name}: {error}")
        return server_error()


@app.route('/players/select_commander', methods=['POST'])
def select_deck_commander():
    data = request.json or {}
    deck_id = data.get('deck_id')
    commander_id = data.get('commander_id', '')
    if not isinstance(deck_id, int) or not isinstance(commander_id, str):
        return jsonify({"error": "deck_id and commander_id are required"}), 400
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT commander_options FROM decks WHERE id = %s
                """, (deck_id,))
                row = cur.fetchone()
                if row is None:
                    return jsonify({"error": "Deck not found"}), 404
                commanders = row['commander_options'] or []
                selected = next((c for c in commanders if c.get('id') == commander_id), None)
                if selected is None:
                    return jsonify({"error": "That commander is no longer in this deck"}), 409
                partner = next((c for c in commanders if c.get('id') != commander_id), None)
                cur.execute("""
                    UPDATE decks
                    SET selected_commander_id = %s, art_url = %s, art_url_partner = %s
                    WHERE id = %s
                """, (
                    commander_id,
                    selected.get('artUrl') or '',
                    (partner or {}).get('artUrl') or '',
                    deck_id,
                ))
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as error:
        print(f"Error selecting deck commander: {error}")
        return server_error()


@app.route('/players/set_deck_nickname', methods=['POST'])
def set_deck_nickname():
    data = request.json or {}
    deck_id = data.get('deck_id')
    nickname = data.get('nickname')
    if not isinstance(deck_id, int) or isinstance(deck_id, bool) or not isinstance(nickname, str):
        return jsonify({"error": "deck_id and nickname are required"}), 400
    nickname = nickname.strip()
    if len(nickname) > 80:
        return jsonify({"error": "Nickname must be 80 characters or fewer"}), 400
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE decks SET nickname = %s WHERE id = %s", (nickname, deck_id))
                if cur.rowcount == 0:
                    return jsonify({"error": "Deck not found"}), 404
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as error:
        print(f"Error setting deck nickname: {error}")
        return server_error()


@app.route('/players/set_deck_exclude', methods=['POST'])
def set_deck_exclude():
    data = request.json or {}
    deck_id = data.get('deck_id')
    exclude = data.get('exclude')
    if not isinstance(deck_id, int) or not isinstance(exclude, bool):
        return jsonify({"error": "deck_id and exclude are required"}), 400
    try:
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE decks SET exclude = %s WHERE id = %s AND archived = FALSE", (exclude, deck_id))
                if cur.rowcount == 0:
                    return jsonify({"error": "Active deck not found"}), 404
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as error:
        print(f"Error changing deck visibility: {error}")
        return server_error()

@app.route('/players/delete_player', methods=['POST'])
def delete_player():
    try:
        data = request.json
        player_name = data.get('player_name', '').strip()
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT EXISTS (
                        SELECT 1 FROM decks
                        WHERE owner_id = (SELECT id FROM players WHERE name = %s)
                    ) AS has_decks
                """, (player_name,))
                if cur.fetchone()['has_decks']:
                    return jsonify({"error": "This player still owns decks. Decks are retained permanently, so players with deck records can't be deleted."}), 409
                try:
                    cur.execute("DELETE FROM players WHERE name = %s", (player_name,))
                except RestrictViolation:
                    conn.rollback()
                    return jsonify({"error": "This player still owns deck records and can't be deleted."}), 409
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as e:
        print(f"Error deleting player: {e}")
        return server_error()

@app.route('/players/add_deck', methods=['POST'])
def add_deck():
    try:
        data = request.json
        if not is_link_or_blank(data.get('art_url')):
            return bad_url_response('Art URL')
        if data.get('art_url_partner') != 'partner' and not is_link_or_blank(data.get('art_url_partner')):
            return bad_url_response('Partner art URL')
        player_name = data.get('player_name', '')
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM players WHERE name = %s FOR UPDATE", (player_name,))
                row = cur.fetchone()
                if row is None:
                    return jsonify({"error": "Player not found"}), 404
                owner_id = row['id']

                archidekt_id = parse_archidekt_deck_id(data.get('archidekt', ''))
                if archidekt_id:
                    cur.execute("SELECT 1 FROM decks WHERE owner_id = %s AND archidekt_deck_id = %s LIMIT 1", (owner_id, archidekt_id))
                    if cur.fetchone():
                        return jsonify({"error": "A deck with this Archidekt ID already exists for this player."}), 409

                cur.execute("""
                    SELECT 1 FROM decks
                    WHERE owner_id = %s AND lower(btrim(deck_name)) = lower(btrim(%s))
                    LIMIT 1
                """, (owner_id, data.get('deck', '')))
                if cur.fetchone():
                    return jsonify({"error": "A deck with this name already exists for this player. Archived decks keep their names reserved to protect game history."}), 409

                cur.execute("SELECT COALESCE(MAX(row_order), -1) + 1 AS next_order FROM decks WHERE owner_id = %s", (owner_id,))
                next_order = cur.fetchone()['next_order']

                cur.execute("""
                    INSERT INTO decks (owner_id, deck_name, art_url, art_url_partner, color_id, exclude, archidekt_deck_id, row_order)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    owner_id,
                    data.get('deck', ''),
                    data.get('art_url', ''),
                    data.get('art_url_partner', ''),
                    data.get('colors', ''),
                    bool(data.get('exclude')),
                    archidekt_id,
                    next_order,
                ))
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as e:
        print(f"Error adding deck: {e}")
        return server_error()

@app.route('/players/update_deck', methods=['POST'])
def update_deck():
    try:
        data = request.json
        if not is_link_or_blank(data.get('art_url')):
            return bad_url_response('Art URL')
        if data.get('art_url_partner') != 'partner' and not is_link_or_blank(data.get('art_url_partner')):
            return bad_url_response('Partner art URL')
        player_name = data.get('player_name', '')
        original_deck = data.get('original_deck', '')
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM players WHERE name = %s FOR UPDATE", (player_name,))
                player = cur.fetchone()
                if player is None:
                    return jsonify({"error": "Player not found"}), 404

                cur.execute("""
                    SELECT id, is_manual, archidekt_deck_id,
                           EXISTS (SELECT 1 FROM archidekt_folder_decks fd WHERE fd.deck_id = decks.id) AS in_folder
                    FROM decks
                    WHERE owner_id = %s AND deck_name = %s
                    LIMIT 1
                """, (player['id'], original_deck))
                current_deck = cur.fetchone()
                if current_deck is None:
                    return jsonify({"error": "Deck not found"}), 404
                if not current_deck['is_manual']:
                    return jsonify({"error": "Folder-synced deck details are managed by Archidekt. You can still edit its nickname, visibility, and commander art."}), 409
                if current_deck['in_folder']:
                    return jsonify({"error": "Deck details cannot be edited while this deck is in an Archidekt folder. Remove it from the folder first."}), 409

                archidekt_id = parse_archidekt_deck_id(data.get('archidekt', ''))
                if archidekt_id:
                    cur.execute("""
                        SELECT 1 FROM decks WHERE owner_id = %s AND archidekt_deck_id = %s AND id <> %s LIMIT 1
                    """, (player['id'], archidekt_id, current_deck['id']))
                    if cur.fetchone():
                        return jsonify({"error": "A deck with this Archidekt ID already exists for this player."}), 409
                if archidekt_id != current_deck['archidekt_deck_id']:
                    cur.execute("SELECT 1 FROM archidekt_folder_decks WHERE deck_id = %s LIMIT 1", (current_deck['id'],))
                    if cur.fetchone():
                        return jsonify({"error": "Sync or remove the folder before changing this deck's Archidekt ID."}), 409

                cur.execute("""
                    SELECT 1 FROM decks
                    WHERE owner_id = %s
                      AND id <> %s
                      AND lower(btrim(deck_name)) = lower(btrim(%s))
                    LIMIT 1
                """, (player['id'], current_deck['id'], data.get('deck', '')))
                if cur.fetchone():
                    return jsonify({"error": "A deck with this name already exists for this player. Archived decks keep their names reserved to protect game history."}), 409

                cur.execute("""
                    UPDATE decks SET
                        deck_name = %s,
                        art_url = %s,
                        art_url_partner = %s,
                        color_id = %s,
                        exclude = %s,
                        archidekt_deck_id = %s
                    WHERE id = %s
                """, (
                    data.get('deck', ''),
                    data.get('art_url', ''),
                    data.get('art_url_partner', ''),
                    data.get('colors', ''),
                    bool(data.get('exclude')),
                    archidekt_id,
                    current_deck['id'],
                ))
                if cur.rowcount == 0:
                    return jsonify({"error": "Deck not found"}), 404
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as e:
        print(f"Error updating deck: {e}")
        return server_error()

@app.route('/players/delete_deck', methods=['POST'])
@app.route('/players/archive_deck', methods=['POST'])
def archive_deck():
    try:
        data = request.json
        player_name = data.get('player_name', '')
        deck_name = data.get('deck', '')
        archived = data.get('archived', True)
        if not isinstance(archived, bool):
            return jsonify({"error": "archived must be a boolean"}), 400
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE decks SET archived = %s
                    WHERE owner_id = (SELECT id FROM players WHERE name = %s)
                      AND deck_name = %s
                """, (archived, player_name, deck_name))
                if cur.rowcount == 0:
                    return jsonify({"error": "Deck not found"}), 404
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as e:
        print(f"Error archiving deck: {e}")
        return server_error()

@app.route('/players/update_pfp', methods=['POST'])
def update_pfp():
    try:
        data = request.json
        if not is_link_or_blank(data.get('art_url')):
            return bad_url_response('Profile picture')
        player_name = data.get('player_name', '')
        art_url = data.get('art_url', '')
        with get_db_connection() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE players SET pfp_url = %s WHERE name = %s", (art_url, player_name))
                if cur.rowcount == 0:
                    return jsonify({"error": "Player not found"}), 404
            conn.commit()
        return jsonify({"status": "success"})
    except Exception as e:
        print(f"Error updating pfp: {e}")
        return server_error()

if __name__ == '__main__':
    app.run(port=8000, debug=True, use_reloader=False)
