#!/usr/bin/env python3
"""download-ledger + playlist-paging tests for retention-pond 1.2.0.

Covers the Dec 11, 2026 design: a persistent download ledger
(ledger.json) with backfill inference, delete purging history and
leaving a tombstone, playlist submissions filtering
present/queued/deleted BEFORE the 200 batch cap so resubmitting
pages through, and explicit single-track submissions bypassing the
tombstone skip (the redownload click) with the tombstone flipping
back only on download completion.

Two layers, like the rest of the suite:
- unit tests import app.py directly (backfill, _plan_enqueue,
  record_download) with synthetic in-memory state;
- HTTP tests start the real app.py in a temp dir with test-only
  credentials and a stub yt-dlp (flat-playlist answers come from a
  file the test rewrites; downloads either fail fast or sleep, per
  a mode file). No network is touched, and no successful download
  runs: the test python has no mutagen, so download completion is
  covered at the record_download helper process_job calls, and the
  failure path (tombstone stands) is covered end to end.

Run:  python3 tests/test_ledger_playlist.py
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


def _lib_entry(origin_id, title=None, artist="Test Artist"):
    return {
        "id": "yt:" + origin_id, "title": title or ("Title " + origin_id),
        "artist": artist, "album": "", "duration": 60,
        "audio_url": "https://audio.casuconsulto.click/youtube/" +
                     "Test%%20Artist%%20-%%20Title%%20%%5B%s%%5D.mp3"
                     % origin_id,
        "cover_url": None,
        "added_at": "2026-12-09T00:00:00Z",
        "origin_url": "https://www.youtube.com/watch?v=" + origin_id,
        "source": "youtube", "lyrics": "", "synced_lyrics": "",
    }


def _job(origin_id, status, finished_at="2026-12-09T01:00:00Z"):
    return {
        "job_id": "job-" + origin_id, "source": "youtube",
        "origin_id": origin_id, "title": "Title " + origin_id,
        "origin_url": "https://www.youtube.com/watch?v=" + origin_id,
        "album": "", "status": status,
        "error": "boom" if status == "failed" else None,
        "added_at": "2026-12-09T00:30:00Z",
        "finished_at": finished_at, "tag_source": None,
    }


# ---------------------------------------------------------------- unit
class LedgerUnitTest(unittest.TestCase):
    def setUp(self):
        self._saved = (app.queue, app.library, app.history, app.ledger,
                       app.PLAYLIST_BATCH_CAP)
        app.queue, app.library, app.history, app.ledger = [], [], [], []

    def tearDown(self):
        (app.queue, app.library, app.history, app.ledger,
         app.PLAYLIST_BATCH_CAP) = self._saved

    def _ledger_by_id(self):
        return {e["id"]: e for e in app.ledger}

    def test_backfill_inference(self):
        app.library = [_lib_entry("present1"), _lib_entry("both1")]
        app.history = [_job("gone1", "done"), _job("both1", "done"),
                       _job("failed1", "failed")]
        app.queue = [_job("queuedone1", "done"),
                     _job("stillfailed1", "failed")]
        changed = app._backfill_ledger_locked()
        self.assertTrue(changed)
        by_id = self._ledger_by_id()
        # in library: present, downloaded_at from added_at
        self.assertEqual(by_id["yt:present1"]["state"], "present")
        self.assertEqual(by_id["yt:present1"]["downloaded_at"],
                         "2026-12-09T00:00:00Z")
        self.assertIsNone(by_id["yt:present1"]["deleted_at"])
        self.assertTrue(by_id["yt:present1"]["inferred"])
        self.assertEqual(by_id["yt:present1"]["artist"], "Test Artist")
        # done + in library: present, not deleted
        self.assertEqual(by_id["yt:both1"]["state"], "present")
        # history-only done: inferred deleted, deleted_at is the
        # backfill moment (unknown actual time), inferred says so
        self.assertEqual(by_id["yt:gone1"]["state"], "deleted")
        self.assertIsNotNone(by_id["yt:gone1"]["deleted_at"])
        self.assertEqual(by_id["yt:gone1"]["downloaded_at"],
                         "2026-12-09T01:00:00Z")
        self.assertTrue(by_id["yt:gone1"]["inferred"])
        # done still in queue, not in library: inferred deleted too
        self.assertEqual(by_id["yt:queuedone1"]["state"], "deleted")
        # failed jobs are never ledgered as handled
        self.assertNotIn("yt:failed1", by_id)
        self.assertNotIn("yt:stillfailed1", by_id)

    def test_backfill_idempotent_and_tombstone_not_resurrected(self):
        app.library = [_lib_entry("present1")]
        app.history = [_job("gone1", "done")]
        self.assertTrue(app._backfill_ledger_locked())
        snapshot = json.loads(json.dumps(app.ledger))
        # second run adds nothing and changes nothing
        self.assertFalse(app._backfill_ledger_locked())
        self.assertEqual(app.ledger, snapshot)
        # a restart after the tombstone exists, with the history
        # row still around, must not flip it back to present
        self.assertEqual(self._ledger_by_id()["yt:gone1"]["state"],
                         "deleted")
        # an existing entry is never modified by backfill, even if
        # the track is (back) in the library: precedence at
        # enqueue time resolves the disagreement, not backfill
        app.library.append(_lib_entry("gone1"))
        self.assertFalse(app._backfill_ledger_locked())
        self.assertEqual(self._ledger_by_id()["yt:gone1"]["state"],
                         "deleted")

    def test_record_download_creates_and_flips_tombstone(self):
        tmp = tempfile.mkdtemp(prefix="retention-pond-ledger-unit-")
        old = app.LEDGER_FILE
        app.LEDGER_FILE = os.path.join(tmp, "ledger.json")
        try:
            app.record_download(_lib_entry("new1"))
            entry = self._ledger_by_id()["yt:new1"]
            self.assertEqual(entry["state"], "present")
            self.assertIsNone(entry["deleted_at"])
            self.assertFalse(entry["inferred"])
            self.assertEqual(entry["origin_id"], "new1")
            self.assertEqual(entry["source"], "youtube")
            # tombstone it, then a completed redownload flips it
            entry["state"] = "deleted"
            entry["deleted_at"] = "2026-12-10T00:00:00Z"
            entry["inferred"] = True
            again = _lib_entry("new1")
            again["added_at"] = "2026-12-11T00:00:00Z"
            app.record_download(again)
            entry = self._ledger_by_id()["yt:new1"]
            self.assertEqual(entry["state"], "present")
            self.assertIsNone(entry["deleted_at"])
            self.assertEqual(entry["downloaded_at"],
                             "2026-12-11T00:00:00Z")
            self.assertFalse(entry["inferred"])
            # and it persisted to ledger.json
            with open(app.LEDGER_FILE) as f:
                self.assertEqual(json.load(f), app.ledger)
        finally:
            app.LEDGER_FILE = old
            shutil.rmtree(tmp, ignore_errors=True)

    def test_plan_filter_before_cap(self):
        app.PLAYLIST_BATCH_CAP = 3
        entries = [{"id": i, "title": "T" + i, "url": "u/" + i}
                   for i in ("present1", "gone1", "a", "b", "c", "d")]
        deleted = {("youtube", "gone1"): {
            "title": "Gone Title", "origin_url": "https://x/gone1"}}
        to_queue, counts = app._plan_enqueue(
            entries, "youtube", {("youtube", "present1")}, set(),
            set(), deleted, explicit=False)
        # present + deleted filtered first, cap counts only new:
        # a, b, c queue; d is truncated, not skipped
        self.assertEqual([e["id"] for e in to_queue], ["a", "b", "c"])
        self.assertEqual(counts["queued"], 3)
        self.assertEqual(counts["truncated"], 1)
        self.assertEqual(counts["skipped"], 2)
        self.assertEqual(counts["skipped_present"], 1)
        self.assertEqual(counts["skipped_deleted"], [{
            "id": "gone1", "title": "Gone Title", "source": "youtube",
            "origin_url": "https://x/gone1"}])

    def test_plan_explicit_single_bypasses_bulk_does_not(self):
        deleted = {("youtube", "gone1"): {"title": "Gone",
                                          "origin_url": "https://x/g"}}
        one = [{"id": "gone1", "title": "Gone", "url": "https://x/g"}]
        to_queue, counts = app._plan_enqueue(
            one, "youtube", set(), set(), set(), deleted, explicit=True)
        self.assertEqual([e["id"] for e in to_queue], ["gone1"])
        self.assertEqual(counts["skipped_deleted"], [])
        # same track, no explicit: filtered
        to_queue, counts = app._plan_enqueue(
            one, "youtube", set(), set(), set(), deleted, explicit=False)
        self.assertEqual(to_queue, [])
        self.assertEqual(len(counts["skipped_deleted"]), 1)
        # explicit on a multi-entry submission is ignored: a bulk
        # submission cannot consent for every track in it
        two = one + [{"id": "a", "title": "A", "url": "u/a"}]
        to_queue, counts = app._plan_enqueue(
            two, "youtube", set(), set(), set(), deleted, explicit=True)
        self.assertEqual([e["id"] for e in to_queue], ["a"])
        self.assertEqual(len(counts["skipped_deleted"]), 1)

    def test_plan_active_seed_and_duplicates(self):
        entries = [{"id": i, "title": "T" + i, "url": "u/" + i}
                   for i in ("active1", "seed1", "a", "a", "present1",
                             "present1")]
        to_queue, counts = app._plan_enqueue(
            entries, "suno", {("suno", "present1")},
            {("suno", "active1")}, {"seed1"}, {}, explicit=False)
        self.assertEqual([e["id"] for e in to_queue], ["a"])
        # seed counts as present; active and duplicates count in
        # skipped only; skipped_present counts unique tracks
        self.assertEqual(counts["skipped_present"], 2)
        self.assertEqual(counts["skipped"], 5)
        self.assertEqual(counts["truncated"], 0)


# ---------------------------------------------------------------- http
class _HttpBase(unittest.TestCase):
    """Real app.py in a temp dir; stub yt-dlp answers flat-playlist
    calls from playlist.jsonl and downloads per the stub-mode file
    ("fail" = exit 1 at once, anything else = sleep, staying in the
    downloading state so queued tracks stay active)."""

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
    def _setup_tmp(cls):
        cls.tmp = tempfile.mkdtemp(prefix="retention-pond-ledger-test-")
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
        os.makedirs(os.path.join(cls.audio, "youtube"), exist_ok=True)
        venv_bin = os.path.join(cls.tmp, "venv", "bin")
        os.makedirs(venv_bin, exist_ok=True)
        stub = os.path.join(venv_bin, "yt-dlp")
        with open(stub, "w") as f:
            f.write(
                "#!/bin/sh\n"
                "for a in \"$@\"; do\n"
                "  if [ \"$a\" = \"--flat-playlist\" ]; then\n"
                "    cat \"%s/playlist.jsonl\"; exit 0\n"
                "  fi\n"
                "done\n"
                "mode=$(cat \"%s/stub-mode\" 2>/dev/null)\n"
                "if [ \"$mode\" = \"fail\" ]; then\n"
                "  echo \"ERROR: synthetic failure\" >&2; exit 1\n"
                "fi\n"
                "sleep 60; exit 0\n" % (cls.tmp, cls.tmp))
        os.chmod(stub, 0o755)
        with open(os.path.join(cls.tmp, "playlist.jsonl"), "w") as f:
            f.write("")
        with open(os.path.join(cls.tmp, "stub-mode"), "w") as f:
            f.write("fail")

    @classmethod
    def _post_raw(cls, path, obj, cookie=None):
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        req = urllib.request.Request(
            cls.base + path, data=json.dumps(obj).encode(),
            headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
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

    def _ledger(self):
        with open(os.path.join(self.tmp, "ledger.json")) as f:
            return {e["id"]: e for e in json.load(f)}

    def _wait_job(self, origin_id, status, timeout=60):
        # 60s, not 25: since 1.4.0 an ordinary failure requeues until
        # attempt 3, and each attempt is separated by the delegate
        # pacing cooldown (5s + up to 5s jitter) plus the worker's
        # own 5s rate-limit sleep, so reaching `failed` legitimately
        # takes longer than the old single-attempt wait allowed.
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, jobs = self._get("/api/queue")
            for j in jobs:
                if j.get("origin_id") == origin_id and \
                        j.get("status") == status:
                    return j
            time.sleep(0.2)
        self.fail("job %s never reached %s" % (origin_id, status))

    def _set_playlist(self, origin_ids):
        with open(os.path.join(self.tmp, "playlist.jsonl"), "w") as f:
            for oid in origin_ids:
                f.write(json.dumps({
                    "id": oid, "title": "Title " + oid,
                    "webpage_url":
                        "https://www.youtube.com/watch?v=" + oid}) + "\n")

    def _submit_playlist(self, **extra):
        body = {"source": "youtube",
                "playlist_url":
                    "https://www.youtube.com/playlist?list=TEST"}
        body.update(extra)
        status, out = self._post("/api/enqueue", body)
        self.assertEqual(status, 200, out)
        return out


class LedgerHttpTest(_HttpBase):
    @classmethod
    def setUpClass(cls):
        cls._setup_tmp()
        yt_dir = os.path.join(cls.audio, "youtube")
        for oid in ("present1", "del1"):
            with open(os.path.join(
                    yt_dir, "Test Artist - Title [%s].mp3" % oid),
                    "wb") as f:
                f.write(b"fake mp3")
        with open(os.path.join(cls.tmp, "library.json"), "w") as f:
            json.dump([_lib_entry("present1"), _lib_entry("del1")], f)
        with open(os.path.join(cls.tmp, "history.json"), "w") as f:
            json.dump([_job("del1", "done"), _job("gone1", "done"),
                       _job("present1", "done")], f)
        with open(os.path.join(cls.tmp, "queue.json"), "w") as f:
            json.dump([_job("del1", "done"),
                       _job("fail1", "failed")], f)
        # deliberately no ledger.json: startup backfill must create it
        cls._start()

    @classmethod
    def tearDownClass(cls):
        cls._stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_a_status_reports_1_3_0(self):
        _, out = self._get("/api/status", auth=False)
        self.assertEqual(out.get("version"), "1.5.1")

    def test_b_backfill_on_startup(self):
        by_id = self._ledger()
        self.assertEqual(by_id["yt:present1"]["state"], "present")
        self.assertEqual(by_id["yt:del1"]["state"], "present")
        self.assertEqual(by_id["yt:gone1"]["state"], "deleted")
        self.assertTrue(by_id["yt:gone1"]["inferred"])
        self.assertNotIn("yt:fail1", by_id)

    def test_c_delete_purges_history_and_tombstones(self):
        status, out = self._post("/api/delete", {"id": "yt:del1"})
        self.assertEqual(status, 200, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["history_purged"], 1)
        self.assertEqual(out["queue_purged"], 1)
        self.assertFalse(os.path.exists(os.path.join(
            self.audio, "youtube", "Test Artist - Title [del1].mp3")))
        _, hist = self._get("/api/history")
        self.assertNotIn("del1", [j["origin_id"] for j in hist])
        _, jobs = self._get("/api/queue")
        self.assertNotIn("del1", [j["origin_id"] for j in jobs
                                  if j["status"] == "done"])
        entry = self._ledger()["yt:del1"]
        self.assertEqual(entry["state"], "deleted")
        self.assertIsNotNone(entry["deleted_at"])
        # deleting again, or deleting a ledger/history-only track,
        # is still 404: delete acts on the library only
        status, _ = self._post("/api/delete", {"id": "yt:del1"})
        self.assertEqual(status, 404)
        status, _ = self._post("/api/delete", {"id": "yt:gone1"})
        self.assertEqual(status, 404)

    def test_d_single_deleted_filtered_without_explicit(self):
        status, out = self._post("/api/enqueue", {
            "source": "youtube", "id": "del1", "title": "Title del1",
            "url": "https://www.youtube.com/watch?v=del1"})
        self.assertEqual(status, 200, out)
        self.assertEqual(out["status"], "deleted")
        self.assertEqual(out["queued"], 0)
        self.assertEqual(out["skipped_deleted"], [{
            "id": "del1", "title": "Title del1", "source": "youtube",
            "origin_url": "https://www.youtube.com/watch?v=del1"}])

    def test_e_explicit_redownload_queues_failure_keeps_tombstone(self):
        status, out = self._post("/api/enqueue", {
            "source": "youtube", "id": "del1", "title": "Title del1",
            "url": "https://www.youtube.com/watch?v=del1",
            "explicit": True})
        self.assertEqual(status, 200, out)
        self.assertEqual(out["status"], "queued")
        self.assertEqual(out["skipped_deleted"], [])
        # stub-mode is "fail": the download fails, and the
        # tombstone must stand -- only completion flips it
        self._wait_job("del1", "failed")
        entry = self._ledger()["yt:del1"]
        self.assertEqual(entry["state"], "deleted")
        self.assertIsNotNone(entry["deleted_at"])

    def test_f_present_single_is_already(self):
        for explicit in (False, True):
            status, out = self._post("/api/enqueue", {
                "source": "youtube", "id": "present1",
                "title": "Title present1", "explicit": explicit})
            self.assertEqual(status, 200, out)
            self.assertEqual(out["status"], "already")
            self.assertEqual(out["skipped_present"], 1)
            self.assertEqual(out["skipped_deleted"], [])

    def test_g_failed_new_download_not_ledgered(self):
        status, out = self._post("/api/enqueue", {
            "source": "youtube", "id": "newfail1",
            "title": "Title newfail1"})
        self.assertEqual(out["status"], "queued")
        self._wait_job("newfail1", "failed")
        self.assertNotIn("yt:newfail1", self._ledger())

    def test_h_restart_backfill_idempotent_tombstone_stands(self):
        before = self._ledger()
        self._stop()
        self._start()
        self.assertEqual(self._ledger(), before)
        # and the tombstone still filters after the restart
        status, out = self._post("/api/enqueue", {
            "source": "youtube", "id": "gone1", "title": "Title gone1"})
        self.assertEqual(out["status"], "deleted")
        self.assertEqual([d["id"] for d in out["skipped_deleted"]],
                         ["gone1"])


class PlaylistPagingTest(_HttpBase):
    """450 new tracks + 1 present + 1 deleted. Downloads sleep in
    the stub, so queued tracks stay active and resubmitting must
    page: 200, then the next 200, then 50, then nothing."""

    @classmethod
    def setUpClass(cls):
        cls._setup_tmp()
        with open(os.path.join(cls.tmp, "stub-mode"), "w") as f:
            f.write("sleep")
        with open(os.path.join(cls.tmp, "library.json"), "w") as f:
            json.dump([_lib_entry("present1")], f)
        with open(os.path.join(cls.tmp, "history.json"), "w") as f:
            json.dump([_job("gone1", "done")], f)
        cls.tracks = ["t%03d" % i for i in range(450)]
        cls._start()

    @classmethod
    def tearDownClass(cls):
        cls._stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_a_first_submit_queues_first_batch(self):
        self._set_playlist(["present1", "gone1"] + self.tracks)
        out = self._submit_playlist()
        self.assertEqual(out["queued"], 200)
        self.assertEqual(out["truncated"], 250)
        self.assertEqual(out["skipped_present"], 1)
        self.assertEqual([d["id"] for d in out["skipped_deleted"]],
                         ["gone1"])
        # skipped = present + deleted only; truncated is separate
        self.assertEqual(out["skipped"], 2)

    def test_b_resubmit_advances_to_next_batch(self):
        out = self._submit_playlist()
        self.assertEqual(out["queued"], 200)
        self.assertEqual(out["truncated"], 50)
        self.assertEqual(out["skipped_present"], 1)
        self.assertEqual([d["id"] for d in out["skipped_deleted"]],
                         ["gone1"])
        # skipped = 200 already-queued + present + deleted
        self.assertEqual(out["skipped"], 202)

    def test_c_resubmit_queues_the_rest_then_nothing(self):
        out = self._submit_playlist()
        self.assertEqual(out["queued"], 50)
        self.assertEqual(out["truncated"], 0)
        out = self._submit_playlist()
        self.assertEqual(out["queued"], 0)
        self.assertEqual(out["truncated"], 0)
        self.assertEqual(out["skipped"], 452)
        self.assertEqual(out["skipped_present"], 1)
        self.assertEqual([d["id"] for d in out["skipped_deleted"]],
                         ["gone1"])

    def test_d_explicit_ignored_for_playlist_honoured_for_one(self):
        # explicit + a real playlist: still filtered
        self._set_playlist(["gone1", "t000"])
        out = self._submit_playlist(explicit=True)
        self.assertEqual(out["queued"], 0)
        self.assertEqual([d["id"] for d in out["skipped_deleted"]],
                         ["gone1"])
        # a pasted link expanding to exactly one track, with
        # explicit: that is a deliberate pick, it queues
        self._set_playlist(["gone1"])
        out = self._submit_playlist(explicit=True)
        self.assertEqual(out["queued"], 1)
        self.assertEqual(out["skipped_deleted"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
