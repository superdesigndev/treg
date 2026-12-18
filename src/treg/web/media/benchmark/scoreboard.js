(() => {
  const match = document.querySelector('.match');
  const stage = match.querySelector('.stage');
  const tabs = [...match.querySelectorAll('.metrics a')];
  const choices = [...match.querySelectorAll('.choices')];
  const motion = matchMedia('(prefers-reduced-motion: no-preference)');
  const pair = [match.dataset.left, match.dataset.right];
  const breakdown = document.querySelector('.head-to-head');
  const copy = match.querySelector('.copy-match');
  let active = stage.querySelector('.score-face');
  const faces = [active, ...Array.from(match.querySelectorAll('template'), t => t.content.firstElementChild)];
  let openKey;
  let timer;

  function flip(before, after) {
    if (!motion.matches || before.value === after.firstElementChild.textContent) return;
    const next = after.querySelector('.face');
    const bottom = document.createElement('span');
    bottom.textContent = before.value;
    bottom.className = 'face' + (before.value.length > 1 ? ' double' : '') + (before.ahead ? ' mint' : ' paper');
    const upper = bottom.cloneNode(true);
    const lower = next.cloneNode(true);
    bottom.classList.add('lower');
    upper.classList.add('upper');
    lower.classList.add('lower');
    after.append(bottom, upper, lower);
    const first = upper.animate([{ transform: 'rotateX(0)' }, { transform: 'rotateX(-90deg)', filter: 'brightness(.82)' }],
      { duration: 128, easing: 'ease-in', fill: 'forwards' });
    const second = lower.animate([{ transform: 'rotateX(90deg)', filter: 'brightness(.85)' }, { transform: 'rotateX(0)' }],
      { delay: 128, duration: 170, easing: 'cubic-bezier(.18,.72,.22,1)', fill: 'backwards' });
    first.onfinish = () => upper.remove();
    second.onfinish = () => { lower.remove(); bottom.remove(); };
  }

  function readings() {
    return Array.from(active.querySelectorAll('.flap'), tile => ({
      value: tile.firstElementChild.textContent, ahead: tile.classList.contains('ahead')
    }));
  }

  function flipScores(old) {
    active.querySelectorAll('.flap').forEach((tile, i) => {
      tile.querySelectorAll('.lower, .upper').forEach(el => el.remove());
      flip(old[i], tile);
    });
  }

  function show(metric) {
    const next = faces.find(f => f.dataset.metric === metric);
    if (!next || next === active) return;
    closeKey();
    choices.forEach(p => p.hidePopover());
    const old = readings();
    active.replaceWith(next);
    active = next;
    if (breakdown) breakdown.dataset.metric = metric;
    flipScores(old);
    match.querySelector('.announcement').textContent = next.querySelector('.outcome').innerText;
    for (const tab of tabs) {
      if (tab.dataset.metric === metric) tab.setAttribute('aria-current', 'true');
      else tab.removeAttribute('aria-current');
    }
    match.querySelectorAll('.winner-pin').forEach((pin, i) => { pin.hidden = String(i) !== next.dataset.leader; });
    for (const option of match.querySelectorAll('.pair-option')) {
      const url = new URL(option.href);
      url.searchParams.set('metric', metric);
      option.href = url;
    }
    if (motion.matches) {
      next.querySelector('.outcome').animate([{ opacity: .4, transform: 'translateY(4px)' }, { opacity: 1, transform: 'none' }],
        { duration: 190, easing: 'ease-out' });
    }
    document.title = document.title.replace(/· .+ \| treg$/, '· ' + tabs.find(t => t.dataset.metric === metric).textContent + ' | treg');
    resetLink();
  }

  for (const tab of tabs) {
    tab.addEventListener('click', event => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      if (tab.hasAttribute('aria-current')) return;
      history.pushState(null, '', tab.href);
      show(tab.dataset.metric);
    });
  }
  window.addEventListener('popstate', () => show(new URLSearchParams(location.search).get('metric') || 'quality'));

  function place(panel) {
    const rect = panel.previousElementSibling.getBoundingClientRect();
    const view = window.visualViewport;
    const top = view?.offsetTop || 0;
    const height = view?.height || innerHeight;
    const width = document.documentElement.clientWidth;
    const left = rect.left + (rect.width - panel.offsetWidth) / 2;
    const below = top + height - rect.bottom;
    const compact = innerWidth <= 630;
    const pending = !pair[1];
    const above = rect.top - top > below && (!pending || below < 165);
    const edge = above ? rect.top - top : below;
    const centered = pending ? edge < 165 : compact || edge < 245;
    panel.style.setProperty('--room', (centered ? height - 32 : edge - 24) + 'px');
    if (pending) match.style.setProperty('--picker-height', panel.offsetHeight + 'px');
    panel.style.left = (centered || compact ? (width - panel.offsetWidth) / 2
      : Math.max(14, Math.min(left, width - panel.offsetWidth - 14))) + 'px';
    panel.style.top = (centered ? top + (height - panel.offsetHeight) / 2
      : above ? rect.top - panel.offsetHeight - 10 : rect.bottom + 10) + 'px';
  }

  for (const panel of choices) {
    const search = panel.querySelector('input');
    const list = panel.querySelector('.candidates');
    list.addEventListener('click', event => {
      const link = event.target.closest('a');
      if (!link || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      panel.hidePopover();
      if (link.hasAttribute('aria-current')) {
        event.preventDefault();
        return;
      }
      if (motion.matches) {
        try {
          sessionStorage.setItem('benchmark.flip', JSON.stringify({ to: link.href, old: readings() }));
        } catch { /* Links still work without storage. */ }
      }
    });
    const normalize = s => s.toLowerCase().replace(/[^a-z0-9]/g, '');
    function filter() {
      const query = normalize(search.value);
      for (const item of list.children) {
        item.hidden = !normalize(item.querySelector('span').textContent).includes(query) && !normalize(item.dataset.id).includes(query);
      }
      panel.querySelector('.pair-empty').hidden = !!list.querySelector('a:not([hidden])');
      list.scrollTop = 0;
    }
    panel.addEventListener('toggle', event => {
      if (event.newState !== 'open') return;
      search.value = '';
      filter();
      place(panel);
      search.focus({ preventScroll: true });
    });
    search.addEventListener('input', filter);
    panel.addEventListener('keydown', event => {
      const items = [search, ...list.querySelectorAll('a:not([hidden])')];
      if (event.key === 'Enter' && event.target === search) items[1]?.click();
      if (!['ArrowDown', 'ArrowUp'].includes(event.key)) return;
      event.preventDefault();
      const next = items.indexOf(event.target) + (event.key === 'ArrowDown' ? 1 : -1);
      items[(next + items.length) % items.length].focus();
    });
  }
  function reposition() {
    for (const panel of choices) if (panel.matches(':popover-open')) place(panel);
  }
  window.addEventListener('resize', reposition);
  window.addEventListener('scroll', reposition, { passive: true });
  window.visualViewport?.addEventListener('resize', reposition);
  window.visualViewport?.addEventListener('scroll', reposition);
  if (!pair[1] && choices[1].showPopover) {
    choices[1].showPopover();
    place(choices[1]);
    document.fonts.ready.then(reposition);
  }
  try {
    if (pair[1] && new URLSearchParams(location.search).has('left')) {
      sessionStorage.setItem('benchmark.pair', JSON.stringify(pair));
    }
    const previous = JSON.parse(sessionStorage.getItem('benchmark.flip'));
    sessionStorage.removeItem('benchmark.flip');
    if (previous?.to === location.href) flipScores(previous.old);
  } catch { /* Private browsing. */ }

  if (breakdown) {
    const all = breakdown.querySelector('.expand-duels');
    const rows = [...breakdown.querySelectorAll('.duel')];
    function syncDisclosure() {
      const expanded = rows.every(row => row.open);
      all.querySelector('span').textContent = expanded ? 'Collapse all' : 'Expand all';
      all.classList.toggle('expanded', expanded);
    }
    all.hidden = rows.length < 2;
    all.addEventListener('click', () => {
      const expand = rows.some(row => !row.open);
      for (const row of rows) row.open = expand;
    });
    for (const row of rows) row.addEventListener('toggle', syncDisclosure);
    syncDisclosure();
  }
  function resultFor(key) {
    return document.getElementById(key.getAttribute('aria-controls'));
  }
  function closeKey() {
    if (!openKey) return;
    openKey.classList.remove('inspected');
    resultFor(openKey).classList.remove('inspected');
    openKey = null;
  }
  function inspect(key) {
    closeKey();
    if (!key) return;
    openKey = key;
    key.classList.add('inspected');
    resultFor(key).classList.add('inspected');
    const tip = key.querySelector('.match-tip');
    const rect = key.getBoundingClientRect();
    const center = rect.left + rect.width / 2;
    const inset = 12 + tip.offsetWidth / 2;
    const width = document.documentElement.clientWidth;
    tip.style.setProperty('--offset', (Math.min(width - inset, Math.max(inset, center)) - center) + 'px');
  }
  for (const face of faces) {
    for (const key of face.querySelectorAll('.match-key')) {
      key.addEventListener('pointerenter', event => { if (event.pointerType === 'mouse') inspect(key); });
      key.addEventListener('pointerleave', event => { if (event.pointerType === 'mouse') closeKey(); });
      key.addEventListener('focus', () => { if (key.matches(':focus-visible')) inspect(key); });
      key.addEventListener('blur', closeKey);
      key.addEventListener('click', () => {
        closeKey();
        const row = resultFor(key);
        row.open = true;
        row.querySelector('summary').focus({ preventScroll: true });
        row.scrollIntoView({ block: 'center', behavior: motion.matches ? 'smooth' : 'instant' });
      });
    }
  }
  document.addEventListener('pointerdown', event => { if (!openKey?.contains(event.target)) closeKey(); });
  document.addEventListener('keydown', event => { if (event.key === 'Escape') closeKey(); });

  function resetLink() {
    clearTimeout(timer);
    copy.classList.remove('copied');
    copy.querySelector('span').textContent = 'Copy link';
  }
  copy.hidden = !pair[1] || !navigator.clipboard;
  copy.addEventListener('click', async () => {
    const url = match.querySelector('.metrics [aria-current]').href;
    try {
      await navigator.clipboard.writeText(url);
      resetLink();
      copy.classList.add('copied');
      copy.querySelector('span').textContent = 'Copied';
      timer = setTimeout(resetLink, 1600);
    } catch { window.prompt('Copy comparison link', url); }
  });
})();
