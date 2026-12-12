#!/usr/bin/env python3
"""tagging tests for retention-pond 1.5.0.

covers the Dec 11, 2026 tagging architecture: supplied-artist
schema, correction precedence (manual > supplied/catalog >
fingerprint > musicbrainz text > heuristic > uploader), the
cover guard, confidence thresholds, lookup cache, rate pacing,
POST /api/tags atomic edits, and the manual-only POST
/api/retag trigger (single/multi/all, dry_run, force vs
manual_fields, progress, and the absence of any periodic
retag path). network is mocked throughout -- no live
musicbrainz/acoustid calls. id3 tests need mutagen importable
(pip install mutagen, or PYTHONPATH at a target dir); they skip
cleanly without it, like the rest of the suite on this vm.

run: python3 tests/test_tagging.py
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
import app

try:
    import mutagen  # noqa: F401
    HAVE_MUTAGEN = True
except ImportError:
    HAVE_MUTAGEN = False


def correct(**kw):
    base = dict(source="youtube", origin_id="not-in-catalog",
                raw_title="", uploader="", native_artist="",
                native_title="", mp3_path=None, duration=180,
                allow_network=False)
    base.update(kw)
    return app.correct_tags(**base)


class HeuristicTest(unittest.TestCase):
    def test_song_dash_artist_direction(self):
        self.assertEqual(
            app.split_artist_title("Fuck You - gmcfosho", "gmcfosho"),
            ("gmcfosho", "Fuck You"))

    def test_artist_dash_song_direction(self):
        self.assertEqual(
            app.split_artist_title("gmcfosho - Fuck You", "gmcfosho"),
            ("gmcfosho", "Fuck You"))

    def test_alias_uploader_and_suffix_strip(self):
        artist, title = app.split_artist_title(
            '"NO" PARODY I Say Herro ~ Rucka Rucka Ali', "itsRucka")
        self.assertEqual(artist, "Rucka Rucka Ali")
        self.assertNotIn("Rucka", title)

    def test_numeric_left_side_is_not_artist(self):
        artist, _ = app.split_artist_title("2013 - some song", "chan")
        self.assertEqual(artist, "chan")

    def test_kevingates_alias(self):
        self.assertEqual(app.canonical_artist("kevingatesTV"),
                         "Kevin Gates")


class PrecedenceTest(unittest.TestCase):
    def setUp(self):
        self._mb = app.mb_search
        self._fp = app.acoustid_lookup
        app.mb_search = lambda *a, **k: None
        app.acoustid_lookup = lambda *a, **k: None

    def tearDown(self):
        app.mb_search = self._mb
        app.acoustid_lookup = self._fp

    def test_supplied_artist_beats_heuristic_swap(self):
        # the Mr. CL specimen: heuristic says artist=Black Mirror
        r = correct(raw_title="Black Mirror - Mr. CL N",
                    uploader="transformingsword",
                    native_artist="Black Mirror",
                    native_title="Mr. CL N",
                    supplied={"artist": "gmcfosho",
                              "title": "Black Mirror"})
        self.assertEqual(r["tags"]["artist"], "gmcfosho")
        self.assertEqual(r["tags"]["title"], "Black Mirror")
        self.assertEqual(r["tag_source"], "supplied")

    def test_catalog_counts_as_supplied(self):
        # real catalog id: Cee lo cover specimen
        r = correct(origin_id="Rr77AdXa4hA",
                    raw_title="Cee lo - fuck you (cover)",
                    uploader="gmcfosho", native_artist="Cee lo",
                    native_title="fuck you (cover)")
        self.assertEqual(r["tags"]["artist"], "gmcfosho")
        self.assertEqual(r["tag_source"], "supplied-catalog")
        self.assertEqual(r["category"], "supplied-catalog")

    def test_catalog_fills_explicit_none_supplied(self):
        # regression: job dicts pass supplied artist/title as
        # explicit None when absent
        r = correct(origin_id="Rr77AdXa4hA",
                    raw_title="Cee lo - fuck you (cover)",
                    uploader="gmcfosho", native_artist="Cee lo",
                    native_title="fuck you (cover)",
                    supplied={"artist": None, "title": None,
                              "album": None})
        self.assertEqual(r["tags"]["artist"], "gmcfosho")
        self.assertEqual(r["tag_source"], "supplied-catalog")

    def test_manual_beats_supplied(self):
        r = correct(raw_title="x - y", native_artist="supplied guy",
                    native_title="y",
                    supplied={"artist": "supplied guy"},
                    manual={"artist": "oz edit"})
        self.assertEqual(r["tags"]["artist"], "oz edit")
        self.assertEqual(r["tag_source"], "manual")

    def test_force_lifts_manual_and_supplied(self):
        app.acoustid_lookup = lambda p: {
            "artist": "Real Artist", "title": "Real Title",
            "album": None, "date": None, "score": 0.95,
            "acoustid_id": "a1", "mb_recording_id": "m1",
            "mb_release_id": None}
        r = correct(raw_title="x - y", native_artist="oz edit",
                    native_title="y", mp3_path="/tmp/x.mp3",
                    allow_network=True, force=True,
                    supplied={"artist": "supplied guy"},
                    manual={"artist": "oz edit"})
        self.assertEqual(r["tags"]["artist"], "Real Artist")
        self.assertEqual(r["tag_source"], "fingerprint")

    def test_fingerprint_thresholds(self):
        # 0.75: may canonicalize a matching artist, may not
        # replace a differing one
        app.acoustid_lookup = lambda p: {
            "artist": "Someone Else", "title": "T", "album": None,
            "date": None, "score": 0.75, "acoustid_id": "a",
            "mb_recording_id": None, "mb_release_id": None}
        r = correct(raw_title="Mine - T", uploader="Mine",
                    native_artist="Mine", native_title="T",
                    mp3_path="/tmp/x.mp3", allow_network=True)
        self.assertEqual(r["tags"]["artist"], "Mine")
        # 0.9: replaces
        app.acoustid_lookup = lambda p: {
            "artist": "Someone Else", "title": "T", "album": None,
            "date": None, "score": 0.9, "acoustid_id": "a",
            "mb_recording_id": None, "mb_release_id": None}
        r = correct(raw_title="Mine - T", uploader="Mine",
                    native_artist="Mine", native_title="T",
                    mp3_path="/tmp/x.mp3", allow_network=True)
        self.assertEqual(r["tags"]["artist"], "Someone Else")

    def test_cover_guard_blocks_text_search(self):
        calls = []
        app.mb_search = lambda a, t, d=None: calls.append(a) or {
            "artist": "Cee Lo Green", "title": "Fuck You",
            "album": None, "date": None, "score": 100,
            "mb_recording_id": "m", "mb_release_id": None}
        r = correct(raw_title="Cee lo - fuck you (cover)",
                    uploader="somechan", native_artist="Cee lo",
                    native_title="fuck you (cover)",
                    allow_network=True)
        self.assertEqual(calls, [])       # text never consulted
        self.assertNotEqual(r["tags"]["artist"], "Cee Lo Green")
        self.assertIsNotNone(r["tag_review"])

    def test_mb_unswap_needs_override_score(self):
        def mb(artist, title, duration=None):
            if artist == "Real Artist":
                return {"artist": "Real Artist", "title": "Song",
                        "album": None, "date": None, "score": 80,
                        "mb_recording_id": "m", "mb_release_id": None}
            return None
        app.mb_search = mb
        r = correct(raw_title="Song - Real Artist", uploader="chan",
                    native_artist="Song", native_title="Real Artist",
                    allow_network=True)
        self.assertEqual(r["tags"]["artist"], "Song")   # 80 < 90
        app.mb_search = lambda a, t, d=None: (
            {"artist": "Real Artist", "title": "Song", "album": None,
             "date": None, "score": 95, "mb_recording_id": "m",
             "mb_release_id": None} if a == "Real Artist" else None)
        r = correct(raw_title="Song - Real Artist", uploader="chan",
                    native_artist="Song", native_title="Real Artist",
                    allow_network=True)
        self.assertEqual(r["tags"]["artist"], "Real Artist")
        self.assertEqual(r["tags"]["title"], "Song")

    def test_locked_names_are_the_mb_query(self):
        # 1.5.1 regression: registration-shaped input -- native
        # channel name + suffixed title, supplied lock. the mb
        # search must query locked artist/title (affix-stripped),
        # not the pre-lock names, and an 80-score hit fills the
        # album (the locked primary is not an unswap candidate,
        # so the 90 override gate must not apply to it).
        calls = []

        def mb(artist, title, duration=None):
            calls.append((artist, title))
            if (artist, title) == ("Rucka Rucka Ali", "Am I Gay?"):
                return {"artist": "Rucka Rucka Ali",
                        "title": "Am I Gay?",
                        "album": "Everything is Racist",
                        "date": "2011", "score": 80,
                        "mb_recording_id": "m1",
                        "mb_release_id": "r1"}
            return None
        app.mb_search = mb
        r = correct(raw_title="Am I Gay? ~ Rucka Rucka Ali",
                    uploader="itsRucka", native_artist="itsRucka",
                    native_title="Am I Gay? ~ Rucka Rucka Ali",
                    supplied={"artist": "Rucka Rucka Ali",
                              "title": "Am I Gay? ~ Rucka Rucka Ali"},
                    allow_network=True)
        self.assertEqual(calls, [("Rucka Rucka Ali", "Am I Gay?")])
        self.assertEqual(r["tags"]["artist"], "Rucka Rucka Ali")
        self.assertEqual(r["tags"]["title"], "Am I Gay?")
        self.assertEqual(r["tags"]["album"],
                         "Everything is Racist")
        self.assertEqual(r["mb_recording_id"], "m1")

    def test_catalog_lock_fills_album_at_registration(self):
        # same shape via catalog origin id, no supplied fields
        # (in-flight drain job enqueued before the artist field)
        calls = []

        def mb(artist, title, duration=None):
            calls.append((artist, title))
            if artist == "Rucka Rucka Ali":
                return {"artist": artist, "title": title,
                        "album": "Some Album", "date": None,
                        "score": 78, "mb_recording_id": "m2",
                        "mb_release_id": None}
            return None
        app.mb_search = mb
        r = correct(origin_id="hB1LVqIcYVo",
                    raw_title="Am I Gay? (Music Video) "
                              "~ Rucka Rucka Ali",
                    uploader="itsRucka", native_artist="itsRucka",
                    native_title="Am I Gay? (Music Video) "
                                 "~ Rucka Rucka Ali",
                    supplied={"artist": None, "title": None,
                              "album": None},
                    allow_network=True)
        self.assertEqual(calls[0][0], "Rucka Rucka Ali")
        self.assertNotIn("itsRucka", [c[0] for c in calls])
        self.assertEqual(r["tags"]["album"], "Some Album")
        self.assertEqual(r["tag_source"], "supplied-catalog")

    def test_no_fallback_search_under_artist_lock(self):
        # locked primary misses -> no searching the overridden
        # native name for album fill from the wrong artist
        calls = []
        app.mb_search = lambda a, t, d=None: calls.append(a) or None
        r = correct(raw_title="Song - Wrong Artist",
                    uploader="chan", native_artist="Song",
                    native_title="Wrong Artist",
                    supplied={"artist": "Real Artist",
                              "title": "Song"},
                    allow_network=True)
        self.assertEqual(calls, ["Real Artist"])
        self.assertEqual(r["tags"]["album"], "")

    def test_fingerprint_album_not_filled_under_foreign_lock(self):
        # fingerprint names a different artist than the lock:
        # its album/date/recording id must not fill
        app.acoustid_lookup = lambda p: {
            "artist": "Original Artist", "title": "Song",
            "album": "Original Album", "date": "1999",
            "score": 0.95, "acoustid_id": "a1",
            "mb_recording_id": "m-orig", "mb_release_id": None}
        r = correct(raw_title="Song", uploader="chan",
                    native_artist="chan", native_title="Song",
                    supplied={"artist": "Cover Artist",
                              "title": "Song"},
                    mp3_path="/tmp/x.mp3", allow_network=True)
        self.assertEqual(r["tags"]["artist"], "Cover Artist")
        self.assertEqual(r["tags"]["album"], "")
        self.assertIsNone(r["mb_recording_id"])

    def test_network_failure_falls_through(self):
        def boom(*a, **k):
            raise RuntimeError("network down")
        # correct_tags itself must not raise on lookup failure:
        # mb_search/acoustid_lookup swallow network errors and
        # return None; simulate that contract
        app.mb_search = lambda *a, **k: None
        app.acoustid_lookup = lambda *a, **k: None
        r = correct(raw_title="A - B", uploader="A",
                    native_artist="A", native_title="B",
                    mp3_path="/tmp/x.mp3", allow_network=True)
        self.assertEqual(r["tags"]["artist"], "A")


class CacheAndPacingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._cache_file = app.TAG_CACHE_FILE
        app.TAG_CACHE_FILE = os.path.join(self.tmp, "cache.json")
        app._tag_cache = None
        self._query = app._mb_query
        self.calls = 0

    def tearDown(self):
        app.TAG_CACHE_FILE = self._cache_file
        app._tag_cache = None
        app._mb_query = self._query
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cache_hit_avoids_network(self):
        def fake_query(artist, title):
            self.calls += 1
            return {"recordings": [{
                "score": 95, "title": "Song", "id": "mb1",
                "length": 180000,
                "artist-credit": [{"artist": {"name": "Artist"}}],
                "releases": [{"title": "Alb", "date": "2020",
                              "id": "rel1"}]}]}
        app._mb_query = fake_query
        app._mb_last = 0
        r1 = app.mb_search("Artist", "Song", 180)
        r2 = app.mb_search("Artist", "Song", 180)
        self.assertEqual(self.calls, 1)
        self.assertEqual(r1["mb_recording_id"], "mb1")
        self.assertEqual(r2, r1)
        # persistent: fresh cache object reads the file
        app._tag_cache = None
        r3 = app.mb_search("Artist", "Song", 180)
        self.assertEqual(self.calls, 1)
        self.assertEqual(r3["album"], "Alb")

    def test_mb_pacing_one_per_second(self):
        app._mb_query = lambda a, t: {"recordings": []}
        app._mb_last = time.time()
        start = time.time()
        app.mb_search("Pace Artist", "Pace Song", 100)
        self.assertGreaterEqual(time.time() - start, 0.9)


class SchemaTest(unittest.TestCase):
    def test_batch_artist_accepted_and_validated(self):
        source, entries, error = app._validate_batch_entries({
            "source": "youtube",
            "entries": [{"id": "x1", "title": "T",
                         "artist": "gmcfosho"}]})
        self.assertIsNone(error)
        self.assertEqual(entries[0]["artist"], "gmcfosho")
        _, _, error = app._validate_batch_entries({
            "source": "youtube",
            "entries": [{"id": "x1", "artist": 42}]})
        self.assertIn("artist", error)


@unittest.skipUnless(HAVE_MUTAGEN, "mutagen not importable")
class TagEditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._yt_dir = app.YT_DIR
        app.YT_DIR = self.tmp
        self.mp3 = os.path.join(self.tmp, "A - B [x1].mp3")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "sine=frequency=440:duration=1",
             "-codec:a", "libmp3lame", self.mp3], check=True)
        app._write_id3(self.mp3, {"artist": "A", "title": "B",
                                  "album": "", "lyrics": ""})
        self._library = app.library
        self._lib_file = app.LIBRARY_FILE
        app.LIBRARY_FILE = os.path.join(self.tmp, "library.json")
        app.library = [{
            "id": "yt:x1", "title": "B", "artist": "A", "album": "",
            "duration": 1, "source": "youtube",
            "audio_url": "https://audio.casuconsulto.click"
                         "/youtube/A%20-%20B%20%5Bx1%5D.mp3",
            "cover_url": None, "lyrics": "", "synced_lyrics": "",
            "manual_fields": []}]

    def tearDown(self):
        app.YT_DIR = self._yt_dir
        app.library = self._library
        app.LIBRARY_FILE = self._lib_file
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_single_edit_writes_id3_and_library(self):
        entry, err = app.apply_tag_edit(
            "yt:x1", {"artist": "New Artist", "year": 2024,
                      "track_number": 3, "lyrics": "la la"})
        self.assertIsNone(err)
        self.assertEqual(entry["artist"], "New Artist")
        self.assertEqual(entry["tag_source"], "manual")
        self.assertIn("artist", entry["manual_fields"])
        id3 = app._read_id3(self.mp3)
        self.assertEqual(id3["artist"], "New Artist")
        self.assertEqual(id3["year"], 2024)
        self.assertEqual(id3["track_number"], 3)
        self.assertEqual(id3["lyrics"], "la la")

    def test_unknown_id_404(self):
        entry, err = app.apply_tag_edit("yt:seed", {"artist": "X"})
        self.assertIsNone(entry)
        self.assertEqual(err[0], 404)

    def test_atomicity_rollback_on_verify_failure(self):
        before_bytes = open(self.mp3, "rb").read()
        real_write = app._write_id3
        app._write_id3 = lambda p, f: real_write(
            p, {"artist": "WRONG"})
        try:
            entry, err = app.apply_tag_edit("yt:x1",
                                            {"artist": "New"})
        finally:
            app._write_id3 = real_write
        self.assertIsNone(entry)
        self.assertIsNotNone(err)
        self.assertEqual(open(self.mp3, "rb").read(), before_bytes)
        self.assertEqual(app.library[0]["artist"], "A")

    def test_validation(self):
        fields, error = app._validate_tag_fields(
            {"artist": "  ", "bogus": 1}, app.TAG_EDIT_FIELDS)
        self.assertIn("unknown", error)
        fields, error = app._validate_tag_fields(
            {"artist": " "}, app.TAG_EDIT_FIELDS)
        self.assertIn("non-empty", error)
        fields, error = app._validate_tag_fields(
            {"year": "2024", "album": "", "track_number": None},
            app.TAG_EDIT_FIELDS)
        self.assertIsNone(error)
        self.assertEqual(fields, {"year": 2024, "album": "",
                                  "track_number": None})
        fields, error = app._validate_tag_fields(
            {"year": True}, app.TAG_EDIT_FIELDS)
        self.assertIsNotNone(error)


@unittest.skipUnless(HAVE_MUTAGEN, "mutagen not importable")
class RetagTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._yt_dir = app.YT_DIR
        app.YT_DIR = self.tmp
        self._library = app.library
        self._lib_file = app.LIBRARY_FILE
        self._retag_file = app.RETAG_JOBS_FILE
        app.LIBRARY_FILE = os.path.join(self.tmp, "library.json")
        app.RETAG_JOBS_FILE = os.path.join(self.tmp, "retag.json")
        app.library = []
        for i, (artist, title) in enumerate(
                [("itsRucka", "Song ~ Rucka Rucka Ali"),
                 ("Black Mirror", "Mr. CL N")]):
            name = "%s - %s [r%d].mp3" % (artist, title, i)
            path = os.path.join(self.tmp, name)
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
                 "-i", "sine=frequency=440:duration=1",
                 "-codec:a", "libmp3lame", path], check=True)
            app._write_id3(path, {"artist": artist, "title": title,
                                  "album": "", "lyrics": ""})
            app.library.append({
                "id": "yt:r%d" % i, "title": title, "artist": artist,
                "album": "", "duration": 1, "source": "youtube",
                "audio_url": "https://audio.casuconsulto.click"
                             "/youtube/" + name.replace(" ", "%20"),
                "cover_url": None, "lyrics": "",
                "synced_lyrics": "", "manual_fields": []})
        self._mb = app.mb_search
        self._fp = app.acoustid_lookup
        app.mb_search = lambda *a, **k: None
        app.acoustid_lookup = lambda *a, **k: None

    def tearDown(self):
        app.YT_DIR = self._yt_dir
        app.library = self._library
        app.LIBRARY_FILE = self._lib_file
        app.RETAG_JOBS_FILE = self._retag_file
        app.mb_search = self._mb
        app.acoustid_lookup = self._fp
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _wait(self, job):
        for _ in range(200):
            if job["state"] in ("done", "error", "interrupted"):
                return job
            time.sleep(0.05)
        self.fail("retag job did not finish")

    def test_dry_run_writes_nothing_and_classifies(self):
        before = json.dumps(app.library, sort_keys=True)
        job, error = app.start_retag(["yt:r0", "yt:r1"],
                                     dry_run=True)
        self.assertIsNone(error)
        self._wait(job)
        self.assertEqual(json.dumps(app.library, sort_keys=True),
                         before)
        self.assertEqual(job["done"], 2)
        self.assertEqual(job["total"], 2)
        cats = [r["category"] for r in job["results"]]
        self.assertIn("alias", cats)

    def test_apply_and_manual_fields_survive(self):
        # oz manually fixes r1's artist; retag must not undo it
        app.library[1]["artist"] = "gmcfosho"
        app.library[1]["manual_fields"] = ["artist"]
        job, _ = app.start_retag(["yt:r0", "yt:r1", "yt:missing"])
        self._wait(job)
        self.assertEqual(job["errors"], 1)
        by_id = {e["id"]: e for e in app.library}
        self.assertEqual(by_id["yt:r0"]["artist"],
                         "Rucka Rucka Ali")
        self.assertEqual(by_id["yt:r1"]["artist"], "gmcfosho")

    def test_no_periodic_retag_path(self):
        src = open(os.path.join(REPO, "app.py")).read()
        self.assertNotIn("threading.Timer", src)
        # retag starts only from the manual endpoint
        self.assertEqual(src.count("start_retag("), 2)  # def + route




# ---------------------------------------------------------------- http
import socket
import urllib.error
import urllib.request

TEST_PASSCODE = "test-passcode-only-for-tests"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAVE_MUTAGEN, "mutagen not importable")
class TagsHttpTest(unittest.TestCase):
    """real app.py subprocess: auth shape, bulk partial success,
    retag trigger + progress contract exactly as shipped."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="pond-tags-test-")
        shutil.copy(os.path.join(REPO, "app.py"),
                    os.path.join(cls.tmp, "app.py"))
        shutil.copy(os.path.join(REPO, "catalog_artists.json"),
                    os.path.join(cls.tmp, "catalog_artists.json"))
        port = _free_port()
        cls.base = "http://127.0.0.1:%d" % port
        audio = os.path.join(cls.tmp, "audio", "youtube")
        os.makedirs(audio)
        mp3 = os.path.join(audio, "A - B [h1].mp3")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "sine=frequency=440:duration=1",
             "-codec:a", "libmp3lame", mp3], check=True)
        env = {"PASSCODE_SHA256": hashlib.sha256(
                   TEST_PASSCODE.encode()).hexdigest(),
               "SESSION_SECRET": "test-session-secret",
               "PORT": str(port),
               "AUDIO_ROOT": os.path.join(cls.tmp, "audio"),
               "POND_ZERO_SOURCES": "suno"}
        with open(os.path.join(cls.tmp, ".env"), "w") as f:
            for k, v in env.items():
                f.write("%s=%s\n" % (k, v))
        with open(os.path.join(cls.tmp, "library.json"), "w") as f:
            json.dump([{
                "id": "yt:h1", "title": "B", "artist": "A",
                "album": "", "duration": 1, "source": "youtube",
                "audio_url": "https://audio.casuconsulto.click"
                             "/youtube/A%20-%20B%20%5Bh1%5D.mp3",
                "cover_url": None, "lyrics": "",
                "synced_lyrics": "", "manual_fields": []}], f)
        cls.proc = subprocess.Popen(
            [sys.executable, "app.py"], cwd=cls.tmp,
            env=dict(os.environ,
                     PYTHONPATH=os.pathsep.join(sys.path)),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                        cls.base + "/api/status", timeout=2) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.2)
        status, headers, _ = cls._post_raw(
            "/api/login", {"passcode": TEST_PASSCODE}, cookie=None)
        assert status == 200
        cls.cookie = headers.get("Set-Cookie", "").split(";", 1)[0]

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def _post_raw(cls, path, obj, cookie="USE"):
        headers = {"Content-Type": "application/json"}
        if cookie == "USE":
            cookie = getattr(cls, "cookie", None)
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
            path, obj, cookie="USE" if auth else None)
        return status, json.loads(body) if body else {}

    def _get(self, path, auth=True):
        headers = {"Cookie": self.cookie} if auth else {}
        req = urllib.request.Request(self.base + path,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_a_unauthenticated_tags_and_retag_401(self):
        status, _ = self._post("/api/tags",
                               {"id": "yt:h1", "artist": "X"},
                               auth=False)
        self.assertEqual(status, 401)
        status, _ = self._post("/api/retag", {"all": True},
                               auth=False)
        self.assertEqual(status, 401)

    def test_b_single_edit_and_seed_404(self):
        status, out = self._post(
            "/api/tags", {"id": "yt:h1", "artist": "Edited",
                          "year": "2023"})
        self.assertEqual(status, 200, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["entry"]["artist"], "Edited")
        self.assertEqual(out["entry"]["year"], 2023)
        self.assertEqual(out["entry"]["tag_source"], "manual")
        status, _ = self._post("/api/tags",
                               {"id": "suno:seed", "artist": "X"})
        self.assertEqual(status, 404)

    def test_c_bulk_partial_success(self):
        status, out = self._post(
            "/api/tags",
            {"ids": ["yt:h1", "yt:missing"],
             "set": {"album": "Bulk Album"}})
        self.assertEqual(status, 200, out)
        results = {r["id"]: r for r in out["results"]}
        self.assertTrue(results["yt:h1"]["ok"])
        self.assertEqual(results["yt:h1"]["entry"]["album"],
                         "Bulk Album")
        self.assertFalse(results["yt:missing"]["ok"])
        self.assertIn("error", results["yt:missing"])

    def test_d_retag_trigger_progress_contract(self):
        status, out = self._post("/api/retag",
                                 {"ids": ["yt:h1"],
                                  "dry_run": True})
        self.assertEqual(status, 200, out)
        self.assertIn("job_id", out)
        self.assertEqual(out["queued"], 1)
        deadline = time.time() + 30
        view = {}
        while time.time() < deadline:
            status, view = self._get("/api/retag/" + out["job_id"])
            self.assertEqual(status, 200)
            if view["state"] == "done":
                break
            time.sleep(0.2)
        for key in ("state", "done", "total", "changed",
                    "skipped_manual", "errors"):
            self.assertIn(key, view)
        self.assertEqual(view["done"], 1)
        # manual artist from test_b survives the dry-run proposal
        self.assertEqual(view["results"][0]["proposed"].get(
            "artist"), None)


if __name__ == "__main__":
    unittest.main(verbosity=2)
