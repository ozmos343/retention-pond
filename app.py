#!/usr/bin/env python3
"""tunes-add: download/tag service for the tunes player.

Single-process stdlib service (ThreadingHTTPServer + worker thread).
Endpoints on 127.0.0.1:8471 by default. See task spec for the contract.
"""
import base64
import difflib
import hashlib
import hmac
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "1.5.4"
BASE = os.path.dirname(os.path.abspath(__file__))
QUEUE_FILE = os.path.join(BASE, "queue.json")
LIBRARY_FILE = os.path.join(BASE, "library.json")
HISTORY_FILE = os.path.join(BASE, "history.json")
LEDGER_FILE = os.path.join(BASE, "ledger.json")
DELEGATES_FILE = os.path.join(BASE, "delegates.json")
# tagging correction (1.5.0): persistent lookup cache + retag job
# records + the approved-catalog ground truth shipped in the repo.
TAG_CACHE_FILE = os.path.join(BASE, "tag-cache.json")
RETAG_JOBS_FILE = os.path.join(BASE, "retag-jobs.json")
CATALOG_FILE = os.path.join(BASE, "catalog_artists.json")
# delegate artifact staging (1.4.0): uploads land here, outside the
# audio dir, and only move into the library at complete-time after
# sha256 + ffprobe verification. see the delegate section below.
STAGED_DIR = os.path.join(BASE, "staged")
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
# delegate-zero source restriction (1.4.0): comma-separated sources
# the master's own workers may claim. unset = all. the operator
# lever for taking a walled master egress out of rotation for a
# source without waiting for its breaker to trip (a restart resets
# the in-memory breaker, so after a deploy the master would
# otherwise re-probe a known wall with real jobs).
ZERO_SOURCES = [x.strip() for x in
                ENV.get("POND_ZERO_SOURCES", "").split(",")
                if x.strip() in KNOWN_SOURCES] or list(KNOWN_SOURCES)
# one-shot youtube probe (1.5.3): POND_ZERO_YOUTUBE_PROBE=1 grants
# delegate-zero exactly ONE youtube claim at startup even when
# youtube is not in POND_ZERO_SOURCES -- the operator lever for
# testing whether a walled master egress has recovered without
# lifting the restriction (which would let zero claim up to
# DELEGATE_SOURCE_CONCURRENCY youtube jobs at once). the grant is
# consumed atomically in claim_jobs under state_lock, only when a
# youtube job is actually claimed (breaker/exclusion/pacing still
# gate it; a gated probe stays available). after consumption the
# steady-state restriction is restored in-process; removing the
# env var + restart prevents a re-grant. meaningless when youtube
# is already in ZERO_SOURCES (no restriction to probe past), so
# the grant only arms when youtube is excluded. state is exposed
# additively in /api/status as youtube_probe:
# available|consumed|off.
_zero_youtube_probe = {
    "granted": ENV.get("POND_ZERO_YOUTUBE_PROBE", "").strip()
    in ("1", "true", "yes") and "youtube" not in ZERO_SOURCES,
    "consumed": False,
}


def _youtube_probe_state():
    """available|consumed|off for /api/status. Read under
    state_lock by callers that need it atomic with a claim."""
    if not _zero_youtube_probe["granted"]:
        return "off"
    return "consumed" if _zero_youtube_probe["consumed"] \
        else "available"
_seed_dirs = ENV.get("SEED_DIRS", "")
if _seed_dirs.strip():
    SEED_DIRS = [d.strip() for d in _seed_dirs.split(",") if d.strip()]

COOKIE_NAME = "tunes-add-session"
MB_UA = "retention-pond/1.5.4 (https://tunes.casuconsulto.click; oz)"

# ---------------------------------------------------------------- state
state_lock = threading.Lock()
queue = []          # list of job dicts
library = []        # list of completed entries
history = []        # done jobs moved out of the queue, newest first
ledger = []         # download ledger: one entry per track ever
                    # downloaded, present or tombstoned (see below)
delegates = []      # delegate records (1.4.0): token hashes, wall
                    # state per source, last-seen. delegate-zero
                    # (the master's own workers) is one of them.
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
    # state files are 0600 (1.4.1): delegates.json holds token
    # hashes, queue/library/history/ledger hold the operator's
    # collection -- none of it is world-readable business. fchmod
    # because a leftover .tmp from an older version may already
    # exist with looser mode; os.open's mode only applies on
    # creation. the atomic replace then carries 0600 to the target.
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            fd = None
            json.dump(data, f, indent=2)
    finally:
        if fd is not None:
            os.close(fd)
    os.replace(tmp, path)


def load_state():
    global queue, library, history, ledger, delegates
    with state_lock:
        queue = load_json(QUEUE_FILE, [])
        library = load_json(LIBRARY_FILE, [])
        history = load_json(HISTORY_FILE, [])
        ledger = load_json(LEDGER_FILE, [])
        delegates = load_json(DELEGATES_FILE, [])
        # one-time migration, then a no-op: fill in ledger entries
        # for tracks downloaded before the ledger existed. only
        # ever ADDS missing entries (see _backfill_ledger_locked).
        backfilled = _backfill_ledger_locked()
        _zero_delegate_locked()
        # jobs left downloading/tagging by a previous process are
        # not running anymore (their worker died with it; external
        # delegates' leases may still be live, so only unleased or
        # expired-lease jobs reset -- a delegate mid-upload across a
        # master restart can still complete under its lease).
        reset = _expire_leases_locked(time.time(), reset_unleased=True)
        _sweep_staged_locked()
    if backfilled:
        save_ledger()
    if reset:
        save_queue()
    save_delegates()
    _load_retag_jobs()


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


def save_delegates():
    with state_lock:
        save_json(DELEGATES_FILE, delegates)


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


# uploader/channel aliases (1.5.0): channel names that are not the
# artist name. discovered from live library groups Dec 11, 2026
# (itsRucka filing 322 incoming rucka tracks, kevingatesTV split
# from Kevin Gates). keys are _norm_artist form. the backfill
# dry-run reports alias candidates it finds beyond this map;
# additions land here by hand, never auto-learned.
ARTIST_ALIASES = {
    "itsrucka": "Rucka Rucka Ali",
    "kevingatestv": "Kevin Gates",
}


def canonical_artist(name):
    """Alias-map canonical form of an artist/channel name, else the
    name itself trimmed."""
    name = (name or "").strip()
    return ARTIST_ALIASES.get(_norm_artist(name), name)


def _artist_side_matches(side, uploader):
    """Does one side of a 'x - y' title name the uploader (or its
    canonical alias)? That side is the artist, whichever side it
    sits on -- 'song - artist' titles are as common as the reverse
    and assuming left-is-artist swapped every Mr. CL track."""
    if not side or not uploader:
        return False
    return (artist_matches(uploader, side)
            or artist_matches(canonical_artist(uploader), side)
            or artist_matches(side, canonical_artist(uploader)))


def _strip_artist_affixes(title, artist):
    """Deterministic title cleanup given a known artist: strip a
    leading 'artist - ' / trailing ' - artist' / ' ~ artist'
    (rucka titles carry '~ Rucka Rucka Ali'), then clean_title.
    This is normalization, not retitling -- supplied/manual titles
    keep their identity through it."""
    t = clean_title(title)
    a = (artist or "").strip()
    if a:
        t = re.sub(r"^" + re.escape(a) + r"\s*[-–—~:]\s*", "", t,
                   flags=re.IGNORECASE)
        t = re.sub(r"\s*[-–—~]\s*" + re.escape(a) + r"\s*$", "", t,
                   flags=re.IGNORECASE)
        # alias spelling of the same artist as affix
        for alias, canon in ARTIST_ALIASES.items():
            if _norm_artist(canon) == _norm_artist(a):
                t = re.sub(r"\s*[-–—~]\s*" + re.escape(alias) + r"\s*$",
                           "", t, flags=re.IGNORECASE)
    return clean_title(t.strip(" -–—~")) or clean_title(title)


def split_artist_title(title, uploader):
    """Best-effort artist/title split (1.5.0 direction-aware).

    'artist - title' and 'title - artist' both occur; when one
    side names the uploader (or its canonical alias) that side is
    the artist. A trailing '~ artist' suffix is stripped the same
    way. A purely numeric left side ('2013 - ...') is not an
    artist. With no evidence either way, left-is-artist remains
    the guess and the correction layer flags it for review when
    nothing stronger confirms it. Fall back to the (canonicalized)
    uploader as artist."""
    t = clean_title(title)
    up = (uploader or "").strip()
    if " - " in t:
        left, right = [x.strip() for x in t.split(" - ", 1)]
        if _artist_side_matches(right, up) and \
                not _artist_side_matches(left, up):
            return canonical_artist(up), clean_title(left)
        if _artist_side_matches(left, up):
            return canonical_artist(up), clean_title(right)
        if re.fullmatch(r"\d+", left):
            return canonical_artist(up), t
        return canonical_artist(left), clean_title(right)
    if up:
        stripped = _strip_artist_affixes(t, canonical_artist(up))
        if stripped != t:
            return canonical_artist(up), stripped
    return canonical_artist(up), t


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
# correction precedence (1.5.0, oz Dec 11 2026), per field:
#   manual (manual_fields, oz edited it) > supplied (batch/single
#   artist, batch title, album; approved-catalog ground truth
#   counts as supplied) > acoustid fingerprint > musicbrainz text
#   search > heuristic split > uploader fallback.
# it runs ONCE, immediately after download in the tagging stage,
# and after that only on manual trigger (POST /api/retag). there
# is deliberately no periodic retag path anywhere in this file.
# below threshold: keep the best existing tags and flag the entry
# tag_review instead of silently mistagging. musicbrainz/acoustid
# coverage is thin for parody/nerdcore -- no match is expected,
# falls through to supplied/heuristic, never an error, and a
# network failure in correction never fails a download.
ACOUSTID_MIN_SCORE = 0.7        # accept fingerprint fill/canonicalize
ACOUSTID_OVERRIDE_SCORE = 0.85  # replace a differing artist/title
MB_MIN_SCORE = 75               # accept text fill (album/date/ids)
MB_TITLE_SCORE = 85             # replace title from text search
MB_OVERRIDE_SCORE = 90          # unswap/replace artist from text
MB_TIMEOUT = 8                  # bounded: correction never stalls
ACOUSTID_TIMEOUT = 10           # a download or the drain
FPCALC_TIMEOUT = 30
TAG_CACHE_NEGATIVE_TTL = 7 * 86400
COVER_MARKER_RE = re.compile(
    r"\(\s*cover\s*\)|\[\s*cover\s*\]|\bcover\s+(?:version|song)\b",
    re.IGNORECASE)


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


# ---- lookup cache (persistent; positive forever, negative 7d) ----
_tag_cache = None
_tag_cache_lock = threading.Lock()


def _load_tag_cache():
    global _tag_cache
    if _tag_cache is None:
        _tag_cache = load_json(TAG_CACHE_FILE, {})
        if not isinstance(_tag_cache, dict):
            _tag_cache = {}
        _tag_cache.setdefault("mb", {})
        _tag_cache.setdefault("acoustid", {})
    return _tag_cache


def _cache_get(kind, key):
    """(hit, value): hit True means answer from cache (value may
    be None = cached no-match, within its ttl)."""
    with _tag_cache_lock:
        ent = _load_tag_cache()[kind].get(key)
    if not ent:
        return False, None
    if ent.get("value") is None and \
            time.time() - ent.get("ts", 0) > TAG_CACHE_NEGATIVE_TTL:
        return False, None
    return True, ent.get("value")


def _cache_put(kind, key, value):
    with _tag_cache_lock:
        cache = _load_tag_cache()
        cache[kind][key] = {"ts": time.time(), "value": value}
        try:
            save_json(TAG_CACHE_FILE, cache)
        except Exception:
            pass    # cache is an optimization, never load-bearing


def _pace_mb():
    """musicbrainz 1 req/s, held across the request by the caller
    via _mb_lock: concurrent corrections serialize here instead
    of bursting. at drain pace (~40s/track) inline is fine."""
    global _mb_last
    wait = 1.05 - (time.time() - _mb_last)
    if wait > 0:
        time.sleep(wait)
    _mb_last = time.time()


def _mb_query(artist, title):
    q = ('artist:"%s" AND recording:"%s"'
         % (artist.replace("\\", "\\\\").replace('"', '\\"'),
            _clean_title(artist, title).replace("\\", "\\\\")
            .replace('"', '\\"')))
    url = ("https://musicbrainz.org/ws/2/recording/?query="
           + urllib.parse.quote(q) + "&fmt=json&limit=5")
    req = urllib.request.Request(url, headers={"User-Agent": MB_UA})
    for attempt in (0, 1):
        try:
            with urllib.request.urlopen(req, timeout=MB_TIMEOUT) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code != 503 or attempt:
                return None
            time.sleep(1.5)     # transient under load; one retry
        except Exception:
            return None
    return None


def mb_search(artist, title, duration=None):
    """MusicBrainz recording search, confidence-gated + cached.

    Returns {artist, title, album, date, score, mb_recording_id,
    mb_release_id} for the first hit at/above MB_MIN_SCORE whose
    artist matches the queried artist AND whose title resembles
    the native title AND whose length (when both known) is within
    max(15s, 12%) of the track -- or None. The caller decides
    what a given score may overwrite (fill vs title vs unswap);
    this function only vouches the match is real. Quoted-phrase
    query: unquoted, Lucene reads '-' as NOT (Dec 9, 2026)."""
    if not artist or not title:
        return None
    key = "%s|%s|%s" % (_norm_artist(artist),
                        _norm_title(artist, title),
                        int(duration // 5) if duration else "")
    hit, value = _cache_get("mb", key)
    if hit:
        return value
    with _mb_lock:
        _pace_mb()
        data = _mb_query(artist, title)
    result = None
    if data:
        for rec in (data.get("recordings") or []):
            score = rec.get("score", 0)
            if score < MB_MIN_SCORE:
                continue
            ac = rec.get("artist-credit") or []
            artist_name = ac[0].get("artist", {}).get("name") if ac \
                else None
            if not artist_matches(artist, artist_name):
                continue
            if not title_matches(title, rec.get("title"), artist):
                continue
            length = rec.get("length")
            if length and duration:
                if abs(length / 1000.0 - duration) > \
                        max(15.0, 0.12 * duration):
                    continue
            album = date = release_id = None
            rels = rec.get("releases") or []
            if rels:
                album = rels[0].get("title")
                date = rels[0].get("date")
                release_id = rels[0].get("id")
            result = {"artist": artist_name, "title": rec.get("title"),
                      "album": album, "date": date, "score": score,
                      "mb_recording_id": rec.get("id"),
                      "mb_release_id": release_id}
            break
    _cache_put("mb", key, result)
    return result


def acoustid_lookup(mp3_path):
    """fpcalc + AcoustID, cached by fingerprint hash.

    Returns {artist, title, album, date, score, acoustid_id,
    mb_recording_id, mb_release_id} for the best recording at/
    above ACOUSTID_MIN_SCORE, or None. No expected-artist guard
    here anymore (1.5.0): a fingerprint identifies the actual
    recording, so a cover performance matches the cover artist,
    not the original -- the old guard rejected exactly the
    corrections fingerprinting exists to make. The cover guard
    lives in correct_tags, where context (supplied artist, cover
    marker) is known. Disabled-but-wired when ACOUSTID_KEY is
    unset or fpcalc is missing: returns None, caller falls
    through."""
    if not ACOUSTID_KEY or not mp3_path:
        return None
    try:
        p = run(["fpcalc", "-json", mp3_path], timeout=FPCALC_TIMEOUT)
        fp = json.loads(p.stdout)
        duration, fingerprint = fp.get("duration"), \
            fp.get("fingerprint")
        if not duration or not fingerprint:
            return None
    except Exception:
        return None
    key = hashlib.sha256(fingerprint.encode()).hexdigest()
    hit, value = _cache_get("acoustid", key)
    if hit:
        return value
    body = urllib.parse.urlencode({
        "client": ACOUSTID_KEY, "meta": "recordings+releases",
        "duration": int(duration), "fingerprint": fingerprint,
    }).encode()
    req = urllib.request.Request(
        "https://api.acoustid.org/v2/lookup", data=body,
        headers={"User-Agent": MB_UA,
                 "Content-Type": "application/x-www-form-urlencoded"})
    result = None
    try:
        with urllib.request.urlopen(req,
                                    timeout=ACOUSTID_TIMEOUT) as r:
            data = json.load(r)
    except Exception:
        data = None
    if data:
        best = None
        for res in (data.get("results") or []):
            if res.get("score", 0) >= ACOUSTID_MIN_SCORE and \
                    res.get("recordings"):
                if best is None or res["score"] > best[0]["score"]:
                    best = (res, res["recordings"][0])
        if best:
            res, rec = best
            artists = rec.get("artists") or []
            album = date = release_id = None
            rels = rec.get("releases") or []
            if rels:
                album = rels[0].get("title")
                date = rels[0].get("date")
                release_id = rels[0].get("id")
            result = {
                "artist": artists[0].get("name") if artists else None,
                "title": rec.get("title"), "album": album,
                "date": date, "score": res.get("score"),
                "acoustid_id": res.get("id"),
                "mb_recording_id": rec.get("id"),
                "mb_release_id": release_id}
    _cache_put("acoustid", key, result)
    return result


# ---- approved-catalog ground truth --------------------------------
_catalog = None


def catalog_entry(source, origin_id):
    """Supplied metadata from an oz-approved catalog entry list
    (catalog_artists.json), or None. Counts as supplied in the
    precedence: it is how in-flight drain jobs enqueued before
    the artist field existed still land correctly tagged."""
    global _catalog
    if _catalog is None:
        data = load_json(CATALOG_FILE, {})
        _catalog = data.get("entries") or {} \
            if isinstance(data, dict) else {}
    ent = _catalog.get(origin_id or "")
    if ent and ent.get("source", source) == source:
        return ent
    return None


def correct_tags(*, source, origin_id, raw_title, uploader,
                 native_artist, native_title, native_album="",
                 native_date="", native_genre="", supplied=None,
                 manual=None, mp3_path=None, duration=None,
                 force=False, allow_network=True):
    """The correction pass. Pure decision logic over lookups.

    supplied: {artist?, title?, album?} authoritative metadata
    (batch/single/catalog). Locks: artist locks artist; album
    locks album; title locks title identity (deterministic
    cleanup only -- affix/suffix stripping). Correction may still
    fill non-locked fields and ids (mb/acoustid) under a lock.
    manual: {field: value} oz-edited fields; never overwritten
    unless force. force also lifts supplied locks (manual retag
    with force:true is oz explicitly asking automation to redo
    it; manual values still win when force is off).

    Cover guard: a '(cover)' marker means the named original
    artist is NOT the performer. Text search is blocked from
    confirming that artist (it would, authoritatively and
    wrongly -- 'Cee lo - fuck you (cover)' is a gmcfosho track);
    fingerprint may still identify the actual performer, but a
    fingerprint hit naming the original artist on a cover-marked
    track is rejected as suspect. With supplied/manual artist,
    the guard is moot: the lock already decided.

    Returns tags dict + audit fields: tag_source (source of the
    artist decision), tag_confidence, tag_review (reason or
    None), mb_recording_id, acoustid_id, category (backfill
    classification), proposed (field -> new value vs native)."""
    supplied = supplied or {}
    manual = manual or {}
    cat = catalog_entry(source, origin_id)
    if cat:
        supplied = dict(supplied)
        # job-supplied dicts carry explicit None for absent
        # fields; setdefault would keep the None and the catalog
        # would never apply (caught live in the rucka drain).
        if not supplied.get("artist"):
            supplied["artist"] = cat.get("artist")
        if not supplied.get("title"):
            supplied["title"] = cat.get("title")
        supplied["_catalog"] = True
    locks = {}
    if not force:
        for field in ("artist", "title", "album"):
            if supplied.get(field):
                locks[field] = supplied[field]
    # heuristic baseline (direction-aware split of the raw title)
    h_artist, h_title = split_artist_title(raw_title or native_title,
                                           uploader)
    artist = native_artist or h_artist
    title = native_title or h_title
    album = native_album or ""
    date = native_date or ""
    genre = native_genre or ""
    cover = bool(COVER_MARKER_RE.search(raw_title or ""))
    review = None
    mb_id = acoustid_id = None
    source_of = {"artist": "heuristic" if h_artist else "uploader",
                 "title": "heuristic", "album": "native"}
    confidence = 0.5

    # authoritative names (1.5.1): manual > supplied/catalog lock.
    # every lookup below must query with these, never with the
    # pre-lock native/heuristic names the locks are about to
    # override -- searching 'itsRucka' + '~ Rucka Rucka Ali'
    # suffixed title missed musicbrainz, cached the negative
    # under the wrong key, and the track landed album-empty
    # until a manual retag re-queried with corrected names.
    auth_artist = (manual.get("artist") if manual and not force
                   else None) or locks.get("artist")
    auth_title = (manual.get("title") if manual and not force
                  else None) or locks.get("title")

    # fingerprint (actual recording identity; queried by
    # fingerprint hash, not by name, so no pre-lock query issue)
    fp = acoustid_lookup(mp3_path) if (allow_network and mp3_path) \
        else None
    if fp and cover and fp.get("artist"):
        # cover-marked but fingerprint names the artist the raw
        # title names before the dash: suspect (original recording
        # or a wrong acoustid association), do not let it decide.
        left = (raw_title or "").split(" - ", 1)[0]
        if artist_matches(left, fp["artist"]) and \
                not artist_matches(locks.get("artist", ""),
                                   fp["artist"]):
            fp = None
            review = "cover-marker fingerprint named original artist"
    if fp:
        acoustid_id = fp.get("acoustid_id")
        # a fingerprint naming a different artist than the
        # authoritative one is the original recording or a wrong
        # association: its album/date/recording id belong to that
        # other artist and must not fill under the lock (1.5.1).
        fp_foreign = bool(auth_artist and fp.get("artist")
                          and not artist_matches(auth_artist,
                                                 fp["artist"]))
        if not fp_foreign:
            mb_id = fp.get("mb_recording_id")
        strong = fp.get("score", 0) >= ACOUSTID_OVERRIDE_SCORE
        if fp.get("artist") and "artist" not in locks and \
                (strong or artist_matches(artist, fp["artist"])):
            if not artist_matches(artist, fp["artist"]):
                source_of["artist"] = "fingerprint"
            else:
                source_of["artist"] = "fingerprint"
            artist = fp["artist"]
            confidence = max(confidence, fp.get("score", 0))
        if fp.get("title") and "title" not in locks \
                and not fp_foreign and \
                (strong or title_matches(title, fp["title"],
                                         auth_artist or artist)):
            title = fp["title"]
            source_of["title"] = "fingerprint"
        if fp.get("album") and "album" not in locks and not album \
                and not fp_foreign:
            album = fp["album"]
            source_of["album"] = "fingerprint"
        if fp.get("date") and not date and not fp_foreign:
            date = fp["date"]

    # musicbrainz text search. primary candidate queries the
    # authoritative names (1.5.1): locked/manual artist and/or
    # title where they exist, the unlocked side normalized
    # against them (affix-stripped as the final title would be).
    # the swapped dash orientation remains a fallback only when
    # the artist is not authoritative -- a strong match there is
    # the unswap evidence the heuristic alone cannot produce.
    # when the artist IS authoritative there is no fallback
    # candidate: searching a name the lock overrides can only
    # fill album/date/ids from the wrong artist's recording.
    # negatives cached under pre-lock keys are simply never
    # queried for locked tracks again; no cache purge needed.
    need_text = allow_network and (
        "artist" not in locks or not album or not mb_id)
    if need_text and not (cover and not auth_artist):
        query_artist = auth_artist or artist
        if auth_title:
            query_title = _strip_artist_affixes(auth_title,
                                                query_artist)
        elif auth_artist:
            query_title = _strip_artist_affixes(title, auth_artist)
        else:
            query_title = title
        # (artist, title, is_unswap_fallback)
        candidates = [(query_artist, query_title, False)]
        if not auth_artist:
            raw = clean_title(raw_title or "")
            if " - " in raw:
                left, right = [x.strip()
                               for x in raw.split(" - ", 1)]
                if _norm_artist(right) != _norm_artist(query_artist):
                    # with a locked title the fallback keeps it:
                    # the question is only who the artist is
                    candidates.append(
                        (right, query_title if auth_title else left,
                         True))
        seen = set()
        for cand_artist, cand_title, swapped in candidates:
            key = (_norm_artist(cand_artist),
                   _norm_title(cand_artist, cand_title))
            if key in seen:
                continue
            seen.add(key)
            mb = mb_search(cand_artist, cand_title, duration)
            if not mb:
                continue
            if swapped and mb["score"] < MB_OVERRIDE_SCORE:
                continue
            if "artist" not in locks and mb.get("artist") and \
                    (not swapped or mb["score"] >= MB_OVERRIDE_SCORE):
                if swapped or not artist_matches(artist, mb["artist"]):
                    source_of["artist"] = "musicbrainz-search"
                    confidence = max(confidence, mb["score"] / 100.0)
                artist = mb["artist"]
            if "title" not in locks and mb.get("title") and \
                    mb["score"] >= MB_TITLE_SCORE:
                title = mb["title"]
                source_of["title"] = "musicbrainz-search"
            if "album" not in locks and not album and mb.get("album"):
                album = mb["album"]
                source_of["album"] = "musicbrainz-search"
            if not date and mb.get("date"):
                date = mb["date"]
            mb_id = mb_id or mb.get("mb_recording_id")
            break
    elif cover and not auth_artist and not fp:
        review = review or "cover marker, no supplied/fingerprint artist"

    # supplied locks win over everything automated
    if locks.get("artist"):
        artist = locks["artist"]
        source_of["artist"] = "supplied-catalog" \
            if supplied.get("_catalog") else "supplied"
        confidence = 1.0
    if locks.get("title"):
        title = _strip_artist_affixes(locks["title"], artist)
        source_of["title"] = source_of["artist"] \
            if supplied.get("_catalog") else "supplied"
    else:
        title = _strip_artist_affixes(title, artist)
    if locks.get("album"):
        album = locks["album"]
        source_of["album"] = "supplied"
    artist = canonical_artist(artist)
    if source_of["artist"] in ("heuristic", "uploader"):
        if not artist or re.fullmatch(r"\d+", artist or ""):
            review = review or "garbage/empty artist candidate"
        elif " - " in clean_title(raw_title or "") and uploader and \
                not _artist_side_matches(
                    clean_title(raw_title).split(" - ", 1)[0], uploader) \
                and not _artist_side_matches(
                    clean_title(raw_title).split(" - ", 1)[1], uploader):
            review = review or "dash title, neither side is uploader"

    tags = {"artist": artist, "title": title, "album": album,
            "date": date, "genre": genre}
    # manual fields above all (unless force, handled by caller
    # passing manual={} or force lifting here)
    if manual and not force:
        for field, value in manual.items():
            if field in tags:
                tags[field] = value
        source_of["artist"] = "manual" \
            if "artist" in manual else source_of["artist"]
        if "artist" in manual:
            confidence = 1.0
    proposed = {}
    for field, native in (("artist", native_artist),
                          ("title", native_title),
                          ("album", native_album)):
        if tags[field] != (native or ""):
            proposed[field] = tags[field]
    if supplied.get("_catalog") and proposed:
        category = "supplied-catalog"
    elif proposed.get("artist") and \
            canonical_artist(native_artist) == tags["artist"] and \
            native_artist != tags["artist"]:
        category = "alias"
    elif source_of["artist"] == "fingerprint" and proposed:
        category = "fingerprint"
    elif source_of["artist"] == "musicbrainz-search" and proposed:
        category = "text-match"
    elif proposed.get("artist") and h_artist and \
            _norm_artist(h_artist) != _norm_artist(native_artist):
        category = "unswap"
    elif proposed:
        category = "heuristic"
    elif review:
        category = "flagged-review"
    else:
        category = "unchanged"
    return {"tags": tags, "tag_source": source_of["artist"],
            "tag_sources": source_of, "tag_confidence": confidence,
            "tag_review": review, "mb_recording_id": mb_id,
            "acoustid_id": acoustid_id, "category": category,
            "proposed": proposed,
            "supplied_artist": supplied.get("artist") or None}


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

# Age-gate is per-track terminal without cookies, NOT an egress
# wall -- but yt-dlp phrases it "sign in to confirm your age",
# which contains the bot-check wall pattern above. Checked BEFORE
# the wall patterns (delegate mirrors this): age failures are
# ordinary (consume attempts, cap, then failed; resubmit retries
# if cookies arrive), never count toward any breaker, and earn
# no wall exclusion. Bot sign-in ("confirm you're not a bot")
# stays wall. Master re-derivation in _delegate_fail means even
# an old delegate reporting wall=True for an age-gated track is
# corrected here.
_YT_AGE_GATE_PATTERNS = (
    "confirm your age",
    "age-restricted",
    "age restricted",
    "inappropriate for some users",
)


def _is_youtube_age_gate(text):
    """True when yt-dlp output is an age-gate refusal."""
    low = (text or "").lower()
    return any(p in low for p in _YT_AGE_GATE_PATTERNS)


def _is_youtube_wall(text):
    """True when yt-dlp output matches the player-API wall signature
    (formats withheld / bot-check), as opposed to a per-video failure
    like private/removed/age-gated. Age-gate excluded first."""
    if _is_youtube_age_gate(text):
        return False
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


# ---- delegates (1.4.0, Dec 11, 2026) ----------------------------------
# master/delegate: this pond stays the authority for queue, library
# and ledger; delegate processes on other egresses claim jobs under
# leases, download there, and ship finished artifacts back for
# verification + atomic registration. why: youtube walled this box's
# ip at the player api (see breaker above) while other egresses
# extracted the same tracks cleanly -- egress reputation per source
# is the scarce resource, so wall state is tracked per delegate per
# source and routing treats a walled egress as a scheduling fact.
# spec: retention-pond-playlists/delegate-vs-p2p-sketch.md §3.
#
# the master's own workers are delegate-zero: same claim path, same
# pacing, same wall table. its youtube wall entry mirrors the 1.3.1
# breaker (_yt_breaker stays the in-memory source for that one
# entry, so a restart resets it exactly as 1.3.1 did; external
# delegates' wall state persists in delegates.json).
#
# trust: a delegate token claims jobs and submits artifacts for jobs
# it holds, nothing else. presented anywhere else it gets 401.
# tokens are shown once at creation; only sha256 hashes are stored.
LEASE_SECS = 600
HEARTBEAT_SECS = 30
DELEGATE_OFFLINE_SECS = 120
ARTIFACT_MAX_BYTES = 50 * 1024 * 1024
COVER_MAX_BYTES = 2 * 1024 * 1024
MIN_DELEGATE_VERSION = "1.0.0"
# pacing (spec §3.4): at most this many concurrent jobs per delegate
# per source by default, and a cooldown after each job before that
# delegate may claim that source again. burning a fresh ip the way
# ec2's got burned is the failure this exists to prevent. deviation
# (1.5.4, oz Dec 12 2026): an explicit operator concurrency grant
# above this default raises the per-source cap to the grant for that
# external delegate -- otherwise a youtube-only drain could never
# use a grant of 3. default delegates stay at 2/source, delegate-zero
# stays at 2/source, pacing cooldown unchanged.
DELEGATE_SOURCE_CONCURRENCY = 2
DELEGATE_COOLDOWN_SECS = 5.0
DELEGATE_COOLDOWN_JITTER_SECS = 5.0
# wall re-claim exclusion (1.4.1): a delegate that just wall-failed
# a job may not re-claim THAT job for this long. suspect delegates
# (streak 1-4) still get other work, so without this a lone suspect
# delegate re-claimed the same requeued job after each 5-10s pacing
# cooldown until its breaker tripped -- one track hit 5x in 56s,
# hammering a walled egress, the reputation burn delegates exist to
# prevent. the exclusion is per job, not per source: another
# delegate may claim the job immediately, and the excluded delegate
# moves on to other jobs (one wall hit per job per egress; the
# breaker still trips across distinct jobs). if the wall failure
# trips the breaker, the exclusion extends to the breaker's
# open_until, and the half-open probe after that pause may claim
# the job again (probe overrides a still-running exclusion). a lone
# delegate is never starved forever: the exclusion always expires.
WALL_EXCLUSION_SECS = 900.0
# ordinary failures requeue until this many attempts, then failed
# (retryable from the ui / resubmit, as always). wall failures never
# consume attempts: the job is not poisoned, the egress is.
MAX_JOB_ATTEMPTS = 3
ZERO_DELEGATE_ID = "dlg_zero"


def _iso_from_epoch(ts):
    return datetime.fromtimestamp(
        ts, timezone.utc).isoformat().replace("+00:00", "Z")


def _wall_entry():
    return {"streak": 0, "open_until": 0.0,
            "pause": YT_WALL_PAUSE_START, "probing": False,
            "last_success_at": None, "next_claim_at": 0.0,
            "reported_state": None, "reported_cooldown_until": 0.0}


def _zero_delegate_locked():
    """The master's own workers as a delegate record. Caller holds
    state_lock. Created on first sight; never revocable, no token."""
    for d in delegates:
        if d.get("delegate_id") == ZERO_DELEGATE_ID:
            d["sources"] = list(ZERO_SOURCES)
            return d
    zero = {"delegate_id": ZERO_DELEGATE_ID, "name": "master",
            "token_hash": None, "created_at": now_iso(),
            "last_seen_at": None, "revoked": False, "is_zero": True,
            "sources": list(ZERO_SOURCES),
            "concurrency": MAX_WORKERS, "hostname": "master",
            "version": VERSION, "wall": {}}
    delegates.append(zero)
    return zero


def _delegate_by_id_locked(delegate_id):
    for d in delegates:
        if d.get("delegate_id") == delegate_id:
            return d
    return None


def _sync_zero_wall_locked():
    """Mirror the 1.3.1 youtube breaker into delegate-zero's wall
    table. Caller holds state_lock."""
    zero = _zero_delegate_locked()
    entry = zero.setdefault("wall", {}).setdefault("youtube",
                                                   _wall_entry())
    entry["streak"] = _yt_breaker["streak"]
    entry["open_until"] = _yt_breaker["open_until"]
    entry["pause"] = _yt_breaker["pause"]
    entry["probing"] = _yt_breaker["probing"]
    return entry


def _bearer_token(handler):
    auth = handler.headers.get("Authorization", "")
    if auth.startswith("Bearer ") and auth[len("Bearer "):].strip():
        return auth[len("Bearer "):].strip()
    return None


def _delegate_for_token(token):
    """The delegate record a bearer token belongs to, or None.
    Hashes the presented token and constant-time-compares against
    every stored hash (no early exit on match position)."""
    if not token:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    found = None
    with state_lock:
        for d in delegates:
            stored = d.get("token_hash")
            if stored and hmac.compare_digest(digest, stored):
                found = d
    return found


def _expire_leases_locked(now, reset_unleased=False):
    """Return jobs whose lease expired to queued (attempt unchanged:
    the job didn't fail, the delegate vanished). Caller holds
    state_lock. Returns how many jobs were reset."""
    reset = 0
    touched = set()
    for j in queue:
        if j.get("status") not in ("downloading", "tagging"):
            continue
        expires = j.get("lease_expires_at")
        if expires is not None and expires > now:
            continue
        if expires is None and not reset_unleased:
            continue
        touched.add((j.get("delegate_id"), j.get("source")))
        if j.get("cancelled"):
            # cancelled while leased and the delegate never came
            # back: expiry finishes the cancel instead of requeueing
            # a job no claim will ever take.
            j["status"] = "cancelled-drop"
            reset += 1
            continue
        j["status"] = "queued"
        for k in ("delegate_id", "lease_id", "lease_expires_at",
                  "claimed_at", "claimed_epoch"):
            j.pop(k, None)
        reset += 1
    queue[:] = [j for j in queue
                if j.get("status") != "cancelled-drop"]
    if touched:
        # a half-open probe whose lease just expired must not block
        # its source forever: release probing where no active lease
        # for that delegate+source remains.
        for delegate_id, source in touched:
            active = any(
                j.get("delegate_id") == delegate_id
                and j.get("source") == source
                and j.get("status") in ("downloading", "tagging")
                for j in queue)
            if active:
                continue
            d = _delegate_by_id_locked(delegate_id)
            if d is not None:
                entry = (d.get("wall") or {}).get(source)
                if entry is not None:
                    entry["probing"] = False
            if delegate_id == ZERO_DELEGATE_ID and source == "youtube":
                _yt_breaker["probing"] = False
    return reset


def _sweep_staged_locked():
    """Delete staged uploads that no live lease can still complete.
    Caller holds state_lock. Runs at startup: a crash mid-complete
    leaves either a staged file with no library entry (swept here,
    job requeued by lease expiry) or a registered track."""
    try:
        names = os.listdir(STAGED_DIR)
    except OSError:
        return
    live = {j["job_id"] for j in queue
            if j.get("status") in ("downloading", "tagging")
            and (j.get("lease_expires_at") or 0) > time.time()}
    for name in names:
        job_id = name.rsplit(".", 1)[0]
        if job_id in live and (name.endswith(".mp3")
                               or name.endswith(".json")):
            continue
        try:
            os.unlink(os.path.join(STAGED_DIR, name))
        except OSError:
            pass


def _wall_state_name(entry, now):
    if entry is None:
        return "healthy"
    if entry.get("open_until", 0) > now or \
            entry.get("reported_cooldown_until", 0) > now:
        return "walled"
    if entry.get("streak", 0) >= YT_WALL_THRESHOLD:
        return "cooldown"      # pause elapsed; next claim is the probe
    if entry.get("streak", 0) > 0:
        return "suspect"
    return "healthy"


def _source_claimable_locked(delegate, source, now):
    """May this delegate claim this source right now? Caller holds
    state_lock. Marks the half-open probe when it lets one through,
    so callers must only ask when they will actually claim."""
    if delegate.get("delegate_id") == ZERO_DELEGATE_ID \
            and source == "youtube":
        return _yt_claim_allowed_locked(now)
    entry = (delegate.get("wall") or {}).get(source)
    if entry is None:
        return True
    if entry.get("open_until", 0) > now:
        return False
    if entry.get("reported_cooldown_until", 0) > now:
        # the delegate itself reports walled: honour it even when
        # master-observed streak disagrees (the delegate knows its
        # own egress). the reverse -- delegate claims healthy while
        # master streak says walled -- is NOT honoured: master-
        # observed outcomes win.
        return False
    if entry.get("streak", 0) >= YT_WALL_THRESHOLD:
        if entry.get("probing"):
            return False
        entry["probing"] = True
    return True


def _probe_eligible_locked(delegate, source, now):
    """True when this delegate's next claim of source would be the
    breaker's half-open probe: streak at threshold, pause elapsed,
    no probe already in flight. Pure check, marks nothing -- the
    marking happens in _source_claimable_locked when the claim
    actually happens. Caller holds state_lock."""
    if delegate.get("delegate_id") == ZERO_DELEGATE_ID \
            and source == "youtube":
        return (_yt_breaker["streak"] >= YT_WALL_THRESHOLD
                and _yt_breaker["open_until"] <= now
                and not _yt_breaker["probing"])
    entry = (delegate.get("wall") or {}).get(source)
    if entry is None:
        return False
    return (entry.get("streak", 0) >= YT_WALL_THRESHOLD
            and entry.get("open_until", 0) <= now
            and entry.get("reported_cooldown_until", 0) <= now
            and not entry.get("probing"))


def _wall_excluded_locked(delegate, job, now):
    """True when this delegate is wall-excluded from this job right
    now (see WALL_EXCLUSION_SECS). The half-open probe overrides
    the exclusion: after the breaker pause, the probe is exactly
    the sanctioned re-test of that egress, same job or not.
    Caller holds state_lock."""
    if job.get("wall_excluded_delegate_id") != \
            delegate.get("delegate_id"):
        return False
    if (job.get("wall_excluded_until") or 0) <= now:
        return False
    return not _probe_eligible_locked(delegate, job.get("source"),
                                      now)


def claim_jobs(delegate_id, max_jobs, now=None):
    """Claim up to max_jobs queued jobs for a delegate under 600s
    leases. The one claim path: external delegates and delegate-zero
    alike. Returns lease dicts, or None when the delegate is unknown
    or revoked. Fairness default (spec §6.4): no priority for
    delegate-zero -- caps and pacing bound everyone, first poll
    wins."""
    now = time.time() if now is None else now
    leases = []
    probe_consumed_now = False
    with state_lock:
        if delegate_id == ZERO_DELEGATE_ID:
            _zero_delegate_locked()
        delegate = _delegate_by_id_locked(delegate_id)
        if delegate is None or delegate.get("revoked"):
            return None
        _expire_leases_locked(now)
        # cancelled queued jobs are dropped on sight (with partial
        # files), not left for a claim that will never take them.
        cancelled = [j for j in queue if j.get("status") == "queued"
                     and j.get("cancelled")]
        if cancelled:
            drop = {id(j) for j in cancelled}
            queue[:] = [j for j in queue if id(j) not in drop]
            for j in cancelled:
                _remove_partial_files(j.get("source"),
                                      j.get("origin_id"))
        sources = delegate.get("sources") or list(KNOWN_SOURCES)
        cap = delegate.get("concurrency") or DELEGATE_SOURCE_CONCURRENCY
        cap = max(1, min(int(cap), 8))
        active = [j for j in queue
                  if j.get("delegate_id") == delegate_id
                  and j.get("status") in ("downloading", "tagging")]
        room = min(max_jobs, cap - len(active))
        if room <= 0:
            if cancelled:
                save_json(QUEUE_FILE, queue)
            return []
        per_source = {}
        for j in active:
            per_source[j.get("source")] = \
                per_source.get(j.get("source"), 0) + 1
        for j in queue:
            if len(leases) >= room:
                break
            if j.get("status") != "queued" or j.get("cancelled"):
                continue
            source = j.get("source")
            # one-shot probe (1.5.3): delegate-zero may claim a
            # single youtube job past its source restriction while
            # the grant is unconsumed. candidacy only -- the grant
            # is consumed below, after pacing/exclusion/breaker
            # gates pass and the lease is actually assigned, so a
            # gated probe is never spent on a job not claimed.
            probe_candidate = (
                delegate_id == ZERO_DELEGATE_ID
                and source == "youtube"
                and source not in sources
                and _zero_youtube_probe["granted"]
                and not _zero_youtube_probe["consumed"])
            if source not in sources and not probe_candidate:
                continue
            source_cap = DELEGATE_SOURCE_CONCURRENCY
            if not delegate.get("is_zero"):
                source_cap = max(DELEGATE_SOURCE_CONCURRENCY, cap)
            if per_source.get(source, 0) >= source_cap:
                continue
            entry = (delegate.get("wall") or {}).get(source)
            if entry is not None and \
                    entry.get("next_claim_at", 0) > now:
                continue            # pacing cooldown for this source
            if _wall_excluded_locked(delegate, j, now):
                # checked before _source_claimable_locked so a
                # skipped excluded job never consumes the probe.
                continue
            if not _source_claimable_locked(delegate, source, now):
                continue
            if probe_candidate:
                # consume atomically (state_lock held): exactly one
                # youtube claim past the restriction, ever, for
                # this grant -- later jobs in this same claim loop
                # and every later poll see consumed=True.
                _zero_youtube_probe["consumed"] = True
                probe_consumed_now = True
            lease_id = secrets.token_hex(16)
            # claimed (by another delegate, by the probe, or after
            # expiry): the exclusion has done its job.
            j.pop("wall_excluded_delegate_id", None)
            j.pop("wall_excluded_until", None)
            j["status"] = "downloading"
            j["delegate_id"] = delegate_id
            j["lease_id"] = lease_id
            j["lease_expires_at"] = now + LEASE_SECS
            j["claimed_at"] = _iso_from_epoch(now)
            j["claimed_epoch"] = now
            per_source[source] = per_source.get(source, 0) + 1
            leases.append({
                "job_id": j["job_id"], "lease_id": lease_id,
                "expires_at": _iso_from_epoch(now + LEASE_SECS),
                "source": source, "origin_id": j.get("origin_id"),
                "title": j.get("title", ""),
                "url": j.get("origin_url") or
                       _default_origin_url(source, j.get("origin_id")),
                "album": j.get("album", ""),
                # supplied artist (1.5.0), additive: old delegates
                # ignore unknown lease keys; master correction at
                # registration is authoritative either way.
                "artist": j.get("supplied_artist", ""),
                "attempt": int(j.get("attempt") or 0) + 1,
            })
        name = delegate.get("name")
    if leases or cancelled:
        save_queue()
        save_delegates()
        for lease in leases:
            print("delegate: %s claimed job %s (%s %s)" % (
                name, lease["job_id"], lease["source"],
                lease["origin_id"]), flush=True)
        if probe_consumed_now:
            print("delegate: master one-shot youtube probe consumed "
                  "(POND_ZERO_YOUTUBE_PROBE); zero youtube claims "
                  "stop here", flush=True)
    return leases


def record_delegate_outcome(delegate_id, source, success, wall=False,
                            now=None):
    """Feed a finished job's outcome into the delegate's per-source
    wall table + pacing cooldown. Success resets the breaker; wall
    failure counts toward it (5 -> pause 30m doubling to 4h, one
    half-open probe); ordinary failure only releases the probe."""
    now = time.time() if now is None else now
    cooldown = now + DELEGATE_COOLDOWN_SECS + random.uniform(
        0, DELEGATE_COOLDOWN_JITTER_SECS)
    with state_lock:
        delegate = _delegate_by_id_locked(delegate_id)
        if delegate is None:
            return
        entry = delegate.setdefault("wall", {}).setdefault(
            source, _wall_entry())
        entry["next_claim_at"] = cooldown
        entry["probing"] = False
        if success:
            entry.update(streak=0, open_until=0.0,
                         pause=YT_WALL_PAUSE_START,
                         last_success_at=_iso_from_epoch(now),
                         reported_state="healthy",
                         reported_cooldown_until=0.0)
        elif wall:
            entry["streak"] = entry.get("streak", 0) + 1
            if entry["streak"] >= YT_WALL_THRESHOLD:
                pause = entry.get("pause") or YT_WALL_PAUSE_START
                entry["open_until"] = now + pause
                entry["pause"] = min(pause * 2, YT_WALL_PAUSE_CAP)
                print("delegate: %s walled on %s, pausing %.0fs "
                      "(streak %d)" % (delegate.get("name"), source,
                                       pause, entry["streak"]),
                      flush=True)
    if delegate_id == ZERO_DELEGATE_ID and source == "youtube":
        # keep the 1.3.1 breaker (and youtube_wall status) in step;
        # it is the same fact viewed from the old endpoint.
        if success:
            _yt_record_success()
        else:
            _yt_record_failure(wall=wall, now=now)
        with state_lock:
            entry = _sync_zero_wall_locked()
            entry["next_claim_at"] = cooldown
            if success:
                entry["last_success_at"] = _iso_from_epoch(now)
    save_delegates()


def apply_wall_exclusion(job_id, delegate_id, now=None):
    """Stamp a wall-requeued job with its re-claim exclusion (see
    WALL_EXCLUSION_SECS). Call AFTER record_delegate_outcome so a
    breaker trip on this failure extends the exclusion to the
    breaker's open_until; the half-open probe then overrides it.
    Persisted on the job in queue.json, so it survives restart."""
    now = time.time() if now is None else now
    with state_lock:
        job = None
        for j in queue:
            if j["job_id"] == job_id:
                job = j
                break
        if job is None or job.get("status") != "queued":
            return
        until = now + WALL_EXCLUSION_SECS
        delegate = _delegate_by_id_locked(delegate_id)
        if delegate is not None:
            entry = (delegate.get("wall") or {}).get(
                job.get("source")) or {}
            until = max(until, entry.get("open_until", 0) or 0)
        job["wall_excluded_delegate_id"] = delegate_id
        job["wall_excluded_until"] = until
    save_queue()


def _staged_paths(job_id):
    """Staged artifact + meta paths for a job. job_id is server-
    generated, but validated anyway: it arrives in a url path."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", job_id) \
            or ".." in job_id:
        return None, None
    return (os.path.join(STAGED_DIR, job_id + ".mp3"),
            os.path.join(STAGED_DIR, job_id + ".json"))


def _probe_audio(path):
    """ffprobe a staged artifact: returns duration seconds (float)
    when it decodes as audio, else None. The master never registers
    bytes it hasn't verified."""
    try:
        p = run(["ffprobe", "-v", "error", "-show_entries",
                 "format=duration", "-show_entries",
                 "stream=codec_type", "-of", "json", path], timeout=60)
        if p.returncode != 0:
            return None
        info = json.loads(p.stdout or "{}")
        if not any(s.get("codec_type") == "audio"
                   for s in info.get("streams") or []):
            return None
        duration = float((info.get("format") or {}).get("duration"))
        return duration if duration > 0 else None
    except Exception:
        return None


def _delegate_status_locked(now):
    """delegates[] for /api/status. Caller holds state_lock."""
    _sync_zero_wall_locked()
    out = []
    for d in delegates:
        wall = {}
        for source in d.get("sources") or []:
            entry = (d.get("wall") or {}).get(source)
            cooldown = 0.0
            if entry is not None:
                cooldown = max(entry.get("open_until", 0),
                               entry.get("reported_cooldown_until", 0))
            wall[source] = {
                "state": _wall_state_name(entry, now),
                "streak": (entry or {}).get("streak", 0),
                "cooldown_until": (_iso_from_epoch(cooldown)
                                   if cooldown > now else None),
            }
        last_seen = d.get("last_seen_epoch")
        out.append({
            "delegate_id": d.get("delegate_id"),
            "name": d.get("name"),
            "online": bool(d.get("is_zero")) or (
                last_seen is not None
                and now - last_seen <= DELEGATE_OFFLINE_SECS),
            "sources": d.get("sources") or [],
            "active_leases": sum(
                1 for j in queue
                if j.get("delegate_id") == d.get("delegate_id")
                and j.get("status") in ("downloading", "tagging")),
            "is_zero": bool(d.get("is_zero")),
            "revoked": bool(d.get("revoked")),
            "wall": wall,
        })
    return out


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
        raw_title = job.get("title") or ""
        uploader = ""
        if source == "suno":
            # Suno: public clip API + no-credit decrypt route
            # (bulk-download.mjs, ported to pycryptodome)
            clip_id = origin_id
            clip = suno_clip(clip_id)
            md = clip.get("metadata") or {}
            artist = clip.get("display_name") or clip.get("handle") or ""
            title = clip.get("title") or ""
            raw_title, uploader = title, artist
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
            raw_title = info.get("title", "") or raw_title
            uploader = info.get("uploader", "") or ""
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

        # 5. tagging: the correction pass (1.5.0), once, right
        # after download. manual > supplied > fingerprint > MB
        # text > heuristic > uploader; see correct_tags. a cancel
        # that landed during download/ffmpeg aborts here, before
        # any tagging work or library write.
        _check_cancelled(job_id)
        set_job(job_id, status="tagging")
        duration = None
        try:
            from mutagen.mp3 import MP3
            duration = int(MP3(mp3_path).info.length)
        except Exception:
            duration = info.get("duration")
        correction = correct_tags(
            source=source, origin_id=origin_id, raw_title=raw_title,
            uploader=uploader, native_artist=artist,
            native_title=title, native_album=album, native_date=date,
            native_genre=genre,
            supplied={"artist": job.get("supplied_artist"),
                      "title": job.get("supplied_title"),
                      "album": job.get("supplied_album") or album},
            mp3_path=mp3_path, duration=duration)
        tags = correction["tags"]
        tag_source = correction["tag_source"]
        set_job(job_id, tag_source=tag_source)
        # filename follows corrected tags (best-effort rename;
        # library entry is authoritative if rename is blocked)
        new_stem = sanitize("%s - %s [%s]" % (
            tags["artist"] or "Unknown Artist",
            tags["title"] or origin_id, origin_id))
        if new_stem != stem:
            new_mp3 = os.path.join(subdir, new_stem + ".mp3")
            if not os.path.exists(new_mp3):
                try:
                    os.replace(mp3_path, new_mp3)
                    mp3_path = new_mp3
                    if jpg_path and os.path.exists(jpg_path):
                        new_jpg = os.path.join(subdir,
                                               new_stem + ".jpg")
                        os.replace(jpg_path, new_jpg)
                        jpg_path = new_jpg
                        if cover_url:
                            cover_url = cover_url.rsplit("/", 1)[0] \
                                + "/" + urllib.parse.quote(
                                    new_stem + ".jpg")
                    stem = new_stem
                except OSError:
                    pass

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
            # tagging audit (1.5.0): how these tags were decided,
            # re-runnable and reviewable, never silently mistagged
            "tag_source": tag_source,
            "tag_confidence": correction["tag_confidence"],
            "tag_review": correction["tag_review"],
            "mb_recording_id": correction["mb_recording_id"],
            "acoustid_id": correction["acoustid_id"],
            "supplied_artist": correction["supplied_artist"],
            "manual_fields": [],
            "year": int(tags["date"][:4]) if (tags.get("date") or "")[:4].isdigit() else None,
            "track_number": None,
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
                tag_source=tag_source, completed_sha=None)
        record_delegate_outcome(job.get("delegate_id")
                                or ZERO_DELEGATE_ID, source,
                                success=True)
    except _Cancelled:
        # cancelled: drop the job from the queue entirely and delete
        # any partial output, same as the failure path. the tmpdir
        # goes away in the finally below.
        with state_lock:
            queue[:] = [j for j in queue if j["job_id"] != job_id]
        save_queue()
        _remove_partial_files(source, origin_id)
        record_delegate_outcome(job.get("delegate_id")
                                or ZERO_DELEGATE_ID, source,
                                success=False, wall=False)
        print("cancelled: job %s abandoned" % job_id, flush=True)
    except Exception as e:
        # failure semantics (1.4.0, spec §3.5): a wall failure
        # requeues without consuming an attempt (the egress is
        # poisoned, not the job; the breaker pauses that source
        # for this delegate). an ordinary failure consumes one of
        # MAX_JOB_ATTEMPTS attempts, then lands in failed,
        # retryable from the ui / resubmit as always.
        wall = source == "youtube" and _is_youtube_wall(str(e))
        attempts = int(job.get("attempt") or 0)
        if wall:
            set_job(job_id, status="queued", error=str(e)[:300],
                    finished_at=None, delegate_id=None, lease_id=None,
                    lease_expires_at=None)
            disposition = "requeued (wall)"
        elif attempts + 1 >= MAX_JOB_ATTEMPTS:
            set_job(job_id, status="failed", error=str(e)[:300],
                    finished_at=now_iso(), attempt=attempts + 1,
                    delegate_id=None, lease_id=None,
                    lease_expires_at=None)
            disposition = "failed"
        else:
            set_job(job_id, status="queued", error=str(e)[:300],
                    finished_at=None, attempt=attempts + 1,
                    delegate_id=None, lease_id=None,
                    lease_expires_at=None)
            disposition = "requeued (attempt %d)" % (attempts + 1)
        print("job %s %s: %s" % (job_id, disposition, str(e)[:200]),
              flush=True)
        record_delegate_outcome(job.get("delegate_id")
                                or ZERO_DELEGATE_ID, source,
                                success=False, wall=wall)
        if wall:
            apply_wall_exclusion(
                job_id, job.get("delegate_id") or ZERO_DELEGATE_ID)
        # no ledger write on failure (1.2.0): a failed download is
        # not "handled" -- it stays retryable, and a tombstone an
        # explicit redownload was trying to lift stays deleted.
        # clean partial output: remove mp3/jpg for this origin id
        _remove_partial_files(source, origin_id)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


MAX_WORKERS = 3   # bounded concurrency (oz, Dec 9, 2026): a few jobs at
                    # once, never an extraordinary amount; tune as needed


def _lease_renewer(job_id, lease_id, stop):
    """Keep delegate-zero's lease alive while process_job runs
    (downloads can outlast 600s; expiry is for disappearance, not
    slowness). External delegates renew over http the same way."""
    while not stop.wait(LEASE_SECS / 2):
        with state_lock:
            for j in queue:
                if j["job_id"] == job_id and \
                        j.get("lease_id") == lease_id:
                    j["lease_expires_at"] = time.time() + LEASE_SECS
        save_queue()


def worker_loop():
    # delegate-zero (1.4.0): the master's own workers claim through
    # the same claim_jobs path as external delegates -- same leases,
    # pacing caps and wall routing, no special-casing. when this
    # box is walled on youtube and a delegate is healthy, youtube
    # jobs flow there and these workers keep doing other sources.
    while True:
        leases = claim_jobs(ZERO_DELEGATE_ID, 1) or []
        if not leases:
            time.sleep(2)
            continue
        job = find_job(leases[0]["job_id"])
        if job is None:
            continue
        stop = threading.Event()
        renewer = threading.Thread(
            target=_lease_renewer,
            args=(job["job_id"], leases[0]["lease_id"], stop),
            daemon=True)
        renewer.start()
        try:
            process_job(job)
        finally:
            stop.set()
        print("rate-limit: sleeping 5.0s cooldown before next job",
              flush=True)
        time.sleep(5)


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
    url, album?, artist?}]} (1.3.0; artist 1.5.0) into
    (source, entries, error). A supplied per-entry artist is
    authoritative metadata: it locks the artist field against
    every inference in the correction layer (see correct_tags);
    batch title likewise locks title identity, album locks
    album. Exactly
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
        for field in ("title", "url", "album", "artist"):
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



def _write_id3(mp3_path, fields):
    """Write ID3 frames for the given tag fields (1.5.0).
    fields keys: artist/title/album/year/track_number/lyrics;
    empty/None clears album/year/track_number/lyrics frames.
    Raises on failure -- callers decide atomicity. mutagen is a
    hard dependency on the master (requirements.txt)."""
    from mutagen.easyid3 import EasyID3
    from mutagen.id3 import ID3, USLT
    try:
        audio = EasyID3(mp3_path)
    except Exception:
        audio = EasyID3()
        audio.save(mp3_path)
        audio = EasyID3(mp3_path)
    for key in ("artist", "title", "album"):
        if key in fields:
            if fields[key]:
                audio[key] = fields[key]
            elif key in audio:
                del audio[key]
    if "year" in fields:
        if fields["year"]:
            audio["date"] = str(fields["year"])
        elif "date" in audio:
            del audio["date"]
    if "track_number" in fields:
        if fields["track_number"]:
            audio["tracknumber"] = str(fields["track_number"])
        elif "tracknumber" in audio:
            del audio["tracknumber"]
    audio.save()
    if "lyrics" in fields:
        id3 = ID3(mp3_path)
        id3.delall("USLT")
        if fields["lyrics"]:
            id3.add(USLT(encoding=3, lang="eng", desc="",
                         text=fields["lyrics"]))
        id3.save()


def _read_id3(mp3_path):
    """Read back the editable ID3 fields; {} when unreadable.
    Used for write-verify in /api/tags and dry-run divergence
    reporting."""
    try:
        from mutagen.easyid3 import EasyID3
        from mutagen.id3 import ID3
        audio = EasyID3(mp3_path)
        out = {}
        for key in ("artist", "title", "album"):
            vals = audio.get(key) or []
            out[key] = vals[0] if vals else ""
        date = (audio.get("date") or [""])[0]
        out["year"] = int(date[:4]) if date[:4].isdigit() else None
        track = (audio.get("tracknumber") or [""])[0]
        out["track_number"] = int(track.split("/")[0]) \
            if track.split("/")[0].isdigit() else None
        uslt = ID3(mp3_path).getall("USLT")
        out["lyrics"] = str(uslt[0].text) if uslt else ""
        return out
    except Exception:
        return {}


# ---------------------------------------------------------------- tags api
# manual ID3 editor + manual retag trigger (1.5.0, oz Dec 11
# 2026). POST /api/tags edits downloaded tracks only; POST
# /api/retag re-runs correction on manual trigger only -- one
# track, a selection, or all. no periodic retag exists.
TAG_EDIT_FIELDS = ("artist", "title", "album", "year",
                   "track_number", "lyrics")
TAG_BULK_FIELDS = ("artist", "album")
TAG_BULK_MAX_IDS = 500
RETAG_MAX_IDS = 5000
_tag_write_lock = threading.Lock()


def entry_file_path(url):
    """Resolve a stored audio/cover URL to a disk path inside the
    audio dir (known prefix, plain basename, inside subdir), or
    None. The URL comes from the library entry, never the
    client, and is still validated."""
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


def _validate_tag_fields(data, allowed):
    """Validate an edit dict -> (fields, error). Unknown fields
    are rejected (a typo must not silently no-op). Strings are
    trimmed; empty string clears album/lyrics, artist/title must
    stay non-empty. year: int or 'yyyy' string, normalized to
    int; ''/null clears. track_number: int >= 1; ''/null
    clears. bools are not ints here."""
    if not isinstance(data, dict) or not data:
        return None, "no tag fields supplied"
    unknown = [k for k in data if k not in allowed]
    if unknown:
        return None, "unknown field(s): " + ", ".join(sorted(unknown))
    fields = {}
    for key, value in data.items():
        if key in ("artist", "title", "album"):
            if not isinstance(value, str):
                return None, "%s must be a string" % key
            value = value.strip()
            if len(value) > 300:
                return None, "%s too long (max 300)" % key
            if key in ("artist", "title") and not value:
                return None, "%s must stay non-empty" % key
            fields[key] = value
        elif key == "lyrics":
            if not isinstance(value, str):
                return None, "lyrics must be a string"
            if len(value) > 200000:
                return None, "lyrics too long (max 200000)"
            fields[key] = value
        elif key == "year":
            if value is None or value == "":
                fields[key] = None
            elif isinstance(value, bool):
                return None, "year must be an int or yyyy string"
            elif isinstance(value, int):
                if not 1000 <= value <= 9999:
                    return None, "year out of range"
                fields[key] = value
            elif isinstance(value, str) and \
                    re.fullmatch(r"\d{4}", value.strip()):
                fields[key] = int(value.strip())
            else:
                return None, "year must be an int or yyyy string"
        elif key == "track_number":
            if value is None or value == "":
                fields[key] = None
            elif isinstance(value, bool) or \
                    not isinstance(value, int) or \
                    not 1 <= value <= 999:
                return None, "track_number must be an int 1-999"
            else:
                fields[key] = value
    return fields, None


def apply_tag_edit(lib_id, fields, manual=True):
    """Atomically apply tag fields to one library track: ID3
    write (temp copy, write, read-back verify, replace) and
    library update both land or neither does. On any failure the
    original file bytes and entry are restored/untouched.
    Returns (entry_copy, None) or (None, (code, error))."""
    with _tag_write_lock:
        with state_lock:
            entry = None
            for e in library:
                if e.get("id") == lib_id:
                    entry = e
                    break
            if entry is None:
                return None, (404, "not in library")
            before = dict(entry)
        mp3_path = entry_file_path(before.get("audio_url"))
        if not mp3_path or not os.path.exists(mp3_path):
            return None, (500, "audio file not found; entry left alone")
        tmp_path = mp3_path + ".tagtmp-" + secrets.token_hex(6)
        backup_path = mp3_path + ".tagbak-" + secrets.token_hex(6)
        try:
            shutil.copy2(mp3_path, tmp_path)
            _write_id3(tmp_path, fields)
            readback = _read_id3(tmp_path)
            for key, value in fields.items():
                if readback.get(key) != value:
                    raise RuntimeError(
                        "id3 verify mismatch on %s" % key)
            shutil.copy2(mp3_path, backup_path)
            os.replace(tmp_path, mp3_path)
            try:
                with state_lock:
                    live = None
                    for e in library:
                        if e.get("id") == lib_id:
                            live = e
                            break
                    if live is None:
                        raise RuntimeError("entry vanished mid-edit")
                    for key, value in fields.items():
                        live[key] = value
                    if manual:
                        mf = set(live.get("manual_fields") or [])
                        mf.update(fields.keys())
                        live["manual_fields"] = sorted(mf)
                        live["tag_source"] = "manual"
                        live["edited_at"] = now_iso()
                    updated = dict(live)
                save_library()
            except Exception:
                # roll the file back; library save is atomic
                # (save_json) so a failed save left it unchanged,
                # and the in-memory entry is restored below.
                os.replace(backup_path, mp3_path)
                with state_lock:
                    for e in library:
                        if e.get("id") == lib_id:
                            e.clear()
                            e.update(before)
                raise
            return updated, None
        except Exception as e:
            return None, (500, "tag write failed: %s" % str(e)[:200])
        finally:
            for path in (tmp_path, backup_path):
                try:
                    if os.path.exists(path):
                        os.unlink(path)
                except OSError:
                    pass


# ---- manual retag jobs ---------------------------------------------
_retag_lock = threading.Lock()
_retag_jobs = {}


def _load_retag_jobs():
    global _retag_jobs
    data = load_json(RETAG_JOBS_FILE, {})
    if isinstance(data, dict):
        _retag_jobs = data
        for job in _retag_jobs.values():
            if job.get("state") in ("queued", "running"):
                # a restart mid-retag: the pass is manual-only, so
                # it does not resume itself; report it honestly.
                job["state"] = "interrupted"


def _save_retag_jobs():
    # keep the last 20 jobs, newest first by creation
    jobs = sorted(_retag_jobs.values(),
                  key=lambda j: j.get("created_at") or "",
                  reverse=True)[:20]
    try:
        save_json(RETAG_JOBS_FILE, {j["job_id"]: j for j in jobs})
    except Exception:
        pass


def _retag_one(entry, force, dry_run):
    """Correction re-run for one library entry. Returns the
    per-track result record. dry_run computes the proposal and
    writes no tags/library (lookup cache may populate)."""
    lib_id = entry.get("id")
    source = entry.get("source")
    prefix_source, origin_id = _split_library_id(lib_id)
    source = source or prefix_source
    manual_fields = entry.get("manual_fields") or []
    manual = {f: entry.get(f) for f in manual_fields
              if f in ("artist", "title", "album")}
    mp3_path = entry_file_path(entry.get("audio_url"))
    correction = correct_tags(
        source=source, origin_id=origin_id,
        raw_title=entry.get("title") or "",
        uploader=entry.get("artist") or "",
        native_artist=entry.get("artist") or "",
        native_title=entry.get("title") or "",
        native_album=entry.get("album") or "",
        supplied={"artist": entry.get("supplied_artist")},
        manual=manual, mp3_path=mp3_path,
        duration=entry.get("duration"), force=force)
    tags = correction["tags"]
    proposed = {}
    for field in ("artist", "title", "album"):
        if tags[field] != (entry.get(field) or ""):
            proposed[field] = tags[field]
    # manual fields blocked a change the automation wanted:
    blocked = []
    if manual and not force:
        # recompute without manual to see what was suppressed
        auto = correct_tags(
            source=source, origin_id=origin_id,
            raw_title=entry.get("title") or "",
            uploader=entry.get("artist") or "",
            native_artist=entry.get("artist") or "",
            native_title=entry.get("title") or "",
            native_album=entry.get("album") or "",
            supplied={"artist": entry.get("supplied_artist")},
            manual={}, mp3_path=None,
            duration=entry.get("duration"), force=force,
            allow_network=False)
        for field in manual:
            if auto["tags"].get(field) != entry.get(field):
                blocked.append(field)
    result = {"id": lib_id, "category": correction["category"],
              "tag_source": correction["tag_source"],
              "tag_confidence": correction["tag_confidence"],
              "tag_review": correction["tag_review"],
              "proposed": proposed, "blocked_manual": blocked,
              "changed": False, "error": None}
    # id3 vs library divergence, for the dry-run report
    if mp3_path and os.path.exists(mp3_path):
        id3 = _read_id3(mp3_path)
        div = {f: {"id3": id3.get(f), "library": entry.get(f)}
               for f in ("artist", "title", "album")
               if (id3.get(f) or "") != (entry.get(f) or "")}
        if div:
            result["id3_divergence"] = div
    if dry_run or (not proposed and not result.get(
            "id3_divergence")):
        if blocked and not proposed:
            result["category"] = "manual-excluded"
        return result
    fields = dict(proposed)
    if result.get("id3_divergence"):
        # delegate artifacts can arrive with empty id3 (no mutagen
        # on that host); apply syncs all three frames from the
        # corrected tags, not just the changed fields.
        for field in ("artist", "title", "album"):
            fields[field] = tags[field]
        result["id3_sync"] = True
    updated, err = apply_tag_edit(lib_id, fields, manual=False)
    if err:
        result["error"] = err[1]
        return result
    # audit fields ride along outside the atomic tag edit
    with state_lock:
        for e in library:
            if e.get("id") == lib_id:
                e["tag_source"] = correction["tag_source"]
                e["tag_confidence"] = correction["tag_confidence"]
                e["tag_review"] = correction["tag_review"]
                if correction["mb_recording_id"]:
                    e["mb_recording_id"] = \
                        correction["mb_recording_id"]
                if correction["acoustid_id"]:
                    e["acoustid_id"] = correction["acoustid_id"]
                if correction["supplied_artist"]:
                    e["supplied_artist"] = \
                        correction["supplied_artist"]
    save_library()
    result["changed"] = True
    return result


def _run_retag_job(job_id):
    with _retag_lock:
        job = _retag_jobs.get(job_id)
    if not job:
        return
    job["state"] = "running"
    _save_retag_jobs()
    for lib_id in job["_ids"]:
        with state_lock:
            entry = None
            for e in library:
                if e.get("id") == lib_id:
                    entry = dict(e)
                    break
        if entry is None:
            result = {"id": lib_id, "category": "error",
                      "changed": False, "error": "not in library",
                      "proposed": {}, "blocked_manual": []}
        else:
            try:
                result = _retag_one(entry, job["force"],
                                    job["dry_run"])
            except Exception as e:
                result = {"id": lib_id, "category": "error",
                          "changed": False,
                          "error": str(e)[:200], "proposed": {},
                          "blocked_manual": []}
        job["results"].append(result)
        job["done"] += 1
        if result.get("changed") or \
                (job["dry_run"] and result.get("proposed")):
            job["changed"] += 1
        if result.get("blocked_manual"):
            job["skipped_manual"] += 1
        if result.get("error"):
            job["errors"] += 1
        if result.get("tag_review"):
            job["flagged_review"] += 1
        cat = result.get("category") or "unchanged"
        job["categories"][cat] = job["categories"].get(cat, 0) + 1
        _save_retag_jobs()
    job["state"] = "done"
    job["finished_at"] = now_iso()
    _save_retag_jobs()


def start_retag(ids, force=False, dry_run=False):
    """Start a manual retag job -> (job, None) or (None, error).
    One retag at a time: it is rate-limited against musicbrainz
    and a second concurrent pass would only contend."""
    with _retag_lock:
        for job in _retag_jobs.values():
            if job.get("state") in ("queued", "running"):
                return None, ("retag already running: "
                              + job["job_id"])
        job_id = "retag-" + secrets.token_hex(6)
        job = {"job_id": job_id, "state": "queued", "done": 0,
               "total": len(ids), "changed": 0,
               "skipped_manual": 0, "errors": 0,
               "flagged_review": 0, "categories": {},
               "force": bool(force), "dry_run": bool(dry_run),
               "created_at": now_iso(), "finished_at": None,
               "results": [], "_ids": list(ids)}
        _retag_jobs[job_id] = job
    _save_retag_jobs()
    threading.Thread(target=_run_retag_job, args=(job_id,),
                     daemon=True).start()
    return job, None


def retag_job_view(job):
    """Public progress shape (player contract): state/done/total/
    changed/skipped_manual/errors, plus additive audit fields."""
    return {k: job.get(k) for k in (
        "job_id", "state", "done", "total", "changed",
        "skipped_manual", "errors", "flagged_review",
        "categories", "force", "dry_run", "created_at",
        "finished_at", "results")}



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
                             "GET, POST, PUT, PATCH, DELETE, OPTIONS")
            self.send_header("Access-Control-Allow-Headers",
                             "Content-Type, Authorization, X-Lease-Id, "
                             "X-Artifact-Sha256")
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

    def _reject_delegate_bearer(self, path):
        """A delegate token is scoped to /api/delegate/* only.
        Presented anywhere else -- enqueue, delete, library, even
        public status -- it gets 401 (spec §3.1, test-asserted)."""
        if path.startswith("/api/delegate/"):
            return False
        if _delegate_for_token(_bearer_token(self)) is not None:
            self._json(401, {"error": "delegate token not valid here"})
            return True
        return False

    def _do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        if self._reject_delegate_bearer(path):
            return
        if path == "/api/delegates":
            if not self._require_auth():
                return
            return self._list_delegates()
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
        m = re.fullmatch(r"/api/retag/([^/]+)", path)
        if m:
            if not self._require_auth():
                return
            job = _retag_jobs.get(urllib.parse.unquote(m.group(1)))
            if not job:
                return self._json(404, {"error": "no such retag job"})
            return self._json(200, retag_job_view(job))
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

    def do_PUT(self):
        try:
            self._do_PUT()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print("PUT error: %r" % e, flush=True)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def _do_PUT(self):
        path = urllib.parse.urlparse(self.path).path
        m = re.fullmatch(r"/api/delegate/jobs/([^/]+)/artifact", path)
        if m:
            return self._delegate_upload(
                urllib.parse.unquote(m.group(1)))
        self.close_connection = True
        self._json(404, {"error": "not found"})

    def do_DELETE(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            if self._reject_delegate_bearer(path):
                return
            m = re.fullmatch(r"/api/delegates/([^/]+)", path)
            if m:
                if not self._require_auth():
                    return
                return self._revoke_delegate(
                    urllib.parse.unquote(m.group(1)))
            self._json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print("DELETE error: %r" % e, flush=True)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def do_PATCH(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            if self._reject_delegate_bearer(path):
                return
            m = re.fullmatch(r"/api/delegates/([^/]+)", path)
            if m:
                if not self._require_auth():
                    return
                return self._patch_delegate(
                    urllib.parse.unquote(m.group(1)))
            self._body()
            self._json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            print("PATCH error: %r" % e, flush=True)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def _do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/delegate/") and \
                _delegate_for_token(_bearer_token(self)) is not None:
            self._body()    # drain first, keep-alive hygiene
            return self._json(401, {"error":
                                    "delegate token not valid here"})
        if path == "/api/delegates":
            if not self._require_auth():
                return
            return self._create_delegate()
        if path == "/api/delegate/hello":
            return self._delegate_hello()
        if path == "/api/delegate/heartbeat":
            return self._delegate_heartbeat()
        if path == "/api/delegate/claim":
            return self._delegate_claim()
        if path == "/api/delegate/lease/renew":
            return self._delegate_renew()
        m = re.fullmatch(r"/api/delegate/jobs/([^/]+)/(complete|fail)",
                         path)
        if m:
            job_id = urllib.parse.unquote(m.group(1))
            if m.group(2) == "complete":
                return self._delegate_complete(job_id)
            return self._delegate_fail(job_id)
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
        if path == "/api/tags":
            if not self._require_auth():
                return
            return self._tags()
        if path == "/api/retag":
            if not self._require_auth():
                return
            return self._retag()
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

    # -- delegates: operator management (1.4.0) ----------------------
    def _create_delegate(self):
        data = self._body()
        name = str(data.get("name") or "").strip()
        if not name or len(name) > 64:
            return self._json(400, {"error": "missing or overlong name"})
        sources = data.get("sources") or list(KNOWN_SOURCES)
        if not isinstance(sources, list) or not sources or \
                any(s not in KNOWN_SOURCES for s in sources):
            return self._json(400, {"error": "bad sources"})
        try:
            concurrency = max(1, min(8, int(
                data.get("concurrency") or
                DELEGATE_SOURCE_CONCURRENCY)))
        except (TypeError, ValueError):
            return self._json(400, {"error": "bad concurrency"})
        with state_lock:
            if any(d.get("name") == name and not d.get("revoked")
                   for d in delegates):
                return self._json(409, {"error":
                                        "delegate name already exists"})
            token = secrets.token_urlsafe(32)
            record = {
                "delegate_id": "dlg_" + secrets.token_hex(6),
                "name": name,
                "token_hash": hashlib.sha256(
                    token.encode()).hexdigest(),
                "created_at": now_iso(), "last_seen_at": None,
                "last_seen_epoch": None, "revoked": False,
                "is_zero": False, "sources": sources,
                "concurrency": concurrency, "hostname": None,
                "version": None, "wall": {},
            }
            delegates.append(record)
        save_delegates()
        print("delegate: created %s (%s)" % (name,
                                             record["delegate_id"]),
              flush=True)
        # token shown once, here; only its hash is stored.
        self._json(201, {"delegate_id": record["delegate_id"],
                         "token": token})

    def _list_delegates(self):
        with state_lock:
            out = [{k: v for k, v in d.items() if k != "token_hash"}
                   for d in delegates]
        self._json(200, {"delegates": out})

    def _patch_delegate(self, delegate_id):
        """Operator PATCH (1.5.4): adjust a delegate's concurrency
        ceiling without revoke+recreate (which would strand the
        token in the delegate's env). Body: {"concurrency": 1-8}
        only. Raising above the default 2 also raises that
        delegate's per-source cap to the grant (see
        DELEGATE_SOURCE_CONCURRENCY note); hello still narrows,
        never widens, so the delegate's own env must match a raise
        before it takes effect. Lowering takes effect on the next
        claim immediately. Delegate-zero is rejected: its workers
        are MAX_WORKERS, not an operator grant. Revoked: 409."""
        data = self._body()
        if not isinstance(data, dict) or \
                set(data) != {"concurrency"}:
            return self._json(400, {"error":
                                    "body must be {concurrency}"})
        value = data.get("concurrency")
        if isinstance(value, bool) or not isinstance(value, int) \
                or not 1 <= value <= 8:
            return self._json(400, {"error":
                                    "concurrency must be int 1-8"})
        with state_lock:
            _zero_delegate_locked()
            record = _delegate_by_id_locked(delegate_id)
            if record is None:
                return self._json(404, {"error": "no such delegate"})
            if record.get("is_zero"):
                return self._json(400, {"error":
                                        "delegate-zero concurrency "
                                        "is not patchable"})
            if record.get("revoked"):
                return self._json(409, {"error":
                                        "delegate is revoked"})
            record["concurrency"] = value
            name = record.get("name")
        save_delegates()
        print("delegate: patched %s (%s) concurrency=%d" % (
            name, delegate_id, value), flush=True)
        self._json(200, {"ok": True, "delegate_id": delegate_id,
                         "concurrency": value})

    def _revoke_delegate(self, delegate_id):
        with state_lock:
            _zero_delegate_locked()
            record = _delegate_by_id_locked(delegate_id)
            if record is None:
                return self._json(404, {"error": "no such delegate"})
            if record.get("is_zero"):
                return self._json(400, {"error":
                                        "delegate-zero cannot be revoked"})
            record["revoked"] = True
            record["revoked_at"] = now_iso()
            name = record.get("name")
        save_delegates()
        # existing leases are left to expire (or complete/fail under
        # the revoked token -- see _delegate_auth); new claims,
        # hello and heartbeat get 401 from here on.
        print("delegate: revoked %s (%s)" % (name, delegate_id),
              flush=True)
        self._json(200, {"ok": True, "delegate_id": delegate_id})

    # -- delegates: protocol endpoints --------------------------------
    def _delegate_auth(self, allow_revoked_lease=False):
        """Authenticate a delegate bearer token. Returns the record
        or None (401 already sent, body drained for json posts).
        Revoked delegates: hello/heartbeat/claim are dead; with
        allow_revoked_lease, renew/upload/complete/fail still work
        for jobs already held, so an in-flight artifact can land
        instead of expiring -- revocation stops new work, it does
        not strand finished work."""
        record = _delegate_for_token(_bearer_token(self))
        if record is None or (record.get("revoked")
                              and not allow_revoked_lease):
            if self.command == "POST":
                self._body()
            else:
                self.close_connection = True
            self._json(401, {"error": "unauthorized delegate"})
            return None
        return record

    def _touch_delegate(self, record):
        now = time.time()
        with state_lock:
            record["last_seen_epoch"] = now
            record["last_seen_at"] = _iso_from_epoch(now)

    def _delegate_hello(self):
        record = self._delegate_auth()
        if record is None:
            return
        data = self._body()
        version = str(data.get("version") or "0.0.0")
        def _ver(v):
            parts = []
            for piece in v.split(".")[:3]:
                try:
                    parts.append(int(piece))
                except ValueError:
                    parts.append(0)
            return tuple(parts + [0] * (3 - len(parts)))
        if _ver(version) < _ver(MIN_DELEGATE_VERSION):
            return self._json(426, {
                "error": "delegate version %s below protocol floor %s; "
                         "upgrade the delegate program"
                         % (version, MIN_DELEGATE_VERSION),
                "min_delegate_version": MIN_DELEGATE_VERSION})
        sources = data.get("sources")
        with state_lock:
            if isinstance(sources, list) and sources and all(
                    s in KNOWN_SOURCES for s in sources):
                # hello narrows, never widens, the operator-granted
                # sources: a delegate without suno credentials
                # doesn't list suno, and cannot grant itself more.
                granted = record.get("sources") or list(KNOWN_SOURCES)
                record["sources"] = [s for s in sources
                                     if s in granted] or granted
            try:
                concurrency = int(data.get("concurrency") or 0)
            except (TypeError, ValueError):
                concurrency = 0
            if concurrency > 0:
                # lower of operator cap and delegate self-cap wins
                record["concurrency"] = max(1, min(
                    int(record.get("concurrency") or concurrency),
                    concurrency))
            record["hostname"] = str(data.get("hostname") or "")[:128] \
                or record.get("hostname")
            record["version"] = version[:32]
        self._touch_delegate(record)
        save_delegates()
        print("delegate: hello from %s (%s, v%s)" % (
            record.get("name"), record.get("hostname"), version),
            flush=True)
        self._json(200, {"delegate_id": record["delegate_id"],
                         "heartbeat_secs": HEARTBEAT_SECS,
                         "lease_secs": LEASE_SECS,
                         "min_delegate_version": MIN_DELEGATE_VERSION})

    def _delegate_heartbeat(self):
        record = self._delegate_auth()
        if record is None:
            return
        data = self._body()
        now = time.time()
        with state_lock:
            record["load"] = data.get("load")
            record["disk_free_bytes"] = data.get("disk_free_bytes")
            wall = data.get("wall")
            if isinstance(wall, dict):
                for source, reported in wall.items():
                    if source not in KNOWN_SOURCES or \
                            not isinstance(reported, dict):
                        continue
                    entry = record.setdefault("wall", {}).setdefault(
                        source, _wall_entry())
                    entry["reported_state"] = str(
                        reported.get("state") or "")[:32] or None
                    cooldown = _parse_iso(
                        reported.get("cooldown_until"))
                    entry["reported_cooldown_until"] = (
                        cooldown.timestamp() if cooldown else 0.0)
        self._touch_delegate(record)
        save_delegates()
        self._json(200, {"ok": True})

    def _delegate_claim(self):
        record = self._delegate_auth()
        if record is None:
            return
        data = self._body()
        try:
            max_jobs = max(1, min(8, int(data.get("max_jobs") or 1)))
        except (TypeError, ValueError):
            max_jobs = 1
        self._touch_delegate(record)
        leases = claim_jobs(record["delegate_id"], max_jobs)
        if leases is None:
            return self._json(401, {"error": "unauthorized delegate"})
        self._json(200, {"leases": leases})

    def _leased_job(self, record, job_id, lease_id):
        """(job, None) when this delegate holds a live lease on the
        job, else (None, (code, error)). Expired leases are reset
        to queued on sight. Caller does NOT hold state_lock."""
        now = time.time()
        with state_lock:
            job = None
            for j in queue:
                if j["job_id"] == job_id:
                    job = j
                    break
            if job is None:
                return None, (404, "job not found")
            if job.get("status") == "done":
                return dict(job), None     # idempotency checks decide
            if job.get("delegate_id") != record["delegate_id"] or \
                    not lease_id or \
                    not hmac.compare_digest(
                        str(job.get("lease_id") or ""), str(lease_id)):
                return None, (403, "job not leased to this delegate")
            if (job.get("lease_expires_at") or 0) <= now:
                _expire_leases_locked(now)
                return None, (409, "lease expired")
            return dict(job), None

    def _delegate_renew(self):
        record = self._delegate_auth(allow_revoked_lease=True)
        if record is None:
            return
        data = self._body()
        lease_id = data.get("lease_id")
        now = time.time()
        with state_lock:
            job = None
            for j in queue:
                if j.get("lease_id") == lease_id and \
                        j.get("delegate_id") == record["delegate_id"]:
                    job = j
                    break
            if job is None:
                return self._json(404, {"error": "no such lease"})
            if (job.get("lease_expires_at") or 0) <= now:
                _expire_leases_locked(now)
                return self._json(409, {"error": "lease expired"})
            job["lease_expires_at"] = now + LEASE_SECS
        save_queue()
        self._touch_delegate(record)
        self._json(200, {"ok": True,
                         "expires_at": _iso_from_epoch(now + LEASE_SECS)})

    def _delegate_upload(self, job_id):
        record = self._delegate_auth(allow_revoked_lease=True)
        if record is None:
            return
        lease_id = self.headers.get("X-Lease-Id", "")
        want_sha = (self.headers.get("X-Artifact-Sha256", "")
                    .strip().lower())
        staged_path, meta_path = _staged_paths(job_id)
        if staged_path is None:
            self.close_connection = True
            return self._json(400, {"error": "bad job id"})
        job, err = self._leased_job(record, job_id, lease_id)
        if err is not None:
            self.close_connection = True
            return self._json(err[0], {"error": err[1]})
        if job.get("status") == "done":
            # idempotent re-upload of the artifact that completed
            self.close_connection = True
            if want_sha and want_sha == job.get("completed_sha"):
                return self._json(200, {"ok": True,
                                        "sha256": want_sha,
                                        "status": "already_done"})
            return self._json(409, {"error": "job already done"})
        if not re.fullmatch(r"[0-9a-f]{64}", want_sha):
            self.close_connection = True
            return self._json(400, {"error": "bad X-Artifact-Sha256"})
        try:
            length = int(self.headers.get("Content-Length") or -1)
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            return self._json(411, {"error": "content-length required"})
        if length > ARTIFACT_MAX_BYTES:
            self.close_connection = True
            return self._json(413, {"error": "artifact over 50mb cap"})
        os.makedirs(STAGED_DIR, exist_ok=True)
        tmp_path = staged_path + ".tmp-" + secrets.token_hex(6)
        digest = hashlib.sha256()
        received = 0
        try:
            with open(tmp_path, "wb") as f:
                remaining = length
                while remaining > 0:
                    # stream, cap enforced while reading: a lying
                    # content-length cannot buffer 50mb+ in ram or
                    # fill the disk past the cap.
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > ARTIFACT_MAX_BYTES:
                        raise ValueError("oversize")
                    digest.update(chunk)
                    f.write(chunk)
                    remaining -= len(chunk)
        except ValueError:
            self.close_connection = True
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return self._json(413, {"error": "artifact over 50mb cap"})
        if received != length:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return self._json(400, {"error": "truncated upload"})
        sha = digest.hexdigest()
        if sha != want_sha:
            os.unlink(tmp_path)
            return self._json(422, {"error": "sha256 mismatch"})
        # idempotent per (job, sha): same bytes re-PUT after a
        # network flake ack without rewriting the staged file.
        existing = load_json(meta_path, {})
        if existing.get("sha256") == sha and \
                os.path.exists(staged_path):
            os.unlink(tmp_path)
            return self._json(200, {"ok": True, "bytes": received,
                                    "sha256": sha})
        duration = _probe_audio(tmp_path)
        if duration is None:
            os.unlink(tmp_path)
            return self._json(422, {"error":
                                    "artifact failed ffprobe verification"})
        os.replace(tmp_path, staged_path)
        save_json(meta_path, {"sha256": sha, "bytes": received,
                              "duration": duration,
                              "delegate_id": record["delegate_id"],
                              "uploaded_at": now_iso()})
        self._touch_delegate(record)
        print("delegate: %s uploaded artifact for job %s (%d bytes)"
              % (record.get("name"), job_id, received), flush=True)
        self._json(200, {"ok": True, "bytes": received, "sha256": sha})

    def _delegate_complete(self, job_id):
        record = self._delegate_auth(allow_revoked_lease=True)
        if record is None:
            return
        data = self._body()
        lease_id = data.get("lease_id")
        sha = str(data.get("sha256") or "").strip().lower()
        job, err = self._leased_job(record, job_id, lease_id)
        if err is not None:
            return self._json(err[0], {"error": err[1]})
        if job.get("status") == "done":
            # complete is idempotent; first complete wins, a second
            # delegate (or a retry) acks without double-registering.
            if sha and sha == job.get("completed_sha"):
                return self._json(200, {"ok": True, "status": "done",
                                        "library_id": _library_id(
                                            job["source"],
                                            job["origin_id"])})
            return self._json(200, {"ok": True,
                                    "status": "already_done"})
        staged_path, meta_path = _staged_paths(job_id)
        meta = load_json(meta_path, {}) if meta_path else {}
        if not sha or meta.get("sha256") != sha or \
                not os.path.exists(staged_path or ""):
            return self._json(409, {"error":
                                    "no staged artifact for that sha; "
                                    "upload first"})
        metadata = data.get("metadata") or {}
        if not isinstance(metadata, dict):
            return self._json(400, {"error": "bad metadata"})
        # delegate-supplied metadata is untrusted input: strings
        # capped, duration range-checked against the ffprobe
        # duration master measured at upload (±10%), filename
        # derived master-side below, never from delegate strings.
        def _s(key, cap):
            return str(metadata.get(key) or "")[:cap]
        title = _s("title", 300) or job.get("title") or job["origin_id"]
        artist = _s("artist", 300)
        album = _s("album", 300) or job.get("album") or ""
        lyrics = _s("lyrics", 200000)
        synced = _s("synced_lyrics", 200000)
        try:
            duration = int(metadata.get("duration") or 0) or None
        except (TypeError, ValueError):
            duration = None
        probed = meta.get("duration")
        if duration is not None and probed:
            if abs(duration - probed) > max(2.0, probed * 0.10):
                return self._json(422, {"error":
                                        "metadata duration disagrees "
                                        "with ffprobe"})
        duration = duration or (int(probed) if probed else None)
        cover_bytes = None
        cover = data.get("cover")
        if cover:
            try:
                cover_bytes = base64.b64decode(
                    cover.get("bytes_base64") or "", validate=True)
            except Exception:
                return self._json(422, {"error": "bad cover base64"})
            if len(cover_bytes) > COVER_MAX_BYTES or \
                    not cover_bytes.startswith(b"\xff\xd8"):
                return self._json(422, {"error":
                                        "cover is not a jpeg under cap"})
            cover_sha = str(cover.get("sha256") or "").lower()
            if cover_sha and cover_sha != hashlib.sha256(
                    cover_bytes).hexdigest():
                return self._json(422, {"error": "cover sha256 mismatch"})
        source = job["source"]
        origin_id = job["origin_id"]
        # correction at registration (1.5.0): delegate metadata is
        # native input, never authority -- supplied/catalog locks
        # and the correction precedence decide final tags
        # master-side, so an old delegate build cannot mistag.
        # network bounded inside correct_tags; failure falls
        # through to best available tags, never blocks complete.
        correction = correct_tags(
            source=source, origin_id=origin_id,
            raw_title=job.get("title") or title,
            uploader=artist, native_artist=artist,
            native_title=title, native_album=album,
            supplied={"artist": job.get("supplied_artist"),
                      "title": job.get("supplied_title"),
                      "album": job.get("supplied_album")},
            mp3_path=staged_path, duration=duration)
        artist = correction["tags"]["artist"] or artist
        title = correction["tags"]["title"] or title
        album = correction["tags"]["album"] or album
        subdir = {"youtube": YT_DIR, "soundcloud": SC_DIR,
                  "suno": SUNO_DIR}[source]
        stem = sanitize("%s - %s [%s]" % (artist or "Unknown Artist",
                                          title or origin_id,
                                          origin_id))
        os.makedirs(subdir, exist_ok=True)
        mp3_path = os.path.join(subdir, stem + ".mp3")
        if os.path.commonpath([mp3_path, subdir]) != subdir:
            return self._json(400, {"error": "bad derived filename"})
        lib_id = _library_id(source, origin_id)
        now = time.time()
        discarded = None
        with state_lock:
            # re-check under the lock: the world may have moved
            # while metadata was validated.
            live = None
            for j in queue:
                if j["job_id"] == job_id:
                    live = j
                    break
            if live is None:
                return self._json(404, {"error": "job not found"})
            if live.get("status") == "done":
                return self._json(200, {"ok": True,
                                        "status": "already_done"})
            if live.get("cancelled"):
                queue[:] = [j for j in queue
                            if j["job_id"] != job_id]
                discarded = "cancelled"
            else:
                ledger_entry = _ledger_find_locked(source, origin_id)
                deleted_at = _parse_iso(
                    (ledger_entry or {}).get("deleted_at"))
                claimed_epoch = live.get("claimed_epoch") or 0
                if ledger_entry is not None and \
                        ledger_entry.get("state") == "deleted" and \
                        deleted_at is not None and \
                        deleted_at.timestamp() > claimed_epoch:
                    # tombstone newer than the claim wins: the
                    # delete was deliberate, an in-flight download
                    # does not undo it.
                    discarded = "tombstoned"
                elif any(e.get("id") == lib_id for e in library):
                    discarded = "already_in_library"
            if discarded:
                if discarded != "cancelled":
                    live["status"] = "done"
                    live["finished_at"] = now_iso()
                    live["discarded"] = discarded
                    live["completed_sha"] = sha
                for k in ("delegate_id", "lease_id",
                          "lease_expires_at"):
                    live.pop(k, None)
            else:
                # atomic registration: file move, library append,
                # ledger flip and job-done under the state lock.
                if os.path.exists(mp3_path):
                    os.unlink(staged_path)
                else:
                    shutil.move(staged_path, mp3_path)
                os.chmod(mp3_path, 0o644)
                cover_url = None
                if cover_bytes:
                    jpg_path = os.path.join(subdir, stem + ".jpg")
                    with open(jpg_path, "wb") as f:
                        f.write(cover_bytes)
                    os.chmod(jpg_path, 0o644)
                    prefix = {"youtube": "/youtube/",
                              "soundcloud": "/soundcloud/",
                              "suno": "/suno-added/"}[source]
                    cover_url = AUDIO_HOST + prefix + \
                        urllib.parse.quote(os.path.basename(jpg_path))
                # master-side ID3 rewrite with corrected tags:
                # delegate artifact tags are superseded here.
                try:
                    _write_id3(mp3_path, {
                        "artist": artist, "title": title,
                        "album": album, "lyrics": lyrics})
                except Exception as e:
                    print("delegate complete: id3 rewrite failed "
                          "for %s: %r" % (lib_id, e), flush=True)
                entry = {
                    "id": lib_id, "title": title, "artist": artist,
                    "album": album, "duration": duration,
                    "audio_url": AUDIO_HOST + {
                        "youtube": "/youtube/",
                        "soundcloud": "/soundcloud/",
                        "suno": "/suno-added/"}[source] +
                        urllib.parse.quote(os.path.basename(mp3_path)),
                    "cover_url": cover_url, "added_at": now_iso(),
                    "origin_url": job.get("origin_url") or
                        _default_origin_url(source, origin_id),
                    "source": source, "lyrics": lyrics,
                    "synced_lyrics": synced,
                    "tag_source": correction["tag_source"],
                    "tag_confidence": correction["tag_confidence"],
                    "tag_review": correction["tag_review"],
                    "mb_recording_id": correction["mb_recording_id"],
                    "acoustid_id": correction["acoustid_id"],
                    "supplied_artist": correction["supplied_artist"],
                    "manual_fields": [],
                    "year": int(correction["tags"]["date"][:4])
                            if (correction["tags"].get("date")
                                or "")[:4].isdigit() else None,
                    "track_number": None,
                }
                library.append(entry)
                _ledger_record_present_locked(entry)
                live["status"] = "done"
                live["finished_at"] = now_iso()
                live["completed_sha"] = sha
                for k in ("delegate_id", "lease_id",
                          "lease_expires_at"):
                    live.pop(k, None)
        # staged bytes are consumed or discarded either way
        for path in (staged_path, meta_path):
            try:
                if path and os.path.exists(path):
                    os.unlink(path)
            except OSError:
                pass
        save_queue()
        if not discarded:
            save_library()
            save_ledger()
        record_delegate_outcome(record["delegate_id"], source,
                                success=True, now=now)
        self._touch_delegate(record)
        print("delegate: %s completed job %s (%s)%s" % (
            record.get("name"), job_id, lib_id,
            " discarded=" + discarded if discarded else ""),
            flush=True)
        if discarded == "already_in_library":
            return self._json(200, {"ok": True,
                                    "status": "already_done",
                                    "library_id": lib_id})
        body = {"ok": True, "status": "done", "library_id": lib_id}
        if discarded:
            body["discarded"] = discarded
        self._json(200, body)

    def _delegate_fail(self, job_id):
        record = self._delegate_auth(allow_revoked_lease=True)
        if record is None:
            return
        data = self._body()
        job, err = self._leased_job(record, job_id,
                                    data.get("lease_id"))
        if err is not None:
            return self._json(err[0], {"error": err[1]})
        if job.get("status") == "done":
            return self._json(200, {"ok": True,
                                    "status": "already_done"})
        error = str(data.get("error") or "delegate reported failure")
        # master re-derives the wall signature for youtube instead
        # of trusting the flag alone; the delegate's flag counts for
        # other sources (their walls have other signatures).
        wall = bool(data.get("wall_signature")) and (
            job["source"] != "youtube" or _is_youtube_wall(error))
        attempts = int(job.get("attempt") or 0)
        with state_lock:
            live = None
            for j in queue:
                if j["job_id"] == job_id:
                    live = j
                    break
            if live is None:
                return self._json(404, {"error": "job not found"})
            if live.get("cancelled"):
                queue[:] = [j for j in queue if j["job_id"] != job_id]
                disposition = "cancelled"
            elif wall:
                live.update(status="queued", error=error[:300],
                            finished_at=None)
                disposition = "requeued"
            elif attempts + 1 >= MAX_JOB_ATTEMPTS:
                live.update(status="failed", error=error[:300],
                            finished_at=now_iso(),
                            attempt=attempts + 1)
                disposition = "failed"
            else:
                live.update(status="queued", error=error[:300],
                            finished_at=None, attempt=attempts + 1)
                disposition = "requeued"
            if disposition != "cancelled":
                for k in ("delegate_id", "lease_id",
                          "lease_expires_at"):
                    live.pop(k, None)
        staged_path, meta_path = _staged_paths(job_id)
        for path in (staged_path, meta_path):
            try:
                if path and os.path.exists(path):
                    os.unlink(path)
            except OSError:
                pass
        save_queue()
        record_delegate_outcome(record["delegate_id"], job["source"],
                                success=False, wall=wall)
        if wall and disposition == "requeued":
            apply_wall_exclusion(job_id, record["delegate_id"])
        self._touch_delegate(record)
        print("delegate: %s failed job %s (%s, wall=%s): %s" % (
            record.get("name"), job_id, disposition, wall,
            error[:200]), flush=True)
        self._json(200, {"ok": True, "disposition": disposition})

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
            delegate_status = _delegate_status_locked(time.time())
            probe_state = _youtube_probe_state()
        self._json(200, {
            "version": VERSION,
            "max_workers": MAX_WORKERS,
            "disk": {"total_bytes": usage.total, "free_bytes": usage.free,
                     "used_bytes": usage.used,
                     "music_audio_bytes": music_audio_bytes()},
            "queue": counts,
            "youtube_wall": _yt_breaker_status(),
            # one-shot probe state (1.5.3), additive:
            # available|consumed|off
            "youtube_probe": probe_state,
            "delegates": delegate_status,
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
        single_artist = data.get("artist") or ""
        single_album = data.get("album") or ""
        if not isinstance(single_artist, str) or \
                not isinstance(single_album, str):
            return self._json(400, {"error":
                                    "artist/album must be strings"})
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
            entries.append({"id": origin_id, "title": title,
                            "url": origin_url,
                            "artist": single_artist.strip(),
                            "album": single_album.strip(),
                            # single-track title is a search-result
                            # hint, not a lock; only batch titles
                            # (and catalog titles) lock identity.
                            "_title_hint": True})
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
                    # supplied metadata persists on the job (1.5.0)
                    # so claim/complete/registration and any retry
                    # all see the same locks.
                    "supplied_artist": (e.get("artist") or "").strip(),
                    "supplied_title": "" if e.get("_title_hint")
                                      else (e.get("title") or ""),
                    "supplied_album": (e.get("album") or "").strip(),
                    "status": "queued", "error": None, "attempt": 0,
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
        set_job(job_id, status="queued", error=None, finished_at=None,
                attempt=0)
        self._json(200, {"ok": True})

    def _entry_file(self, url):
        return entry_file_path(url)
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


    def _tags(self):
        """POST /api/tags (1.5.0): manual ID3 editor, pond-side.
        single {id, artist?, title?, album?, year?,
        track_number?, lyrics?} -> {ok, entry}; bulk {ids:[...],
        set:{artist?, album?}} -> {results:[{id, ok, entry?|
        error?}]}, partial success, each track atomic, ids capped
        at TAG_BULK_MAX_IDS. downloaded tracks only: seed/unknown
        ids 404 like delete. auth identical to /api/delete
        (session cookie or machine bearer). cover replace is not
        in v1. edits record tag_source manual + edited_at +
        per-field manual_fields; correction/backfill never
        overwrite a manual field without force retag."""
        data = self._body()
        if "ids" in data or "set" in data:
            ids = data.get("ids")
            if not isinstance(ids, list) or not ids or \
                    not all(isinstance(i, str) and i for i in ids):
                return self._json(400, {"error":
                                        "ids must be a non-empty "
                                        "list of strings"})
            if len(ids) > TAG_BULK_MAX_IDS:
                return self._json(400, {"error":
                                        "ids capped at %d"
                                        % TAG_BULK_MAX_IDS})
            fields, error = _validate_tag_fields(
                data.get("set") or {}, TAG_BULK_FIELDS)
            if error:
                return self._json(400, {"error": error})
            results = []
            for lib_id in dict.fromkeys(ids):
                entry, err = apply_tag_edit(lib_id, fields)
                if err:
                    results.append({"id": lib_id, "ok": False,
                                    "error": err[1]})
                else:
                    results.append({"id": lib_id, "ok": True,
                                    "entry": entry})
            return self._json(200, {"results": results})
        lib_id = data.get("id")
        if not lib_id or not isinstance(lib_id, str):
            return self._json(400, {"error": "missing id"})
        fields, error = _validate_tag_fields(
            {k: v for k, v in data.items() if k != "id"},
            TAG_EDIT_FIELDS)
        if error:
            return self._json(400, {"error": error})
        entry, err = apply_tag_edit(lib_id, fields)
        if err:
            return self._json(err[0], {"error": err[1]})
        return self._json(200, {"ok": True, "entry": entry})

    def _retag(self):
        """POST /api/retag (1.5.0): manual correction re-trigger.
        {ids:[...]} or {all:true}; force:true overwrites manual
        fields too (default false: manual + supplied locks hold);
        dry_run:true computes proposals, writes no tags (the
        backfill report path). async: {job_id, queued} now,
        GET /api/retag/<job_id> for progress. auth identical to
        /api/delete. this and post-download are the only times
        correction runs -- no periodic retag exists."""
        data = self._body()
        force = bool(data.get("force"))
        dry_run = bool(data.get("dry_run"))
        if data.get("all"):
            with state_lock:
                ids = [e["id"] for e in library]
        else:
            ids = data.get("ids")
            if not isinstance(ids, list) or not ids or \
                    not all(isinstance(i, str) and i for i in ids):
                return self._json(400, {"error":
                                        "ids must be a non-empty "
                                        "list, or send all:true"})
            if len(ids) > RETAG_MAX_IDS:
                return self._json(400, {"error":
                                        "ids capped at %d"
                                        % RETAG_MAX_IDS})
            ids = list(dict.fromkeys(ids))
        job, error = start_retag(ids, force=force, dry_run=dry_run)
        if error:
            return self._json(409, {"error": error})
        return self._json(200, {"job_id": job["job_id"],
                                "queued": job["total"]})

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
    os.makedirs(STAGED_DIR, exist_ok=True)
    load_state()
    for _ in range(MAX_WORKERS):
        threading.Thread(target=worker_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print("tunes-add %s listening on 127.0.0.1:%d" % (VERSION, PORT), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
