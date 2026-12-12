#!/usr/bin/env python3
"""youtube-wall circuit-breaker tests for retention-pond 1.3.1.

Dec 11, 2026: youtube walled the pond box at the player-API layer
(HTTP 403 on the player API JSON for every client, cookies or not),
yt-dlp saw only storyboards, and a 323-job batch burned at ~13
jobs/min against the wall. These tests cover the breaker that stops
that: wall-signature detection, threshold/pause/doubling, half-open
single probe, and reset on success. Unit only, no network.

Run:  python3 tests/test_youtube_wall.py
"""
import os
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import app


def _reset():
    with app.state_lock:
        app._yt_breaker.update(streak=0, open_until=0.0,
                               pause=app.YT_WALL_PAUSE_START,
                               probing=False)


class WallSignatureTest(unittest.TestCase):
    def test_wall_patterns(self):
        for text in (
            "download failed: ERROR: [youtube] V-I_m2S-ztw: Requested "
            "format is not available. Use --list-formats for a list of "
            "available formats | WARNING: [youtube] V-I_m2S-ztw: "
            "Unable to download API page: HTTP Error 403: Forbidden",
            "WARNING: Only images are available for download",
            "ERROR: [youtube] x: Sign in to confirm you're not a bot",
        ):
            self.assertTrue(app._is_youtube_wall(text), text)

    def test_age_gate_is_not_wall_bot_stays_wall(self):
        age = ("download failed: ERROR: [youtube] 3phwtjjulxs: "
               "Sign in to confirm your age. This video may be "
               "inappropriate for some users. Use "
               "--cookies-from-browser or --cookies for the "
               "authentication")
        self.assertTrue(app._is_youtube_age_gate(age))
        self.assertFalse(app._is_youtube_wall(age))
        for text in ("ERROR: This video is age-restricted",
                     "ERROR: age restricted"):
            self.assertFalse(app._is_youtube_wall(text), text)
        bot = "ERROR: [youtube] x: Sign in to confirm you're not a bot"
        self.assertFalse(app._is_youtube_age_gate(bot))
        self.assertTrue(app._is_youtube_wall(bot))

    def test_per_video_failures_are_not_wall(self):
        for text in (
            "download failed: ERROR: [youtube] x: Private video",
            "download failed: ERROR: [youtube] x: Video unavailable",
            "ffmpeg failed",
            "",
            None,
        ):
            self.assertFalse(app._is_youtube_wall(text), text)


class BreakerTest(unittest.TestCase):
    def setUp(self):
        _reset()

    def tearDown(self):
        _reset()

    def _claim(self, now):
        with app.state_lock:
            return app._yt_claim_allowed_locked(now=now)

    def test_opens_at_threshold_and_blocks_claims(self):
        now = 1_000_000.0
        for _ in range(app.YT_WALL_THRESHOLD - 1):
            self.assertIsNone(app._yt_record_failure(True, now=now))
            self.assertTrue(self._claim(now))
        pause = app._yt_record_failure(True, now=now)
        self.assertEqual(pause, app.YT_WALL_PAUSE_START)
        self.assertFalse(self._claim(now + 60))
        status = app._yt_breaker_status(now=now + 60)
        self.assertTrue(status["open"])
        self.assertIsNotNone(status["cooldown_until"])

    def test_half_open_single_probe_then_doubling(self):
        now = 1_000_000.0
        for _ in range(app.YT_WALL_THRESHOLD):
            app._yt_record_failure(True, now=now)
        later = now + app.YT_WALL_PAUSE_START + 1
        # exactly one probe claim; the next worker is turned away
        self.assertTrue(self._claim(later))
        self.assertFalse(self._claim(later))
        # probe hits the wall again: reopen with doubled pause
        pause = app._yt_record_failure(True, now=later)
        self.assertEqual(pause, app.YT_WALL_PAUSE_START * 2)
        self.assertFalse(self._claim(later + 60))

    def test_success_resets(self):
        now = 1_000_000.0
        for _ in range(app.YT_WALL_THRESHOLD):
            app._yt_record_failure(True, now=now)
        app._yt_record_success()
        self.assertTrue(self._claim(now))
        status = app._yt_breaker_status(now=now)
        self.assertFalse(status["open"])
        self.assertEqual(status["wall_streak"], 0)

    def test_non_wall_failure_releases_probe_without_counting(self):
        now = 1_000_000.0
        for _ in range(app.YT_WALL_THRESHOLD):
            app._yt_record_failure(True, now=now)
        later = now + app.YT_WALL_PAUSE_START + 1
        self.assertTrue(self._claim(later))
        # probe job turns out private: inconclusive, next job probes
        self.assertIsNone(app._yt_record_failure(False, now=later))
        self.assertTrue(self._claim(later))


if __name__ == "__main__":
    unittest.main(verbosity=2)
