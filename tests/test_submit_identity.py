import os
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

import main


class FakeCursor:
    def __init__(self):
        self.performance_rows = []
        self.winner_links = []
        self.game_ids = set()
        self.next_row = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=None):
        params = params or ()
        sql = " ".join(query.split())
        self.next_row = None

        if sql.startswith("SELECT d.id FROM decks d"):
            if "WHERE d.id = %s AND pl.name = %s" in sql:
                requested_id, owner = params
                if requested_id == 100 and owner == "Alice":
                    self.next_row = {"id": 100}
            elif "LOWER(TRIM(d.deck_name))" in sql:
                owner, deck_name = params
                if owner == "Alice" and deck_name.strip().casefold() == "dragon deck":
                    self.next_row = {"id": 100}
        elif sql.startswith("SELECT id FROM players WHERE id = %s AND name = %s"):
            player_id, name = params
            if player_id == 7 and name == "Alice":
                self.next_row = {"id": 7}
        elif sql.startswith("SELECT id FROM players WHERE name = %s"):
            (name,) = params
            if name == "Alice":
                self.next_row = {"id": 7}
            elif name == "Guest":
                # A real player may happen to use the reserved-looking label.
                self.next_row = {"id": 8}
        elif sql.startswith("INSERT INTO game_performance"):
            if sql.count("%s") != len(params):
                raise AssertionError(
                    f"game_performance INSERT has {sql.count('%s')} placeholders for {len(params)} parameters"
                )
            columns = sql.split("(", 1)[1].split(")", 1)[0].replace(" ", "").split(",")
            self.performance_rows.append(dict(zip(columns, params)))
            self.next_row = {"id": len(self.performance_rows)}
        elif sql.startswith("UPDATE games SET winner_performance_id = %s"):
            self.winner_links.append(params)
        elif sql.startswith("INSERT INTO games"):
            if params[0] not in self.game_ids:
                self.game_ids.add(params[0])
                self.next_row = {"id": params[0]}
        else:
            raise AssertionError(f"Unexpected SQL in submit test: {sql}")

    def fetchone(self):
        row, self.next_row = self.next_row, None
        return row


class FakeConnection:
    def __init__(self):
        self.fake_cursor = FakeCursor()
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        return self.fake_cursor

    def commit(self):
        self.committed = True


class SubmitIdentityTests(unittest.TestCase):
    def submit(self, players):
        fake_connection = FakeConnection()
        payload = {
            "timestamp": "2026-11-04T12:00:00Z",
            "turn": 8,
            "players": players,
        }
        with patch.dict(os.environ, {"WRITE_PASSCODE": "test-passcode"}), patch(
            "main.get_db_connection", return_value=fake_connection
        ):
            response = main.app.test_client().post(
                "/submit",
                json=payload,
                headers={"X-Write-Passcode": "test-passcode"},
            )
        return response, fake_connection

    @staticmethod
    def player(name, deck, deck_owner, *, deck_id=None, player_id=None, turn_died=""):
        return {
            "player": name,
            "player_id": player_id,
            "deck": deck,
            "deck_id": deck_id,
            "deck_owner": deck_owner,
            "turn_died": turn_died,
            "seat_position": "1",
            "colors": "UB",
            "art_url": "https://example.test/art.jpg",
            "stats": {"startLands": 3, "lands": 4, "otherManaSources": 3},
        }

    def test_guest_can_borrow_a_tracked_deck(self):
        response, conn = self.submit([
            self.player("Alice", "Dragon Deck", "Alice", deck_id=100, player_id=7, turn_died="win"),
            self.player("Guest", "Dragon Nickname", "Alice", deck_id=100),
        ])

        self.assertEqual(response.status_code, 200)
        self.assertTrue(conn.committed)
        guest = conn.fake_cursor.performance_rows[1]
        self.assertEqual(guest["player"], "Guest")
        self.assertIsNone(guest["player_id"])
        self.assertEqual(guest["deck_id"], 100)
        self.assertEqual(guest["deck"], "Dragon Nickname")
        self.assertEqual(guest["deck_owner"], "Alice")
        self.assertEqual(conn.fake_cursor.winner_links[0][0], 1)

    def test_retry_with_same_submission_id_does_not_duplicate_game(self):
        fake_connection = FakeConnection()
        payload = {
            "timestamp": "2026-11-04T12:00:00Z",
            "submission_id": "58fe6775-4ee4-45ef-8718-114b231f2ab1",
            "turn": 8,
            "players": [self.player("Alice", "Dragon Deck", "Alice", deck_id=100, player_id=7, turn_died="win")],
        }
        with patch.dict(os.environ, {"WRITE_PASSCODE": "test-passcode"}), patch(
            "main.get_db_connection", return_value=fake_connection
        ):
            client = main.app.test_client()
            first = client.post("/submit", json=payload, headers={"X-Write-Passcode": "test-passcode"})
            second = client.post("/submit", json=payload, headers={"X-Write-Passcode": "test-passcode"})

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.get_json()["game_id"], second.get_json()["game_id"])
        self.assertEqual(len(fake_connection.fake_cursor.game_ids), 1)
        self.assertEqual(len(fake_connection.fake_cursor.performance_rows), 1)

    def test_submit_combines_legacy_queued_rocks_and_dorks(self):
        player = self.player("Alice", "Dragon Deck", "Alice", deck_id=100, player_id=7, turn_died="win")
        player["stats"] = {"startLands": 3, "lands": 4, "rocks": 2, "dorks": 1}
        response, conn = self.submit([player])

        self.assertEqual(response.status_code, 200)
        row = conn.fake_cursor.performance_rows[0]
        self.assertEqual(row["other_mana_sources"], 3)
        self.assertFalse(row["other_mana_sources_infinite"])

    def test_submit_marks_combined_sources_infinite_if_old_category_was_infinite(self):
        player = self.player("Alice", "Dragon Deck", "Alice", deck_id=100, player_id=7, turn_died="win")
        player["stats"] = {"startLands": 3, "lands": 4, "rocks": "infinite", "dorks": 1}
        response, conn = self.submit([player])

        self.assertEqual(response.status_code, 200)
        row = conn.fake_cursor.performance_rows[0]
        self.assertIsNone(row["other_mana_sources"])
        self.assertTrue(row["other_mana_sources_infinite"])

    def test_tracked_player_can_use_an_other_deck_without_a_deck_fk(self):
        response, conn = self.submit([
            self.player("Alice", "My One-Off Other Deck", "Alice", player_id=7, turn_died="win"),
        ])

        self.assertEqual(response.status_code, 200)
        other = conn.fake_cursor.performance_rows[0]
        self.assertEqual(other["player_id"], 7)
        self.assertIsNone(other["deck_id"])
        self.assertEqual(other["player"], "Alice")
        self.assertEqual(other["deck"], "My One-Off Other Deck")
        self.assertEqual(other["deck_owner"], "Alice")
        self.assertEqual(other["colors"], "UB")
        self.assertEqual(other["art_url"], "https://example.test/art.jpg")

    def test_explicit_other_and_guest_ids_stay_null_even_if_names_match(self):
        response, conn = self.submit([
            self.player("Alice", "Dragon Deck", "Alice", deck_id=100, player_id=7),
            self.player("Guest", "Dragon Deck", "Alice", deck_id=None, player_id=None),
            self.player("Guest", "Other", "Guest", deck_id=None, player_id=None),
        ])

        self.assertEqual(response.status_code, 200)
        tracked = conn.fake_cursor.performance_rows[0]
        guest_other = conn.fake_cursor.performance_rows[1]
        guest_untracked = conn.fake_cursor.performance_rows[2]
        self.assertEqual(tracked["deck_id"], 100)
        self.assertEqual(guest_other["player"], "Guest")
        self.assertIsNone(guest_other["player_id"])
        self.assertIsNone(guest_other["deck_id"])
        self.assertEqual(guest_other["deck"], "Dragon Deck")
        self.assertIsNone(guest_untracked["player_id"])
        self.assertIsNone(guest_untracked["deck_id"])
        self.assertEqual(guest_untracked["deck_owner"], "Guest")


class FolderNameConflictTests(unittest.TestCase):
    def test_same_archidekt_id_duplicate_rows_do_not_block_sync(self):
        existing = [
            {"id": 10, "deck_name": "Dragon Deck", "archidekt_deck_id": "359"},
            {"id": 11, "deck_name": "Dragon Deck", "archidekt_deck_id": "359"},
        ]
        canonical = {"359": existing[0]}
        imported = [{"id": "359", "name": "Dragon Deck"}]

        self.assertEqual(main.folder_deck_name_conflicts(existing, canonical, imported), [])

    def test_same_name_with_different_archidekt_id_still_conflicts(self):
        existing = [
            {"id": 10, "deck_name": "Dragon Deck", "archidekt_deck_id": "old-id"},
        ]
        imported = [{"id": "359", "name": "Dragon Deck"}]

        self.assertEqual(main.folder_deck_name_conflicts(existing, {}, imported), ["Dragon Deck"])


class FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return b'{"ok": true}'


class RetryTests(unittest.TestCase):
    def test_fetch_json_retries_rate_limit_response(self):
        class Opener:
            attempts = 0

            def open(self, _request, timeout):
                self.attempts += 1
                if timeout != 18:
                    raise AssertionError("Unexpected timeout")
                if self.attempts == 1:
                    raise HTTPError("https://archidekt.com/api", 429, "Too Many Requests", {"Retry-After": "0"}, None)
                return FakeResponse()

        opener = Opener()
        with patch("main.build_opener", return_value=opener), patch("main.time.sleep"):
            result = main.fetch_json("https://archidekt.com/api", {"archidekt.com"})

        self.assertEqual(result, {"ok": True})
        self.assertEqual(opener.attempts, 2)

    def test_all_failed_deck_reads_return_diagnostics_with_folder_ids(self):
        with patch("main.fetch_archidekt_folder_deck_ids", return_value=["123"]), patch(
            "main.fetch_archidekt_deck", side_effect=ValueError("HTTP Error 429: Too Many Requests")
        ):
            ids, decks, failures = main.folder_sync_snapshot("99")

        self.assertEqual(ids, ["123"])
        self.assertEqual(decks, [])
        self.assertEqual(failures, [{"id": "123", "error": "HTTP Error 429: Too Many Requests"}])


class FolderSyncWriteTests(unittest.TestCase):
    def test_sync_renames_present_decks_restores_them_and_archives_missing_decks(self):
        class SyncCursor:
            def __init__(self):
                self.next_one = None
                self.rows = [
                    {
                        "id": 10,
                        "row_order": 0,
                        "deck_name": "Old Name",
                        "archidekt_deck_id": "123",
                        "archived": True,
                        "exclude": False,
                        "commander_options": [{"id": "commander-1", "name": "Commander", "artUrl": "https://example.test/crop.jpg"}],
                        "selected_commander_id": "commander-1",
                        "is_manual": False,
                    },
                    {
                        "id": 11,
                        "row_order": 1,
                        "deck_name": "Removed Deck",
                        "archidekt_deck_id": "456",
                        "archived": False,
                        "exclude": False,
                        "commander_options": [],
                        "selected_commander_id": "",
                        "is_manual": False,
                    },
                    {
                        "id": 12,
                        "row_order": 2,
                        "deck_name": "Manual Deck",
                        "archidekt_deck_id": None,
                        "archived": False,
                        "exclude": False,
                        "commander_options": [],
                        "selected_commander_id": "",
                        "is_manual": True,
                    },
                ]
                self.next_all = []
                self.updates = []
                self.archive_update = None
                self.activate_update = None

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def execute(self, query, params=None):
                sql = " ".join(query.split())
                params = params or ()
                self.next_one = None
                self.next_all = []
                if sql.startswith("SELECT id FROM players WHERE name = %s FOR UPDATE"):
                    self.next_one = {"id": 1}
                elif sql.startswith("SELECT id FROM player_archidekt_folders"):
                    self.next_one = {"id": 5}
                elif sql.startswith("SELECT deck_id FROM archidekt_folder_decks WHERE folder_config_id"):
                    self.next_all = [{"deck_id": 10}, {"deck_id": 11}]
                elif sql.startswith("SELECT fd.deck_id FROM archidekt_folder_decks"):
                    self.next_all = []
                elif sql.startswith("SELECT id, row_order, deck_name, archidekt_deck_id"):
                    self.next_all = self.rows
                elif sql.startswith("DELETE FROM archidekt_folder_decks"):
                    return
                elif sql.startswith("UPDATE decks SET deck_name = %s"):
                    self.updates.append((sql, params))
                elif sql.startswith("INSERT INTO archidekt_folder_decks"):
                    return
                elif sql.startswith("UPDATE decks SET archived = TRUE"):
                    self.archive_update = (sql, params)
                elif sql.startswith("UPDATE decks SET archived = FALSE"):
                    self.activate_update = (sql, params)
                else:
                    raise AssertionError(f"Unexpected sync SQL: {sql}")

            def fetchone(self):
                row, self.next_one = self.next_one, None
                return row

            def fetchall(self):
                rows, self.next_all = self.next_all, []
                return rows

        class SyncConnection:
            def __init__(self):
                self.fake_cursor = SyncCursor()
                self.committed = False

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def cursor(self):
                return self.fake_cursor

            def commit(self):
                self.committed = True

        connection = SyncConnection()
        imported = [{
            "id": "123",
            "name": "Renamed Deck",
            "colors": "WU",
            "created_at": None,
            "commanders": [{"id": "commander-1", "name": "Commander", "artUrl": "https://example.test/crop.jpg"}],
        }]
        with patch.dict(os.environ, {"WRITE_PASSCODE": "test-passcode"}), patch(
            "main.get_db_connection", return_value=connection
        ), patch("main.folder_sync_snapshot", return_value=(["123"], imported, [])) as snapshot_mock, patch(
            "main.fetch_archidekt_folder_deck_ids", return_value=["123"]
        ):
            client = main.app.test_client()
            preview_response = client.post(
                "/players/sync_folder",
                json={"player_name": "Alice", "folder_id": "99", "confirm": False},
                headers={"X-Write-Passcode": "test-passcode"},
            )
            token = preview_response.get_json()["sync_token"]
            response = client.post(
                "/players/sync_folder",
                json={"player_name": "Alice", "folder_id": "99", "confirm": True, "sync_token": token},
                headers={"X-Write-Passcode": "test-passcode"},
            )

        self.assertEqual(preview_response.status_code, 200)
        self.assertEqual(snapshot_mock.call_count, 1)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(connection.committed)
        self.assertEqual(response.get_json()["restored"], ["Old Name"])
        update_sql, update_params = connection.fake_cursor.updates[0]
        self.assertIn("deck_name = %s", update_sql)
        self.assertIn("archived = FALSE", update_sql)
        self.assertNotIn("nickname", update_sql)
        self.assertEqual(update_params[0], "Renamed Deck")
        self.assertEqual(update_params[-1], 10)
        _, activate_params = connection.fake_cursor.activate_update
        self.assertEqual(activate_params, (1, [10]))
        _, archive_params = connection.fake_cursor.archive_update
        self.assertEqual(archive_params, (1, [11]))


class FolderPreviewTokenTests(unittest.TestCase):
    def test_expired_confirmation_token_requires_a_new_preview(self):
        with patch.dict(os.environ, {"WRITE_PASSCODE": "test-passcode"}), patch(
            "main.get_folder_sync_preview", return_value=None
        ), patch("main.folder_sync_snapshot", side_effect=AssertionError("must not resync without a preview")), patch(
            "main.get_db_connection", side_effect=AssertionError("must not write without a preview")
        ):
            response = main.app.test_client().post(
                "/players/sync_folder",
                json={"player_name": "Alice", "folder_id": "99", "confirm": True, "sync_token": "expired"},
                headers={"X-Write-Passcode": "test-passcode"},
            )

        self.assertEqual(response.status_code, 409)
        self.assertIn("Preview the folder again", response.get_json()["error"])


if __name__ == "__main__":
    unittest.main()
