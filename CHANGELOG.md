# changelog

## 1.5.4 — 2026-12-12

operator concurrency grant (delegate 1.3.0). oz decision dec 12:
vm egress survived ~190 tracks unwalled and vm-replacement churn
is the drain bottleneck, so raise vm delegate 1 -> 3.

- `PATCH /api/delegates/{id}` `{concurrency}` (operator auth,
  int 1-8): adjust ceiling without revoke+recreate. unknown 404,
  delegate-zero 400, revoked 409, bad body 400. hello still
  narrows never widens: delegate env must match a raise; lowering
  applies on next claim.
- per-source cap deviation from spec pacing default: explicit
  operator grant above default 2 raises that external delegate's
  per-source cap to the grant in master `claim_jobs` and delegate
  `source_cap` (otherwise youtube-only drain caps at effective 2).
  default delegates and delegate-zero unchanged at 2/source;
  5s+jitter pacing cooldown unchanged.
- tests: PATCH auth/validation/404/zero/revoked, grant 3 claims
  3 youtube, grant 1 claims 1, default claims 2, patch-raise +
  hello + claim, delegate source_cap grant.

## 1.5.3 — 2026-12-12

one-shot youtube probe for delegate-zero. no protocol change,
delegate floor unchanged.

- `POND_ZERO_YOUTUBE_PROBE=1` grants the master's own workers
  exactly one youtube claim at startup even when youtube is
  excluded by `POND_ZERO_SOURCES` — test whether a walled master
  egress recovered without lifting the restriction (which lets
  zero claim up to 2 youtube concurrently). grant consumed
  atomically under state_lock only on an actual claim;
  breaker/exclusion/pacing still gate it and a gated probe stays
  unspent. after consumption the restriction is restored
  in-process; remove env + restart to prevent re-grant.
  `/api/status` gains additive `youtube_probe:
  available|consumed|off`. arming only when youtube is actually
  excluded from zero sources.
- fix: delegate-zero record creation hardcoded all sources,
  ignoring `POND_ZERO_SOURCES` on first sight (existing-record
  path already applied it; persisted records masked this in
  production).
- tests: exactly-one claim (same poll + later polls), probe off
  = current behavior, breaker gates without consuming.

## 1.5.2 — 2026-12-12

delegate resilience + age-gate classification. drain running
throughout; no protocol change, delegate floor unchanged.

- age-gate is not a wall: "sign in to confirm your age" contains
  the bot-check wall pattern, so age-gated tracks classified
  wall=True, requeued without consuming attempts, and counted
  toward the breaker — a cluster could pause the drain and the
  tracks cycled forever. age-gate patterns now check before
  wall patterns in delegate (1.2.0) and master re-derivation
  alike; age failures are ordinary (attempt cap, then failed,
  resubmit retries if cookies arrive), never breaker/exclusion.
  bot sign-in stays wall. master correction covers old
  delegates reporting wall=True for age-gated tracks.
- delegate death-cause logging: signal names + clean exit
  codes, unhandled-exception traceback + code 1, atexit final
  `exiting: reason=... code=...` line. heartbeat/renew/claim
  loops and delivery wrappers catch unexpected exceptions
  (dns/disk/encoding surprises), log tracebacks, and retry
  with backoff — master-unreachable is a state, not death.
  held-artifact flush behavior unchanged.
- supervision story in delegate/README (systemd template +
  death-cause table) and `delegate/watchdog.sh` reference
  supervisor for no-systemd hosts, generalized from the vm
  instance (which keeps its own watchdog; pid/start contract
  unchanged).
- mutagen-missing log once per run instead of once per track
  (master rewrites id3 at registration; it was spam).
- tests: age-gate both sides master+delegate, delegate-fail
  integration (attempt consumed, no streak/exclusion),
  loop-survival and mutagen-once delegate tests.

## 1.5.1 — 2026-12-11

- album lookup fix: the correction pass queried musicbrainz with
  pre-lock native/heuristic names (`itsRucka`, `~ Rucka Rucka Ali`
  suffixed title) because the text search ran before
  supplied/catalog locks were applied. it missed, cached the
  negative under the wrong key, and drain tracks landed
  album-empty until a manual retag re-queried with corrected
  names. the primary candidate now queries the authoritative
  names (manual > supplied/catalog lock, unlocked side
  affix-stripped against them) and is not gated by the 90 unswap
  threshold; the swapped-orientation fallback remains only when
  the artist is not authoritative. negatives cached under
  pre-lock keys are never queried for locked tracks again — no
  cache purge needed. fingerprint album/date/recording-id no
  longer fill when the fingerprint names a different artist than
  the lock. thresholds, cover guard, precedence, and manual
  protection unchanged.

## 1.5.0 — 2026-12-11

tagging architecture fix (oz-approved Dec 11, 2026): heuristic
title split was swapping `song - artist` tracks and the uploader
fallback filed catalogs under channel names.

- supplied metadata schema: batch entries and single enqueue
  accept optional `artist` (album existed); supplied artist locks
  artist, album locks album, batch title locks title identity
  (cleanup only). persists on the job, rides the delegate claim
  additively — old delegates unaffected, floor stays 1.0.0.
  approved-catalog ground truth (`catalog_artists.json`, gmcfosho
  71 + rucka 327) counts as supplied by origin id.
- correction pass once post-download, master-side on both worker
  paths (delegate registration included), then manual trigger
  only — no periodic retag. precedence manual > supplied/catalog
  > acoustid fingerprint (0.7 fill / 0.85 override) > musicbrainz
  text (75 fill / 85 title / 90 unswap, duration-gated, cover
  guard) > direction-aware heuristic > uploader alias fallback.
  persistent lookup cache, mb paced 1/s, bounded timeouts,
  failure never fails a download, below-threshold flags
  `tag_review` instead of mistagging. entries carry tag audit
  fields (source/confidence/review/mb+acoustid ids).
- `POST /api/tags` manual id3 editor: single + bulk (cap 500),
  atomic per track, downloaded only, `manual_fields` recorded.
- `POST /api/retag` manual re-trigger: ids or all, force/dry_run,
  async job + progress with per-track audit categories. the
  library backfill is a dry-run retag, reviewed before apply.
- delegate 1.1.0 uses lease artist when present (optional update;
  master correction is authoritative for old builds).
- tests: tagging suite 27 (precedence, cover guard, thresholds,
  cache, pacing, atomicity rollback, retag trigger/progress,
  no-periodic assertion, http contract).

## 1.4.1 — 2026-12-12

delegate hardening, from the 1.4.0 audit, before the rucka bulk
drain. no protocol change.

- wall re-claim exclusion: a delegate that just wall-failed a job
  cannot re-claim that same job for 15m (`wall_excluded_*` on the
  job, persisted in queue.json). suspect delegates (streak 1–4)
  still get other work, so a lone suspect delegate no longer
  tight-loops one requeued job after each 5–10s pacing cooldown
  until its breaker trips (observed: one track hit 5x in 56s).
  another delegate may claim the job immediately; a breaker trip
  extends the exclusion to the pause end, and the half-open probe
  after the pause may claim the job again; the exclusion always
  expires, so a lone delegate is never starved.
- external delegate wall persistence across master restart:
  verified in code and now test-asserted (simulated restart:
  streak + open_until survive, no youtube claim during cooldown,
  probe after). the audit's observed streak reset was not a
  persistence bug in this code path — wall state is saved to
  delegates.json on every outcome and reloaded at startup.
- state files (queue/library/history/ledger/delegates) are
  written 0600 via the atomic save path, replacing any looser
  existing mode.
- README version line corrected (was stale at v1.3.1).
- tests: delegates 16 → 21 (exclusion tight-loop / second
  delegate / probe override, restart persistence, 0600 writes).

## 1.4.0 — 2026-12-11

master/delegate (oz-approved Dec 11, 2026, after the 1.3.1 wall:
youtube walled this box's ip while other egresses extracted the
same tracks cleanly — egress reputation per source is the scarce
resource, so downloads now happen in several places while queue,
library and ledger stay authoritative here). spec:
`delegate-vs-p2p-sketch.md` §3 (specs repo). additive only: a pond
with zero delegates behaves as 1.3.1, except failure semantics and
delegate-zero pacing below.

- operator delegate management: `POST /api/delegates` creates a
  delegate and shows its bearer token once (only the sha256 hash is
  stored in `delegates.json`), `GET /api/delegates` lists,
  `DELETE /api/delegates/{id}` revokes. delegate tokens are scoped
  to `/api/delegate/*` (hello, heartbeat, claim, lease renew,
  artifact upload, complete, fail) and get 401 on every other
  surface, public ones included — test-asserted.
- leases: 600s, renewable, expiry requeues with attempt unchanged.
  heartbeat 30s carrying per-source wall state; 120s silence =
  offline in status. hello enforces a protocol version floor (426).
- artifact return: single PUT ≤50mb, cap enforced while streaming,
  sha256 header verified, ffprobe verification (audio stream +
  duration; metadata duration must agree ±10%), staged outside the
  audio dir, idempotent per (job, sha256). complete registers
  atomically under the state lock (file move + library + ledger +
  job done), is idempotent, first complete wins, and a ledger
  tombstone newer than the claim discards the artifact
  (`discarded: "tombstoned"`). cover rides in complete as base64
  jpeg (≤2mb, magic + sha checked). filenames derived master-side.
- failure semantics: wall failures requeue without consuming
  attempts and feed the per-delegate-per-source breaker (5 → pause
  30m doubling to 4h, half-open probe, success resets — the 1.3.1
  breaker generalized; master re-derives the youtube wall
  signature). ordinary failures consume attempts, cap 3, then
  `failed` (ui retry / resubmit unchanged). pacing: 2 concurrent
  per delegate per source + 5s/jitter cooldown after each job.
- delegate-zero: the master's own workers claim through the same
  path with the same caps/pacing/wall table and no priority.
  `POND_ZERO_SOURCES` env restricts which sources zero may claim
  (operator lever for a known-walled master egress).
  external wall state persists in `delegates.json`; zero's youtube
  breaker stays in-memory as in 1.3.1. `youtube_wall` status field
  unchanged; `delegates[]` added to `/api/status`.
- /add ui renders one phone-first line per delegate under the disk
  meter (name, online/offline, per-source wall state in plain
  words, active leases).
- delegate program in `delegate/` (same repo, shared pipeline):
  outbound-only polling, per-source breaker + pacing, lease
  renewal, artifact hold-and-retry across master outages. see
  `delegate/README.md`.
- tests: `tests/test_delegates.py` (16 contract tests: token scope
  rejection, claim/lease/renew/expiry, heartbeat wall routing,
  upload idempotency/sha/oversize/ffprobe rejection, tombstone
  race both directions, wall requeue + breaker, attempt cap,
  pacing caps/cooldown, revocation with in-flight complete,
  delegate-zero path, status shape); ui jsdom 112 → 127 checks;
  existing suites updated for the version string and the
  delegate-zero youtube concurrency cap.

## 1.3.1 — 2026-12-11

youtube-wall hardening. Dec 11 evening, youtube walled the box at
the player-API layer: HTTP 403 on the player API JSON for every
client (tv, tv_downgraded, web_safari, android_vr, visionos), with
or without cookies, so yt-dlp saw only storyboard images and all
323 batch jobs failed "requested format is not available". yt-dlp
and yt-dlp-ejs were already latest stable, node was present, and
the format selector (`bestaudio/best`) was not the problem — but
`--no-warnings` hid the warnings that named the cause, and the
workers hammered the wall at ~13 jobs/min for 25 minutes.

- yt-dlp warnings stay on for downloads and lookups; WARNING/ERROR
  lines are logged to the journal on failure, and the first warning
  is appended to the job error.
- circuit breaker: 5 consecutive wall-signature youtube failures
  (format-not-available / only-images / sign-in-to-confirm /
  player-API 403) pause youtube job claims for 30m, doubling to a
  4h cap; one half-open probe job is let through after each pause;
  success resets. queued jobs stay queued, other sources keep
  flowing. in-memory only — a restart resets it.
- `GET /api/status` gains `youtube_wall: {open, cooldown_until,
  wall_streak}` (additive).
- README: yt-dlp/ejs update cadence and the wall operator notes.
- `tests/test_youtube_wall.py` (6 tests): wall signature, threshold,
  half-open single probe, doubling, reset.

## 1.3.0 — 2026-12-11

batch enqueue of known entries (oz, Dec 11, 2026). submitting a
398-track catalog as individual `playlist_url` calls ran a
yt-dlp `--flat-playlist` lookup server-side per call (~20s each, to
relearn id/title the caller already knew) until youtube
rate-limited the box's lookups and the rest 502'd unqueued. a
caller that already knows the entries now submits them directly
and the service queues with no lookup at enqueue time. additive
only — existing enqueue shapes and response fields unchanged.

- `POST /api/enqueue` accepts `{source, entries: [{id, title,
  url}]}`: a single-source batch of known entries, queued through
  the same `_plan_enqueue` classification as playlist expansion —
  present / already-queued / ledger-deleted filter before the 200
  per-submission cap, skipped tracks never consume batch slots,
  `truncated` counts the queueable remainder, resubmitting pages
  through, failed jobs re-queue (failed downloads retry on
  resubmit). response is the counts shape
  `{queued, skipped, truncated, skipped_present, skipped_deleted}`,
  no `status` field, matching playlist enqueue. jobs created are
  identical in shape to playlist-expansion jobs.
- no network/yt-dlp lookup at enqueue for the entries shape;
  per-track lookup defers to the download workers (3 workers +
  cooldown pace it).
- validation: `source` required and must be youtube / soundcloud /
  suno; `entries` a non-empty list, capped at 5000; each entry a
  non-empty string `id`, with optional string `title` / `url` /
  `album` (`url` defaults per source from the id; `album` is an
  additive optional that stamps the job's album). extra entry keys
  ignored; duplicates within the batch classify once and count in
  `skipped` (existing `_plan_enqueue` behaviour). malformed batches
  answer `400 {"error": …}` and queue nothing; combining `entries`
  with `playlist_url` or `id` is rejected as ambiguous.
- `explicit` is ignored for the entries shape: a batch never
  bypasses ledger tombstones, even a one-entry batch. explicit
  single-track redownload is unchanged.
- `tests/test_batch_enqueue.py` (14 tests): validation unit tests
  (source, list shape/cap, entry shape, url defaults) and http
  tests against the real service with a stub yt-dlp that logs
  every call and fails `--flat-playlist` — malformed batches queue
  nothing, unauthenticated batch is 401, explicit on a batch does
  not bypass a tombstone, defaults + album land on the job, and a
  450-entry batch with present/deleted/failed/duplicate mixed in
  pages 200 → 200 → 51 → 0 across resubmits (the failed job
  re-queues), with no flat-playlist call in the stub log. version
  assertions in the ledger/delete/history suites bumped to 1.3.0.

## 1.2.0 — 2026-12-11

the download ledger + playlist paging (oz, Dec 11, 2026). deleting a
track used to erase every trace of it, so resubmitting a playlist it
came from silently redownloaded it; and the 200-track playlist cap
was a slice of the playlist, so a >200 playlist could never get past
its first 200. additive only — existing endpoints and response
fields keep their meaning.

- `ledger.json`, next to `library.json` / `history.json`: one entry
  per track ever successfully downloaded — `{id, source, origin_id,
  title, artist, origin_url, downloaded_at, deleted_at, state:
  "present"|"deleted", inferred}`. recorded on download completion
  (the only place a tombstone flips back to present); failed and
  cancelled downloads write nothing — a failed download is not
  "handled" and stays retryable, and a failed explicit redownload
  leaves the tombstone standing.
- backfill on startup when the ledger is missing entries: library
  tracks are present (`downloaded_at` = `added_at`); done jobs (in
  history, or still in the queue awaiting the sweep) whose track is
  not in the library are inferred deleted, with `deleted_at` = the
  backfill moment and `inferred: true` marking that the real
  deletion time is unknowable. failed jobs are never backfilled.
  backfill only adds missing entries, never modifies one — idempotent,
  and a tombstone cannot resurrect on restart.
- `POST /api/delete` additionally purges the track's history rows
  (and done queue rows, which would sweep into history within the
  hour and resurrect the row) and tombstones the ledger entry.
  response gains `history_purged` / `queue_purged`. still
  library-only: seed tracks and already-deleted (ledger/history-only)
  tracks get the same 404.
- playlist/set/album expansion: the whole expansion is classified
  first (already present incl. suno seed, already queued,
  ledger-deleted), then at most 200 **newly queued** tracks are
  taken — the cap is a per-submission batch, and resubmitting pages
  through the rest. this also caps suno playlist/album expansions,
  which previously queued without limit. every enqueue response
  gains `truncated` (queueable tracks left past the batch; not
  counted in `skipped`), `skipped_present` (unique tracks already
  here), and `skipped_deleted` (unique tombstoned tracks as
  `{id, title, source, origin_url}`, `id` = origin id, ready for
  the ui to flag with a click-to-redownload).
- `explicit: true` on a single-track enqueue bypasses the tombstone
  skip — the deliberate click (single search-result queue, or the
  redownload button). multi-select batches and playlist urls do not
  send it and stay filtered; the server honours it only when the
  submission expands to exactly one entry, so a pasted song link
  with the flag counts as deliberate while a real playlist cannot
  consent for all its tracks. a single-track submission skipped as
  deleted answers `status: "deleted"` (new); `"already"` is
  unchanged for present/queued. `POST /api/retry` untouched.
- `tests/test_ledger_playlist.py` (18 tests): unit tests for
  backfill inference (library=present, history/queue-done-only=
  deleted, failed never ledgered, idempotent, tombstone not
  resurrected), `record_download` creating and flipping entries,
  and `_plan_enqueue` (filter-before-cap, explicit single vs bulk,
  active/seed/duplicates); http tests against the real service
  with a stub yt-dlp for startup backfill, delete purging history +
  tombstoning, single-track deleted/already/explicit answers, a
  failed explicit redownload keeping the tombstone, a failed new
  download staying unledgered, restart idempotence, and playlist
  paging 200 → 200 → 50 → 0 over a 450-track playlist with present
  and deleted tracks mixed in. download completion itself is
  covered at the `record_download` helper `process_job` calls (the
  test python has no mutagen, so no successful download runs in
  the suite — same as every earlier suite). version assertions in
  the delete/cancel and history suites bumped to 1.2.0.

## 1.1.0 — 2026-12-09

download management: delete finished downloads and cancel queued or
running ones. additive only — no existing endpoint changes behaviour.

- `POST /api/delete` (passcode session): takes a library id
  (`yt:…` / `sc:…` / `suno:…`). removes the entry from `library.json`
  and deletes its mp3 + cover jpg from disk — the file paths are
  resolved from the entry's stored `audio_url` / `cover_url`, never
  from client-supplied paths. an id that is not in the library gets
  404 (`not in library`); seed tracks are never in `library.json`,
  so they are not deletable this way.
- `POST /api/cancel` (passcode session): takes a `job_id`. a queued
  job is removed from the queue immediately; a failed job clears the
  same way. a downloading / tagging job is flagged `cancelled` and
  the worker abandons it at the next phase check (start,
  post-download, pre-tagging, pre-library-write), removing the job
  and deleting any partial file — a cancelled job never resumes and
  never leaves a partial mp3/jpg behind. a done job gets 400.
- download history (oz's refinement, same version): done jobs leave
  the active queue into a viewable download history. `GET /api/queue`
  sweeps done jobs whose `finished_at` is older than 1 hour into
  `history.json` (newest first, capped at the last 100 entries) —
  the sweep runs on read, no background thread; the client polls the
  queue every 2s while /add is open, so it happens naturally. only
  status `done` moves: failed jobs stay until retried or cleared, and
  queued / downloading / tagging jobs are never touched. a done job
  with no `finished_at` gets stamped with now and stays (its age is
  unknown). `GET /api/history` (passcode session) returns the history
  list, newest first. `POST /api/clear-done` (passcode session) moves
  ALL done jobs to history immediately regardless of age and returns
  `{"ok": true, "moved": N}`.
- `tests/test_history.py`: real `app.py` in a temp dir with
  test-only credentials; covers the sweep moving a 61-minute-old done
  job and leaving a 30-minute-old done job, a failed job, and an
  unstamped done job (stamped, stays) in the queue, the 100-entry
  cap evicting the oldest entry, clear-done moving all done jobs
  (and moving zero when the queue has none), newest-first ordering,
  and 401s for history / clear-done unauthenticated. the existing
  delete/cancel suite's seeded done job now carries a fresh
  `finished_at` so the sweep does not move it out from under the
  cancel-done test.
- `tests/test_delete_cancel.py`: real `app.py` in a temp dir with
  test-only credentials and a stub yt-dlp; covers delete removing
  the entry + both files and refusing unknown ids, cancel removing a
  queued job and abandoning a downloading one with no partial file
  left, failed-job clearing, done-job refusal, and 401s for both
  endpoints unauthenticated. also fixes `_free_port` in both test
  files (bind port 0 — the fixed probe port failed with EADDRINUSE
  while the previous run's socket was still in TIME_WAIT).
- keep-alive fix (found by the live 401 probe, pre-existing, not a
  1.1.0 regression): an unauthenticated POST returned 401 without
  draining the request body, so the leftover bytes were parsed as
  the next request line on the reused backend connection and that
  request 501d. `_require_auth` and the POST 404 path now drain the
  body first; the responses are unchanged. regression test
  `test_m_unauth_post_does_not_poison_keepalive` reuses one
  connection for 401 POST + 200 GET, twice.
- ui (same day, client only — no service change): recently-added
  rows get a delete button (native confirm, `POST /api/delete` with
  the row's library id; the row leaves the list and the count updates
  on success, the service's error string shows on failure);
  queued / downloading / tagging queue rows get a cancel button
  (`POST /api/cancel`; a cancelled job leaves the queue at once, a
  downloading one shows a cancelling badge until the worker drops it);
  done queue rows play through the same anchor + player-registry path
  as recently-added rows (inline in the embed, mp3 link standalone) —
  the anchor markup is one shared helper, and the queue list carries
  class `tracks` so the player's delegated tap handler wires it in the
  embed. a download-history section (same play path per row; rows for
  tracks deleted from the library carry no play control) and a
  "clear done" button on the queue (visible when done rows exist,
  `POST /api/clear-done`, done rows leave the queue and appear in
  history without a reload). `ui/add.css` gains the button rules + a
  cancelling badge;
  la.playa's `build.py` CSS keeps its own copy of the `#add-*` rules,
  so those rules need copying there too for the embed to match (player
  repo, not touched here). the embedded surface picks the client up on
  the next cron rebuild (`sync_add_ui()`); the standalone page is
  redeployed from `ui/build-standalone.py` into
  `media-downloader/retention-pond-page` (vercel project
  `retention-pond-page`). `ui/tests/test.js` covers all three ui
  changes in both modes (63 checks), plus the history section and
  clear-done in both modes (88 checks total).

## 1.0.1 — 2026-12-09

one line, and it unblocks the standalone page: the login `Set-Cookie`
was `SameSite=Lax`, which is fine same-site (tunes ↔ add share the
`casuconsulto.click` site) but the standalone `/add` page runs on
`retention-pond-page.vercel.app` — cross-site — so the browser withheld
the session cookie on the follow-up auth check and the passcode gate
came straight back, even though the login itself had succeeded. the
cookie is now `SameSite=None` (still `Secure`, still `HttpOnly`), so a
cross-site client can hold a session. nothing else in the login path
or the auth model changed.

- `tests/test_login_cookie.py`: starts the real server in a temp dir
  with test-only credentials and asserts the login `Set-Cookie`
  carries `SameSite=None` + `Secure`, and a wrong passcode gets 401
  with no cookie.

## 1.0.0 — 2026-12-09

the extraction. tunes-add becomes its own project, descending from
tunes-add 1.1.2 — the service as it runs live on
`add.casuconsulto.click`, copied verbatim, no behaviour change.

- `app.py` 1.1.2, md5-verified identical to the live service
- `requirements.txt`, generated from the live venv (`pip freeze`) —
  there was none before this; the venv was the only record
- `tunes-add.service`, the systemd unit as it runs live
- `caddy/tunes-add.caddyfile`, the reverse-proxy block for the service
  host plus the file-server block for the audio dir
- `.env.example` (placeholder values only) + `setup-secrets.py`
  (hashes a typed passcode, generates the session secret)
- `README.md` with the frozen api contract (v1.0.0) and the operator's
  checklist

the api contract in the readme is frozen from here: new work is
additive only.

config-ification (same release, step 3 of the extraction): the
la.playa-isms are env vars now, defaults reproducing oz's instance
exactly — `CORS_ORIGINS` (comma-separated origins, `*` glob for one
dns-label segment), `AUDIO_ROOT`, `AUDIO_HOST`, `SEED_DIRS` (optional,
usually unset), `PORT` (default 8471). the service binds `127.0.0.1`
instead of `0.0.0.0`. `VERSION` is `1.0.0`.
