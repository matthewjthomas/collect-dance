#!/usr/bin/env python3
"""
Sundance Film Festival Collection Sync
Scrapes IMDB Sundance lists and syncs to Radarr and Plex
"""

import csv
import os
import sys
import tempfile
import time
import logging
import requests
import sqlite3
import schedule
from bs4 import BeautifulSoup
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional
import re
from selenium import webdriver
from selenium.common.exceptions import TimeoutException, WebDriverException
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from webdriver_manager.chrome import ChromeDriverManager
from sundance import fetch_lineup, match_film

# Configure logging - output to stdout for Docker logs
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)


def eligible_category(category):
    category = category.casefold()
    return category not in {"special screenings", "episodic"} and "short" not in category


def configured_db_path() -> Path:
    """Honor DB_PATH without abandoning an accessible legacy database."""
    legacy = Path("sundance.db").resolve()
    target = Path(os.getenv("DB_PATH") or "sundance.db").resolve()
    if target != legacy and not target.exists() and legacy.is_file():
        # Publish only a complete SQLite snapshot, and never replace an existing target.
        with tempfile.TemporaryDirectory(dir=target.parent) as temp_dir:
            snapshot = Path(temp_dir) / "sundance.db"
            with (
                closing(sqlite3.connect(legacy.as_uri() + "?mode=ro", uri=True)) as source,
                closing(sqlite3.connect(snapshot)) as destination,
            ):
                source.backup(destination)
            try:
                os.link(snapshot, target)
            except FileExistsError:
                pass
            else:
                logger.info("Migrated legacy database from %s to %s", legacy, target)
    return target


class Database:
    """Handle SQLite database operations"""
    
    def __init__(self, db_path: str | Path = "sundance.db"):
        self.db_path = db_path
        self.init_db()
    
    def init_db(self):
        """Create the schema or migrate existing IMDb-keyed rows atomically."""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._init_schema(conn)
        logger.info("Database initialized at %s", self.db_path)

    @staticmethod
    def _init_schema(cursor):
        movie_columns = {row[1] for row in cursor.execute("PRAGMA table_info(movies)")}
        migrate = bool(movie_columns) and "tmdb_id" not in movie_columns
        old_matches = migrate and cursor.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sundance_matches'"
        ).fetchone()
        if old_matches:
            cursor.execute("ALTER TABLE sundance_matches RENAME TO old_sundance_matches")
        if migrate:
            cursor.execute("ALTER TABLE movies RENAME TO old_movies")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS movies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                imdb_id TEXT UNIQUE,
                tmdb_id INTEGER UNIQUE CHECK (tmdb_id > 0),
                title TEXT NOT NULL,
                year INTEGER NOT NULL,
                category TEXT NOT NULL,
                festival_year INTEGER NOT NULL,
                radarr_id INTEGER,
                added_to_radarr BOOLEAN DEFAULT 0,
                added_to_plex BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CHECK (imdb_id IS NOT NULL OR tmdb_id IS NOT NULL)
            )
        ''')
        
        # Create collections table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS collections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                festival_year INTEGER NOT NULL,
                category TEXT NOT NULL,
                plex_collection_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(festival_year, category)
            )
        ''')
        
        # Create sync_log table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS sync_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sync_date TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                movies_added INTEGER DEFAULT 0,
                collections_created INTEGER DEFAULT 0,
                errors TEXT
            )
        ''')

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS sundance_matches (
                festival_year INTEGER NOT NULL,
                lineup_title TEXT NOT NULL,
                category TEXT NOT NULL,
                movie_id INTEGER NOT NULL REFERENCES movies(id),
                PRIMARY KEY (festival_year, lineup_title, category)
            )
        ''')
        
        if migrate:
            columns = ("id, imdb_id, title, year, category, festival_year, radarr_id, "
                       "added_to_radarr, added_to_plex, created_at, updated_at")
            cursor.execute(f"INSERT INTO movies ({columns}) SELECT {columns} FROM old_movies")
            if old_matches:
                cursor.execute('''
                    INSERT INTO sundance_matches (festival_year, lineup_title, category, movie_id)
                    SELECT s.festival_year, s.lineup_title, s.category, m.id
                    FROM old_sundance_matches AS s JOIN movies AS m ON m.imdb_id = s.imdb_id
                ''')
                cursor.execute("DROP TABLE old_sundance_matches")
            cursor.execute("DROP TABLE old_movies")
    
    def add_movie(self, imdb_id: str | None, title: str, year: int, category: str, festival_year: int,
                  lineup_title: str | None = None, tmdb_id: int | None = None):
        """Add or update a movie in the database"""
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN IMMEDIATE")
            by_tmdb = conn.execute("SELECT * FROM movies WHERE tmdb_id = ?", (tmdb_id,)).fetchone()
            by_imdb = conn.execute("SELECT * FROM movies WHERE imdb_id = ?", (imdb_id,)).fetchone()
            if by_imdb and tmdb_id and by_imdb["tmdb_id"] not in (None, tmdb_id):
                logger.warning("Ignoring conflicting IMDb ID %s for TMDb %s", imdb_id, tmdb_id)
                imdb_id, by_imdb = None, None
            if by_tmdb and imdb_id and by_tmdb["imdb_id"] not in (None, imdb_id):
                logger.warning("Keeping existing IMDb ID for TMDb %s", tmdb_id)
                imdb_id, by_imdb = None, None

            existing = by_tmdb or by_imdb
            now = datetime.now().isoformat(" ")
            if existing:
                movie_id = existing["id"]
                if by_tmdb and by_imdb and by_tmdb["id"] != by_imdb["id"]:
                    # The providers now link two previously separate records. Preserve
                    # both the legacy membership and any official lineup bindings.
                    conn.execute('''
                        INSERT OR IGNORE INTO sundance_matches
                        (festival_year, lineup_title, category, movie_id)
                        SELECT ?, ?, ?, ?
                        WHERE NOT EXISTS (
                            SELECT 1 FROM sundance_matches WHERE movie_id = ? AND festival_year = ?
                        )
                    ''', (by_imdb["festival_year"], by_imdb["title"], by_imdb["category"], movie_id,
                          by_imdb["id"], by_imdb["festival_year"]))
                    conn.execute("UPDATE sundance_matches SET movie_id = ? WHERE movie_id = ?",
                                 (movie_id, by_imdb["id"]))
                    conn.execute("DELETE FROM movies WHERE id = ?", (by_imdb["id"],))
                    conn.execute('''
                        UPDATE movies SET radarr_id = COALESCE(radarr_id, ?),
                        added_to_radarr = added_to_radarr OR ?, added_to_plex = added_to_plex OR ?
                        WHERE id = ?
                    ''', (by_imdb["radarr_id"], by_imdb["added_to_radarr"], by_imdb["added_to_plex"], movie_id))
                conn.execute('''
                    UPDATE movies SET imdb_id = COALESCE(?, imdb_id), tmdb_id = COALESCE(?, tmdb_id),
                        title = ?, year = ?, updated_at = ?,
                        category = CASE WHEN ? IS NULL THEN ? ELSE category END,
                        festival_year = CASE WHEN ? IS NULL THEN ? ELSE festival_year END
                    WHERE id = ?
                ''', (imdb_id, tmdb_id, title, year, now, lineup_title, category, lineup_title, festival_year, movie_id))
            else:
                movie_id = conn.execute('''
                    INSERT INTO movies (imdb_id, tmdb_id, title, year, category, festival_year, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                ''', (imdb_id, tmdb_id, title, year, category, festival_year, now)).lastrowid

            if lineup_title is not None:
                conn.execute('''
                    INSERT INTO sundance_matches (festival_year, lineup_title, category, movie_id)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(festival_year, lineup_title, category) DO UPDATE SET movie_id = excluded.movie_id
                ''', (festival_year, lineup_title, category, movie_id))

    def get_lineup_match(self, festival_year, lineup_title, category):
        with closing(sqlite3.connect(self.db_path)) as conn:
            return conn.execute('''
                SELECT m.tmdb_id, m.imdb_id, m.title, m.year
                FROM sundance_matches AS s JOIN movies AS m ON m.id = s.movie_id
                WHERE s.festival_year = ? AND s.lineup_title = ? AND s.category = ?
            ''', (festival_year, lineup_title, category)).fetchone()
    
    def get_movies_not_in_radarr(self) -> List[Dict]:
        """Get movies not yet added to Radarr"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT m.*, EXISTS (
                SELECT 1 FROM sundance_matches AS s WHERE s.movie_id = m.id
                AND lower(s.category) NOT IN ('special screenings', 'episodic')
                AND lower(s.category) NOT LIKE '%short%'
            ) AS has_sundance_match
            FROM movies AS m WHERE added_to_radarr = 0
        ''')
        
        movies = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return movies
    
    def mark_added_to_radarr(self, movie_id: int | str, radarr_id: int):
        """Mark a movie as added to Radarr"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE movies 
            SET added_to_radarr = 1, radarr_id = ?, updated_at = ?
            WHERE id = ? OR imdb_id = ?
        ''', (radarr_id, datetime.now().isoformat(" "), movie_id, movie_id))
        
        conn.commit()
        conn.close()
    
    def get_collections(self) -> List[Dict]:
        """Get all unique festival_year/category combinations"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT festival_year, category FROM sundance_matches
            UNION
            SELECT m.festival_year, m.category FROM movies AS m
            WHERE NOT EXISTS (
                SELECT 1 FROM sundance_matches AS s
                WHERE s.movie_id = m.id AND s.festival_year = m.festival_year
            )
            ORDER BY festival_year DESC, category
        ''')
        
        collections = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return collections
    
    def get_movies_by_collection(self, festival_year: int, category: str) -> List[Dict]:
        """Get all movies for a specific collection"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT m.* FROM movies AS m
            WHERE m.id IN (
                SELECT s.movie_id FROM sundance_matches AS s
                WHERE s.festival_year = :year AND s.category = :category
            ) OR (
                m.festival_year = :year AND m.category = :category AND NOT EXISTS (
                    SELECT 1 FROM sundance_matches AS s
                    WHERE s.movie_id = m.id AND s.festival_year = m.festival_year
                )
            )
        ''', {"year": festival_year, "category": category})
        
        movies = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return movies


class IMDbListError(ValueError):
    """An IMDb list could not be refreshed."""


class IMDBScraper:
    """Read IMDb Sundance lists from the website or a saved CSV export."""

    @staticmethod
    def _check_for_challenge(text):
        if "confirm you are human" in text.casefold().replace("’", "'"):
            raise IMDbListError("IMDb returned a human-verification page")

    def _wait_for_items(self, driver):
        self._check_for_challenge(driver.title)
        for heading in driver.find_elements(By.TAG_NAME, "h1"):
            self._check_for_challenge(heading.text)
        return driver.find_elements(By.CSS_SELECTOR, "li.ipc-metadata-list-summary-item, div.list-item")

    def read_export(self, path: str) -> tuple[str, int, List[Dict]]:
        """Read an IMDb title list export; its filename supplies the list title."""
        list_title = Path(path).stem
        year_match = re.search(r"\b20\d{2}\b", list_title)
        if not year_match:
            raise IMDbListError("CSV filename must include the four-digit festival year")
        festival_year = int(year_match.group())
        category = self._extract_category_from_title(list_title)
        movies = []
        with open(path, newline="", encoding="utf-8-sig") as file:
            rows = csv.DictReader(file, strict=True)
            if not {"Const", "Title", "Year"}.issubset(rows.fieldnames or []):
                raise IMDbListError("expected IMDb CSV columns Const, Title, and Year")
            for row in rows:
                imdb_id = (row["Const"] or "").strip()
                title = (row["Title"] or "").strip()
                year = (row["Year"] or "").strip()
                if not re.fullmatch(r"tt\d+", imdb_id) or not title or (year and not re.fullmatch(r"\d{4}", year)):
                    raise IMDbListError(f"invalid movie on CSV line {rows.line_num}")
                category_note = (row.get("Category") or "").strip()
                movie_category = self._extract_item_category(
                    f"Category: {category_note}\n{row.get('Description') or ''}"
                    if category_note else row.get("Description") or ""
                )
                movies.append({
                    "imdb_id": imdb_id,
                    "title": title,
                    "year": int(year) if year else datetime.now().year,
                    "category": movie_category or category,
                })
        if not movies:
            raise IMDbListError("CSV export contained no movies")
        return category, festival_year, movies

    def scrape_list(self, list_url: str) -> tuple[str, int, List[Dict]]:
        """
        Scrape an IMDB list and return category, festival year, and movies
        Returns: (category, festival_year, movies)
        """
        logger.info(f"Scraping IMDB list: {list_url}")
        
        driver = None
        try:
            # Setup Chrome options for headless browsing
            chrome_options = Options()
            chrome_options.add_argument('--headless')
            chrome_options.add_argument('--no-sandbox')
            chrome_options.add_argument('--disable-dev-shm-usage')
            chrome_options.add_argument('--disable-gpu')
            chrome_options.add_argument('--window-size=1920,1080')
            chrome_options.add_argument('user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36')
            
            # Use chromium-driver from system if available (for Docker), otherwise use webdriver-manager
            chrome_options.binary_location = '/usr/bin/chromium'
            
            # Initialize Chrome driver with webdriver-manager
            logger.info("Starting headless Chrome browser...")
            try:
                # Try system chromedriver first (from chromium-driver package)
                service = Service('/usr/bin/chromedriver')
                driver = webdriver.Chrome(service=service, options=chrome_options)
            except WebDriverException:
                # Fall back to webdriver-manager
                service = Service(ChromeDriverManager().install())
                driver = webdriver.Chrome(service=service, options=chrome_options)
            
            # Load the page
            base_url = list_url.rstrip('/')
            driver.get(base_url)
            
            # Wait for the page to load completely
            logger.info("Waiting for page content to load...")
            try:
                WebDriverWait(driver, 13).until(self._wait_for_items)
            except TimeoutException as exc:
                raise IMDbListError("timed out waiting for IMDb list items") from exc
            
            # Scroll to load all items (in case of lazy loading)
            logger.info("Scrolling to load all content...")
            last_height = driver.execute_script("return document.body.scrollHeight")
            scroll_attempts = 0
            max_scrolls = 10
            
            while scroll_attempts < max_scrolls:
                # Scroll down
                driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                time.sleep(2)
                
                # Calculate new scroll height
                new_height = driver.execute_script("return document.body.scrollHeight")
                if new_height == last_height:
                    break
                last_height = new_height
                scroll_attempts += 1
            
            logger.info(f"Completed {scroll_attempts} scroll attempts")
            
            # Get the page source and parse with BeautifulSoup
            page_source = driver.page_source
            soup = BeautifulSoup(page_source, 'html.parser')
            
            # Extract list title
            list_title = soup.find('h1', class_='ipc-title__text')
            if not list_title:
                list_title = soup.find('h1')
            
            title_text = list_title.get_text(" ", strip=True) if list_title else ""
            self._check_for_challenge(title_text)
            logger.info(f"List title: {title_text}")
            
            festival_year = self._extract_year_from_title(title_text, list_url)
            category = self._extract_category_from_title(title_text)
            
            # Find all movie items
            movie_items = soup.find_all('li', class_='ipc-metadata-list-summary-item')
            
            if not movie_items:
                # Fallback to other selectors
                movie_items = soup.find_all('div', class_='list-item')
            
            logger.info(f"Found {len(movie_items)} items on page")
            
            # Extract movies
            all_movies = []
            for item in movie_items:
                movie = self._extract_movie_from_item(item)
                if movie:
                    # If movie has its own category from description, use it; otherwise use list category
                    if not movie.get('category'):
                        movie['category'] = category
                    all_movies.append(movie)
            
            if not all_movies:
                raise IMDbListError("IMDb page contained no parseable list items")
            logger.info(f"Successfully extracted {len(all_movies)} movies from list")
            
            # Count categories
            category_counts = {}
            for movie in all_movies:
                cat = movie.get('category', 'Unknown')
                category_counts[cat] = category_counts.get(cat, 0) + 1
            
            logger.info(f"Movies by category: {category_counts}")
            
            return category, festival_year, all_movies
            
        finally:
            if driver:
                try:
                    driver.quit()
                    logger.info("Browser closed")
                except WebDriverException as exc:
                    logger.warning("Unable to close IMDb browser: %s", exc)
    
    def _extract_year_from_title(self, title: str, url: str) -> int:
        """Extract year from title or URL"""
        # Try to find 4-digit year in title
        year_match = re.search(r'20\d{2}', title)
        if year_match:
            return int(year_match.group())
        
        # Try to extract from URL (e.g., ls4152098384 -> 2026)
        # The user's example suggests year might be encoded in list ID
        url_match = re.search(r'ls(\d)(\d{3})', url)
        if url_match:
            # Heuristic: if first digit is 4, it might be 2024-2029
            first_digit = int(url_match.group(1))
            if first_digit >= 4:
                return 2020 + first_digit
        
        return datetime.now().year
    
    def _extract_category_from_title(self, title: str) -> str:
        """Extract category from title"""
        title_lower = title.lower()
        
        # Common Sundance categories
        if 'legacy' in title_lower:
            return 'Legacy'
        elif 'episodic' in title_lower:
            return 'Episodic'
        elif 'special screening' in title_lower:
            return 'Special Screenings'
        elif 'documentary' in title_lower or 'doc' in title_lower:
            return 'Documentary'
        elif 'premiere' in title_lower or 'premières' in title_lower:
            return 'Premieres'
        elif 'midnight' in title_lower:
            return 'Midnight'
        elif 'next' in title_lower:
            return 'NEXT'
        elif 'short' in title_lower:
            return 'Shorts'
        elif 'competition' in title_lower:
            return 'Competition'
        elif 'dramatic' in title_lower:
            return 'Dramatic'
        else:
            return 'General'
    
    def _extract_movie_from_item(self, item) -> Optional[Dict]:
        """Extract movie information from a list item"""
        try:
            # Find title and IMDB ID
            title_elem = item.find('a', class_='ipc-title-link-wrapper')
            if not title_elem:
                title_elem = item.find('a', href=re.compile(r'/title/tt\d+'))
            
            if not title_elem:
                return None
            
            title = title_elem.get_text().strip()
            # Remove numbering from title (e.g., "1. Movie Name" -> "Movie Name")
            title = re.sub(r'^\d+\.\s*', '', title)
            
            href = title_elem.get('href', '')
            imdb_id_match = re.search(r'tt\d+', href)
            if not imdb_id_match:
                return None
            
            imdb_id = imdb_id_match.group()
            
            # Extract year
            year_elem = item.find('span', class_='ipc-metadata-list-summary-item__li')
            year = None
            if year_elem:
                year_text = year_elem.get_text()
                year_match = re.search(r'(\d{4})', year_text)
                if year_match:
                    year = int(year_match.group(1))
            
            if not year:
                # Default to current year if not found
                year = datetime.now().year
            
            item_text = item.get_text()
            # Log the full item text for debugging (first 200 chars)
            logger.debug(f"Movie: {title} - Item text preview: {item_text[:200]}")
            
            return {
                'imdb_id': imdb_id,
                'title': title,
                'year': year,
                'category': self._extract_item_category(item_text)
            }
            
        except Exception as e:
            logger.error(f"Error extracting movie from item: {str(e)}")
            return None

    @staticmethod
    def _extract_item_category(item_text: str) -> Optional[str]:
        category_match = re.search(r'Category:\s*(.+?)(?:\n|$)', item_text, re.IGNORECASE)
        if category_match:
            category_text = category_match.group(1).strip().lower()
            for label, category in (
                ('legacy', 'Legacy'), ('episodic', 'Episodic'), ('series', 'Episodic'),
                ('special screening', 'Special Screenings'), ('short', 'Shorts'),
                ('documentary', 'Documentary'), ('dramatic', 'Dramatic'), ('next', 'NEXT'),
                ('premiere', 'Premieres'), ('premières', 'Premieres'), ('midnight', 'Midnight'),
            ):
                if label in category_text:
                    return category

        text = item_text.lower()
        for labels, category in (
            (('legacy',), 'Legacy'),
            (('episodic', 'series'), 'Episodic'),
            (('special screening',), 'Special Screenings'),
            (('short',), 'Shorts'),
            (('u.s. documentary', 'world documentary', 'documentary competition'), 'Documentary'),
            (('u.s. dramatic', 'world dramatic', 'dramatic competition'), 'Dramatic'),
            (('next',), 'NEXT'),
            (('premiere', 'premières'), 'Premieres'),
            (('midnight',), 'Midnight'),
        ):
            if any(label in text for label in labels):
                return category
        return None


class RadarrAPI:
    """Interface with Radarr API"""
    
    def __init__(self, url: str, api_key: str):
        self.url = url.rstrip('/')
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers.update({
            'X-Api-Key': api_key,
            'Content-Type': 'application/json'
        })
    
    def lookup_title(self, title: str) -> List[Dict]:
        response = self.session.get(
            f'{self.url}/api/v3/movie/lookup', params={'term': title}, timeout=15
        )
        response.raise_for_status()
        return response.json()

    def search_movie(self, imdb_id: str | None, *, tmdb_id: int | None = None) -> Optional[Dict]:
        """Look up a movie by TMDb ID, or by IMDb ID for legacy rows."""
        provider, external_id = ("tmdb", tmdb_id) if tmdb_id else ("imdb", imdb_id)
        try:
            response = self.session.get(
                f'{self.url}/api/v3/movie/lookup/{provider}',
                params={f'{provider}Id': external_id},
                timeout=15
            )
            response.raise_for_status()
            results = response.json()
            if isinstance(results, dict):
                results = [results]
            return next((movie for movie in results if movie.get(f'{provider}Id') == external_id), None)
        except Exception as e:
            logger.error("Error looking up %s movie %s: %s", provider, external_id, e)
            return None
    
    def get_movie_by_imdb(self, imdb_id: str) -> Optional[Dict]:
        """Get a movie from Radarr library by IMDB ID if it already exists"""
        try:
            response = self.session.get(f'{self.url}/api/v3/movie')
            response.raise_for_status()
            movies = response.json()
            
            for movie in movies:
                if movie.get('imdbId') == imdb_id:
                    return movie
            
            return None
        except Exception as e:
            logger.error(f"Error getting movie from Radarr: {str(e)}")
            return None
    
    def add_movie(self, movie_data: Dict, root_folder: str, quality_profile_id: int = 1) -> Optional[Dict]:
        """Add a movie to Radarr"""
        try:
            # Add required fields
            movie_data['qualityProfileId'] = quality_profile_id
            movie_data['rootFolderPath'] = root_folder
            movie_data['monitored'] = True
            movie_data['addOptions'] = {
                'searchForMovie': True
            }
            
            response = self.session.post(
                f'{self.url}/api/v3/movie',
                json=movie_data
            )
            
            if response.status_code == 400:
                # Movie might already exist
                error = response.json()
                if 'already' in str(error).lower():
                    logger.info(f"Movie {movie_data.get('title')} already exists in Radarr")
                    # Try to get the existing movie's ID
                    existing = self.session.get(
                        f'{self.url}/api/v3/movie',
                        params={'tmdbId': movie_data['tmdbId']},
                        timeout=15,
                    )
                    existing.raise_for_status()
                    return next((movie for movie in existing.json()
                                 if movie.get('tmdbId') == movie_data['tmdbId']), None)
                else:
                    logger.error(f"Error adding movie: {error}")
                    return None
            
            response.raise_for_status()
            return response.json()
            
        except Exception as e:
            logger.error(f"Error adding movie to Radarr: {str(e)}")
            return None
    
    def get_root_folders(self) -> List[Dict]:
        """Get available root folders"""
        try:
            response = self.session.get(f'{self.url}/api/v3/rootfolder')
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f"Error getting root folders: {str(e)}")
            return []


class PlexAPI:
    """Interface with Plex API"""
    
    def __init__(self, url: str, token: str):
        self.url = url.rstrip('/')
        self.token = token
        self.session = requests.Session()
        self.session.headers.update({
            'X-Plex-Token': token,
            'Accept': 'application/json'
        })
    
    def get_library_sections(self) -> List[Dict]:
        """Get all library sections"""
        try:
            response = self.session.get(f'{self.url}/library/sections')
            response.raise_for_status()
            data = response.json()
            return data.get('MediaContainer', {}).get('Directory', [])
        except Exception as e:
            logger.error(f"Error getting library sections: {str(e)}")
            return []
    
    def find_movie_library(self) -> Optional[str]:
        """Find the movie library section"""
        sections = self.get_library_sections()
        for section in sections:
            if section.get('type') == 'movie':
                return section.get('key')
        return None
    
    def lookup_title(self, library_key: str, title: str) -> List[Dict]:
        response = self.session.get(
            f'{self.url}/library/sections/{library_key}/all',
            params={'title': title, 'includeGuids': 1},
            timeout=15
        )
        response.raise_for_status()
        candidates = response.json().get('MediaContainer', {}).get('Metadata', [])
        results = []
        for movie in candidates:
            imdb_ids, tmdb_ids = self.external_ids(movie)
            results.append({
                **movie,
                'imdbId': next(iter(imdb_ids)) if len(imdb_ids) == 1 and len(tmdb_ids) <= 1 else None,
                'tmdbId': next(iter(tmdb_ids)) if len(tmdb_ids) == 1 else None,
            })
        return results

    @staticmethod
    def external_ids(movie):
        guids = [movie.get('guid')] + [guid.get('id') for guid in movie.get('Guid') or []]
        imdb_ids = {match[1] for guid in guids if (match := re.search(r'imdb://(tt\d+)(?:\?|$)', guid or ''))}
        tmdb_ids = {int(match[1]) for guid in guids
                    if (match := re.search(r'(?:tmdb|themoviedb)://([1-9]\d*)(?:\?|$)', guid or ''))}
        return imdb_ids, tmdb_ids

    def search_movie(self, imdb_id: str | None, library_key: str, title: str = None, year: int = None,
                     *, tmdb_id: int | None = None) -> Optional[Dict]:
        """Search for a movie in Plex by title and year"""
        try:
            if not title:
                logger.debug(f"No title provided for {imdb_id}, cannot search")
                return None
            
            # Search by title
            logger.debug(f"Searching Plex for: {title} ({year})")
            response = self.session.get(
                f'{self.url}/library/sections/{library_key}/all',
                params={'title': title, 'includeGuids': 1}
            )
            
            if response.ok:
                data = response.json()
                candidates = data.get('MediaContainer', {}).get('Metadata', [])
                with_ids = [(candidate, *self.external_ids(candidate)) for candidate in candidates]
                for candidate, _, tmdb_ids in with_ids:
                    if tmdb_id and tmdb_id in tmdb_ids:
                        return candidate
                for candidate, imdb_ids, tmdb_ids in with_ids:
                    if imdb_id in imdb_ids and not (tmdb_id and tmdb_ids):
                        return candidate
                # Preserve the old title fallback only for IMDb-only records.
                if tmdb_id:
                    return None
                candidates = [candidate for candidate, imdb_ids, _ in with_ids if not imdb_ids]
                
                if not candidates:
                    logger.debug(f"No matches found for title: {title}")
                    return None
                
                # If year is provided, try to match by year
                if year:
                    for candidate in candidates:
                        candidate_year = candidate.get('year')
                        candidate_title = candidate.get('title', '')
                        
                        # Check if title and year match
                        if candidate_year == year and candidate_title.lower() == title.lower():
                            logger.debug(f"Found exact match: {candidate_title} ({candidate_year})")
                            return candidate
                    
                    # Try fuzzy year match (within 1 year, for release date differences)
                    for candidate in candidates:
                        candidate_year = candidate.get('year')
                        candidate_title = candidate.get('title', '')
                        
                        if candidate_year and abs(candidate_year - year) <= 1 and candidate_title.lower() == title.lower():
                            logger.debug(f"Found close match: {candidate_title} ({candidate_year}) for search year {year}")
                            return candidate
                
                # No year provided or no year match, return first exact title match
                for candidate in candidates:
                    if candidate.get('title', '').lower() == title.lower():
                        logger.debug(f"Found title match: {candidate.get('title')} (no year verification)")
                        return candidate
                
                logger.debug(f"Found candidates but no exact match for {title} ({year})")
                return None
            
            logger.debug(f"Movie not found in Plex: {title} ({year})")
            return None
            
        except Exception as e:
            logger.error(f"Error searching for movie {title} in Plex: {str(e)}")
            return None
    
    def create_collection(self, library_key: str, collection_name: str, movie_keys: List[str]) -> bool:
        """Create or update a collection in Plex"""
        try:
            if not movie_keys:
                logger.warning(f"No movies to add to collection '{collection_name}'")
                return False
            
            # First, check if collection exists
            response = self.session.get(
                f'{self.url}/library/sections/{library_key}/collections'
            )
            
            collection_key = None
            if response.ok:
                data = response.json()
                collections = data.get('MediaContainer', {}).get('Metadata', [])
                for coll in collections:
                    if coll.get('title') == collection_name:
                        collection_key = coll.get('ratingKey')
                        logger.info(f"Collection '{collection_name}' already exists (key: {collection_key}), adding movies...")
                        break
            
            # If collection doesn't exist, create it by adding movies to a new collection
            if not collection_key:
                first_movie_key = movie_keys[0]
                logger.info(f"Creating new collection '{collection_name}' with first movie {first_movie_key}")
                
                # Add collection tag to first movie
                response = self.session.put(
                    f'{self.url}/library/sections/{library_key}/all',
                    params={
                        'type': '1',
                        'id': first_movie_key,
                        'collection[0].tag.tag': collection_name
                    }
                )
                
                if not response.ok:
                    logger.error(f"Failed to create collection by tagging movie: {response.status_code} - {response.text}")
                    return False
                
                # Wait a moment for collection to be created
                time.sleep(1)
                
                # Find the newly created collection
                response = self.session.get(
                    f'{self.url}/library/sections/{library_key}/collections'
                )
                if response.ok:
                    data = response.json()
                    collections = data.get('MediaContainer', {}).get('Metadata', [])
                    for coll in collections:
                        if coll.get('title') == collection_name:
                            collection_key = coll.get('ratingKey')
                            logger.info(f"Collection created with key: {collection_key}")
                            break
                
                if not collection_key:
                    logger.error(f"Could not find collection after creation")
                    return False
                
                # Add remaining movies (skip first since it's already in)
                movie_keys_to_add = movie_keys[1:]
            else:
                # Collection exists, add all movies
                movie_keys_to_add = movie_keys
            
            # Add movies to collection
            added_count = 0
            for movie_key in movie_keys_to_add:
                response = self.session.put(
                    f'{self.url}/library/sections/{library_key}/all',
                    params={
                        'type': '1',
                        'id': movie_key,
                        'collection[0].tag.tag': collection_name
                    }
                )
                if response.ok:
                    added_count += 1
                else:
                    logger.warning(f"Failed to add movie {movie_key} to collection: {response.status_code}")
            
            # Calculate total: if we created new collection, +1 for first movie, otherwise just added count
            total_in_collection = (added_count + 1) if not collection_key or len(movie_keys_to_add) < len(movie_keys) else added_count
            logger.info(f"Collection '{collection_name}' updated with {total_in_collection} movies")
            return True
            
        except Exception as e:
            logger.error(f"Error creating collection '{collection_name}': {str(e)}", exc_info=True)
            return False
    
    def _add_to_collection(self, collection_key: str, movie_keys: List[str]) -> bool:
        """Add movies to an existing collection"""
        try:
            for movie_key in movie_keys:
                response = self.session.put(
                    f'{self.url}/library/collections/{collection_key}/items',
                    params={'uri': f'server://library/metadata/{movie_key}'}
                )
                if not response.ok:
                    logger.warning(f"Failed to add movie {movie_key} to collection")
            return True
        except Exception as e:
            logger.error(f"Error adding to collection: {str(e)}")
            return False


class SundanceSync:
    """Main application orchestrator"""
    
    def __init__(self):
        self.db = Database(configured_db_path())
        self.scraper = IMDBScraper()
        
        # Initialize Radarr
        radarr_url = os.getenv('RADARR_URL')
        radarr_api_key = os.getenv('RADARR_API_KEY')
        self.radarr = RadarrAPI(radarr_url, radarr_api_key) if radarr_url and radarr_api_key else None
        
        # Initialize Plex
        plex_url = os.getenv('PLEX_URL')
        plex_token = os.getenv('PLEX_TOKEN')
        self.plex = PlexAPI(plex_url, plex_token) if plex_url and plex_token else None
        
        # Get configuration
        self.imdb_lists = [url.strip() for url in os.getenv('IMDB_LISTS', '').split(',') if url.strip()]
        self.imdb_list_files = [path.strip() for path in os.getenv('IMDB_LIST_FILES', '').split(',') if path.strip()]
        self.sundance_lineup_urls = [
            url.strip() for url in os.getenv('SUNDANCE_LINEUP_URLS', '').split(',') if url.strip()
        ]
        self.radarr_root_folder = os.getenv('RADARR_ROOT_FOLDER', '/movies')
        self.radarr_quality_profile = int(os.getenv('RADARR_QUALITY_PROFILE_ID', '1'))

    def refresh_sundance_lineups(self, lookup):
        issues = False
        if self.sundance_lineup_urls and lookup is None:
            logger.warning("Sundance lineup matching needs Radarr or a Plex movie library")
            return True

        for url in self.sundance_lineup_urls:
            try:
                festival_year, films = fetch_lineup(url)
            except (ValueError, requests.RequestException) as exc:
                logger.warning("Could not refresh Sundance lineup %s: %s", url, exc)
                issues = True
                continue
            matched = skipped = unmatched = 0
            for title, category in films:
                if not eligible_category(category):
                    skipped += 1
                    continue
                if self.db.get_lineup_match(festival_year, title, category):
                    matched += 1
                    continue
                try:
                    result = match_film(
                        title, festival_year, lookup(title), legacy=category == "Legacy",
                        allow_imdb_only=not self.radarr,
                    ) if lookup else None
                except (ValueError, requests.RequestException) as exc:
                    logger.warning("Sundance metadata lookup failed for %r: %s; deferring remaining unmatched titles", title, exc)
                    lookup = None
                    result = None
                if result is None:
                    if lookup is not None:
                        logger.info("No unambiguous metadata match for Sundance %s title %r", festival_year, title)
                    unmatched += 1
                    continue
                tmdb_id, imdb_id, canonical_title, year = result
                self.db.add_movie(imdb_id, canonical_title, year, category, festival_year,
                                  lineup_title=title, tmdb_id=tmdb_id)
                matched += 1
            logger.info("Sundance %s: %s matched, %s unresolved, %s excluded (%s)",
                        festival_year, matched, unmatched, skipped, url)
            issues |= unmatched > 0
        return issues
    
    def run(self):
        """Run the sync process"""
        logger.info("Starting Sundance sync process...")
        
        # Step 1: Refresh list data. A failed refresh must not stop cached movies
        # from being matched after Plex has scanned newly downloaded files.
        logger.info("Step 1: Refreshing Sundance and IMDb sources...")
        sources = [(path, self.scraper.read_export) for path in self.imdb_list_files]
        sources.extend((url, self.scraper.scrape_list) for url in self.imdb_lists)
        failed_sources = 0
        if not sources and not self.sundance_lineup_urls:
            logger.info("No lineup sources configured; using saved movies only")
        for index, (source, read_list) in enumerate(sources):
            if index > len(self.imdb_list_files):
                time.sleep(2)  # Space out website requests, including failed ones.
            try:
                category, festival_year, movies = read_list(source)
            except Exception as exc:
                failed_sources += 1
                logger.warning("Could not refresh IMDb source %s: %s", source, exc)
                continue
            for movie in movies:
                # Use movie-specific category if available, otherwise use list category
                movie_category = movie.get('category') or category
                self.db.add_movie(
                    imdb_id=movie['imdb_id'],
                    title=movie['title'],
                    year=movie['year'],
                    category=movie_category,
                    festival_year=festival_year
                )
            
            logger.info("Saved %s movies from %s (%s %s)", len(movies), source, category, festival_year)
        if failed_sources:
            logger.warning("IMDb refresh failed for %s of %s sources; continuing with saved movie data",
                           failed_sources, len(sources))

        library_key = self.plex.find_movie_library() if self.plex else None
        lineup_lookup = None
        if self.radarr:
            lineup_lookup = self.radarr.lookup_title
        elif self.plex and library_key:
            def lineup_lookup(title):
                return self.plex.lookup_title(library_key, title)
        lineup_issues = self.refresh_sundance_lineups(lineup_lookup)
        
        # Step 2: Add movies to Radarr
        if self.radarr:
            logger.info("Step 2: Adding movies to Radarr...")
            movies_to_add = self.db.get_movies_not_in_radarr()
            
            # Filter out excluded categories (shorts, special screenings, episodic, etc.)
            movies_to_add = [
                m for m in movies_to_add 
                if m['has_sundance_match'] or eligible_category(m['category'])
            ]
            
            logger.info(f"Found {len(movies_to_add)} movies to add to Radarr (excluding Shorts, Special Screenings, and Episodic)")
            
            if movies_to_add:
                # Fetch all Radarr movies once for efficient lookup
                logger.info("Fetching existing Radarr library for comparison...")
                try:
                    response = self.radarr.session.get(f'{self.radarr.url}/api/v3/movie')
                    response.raise_for_status()
                    radarr_movies = response.json()
                    radarr_by_tmdb = {movie['tmdbId']: movie for movie in radarr_movies if movie.get('tmdbId')}
                    radarr_by_imdb = {movie['imdbId']: movie for movie in radarr_movies if movie.get('imdbId')}
                    logger.info(f"Loaded {len(radarr_movies)} existing movies from Radarr")
                except Exception as e:
                    logger.error(f"Error fetching Radarr library: {str(e)}")
                    radarr_by_tmdb, radarr_by_imdb = {}, {}
                
                for movie in movies_to_add:
                    tmdb_id, imdb_id = movie['tmdb_id'], movie['imdb_id']
                    existing_movie = radarr_by_tmdb.get(tmdb_id) if tmdb_id else radarr_by_imdb.get(imdb_id)
                    if existing_movie:
                        radarr_id = existing_movie.get('id', 0)
                        self.db.mark_added_to_radarr(movie['id'], radarr_id)
                        logger.info(f"Movie '{movie['title']}' already exists in Radarr (ID: {radarr_id}), marked in database")
                        continue
                    
                    # Movie doesn't exist, try to add it
                    movie_data = self.radarr.search_movie(imdb_id, tmdb_id=tmdb_id)
                    if movie_data:
                        result = self.radarr.add_movie(
                            movie_data,
                            self.radarr_root_folder,
                            self.radarr_quality_profile
                        )
                        if result:
                            radarr_id = result.get('id', 0)
                            if radarr_id:
                                self.db.mark_added_to_radarr(movie['id'], radarr_id)
                                if result.get("tmdbId"):
                                    radarr_by_tmdb[result["tmdbId"]] = result
                                if result.get("imdbId"):
                                    radarr_by_imdb[result["imdbId"]] = result
                                logger.info(f"Added '{movie['title']}' to Radarr (ID: {radarr_id})")
                            else:
                                logger.warning(f"Added '{movie['title']}' to Radarr but no ID returned")
                        time.sleep(1)  # Rate limiting
                    else:
                        logger.warning("Could not find Radarr metadata for %s (%s)",
                                       movie['title'], tmdb_id or imdb_id)
        else:
            logger.warning("Radarr not configured, skipping movie additions")
        
        # Step 3: Create Plex collections
        if self.plex:
            logger.info("Step 3: Creating Plex collections...")
            
            if library_key:
                collections = self.db.get_collections()
                
                # Filter out excluded categories (shorts, special screenings, episodic, etc.)
                collections = [
                    c for c in collections 
                    if eligible_category(c['category'])
                ]
                
                logger.info("Reconciling %s Plex collections from saved movie data (excluding Shorts, Special Screenings, and Episodic)",
                            len(collections))
                if not collections:
                    logger.warning("No eligible Sundance movies in %s. Restore the saved database or configure a Sundance lineup or IMDb source.",
                                   self.db.db_path)
                
                for collection in collections:
                    festival_year = collection['festival_year']
                    category = collection['category']
                    collection_name = f"Sundance {festival_year} - {category}"
                    
                    # Get movies in this collection
                    movies = self.db.get_movies_by_collection(festival_year, category)
                    
                    # Find Plex rating keys for these movies
                    plex_keys = []
                    for movie in movies:
                        plex_movie = self.plex.search_movie(
                            movie['imdb_id'], 
                            library_key, 
                            movie['title'],
                            movie['year'],
                            tmdb_id=movie['tmdb_id'],
                        )
                        if plex_movie and plex_movie.get('ratingKey'):
                            plex_title = plex_movie.get('title')
                            plex_year = plex_movie.get('year')
                            plex_key = plex_movie.get('ratingKey')
                            plex_keys.append(plex_key)
                            logger.info(f"Matched: '{movie['title']}' ({movie['year']}) -> Plex: '{plex_title}' ({plex_year}) [Key: {plex_key}]")
                        else:
                            logger.debug(f"Could not find '{movie['title']}' ({movie['year']}) in Plex")
                        time.sleep(0.5)
                    
                    if plex_keys:
                        success = self.plex.create_collection(library_key, collection_name, plex_keys)
                        if success:
                            logger.info(f"Successfully created/updated collection '{collection_name}' with {len(plex_keys)} movies")
                        else:
                            logger.error(f"Failed to create collection '{collection_name}'")
                    else:
                        logger.warning(f"No movies found in Plex for collection '{collection_name}'")
            else:
                logger.error("Could not find movie library in Plex")
        else:
            logger.warning("Plex not configured, skipping collection creation")
        
        if lineup_issues:
            logger.warning("Sync finished with incomplete Sundance lineup data")
        elif failed_sources:
            logger.warning("Sync finished with IMDb refresh failures")
        else:
            logger.info("Sync process completed!")


def run_sync():
    """Execute the sync process"""
    try:
        sync = SundanceSync()
        sync.run()
    except Exception as e:
        logger.error(f"Error during sync: {str(e)}", exc_info=True)


def main():
    """Main entry point"""
    logger.info("Sundance Collection Sync starting...")
    
    # Optional but recommended variables
    if not os.getenv('RADARR_URL'):
        logger.warning("RADARR_URL not set, will skip Radarr sync")
    if not os.getenv('RADARR_API_KEY'):
        logger.warning("RADARR_API_KEY not set, will skip Radarr sync")
    if not os.getenv('PLEX_URL'):
        logger.warning("PLEX_URL not set, will skip Plex collection creation")
    if not os.getenv('PLEX_TOKEN'):
        logger.warning("PLEX_TOKEN not set, will skip Plex collection creation")
    
    # Get scheduling configuration
    run_once = os.getenv('RUN_ONCE', 'false').lower() == 'true'
    sync_time = os.getenv('SYNC_TIME', '03:00')  # Default to 3 AM
    run_on_startup = os.getenv('RUN_ON_STARTUP', 'true').lower() == 'true'
    
    if run_once:
        # Run once and exit (for manual runs or external scheduling)
        logger.info("Running in one-time mode")
        run_sync()
    else:
        # Continuous mode with scheduling
        logger.info(f"Running in continuous mode, scheduled for {sync_time} daily")
        
        # Schedule the sync
        schedule.every().day.at(sync_time).do(run_sync)
        
        # Optionally run immediately on startup
        if run_on_startup:
            logger.info("Running initial sync on startup...")
            run_sync()
        
        logger.info(f"Next sync scheduled for {sync_time}. Container will stay running...")
        
        # Keep the container running and check for scheduled tasks
        while True:
            schedule.run_pending()
            time.sleep(60)  # Check every minute


if __name__ == '__main__':
    main()
