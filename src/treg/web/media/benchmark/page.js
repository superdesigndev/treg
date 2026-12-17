/* /benchmark: grid fill on load, vendor search, CSV, copy, badge colour, code tabs and PNG download.
   The page works without this file; it only adds these conveniences. */
(function () {
  document.documentElement.classList.add('js');
  var still = matchMedia('(prefers-reduced-motion: reduce)').matches;

  if (!still) {
    document.querySelectorAll('.tbl .strip').forEach(function (s, k) {
      s.querySelectorAll('i').forEach(function (c, i) { c.style.animationDelay = (k * 40 + i * 4) + 'ms'; });
      s.classList.add('fill');
    });
  }

  var find = document.querySelector('[data-find]');
  if (find) find.addEventListener('input', function () {
    var q = find.value.trim().toLowerCase();
    var rest = document.querySelector('.rest');
    if (q && rest) rest.open = true;
    var seen = 0;
    document.querySelectorAll('.tbl .row[data-v]').forEach(function (r) {
      r.hidden = !!q && r.getAttribute('data-v').indexOf(q) < 0;
      if (!r.hidden) seen++;
    });
    var none = document.querySelector('[data-none]');
    if (none) {
      none.hidden = seen > 0;
      none.querySelector('[data-q]').textContent = find.value.trim();
    }
  });

  function flash(btn, text) {
    var was = btn.textContent; btn.textContent = text;
    setTimeout(function () { btn.textContent = was; }, 1500);
  }
  function copy(text, btn) {
    if (!navigator.clipboard) return;
    navigator.clipboard.writeText(text).then(function () { flash(btn, 'Copied'); });
  }

  document.querySelectorAll('[data-open]').forEach(function (b) {
    b.addEventListener('click', function () {
      var d = document.getElementById(b.getAttribute('data-open'));
      if (d && d.showModal) d.showModal();
    });
  });
  document.querySelectorAll('dialog.share').forEach(function (d) {
    d.addEventListener('click', function (ev) { if (ev.target === d) d.close(); });
  });
  document.querySelectorAll('.rows [data-rows]').forEach(function (b) {
    b.addEventListener('click', function () {
      b.parentNode.querySelectorAll('[data-rows]').forEach(function (o) { o.setAttribute('aria-pressed', String(o === b)); });
      document.querySelector('.tests[data-rows]').classList.toggle('all', b.dataset.rows === 'all');
    });
  });
  document.querySelectorAll('[data-copy-link]').forEach(function (b) {
    b.addEventListener('click', function () { copy(location.href, b); });
  });

  document.querySelectorAll('[data-csv]').forEach(function (b) {
    b.addEventListener('click', function () {
      var rows = JSON.parse(document.getElementById('csv-data').textContent);
      if (!rows.length) return;
      var keys = Object.keys(rows[0]);
      var cell = function (v) { v = v == null ? '' : String(v); return /[",\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; };
      var csv = [keys.join(',')].concat(rows.map(function (r) { return keys.map(function (k) { return cell(r[k]); }).join(','); })).join('\n');
      var a = document.createElement('a');
      a.href = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }));
      a.download = 'treg-benchmark-' + b.getAttribute('data-csv') + '.csv';
      a.click(); URL.revokeObjectURL(a.href);
    });
  });

  document.querySelectorAll('.share').forEach(function (box) {
    var img = box.querySelector('.badge-img');
    var stripImg = box.querySelector('.strip-img');
    var panes = box.querySelectorAll('[data-pane]');
    var state = { dark: false, strip: false };
    var target = function (el) {
      var u = new URL(el.getAttribute(state.dark ? 'data-dark' : 'data-light'), location.href);
      return u;
    };
    panes.forEach(function (p) {
      p.cardText = p.textContent;
      p.stripText = p.getAttribute('data-strip') || p.textContent;
    });
    var swap = function (el) {
      var u = target(el);
      var v = new URL(el.src, location.href).searchParams.get('v');
      if (v) u.searchParams.set('v', v);
      el.src = u.pathname + u.search;
    };
    var render = function () {
      [img, stripImg].forEach(function (el) { if (el) swap(el); });
      img.hidden = state.strip && !!stripImg;
      if (stripImg) stripImg.hidden = !state.strip;
      panes.forEach(function (p) {
        var el = state.strip && stripImg ? stripImg : img;
        var t = state.strip ? p.stripText : p.cardText;
        p.textContent = t.split(el.getAttribute('data-light')).join(target(el).href);
      });
    };
    var group = function (attr, set) {
      box.querySelectorAll('[' + attr + ']').forEach(function (b) {
        b.addEventListener('click', function () {
          box.querySelectorAll('[' + attr + ']').forEach(function (o) { o.setAttribute('aria-pressed', String(o === b)); });
          set(b.getAttribute(attr)); render();
        });
      });
    };
    group('data-theme', function (v) { state.dark = v === 'dark'; });
    group('data-style', function (v) { state.strip = v === 'strip'; });
    box.querySelectorAll('[data-tab]').forEach(function (b) {
      b.addEventListener('click', function () {
        box.querySelectorAll('[data-tab]').forEach(function (o) { o.setAttribute('aria-selected', String(o === b)); });
        box.setAttribute('data-tab-on', b.getAttribute('data-tab'));
        panes.forEach(function (p) { p.hidden = p.getAttribute('data-pane') !== b.getAttribute('data-tab'); });
      });
    });
    var cc = box.querySelector('[data-copy-code]');
    if (cc) cc.addEventListener('click', function () {
      var p = box.querySelector('[data-pane]:not([hidden])'); if (p) copy(p.textContent, cc);
    });
    var png = box.querySelector('[data-png]');
    if (png) png.addEventListener('click', function () {
      var src = state.strip && stripImg ? stripImg : img;
      fetch(src.src).then(function (r) { return r.text(); }).then(function (svg) {
        var pic = new Image(), k = 3;
        pic.onload = function () {
          var c = document.createElement('canvas'); c.width = pic.naturalWidth * k; c.height = pic.naturalHeight * k;
          c.getContext('2d').drawImage(pic, 0, 0, c.width, c.height);
          c.toBlob(function (blob) {
            var a = document.createElement('a'); a.href = URL.createObjectURL(blob);
            a.download = 'treg-benchmark-' + png.getAttribute('data-png') + '.png'; a.click();
            URL.revokeObjectURL(a.href);
          });
        };
        pic.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
      });
    });
  });
})();
