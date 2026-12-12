// jsdom verification for the /add client (tunes-add ui/add.js).
//
// usage (from the repo root):
//   NODE_PATH=/path/to/jsdom/node_modules node ui/tests/test.js [add.js] [standalone-index.html]
//   add.js defaults to ui/add.js next to this file's repo; the
//   standalone index defaults to ../tunes-add-page/index.html (built by
//   ui/build-standalone.py) — the file checks are skipped if it is absent.
//   or: cd ui/tests && npm install && node test.js
//
// the 7 original checks (from the dec 9 fix pass):
// 1. pasted collections say the right noun ("from the album" / "from the
//    set" / "from the playlist"); a single track gets no suffix.
// 2. the results header updates its counts after load-more (dom counts,
//    dedup-aware: a boundary repeat is 19, not 20).
// plus the step-5 checks:
// 3. embed mode (window.__playerRegisterRows present): recently-added
//    rows link to /track/<slug>/ and carry the data-* attrs the player
//    registry needs.
// 4. standalone mode (no registry): the same rows link straight to the
//    mp3 audio_url, with no data-* attrs and no /track/ href.
// 5. the built standalone page is self-contained: minimal header
//    present, no reference to the player chrome (index-player.js,
//    nowbar, /assets/style.css).
// plus the 1.1.0 ui checks:
// 6. delete: a confirm-gated button on every recently-added row calls
//    POST /api/delete with the row's library id, removes the row and
//    updates the count on success, shows the service's error string
//    on failure, and does nothing when the confirm is dismissed.
// 7. cancel: queued / downloading / tagging queue rows carry a cancel
//    button calling POST /api/cancel with the job id; a cancelled job
//    leaves the queue at once, a downloading one shows a cancelling
//    badge until the poll drops it; a failed job keeps retry only, and
//    a cancel error shows the service's error string.
// 8. done queue rows play like recently-added rows: the same anchor
//    markup (inline /track/ href + data-* in embed mode, mp3 href in
//    standalone mode), registered with the player registry in embed
//    mode; the queue list carries class "tracks" so the player's
//    delegated tap handler wires it.
// plus the 1.1.0 history checks:
// 9. history: the download-history section renders GET /api/history
//    newest first, each row playing through the same anchor path as
//    done queue rows; a row whose track was deleted from the library
//    carries no play control. "clear done" (visible only while done
//    rows exist) calls POST /api/clear-done, the done rows leave the
//    queue and appear in history without a reload, and a service
//    error shows verbatim with the rows kept.
// plus the dec 11 playlist/delete checks:
// 10. history delete: a history row whose track is still in the
//    library carries the same confirm-gated delete button as a
//    recently-added row; deleting from history removes both rows
//    and updates the count, deleting from recently-added refreshes
//    history so no ghost row remains, and a ghost row (track gone)
//    has no delete button.
// 11. playlist batches: the status line surfaces truncated ("submit
//    again to queue the next batch") and skipped_present, and
//    skipped_deleted renders flagged "previously downloaded,
//    deleted — redownload?" rows whose redownload button submits
//    the single track explicitly (origin_url + explicit:true),
//    clearing the flag on success and keeping it, with the
//    service's error verbatim, on failure. queueing one search
//    result is likewise an explicit single-track submit.
// plus the delegate-status checks:
// 12. delegates: /api/status delegates render one line each under the
//    disk meter (walled master with the local until-time, healthy
//    cloudzy showing only the sources it serves, offline vm dimmed
//    with no stale wall state), the container is built when the
//    markup predates it, a status without the field (or with an
//    empty list) renders nothing, and a delegate name carrying html
//    metacharacters is escaped, never parsed.
const fs = require('fs');
const path = require('path');
const { JSDOM } = require('jsdom');

const UI_DIR = path.resolve(__dirname, '..');
const addJsPath = process.argv[2] || path.join(UI_DIR, 'add.js');
const standalonePath = process.argv[3]
  || path.join(path.dirname(UI_DIR), 'tunes-add-page', 'index.html');
const addJs = fs.readFileSync(addJsPath, 'utf8');

const html = `<!DOCTYPE html><html><body>
<div id="add" data-service="https://add.casuconsulto.click">
  <div id="add-disk"><p></p><div class="bar"><i></i></div></div>
  <div id="add-pass" hidden><input id="add-passcode"><p id="add-pass-err" hidden></p><button id="add-login">log in</button></div>
  <div id="add-main">
    <input id="add-q"><button id="add-go">go</button>
    <button id="add-select-toggle" hidden>select multiple</button>
    <div id="add-selbar" hidden><span id="add-sel-count"></span><button id="add-sel-queue"></button><button id="add-sel-cancel"></button></div>
    <div id="add-status"></div>
    <div id="add-skipped-deleted"></div>
    <div id="add-results"></div>
    <ul id="add-queue-list" class="tracks"></ul>
    <button id="add-clear-done" hidden>clear done</button>
    <ul id="add-history-list" class="tracks"></ul>
    <span id="add-recent-count"></span><ul id="add-recent"></ul>
  </div>
</div></body></html>`;

function items(prefix, n, start) {
  const out = [];
  for (let i = 0; i < n; i++) out.push({ id: prefix + (start + i), title: prefix + ' track ' + (start + i), uploader: 'u', duration: 200, url: 'https://example.com/' + prefix + (start + i) });
  return out;
}
const ytPage1 = items('yt', 10, 0);
const ytPage2 = [ytPage1[9], ...items('yt', 9, 10)]; // first row repeats page 1's last (boundary dup)
const scPage1 = items('sc', 10, 0);

// the library the service returns: one youtube, one suno, newest first.
const libraryFixture = [
  { id: 'yt:abc123', title: 'recent one', artist: 'someone', album: '', duration: 200, audio_url: 'https://audio.casuconsulto.click/youtube/someone%20-%20recent%20one%20%5Babc123%5D.mp3', cover_url: null, added_at: '2026-12-09T10:00:00', origin_url: 'https://youtube.com/watch?v=abc123', source: 'youtube', lyrics: '', synced_lyrics: '' },
  { id: 'suno:11111111-2222-3333-4444-555555555555', title: 'recent two', artist: 'ozmos', album: 'test', duration: 180, audio_url: 'https://audio.casuconsulto.click/suno-added/ozmos%20-%20recent%20two.mp3', cover_url: 'https://example.com/cover.jpg', added_at: '2026-12-09T09:00:00', origin_url: 'https://suno.com/song/11111111-2222-3333-4444-555555555555', source: 'suno', lyrics: '', synced_lyrics: '' },
];

// the queue the service returns: one of each status. the done job's
// origin id (abc123) matches libraryFixture[0], so its row should get
// the same play anchor as a recently-added row.
function queueFixture() {
  return [
    { job_id: 'job-queued', source: 'youtube', origin_id: 'q1', title: 'queued track', origin_url: 'https://youtube.com/watch?v=q1', album: '', status: 'queued', error: null, added_at: '2026-12-09T10:00:00', finished_at: null, tag_source: null },
    { job_id: 'job-downloading', source: 'youtube', origin_id: 'dl1', title: 'downloading track', origin_url: 'https://youtube.com/watch?v=dl1', album: '', status: 'downloading', error: null, added_at: '2026-12-09T10:00:00', finished_at: null, tag_source: null },
    { job_id: 'job-done', source: 'youtube', origin_id: 'abc123', title: 'recent one', origin_url: 'https://youtube.com/watch?v=abc123', album: '', status: 'done', error: null, added_at: '2026-12-09T10:00:00', finished_at: '2026-12-09T10:01:00', tag_source: null },
    { job_id: 'job-failed', source: 'youtube', origin_id: 'f1', title: 'failed track', origin_url: 'https://youtube.com/watch?v=f1', album: '', status: 'failed', error: 'boom', added_at: '2026-12-09T10:00:00', finished_at: '2026-12-09T10:01:00', tag_source: null },
  ];
}

// the history the service returns: one done job whose track is
// still in the library (origin abc123, matches libraryFixture[0]),
// and one whose track was deleted (origin gone1 — no library entry,
// so its row must carry no play control).
function historyFixture() {
  return [
    { job_id: 'hist-done', source: 'youtube', origin_id: 'abc123', title: 'recent one', origin_url: 'https://youtube.com/watch?v=abc123', album: '', status: 'done', error: null, added_at: '2026-12-09T08:00:00', finished_at: '2026-12-09T08:01:00', tag_source: null },
    { job_id: 'hist-gone', source: 'youtube', origin_id: 'gone1', title: 'deleted track', origin_url: 'https://youtube.com/watch?v=gone1', album: '', status: 'done', error: null, added_at: '2026-12-09T07:00:00', finished_at: '2026-12-09T07:01:00', tag_source: null },
  ];
}

// the delegates /api/status reports: delegate-zero (the master's own
// workers) walled on youtube, a healthy remote serving youtube +
// soundcloud (its wall map also carries suno, which it does not
// serve and must not show), and an offline remote whose wall state
// is stale and must not show either.
const masterCooldownUntil = '2026-12-12T09:12:00Z';
function delegatesFixture() {
  return [
    { delegate_id: 'zero', name: 'master', online: true, sources: ['youtube'], active_leases: 0, is_zero: true,
      wall: { youtube: { state: 'walled', streak: 3, cooldown_until: masterCooldownUntil } } },
    { delegate_id: 'cloudzy', name: 'cloudzy', online: true, sources: ['youtube', 'soundcloud'], active_leases: 1, is_zero: false,
      wall: {
        youtube: { state: 'healthy', streak: 0, cooldown_until: null },
        soundcloud: { state: 'healthy', streak: 0, cooldown_until: null },
        suno: { state: 'healthy', streak: 0, cooldown_until: null },
      } },
    { delegate_id: 'vm', name: 'vm', online: false, sources: ['youtube'], active_leases: 0, is_zero: false,
      wall: { youtube: { state: 'walled', streak: 5, cooldown_until: masterCooldownUntil } } },
  ];
}
// the until-time the line should show: cooldown_until in local HH:MM,
// computed the same way whatever timezone the suite runs in.
function localHHMM(iso) {
  const t = new Date(iso);
  return ('0' + t.getHours()).slice(-2) + ':' + ('0' + t.getMinutes()).slice(-2);
}

// mock is per-dom: { queue, history, calls, deleteResp, cancelOverride,
// clearDoneResp, enqueueResp, historyFetches, statusResp }.
// statusResp is an optional function returning the whole /api/status
// body; without it the mock reports disk only, like an older service
// with no delegates field.
// deleteResp / cancelOverride / clearDoneResp / enqueueResp are
// optional functions taking the parsed body and returning
// { status, body }; without them the mock mirrors the service:
// delete succeeds for any id and purges that track's history
// entries (the ledger tombstone is server-side and invisible here),
// cancel drops queued/failed jobs at once, flags
// downloading/tagging ones "cancelling", and refuses done jobs with
// 400; clear-done moves all done jobs from the queue into history
// and reports the count. every POST is recorded in mock.calls;
// historyFetches counts GET /api/history so a test can prove a
// delete refreshed history rather than only removing the row.
function libIdForJob(job) {
  const prefix = { youtube: 'yt:', soundcloud: 'sc:', suno: 'suno:' }[job.source] || '';
  return prefix + (job.origin_id || '');
}
function makeFetch(mock) {
  mock = mock || {};
  if (!mock.queue) mock.queue = [];
  if (!mock.history) mock.history = [];
  if (!mock.calls) mock.calls = [];
  if (!mock.historyFetches) mock.historyFetches = 0;
  return async (url, opts) => {
    const u = String(url);
    const ok = (body, status = 200) => ({ ok: status < 300, status, json: async () => body });
    if (u.includes('/api/status')) {
      if (mock.statusResp) return ok(mock.statusResp());
      return ok({ disk: { total_bytes: 30000000000, free_bytes: 13000000000 } });
    }
    if (u.includes('/api/library.json')) return ok(libraryFixture);
    if (u.includes('/api/queue')) return ok({ jobs: mock.queue });
    if (u.includes('/api/history')) { mock.historyFetches++; return ok(mock.history); }
    if (u.includes('/api/clear-done') && opts && opts.method === 'POST') {
      const body = JSON.parse(opts.body || '{}');
      mock.calls.push({ path: '/api/clear-done', body });
      if (mock.clearDoneResp) {
        const r = mock.clearDoneResp(body);
        return ok(r.body, r.status);
      }
      const done = mock.queue.filter(j => j.status === 'done');
      mock.queue = mock.queue.filter(j => j.status !== 'done');
      mock.history = [...done, ...mock.history];
      return ok({ ok: true, moved: done.length });
    }
    if (u.includes('/api/delete') && opts && opts.method === 'POST') {
      const body = JSON.parse(opts.body || '{}');
      mock.calls.push({ path: '/api/delete', body });
      if (mock.deleteResp) {
        const r = mock.deleteResp(body);
        return ok(r.body, r.status);
      }
      // the service purges the deleted track's history entries.
      mock.history = mock.history.filter(j => libIdForJob(j) !== body.id);
      return ok({ ok: true, id: body.id, deleted: [] });
    }
    if (u.includes('/api/cancel') && opts && opts.method === 'POST') {
      const body = JSON.parse(opts.body || '{}');
      mock.calls.push({ path: '/api/cancel', body });
      if (mock.cancelOverride) {
        const r = mock.cancelOverride(body);
        return ok(r.body, r.status);
      }
      const job = mock.queue.find(j => j.job_id === body.job_id);
      if (!job) return ok({ error: 'job not found' }, 404);
      if (job.status === 'queued' || job.status === 'failed') {
        mock.queue = mock.queue.filter(j => j.job_id !== body.job_id);
        return ok({ ok: true, status: 'cancelled' });
      }
      if (job.status === 'downloading' || job.status === 'tagging') {
        return ok({ ok: true, status: 'cancelling' });
      }
      return ok({ error: 'job already ' + job.status }, 400);
    }
    if (u.includes('/api/search')) {
      const q = new URL(u);
      const source = q.searchParams.get('source');
      const offset = Number(q.searchParams.get('offset') || 0);
      if (source === 'youtube') return ok(offset === 0 ? ytPage1 : ytPage2);
      if (source === 'soundcloud') return ok(scPage1);
      return ok([]);
    }
    if (u.includes('/api/enqueue') && opts && opts.method === 'POST') {
      const body = JSON.parse(opts.body || '{}');
      mock.calls.push({ path: '/api/enqueue', body });
      if (mock.enqueueResp) {
        const r = mock.enqueueResp(body);
        if (r) return ok(r.body, r.status);
      }
      const p = body.playlist_url || '';
      // a >200 playlist: one batch queued, present + deleted tracks
      // skipped (deleted ones flagged, not re-queued), the rest
      // truncated past the batch.
      if (p.includes('big-playlist')) return ok({
        queued: 200, skipped: 5, truncated: 150, skipped_present: 3,
        skipped_deleted: [
          { id: 'del1', title: 'deleted one', source: 'youtube', origin_url: 'https://youtube.com/watch?v=del1' },
          { id: 'del2', title: 'deleted two', source: 'soundcloud', origin_url: 'https://soundcloud.com/someone/deleted-two' },
        ],
      });
      if (p.includes('present-only')) return ok({
        queued: 2, skipped: 3, truncated: 0, skipped_present: 3, skipped_deleted: [],
      });
      if (p.includes('dedup')) return ok({ queued: 0, skipped: 4 });
      if (p.includes('suno.com/album/')) return ok({ queued: 4, skipped: 0 });
      if (p.includes('/sets/')) return ok({ queued: 2, skipped: 0 });
      if (p.includes('youtube.com/playlist')) return ok({ queued: 10, skipped: 0 });
      if (p.includes('suno.com/song/')) return ok({ queued: 1, skipped: 0 });
      return ok({ queued: 1, skipped: 0 });
    }
    return ok({});
  };
}

const tick = (ms = 50) => new Promise(r => setTimeout(r, ms));

let pass = 0, fail = 0;
function check(name, got, want) {
  if (got === want) { pass++; console.log('PASS', name, '->', JSON.stringify(got)); }
  else { fail++; console.log('FAIL', name, '-> got', JSON.stringify(got), 'want', JSON.stringify(want)); }
}

(async () => {
  // ---- player-embed mode: the row registry exists -----------------------
  const dom = new JSDOM(html, { url: 'https://tunes.casuconsulto.click/add/', runScripts: 'dangerously' });
  const mock1 = {};
  dom.window.fetch = makeFetch(mock1);
  dom.window.__playerRegisterRows = function () {}; // the player is present
  dom.window.eval(addJs);
  await tick(100); // init: checkAuth -> showMain, refreshLibrary
  const doc = dom.window.document;
  const status = () => doc.getElementById('add-status').textContent;
  const q = doc.getElementById('add-q');
  const go = doc.getElementById('add-go');
  async function paste(url) {
    q.value = url;
    go.click();
    await tick(100);
  }

  // fix 1: collection nouns
  await paste('https://suno.com/album/1b2baf2c-30f6-41f0-b577-7eeab766f017');
  check('suno album', status(), 'queued 4 tracks from the album.');
  await paste('https://soundcloud.com/chillperson9o9/sets/lofi-ep');
  check('soundcloud set', status(), 'queued 2 tracks from the set.');
  await paste('https://www.youtube.com/playlist?list=PL5-WT4DlkvgrAZsd69LPZOARdHLuE9Xo3');
  check('youtube playlist', status(), 'queued 10 tracks from the playlist.');
  await paste('https://suno.com/song/33a6f35c-d7ac-4702-ac03-be9ac27973a5');
  check('suno song (no suffix)', status(), 'queued 1 track.');
  await paste('https://suno.com/album/dedup-test');
  check('album dedup', status(), 'queued 0 tracks from the album (4 already in the library).');

  // fix 2: header counts after load-more
  q.value = 'tombstone';
  go.click();
  await tick(150);
  check('search header initial', status(), '10 youtube · 10 soundcloud — tap one to queue it, or select several.');
  const moreBtns = [...doc.querySelectorAll('.r-more')];
  const ytMore = moreBtns.find(b => b.closest('section').querySelector('h3').textContent === 'youtube');
  ytMore.click();
  await tick(150);
  check('search header after load-more (dedup-aware: 19, not 20)', status(), '19 youtube · 10 soundcloud — tap one to queue it, or select several.');

  // step 5, embed mode: recently-added rows play inline
  const embedRows = [...doc.querySelectorAll('#add-recent a.t')];
  check('embed recent row count', embedRows.length, 2);
  check('embed recent row 1 href', embedRows[0].getAttribute('href'), '/track/yt-abc123/');
  check('embed recent row 2 href', embedRows[1].getAttribute('href'), '/track/suno-11111111-2222-3333-4444-555555555555/');
  check('embed recent row 1 data-url', embedRows[0].getAttribute('data-url'), libraryFixture[0].audio_url);
  check('embed recent count', doc.getElementById('add-recent-count').textContent, '(2 tracks)');

  // check 6: delete on recently-added rows (embed mode)
  const delCalls = () => mock1.calls.filter(c => c.path === '/api/delete');
  const delBtns = () => [...doc.querySelectorAll('#add-recent .r-del')];
  check('delete button on every recent row', delBtns().length, 2);
  check('delete button carries the library id', delBtns()[0].getAttribute('data-id'), 'yt:abc123');
  dom.window.confirm = () => true;
  delBtns()[0].click();
  await tick(100);
  check('delete calls /api/delete with the row id', JSON.stringify(delCalls().map(c => c.body)), JSON.stringify([{ id: 'yt:abc123' }]));
  check('delete removes the row', doc.querySelectorAll('#add-recent a.t').length, 1);
  check('delete updates the count', doc.getElementById('add-recent-count').textContent, '(1 track)');
  check('delete reports success', status(), 'deleted recent one.');
  // a dismissed confirm does nothing.
  dom.window.confirm = () => false;
  delBtns()[0].click();
  await tick(100);
  check('dismissed confirm makes no call', delCalls().length, 1);
  check('dismissed confirm keeps the row', doc.querySelectorAll('#add-recent a.t').length, 1);
  // a service error keeps the row and shows the error verbatim.
  mock1.deleteResp = () => ({ status: 404, body: { error: 'not in library' } });
  dom.window.confirm = () => true;
  delBtns()[0].click();
  await tick(100);
  check('failed delete keeps the row', doc.querySelectorAll('#add-recent a.t').length, 1);
  check('failed delete shows the service error', status(), 'not in library');
  dom.window.__spaAdd.destroy();

  // ---- standalone mode: no registry, rows link to the mp3s --------------
  const dom2 = new JSDOM(html, { url: 'https://tunes-add-page.vercel.app/', runScripts: 'dangerously' });
  const mock2 = {};
  dom2.window.fetch = makeFetch(mock2);
  // no __playerRegisterRows here, on purpose
  dom2.window.eval(addJs);
  await tick(100);
  const doc2 = dom2.window.document;
  const soloRows = [...doc2.querySelectorAll('#add-recent a.t')];
  check('standalone recent row count', soloRows.length, 2);
  check('standalone recent row 1 href is the mp3', soloRows[0].getAttribute('href'), libraryFixture[0].audio_url);
  check('standalone recent row 2 href is the mp3', soloRows[1].getAttribute('href'), libraryFixture[1].audio_url);
  check('standalone recent row 1 has no data-url', soloRows[0].getAttribute('data-url'), null);
  check('standalone recent count', doc2.getElementById('add-recent-count').textContent, '(2 tracks)');
  dom2.window.__spaAdd.destroy();

  // ---- queue actions: cancel + done-row play, embed mode ----------------
  const mock3 = { queue: queueFixture(), history: historyFixture() };
  const dom3 = new JSDOM(html, { url: 'https://tunes.casuconsulto.click/add/', runScripts: 'dangerously' });
  dom3.window.fetch = makeFetch(mock3);
  const registerCalls = [];
  dom3.window.__playerRegisterRows = function (container) { registerCalls.push(container.id); };
  dom3.window.confirm = () => true;
  dom3.window.eval(addJs);
  await tick(100);
  const doc3 = dom3.window.document;
  const status3 = () => doc3.getElementById('add-status').textContent;
  const qRows3 = () => [...doc3.querySelectorAll('#add-queue-list > li')];
  const rowFor3 = (text) => qRows3().find(li => li.textContent.includes(text));
  check('queue list has the tracks class', doc3.getElementById('add-queue-list').classList.contains('tracks'), true);
  check('queue row count', qRows3().length, 4);
  check('queued row has a cancel button', !!rowFor3('queued track').querySelector('button.q-cancel'), true);
  check('downloading row has a cancel button', !!rowFor3('downloading track').querySelector('button.q-cancel'), true);
  check('failed row keeps retry', rowFor3('failed track').querySelector('button').textContent, 'retry');
  check('failed row has no cancel button', rowFor3('failed track').querySelector('button.q-cancel'), null);
  check('done row has no cancel button', rowFor3('recent one').querySelector('button.q-cancel'), null);
  // check 8, embed: the done row plays inline like a recently-added row.
  const doneA3 = rowFor3('recent one').querySelector('a.t');
  check('done row anchor href (embed)', doneA3.getAttribute('href'), '/track/yt-abc123/');
  check('done row anchor data-url', doneA3.getAttribute('data-url'), libraryFixture[0].audio_url);
  check('queue list registered with the player', registerCalls.includes('add-queue-list'), true);
  // a cancel error shows the service's error string and keeps the row.
  mock3.cancelOverride = () => ({ status: 404, body: { error: 'job not found' } });
  rowFor3('queued track').querySelector('button.q-cancel').click();
  await tick(100);
  check('failed cancel shows the service error', status3(), 'job not found');
  check('failed cancel keeps the row', !!rowFor3('queued track'), true);
  check('failed cancel re-enables the button', rowFor3('queued track').querySelector('button.q-cancel').disabled, false);
  // cancel the queued job: gone at once.
  mock3.cancelOverride = null;
  rowFor3('queued track').querySelector('button.q-cancel').click();
  await tick(100);
  check('cancel calls /api/cancel with the job id', JSON.stringify(mock3.calls.filter(c => c.path === '/api/cancel').map(c => c.body)), JSON.stringify([{ job_id: 'job-queued' }, { job_id: 'job-queued' }]));
  check('cancelled queued job leaves the queue', rowFor3('queued track'), undefined);
  check('queue row count after cancel', qRows3().length, 3);
  // cancel the downloading job: cancelling badge, then gone on the poll.
  rowFor3('downloading track').querySelector('button.q-cancel').click();
  await tick(100);
  check('cancelling job shows the badge', rowFor3('downloading track').querySelector('.st').textContent, 'cancelling');
  check('cancelling button is disabled', rowFor3('downloading track').querySelector('button.q-cancel').disabled, true);
  mock3.queue = mock3.queue.filter(j => j.job_id !== 'job-downloading'); // the worker abandons it
  await tick(2100); // the next 2s poll drops the row
  check('abandoned job leaves the queue on the poll', rowFor3('downloading track'), undefined);
  // check 9, embed: the history section renders GET /api/history.
  const hRows3 = () => [...doc3.querySelectorAll('#add-history-list > li')];
  const hRowFor3 = (text) => hRows3().find(li => li.textContent.includes(text));
  check('history row count', hRows3().length, 2);
  check('history list has the tracks class', doc3.getElementById('add-history-list').classList.contains('tracks'), true);
  const histA3 = hRowFor3('recent one').querySelector('a.t');
  check('history row anchor href (embed)', histA3.getAttribute('href'), '/track/yt-abc123/');
  check('history row anchor data-url', histA3.getAttribute('data-url'), libraryFixture[0].audio_url);
  check('history row carries the done badge', hRowFor3('recent one').querySelector('.st').textContent, 'done');
  check('deleted-track history row has no play control', hRowFor3('deleted track').querySelector('a.t'), null);
  // "clear done" is visible while done rows exist.
  const clearBtn3 = () => doc3.getElementById('add-clear-done');
  check('clear-done visible with done rows', clearBtn3().hidden, false);
  // a service error shows verbatim and keeps the rows.
  mock3.clearDoneResp = () => ({ status: 500, body: { error: 'history write failed' } });
  clearBtn3().click();
  await tick(100);
  check('failed clear-done shows the service error', status3(), 'history write failed');
  check('failed clear-done keeps the done row', !!rowFor3('recent one'), true);
  check('failed clear-done keeps history', hRows3().length, 2);
  check('failed clear-done re-enables the button', clearBtn3().disabled, false);
  // clear-done for real: the done row leaves the queue and appears
  // in history, no reload; the button hides with no done rows left.
  mock3.clearDoneResp = null;
  clearBtn3().click();
  await tick(100);
  check('clear-done calls /api/clear-done', JSON.stringify(mock3.calls.filter(c => c.path === '/api/clear-done').map(c => c.body)), JSON.stringify([{}, {}]));
  check('cleared done row leaves the queue', rowFor3('recent one'), undefined);
  check('cleared done row appears in history', hRows3().length, 3);
  check('clear-done hidden with no done rows', clearBtn3().hidden, true);
  dom3.window.__spaAdd.destroy();

  // ---- queue actions + delete, standalone mode --------------------------
  const mock4 = { queue: queueFixture(), history: historyFixture() };
  const dom4 = new JSDOM(html, { url: 'https://tunes-add-page.vercel.app/', runScripts: 'dangerously' });
  dom4.window.fetch = makeFetch(mock4);
  dom4.window.confirm = () => true;
  dom4.window.eval(addJs);
  await tick(100);
  const doc4 = dom4.window.document;
  const qRows4 = () => [...doc4.querySelectorAll('#add-queue-list > li')];
  const rowFor4 = (text) => qRows4().find(li => li.textContent.includes(text));
  // check 8, standalone: the done row links straight to the mp3.
  const doneA4 = rowFor4('recent one').querySelector('a.t');
  check('done row anchor href (standalone)', doneA4.getAttribute('href'), libraryFixture[0].audio_url);
  check('done row anchor has no data-url (standalone)', doneA4.getAttribute('data-url'), null);
  check('standalone queued row has a cancel button', !!rowFor4('queued track').querySelector('button.q-cancel'), true);
  rowFor4('queued track').querySelector('button.q-cancel').click();
  await tick(100);
  check('standalone cancel removes the row', rowFor4('queued track'), undefined);
  // check 9, standalone: history rows link straight to the mp3, a
  // deleted-track row carries no play control, and the in-library
  // row carries a delete button. (before the delete below, which
  // now purges + refreshes history.)
  const hRows4 = () => [...doc4.querySelectorAll('#add-history-list > li')];
  const hRowFor4 = (text) => hRows4().find(li => li.textContent.includes(text));
  check('standalone history row count', hRows4().length, 2);
  const histA4 = hRowFor4('recent one').querySelector('a.t');
  check('standalone history row href is the mp3', histA4.getAttribute('href'), libraryFixture[0].audio_url);
  check('standalone history row has no data-url', histA4.getAttribute('data-url'), null);
  check('standalone history in-library row has a delete button', !!hRowFor4('recent one').querySelector('button.r-del'), true);
  check('standalone deleted-track history row has no play control', hRowFor4('deleted track').querySelector('a.t'), null);
  check('standalone deleted-track history row has no delete button', hRowFor4('deleted track').querySelector('button.r-del'), null);
  // check 6, standalone: delete works the same way, and history
  // refreshes with the deleted track's entry purged — no ghost row.
  const delBtns4 = () => [...doc4.querySelectorAll('#add-recent .r-del')];
  check('standalone delete button on every recent row', delBtns4().length, 2);
  delBtns4()[0].click();
  await tick(100);
  check('standalone delete calls /api/delete with the row id', JSON.stringify(mock4.calls.filter(c => c.path === '/api/delete').map(c => c.body)), JSON.stringify([{ id: 'yt:abc123' }]));
  check('standalone delete removes the row', doc4.querySelectorAll('#add-recent a.t').length, 1);
  check('standalone delete updates the count', doc4.getElementById('add-recent-count').textContent, '(1 track)');
  check('standalone delete leaves no history ghost row', hRowFor4('recent one'), undefined);
  check('standalone history row count after delete', hRows4().length, 1);
  check('standalone clear-done visible with done rows', doc4.getElementById('add-clear-done').hidden, false);
  doc4.getElementById('add-clear-done').click();
  await tick(100);
  check('standalone clear-done removes the done row', rowFor4('recent one'), undefined);
  check('standalone clear-done adds it to history', hRows4().length, 2);
  check('standalone clear-done hidden with no done rows', doc4.getElementById('add-clear-done').hidden, true);
  dom4.window.__spaAdd.destroy();

  // ---- check 10: delete from history, embed mode ------------------------
  const mock5 = { queue: [], history: historyFixture() };
  const dom5 = new JSDOM(html, { url: 'https://tunes.casuconsulto.click/add/', runScripts: 'dangerously' });
  dom5.window.fetch = makeFetch(mock5);
  dom5.window.__playerRegisterRows = function () {};
  dom5.window.eval(addJs);
  await tick(100);
  const doc5 = dom5.window.document;
  const status5 = () => doc5.getElementById('add-status').textContent;
  const hRows5 = () => [...doc5.querySelectorAll('#add-history-list > li')];
  const hRowFor5 = (text) => hRows5().find(li => li.textContent.includes(text));
  check('history in-library row has a delete button', !!hRowFor5('recent one').querySelector('button.r-del'), true);
  check('history delete button carries the library id', hRowFor5('recent one').querySelector('button.r-del').getAttribute('data-id'), 'yt:abc123');
  check('history ghost row has no delete button', hRowFor5('deleted track').querySelector('button.r-del'), null);
  check('history ghost row still has no play control', hRowFor5('deleted track').querySelector('a.t'), null);
  // a dismissed confirm does nothing, same as recently-added.
  dom5.window.confirm = () => false;
  hRowFor5('recent one').querySelector('button.r-del').click();
  await tick(100);
  check('dismissed history confirm makes no call', mock5.calls.filter(c => c.path === '/api/delete').length, 0);
  check('dismissed history confirm keeps the row', !!hRowFor5('recent one'), true);
  // delete from history: row gone, recently-added row gone, count follows.
  dom5.window.confirm = () => true;
  hRowFor5('recent one').querySelector('button.r-del').click();
  await tick(100);
  check('history delete calls /api/delete with the library id', JSON.stringify(mock5.calls.filter(c => c.path === '/api/delete').map(c => c.body)), JSON.stringify([{ id: 'yt:abc123' }]));
  check('history delete removes the history row', hRowFor5('recent one'), undefined);
  check('history delete keeps the ghost row', !!hRowFor5('deleted track'), true);
  check('history delete removes the recently-added row', doc5.querySelectorAll('#add-recent a.t').length, 1);
  check('history delete updates the count', doc5.getElementById('add-recent-count').textContent, '(1 track)');
  check('history delete reports success', status5(), 'deleted recent one.');
  dom5.window.__spaAdd.destroy();

  // ---- check 10: delete from recently-added refreshes history -----------
  const mock6 = { queue: [], history: historyFixture() };
  const dom6 = new JSDOM(html, { url: 'https://tunes.casuconsulto.click/add/', runScripts: 'dangerously' });
  dom6.window.fetch = makeFetch(mock6);
  dom6.window.__playerRegisterRows = function () {};
  dom6.window.confirm = () => true;
  dom6.window.eval(addJs);
  await tick(100);
  const doc6 = dom6.window.document;
  const hRows6 = () => [...doc6.querySelectorAll('#add-history-list > li')];
  const hRowFor6 = (text) => hRows6().find(li => li.textContent.includes(text));
  check('recent-delete setup: history row present', !!hRowFor6('recent one'), true);
  const historyFetchesBefore = mock6.historyFetches;
  [...doc6.querySelectorAll('#add-recent .r-del')][0].click();
  await tick(100);
  check('recent delete removes the recently-added row', doc6.querySelectorAll('#add-recent a.t').length, 1);
  check('recent delete refreshes history', mock6.historyFetches > historyFetchesBefore, true);
  check('recent delete leaves no history ghost row', hRowFor6('recent one'), undefined);
  check('recent delete keeps other history rows', !!hRowFor6('deleted track'), true);
  dom6.window.__spaAdd.destroy();

  // ---- check 11: playlist batch status + flagged deleted rows -----------
  const mock7 = { queue: [], history: [] };
  const dom7 = new JSDOM(html, { url: 'https://tunes.casuconsulto.click/add/', runScripts: 'dangerously' });
  dom7.window.fetch = makeFetch(mock7);
  dom7.window.__playerRegisterRows = function () {};
  dom7.window.eval(addJs);
  await tick(100);
  const doc7 = dom7.window.document;
  const status7 = () => doc7.getElementById('add-status').textContent;
  const q7 = doc7.getElementById('add-q');
  const go7 = doc7.getElementById('add-go');
  const flagged7 = () => [...doc7.querySelectorAll('#add-skipped-deleted .r-deleted-row')];
  const flaggedFor7 = (text) => flagged7().find(li => li.textContent.includes(text));
  q7.value = 'https://www.youtube.com/playlist?list=big-playlist';
  go7.click();
  await tick(100);
  check('truncated + present + deleted status', status7(),
    'queued 200 tracks from the playlist (3 already in the library; 2 previously deleted — flagged below) — 150 more in this playlist; submit again to queue the next batch.');
  check('flagged deleted row count', flagged7().length, 2);
  check('flagged row wording', flaggedFor7('deleted one').querySelector('.r-deleted-name').textContent,
    'deleted one · youtube — previously downloaded, deleted — redownload?');
  check('flagged row has a redownload button', flaggedFor7('deleted one').querySelector('button.r-redownload').textContent, 'redownload');
  // a failed redownload shows the service error verbatim, flag stays.
  mock7.enqueueResp = (body) => body.explicit
    ? { status: 400, body: { error: 'redownload refused' } } : null;
  flaggedFor7('deleted one').querySelector('button.r-redownload').click();
  await tick(100);
  check('failed redownload shows the service error', status7(), 'redownload refused');
  check('failed redownload keeps the flag', flagged7().length, 2);
  check('failed redownload re-enables the button', flaggedFor7('deleted one').querySelector('button.r-redownload').disabled, false);
  // a successful redownload submits the single track explicitly and
  // clears only its own flag.
  mock7.enqueueResp = null;
  flaggedFor7('deleted one').querySelector('button.r-redownload').click();
  await tick(100);
  const redownloadCalls = mock7.calls.filter(c => c.path === '/api/enqueue' && c.body.explicit);
  check('redownload payload is the explicit single track',
    JSON.stringify(redownloadCalls[redownloadCalls.length - 1].body),
    JSON.stringify({
      source: 'youtube', id: 'del1', title: 'deleted one',
      url: 'https://youtube.com/watch?v=del1',
      origin_url: 'https://youtube.com/watch?v=del1', explicit: true,
    }));
  check('successful redownload clears its flag', flaggedFor7('deleted one'), undefined);
  check('successful redownload keeps the other flag', flagged7().length, 1);
  check('successful redownload reports queued', status7(), 'queued: deleted one — watch it below.');
  // the next submission replaces the flags; present-only wording
  // carries no truncated tail and no deleted note.
  q7.value = 'https://www.youtube.com/playlist?list=present-only';
  go7.click();
  await tick(100);
  check('present-only status', status7(), 'queued 2 tracks from the playlist (3 already in the library).');
  check('next submission clears stale flags', flagged7().length, 0);
  // queueing one search result is an explicit single-track submit too.
  q7.value = 'tombstone';
  go7.click();
  await tick(150);
  const firstResultBtn = doc7.querySelector('#add-results .r-list li button');
  firstResultBtn.click();
  await tick(100);
  const searchQueueCalls = mock7.calls.filter(c => c.path === '/api/enqueue' && c.body.id === 'yt0');
  check('search queue payload is explicit',
    JSON.stringify(searchQueueCalls[searchQueueCalls.length - 1].body),
    JSON.stringify({
      source: 'youtube', id: 'yt0', title: 'yt track 0',
      url: 'https://example.com/yt0', explicit: true,
    }));
  dom7.window.__spaAdd.destroy();

  // ---- check 12: delegate status lines ----------------------------------
  // the html fixture has no #add-delegates (older embed markup), so
  // this also proves the js builds the container under the disk meter.
  const diskBody = { disk: { total_bytes: 30000000000, free_bytes: 13000000000 } };
  const mock8 = { queue: [], history: [], statusResp: () => ({ ...diskBody, delegates: delegatesFixture() }) };
  const dom8 = new JSDOM(html, { url: 'https://tunes.casuconsulto.click/add/', runScripts: 'dangerously' });
  dom8.window.fetch = makeFetch(mock8);
  dom8.window.eval(addJs);
  await tick(100);
  const doc8 = dom8.window.document;
  const delegatesEl8 = doc8.getElementById('add-delegates');
  check('delegate container built when markup predates it', !!delegatesEl8, true);
  check('delegate container sits under the disk meter',
    doc8.getElementById('add-disk').nextElementSibling, delegatesEl8);
  const delegateLines8 = [...doc8.querySelectorAll('#add-delegates .delegate-line')];
  check('one line per delegate', delegateLines8.length, 3);
  check('walled master line, with local until-time', delegateLines8[0].textContent,
    'master · online · youtube walled until ' + localHHMM(masterCooldownUntil) + ' · 0 active');
  check('healthy cloudzy line, only served sources', delegateLines8[1].textContent,
    'cloudzy · online · youtube healthy · soundcloud healthy · 1 active');
  check('offline vm line, no stale wall state', delegateLines8[2].textContent, 'vm · offline');
  check('offline line is dimmed', delegateLines8[2].classList.contains('offline'), true);
  check('walled segment carries the walled class',
    !!delegateLines8[0].querySelector('.delegate-wall.walled'), true);
  dom8.window.__spaAdd.destroy();

  // an older service without the delegates field renders nothing —
  // and the disk meter still works, i.e. nothing threw.
  const mock9 = { queue: [], history: [] }; // statusResp unset: disk only
  const dom9 = new JSDOM(html, { url: 'https://tunes.casuconsulto.click/add/', runScripts: 'dangerously' });
  dom9.window.fetch = makeFetch(mock9);
  dom9.window.eval(addJs);
  await tick(100);
  const doc9 = dom9.window.document;
  check('no delegates field renders no lines',
    doc9.querySelectorAll('#add-delegates .delegate-line').length, 0);
  check('no delegates field leaves the container empty',
    doc9.getElementById('add-delegates').textContent, '');
  check('no delegates field still renders the disk meter',
    doc9.querySelector('#add-disk p').textContent, 'disk: 13.0 gb free of 30.0 gb (57% used)');
  dom9.window.__spaAdd.destroy();

  // an empty delegates list renders nothing either; and a delegate
  // name carrying html metacharacters is escaped, never parsed
  // (suspect + cooldown wording rides along on the same line).
  const evilName = '<img src=x onerror="alert(1)">';
  const suspectCooldownUntil = '2026-12-12T11:45:00Z';
  const mock10 = {
    queue: [], history: [],
    statusResp: () => ({ ...diskBody, delegates: [{
      delegate_id: 'evil', name: evilName, online: true,
      sources: ['youtube', 'suno'], active_leases: 2, is_zero: false,
      wall: {
        youtube: { state: 'suspect', streak: 2, cooldown_until: null },
        suno: { state: 'cooldown', streak: 4, cooldown_until: suspectCooldownUntil },
      },
    }] }),
  };
  const dom10 = new JSDOM(html, { url: 'https://tunes.casuconsulto.click/add/', runScripts: 'dangerously' });
  dom10.window.fetch = makeFetch(mock10);
  dom10.window.eval(addJs);
  await tick(100);
  const doc10 = dom10.window.document;
  const evilLine = doc10.querySelector('#add-delegates .delegate-line');
  check('suspect + cooldown line wording', evilLine.textContent,
    evilName + ' · online · youtube suspect (streak 2) · suno cooldown until '
    + localHHMM(suspectCooldownUntil) + ' · 2 active');
  check('delegate name html is not parsed', doc10.querySelector('#add-delegates img'), null);
  check('delegate name is escaped in the markup',
    doc10.getElementById('add-delegates').innerHTML.includes('&lt;img'), true);
  dom10.window.__spaAdd.destroy();

  const mock11 = { queue: [], history: [], statusResp: () => ({ ...diskBody, delegates: [] }) };
  const dom11 = new JSDOM(html, { url: 'https://tunes.casuconsulto.click/add/', runScripts: 'dangerously' });
  dom11.window.fetch = makeFetch(mock11);
  dom11.window.eval(addJs);
  await tick(100);
  check('empty delegates list renders no lines',
    dom11.window.document.querySelectorAll('#add-delegates .delegate-line').length, 0);
  dom11.window.__spaAdd.destroy();

  // ---- the built standalone page is self-contained ----------------------
  if (fs.existsSync(standalonePath)) {
    const page = fs.readFileSync(standalonePath, 'utf8');
    check('standalone page has the minimal header', page.includes('mini-head'), true);
    check('standalone page has the service url baked in', page.includes('data-service="https://add.casuconsulto.click"'), true);
    check('standalone page loads its own add.js', page.includes('<script src="add.js">'), true);
    check('standalone page loads its own add.css', page.includes('href="add.css"'), true);
    check('standalone page has no index-player.js', page.includes('index-player.js'), false);
    check('standalone page has no player now-bar', page.includes('nowbar'), false);
    check('standalone page has no player stylesheet', page.includes('/assets/style.css'), false);
    check('standalone page has no player chrome', page.includes('player_chrome'), false);
    check('standalone page queue list has the tracks class', page.includes('id="add-queue-list" class="tracks"'), true);
    check('standalone page has the history list', page.includes('id="add-history-list"'), true);
    check('standalone page has the clear-done button', page.includes('id="add-clear-done"'), true);
    check('standalone page has the skipped-deleted container', page.includes('id="add-skipped-deleted"'), true);
    check('standalone page has the delegates container', page.includes('id="add-delegates"'), true);
  } else {
    console.log('SKIP standalone page checks — no built page at', standalonePath, '(run ui/build-standalone.py first)');
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})().catch(e => { console.error(e); process.exit(2); });
