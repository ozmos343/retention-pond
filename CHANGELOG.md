# changelog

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
