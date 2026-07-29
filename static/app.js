(function () {
  'use strict';

  var listEl = document.getElementById('list');
  var statusEl = document.getElementById('status');
  var countEl = document.getElementById('count');
  var qEl = document.getElementById('q');
  var hoursEl = document.getElementById('hours');
  var btnScan = document.getElementById('btn-scan');
  var btnRefresh = document.getElementById('btn-refresh');

  var items = [];
  var counts = { audio: 0, video: 0, image: 0, all: 0 };
  var kind = 'audio';
  // images: don't dump thousands into the DOM at once
  var LIMITS = { audio: 500, video: 200, image: 200 };
  var autoTimer = null;
  var AUTO_MS = 20000; // re-scan every 20s while page open


  function setStatus(msg, type) {
    statusEl.textContent = msg;
    statusEl.className = 'status' + (type ? ' ' + type : '');
  }

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function updateTabCounts() {
    document.querySelectorAll('[data-count]').forEach(function (el) {
      var k = el.getAttribute('data-count');
      el.textContent = String(counts[k] != null ? counts[k] : 0);
    });
  }

  function mediaPreview(it) {
    var k = it.kind || 'audio';
    var src = esc(it.play_url);
    if (k === 'video') {
      return '<video controls preload="none" src="' + src + '"></video>';
    }
    if (k === 'image') {
      return (
        '<a class="thumb-wrap" href="' + src + '" target="_blank" rel="noopener">' +
          '<img class="thumb" src="' + src + '" alt="' + esc(it.title) + '" loading="lazy">' +
        '</a>'
      );
    }
    return '<audio controls preload="none" src="' + src + '"></audio>';
  }

  function render() {
    var q = (qEl.value || '').trim().toLowerCase();
    var filtered = items.filter(function (it) {
      if (!q) return true;
      var blob = (it.title + ' ' + (it.urls || []).join(' ') + ' ' + it.filename).toLowerCase();
      return blob.indexOf(q) >= 0;
    });
    var totalForKind = counts[kind] != null ? counts[kind] : filtered.length;
    countEl.textContent = filtered.length + ' shown · ' + totalForKind + ' ' + kind + ' total';

    if (!filtered.length) {
      listEl.className = 'list';
      listEl.innerHTML =
        '<div class="empty"><strong>No ' + esc(kind) + ' in this view</strong>' +
        (totalForKind
          ? 'Try clearing the filter, or hit <b>Refresh</b>.'
          : 'Open / play media in Brave, then <b>Scan cache</b>.') +
        '</div>';
      return;
    }

    listEl.className = kind === 'image' ? 'list list-images' : 'list';
    listEl.innerHTML = filtered.map(function (it) {
      var urlLine = '';
      if (it.urls && it.urls.length) {
        urlLine =
          '<div class="urls">' +
          it.urls.slice(0, 1).map(function (u) {
            return '<a href="' + esc(u) + '" target="_blank" rel="noopener">' + esc(u) + '</a>';
          }).join('') +
          '</div>';
      }
      var playable = it.playable !== false;
      var badge = '';
      if (it.kind === 'video') {
        badge = playable
          ? '<span class="badge ok">playable</span>'
          : '<span class="badge bad">incomplete</span>';
      }
      var recency = it.source_mtime
        ? new Date(it.source_mtime * 1000).toLocaleTimeString()
        : it.age_h;
      var metaBits = [it.bytes_h, it.ext, recency];
      if (it.duration_h) metaBits.splice(1, 0, it.duration_h);
      if (it.codecs && it.codecs.length) metaBits.push(it.codecs.join(', '));

      var preview;
      if (it.kind === 'video' && !playable) {
        preview =
          '<div class="unplayable">' +
            '<strong>Browser can\'t play this file</strong>' +
            '<p>' + esc(it.play_reason || 'Incomplete cache segment (often DASH/streaming piece without moov).') + '</p>' +
            '<p class="hint">Download still works if you want the raw bytes. ffmpeg remux only helps when an index already exists.</p>' +
          '</div>';
      } else {
        preview = mediaPreview(it);
      }

      var remuxBtn = '';
      if (it.kind === 'video' && !playable) {
        remuxBtn =
          '<button type="button" class="btn-remux" data-remux="' + esc(it.id) + '">Try ffmpeg remux</button>';
      }

      return (
        '<article class="card kind-' + esc(it.kind || 'audio') + (playable ? '' : ' is-broken') + '">' +
          '<div class="card-top">' +
            '<h2 class="title">' + esc(it.title) + ' ' + badge + '</h2>' +
            '<span class="meta">' + esc(metaBits.join(' · ')) + '</span>' +
          '</div>' +
          urlLine +
          '<div class="player-row">' +
            preview +
            '<a class="btn-dl" href="' + esc(it.download_url) + '">Download</a>' +
            remuxBtn +
          '</div>' +
        '</article>'
      );
    }).join('');

    listEl.querySelectorAll('[data-remux]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var id = btn.getAttribute('data-remux');
        btn.disabled = true;
        btn.textContent = 'Remuxing…';
        fetch('/api/remux?id=' + encodeURIComponent(id))
          .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
          .then(function (res) {
            if (!res.ok || !res.j.ok) {
              setStatus('Remux failed: ' + (res.j && res.j.error ? res.j.error : 'unknown'), 'err');
              btn.textContent = 'Remux failed';
              return;
            }
            setStatus('Remux OK — reloading video tab…', 'ok');
            loadItems();
          })
          .catch(function (err) {
            setStatus('Remux error: ' + err, 'err');
            btn.disabled = false;
            btn.textContent = 'Try ffmpeg remux';
          });
      });
    });
  }

  function loadItems() {
    setStatus('Loading ' + kind + '…');
    var limit = LIMITS[kind] || 200;
    var url = '/api/items?kind=' + encodeURIComponent(kind) + '&limit=' + limit;
    return fetch(url)
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (data) {
        items = data.items || [];
        counts = data.counts || counts;
        updateTabCounts();
        render();
        var total = counts[kind] || items.length;
        var note = data.truncated
          ? ' Showing newest ' + items.length + ' of ' + total + '.'
          : '';
        setStatus(
          'Ready — ' + total + ' ' + kind +
          ' (audio ' + (counts.audio || 0) +
          ' · video ' + (counts.video || 0) +
          ' · images ' + (counts.image || 0) + ').' + note,
          total ? 'ok' : ''
        );
      })
      .catch(function (err) {
        setStatus('Failed to load: ' + err, 'err');
        items = [];
        render();
      });
  }

  function scan(opts) {
    opts = opts || {};
    var quiet = !!opts.quiet;
    var hours = parseFloat(hoursEl.value, 10);
    if (!isFinite(hours)) hours = 72;
    // Auto mode: only look at last 6h so new Google Images show up fast
    if (quiet && (!hours || hours > 6)) hours = 6;
    if (!quiet) {
      btnScan.disabled = true;
      setStatus('Scanning cache (audio + video + images)… may take a few seconds.');
    }
    return fetch('/api/scan', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ hours: hours || null }),
    })
      .then(function (r) {
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .then(function (data) {
        counts = data.counts || counts;
        updateTabCounts();
        var s = data.stats || {};
        var ab = s.added_by_kind || {};
        if (!quiet) {
          setStatus(
            'Scan complete — added ' + (s.added || 0) +
            ' (audio ' + (ab.audio || 0) +
            ' · video ' + (ab.video || 0) +
            ' · image ' + (ab.image || 0) + '). Reloading tab…',
            'ok'
          );
        } else if ((s.added || 0) > 0) {
          setStatus(
            'Auto-scan found ' + s.added + ' new file(s). Updating…',
            'ok'
          );
        }
        return loadItems();
      })
      .catch(function (err) {
        if (!quiet) setStatus('Scan failed: ' + err, 'err');
      })
      .finally(function () {
        if (!quiet) btnScan.disabled = false;
      });
  }

  function startAuto() {
    if (autoTimer) clearInterval(autoTimer);
    autoTimer = setInterval(function () {
      // only auto-scan when tab visible
      if (document.hidden) return;
      scan({ quiet: true });
    }, AUTO_MS);
  }


  document.querySelectorAll('.tab').forEach(function (tab) {
    tab.addEventListener('click', function () {
      kind = tab.getAttribute('data-kind') || 'audio';
      document.querySelectorAll('.tab').forEach(function (t) {
        var on = t === tab;
        t.classList.toggle('on', on);
        t.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      // clear list immediately so it doesn't look frozen
      items = [];
      render();
      loadItems();
    });
  });

  btnScan.addEventListener('click', function () { scan({ quiet: false }); });
  btnRefresh.addEventListener('click', loadItems);
  qEl.addEventListener('input', render);

  loadItems().then(function () {
    // First quiet scan pulls anything opened in the last few hours
    return scan({ quiet: true });
  }).then(startAuto);
})();
