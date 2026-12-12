#!/usr/bin/env python3
"""unit tests for pond_delegate. no network, no yt-dlp, no ffmpeg:
fake clocks, fake master clients, temp workdirs. run with
`python3 delegate/tests/test_delegate.py` from the repo root
(or anywhere; paths resolve relative to this file)."""
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".."))
import pond_delegate as pd  # noqa: E402


def base_env(**overrides):
    env = {"POND_MASTER_URL": "https://pond.example.test/",
           "POND_DELEGATE_TOKEN": "test-token-not-a-secret"}
    env.update(overrides)
    return env


class WallSignatureTests(unittest.TestCase):
    def test_each_master_pattern_matches(self):
        for pattern in pd.WALL_PATTERNS:
            self.assertTrue(pd.is_wall_signature("ERROR: " + pattern),
                            pattern)

    def test_case_insensitive_substring(self):
        self.assertTrue(pd.is_wall_signature(
            "WARNING: [youtube] Sign In To Confirm you're not a bot"))
        self.assertTrue(pd.is_wall_signature(
            "blah UNABLE TO DOWNLOAD API PAGE: HTTP ERROR 403 blah"))

    def test_age_gate_is_not_wall(self):
        # the exact live specimen, dec 12: contains the wall
        # pattern "sign in to confirm" but is per-track terminal
        age = ("ERROR: [youtube] 3phwtjjulxs: sign in to confirm "
               "your age. this video may be inappropriate for "
               "some users. use --cookies-from-browser or "
               "--cookies for the authentication")
        self.assertTrue(pd.is_age_gate(age))
        self.assertFalse(pd.is_wall_signature(age))
        for text in ("ERROR: This video is age-restricted",
                     "ERROR: age restricted content",
                     "Sign in to confirm your age"):
            self.assertFalse(pd.is_wall_signature(text), text)

    def test_bot_signin_stays_wall(self):
        bot = "ERROR: [youtube] x: Sign in to confirm you're not a bot"
        self.assertFalse(pd.is_age_gate(bot))
        self.assertTrue(pd.is_wall_signature(bot))

    def test_ordinary_failures_do_not_match(self):
        for text in ("ERROR: Private video",
                     "ERROR: Video unavailable",
                     "HTTP Error 404: Not Found",
                     "", None):
            self.assertFalse(pd.is_wall_signature(text), repr(text))

    def test_fail_error_includes_error_and_first_warning_capped(self):
        stderr = ("WARNING: [youtube] player api said no\n"
                  "WARNING: second warning\n"
                  "ERROR: [youtube] abc: Requested format is not "
                  "available\n")
        msg = pd.format_fail_error(stderr)
        self.assertIn("Requested format is not available", msg)
        self.assertIn("player api said no", msg)
        self.assertNotIn("second warning", msg)
        self.assertLessEqual(len(msg), 290)

    def test_fail_error_cap_with_huge_lines(self):
        stderr = "WARNING: " + "w" * 500 + "\nERROR: " + "e" * 500
        self.assertLessEqual(len(pd.format_fail_error(stderr)), 290)

    def test_fail_error_fallbacks(self):
        self.assertIn("yt-dlp failed", pd.format_fail_error(""))
        self.assertIn("something odd",
                      pd.format_fail_error("something odd\n"))


class BreakerTests(unittest.TestCase):
    def setUp(self):
        self.breaker = pd.WallBreaker("youtube")
        self.t0 = 1_000_000.0

    def trip(self, now):
        pause = None
        for _ in range(pd.WALL_THRESHOLD):
            pause = self.breaker.record_failure(True, now=now)
        return pause

    def test_suspect_below_threshold_still_claims(self):
        for i in range(pd.WALL_THRESHOLD - 1):
            self.assertIsNone(
                self.breaker.record_failure(True, now=self.t0))
            self.assertTrue(self.breaker.claim_allowed(self.t0))
        snap = self.breaker.snapshot(self.t0)
        self.assertEqual(snap["state"], "suspect")
        self.assertEqual(snap["streak"], pd.WALL_THRESHOLD - 1)
        self.assertIsNone(snap["cooldown_until"])

    def test_fifth_wall_failure_opens_for_30m(self):
        pause = self.trip(self.t0)
        self.assertEqual(pause, 1800.0)
        self.assertFalse(self.breaker.claim_allowed(self.t0))
        self.assertFalse(
            self.breaker.claim_allowed(self.t0 + 1799))
        snap = self.breaker.snapshot(self.t0)
        self.assertEqual(snap["state"], "walled")
        self.assertEqual(snap["streak"], 5)
        self.assertEqual(snap["cooldown_until"],
                         pd.iso_utc(self.t0 + 1800))

    def test_half_open_single_probe_then_doubling(self):
        self.trip(self.t0)
        probe_at = self.t0 + 1800
        self.assertTrue(self.breaker.claim_allowed(probe_at))
        self.assertTrue(self.breaker.note_claimed(probe_at))
        # exactly one probe: no second claim while it runs
        self.assertFalse(self.breaker.claim_allowed(probe_at))
        self.assertFalse(self.breaker.note_claimed(probe_at))
        # probe walls again -> reopen with doubled pause
        pause = self.breaker.record_failure(True, now=probe_at)
        self.assertEqual(pause, 3600.0)
        self.assertFalse(self.breaker.claim_allowed(probe_at + 3599))
        self.assertTrue(self.breaker.claim_allowed(probe_at + 3600))

    def test_pause_doubles_to_4h_cap(self):
        now = self.t0
        pauses = []
        pause = self.trip(now)
        pauses.append(pause)
        for _ in range(6):
            now += pause
            self.assertTrue(self.breaker.note_claimed(now))
            pause = self.breaker.record_failure(True, now=now)
            pauses.append(pause)
        self.assertEqual(pauses[:4], [1800.0, 3600.0, 7200.0, 14400.0])
        self.assertTrue(all(p == 14400.0 for p in pauses[3:]))

    def test_success_resets_everything(self):
        self.trip(self.t0)
        probe_at = self.t0 + 1800
        self.assertTrue(self.breaker.note_claimed(probe_at))
        self.breaker.record_success()
        snap = self.breaker.snapshot(probe_at)
        self.assertEqual(snap, {"state": "healthy", "streak": 0,
                                "cooldown_until": None})
        self.assertTrue(self.breaker.claim_allowed(probe_at))
        # pause schedule also reset: next trip is 30m again
        self.assertEqual(self.trip(probe_at), 1800.0)

    def test_non_wall_failure_is_inconclusive(self):
        self.breaker.record_failure(True, now=self.t0)
        self.assertIsNone(self.breaker.record_failure(False, now=self.t0))
        self.assertEqual(self.breaker.streak, 1)  # unchanged
        # and it releases a half-open probe slot without opening
        self.breaker = pd.WallBreaker("youtube")
        self.trip(self.t0)
        probe_at = self.t0 + 1800
        self.assertTrue(self.breaker.note_claimed(probe_at))
        self.assertIsNone(
            self.breaker.record_failure(False, now=probe_at))
        self.assertTrue(self.breaker.claim_allowed(probe_at))

    def test_note_claimed_refuses_while_open(self):
        self.trip(self.t0)
        self.assertFalse(self.breaker.note_claimed(self.t0 + 60))


class PacerTests(unittest.TestCase):
    def test_cooldown_is_5s_plus_jitter(self):
        pacer = pd.Pacer(jitter_fn=lambda hi: 2.5)
        ready = pacer.record_job_finished("youtube", now=100.0)
        self.assertEqual(ready, 107.5)
        self.assertFalse(pacer.is_ready("youtube", now=107.4))
        self.assertTrue(pacer.is_ready("youtube", now=107.5))
        self.assertAlmostEqual(
            pacer.wait_seconds("youtube", now=100.0), 7.5)

    def test_jitter_bounds_with_real_random(self):
        pacer = pd.Pacer()
        for _ in range(50):
            ready = pacer.record_job_finished("soundcloud", now=0.0)
            self.assertGreaterEqual(ready, 5.0)
            self.assertLessEqual(ready, 10.0)
            pacer._ready_at.clear()

    def test_cooldown_is_per_source(self):
        pacer = pd.Pacer(jitter_fn=lambda hi: 0.0)
        pacer.record_job_finished("youtube", now=100.0)
        self.assertTrue(pacer.is_ready("soundcloud", now=100.0))
        self.assertFalse(pacer.is_ready("youtube", now=100.0))

    def test_defer_until_only_pushes_out(self):
        pacer = pd.Pacer(jitter_fn=lambda hi: 0.0)
        pacer.record_job_finished("youtube", now=100.0)  # ready 105
        pacer.defer_until("youtube", 103.0)
        self.assertEqual(pacer.ready_at("youtube"), 105.0)
        pacer.defer_until("youtube", 200.0)
        self.assertEqual(pacer.ready_at("youtube"), 200.0)


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = pd.Config.from_env(base_env())
        self.assertEqual(cfg.master_url, "https://pond.example.test")
        self.assertEqual(cfg.sources, ("youtube", "soundcloud"))
        self.assertEqual(cfg.concurrency, 2)
        self.assertEqual(cfg.workdir, "./delegate-work")
        self.assertEqual(cfg.ytdlp_bin, "yt-dlp")
        self.assertIsNone(cfg.cookies_file)

    def test_no_check_certificates_default_off(self):
        self.assertFalse(pd.Config.from_env(base_env())
                         .no_check_certificates)
        self.assertFalse(pd.Config.from_env(
            base_env(POND_NO_CHECK_CERTIFICATES="0"))
            .no_check_certificates)
        self.assertFalse(pd.Config.from_env(
            base_env(POND_NO_CHECK_CERTIFICATES=""))
            .no_check_certificates)

    def test_no_check_certificates_opt_in(self):
        cfg = pd.Config.from_env(base_env(POND_NO_CHECK_CERTIFICATES="1"))
        self.assertTrue(cfg.no_check_certificates)

    def test_required_vars(self):
        with self.assertRaises(pd.ConfigError):
            pd.Config.from_env({"POND_DELEGATE_TOKEN": "x"})
        with self.assertRaises(pd.ConfigError):
            pd.Config.from_env({"POND_MASTER_URL": "https://x.test"})
        with self.assertRaises(pd.ConfigError):
            pd.Config.from_env(base_env(POND_MASTER_URL="not a url"))

    def test_sources_parsing_and_suno_dropped(self):
        cfg = pd.Config.from_env(base_env(
            POND_DELEGATE_SOURCES=" YouTube , suno, youtube "))
        self.assertEqual(cfg.sources, ("youtube",))
        self.assertEqual(cfg.dropped_sources, ("suno",))
        with self.assertRaises(pd.ConfigError):
            pd.Config.from_env(base_env(POND_DELEGATE_SOURCES="suno"))
        with self.assertRaises(pd.ConfigError):
            pd.Config.from_env(base_env(POND_DELEGATE_SOURCES="vimeo"))

    def test_concurrency_validation(self):
        cfg = pd.Config.from_env(base_env(POND_DELEGATE_CONCURRENCY="3"))
        self.assertEqual(cfg.concurrency, 3)
        for bad in ("0", "99", "two"):
            with self.assertRaises(pd.ConfigError):
                pd.Config.from_env(
                    base_env(POND_DELEGATE_CONCURRENCY=bad))

    def test_token_never_in_repr(self):
        cfg = pd.Config.from_env(base_env())
        self.assertNotIn("test-token-not-a-secret", repr(cfg))

    def test_source_cap_overall_wins_when_lower(self):
        cfg = pd.Config.from_env(base_env(POND_DELEGATE_CONCURRENCY="1"))
        self.assertEqual(cfg.source_cap("youtube"), 1)
        cfg = pd.Config.from_env(base_env(POND_DELEGATE_CONCURRENCY="2"))
        self.assertEqual(cfg.source_cap("youtube"), 2)

    def test_source_cap_operator_grant_raises_youtube(self):
        # 1.3.0: explicit grant above default 2 raises per-source cap
        cfg = pd.Config.from_env(base_env(POND_DELEGATE_CONCURRENCY="3"))
        self.assertEqual(cfg.source_cap("youtube"), 3)
        self.assertEqual(cfg.source_cap("soundcloud"), 3)


class YtdlpCmdTests(unittest.TestCase):
    def cfg(self, **kw):
        return pd.Config.from_env(base_env(**kw))

    def test_core_flags_and_no_warnings_suppression(self):
        cmd = pd.build_ytdlp_cmd(self.cfg(), "https://youtu.be/x",
                                 "/tmp/audio.%(ext)s",
                                 which=lambda name: None)
        self.assertEqual(cmd[0], "yt-dlp")
        self.assertIn("--no-playlist", cmd)
        self.assertEqual(cmd[cmd.index("-f") + 1], "bestaudio/best")
        self.assertIn("--write-info-json", cmd)
        self.assertNotIn("--no-warnings", cmd)
        self.assertEqual(cmd[-1], "https://youtu.be/x")

    def test_no_check_certificates_only_when_opted_in(self):
        cmd = pd.build_ytdlp_cmd(self.cfg(), "u", "t",
                                 which=lambda name: None)
        self.assertNotIn("--no-check-certificates", cmd)
        cmd = pd.build_ytdlp_cmd(
            self.cfg(POND_NO_CHECK_CERTIFICATES="1"), "u", "t",
            which=lambda name: None)
        self.assertIn("--no-check-certificates", cmd)

    def test_cookies_only_when_set_and_exists(self):
        cmd = pd.build_ytdlp_cmd(self.cfg(), "u", "t",
                                 which=lambda name: None)
        self.assertNotIn("--cookies", cmd)
        cfg = self.cfg(COOKIES_FILE="/tmp/cookies.txt")
        cmd = pd.build_ytdlp_cmd(cfg, "u", "t",
                                 which=lambda name: None,
                                 exists=lambda p: False)
        self.assertNotIn("--cookies", cmd)
        cmd = pd.build_ytdlp_cmd(cfg, "u", "t",
                                 which=lambda name: None,
                                 exists=lambda p: True)
        self.assertEqual(cmd[cmd.index("--cookies") + 1],
                         "/tmp/cookies.txt")

    def test_js_runtimes_only_when_node_present(self):
        cmd = pd.build_ytdlp_cmd(self.cfg(), "u", "t",
                                 which=lambda name: "/usr/bin/node")
        self.assertEqual(cmd[cmd.index("--js-runtimes") + 1], "node")
        cmd = pd.build_ytdlp_cmd(self.cfg(), "u", "t",
                                 which=lambda name: None)
        self.assertNotIn("--js-runtimes", cmd)


class MetadataTests(unittest.TestCase):
    def test_split_artist_title_dash(self):
        self.assertEqual(
            pd.split_artist_title("Daft Punk - Around the World",
                                  "some uploader"),
            ("Daft Punk", "Around the World"))

    def test_split_strips_suffixes(self):
        self.assertEqual(
            pd.split_artist_title(
                "Artist - Song (Official Music Video) [HD]", "up"),
            ("Artist", "Song"))
        self.assertEqual(
            pd.split_artist_title("Song (Official Audio)", "The Band"),
            ("The Band", "Song"))

    def test_split_falls_back_to_uploader(self):
        self.assertEqual(pd.split_artist_title("Just A Title", "Chan"),
                         ("Chan", "Just A Title"))
        self.assertEqual(pd.split_artist_title("", ""), ("", ""))

    def test_youtube_metadata_uses_lease_album_hint(self):
        md = pd.metadata_from_info(
            "youtube",
            {"title": "A - B", "uploader": "chan"},
            {"title": "hint", "album": "The Album", "origin_id": "x"})
        self.assertEqual(md, {"artist": "A", "title": "B",
                              "album": "The Album"})

    def test_soundcloud_metadata(self):
        md = pd.metadata_from_info(
            "soundcloud",
            {"artist": "", "uploader": "up", "title": "T",
             "album": "Alb"},
            {"title": "hint", "album": "hint alb", "origin_id": "y"})
        self.assertEqual(md, {"artist": "up", "title": "T",
                              "album": "Alb"})

    def test_metadata_title_never_empty(self):
        md = pd.metadata_from_info("soundcloud", {},
                                   {"origin_id": "sc-123"})
        self.assertEqual(md["title"], "sc-123")


class HoldStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workdir = self.tmp.name
        self.store = pd.HoldStore(self.workdir)

    def artifact_entry(self, job_id="job1", held_since=None):
        rel = os.path.join("hold", job_id + ".mp3")
        with open(os.path.join(self.workdir, rel), "wb") as f:
            f.write(b"fake mp3 bytes")
        return {"kind": "artifact", "job_id": job_id,
                "lease_id": "lease1", "source": "youtube",
                "artifact": rel,
                "sha256": hashlib.sha256(b"fake mp3 bytes").hexdigest(),
                "metadata": {"title": "T", "artist": "A", "album": "",
                             "duration": 10, "lyrics": "",
                             "synced_lyrics": ""},
                "cover": None,
                "held_since": held_since or time.time()}

    def test_add_persist_reload_remove(self):
        self.store.add(self.artifact_entry())
        reloaded = pd.HoldStore(self.workdir)
        entries = reloaded.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["job_id"], "job1")
        self.assertEqual(entries[0]["status"], "held")
        removed = reloaded.remove("job1")
        self.assertEqual(removed["job_id"], "job1")
        self.assertEqual(pd.HoldStore(self.workdir).entries(), [])

    def test_add_replaces_same_job(self):
        self.store.add(self.artifact_entry())
        newer = self.artifact_entry()
        newer["lease_id"] = "lease2"
        self.store.add(newer)
        entries = self.store.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["lease_id"], "lease2")

    def test_overdue_over_24h_and_never_deleted(self):
        old = time.time() - 25 * 3600
        self.store.add(self.artifact_entry(held_since=old))
        self.store.add(self.artifact_entry(job_id="fresh"))
        overdue = self.store.overdue()
        self.assertEqual([e["job_id"] for e in overdue], ["job1"])
        # overdue is a report, not a deletion: file + entry remain
        self.assertTrue(os.path.exists(
            os.path.join(self.workdir, "hold", "job1.mp3")))
        self.assertEqual(len(self.store.entries()), 2)

    def test_stranded_entries_not_pending_but_kept(self):
        self.store.add(self.artifact_entry())
        self.store.mark_stranded("job1", "rejected")
        self.assertEqual(self.store.pending(), [])
        self.assertEqual(len(self.store.entries()), 1)
        reloaded = pd.HoldStore(self.workdir)
        self.assertEqual(reloaded.entries()[0]["status"], "stranded")

    def test_corrupt_state_moved_aside_artifacts_kept(self):
        self.store.add(self.artifact_entry())
        with open(self.store.state_path, "w") as f:
            f.write("{not json")
        reloaded = pd.HoldStore(self.workdir)
        self.assertEqual(reloaded.entries(), [])
        self.assertTrue(os.path.exists(
            os.path.join(self.workdir, "hold", "job1.mp3")))
        asides = [n for n in os.listdir(self.workdir)
                  if ".corrupt-" in n]
        self.assertEqual(len(asides), 1)

    def test_fail_entries_round_trip(self):
        self.store.add({"kind": "fail", "job_id": "j9",
                        "lease_id": "l9", "source": "youtube",
                        "error": "boom", "wall_signature": True})
        entry = pd.HoldStore(self.workdir).entries()[0]
        self.assertEqual(entry["kind"], "fail")
        self.assertTrue(entry["wall_signature"])


class FakeClient:
    """scriptable master stand-in; records every call."""

    def __init__(self, upload_outcomes=None, complete_outcomes=None,
                 fail_outcomes=None):
        self.calls = []
        self.upload_outcomes = list(upload_outcomes or [])
        self.complete_outcomes = list(complete_outcomes or [])
        self.fail_outcomes = list(fail_outcomes or [])

    @staticmethod
    def _next(outcomes, default):
        if not outcomes:
            return default
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def upload_artifact(self, job_id, lease_id, sha256, path):
        self.calls.append(("upload", job_id, sha256,
                           os.path.getsize(path)))
        return self._next(self.upload_outcomes,
                          {"ok": True, "bytes": 1, "sha256": sha256})

    def complete(self, job_id, lease_id, sha256, metadata, cover):
        self.calls.append(("complete", job_id, metadata, cover))
        return self._next(self.complete_outcomes,
                          {"ok": True, "status": "done",
                           "library_id": "yt:x"})

    def fail(self, job_id, lease_id, error, wall_signature):
        self.calls.append(("fail", job_id, error, wall_signature))
        return self._next(self.fail_outcomes,
                          {"ok": True, "disposition": "requeued"})


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.workdir = self.tmp.name
        self.store = pd.HoldStore(self.workdir)
        rel = os.path.join("hold", "job1.mp3")
        with open(os.path.join(self.workdir, rel), "wb") as f:
            f.write(b"fake mp3 bytes")
        self.entry = self.store.add({
            "kind": "artifact", "job_id": "job1", "lease_id": "l1",
            "source": "youtube", "artifact": rel,
            "sha256": hashlib.sha256(b"fake mp3 bytes").hexdigest(),
            "metadata": {"title": "T"}, "cover": None})
        self.no_sleep = lambda secs: None

    def test_happy_path_done_cleans_hold(self):
        client = FakeClient()
        outcome = pd.deliver_artifact(client, self.store, self.entry,
                                      sleep=self.no_sleep)
        self.assertEqual(outcome, "done")
        self.assertEqual([c[0] for c in client.calls],
                         ["upload", "complete"])
        self.assertEqual(self.store.entries(), [])
        self.assertFalse(os.path.exists(
            os.path.join(self.workdir, "hold", "job1.mp3")))

    def test_already_done_and_tombstone_discard_are_success(self):
        client = FakeClient(complete_outcomes=[
            {"ok": True, "status": "already_done"}])
        self.assertEqual(
            pd.deliver_artifact(client, self.store, self.entry,
                                sleep=self.no_sleep),
            "already_done")
        self.assertEqual(self.store.entries(), [])

    def test_network_failure_retries_whole_put_then_holds(self):
        client = FakeClient(upload_outcomes=[
            pd.MasterUnreachable("down"), pd.MasterUnreachable("down")])
        outcome = pd.deliver_artifact(client, self.store, self.entry,
                                      max_attempts=2,
                                      sleep=self.no_sleep)
        self.assertEqual(outcome, "held")
        # artifact + entry survive for the next flush
        self.assertEqual(len(self.store.pending()), 1)
        self.assertTrue(os.path.exists(
            os.path.join(self.workdir, "hold", "job1.mp3")))
        # master returns: flush delivers it
        outcomes = pd.flush_holds(FakeClient(), self.store,
                                  sleep=self.no_sleep)
        self.assertEqual(outcomes, {"done": 1})
        self.assertEqual(self.store.entries(), [])

    def test_422_becomes_ordinary_fail_report(self):
        client = FakeClient(upload_outcomes=[
            pd.MasterHTTPError(422, "sha mismatch")])
        outcome = pd.deliver_artifact(client, self.store, self.entry,
                                      sleep=self.no_sleep)
        self.assertEqual(outcome, "failed")
        fail_calls = [c for c in client.calls if c[0] == "fail"]
        self.assertEqual(len(fail_calls), 1)
        self.assertFalse(fail_calls[0][3])  # not a wall failure
        self.assertIn("422", fail_calls[0][2])
        self.assertEqual(self.store.entries(), [])

    def test_other_4xx_strands_and_keeps_bytes(self):
        client = FakeClient(upload_outcomes=[
            pd.MasterHTTPError(409, "lease gone")])
        outcome = pd.deliver_artifact(client, self.store, self.entry,
                                      sleep=self.no_sleep)
        self.assertEqual(outcome, "stranded")
        self.assertEqual(self.store.pending(), [])
        self.assertTrue(os.path.exists(
            os.path.join(self.workdir, "hold", "job1.mp3")))

    def test_fail_report_held_when_master_down(self):
        entry = self.store.add({
            "kind": "fail", "job_id": "j2", "lease_id": "l2",
            "source": "youtube", "error": "wall", "wall_signature": True})
        client = FakeClient(fail_outcomes=[
            pd.MasterUnreachable("down")])
        outcome = pd.report_fail(client, self.store, entry,
                                 max_attempts=1, sleep=self.no_sleep)
        self.assertEqual(outcome, "held")
        self.assertIn("j2", [e["job_id"] for e in self.store.pending()])

    def test_cover_rides_in_complete_as_base64(self):
        cover_rel = os.path.join("hold", "job1.jpg")
        with open(os.path.join(self.workdir, cover_rel), "wb") as f:
            f.write(b"\xff\xd8jpeg")
        entry = dict(self.entry)
        entry["cover"] = {
            "sha256": hashlib.sha256(b"\xff\xd8jpeg").hexdigest(),
            "path": cover_rel}
        self.store.add(entry)
        client = FakeClient()
        pd.deliver_artifact(client, self.store, entry,
                            sleep=self.no_sleep)
        cover = [c for c in client.calls if c[0] == "complete"][0][3]
        self.assertEqual(cover["sha256"], entry["cover"]["sha256"])
        import base64
        self.assertEqual(base64.b64decode(cover["bytes_base64"]),
                         b"\xff\xd8jpeg")


class ResilienceTests(unittest.TestCase):
    """death-cause logging + loop survival (dec 12 silent deaths)."""

    def test_delivery_unexpected_exception_holds_not_dies(self):
        with tempfile.TemporaryDirectory() as workdir:
            store = pd.HoldStore(workdir)
            rel = os.path.join("hold", "job1.mp3")
            with open(os.path.join(workdir, rel), "wb") as f:
                f.write(b"fake")
            entry = store.add({
                "kind": "artifact", "job_id": "job1",
                "lease_id": "l1", "source": "youtube",
                "artifact": rel, "sha256": "x",
                "metadata": {}, "cover": None})
            client = FakeClient(upload_outcomes=[
                RuntimeError("dns exploded sideways")])
            outcome = pd.deliver_artifact(
                client, store, entry, sleep=lambda secs: None)
            self.assertEqual(outcome, "held")
            self.assertEqual(len(store.pending()), 1)

    def test_fail_report_unexpected_exception_holds(self):
        with tempfile.TemporaryDirectory() as workdir:
            store = pd.HoldStore(workdir)
            entry = store.add({
                "kind": "fail", "job_id": "j9", "lease_id": "l9",
                "source": "youtube", "error": "age gate",
                "wall_signature": False})
            client = FakeClient(fail_outcomes=[
                ValueError("encoding surprise")])
            self.assertEqual(
                pd.report_fail(client, store, entry,
                               sleep=lambda secs: None),
                "held")
            self.assertEqual(len(store.pending()), 1)

    def test_heartbeat_loop_survives_unexpected_error(self):
        cfg = pd.Config.from_env(base_env())
        with tempfile.TemporaryDirectory() as workdir:
            cfg = pd.dataclasses.replace(cfg, workdir=workdir)
            delegate = pd.Delegate(cfg, client=FakeClient())
            delegate.needs_hello = False
            delegate.heartbeat_secs = 0.01
            calls = []

            def flaky():
                calls.append(1)
                if len(calls) == 1:
                    raise RuntimeError("boom")
                delegate.shutdown.set()
                return True

            delegate.heartbeat_once = flaky
            delegate.heartbeat_loop()  # must return, not raise
            self.assertGreaterEqual(len(calls), 2)
            self.assertTrue(delegate.needs_hello)

    def test_mutagen_warning_once_per_run(self):
        # env here has no mutagen; if it ever does, tag_mp3
        # succeeds and the once-only assertion is moot.
        try:
            import mutagen  # noqa: F401
            self.skipTest("mutagen importable in this env")
        except Exception:
            pass
        lines = []
        orig_log, orig_flag = pd.log, pd._mutagen_warned
        pd.log = lines.append
        pd._mutagen_warned = False
        try:
            for _ in range(3):
                self.assertFalse(pd.tag_mp3("/nonexistent.mp3",
                                            {}, ""))
        finally:
            pd.log, pd._mutagen_warned = orig_log, orig_flag
        self.assertEqual(
            len([ln for ln in lines if "mutagen" in ln]), 1)


class MiscTests(unittest.TestCase):
    def test_renew_interval_half_life_clamped(self):
        now = 1000.0
        self.assertEqual(
            pd.renew_interval(pd.iso_utc(now + 600), now=now), 300.0)
        self.assertEqual(
            pd.renew_interval(pd.iso_utc(now + 120), now=now), 60.0)
        self.assertEqual(pd.renew_interval(now + 4, now=now), 5.0)
        self.assertEqual(pd.renew_interval(None, now=now,
                                           lease_secs=600), 300.0)
        self.assertEqual(pd.renew_interval("garbage", now=now,
                                           lease_secs=200), 100.0)

    def test_version_compare(self):
        self.assertLess(pd.version_tuple("1.0.0"),
                        pd.version_tuple("1.0.1"))
        self.assertGreaterEqual(pd.version_tuple(pd.DELEGATE_VERSION),
                                pd.version_tuple("1.0.0"))
        self.assertEqual(pd.version_tuple("2"), (2,))

    def test_hash_file_streams(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"x" * 200000)
            path = f.name
        self.addCleanup(os.unlink, path)
        self.assertEqual(pd.hash_file(path),
                         hashlib.sha256(b"x" * 200000).hexdigest())

    def test_suno_lease_fails_ordinary_without_download(self):
        cfg = pd.Config.from_env(base_env())
        with tempfile.TemporaryDirectory() as workdir:
            store = pd.HoldStore(workdir)
            with self.assertRaises(pd.JobFailure) as ctx:
                pd.run_pipeline(cfg, {"job_id": "j", "lease_id": "l",
                                      "source": "suno", "url": "u"},
                                store)
            self.assertFalse(ctx.exception.wall_signature)
            self.assertIn("suno", ctx.exception.error)

    def test_safe_job_stem(self):
        stem = pd.safe_job_stem("../../etc/passwd")
        self.assertNotIn("/", stem)
        self.assertNotIn("..", stem.split("-")[0])
        self.assertNotEqual(pd.safe_job_stem("a/b"),
                            pd.safe_job_stem("a_b"))

    def test_lrclib_failure_is_empty_not_exception(self):
        def boom(req, timeout=None):
            raise OSError("no route")
        self.assertIsNone(pd.lrclib_lookup("A", "T", 100, opener=boom))
        self.assertIsNone(pd.lrclib_lookup("", "T", 100, opener=boom))

    def test_delegate_eligible_sources_respect_breaker_and_pacer(self):
        cfg = pd.Config.from_env(base_env())
        with tempfile.TemporaryDirectory() as workdir:
            cfg = pd.dataclasses.replace(cfg, workdir=workdir)
            delegate = pd.Delegate(cfg, client=FakeClient())
            self.assertEqual(sorted(delegate.eligible_sources()),
                             ["soundcloud", "youtube"])
            for _ in range(pd.WALL_THRESHOLD):
                delegate.breakers["youtube"].record_failure(True)
            self.assertEqual(delegate.eligible_sources(), ["soundcloud"])
            delegate.pacer.record_job_finished("soundcloud")
            self.assertEqual(delegate.eligible_sources(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
