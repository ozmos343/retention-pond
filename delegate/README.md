# pond delegate

the delegate half of retention-pond's master/delegate protocol
(spec §3 of the delegate-vs-p2p sketch). one small outbound-only
python program that lives on some other machine — cloudzy, the vm,
a laptop someday — claims download jobs from the master pond, runs
the same yt-dlp/ffmpeg/tag pipeline the master's own workers run,
and ships the finished mp3 back.

why it exists: egress reputation is the scarce resource. when
youtube walls one box's ip at the player api, that box's queue is
dead while its cpu idles. delegates give the pond more than one
place to download from, with wall state tracked per delegate per
source, so a walled egress is a scheduling fact, not an outage.

what it is not: a second pond. it holds no queue, no library, no
ledger. its credential can claim jobs and submit artifacts for
jobs it holds — nothing else. it never listens on a socket; all
traffic is outbound polling to the master, so nat and ephemeral
machines are fine.

**suno is not supported by delegate v1.** suno needs the decrypt
pipeline, which stays on the master. this is a deliberate
deviation from a full-pipeline delegate, and it is spec-legal:
`sources` in the hello call is what a delegate is willing to
fetch, and a suno-less delegate simply doesn't list suno. if a
suno job is somehow claimed anyway, the delegate fails it as an
ordinary failure with a clear error rather than pretending.

## install on a fresh box

needs: python 3.9+, ffmpeg (ffprobe too, it ships together),
yt-dlp, and node (yt-dlp uses it to solve youtube's n-challenge;
without node the delegate still runs, but youtube fetches may
fail — it logs this at startup). mutagen is optional: with it,
artifacts get id3 tags written locally; without it, the delegate
skips tagging and still delivers, because the metadata in the
complete call is authoritative master-side either way.

```sh
# debian/ubuntu-ish; adjust to taste
sudo apt update
sudo apt install -y python3 python3-venv ffmpeg nodejs

# a venv keeps yt-dlp current without fighting the system python.
# yt-dlp needs frequent updates — youtube changes break old
# versions. update it like you mean it (see "keeping yt-dlp fresh").
python3 -m venv ~/pond-delegate-venv
~/pond-delegate-venv/bin/pip install -U yt-dlp mutagen
```

then copy `pond_delegate.py` to the box (it is one file, stdlib
only beyond the tools above), create a delegate on the master to
get a token (shown once — losing it means revoke + recreate), and
configure the environment.

## configuration

all config is environment variables:

| var | required | default | meaning |
|---|---|---|---|
| `POND_MASTER_URL` | yes | — | master base url, e.g. `https://add.casuconsulto.click` |
| `POND_DELEGATE_TOKEN` | yes | — | the delegate token from the master; never logged |
| `POND_DELEGATE_SOURCES` | no | `youtube,soundcloud` | comma-separated sources this delegate will fetch. `suno` is dropped with a loud log (see above) |
| `POND_DELEGATE_CONCURRENCY` | no | `2` | overall parallel-job cap (1–16). per-source default max 2 concurrent youtube jobs; an explicit operator grant above 2 (this env matching master PATCH/create) raises the youtube cap to the grant (delegate 1.3.0). master ceiling is authoritative |
| `POND_DELEGATE_WORKDIR` | no | `./delegate-work` | scratch + held artifacts + `hold-state.json`. needs room for a few mp3s and whatever accumulates during a master outage |
| `YTDLP_BIN` | no | `yt-dlp` | yt-dlp binary path, e.g. `~/pond-delegate-venv/bin/yt-dlp` |
| `COOKIES_FILE` | no | — | youtube cookies.txt for *this* delegate (see below). only passed to yt-dlp if set and the file exists |
| `POND_NO_CHECK_CERTIFICATES` | no | off | `=1` adds `--no-check-certificates` to yt-dlp and logs loudly at every startup. vm mitm test instance only — see security notes |

run it in the foreground to check the wiring:

```sh
POND_MASTER_URL=https://add.casuconsulto.click \
POND_DELEGATE_TOKEN=... \
YTDLP_BIN=$HOME/pond-delegate-venv/bin/yt-dlp \
python3 pond_delegate.py
```

a healthy startup logs the config (never the token), then
`hello ok: delegate_id ..., heartbeat 30s, lease 600s`, then job
lines as work arrives. idle polling is quiet.

## supervision (production)

run the delegate under a supervisor, always. it is designed to
survive master outages and its own job failures, but the process
itself can still die — vm replacement, oom, a kill — and an
unsupervised delegate dies silently mid-drain. two supported
shapes:

- **systemd** on a real box: unit template below
  (`Restart=on-failure`, env file chmod 600, generous
  `TimeoutStopSec` so sigterm can drain in-flight jobs).
- **`watchdog.sh`** (in this directory) where systemd is not
  available — containers, ephemeral vms, laptops. reference
  implementation: point it at a directory holding a foreground
  `start.sh` launcher; it writes `delegate.pid`, restarts on
  any exit with backoff (10s doubling to 300s, reset after a
  10-minute run), and logs exit code + runtime per death into
  `delegate.log`. to stop for real, kill the watchdog first,
  then the delegate pid — killing only the delegate restarts
  it, by design.

death-cause log lines, so the next silent death is not silent:

- delegate final line on every foreseen exit path:
  `exiting: reason=<...> code=<...>` — clean drain after
  sigterm/sigint is code 0, unhandled exception is code 1 with
  a full traceback above it, config/version-floor refusal is
  code 2, a second signal during drain exits 130 immediately.
- signal receipt logs the signal name; heartbeat/claim/renew/
  delivery failures log tracebacks and retry with backoff —
  master-unreachable (including dns failure) is a retry state,
  never process death, and held artifacts flush on reconnect.
- **no delegate final line at all** means sigkill, oom, or the
  machine went away — atexit cannot run. the supervisor's
  exit-code line is then the whole record; read the two
  together.

## systemd unit

```ini
# /etc/systemd/system/pond-delegate.service
[Unit]
Description=retention-pond delegate
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pond-delegate
WorkingDirectory=/home/pond-delegate
EnvironmentFile=/home/pond-delegate/pond-delegate.env
ExecStart=/usr/bin/python3 /home/pond-delegate/pond_delegate.py
Restart=on-failure
RestartSec=10
# sigterm stops claiming and drains in-flight jobs; give a long
# download room to finish before systemd escalates to sigkill.
# leases expire master-side either way, and held artifacts
# survive on disk, so even a hard kill loses no finished work.
TimeoutStopSec=300

[Install]
WantedBy=multi-user.target
```

with `pond-delegate.env` (chmod 600, it holds the token):

```sh
POND_MASTER_URL=https://add.casuconsulto.click
POND_DELEGATE_TOKEN=...
POND_DELEGATE_WORKDIR=/home/pond-delegate/delegate-work
YTDLP_BIN=/home/pond-delegate/pond-delegate-venv/bin/yt-dlp
COOKIES_FILE=/home/pond-delegate/cookies.txt
```

`sudo systemctl enable --now pond-delegate`, then
`journalctl -u pond-delegate -f` to watch it work.

## cookies, per delegate

youtube cookies are **per-delegate**: each egress presents its
own session. sharing one cookies.txt across ips is asking youtube
to correlate them, which defeats the entire point of having
multiple egresses. export a fresh cookies.txt (desktop chrome,
a throwaway-ish session) for each delegate box, drop it at
`COOKIES_FILE`, chmod 600, and refresh it every few months or
when the wall breaker starts tripping on bot-checks. a delegate
with no cookies file still runs — cookieless works until youtube
says otherwise, and the breaker + fail reports will say so in
plain language when it does.

## how it behaves

- **claiming:** polls the master for up to `concurrency` free
  slots' worth of jobs. leases are renewed at half-life (every
  ~300s on a 600s lease) while a job runs, including while it
  waits for a per-source slot or pacing cooldown.
- **pacing:** max 2 concurrent youtube jobs per delegate by default (operator grant above 2 raises it to the grant), and a
  5s + jitter(0–5s) cooldown per source after every job before
  the next claim of that source. bulk catalogs drain over hours,
  not minutes. that is the point: burning a fresh ip the way the
  master's got burned is the failure this design exists to
  prevent.
- **wall breaker:** per source, identical to the master's —
  5 consecutive wall-signature failures (player-api 403 /
  storyboard-only / bot-check) pause that source for 30m.
  age-gated tracks ("sign in to confirm your age") are checked
  before the wall patterns and are ordinary failures, not
  walls: they consume attempts and cap out, because no egress
  change fixes a per-track age gate — cookies do, later, via
  resubmit.
  doubling to 4h, then exactly one half-open probe job. success
  resets. wall state rides every heartbeat, so the master routes
  around a walled delegate instead of feeding it jobs to fail.
  a walled delegate keeps claiming its other sources.
- **master outage:** claim/heartbeat failures back off
  exponentially (cap ~60s) and re-hello on reconnect. in-flight
  jobs finish and their artifacts are **held locally**
  (`workdir/hold/` + `hold-state.json`, persisted before the
  first upload attempt) and uploaded when the master returns —
  complete is idempotent master-side, so holding is safe. fail
  reports are held the same way. anything held over 24h logs
  loudly every hour and is **never deleted**: disk is cheaper
  than re-downloading against a possibly-now-walled source.
- **delivery:** artifact upload is a single streamed PUT
  (sha256 in a header, computed by streaming the file — mp3s are
  never buffered whole in ram; a 1gb box is a fine delegate).
  network failures retry the whole PUT with backoff. a 422
  (master verification failed) or 413 (oversize) becomes an
  ordinary fail report. other definitive rejections strand the
  entry on disk for the operator instead of retrying forever or
  deleting bytes.
- **pipeline:** yt-dlp `--no-playlist -f bestaudio/best
  --write-info-json` (warnings left on — they name the real
  cause when a source walls us; 429s retry with backoff), ffmpeg
  to mp3 192k, metadata split artist/title the same way the
  master does, cover thumbnail converted to jpg and sent base64
  in the complete call, lrclib lyrics best-effort. cover and
  lyrics failures never fail a job; the track is the point, the
  garnish is not. `--js-runtimes node` is passed only when node
  is actually present (the master passes it always because its
  box has node; a nodeless delegate should fetch what it can
  rather than die on an unknown-runtime error).
- **shutdown:** sigterm/sigint stops claiming and lets in-flight
  jobs finish, then exits 0 with a final
  `exiting: reason=... code=0` line. a second signal exits 130
  immediately — leases expire master-side and held artifacts
  stay on disk for the next run. see "supervision" above for
  the full death-cause table.

## security notes

- the token is a scoped credential: claim/heartbeat/renew/fail/
  upload/complete for jobs this delegate holds. it cannot
  enqueue, delete, or read the library. a leaked token costs
  some wasted downloads, not the library — but treat it like a
  password anyway: env file chmod 600, never in a repo, never in
  a log (the delegate never logs it, and its config repr hides
  it). revoke on the master to kill a delegate; its leases
  expire on their own.
- master traffic is tls-verified always, and should be https.
  `POND_NO_CHECK_CERTIFICATES=1` affects **yt-dlp only** and
  exists for exactly one situation: the muse vm delegate test
  instance, whose egress goes through a mitm proxy. it logs
  loudly at every startup so it can never be on by accident or
  forgotten. never set it on a box with real egress.
- cookies.txt is a logged-in youtube session. chmod 600, one per
  delegate, don't share it between boxes (see above), don't
  commit it anywhere.
- the workdir holds held artifacts and job scratch. it needs no
  special protection beyond the user account, but it is not
  public web space — don't serve it.
- run as an unprivileged user (the systemd example does). the
  delegate needs no inbound ports, no root, and no shell access
  to anything.

## keeping yt-dlp fresh

youtube breaks old yt-dlp versions regularly; a stale delegate
fails jobs in ways that look like walls. update on a cadence
(monthly is sane, immediately when wall-signature failures spike
on a previously healthy egress):

```sh
~/pond-delegate-venv/bin/pip install -U yt-dlp
sudo systemctl restart pond-delegate
```

## tests

```sh
python3 delegate/tests/test_delegate.py
```

unittest, no network: wall/age-gate signature, breaker transitions
(including half-open probe and pause doubling to the 4h cap),
pacing cooldown, config parsing (including
no-check-certificates defaulting off), hold/retry state file
logic, metadata splitting, and delivery outcomes against a fake
master client.
