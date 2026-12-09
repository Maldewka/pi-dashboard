"""Full shared-album paging through the PhotosUi batchexecute RPC (fake responses)."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import google_photos  # noqa: E402

ALBUM_ID = "AF1QipTESTALBUMID000000000000000000000"
AUTH_KEY = "dGVzdC1hdXRoLWtleQ"


def photo_entry(n: int) -> list:
    return [f"AF1QipPHOTO{n:05d}", [f"https://lh3.googleusercontent.com/pw/PHOTO{n:05d}", 4000, 3000], 1700000000000 + n]


def payload(start: int, count: int, token: str, total: int) -> list:
    meta = [ALBUM_ID, "Big Family Album"] + [None] * 19 + [total]
    return [None, [photo_entry(i) for i in range(start, start + count)], token, meta]


def share_page(start: int, count: int, token: str, total: int) -> str:
    data = json.dumps(payload(start, count, token, total))
    return (
        "<html><head><title>Big Family Album - Google Photos</title></head><body>"
        f"<script>AF_initDataCallback({{key: 'ds:1', hash: '2', data:{data}, sideChannel: {{}}}});</script>"
        f"<script>var x={{'ds:1' : {{id:'snAcKc',request:[\"{ALBUM_ID}\",null,null,\"{AUTH_KEY}\"]}}}};</script>"
        "</body></html>"
    )


def batch_reply(start: int, count: int, token: str, total: int) -> str:
    inner = json.dumps(payload(start, count, token, total))
    outer = [["wrb.fr", "snAcKc", inner, None, None, None, "generic"], ["di", 123], ["af.httprm", 123, "x", 1]]
    return ")]}'\n\n" + json.dumps(outer)


class PagingTests(unittest.TestCase):
    def setUp(self):
        self.posts = []
        self.sleeps = []

    def getter(self, html):
        def get(url, timeout=25):
            return html.encode(), f"https://photos.google.com/share/{ALBUM_ID}?key={AUTH_KEY}"
        return get

    def poster(self, replies):
        replies = list(replies)

        def post(url, body, timeout=25):
            self.posts.append(body.decode())
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply.encode()
        return post

    def test_pages_until_no_token(self):
        html = share_page(0, 300, "TOKEN1", 750)
        replies = [batch_reply(300, 300, "TOKEN2", 750), batch_reply(600, 150, "", 750)]
        first_pages = []
        result = google_photos.fetch_full_shared_album(
            "https://photos.app.goo.gl/abc123",
            page_getter=self.getter(html),
            poster=self.poster(replies),
            sleep=self.sleeps.append,
            on_first_page=first_pages.append,
        )
        self.assertEqual(result["count"], 750)
        self.assertTrue(result["complete"])
        self.assertIsNone(result["warning"])
        self.assertEqual(result["pages"], 3)
        self.assertEqual(result["announced_total"], 750)
        self.assertEqual(len(first_pages), 1)
        self.assertEqual(len(first_pages[0]["photos"]), 300)
        # polite delay between pages, and requests carry album id, token and key
        self.assertGreaterEqual(len(self.sleeps), 2)
        self.assertIn("TOKEN1", self.posts[0])
        self.assertIn(ALBUM_ID, self.posts[0])
        self.assertIn(AUTH_KEY, self.posts[0])
        self.assertIn("TOKEN2", self.posts[1])

    def test_single_page_album_makes_no_rpc_calls(self):
        html = share_page(0, 3, "", 3)
        result = google_photos.fetch_full_shared_album(
            "https://photos.app.goo.gl/abc123", page_getter=self.getter(html), poster=self.poster([]), sleep=lambda s: None
        )
        self.assertEqual(result["count"], 3)
        self.assertTrue(result["complete"])
        self.assertEqual(self.posts, [])

    def test_paging_failure_keeps_photos_and_warns(self):
        html = share_page(0, 300, "TOKEN1", 900)
        replies = [batch_reply(300, 300, "TOKEN2", 900), OSError("boom"), OSError("boom"), OSError("boom")]
        result = google_photos.fetch_full_shared_album(
            "https://photos.app.goo.gl/abc123",
            page_getter=self.getter(html),
            poster=self.poster(replies),
            sleep=lambda s: None,
        )
        self.assertEqual(result["count"], 600)
        self.assertFalse(result["complete"])
        self.assertIn("showing first 600, could not load the rest", result["warning"])

    def test_transient_failure_is_retried(self):
        html = share_page(0, 300, "TOKEN1", 450)
        replies = [OSError("temporary"), batch_reply(300, 150, "", 450)]
        result = google_photos.fetch_full_shared_album(
            "https://photos.app.goo.gl/abc123",
            page_getter=self.getter(html),
            poster=self.poster(replies),
            sleep=lambda s: None,
        )
        self.assertEqual(result["count"], 450)
        self.assertTrue(result["complete"])

    def test_safety_cap(self):
        html = share_page(0, 300, "T1", 5000)
        replies = [batch_reply(300 * i, 300, f"T{i+1}", 5000) for i in range(1, 20)]
        result = google_photos.fetch_full_shared_album(
            "https://photos.app.goo.gl/abc123",
            page_getter=self.getter(html),
            poster=self.poster(replies),
            sleep=lambda s: None,
            max_photos=1000,
        )
        self.assertEqual(result["count"], 1000)
        self.assertIn("safety cap", result["warning"])

    def test_repeated_token_stops(self):
        html = share_page(0, 300, "T1", 5000)
        replies = [batch_reply(300, 300, "T1", 5000)]
        result = google_photos.fetch_full_shared_album(
            "https://photos.app.goo.gl/abc123",
            page_getter=self.getter(html),
            poster=self.poster(replies),
            sleep=lambda s: None,
        )
        self.assertEqual(result["count"], 600)
        self.assertIn("could not load the rest", result["warning"])

    def test_recorded_share_page_fixture(self):
        html = (ROOT / "tests" / "fixtures" / "google-photos-share.html").read_text(encoding="utf-8")
        album_id, key = google_photos.extract_album_rpc_keys(
            html, "https://photos.google.com/share/AF1QipRECORDED?key=recordedkey"
        )
        self.assertEqual(album_id, "AF1QipRECORDED")
        self.assertEqual(key, "recordedkey")
        live_style = html + "<script>var z={'ds:1' : {id:'snAcKc',ext: 7.1E7 ,request:[\"%s\",null,null,\"%s\"]}};</script>" % (ALBUM_ID, AUTH_KEY)
        self.assertEqual(google_photos.extract_album_rpc_keys(live_style), (ALBUM_ID, AUTH_KEY))
        token, total = google_photos.page_token_and_total(html)
        self.assertEqual(token, "")
        self.assertEqual(total, 3)


if __name__ == "__main__":
    unittest.main()
