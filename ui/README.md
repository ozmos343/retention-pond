# ui/ — the /add interface, owned by tunes-add

the downloader is the engine *and* the shape of its interface (design
§1.6): the omni-box, the search results, the queue display and the
multi-select live here, and la.playa's /add is this interface — either
embedded in the player or served on its own. one source of truth, two
artifacts.

## files

- `add.js` — the whole client: omni-box (paste a link to queue it, or
  type to search youtube + soundcloud), paged search with load-more per
  section, multi-select batch queue, live queue + retry, disk meter
  (30s poll) with one delegate status line per download delegate
  under it (from the same `/api/status` poll: delegate-zero is the
  master's own workers, then any remotes — `master · online ·
  youtube walled until 03:12 · 0 active`, only the sources each
  delegate serves, suspect shows its streak, walled/cooldown show
  the local until-time, offline delegates listed dimmed with no
  stale wall state; no `delegates` field or an empty list renders
  nothing, so an older service looks exactly as before), passcode
  gate, recently-added from the service's public
  `/api/library.json` (newest 50 shown; the id map keeps the whole
  library so older history rows still resolve). delete buttons on the
  recently-added rows and on download-history rows whose track is
  still in the library (same confirm, then `POST /api/delete` — the
  service also purges the track's history entries and tombstones it
  in the download ledger; deleting from either list removes the row
  from both, updates the count, and re-reads history so no no-play
  ghost row remains), cancel buttons on queued /
  downloading / tagging queue rows (`POST /api/cancel`, with a
  cancelling badge while a running job is abandoned), and done queue
  rows play through the same anchor + player-registry path as
  recently-added rows — the anchor markup is one shared helper
  (`trackAnchorHtml`), and the queue list carries class `tracks` so
  the player's delegated tap handler wires it in the embed. done jobs
  leave the queue after ~1h into a download-history section
  (`GET /api/history`, newest first; rows play through the same shared
  anchor, or carry no play control and no delete button when the track
  was already deleted from the library) with a "clear done" button on
  the queue, visible while done
  rows exist (`POST /api/clear-done` — done rows leave the queue and
  appear in history without a reload; the service's error string shows
  verbatim on failure). a playlist / album / set submission queues one
  batch of at most 200: the status line reports `truncated` ("— N more
  in this playlist; submit again to queue the next batch" — resubmitting
  advances, since present/deleted tracks are filtered before the batch
  is taken) and `skipped_present` ("N already in the library"), and
  each `skipped_deleted` track (downloaded before, deliberately
  deleted, so a playlist submission never silently re-queues it)
  renders as a flagged "previously downloaded, deleted — redownload?"
  row under the status line. its redownload button submits that single
  track explicitly — `{source, id, title, url: origin_url, origin_url,
  explicit: true}` to `POST /api/enqueue` — clearing the flag on
  success and keeping it, with the service's error verbatim, on
  failure. queueing one search result is likewise an explicit
  single-track submit and sends `explicit: true`; a multi-select
  batch is bulk, sends no explicit flag, and previously deleted picks
  come back flagged the same way instead of silently re-queuing. the
  service url comes from the page's `data-service` attribute and
  nothing else. it auto-runs on a full load and exposes
  `window.__spaAdd` (`init` / `destroy`) for the player's in-app
  navigation.
- `add.html` — the page fragment (the `<section id="add">` + the
  recently-added `<main>`), with `{{SERVICE_URL}}`,
  `{{RECENT_COUNT}}` and the `<!-- ADD-RECENT-ROWS -->` insertion
  point. the player chrome (head, header/drawer, now-playing bar,
  index-player.js) is deliberately NOT in this file — the builders add
  their own wrapping.
- `add.css` — the standalone page's stylesheet only: base page rules +
  track rows + every `#add-*` rule, extracted from the player's
  stylesheet. la.playa keeps its own copy of the `#add-*` rules in
  `build.py`'s CSS — restyle in both places or the two artifacts will
  disagree.
- `build-standalone.py` — assembles the standalone page
  (`index.html` + `add.js` + `add.css`) from this directory. the
  service url is the one config value: `--service` or `ADD_SERVICE_URL`,
  default `https://add.casuconsulto.click`.
- `tests/` — jsdom checks (`node test.js`, needs jsdom: `npm install`
  in `tests/` first; remove `node_modules/` afterwards). covers the
  dec 9 fixes (collection nouns, dedup-aware header counts after
  load-more) plus the embed-vs-standalone row rule, plus the 1.1.0 ui:
  delete (confirm gate, `/api/delete` call, row removal, error
  display), cancel (queued gone at once, downloading shows the
  cancelling badge until the poll drops it, error display), and done
  queue rows playing through the shared anchor path in both modes,
  plus the download-history section (rows play through the shared
  anchor, deleted-track rows carry no play control) and clear-done
  (calls the endpoint, moves rows to history, hides with no done
  rows left, error display), plus history delete (button only while
  the track is in the library, confirm gate, both lists' rows and
  the count update, recent delete refreshes history) and playlist
  batches (truncated / skipped-present status wording, flagged
  skipped-deleted rows, redownload payload + flag clears on success
  / stays with the verbatim error on failure, explicit search-queue
  payload), and delegate status lines (walled master with the local
  until-time, healthy remote showing only served sources, offline
  remote dimmed with no stale wall state, container built when the
  markup predates it, no-field and empty-list statuses render
  nothing, html in a delegate name escaped). pass the built
  standalone page as the second argument
  (`node test.js ../add.js <path>/index.html`) to run
  the built-page checks too — the default path is stale and they
  otherwise skip.

## the two consumers

- **la.playa embed:** the player's `build.py` reads `add.js` + this
  template from this directory at build time (path
  `~/workspace/media-downloader/tunes-add-repo/ui/`, override
  `TUNES_ADD_UI_DIR`) and fails loudly if the checkout is missing —
  never a stale copy. it wraps the fragment in the player chrome, and
  `index-player.js` provides `window.__playerRegisterRows`, so
  recently-added rows link to `/track/...` and play inline.
- **standalone page:** `python3 ui/build-standalone.py` writes the
  three files (default out dir: `<repo>/../tunes-add-page`). there is
  no player registry on that page, so the same rows link straight to
  the mp3s — `add.js` decides at render time from whether the registry
  exists (`canPlayInline()`), no config flag. the standalone origin
  must be in the service's `CORS_ORIGINS` or search/queue calls fail
  cross-origin; the passcode session cookie is per-origin, so the
  standalone page logs in once per device like any other client.

## api contract

the client only uses the frozen contract (design §2.2): `GET
/api/status` (disk meter + delegate lines, public; `delegates` is
additive — `[{delegate_id, name, online, sources, active_leases,
is_zero, wall: {<source>: {state, streak, cooldown_until}}}]`, and
its absence renders nothing), `GET /api/library.json`
(recently-added, public), `GET /api/queue` (auth check + queue poll),
`POST /api/login` (passcode), `GET /api/search`, `POST /api/enqueue`,
`POST /api/retry`, `POST /api/delete` (library id), `POST /api/cancel`
(job id), `GET /api/history` (download history, newest first),
`POST /api/clear-done` (move all done jobs to history now). it shows
the service's error strings verbatim.

enqueue shapes: a pasted collection is `{source, playlist_url}` and
queues one batch of at most 200; its response carries `queued`,
`skipped` (legacy lumped count), `truncated` (left past this batch —
submit again for the next), `skipped_present` (already in the
library) and `skipped_deleted` (`[{id, title, source, origin_url}]`,
previously downloaded and deleted — flagged in the ui, never
auto-re-queued). a single track is `{source, id, title, url,
explicit: true}` (redownloads also send `origin_url`, with `url` set
to it); `explicit: true` bypasses the deleted-track skip.
`POST /api/delete` with `{id}` removes the library entry, purges its
history entries, and tombstones it in the download ledger.
