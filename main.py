#!/usr/bin/env python3
"""
Sundance Film Festival Collection Sync
Scrapes IMDB Sundance lists and syncs to Radarr and Plex
"""

import os
import sys
import time
import logging
import requests
import sqlite3
import schedule
from bs4 import BeautifulSoup
from datetime import datetime
from typing import List, Dict, Optional
import re
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from webdriver_manager.chrome import ChromeDriverManager

# Configure logging - output to stdout for Docker logs
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)


class Database:
    """Handle SQLite database operations"""
    
    def __init__(self, db_path: str = "sundance.db"):
        self.db_path = db_path
        self.init_db()
    
    def init_db(self):
        """Initialize database schema"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        # Create movies table
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS movies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                imdb_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                year INTEGER NOT NULL,
                category TEXT NOT NULL,
                festival_year INTEGER NOT NULL,
                radarr_id INTEGER,
                added_to_radarr BOOLEAN DEFAULT 0,
                added_to_plex BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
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
        
        conn.commit()
        conn.close()
        logger.info("Database initialized successfully")
    
    def add_movie(self, imdb_id: str, title: str, year: int, category: str, festival_year: int):
        """Add or update a movie in the database"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute('''
            INSERT INTO movies (imdb_id, title, year, category, festival_year, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(imdb_id) DO UPDATE SET
                title = excluded.title,
                year = excluded.year,
                category = excluded.category,
                festival_year = excluded.festival_year,
                updated_at = excluded.updated_at
        ''', (imdb_id, title, year, category, festival_year, datetime.now()))
        
        conn.commit()
        conn.close()
    
    def get_movies_not_in_radarr(self) -> List[Dict]:
        """Get movies not yet added to Radarr"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT * FROM movies WHERE added_to_radarr = 0
        ''')
        
        movies = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return movies
    
    def mark_added_to_radarr(self, imdb_id: str, radarr_id: int):
        """Mark a movie as added to Radarr"""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()
        
        cursor.execute('''
            UPDATE movies 
            SET added_to_radarr = 1, radarr_id = ?, updated_at = ?
            WHERE imdb_id = ?
        ''', (radarr_id, datetime.now(), imdb_id))
        
        conn.commit()
        conn.close()
    
    def get_collections(self) -> List[Dict]:
        """Get all unique festival_year/category combinations"""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        cursor.execute('''
            SELECT DISTINCT festival_year, category
            FROM movies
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
            SELECT * FROM movies 
            WHERE festival_year = ? AND category = ?
        ''', (festival_year, category))
        
        movies = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return movies


class IMDBScraper:
    """Scrape IMDB Sundance lists"""
    
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36'
        })
    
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
            except:
                # Fall back to webdriver-manager
                service = Service(ChromeDriverManager().install())
                driver = webdriver.Chrome(service=service, options=chrome_options)
            
            # Load the page
            base_url = list_url.rstrip('/')
            driver.get(base_url)
            
            # Wait for the page to load completely
            logger.info("Waiting for page content to load...")
            time.sleep(3)  # Initial wait for JavaScript to start
            
            # Wait for list items to be present
            try:
                WebDriverWait(driver, 10).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "li.ipc-metadata-list-summary-item"))
                )
            except:
                logger.warning("Timeout waiting for list items, proceeding anyway...")
            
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
            
            title_text = list_title.get_text() if list_title else ""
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
            
            logger.info(f"Successfully extracted {len(all_movies)} movies from list")
            
            # Count categories
            category_counts = {}
            for movie in all_movies:
                cat = movie.get('category', 'Unknown')
                category_counts[cat] = category_counts.get(cat, 0) + 1
            
            logger.info(f"Movies by category: {category_counts}")
            
            return category, festival_year, all_movies
            
        except Exception as e:
            logger.error(f"Error scraping list {list_url}: {str(e)}", exc_info=True)
            return "Unknown", datetime.now().year, []
        finally:
            if driver:
                driver.quit()
                logger.info("Browser closed")
    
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
            
            # Try to extract category from various locations
            category = None
            
            # Check all text content in the item for category keywords
            item_text = item.get_text()
            
            # Look for explicit "Category: " label in the text
            category_match = re.search(r'Category:\s*(.+?)(?:\n|$)', item_text, re.IGNORECASE)
            if category_match:
                category_text = category_match.group(1).strip().lower()
                logger.debug(f"Found category label: {category_text}")
                
                # Map the category text to our categories
                if 'legacy' in category_text or 'sundance legacy' in category_text:
                    category = 'Legacy'
                elif 'episodic' in category_text or 'series' in category_text:
                    category = 'Episodic'
                elif 'special screening' in category_text:
                    category = 'Special Screenings'
                elif 'short' in category_text:
                    category = 'Shorts'
                elif 'documentary' in category_text:
                    category = 'Documentary'
                elif 'dramatic' in category_text:
                    category = 'Dramatic'
                elif 'next' in category_text:
                    category = 'NEXT'
                elif 'premiere' in category_text or 'premières' in category_text:
                    category = 'Premieres'
                elif 'midnight' in category_text:
                    category = 'Midnight'
            
            # If no explicit category found, fall back to searching in all text
            if not category:
                item_text_lower = item_text.lower()
                
                if 'legacy' in item_text_lower or 'sundance legacy' in item_text_lower:
                    category = 'Legacy'
                elif 'episodic' in item_text_lower or 'series' in item_text_lower:
                    category = 'Episodic'
                elif 'special screening' in item_text_lower or 'special screenings' in item_text_lower:
                    category = 'Special Screenings'
                elif 'short film' in item_text_lower or 'shorts program' in item_text_lower or 'short' in item_text_lower:
                    category = 'Shorts'
                elif 'u.s. documentary' in item_text_lower or 'world documentary' in item_text_lower or 'documentary competition' in item_text_lower:
                    category = 'Documentary'
                elif 'u.s. dramatic' in item_text_lower or 'world dramatic' in item_text_lower or 'dramatic competition' in item_text_lower:
                    category = 'Dramatic'
                elif 'next' in item_text_lower or 'next program' in item_text_lower or 'next section' in item_text_lower:
                    category = 'NEXT'
                elif 'premiere' in item_text_lower or 'premières' in item_text_lower:
                    category = 'Premieres'
                elif 'midnight' in item_text_lower:
                    category = 'Midnight'
            
            # Log the full item text for debugging (first 200 chars)
            logger.debug(f"Movie: {title} - Item text preview: {item_text[:200]}")
            
            return {
                'imdb_id': imdb_id,
                'title': title,
                'year': year,
                'category': category  # May be None if not detected
            }
            
        except Exception as e:
            logger.error(f"Error extracting movie from item: {str(e)}")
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
    
    def search_movie(self, imdb_id: str) -> Optional[Dict]:
        """Search for a movie by IMDB ID"""
        try:
            response = self.session.get(
                f'{self.url}/api/v3/movie/lookup/imdb',
                params={'imdbId': imdb_id}
            )
            response.raise_for_status()
            return response.json()
        except Exception as e:
            logger.error(f"Error searching for movie {imdb_id}: {str(e)}")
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
                    imdb_id = movie_data.get('imdbId')
                    if imdb_id:
                        existing_movie = self.get_movie_by_imdb(imdb_id)
                        if existing_movie:
                            return existing_movie
                    return movie_data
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
    
    def search_movie(self, imdb_id: str, library_key: str, title: str = None, year: int = None) -> Optional[Dict]:
        """Search for a movie in Plex by title and year"""
        try:
            if not title:
                logger.debug(f"No title provided for {imdb_id}, cannot search")
                return None
            
            # Search by title
            logger.debug(f"Searching Plex for: {title} ({year})")
            response = self.session.get(
                f'{self.url}/library/sections/{library_key}/all',
                params={'title': title}
            )
            
            if response.ok:
                data = response.json()
                candidates = data.get('MediaContainer', {}).get('Metadata', [])
                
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
        self.db = Database()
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
        self.imdb_lists = os.getenv('IMDB_LISTS', '').split(',')
        self.radarr_root_folder = os.getenv('RADARR_ROOT_FOLDER', '/movies')
        self.radarr_quality_profile = int(os.getenv('RADARR_QUALITY_PROFILE_ID', '1'))
    
    def run(self):
        """Run the sync process"""
        logger.info("Starting Sundance sync process...")
        
        if not self.imdb_lists or not self.imdb_lists[0]:
            logger.error("No IMDB lists configured. Set IMDB_LISTS environment variable.")
            return
        
        # Step 1: Scrape IMDB lists
        logger.info("Step 1: Scraping IMDB lists...")
        for list_url in self.imdb_lists:
            list_url = list_url.strip()
            if not list_url:
                continue
            
            category, festival_year, movies = self.scraper.scrape_list(list_url)
            
            for movie in movies:
                # Use movie-specific category if available, otherwise use list category
                movie_category = movie.get('category', category)
                self.db.add_movie(
                    imdb_id=movie['imdb_id'],
                    title=movie['title'],
                    year=movie['year'],
                    category=movie_category,
                    festival_year=festival_year
                )
            
            logger.info(f"Added {len(movies)} movies from {category} {festival_year}")
            time.sleep(2)  # Be nice to IMDB
        
        # Step 2: Add movies to Radarr
        if self.radarr:
            logger.info("Step 2: Adding movies to Radarr...")
            movies_to_add = self.db.get_movies_not_in_radarr()
            
            # Filter out excluded categories (shorts, special screenings, episodic, etc.)
            excluded_categories = ['special screenings', 'episodic', 'shorts']
            movies_to_add = [
                m for m in movies_to_add 
                if m['category'].lower() not in excluded_categories and 'short' not in m['category'].lower()
            ]
            
            logger.info(f"Found {len(movies_to_add)} movies to add to Radarr (excluding Shorts, Special Screenings, and Episodic)")
            
            if movies_to_add:
                # Fetch all Radarr movies once for efficient lookup
                logger.info("Fetching existing Radarr library for comparison...")
                try:
                    response = self.radarr.session.get(f'{self.radarr.url}/api/v3/movie')
                    response.raise_for_status()
                    radarr_movies = response.json()
                    # Build IMDB ID lookup dictionary
                    radarr_lookup = {movie.get('imdbId'): movie for movie in radarr_movies if movie.get('imdbId')}
                    logger.info(f"Loaded {len(radarr_lookup)} existing movies from Radarr")
                except Exception as e:
                    logger.error(f"Error fetching Radarr library: {str(e)}")
                    radarr_lookup = {}
                
                for movie in movies_to_add:
                    # Check if movie already exists using the lookup dictionary
                    existing_movie = radarr_lookup.get(movie['imdb_id'])
                    if existing_movie:
                        radarr_id = existing_movie.get('id', 0)
                        self.db.mark_added_to_radarr(movie['imdb_id'], radarr_id)
                        logger.info(f"Movie '{movie['title']}' already exists in Radarr (ID: {radarr_id}), marked in database")
                        continue
                    
                    # Movie doesn't exist, try to add it
                    movie_data = self.radarr.search_movie(movie['imdb_id'])
                    if movie_data:
                        result = self.radarr.add_movie(
                            movie_data,
                            self.radarr_root_folder,
                            self.radarr_quality_profile
                        )
                        if result:
                            radarr_id = result.get('id', 0)
                            if radarr_id:
                                self.db.mark_added_to_radarr(movie['imdb_id'], radarr_id)
                                logger.info(f"Added '{movie['title']}' to Radarr (ID: {radarr_id})")
                            else:
                                logger.warning(f"Added '{movie['title']}' to Radarr but no ID returned")
                        time.sleep(1)  # Rate limiting
                    else:
                        logger.warning(f"Could not find movie data for {movie['imdb_id']}")
        else:
            logger.warning("Radarr not configured, skipping movie additions")
        
        # Step 3: Create Plex collections
        if self.plex:
            logger.info("Step 3: Creating Plex collections...")
            library_key = self.plex.find_movie_library()
            
            if library_key:
                collections = self.db.get_collections()
                
                # Filter out excluded categories (shorts, special screenings, episodic, etc.)
                excluded_categories = ['special screenings', 'episodic', 'shorts']
                collections = [
                    c for c in collections 
                    if c['category'].lower() not in excluded_categories and 'short' not in c['category'].lower()
                ]
                
                logger.info(f"Creating {len(collections)} collections in Plex (excluding Shorts, Special Screenings, and Episodic)")
                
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
                            movie['year']
                        )
                        if plex_movie:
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
    
    # Validate environment variables
    required_vars = ['IMDB_LISTS']
    missing_vars = [var for var in required_vars if not os.getenv(var)]
    
    if missing_vars:
        logger.error(f"Missing required environment variables: {', '.join(missing_vars)}")
        sys.exit(1)
    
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
