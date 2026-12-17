/* All rankings, test links and badge claims are rendered on the server. */
(function () {
  // Pointer cues never delay a keystroke or move the keyboard focus target.
  const root = document.documentElement;
  document.addEventListener('pointerdown', () => root.classList.add('pointer'), true);
  document.addEventListener('keydown', () => root.classList.remove('pointer'), true);

  const jump = document.querySelector('.jump');
  const finder = document.querySelector('.finder');
  const list = finder?.querySelector('#vendors');
  const input = finder?.querySelector('input');
  const matches = (value, query) => value.toLowerCase().replace(/\s+/g, '').includes(query);
  const queryFor = field => field.value.toLowerCase().replace(/\s+/g, '');

  if (finder) {
    finder.hidden = false;
    const links = Array.from(list.querySelectorAll('a'));
    function showMatches() {
      const query = queryFor(input);
      links.forEach(a => { a.hidden = !matches(a.textContent, query) && !matches(a.dataset.name, query); });
      list.querySelector('p').hidden = links.some(a => !a.hidden);
      list.hidden = false;
      list.scrollTop = 0;
    }
    input.addEventListener('input', showMatches);
    input.addEventListener('focus', showMatches);
    input.addEventListener('click', showMatches);
    finder.addEventListener('keydown', event => {
      if (event.key === 'Escape') {
        event.preventDefault();
        input.focus({ preventScroll: true });
        list.hidden = true;
        return;
      }
      if (event.key === 'Enter' && event.target === input) {
        if (!list.hidden) links.find(a => !a.hidden)?.click();
        return;
      }
      if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
      event.preventDefault();
      if (list.hidden) showMatches();
      const options = [input, ...links.filter(a => !a.hidden)];
      const next = options.indexOf(event.target) + (event.key === 'ArrowDown' ? 1 : -1);
      options[(next + options.length) % options.length].focus();
    });
  }

  function dismiss(event) {
    if (jump.open && !jump.contains(event.target)) jump.open = false;
    if (finder && !finder.contains(event.target)) list.hidden = true;
  }
  document.addEventListener('pointerdown', dismiss);
  document.addEventListener('focusin', dismiss);
  jump.addEventListener('keydown', event => {
    if (event.key === 'Escape') {
      jump.open = false;
      jump.querySelector('summary').focus();
    }
  });
  jump.addEventListener('click', event => {
    if (event.target.closest('a')) jump.open = false;
  });

  const find = document.querySelector('[data-find]');
  if (find) {
    const rest = document.querySelector('.rest');
    const table = find.closest('.tbl');
    const rows = table.querySelectorAll('.row[data-v]');
    const none = table.querySelector('[data-none]');
    let expanded = false;
    function filterRows() {
      const query = queryFor(find);
      if (rest) {
        if (!table.classList.contains('filtering')) expanded = rest.open;
        rest.open = !!query || expanded;
      }
      table.classList.toggle('filtering', !!query);
      let seen = 0;
      rows.forEach(row => {
        row.hidden = !matches(row.dataset.v, query) && !matches(row.dataset.slug, query);
        if (!row.hidden) seen++;
      });
      none.hidden = seen > 0;
      none.querySelector('[data-q]').textContent = find.value.trim();
    }
    // Collapsing a long list should leave the disclosure in view.
    rest?.querySelector('summary').addEventListener('click', event => {
      if (!rest.open) return;
      const trigger = event.currentTarget;
      requestAnimationFrame(() => trigger.scrollIntoView({ block: 'nearest', behavior: 'instant' }));
    });
    find.addEventListener('input', filterRows);
    window.addEventListener('pageshow', filterRows);
  }

  document.querySelectorAll('[data-open]').forEach(button => {
    button.addEventListener('click', () => document.getElementById(button.dataset.open).showModal());
  });
  document.querySelectorAll('dialog.share').forEach(d => {
    d.addEventListener('click', event => {
      if (event.target !== d) return;
      const rect = d.getBoundingClientRect();
      if (event.clientX < rect.left || event.clientX > rect.right ||
          event.clientY < rect.top || event.clientY > rect.bottom) d.close();
    });
  });
  const views = document.querySelectorAll('.rows [data-rows]');
  views.forEach(button => {
    button.addEventListener('click', () => {
      views.forEach(view => view.setAttribute('aria-pressed', String(view === button)));
      document.querySelector('.tests').classList.toggle('all', button.dataset.rows === 'all');
    });
  });

  function download(blob, filename) {
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }

  document.querySelector('[data-csv]')?.addEventListener('click', event => {
    const rows = JSON.parse(document.getElementById('csv-data').textContent);
    if (!rows.length) return;
    const keys = Object.keys(rows[0]);
    const cell = value => {
      const text = String(value ?? '');
      return /[",\n]/.test(text) ? '"' + text.replace(/"/g, '""') + '"' : text;
    };
    const csv = [keys.join(','), ...rows.map(row => keys.map(key => cell(row[key])).join(','))].join('\n');
    download(new Blob([csv], { type: 'text/csv' }), 'treg-benchmark-' + event.currentTarget.dataset.csv + '.csv');
  });

  document.querySelectorAll('.share').forEach(box => {
    const img = box.querySelector('.badge-img');
    const strip = box.querySelector('.strip-img');
    const panes = box.querySelectorAll('[data-pane]');
    const copy = box.querySelector('[data-copy-code]');
    const label = copy.querySelector('span');
    const png = box.querySelector('[data-png]');
    let feedback;
    let change = 0;

    panes.forEach(pane => { pane.cardText = pane.textContent; });

    function resetCopy() {
      change++;
      clearTimeout(feedback);
      label.textContent = box.dataset.tabOn === 'post' ? 'Copy post' : 'Copy code';
    }

    function update() {
      resetCopy();
      const dark = !!box.querySelector('[data-theme=dark][aria-pressed=true]');
      const narrow = !!box.querySelector('[data-style=strip][aria-pressed=true]');
      const preview = narrow ? strip : img;
      img.hidden = narrow;
      strip.hidden = !narrow;

      // The preview uses the versioned local image. Embeds keep the public, live URL.
      const url = new URL(dark ? preview.dataset.dark : preview.dataset.light);
      const version = new URL(preview.src).searchParams.get('v');
      if (version) url.searchParams.set('v', version);
      const src = url.pathname + url.search;
      if (preview.getAttribute('src') !== src) preview.src = src;
      panes.forEach(pane => {
        const code = narrow && pane.dataset.strip ? pane.dataset.strip : pane.cardText;
        pane.textContent = dark ? code.replace(preview.dataset.light, preview.dataset.dark) : code;
        pane.hidden = pane.dataset.pane !== (box.dataset.tabOn || 'html');
      });
    }

    box.querySelectorAll('.seg button').forEach(button => {
      button.addEventListener('click', () => {
        if (button.getAttribute('aria-pressed') === 'true') return;
        button.parentElement.querySelectorAll('button').forEach(other => {
          other.setAttribute('aria-pressed', String(button === other));
        });
        if (button.dataset.tab) box.dataset.tabOn = button.dataset.tab;
        update();
      });
    });
    box.addEventListener('close', resetCopy);

    copy.addEventListener('click', async () => {
      const id = ++change;
      clearTimeout(feedback);
      const pane = box.querySelector('[data-pane]:not([hidden])');
      try {
        await navigator.clipboard.writeText(pane.textContent);
        if (change === id) label.textContent = 'Copied';
      } catch {
        if (change !== id) return;
        label.textContent = 'Select & copy';
        const selection = window.getSelection();
        selection.selectAllChildren(pane);
      }
      if (change === id) feedback = setTimeout(resetCopy, 1600);
    });

    png.addEventListener('click', async () => {
      const src = img.hidden ? strip.src : img.src;
      png.disabled = true;
      try {
        const response = await fetch(src);
        if (!response.ok) throw new Error('Badge unavailable');
        const pic = new Image();
        pic.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(await response.text());
        await pic.decode();
        const canvas = document.createElement('canvas');
        canvas.width = pic.naturalWidth * 3;
        canvas.height = pic.naturalHeight * 3;
        canvas.getContext('2d').drawImage(pic, 0, 0, canvas.width, canvas.height);
        const blob = await new Promise(resolve => canvas.toBlob(resolve));
        download(blob, 'treg-benchmark-' + png.dataset.png + '.png');
        png.lastChild.textContent = 'Download PNG';
      } catch {
        png.lastChild.textContent = 'Retry PNG';
      } finally {
        png.disabled = false;
      }
    });
  });
})();
