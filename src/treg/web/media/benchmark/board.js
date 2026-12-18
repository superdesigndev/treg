// The completed example is always present in HTML, including with motion disabled.
(function () {
  const demo = document.querySelector('.board-demo');
  if (!demo) return;
  const replay = demo.querySelector('.demo-replay');
  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const ease = getComputedStyle(demo).getPropertyValue('--ease-out').trim();
  const effects = [];

  function reset() {
    effects.splice(0).forEach(effect => effect.cancel());
    replay.hidden = reduced.matches;
  }

  function run(selector, frames, delay, duration, easing = ease, stagger = 0) {
    demo.querySelectorAll(selector).forEach((el, i) => {
      const options = { delay: delay + stagger * i, duration, easing, fill: 'backwards' };
      effects.push(el.animate(frames, options));
    });
  }

  function appear(selector, delay, transform, stagger = 0) {
    run(selector, [{ opacity: 0, transform }, { opacity: 1, transform: 'none' }], delay, 320, ease, stagger);
  }

  function stamp(delay) {
    run('.px-check', [
      { opacity: 0, transform: 'scale(1.8) rotate(-10deg)' },
      { opacity: 1, transform: 'scale(.9)' }, { transform: 'none' }
    ], delay, 260);
  }

  function printSlip(start) {
    run('.lcd', [{ opacity: .6 }, { opacity: 1 }], 540, 200);
    run('.envelope', [
      { transform: 'translateY(20%) scale(.82)' }, { transform: 'translateY(-3%) scale(1.04)' }, { transform: 'none' }
    ], 535, 330);
    run('.letter', [{ transform: 'translateY(24%)' }, { transform: 'none' }], 615, 300);
    run('.glint, .streaks', [{ opacity: 0 }, { opacity: 1 }, {}], 750, 460);
    // Retract on replay, then print in one continuous pass.
    run('.mail-slip', [
      { transform: start, easing: 'ease-in' },
      { transform: 'translateY(-102%)', offset: .14 },
      { transform: 'translateY(-102%)', offset: .66, easing: 'ease-out' },
      { transform: 'none' }
    ], 0, 1300, 'linear');
    stamp(1260);
  }

  function deliverLetter() {
    run('.post-note', [
      { opacity: 0, transform: 'translateY(58%)' }, { opacity: 1, offset: .25 }, { transform: 'none' }
    ], 520, 450, 'ease-out');
    run('.post-seal', [
      { opacity: 0, transform: 'scale(1.5) rotate(-16deg)' },
      { opacity: 1, transform: 'scale(.94) rotate(2deg)' }, { transform: 'none' }
    ], 940, 330);
    stamp(1080);
  }

  function pageNumber() {
    appear('.pager-status i', 475, 'scaleY(.12)', 70);
    run('.px-handset', [
      { transform: 'rotate(0)' }, { transform: 'rotate(-16deg)' }, { transform: 'rotate(14deg)' },
      { transform: 'rotate(-11deg)' }, { transform: 'rotate(6deg)' }, { transform: 'none' }
    ], 680, 465, 'linear');
    appear('.digits', 580, 'translateY(12%)');
    appear('.digits span span', 610, 'translateY(100%)', 33);
    run('.pager-lights i', [{ background: '#27e67e' }, {}], 1090, 300, 'ease-out', 55);
  }

  function findFace() {
    run('.portraits', [{ transform: 'translateX(29%)' }, { transform: 'none' }], 440, 620, 'cubic-bezier(.25,.15,.2,1)');
    run('.portraits i:nth-child(3)', [{ background: '#fff' }, {}], 875, 230);
    appear('.focus-ring', 880, 'scale(1.24)');
    appear('.match', 1000, 'translateY(15%)');
    stamp(1200);
  }

  function fillBadge() {
    run('.credential', [{ transform: 'rotate(-2deg)' }, { transform: 'rotate(1deg)' }, { transform: 'none' }], 480, 540, 'ease-in-out');
    run('.id-portrait svg', [{ clipPath: 'inset(0 0 100%)' }, { clipPath: 'inset(0)' }], 510, 440, 'ease-out');
    run('.id-portrait i', [
      { transform: 'translateY(4cqw)', opacity: 0 }, { opacity: 1, offset: .15 },
      { opacity: 1, offset: .84 }, { transform: 'translateY(21cqw)', opacity: 0 }
    ], 510, 440, 'ease-out');
    appear('.id-data > *', 710, 'translateX(-6px)', 115);
    run('.id-code', [{ clipPath: 'inset(0 100% 0 0)' }, { clipPath: 'inset(0)' }], 900, 410, 'ease-out');
    stamp(1170);
  }

  function findCompany() {
    run('.skyline', [{ transform: 'translateY(28%)' }, { transform: 'none' }], 360, 490);
    run('.loupe', [
      { transform: 'translateX(-160%) rotate(-18deg)' },
      { transform: 'translateX(102%) rotate(8deg)', offset: .55, easing: ease },
      { transform: 'none' }
    ], 450, 760, 'ease-in-out');
    appear('.loupe .px-cloud', 970, 'scale(.45)');
    run('.terminal-cursor', [{ opacity: 1 }, { opacity: 0 }, { opacity: 1 }], 1030, 300, 'steps(2, end)');
    appear('.match', 1330, 'translateY(15%)');
    stamp(1530);
  }

  function locateOffice() {
    run('.itinerary path', [{ strokeDashoffset: 1 }, { strokeDashoffset: 0 }], 450, 650, 'ease-in-out');
    run('.streets .px-pin', [
      { opacity: 0, transform: 'translateY(-75%)' }, { opacity: 1, transform: 'scaleY(.92)' }, { transform: 'none' }
    ], 970, 340);
    appear('.map-label', 1090, 'translateX(-8%) scale(.92)');
    stamp(1280);
  }

  const sequences = {
    'work-email': printSlip, 'personal-email': deliverLetter, 'phone': pageNumber,
    'people-search': findFace, 'people-enrich': fillBadge,
    'company-search': findCompany, 'company-enrich': locateOffice
  };

  function play(repeat) {
    const slip = demo.querySelector('.mail-slip');
    const start = repeat && slip ? getComputedStyle(slip).transform : 'translateY(-102%)';
    reset();
    if (reduced.matches) return;
    run('.demo-source span', [
      { transform: 'none' }, { transform: 'translateY(3px)', offset: .35, easing: ease }, { transform: 'none' }
    ], 100, 340, 'ease-in');
    run('.pulse', [
      { strokeDashoffset: .24, opacity: 0 }, { opacity: 1, offset: .15 },
      { opacity: 1, offset: .85 }, { strokeDashoffset: -1, opacity: 0 }
    ], 210, 420, 'ease-in-out');
    sequences[demo.dataset.test](start);
  }

  play(false);
  replay.addEventListener('click', () => play(true));
  reduced.addEventListener('change', reset);
})();
