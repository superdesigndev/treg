(() => {
  const bar = document.querySelector('.launch-bar');
  if (!bar) return;
  const key = bar.dataset.dismissKey || 'treg_launch_bar_dismissed_smart_router';
  try {
    bar.hidden = localStorage.getItem(key) === '1';
  } catch {}
  const dismiss = bar.querySelector('button');
  dismiss.addEventListener('click', () => {
    bar.hidden = true;
    try {
      localStorage.setItem(key, '1');
    } catch {}
  });
  dismiss.hidden = false;
})();
