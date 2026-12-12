#!/usr/bin/env python3
"""delegate protocol contract tests (retention-pond 1.4.0).

Spec: retention-pond-playlists/delegate-vs-p2p-sketch.md §3.
In-process http server on an ephemeral port, temp state dirs, a
real ffmpeg-generated mp3 for artifact upload/ffprobe. No network
beyond loopback.

Run:  python3 tests/test_delegates.py
"""
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import app

OP = "operator-test-token"
WALL_ERROR = ("download failed: ERROR: [youtube] x: Requested format "
              "is not available | WARNING: Unable to download API "
              "page: HTTP Error 403: Forbidden")


class DelegateContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pond-delegate-test-")
        cls.mp3 = os.path.join(cls.tmp, "tone.mp3")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
             "sine=frequency=440:duration=2", "-codec:a",
             "libmp3lame", "-b:a", "192k", cls.mp3], check=True)
        with open(cls.mp3, "rb") as f:
            cls.mp3_bytes = f.read()
        cls.mp3_sha = hashlib.sha256(cls.mp3_bytes).hexdigest()
        # point every state path at the temp dir
        app.QUEUE_FILE = os.path.join(cls.tmp, "queue.json")
        app.LIBRARY_FILE = os.path.join(cls.tmp, "library.json")
        app.HISTORY_FILE = os.path.join(cls.tmp, "history.json")
        app.LEDGER_FILE = os.path.join(cls.tmp, "ledger.json")
        app.DELEGATES_FILE = os.path.join(cls.tmp, "delegates.json")
        app.STAGED_DIR = os.path.join(cls.tmp, "staged")
        app.TMP_DIR = os.path.join(cls.tmp, "tmp")
        app.AUDIO_ROOT = os.path.join(cls.tmp, "audio")
        app.YT_DIR = os.path.join(app.AUDIO_ROOT, "youtube")
        app.SC_DIR = os.path.join(app.AUDIO_ROOT, "soundcloud")
        app.SUNO_DIR = os.path.join(app.AUDIO_ROOT, "suno-added")
        for d in (app.STAGED_DIR, app.YT_DIR, app.SC_DIR,
                  app.SUNO_DIR):
            os.makedirs(d, exist_ok=True)
        app.POND_MACHINE_TOKEN = OP
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever,
                         daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        with app.state_lock:
            app.queue = []
            app.library = []
            app.history = []
            app.ledger = []
            app.delegates = []
            app._yt_breaker.update(streak=0, open_until=0.0,
                                   pause=app.YT_WALL_PAUSE_START,
                                   probing=False)
            app.ZERO_SOURCES = list(app.KNOWN_SOURCES)
            app._zero_youtube_probe.update(granted=False,
                                           consumed=False)
        for name in os.listdir(app.STAGED_DIR):
            os.unlink(os.path.join(app.STAGED_DIR, name))
        for d in (app.YT_DIR, app.SC_DIR):
            for name in os.listdir(d):
                os.unlink(os.path.join(d, name))

    # -- helpers ------------------------------------------------------
    def req(self, method, path, token=None, body=None, headers=None,
            raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=10)
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = "Bearer " + token
        payload = raw
        if body is not None:
            payload = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        try:
            parsed = json.loads(data.decode() or "{}")
        except Exception:
            parsed = {}
        return resp.status, parsed

    def make_delegate(self, name="cloudzy", **kw):
        body = {"name": name}
        body.update(kw)
        status, data = self.req("POST", "/api/delegates", token=OP,
                                body=body)
        self.assertEqual(status, 201, data)
        return data["delegate_id"], data["token"]

    def add_job(self, origin_id="vid1", source="youtube", title="t"):
        job = {"job_id": "job-%s" % origin_id, "source": source,
               "origin_id": origin_id, "title": title,
               "origin_url": app._default_origin_url(source, origin_id),
               "album": "", "status": "queued", "error": None,
               "attempt": 0, "added_at": app.now_iso(),
               "finished_at": None, "tag_source": None}
        with app.state_lock:
            app.queue.append(job)
        return job

    def claim(self, token, max_jobs=2):
        status, data = self.req("POST", "/api/delegate/claim",
                                token=token, body={"max_jobs": max_jobs})
        self.assertEqual(status, 200, data)
        return data["leases"]

    def clear_pacing(self):
        with app.state_lock:
            for d in app.delegates:
                for entry in (d.get("wall") or {}).values():
                    entry["next_claim_at"] = 0.0

    def wall_fail(self, token, lease):
        status, data = self.req(
            "POST", "/api/delegate/jobs/%s/fail" % lease["job_id"],
            token=token, body={"lease_id": lease["lease_id"],
                               "error": WALL_ERROR,
                               "wall_signature": True})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["disposition"], "requeued")
        return data

    def upload(self, token, lease, sha=None, raw=None):
        return self.req(
            "PUT", "/api/delegate/jobs/%s/artifact" % lease["job_id"],
            token=token, raw=self.mp3_bytes if raw is None else raw,
            headers={"X-Lease-Id": lease["lease_id"],
                     "X-Artifact-Sha256": sha or self.mp3_sha,
                     "Content-Type": "audio/mpeg"})

    def complete(self, token, lease, **meta):
        metadata = {"title": "song", "artist": "artist", "album": "",
                    "duration": 2, "lyrics": "", "synced_lyrics": ""}
        metadata.update(meta)
        return self.req(
            "POST", "/api/delegate/jobs/%s/complete" % lease["job_id"],
            token=token,
            body={"lease_id": lease["lease_id"],
                  "sha256": self.mp3_sha, "metadata": metadata,
                  "cover": None})

    # -- operator management + scope ----------------------------------
    def test_create_shows_token_once_hash_stored(self):
        status, _ = self.req("POST", "/api/delegates",
                             body={"name": "x"})
        self.assertEqual(status, 401)
        delegate_id, token = self.make_delegate()
        with app.state_lock:
            record = app._delegate_by_id_locked(delegate_id)
            self.assertNotEqual(record["token_hash"], token)
            self.assertEqual(
                record["token_hash"],
                hashlib.sha256(token.encode()).hexdigest())
        status, data = self.req("GET", "/api/delegates", token=OP)
        self.assertEqual(status, 200)
        self.assertTrue(all("token_hash" not in d
                            for d in data["delegates"]))
        status, _ = self.req("POST", "/api/delegates", token=OP,
                             body={"name": "cloudzy"})
        self.assertEqual(status, 409)

    def test_delegate_token_rejected_on_operator_surfaces(self):
        _, token = self.make_delegate()
        for method, path, body in (
                ("POST", "/api/enqueue", {"source": "youtube",
                                          "id": "x"}),
                ("POST", "/api/delete", {"id": "yt:x"}),
                ("POST", "/api/retry", {"job_id": "x"}),
                ("POST", "/api/cancel", {"job_id": "x"}),
                ("POST", "/api/clear-done", {}),
                ("POST", "/api/delegates", {"name": "evil"}),
                ("GET", "/api/library.json", None),
                ("GET", "/api/queue", None),
                ("GET", "/api/history", None),
                ("GET", "/api/status", None),
                ("GET", "/api/delegates", None),
                ("DELETE", "/api/delegates/dlg_zero", None),
                ("PATCH", "/api/delegates/dlg_zero", None)):
            status, _ = self.req(method, path, token=token, body=body)
            self.assertEqual(status, 401, (method, path))

    # -- operator PATCH concurrency (1.5.4) -------------------------
    def test_patch_delegate_concurrency_validation(self):
        delegate_id, _ = self.make_delegate(concurrency=1)
        # auth identical to create/revoke
        status, _ = self.req("PATCH", "/api/delegates/" + delegate_id,
                             body={"concurrency": 3})
        self.assertEqual(status, 401)
        status, data = self.req("PATCH", "/api/delegates/" + delegate_id,
                                token=OP, body={"concurrency": 3})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["concurrency"], 3)
        with app.state_lock:
            self.assertEqual(
                app._delegate_by_id_locked(delegate_id)["concurrency"], 3)
        for bad in ({"concurrency": 0}, {"concurrency": 9},
                    {"concurrency": "3"}, {"concurrency": True},
                    {"concurrency": 3, "sources": ["youtube"]}, {}):
            status, _ = self.req("PATCH", "/api/delegates/" + delegate_id,
                                 token=OP, body=bad)
            self.assertEqual(status, 400, bad)
        status, _ = self.req("PATCH", "/api/delegates/dlg_nope",
                             token=OP, body={"concurrency": 3})
        self.assertEqual(status, 404)
        status, _ = self.req("PATCH", "/api/delegates/dlg_zero",
                             token=OP, body={"concurrency": 3})
        self.assertEqual(status, 400)
        status, _ = self.req("DELETE", "/api/delegates/" + delegate_id,
                             token=OP)
        self.assertEqual(status, 200)
        status, _ = self.req("PATCH", "/api/delegates/" + delegate_id,
                             token=OP, body={"concurrency": 3})
        self.assertEqual(status, 409)

    def test_grant_three_claims_three_youtube(self):
        _, token = self.make_delegate(concurrency=3)
        for i in range(5):
            self.add_job("vid%d" % i)
        leases = self.claim(token, max_jobs=8)
        self.assertEqual(len(leases), 3)
        self.assertTrue(all(l["source"] == "youtube" for l in leases))

    def test_grant_one_and_default_two_claim_caps(self):
        _, token_one = self.make_delegate("one", concurrency=1)
        _, token_default = self.make_delegate("default")
        for i in range(6):
            self.add_job("vid%d" % i)
        self.assertEqual(len(self.claim(token_one, max_jobs=8)), 1)
        self.assertEqual(len(self.claim(token_default, max_jobs=8)), 2)

    def test_patch_raise_then_claim_three(self):
        delegate_id, token = self.make_delegate(concurrency=1)
        for i in range(4):
            self.add_job("vid%d" % i)
        self.assertEqual(len(self.claim(token, max_jobs=8)), 1)
        status, _ = self.req("PATCH", "/api/delegates/" + delegate_id,
                             token=OP, body={"concurrency": 3})
        self.assertEqual(status, 200)
        # hello with matching env does not narrow the raised ceiling
        status, _ = self.req("POST", "/api/delegate/hello", token=token,
                             body={"version": "1.3.0",
                                   "sources": ["youtube"],
                                   "concurrency": 3, "hostname": "vm"})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.claim(token, max_jobs=8)), 2)

    def test_hello_version_floor_and_heartbeat_wall(self):
        _, token = self.make_delegate()
        status, data = self.req("POST", "/api/delegate/hello",
                                token=token,
                                body={"version": "0.9.0",
                                      "sources": ["youtube"],
                                      "concurrency": 1,
                                      "hostname": "cloudzy"})
        self.assertEqual(status, 426)
        self.assertEqual(data["min_delegate_version"], "1.0.0")
        status, data = self.req("POST", "/api/delegate/hello",
                                token=token,
                                body={"version": "1.0.0",
                                      "sources": ["youtube",
                                                  "soundcloud"],
                                      "concurrency": 1,
                                      "hostname": "cloudzy"})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["lease_secs"], 600)
        self.assertEqual(data["heartbeat_secs"], 30)
        # delegate reports youtube walled: claim must skip youtube
        self.add_job("vid1", "youtube")
        self.add_job("sc1", "soundcloud")
        cooldown = app._iso_from_epoch(time.time() + 1800)
        status, _ = self.req(
            "POST", "/api/delegate/heartbeat", token=token,
            body={"load": 0, "disk_free_bytes": 123,
                  "wall": {"youtube": {"state": "walled", "streak": 5,
                                       "cooldown_until": cooldown}}})
        self.assertEqual(status, 200)
        leases = self.claim(token)
        self.assertEqual([l["source"] for l in leases], ["soundcloud"])

    # -- claim / lease --------------------------------------------------
    def test_claim_lease_renew_expiry(self):
        _, token_a = self.make_delegate("a")
        _, token_b = self.make_delegate("b")
        self.add_job("vid1")
        leases = self.claim(token_a)
        self.assertEqual(len(leases), 1)
        lease = leases[0]
        self.assertEqual(lease["attempt"], 1)
        self.assertEqual(lease["origin_id"], "vid1")
        # claimed job is not claimable by another delegate
        self.assertEqual(self.claim(token_b), [])
        # renew by holder works, by other delegate does not
        status, data = self.req("POST", "/api/delegate/lease/renew",
                                token=token_b,
                                body={"lease_id": lease["lease_id"]})
        self.assertEqual(status, 404)
        status, data = self.req("POST", "/api/delegate/lease/renew",
                                token=token_a,
                                body={"lease_id": lease["lease_id"]})
        self.assertEqual(status, 200, data)
        # lease expiry returns job to queue, attempt unchanged
        with app.state_lock:
            for j in app.queue:
                j["lease_expires_at"] = time.time() - 1
        leases_b = self.claim(token_b)
        self.assertEqual(len(leases_b), 1)
        self.assertEqual(leases_b[0]["attempt"], 1)
        # stale holder can no longer upload
        status, _ = self.upload(token_a, lease)
        self.assertEqual(status, 403)

    def test_pacing_caps_and_cooldown(self):
        _, token = self.make_delegate(concurrency=1)
        self.add_job("vid1")
        self.add_job("vid2")
        leases = self.claim(token, max_jobs=2)
        self.assertEqual(len(leases), 1)      # concurrency cap wins
        # ordinary fail -> pacing cooldown blocks immediate reclaim
        status, data = self.req(
            "POST", "/api/delegate/jobs/%s/fail" % leases[0]["job_id"],
            token=token, body={"lease_id": leases[0]["lease_id"],
                               "error": "private video",
                               "wall_signature": False})
        self.assertEqual(data["disposition"], "requeued")
        self.assertEqual(self.claim(token), [])
        self.clear_pacing()
        self.assertEqual(len(self.claim(token)), 1)

    # -- artifact upload + complete ------------------------------------
    def test_upload_complete_happy_and_idempotent(self):
        _, token = self.make_delegate()
        _, token_b = self.make_delegate("b")
        self.add_job("vid1")
        lease = self.claim(token)[0]
        status, data = self.complete(token, lease)
        self.assertEqual(status, 409)          # upload first
        status, data = self.upload(token, lease)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["sha256"], self.mp3_sha)
        status, data = self.upload(token, lease)   # idempotent re-PUT
        self.assertEqual(status, 200, data)
        status, data = self.complete(token, lease)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["status"], "done")
        self.assertEqual(data["library_id"], "yt:vid1")
        with app.state_lock:
            self.assertEqual(len(app.library), 1)
            entry = app.library[0]
            self.assertEqual(entry["title"], "song")
            ledger = app._ledger_find_locked("youtube", "vid1")
            self.assertEqual(ledger["state"], "present")
            job = app.queue[0]
            self.assertEqual(job["status"], "done")
        self.assertTrue(os.listdir(app.YT_DIR))
        self.assertEqual(os.listdir(app.STAGED_DIR), [])
        # complete retry acks without double-registering
        status, data = self.complete(token, lease)
        self.assertEqual(data["status"], "done")
        with app.state_lock:
            self.assertEqual(len(app.library), 1)
        # another delegate completing the same job: already_done
        status, data = self.req(
            "POST", "/api/delegate/jobs/%s/complete" % lease["job_id"],
            token=token_b,
            body={"lease_id": "whatever", "sha256": "0" * 64,
                  "metadata": {}, "cover": None})
        self.assertEqual(data["status"], "already_done")

    def test_upload_rejections(self):
        _, token = self.make_delegate()
        self.add_job("vid1")
        lease = self.claim(token)[0]
        status, _ = self.upload(token, lease, sha="0" * 64)
        self.assertEqual(status, 422)          # sha mismatch
        garbage = b"not audio at all" * 100
        status, _ = self.upload(
            token, lease, raw=garbage,
            sha=hashlib.sha256(garbage).hexdigest())
        self.assertEqual(status, 422)          # ffprobe rejects
        # oversize: declared content-length over cap, rejected
        # before the body is read (raw socket, body never sent)
        sock = socket.create_connection(("127.0.0.1", self.port),
                                        timeout=10)
        sock.sendall((
            "PUT /api/delegate/jobs/%s/artifact HTTP/1.1\r\n"
            "Host: x\r\nAuthorization: Bearer %s\r\n"
            "X-Lease-Id: %s\r\nX-Artifact-Sha256: %s\r\n"
            "Content-Length: %d\r\n\r\n" % (
                lease["job_id"], token, lease["lease_id"],
                self.mp3_sha, app.ARTIFACT_MAX_BYTES + 1)).encode())
        response = sock.recv(4096).decode(errors="replace")
        sock.close()
        self.assertIn("413", response.splitlines()[0])
        # job still leased and completable after rejections
        status, _ = self.upload(token, lease)
        self.assertEqual(status, 200)
        # metadata duration wildly off ffprobe -> 422
        status, _ = self.complete(token, lease, duration=9999)
        self.assertEqual(status, 422)
        # traversal-flavoured metadata stays inside the audio dir
        status, data = self.complete(token, lease,
                                     title="../../etc/passwd",
                                     artist="../evil")
        self.assertEqual(status, 200, data)
        for name in os.listdir(app.YT_DIR):
            self.assertNotIn("/", name)
            self.assertTrue(name.endswith("[vid1].mp3"))

    def test_cover_validation(self):
        _, token = self.make_delegate()
        self.add_job("vid1")
        lease = self.claim(token)[0]
        self.upload(token, lease)
        import base64
        bad = base64.b64encode(b"not a jpeg").decode()
        status, _ = self.req(
            "POST", "/api/delegate/jobs/%s/complete" % lease["job_id"],
            token=token,
            body={"lease_id": lease["lease_id"],
                  "sha256": self.mp3_sha,
                  "metadata": {"title": "s", "artist": "a",
                               "duration": 2},
                  "cover": {"sha256": hashlib.sha256(
                      b"not a jpeg").hexdigest(),
                      "bytes_base64": bad}})
        self.assertEqual(status, 422)
        jpeg = b"\xff\xd8\xff\xe0" + b"\x00" * 100 + b"\xff\xd9"
        status, data = self.req(
            "POST", "/api/delegate/jobs/%s/complete" % lease["job_id"],
            token=token,
            body={"lease_id": lease["lease_id"],
                  "sha256": self.mp3_sha,
                  "metadata": {"title": "s", "artist": "a",
                               "duration": 2},
                  "cover": {"sha256": hashlib.sha256(
                      jpeg).hexdigest(),
                      "bytes_base64": base64.b64encode(
                          jpeg).decode()}})
        self.assertEqual(status, 200, data)
        with app.state_lock:
            self.assertTrue(app.library[0]["cover_url"]
                            .endswith(".jpg"))

    def test_tombstone_newer_than_claim_wins(self):
        _, token = self.make_delegate()
        self.add_job("vid1")
        lease = self.claim(token)[0]
        with app.state_lock:
            app._ledger_upsert_locked(
                "youtube", "vid1", title="song",
                deleted_at=app._iso_from_epoch(time.time() + 60),
                state="deleted")
        self.upload(token, lease)
        status, data = self.complete(token, lease)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["discarded"], "tombstoned")
        with app.state_lock:
            self.assertEqual(app.library, [])
            self.assertEqual(
                app._ledger_find_locked("youtube", "vid1")["state"],
                "deleted")
        self.assertEqual(os.listdir(app.STAGED_DIR), [])
        self.assertEqual(os.listdir(app.YT_DIR), [])

    def test_tombstone_older_than_claim_registers(self):
        # explicit redownload claimed after the delete: registers and
        # flips the tombstone back to present on completion.
        _, token = self.make_delegate()
        with app.state_lock:
            app._ledger_upsert_locked(
                "youtube", "vid1", title="song",
                deleted_at=app._iso_from_epoch(time.time() - 3600),
                state="deleted")
        self.add_job("vid1")
        lease = self.claim(token)[0]
        self.upload(token, lease)
        status, data = self.complete(token, lease)
        self.assertEqual(data["status"], "done")
        self.assertNotIn("discarded", data)
        with app.state_lock:
            self.assertEqual(
                app._ledger_find_locked("youtube", "vid1")["state"],
                "present")

    # -- failure semantics ----------------------------------------------
    def test_wall_fail_requeues_without_attempt_and_trips_breaker(self):
        _, token = self.make_delegate()
        for i in range(app.YT_WALL_THRESHOLD):
            self.add_job("vid%d" % i)
        self.add_job("sc1", "soundcloud")
        for i in range(app.YT_WALL_THRESHOLD):
            self.clear_pacing()
            lease = self.claim(token, max_jobs=1)[0]
            status, data = self.req(
                "POST", "/api/delegate/jobs/%s/fail" % lease["job_id"],
                token=token,
                body={"lease_id": lease["lease_id"],
                      "error": WALL_ERROR, "wall_signature": True})
            self.assertEqual(data["disposition"], "requeued")
            with app.state_lock:
                job = [j for j in app.queue
                       if j["job_id"] == lease["job_id"]][0]
                self.assertEqual(job["status"], "queued")
                self.assertEqual(job.get("attempt") or 0, 0)
        # breaker open: youtube not offered, soundcloud still flows
        self.clear_pacing()
        leases = self.claim(token, max_jobs=2)
        self.assertEqual([l["source"] for l in leases], ["soundcloud"])
        status, data = self.req("GET", "/api/status")
        wall = {d["name"]: d for d in data["delegates"]}
        self.assertEqual(wall["cloudzy"]["wall"]["youtube"]["state"],
                         "walled")
        self.assertIsNotNone(
            wall["cloudzy"]["wall"]["youtube"]["cooldown_until"])

    def test_wall_exclusion_lone_suspect_cannot_tight_loop(self):
        # 1.4.1: the delegate that just wall-failed a job cannot
        # re-claim that same job after the pacing cooldown -- the
        # cloudzy 5x-in-56s loop. other jobs still flow to it, and
        # the exclusion expires (a lone delegate is not starved).
        delegate_id, token = self.make_delegate()
        self.add_job("vid1")
        lease = self.claim(token, max_jobs=1)[0]
        self.wall_fail(token, lease)
        with app.state_lock:
            job = app.queue[0]
            self.assertEqual(job["wall_excluded_delegate_id"],
                             delegate_id)
            self.assertGreater(job["wall_excluded_until"],
                               time.time())
        self.clear_pacing()
        self.assertEqual(self.claim(token, max_jobs=1), [])
        self.clear_pacing()
        self.assertEqual(self.claim(token, max_jobs=1), [])
        # suspect delegate still gets OTHER work, skipping vid1
        self.add_job("vid2")
        leases = self.claim(token, max_jobs=1)
        self.assertEqual([l["origin_id"] for l in leases], ["vid2"])
        # exclusion expiry: the lone delegate may take vid1 again
        with app.state_lock:
            for j in app.queue:
                if j["origin_id"] == "vid1":
                    j["wall_excluded_until"] = time.time() - 1
        self.clear_pacing()
        leases = self.claim(token, max_jobs=1)
        self.assertEqual([l["origin_id"] for l in leases], ["vid1"])
        with app.state_lock:
            job = [j for j in app.queue
                   if j["origin_id"] == "vid1"][0]
            self.assertNotIn("wall_excluded_delegate_id", job)

    def test_wall_exclusion_second_delegate_claims_immediately(self):
        _, token_a = self.make_delegate("a")
        _, token_b = self.make_delegate("b")
        self.add_job("vid1")
        lease = self.claim(token_a, max_jobs=1)[0]
        self.wall_fail(token_a, lease)
        # no pacing games for b: the job is claimable right now
        leases = self.claim(token_b, max_jobs=1)
        self.assertEqual([l["origin_id"] for l in leases], ["vid1"])
        with app.state_lock:
            self.assertNotIn("wall_excluded_delegate_id",
                             app.queue[0])

    def test_wall_exclusion_half_open_probe_overrides(self):
        # exclusion extends to the breaker pause when the failure
        # trips it; during the pause no claim, after it the probe
        # may claim the very job it is excluded from, exactly once.
        delegate_id, token = self.make_delegate()
        self.add_job("vid1")
        lease = self.claim(token, max_jobs=1)[0]
        self.wall_fail(token, lease)
        now = time.time()
        with app.state_lock:
            record = app._delegate_by_id_locked(delegate_id)
            entry = record["wall"]["youtube"]
            entry["streak"] = app.YT_WALL_THRESHOLD
            entry["open_until"] = now + 1800
            entry["next_claim_at"] = 0.0
            # exclusion running past the pause end
            app.queue[0]["wall_excluded_until"] = now + 3600
        self.assertEqual(
            app.claim_jobs(delegate_id, 1, now=now), [])
        leases = app.claim_jobs(delegate_id, 1, now=now + 1801)
        self.assertEqual([l["origin_id"] for l in leases], ["vid1"])
        with app.state_lock:
            entry = app._delegate_by_id_locked(
                delegate_id)["wall"]["youtube"]
            self.assertTrue(entry["probing"])
        # probe in flight: no second youtube claim
        self.add_job("vid2")
        self.assertEqual(
            app.claim_jobs(delegate_id, 1, now=now + 1802), [])

    def test_ordinary_fail_attempt_cap(self):
        _, token = self.make_delegate()
        self.add_job("vid1")
        for expected in ("requeued", "requeued", "failed"):
            self.clear_pacing()
            lease = self.claim(token, max_jobs=1)[0]
            status, data = self.req(
                "POST", "/api/delegate/jobs/%s/fail" % lease["job_id"],
                token=token,
                body={"lease_id": lease["lease_id"],
                      "error": "private video",
                      "wall_signature": False})
            self.assertEqual(data["disposition"], expected)
        with app.state_lock:
            self.assertEqual(app.queue[0]["status"], "failed")
            self.assertEqual(app.queue[0]["attempt"], 3)
        # ui retry resets attempts
        status, _ = self.req("POST", "/api/retry", token=OP,
                             body={"job_id": "job-vid1"})
        self.assertEqual(status, 200)
        with app.state_lock:
            self.assertEqual(app.queue[0]["attempt"], 0)
            self.assertEqual(app.queue[0]["status"], "queued")

    def test_wall_flag_not_trusted_for_youtube(self):
        # delegate claims wall but error has no wall signature:
        # master re-derives and counts it ordinary.
        _, token = self.make_delegate()
        self.add_job("vid1")
        lease = self.claim(token)[0]
        status, data = self.req(
            "POST", "/api/delegate/jobs/%s/fail" % lease["job_id"],
            token=token, body={"lease_id": lease["lease_id"],
                               "error": "private video",
                               "wall_signature": True})
        self.assertEqual(data["disposition"], "requeued")
        with app.state_lock:
            self.assertEqual(app.queue[0]["attempt"], 1)

    def test_age_gate_fail_is_ordinary_even_if_delegate_says_wall(self):
        # old delegate build classifies "sign in to confirm your
        # age" as wall (contains the bot pattern); master
        # re-derivation must correct it: attempt consumed, no
        # breaker streak, no wall exclusion.
        delegate_id, token = self.make_delegate()
        self.add_job("vid1")
        lease = self.claim(token)[0]
        status, data = self.req(
            "POST", "/api/delegate/jobs/%s/fail" % lease["job_id"],
            token=token, body={
                "lease_id": lease["lease_id"],
                "error": "download failed: ERROR: [youtube] vid1: "
                         "Sign in to confirm your age. This video "
                         "may be inappropriate for some users",
                "wall_signature": True})
        self.assertEqual(data["disposition"], "requeued")
        with app.state_lock:
            job = app.queue[0]
            self.assertEqual(job["attempt"], 1)
            self.assertNotIn("wall_excluded_delegate_id", job)
            record = app._delegate_by_id_locked(delegate_id)
            self.assertEqual(
                record["wall"]["youtube"]["streak"], 0)

    # -- revocation / delegate-zero / status -----------------------------
    def test_revoke_stops_claims_inflight_completes(self):
        delegate_id, token = self.make_delegate()
        self.add_job("vid1")
        lease = self.claim(token)[0]
        status, _ = self.req("DELETE",
                             "/api/delegates/" + delegate_id, token=OP)
        self.assertEqual(status, 200)
        status, _ = self.req("POST", "/api/delegate/claim",
                             token=token, body={"max_jobs": 1})
        self.assertEqual(status, 401)
        status, _ = self.req("POST", "/api/delegate/hello",
                             token=token, body={"version": "1.0.0"})
        self.assertEqual(status, 401)
        # in-flight held job can still land its artifact
        status, _ = self.upload(token, lease)
        self.assertEqual(status, 200)
        status, data = self.complete(token, lease)
        self.assertEqual(data["status"], "done")
        # delegate-zero is not revocable
        status, _ = self.req("DELETE", "/api/delegates/dlg_zero",
                             token=OP)
        self.assertEqual(status, 400)

    def test_delegate_zero_same_claim_path_and_breaker(self):
        self.add_job("vid1")
        self.add_job("sc1", "soundcloud")
        leases = app.claim_jobs(app.ZERO_DELEGATE_ID, 2)
        self.assertEqual(len(leases), 2)
        # youtube breaker open: zero gets no youtube, other sources ok
        with app.state_lock:
            app.queue = [j for j in app.queue
                         if j["status"] == "queued"]
            app._yt_breaker.update(streak=app.YT_WALL_THRESHOLD,
                                   open_until=time.time() + 1800,
                                   probing=False)
        self.add_job("vid2")
        self.add_job("sc2", "soundcloud")
        leases = app.claim_jobs(app.ZERO_DELEGATE_ID, 2)
        self.assertEqual([l["source"] for l in leases], ["soundcloud"])
        # success resets the breaker
        app.record_delegate_outcome(app.ZERO_DELEGATE_ID, "youtube",
                                    success=True)
        status = app._yt_breaker_status()
        self.assertFalse(status["open"])
        self.assertEqual(status["wall_streak"], 0)

    # -- one-shot youtube probe (1.5.3) -------------------------------
    def _arm_probe(self):
        app.ZERO_SOURCES = ["soundcloud", "suno"]
        app._zero_youtube_probe.update(granted=True, consumed=False)

    def test_probe_grants_exactly_one_youtube_claim(self):
        self._arm_probe()
        self.add_job("vid1")
        self.add_job("vid2")
        self.add_job("sc1", "soundcloud")
        leases = app.claim_jobs(app.ZERO_DELEGATE_ID, 3)
        # one youtube (the probe) + soundcloud unaffected; the
        # second youtube job is not claimed in the same poll
        self.assertEqual(sorted(l["source"] for l in leases),
                         ["soundcloud", "youtube"])
        self.assertEqual(app._youtube_probe_state(), "consumed")
        # nor in any later poll: steady-state restriction restored
        leases = app.claim_jobs(app.ZERO_DELEGATE_ID, 3)
        self.assertEqual(leases, [])
        with app.state_lock:
            vid2 = [j for j in app.queue
                    if j["origin_id"] == "vid2"][0]
        self.assertEqual(vid2["status"], "queued")

    def test_probe_off_is_current_behavior(self):
        app.ZERO_SOURCES = ["soundcloud", "suno"]
        self.assertEqual(app._youtube_probe_state(), "off")
        self.add_job("vid1")
        self.add_job("sc1", "soundcloud")
        leases = app.claim_jobs(app.ZERO_DELEGATE_ID, 3)
        self.assertEqual([l["source"] for l in leases],
                         ["soundcloud"])

    def test_breaker_gates_probe_without_consuming_it(self):
        self._arm_probe()
        with app.state_lock:
            app._yt_breaker.update(streak=app.YT_WALL_THRESHOLD,
                                   open_until=time.time() + 1800,
                                   probing=False)
        self.add_job("vid1")
        self.add_job("sc1", "soundcloud")
        leases = app.claim_jobs(app.ZERO_DELEGATE_ID, 3)
        self.assertEqual([l["source"] for l in leases],
                         ["soundcloud"])
        # gated, not spent: the grant survives for when the
        # breaker pause elapses
        self.assertEqual(app._youtube_probe_state(), "available")
        with app.state_lock:
            app._yt_breaker.update(streak=0, open_until=0.0,
                                   probing=False)
            zero = app._zero_delegate_locked()
            entry = (zero.get("wall") or {}).get("youtube")
            if entry is not None:
                entry["next_claim_at"] = 0.0
        leases = app.claim_jobs(app.ZERO_DELEGATE_ID, 3)
        self.assertEqual([l["source"] for l in leases], ["youtube"])
        self.assertEqual(app._youtube_probe_state(), "consumed")

    def test_wall_state_survives_master_restart(self):
        # 1.4.1 audit question: external delegate wall state
        # (streak, open_until) must survive a master restart --
        # delegates.json is the record, load_state reloads it.
        # simulate restart: persist, wipe memory, load_state.
        delegate_id, token = self.make_delegate()
        for i in range(app.YT_WALL_THRESHOLD):
            self.add_job("vid%d" % i)
        self.add_job("sc1", "soundcloud")
        for i in range(app.YT_WALL_THRESHOLD):
            self.clear_pacing()
            lease = self.claim(token, max_jobs=1)[0]
            self.wall_fail(token, lease)
        with app.state_lock:
            entry = app._delegate_by_id_locked(
                delegate_id)["wall"]["youtube"]
            self.assertEqual(entry["streak"],
                             app.YT_WALL_THRESHOLD)
            open_until = entry["open_until"]
            self.assertGreater(open_until, time.time())
            token_hash = app._delegate_by_id_locked(
                delegate_id)["token_hash"]
        app.save_queue()
        app.save_library()
        app.save_history()
        app.save_ledger()
        app.save_delegates()
        # --- simulated restart ---
        with app.state_lock:
            app.queue = []
            app.library = []
            app.history = []
            app.ledger = []
            app.delegates = []
            app._yt_breaker.update(streak=0, open_until=0.0,
                                   pause=app.YT_WALL_PAUSE_START,
                                   probing=False)
        app.load_state()
        with app.state_lock:
            record = app._delegate_by_id_locked(delegate_id)
            self.assertIsNotNone(record)
            self.assertEqual(record["token_hash"], token_hash)
            entry = record["wall"]["youtube"]
            self.assertEqual(entry["streak"],
                             app.YT_WALL_THRESHOLD)
            self.assertEqual(entry["open_until"], open_until)
            entry["next_claim_at"] = 0.0   # isolate breaker, not pacing
        # during cooldown: no youtube offered, soundcloud flows
        leases = app.claim_jobs(delegate_id, 2)
        self.assertEqual([l["source"] for l in leases],
                         ["soundcloud"])
        # after cooldown: half-open probe may claim youtube once
        leases = app.claim_jobs(delegate_id, 1,
                                now=open_until + 1)
        self.assertEqual([l["source"] for l in leases], ["youtube"])

    def test_state_files_written_0600(self):
        # 1.4.1: state files (token hashes, collection) are not
        # world-readable, even when replacing a 0644 file or a
        # leftover 0644 .tmp.
        import stat
        path = os.path.join(self.tmp, "perm-probe.json")
        with open(path, "w") as f:
            f.write("{}")
        os.chmod(path, 0o644)
        with open(path + ".tmp", "w") as f:
            f.write("{}")
        os.chmod(path + ".tmp", 0o644)
        app.save_json(path, {"x": 1})
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        for save, state_path in (
                (app.save_queue, app.QUEUE_FILE),
                (app.save_library, app.LIBRARY_FILE),
                (app.save_history, app.HISTORY_FILE),
                (app.save_ledger, app.LEDGER_FILE),
                (app.save_delegates, app.DELEGATES_FILE)):
            save()
            self.assertEqual(
                stat.S_IMODE(os.stat(state_path).st_mode), 0o600,
                state_path)

    def test_status_delegates_shape(self):
        _, token = self.make_delegate()
        self.req("POST", "/api/delegate/hello", token=token,
                 body={"version": "1.0.0",
                       "sources": ["youtube", "soundcloud"],
                       "concurrency": 2, "hostname": "cloudzy"})
        self.add_job("vid1")
        self.claim(token, max_jobs=1)
        status, data = self.req("GET", "/api/status")
        self.assertEqual(status, 200)
        by_name = {d["name"]: d for d in data["delegates"]}
        self.assertIn("master", by_name)
        self.assertTrue(by_name["master"]["is_zero"])
        self.assertTrue(by_name["master"]["online"])
        cloudzy = by_name["cloudzy"]
        self.assertTrue(cloudzy["online"])
        self.assertEqual(cloudzy["active_leases"], 1)
        self.assertEqual(cloudzy["wall"]["youtube"]["state"],
                         "healthy")


if __name__ == "__main__":
    unittest.main(verbosity=2)
