# tunes-add

the retention pond: a small music download/tag service with a
deliberately unglamorous job and, unfortunately for everyone involved,
opinions about metadata. paste a youtube, soundcloud, or suno
link (or search youtube and soundcloud), and it downloads the audio,
tags it properly, fetches lyrics and cover art, and drops a finished mp3
in a folder. one file, no database, no accounts — one shared passcode
per instance, operated by staff, not by end users. a pond, technically.
things go in, tagged mp3s come out, and occasionally youtube stands on
the bank throwing 403s at the water.

this is v1.5.4. it descends from tunes-add 1.1.2, the service that powers
the `/add` page of the tunes player — it started as a verbatim copy
of that live service, plus the packaging (requirements, systemd unit,
caddy snippet) it never had, and has grown additively since (delete,
cancel, download history, the download ledger, and batch enqueue
below). evolution, if evolution were mostly remembering what you deleted
so a playlist cannot resurrect it out of spite.

## what the operator does

the human part, mercifully short. the machine does the fetching,
tagging, and brooding over fingerprints; the operator points at songs.

1. open the client, log in once with the passcode. it stays logged in on
   that device for 30 days.
2. type an artist/song, or paste a youtube / soundcloud / suno link.
   tap queue. repeat — you can select several search results and queue
   them all at once.
3. watch the queue. failed jobs show an error and a retry button,
   because failure without a button is just news.
4. when the downloads are done, the files are in the media folder as
   tagged mp3s with cover art: `artist - title [id].mp3`. copy them
   onto the mp3 players (usb / drag-and-drop).

two things worth knowing: a playlist queues at most 200 new tracks
per submit — submit the same playlist again to get the next batch —
and deleting a track sticks: resubmitting a playlist it came from
skips it (the client flags skipped tracks) instead of quietly
downloading it again. bringing a deleted track back is a deliberate
click on that track, never a side effect of a playlist.

that is the whole job. the rest of this readme is what keeps the tool
alive underneath you — the plumbing, the tombstones, and the several
ways the internet can decide today is not a downloading day.

## what the host needs

a pond needs a bank to sit in. specifically:

- a machine that is on when downloading: a cheap vps, an old laptop, a
  mini-pc in the office. not a phone. the phone has suffered enough and
  cannot export the cookies anyway (see below).
- disk: mp3s at 192k run ~4–8 mb per track, so ~5 gb per 1,000 tracks,
  plus headroom. the client shows free disk on the page — watch it.
  a full pond is just a very confident error message.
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
the one proven on the live box. bare metal: no container, no orchestration,
just a machine and the consequences of our choices.

```sh
git clone https://github.com/ozmos343/retention-pond.git
cd retention-pond
python3.12 -m venv venv
venv/bin/pip install -r requirements.txt
```

then the secrets — never edit them by hand, the script has the one job
and it is proud of it:

```sh
python3 setup-secrets.py
# type a passcode twice; paste the printed lines into a file called `.env`
```

then your youtube cookies, exported from desktop chrome as
netscape-format `cookies.txt`, placed next to `app.py` with tight
permissions (`chmod 600 cookies.txt`). the `.env` file wants the same
(`chmod 600 .env`). cookies: the least dignified credential format ever
to become load-bearing infrastructure.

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
the defaults reproduce oz's instance exactly, la.playa-isms and all):

- `CORS_ORIGINS` — comma-separated origins allowed to call the api.
  an entry supports a `*` glob for one dns-label segment
  (`https://player-*.vercel.app` covers every player preview deploy).
  default: `https://tunes.casuconsulto.click`,
  `https://audio.casuconsulto.click`,
  `https://player-phi-ochre.vercel.app`, `https://player-*.vercel.app`.
  **your client's origin must be in this list or the browser will
  refuse the calls** — that is the most common "it doesn't work"
  after a fresh install. it is not broken, it is just refusing to talk
  to strangers, which is more than can be said for most software.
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
  for anything public; never expose the port directly. localhost is
  the pond's fence; caddy is the gate with a name on it.

## the operator's checklist (the honest part)

none of this is hard, but it is *someone's* job — the tool does not run
itself, despite having strong main-character energy in this readme:

- **the host has to be on.** no host, no downloads. profound, and yet
  somehow the first thing to check every single time.
- **the disk has to have room.** check the disk meter on the client page.
- **the youtube cookies expire every few months** and must be
  re-exported from a desktop chrome. when youtube downloads start
  failing, stale cookies are the first thing to check. they always
  expire at the least convenient moment; that is their one talent.
- **`yt-dlp` needs updating when youtube changes** — a
  `venv/bin/pip install -U yt-dlp yt-dlp-ejs` + restart, or a fresh
  image pull once docker ships. youtube breaks old versions
  regularly; check for a new release roughly monthly and whenever
  youtube downloads start failing, and bump the pins in
  `requirements.txt` to match the venv. the box also needs a js
  runtime (`node` on PATH) for yt-dlp's n-challenge solving.
- **youtube can wall the box** (player-API 403 for every client,
  cookies or not — Dec 11, 2026: a 323-job batch all failed
  "requested format is not available" because only storyboards were
  offered). yt-dlp warnings naming the cause are logged to the
  journal and appended to the job error. after 5 consecutive
  wall-signature failures the service pauses youtube jobs (30m,
  doubling to 4h; `youtube_wall` in `/api/status`), then lets one
  probe job through. queued jobs stay queued; other sources keep
  flowing. if the wall persists, the remaining levers are operator
  calls: fresh cookies, a po-token provider, a different egress ip,
  or simply waiting it out — do not bulk-resubmit against it. arguing
  with a wall by throwing the same playlist at it louder is not a lever,
  it is a hobby.
- **po-token provider (ec2, Dec 12, 2026).** bgutil-ytdlp-pot-provider
  2.0.2 server + plugin (same version, pinned): server cloned at
  `/home/ubuntu/bgutil-pot-provider`, systemd `bgutil-pot.service`
  bound `127.0.0.1:4416` only (unauthenticated — never expose it),
  plugin pip-installed into the service venv, auto-discovered by
  yt-dlp at the default base_url, no extractor args needed. verdict
  on this egress: tokens mint (gvs + subs lines in `-v` output) and
  the wall does not care — player-API 403 + storyboard-only across
  web/mweb/tv/web_safari, one-shot probe job wall-requeued. provider
  left running (localhost, harmless; it may help other clients or a
  future wall shape), master stays out of youtube rotation via
  `POND_ZERO_SOURCES` until a probe says otherwise. update provider
  and plugin together; mismatched versions are the classic breakage.
- **restart the service after config changes** (`.env`, `cookies.txt`).
- **the passcode is shared.** anyone holding it can make the box
  download arbitrary urls and write files. keep it with staff only.
  shared passcode, shared consequences.

## the api contract (frozen — v1.0.0)

the api below is the promise. it does not change in this extraction,
and anything new later is additive: new endpoints or new fields, never
a breaking change to an existing one. frozen does not mean small,
apparently. it means the pond may grow new ripples but may not move
the bank out from under a client.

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
| `POST /api/enqueue` | passcode session | one job (`{source, id, title, url}`, plus optional `explicit: true` — see the ledger below), a playlist/set/album expansion (`{playlist_url}`), or a batch of known entries (`{source, entries: [{id, title, url}]}` — see batch enqueue below); dedup by origin id; returns `{queued, skipped, truncated, skipped_present, skipped_deleted}` for a playlist or batch, or the same fields plus `status: "queued"\|"already"\|"deleted"` for a single track |
| `POST /api/retry` | passcode session | re-queues a failed job by `job_id` (only failed jobs) |
| `POST /api/delete` | passcode session | deletes a finished download by library `id` (`{id: "yt:…"}`); removes the entry from `library.json`, its mp3 + cover jpg from disk, and its download-history rows, and tombstones it in the ledger; returns `{ok, id, deleted, history_purged, queue_purged}`; 404 when the id is not in the library |
| `POST /api/tags` | passcode session | manual id3 editor (1.5.0): single `{id, artist?, title?, album?, year?, track_number?, lyrics?}` → `{ok, entry}`, or bulk `{ids, set:{artist?, album?}}` (ids cap 500) → per-id `{results:[{id, ok, entry?\|error?}]}`, partial success, each track atomic; downloaded tracks only, seed/unknown 404 like delete |
| `POST /api/retag` | passcode session | manual correction re-trigger (1.5.0): `{ids:[…]}` or `{all:true}`, optional `force`/`dry_run`; async → `{job_id, queued}`, progress at `GET /api/retag/<job_id>` |
| `GET /api/retag/<job_id>` | passcode session | `{state, done, total, changed, skipped_manual, errors, …}` plus per-track audit results |
| `POST /api/cancel` | passcode session | cancels a job by `job_id`; queued/failed jobs are removed at once, downloading/tagging jobs are flagged and the worker abandons them (job removed, partial file deleted); done jobs get 400 |

job lifecycle: `queued → downloading → tagging → done | failed`.
3 workers (delegate-zero, below), 5s cooldown per worker after
each job; wall failures requeue without consuming attempts,
ordinary failures requeue until attempt 3 (1.4.0). three workers, five
seconds of staring into the middle distance between jobs. pacing is a
feature; stampedes are how you get walled.

a cancelled job leaves the queue entirely — no ghost, no partial file,
no encore: a queued or failed job is
removed by the cancel call itself; a downloading or tagging job is
flagged `cancelled` and the worker drops it at the next phase check
(start, post-download, pre-tagging, pre-library-write), deleting any
partial mp3/jpg. a cancelled job never resumes and never leaves a
partial file. delete is library-only: only entries in `library.json`
can be deleted, which is also what keeps the seed tracks out of
reach — they are never in the library.

**download history.** done jobs do not sit in the active queue
forever, taking up a chair and telling war stories. on every
`GET /api/queue` read, done jobs whose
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

**the download ledger (1.2.0).** the pond remembers, on purpose.
`ledger.json`, next to
`library.json` / `history.json`, records every track the service has
ever successfully downloaded — one entry per track:
`{id, source, origin_id, title, artist, origin_url, downloaded_at,
deleted_at, state: "present"|"deleted", inferred}`. it exists so a
deliberate delete sticks: before the ledger, deleting a track erased
every trace of it, and resubmitting a playlist it came from silently
redownloaded it. now `POST /api/delete` also purges the track's
history rows (and any done queue rows, which would otherwise sweep
into history within the hour and resurrect the row) and leaves a
tombstone (`state: "deleted"`, `deleted_at` set). bulk submissions
skip tombstoned tracks and report them; bringing one back takes an
explicit single-track submission (below), and the tombstone flips
back to present only when that redownload **completes** — a failed or
cancelled attempt leaves it standing. failed downloads are never
ledgered as handled: they stay retryable exactly as before.

on first startup with no `ledger.json`, the ledger is backfilled from
the library + history — archaeology, but for mp3s. the inference, stated plainly: a track
in the library is present (`downloaded_at` = its `added_at`); a done
job (in history, or still in the queue awaiting the sweep) whose
track is **not** in the library was downloaded and is no longer
here, so it is inferred deleted — the real deletion time is
unknowable after the fact, so `deleted_at` is the backfill moment
and `inferred: true` says so. failed jobs prove nothing and are
never backfilled. backfill only adds missing entries and never
modifies an existing one, so it is idempotent and a tombstone cannot
resurrect on restart. if ledger and library ever disagree (crash
mid-delete, hand-edited files), enqueue resolves it by precedence —
library presence wins over a tombstone — and the next delete or
completed download rewrites the entry. delete stays library-only: a
track that exists only in the ledger/history (already deleted) gets
the same 404 as a seed track.

**playlist paging (1.2.0).** playlists are long and caps are rude, so
the 200-track cap on a playlist/set/
album expansion is a per-submission batch of **newly queued** tracks,
not a slice of the playlist. every expanded entry is classified
first — already present (library or suno seed), already queued,
ledger-deleted — and only queueable tracks count against the 200.
the response gains three fields (additive; `queued` / `skipped` keep
their meaning, and truncated tracks are not counted in `skipped`):

- `truncated` — queueable tracks left over past the batch.
  resubmitting the same playlist pages through it: the first batch
  is now present/queued, so the next submit queues the next 200.
- `skipped_present` — unique tracks already here (library or seed).
  already-queued tracks count in `skipped` only.
- `skipped_deleted` — unique tombstoned tracks, as
  `{id, title, source, origin_url}` where `id` is the **origin id**,
  exactly what an explicit redownload submission sends back. the ui
  flags these with a click-to-redownload affordance.

classification covers the whole expansion, not just the first batch —
the whole playlist gets read its rights, even the part past the cap:
so `skipped_present` / `skipped_deleted` describe the entire playlist
even when the cap fills early. duplicates within one submission
classify once; extra copies count in `skipped`.

**which submissions filter, which bypass.** intent matters here, which
is more than most apis can say. every enqueue path
filters tombstoned tracks by default. the one bypass is
`explicit: true` on a **single-track** submission — "this one track,
deliberately": the ui sends it for a single search-result queue
click and for the redownload button on a skipped-deleted flag, and
does not send it for multi-select batches (one `{source, id}` call
per track, indistinguishable server-side from a single click — the
flag is the distinction) or playlist urls. the server honours the
flag only when the submission expands to exactly one entry, so
sending it with a pasted song link is safe: a one-track expansion
counts as deliberate, a real playlist stays filtered. a single-track
submission that queues nothing answers `status: "deleted"` when the
track was tombstone-skipped (with the track in `skipped_deleted`),
and the pre-existing `status: "already"` otherwise. `POST /api/retry`
is untouched: retrying a failed job is a deliberate per-job action,
and failed downloads are not in the ledger.

**batch enqueue (1.3.0).** for callers who did their homework. a caller
that already knows the tracks
— id, title, url per entry, e.g. an artist catalog enumerated
client-side — submits them directly instead of a `playlist_url`:

```json
POST /api/enqueue
{"source": "youtube",
 "entries": [{"id": "dQw4w9WgXcQ", "title": "…",
              "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}]}
→ 200 {"queued": 1, "skipped": 0, "truncated": 0,
       "skipped_present": 0, "skipped_deleted": []}
```

there is **no lookup at enqueue time** for this shape — no asking the
internet questions whose answers are already in the request, no
yt-dlp `--flat-playlist`, no suno api call. that is the point:
submitting known tracks as individual `playlist_url`s cost ~20s of
lookup each to relearn id/title the caller already had, and after
~76 of them youtube rate-limited the box's lookups (502s) with
hundreds of tracks still unqueued. per-track lookup still happens,
in the download workers, where the 3-worker pool + cooldown pace
it. classification is exactly the playlist path's: present /
already-queued / ledger-deleted filter before the 200 batch cap,
skipped tracks never consume batch slots, `truncated` counts the
queueable remainder, and resubmitting the same batch pages through
it. failed jobs are neither active nor ledgered, so a failed track
in the batch re-queues on resubmit. the response is the counts
shape only — no `status` field, same as a playlist.

the contract, precisely (precision is the whole point of this section,
the jokes are just here to keep it company): `source` is required and must be
`youtube`, `soundcloud`, or `suno` (one source per batch; unlike
the single-track path there is no url to infer it from and no
silent youtube default). `entries` is a non-empty list, at most
5000 entries (classification runs over the whole list). each entry
needs a non-empty string `id`; `title`, `url`, and `album` are
optional strings — `url` defaults per source from the id
(`youtube.com/watch?v=<id>`, `suno.com/song/<id>`,
`soundcloud.com/<id>`), `album` stamps the job's album like a
playlist/album expansion does. extra keys on an entry are ignored.
duplicates within the batch classify once; extra copies count in
`skipped`. `explicit` is **ignored** for the entries shape: a batch
is bulk by construction, even a one-entry batch, and never
bypasses tombstones — bringing a deleted track back stays an
explicit single-track submission. combining `entries` with
`playlist_url` or `id` is ambiguous and rejected. any malformed
batch answers `400 {"error": …}` and queues nothing. auth is the
same as every enqueue path (passcode session or machine bearer).

**tagging correction (1.5.0).** in which the pond learns that
`song - artist` exists. artist/title used to come from a
heuristic title split that assumed `artist - title` — wrong on
`song - artist` titles, which swapped every track of one catalog,
and the uploader fallback filed hundreds of tracks under channel
names (`itsRucka`, `kevingatesTV`). now a correction pass runs
**once, immediately after download** in the tagging stage
(master-side, including delegate-delivered artifacts at
registration), and after that **only when manually triggered**
via `POST /api/retag` — there is no periodic retag, ever.
precedence, per field:

1. **manual** — fields oz edited via `POST /api/tags`
   (`manual_fields` on the entry); automation never overwrites
   them unless a retag sends `force: true`.
2. **supplied** — authoritative metadata from the submission:
   batch entries and single enqueue accept optional `artist`
   (string, per entry; `album` already existed). locks, precisely:
   supplied artist locks artist, supplied album locks album, batch
   title locks title identity (deterministic cleanup only — affix
   and suffix stripping, e.g. `~ Rucka Rucka Ali`). a single-track
   title is a search-result hint, not a lock. oz-approved catalog
   entry lists shipped as `catalog_artists.json` count as supplied
   by origin id, so jobs enqueued before the artist field existed
   still land correctly. supplied metadata persists on the job and
   rides the delegate claim additively (old delegates ignore it;
   master registration enforces it either way).
3. **acoustid fingerprint** — `fpcalc` (chromaprint) on the mp3 →
   acoustid lookup. score ≥ 0.7 fills/canonicalizes, ≥ 0.85 may
   replace a differing artist/title. needs `ACOUSTID_KEY` in `.env`
   and `fpcalc` on the host; without either the step is
   disabled-but-wired and falls through.
4. **musicbrainz text search** — artist+title+duration, quoted
   phrases. the query uses the authoritative names (manual >
   supplied/catalog lock, unlocked side affix-stripped against
   them) — searching the pre-lock channel name/suffixed title
   missed and cached negatives under the wrong key, landing
   tracks album-empty until manual retag (fixed 1.5.1). the
   swapped dash orientation is a fallback only when the artist
   is not authoritative (a strong swapped match is the unswap
   evidence). score ≥ 75 fills album/date/ids, ≥ 85
   may replace title, ≥ 90 required to unswap/replace artist;
   duration must agree within max(15s, 12%) when both known.
   **cover guard:** a `(cover)` marker blocks text search from
   confirming the named original artist — it would, authoritatively
   and wrongly (`Cee lo - fuck you (cover)` is a gmcfosho track);
   fingerprint may identify the actual performer, but a fingerprint
   hit naming the original artist on a cover-marked track is
   rejected as suspect.
5. **heuristic split** — direction-aware now: when one side of
   `x - y` names the uploader (or its canonical alias) that side
   is the artist; trailing `~ artist` stripped; numeric left side
   is not an artist.
6. **uploader fallback** — canonicalized through the alias map
   (`itsRucka` → `Rucka Rucka Ali`, `kevingatesTV` → `Kevin Gates`).

below threshold the best existing tags stay and the entry is
flagged `tag_review` with a reason — never silently mistagged.
uncertainty gets a label, not a fake moustache and a confident stride.
every entry carries the audit trail: `tag_source`,
`tag_confidence`, `tag_review`, `mb_recording_id`, `acoustid_id`,
`supplied_artist`, `manual_fields`, `year`, `track_number`.
musicbrainz is paced 1 req/s with a proper user-agent; lookups are
cached persistently in `tag-cache.json` (positive forever,
negative 7 days) keyed by normalized artist/title/duration and by
fingerprint hash. timeouts are bounded (mb 8s, acoustid 10s,
fpcalc 30s) and correction failure never fails a download — at
drain pace (~40s/track) inline correction does not stall anything.
honest limit, stated before anyone files it as a bug: musicbrainz/acoustid coverage is thin for
parody/nerdcore; no match is expected there and falls through to
supplied/heuristic, which is why supplied artist exists. cover art
archive fetch is not in 1.5.0 (thumbnail covers as before).

**manual tag editor (1.5.0).** when the human knows better, which is
often and occasionally even true. `POST /api/tags`, auth identical to
delete (session cookie or machine bearer), downloaded tracks only
(seed/unknown 404). single: `{id, artist?, title?, album?, year?,
track_number?, lyrics?}` → `200 {ok: true, entry}`. bulk:
`{ids: [...], set: {artist?, album?}}` → `200 {results: [{id, ok,
entry?|error?}]}`, partial success allowed, ids capped at 500,
duplicates deduped. each track is atomic: id3 written to a temp
copy, read-back verified, replaced, then the library entry
updated — any failure leaves file and entry unchanged. validation:
unknown fields rejected; strings trimmed, max 300 (lyrics 200000);
empty string clears album/lyrics, artist/title must stay
non-empty; `year` int or `yyyy` string normalized to int,
`''`/null clears; `track_number` int 1–999, `''`/null clears;
bools rejected. edits record `tag_source: "manual"`, `edited_at`,
and per-field `manual_fields`. cover replace is not in v1.

**manual retag (1.5.0).** the big red button, except it is neither red
nor automatic. `POST /api/retag` with `{ids: [...]}`
(one track or a selection, cap 5000) or `{all: true}` (library
snapshot at trigger). `force: true` overwrites manual/supplied
locks too (default false — locks hold). `dry_run: true` computes
proposals and writes no tags (the backfill report path; lookup
cache may populate). async: returns `{job_id, queued}` at once;
`GET /api/retag/<job_id>` → `{state, done, total, changed,
skipped_manual, errors, flagged_review, categories, results}` —
per-track results carry category (`supplied-catalog`, `alias`,
`unswap`, `fingerprint`, `text-match`, `heuristic`,
`flagged-review`, `manual-excluded`, `unchanged`), proposed
changes, blocked manual fields, tag source/confidence, and
id3-vs-library divergences, so an all-library run is auditable.
one retag at a time (409 while running); jobs persist in
`retag-jobs.json` (last 20) and a restart mid-retag reports
`interrupted` rather than resuming itself — manual means manual.
the existing-library backfill is exactly this: a manual
`{all: true, dry_run: true}` run, reviewed, then applied by a
second manual trigger. in-flight drain tracks land with the new
correction already applied; a backfill apply catches any that
landed before it.

**delegates (1.4.0).** one pond, several buckets. the pond can hand
download jobs to delegate
processes on other machines — other egresses — while queue, library
and ledger stay authoritative here. why: youtube walled this box's
ip at the player api on dec 11, 2026 (403 on the innertube player
endpoint, storyboard-only formats, cookie-independent) while the
same tracks extracted cleanly from other egresses. egress reputation
per source is the scarce resource; delegates turn a wall into
routing. a pond with zero delegates behaves as before, except the
master's own workers are now delegate-zero through the same claim
path (same leases, pacing and wall table — see below). spec:
`delegate-vs-p2p-sketch.md` §3 in the specs repo. the delegate
program lives in `delegate/` in this repo; `delegate/README.md` is
the install/run guide for a fresh box.

operator endpoints (passcode session or machine bearer):

| method + path | what it does |
|---|---|
| `POST /api/delegates` `{name, sources?, concurrency?}` | create a delegate; `201 {delegate_id, token}` — token shown once, only its sha256 hash is stored |
| `GET /api/delegates` | list delegates (never token hashes) |
| `PATCH /api/delegates/{id}` `{concurrency}` | adjust concurrency ceiling 1–8 without revoke+recreate (1.5.4); unknown 404, delegate-zero 400, revoked 409. a grant above the default 2 raises that delegate's per-source cap to the grant; hello still narrows never widens, so delegate env must match a raise. lowering applies next claim |
| `DELETE /api/delegates/{id}` | revoke: new claims/hello/heartbeat get 401, existing leases may still complete/fail or expire; delegate-zero cannot be revoked |

delegate endpoints (`Authorization: Bearer <token>`, scoped to
exactly these — a delegate token presented to enqueue, delete,
library, status, or anything else gets 401, test-asserted):

| method + path | what it does |
|---|---|
| `POST /api/delegate/hello` `{version, sources, concurrency, hostname}` | announce; below the protocol floor (`min_delegate_version` in the reply) gets 426 with an explanation. hello narrows, never widens, operator-granted sources; concurrency is the lower of operator cap and self-cap |
| `POST /api/delegate/heartbeat` `{load, disk_free_bytes, wall}` | every 30s; wall is per-source `{state, streak, cooldown_until}` as the delegate sees it |
| `POST /api/delegate/claim` `{max_jobs}` | claim queued jobs under 600s leases: `{leases: [{job_id, lease_id, expires_at, source, origin_id, title, url, album, attempt}]}` |
| `POST /api/delegate/lease/renew` `{lease_id}` | extend a held lease by 600s |
| `PUT /api/delegate/jobs/{job_id}/artifact` | upload the finished mp3: headers `X-Lease-Id`, `X-Artifact-Sha256`; single PUT, 50mb cap enforced while streaming |
| `POST /api/delegate/jobs/{job_id}/complete` `{lease_id, sha256, metadata, cover}` | atomic registration (below); cover is `{sha256, bytes_base64}` jpeg or null |
| `POST /api/delegate/jobs/{job_id}/fail` `{lease_id, error, wall_signature}` | report failure; returns `{disposition: "requeued"\|"failed"}` |

semantics, precisely — this is the part where distributed systems
usually start lying, so it is written down:

- **leases.** a claim is a lease, not a marriage. claiming moves a job
  to `downloading` and stamps
  `{delegate_id, lease_id, lease_expires_at}`. renew at half-life;
  expiry returns the job to `queued` with attempt count unchanged
  (the job didn't fail, the delegate vanished). a delegate silent
  for 120s is `online: false` in status; leases expire on their own
  schedule regardless.
- **artifact return.** uploads stage outside the audio dir
  (`staged/`), sha256 verified against the header, ffprobe-verified
  (decodable audio, duration sane; metadata duration must agree
  within ±10% at complete). verification failure is 422 and the job
  stays leased. upload is idempotent per (job, sha256); different
  bytes under a live lease overwrite the staged file, `complete`
  pins the sha that counts. no resumable chunking in v1 — retry the
  whole PUT. the library filename is derived master-side from
  validated metadata, never from delegate-supplied paths.
- **complete is atomic and idempotent.** finishing twice is the same as
  finishing once, as it should be. under the state lock:
  staged file moves into the audio dir, library entry appends,
  ledger flips/creates present, job goes `done`. a retry acks
  `done` again; a second delegate completing the same job gets
  `already_done` and its bytes are discarded. **tombstone race:** a
  ledger tombstone newer than the claim wins — staged file
  discarded, job `done` with `discarded: "tombstoned"`, delegate
  acked 200. a tombstone older than the claim (explicit redownload)
  registers normally.
- **failure semantics.** wall failure (master re-derives the youtube
  wall signature from the error text rather than trusting the flag
  alone): job requeues immediately, attempt count unchanged,
  delegate-source streak increments. ordinary failure: attempt
  increments, requeues until attempt 3, then `failed` — retryable
  from the ui, and failed downloads still retry on resubmit.
- **wall state + routing.** per delegate per source:
  `{state: healthy|suspect|walled|cooldown, streak,
  cooldown_until, last_success_at}`. 5 consecutive wall failures
  pause that source for that delegate 30m, doubling to 4h, one
  half-open probe, success resets — the 1.3.1 breaker, generalized.
  the master never offers a source a delegate is walled/cooldown
  on (except the probe); suspect delegates (streak 1–4) still get
  work, but a delegate that just wall-failed a job cannot re-claim
  that same job for 15m (1.4.1 wall re-claim exclusion — otherwise
  a lone suspect delegate tight-loops one requeued job after each
  pacing cooldown until its breaker trips). another delegate may
  claim the job immediately; if the failure trips the breaker the
  exclusion extends to the pause end and the half-open probe may
  claim the job again; the exclusion always expires, so a lone
  delegate is never starved. master-observed outcomes win over
  heartbeat-reported state, except a delegate reporting itself
  walled is honoured. pacing:
  at most 2 concurrent jobs per delegate per source by default,
  5s + jitter cooldown after each job before that delegate claims
  that source again — fresh ips drain bulk catalogs over hours,
  not minutes, on purpose. deviation (1.5.4, oz dec 12 2026): an
  explicit operator concurrency grant above 2 (create or PATCH)
  raises that external delegate's per-source cap to the grant, so
  a youtube-only drain can actually use concurrency 3; default
  delegates and delegate-zero stay at 2/source, cooldown unchanged.
  the grant is an operator decision about a proven egress, not a
  new default. delegate-zero gets no claim priority; caps bound
  everyone. operator lever: `POND_ZERO_SOURCES=soundcloud,suno` in
  `.env` takes the master's own workers out of rotation for a
  source entirely (e.g. while its egress is known-walled — a
  restart resets the in-memory breaker, so without this the master
  re-probes a known wall with real jobs after every deploy).
  external delegates' wall state persists in
  `delegates.json`; delegate-zero's youtube breaker stays in-memory
  as in 1.3.1 (a restart resets it; `youtube_wall` in status is
  that same fact). to test whether a walled master egress has
  recovered without lifting the restriction (which would let zero
  claim up to 2 youtube jobs at once): `POND_ZERO_YOUTUBE_PROBE=1`
  grants delegate-zero exactly one youtube claim at startup, past
  `POND_ZERO_SOURCES`; the grant is consumed atomically on that
  claim (breaker/exclusion/pacing still gate it, and a gated probe
  stays unspent), then the restriction is restored in-process.
  `youtube_probe: available|consumed|off` in `/api/status` shows
  the state. remove the env var and restart after the probe so a
  future restart doesn't re-grant it. the probe answers "is the
  wall still up", nothing more — whether master rejoins a drain
  is a separate operator decision.
- **status.** the roll call. `GET /api/status` gains `delegates: [{delegate_id,
  name, online, sources, active_leases, is_zero, revoked, wall}]`
  (additive). the /add ui renders one phone-first line per delegate
  under the disk meter.

a library entry — the pond's permanent record of a track: `id`
(`yt:<video-id>` / `sc:<track-id>` /
`suno:<clip-id>`), `title`, `artist`, `album`, `duration` (seconds),
`audio_url`, `cover_url` (or null), `added_at`, `origin_url`, `source`,
`lyrics` (plain text or `""`), `synced_lyrics` (lrc text or `""`).

`GET /api/status` answers:

```json
{"version": "1.5.4", "max_workers": 3,
 "disk": {"total_bytes": 0, "free_bytes": 0, "used_bytes": 0, "music_audio_bytes": 0},
 "queue": {"queued": 0, "downloading": 0, "done": 0, "failed": 0},
 "youtube_wall": {"open": false, "cooldown_until": null, "wall_streak": 0},
 "youtube_probe": "off",
 "delegates": [{"delegate_id": "dlg_zero", "name": "master", "online": true,
                "sources": ["youtube", "soundcloud", "suno"],
                "active_leases": 0, "is_zero": true, "revoked": false,
                "wall": {"youtube": {"state": "healthy", "streak": 0,
                                     "cooldown_until": null}}}]}}
```

**one wrinkle, documented so a new client author doesn't trip on it**
(the wrinkle stays; the tripping is optional):
the service answers search errors as `{error: ...}` in the body, and
the client has to inspect the body — the status code alone won't tell
you. that is the current behaviour and it stays; check the body.

**url handling:** the pasted url's host is the authority on source,
not the dropdown, not the vibes — a
suno/soundcloud/youtube url is never processed as whatever the ui
dropdown happened to hold. supported inputs: bare suno clip id,
`suno.com/song/<id>`, `suno.com/playlist/<id>`, `suno.com/album/<id>`,
youtube video/playlist, soundcloud track/set.

## running a second instance

a second instance is not a settings toggle, it is a second pond:
"build the /add page (or the player) with
`add_service_url=https://their-service`". the service url is baked in
at build time from that variable — one build, one service. the new
instance needs its own passcode (see `setup-secrets.py`), its own
youtube cookies, and its own cors allowlist entry for the client's
origin. a setting that lets one /add page drive many services is
deferred until someone actually needs it.

## privacy — say it plainly

no euphemisms in this section. `/api/library.json` is public by
design, and the mp3s are served by
caddy's file server with no auth. anyone who knows the service's url
can list the library and fetch any track. on a lan that audience is
the office, not the internet — but the choice still stands: if the
downloads must be private, serve the audio through the service behind
the session cookie (or caddy basic auth) instead of the open file
server. that is a real change, not a default.

the passcode keeps strangers from queueing downloads on your box. that
is its whole career. it
does not give per-user accounts, it does not hide the library, and
anyone holding it can make the box download arbitrary urls. that is
the right weight for a single-operator tool run by a program's staff —
it is not a multi-user service.

## what v1.0.0 does not have (yet)

the honest absences, before anyone goes looking for a button that
does not exist:

- **bulk export.** today the only way to get files off the box is one
  mp3 at a time through the file server. staff filling a dozen mp3
  players need a "download everything as a .zip" — coming next.
- **cookie health check.** a "test youtube" button that reports whether
  the cookies are still valid, instead of guessing. coming next.
- **spotify.** a metadata-match download (spotify metadata, audio from
  youtube) — later, and only the metadata-match route. there is no way
  to download spotify's files, and this readme will not be pretending
  otherwise for dramatic effect.

## moving the service

moving house, pond edition. the state to carry is six files: `queue.json` + `library.json` +
`history.json` + `ledger.json` + `cookies.txt` + `.env`. copy those
and no job, download, or deletion is lost — leave `ledger.json`
behind and deliberately deleted tracks will redownload on the next
playlist resubmit (the backfill can only infer deletions it can
still see evidence of). the mp3s themselves move with the audio dir
(or stay put behind the same audio host).

## fragility worth knowing

- the suno no-credit route depends on suno not closing its rights
  endpoint or changing the encryption. it works today; it is not a
  contract with suno. it is a door that happens to be unlocked, not a
  door with our name on it.
- youtube downloads depend on the operator's cookies and on `yt-dlp`
  being current. youtube changes break old versions.
- soundcloud, lrclib, and musicbrainz are third-party services with
  their own rate limits and outages; the service handles 429s and
  retries, but a bad day upstream looks like "the tool is broken" to
  a non-technical operator.
- none of this is a reason not to use it. fragility documented is
  fragility you can plan around; fragility discovered at 2am is just
  theatre. it is a reason to keep the
  service small enough that one person can understand it: one file,
  stdlib http, json state.
