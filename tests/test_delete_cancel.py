#!/usr/bin/env python3
"""delete + cancel tests for retention-pond 1.2.0.

Starts the real app.py in a temp dir with test-only credentials
(the passcode and session secret below are invented for this test and
are never the live ones) and exercises POST /api/delete and
POST /api/cancel over HTTP.

The download phase is faked: a stub yt-dlp that sleeps and exits 0
stands in for a real download, so a worker can be kept busy while a
queued job is cancelled out from under it, and a downloading job can
be abandoned mid-flight. No network is touched.

Run:  python3 tests/test_delete_cancel.py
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
from datetime import datetime, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEST_PASSCODE = "test-passcode-only-for-tests"
# the stub yt-dlp sleeps this long per "download"; long enough to
# cancel around it, short enough to keep the suite fast.
STUB_SLEEP = 8


def _free_port():
    # bind port 0: the kernel hands out a genuinely free port. binding
    # a fixed probe port fails while the previous run's socket is
    # still in TIME_WAIT (the probe socket has no SO_REUSEADDR).
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class DeleteCancelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="retention-pond-test-")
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
        cls.audio = os.path.join(cls.tmp, "audio")
        yt_dir = os.path.join(cls.audio, "youtube")
        os.makedirs(yt_dir, exist_ok=True)

        # stub yt-dlp: a "download" that takes STUB_SLEEP seconds and
        # produces no audio file. workers stay in the download phase
        # long enough for the tests to cancel around them.
        venv_bin = os.path.join(cls.tmp, "venv", "bin")
        os.makedirs(venv_bin, exist_ok=True)
        stub = os.path.join(venv_bin, "yt-dlp")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\nsleep %d\nexit 0\n" % STUB_SLEEP)
        os.chmod(stub, 0o755)

        # one library entry with real files on disk, for the delete
        # test. the filenames carry the origin id in brackets, the
        # way the service names them.
        cls.del_id = "yt:test-del-1"
        cls.del_mp3 = "Test Artist - Test Title [test-del-1].mp3"
        cls.del_jpg = "Test Artist - Test Title [test-del-1].jpg"
        with open(os.path.join(yt_dir, cls.del_mp3), "wb") as f:
            f.write(b"fake mp3")
        with open(os.path.join(yt_dir, cls.del_jpg), "wb") as f:
            f.write(b"fake jpg")
        library = [{
            "id": cls.del_id, "title": "Test Title",
            "artist": "Test Artist", "album": "", "duration": 60,
            "audio_url": "https://audio.casuconsulto.click/youtube/" +
                         "Test%20Artist%20-%20Test%20Title%20"
                         "%5Btest-del-1%5D.mp3",
            "cover_url": "https://audio.casuconsulto.click/youtube/" +
                         "Test%20Artist%20-%20Test%20Title%20"
                         "%5Btest-del-1%5D.jpg",
            "added_at": "2026-12-09T00:00:00Z",
            "origin_url": "https://www.youtube.com/watch?v=test-del-1",
            "source": "youtube", "lyrics": "", "synced_lyrics": "",
        }]
        with open(os.path.join(cls.tmp, "library.json"), "w") as f:
            json.dump(library, f)

        # a job that is already cancelled before the worker claims
        # it, plus the partial file it would have left behind; and
        # one failed + one done job for the cancel edge cases.
        # the done job's finished_at is now, not a fixed old date:
        # the queue-read sweep moves done jobs older than 1h into
        # history, and a stale stamp would sweep it out from under
        # the cancel-done test below.
        now_iso = datetime.now(timezone.utc).isoformat().replace(
            "+00:00", "Z")
        cls.precancel_id = "job-precancelled"
        cls.precancel_mp3 = "Pre - Cancel [precancel1].mp3"
        with open(os.path.join(yt_dir, cls.precancel_mp3), "wb") as f:
            f.write(b"partial mp3")
        queue = [
            {"job_id": cls.precancel_id, "source": "youtube",
             "origin_id": "precancel1", "title": "Pre Cancel",
             "origin_url": "https://www.youtube.com/watch?v=precancel1",
             "album": "", "status": "queued", "error": None,
             "added_at": "2026-12-09T00:00:00Z", "finished_at": None,
             "tag_source": None, "cancelled": True},
            {"job_id": "job-failed", "source": "youtube",
             "origin_id": "failed1", "title": "Failed",
             "origin_url": "https://www.youtube.com/watch?v=failed1",
             "album": "", "status": "failed", "error": "boom",
             "added_at": "2026-12-09T00:00:00Z",
             "finished_at": "2026-12-09T00:01:00Z", "tag_source": None},
            {"job_id": "job-done", "source": "youtube",
             "origin_id": "done1", "title": "Done",
             "origin_url": "https://www.youtube.com/watch?v=done1",
             "album": "", "status": "done", "error": None,
             "added_at": "2026-12-09T00:00:00Z",
             "finished_at": now_iso, "tag_source": None},
        ]
        with open(os.path.join(cls.tmp, "queue.json"), "w") as f:
            json.dump(queue, f)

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
        # log in once; the cookie is reused by every authed call.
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

    def _job_ids(self):
        return {j["job_id"] for j in self._queue()}

    def _wait_until(self, cond, timeout=25, what="condition"):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cond():
                return True
            time.sleep(0.2)
        self.fail("timed out waiting for: " + what)

    # -- tests
    def test_a_status_reports_1_2_0(self):
        _, body = self._get("/api/status", auth=False)
        self.assertEqual(json.loads(body).get("version"), "1.5.4")

    def test_b_delete_removes_entry_and_files(self):
        yt_dir = os.path.join(self.audio, "youtube")
        status, _, body = self._post("/api/delete", {"id": self.del_id})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body).get("id"), self.del_id)
        self.assertFalse(os.path.exists(os.path.join(yt_dir, self.del_mp3)))
        self.assertFalse(os.path.exists(os.path.join(yt_dir, self.del_jpg)))
        _, lib_body = self._get("/api/library.json", auth=False)
        ids = [e["id"] for e in json.loads(lib_body)]
        self.assertNotIn(self.del_id, ids)

    def test_c_delete_unknown_id_404(self):
        status, _, body = self._post("/api/delete", {"id": "yt:nope"})
        self.assertEqual(status, 404)
        self.assertIn("not in library", body.decode())
        # the seeded library entry is gone by now (test_b ran first),
        # so check the library is still intact as a list.
        _, lib_body = self._get("/api/library.json", auth=False)
        self.assertIsInstance(json.loads(lib_body), list)

    def test_d_delete_missing_id_400(self):
        status, _, _ = self._post("/api/delete", {})
        self.assertEqual(status, 400)

    def test_e_delete_unauthenticated_401(self):
        status, _, _ = self._post("/api/delete", {"id": self.del_id},
                                  auth=False)
        self.assertEqual(status, 401)

    def test_f_cancel_unauthenticated_401(self):
        status, _, _ = self._post("/api/cancel", {"job_id": "job-failed"},
                                  auth=False)
        self.assertEqual(status, 401)

    def test_g_cancel_precancelled_job_abandoned(self):
        # the worker claimed the pre-cancelled queued job at startup
        # and should have abandoned it: job gone, partial file gone.
        self._wait_until(
            lambda: self.precancel_id not in self._job_ids(),
            what="pre-cancelled job to leave the queue")
        self.assertFalse(os.path.exists(os.path.join(
            self.audio, "youtube", self.precancel_mp3)))

    def test_h_cancel_queued_and_downloading(self):
        # keep all 3 workers busy in the stub download, so the target
        # job stays queued; cancel it, then cancel the blockers and
        # watch the workers abandon them with no partial file left.
        blockers = []
        # 1.4.0 pacing caps delegate-zero at 2 concurrent youtube
        # jobs, so the third blocker is soundcloud: all 3 workers
        # busy is the property under test, not the source mix.
        for i, source in ((1, "youtube"), (2, "youtube"),
                          (3, "soundcloud")):
            status, _, body = self._post(
                "/api/enqueue",
                {"source": source, "id": "blk%d" % i,
                 "title": "Blocker %d" % i})
            self.assertEqual(status, 200, body)
        self._wait_until(
            lambda: sum(1 for j in self._queue()
                        if j.get("status") == "downloading") == 3,
            what="3 blockers downloading")
        # the target stays queued: no free worker.
        status, _, body = self._post(
            "/api/enqueue",
            {"source": "youtube", "id": "target1", "title": "Target"})
        self.assertEqual(status, 200, body)
        target = [j for j in self._queue()
                  if j.get("origin_id") == "target1"]
        self.assertEqual(len(target), 1)
        self.assertEqual(target[0]["status"], "queued")
        status, _, body = self._post(
            "/api/cancel", {"job_id": target[0]["job_id"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body).get("status"), "cancelled")
        self.assertNotIn(target[0]["job_id"], self._job_ids())
        # now cancel the downloading blockers: "cancelling" now, gone
        # once the workers hit the post-download check.
        blk_ids = [j["job_id"] for j in self._queue()
                   if (j.get("origin_id") or "").startswith("blk")]
        self.assertEqual(len(blk_ids), 3)
        for bid in blk_ids:
            status, _, body = self._post("/api/cancel", {"job_id": bid})
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body).get("status"), "cancelling")
        self._wait_until(
            lambda: not [j for j in self._queue()
                        if (j.get("origin_id") or "").startswith("blk")],
            what="cancelled blockers to leave the queue")
        # no partial files for the blockers (the stub wrote none, and
        # the abandon path must not have created any either).
        yt_dir = os.path.join(self.audio, "youtube")
        leftovers = [f for f in os.listdir(yt_dir) if "[blk" in f]
        self.assertEqual(leftovers, [])

    def test_i_cancel_failed_job_removes_it(self):
        status, _, body = self._post("/api/cancel",
                                     {"job_id": "job-failed"})
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body).get("status"), "cancelled")
        self.assertNotIn("job-failed", self._job_ids())

    def test_j_cancel_done_job_400(self):
        status, _, _ = self._post("/api/cancel", {"job_id": "job-done"})
        self.assertEqual(status, 400)
        self.assertIn("job-done", self._job_ids())

    def test_k_cancel_unknown_job_404(self):
        status, _, _ = self._post("/api/cancel", {"job_id": "job-nope"})
        self.assertEqual(status, 404)

    def test_l_cancel_missing_job_id_400(self):
        status, _, _ = self._post("/api/cancel", {})
        self.assertEqual(status, 400)

    def test_m_unauth_post_does_not_poison_keepalive(self):
        # an unauthenticated POST returns 401 without the handler
        # ever needing the body — but the body must still be drained,
        # or the leftover bytes get parsed as the next request line
        # on the keep-alive connection and that request 501s (seen
        # live Dec 9 behind caddy, which reuses backend connections).
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=10)
        try:
            conn.request("POST", "/api/delete",
                         body=json.dumps({"id": "yt:nope"}),
                         headers={"Content-Type": "application/json"})
            r = conn.getresponse()
            self.assertEqual(r.status, 401)
            r.read()
            conn.request("GET", "/api/status")
            r = conn.getresponse()
            self.assertEqual(r.status, 200)
            r.read()
            conn.request("POST", "/api/cancel",
                         body=json.dumps({"job_id": "nope"}),
                         headers={"Content-Type": "application/json"})
            r = conn.getresponse()
            self.assertEqual(r.status, 401)
            r.read()
            conn.request("GET", "/api/status")
            r = conn.getresponse()
            self.assertEqual(r.status, 200)
            r.read()
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
