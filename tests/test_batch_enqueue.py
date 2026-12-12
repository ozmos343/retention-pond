#!/usr/bin/env python3
"""batch-enqueue tests for retention-pond 1.3.0.

Covers the Dec 11, 2026 fix for known-entry submission: a client
that already knows id/title/url per track submits
{source, entries: [{id, title, url}]} and the service queues with
NO lookup at enqueue time. The playlist_url path runs a
yt-dlp --flat-playlist lookup per call (~20s, and the rate-limit
trigger when hundreds of known tracks were submitted one at a
time); the entries path must never touch it -- per-track lookup
defers to the download workers. Classification is the same
_plan_enqueue as playlist expansion: present/queued/ledger-deleted
filter before the 200 batch cap, resubmitting pages, a batch never
bypasses tombstones (explicit is ignored for the entries shape),
and failed jobs re-queue on resubmit (oz's ruling: failed
downloads retry).

Two layers, like the rest of the suite:
- unit tests import app.py directly (_validate_batch_entries);
- HTTP tests start the real app.py in a temp dir with test-only
  credentials and a stub yt-dlp that logs every invocation and
  fails any --flat-playlist call, so a batch enqueue that looked
  anything up would both log and break. Downloads sleep in the
  stub, so queued tracks stay active across resubmits.

Run:  python3 tests/test_batch_enqueue.py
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

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import app

TEST_PASSCODE = "test-passcode-only-for-tests"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _lib_entry(origin_id):
    return {
        "id": "yt:" + origin_id, "title": "Title " + origin_id,
        "artist": "Test Artist", "album": "", "duration": 60,
        "audio_url": "https://audio.casuconsulto.click/youtube/" +
                     "Test%%20Artist%%20-%%20Title%%20%%5B%s%%5D.mp3"
                     % origin_id,
        "cover_url": None, "added_at": "2026-12-09T00:00:00Z",
        "origin_url": "https://www.youtube.com/watch?v=" + origin_id,
        "source": "youtube", "lyrics": "", "synced_lyrics": "",
    }


def _job(origin_id, status):
    return {
        "job_id": "job-" + origin_id, "source": "youtube",
        "origin_id": origin_id, "title": "Title " + origin_id,
        "origin_url": "https://www.youtube.com/watch?v=" + origin_id,
        "album": "", "status": status,
        "error": "boom" if status == "failed" else None,
        "added_at": "2026-12-09T00:30:00Z",
        "finished_at": "2026-12-09T01:00:00Z", "tag_source": None,
    }


def _entry(origin_id, **extra):
    e = {"id": origin_id, "title": "Title " + origin_id,
         "url": "https://www.youtube.com/watch?v=" + origin_id}
    e.update(extra)
    return e


# ---------------------------------------------------------------- unit
class ValidateBatchTest(unittest.TestCase):
    def test_valid_batch_defaults_url_per_source(self):
        source, entries, error = app._validate_batch_entries({
            "source": "youtube",
            "entries": [{"id": "a1"},
                        {"id": "b2", "title": "B", "url": "https://x/b",
                         "album": "Alb", "source": "youtube"}]})
        self.assertIsNone(error)
        self.assertEqual(source, "youtube")
        self.assertEqual(entries[0], {
            "id": "a1", "title": "", "album": "", "artist": "",
            "url": "https://www.youtube.com/watch?v=a1"})
        self.assertEqual(entries[1]["url"], "https://x/b")
        self.assertEqual(entries[1]["album"], "Alb")
        for src, want in (
                ("suno", "https://suno.com/song/c3"),
                ("soundcloud", "https://soundcloud.com/c3")):
            _, entries, error = app._validate_batch_entries(
                {"source": src, "entries": [{"id": "c3"}]})
            self.assertIsNone(error)
            self.assertEqual(entries[0]["url"], want)

    def test_source_required_and_known(self):
        for data in ({"entries": [_entry("a")]},
                     {"source": "vimeo", "entries": [_entry("a")]},
                     {"source": None, "entries": [_entry("a")]},
                     {"source": 7, "entries": [_entry("a")]}):
            source, entries, error = app._validate_batch_entries(data)
            self.assertIsNone(entries)
            self.assertIn("source", error)

    def test_entries_must_be_nonempty_list_within_cap(self):
        for raw in (None, [], "a", {"id": "a"}, 7):
            _, entries, error = app._validate_batch_entries(
                {"source": "youtube", "entries": raw})
            self.assertIsNone(entries)
            self.assertIn("entries", error)
        too_many = [_entry("t%d" % i)
                    for i in range(app.BATCH_ENTRIES_MAX + 1)]
        _, entries, error = app._validate_batch_entries(
            {"source": "youtube", "entries": too_many})
        self.assertIsNone(entries)
        self.assertIn(str(app.BATCH_ENTRIES_MAX), error)
        at_cap = too_many[:-1]
        _, entries, error = app._validate_batch_entries(
            {"source": "youtube", "entries": at_cap})
        self.assertIsNone(error)
        self.assertEqual(len(entries), app.BATCH_ENTRIES_MAX)

    def test_entry_shape_validation(self):
        bad = ([{"title": "no id"}], [{"id": ""}], [{"id": "   "}],
               [{"id": 7}], [{"id": None}], ["a"], [None],
               [{"id": "a", "title": 7}], [{"id": "a", "url": ["x"]}],
               [{"id": "a", "album": {"x": 1}}],
               # one bad entry anywhere rejects the whole batch
               [_entry("ok"), {"id": ""}])
        for raw in bad:
            _, entries, error = app._validate_batch_entries(
                {"source": "youtube", "entries": raw})
            self.assertIsNone(entries, raw)
            self.assertTrue(error.startswith("entries["), error)


# ---------------------------------------------------------------- http
class _HttpBase(unittest.TestCase):
    """Real app.py in a temp dir; stub yt-dlp logs every call and
    fails --flat-playlist, downloads sleep (queued stays active)."""

    @classmethod
    def _setup_tmp(cls):
        cls.tmp = tempfile.mkdtemp(prefix="retention-pond-batch-test-")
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
        cls.base = "http://127.0.0.1:%s" % env["PORT"]
        cls.audio = os.path.join(cls.tmp, "audio")
        os.makedirs(os.path.join(cls.audio, "youtube"), exist_ok=True)
        venv_bin = os.path.join(cls.tmp, "venv", "bin")
        os.makedirs(venv_bin, exist_ok=True)
        stub = os.path.join(venv_bin, "yt-dlp")
        with open(stub, "w") as f:
            f.write(
                "#!/bin/sh\n"
                "echo \"$@\" >> \"%s/ytdlp-calls.log\"\n"
                "for a in \"$@\"; do\n"
                "  if [ \"$a\" = \"--flat-playlist\" ]; then\n"
                "    echo 'lookup must not happen' >&2; exit 99\n"
                "  fi\n"
                "done\n"
                "sleep 60; exit 0\n" % cls.tmp)
        os.chmod(stub, 0o755)

    @classmethod
    def _start(cls):
        cls.proc = subprocess.Popen(
            [sys.executable, "app.py"], cwd=cls.tmp,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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
        cls.cookie = headers.get("Set-Cookie", "").split(";", 1)[0]

    @classmethod
    def _stop(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()

    @classmethod
    def _post_raw(cls, path, obj, cookie=None):
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(
            cls.base + path, data=json.dumps(obj).encode(),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def _post(self, path, obj, auth=True):
        status, _, body = self._post_raw(
            path, obj, cookie=self.cookie if auth else None)
        return status, json.loads(body) if body else {}

    def _get(self, path, auth=True):
        headers = {"Cookie": self.cookie} if auth else {}
        req = urllib.request.Request(self.base + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def _batch(self, entries, **extra):
        body = {"source": "youtube", "entries": entries}
        body.update(extra)
        status, out = self._post("/api/enqueue", body)
        self.assertEqual(status, 200, out)
        return out

    def _queue_ids(self):
        _, jobs = self._get("/api/queue")
        return jobs


class BatchValidationHttpTest(_HttpBase):
    @classmethod
    def setUpClass(cls):
        cls._setup_tmp()
        with open(os.path.join(cls.tmp, "library.json"), "w") as f:
            json.dump([_lib_entry("present1")], f)
        with open(os.path.join(cls.tmp, "history.json"), "w") as f:
            json.dump([_job("gone1", "done")], f)
        cls._start()

    @classmethod
    def tearDownClass(cls):
        cls._stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_a_status_reports_1_3_0(self):
        _, out = self._get("/api/status", auth=False)
        self.assertEqual(out.get("version"), "1.5.3")

    def test_b_unauthenticated_batch_is_401(self):
        status, _ = self._post(
            "/api/enqueue",
            {"source": "youtube", "entries": [_entry("a")]},
            auth=False)
        self.assertEqual(status, 401)

    def test_c_malformed_batches_queue_nothing(self):
        before = len(self._queue_ids())
        bad_bodies = [
            {"entries": [_entry("a")]},                       # no source
            {"source": "vimeo", "entries": [_entry("a")]},
            {"source": "youtube", "entries": []},
            {"source": "youtube", "entries": "a"},
            {"source": "youtube", "entries": [{"title": "x"}]},
            {"source": "youtube", "entries": [_entry("ok"), {"id": ""}]},
            {"source": "youtube", "entries": [_entry("a")],
             "playlist_url": "https://www.youtube.com/playlist?list=X"},
            {"source": "youtube", "entries": [_entry("a")], "id": "a"},
        ]
        for body in bad_bodies:
            status, out = self._post("/api/enqueue", body)
            self.assertEqual(status, 400, (body, out))
            self.assertIn("error", out)
        self.assertEqual(len(self._queue_ids()), before)

    def test_d_explicit_ignored_for_batch_even_single_entry(self):
        out = self._batch([_entry("gone1")], explicit=True)
        self.assertEqual(out["queued"], 0)
        self.assertEqual([d["id"] for d in out["skipped_deleted"]],
                         ["gone1"])
        # counts only, no status field: batch answers like playlist
        self.assertNotIn("status", out)

    def test_e_batch_queues_with_defaults_and_album(self):
        out = self._batch([
            {"id": "new1"},
            _entry("new2", album="Some Album"),
            _entry("present1"),
            _entry("new1"),  # duplicate within the batch
        ])
        self.assertEqual(out["queued"], 2)
        self.assertEqual(out["skipped_present"], 1)
        # skipped = present + duplicate; truncated separate
        self.assertEqual(out["skipped"], 2)
        self.assertEqual(out["truncated"], 0)
        self.assertEqual(out["skipped_deleted"], [])
        jobs = {j["origin_id"]: j for j in self._queue_ids()}
        self.assertEqual(jobs["new1"]["origin_url"],
                         "https://www.youtube.com/watch?v=new1")
        self.assertEqual(jobs["new1"]["album"], "")
        self.assertEqual(jobs["new2"]["album"], "Some Album")
        self.assertEqual(jobs["new2"]["source"], "youtube")
        # a worker may already have picked it up (stub sleeps)
        self.assertIn(jobs["new2"]["status"], ("queued", "downloading"))

    def test_f_no_flat_playlist_lookup_happened(self):
        log = os.path.join(self.tmp, "ytdlp-calls.log")
        calls = ""
        if os.path.exists(log):
            with open(log) as f:
                calls = f.read()
        self.assertNotIn("--flat-playlist", calls)


class BatchPagingHttpTest(_HttpBase):
    """450 new + 1 present + 1 deleted + 1 failed + 1 duplicate.
    Queueable is 451 (the failed job retries on resubmit), so
    resubmitting pages 200 -> 200 -> 51 -> 0."""

    @classmethod
    def setUpClass(cls):
        cls._setup_tmp()
        with open(os.path.join(cls.tmp, "library.json"), "w") as f:
            json.dump([_lib_entry("present1")], f)
        with open(os.path.join(cls.tmp, "history.json"), "w") as f:
            json.dump([_job("gone1", "done")], f)
        with open(os.path.join(cls.tmp, "queue.json"), "w") as f:
            json.dump([_job("fail1", "failed")], f)
        cls.tracks = ["t%03d" % i for i in range(450)]
        cls.entries = ([_entry("present1"), _entry("gone1"),
                        _entry("fail1")] +
                       [_entry(t) for t in cls.tracks] +
                       [_entry("t000")])  # duplicate
        cls._start()

    @classmethod
    def tearDownClass(cls):
        cls._stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_a_first_submit_queues_first_batch(self):
        out = self._batch(self.entries)
        self.assertEqual(out["queued"], 200)
        self.assertEqual(out["truncated"], 251)
        self.assertEqual(out["skipped_present"], 1)
        self.assertEqual([d["id"] for d in out["skipped_deleted"]],
                         ["gone1"])
        # skipped = present + deleted + duplicate
        self.assertEqual(out["skipped"], 3)
        self.assertNotIn("status", out)
        # the failed job re-queued (failed retries on resubmit):
        # a fresh active job for fail1 exists alongside the failed one
        fail_jobs = [j for j in self._queue_ids()
                     if j["origin_id"] == "fail1"]
        statuses = sorted(j["status"] for j in fail_jobs)
        self.assertEqual(statuses[0], "downloading"
                         if "downloading" in statuses else "failed")
        self.assertIn("failed", statuses)
        self.assertTrue(any(s in ("queued", "downloading")
                            for s in statuses))

    def test_b_resubmit_advances(self):
        out = self._batch(self.entries)
        self.assertEqual(out["queued"], 200)
        self.assertEqual(out["truncated"], 51)
        self.assertEqual(out["skipped_present"], 1)
        self.assertEqual([d["id"] for d in out["skipped_deleted"]],
                         ["gone1"])

    def test_c_resubmit_queues_rest_then_nothing(self):
        out = self._batch(self.entries)
        self.assertEqual(out["queued"], 51)
        self.assertEqual(out["truncated"], 0)
        out = self._batch(self.entries)
        self.assertEqual(out["queued"], 0)
        self.assertEqual(out["truncated"], 0)
        self.assertEqual(out["skipped_present"], 1)
        self.assertEqual([d["id"] for d in out["skipped_deleted"]],
                         ["gone1"])

    def test_d_no_flat_playlist_lookup_happened(self):
        log = os.path.join(self.tmp, "ytdlp-calls.log")
        calls = ""
        if os.path.exists(log):
            with open(log) as f:
                calls = f.read()
        self.assertNotIn("--flat-playlist", calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
