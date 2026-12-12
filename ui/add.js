// assets/add.js — the /add page: one omni-box (type to search youtube
// + soundcloud, or paste a link to download it — suno is link-only),
// queue downloads on the tunes-add service (EC2), watch the download
// queue, live disk space, and one status line per download delegate
// (master + remotes: online/offline, per-source wall state, active
// leases — the 2am "is anything downloading, and if not why" answer).
// the service url comes from the page's
// data-service attribute (baked by build.py from ADD_SERVICE_URL). auth is a
// passcode session cookie from the service (/api/login) — the page
// prompts once and stays logged in on this device. nothing here touches
// the play log or the library index; downloads land in the library via
// the service's library.json, picked up by build.py on the next build.
//
// spa shape: initAdd() starts the page (disk poll, queue poll, library
// refresh, auth check) and destroy() stops both polls — the timers are
// the only thing that outlives the swapped-out nodes, so clearing them
// is the whole teardown. the script auto-runs on a full load; the
// player calls window.__spaAdd.init() after an in-app navigation to
// /add, and .destroy() when navigating away.
//
// two consumers, one file: la.playa embeds this page (the player's row
// registry, window.__playerRegisterRows, is present, so recently-added
// rows link to /track/... and play inline) and the standalone page
// serves it on its own (no registry, so the same rows link straight to
// the mp3s). the row markup is decided at render time from whether the
// registry exists — no config flag, no second client to drift. the
// same rule covers the download queue's done rows (they play through
// the same anchor + registry path) and the queue list itself carries
// class "tracks" so the player's delegated tap handler wires it.
// recently-added rows also carry a delete button (confirm, then
// POST /api/delete) and queued/downloading/tagging rows a cancel
// button (POST /api/cancel) — both surfaces, same code. done jobs
// leave the queue after ~1h into a download-history list (GET
// /api/history), with a "clear done" button that moves them there at
// once (POST /api/clear-done) — history rows play through the same
// anchor path and carry the same delete button while their track is
// still in the library, or carry no play control (and no delete
// button) when the track was already deleted from the library.
// a playlist submission queues one batch of at most 200: the status
// line says how many were truncated past the batch (submit again to
// queue the next batch) and how many were already present, and
// tracks that were previously downloaded and deleted come back as
// flagged rows with a redownload button instead of being silently
// re-queued — redownloading one is an explicit single-track submit.
(function () {
  var currentDestroy = null;
  function initAdd() {
    if (currentDestroy) return; // already running on this page
    var root = document.getElementById('add');
    if (!root) return;
  var SERVICE = (root.getAttribute('data-service') || '').replace(/\/+$/, '');
  if (!SERVICE) return;

  var diskEl = document.getElementById('add-disk');
  var passEl = document.getElementById('add-pass');
  var passInput = document.getElementById('add-passcode');
  var passErr = document.getElementById('add-pass-err');
  var loginBtn = document.getElementById('add-login');
  var mainEl = document.getElementById('add-main');
  var qInput = document.getElementById('add-q');
  var goBtn = document.getElementById('add-go');
  var selBar = document.getElementById('add-selbar');
  var selCount = document.getElementById('add-sel-count');
  var selQueueBtn = document.getElementById('add-sel-queue');
  var selCancelBtn = document.getElementById('add-sel-cancel');
  var selectToggle = document.getElementById('add-select-toggle');
  var statusEl = document.getElementById('add-status');
  var resultsEl = document.getElementById('add-results');
  var queueEl = document.getElementById('add-queue-list');
  var clearDoneBtn = document.getElementById('add-clear-done');
  var historyEl = document.getElementById('add-history-list');
  // flagged previously-deleted rows from the last playlist submission
  // render here. the fragment (add.html) carries the container; build
  // it if an older embed's markup predates it, right under the status
  // line where the submission result is reported.
  var skippedEl = document.getElementById('add-skipped-deleted');
  if (!skippedEl && statusEl && statusEl.parentNode) {
    skippedEl = document.createElement('div');
    skippedEl.id = 'add-skipped-deleted';
    statusEl.parentNode.insertBefore(skippedEl, statusEl.nextSibling);
  }
  // delegate status lines render here, right under the disk meter.
  // same deal as skippedEl: the fragment carries the container, build
  // it if an older embed's markup predates it.
  var delegatesEl = document.getElementById('add-delegates');
  if (!delegatesEl && diskEl && diskEl.parentNode) {
    delegatesEl = document.createElement('div');
    delegatesEl.id = 'add-delegates';
    diskEl.parentNode.insertBefore(delegatesEl, diskEl.nextSibling);
  }

  var authed = false;
  var queueTimer = null;
  var diskTimer = null;

  function gb(n) {
    return (n / 1e9).toFixed(1) + ' gb';
  }
  function fmtDur(s) {
    s = Math.max(0, Math.floor(s || 0));
    return Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2);
  }
  function setStatus(msg) {
    if (statusEl) statusEl.textContent = msg || '';
  }
  function svc(path, opts) {
    opts = opts || {};
    opts.credentials = 'include';
    return fetch(SERVICE + path, opts);
  }

  // ---- disk + delegates (public endpoint, no auth needed) ---------------
  // /api/status carries the disk meter and, on newer services, a
  // delegates list: delegate-zero is the master's own workers
  // (is_zero, name "master"), the rest are remote download delegates.
  // one line each, under the disk meter, answering "is anything
  // downloading and if not why" at a glance:
  //   master · online · youtube walled until 03:12 · 0 active
  //   cloudzy · online · youtube healthy · soundcloud healthy · 1 active
  //   vm · offline
  // only the sources a delegate serves are shown, in the order the
  // service lists delegates and sources. walled/cooldown show the
  // local HH:MM the cooldown ends; suspect shows its streak. an
  // offline delegate is listed dimmed with its wall state and active
  // count omitted — both would be stale, and "offline" is the whole
  // story. no delegates field (older service) or an empty list
  // renders nothing at all: no empty box, the page as it was. names
  // are operator-created but still untrusted text, so every
  // delegate-supplied string goes through escHtml.
  function fmtUntil(iso) {
    var t = new Date(iso);
    if (isNaN(t.getTime())) return '';
    return ('0' + t.getHours()).slice(-2) + ':' + ('0' + t.getMinutes()).slice(-2);
  }
  function wallSegment(source, w) {
    var src = String(source).toLowerCase();
    if (!w || !w.state) return { text: src, cls: '' };
    var state = String(w.state).toLowerCase();
    var text = src + ' ' + state;
    if (state === 'suspect' && typeof w.streak === 'number') {
      text += ' (streak ' + w.streak + ')';
    }
    if ((state === 'walled' || state === 'cooldown') && w.cooldown_until) {
      var until = fmtUntil(w.cooldown_until);
      if (until) text += ' until ' + until;
    }
    // only the states worth scanning for get a colour; healthy (and
    // anything unrecognised) stays plain .sub grey.
    var cls = (state === 'walled' || state === 'cooldown' || state === 'suspect')
      ? ' delegate-wall ' + state : '';
    return { text: text, cls: cls };
  }
  function renderDelegates(delegates) {
    if (!delegatesEl) return;
    if (!Array.isArray(delegates) || !delegates.length) {
      delegatesEl.innerHTML = '';
      return;
    }
    delegatesEl.innerHTML = delegates.map(function (d) {
      d = d || {};
      var name = d.name || d.delegate_id || 'delegate';
      var html = '<p class="delegate-line' + (d.online ? '' : ' offline') + '">'
        + '<span class="delegate-name">' + escHtml(name) + '</span>'
        + ' · ' + (d.online ? 'online' : 'offline');
      if (d.online) {
        var wall = d.wall || {};
        (Array.isArray(d.sources) ? d.sources : []).forEach(function (source) {
          var seg = wallSegment(source, wall[source]);
          html += ' · <span class="delegate-source' + seg.cls + '">'
            + escHtml(seg.text) + '</span>';
        });
        var active = typeof d.active_leases === 'number' ? d.active_leases : 0;
        html += ' · ' + active + ' active';
      }
      return html + '</p>';
    }).join('');
  }
  function refreshDisk() {
    svc('/api/status').then(function (r) { return r.json(); }).then(function (d) {
      if (!d) return;
      renderDelegates(d.delegates);
      if (!diskEl || !d.disk) return;
      var total = d.disk.total_bytes || 0;
      var free = d.disk.free_bytes || 0;
      var used = total - free;
      var pct = total ? Math.round((used / total) * 100) : 0;
      var p = diskEl.querySelector('p');
      var bar = diskEl.querySelector('.bar i');
      if (p) p.textContent = 'disk: ' + gb(free) + ' free of ' + gb(total) + ' (' + pct + '% used)';
      if (bar) bar.style.width = pct + '%';
    }).catch(function () {
      // the disk line says unreachable; the delegate lines keep their
      // last known state rather than flickering away on one bad poll.
      var p = diskEl && diskEl.querySelector('p');
      if (p) p.textContent = 'disk: service unreachable — check the box.';
    });
  }

  // ---- auth -------------------------------------------------------------
  function showPass() {
    authed = false;
    if (passEl) passEl.hidden = false;
    if (mainEl) mainEl.hidden = true;
    if (queueTimer) { clearInterval(queueTimer); queueTimer = null; }
    if (passInput) passInput.focus();
  }
  function showMain() {
    authed = true;
    if (passEl) passEl.hidden = true;
    if (passErr) passErr.hidden = true;
    if (mainEl) mainEl.hidden = false;
    refreshQueue();
    refreshHistory();
    if (!queueTimer) queueTimer = setInterval(refreshQueue, 2000);
  }
  function checkAuth() {
    svc('/api/queue').then(function (r) {
      if (r.status === 401) { showPass(); return; }
      if (!r.ok) throw new Error('queue check failed');
      showMain();
    }).catch(function () { showPass(); });
  }
  // real <form> now (named password field + username field, so
  // bitwarden sees a complete login form). submit runs the login;
  // the form never posts natively.
  var loginForm = document.getElementById('add-login-form');
  if (loginForm) loginForm.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var code = (passInput.value || '').trim();
    if (!code) return;
    loginBtn.disabled = true;
    svc('/api/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ passcode: code }),
    }).then(function (r) {
      loginBtn.disabled = false;
      if (r.status === 401) {
        if (passErr) passErr.hidden = false;
        if (passInput) { passInput.value = ''; passInput.focus(); }
        return;
      }
      if (!r.ok) throw new Error('login failed');
      passInput.value = '';
      showMain();
    }).catch(function () {
      loginBtn.disabled = false;
      if (passErr) passErr.hidden = false;
    });
  });

  // ---- omni-box ---------------------------------------------------------
  // one input, one button. the input decides: a pasted url (or a bare
  // suno clip id) is queued as a download — the service sorts out the
  // source from the host. plain text searches youtube AND soundcloud
  // in parallel and shows the two result lists separately, paged 10
  // at a time with a load-more button per section. suno is link-only:
  // suno search is auth-gated (501), so text search never asks suno.
  var PAGE = 10;
  function looksLikeUrl(q) {
    return /^https?:\/\//i.test(q);
  }
  function looksLikeSunoId(q) {
    return /^[0-9a-f-]{36}$/i.test(q);
  }
  function inferSource(q) {
    var u = (q || '').toLowerCase();
    if (u.indexOf('suno.com') > -1) return 'suno';
    if (u.indexOf('soundcloud.com') > -1) return 'soundcloud';
    if (u.indexOf('youtube.com') > -1 || u.indexOf('youtu.be') > -1) return 'youtube';
    if (looksLikeSunoId(q)) return 'suno';
    return 'youtube';
  }

  // the noun for a pasted collection: a suno album says "from the album",
  // a soundcloud set says "from the set", a youtube/suno playlist says
  // "from the playlist". a single track never gets a suffix, and a
  // collection the url shape can't name falls back to "playlist".
  function collectionKind(q, source) {
    var u = (q || '').toLowerCase();
    if (u.indexOf('suno.com/album/') > -1) return 'album';
    if (u.indexOf('soundcloud.com') > -1 && u.indexOf('/sets/') > -1) return 'set';
    if (u.indexOf('suno.com/playlist/') > -1) return 'playlist';
    if (source === 'youtube' && u.indexOf('list=') > -1) return 'playlist';
    return 'playlist';
  }

  // per-source search state: the query, how many shown, whether the
  // last page was full (more to load), the section nodes.
  var sections = {
    youtube: { query: '', offset: 0, hasMore: false, loading: false, listEl: null, moreBtn: null },
    soundcloud: { query: '', offset: 0, hasMore: false, loading: false, listEl: null, moreBtn: null },
  };
  // every rendered result, keyed source:id — the multi-select set
  // points here so a batch queue needs no dom lookup.
  var rendered = {};
  // multi-select: a map of key (source:id) -> item. queue-only, never
  // a playlist — this is for grabbing several results at once.
  var selectMode = false;
  var selected = {};

  function selKey(source, id) { return source + ':' + id; }

  function doSearch() {
    if (!authed) return;
    var q = (qInput.value || '').trim();
    if (!q) return;
    if (looksLikeUrl(q) || looksLikeSunoId(q)) {
      enqueueUrl(q);
      return;
    }
    doTextSearch(q);
  }
  if (goBtn) goBtn.addEventListener('click', doSearch);
  if (qInput) qInput.addEventListener('keydown', function (ev) {
    if (ev.key === 'Enter') doSearch();
  });

  // ---- pasted url / bare clip id ---------------------------------------
  // one pasted suno song / playlist / album, soundcloud set, youtube
  // video / playlist, or a bare suno clip id queues its tracks. the
  // service answers errors in the body (not a suno url, playlist
  // lookup failed, ...) — show those instead of a misleading
  // "queued 0 tracks". the input clears on success and stays on error
  // so the url can be fixed.
  //
  // a collection queues one batch of at most 200 tracks per
  // submission. the response says what did not queue: truncated is
  // how many are left past this batch (submitting the same link
  // again queues the next batch — present/deleted tracks are
  // filtered first, so resubmitting advances), skipped_present is
  // how many are already in the library, and skipped_deleted lists
  // tracks that were downloaded before and deliberately deleted.
  // deleted tracks are NOT re-queued by a playlist submission: each
  // one renders as a flagged row with its own redownload button, so
  // bringing one back is always an explicit single-track choice.
  function enqueueUrl(q) {
    var source = inferSource(q);
    goBtn.disabled = true;
    setStatus('reading the link…');
    svc('/api/enqueue', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source: source, playlist_url: q }),
    }).then(function (r) {
      if (r.status === 401) { showPass(); throw new Error('auth'); }
      return r.json().then(function (d) { return { status: r.status, body: d }; });
    }).then(function (res) {
      goBtn.disabled = false;
      var d = res.body || {};
      if (d.error) {
        setStatus(d.error);
      } else {
        var n = d.queued || 0;
        // skipped_present is the precise count; older responses only
        // carry the lumped skipped. never add the two together.
        var present = typeof d.skipped_present === 'number' ? d.skipped_present : (d.skipped || 0);
        var deleted = Array.isArray(d.skipped_deleted) ? d.skipped_deleted : [];
        var truncated = d.truncated || 0;
        var kind = collectionKind(q, source);
        var msg = 'queued ' + n + ' track' + (n === 1 ? '' : 's');
        if (n !== 1) msg += ' from the ' + kind;
        var notes = [];
        if (present) notes.push(present + ' already in the library');
        if (deleted.length) notes.push(deleted.length + ' previously deleted — flagged below');
        if (notes.length) msg += ' (' + notes.join('; ') + ')';
        if (truncated) {
          msg += ' — ' + truncated + ' more in this ' + kind
            + '; submit again to queue the next batch';
        }
        setStatus(msg + '.');
        renderSkippedDeleted(deleted);
        if (qInput) qInput.value = '';
      }
      refreshQueue();
    }).catch(function (e) {
      goBtn.disabled = false;
      if (e && e.message === 'auth') return;
      setStatus('could not read that link — check the url.');
    });
  }

  // the flagged previously-deleted rows from the last playlist
  // submission. each submission replaces the list (an empty list
  // clears it); a row leaves only when its redownload succeeds, so a
  // failed redownload keeps the flag up for another try.
  function renderSkippedDeleted(items) {
    if (!skippedEl) return;
    skippedEl.innerHTML = '';
    if (!items.length) return;
    var ul = document.createElement('ul');
    ul.className = 'r-deleted-list';
    items.forEach(function (it) {
      var li = document.createElement('li');
      li.className = 'r-deleted-row';
      var name = document.createElement('span');
      name.className = 'r-deleted-name';
      name.textContent = (it.title || it.id) + (it.source ? ' · ' + it.source : '')
        + ' — previously downloaded, deleted — redownload?';
      li.appendChild(name);
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'r-redownload';
      b.textContent = 'redownload';
      b.addEventListener('click', function () { redownload(it, b, li); });
      li.appendChild(b);
      ul.appendChild(li);
    });
    skippedEl.appendChild(ul);
  }

  // redownloading a flagged track is an explicit single-track
  // submission: the same payload shape as queueing one search result
  // (source / id / title / url), with url set to the track's
  // origin_url, plus explicit:true so the service bypasses the
  // deleted-track skip that a playlist submission honours. the
  // origin_url is also sent under its own name, as the service
  // reports it in skipped_deleted. on success the flag clears; on
  // failure the service's error shows verbatim and the flag stays.
  function redownload(it, btn, li) {
    if (!authed) return;
    btn.disabled = true;
    btn.textContent = 'queuing…';
    svc('/api/enqueue', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        source: it.source,
        id: it.id,
        title: it.title,
        url: it.origin_url || null,
        origin_url: it.origin_url || null,
        explicit: true,
      }),
    }).then(function (r) {
      if (r.status === 401) { showPass(); throw new Error('auth'); }
      return r.json().then(function (d) { return { status: r.status, body: d }; });
    }).then(function (res) {
      var d = res.body || {};
      if (d.error) {
        setStatus(d.error);
        btn.disabled = false;
        btn.textContent = 'redownload';
        return;
      }
      if (li && li.parentNode) li.parentNode.removeChild(li);
      if (skippedEl && !skippedEl.querySelector('.r-deleted-row')) skippedEl.innerHTML = '';
      if (d.status === 'already') {
        setStatus('already in the library — not queued again.');
      } else {
        setStatus('queued: ' + (it.title || it.id) + ' — watch it below.');
      }
      refreshQueue();
    }).catch(function (e) {
      if (e && e.message === 'auth') { btn.disabled = false; btn.textContent = 'redownload'; return; }
      btn.disabled = false;
      btn.textContent = 'redownload';
      setStatus('could not queue it — try again.');
    });
  }

  // the results header ("10 youtube · 10 soundcloud — tap one to queue
  // it…") always says how many rows are actually shown. counts come from
  // the dom, not the page sizes — dedup eats boundary repeats, so page
  // sizes lie. set when the first pages land and re-set on every
  // load-more page.
  function refreshResultsHeader() {
    var parts = [];
    ['youtube', 'soundcloud'].forEach(function (source) {
      var st = sections[source];
      if (!st.listEl) return;
      var n = st.listEl.querySelectorAll('li:not(.r-empty)').length;
      if (n) parts.push(n + ' ' + source);
    });
    if (parts.length) setStatus(parts.join(' · ') + ' — tap one to queue it, or select several.');
  }

  // ---- text search: youtube + soundcloud, separately -------------------
  function doTextSearch(q) {
    goBtn.disabled = true;
    setStatus('searching youtube + soundcloud…');
    resultsEl.innerHTML = '';
    rendered = {};
    exitSelectMode();
    var done = 0;
    var totals = { youtube: 0, soundcloud: 0 };
    var errors = [];
    ['youtube', 'soundcloud'].forEach(function (source) {
      var st = sections[source];
      st.query = q;
      st.offset = 0;
      st.hasMore = false;
      st.loading = false;
      fetchSearchPage(source, 0).then(function (res) {
        done += 1;
        if (res.error && res.error !== 'auth') { errors.push(source + ': ' + res.error); }
        else if (!res.error) { totals[source] = res.items.length; }
        if (done === 2) {
          goBtn.disabled = false;
          var parts = [];
          if (totals.youtube) parts.push(totals.youtube + ' youtube');
          if (totals.soundcloud) parts.push(totals.soundcloud + ' soundcloud');
          if (parts.length) {
            refreshResultsHeader();
            if (selectToggle) selectToggle.hidden = false;
          } else {
            setStatus(errors.length ? errors.join(' — ') : 'no results for "' + q + '".');
          }
        }
      });
    });
  }

  // one page of one source's search. returns {items} or {error}.
  // a full page means there may be more — the load-more button shows
  // until a short page comes back.
  function fetchSearchPage(source, offset) {
    var st = sections[source];
    st.loading = true;
    updateMoreBtn(source);
    return svc('/api/search?q=' + encodeURIComponent(st.query)
      + '&source=' + encodeURIComponent(source)
      + '&offset=' + offset + '&limit=' + PAGE)
      .then(function (r) {
        if (r.status === 401) { showPass(); throw new Error('auth'); }
        return r.json().then(function (d) { return { status: r.status, body: d }; });
      }).then(function (res) {
        st.loading = false;
        if (res.status === 429) return { error: 'rate-limited right now — wait a bit and try again.' };
        if (res.body && res.body.error) return { error: res.body.error };
        var items = Array.isArray(res.body) ? res.body : ((res.body && res.body.results) || []);
        renderSearchItems(source, items, offset > 0);
        if (offset > 0) refreshResultsHeader();
        st.offset = offset + items.length;
        st.hasMore = items.length === PAGE;
        updateMoreBtn(source);
        return { items: items };
      }).catch(function (e) {
        st.loading = false;
        updateMoreBtn(source);
        if (e && e.message === 'auth') return { error: 'auth' };
        return { error: 'search failed — the service may be down.' };
      });
  }

  function sectionEls(source) {
    var st = sections[source];
    if (st.listEl) return st;
    var sec = document.createElement('section');
    sec.className = 'r-sec';
    var h = document.createElement('h3');
    h.textContent = source;
    sec.appendChild(h);
    var ul = document.createElement('ul');
    ul.className = 'r-list';
    sec.appendChild(ul);
    var more = document.createElement('button');
    more.type = 'button';
    more.className = 'r-more';
    more.textContent = 'load more';
    more.hidden = true;
    more.addEventListener('click', function () { loadMore(source); });
    sec.appendChild(more);
    resultsEl.appendChild(sec);
    st.listEl = ul;
    st.moreBtn = more;
    return st;
  }

  function updateMoreBtn(source) {
    var st = sections[source];
    if (!st.moreBtn) return;
    st.moreBtn.hidden = !st.hasMore;
    st.moreBtn.disabled = !!st.loading;
    st.moreBtn.textContent = st.loading ? 'loading…' : 'load more';
  }

  function loadMore(source) {
    var st = sections[source];
    if (!st || st.loading || !st.hasMore) return;
    fetchSearchPage(source, st.offset);
  }

  function renderSearchItems(source, items, append) {
    var st = sectionEls(source);
    if (!append) st.listEl.innerHTML = '';
    if (!items.length && !append) {
      var empty = document.createElement('li');
      empty.className = 'r-empty';
      empty.textContent = 'no ' + source + ' results.';
      st.listEl.appendChild(empty);
      return;
    }
    items.forEach(function (it) {
      var key = selKey(source, it.id);
      // search results shift between fresh searches (no cursor), so a
      // page boundary can repeat one row — skip keys already shown.
      if (rendered[key]) return;
      rendered[key] = { source: source, id: it.id, title: it.title || it.id, url: it.url || it.webpage_url || null };
      var li = document.createElement('li');
      li.setAttribute('data-key', key);
      if (selected[key]) li.classList.add('sel');
      if (it.thumbnail) {
        var img = document.createElement('img');
        img.src = it.thumbnail;
        img.alt = '';
        img.loading = 'lazy';
        li.appendChild(img);
      }
      var meta = document.createElement('div');
      meta.className = 'r-meta';
      var t = document.createElement('div');
      t.className = 'r-title';
      t.textContent = it.title || it.id;
      var sub = document.createElement('div');
      sub.className = 'r-sub';
      sub.textContent = (it.uploader || '') + (it.duration ? ' · ' + fmtDur(it.duration) : '');
      meta.appendChild(t);
      meta.appendChild(sub);
      li.appendChild(meta);
      var b = document.createElement('button');
      b.type = 'button';
      b.textContent = 'queue';
      b.addEventListener('click', function () { enqueue(rendered[key], source, b); });
      li.appendChild(b);
      li.addEventListener('click', function (ev) {
        if (!selectMode) return;
        if (ev.target.closest('button')) return;
        toggleSelected(key, li);
      });
      st.listEl.appendChild(li);
    });
  }

  // ---- enqueue: one result, or a batch from multi-select ---------------
  // the service takes one job per call; a batch is one call per item.
  // tapping queue on one result is an explicit single-track choice,
  // so it sends explicit:true — a track that was downloaded before
  // and deleted queues again instead of being skipped the way a
  // playlist submission skips it. a multi-select batch is bulk, not
  // single-track consent: it sends no explicit flag, so previously
  // deleted picks come back 'deleted' and get flagged for an
  // individual redownload click instead of silently re-queuing.
  // returns a promise of 'queued' | 'already' | 'deleted' | 'failed'.
  function enqueueItem(it, source, explicit) {
    var body = {
      source: source,
      id: it.id,
      title: it.title,
      url: it.url || null,
    };
    if (explicit) body.explicit = true;
    return svc('/api/enqueue', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(function (r) {
      if (r.status === 401) { showPass(); throw new Error('auth'); }
      return r.json();
    }).then(function (d) {
      if (d && d.status === 'already') return 'already';
      if (d && d.status === 'deleted') return 'deleted';
      return 'queued';
    }).catch(function (e) {
      if (e && e.message === 'auth') throw e;
      return 'failed';
    });
  }

  function enqueue(it, source, btn) {
    if (!authed) return;
    btn.disabled = true;
    btn.textContent = 'queuing…';
    enqueueItem(it, source, true).then(function (out) {
      if (out === 'already') {
        btn.textContent = 'in library';
        setStatus('already in the library — not queued again.');
      } else if (out === 'queued') {
        btn.textContent = 'queued';
        setStatus('queued: ' + (it.title || it.id) + ' — watch it below.');
      } else {
        btn.disabled = false;
        btn.textContent = 'queue';
        setStatus('could not queue it — try again.');
      }
      refreshQueue();
    }).catch(function () { /* auth: showPass already ran */ });
  }

  // ---- multi-select on results -----------------------------------------
  // queue-only: pick several results across both sections, queue them
  // all at once. this is deliberately NOT playlist creation — it is
  // for when oz wants the tracks in the download queue without
  // building a playlist. per-result queue buttons keep working.
  function updateSelBar() {
    var n = Object.keys(selected).length;
    if (selCount) selCount.textContent = n + ' selected';
    if (selQueueBtn) selQueueBtn.disabled = n === 0;
  }
  function enterSelectMode() {
    selectMode = true;
    if (selBar) selBar.hidden = false;
    if (selectToggle) selectToggle.hidden = true;
    updateSelBar();
  }
  function exitSelectMode() {
    selectMode = false;
    selected = {};
    if (selBar) selBar.hidden = true;
    if (selectToggle) selectToggle.hidden = !resultsEl.hasChildNodes();
    Array.prototype.forEach.call(
      document.querySelectorAll('#add-results .r-list li.sel'),
      function (li) { li.classList.remove('sel'); });
    updateSelBar();
  }
  function toggleSelected(key, li) {
    if (selected[key]) {
      delete selected[key];
      if (li) li.classList.remove('sel');
    } else {
      if (!rendered[key]) return;
      selected[key] = rendered[key];
      if (li) li.classList.add('sel');
    }
    updateSelBar();
  }
  if (selectToggle) selectToggle.addEventListener('click', function () {
    if (!authed) return;
    enterSelectMode();
  });
  if (selCancelBtn) selCancelBtn.addEventListener('click', function () {
    exitSelectMode();
  });
  if (selQueueBtn) selQueueBtn.addEventListener('click', function () {
    if (!authed) return;
    var keys = Object.keys(selected);
    if (!keys.length) return;
    selQueueBtn.disabled = true;
    selQueueBtn.textContent = 'queuing…';
    setStatus('queuing ' + keys.length + ' track' + (keys.length === 1 ? '' : 's') + '…');
    var picked = keys.map(function (k) { return selected[k]; });
    Promise.all(picked.map(function (it) {
      return enqueueItem(it, it.source, false);
    })).then(function (outs) {
      var queued = outs.filter(function (o) { return o === 'queued'; }).length;
      var already = outs.filter(function (o) { return o === 'already'; }).length;
      var deletedItems = picked.filter(function (it, i) { return outs[i] === 'deleted'; });
      var failed = outs.length - queued - already - deletedItems.length;
      var msg = 'queued ' + queued + ' track' + (queued === 1 ? '' : 's');
      var notes = [];
      if (already) notes.push(already + ' already in the library');
      if (deletedItems.length) {
        notes.push(deletedItems.length + ' previously deleted — flagged below');
      }
      if (notes.length) msg += ' (' + notes.join('; ') + ')';
      if (failed) msg += ' — ' + failed + ' failed, try them again';
      setStatus(msg + '.');
      renderSkippedDeleted(deletedItems.map(function (it) {
        return { id: it.id, title: it.title, source: it.source, origin_url: it.url || null };
      }));
      keys.forEach(function (k, i) {
        var btn = resultsEl.querySelector('li[data-key="' + k + '"] button');
        if (!btn || outs[i] === 'deleted' || outs[i] === 'failed') return;
        btn.textContent = outs[i] === 'already' ? 'in library' : 'queued';
        btn.disabled = true;
      });
      exitSelectMode();
      selQueueBtn.textContent = 'queue selected';
      refreshQueue();
    }).catch(function () {
      selQueueBtn.disabled = false;
      selQueueBtn.textContent = 'queue selected';
      setStatus('could not queue them — try again.');
    });
  });

  // ---- recently added (live: the build-time list goes stale) ------------
  // the /add page's "recently added" list is baked at build time, so it
  // says "nothing added yet" until the next rebuild even when downloads
  // have landed. refresh it from the service's public library.json so a
  // download shows up here right away. in the la.playa embed the rows
  // reuse the track_li markup (a.t + data-*), so the player registry
  // picks them up via window.__playerRegisterRows and they play inline
  // like the rest. on the standalone page there is no registry, so the
  // same rows link straight to the mp3 (data-* + the /track/ href are
  // only rendered when the registry exists to use them).
  var recentEl = document.getElementById('add-recent');
  var recentCountEl = document.getElementById('add-recent-count');
  var lastDone = -1;
  // the library, keyed by library id — the download queue's done rows
  // look their entry up here for the play control (the job itself
  // carries only source + origin_id, no audio url).
  var libraryById = {};
  // decided once per refresh: inline playback is available exactly when
  // the player's row registry is present. no config flag to drift.
  function canPlayInline() {
    return typeof window.__playerRegisterRows === 'function';
  }
  function escHtml(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function slugFor(e) {
    var prefix = { youtube: 'yt-', soundcloud: 'sc-', suno: 'suno-' }[e.source] || '';
    var raw = String(e.id || '').split(':').slice(1).join(':');
    return prefix + raw;
  }
  // the library id for a queue job: same prefix scheme as the service
  // writes into library.json (yt: / sc: / suno: + origin id).
  function libIdFor(job) {
    var prefix = { youtube: 'yt:', soundcloud: 'sc:', suno: 'suno:' }[job.source] || '';
    return prefix + (job.origin_id || '');
  }
  // one track anchor, shared by the recently-added list and the done
  // rows of the download queue — the two must never drift apart.
  // embed: /track/<slug>/ + data-* for the player registry, so the row
  // plays inline. standalone: the mp3 url itself, nothing else.
  function trackAnchorHtml(e) {
    var dur = Math.max(0, Math.floor(e.duration || 0));
    var durStr = Math.floor(dur / 60) + ':' + ('0' + (dur % 60)).slice(-2);
    var clip = e.source === 'suno' ? String(e.id || '').split(':').slice(1).join(':') : '';
    var inline = canPlayInline();
    var href = inline ? '/track/' + escHtml(slugFor(e)) + '/' : escHtml(e.audio_url || '');
    var attrs = inline ? (' data-id="' + escHtml(e.id) + '"'
      + ' data-url="' + escHtml(e.audio_url) + '"'
      + ' data-dur="' + (dur * 1000) + '"'
      + ' data-artist="' + escHtml(e.artist) + '"'
      + ' data-source="' + escHtml(e.source) + '"'
      + (clip ? ' data-suno-clip="' + escHtml(clip) + '"' : '')
      + (e.album ? ' data-album="' + escHtml(e.album) + '"' : '')
      + (e.cover_url ? ' data-cover="' + escHtml(e.cover_url) + '"' : '')) : '';
    return '<a class="t has-artist" href="' + href + '"' + attrs + '>'
      + '<span class="t-title">' + escHtml(e.title) + '</span>'
      + '<span class="t-artist">' + escHtml(e.artist) + '</span>'
      + '<span class="src">' + escHtml(e.source) + '</span>'
      + '<span class="dur">[' + durStr + ']</span></a>';
  }
  function updateRecentCount() {
    if (!recentCountEl) return;
    var n = recentEl ? recentEl.querySelectorAll('li a.t').length : 0;
    recentCountEl.textContent = '(' + n + ' track' + (n === 1 ? '' : 's') + ')';
  }
  function refreshLibrary() {
    if (!recentEl) return;
    svc('/api/library.json').then(function (r) {
      if (!r.ok) throw new Error('library fetch failed');
      return r.json();
    }).then(function (lib) {
      var sorted = (Array.isArray(lib) ? lib : []).slice().sort(function (a, b) {
        return String(b.added_at || '').localeCompare(String(a.added_at || ''));
      });
      // recently-added shows the newest 50, but the id map keeps the
      // whole library: a history (or done queue) row whose track is
      // older than the newest 50 is still in the library, and still
      // gets its play anchor and delete button.
      var items = sorted.slice(0, 50);
      libraryById = {};
      sorted.forEach(function (e) { libraryById[e.id] = e; });
      if (!items.length) {
        recentEl.innerHTML = '<li><span class="sub">nothing added yet — search above and queue a track.</span></li>';
      } else {
        recentEl.innerHTML = items.map(function (e) {
          return '<li data-title="' + escHtml(((e.title || '') + ' ' + (e.artist || '')).toLowerCase()) + '">'
            + trackAnchorHtml(e)
            // every recently-added row is a service-library download
            // by construction, so every row gets a delete button.
            + '<button type="button" class="r-del" data-id="' + escHtml(e.id) + '">delete</button></li>';
        }).join('');
        bindDeleteButtons(recentEl);
      }
      updateRecentCount();
      if (window.__playerRegisterRows) window.__playerRegisterRows(recentEl);
      // the library is what makes a history row playable: a history
      // entry whose track is still in the library gets the play
      // anchor, a deleted one gets none — so re-render history once
      // the library lands (and on every later library refresh).
      refreshHistory();
    }).catch(function () {
      /* leave the build-time snapshot in place */
    });
  }

  // ---- delete a library entry -------------------------------------------
  // one flow for both surfaces: recently-added rows and history rows
  // whose track is still in the library carry the same button, the
  // same confirm wording, and the same POST /api/delete. the service
  // also purges the track's history entries and tombstones it in the
  // download ledger, so a later playlist submission flags it instead
  // of re-downloading it.
  // the delete button lives inside a player track row (ul.tracks), so
  // its handler stops propagation: without that, the player's delegated
  // tap handler would play the track when the button is clicked. the
  // handler is bound per button, not delegated on the list — a
  // delegated listener on the same ul would run after the player's
  // (it was attached first), too late to stop it.
  function bindDeleteButtons(container) {
    Array.prototype.forEach.call(container.querySelectorAll('.r-del'), function (btn) {
      btn.addEventListener('click', function (ev) {
        ev.stopPropagation();
        ev.preventDefault();
        var li = btn.closest('li');
        var a = li ? li.querySelector('a.t') : null;
        var title = a ? (a.querySelector('.t-title') || {}).textContent : '';
        deleteEntry(btn.getAttribute('data-id'), title, btn, li);
      });
    });
  }
  function deleteEntry(id, title, btn, li) {
    if (!window.confirm('delete "' + (title || id) + '" from the library? the mp3 and cover are removed from the disk.')) return;
    btn.disabled = true;
    btn.textContent = 'deleting…';
    svc('/api/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: id }),
    }).then(function (r) {
      if (r.status === 401) { showPass(); throw new Error('auth'); }
      return r.json().then(function (d) { return { status: r.status, body: d }; });
    }).then(function (res) {
      var d = res.body || {};
      if (d.error) {
        setStatus(d.error);
        btn.disabled = false;
        btn.textContent = 'delete';
        return;
      }
      if (li && li.parentNode) li.parentNode.removeChild(li);
      // the same track can sit in both lists: deleting from history
      // takes the recently-added row with it (and the count follows),
      // deleting from recently-added takes the history row — removed
      // here at once, then history re-reads from the service, which
      // purged its entries on delete, so no no-play ghost row is
      // left behind either way.
      [recentEl, historyEl].forEach(function (container) {
        if (!container) return;
        Array.prototype.forEach.call(
          container.querySelectorAll('.r-del[data-id="' + id + '"]'),
          function (other) {
            var row = other.closest('li');
            if (row && row.parentNode) row.parentNode.removeChild(row);
          });
      });
      delete libraryById[id];
      updateRecentCount();
      if (recentEl && !recentEl.querySelector('li a.t')) {
        recentEl.innerHTML = '<li><span class="sub">nothing added yet — search above and queue a track.</span></li>';
      }
      setStatus('deleted ' + (title || id) + '.');
      refreshHistory();
    }).catch(function (e) {
      if (e && e.message === 'auth') return;
      btn.disabled = false;
      btn.textContent = 'delete';
      setStatus('could not delete it — try again.');
    });
  }

  // ---- download history -------------------------------------------------
  // done jobs leave the active queue after ~1h (the service sweeps
  // them on queue read) into GET /api/history, newest first. rows
  // play through the same shared anchor as done queue rows — looked
  // up in the library by source + origin id, exactly like a done
  // queue row — and, while the track is still in the library, carry
  // the same delete button as a recently-added row. if the track
  // was later deleted from the library the entry has nothing to
  // resolve to, so the row is a plain name with no play control and
  // no delete button rather than a link to a dead file. (deleting
  // now purges the history entries server-side, so such ghost rows
  // are leftovers from before that; there is no history-entry
  // delete of their own.)
  function refreshHistory() {
    if (!authed || !historyEl) return;
    svc('/api/history').then(function (r) {
      if (r.status === 401) { showPass(); throw new Error('auth'); }
      return r.json();
    }).then(function (d) {
      var jobs = Array.isArray(d) ? d : [];
      historyEl.innerHTML = '';
      if (!jobs.length) {
        var li0 = document.createElement('li');
        li0.innerHTML = '<span class="sub">no finished downloads yet — done jobs move here an hour after they finish.</span>';
        historyEl.appendChild(li0);
        return;
      }
      jobs.forEach(function (job) {
        var li = document.createElement('li');
        li.setAttribute('data-title', ((job.title || '') + ' ' + (job.source || '')).toLowerCase());
        var entry = libraryById[libIdFor(job)];
        if (entry) {
          var tmp = document.createElement('div');
          tmp.innerHTML = trackAnchorHtml(entry);
          li.appendChild(tmp.firstChild);
        } else {
          var name = document.createElement('span');
          name.style.flex = '1';
          name.style.minWidth = '0';
          name.textContent = (job.title || job.origin_id || job.job_id) + ' · ' + (job.source || '');
          li.appendChild(name);
        }
        var st = document.createElement('span');
        st.className = 'st done';
        st.textContent = 'done';
        li.appendChild(st);
        if (entry) {
          var del = document.createElement('button');
          del.type = 'button';
          del.className = 'r-del';
          del.setAttribute('data-id', entry.id);
          del.textContent = 'delete';
          li.appendChild(del);
        }
        historyEl.appendChild(li);
      });
      bindDeleteButtons(historyEl);
      if (window.__playerRegisterRows) window.__playerRegisterRows(historyEl);
    }).catch(function (e) {
      if (e && e.message === 'auth') return;
      /* history poll is best-effort; the disk poll reports outages */
    });
  }
  // "clear done": moves every done job in the active queue to history
  // now, whatever its age. on success the done rows leave the queue
  // (and appear in history) without a reload; on failure the
  // service's error string shows verbatim and the rows stay.
  if (clearDoneBtn) clearDoneBtn.addEventListener('click', function () {
    if (!authed) return;
    clearDoneBtn.disabled = true;
    svc('/api/clear-done', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    }).then(function (r) {
      if (r.status === 401) { showPass(); throw new Error('auth'); }
      return r.json().then(function (d) { return { status: r.status, body: d }; });
    }).then(function (res) {
      clearDoneBtn.disabled = false;
      var d = res.body || {};
      if (d.error) {
        setStatus(d.error);
        return;
      }
      var n = d.moved || 0;
      setStatus('moved ' + n + ' done to history.');
      refreshQueue();
      refreshHistory();
    }).catch(function (e) {
      if (e && e.message === 'auth') return;
      clearDoneBtn.disabled = false;
      setStatus('could not clear done — try again.');
    });
  });

  // ---- download queue ---------------------------------------------------
  // jobs flagged for abandonment keep a "cancelling" badge across the
  // 2s re-renders until the worker drops them from the queue.
  var cancelling = {};
  function cancelJob(job, btn, stEl) {
    if (btn) btn.disabled = true;
    svc('/api/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ job_id: job.job_id }),
    }).then(function (r) {
      if (r.status === 401) { showPass(); throw new Error('auth'); }
      return r.json().then(function (d) { return { status: r.status, body: d }; });
    }).then(function (res) {
      var d = res.body || {};
      if (d.error) {
        setStatus(d.error);
        if (btn) btn.disabled = false;
        return;
      }
      if (d.status === 'cancelling') {
        cancelling[job.job_id] = true;
        if (stEl) stEl.textContent = 'cancelling';
      }
      refreshQueue();
    }).catch(function (e) {
      if (e && e.message === 'auth') return;
      if (btn) btn.disabled = false;
      setStatus('could not cancel it — try again.');
    });
  }
  function refreshQueue() {
    if (!authed) return;
    svc('/api/queue').then(function (r) {
      if (r.status === 401) { showPass(); throw new Error('auth'); }
      return r.json();
    }).then(function (d) {
      var jobs = Array.isArray(d) ? d : ((d && d.jobs) || []);
      var done = 0;
      jobs.forEach(function (j) { if (j.status === 'done') done += 1; });
      if (lastDone !== -1 && done !== lastDone) refreshLibrary();
      lastDone = done;
      // "clear done" only makes sense while done rows exist.
      if (clearDoneBtn) clearDoneBtn.hidden = done === 0;
      queueEl.innerHTML = '';
      if (!jobs.length) {
        var li0 = document.createElement('li');
        li0.innerHTML = '<span class="sub">queue is empty — search above and queue something.</span>';
        queueEl.appendChild(li0);
        return;
      }
      jobs.forEach(function (job) {
        var li = document.createElement('li');
        li.setAttribute('data-title', ((job.title || '') + ' ' + (job.source || '')).toLowerCase());
        // a done job plays like a recently-added row: the same anchor
        // markup, from the library entry (the job carries no audio
        // url). until the library refresh lands the entry, the row
        // is a plain name — the play control appears on the next
        // poll, at most 2s later.
        var entry = job.status === 'done' ? libraryById[libIdFor(job)] : null;
        if (entry) {
          var tmp = document.createElement('div');
          tmp.innerHTML = trackAnchorHtml(entry);
          li.appendChild(tmp.firstChild);
        } else {
          var name = document.createElement('span');
          name.style.flex = '1';
          name.style.minWidth = '0';
          name.textContent = (job.title || job.origin_id || job.job_id) + ' · ' + (job.source || '');
          li.appendChild(name);
        }
        var st = document.createElement('span');
        st.className = 'st ' + (cancelling[job.job_id] ? 'cancelling' : (job.status || ''));
        st.textContent = cancelling[job.job_id] ? 'cancelling' : (job.status || '');
        li.appendChild(st);
        if (job.error) {
          var err = document.createElement('span');
          err.className = 'sub';
          err.textContent = job.error;
          li.appendChild(err);
        }
        if (job.status === 'failed') {
          var rb = document.createElement('button');
          rb.type = 'button';
          rb.textContent = 'retry';
          rb.addEventListener('click', function () {
            svc('/api/retry', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ job_id: job.job_id }),
            }).then(function () { refreshQueue(); }).catch(function () {});
          });
          li.appendChild(rb);
        }
        // queued / downloading / tagging can all be cancelled — the
        // service drops queued jobs at once and flags running ones
        // for the worker to abandon. failed jobs already have
        // retry; done jobs cannot be cancelled (400).
        if (job.status === 'queued' || job.status === 'downloading' || job.status === 'tagging') {
          var cb = document.createElement('button');
          cb.type = 'button';
          cb.className = 'q-cancel';
          cb.textContent = 'cancel';
          cb.disabled = !!cancelling[job.job_id];
          cb.addEventListener('click', function (ev) {
            ev.stopPropagation();
            ev.preventDefault();
            cancelJob(job, cb, st);
          });
          li.appendChild(cb);
        }
        queueEl.appendChild(li);
      });
      // done-row anchors are player rows too: register them so they
      // play inline in the embed, exactly like recently-added rows.
      if (window.__playerRegisterRows) window.__playerRegisterRows(queueEl);
      // prune the cancelling set: jobs that left the queue are done.
      var stillThere = {};
      jobs.forEach(function (j) { stillThere[j.job_id] = true; });
      Object.keys(cancelling).forEach(function (id) {
        if (!stillThere[id]) delete cancelling[id];
      });
    }).catch(function (e) {
      if (e && e.message === 'auth') return;
      /* queue poll is best-effort; the disk poll reports outages */
    });
  }

    refreshDisk();
    diskTimer = setInterval(refreshDisk, 30000);
    refreshLibrary();
    checkAuth();
    // teardown for in-app navigation away from /add: stop both polls
    // (the queue poll every 2s, the disk poll every 30s). the listeners
    // live on nodes discarded with the content, so the timers are the
    // only leak — clearing them is the whole teardown.
    currentDestroy = function () {
      if (queueTimer) { clearInterval(queueTimer); queueTimer = null; }
      if (diskTimer) { clearInterval(diskTimer); diskTimer = null; }
    };
  }
  window.__spaAdd = {
    init: initAdd,
    destroy: function () {
      if (currentDestroy) { currentDestroy(); currentDestroy = null; }
    },
  };
  initAdd();
})();
