#!/usr/bin/env python3
"""history + clear-done tests for retention-pond 1.1.0.

Starts the real app.py in a temp dir with test-only credentials
(the passcode and session secret below are invented for this test and
are never the live ones) and exercises the download-history feature
over HTTP: the queue-read sweep, GET /api/history, and
POST /api/clear-done.

No downloads run here: every seeded job is already done or failed,
so the workers stay idle and no yt-dlp stub is needed. No network is
touched.

Run:  python3 tests/test_history.py
"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_PASSCODE = "test-passcode-only-for-tests"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


class HistoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="retention-pond-history-test-")
        shutil.copy(os.path.join(REPO, "app.py"),
                    os.path.join(cls.tmp, "app.py"))
        env = {
            "PASSCODE_SHA256":
                hashlib.sha256(TEST_PASSCODE.encode()).hexdigest(),
            "SESSION_SECRET": "test-session-secret-only-for-tests",
            "PORT": str(_free_port()),
            "AUDIO_ROOT": os.path.join(cls.tmp, "audio"),
        }
        with open(os.path.join(cls.tmp, ".env"), "w") as f:
            for k, v in env.items():
                f.write("%s=%s\n" % (k, v))
        cls.port = int(env["PORT"])
        cls.base = "http://127.0.0.1:%d" % cls.port

        now = datetime.now(timezone.utc)
        cls.now = now

        def job(job_id, status, finished_at, origin_id=None):
            return {
                "job_id": job_id, "source": "youtube",
                "origin_id": origin_id or job_id,
                "title": "Title " + job_id,
                "origin_url": "https://www.youtube.com/watch?v=" +
                              (origin_id or job_id),
                "album": "", "status": status, "error": None,
                "added_at": _iso(now - timedelta(hours=2)),
                "finished_at": _iso(finished_at) if finished_at else None,
                "tag_source": None,
            }

        queue = [
            # 61 minutes old: the sweep must move this one.
            job("job-old-done", "done",
                now - timedelta(minutes=61), "old1"),
            # 30 minutes old: stays in the active queue.
            job("job-recent-done", "done",
                now - timedelta(minutes=30), "recent1"),
            # failed 2 hours ago: failed jobs never move.
            job("job-failed", "failed",
                now - timedelta(hours=2), "failed1"),
            # done but finished_at was never recorded: the sweep
            # stamps it with now and leaves it in the queue.
            job("job-nostamp-done", "done", None, "nostamp1"),
        ]
        queue[2]["error"] = "boom"
        with open(os.path.join(cls.tmp, "queue.json"), "w") as f:
            json.dump(queue, f)

        # a full history: 100 seeded entries, newest first, so the
        # sweep's one move has to evict the oldest entry (cap test).
        history = []
        for i in range(100):
            h = job("hist-%03d" % i, "done",
                    now - timedelta(days=1, minutes=i), "hist%d" % i)
            history.append(h)
        with open(os.path.join(cls.tmp, "history.json"), "w") as f:
            json.dump(history, f)

        cls.proc = subprocess.Popen(
            [sys.executable, "app.py"],
            cwd=cls.tmp,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(cls.base + "/api/status",
                                            timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("test server did not come up")
        status, headers, _ = cls._post_raw(
            "/api/login", {"passcode": TEST_PASSCODE})
        assert status == 200, "login failed in setUpClass"
        cookie = headers.get("Set-Cookie", "")
        cls.cookie = cookie.split(";", 1)[0]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- http helpers
    @classmethod
    def _post_raw(cls, path, obj, cookie=None):
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(
            cls.base + path,
            data=json.dumps(obj).encode(),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def _post(self, path, obj, auth=True):
        return self._post_raw(path, obj,
                              cookie=self.cookie if auth else None)

    def _get(self, path, auth=True):
        headers = {}
        if auth:
            headers["Cookie"] = self.cookie
        req = urllib.request.Request(self.base + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def _queue(self):
        _, body = self._get("/api/queue")
        return json.loads(body)

    def _history(self):
        status, body = self._get("/api/history")
        self.assertEqual(status, 200, body)
        return json.loads(body)

    # -- tests
    def test_a_status_reports_1_1_0(self):
        _, body = self._get("/api/status", auth=False)
        self.assertEqual(json.loads(body).get("version"), "1.1.0")

    def test_b_sweep_moves_old_done_only(self):
        # the first queue read runs the sweep.
        jobs = self._queue()
        ids = {j["job_id"] for j in jobs}
        self.assertNotIn("job-old-done", ids)
        self.assertIn("job-recent-done", ids)
        self.assertIn("job-failed", ids)
        self.assertIn("job-nostamp-done", ids)
        # the unstamped done job got a finished_at and stayed: its
        # age was unknown, so the sweep could not move it.
        stamped = [j for j in jobs if j["job_id"] == "job-nostamp-done"][0]
        self.assertIsNotNone(stamped.get("finished_at"))
        # the moved job is in history, newest first.
        hist = self._history()
        self.assertEqual(hist[0]["job_id"], "job-old-done")

    def test_c_history_capped_at_100(self):
        hist = self._history()
        self.assertEqual(len(hist), 100)
        ids = [h["job_id"] for h in hist]
        self.assertIn("job-old-done", ids)
        # the oldest seeded entry was evicted by the cap.
        self.assertNotIn("hist-099", ids)
        self.assertIn("hist-000", ids)

    def test_d_clear_done_moves_all_done(self):
        status, _, body = self._post("/api/clear-done", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"ok": True, "moved": 2})
        # only the failed job is left in the active queue.
        ids = {j["job_id"] for j in self._queue()}
        self.assertEqual(ids, {"job-failed"})
        # history is newest first: the stamped job (finished just
        # now) heads the list, then the 30-minute-old one, then the
        # swept 61-minute-old one.
        hist = self._history()
        self.assertEqual(
            [h["job_id"] for h in hist[:3]],
            ["job-nostamp-done", "job-recent-done", "job-old-done"])
        self.assertEqual(len(hist), 100)

    def test_e_clear_done_empty_moves_zero(self):
        status, _, body = self._post("/api/clear-done", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"ok": True, "moved": 0})

    def test_f_history_newest_first(self):
        hist = self._history()
        stamps = [h.get("finished_at") for h in hist]
        self.assertEqual(stamps, sorted(stamps, reverse=True))

    def test_g_history_unauthenticated_401(self):
        status, _ = self._get("/api/history", auth=False)
        self.assertEqual(status, 401)

    def test_h_clear_done_unauthenticated_401(self):
        status, _, _ = self._post("/api/clear-done", {}, auth=False)
        self.assertEqual(status, 401)

    def test_i_queue_unauthenticated_still_401(self):
        # the sweep runs on queue read, but only after auth — an
        # unauthenticated read must still be a plain 401.
        status, _ = self._get("/api/queue", auth=False)
        self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main(verbosity=2)
