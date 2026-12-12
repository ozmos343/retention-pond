#!/usr/bin/env python3
"""pond_delegate: the retention-pond delegate program (protocol v1).

one small outbound-only process that lives on some other machine
(cloudzy, the vm, a laptop someday), claims download jobs from the
master pond, runs the same yt-dlp/ffmpeg/tag pipeline the master's
own workers run, and ships the finished mp3 back. it never listens
on a socket, never holds library/ledger state, and its credential
can only claim jobs and submit artifacts for jobs it holds. spec:
delegate-vs-p2p-sketch.md section 3 (master/delegate). see
delegate/README.md for install/run/security notes.

stdlib only, plus yt-dlp and ffmpeg as external tools. mutagen is
optional: if importable we write id3 tags into the artifact, if not
we skip tagging and still deliver (the metadata in the complete
call is authoritative master-side either way).

suno is deliberately not supported in v1: it needs the decrypt
pipeline, which stays on the master. a suno-less delegate is
spec-legal -- `sources` in hello is what this delegate is willing
to fetch, and suno simply is not listed.
"""
import atexit
import base64
import dataclasses
import hashlib
import http.client
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import traceback
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

DELEGATE_VERSION = "1.3.0"
LRCLIB_API = "https://lrclib.net/api/get"
USER_AGENT = "pond-delegate/%s" % DELEGATE_VERSION

# sources this delegate can actually fetch. suno is known to the
# pond but not to us (decrypt pipeline, see module docstring).
SUPPORTED_SOURCES = ("youtube", "soundcloud")
KNOWN_SOURCES = ("youtube", "soundcloud", "suno")

# wall circuit breaker, identical numbers to master 1.3.1: after 5
# consecutive wall-signature failures a source pauses 30m, doubling
# to a 4h cap, then exactly one half-open probe job goes through.
WALL_THRESHOLD = 5
WALL_PAUSE_START = 1800.0
WALL_PAUSE_CAP = 14400.0
WALL_PATTERNS = (
    "requested format is not available",
    "only images are available",
    "sign in to confirm",
    "unable to download api page: http error 403",
)

# age-gate is per-track terminal without cookies, NOT an egress
# wall -- but yt-dlp phrases it "sign in to confirm your age",
# which contains the wall pattern "sign in to confirm". checked
# BEFORE the wall patterns everywhere (delegate + master mirror):
# an age failure is ordinary (consumes attempts, caps at 3, then
# failed; resubmit retries if cookies arrive later) and never
# counts toward the breaker or earns a wall exclusion. bot
# sign-in ("confirm you're not a bot") stays wall.
AGE_GATE_PATTERNS = (
    "confirm your age",
    "age-restricted",
    "age restricted",
    "inappropriate for some users",
)

# pacing: egress reputation is the scarce resource, so we drain
# politely. default at most 2 concurrent youtube jobs per delegate,
# and a 5s + jitter(0-5s) cooldown per source after every job before
# the next claim of that source. deviation (delegate 1.3.0 / master
# 1.5.4, oz Dec 12 2026): an explicit operator grant above 2 raises
# the per-source cap to the grant. the delegate cannot see the
# grant directly; POND_DELEGATE_CONCURRENCY is the operator setting
# it, and the master remains authoritative -- env above the master
# ceiling just means the master leases fewer than local room.
SOURCE_CONCURRENCY_CAPS = {"youtube": 2}
PACING_COOLDOWN_BASE = 5.0
PACING_COOLDOWN_JITTER = 5.0

DEFAULT_HEARTBEAT_SECS = 30
DEFAULT_LEASE_SECS = 600
CLAIM_POLL_SECS = 5.0
BACKOFF_CAP_SECS = 60.0
HOLD_LOUD_AFTER_SECS = 24 * 3600
COVER_MAX_BYTES = 3 * 1024 * 1024


def log(msg):
    """one lowercase log line to stdout (systemd journal fodder).

    the delegate token is never passed here, by construction: no
    caller has a reason to log it and config's repr hides it.
    """
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print("%s pond-delegate: %s" % (stamp, msg), flush=True)


def log_exception(context):
    """log the active exception with full traceback, line by line.

    silent death is the enemy: dec 12 the vm delegate vanished 3x
    with nothing in the log. every catch-all path routes here so
    the next death at least leaves a body.
    """
    log("!!! %s" % context)
    for line in traceback.format_exc().rstrip().splitlines():
        log("!!!   %s" % line)


def iso_utc(epoch):
    """epoch seconds -> iso8601 utc string with a z, master-style."""
    return (datetime.fromtimestamp(epoch, timezone.utc)
            .isoformat().replace("+00:00", "Z"))


def parse_time_value(value):
    """parse a master expires_at: iso8601 string or epoch number.

    returns epoch seconds (float) or None when unparseable. leases
    are too important to guess at, so garbage in -> None out and
    the caller falls back to lease_secs.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def version_tuple(text):
    """'1.2.3' -> (1, 2, 3); non-numeric chunks count as 0."""
    parts = []
    for chunk in str(text or "").strip().split("."):
        digits = "".join(c for c in chunk if c.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def hash_file(path):
    """streaming sha256 hex of a file; mp3s never sit in ram whole."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def safe_job_stem(job_id):
    """filesystem-safe, collision-resistant stem for a job id."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(job_id))
    safe = re.sub(r"\.{2,}", "_", safe).strip(".") or "job"
    digest = hashlib.sha256(str(job_id).encode("utf-8")).hexdigest()[:8]
    return "%s-%s" % (safe[:80], digest)


# ---------------------------------------------------------------- config
class ConfigError(Exception):
    """operator-facing config problem; message is safe to print."""


@dataclasses.dataclass(frozen=True)
class Config:
    """delegate config, parsed once from the environment.

    token has repr=False so an accidental config dump in a log or
    traceback cannot leak it. it is never logged anywhere else.
    """
    master_url: str
    token: str = dataclasses.field(repr=False)
    sources: tuple = SUPPORTED_SOURCES
    dropped_sources: tuple = ()
    concurrency: int = 2
    workdir: str = "./delegate-work"
    ytdlp_bin: str = "yt-dlp"
    cookies_file: str = None
    no_check_certificates: bool = False
    hostname: str = ""

    @classmethod
    def from_env(cls, env=None):
        """parse config from a mapping (os.environ by default).

        required: POND_MASTER_URL, POND_DELEGATE_TOKEN. everything
        else has a sane default; see delegate/README.md. raises
        ConfigError with an operator-readable message on trouble.
        """
        env = os.environ if env is None else env

        master_url = (env.get("POND_MASTER_URL") or "").strip().rstrip("/")
        if not master_url:
            raise ConfigError("POND_MASTER_URL is required "
                              "(e.g. https://add.casuconsulto.click)")
        parsed = urllib.parse.urlparse(master_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ConfigError("POND_MASTER_URL must be an http(s) url, "
                              "got %r" % master_url)

        token = (env.get("POND_DELEGATE_TOKEN") or "").strip()
        if not token:
            raise ConfigError("POND_DELEGATE_TOKEN is required "
                              "(create a delegate on the master, "
                              "the token is shown once)")

        raw_sources = env.get("POND_DELEGATE_SOURCES")
        if raw_sources is None or not raw_sources.strip():
            sources = list(SUPPORTED_SOURCES)
        else:
            sources = []
            for part in raw_sources.split(","):
                name = part.strip().lower()
                if name and name not in sources:
                    sources.append(name)
        unknown = [s for s in sources if s not in KNOWN_SOURCES]
        if unknown:
            raise ConfigError(
                "POND_DELEGATE_SOURCES has unknown source(s) %s; "
                "known: %s" % (", ".join(unknown),
                               ", ".join(KNOWN_SOURCES)))
        # suno in the list is not an error, it is a wish we cannot
        # grant in v1: drop it (loudly, at startup) so hello never
        # advertises a source we would only fail.
        dropped = tuple(s for s in sources if s not in SUPPORTED_SOURCES)
        sources = tuple(s for s in sources if s in SUPPORTED_SOURCES)
        if not sources:
            raise ConfigError(
                "POND_DELEGATE_SOURCES leaves nothing this delegate "
                "can fetch (supported: %s; suno stays on the master)"
                % ", ".join(SUPPORTED_SOURCES))

        raw_conc = (env.get("POND_DELEGATE_CONCURRENCY") or "").strip()
        if raw_conc:
            try:
                concurrency = int(raw_conc)
            except ValueError:
                raise ConfigError("POND_DELEGATE_CONCURRENCY must be "
                                  "an integer, got %r" % raw_conc)
            if not 1 <= concurrency <= 16:
                raise ConfigError("POND_DELEGATE_CONCURRENCY must be "
                                  "between 1 and 16, got %d" % concurrency)
        else:
            concurrency = 2

        workdir = os.path.expanduser(
            (env.get("POND_DELEGATE_WORKDIR") or "").strip()
            or "./delegate-work")
        ytdlp_bin = (env.get("YTDLP_BIN") or "").strip() or "yt-dlp"
        cookies_file = (env.get("COOKIES_FILE") or "").strip() or None
        if cookies_file:
            cookies_file = os.path.expanduser(cookies_file)

        # --no-check-certificates is for the vm's mitm test instance
        # only. default off, opt-in by exact-ish truthy value, and
        # logged loudly at every startup when on. it applies to
        # yt-dlp only, never to master traffic.
        no_check = (env.get("POND_NO_CHECK_CERTIFICATES") or "") \
            .strip().lower() in ("1", "true", "yes", "on")

        return cls(master_url=master_url, token=token, sources=sources,
                   dropped_sources=dropped, concurrency=concurrency,
                   workdir=workdir, ytdlp_bin=ytdlp_bin,
                   cookies_file=cookies_file,
                   no_check_certificates=no_check,
                   hostname=socket.gethostname())

    def source_cap(self, source):
        """effective per-source concurrency: default source cap,
        raised to an explicit operator grant (overall concurrency
        above the default), never above overall concurrency."""
        default = SOURCE_CONCURRENCY_CAPS.get(source, self.concurrency)
        return min(max(default, self.concurrency), self.concurrency)


# ---------------------------------------------------------------- metadata
# mirrored from master app.py (clean_title / split_artist_title) so
# delegate-tagged tracks read identically to master-tagged ones.
# forking this logic is how metadata drifts; keep them in sync.
TITLE_SUFFIXES = [
    "official video", "official music video", "official audio",
    "official lyric video", "lyric video", "lyrics", "official lyrics",
    "audio", "music video", "4k remaster", "4k remastered", "remaster",
    "remastered", "remastered hd", "hd", "hq", "official hd video",
    "visualizer", "official visualizer",
]


def clean_title(t):
    """strip trailing known parenthetical/bracket suffixes, repeatedly."""
    t = (t or "").strip()
    changed = True
    while changed:
        changed = False
        m = re.match(r"^(.*?)\s*[\(\[]\s*([^\)\]]+?)\s*[\)\]]\s*$", t)
        if m and m.group(2).strip().lower() in TITLE_SUFFIXES:
            t = m.group(1).strip()
            changed = True
    return t


def split_artist_title(title, uploader):
    """best-effort 'artist - title' split; uploader is the fallback."""
    t = clean_title(title)
    if " - " in t:
        artist, rest = t.split(" - ", 1)
        return artist.strip(), clean_title(rest)
    return (uploader or "").strip(), t


def metadata_from_info(source, info, lease):
    """native metadata for a finished job, master pipeline rules.

    youtube: split artist/title from title/uploader. soundcloud:
    artist/uploader/title/album from the info json. the lease's
    title/album hints fill gaps (batch enqueue knew things), and
    origin_id is the title of last resort so complete never sends
    an empty title.
    """
    info = info or {}
    lease = lease or {}
    if source == "youtube":
        artist, title = split_artist_title(
            info.get("title") or lease.get("title") or "",
            info.get("uploader") or "")
        album = lease.get("album") or ""
    else:  # soundcloud (and anything yt-dlp-shaped)
        artist = info.get("artist") or info.get("uploader") or ""
        title = info.get("title") or lease.get("title") or ""
        album = info.get("album") or lease.get("album") or ""
    # supplied artist on the lease (master 1.5.0) is authoritative;
    # master correction at registration enforces it either way, so
    # an older delegate build still cannot mistag.
    if lease.get("artist"):
        artist = lease["artist"]
    if not title:
        title = lease.get("title") or lease.get("origin_id") or ""
    return {"artist": artist or "", "title": title or "",
            "album": album or ""}


def is_age_gate(text):
    """true when yt-dlp output is an age-gate refusal.

    per-track, cookie-fixable, not an egress wall. see
    AGE_GATE_PATTERNS for why this is checked first.
    """
    low = (text or "").lower()
    return any(p in low for p in AGE_GATE_PATTERNS)


def is_wall_signature(text):
    """true when yt-dlp output matches the wall signature.

    case-insensitive substring over the four master patterns: the
    player-api 403 / storyboard-only / bot-check family, as opposed
    to a per-video failure like private or removed. age-gate is
    excluded first: "sign in to confirm your age" contains the
    bot-check pattern but means something entirely different.
    """
    if is_age_gate(text):
        return False
    low = (text or "").lower()
    return any(p in low for p in WALL_PATTERNS)


def format_fail_error(stderr):
    """the fail-report error string, master-shaped and capped ~290.

    includes the yt-dlp ERROR line plus the first WARNING line,
    because the warning is usually where yt-dlp names the real
    cause (player-api 403, bot-check) while the error only says
    the format was not available. that distinction cost a 323-job
    batch its diagnosis once; not again.
    """
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    warn = next((ln for ln in lines if ln.startswith("WARNING:")), "")
    err = next((ln for ln in reversed(lines)
                if ln.startswith("ERROR:")), "")
    if not err:
        err = lines[-1] if lines else "yt-dlp failed"
    msg = "download failed: " + err[:160]
    if warn:
        msg += " | " + warn[:120]
    return msg[:290]


# ---------------------------------------------------------------- breaker
class WallBreaker:
    """per-source wall circuit breaker, identical to master 1.3.1.

    5 consecutive wall failures open the breaker for 30m, doubling
    to 4h; when the pause expires exactly one half-open probe job
    may run; success resets everything; a non-wall failure is
    inconclusive and merely releases the probe slot. in-memory
    only: a restart resets it, and the next wall streak reopens it
    within 5 jobs. thread-safe; every method takes `now` so tests
    can drive it with a fake clock.
    """

    def __init__(self, source, threshold=WALL_THRESHOLD,
                 pause_start=WALL_PAUSE_START, pause_cap=WALL_PAUSE_CAP):
        self.source = source
        self.threshold = threshold
        self.pause_start = pause_start
        self.pause_cap = pause_cap
        self.streak = 0
        self.open_until = 0.0
        self.pause = pause_start
        self.probing = False
        self._lock = threading.Lock()

    def claim_allowed(self, now=None):
        """may we claim this source right now? (no side effects)"""
        now = time.time() if now is None else now
        with self._lock:
            if self.open_until > now:
                return False
            if self.streak >= self.threshold and self.probing:
                return False
            return True

    def note_claimed(self, now=None):
        """register a lease we were just handed for this source.

        returns true if the job may run. the first lease after a
        pause expires becomes the half-open probe; a second lease
        for the same source while that probe is in flight (or any
        lease while the breaker is open -- the master should not
        offer those, but belt and suspenders) returns false and
        the caller abandons the lease to expire.
        """
        now = time.time() if now is None else now
        with self._lock:
            if self.open_until > now:
                return False
            if self.streak >= self.threshold:
                if self.probing:
                    return False
                self.probing = True
            return True

    def record_success(self):
        """a job from this source finished: breaker fully resets."""
        with self._lock:
            self.streak = 0
            self.open_until = 0.0
            self.pause = self.pause_start
            self.probing = False

    def record_failure(self, wall, now=None):
        """record a job failure; returns the pause seconds if the
        breaker just opened, else None. mirrors master exactly,
        including the probe-failure streak continuing to grow."""
        now = time.time() if now is None else now
        with self._lock:
            self.probing = False
            if not wall:
                return None
            self.streak += 1
            if self.streak < self.threshold:
                return None
            pause = self.pause
            self.open_until = now + pause
            self.pause = min(pause * 2, self.pause_cap)
            streak = self.streak
        log("wall breaker open for %s: pausing claims %.0fs "
            "(streak %d); hammering a wall only keeps the ip hot"
            % (self.source, pause, streak))
        return pause

    def snapshot(self, now=None):
        """heartbeat wall state: {state, streak, cooldown_until}."""
        now = time.time() if now is None else now
        with self._lock:
            if self.open_until > now:
                state = "walled"
                cooldown_until = iso_utc(self.open_until)
            elif self.streak > 0:
                state = "suspect"
                cooldown_until = None
            else:
                state = "healthy"
                cooldown_until = None
            return {"state": state, "streak": self.streak,
                    "cooldown_until": cooldown_until}

    def next_claim_at(self, now=None):
        """earliest epoch this source could be claimed again."""
        now = time.time() if now is None else now
        with self._lock:
            if self.open_until > now:
                return self.open_until
            return now


# ---------------------------------------------------------------- pacing
class Pacer:
    """per-source post-job cooldown: 5s + jitter(0-5s) after each job.

    the cooldown starts when the download phase ends (that is the
    egress-touching part) and gates the next claim/start of the
    same source. jitter is injectable so tests are deterministic.
    """

    def __init__(self, base=PACING_COOLDOWN_BASE,
                 jitter=PACING_COOLDOWN_JITTER, jitter_fn=None):
        self.base = base
        self.jitter = jitter
        self._jitter_fn = jitter_fn or (lambda hi: random.uniform(0, hi))
        self._ready_at = {}
        self._lock = threading.Lock()

    def record_job_finished(self, source, now=None):
        """start this source's cooldown; returns the ready-at epoch."""
        now = time.time() if now is None else now
        wait = self.base + self._jitter_fn(self.jitter)
        with self._lock:
            ready = max(self._ready_at.get(source, 0.0), now + wait)
            self._ready_at[source] = ready
            return ready

    def defer_until(self, source, epoch):
        """push a source's next-claim time out to at least `epoch`
        (used when the master offers work we must decline, so we
        do not immediately re-claim the same job in a hot loop)."""
        with self._lock:
            self._ready_at[source] = max(
                self._ready_at.get(source, 0.0), epoch)

    def ready_at(self, source):
        with self._lock:
            return self._ready_at.get(source, 0.0)

    def is_ready(self, source, now=None):
        now = time.time() if now is None else now
        return self.ready_at(source) <= now

    def wait_seconds(self, source, now=None):
        now = time.time() if now is None else now
        return max(0.0, self.ready_at(source) - now)


# ---------------------------------------------------------------- hold store
class HoldStore:
    """durable local hold for finished artifacts and fail reports.

    when the master is unreachable we finish the job anyway, park
    the artifact under workdir/hold/, persist the entry in
    workdir/hold-state.json, and upload when the master returns
    (complete is idempotent master-side, so holding is safe). the
    entry is written *before* the first upload attempt, so a crash
    or restart mid-delivery loses nothing. entries held over 24h
    log loudly and are never deleted by us: disk is cheaper than
    re-downloading against a possibly-now-walled source.

    entry kinds: "artifact" (mp3 + metadata + optional cover) and
    "fail" (a fail report that could not be delivered). an entry
    the master definitively rejects becomes "stranded": kept on
    disk for the operator, no longer auto-retried.
    """

    def __init__(self, workdir):
        self.workdir = workdir
        self.hold_dir = os.path.join(workdir, "hold")
        self.state_path = os.path.join(workdir, "hold-state.json")
        self._lock = threading.Lock()
        self._entries = []
        self._shipping = set()   # job_ids with delivery in flight
        os.makedirs(self.hold_dir, exist_ok=True)
        self._load()

    def _load(self):
        if not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, encoding="utf-8") as f:
                data = json.load(f)
            entries = data.get("entries") if isinstance(data, dict) else data
            if not isinstance(entries, list):
                raise ValueError("hold state is not a list")
            self._entries = [e for e in entries if isinstance(e, dict)]
        except Exception as e:
            # never silently throw held work away: move the corrupt
            # state aside (artifacts stay in hold/) and start empty
            # so the delegate still runs; operator can reconcile.
            aside = "%s.corrupt-%d" % (self.state_path, int(time.time()))
            try:
                os.replace(self.state_path, aside)
            except OSError:
                aside = "(could not move it aside)"
            log("!!! hold state unreadable (%r); moved to %s and "
                "starting with an empty hold list -- artifacts in %s "
                "are untouched, reconcile by hand" % (e, aside,
                                                      self.hold_dir))
            self._entries = []

    def _save_locked(self):
        """atomic state write: tmp file + rename, same directory."""
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"entries": self._entries}, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)

    def add(self, entry):
        """add or replace (same job_id) a hold entry; persisted."""
        entry = dict(entry)
        entry.setdefault("held_since", time.time())
        entry.setdefault("status", "held")
        with self._lock:
            self._entries = [e for e in self._entries
                             if e.get("job_id") != entry.get("job_id")]
            self._entries.append(entry)
            self._save_locked()
        return entry

    def entries(self):
        """snapshot copy of all hold entries, oldest first."""
        with self._lock:
            return [dict(e) for e in self._entries]

    def pending(self):
        """entries still auto-retried (held, not stranded)."""
        return [e for e in self.entries() if e.get("status") != "stranded"]

    def remove(self, job_id):
        """drop an entry after the master acked it. returns it."""
        with self._lock:
            gone = [e for e in self._entries if e.get("job_id") == job_id]
            self._entries = [e for e in self._entries
                             if e.get("job_id") != job_id]
            self._save_locked()
        return gone[0] if gone else None

    def mark_stranded(self, job_id, reason):
        """master definitively rejected this entry: keep the bytes,
        stop auto-retrying, let the operator decide."""
        with self._lock:
            for e in self._entries:
                if e.get("job_id") == job_id:
                    e["status"] = "stranded"
                    e["stranded_reason"] = reason
            self._save_locked()

    def overdue(self, now=None, after=HOLD_LOUD_AFTER_SECS):
        """entries held longer than `after` seconds (default 24h)."""
        now = time.time() if now is None else now
        return [e for e in self.entries()
                if now - float(e.get("held_since") or now) > after]

    def try_begin_delivery(self, job_id):
        """claim exclusive delivery of one entry. the worker thread
        that finished a job and the claim loop's hold flush can both
        reach the same held entry; without this they ship it twice
        concurrently (complete is idempotent master-side, but the
        loser's cover read races the winner's file cleanup)."""
        with self._lock:
            if job_id in self._shipping:
                return False
            self._shipping.add(job_id)
            return True

    def end_delivery(self, job_id):
        with self._lock:
            self._shipping.discard(job_id)

    def artifact_abspath(self, entry):
        """absolute path of an artifact entry's mp3 (stored relative
        to workdir so the whole workdir can move machines)."""
        rel = entry.get("artifact") or ""
        return os.path.join(self.workdir, rel)


def discard_entry_files(store, entry):
    """delete an acked entry's artifact/cover files, best-effort.

    only ever called after the master confirmed done/already_done
    (or acked the fail report for a verified-bad artifact) --
    never for merely-old holds.
    """
    paths = []
    if entry.get("artifact"):
        paths.append(store.artifact_abspath(entry))
    cover = entry.get("cover") or {}
    if cover.get("path"):
        paths.append(os.path.join(store.workdir, cover["path"]))
    for path in paths:
        try:
            os.unlink(path)
        except OSError:
            pass


# ---------------------------------------------------------------- master client
class MasterUnreachable(Exception):
    """network-level failure talking to the master; retryable."""


class MasterHTTPError(Exception):
    """master answered with an http error status."""

    def __init__(self, status, body=""):
        self.status = status
        self.body = (body or "")[:200]
        super().__init__("master http %d: %s" % (status, self.body))

    @property
    def retryable(self):
        return self.status >= 500 or self.status == 429


class MasterClient:
    """the six delegate endpoints, bearer-authed, outbound only.

    one http connection per request: polling rates are tiny and a
    fresh connection cannot go stale in interesting ways. uploads
    stream from disk in 64k chunks; nothing buffers an mp3 in ram.
    tls verification is always on for master traffic --
    POND_NO_CHECK_CERTIFICATES applies to yt-dlp only.
    """

    def __init__(self, master_url, token, timeout=30):
        self.base = urllib.parse.urlparse(master_url)
        self.prefix = self.base.path.rstrip("/")
        self.token = token
        self.timeout = timeout

    def _connect(self, timeout=None):
        timeout = self.timeout if timeout is None else timeout
        if self.base.scheme == "https":
            return http.client.HTTPSConnection(
                self.base.hostname, self.base.port or 443,
                timeout=timeout)
        return http.client.HTTPConnection(
            self.base.hostname, self.base.port or 80, timeout=timeout)

    def _headers(self, extra=None):
        headers = {"Authorization": "Bearer " + self.token,
                   "User-Agent": USER_AGENT}
        if extra:
            headers.update(extra)
        return headers

    def _request_json(self, method, path, payload=None, timeout=None):
        body = None
        headers = self._headers()
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(body))
        conn = self._connect(timeout)
        try:
            conn.request(method, self.prefix + path, body=body,
                         headers=headers)
            resp = conn.getresponse()
            raw = resp.read(1024 * 1024)
        except (OSError, http.client.HTTPException) as e:
            raise MasterUnreachable("%s %s: %r" % (method, path, e))
        finally:
            conn.close()
        if resp.status >= 400:
            raise MasterHTTPError(resp.status,
                                  raw.decode("utf-8", "replace"))
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            raise MasterUnreachable(
                "%s %s: unparseable response %r"
                % (method, path, raw[:120]))

    def hello(self, config):
        """announce ourselves on startup and after any reconnect."""
        return self._request_json("POST", "/api/delegate/hello", {
            "version": DELEGATE_VERSION,
            "sources": list(config.sources),
            "concurrency": config.concurrency,
            "hostname": config.hostname,
        })

    def heartbeat(self, load, disk_free_bytes, wall):
        return self._request_json("POST", "/api/delegate/heartbeat", {
            "load": load,
            "disk_free_bytes": disk_free_bytes,
            "wall": wall,
        })

    def claim(self, max_jobs):
        return self._request_json("POST", "/api/delegate/claim",
                                  {"max_jobs": max_jobs})

    def renew(self, lease_id):
        return self._request_json("POST", "/api/delegate/lease/renew",
                                  {"lease_id": lease_id})

    def fail(self, job_id, lease_id, error, wall_signature):
        return self._request_json(
            "POST",
            "/api/delegate/jobs/%s/fail"
            % urllib.parse.quote(str(job_id), safe=""),
            {"lease_id": lease_id, "error": error,
             "wall_signature": bool(wall_signature)})

    def complete(self, job_id, lease_id, sha256, metadata, cover):
        return self._request_json(
            "POST",
            "/api/delegate/jobs/%s/complete"
            % urllib.parse.quote(str(job_id), safe=""),
            {"lease_id": lease_id, "sha256": sha256,
             "metadata": metadata, "cover": cover})

    def upload_artifact(self, job_id, lease_id, sha256, path):
        """stream the mp3 as the PUT body. idempotent master-side
        per (job_id, sha256), so retrying the whole PUT after a
        network flake is the designed move, not a hack."""
        size = os.path.getsize(path)
        headers = self._headers({
            "Content-Type": "audio/mpeg",
            "Content-Length": str(size),
            "X-Lease-Id": str(lease_id),
            "X-Artifact-Sha256": sha256,
        })
        url_path = (self.prefix + "/api/delegate/jobs/%s/artifact"
                    % urllib.parse.quote(str(job_id), safe=""))
        conn = self._connect(timeout=300)
        try:
            conn.putrequest("PUT", url_path)
            for key, value in headers.items():
                conn.putheader(key, value)
            conn.endheaders()
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    conn.send(chunk)
            resp = conn.getresponse()
            raw = resp.read(1024 * 1024)
        except (OSError, http.client.HTTPException) as e:
            raise MasterUnreachable("put artifact %s: %r" % (job_id, e))
        finally:
            conn.close()
        if resp.status >= 400:
            raise MasterHTTPError(resp.status,
                                  raw.decode("utf-8", "replace"))
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            return {}


def renew_interval(expires_at, now=None, lease_secs=DEFAULT_LEASE_SECS):
    """seconds until the next lease renewal: half the remaining
    lease life, clamped to [5, 300]. renewal at half-life means a
    single missed renewal still leaves half a lease to recover in."""
    now = time.time() if now is None else now
    expiry = parse_time_value(expires_at)
    if expiry is None:
        remaining = float(lease_secs)
    else:
        remaining = expiry - now
    return max(5.0, min(300.0, remaining / 2.0))


# ---------------------------------------------------------------- pipeline
class JobFailure(Exception):
    """a job failed in a way the master should hear about."""

    def __init__(self, error, wall_signature=False):
        super().__init__(error)
        self.error = error[:290]
        self.wall_signature = bool(wall_signature)


def build_ytdlp_cmd(config, url, out_tmpl, which=shutil.which,
                    exists=os.path.exists):
    """the yt-dlp download command, mirroring master's pipeline.

    --no-playlist -f bestaudio/best --write-info-json, warnings
    left ON (stderr is captured; the warnings are where yt-dlp
    names the real cause when a source walls us). cookies only
    when COOKIES_FILE is set *and* exists -- a missing cookies
    file must not turn every job into a yt-dlp usage error.
    --js-runtimes node only when node is actually present: the
    master passes it always because its box has node; a delegate
    without node should still fetch what it can (soundcloud, and
    youtube until the n-challenge bites) rather than die on an
    unknown-runtime error. --no-check-certificates only when the
    operator explicitly opted in (vm mitm test instance).
    """
    cmd = [config.ytdlp_bin, "--no-playlist"]
    if config.cookies_file and exists(config.cookies_file):
        cmd += ["--cookies", config.cookies_file]
    if which("node"):
        cmd += ["--js-runtimes", "node"]
    if config.no_check_certificates:
        cmd += ["--no-check-certificates"]
    cmd += ["-f", "bestaudio/best", "--write-info-json",
            "-o", out_tmpl, url]
    return cmd


def run_cmd(cmd, timeout):
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout)


def probe_duration(mp3_path, info):
    """duration seconds via ffprobe when available, else info json.

    returns int seconds or None. None is sent as null in complete;
    the master probes the artifact itself, so an honest null beats
    a confident wrong number.
    """
    if shutil.which("ffprobe"):
        try:
            p = run_cmd(["ffprobe", "-v", "error", "-show_entries",
                         "format=duration", "-of",
                         "default=noprint_wrappers=1:nokey=1", mp3_path],
                        timeout=60)
            if p.returncode == 0:
                return int(float(p.stdout.strip()))
        except Exception:
            pass
    duration = (info or {}).get("duration")
    try:
        return int(duration) if duration else None
    except (TypeError, ValueError):
        return None


def lrclib_lookup(artist, title, duration, opener=None):
    """best-effort lrclib lyrics, same endpoint and candidate order
    as the master. returns {"plain":..., "synced":...} or None.
    failure is empty lyrics, never a failed job: a track without
    lyrics is still a track."""
    if not artist or not title:
        return None
    opener = opener or urllib.request.urlopen
    cands = [(artist, title)]
    if " - " in title:
        left, right = title.rsplit(" - ", 1)
        cands.append((right.strip(), left.strip()))
    for i, (cand_artist, cand_title) in enumerate(cands):
        if i:
            time.sleep(1.0)  # pace lrclib like the master does
        qs = urllib.parse.urlencode({
            "artist_name": cand_artist, "track_name": cand_title,
            "duration": int(duration) if duration else "",
        })
        req = urllib.request.Request(
            LRCLIB_API + "?" + qs, headers={"User-Agent": USER_AGENT})
        try:
            with opener(req, timeout=15) as resp:
                data = json.loads(resp.read(1024 * 1024).decode("utf-8"))
        except Exception as e:
            log("lrclib lookup failed for %s - %s: %r (continuing "
                "without lyrics)" % (cand_artist, cand_title, e))
            continue
        if data and data.get("plainLyrics"):
            return {"plain": data.get("plainLyrics") or "",
                    "synced": data.get("syncedLyrics") or ""}
    return None


def fetch_cover_jpg(thumb_url, tmpdir):
    """download thumbnail, ffmpeg it to jpg, return jpg path or None.

    cover art is garnish: any failure here skips the cover and
    never fails the job. streamed to disk with a size cap; the
    finished jpg rides base64 in the complete call, so an absurd
    cover is skipped rather than shipped.
    """
    if not thumb_url:
        return None
    try:
        raw_path = os.path.join(tmpdir, "cover_raw")
        req = urllib.request.Request(
            thumb_url, headers={"User-Agent": USER_AGENT})
        total = 0
        with urllib.request.urlopen(req, timeout=30) as resp, \
                open(raw_path, "wb") as f:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > 10 * 1024 * 1024:
                    raise ValueError("cover download over 10mb, skipping")
                f.write(chunk)
        jpg_path = os.path.join(tmpdir, "cover.jpg")
        p = run_cmd(["ffmpeg", "-y", "-v", "error", "-i", raw_path,
                     jpg_path], timeout=60)
        if p.returncode != 0 or not os.path.exists(jpg_path):
            log("cover: ffmpeg conversion failed, skipping cover")
            return None
        if os.path.getsize(jpg_path) > COVER_MAX_BYTES:
            log("cover: jpg over %d bytes, skipping cover"
                % COVER_MAX_BYTES)
            return None
        return jpg_path
    except Exception as e:
        log("cover: failed (%r), skipping cover; the track matters, "
            "the garnish does not" % (e,))
        return None


_mutagen_warned = False


def tag_mp3(mp3_path, metadata, lyrics_plain):
    """write id3 tags via mutagen when importable; skip otherwise.

    title/artist/album + USLT lyrics, like the master. tagging
    failure never fails the job: complete carries the metadata and
    the master derives the library entry from that.
    """
    try:
        from mutagen.easyid3 import EasyID3
        from mutagen.id3 import ID3, USLT
    except Exception:
        # once per run, not once per track: master rewrites id3
        # at registration, so this is a config note, not an event.
        global _mutagen_warned
        if not _mutagen_warned:
            _mutagen_warned = True
            log("mutagen not importable; delivering untagged "
                "artifacts (metadata still rides in complete; "
                "master rewrites id3) -- logged once per run")
        return False
    try:
        try:
            audio = EasyID3(mp3_path)
        except Exception:
            audio = EasyID3()
            audio.save(mp3_path)
            audio = EasyID3(mp3_path)
        if metadata.get("title"):
            audio["title"] = metadata["title"]
        if metadata.get("artist"):
            audio["artist"] = metadata["artist"]
        audio["album"] = metadata.get("album") or ""
        audio.save()
        if lyrics_plain:
            id3 = ID3(mp3_path)
            id3.add(USLT(encoding=3, lang="eng", desc="",
                         text=lyrics_plain))
            id3.save()
        return True
    except Exception as e:
        log("tagging failed (%r); delivering anyway, metadata rides "
            "in complete" % (e,))
        return False



def run_pipeline(config, lease, store):
    """download/tag one leased job; return a hold entry ready to ship.

    mirrors the master pipeline: yt-dlp bestaudio + info json
    (429-retried), ffmpeg to mp3 192k, native metadata, cover jpg,
    lrclib lyrics, id3 tagging when mutagen is around. the finished
    artifact is moved into the hold dir and the entry persisted
    before any upload attempt, so from here on the work survives
    crashes, restarts, and master outages. raises JobFailure for
    anything the master should hear about via the fail endpoint.
    """
    source = lease.get("source") or ""
    job_id = lease.get("job_id")
    if source == "suno":
        raise JobFailure(
            "suno is not supported by delegate v1 (decrypt pipeline "
            "stays on the master); this delegate should not have "
            "been offered the job")
    if source not in SUPPORTED_SOURCES:
        raise JobFailure("unsupported source %r for delegate v1"
                         % source)
    url = lease.get("url") or ""
    if not url:
        raise JobFailure("lease carried no url; nothing to fetch")

    stem = safe_job_stem(job_id)
    tmpdir = os.path.join(config.workdir, "jobs", stem)
    os.makedirs(tmpdir, exist_ok=True)
    try:
        out_tmpl = os.path.join(tmpdir, "audio.%(ext)s")
        cmd = build_ytdlp_cmd(config, url, out_tmpl)
        proc = None
        for attempt in range(3):
            try:
                proc = run_cmd(cmd, timeout=600)
            except subprocess.TimeoutExpired:
                raise JobFailure("download timed out")
            except OSError as e:
                raise JobFailure("could not run yt-dlp (%s): %r"
                                 % (config.ytdlp_bin, e))
            err = (proc.stderr or "").lower()
            if proc.returncode == 0 or ("429" not in err
                                        and "too many requests" not in err):
                break
            wait = 10.0 * (2 ** attempt)
            log("rate-limit: yt-dlp 429 on job %s, sleeping %.1fs "
                "(attempt %d/3)" % (job_id, wait, attempt + 1))
            time.sleep(wait)
        if proc.returncode != 0:
            for line in (proc.stderr or "").splitlines():
                line = line.strip()
                if line.startswith(("WARNING:", "ERROR:")):
                    log("yt-dlp: %s" % line[:300].lower())
            raise JobFailure(format_fail_error(proc.stderr),
                             wall_signature=is_wall_signature(proc.stderr))

        info = {}
        info_path = os.path.join(tmpdir, "audio.info.json")
        if os.path.exists(info_path):
            try:
                with open(info_path, encoding="utf-8") as f:
                    info = json.load(f)
            except Exception as e:
                log("info json unreadable for job %s (%r); falling "
                    "back to lease hints" % (job_id, e))
        audio_file = None
        for name in sorted(os.listdir(tmpdir)):
            if name.startswith("audio.") and not name.endswith(".info.json"):
                audio_file = os.path.join(tmpdir, name)
                break
        if not audio_file:
            raise JobFailure("no audio file downloaded")

        metadata = metadata_from_info(source, info, lease)

        mp3_tmp = os.path.join(tmpdir, "artifact.mp3")
        try:
            proc = run_cmd(["ffmpeg", "-y", "-v", "error", "-i",
                            audio_file, "-vn", "-codec:a", "libmp3lame",
                            "-b:a", "192k", mp3_tmp], timeout=300)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise JobFailure("ffmpeg could not run: %r" % (e,))
        if proc.returncode != 0 or not os.path.exists(mp3_tmp):
            raise JobFailure("ffmpeg failed: " + (proc.stderr or "")[:200])

        duration = probe_duration(mp3_tmp, info)
        lyrics_plain = ""
        lyrics_synced = ""
        lr = lrclib_lookup(metadata["artist"], metadata["title"], duration)
        if lr:
            lyrics_plain, lyrics_synced = lr["plain"], lr["synced"]
            log("lyrics: lrclib hit for job %s (%d plain chars)"
                % (job_id, len(lyrics_plain)))
        metadata.update({"duration": duration,
                         "lyrics": lyrics_plain,
                         "synced_lyrics": lyrics_synced})

        tag_mp3(mp3_tmp, metadata, lyrics_plain)

        cover_entry = None
        cover_jpg = fetch_cover_jpg(info.get("thumbnail"), tmpdir)
        if cover_jpg:
            cover_rel = os.path.join("hold", stem + ".jpg")
            shutil.move(cover_jpg,
                        os.path.join(config.workdir, cover_rel))
            cover_entry = {
                "sha256": hash_file(os.path.join(config.workdir,
                                                 cover_rel)),
                "path": cover_rel,
            }

        artifact_rel = os.path.join("hold", stem + ".mp3")
        artifact_abs = os.path.join(config.workdir, artifact_rel)
        shutil.move(mp3_tmp, artifact_abs)
        entry = {
            "kind": "artifact",
            "job_id": job_id,
            "lease_id": lease.get("lease_id"),
            "source": source,
            "artifact": artifact_rel,
            "sha256": hash_file(artifact_abs),
            "metadata": metadata,
            "cover": cover_entry,
            "held_since": time.time(),
            "status": "held",
        }
        # persisted before upload: crash-safe from this line on.
        store.add(entry)
        log("job %s (%s) downloaded and held locally (%d bytes); "
            "shipping to master" % (job_id, source,
                                    os.path.getsize(artifact_abs)))
        return entry
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------- delivery
def _cover_payload(store, entry):
    """complete-call cover object {sha256, bytes_base64} or None.

    a missing cover file downgrades to no cover, never a failure:
    the mp3 is the point.
    """
    cover = entry.get("cover") or {}
    if not cover.get("path"):
        return None
    path = os.path.join(store.workdir, cover["path"])
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except OSError as e:
        log("cover file for job %s unreadable (%r); completing "
            "without cover" % (entry.get("job_id"), e))
        return None
    return {"sha256": cover.get("sha256")
            or hashlib.sha256(raw).hexdigest(),
            "bytes_base64": base64.b64encode(raw).decode("ascii")}


def _report_fail(client, store, entry, max_attempts=4, sleep=time.sleep):
    """deliver a fail report; returns acked|held|stranded|dropped.

    network/5xx failures keep the entry held for the next flush.
    a definitive 404/409 means the lease is already gone (expired
    and requeued, or finished elsewhere) and the report is moot,
    so the entry drops. other 4xx strand it for the operator.
    """
    job_id = entry.get("job_id")
    for attempt in range(max_attempts):
        try:
            resp = client.fail(job_id, entry.get("lease_id"),
                               entry.get("error") or "",
                               entry.get("wall_signature"))
        except MasterUnreachable as e:
            log("fail report for job %s could not reach master (%s); "
                "holding it" % (job_id, e))
        except MasterHTTPError as e:
            if e.retryable:
                log("fail report for job %s got master http %d; "
                    "holding it" % (job_id, e.status))
            elif e.status in (404, 409):
                log("fail report for job %s is moot (master http %d, "
                    "lease already gone); dropping it"
                    % (job_id, e.status))
                store.remove(job_id)
                discard_entry_files(store, entry)
                return "dropped"
            else:
                log("!!! fail report for job %s rejected (master "
                    "http %d: %s); stranding entry for operator"
                    % (job_id, e.status, e.body))
                store.mark_stranded(job_id, "fail rejected http %d"
                                    % e.status)
                return "stranded"
        else:
            log("job %s fail reported: disposition %s (wall=%s)"
                % (job_id, resp.get("disposition"),
                   bool(entry.get("wall_signature"))))
            store.remove(job_id)
            discard_entry_files(store, entry)
            return "acked"
        if attempt + 1 < max_attempts:
            sleep(min(30.0, 2.0 * (2 ** attempt)))
    return "held"


def _deliver_artifact(client, store, entry, max_attempts=4,
                      sleep=time.sleep):
    """upload + complete one held artifact, retrying whole PUTs.

    returns done|already_done|held|stranded|failed. network and
    5xx failures retry with backoff, then stay held for the next
    flush -- the artifact is never deleted on uncertainty. 422
    (master verification failed) and 413 (oversize) convert to an
    ordinary fail report: the bytes will not get better by
    resending. other 4xx strand the entry with bytes kept.
    """
    job_id = entry.get("job_id")
    artifact_abs = store.artifact_abspath(entry)
    if not os.path.exists(artifact_abs):
        log("!!! held artifact for job %s is missing from disk (%s); "
            "stranding entry, operator reconciles"
            % (job_id, artifact_abs))
        store.mark_stranded(job_id, "artifact file missing")
        return "stranded"

    for attempt in range(max_attempts):
        try:
            client.upload_artifact(job_id, entry.get("lease_id"),
                                   entry.get("sha256"), artifact_abs)
            resp = client.complete(
                job_id, entry.get("lease_id"), entry.get("sha256"),
                entry.get("metadata") or {}, _cover_payload(store, entry))
        except MasterUnreachable as e:
            log("delivery of job %s could not reach master (%s); "
                "holding artifact locally" % (job_id, e))
        except MasterHTTPError as e:
            if e.retryable:
                log("delivery of job %s got master http %d; holding "
                    "artifact locally" % (job_id, e.status))
            elif e.status in (422, 413):
                reason = ("master verification failed (422)"
                          if e.status == 422
                          else "artifact oversize for master (413)")
                log("job %s: %s; reporting ordinary failure"
                    % (job_id, reason))
                fail_entry = {
                    "kind": "fail", "job_id": job_id,
                    "lease_id": entry.get("lease_id"),
                    "source": entry.get("source"),
                    "error": ("delegate artifact rejected: " + reason
                              + (": " + e.body if e.body else ""))[:290],
                    "wall_signature": False,
                    "held_since": entry.get("held_since") or time.time(),
                    "status": "held",
                    # keep the file paths so an acked fail report
                    # cleans the verified-bad bytes up with it
                    "artifact": entry.get("artifact"),
                    "cover": entry.get("cover"),
                }
                store.add(fail_entry)
                outcome = _report_fail(client, store, fail_entry,
                                      max_attempts=max_attempts,
                                      sleep=sleep)
                return "failed" if outcome == "acked" else outcome
            else:
                log("!!! delivery of job %s rejected (master http "
                    "%d: %s); stranding entry, bytes kept in hold/"
                    % (job_id, e.status, e.body))
                store.mark_stranded(job_id,
                                    "delivery rejected http %d" % e.status)
                return "stranded"
        else:
            status = resp.get("status") or "done"
            extra = ""
            if resp.get("discarded"):
                extra = " (discarded: %s)" % resp["discarded"]
            if resp.get("library_id"):
                extra += " library_id %s" % resp["library_id"]
            log("job %s delivered: %s%s" % (job_id, status, extra))
            store.remove(job_id)
            discard_entry_files(store, entry)
            return status
        if attempt + 1 < max_attempts:
            sleep(min(30.0, 2.0 * (2 ** attempt)))
    return "held"


def report_fail(client, store, entry, max_attempts=4, sleep=time.sleep):
    """exclusive-delivery wrapper around _report_fail.

    an unexpected exception (dns oddity, disk error, encoding
    surprise) holds the entry for the next flush instead of
    killing the caller -- flush_holds runs on the claim-loop
    thread, where an escape used to be process death.
    """
    if not store.try_begin_delivery(entry.get("job_id")):
        return "held"
    try:
        return _report_fail(client, store, entry,
                            max_attempts=max_attempts, sleep=sleep)
    except Exception:
        log_exception("unexpected error reporting fail for job %s; "
                      "holding entry" % entry.get("job_id"))
        return "held"
    finally:
        store.end_delivery(entry.get("job_id"))


def deliver_artifact(client, store, entry, max_attempts=4,
                     sleep=time.sleep):
    """exclusive-delivery wrapper around _deliver_artifact.

    same contract as report_fail: unexpected exceptions hold the
    artifact (bytes kept) and log a traceback; they never take
    the process down with a finished download in hand.
    """
    if not store.try_begin_delivery(entry.get("job_id")):
        return "held"
    try:
        return _deliver_artifact(client, store, entry,
                                 max_attempts=max_attempts, sleep=sleep)
    except Exception:
        log_exception("unexpected error delivering job %s; holding "
                      "artifact locally" % entry.get("job_id"))
        return "held"
    finally:
        store.end_delivery(entry.get("job_id"))


def flush_holds(client, store, sleep=time.sleep):
    """one pass over held entries; returns {outcome: count}.

    called on startup, on reconnect, and periodically from the
    claim loop. stranded entries are skipped (operator territory)
    and overdue entries log loudly -- they are never deleted.
    """
    outcomes = {}
    for entry in store.pending():
        if entry.get("kind") == "fail":
            outcome = report_fail(client, store, entry,
                                  max_attempts=1, sleep=sleep)
        else:
            outcome = deliver_artifact(client, store, entry,
                                       max_attempts=1, sleep=sleep)
        outcomes[outcome] = outcomes.get(outcome, 0) + 1
        if outcome == "held":
            # master presumably still unreachable; do not grind
            # through the whole hold list against a dead master.
            break
    return outcomes


# ---------------------------------------------------------------- delegate
class Delegate:
    """the running delegate: hello, heartbeat, claim, workers.

    outbound-only polling. the claim loop runs on the main thread,
    heartbeats on their own thread, each job on a worker thread
    bounded by the overall concurrency cap and per-source caps,
    each lease renewed at half-life by a small thread while its
    job runs. sigterm stops claiming and lets in-flight jobs
    finish; a second signal exits immediately (leases expire
    master-side, held artifacts survive on disk).
    """

    def __init__(self, config, client=None, store=None):
        self.config = config
        self.client = client or MasterClient(config.master_url,
                                             config.token)
        os.makedirs(config.workdir, exist_ok=True)
        self.store = store or HoldStore(config.workdir)
        self.breakers = {s: WallBreaker(s) for s in config.sources}
        self.pacer = Pacer()
        self.semaphores = {
            s: threading.BoundedSemaphore(config.source_cap(s))
            for s in config.sources}
        self.shutdown = threading.Event()
        self.needs_hello = True
        self.delegate_id = None
        self.heartbeat_secs = DEFAULT_HEARTBEAT_SECS
        self.lease_secs = DEFAULT_LEASE_SECS
        self._active = 0
        self._active_lock = threading.Lock()
        self._workers = []
        self._last_hold_warn = 0.0
        self._last_hold_flush = 0.0
        self._hello_lock = threading.Lock()

    # -- lifecycle -------------------------------------------------
    def announce_config(self):
        """startup log lines, including the loud ones. no token."""
        cfg = self.config
        log("starting pond-delegate %s: master %s, sources %s, "
            "concurrency %d, workdir %s, hostname %s"
            % (DELEGATE_VERSION, cfg.master_url,
               ",".join(cfg.sources), cfg.concurrency, cfg.workdir,
               cfg.hostname))
        if cfg.dropped_sources:
            log("!!! sources %s dropped: not supported by delegate "
                "v1 (suno decrypt pipeline stays on the master); "
                "hello will not advertise them"
                % ",".join(cfg.dropped_sources))
        if cfg.no_check_certificates:
            log("!!! POND_NO_CHECK_CERTIFICATES is on: yt-dlp will "
                "run with --no-check-certificates. this is for the "
                "vm mitm test instance only -- never a default, "
                "never on a box with real egress. master traffic "
                "still verifies tls.")
        if cfg.cookies_file and not os.path.exists(cfg.cookies_file):
            log("!!! COOKIES_FILE %s is set but does not exist; "
                "yt-dlp will run cookieless" % cfg.cookies_file)
        elif cfg.cookies_file:
            log("cookies file %s present (per-delegate cookies, "
                "as it should be)" % cfg.cookies_file)
        if not shutil.which("node"):
            log("node not found: yt-dlp runs without --js-runtimes "
                "node; youtube n-challenge solving may fail until "
                "node is installed")
        if not shutil.which(cfg.ytdlp_bin) and not os.path.exists(
                cfg.ytdlp_bin):
            log("!!! yt-dlp binary %r not found; every job will "
                "fail until it is installed" % cfg.ytdlp_bin)
        held = self.store.entries()
        if held:
            log("%d held entr%s from a previous run; will flush "
                "when the master answers"
                % (len(held), "y" if len(held) == 1 else "ies"))

    def hello(self):
        """say hello; returns true on success. raises SystemExit
        when the master says our version is below its floor --
        failing with an explanation beats weird 400s forever.
        lock-guarded and needs_hello-checked so the heartbeat
        thread and claim loop cannot double-hello on startup."""
        with self._hello_lock:
            if not self.needs_hello:
                return True
            return self._hello_locked()

    def _hello_locked(self):
        resp = self.client.hello(self.config)
        self.delegate_id = resp.get("delegate_id")
        self.heartbeat_secs = int(resp.get("heartbeat_secs")
                                  or DEFAULT_HEARTBEAT_SECS)
        self.lease_secs = int(resp.get("lease_secs")
                              or DEFAULT_LEASE_SECS)
        min_version = resp.get("min_delegate_version")
        if min_version and version_tuple(DELEGATE_VERSION) \
                < version_tuple(min_version):
            log("!!! master requires delegate >= %s and this is %s; "
                "exiting so systemd shows a clean failure instead "
                "of a claim loop full of 400s. upgrade the delegate."
                % (min_version, DELEGATE_VERSION))
            raise SystemExit(2)
        self.needs_hello = False
        log("hello ok: delegate_id %s, heartbeat %ds, lease %ds"
            % (self.delegate_id, self.heartbeat_secs, self.lease_secs))
        return True

    def active_count(self):
        with self._active_lock:
            return self._active

    def wall_snapshot(self):
        return {s: b.snapshot() for s, b in self.breakers.items()}

    # -- heartbeat -------------------------------------------------
    def heartbeat_once(self):
        if self.needs_hello:
            return self.hello()
        try:
            disk_free = shutil.disk_usage(self.config.workdir).free
        except OSError:
            disk_free = 0
        self.client.heartbeat(self.active_count(), disk_free,
                              self.wall_snapshot())
        return True

    def heartbeat_loop(self):
        while not self.shutdown.is_set():
            try:
                self.heartbeat_once()
            except MasterUnreachable as e:
                log("heartbeat could not reach master (%s); will "
                    "re-hello on reconnect" % e)
                self.needs_hello = True
            except MasterHTTPError as e:
                log("heartbeat rejected (master http %d: %s)%s"
                    % (e.status, e.body,
                       "; token revoked or wrong?" if e.status == 401
                       else ""))
                if e.status == 401:
                    self.needs_hello = True
            except Exception:
                # heartbeat must never die quietly: a dead
                # heartbeat thread looks exactly like a dead
                # delegate to the master. log, back off, retry.
                log_exception("unexpected heartbeat error; will "
                              "re-hello and retry")
                self.needs_hello = True
            self.shutdown.wait(self.heartbeat_secs)

    # -- lease renewal ---------------------------------------------
    def renew_loop(self, lease, stop):
        """renew one lease at half-life until the job resolves."""
        expires_at = lease.get("expires_at")
        while not stop.is_set():
            interval = renew_interval(expires_at,
                                      lease_secs=self.lease_secs)
            if stop.wait(interval):
                return
            try:
                resp = self.client.renew(lease.get("lease_id"))
                expires_at = resp.get("expires_at") or expires_at
            except MasterUnreachable as e:
                log("lease renew for job %s could not reach master "
                    "(%s); retrying soon, job continues"
                    % (lease.get("job_id"), e))
                if stop.wait(30):
                    return
            except MasterHTTPError as e:
                log("!!! lease renew for job %s rejected (master "
                    "http %d: %s); lease may be lost -- finishing "
                    "anyway, complete dedups master-side"
                    % (lease.get("job_id"), e.status, e.body))
                return
            except Exception:
                log_exception("unexpected lease-renew error for job "
                              "%s; retrying soon, job continues"
                              % lease.get("job_id"))
                if stop.wait(30):
                    return

    # -- workers ---------------------------------------------------
    def worker(self, lease):
        job_id = lease.get("job_id")
        source = lease.get("source") or ""
        renew_stop = threading.Event()
        renewer = threading.Thread(target=self.renew_loop,
                                   args=(lease, renew_stop),
                                   daemon=True,
                                   name="renew-%s" % job_id)
        renewer.start()
        try:
            self._run_job(lease)
        except Exception:  # a worker must never take us down
            log_exception("unexpected worker error on job %s"
                          % job_id)
        finally:
            renew_stop.set()
            with self._active_lock:
                self._active -= 1

    def _run_job(self, lease):
        job_id = lease.get("job_id")
        source = lease.get("source") or ""

        if source == "suno" or source not in self.config.sources:
            # suno gets the clear ordinary failure the contract
            # asks for; anything else unconfigured likewise.
            error = ("suno is not supported by delegate v1 (decrypt "
                     "pipeline stays on the master)"
                     if source == "suno" else
                     "source %r is not configured on this delegate"
                     % source)
            entry = self.store.add({
                "kind": "fail", "job_id": job_id,
                "lease_id": lease.get("lease_id"), "source": source,
                "error": error, "wall_signature": False})
            report_fail(self.client, self.store, entry)
            return

        # pacing cooldown from the previous job of this source,
        # then the per-source concurrency semaphore. shutdown
        # while waiting abandons the lease to expire rather than
        # starting fresh egress work on the way out.
        wait = self.pacer.wait_seconds(source)
        if wait > 0:
            log("pacing: job %s (%s) waits %.1fs of source cooldown"
                % (job_id, source, wait))
            if self.shutdown.wait(wait):
                log("shutdown while pacing job %s; abandoning lease "
                    "to expire" % job_id)
                return
        semaphore = self.semaphores[source]
        while not semaphore.acquire(timeout=1.0):
            if self.shutdown.is_set():
                log("shutdown while waiting for a %s slot; "
                    "abandoning job %s lease to expire"
                    % (source, job_id))
                return
        try:
            log("job %s (%s, attempt %s) downloading"
                % (job_id, source, lease.get("attempt")))
            try:
                entry = run_pipeline(self.config, lease, self.store)
            except JobFailure as failure:
                self.breakers[source].record_failure(
                    failure.wall_signature)
                log("job %s failed (wall=%s): %s"
                    % (job_id, failure.wall_signature,
                       failure.error.lower()))
                fail_entry = self.store.add({
                    "kind": "fail", "job_id": job_id,
                    "lease_id": lease.get("lease_id"), "source": source,
                    "error": failure.error,
                    "wall_signature": failure.wall_signature})
                report_fail(self.client, self.store, fail_entry)
            else:
                self.breakers[source].record_success()
                deliver_artifact(self.client, self.store, entry)
            finally:
                # cooldown starts when the egress-touching phase
                # ends, success or failure alike.
                self.pacer.record_job_finished(source)
        finally:
            semaphore.release()

    # -- claim loop ------------------------------------------------
    def eligible_sources(self, now=None):
        """sources we may claim right now: breaker allows it and
        pacing cooldown has elapsed. the master also enforces
        walled/cooldown from our heartbeats; this is our half."""
        now = time.time() if now is None else now
        return [s for s in self.config.sources
                if self.breakers[s].claim_allowed(now)
                and self.pacer.is_ready(s, now)]

    def seconds_until_eligible(self, now=None):
        now = time.time() if now is None else now
        waits = []
        for s in self.config.sources:
            ready = max(self.breakers[s].next_claim_at(now),
                        self.pacer.ready_at(s))
            waits.append(max(0.0, ready - now))
        return min(waits) if waits else CLAIM_POLL_SECS

    def warn_overdue_holds(self, now=None):
        """loud hourly log for holds older than 24h. never deletes."""
        now = time.time() if now is None else now
        if now - self._last_hold_warn < 3600:
            return
        overdue = self.store.overdue(now)
        if not overdue:
            return
        self._last_hold_warn = now
        for entry in overdue:
            age_h = (now - float(entry.get("held_since") or now)) / 3600
            log("!!! job %s has been held locally for %.1fh "
                "(status %s); artifact kept, not deleted -- check "
                "the master" % (entry.get("job_id"), age_h,
                                entry.get("status")))

    def handle_leases(self, leases):
        """spawn workers for leases we may run; abandon the rest."""
        spawned = 0
        for lease in leases:
            source = lease.get("source") or ""
            if source in self.breakers and not \
                    self.breakers[source].note_claimed():
                # walled, or a half-open probe is already in
                # flight: do not run it, do not fail it (the job
                # is fine, our egress is not), let the lease
                # expire, and defer re-claiming this source so we
                # do not hot-loop on the same offer.
                log("declining job %s: %s breaker does not allow "
                    "it right now; lease left to expire"
                    % (lease.get("job_id"), source))
                self.pacer.defer_until(
                    source, time.time() + CLAIM_POLL_SECS)
                continue
            with self._active_lock:
                self._active += 1
            thread = threading.Thread(target=self.worker,
                                      args=(lease,), daemon=True,
                                      name="job-%s" % lease.get("job_id"))
            thread.start()
            self._workers.append(thread)
            spawned += 1
        return spawned

    def run(self):
        """main loop: hello, flush holds, claim, pace, repeat."""
        self.announce_config()
        heartbeat = threading.Thread(target=self.heartbeat_loop,
                                     daemon=True, name="heartbeat")
        heartbeat.start()
        backoff = 2.0
        while not self.shutdown.is_set():
            self.warn_overdue_holds()
            try:
                if self.needs_hello:
                    self.hello()
                    flush_holds(self.client, self.store)
                    self._last_hold_flush = time.time()
                elif self.store.pending() and \
                        time.time() - self._last_hold_flush > 30:
                    # held work retries on a timer too, not only
                    # when the claim queue happens to go idle.
                    flush_holds(self.client, self.store)
                    self._last_hold_flush = time.time()
                free = self.config.concurrency - self.active_count()
                if free <= 0:
                    self.shutdown.wait(1.0)
                    continue
                if not self.eligible_sources():
                    wait = min(max(self.seconds_until_eligible(), 0.5),
                               CLAIM_POLL_SECS)
                    self.shutdown.wait(wait)
                    continue
                resp = self.client.claim(free)
                backoff = 2.0
                leases = resp.get("leases") or []
                if leases:
                    self.handle_leases(leases)
                else:
                    # idle poll; also the moment to retry holds
                    # that were waiting on a master outage.
                    if self.store.pending():
                        flush_holds(self.client, self.store)
                    self.shutdown.wait(CLAIM_POLL_SECS)
            except MasterUnreachable as e:
                log("master unreachable (%s); backing off %.0fs, "
                    "in-flight jobs finish and hold locally"
                    % (e, backoff))
                self.needs_hello = True
                self.shutdown.wait(backoff)
                backoff = min(BACKOFF_CAP_SECS, backoff * 2)
            except MasterHTTPError as e:
                log("claim rejected (master http %d: %s)%s; backing "
                    "off %.0fs" % (e.status, e.body,
                                   "; token revoked or wrong?"
                                   if e.status == 401 else "", backoff))
                if e.status == 401:
                    self.needs_hello = True
                self.shutdown.wait(backoff)
                backoff = min(BACKOFF_CAP_SECS, backoff * 2)
            except Exception:
                # the claim loop is the process. anything that
                # escapes the master-error handlers above (hold
                # flush disk errors, dns/encoding surprises in
                # delivery, store corruption) backs off and
                # retries instead of dying silently mid-drain.
                log_exception("unexpected claim-loop error; backing "
                              "off %.0fs and continuing" % backoff)
                self.shutdown.wait(backoff)
                backoff = min(BACKOFF_CAP_SECS, backoff * 2)
        log("shutdown: no longer claiming; letting %d in-flight "
            "job(s) finish (leases expire master-side if we are "
            "killed first)" % self.active_count())
        for thread in self._workers:
            thread.join()
        log("shutdown complete; %d held entr%s remain on disk"
            % (len(self.store.entries()),
               "y" if len(self.store.entries()) == 1 else "ies"))
        return 0

    def request_shutdown(self, signum=None):
        name = ("signal %d" % signum) if signum else "shutdown"
        try:
            name = signal.Signals(signum).name if signum else name
        except (ValueError, AttributeError):
            pass
        if self.shutdown.is_set():
            log("!!! second signal (%s): exiting immediately "
                "code=130; leases expire master-side, held "
                "artifacts stay on disk" % name)
            os._exit(130)
        log("%s received: stopping claims, draining in-flight "
            "(clean exit code=0 when drained)" % name)
        self.shutdown.set()


# last words, whatever they are. set by main() as the exit path
# becomes known; the atexit hook prints it even on paths main
# did not foresee. sigkill/oom/vm-replacement bypass atexit --
# that absence is itself the signal, and the supervisor's
# exit-code line is the other half of the record.
_exit_state = {"reason": "unknown (no exit path recorded)",
               "code": None}


def _log_exit():
    log("exiting: reason=%s code=%s"
        % (_exit_state["reason"], _exit_state["code"]))


def main(argv=None):
    """entry point. exit 2 on config/version problems, else 0.

    every exit path logs its reason + code: clean drain (0),
    config/version refusal (2), unhandled exception (1, full
    traceback). a supervisor watching exit codes plus this line
    can tell a deploy restart from a crash from a kill.
    """
    atexit.register(_log_exit)
    try:
        config = Config.from_env()
    except ConfigError as e:
        print("pond-delegate: config error: %s" % e, file=sys.stderr)
        _exit_state.update(reason="config error", code=2)
        return 2
    delegate = Delegate(config)

    def _handler(signum, frame):
        _exit_state["reason"] = "signal %d, drained" % signum
        delegate.request_shutdown(signum)

    signal.signal(signal.SIGTERM, _handler)
    signal.signal(signal.SIGINT, _handler)
    try:
        code = delegate.run()
    except SystemExit as e:
        # hello version-floor refusal raises SystemExit(2) from
        # whichever thread hellos first; on the claim thread it
        # lands here.
        _exit_state.update(reason="systemexit (version floor?)",
                           code=e.code)
        log("exiting via systemexit code=%s" % (e.code,))
        raise
    except KeyboardInterrupt:
        _exit_state.update(reason="keyboardinterrupt", code=130)
        log("keyboardinterrupt outside signal handler; exiting "
            "code=130")
        return 130
    except Exception:
        _exit_state.update(reason="unhandled exception", code=1)
        log_exception("unhandled exception in main; exiting "
                      "code=1 (supervisor should restart us)")
        return 1
    if _exit_state["code"] is None:
        _exit_state["code"] = code
        if _exit_state["reason"].startswith("unknown"):
            _exit_state["reason"] = "clean shutdown"
    return code


if __name__ == "__main__":
    sys.exit(main())
