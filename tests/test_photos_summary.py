from __future__ import annotations

import json
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import server  # noqa: E402


class PhotosSummaryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        photos = self.dir / "photos"
        photos.mkdir()
        for name in ("b.jpg", "a.png", "notes.txt", ".hidden.jpg"):
            (photos / name).write_bytes(b"x")
        extra = self.dir / "extra"
        extra.mkdir()
        (extra / "c.jpg").write_bytes(b"x")
        cfg = {
            "photos": {
                "folder": "photos",
                "sources": [
                    {"type": "local", "name": "Uploads", "folder": "photos"},
                    {"type": "local", "name": "Extra folder", "folder": "extra"},
                    {"type": "google_shared_album", "name": "Family", "url": "https://photos.app.goo.gl/FAKEALBUM1"},
                    {"type": "google_shared_album", "name": "Partial", "url": "https://photos.app.goo.gl/FAKEALBUM2"},
                ],
            }
        }
        self.cfg_path = self.dir / "config.json"
        self.cfg_path.write_text(json.dumps(cfg))
        self.dash = server.Dashboard(server.load_config(self.cfg_path), self.cfg_path)
        # Seed album caches so nothing touches the network.
        now = time.time()
        album = lambda n, **kw: dict({  # noqa: E731
            "ok": True, "error": None, "title": "", "fetched_at": now,
            "photos": [{"url": f"https://lh3.googleusercontent.com/pw/p{i}", "width": 100, "height": 100} for i in range(n)],
        }, **kw)
        self.dash.album_cache["https://photos.app.goo.gl/FAKEALBUM1"] = album(2766, title="Family album")
        self.dash.album_cache["https://photos.app.goo.gl/FAKEALBUM2"] = album(
            600, warning="showing first 600, could not load the rest (timeout)")
        server.Handler.dashboard = self.dash
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def get(self, path: str):
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
            return resp.status, json.loads(resp.read())

    def test_summary_has_counts_and_warnings_but_no_photo_list(self) -> None:
        status, data = self.get("/api/photos/summary")
        self.assertEqual(status, 200)
        self.assertNotIn("photos", data)
        srcs = data["sources"]
        self.assertEqual([s["name"] for s in srcs], ["Uploads", "Extra folder", "Family", "Partial"])
        self.assertEqual(srcs[0]["count"], 2)
        self.assertEqual(srcs[0]["files"], ["a.png", "b.jpg"])
        self.assertTrue(srcs[0]["deletable"])
        self.assertEqual(srcs[1]["count"], 1)
        self.assertFalse(srcs[1]["deletable"])
        self.assertEqual(srcs[2]["count"], 2766)
        self.assertEqual(srcs[2]["title"], "Family album")
        self.assertEqual(srcs[3]["count"], 600)
        self.assertIn("could not load the rest", srcs[3]["warning"])
        self.assertEqual(data["total"], 2 + 1 + 2766 + 600)
        blob = json.dumps(data)
        self.assertNotIn("googleusercontent", blob)
        self.assertNotIn("/album-cache/", blob)
        self.assertNotIn('"url": "/photos/', blob)

    def test_delete_returns_summary_not_full_list(self) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/photos/b.jpg", method="DELETE",
            headers={"X-Requested-With": "PiDashboard"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
        self.assertNotIn("photos", data)
        self.assertEqual(data["sources"][0]["files"], ["a.png"])
        self.assertFalse((self.dir / "photos" / "b.jpg").exists())

    def test_settings_page_has_no_thumbnail_grid_and_uses_summary(self) -> None:
        html = (ROOT / "static" / "settings.html").read_text()
        self.assertNotIn('id="photo-grid"', html)
        self.assertNotIn('class="photos"', html)
        self.assertNotIn("<img", html)
        self.assertIn('id="photo-summary"', html)
        self.assertIn('api("/api/photos/summary")', html)
        # The settings page must not fetch the full slideshow list.
        self.assertIsNone(re.search(r'api\("/api/photos"', html))


if __name__ == "__main__":
    unittest.main()
