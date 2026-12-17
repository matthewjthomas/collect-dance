import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from main import Database, IMDbListError, IMDBScraper, PlexAPI, RadarrAPI, SundanceSync


class SundanceSyncTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name).resolve()
        self.db_path = self.root / "mounted" / "sundance.db"
        self.db_path.parent.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        env = patch.dict(os.environ, {"DB_PATH": str(self.db_path)}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_migrates_an_accessible_legacy_db_without_overwriting_target(self):
        legacy = Database()
        legacy.add_movie("tt123", "Cached Film", 2025, "Premieres", 2026)
        legacy.mark_added_to_radarr("tt123", 8)

        sync = SundanceSync()
        self.assertEqual(sync.db.db_path, self.db_path)
        movies = sync.db.get_movies_by_collection(2026, "Premieres")
        self.assertEqual(movies[0]["radarr_id"], 8)
        legacy.add_movie("tt456", "Legacy Only", 2025, "Premieres", 2026)
        self.assertEqual(SundanceSync().db.get_movies_by_collection(2026, "Premieres"), movies)

    def test_retry_matches_cached_movie_after_plex_import_during_imdb_outage(self):
        db = Database(self.db_path)
        db.add_movie("tt123", "Cached Film", 2025, "Premieres", 2026)
        db.mark_added_to_radarr("tt123", 8)
        os.environ["IMDB_LISTS"] = ", https://www.imdb.com/list/ls123/"
        plex = PlexAPI("http://plex.test", "test-token")
        plex.session = Mock()
        sections = Mock()
        sections.json.return_value = {"MediaContainer": {"Directory": [{"type": "movie", "key": "1"}]}}
        missing_movie = Mock()
        missing_movie.json.return_value = {"MediaContainer": {}}
        imported_movie = Mock()
        imported_movie.json.return_value = {
            "MediaContainer": {"Metadata": [{"title": "Cached Film", "year": 2025, "ratingKey": "7"}]}
        }
        collections = Mock()
        collections.json.return_value = {
            "MediaContainer": {"Metadata": [{"title": "Sundance 2026 - Premieres", "ratingKey": "10"}]}
        }
        plex.session.get.side_effect = [sections, missing_movie, sections, imported_movie, collections]

        for expected_collection_count in (0, 1):
            sync = SundanceSync()
            sync.plex = plex
            with (
                patch.object(sync.scraper, "scrape_list", side_effect=IMDbListError("human-verification page")),
                patch("main.time.sleep"),
                self.assertLogs("main", level="INFO") as logs,
            ):
                sync.run()
            self.assertIn("continuing with saved movie data", "\n".join(logs.output))
            self.assertNotIn("Saved 0 movies", "\n".join(logs.output))
            self.assertEqual(plex.session.put.call_count, expected_collection_count)

        plex.session.put.assert_called_once_with(
            "http://plex.test/library/sections/1/all",
            params={"type": "1", "id": "7", "collection[0].tag.tag": "Sundance 2026 - Premieres"},
        )

    def test_csv_bootstraps_empty_db_and_preserves_category_exclusions(self):
        export = self.root / "Sundance 2026 - Documentary.csv"
        export.write_text(
            'Const,Title,Year,Description\n'
            'tt123,"A Film, With a Comma",2025,\n'
            'tt456,Midnight Film,2026,"Category: Midnight\nList notes"\n'
            'tt789,Short Film,2026,Category: Shorts\n',
            encoding="utf-8-sig",
        )
        os.environ["IMDB_LIST_FILES"] = str(export)
        sync = SundanceSync()
        sync.plex = Mock()
        sync.plex.find_movie_library.return_value = "1"
        sync.plex.search_movie.side_effect = [
            {"ratingKey": "7"},
            {"ratingKey": "8"},
        ]
        with patch("main.time.sleep"):
            sync.run()

        self.assertEqual(
            sync.db.get_movies_by_collection(2026, "Documentary")[0]["title"],
            "A Film, With a Comma",
        )
        self.assertEqual(sync.plex.search_movie.call_count, 2)
        self.assertEqual(sync.plex.create_collection.call_count, 2)
        sync.plex.create_collection.assert_any_call("1", "Sundance 2026 - Documentary", ["7"])
        sync.plex.create_collection.assert_any_call("1", "Sundance 2026 - Midnight", ["8"])

    def test_invalid_export_does_not_store_a_partial_list(self):
        export = self.root / "Sundance 2026.csv"
        export.write_text("Const,Title,Year\ntt123,Good Film,2026\ninvalid,Bad Film,2026\n", encoding="utf-8")
        os.environ["IMDB_LIST_FILES"] = str(export)
        sync = SundanceSync()
        with self.assertLogs("main", level="WARNING") as logs:
            sync.run()
        self.assertIn("invalid movie on CSV line 3", "\n".join(logs.output))
        self.assertEqual(sync.db.get_collections(), [])

    def test_cache_only_mode_reconciles_plex(self):
        sync = SundanceSync()
        sync.db.add_movie("tt123", "Cached Film", 2025, "Premieres", 2026)
        sync.plex = Mock()
        sync.plex.find_movie_library.return_value = "1"
        sync.plex.search_movie.return_value = {"ratingKey": "7"}
        with patch("main.time.sleep"):
            sync.run()
        sync.plex.create_collection.assert_called_once_with("1", "Sundance 2026 - Premieres", ["7"])


    def test_sundance_radarr_import_and_outage_retry_use_same_cached_id(self):
        os.environ["SUNDANCE_LINEUP_URLS"] = "https://www.sundance.org/blogs/lineup/"
        sync = SundanceSync()
        sync.radarr = RadarrAPI("http://radarr.test", "test-key")
        sync.radarr.session = Mock()
        movie = {"title": "Bedford Park", "year": 2026, "tmdbId": 12345}
        candidates, library, details = Mock(), Mock(), Mock()
        candidates.json.return_value = [movie]
        library.json.return_value = []
        details.json.return_value = [movie.copy()]
        sync.radarr.session.get.side_effect = [candidates, library, details]
        sync.radarr.session.post.return_value.json.return_value = {"id": 13}
        sync.plex = Mock()
        sync.plex.find_movie_library.return_value = "1"
        sync.plex.search_movie.side_effect = [None, {"ratingKey": "7"}]

        with (
            patch("main.time.sleep"),
            patch("main.fetch_lineup", side_effect=[
                (2026, [("Bedford Park", "Dramatic"), ("TV Project", "Episodic")]),
                requests.Timeout("test outage"),
            ]),
        ):
            sync.run()
            sync.plex.create_collection.assert_not_called()
            sync.run()

        sync.radarr.session.get.assert_any_call(
            "http://radarr.test/api/v3/movie/lookup",
            params={"term": "Bedford Park"},
            timeout=15,
        )
        sync.radarr.session.get.assert_any_call(
            "http://radarr.test/api/v3/movie/lookup/tmdb",
            params={"tmdbId": 12345},
            timeout=15,
        )
        self.assertEqual(sync.radarr.session.get.call_count, 3)
        sync.radarr.session.post.assert_called_once()
        saved = sync.db.get_movies_by_collection(2026, "Dramatic")[0]
        self.assertEqual((saved["radarr_id"], saved["tmdb_id"], saved["imdb_id"]), (13, 12345, None))
        sync.plex.create_collection.assert_called_once_with("1", "Sundance 2026 - Dramatic", ["7"])

    def test_plex_only_uses_tmdb_guid_and_retries_unresolved_films(self):
        os.environ["SUNDANCE_LINEUP_URLS"] = "https://www.sundance.org/blogs/lineup/"
        sync = SundanceSync()
        sync.plex = PlexAPI("http://plex.test", "test-token")
        sync.plex.session = Mock()
        sections = Mock()
        sections.json.return_value = {"MediaContainer": {"Directory": [{"type": "movie", "key": "1"}]}}
        no_match, match, collection = Mock(), Mock(), Mock()
        no_match.json.return_value = {"MediaContainer": {}}
        match.json.return_value = {"MediaContainer": {"Metadata": [{
            "title": "Josephine", "year": 2026, "ratingKey": "7", "Guid": [{"id": "tmdb://12345"}],
        }]}}
        collection.json.return_value = {"MediaContainer": {"Metadata": [{
            "title": "Sundance 2026 - Dramatic", "ratingKey": "8",
        }]}}
        sync.plex.session.get.side_effect = [sections, no_match, sections, match, match, collection]
        with (
            patch("main.fetch_lineup", return_value=(2026, [("Josephine", "Dramatic")])),
            patch("main.time.sleep"),
        ):
            sync.run()
            self.assertEqual(sync.db.get_collections(), [])
            sync.run()

        self.assertEqual(sync.db.get_lineup_match(2026, "Josephine", "Dramatic"),
                         (12345, None, "Josephine", 2026))
        sync.plex.session.put.assert_called_once()

    def test_official_membership_preserves_existing_radarr_state_and_other_festival(self):
        db = Database(self.db_path)
        db.add_movie("tt123", "Old Film", 1999, "Premieres", 2025)
        db.mark_added_to_radarr("tt123", 8)
        db.add_movie("tt123", "Old Film", 1999, "Legacy", 2026, lineup_title="Old Film")
        db.add_movie("tt123", "Old Film", 1999, "Dramatic", 2025, lineup_title="Old Film")
        self.assertEqual(db.get_collections(), [
            {"festival_year": 2026, "category": "Legacy"},
            {"festival_year": 2025, "category": "Dramatic"},
        ])
        self.assertEqual(db.get_movies_by_collection(2026, "Legacy")[0]["radarr_id"], 8)
        self.assertEqual(db.get_movies_not_in_radarr(), [])

    def test_migrates_existing_imdb_only_database_with_lineup_memberships(self):
        conn = sqlite3.connect(self.db_path)
        conn.executescript("""
            CREATE TABLE movies (id INTEGER PRIMARY KEY AUTOINCREMENT, imdb_id TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL, year INTEGER NOT NULL, category TEXT NOT NULL,
                festival_year INTEGER NOT NULL, radarr_id INTEGER, added_to_radarr BOOLEAN DEFAULT 0,
                added_to_plex BOOLEAN DEFAULT 0, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE sundance_matches (festival_year INTEGER, lineup_title TEXT, category TEXT,
                imdb_id TEXT NOT NULL REFERENCES movies(imdb_id), PRIMARY KEY (festival_year, lineup_title, category));
            INSERT INTO movies (id, imdb_id, title, year, category, festival_year, radarr_id, added_to_radarr)
                VALUES (9, 'tt123', 'Film', 2025, 'General', 2025, 48, 1);
            INSERT INTO sundance_matches VALUES (2025, 'Film', 'Dramatic', 'tt123');
            INSERT INTO sundance_matches VALUES (2026, 'Film', 'Legacy', 'tt123');
        """)
        conn.close()
        db = Database(self.db_path)
        self.assertEqual(db.get_lineup_match(2026, "Film", "Legacy"), (None, "tt123", "Film", 2025))
        db.add_movie("tt123", "Film", 2025, "Dramatic", 2025, lineup_title="Film", tmdb_id=123)
        row = Database(self.db_path).get_movies_by_collection(2026, "Legacy")[0]
        self.assertEqual((row["id"], row["radarr_id"], row["tmdb_id"], row["imdb_id"]), (9, 48, 123, "tt123"))
        self.assertEqual(db.get_movies_not_in_radarr(), [])

    def test_links_separately_saved_tmdb_and_imdb_rows_when_both_ids_are_known(self):
        db = Database(self.db_path)
        db.add_movie(None, "Film", 2025, "Dramatic", 2025, lineup_title="Film", tmdb_id=123)
        db.add_movie("tt123", "Film", 2025, "Legacy", 2026)
        db.mark_added_to_radarr("tt123", 48)
        db.add_movie("tt123", "Film", 2025, "Dramatic", 2025, lineup_title="Film", tmdb_id=123)
        dramatic, = db.get_movies_by_collection(2025, "Dramatic")
        legacy, = db.get_movies_by_collection(2026, "Legacy")
        self.assertEqual(dramatic["id"], legacy["id"])
        self.assertEqual((dramatic["tmdb_id"], dramatic["imdb_id"], dramatic["radarr_id"]),
                         (123, "tt123", 48))

    def test_plex_prefers_tmdb_over_a_conflicting_imdb_match(self):
        plex = PlexAPI("http://plex.test", "test-token")
        plex.session = Mock()
        plex.session.get.return_value.json.return_value = {"MediaContainer": {"Metadata": [
            {"title": "Film", "year": 2025, "ratingKey": "7",
             "Guid": [{"id": "tmdb://456"}, {"id": "imdb://tt123"}]},
            {"title": "Film", "year": 2025, "ratingKey": "8",
             "Guid": [{"id": "tmdb://123"}]},
        ]}}
        self.assertEqual(plex.search_movie("tt123", "1", "Film", 2025, tmdb_id=123)["ratingKey"], "8")
        self.assertIsNone(plex.search_movie("tt123", "1", "Film", 2025, tmdb_id=999))


class IMDbScraperTests(unittest.TestCase):
    @patch("main.webdriver.Chrome")
    def test_challenge_heading_is_a_failure_even_if_browser_title_is_generic(self, chrome):
        driver = chrome.return_value
        driver.title = "IMDb"
        driver.find_elements.return_value = [Mock(text="Let's confirm you are human")]

        with self.assertRaisesRegex(IMDbListError, "human-verification page"):
            IMDBScraper().scrape_list("https://www.imdb.com/list/ls123/")

        driver.execute_script.assert_not_called()
        driver.quit.assert_called_once()

    @patch("main.time.sleep")
    @patch("main.webdriver.Chrome")
    def test_accessible_list_still_supplies_festival_year_and_movie(self, chrome, sleep):
        driver = chrome.return_value
        driver.title = "Sundance 2026 - Midnight"
        driver.find_elements.side_effect = [[], [Mock()]]
        driver.execute_script.return_value = 100
        driver.page_source = """
            <h1>Sundance 2026 - Midnight</h1>
            <li class="ipc-metadata-list-summary-item">
                <a href="/title/tt123/">1. Midnight Film</a>
                <span class="ipc-metadata-list-summary-item__li">2025</span>
            </li>
        """

        category, festival_year, movies = IMDBScraper().scrape_list("https://www.imdb.com/list/ls123/")
        self.assertEqual((category, festival_year), ("Midnight", 2026))
        self.assertEqual(movies, [{"imdb_id": "tt123", "title": "Midnight Film", "year": 2025, "category": "Midnight"}])
        driver.quit.assert_called_once()
