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
  (30s poll), passcode gate, recently-added from the service's public
  `/api/library.json`. delete buttons on the recently-added rows
  (confirm, then `POST /api/delete`), cancel buttons on queued /
  downloading / tagging queue rows (`POST /api/cancel`, with a
  cancelling badge while a running job is abandoned), and done queue
  rows play through the same anchor + player-registry path as
  recently-added rows — the anchor markup is one shared helper
  (`trackAnchorHtml`), and the queue list carries class `tracks` so
  the player's delegated tap handler wires it in the embed. the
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
  queue rows playing through the shared anchor path in both modes.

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
/api/status` (disk meter, public), `GET /api/library.json`
(recently-added, public), `GET /api/queue` (auth check + queue poll),
`POST /api/login` (passcode), `GET /api/search`, `POST /api/enqueue`,
`POST /api/retry`, `POST /api/delete` (library id), `POST /api/cancel`
(job id). it shows the service's error strings verbatim.
