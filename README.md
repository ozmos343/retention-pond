# tunes-add

a small music download/tag service: paste a youtube, soundcloud, or suno
link (or search youtube and soundcloud), and it downloads the audio,
tags it properly, fetches lyrics and cover art, and drops a finished mp3
in a folder. one file, no database, no accounts — one shared passcode
per instance, operated by staff, not by end users.

this is v1.1.0. it descends from tunes-add 1.1.2, the service that powers
the `/add` page of the tunes player — the code here is a verbatim copy
of that live service, plus the packaging (requirements, systemd unit,
caddy snippet) it never had. nothing about how it behaves has changed.

## what the operator does

1. open the client, log in once with the passcode. it stays logged in on
   that device for 30 days.
2. type an artist/song, or paste a youtube / soundcloud / suno link.
   tap queue. repeat — you can select several search results and queue
   them all at once.
3. watch the queue. failed jobs show an error and a retry button.
4. when the downloads are done, the files are in the media folder as
   tagged mp3s with cover art: `artist - title [id].mp3`. copy them
   onto the mp3 players (usb / drag-and-drop).

that is the whole job. the rest of this readme is what keeps the tool
alive underneath you.

## what the host needs

- a machine that is on when downloading: a cheap vps, an old laptop, a
  mini-pc in the office. not a phone.
- disk: mp3s at 192k run ~4–8 mb per track, so ~5 gb per 1,000 tracks,
  plus headroom. the client shows free disk on the page — watch it.
- python 3.12, ffmpeg, node (v22), and fpcalc (for acoustid
  fingerprinting). the service itself is stdlib-only python plus the
  packages in `requirements.txt`.
- a youtube cookies export (`cookies.txt`, from a desktop chrome — a
  phone cannot export cookies). youtube downloads fail without valid
  cookies; see the checklist below.
- a domain or ip with tls if the service is reachable from outside.
  on a lan, plain http on a local address is fine — caddy's automatic
  tls is for public deploys only. the primary shape for this tool is
  an intranet service: a box in the office, reachable on the lan,
  nothing exposed to the internet.

## install (bare metal — the documented path for v1.0.0)

a docker image is planned; v1.0.0 ships the bare-metal path, which is
the one proven on the live box.

```sh
git clone https://github.com/ozmos343/retention-pond.git
cd retention-pond
python3.12 -m venv venv
venv/bin/pip install -r requirements.txt
```

then the secrets — never edit them by hand:

```sh
python3 setup-secrets.py
# type a passcode twice; paste the printed lines into a file called `.env`
```

then your youtube cookies, exported from desktop chrome as
netscape-format `cookies.txt`, placed next to `app.py` with tight
permissions (`chmod 600 cookies.txt`). the `.env` file wants the same
(`chmod 600 .env`).

then run it:

```sh
venv/bin/python app.py          # listens on 127.0.0.1:8471 by default
```

or as a service (edit the paths in `tunes-add.service` to match your
box first):

```sh
sudo cp tunes-add.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tunes-add
```

caddy in front of it (edit the domains/paths in
`caddy/tunes-add.caddyfile` to match your box):

- `add.<your-domain>` reverse-proxies the service on `127.0.0.1:8471`
- `audio.<your-domain>` serves the finished mp3s from your audio dir

the audio dir defaults to `/home/ubuntu/music-audio` with `youtube/`,
`soundcloud/`, and `suno-added/` underneath. the la.playa-isms that
used to be hardcoded in `app.py` are env vars now (all optional —
the defaults reproduce oz's instance exactly):

- `CORS_ORIGINS` — comma-separated origins allowed to call the api.
  an entry supports a `*` glob for one dns-label segment
  (`https://player-*.vercel.app` covers every player preview deploy).
  default: `https://tunes.casuconsulto.click`,
  `https://audio.casuconsulto.click`,
  `https://player-phi-ochre.vercel.app`, `https://player-*.vercel.app`.
  **your client's origin must be in this list or the browser will
  refuse the calls** — that is the most common "it doesn't work"
  after a fresh install.
- `AUDIO_ROOT` — where finished mp3s land (default
  `/home/ubuntu/music-audio`).
- `AUDIO_HOST` — the public base url those mp3s are served from
  (default `https://audio.casuconsulto.click`); it is baked into every
  library entry's `audio_url`.
- `SEED_DIRS` — comma-separated absolute dirs of seed suno mp3s,
  used only to dedup suno downloads against a seed library. usually
  unset; without it, suno dedup falls back to the service library +
  the active queue.
- `PORT` — the port the service listens on (default `8471`). it binds
  `127.0.0.1` only — put caddy (or any reverse proxy) in front of it
  for anything public; never expose the port directly.

## the operator's checklist (the honest part)

none of this is hard, but it is *someone's* job — the tool does not run
itself:

- **the host has to be on.** no host, no downloads.
- **the disk has to have room.** check the disk meter on the client page.
- **the youtube cookies expire every few months** and must be
  re-exported from a desktop chrome. when youtube downloads start
  failing, stale cookies are the first thing to check.
- **`yt-dlp` needs updating when youtube changes** — a
  `venv/bin/pip install -U yt-dlp` + restart, or a fresh image pull
  once docker ships. youtube breaks old versions regularly.
- **restart the service after config changes** (`.env`, `cookies.txt`).
- **the passcode is shared.** anyone holding it can make the box
  download arbitrary urls and write files. keep it with staff only.

## the api contract (frozen — v1.0.0)

the api below is the promise. it does not change in this extraction,
and anything new later is additive: new endpoints or new fields, never
a breaking change to an existing one.

| method + path | auth | what it does |
|---|---|---|
| `GET /api/status` | public | version, `max_workers`, disk totals/free/used + music-audio bytes, queue counts by status |
| `GET /api/library.json` | public | completed downloads, oldest first |
| `GET /api/login` | public | returns a message; the real login is the post below |
| `POST /api/login` | passcode in body | sha-256 compare; sets the session cookie on success |
| `GET /api/search?q=…&source=youtube\|soundcloud\|suno&offset=…&limit=…` | passcode session | search results, paged (10/page; offset cap 190). suno returns 501 — suno search is auth-gated, url paste is the supported route |
| `GET /api/queue` | passcode session | all jobs, newest first, with status + errors; reading it sweeps done jobs older than 1 hour into the download history (see below) |
| `GET /api/history` | passcode session | download history: done jobs that left the active queue, newest first, capped at the last 100 |
| `POST /api/clear-done` | passcode session | moves ALL done jobs from the active queue to history immediately, regardless of age; returns `{"ok": true, "moved": N}` |
| `POST /api/enqueue` | passcode session | one job (`{source, id, title, url}`) or a playlist/set/album expansion (`{playlist_url}`); dedup by origin id; returns `{queued, skipped}` or `{status: "queued"\|"already"}` |
| `POST /api/retry` | passcode session | re-queues a failed job by `job_id` (only failed jobs) |
| `POST /api/delete` | passcode session | deletes a finished download by library `id` (`{id: "yt:…"}`); removes the entry from `library.json` and its mp3 + cover jpg from disk; 404 when the id is not in the library |
| `POST /api/cancel` | passcode session | cancels a job by `job_id`; queued/failed jobs are removed at once, downloading/tagging jobs are flagged and the worker abandons them (job removed, partial file deleted); done jobs get 400 |

job lifecycle: `queued → downloading → tagging → done | failed`.
3 workers, 5s cooldown per worker after each job.

a cancelled job leaves the queue entirely: a queued or failed job is
removed by the cancel call itself; a downloading or tagging job is
flagged `cancelled` and the worker drops it at the next phase check
(start, post-download, pre-tagging, pre-library-write), deleting any
partial mp3/jpg. a cancelled job never resumes and never leaves a
partial file. delete is library-only: only entries in `library.json`
can be deleted, which is also what keeps the seed tracks out of
reach — they are never in the library.

**download history.** done jobs do not sit in the active queue
forever: on every `GET /api/queue` read, done jobs whose
`finished_at` is older than 1 hour move into `history.json` (newest
first, capped at the last 100 entries — the oldest entry is evicted
when the cap is hit). only status `done` moves; failed jobs stay in
the active queue until retried or cleared, and queued / downloading /
tagging jobs are never touched. `GET /api/history` returns the history
list, newest first. `POST /api/clear-done` moves ALL done jobs to
history immediately, regardless of age, and reports how many moved.
history entries are the completed job records as they were (they
carry `finished_at`); the library entry is what makes a history row
playable — a track deleted from the library afterwards has no play
control in the history list.

a library entry: `id` (`yt:<video-id>` / `sc:<track-id>` /
`suno:<clip-id>`), `title`, `artist`, `album`, `duration` (seconds),
`audio_url`, `cover_url` (or null), `added_at`, `origin_url`, `source`,
`lyrics` (plain text or `""`), `synced_lyrics` (lrc text or `""`).

`GET /api/status` answers:

```json
{"version": "1.1.2", "max_workers": 3,
 "disk": {"total_bytes": 0, "free_bytes": 0, "used_bytes": 0, "music_audio_bytes": 0},
 "queue": {"queued": 0, "downloading": 0, "done": 0, "failed": 0}}
```

**one wrinkle, documented so a new client author doesn't trip on it:**
the service answers search errors as `{error: ...}` in the body, and
the client has to inspect the body — the status code alone won't tell
you. that is the current behaviour and it stays; check the body.

**url handling:** the pasted url's host is the authority on source — a
suno/soundcloud/youtube url is never processed as whatever the ui
dropdown happened to hold. supported inputs: bare suno clip id,
`suno.com/song/<id>`, `suno.com/playlist/<id>`, `suno.com/album/<id>`,
youtube video/playlist, soundcloud track/set.

## running a second instance

a second instance is "build the /add page (or the player) with
`add_service_url=https://their-service`". the service url is baked in
at build time from that variable — one build, one service. the new
instance needs its own passcode (see `setup-secrets.py`), its own
youtube cookies, and its own cors allowlist entry for the client's
origin. a setting that lets one /add page drive many services is
deferred until someone actually needs it.

## privacy — say it plainly

`/api/library.json` is public by design, and the mp3s are served by
caddy's file server with no auth. anyone who knows the service's url
can list the library and fetch any track. on a lan that audience is
the office, not the internet — but the choice still stands: if the
downloads must be private, serve the audio through the service behind
the session cookie (or caddy basic auth) instead of the open file
server. that is a real change, not a default.

the passcode keeps strangers from queueing downloads on your box. it
does not give per-user accounts, it does not hide the library, and
anyone holding it can make the box download arbitrary urls. that is
the right weight for a single-operator tool run by a program's staff —
it is not a multi-user service.

## what v1.0.0 does not have (yet)

- **bulk export.** today the only way to get files off the box is one
  mp3 at a time through the file server. staff filling a dozen mp3
  players need a "download everything as a .zip" — coming next.
- **cookie health check.** a "test youtube" button that reports whether
  the cookies are still valid, instead of guessing. coming next.
- **spotify.** a metadata-match download (spotify metadata, audio from
  youtube) — later, and only the metadata-match route. there is no way
  to download spotify's files.

## moving the service

the state to carry is four files: `queue.json` + `library.json` +
`cookies.txt` + `.env`. copy those four and no job or download is
lost. the mp3s themselves move with the audio dir (or stay put behind
the same audio host).

## fragility worth knowing

- the suno no-credit route depends on suno not closing its rights
  endpoint or changing the encryption. it works today; it is not a
  contract with suno.
- youtube downloads depend on the operator's cookies and on `yt-dlp`
  being current. youtube changes break old versions.
- soundcloud, lrclib, and musicbrainz are third-party services with
  their own rate limits and outages; the service handles 429s and
  retries, but a bad day upstream looks like "the tool is broken" to
  a non-technical operator.
- none of this is a reason not to use it. it is a reason to keep the
  service small enough that one person can understand it: one file,
  stdlib http, json state.
