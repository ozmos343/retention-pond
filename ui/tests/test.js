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
    <div id="add-results"></div>
    <ul id="add-queue-list"></ul>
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

function makeFetch() {
  return async (url, opts) => {
    const u = String(url);
    const ok = (body, status = 200) => ({ ok: status < 300, status, json: async () => body });
    if (u.includes('/api/status')) return ok({ disk: { total_bytes: 30000000000, free_bytes: 13000000000 } });
    if (u.includes('/api/library.json')) return ok(libraryFixture);
    if (u.includes('/api/queue')) return ok({ jobs: [] });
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
      const p = body.playlist_url || '';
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
  dom.window.fetch = makeFetch();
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
  dom.window.__spaAdd.destroy();

  // ---- standalone mode: no registry, rows link to the mp3s --------------
  const dom2 = new JSDOM(html, { url: 'https://tunes-add-page.vercel.app/', runScripts: 'dangerously' });
  dom2.window.fetch = makeFetch();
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
  } else {
    console.log('SKIP standalone page checks — no built page at', standalonePath, '(run ui/build-standalone.py first)');
  }

  console.log(`\n${pass} passed, ${fail} failed`);
  process.exit(fail ? 1 : 0);
})().catch(e => { console.error(e); process.exit(2); });
