import unittest

from sundance import match_film, parse_lineup


class SundanceLineupTests(unittest.TestCase):
    def test_extracts_categories_and_handles_split_or_unclosed_credits(self):
        page = """
        <h1>2026 Sundance Film Festival Unveils 97 Projects</h1>
        <p><b>U.S. DOCUMENTARY COMPETITION</b></p>
        <p><b>Joybubbles</b> / U.S.A. (Direct<span>or</span>: Rachael J. Morrison,
        Producer: Sarah Winshall — A feature documentary.</p>
        <p><b>WORLD CINEMA DRAMATIC COMPETITION</b></p>
        <p><b>Sabar Bonda</b> (Cactus Pears) <i>/</i> India (Director: Rohan Kanawade)</p>
        <p><b>NEXT</b></p>
        <p><b>The Incomer</b> / U.K. (Director: Louis Paxton)</p>
        <p><b>UNRECOGNIZED SECTION</b></p>
        <p><b>Other Event</b> / U.K. (Producer: Someone)</p>
        <p><b>EPISODIC</b></p>
        <p><b>Series</b> / U.K. (Showrunner: Someone)</p>
        <p><b>Sundance Institute</b></p>
        <p><b>NEXT</b></p><p><b>Outside the lineup</b> / U.K. (Director: Someone)</p>
        """
        self.assertEqual(parse_lineup(page), (2026, [
            ("Joybubbles", "Documentary"),
            ("Sabar Bonda (Cactus Pears)", "Dramatic"),
            ("The Incomer", "NEXT"),
            ("Series", "Episodic"),
        ]))

    def test_rejects_page_without_lineup(self):
        with self.assertRaisesRegex(ValueError, "no lineup entries"):
            parse_lineup("<h1>2026 Sundance Film Festival Unveils Films</h1>")

    def test_requires_an_unambiguous_normalized_title_and_plausible_year(self):
        movie = {"title": "Foreign Release", "originalTitle": "Été!", "year": 2025, "tmdbId": 10}
        remake = {"title": "Ete", "year": 1980, "imdbId": "tt20", "tmdbId": 20}
        fuzzy = {"title": "Ete Returns", "year": 2026, "tmdbId": 30}
        self.assertEqual(match_film("Ete", 2026, [movie, remake, fuzzy]), (10, None, "Foreign Release", 2025))
        self.assertIsNone(match_film("Ete", 2026, [movie, remake], legacy=True))
        self.assertIsNone(match_film("Ete", 2026, [movie, {**remake, "year": 2027}]))
        self.assertIsNone(match_film("Ete", 2026, [movie, {**remake, "year": 2026, "tmdbId": None}]))
        self.assertIsNone(match_film("Ete", 2026, [remake, fuzzy]))

    def test_plex_can_fall_back_to_imdb_only_but_prefers_linked_tmdb(self):
        legacy = {"title": "Ete", "year": 2026, "imdbId": "tt20"}
        self.assertIsNone(match_film("Ete", 2026, [legacy]))
        self.assertEqual(match_film("Ete", 2026, [legacy], allow_imdb_only=True), (None, "tt20", "Ete", 2026))
        self.assertEqual(match_film("Ete", 2026, [legacy, {**legacy, "tmdbId": 20}], allow_imdb_only=True),
                         (20, "tt20", "Ete", 2026))
