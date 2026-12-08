#!/usr/bin/env python3
"""Unit tests for the Google Photos shared-album parser (no network required)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import google_photos  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "google-photos-share.html"


class SharedAlbumUrlTests(unittest.TestCase):
    def test_short_and_share_links(self) -> None:
        self.assertTrue(google_photos.is_shared_album_url("https://photos.app.goo.gl/ENK6C44K85QgVHPH8"))
        self.assertTrue(
            google_photos.is_shared_album_url(
                "https://photos.google.com/share/AF1QipP0eAUEAQZ8SkbMMYT-Lahxy7ycGMgD0_uLsVOkcOCHjJ6ysqRpIN8hWMa9qsXP8g?key=abc"
            )
        )
        self.assertFalse(google_photos.is_shared_album_url("https://photos.google.com/u/0/album/AF1QipPrivate"))
        self.assertFalse(google_photos.is_shared_album_url("https://example.com/album"))
        with self.assertRaises(ValueError):
            google_photos.validate_album_url("https://photos.google.com/lr/photo/x")

    def test_size_params(self) -> None:
        base = "https://lh3.googleusercontent.com/pw/AP1GczExamplePhotoId"
        sized = google_photos.with_size(base, "w1920-h1080")
        self.assertEqual(sized, base + "=w1920-h1080")
        self.assertEqual(google_photos.with_size(sized), sized)
        self.assertEqual(google_photos.strip_size_params(base + "=s1024-c"), base)
        self.assertFalse(google_photos._is_photo_url("https://lh3.googleusercontent.com/a/ACg8ocAvatar=s80-c"))
        self.assertFalse(google_photos._is_photo_url("https://lh3.googleusercontent.com/ogw/AF1Qlogo"))


class ParseFixtureTests(unittest.TestCase):
    def test_live_album_fixture(self) -> None:
        html = FIXTURE.read_text(encoding="utf-8")
        result = google_photos.parse_shared_album_html(html)
        self.assertEqual(result["title"], "TRMNL Demo Album")
        self.assertEqual(result["count"], 3)
        self.assertEqual(len(result["photos"]), 3)
        for photo in result["photos"]:
            self.assertIn("lh3.googleusercontent.com/pw/", photo["url"])
            self.assertNotIn("=", photo["url"].rsplit("/", 1)[-1])
            self.assertGreater(photo["width"], 100)
            self.assertGreater(photo["height"], 100)
            sized = google_photos.with_size(photo["url"])
            self.assertTrue(sized.endswith("=w1920-h1080"))

    def test_regex_fallback_when_no_init_data(self) -> None:
        html = """
        <html><head><title>Beach day - Google Photos</title></head>
        <body>
        <img src="https://lh3.googleusercontent.com/pw/AP1GczA_very_long_photo_identifier_to_pass_length_checks_abcdefg=w200-h100">
        <img src="https://lh3.googleusercontent.com/a/ACg8ocShouldSkip=s40-c">
        </body></html>
        """
        result = google_photos.parse_shared_album_html(html)
        self.assertEqual(result["title"], "Beach day")
        self.assertEqual(result["count"], 1)
        self.assertTrue(result["photos"][0]["url"].endswith("abcdefg"))

    def test_fetch_uses_getter_and_rejects_empty(self) -> None:
        def getter(url: str, timeout: int = 25) -> str:
            return "<html><title>Empty - Google Photos</title><body>no images</body></html>"

        with self.assertRaisesRegex(RuntimeError, "No photos found"):
            google_photos.fetch_shared_album("https://photos.app.goo.gl/ENK6C44K85QgVHPH8", getter=getter)

        def ok_getter(url: str, timeout: int = 25) -> bytes:
            return FIXTURE.read_bytes()

        result = google_photos.fetch_shared_album("https://photos.app.goo.gl/ENK6C44K85QgVHPH8", getter=ok_getter)
        self.assertEqual(result["count"], 3)
        self.assertEqual(result["title"], "TRMNL Demo Album")


if __name__ == "__main__":
    unittest.main()
