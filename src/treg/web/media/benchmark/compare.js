(() => {
  const trigger = document.querySelector('.pair-trigger');
  const tray = document.getElementById('pair');
  if (!tray) return;
  const { vendors, boards } = JSON.parse(document.getElementById('pair-data').textContent);
  const current = boards.find(b => b.href === trigger?.dataset.board);
  const vendor = trigger?.dataset.vendor;
  const slots = Array.from(tray.querySelectorAll('.pair-slot'));
  const picker = document.getElementById('pair-picker');
  const search = picker.querySelector('input');
  const options = document.getElementById('pair-options');
  const preview = document.getElementById('pair-preview');
  const compare = tray.querySelector('.pair-go');
  const status = tray.querySelector('.pair-status');
  const storageKey = 'benchmark.pair';
  const checks = [];
  let pair = [null, null];
  let editing = null;

  function shared(a, b) {
    return boards.filter(board => board.scores[a] && (!b || board.scores[b]));
  }

  function restore() {
    let saved;
    try { saved = JSON.parse(sessionStorage.getItem(storageKey)); } catch { return; }
    pair = [null, null];
    if (Array.isArray(saved) && saved.length === 2) {
      pair = saved.map(id => typeof id === 'string' && Object.hasOwn(vendors, id) ? id : null);
      if (pair.every(Boolean) && (pair[0] === pair[1] || !shared(...pair).length)) pair[1] = null;
    }
    hidePanels();
    render(pair.some(Boolean));
  }

  function element(tag, cls, text) {
    const el = document.createElement(tag);
    el.className = cls;
    if (text) el.textContent = text;
    return el;
  }

  function logo(id) {
    const image = element('img', 'pair-logo');
    image.alt = '';
    image.src = '/logos/' + encodeURIComponent(id) + '.svg';
    return image;
  }

  function render(open) {
    tray.hidden = !open;
    document.documentElement.classList.toggle('pair-open', open);
    trigger?.setAttribute('aria-expanded', open);
    const full = pair.every(Boolean);
    compare.disabled = !full;
    const first = pair.find(Boolean);
    status.textContent = full ? vendors[pair[0]] + ' and ' + vendors[pair[1]] + ' ready to compare'
      : first ? vendors[first] + ' selected. Choose another vendor.' : 'Choose two vendors';
    slots.forEach((slot, i) => {
      const id = pair[i];
      const pick = slot.querySelector('.pair-pick');
      const remove = slot.querySelector('.pair-remove');
      if (slot.dataset.id !== (id || '')) {
        slot.dataset.id = id || '';
        pick.querySelector('img')?.remove();
        if (id) pick.prepend(logo(id));
      }
      pick.querySelector('.pair-add').hidden = !!id;
      pick.querySelector('.pair-name').textContent = id ? vendors[id] : 'Add vendor';
      pick.setAttribute('aria-label', id ? 'Change ' + vendors[id] : 'Choose ' + (i ? 'second' : 'first') + ' vendor');
      remove.hidden = !id;
      if (id) remove.setAttribute('aria-label', 'Remove ' + vendors[id]);
    });
    for (const { id, check } of checks) {
      check.checked = pair.includes(id);
      check.disabled = !check.checked && (full || (first && !shared(first, id).length));
    }
  }

  function update(next, open = true) {
    pair = next;
    try {
      if (pair.some(Boolean)) sessionStorage.setItem(storageKey, JSON.stringify(pair));
      else sessionStorage.removeItem(storageKey);
    } catch { /* Storage can be blocked. Keep the selection on this page. */ }
    hidePanels();
    render(open);
  }

  function select(index, id) {
    update(pair.map((value, i) => i === index ? id : value));
  }

  function hidePanels() {
    editing = null;
    preview.hidden = picker.hidden = true;
    compare.setAttribute('aria-expanded', 'false');
    slots.forEach(slot => slot.querySelector('.pair-pick').setAttribute('aria-expanded', 'false'));
  }

  function close() {
    update([null, null], false);
    trigger?.focus({ preventScroll: true });
  }

  function filter() {
    const normalize = str => str.toLowerCase().replace(/[^a-z0-9]/g, '');
    const query = normalize(search.value);
    let count = 0;
    for (const item of options.children) {
      const id = item.dataset.id;
      item.hidden = !normalize(vendors[id]).includes(query) && !normalize(id).includes(query);
      if (!item.hidden) count++;
    }
    picker.querySelector('.pair-empty').hidden = count > 0;
    options.scrollTop = 0;
  }

  function choose(index) {
    hidePanels();
    editing = index;
    const other = pair[1 - index];
    const onBoard = current && (!other || current.scores[other]);
    const candidates = Object.keys(onBoard ? current.scores : vendors)
      .filter(id => id !== other)
      .map(id => ({ id, count: new Set(shared(id, other).map(b => b.test)).size }));
    if (!onBoard) candidates.sort((a, b) => (other ? b.count - a.count : 0) || vendors[a.id].localeCompare(vendors[b.id]));
    options.replaceChildren();
    for (const { id, count } of candidates) {
      const item = element('button', 'pair-option');
      item.type = 'button';
      item.dataset.id = id;
      item.disabled = !count;
      item.setAttribute('aria-pressed', id === pair[index]);
      const detail = onBoard ? current.scores[id] + ' net'
        : count + (other ? ' shared' : '') + (count === 1 ? ' test' : ' tests');
      item.append(logo(id), element('span', '', vendors[id]), element('small', 'mono', detail));
      options.append(item);
    }
    slots[index].querySelector('.pair-pick').setAttribute('aria-expanded', 'true');
    search.value = '';
    search.placeholder = other ? 'Compare with ' + vendors[other] : 'Find a vendor';
    picker.hidden = false;
    filter();
    search.focus({ preventScroll: true });
  }

  function summarize(wins, total) {
    const [left, right] = wins;
    const ties = total - left - right;
    const best = Math.max(left, right);
    const summary = preview.querySelector('.pair-summary');
    summary.classList.toggle('won', left !== right);
    let title, detail;
    if (left !== right) {
      title = vendors[pair[left > right ? 0 : 1]];
      if (total === 1) detail = ' leads on net score.';
      else if (best === 2 && total === 2) detail = ' leads in both comparisons.';
      else if (best === total) detail = ` leads in all ${total} comparisons.`;
      else detail = ` leads in ${best} of ${total} comparisons.`;
    } else if (ties === total) {
      title = 'Tied';
      detail = total === 1 ? ' on net score.' : ` across all ${total} comparisons.`;
    } else {
      title = `${left}–${right} split`;
      detail = ties ? ` with ${ties} ${ties === 1 ? 'tie' : 'ties'}.` : '. No clear winner.';
    }
    summary.querySelector('span').replaceChildren(element('strong', '', title), detail);
    status.textContent = summary.textContent;
  }

  function showResults() {
    hidePanels();
    const matches = shared(...pair);
    if (current) {
      const priority = b => b === current ? 0 : b.test === current.test ? 1 : 2;
      matches.sort((a, b) => priority(a) - priority(b));
    }
    const head = element('div', 'pair-line pair-head');
    head.append(element('span', 'mono', 'Net score'));
    for (const id of pair) {
      const name = element('span', 'pair-title', vendors[id]);
      name.prepend(logo(id));
      head.append(name);
    }
    const results = preview.querySelector('.pair-results');
    results.replaceChildren(head);
    const wins = [0, 0];
    for (const b of matches) {
      const link = element('a', 'pair-line');
      link.href = b.href;
      const label = element('span', '', b.test);
      label.append(element('small', '', b.input));
      link.append(label);
      const scores = pair.map(id => b.scores[id]);
      scores.forEach((score, i) => {
        const higher = Number(score) > Number(scores[1 - i]);
        if (higher) wins[i]++;
        link.append(element('span', higher ? 'pair-score higher' : 'pair-score', score));
      });
      results.append(link);
    }
    summarize(wins, matches.length);
    compare.setAttribute('aria-expanded', 'true');
    preview.hidden = false;
    results.scrollTop = 0;
    preview.querySelector('a')?.focus({ preventScroll: true });
  }

  if (current) {
    for (const row of document.querySelectorAll('.tbl .row[data-slug]')) {
      const id = row.dataset.slug;
      const label = element('label', 'pair-check');
      const check = document.createElement('input');
      check.type = 'checkbox';
      check.setAttribute('aria-label', 'Compare ' + vendors[id]);
      label.append(check);
      row.querySelector('.rk').prepend(label);
      checks.push({ id, check });
      check.addEventListener('change', () => {
        if (check.checked) select(pair.indexOf(null), id);
        else select(pair.indexOf(id), null);
      });
    }
  }

  if (trigger) trigger.hidden = false;
  trigger?.addEventListener('click', () => {
    if (current && !tray.hidden) return close();
    if (vendor && !pair.includes(vendor)) {
      const keep = pair.find(id => id && shared(id, vendor).length);
      update(keep ? [keep, vendor] : [vendor, null]);
    } else render(true);
    if (current) return;
    if (pair.every(Boolean)) showResults();
    else choose(pair.indexOf(null));
  });
  slots.forEach((slot, index) => {
    const pick = slot.querySelector('.pair-pick');
    pick.addEventListener('click', () => editing === index ? hidePanels() : choose(index));
    slot.querySelector('.pair-remove').addEventListener('click', () => {
      select(index, null);
      pick.focus({ preventScroll: true });
    });
  });
  search.addEventListener('input', filter);
  options.addEventListener('click', event => {
    const item = event.target.closest('button');
    if (!item || item.disabled) return;
    select(editing, item.dataset.id);
    if (pair.every(Boolean)) compare.focus({ preventScroll: true });
    else choose(pair.indexOf(null));
  });
  picker.addEventListener('keydown', event => {
    const items = [...options.querySelectorAll('button:not([hidden]):enabled')];
    if (event.key === 'Enter' && event.target === search) {
      event.preventDefault();
      items[0]?.click();
    }
    if (event.key !== 'ArrowDown' && event.key !== 'ArrowUp') return;
    event.preventDefault();
    const fields = [search, ...items];
    const next = fields.indexOf(event.target) + (event.key === 'ArrowDown' ? 1 : -1);
    fields[(next + fields.length) % fields.length].focus();
  });
  compare.addEventListener('click', () => preview.hidden ? showResults() : hidePanels());
  tray.querySelector('.pair-close').addEventListener('click', close);
  function dismiss(event) {
    if (!tray.hidden && !tray.contains(event.target)) hidePanels();
  }
  document.addEventListener('pointerdown', dismiss);
  document.addEventListener('focusin', dismiss);
  // The phone keyboard can shrink just the visual viewport above the fixed tray.
  if (window.visualViewport) {
    const viewport = window.visualViewport;
    function fitKeyboard() {
      const keyboard = viewport.scale === 1 ? Math.max(0, innerHeight - viewport.height - viewport.offsetTop) : 0;
      tray.style.setProperty('--keyboard', keyboard + 'px');
    }
    viewport.addEventListener('resize', fitKeyboard);
    viewport.addEventListener('scroll', fitKeyboard);
    fitKeyboard();
  }
  document.addEventListener('keydown', event => {
    if (tray.hidden || event.key !== 'Escape' || event.defaultPrevented || document.querySelector('dialog[open]')) return;
    if (!picker.hidden || !preview.hidden) {
      event.preventDefault();
      const anchor = editing === null ? compare : slots[editing].querySelector('.pair-pick');
      hidePanels();
      anchor.focus({ preventScroll: true });
    } else if (tray.contains(event.target) || event.target === trigger || event.target.closest('.pair-check')) close();
  });
  window.addEventListener('pageshow', event => { if (event.persisted) restore(); });
  restore();
})();
