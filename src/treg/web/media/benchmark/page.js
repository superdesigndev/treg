/* All rankings, test links and badge claims are rendered on the server. */
(function () {
  // Pointer cues never delay a keystroke or move the keyboard focus target.
  const root = document.documentElement;
  document.addEventListener('pointerdown', () => root.classList.add('pointer'), true);
  document.addEventListener('keydown', () => root.classList.remove('pointer'), true);

  // The work-email example is complete in HTML. Reuse its keys for the other six prompts.
  const exam = document.querySelector('.exam');
  if (exam) {
    const replay = exam.querySelector('.replay');
    const questions = exam.querySelectorAll('.question');
    const controls = exam.querySelector('.example-controls');
    const steps = controls.querySelectorAll('.example-step');
    const autoplay = controls.querySelector('.autoplay');
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    const keys = Array.from(exam.querySelectorAll('.vendor-key'));
    const signals = exam.querySelectorAll('.signal');
    const rows = exam.querySelectorAll('.answer');
    const answer = key => document.getElementById(key.getAttribute('aria-controls'));
    const ease = getComputedStyle(exam).getPropertyValue('--ease-out').trim();
    let current = 0;
    let cycling = !reduced.matches;
    let inView = false;
    let progress;
    let exit;

    function show(index) {
      questions[current].setAttribute('aria-hidden', 'true');
      steps[current].setAttribute('aria-current', 'false');
      current = index;
      questions[current].setAttribute('aria-hidden', 'false');
      steps[current].setAttribute('aria-current', 'true');
      const groups = JSON.parse(questions[current].dataset.groups);
      rows.forEach((row, i) => {
        const [names, reply] = groups[i];
        row.querySelector('.respondents').textContent = [...names].join(' ');
        row.querySelector('.reply span').textContent = reply;
        const grade = row.dataset.grade;
        const label = grade === 'miss' ? (names.length === 1 ? 'no answer' : 'unanswered') : grade;
        row.querySelector('.verdict').textContent = names.length + ' ' + label;
      });
      keys.forEach((key, i) => {
        const letter = key.querySelector('.vendor-letter').textContent;
        const row = rows[groups.findIndex(([names]) => names.includes(letter))];
        const { grade, points } = row.dataset;
        key.className = 'vendor-key ' + grade;
        signals[i].setAttribute('class', 'signal ' + grade);
        key.setAttribute('aria-label', 'Vendor ' + letter + ', ' + points + (points === '0' ? ' points' : ' point'));
        key.setAttribute('aria-controls', row.id);
        key.setAttribute('aria-describedby', row.id);
        key.querySelector('use').setAttribute('href', '#mark-' + grade);
        key.querySelector('.points').textContent = points;
      });
    }

    function select(selected) {
      keys.forEach(key => key.setAttribute('aria-pressed', String(key === selected)));
      rows.forEach(row => row.classList.toggle('lit', !!selected && row === answer(selected)));
      signals.forEach((path, i) => path.classList.toggle('lit', selected === keys[i]));
    }

    function grade(key, i, hit) {
      // Shorter inner traces launch later so the switches strike in reading order.
      const travel = 260 + Math.abs(i - 2) * 125;
      signals[i].animate([
        { strokeDashoffset: .12, opacity: 0 },
        { opacity: 1, offset: .12 },
        { opacity: 1, offset: .9 },
        { strokeDashoffset: -1, opacity: 0 }
      ], { delay: hit - travel, duration: travel, easing: 'ease-in-out' });
      key.querySelector('.cap-face').animate([
        { transform: 'translateY(0)' },
        { transform: 'translateY(9%)', offset: .25, easing: ease },
        { transform: 'translateY(0)' }
      ], { delay: hit, duration: 290 });
      key.querySelector('.cap-face i').animate([{opacity: .12}, {opacity: 1}],
        { delay: hit + 35, duration: 80, fill: 'backwards' });
      key.querySelector('.cap-face svg').animate([
        { transform: 'scale(.82)', opacity: 0 }, { transform: 'scale(1)', opacity: 1 }
      ], { delay: hit + 45, duration: 210, easing: ease, fill: 'backwards' });
      key.querySelector('.points').animate([
        { transform: 'translateY(7px)', opacity: 0 }, { transform: 'translateY(0)', opacity: 1 }
      ], { delay: hit + 90, duration: 270, easing: ease, fill: 'backwards' });
      answer(key).querySelector('.strike')?.animate([{transform: 'scaleX(0)'}, {transform: 'scaleX(1)'}],
        { delay: hit + 80, duration: 240, easing: ease, fill: 'backwards' });
    }

    function stop() {
      if (progress) progress.onfinish = null;
      if (exit) exit.onfinish = null;
      progress = null;
      exit = null;
      exam.getAnimations({ subtree: true }).forEach(animation => animation.cancel());
    }
    function play() {
      questions[current].querySelector('.spark').animate([{transform: 'scale(.5) rotate(-45deg)'}, {transform: 'none'}],
        { duration: 460, easing: ease });
      const hit = i => 720 + i * 235;
      keys.forEach((key, i) => grade(key, i, hit(i)));
      rows.forEach((row, i) => {
        const first = keys.findIndex(key => answer(key) === row);
        row.querySelector('.respondents').animate([{color: 'var(--mut)'}, {color: 'var(--grade)'}],
          { delay: hit(first), duration: 180, fill: 'backwards' });
        row.querySelector('.verdict').animate([{opacity: 0}, {opacity: 1}],
          { delay: hit(keys.length - 1) + 90 + i * 70, duration: 220, fill: 'backwards' });
      });
    }

    // Grading takes 2.1s. Hold the complete result for another 640ms.
    function schedule() {
      if (exit || !cycling || !inView || document.hidden) return;
      progress = steps[current].querySelector('i').animate(
        [{ transform: 'scaleX(.15)' }, { transform: 'scaleX(1)' }], 2750);
      progress.onfinish = () => change((current + 1) % steps.length);
    }
    function change(index) {
      stop();
      select(null);
      if (reduced.matches) {
        show(index);
        return;
      }
      // Keep the wiring and switch housings stationary as the example changes.
      const values = exam.querySelectorAll('.answer, .points, .cap-face svg, .cap-face i');
      const fade = { duration: 150, fill: 'forwards' };
      values.forEach(el => el.animate([{opacity: 1}, {opacity: 0}], fade));
      exit = questions[current].animate([
        { opacity: 1, transform: 'none' }, { opacity: 0, transform: 'translateY(-5px)' }
      ], fade);
      exit.onfinish = () => {
        stop();
        show(index);
        [questions[current], ...rows].forEach(el => el.animate([
          { opacity: 0, transform: 'translateY(6px)' }, { opacity: 1, transform: 'none' }
        ], { duration: 260, easing: ease }));
        play();
        schedule();
      };
    }
    function setCycling(on) {
      cycling = on;
      autoplay.classList.toggle('paused', !on);
      autoplay.title = on ? 'Pause examples' : 'Play examples';
      autoplay.setAttribute('aria-label', autoplay.title);
      if (!on) stop();
      else schedule();
    }
    function visibility() {
      if (!cycling || exit) return;
      if (!inView || document.hidden) {
        progress?.pause();
      } else if (progress) {
        progress.play();
      } else {
        play();
        schedule();
      }
    }

    keys.forEach(key => {
      key.disabled = false;
      key.addEventListener('click', () => {
        setCycling(false);
        select(key.getAttribute('aria-pressed') === 'true' ? null : key);
      });
    });
    steps.forEach((step, i) => step.addEventListener('click', () => {
      setCycling(false);
      change(i);
    }));
    autoplay.addEventListener('click', () => setCycling(!cycling));
    replay.addEventListener('click', () => {
      stop();
      select(null);
      play();
      schedule();
    });
    controls.hidden = false;
    function preferences() {
      replay.hidden = autoplay.hidden = reduced.matches;
      if (reduced.matches) setCycling(false);
    }
    preferences();
    reduced.addEventListener('change', preferences);
    exam.addEventListener('focusin', event => {
      if (event.target !== autoplay && event.target.matches(':focus-visible') && cycling) setCycling(false);
    });
    document.addEventListener('visibilitychange', visibility);
    const middle = exam.getBoundingClientRect().top + exam.offsetHeight / 2;
    inView = middle > 0 && middle < innerHeight;
    visibility();
    const observer = new IntersectionObserver(([entry]) => {
      inView = entry.intersectionRatio >= .5;
      visibility();
    }, { threshold: .5 });
    observer.observe(exam);
  }

  // Each podium rises once. The scores and links are usable from the first frame.
  const podiums = document.querySelectorAll('.podium');
  if (podiums.length && matchMedia('(prefers-reduced-motion: no-preference)').matches) {
    const reveal = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        entry.target.classList.add('arrived');
        reveal.unobserve(entry.target);
      }
    }, { threshold: .18 });
    podiums.forEach(podium => reveal.observe(podium));
  }

  const scorecard = document.querySelector('.scorecard');
  if (scorecard) {
    const grid = scorecard.querySelector('.score-grid');
    const keys = [...scorecard.querySelectorAll('.score-key button')];
    const note = scorecard.querySelector('.score-total p');
    const caption = note.textContent;
    const replay = scorecard.querySelector('.replay');
    const reduced = matchMedia('(prefers-reduced-motion: reduce)');
    const ease = getComputedStyle(scorecard).getPropertyValue('--ease-out').trim();
    let pinned;
    let effects = [];
    grid.removeAttribute('title');

    function finish() {
      observer.disconnect();
      scorecard.classList.remove('pending');
      effects.forEach(effect => effect.cancel());
      effects = [];
    }
    function highlight(key) {
      if (key) finish();
      scorecard.dataset.highlight = key?.dataset.grade || '';
      note.textContent = key?.dataset.rule || caption;
      keys.forEach(button => {
        button.classList.toggle('lit', button === key);
        button.setAttribute('aria-pressed', String(button === pinned));
      });
    }
    function score() {
      finish();
      pinned = null;
      highlight(null);
      if (reduced.matches) return;
      function reveal(node, delay, duration, start) {
        effects.push(node.animate([start, { opacity: 1, transform: 'none' }],
          { delay, duration, easing: ease, fill: 'backwards' }));
      }
      [...grid.children].forEach((cell, i) => {
        const delay = Math.floor(i / 10) * 70 + (i % 10) * 15;
        reveal(cell, delay, 220, { opacity: .08, transform: 'translateY(2px) scale(.7)' });
      });
      keys.forEach((key, i) => reveal(key.querySelector('b'), 500 + i * 90, 230,
        { opacity: 0, transform: 'translateY(5px)' }));
      reveal(scorecard.querySelector('.equation'), 760, 240, { opacity: 0, transform: 'translateY(4px)' });
      reveal(scorecard.querySelector('.equation strong'), 880, 260,
        { opacity: 0, transform: 'scale(.85)' });
    }
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.intersectionRatio >= .4) score();
    }, { threshold: .4 });
    if (!reduced.matches) {
      scorecard.classList.add('pending');
      observer.observe(scorecard);
    }
    replay.hidden = reduced.matches;
    replay.addEventListener('click', score);
    reduced.addEventListener('change', () => {
      replay.hidden = reduced.matches;
      if (reduced.matches) finish();
    });
    keys.forEach(key => {
      key.disabled = false;
      key.addEventListener('pointerenter', event => {
        if (event.pointerType === 'mouse') highlight(key);
      });
      key.addEventListener('pointerleave', () => highlight(pinned));
      key.addEventListener('focus', () => {
        if (key.matches(':focus-visible')) highlight(key);
      });
      key.addEventListener('click', () => {
        pinned = pinned === key ? null : key;
        highlight(pinned);
      });
    });
    scorecard.addEventListener('focusout', event => {
      if (!scorecard.contains(event.relatedTarget)) {
        pinned = null;
        highlight(null);
      }
    });
    scorecard.addEventListener('keydown', event => {
      if (event.key === 'Escape') {
        pinned = null;
        highlight(null);
      }
    });
  }

  const jump = document.querySelector('.jump');
  const finder = document.querySelector('.finder');
  const list = finder?.querySelector('#vendors');
  const input = finder?.querySelector('input');
  const matches = (value, query) => value.toLowerCase().replace(/\s+/g, '').includes(query);
  const queryFor = field => field.value.toLowerCase().replace(/\s+/g, '');

  if (finder) {
    finder.hidden = false;
    const links = Array.from(list.querySelectorAll('a'));
    const compare = document.querySelector('.vendor-tools a.pair-trigger');
    const comparePath = compare.pathname;
    window.addEventListener('pageshow', () => {
      compare.href = comparePath;
      try {
        const saved = JSON.parse(sessionStorage.getItem('benchmark.pair'));
        if (!Array.isArray(saved) || saved.length !== 2) return;
        const [left, right] = saved.filter(id => links.some(a => a.dataset.name === id));
        if (left) {
          const query = new URLSearchParams({ left });
          if (right && right !== left) query.set('right', right);
          compare.search = query;
        }
      } catch { /* The plain link still works when storage is blocked. */ }
    });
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
  const grids = document.querySelectorAll('[data-answer-vendor]');
  if (grids.length || document.querySelector('.duels')) {
    // Browser zoom and moving between displays can change the physical pixel size.
    function syncPixelSize() {
      const ratio = window.devicePixelRatio;
      root.style.setProperty('--device-pixel', 1 / ratio + 'px');
      matchMedia(`(resolution: ${ratio}dppx)`).addEventListener('change', syncPixelSize, { once: true });
    }
    syncPixelSize();
  }
  if (grids.length) {
    const tip = document.createElement('div');
    tip.className = tip.id = 'answer-tip';
    tip.setAttribute('role', 'tooltip');
    tip.hidden = true;
    tip.innerHTML = `<div class="answer-heading"><img alt=""><strong></strong><small>Per 100 questions</small></div>
      <div class="key"><span><i class="r"></i><b></b> right</span>
      <span><i class="w"></i><b></b> wrong</span><span><i></i><b></b> no answer</span></div>`;
    document.body.append(tip);
    const logo = tip.querySelector('img');
    const name = tip.querySelector('strong');
    const counts = tip.querySelectorAll('b');
    const nav = document.querySelector('.nav');
    const vendorLogo = document.querySelector('.vtop .vl');
    let active, timer, dismissed;

    function hide() {
      clearTimeout(timer);
      active?.link.removeAttribute('aria-describedby');
      active = null;
      tip.hidden = true;
    }

    // The vendor or test link covers the row. Only show details over the grid.
    function overGrid(grid, event) {
      const rect = grid.getBoundingClientRect();
      const pad = event.pointerType === 'touch' ? Math.max(0, (24 - rect.height) / 2) : 0;
      return event.clientX >= rect.left && event.clientX <= rect.right &&
        event.clientY >= rect.top - pad && event.clientY <= rect.bottom + pad;
    }

    function position() {
      const { grid, row, link } = active;
      const rect = grid.getBoundingClientRect();
      const top = nav.getBoundingClientRect().bottom;
      if (!rect.width || rect.bottom <= top || rect.top >= window.innerHeight) return hide();
      // Line up the first swatch with the grid. On phones keep the whole row visible.
      const stacked = rect.top >= link.getBoundingClientRect().bottom;
      const anchor = stacked ? row.getBoundingClientRect() : rect;
      const x = stacked ? anchor.left + (anchor.width - tip.offsetWidth) / 2 : rect.left - 13;
      const above = anchor.top - tip.offsetHeight - 8;
      const y = above >= top + 4 ? above : anchor.bottom + 8;
      tip.style.left = Math.round(Math.max(8, Math.min(x, root.clientWidth - tip.offsetWidth - 8))) + 'px';
      tip.style.top = Math.round(y) + 'px';
    }

    grids.forEach(grid => {
      grid.removeAttribute('title');
      const row = grid.closest('.row, .tr');
      const link = row.querySelector('.vn, .go');
      const source = vendorLogo || link.querySelector('img');
      function show(pointer) {
        if (active?.link === link) return;
        hide();
        active = { grid, row, link, pointer };
        timer = setTimeout(() => {
          logo.src = source.src;
          name.textContent = grid.dataset.answerVendor;
          grid.dataset.counts.split(' ').forEach((n, i) => counts[i].textContent = n);
          tip.hidden = false;
          link.setAttribute('aria-describedby', tip.id);
          position();
        }, pointer ? 100 : 0);
      }

      row.addEventListener('pointermove', event => {
        if (event.pointerType === 'touch') return;
        if (!overGrid(grid, event)) {
          dismissed = null;
          if (active?.link === link && active.pointer) hide();
        } else if (dismissed !== grid) {
          if (active?.link === link) active.pointer = event;
          else show(event);
        }
      });
      row.addEventListener('pointerleave', () => {
        dismissed = null;
        if (active?.link === link && active.pointer) hide();
      });
      link.addEventListener('focus', () => {
        if (link.matches(':focus-visible')) show();
      });
      link.addEventListener('blur', () => { if (active?.link === link) hide(); });
      row.addEventListener('click', event => {
        if (event.pointerType !== 'touch' || !overGrid(grid, event)) return;
        event.preventDefault();
        show();
      });
    });
    document.addEventListener('keydown', event => {
      if (event.key !== 'Escape' || !active) return;
      event.preventDefault();
      dismissed = active.pointer ? active.grid : null;
      hide();
    });
    document.addEventListener('pointerdown', hide);
    find?.addEventListener('input', hide);
    window.addEventListener('scroll', () => {
      if (!active) return;
      const { grid, pointer, link } = active;
      const anchored = pointer ? overGrid(grid, pointer) : link.matches(':focus-visible');
      if (!anchored) hide();
      else if (!tip.hidden) position();
    }, { passive: true });
    window.addEventListener('resize', hide);
  }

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

  const controls = document.querySelector('.badge-controls');
  if (controls) {
    const hero = controls.closest('.best');
    const cabinet = controls.parentElement;
    const cards = hero.querySelectorAll('.plaque');
    const details = hero.querySelectorAll('.highlight');
    const share = hero.querySelector('[data-open]');
    const rankings = hero.querySelector('.btns a');
    const count = controls.querySelector('b');
    const reduce = matchMedia('(prefers-reduced-motion: reduce)');
    const easing = getComputedStyle(hero).getPropertyValue('--ease-out').trim();
    let current = 0;

    function resetCard(card) {
      card.getAnimations().forEach(animation => {
        animation.onfinish = null;
        animation.cancel();
      });
      card.style.zIndex = '';
    }

    function browse(direction, keyboard = false) {
      cabinet.classList.add('browsed');
      const previous = cards[current];
      const from = getComputedStyle(previous).transform;
      details[current].setAttribute('aria-hidden', 'true');
      current = (current + direction + cards.length) % cards.length;
      const card = cards[current];
      const copy = details[current];
      resetCard(previous);
      resetCard(card);
      card.hidden = false;
      copy.setAttribute('aria-hidden', 'false');
      copy.getAnimations().forEach(animation => animation.cancel());
      share.dataset.open = copy.dataset.share;
      rankings.href = copy.dataset.rankings;
      count.textContent = current + 1;
      if (keyboard || reduce.matches) {
        cards.forEach(item => {
          if (item !== card && !item.hidden) {
            resetCard(item);
            item.hidden = true;
          }
        });
        return;
      }

      previous.style.zIndex = '2';
      const out = previous.animate([
        { transform: from, opacity: 1 },
        { opacity: 1, offset: .72 },
        { transform: `translateX(${direction * 128}%) rotate(${direction * 12}deg)`, opacity: 0 }
      ], { duration: 245, easing: 'cubic-bezier(.32,0,.22,1)', fill: 'forwards' });
      out.onfinish = () => {
        previous.hidden = true;
        previous.style.zIndex = '';
        out.cancel();
      };
      card.animate([
        { transform: `translateX(${-direction * 4}%) scale(.965) rotate(${-direction * 4}deg)` },
        { transform: 'none' }
      ], { duration: 245, easing });
      copy.animate([{ opacity: .3, transform: 'translateY(4px)' }, { opacity: 1, transform: 'none' }],
        { duration: 170, easing });
    }

    controls.hidden = false;
    controls.querySelectorAll('button').forEach((button, i) => {
      button.addEventListener('click', event => browse(i ? 1 : -1, event.detail === 0));
    });
    controls.addEventListener('keydown', event => {
      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
        event.preventDefault();
        browse(event.key === 'ArrowLeft' ? -1 : 1, true);
      }
    });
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
