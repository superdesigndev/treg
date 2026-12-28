(function () {
  var FLAG = 'google-one-tap', VISIBLE_MS = 8000, TICK_MS = 250;
  var desktop = window.matchMedia('(min-width: 1024px) and (hover: hover) and (pointer: fine)').matches;
  var dialog = document.getElementById('signin-scrim');
  if (!desktop || !dialog) return;

  var visibleMs = 0, last = Date.now();
  var dialogOpen = function () { return dialog.classList.contains('open'); };

  function track(event) {
    if (window.TregTracking) window.TregTracking.capture(event);
  }

  function signIn(credential) {
    track('google_one_tap_accepted');
    var form = document.createElement('form');
    form.method = 'post';
    form.action = '/auth/google/one-tap/callback';
    var field = document.createElement('input');
    field.type = 'hidden'; field.name = 'credential'; field.value = credential;
    form.appendChild(field);
    document.body.appendChild(form);
    form.submit();
  }

  function loadGoogle() {
    return new Promise(function (resolve, reject) {
      var s = document.createElement('script');
      s.src = 'https://accounts.google.com/gsi/client'; s.async = true;
      s.onload = resolve; s.onerror = reject;
      document.head.appendChild(s);
    });
  }

  function show() {
    fetch('/auth/google/one-tap/start', {method: 'POST', credentials: 'same-origin'}).then(function (r) {
      if (!r.ok) throw new Error('one tap unavailable');
      return Promise.all([r.json(), loadGoogle()]);
    }).then(function (ready) {
      if (dialogOpen()) return;
      var google = window.google.accounts.id;
      google.initialize({client_id: ready[0].client_id, nonce: ready[0].nonce, context: 'signin',
        auto_select: false, cancel_on_tap_outside: false,
        callback: function (answer) { signIn(answer.credential); }});
      new MutationObserver(function () { if (dialogOpen()) google.cancel(); })
        .observe(dialog, {attributes: true, attributeFilter: ['class']});
      google.prompt();
      track('google_one_tap_requested');
    }).catch(function () {});
  }

  var timer = setInterval(function () {
    var now = Date.now();
    if (document.visibilityState === 'visible') visibleMs += Math.min(now - last, 2 * TICK_MS);
    last = now;
    if (dialogOpen() || (visibleMs < VISIBLE_MS && window.scrollY < window.innerHeight)) return;
    clearInterval(timer);
    if (!window.posthog || !window.posthog.onFeatureFlags) return;
    var asked = false;
    window.posthog.onFeatureFlags(function () {
      if (asked || window.posthog.getFeatureFlag(FLAG, {send_event: false}) === undefined) return;
      asked = true;
      if (window.posthog.getFeatureFlag(FLAG) === 'test') show();
    });
  }, TICK_MS);
})();
