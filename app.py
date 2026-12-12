#!/usr/bin/env python3
"""tunes-add: download/tag service for the tunes player.

Single-process stdlib service (ThreadingHTTPServer + worker thread).
Endpoints on 127.0.0.1:8471 by default. See task spec for the contract.
"""
import difflib
import hashlib
import hmac
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.3.1"
BASE = os.path.dirname(os.path.abspath(__file__))
QUEUE_FILE = os.path.join(BASE, "queue.json")
LIBRARY_FILE = os.path.join(BASE, "library.json")
HISTORY_FILE = os.path.join(BASE, "history.json")
LEDGER_FILE = os.path.join(BASE, "ledger.json")
# playlist expansion queues at most this many NEW tracks per
# submission (oz, Dec 11, 2026): already-present, already-queued and
# ledger-deleted tracks are filtered out BEFORE the cap applies, so
# resubmitting the same playlist pages through it batch by batch
# instead of re-offering the same first 200 forever.
PLAYLIST_BATCH_CAP = 200
# batch enqueue (1.3.0): a caller that already knows the entries
# (id/title/url per track) can submit them directly instead of a
# playlist_url, and the service queues them with NO lookup at
# enqueue time -- no yt-dlp --flat-playlist call, no suno api call.
# that lookup was the bottleneck and the rate-limit trigger when a
# client submitted hundreds of known tracks one playlist_url at a
# time (~20s of lookup each to relearn id/title the caller already
# had, until youtube started 502ing the box's lookups). per-track
# lookup still happens, but in the download workers, where the
# 3-worker pool + cooldown pace it. classification is the same
# _plan_enqueue as playlist expansion, so present/queued/deleted
# filter before the same 200 batch cap and resubmitting pages.
# the entries list itself is sanity-capped: classification runs
# over the whole list, a few thousand is fine, unbounded is not.
BATCH_ENTRIES_MAX = 5000
KNOWN_SOURCES = ("youtube", "soundcloud", "suno")
# history: done jobs leave the active queue after this long (1h) into
# history.json, newest first, capped at this many entries.
HISTORY_AGE_SECONDS = 3600
HISTORY_CAP = 100
TMP_DIR = os.path.join(BASE, "tmp")
AUDIO_ROOT = "/home/ubuntu/music-audio"
YT_DIR = os.path.join(AUDIO_ROOT, "youtube")
SC_DIR = os.path.join(AUDIO_ROOT, "soundcloud")
SUNO_DIR = os.path.join(AUDIO_ROOT, "suno-added")
SEED_DIRS = [os.path.join(AUDIO_ROOT, "suno", "v45-originals"),
             os.path.join(AUDIO_ROOT, "suno", "published")]
SUNO_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
SUNO_CLIP_API = "https://studio-api-prod.suno.com/api/clip/%s"
SUNO_PLAYLIST_API = "https://studio-api-prod.suno.com/api/playlist/%s"
SUNO_STREAM = "https://d2lwuy8qc234o3.cloudfront.net/1/clip/%s.m4a"
SUNO_RIGHTS = "https://studio-api-prod.suno.com/api/mango/rights"
LRCLIB_API = "https://lrclib.net/api/get"
AUDIO_HOST = "https://audio.casuconsulto.click"
# absolute: systemd's PATH does not include the venv
YTDLP = os.path.join(BASE, "venv", "bin", "yt-dlp")
# YouTube auth (Dec 9, 2026): cookies beat the bot-check, the local
# yt-dlp-ejs package + node runtime solve the n-signature challenge.
# Local package only -- no --remote-components. Applied to EVERY yt-dlp
# invocation (search, flat-extract, download, captions); harmless for
# SoundCloud (cookies are youtube.com-scoped).
COOKIES_FILE = os.path.join(BASE, "cookies.txt")
YTDLP_FLAGS = ["--cookies", COOKIES_FILE, "--js-runtimes", "node"]

# ---------------------------------------------------------------- env
ENV = {}
_env_path = os.path.join(BASE, ".env")
if os.path.exists(_env_path):
    with open(_env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            ENV[k.strip()] = v.strip()

PASSCODE_SHA256 = ENV.get("PASSCODE_SHA256", "")
SESSION_SECRET = ENV.get("SESSION_SECRET", "unset")
ACOUSTID_KEY = ENV.get("ACOUSTID_KEY", "")
# Machine bearer for casu-mcp (Dec 11, 2026): lets the shared MCP
# server call authed routes without the passcode or session secret.
# Empty = disabled, cookie auth unchanged.
POND_MACHINE_TOKEN = ENV.get("POND_MACHINE_TOKEN", "")

# ---------------------------------------------------------------- config
# retention-pond 1.0.0: the la.playa-isms used to be hardcoded below;
# they are env vars now, with the old hardcoded values as defaults, so
# an instance with no .env change behaves identically.
AUDIO_ROOT = ENV.get("AUDIO_ROOT", AUDIO_ROOT)
YT_DIR = os.path.join(AUDIO_ROOT, "youtube")
SC_DIR = os.path.join(AUDIO_ROOT, "soundcloud")
SUNO_DIR = os.path.join(AUDIO_ROOT, "suno-added")
AUDIO_HOST = ENV.get("AUDIO_HOST", AUDIO_HOST)
PORT = int(ENV.get("PORT", "8471"))
# comma-separated absolute dirs; unset (the usual case) keeps the
# suno seed dirs above. an instance with no seed library just leaves
# this unset and suno dedup falls back to library + active queue.
_seed_dirs = ENV.get("SEED_DIRS", "")
if _seed_dirs.strip():
    SEED_DIRS = [d.strip() for d in _seed_dirs.split(",") if d.strip()]

COOKIE_NAME = "tunes-add-session"
MB_UA = "tunes-add/1.0 (oz)"

# ---------------------------------------------------------------- state
state_lock = threading.Lock()
queue = []          # list of job dicts
library = []        # list of completed entries
history = []        # done jobs moved out of the queue, newest first
ledger = []         # download ledger: one entry per track ever
                    # downloaded, present or tombstoned (see below)
_mb_lock = threading.Lock()
_mb_last = 0.0
_host_lock = threading.Lock()
_host_last = {}   # host label -> last call time (for per-host pacing)
_du_cache = {"ts": 0, "bytes": 0}


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def load_state():
    global queue, library, history, ledger
    with state_lock:
        queue = load_json(QUEUE_FILE, [])
        library = load_json(LIBRARY_FILE, [])
        history = load_json(HISTORY_FILE, [])
        ledger = load_json(LEDGER_FILE, [])
        # one-time migration, then a no-op: fill in ledger entries
        # for tracks downloaded before the ledger existed. only
        # ever ADDS missing entries (see _backfill_ledger_locked).
        backfilled = _backfill_ledger_locked()
    if backfilled:
        save_ledger()


def save_queue():
    with state_lock:
        save_json(QUEUE_FILE, queue)


def save_library():
    with state_lock:
        save_json(LIBRARY_FILE, library)


def save_history():
    with state_lock:
        save_json(HISTORY_FILE, history)


def save_ledger():
    with state_lock:
        save_json(LEDGER_FILE, ledger)


# ---------------------------------------------------------------- ledger
# the download ledger (1.2.0, oz Dec 11, 2026): a persistent record
# of every track this service has ever successfully downloaded, in
# ledger.json next to library.json / history.json. one entry per
# track, keyed by (source, origin_id):
#
#   {"id": "yt:<origin-id>",        # library id
#    "source": "youtube",           # youtube | soundcloud | suno
#    "origin_id": "<origin-id>",
#    "title": "...", "artist": "...",
#    "origin_url": "https://...",
#    "downloaded_at": "<iso>" | null,   # last successful download
#    "deleted_at": "<iso>" | null,      # set while tombstoned
#    "state": "present" | "deleted",
#    "inferred": bool}   # true when the entry came from backfill
#                        # inference, not an observed download/delete
#
# why: deleting a track used to erase every trace of it, so
# resubmitting a playlist it came from silently redownloaded it.
# now delete leaves a tombstone: bulk/playlist submissions skip
# tombstoned tracks (and report them in skipped_deleted so the ui
# can flag them), and only an explicit single-track submission --
# the ui's redownload click -- brings one back. the tombstone
# flips back to present only when that redownload COMPLETES; a
# failed or cancelled attempt leaves it standing. failed downloads
# are never ledgered as handled: oz decided Dec 11, 2026 that
# failed downloads retry on resubmit, so a failure records nothing
# and the next submission queues the track again.
LIBRARY_ID_PREFIX = {"youtube": "yt", "soundcloud": "sc", "suno": "suno"}
PREFIX_SOURCE = {v: k for k, v in LIBRARY_ID_PREFIX.items()}


def _library_id(source, origin_id):
    """Library id for a track: 'yt:<id>' / 'sc:<id>' / 'suno:<id>'."""
    return "%s:%s" % (LIBRARY_ID_PREFIX.get(source, source), origin_id)


def _split_library_id(lib_id):
    """(source, origin_id) from a library id; source is None when the
    prefix is not a known one."""
    prefix, _, origin_id = (lib_id or "").partition(":")
    return PREFIX_SOURCE.get(prefix), origin_id


def _ledger_find_locked(source, origin_id):
    """The ledger entry for one track, or None. Caller holds
    state_lock."""
    for e in ledger:
        if e.get("source") == source and e.get("origin_id") == origin_id:
            return e
    return None


def _ledger_upsert_locked(source, origin_id, **fields):
    """Create or update the ledger entry for one track. Caller holds
    state_lock; the caller saves. Fields left as None in `fields`
    do not overwrite an existing value, so a sparse record (a
    history row has no artist) cannot blank out a fuller one."""
    entry = _ledger_find_locked(source, origin_id)
    if entry is None:
        entry = {"id": _library_id(source, origin_id),
                 "source": source, "origin_id": origin_id,
                 "title": "", "artist": "", "origin_url": "",
                 "downloaded_at": None, "deleted_at": None,
                 "state": "present", "inferred": False}
        ledger.append(entry)
    for k, v in fields.items():
        if v is not None:
            entry[k] = v
    return entry


def _ledger_record_present_locked(lib_entry):
    """Mark a track present after a successful download. Caller
    holds state_lock; the caller saves. This is the ONLY place a
    tombstone flips back: download completion, never enqueue."""
    source = lib_entry.get("source")
    _, origin_id = _split_library_id(lib_entry.get("id"))
    if not source or not origin_id:
        return None
    entry = _ledger_upsert_locked(
        source, origin_id,
        title=lib_entry.get("title") or None,
        artist=lib_entry.get("artist") or None,
        origin_url=lib_entry.get("origin_url") or None,
        downloaded_at=lib_entry.get("added_at") or now_iso(),
        state="present", inferred=False)
    # cleared explicitly: in _ledger_upsert_locked a None field means
    # "leave the existing value alone", which is the opposite of
    # what flipping a tombstone back to present needs.
    entry["deleted_at"] = None
    return entry


def record_download(lib_entry):
    """Ledger a successful download (present, tombstone cleared).
    process_job calls the locked variant inline with the library
    append; this wrapper is the same operation standalone."""
    with state_lock:
        _ledger_record_present_locked(lib_entry)
    save_ledger()


def _backfill_ledger_locked():
    """Fill in ledger entries for tracks downloaded before the
    ledger existed. Caller holds state_lock. Returns True when
    anything was added (the caller saves).

    Inference, stated plainly because it is inference:
    - a track in library.json was downloaded and is still here:
      present, downloaded_at = the entry's added_at.
    - a DONE job (in history.json, or still in the active queue
      awaiting the history sweep) whose track is NOT in the
      library was downloaded and is no longer here, so it is
      inferred deleted. the actual deletion time is unknowable
      after the fact: deleted_at is the backfill moment and
      inferred=true says so. (a done job implies a library entry
      once existed -- the entry is appended before the job is
      marked done -- so "done but not in library" really does
      mean the entry was removed, i.e. deleted.)
    - failed jobs prove nothing and are never backfilled.

    Backfill only ADDS entries that are missing; it never modifies
    an existing one. That is what makes it idempotent and keeps a
    tombstone from resurrecting on restart: after the first run
    every known track has an entry, so later runs add nothing,
    and a deleted track (gone from library and, post-1.2.0,
    purged from history) leaves no evidence that could re-create
    it as present. If ledger and library ever disagree (crash
    mid-delete, hand-edited files), enqueue resolves it by
    precedence -- library presence wins over a tombstone -- and
    the next delete or completed download rewrites the entry."""
    known = {(e.get("source"), e.get("origin_id")) for e in ledger}
    changed = False
    library_keys = set()
    for e in library:
        source = e.get("source")
        prefix_source, origin_id = _split_library_id(e.get("id"))
        source = source or prefix_source
        if not source or not origin_id:
            continue
        library_keys.add((source, origin_id))
        if (source, origin_id) in known:
            continue
        _ledger_upsert_locked(
            source, origin_id,
            title=e.get("title") or None,
            artist=e.get("artist") or None,
            origin_url=e.get("origin_url") or None,
            downloaded_at=e.get("added_at"),
            state="present", inferred=True)
        known.add((source, origin_id))
        changed = True
    # done jobs still in the queue are newer evidence than history
    # rows, so they are read first; history is newest-first, so the
    # first row seen for a track is its most recent download.
    done_rows = [j for j in queue if j.get("status") == "done"]
    done_rows += [j for j in history if j.get("status") == "done"]
    for j in done_rows:
        key = (j.get("source"), j.get("origin_id"))
        if not key[0] or not key[1]:
            continue
        if key in known or key in library_keys:
            continue
        _ledger_upsert_locked(
            key[0], key[1],
            title=j.get("title") or None,
            origin_url=j.get("origin_url") or None,
            downloaded_at=j.get("finished_at") or j.get("added_at"),
            deleted_at=now_iso(), state="deleted", inferred=True)
        known.add(key)
        changed = True
    return changed


def _parse_iso(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _history_prepend_locked(jobs):
    """Prepend job records to history, newest first, capped at
    HISTORY_CAP. Caller must hold state_lock."""
    ordered = sorted(
        jobs,
        key=lambda j: _parse_iso(j.get("finished_at"))
        or _parse_iso(j.get("added_at")) or _EPOCH,
        reverse=True)
    history[:] = ordered + history[:]
    del history[HISTORY_CAP:]


def sweep_done_to_history():
    """Move done jobs older than HISTORY_AGE_SECONDS from the active
    queue into history. Called on GET /api/queue read (the client
    polls the queue every 2s while /add is open, so the sweep happens
    naturally; no background thread). Only status done moves — failed
    jobs stay until retried or cleared, and queued / downloading /
    tagging jobs are never touched. A done job with no finished_at
    gets stamped with now (its completion time was never recorded)
    and stays — its age is unknown. Returns the number moved."""
    global queue
    now = datetime.now(timezone.utc)
    movers = []
    changed = False
    with state_lock:
        keep = []
        for j in queue:
            if j.get("status") != "done":
                keep.append(j)
                continue
            fin = _parse_iso(j.get("finished_at"))
            if fin is None:
                j["finished_at"] = now_iso()
                changed = True
                keep.append(j)
                continue
            if (now - fin).total_seconds() > HISTORY_AGE_SECONDS:
                movers.append(j)
            else:
                keep.append(j)
        if movers or changed:
            queue = keep
            _history_prepend_locked(movers)
    if movers or changed:
        save_queue()
        save_history()
    return len(movers)


def clear_done_to_history():
    """Move ALL done jobs in the active queue to history immediately,
    regardless of age. Returns the number moved."""
    global queue
    with state_lock:
        movers = [j for j in queue if j.get("status") == "done"]
        if movers:
            queue = [j for j in queue if j.get("status") != "done"]
            for j in movers:
                if _parse_iso(j.get("finished_at")) is None:
                    j["finished_at"] = now_iso()
            _history_prepend_locked(movers)
    if movers:
        save_queue()
        save_history()
    return len(movers)


def now_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# ---------------------------------------------------------------- helpers
def sanitize(name):
    name = re.sub(r'[/\\:*?"<>|]', "", name)
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:150]


SUFFIXES = [
    "official video", "official music video", "official audio",
    "official lyric video", "lyric video", "lyrics", "official lyrics",
    "audio", "music video", "4k remaster", "4k remastered", "remaster",
    "remastered", "remastered hd", "hd", "hq", "official hd video",
    "visualizer", "official visualizer",
]


def clean_title(t):
    """Strip trailing known parenthetical/bracket suffixes, repeatedly."""
    t = (t or "").strip()
    changed = True
    while changed:
        changed = False
        m = re.match(r"^(.*?)\s*[\(\[]\s*([^\)\]]+?)\s*[\)\]]\s*$", t)
        if m and m.group(2).strip().lower() in SUFFIXES:
            t = m.group(1).strip()
            changed = True
    return t


def split_artist_title(title, uploader):
    """Best-effort 'Artist - Title' split; fall back to uploader as artist."""
    t = clean_title(title)
    if " - " in t:
        artist, rest = t.split(" - ", 1)
        return artist.strip(), clean_title(rest)
    return (uploader or "").strip(), t


def _normalize_playlist_url(url):
    """SoundCloud set URLs need a trailing slash for yt-dlp's flat
    extractor (without it the set resolves to 0 tracks, Dec 9, 2026);
    tracking params (?si=...) are dropped. Other hosts untouched."""
    try:
        p = urllib.parse.urlparse((url or "").strip())
    except Exception:
        return url
    if "soundcloud.com" not in (p.netloc or "").lower():
        return url
    path = p.path or ""
    if re.search(r"/sets/[^/]+$", path):
        path = path + "/"
    return urllib.parse.urlunparse((p.scheme, p.netloc, path, "", "", ""))


def run(cmd, timeout=60, **kw):
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, **kw)


def yt_dlp_json(args, timeout=120):
    """Run yt-dlp --dump-json; return list of parsed JSON objects.
    Retries on 429 with backoff (logged); other failures return as-is."""
    # NOTE: no --no-playlist here: ytsearch/scsearch results ARE playlists
    # and --no-playlist makes yt-dlp hit YouTube's bot-check path.
    # warnings stay on (stderr; stdout is the json): they name the
    # cause when youtube walls the box, the error line alone doesn't.
    cmd = [YTDLP, "--dump-json", "--no-download"] + YTDLP_FLAGS + args
    p = None
    for attempt in range(3):
        p = run(cmd, timeout=timeout)
        err = (p.stderr or "").lower()
        if p.returncode == 0 or ("429" not in err and
                                 "too many requests" not in err):
            break
        wait = 5.0 * (2 ** attempt)
        print("rate-limit: yt-dlp 429, sleeping %.1fs (attempt %d/3)"
              % (wait, attempt + 1), flush=True)
        time.sleep(wait)
    if p.returncode != 0:
        for ln in (p.stderr or "").splitlines():
            ln = ln.strip()
            if ln.startswith(("WARNING:", "ERROR:")):
                print("yt-dlp: %s" % ln[:300], flush=True)
    out = []
    for line in (p.stdout or "").splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out, p


def music_audio_bytes():
    global _du_cache
    now = time.time()
    if now - _du_cache["ts"] < 60:
        return _du_cache["bytes"]
    try:
        p = run(["du", "-sb", AUDIO_ROOT], timeout=120)
        n = int(p.stdout.split()[0])
    except Exception:
        n = 0
    _du_cache = {"ts": now, "bytes": n}
    return n


def pace(host, min_wait, label):
    """Sleep so at least min_wait seconds pass between calls to one host.
    min_wait may be a (low, high) tuple for a randomized wait. Always logs."""
    if isinstance(min_wait, tuple):
        wait_for = random.uniform(*min_wait)
    else:
        wait_for = min_wait
    with _host_lock:
        last = _host_last.get(host, 0.0)
        wait = wait_for - (time.time() - last)
        if wait > 0:
            print("rate-limit: sleeping %.1fs before %s" % (wait, label),
                  flush=True)
            time.sleep(wait)
        _host_last[host] = time.time()


def fetch_with_retry(url, label, headers=None, data=None, timeout=30,
                     tries=4, expect_json=True):
    """GET (or POST when data is given) with 429/Retry-After + exponential
    backoff. Returns parsed JSON, raw bytes, or raises RuntimeError."""
    last_err = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, data=data,
                                         headers=headers or {})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            return json.loads(raw.decode("utf-8")) if expect_json else raw
        except urllib.error.HTTPError as e:
            body = e.read()[:200] if hasattr(e, "read") else b""
            if e.code == 429 or e.code >= 500:
                ra = e.headers.get("Retry-After") if e.headers else None
                try:
                    wait = float(ra) if ra else (2.0 * (2 ** attempt))
                except ValueError:
                    wait = 2.0 * (2 ** attempt)
                print("rate-limit: HTTP %d on %s, sleeping %.1fs "
                      "(attempt %d/%d)" % (e.code, label, wait, attempt + 1,
                                           tries), flush=True)
                time.sleep(wait)
                last_err = RuntimeError("HTTP %d from %s" % (e.code, label))
                continue
            raise RuntimeError("HTTP %d from %s: %s"
                               % (e.code, label, body.decode("utf-8", "replace")))
        except Exception as e:
            last_err = e
            wait = 2.0 * (2 ** attempt)
            print("rate-limit: %s failed (%r), sleeping %.1fs "
                  "(attempt %d/%d)" % (label, e, wait, attempt + 1, tries),
                  flush=True)
            time.sleep(wait)
    raise RuntimeError("%s failed after %d attempts: %r"
                       % (label, tries, last_err))


def lrclib_lookup(artist, title, duration):
    """LRCLIB plain + synced lyrics; None when nothing found. >=1s pacing.
    Tries the given artist/title first, then the common uploader pattern
    'Track - Artist' (title carrying the artist after the dash)."""
    if not artist or not title:
        return None
    cands = [(artist, title)]
    if " - " in title:
        left, right = title.rsplit(" - ", 1)
        cands.append((right.strip(), left.strip()))
    for cand_artist, cand_title in cands:
        pace("lrclib", 1.0,
             "LRCLIB lookup for %s - %s" % (cand_artist, cand_title))
        qs = urllib.parse.urlencode({
            "artist_name": cand_artist, "track_name": cand_title,
            "duration": int(duration) if duration else "",
        })
        try:
            data = fetch_with_retry(LRCLIB_API + "?" + qs,
                                    "LRCLIB %s - %s" % (cand_artist, cand_title),
                                    headers={"User-Agent": MB_UA}, tries=2)
        except Exception as e:
            print("lrclib: lookup failed for %s - %s: %r"
                  % (cand_artist, cand_title, e), flush=True)
            continue
        if data and data.get("plainLyrics"):
            return {"plain": data.get("plainLyrics") or "",
                    "synced": data.get("syncedLyrics") or ""}
    return None


def yt_auto_caption_lyrics(video_id):
    """Best-effort: YouTube auto-captions as plain lyrics. YouTube downloads
    are bot-blocked, so this is expected to fail; never raises."""
    tmpdir = os.path.join(TMP_DIR, "cap-" + video_id)
    try:
        os.makedirs(tmpdir, exist_ok=True)
        p = run([YTDLP, "--skip-download", "--write-auto-sub",
                 "--sub-lang", "en", "--sub-format", "vtt"] + YTDLP_FLAGS +
                ["-o", os.path.join(tmpdir, "cap.%(ext)s"),
                 "https://www.youtube.com/watch?v=" + video_id],
                timeout=90)
        if p.returncode != 0:
            return None
        for fn in os.listdir(tmpdir):
            if fn.endswith(".vtt"):
                text = open(os.path.join(tmpdir, fn),
                            encoding="utf-8", errors="replace").read()
                lines, seen = [], set()
                for line in text.splitlines():
                    line = line.strip()
                    if not line or line.startswith(("WEBVTT", "Kind:",
                                                    "Language:")) or \
                       "-->" in line or line[0:1].isdigit() and ":" in line:
                        continue
                    line = re.sub(r"<[^>]+>", "", line).strip()
                    if line and line not in seen:
                        seen.add(line)
                        lines.append(line)
                return "\n".join(lines) or None
    except Exception:
        return None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return None


# ---------------------------------------------------------------- suno
def suno_clip(clip_id):
    """Public clip metadata (no login, no credits)."""
    pace("suno", (2.0, 5.0), "Suno clip metadata for %s" % clip_id)
    return fetch_with_retry(SUNO_CLIP_API % clip_id,
                            "Suno clip %s" % clip_id,
                            headers={"User-Agent": SUNO_UA})


def suno_playlist(playlist_id):
    """Public playlist/album metadata; same endpoint serves both URL kinds."""
    pace("suno", (2.0, 5.0), "Suno playlist %s" % playlist_id)
    return fetch_with_retry(SUNO_PLAYLIST_API % playlist_id,
                            "Suno playlist %s" % playlist_id,
                            headers={"User-Agent": SUNO_UA})


def suno_rights(clip_id):
    """Decryption keys for one clip (no login, no credits)."""
    pace("suno", (2.0, 5.0), "Suno rights for %s" % clip_id)
    body = json.dumps({"content_params": {"content_id": clip_id,
                                          "content_type": "clip"}}).encode()
    return fetch_with_retry(
        SUNO_RIGHTS, "Suno rights %s" % clip_id,
        headers={"User-Agent": SUNO_UA, "Content-Type": "application/json",
                 "Origin": "https://suno.com",
                 "Referer": "https://suno.com/song/" + clip_id},
        data=body)


def _suno_unwrap(b64, user_key, content_id):
    from Crypto.Cipher import AES
    buf = __import__("base64").b64decode(b64)
    d = AES.new(user_key, AES.MODE_GCM, nonce=buf[:12])
    d.update(content_id.encode("utf-8"))
    return d.decrypt_and_verify(buf[12:-16], buf[-16:])


def suno_decrypt(enc, rights, clip_id):
    """Port of bulk-download.mjs: SHA-256(glt) + AES-256-GCM unwrap, then
    AES-128-CTR over the encrypted .m4a bytes."""
    import hashlib as _hl
    from Crypto.Cipher import AES
    user_key = _hl.sha256(rights["glt"].encode("utf-8")).digest()
    key = _suno_unwrap(rights["key"], user_key, clip_id)
    iv = _suno_unwrap(rights["iv"], user_key, clip_id)
    dec = AES.new(key, AES.MODE_CTR, nonce=b"",
                  initial_value=int.from_bytes(iv, "big"))
    return dec.decrypt(enc)


def seed_clip_ids():
    """Clip ids present in the seed Suno dirs (filenames contain [clip-id])."""
    ids = set()
    for d in SEED_DIRS:
        try:
            for fn in os.listdir(d):
                m = re.search(r"\[([0-9a-f-]{36})\]", fn)
                if m:
                    ids.add(m.group(1))
        except OSError:
            pass
    return ids


# ---------------------------------------------------------------- auth
def session_token():
    return hmac.new(SESSION_SECRET.encode(), b"tunes-add-session",
                    hashlib.sha256).hexdigest()


def authed(handler):
    # Machine bearer (casu-mcp) first: constant-time, only when set.
    if POND_MACHINE_TOKEN:
        auth = handler.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and hmac.compare_digest(
                auth[len("Bearer "):], POND_MACHINE_TOKEN):
            return True
    cookie = handler.headers.get("Cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith(COOKIE_NAME + "="):
            val = part[len(COOKIE_NAME) + 1:]
            return hmac.compare_digest(val, session_token())
    return False


# ---------------------------------------------------------------- tagging
def _norm_artist(s):
    s = (s or "").lower().strip()
    s = re.sub(r"^the\s+", "", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def artist_matches(native, candidate):
    """Guard against MusicBrainz/AcoustID returning a cover by another artist."""
    n, c = _norm_artist(native), _norm_artist(candidate)
    if not n or not c:
        return False
    return n == c or n in c or c in n


def _clean_title(artist, title):
    """Strip parenthetical/bracketed suffixes and a leading 'artist - '
    prefix from a native title, for MusicBrainz queries: the native
    title is often 'Artist - Title (Label123)' while MB stores just
    'Title'. Original case kept (the query side)."""
    t = (title or "").strip()
    t = re.sub(r"\([^)]*\)", " ", t)
    t = re.sub(r"\[[^\]]*\]", " ", t)
    a = (artist or "").strip()
    if a:
        t = re.sub(r"^" + re.escape(a) + r"\s*[-–—:]\s*", " ", t,
                   flags=re.IGNORECASE)
    return " ".join(t.split())


def _norm_title(artist, title):
    s = _clean_title(artist, title).lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def title_matches(native, candidate, artist=""):
    """Does an MB candidate title resemble the native title? Guards the
    text-search correction against accepting a completely different
    recording that happens to share the artist (Dec 9, 2026: the
    unquoted Lucene query for 'Smote - Bluebird (Offworld126)' matched
    'One Way Home (Smote remix)' at score 100 and overwrote the correct
    native tags). Substring or a 0.55 sequence ratio passes."""
    n = _norm_title(artist, native)
    c = _norm_title(artist, candidate)
    if not n or not c:
        return False
    if n == c or n in c or c in n:
        return True
    return difflib.SequenceMatcher(None, n, c).ratio() >= 0.55


def mb_search(artist, title):
    """MusicBrainz recording search; first score >= 75 hit whose artist
    matches AND whose title resembles the native title. The query uses
    quoted phrases of the cleaned title: an unquoted title lets Lucene
    special chars (-, parens) corrupt the query (Dec 9, 2026: the '-'
    in 'Smote - Bluebird' read as NOT Bluebird, so MB returned an
    unrelated Smote track at score 100)."""
    if not artist or not title:
        return None
    global _mb_last
    with _mb_lock:
        wait = 1.0 - (time.time() - _mb_last)
        if wait > 0:
            time.sleep(wait)
        _mb_last = time.time()
    q = ('artist:"%s" AND recording:"%s"'
         % (artist.replace("\\", "\\\\").replace('"', '\\"'),
            _clean_title(artist, title).replace("\\", "\\\\").replace('"', '\\"')))
    url = ("https://musicbrainz.org/ws/2/recording/?query="
           + urllib.parse.quote(q) + "&fmt=json&limit=5")
    req = urllib.request.Request(url, headers={"User-Agent": MB_UA})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        # MusicBrainz 503s transiently under load; one retry, then give up.
        if e.code != 503:
            return None
        time.sleep(1.5)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.load(r)
        except Exception:
            return None
    except Exception:
        return None
    # top hit is often a cover: scan the first few for a recording whose
    # artist actually matches AND whose title resembles the native one;
    # threshold 75, not 90 (the real recording often scores ~77 while
    # covers score 100 — their titles literally contain the artist name).
    for rec in (data.get("recordings") or []):
        if rec.get("score", 0) < 75:
            continue
        artist_name = None
        ac = rec.get("artist-credit") or []
        if ac:
            artist_name = ac[0].get("artist", {}).get("name")
        if not artist_matches(artist, artist_name):
            continue
        if not title_matches(title, rec.get("title"), artist):
            continue
        album, date = None, None
        rels = rec.get("releases") or []
        if rels:
            album = rels[0].get("title")
            date = rels[0].get("date")
        return {"artist": artist_name, "title": rec.get("title"),
                "album": album, "date": date}
    return None


def acoustid_lookup(mp3_path, expected_artist=None):
    """fpcalc + AcoustID; top recording score >= 0.7 -> MusicBrainz tags."""
    if not ACOUSTID_KEY:
        return None
    try:
        p = run(["fpcalc", "-json", mp3_path], timeout=60)
        fp = json.loads(p.stdout)
        duration, fingerprint = fp.get("duration"), fp.get("fingerprint")
        if not duration or not fingerprint:
            return None
    except Exception:
        return None
    body = urllib.parse.urlencode({
        "client": ACOUSTID_KEY, "meta": "recordings+releases",
        "duration": int(duration), "fingerprint": fingerprint,
    }).encode()
    req = urllib.request.Request(
        "https://api.acoustid.org/v2/lookup", data=body,
        headers={"User-Agent": MB_UA,
                 "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.load(r)
    except Exception:
        return None
    results = data.get("results") or []
    best = None
    for res in results:
        if res.get("score", 0) >= 0.7:
            recs = res.get("recordings") or []
            if recs:
                best = recs[0]
                break
    if not best:
        return None
    artists = best.get("artists") or []
    artist = artists[0].get("name") if artists else None
    # reject a fingerprint match on a cover by another artist
    if expected_artist and not artist_matches(expected_artist, artist):
        return None
    album, date = None, None
    rels = best.get("releases") or []
    if rels:
        album = rels[0].get("title")
        date = rels[0].get("date")
    return {"artist": artist, "title": best.get("title"),
            "album": album, "date": date}


# ---------------------------------------------------------------- worker
def set_job(job_id, **fields):
    with state_lock:
        for j in queue:
            if j["job_id"] == job_id:
                j.update(fields)
                break
    save_queue()


def find_job(job_id):
    with state_lock:
        for j in queue:
            if j["job_id"] == job_id:
                return dict(j)
    return None


class _Cancelled(Exception):
    """Raised inside process_job when /api/cancel flagged the job."""


def job_cancelled(job_id):
    """Live check: has /api/cancel flagged this job? Reads the queue,
    not the snapshot process_job was handed, so a cancel that lands
    mid-download is seen at the next phase boundary."""
    with state_lock:
        for j in queue:
            if j["job_id"] == job_id:
                return bool(j.get("cancelled"))
    return False


def _check_cancelled(job_id):
    if job_cancelled(job_id):
        raise _Cancelled(job_id)


def _remove_partial_files(source, origin_id):
    """Delete the mp3/jpg for one origin id, if present. Used by the
    failure path and the cancellation path alike: a job that never
    finished must not leave a partial file behind."""
    try:
        subdir = {"youtube": YT_DIR, "soundcloud": SC_DIR,
                  "suno": SUNO_DIR}[source]
        for fn in os.listdir(subdir):
            if fn.endswith("[" + origin_id + "].mp3") or \
               fn.endswith("[" + origin_id + "].jpg"):
                os.unlink(os.path.join(subdir, fn))
    except Exception:
        pass


def fetch_cover(thumb, subdir, stem, tmpdir, source):
    """Download cover art to <stem>.jpg; return (cover_url, jpg_path)."""
    if not thumb:
        return None, None
    try:
        raw = fetch_with_retry(thumb, "cover art",
                               headers={"User-Agent": MB_UA},
                               expect_json=False, timeout=30, tries=2)
        raw_path = os.path.join(tmpdir, "cover_raw")
        with open(raw_path, "wb") as f:
            f.write(raw)
        jpg_path = os.path.join(subdir, stem + ".jpg")
        p = run(["ffmpeg", "-y", "-v", "error", "-i", raw_path, jpg_path],
                timeout=60)
        if p.returncode == 0 and os.path.exists(jpg_path):
            os.chmod(jpg_path, 0o644)
            prefix = {"youtube": "/youtube/", "soundcloud": "/soundcloud/",
                      "suno": "/suno-added/"}[source]
            return (AUDIO_HOST + prefix +
                    urllib.parse.quote(os.path.basename(jpg_path)), jpg_path)
    except Exception as e:
        print("cover: failed for %s: %r" % (thumb, e), flush=True)
    return None, None


# ---- youtube wall circuit breaker (1.3.1, Dec 11, 2026) -------------
# youtube can wall this box at the player-API layer: every client
# (tv, tv_downgraded, web_safari, android_vr, visionos) gets HTTP 403
# on the player API JSON, with or without cookies, so yt-dlp sees only
# storyboard images and every download fails "requested format is not
# available". Dec 11 that burned a 323-job batch at ~13 jobs/min for
# 25 minutes -- hammering a wall only keeps the IP/session hot. So:
# after YT_WALL_THRESHOLD consecutive wall failures, youtube jobs stop
# being claimed for a pause (30m, doubling to a 4h cap); queued jobs
# stay queued, other sources keep flowing. When the pause expires one
# probe job is allowed through (half-open); success closes the
# breaker, another wall failure reopens it with the doubled pause.
# The breaker is in-memory only: a service restart resets it, which is
# fine -- the next wall failure streak reopens it within 5 jobs.
YT_WALL_THRESHOLD = 5
YT_WALL_PAUSE_START = 1800.0     # 30m
YT_WALL_PAUSE_CAP = 14400.0      # 4h
_yt_breaker = {"streak": 0, "open_until": 0.0,
               "pause": YT_WALL_PAUSE_START, "probing": False}

_YT_WALL_PATTERNS = (
    "requested format is not available",
    "only images are available",
    "sign in to confirm",
    "unable to download api page: http error 403",
)


def _is_youtube_wall(text):
    """True when yt-dlp output matches the player-API wall signature
    (formats withheld / bot-check), as opposed to a per-video failure
    like private/removed/age-gated."""
    low = (text or "").lower()
    return any(p in low for p in _YT_WALL_PATTERNS)


def _yt_claim_allowed_locked(now=None):
    """May a worker claim a youtube job right now? Caller holds
    state_lock. Half-open: the first claim after a pause expires is
    the probe; no other youtube job is claimed until it resolves."""
    now = time.time() if now is None else now
    if _yt_breaker["open_until"] > now:
        return False
    if _yt_breaker["streak"] >= YT_WALL_THRESHOLD:
        if _yt_breaker["probing"]:
            return False
        _yt_breaker["probing"] = True
    return True


def _yt_record_success():
    with state_lock:
        _yt_breaker.update(streak=0, open_until=0.0,
                           pause=YT_WALL_PAUSE_START, probing=False)


def _yt_record_failure(wall, now=None):
    """Record a youtube job failure. Wall failures count toward the
    breaker; a non-wall failure (private video etc.) is inconclusive
    for a half-open probe, so it just releases the probe slot."""
    now = time.time() if now is None else now
    with state_lock:
        _yt_breaker["probing"] = False
        if not wall:
            return None
        _yt_breaker["streak"] += 1
        if _yt_breaker["streak"] < YT_WALL_THRESHOLD:
            return None
        pause = _yt_breaker["pause"]
        _yt_breaker["open_until"] = now + pause
        _yt_breaker["pause"] = min(pause * 2, YT_WALL_PAUSE_CAP)
    print("youtube-wall: breaker open, pausing youtube jobs %.0fs "
          "(streak %d)" % (pause, _yt_breaker["streak"]), flush=True)
    return pause


def _yt_breaker_status(now=None):
    now = time.time() if now is None else now
    with state_lock:
        open_until = _yt_breaker["open_until"]
        return {
            "open": open_until > now,
            "cooldown_until": (datetime.fromtimestamp(
                open_until, timezone.utc).isoformat().replace(
                    "+00:00", "Z") if open_until > now else None),
            "wall_streak": _yt_breaker["streak"],
        }


def process_job(job):
    job_id = job["job_id"]
    source = job["source"]
    origin_id = job["origin_id"]
    tmpdir = os.path.join(TMP_DIR, job_id)
    try:
        set_job(job_id, status="downloading")
        _check_cancelled(job_id)
        os.makedirs(tmpdir, exist_ok=True)
        lyrics_plain = ""
        lyrics_synced = ""
        if source == "suno":
            # Suno: public clip API + no-credit decrypt route
            # (bulk-download.mjs, ported to pycryptodome)
            clip_id = origin_id
            clip = suno_clip(clip_id)
            md = clip.get("metadata") or {}
            artist = clip.get("display_name") or clip.get("handle") or ""
            title = clip.get("title") or ""
            album = job.get("album") or ""
            date = (clip.get("created_at") or "")[:4]
            genre = (md.get("tags") or "").strip()
            lyrics_plain = (md.get("prompt") or "").strip()
            thumb = clip.get("image_large_url") or clip.get("image_url")
            origin_url = "https://suno.com/song/" + clip_id
            duration_hint = md.get("duration")
            info = {"duration": duration_hint}
            with state_lock:
                if any(e.get("id") == "suno:" + clip_id for e in library):
                    raise RuntimeError("already in library")
            if clip_id in seed_clip_ids():
                raise RuntimeError("already in seed library")
            stem = sanitize("%s - %s [%s]" % (artist or "Unknown Artist",
                                              title or clip_id, clip_id))
            subdir = SUNO_DIR
            os.makedirs(subdir, exist_ok=True)
            mp3_path = os.path.join(subdir, stem + ".mp3")
            if not os.path.exists(mp3_path):
                pace("suno", (2.0, 5.0), "Suno stream for %s" % clip_id)
                enc = fetch_with_retry(
                    SUNO_STREAM % clip_id, "Suno stream %s" % clip_id,
                    headers={"User-Agent": SUNO_UA},
                    expect_json=False, timeout=120)
                rights = suno_rights(clip_id)
                plain = suno_decrypt(enc, rights, clip_id)
                tmp_m4a = os.path.join(tmpdir, "audio.m4a")
                with open(tmp_m4a, "wb") as f:
                    f.write(plain)
                p = run(["ffmpeg", "-y", "-v", "error", "-i", tmp_m4a,
                         "-vn", "-codec:a", "libmp3lame", "-b:a", "192k",
                         mp3_path], timeout=300)
                if p.returncode != 0 or not os.path.exists(mp3_path):
                    raise RuntimeError("ffmpeg failed: " +
                                       (p.stderr or "")[:200])
            os.chmod(mp3_path, 0o644)
            cover_url, jpg_path = fetch_cover(thumb, subdir, stem, tmpdir,
                                              source)
        else:
            if source == "youtube":
                url = "https://www.youtube.com/watch?v=" + origin_id
            else:
                url = job.get("origin_url") or ("https://soundcloud.com/" + origin_id)
            # 1. download best audio + metadata
            out_tmpl = os.path.join(tmpdir, "audio.%(ext)s")
            # no --no-warnings: the warnings are where yt-dlp names
            # the real cause (player-API 403, bot-check, SABR) while
            # the final error only says "requested format is not
            # available" (Dec 11, 2026 -- that hid the root cause of
            # a 323-job failure batch). stderr is captured, so the
            # warnings cost nothing and get logged on failure below.
            cmd = [YTDLP, "--no-playlist"] + YTDLP_FLAGS + [
                   "-f", "bestaudio/best", "--write-info-json",
                   "-o", out_tmpl, url]
            p = None
            for attempt in range(3):
                try:
                    p = run(cmd, timeout=600)
                except subprocess.TimeoutExpired:
                    raise RuntimeError("download timed out")
                err = (p.stderr or "").lower()
                if p.returncode == 0 or ("429" not in err and
                                         "too many requests" not in err):
                    break
                wait = 10.0 * (2 ** attempt)
                print("rate-limit: yt-dlp download 429, sleeping %.1fs "
                      "(attempt %d/3)" % (wait, attempt + 1), flush=True)
                time.sleep(wait)
            # the download phase is over; a cancel that landed while
            # yt-dlp was running aborts here, before any failure
            # handling turns it into a failed job instead.
            _check_cancelled(job_id)
            if p.returncode != 0:
                lines = [ln.strip() for ln in
                         (p.stderr or "").splitlines() if ln.strip()]
                for ln in lines:
                    if ln.startswith(("WARNING:", "ERROR:")):
                        print("yt-dlp: %s" % ln[:300], flush=True)
                warn = next((ln for ln in lines
                             if ln.startswith("WARNING:")), "")
                err = lines[-1] if lines else "yt-dlp failed"
                msg = "download failed: " + err[:160]
                if warn:
                    msg += " | " + warn[:120]
                raise RuntimeError(msg[:290])
            info_path = os.path.join(tmpdir, "audio.info.json")
            info = {}
            if os.path.exists(info_path):
                with open(info_path) as f:
                    info = json.load(f)
            audio_file = None
            for fn in os.listdir(tmpdir):
                if fn.startswith("audio.") and not fn.endswith(".info.json"):
                    audio_file = os.path.join(tmpdir, fn)
                    break
            if not audio_file:
                raise RuntimeError("no audio file downloaded")

            # 2. native metadata
            if source == "youtube":
                artist, title = split_artist_title(info.get("title", ""),
                                                   info.get("uploader", ""))
                album = ""
                date = (info.get("upload_date") or "")[:4]
                genre = ""
                thumb = info.get("thumbnail")
                origin_url = url
            else:
                artist = info.get("artist") or info.get("uploader") or ""
                title = info.get("title") or ""
                album = info.get("album") or ""
                date = (info.get("upload_date") or "")[:4]
                genre = info.get("genre") or ""
                thumb = info.get("thumbnail")
                origin_url = info.get("webpage_url") or url

            # 3. ffmpeg -> mp3 192k, final filename
            stem = sanitize("%s - %s [%s]" % (artist or "Unknown Artist",
                                              title or origin_id, origin_id))
            subdir = YT_DIR if source == "youtube" else SC_DIR
            os.makedirs(subdir, exist_ok=True)
            mp3_path = os.path.join(subdir, stem + ".mp3")
            if os.path.exists(mp3_path):
                # same origin id in the name: reuse, do not overwrite
                pass
            else:
                p = run(["ffmpeg", "-y", "-v", "error", "-i", audio_file,
                         "-vn", "-codec:a", "libmp3lame", "-b:a", "192k",
                         mp3_path], timeout=300)
                if p.returncode != 0 or not os.path.exists(mp3_path):
                    raise RuntimeError("ffmpeg failed: " + (p.stderr or "")[:200])
            os.chmod(mp3_path, 0o644)

            # 4. cover art
            cover_url, jpg_path = fetch_cover(thumb, subdir, stem, tmpdir,
                                              source)

        # 5. tagging: native -> fingerprint (if key) -> MB search
        # a cancel that landed during download/ffmpeg aborts here,
        # before any tagging work or library write.
        _check_cancelled(job_id)
        set_job(job_id, status="tagging")
        tag_source = "native"
        tags = {"artist": artist, "title": title, "album": album,
                "date": date, "genre": genre}
        fp = acoustid_lookup(mp3_path, artist) if ACOUSTID_KEY else None
        if fp and (fp.get("artist") or fp.get("title")):
            tag_source = "fingerprint"
            for k in ("artist", "title", "album", "date"):
                if fp.get(k):
                    tags[k] = fp[k]
        else:
            mb = mb_search(artist, title)
            if mb and (mb.get("artist") or mb.get("title")):
                tag_source = "musicbrainz-search"
                for k in ("artist", "title", "album", "date"):
                    if mb.get(k):
                        tags[k] = mb[k]
        set_job(job_id, tag_source=tag_source)

        # duration first: the LRCLIB lookup uses it
        duration = None
        try:
            from mutagen.mp3 import MP3
            duration = int(MP3(mp3_path).info.length)
        except Exception:
            duration = info.get("duration")

        # lyrics: Suno lyrics come from Suno metadata; yt/sc via LRCLIB
        # (YouTube auto-captions as a best-effort fallback)
        if source != "suno":
            lr = lrclib_lookup(tags["artist"] or artist,
                               tags["title"] or title, duration)
            if lr:
                lyrics_plain, lyrics_synced = lr["plain"], lr["synced"]
                print("lyrics: LRCLIB hit for %s - %s (%d plain chars, "
                      "%d synced lines)"
                      % (tags["artist"], tags["title"], len(lyrics_plain),
                         lyrics_synced.count("\n") + 1 if lyrics_synced else 0),
                      flush=True)
            elif source == "youtube":
                cap = yt_auto_caption_lyrics(origin_id)
                if cap:
                    lyrics_plain = cap
                    print("lyrics: YouTube auto-captions for %s" % origin_id,
                          flush=True)

        from mutagen.easyid3 import EasyID3
        from mutagen.id3 import ID3, COMM, USLT
        try:
            audio = EasyID3(mp3_path)
        except Exception:
            audio = EasyID3()
            audio.save(mp3_path)
            audio = EasyID3(mp3_path)
        if tags["title"]:
            audio["title"] = tags["title"]
        if tags["artist"]:
            audio["artist"] = tags["artist"]
        audio["album"] = tags["album"] or ""
        if tags["date"]:
            audio["date"] = tags["date"]
        if tags["genre"]:
            audio["genre"] = tags["genre"]
        audio.save()
        id3 = ID3(mp3_path)
        id3.add(COMM(encoding=3, lang="eng", desc="", text=origin_url))
        if lyrics_plain:
            id3.add(USLT(encoding=3, lang="eng", desc="",
                         text=lyrics_plain))
        id3.save()

        entry = {
            "id": ({"youtube": "yt:", "soundcloud": "sc:",
                    "suno": "suno:"}[source]) + origin_id,
            "title": tags["title"] or title or origin_id,
            "artist": tags["artist"] or artist or "",
            "album": tags["album"] or album or "",
            "duration": duration,
            "audio_url": AUDIO_HOST + ({"youtube": "/youtube/",
                                        "soundcloud": "/soundcloud/",
                                        "suno": "/suno-added/"}[source]) +
                         urllib.parse.quote(os.path.basename(mp3_path)),
            "cover_url": cover_url,
            "added_at": now_iso(),
            "origin_url": origin_url,
            "source": source,
            "lyrics": lyrics_plain,
            "synced_lyrics": lyrics_synced,
        }
        # last gate: a cancel that landed during tagging must not
        # leave a finished entry behind.
        _check_cancelled(job_id)
        with state_lock:
            if not any(e["id"] == entry["id"] for e in library):
                library.append(entry)
            # ledger the successful download in the same breath
            # (1.2.0): present, tombstone cleared. completion is
            # the only thing that flips a tombstone back -- an
            # explicit redownload that fails or is cancelled below
            # leaves the deleted state standing.
            _ledger_record_present_locked(entry)
        save_library()
        save_ledger()
        set_job(job_id, status="done", finished_at=now_iso(),
                tag_source=tag_source)
        if source == "youtube":
            _yt_record_success()
    except _Cancelled:
        # cancelled: drop the job from the queue entirely and delete
        # any partial output, same as the failure path. the tmpdir
        # goes away in the finally below.
        with state_lock:
            queue[:] = [j for j in queue if j["job_id"] != job_id]
        save_queue()
        _remove_partial_files(source, origin_id)
        if source == "youtube":
            _yt_record_failure(wall=False)
        print("cancelled: job %s abandoned" % job_id, flush=True)
    except Exception as e:
        set_job(job_id, status="failed", error=str(e)[:300],
                finished_at=now_iso())
        if source == "youtube":
            _yt_record_failure(wall=_is_youtube_wall(str(e)))
        # no ledger write on failure (1.2.0): a failed download is
        # not "handled" -- it stays retryable, and a tombstone an
        # explicit redownload was trying to lift stays deleted.
        # clean partial output: remove mp3/jpg for this origin id
        _remove_partial_files(source, origin_id)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


MAX_WORKERS = 3   # bounded concurrency (oz, Dec 9, 2026): a few jobs at
                    # once, never an extraordinary amount; tune as needed


def worker_loop():
    while True:
        job = None
        with state_lock:
            for j in queue:
                if j["status"] != "queued":
                    continue
                if j.get("source") == "youtube" and \
                        not _yt_claim_allowed_locked():
                    # youtube wall breaker open (or half-open probe
                    # in flight): leave youtube jobs queued, keep
                    # claiming other sources behind them.
                    continue
                # claim atomically so two workers never take one job
                j["status"] = "downloading"
                job = dict(j)
                break
        if job:
            save_queue()
            process_job(job)
            print("rate-limit: sleeping 5.0s cooldown before next job",
                  flush=True)
            time.sleep(5)
        else:
            time.sleep(2)


def _default_origin_url(source, origin_id):
    """The canonical track url for a source + origin id, used when a
    batch entry omits url. Same shapes the single-track and
    playlist paths construct."""
    if source == "youtube":
        return "https://www.youtube.com/watch?v=" + origin_id
    if source == "suno":
        return "https://suno.com/song/" + origin_id
    return "https://soundcloud.com/" + origin_id


def _validate_batch_entries(data):
    """Validate a batch-enqueue body {source, entries: [{id, title,
    url, album?}]} (1.3.0) into (source, entries, error). Exactly
    one of entries / error is set; on error the caller queues
    nothing and answers 400 with the error string.

    The contract is deliberately narrow: one source per batch
    (required, must be known -- unlike the single-track path there
    is no url to infer it from and no silent youtube default),
    entries a non-empty list of at most BATCH_ENTRIES_MAX dicts,
    each with a non-empty string id. title / url / album are
    optional strings; url defaults per source from the id. Extra
    keys on an entry are ignored (entry lists in the wild carry
    e.g. a per-entry source; the top-level source is authoritative
    for the whole batch). Duplicates within the batch are NOT
    rejected here: _plan_enqueue already classifies a duplicate id
    once and counts extra copies in skipped, same as a playlist
    expansion containing the same track twice."""
    source = data.get("source")
    if source not in KNOWN_SOURCES:
        return None, None, "source must be one of: " + ", ".join(
            KNOWN_SOURCES)
    raw = data.get("entries")
    if not isinstance(raw, list) or not raw:
        return None, None, "entries must be a non-empty list"
    if len(raw) > BATCH_ENTRIES_MAX:
        return None, None, "entries list too large (max %d)" % (
            BATCH_ENTRIES_MAX)
    entries = []
    for i, e in enumerate(raw):
        if not isinstance(e, dict):
            return None, None, "entries[%d] must be an object" % i
        origin_id = e.get("id")
        if not isinstance(origin_id, str) or not origin_id.strip():
            return None, None, (
                "entries[%d].id must be a non-empty string" % i)
        origin_id = origin_id.strip()
        entry = {"id": origin_id}
        for field in ("title", "url", "album"):
            value = e.get(field)
            if value is None:
                value = ""
            if not isinstance(value, str):
                return None, None, (
                    "entries[%d].%s must be a string" % (i, field))
            entry[field] = value
        if not entry["url"]:
            entry["url"] = _default_origin_url(source, origin_id)
        entries.append(entry)
    return source, entries, None


def _plan_enqueue(entries, source, present_keys, active_keys, seed_ids,
                  deleted, explicit):
    """Classify one submission's expanded entries against what is
    already handled, BEFORE the batch cap applies (oz, Dec 11, 2026).

    entries: [{"id", "title", "url"}] from a playlist expansion or a
    single-track submission. present_keys / active_keys: sets of
    (source, origin_id) in the library / in the queue as queued,
    downloading or tagging. seed_ids: suno seed clip ids (present
    in the seed library). deleted: {(source, origin_id): ledger
    entry} for tombstoned tracks. explicit: the caller says this
    one track was deliberately picked (see _enqueue); it bypasses
    the tombstone skip, and only ever for a single-entry submission
    -- a bulk submission cannot consent on behalf of every track
    in it, so the flag is ignored when len(entries) != 1.

    Returns (to_queue, counts): to_queue is the entries to turn
    into jobs (at most PLAYLIST_BATCH_CAP); counts has
      queued          len(to_queue)
      skipped         entries not queued for a filter reason
                      (present, already queued, deleted, duplicate
                      within the submission, or no id) -- truncated
                      entries are NOT counted here
      skipped_present unique tracks already here (library or seed)
      truncated       unique queueable tracks left over past the
                      batch cap; resubmit to page to them
      skipped_deleted unique tombstoned tracks, as
                      {id, title, source, origin_url} where id is
                      the ORIGIN id -- exactly what an explicit
                      redownload submission sends back
    Filtering runs over the whole expansion, not just the first
    batch, so skipped_present / skipped_deleted describe the whole
    playlist even when the cap fills early."""
    bypass_deleted = bool(explicit) and len(entries) == 1
    to_queue = []
    skipped = 0
    skipped_present = 0
    truncated = 0
    skipped_deleted = []
    seen = set()
    for e in entries:
        origin_id = e.get("id")
        if not origin_id:
            skipped += 1
            continue
        key = (source, origin_id)
        if key in seen:
            # duplicate within one submission: the first occurrence
            # already classified it; this one is just skipped.
            skipped += 1
            continue
        seen.add(key)
        if key in present_keys or origin_id in seed_ids:
            skipped += 1
            skipped_present += 1
            continue
        if key in active_keys:
            skipped += 1
            continue
        tombstone = deleted.get(key)
        if tombstone is not None and not bypass_deleted:
            skipped += 1
            skipped_deleted.append({
                "id": origin_id,
                "title": tombstone.get("title") or e.get("title") or "",
                "source": source,
                "origin_url": tombstone.get("origin_url")
                              or e.get("url") or "",
            })
            continue
        if len(to_queue) >= PLAYLIST_BATCH_CAP:
            truncated += 1
            continue
        to_queue.append(e)
    counts = {"queued": len(to_queue), "skipped": skipped,
              "skipped_present": skipped_present,
              "truncated": truncated,
              "skipped_deleted": skipped_deleted}
    return to_queue, counts


# ---------------------------------------------------------------- HTTP
# cors allowlist, from CORS_ORIGINS (comma-separated origins). an entry
# supports a `*` glob for one dns-label segment (`*` = [a-z0-9-]+), so
# `https://player-*.vercel.app` covers every player preview deploy.
# the default reproduces the old hardcoded regex exactly.
_DEFAULT_CORS_ORIGINS = [
    "https://tunes.casuconsulto.click",
    "https://audio.casuconsulto.click",
    "https://player-phi-ochre.vercel.app",
    "https://player-*.vercel.app",
]


def _origin_regex(origins):
    parts = []
    for o in origins:
        o = o.strip()
        if o:
            parts.append(re.escape(o).replace(r"\*", "[a-z0-9-]+"))
    return re.compile(r"^(" + "|".join(parts) + r")$")


_cors_origins = ENV.get("CORS_ORIGINS", "")
ALLOWED_ORIGIN_RE = _origin_regex(
    [o for o in _cors_origins.split(",") if o.strip()]
    or _DEFAULT_CORS_ORIGINS)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args), flush=True)

    # -- response helpers
    def _cors(self):
        origin = self.headers.get("Origin", "")
        if origin and ALLOWED_ORIGIN_RE.match(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Vary", "Origin")

    def _json(self, code, obj, extra_headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw.decode() or "{}")
        except Exception:
            return {}

    def _require_auth(self):
        if not authed(self):
            # drain the body first: an unread body poisons the
            # keep-alive connection (caddy reuses backend connections,
            # so the leftover bytes get parsed as the next request
            # line and that request 501s). the response is still 401.
            self._body()
            self._json(401, {"error": "unauthorized"})
            return False
        return True

    # -- routes
    def do_OPTIONS(self):
        origin = self.headers.get("Origin", "")
        self.send_response(204)
        if origin and ALLOWED_ORIGIN_RE.match(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Access-Control-Allow-Methods",
                             "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, Authorization")
            self.send_header("Vary", "Origin")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        try:
            self._do_GET()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print("GET error: %r" % e, flush=True)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def _do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if path == "/api/status":
            return self._status()
        if path == "/api/library.json":
            with state_lock:
                lib = sorted(library, key=lambda e: e.get("added_at", ""))
            return self._json(200, lib)
        if path == "/api/login":
            return self._json(200, {"ok": True, "message": "POST passcode to log in"})
        if path == "/api/search":
            if not self._require_auth():
                return
            return self._search(qs)
        if path == "/api/queue":
            if not self._require_auth():
                return
            sweep_done_to_history()
            with state_lock:
                jobs = sorted(queue, key=lambda j: j.get("added_at", ""),
                              reverse=True)
            return self._json(200, jobs)
        if path == "/api/history":
            if not self._require_auth():
                return
            with state_lock:
                hist = list(history)
            return self._json(200, hist)
        self._json(404, {"error": "not found"})

    def do_POST(self):
        try:
            self._do_POST()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print("POST error: %r" % e, flush=True)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def _do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path == "/api/login":
            return self._login()
        if path == "/api/enqueue":
            if not self._require_auth():
                return
            return self._enqueue()
        if path == "/api/retry":
            if not self._require_auth():
                return
            return self._retry()
        if path == "/api/delete":
            if not self._require_auth():
                return
            return self._delete()
        if path == "/api/cancel":
            if not self._require_auth():
                return
            return self._cancel()
        if path == "/api/clear-done":
            if not self._require_auth():
                return
            return self._clear_done()
        # unknown path: drain the body for the same keep-alive reason
        # as _require_auth (an unread body poisons the connection).
        self._body()
        self._json(404, {"error": "not found"})

    def _status(self):
        usage = shutil.disk_usage(AUDIO_ROOT)
        with state_lock:
            counts = {"queued": 0, "downloading": 0, "done": 0, "failed": 0}
            for j in queue:
                s = j.get("status")
                if s in ("queued",):
                    counts["queued"] += 1
                elif s in ("downloading", "tagging"):
                    counts["downloading"] += 1
                elif s == "done":
                    counts["done"] += 1
                elif s == "failed":
                    counts["failed"] += 1
        self._json(200, {
            "version": VERSION,
            "max_workers": MAX_WORKERS,
            "disk": {"total_bytes": usage.total, "free_bytes": usage.free,
                     "used_bytes": usage.used,
                     "music_audio_bytes": music_audio_bytes()},
            "queue": counts,
            "youtube_wall": _yt_breaker_status(),
        })

    def _login(self):
        data = self._body()
        pw = data.get("passcode", "")
        digest = hashlib.sha256(pw.encode()).hexdigest()
        if not PASSCODE_SHA256 or not hmac.compare_digest(digest, PASSCODE_SHA256):
            return self._json(401, {"error": "bad passcode"})
        headers = {
            "Set-Cookie": "%s=%s; HttpOnly; Secure; SameSite=None; Path=/; "
                          "Max-Age=%d" % (COOKIE_NAME, session_token(), 30 * 86400)
        }
        self._json(200, {"ok": True}, extra_headers=headers)

    def _search(self, qs):
        q = (qs.get("q") or [""])[0].strip()
        source = (qs.get("source") or ["youtube"])[0]
        # paged search: offset/limit slice the result list (the /add
        # omni-box loads more instead of fetching everything up front).
        # yt-dlp search has no cursor — a page past the first is a fresh
        # search for offset+limit results, sliced with --playlist-items
        # (verified Dec 9, 2026: ytsearch20 + items 11-20 returns exactly
        # the second page for both youtube and soundcloud).
        try:
            offset = max(0, int((qs.get("offset") or ["0"])[0]))
        except ValueError:
            offset = 0
        try:
            limit = min(20, max(1, int((qs.get("limit") or ["10"])[0])))
        except ValueError:
            limit = 10
        offset = min(offset, 190)
        if not q:
            return self._json(400, {"error": "missing q"})
        if source == "suno":
            # Suno search needs a signed-in session: suno.com/search
            # redirects to sign-in and the public search API returns empty
            # results without auth (verified Dec 9, 2026). URL paste is
            # the supported route for Suno.
            return self._json(501, {"error": "suno search needs a signed-in "
                                            "session; paste a suno.com song, "
                                            "playlist or album URL instead"})
        if source == "soundcloud":
            term = "scsearch%d:" % (offset + limit) + q
        else:
            term = "ytsearch%d:" % (offset + limit) + q
        args = ["--flat-playlist", term]
        if offset:
            args += ["--playlist-items", "%d-%d" % (offset + 1, offset + limit)]
        try:
            results, p = yt_dlp_json(args, timeout=40)
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": "search timed out"})
        if p.returncode != 0 and not results:
            err = (p.stderr or "").lower()
            if "429" in err or "too many requests" in err:
                return self._json(429, {"error": "youtube rate-limited, retry in a bit"})
            return self._json(502, {"error": "search failed"})
        out = []
        for r in results[:10]:
            thumb = r.get("thumbnail")
            if not thumb:
                thumbs = r.get("thumbnails") or []
                if thumbs:
                    thumb = thumbs[-1].get("url")
            out.append({
                "id": r.get("id"),
                "title": r.get("title"),
                "uploader": r.get("uploader") or r.get("channel"),
                "duration": r.get("duration"),
                "thumbnail": thumb,
                "url": r.get("webpage_url"),
            })
        self._json(200, out)

    def _enqueue(self):
        data = self._body()
        source = data.get("source", "youtube")
        origin_id = data.get("id")
        title = data.get("title", "")
        origin_url = data.get("url") or data.get("origin_url") or ""
        playlist_url = data.get("playlist_url")
        entries = []
        album_name = ""
        # batch enqueue (1.3.0): {source, entries: [{id, title,
        # url}]} -- the caller already knows the tracks, so there
        # is NO lookup here at all (see BATCH_ENTRIES_MAX). the
        # entries shape is exclusive: combining it with
        # playlist_url or a single id is ambiguous, reject it
        # rather than guess which the caller meant.
        is_batch = "entries" in data
        if is_batch:
            if playlist_url or origin_id:
                return self._json(400, {"error":
                    "entries cannot be combined with playlist_url "
                    "or id"})
            source, entries, error = _validate_batch_entries(data)
            if error:
                return self._json(400, {"error": error})
        # the URL itself is the authority on source: a pasted suno /
        # soundcloud / youtube URL must not be processed as whatever
        # source the dropdown happened to hold.
        if playlist_url:
            _u = playlist_url.lower()
            if "suno.com" in _u:
                source = "suno"
            elif "soundcloud.com" in _u:
                source = "soundcloud"
            elif "youtube.com" in _u or "youtu.be" in _u:
                source = "youtube"
        if is_batch:
            pass  # entries already validated above; no lookup
        elif source == "suno" and playlist_url:
            m = re.search(r"suno\.com/(?:playlist|album)/([0-9a-f-]{36})",
                          playlist_url)
            if m:
                try:
                    pl = suno_playlist(m.group(1))
                except Exception as e:
                    return self._json(502, {"error": "suno playlist lookup failed: %s"
                                            % str(e)[:200]})
                album_name = pl.get("name") or ""
                for pc in pl.get("playlist_clips") or []:
                    c = pc.get("clip") or {}
                    if c.get("id"):
                        entries.append({"id": c["id"], "title": c.get("title", ""),
                                        "url": "https://suno.com/song/" + c["id"]})
            else:
                # a single suno song URL (or a bare clip id) pasted in the
                # playlist box: one job, not a playlist lookup.
                m2 = re.search(r"([0-9a-f-]{36})", playlist_url)
                if m2 and ("suno.com" in playlist_url.lower()
                           or re.fullmatch(r"[0-9a-f-]{36}",
                                           playlist_url.strip())):
                    entries.append({"id": m2.group(1), "title": "",
                                    "url": "https://suno.com/song/" + m2.group(1)})
                else:
                    return self._json(400, {"error": "not a suno song, playlist or album URL"})
        elif playlist_url:
            playlist_url = _normalize_playlist_url(playlist_url)
            try:
                results, p = yt_dlp_json(["--flat-playlist", playlist_url],
                                         timeout=120)
            except subprocess.TimeoutExpired:
                return self._json(504, {"error": "playlist lookup timed out"})
            if not results and not playlist_url.endswith("/"):
                # some extractors (soundcloud sets) only resolve the
                # playlist with a trailing slash; one retry, not a loop.
                try:
                    results, p = yt_dlp_json(["--flat-playlist", playlist_url + "/"],
                                             timeout=120)
                except subprocess.TimeoutExpired:
                    return self._json(504, {"error": "playlist lookup timed out"})
            if p.returncode != 0 and not results:
                err = (p.stderr or "").lower()
                if "429" in err:
                    return self._json(429, {"error": "youtube rate-limited, retry in a bit"})
                return self._json(502, {"error": "playlist lookup failed"})
            # no [:200] slice here (1.2.0): the 200 cap is a
            # per-submission batch applied AFTER filtering in
            # _plan_enqueue, so the whole expansion is classified
            # and resubmitting pages through the rest.
            for r in results:
                entries.append({"id": r.get("id"),
                                "title": r.get("title", ""),
                                "url": r.get("webpage_url", "")})
        elif origin_id:
            if source == "suno":
                m = re.search(r"([0-9a-f-]{36})",
                              (origin_id or "") + " " + (origin_url or ""))
                if not m:
                    return self._json(400, {"error": "not a suno clip id or song URL"})
                origin_id = m.group(1)
                origin_url = "https://suno.com/song/" + origin_id
            entries.append({"id": origin_id, "title": title, "url": origin_url})
        else:
            return self._json(400, {"error":
                "missing id, playlist_url or entries"})
        # explicit (1.2.0): "this one track, deliberately" -- the
        # ui sends it for a single search-result queue click and for
        # the redownload button on a skipped-deleted flag, and does
        # NOT send it for multi-select batches or playlist urls.
        # the server cannot tell a multi-select item from a single
        # click (both are one {source, id} call per track), so the
        # flag is the distinction; without it every path filters
        # tombstoned tracks out. _plan_enqueue honours it only for
        # a single-entry submission, so sending it with a playlist
        # url is safe: a one-track expansion (a pasted song link)
        # counts as deliberate, a real playlist stays filtered.
        explicit = bool(data.get("explicit"))
        if is_batch:
            # a batch is bulk by construction, even a one-entry
            # batch: it never bypasses tombstones, so explicit is
            # ignored for the entries shape (documented in the
            # README). bringing a deleted track back stays an
            # explicit single-track submission.
            explicit = False
        seed_ids = seed_clip_ids() if source == "suno" else set()
        with state_lock:
            present_keys = set()
            for e in library:
                e_source = e.get("source")
                prefix_source, origin_id = _split_library_id(e.get("id"))
                e_source = e_source or prefix_source
                if e_source and origin_id:
                    present_keys.add((e_source, origin_id))
            active_keys = {(j["source"], j["origin_id"]) for j in queue
                           if j.get("status") in ("queued", "downloading",
                                                  "tagging")}
            deleted = {(e.get("source"), e.get("origin_id")): dict(e)
                       for e in ledger if e.get("state") == "deleted"}
            to_queue, counts = _plan_enqueue(
                entries, source, present_keys, active_keys, seed_ids,
                deleted, explicit)
            for e in to_queue:
                queue.append({
                    "job_id": "%s-%s" % (
                        int(time.time() * 1000),
                        hashlib.sha256(
                            (source + e["id"]).encode()).hexdigest()[:8]),
                    "source": source, "origin_id": e["id"],
                    "title": e.get("title", ""),
                    "origin_url": e.get("url", ""),
                    # batch entries may carry their own album
                    # (additive, optional); playlist expansion
                    # stamps the playlist/album name on every job.
                    "album": e.get("album") or album_name,
                    "status": "queued", "error": None,
                    "added_at": now_iso(), "finished_at": None,
                    "tag_source": None,
                })
        save_queue()
        # additive response fields (1.2.0): truncated /
        # skipped_present / skipped_deleted ride along on every
        # enqueue response; the pre-1.2.0 fields keep their meaning.
        if playlist_url or is_batch:
            # counts only, no status: status is the single-track
            # shape's field, and a batch answers like a playlist.
            return self._json(200, counts)
        if counts["queued"] == 0:
            # "deleted" (new) vs "already" (unchanged): the track
            # was downloaded before and deliberately deleted, and
            # this submission did not say explicit. skipped_deleted
            # carries what the ui needs to flag it + offer the
            # redownload click.
            status = "deleted" if counts["skipped_deleted"] else "already"
            return self._json(200, dict(counts, status=status))
        return self._json(200, dict(counts, status="queued"))

    def _retry(self):
        data = self._body()
        job_id = data.get("job_id")
        with state_lock:
            found = None
            for j in queue:
                if j["job_id"] == job_id:
                    found = j
                    break
        if not found:
            return self._json(404, {"error": "job not found"})
        if found.get("status") != "failed":
            return self._json(400, {"error": "only failed jobs can be retried"})
        set_job(job_id, status="queued", error=None, finished_at=None)
        self._json(200, {"ok": True})

    def _entry_file(self, url):
        """Resolve a stored audio/cover URL to a disk path inside the
        audio dir. The URL comes from the library entry, never from the
        client — but it is still validated: known prefix, plain
        basename, inside the expected subdir. Returns the path, or
        None when the URL does not resolve to a service file."""
        if not url:
            return None
        try:
            path = urllib.parse.urlparse(url).path
        except Exception:
            return None
        prefix_dirs = {"/youtube/": YT_DIR, "/soundcloud/": SC_DIR,
                       "/suno-added/": SUNO_DIR}
        for prefix, subdir in prefix_dirs.items():
            if path.startswith(prefix):
                name = urllib.parse.unquote(path[len(prefix):])
                if not name or "/" in name or name in (".", ".."):
                    return None
                full = os.path.join(subdir, name)
                try:
                    if os.path.commonpath([full, subdir]) != subdir:
                        return None
                except ValueError:
                    return None
                return full
        return None

    def _delete(self):
        data = self._body()
        lib_id = data.get("id")
        if not lib_id:
            return self._json(400, {"error": "missing id"})
        with state_lock:
            entry = None
            for e in library:
                if e.get("id") == lib_id:
                    entry = dict(e)
                    break
        if entry is None:
            # seed tracks are never in library.json, so this also
            # guards them: only service-library downloads are
            # deletable. a track that is only in the ledger/history
            # (already deleted, or inferred deleted at backfill) is
            # likewise 404 -- delete acts on the library, and there
            # is nothing left to delete.
            return self._json(404, {"error": "not in library"})
        mp3_path = self._entry_file(entry.get("audio_url"))
        if mp3_path is None:
            return self._json(500, {"error": "cannot resolve audio file "
                                            "location; entry left alone"})
        jpg_path = self._entry_file(entry.get("cover_url"))
        deleted = []
        for p in (mp3_path, jpg_path):
            if p and os.path.exists(p):
                try:
                    os.unlink(p)
                    deleted.append(os.path.basename(p))
                except OSError:
                    pass
        # 1.2.0: delete is also a statement about the future. purge
        # the track's download-history rows, and tombstone it in
        # the ledger so a playlist resubmit skips it instead of
        # silently redownloading it (the ui flags skipped-deleted
        # tracks; bringing one back takes an explicit click).
        source = entry.get("source")
        prefix_source, origin_id = _split_library_id(lib_id)
        source = source or prefix_source
        with state_lock:
            library[:] = [e for e in library if e.get("id") != lib_id]
            history_before = len(history)
            history[:] = [j for j in history
                          if not (j.get("source") == source
                                  and j.get("origin_id") == origin_id)]
            history_purged = history_before - len(history)
            # a done job still in the active queue would sweep into
            # history within the hour and resurrect the row just
            # purged, so done rows for this track go too. queued /
            # downloading / failed rows are left alone: they are
            # live work or retryable failures, not history.
            queue_before = len(queue)
            queue[:] = [j for j in queue
                        if not (j.get("status") == "done"
                                and j.get("source") == source
                                and j.get("origin_id") == origin_id)]
            queue_purged = queue_before - len(queue)
            if source and origin_id:
                _ledger_upsert_locked(
                    source, origin_id,
                    title=entry.get("title") or None,
                    artist=entry.get("artist") or None,
                    origin_url=entry.get("origin_url") or None,
                    downloaded_at=entry.get("added_at"),
                    deleted_at=now_iso(), state="deleted")
        save_library()
        save_history()
        save_queue()
        save_ledger()
        self._json(200, {"ok": True, "id": lib_id, "deleted": deleted,
                         "history_purged": history_purged,
                         "queue_purged": queue_purged})

    def _clear_done(self):
        # the body, if any, is drained so a keep-alive connection is
        # not poisoned (same reason as _require_auth).
        self._body()
        moved = clear_done_to_history()
        self._json(200, {"ok": True, "moved": moved})

    def _cancel(self):
        data = self._body()
        job_id = data.get("job_id")
        if not job_id:
            return self._json(400, {"error": "missing job_id"})
        with state_lock:
            found = None
            for j in queue:
                if j["job_id"] == job_id:
                    found = dict(j)
                    break
        if found is None:
            return self._json(404, {"error": "job not found"})
        status = found.get("status")
        if status in ("queued", "failed"):
            # nothing is running yet (or it already failed): drop it
            # now. failed jobs clear this way too, no separate flow.
            with state_lock:
                queue[:] = [j for j in queue if j["job_id"] != job_id]
            save_queue()
            return self._json(200, {"ok": True, "status": "cancelled"})
        if status in ("downloading", "tagging"):
            # a worker owns this job: flag it and let the worker
            # abandon it at the next phase check (it removes the job
            # and deletes any partial file). idempotent.
            set_job(job_id, cancelled=True)
            return self._json(200, {"ok": True, "status": "cancelling"})
        # anything else (done) cannot be cancelled.
        return self._json(400, {"error": "job already %s" % status})


def main():
    os.makedirs(YT_DIR, exist_ok=True)
    os.makedirs(SC_DIR, exist_ok=True)
    os.makedirs(SUNO_DIR, exist_ok=True)
    os.makedirs(TMP_DIR, exist_ok=True)
    load_state()
    for _ in range(MAX_WORKERS):
        threading.Thread(target=worker_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print("tunes-add %s listening on 127.0.0.1:%d" % (VERSION, PORT), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
