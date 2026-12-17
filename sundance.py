"""Read Sundance Institute lineup announcements and match their film titles."""

import re
import unicodedata
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup


SECTIONS = {
    "U.S. DRAMATIC COMPETITION": "Dramatic",
    "U.S. DOCUMENTARY COMPETITION": "Documentary",
    "WORLD CINEMA DRAMATIC COMPETITION": "Dramatic",
    "WORLD CINEMA DOCUMENTARY COMPETITION": "Documentary",
    "NEXT": "NEXT",
    "PREMIERES": "Premieres",
    "MIDNIGHT": "Midnight",
    "EPISODIC": "Episodic",
    "SPOTLIGHT": "Spotlight",
    "FAMILY MATINEE": "Family Matinee",
    "SPECIAL SCREENINGS": "Special Screenings",
    "FROM THE COLLECTION": "Legacy",
    "PARK CITY LEGACY": "Legacy",
    "SHORTS": "Shorts",
    "SHORT FILMS": "Shorts",
}


def parse_lineup(html):
    """Return festival year and categorized titles from an official announcement."""
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.find("h1")
    year = re.search(r"\b(20\d{2})\s+Sundance Film Festival\b",
                     heading.get_text(" ", strip=True) if heading else "", re.IGNORECASE)
    if not year:
        raise ValueError("could not identify the festival year in the announcement heading")

    films = []
    category = None
    for tag in soup.select("p, h2, h3, h4"):
        text = " ".join(tag.get_text(" ", strip=True).split())
        if text.casefold() == "sundance institute" and films:
            break
        if text.upper() in SECTIONS:
            category = SECTIONS[text.upper()]
            continue
        if not category:
            continue
        # A new section must not inherit the previous section's category.
        bold = tag.find(["b", "strong"])
        if text.isupper() and (tag.name != "p" or (bold and bold.get_text(" ", strip=True) == text)):
            category = None
            continue
        # Credits after the country distinguish entries from section descriptions.
        # Read across inline elements; some titles or credits span several tags.
        match = re.match(r"^(.+?)\s+/\s+[^()]+\(([^)—]+)", text)
        if match and re.search(r"\b(?:director|producer|showrunner|screenwriter)", match[2], re.IGNORECASE):
            films.append((match[1], category))

    if not films:
        raise ValueError("no lineup entries found in the announcement")
    return int(year[1]), list(dict.fromkeys(films))


def fetch_lineup(url):
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in {"www.sundance.org", "sundance.org"}:
        raise ValueError("expected an HTTPS sundance.org announcement URL")
    response = requests.get(url, timeout=20)
    response.raise_for_status()
    return parse_lineup(response.text)


def title_key(title):
    text = unicodedata.normalize("NFKD", title.casefold())
    return "".join(char for char in text if char.isalnum())


def match_film(title, festival_year, candidates, *, legacy=False, allow_imdb_only=False):
    """Accept a unique title match, using its TMDb ID before any IMDb ID."""
    key = title_key(title)
    matches = {}
    for movie in candidates:
        year = movie.get("year")
        if not isinstance(year, int) or year < 1888:
            continue
        if not legacy and abs(year - festival_year) > 1:
            continue
        titles = [movie.get("title"), movie.get("originalTitle")]
        titles.extend(alias.get("title") for alias in movie.get("alternateTitles") or [])
        if not key or not any(name and title_key(name) == key for name in titles):
            continue
        tmdb_id = movie.get("tmdbId")
        if type(tmdb_id) is not int or tmdb_id <= 0:
            tmdb_id = None
        imdb_id = movie.get("imdbId")
        if not isinstance(imdb_id, str) or not re.fullmatch(r"tt\d+", imdb_id):
            imdb_id = None
        # Equally plausible results without stable IDs also prevent a safe match.
        if not tmdb_id and not (allow_imdb_only and imdb_id):
            return None
        key_id = tmdb_id or imdb_id
        if key_id not in matches or imdb_id:
            matches[key_id] = (tmdb_id, imdb_id, movie.get("title") or title, year)
    if allow_imdb_only:
        paired_imdb_ids = {imdb for tmdb, imdb, _, _ in matches.values() if tmdb and imdb}
        matches = {identity: movie for identity, movie in matches.items() if identity not in paired_imdb_ids}
    return next(iter(matches.values())) if len(matches) == 1 else None
