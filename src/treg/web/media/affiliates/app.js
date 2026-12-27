(() => {
  "use strict";
  document.documentElement.classList.add("js");
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  $$('a[href^="https://partners.dub.co/treg"]').forEach((a) => {
    a.addEventListener("click", () => window.TregTracking?.capture("affiliate_apply_clicked", {
      placement: new URL(a.href).searchParams.get("utm_content"),
    }));
  });
  const RATE = 0.2, MONTHS = 6;
  const cents = (n) => "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const usd = (n) => (Number.isInteger(n) ? "$" + n.toLocaleString("en-US") : cents(n));
  const num = (n) => n.toLocaleString("en-US", { maximumFractionDigits: 1 });
  const short = (n) => (n < 10000 ? usd(n) : "$" + (n < 1e6 ? +(n / 1e3).toFixed(n < 1e5 ? 1 : 0) + "k" : +(n / 1e6).toFixed(2) + "M"));
  const press = (list, on) => list.forEach((b) => b.setAttribute("aria-pressed", String(b === on)));

  /* nav: paper by default, obsidian while a dark band is underneath */
  const nav = $("#nav"), darks = $$("section.ob, footer.ob").filter((e) => !e.classList.contains("stage"));
  const navState = () => {
    nav.classList.toggle("scrolled", scrollY > 8);
    nav.classList.toggle("dk", darks.some((d) => { const r = d.getBoundingClientRect(); return r.top <= 32 && r.bottom > 32; }));
  };
  addEventListener("scroll", navState, { passive: true });
  navState();

  /* hero: three teams. A row is 5 squares, so 1 square in 5 is the 20% share. */
  const TEAMS = {
    solo: { name: "Solo AI Builder", row: 20, months: [20, 20, 20, 40, 40, 40], note: "One builder, $20 a month at first, then $40." },
    agency: { name: "GTM Agency Team", row: 100, months: [200, 200, 200, 200, 200, 200], note: "An agency topping up a steady $200 a month." },
    fleet: { name: "Active Agent Fleet", row: 300, months: [600, 600, 600, 900, 900, 900], note: "A team running agents daily, growing from $600 to $900 a month." },
  };
  const cols = $("#cols"), personas = $$("#personas button");
  let team = "agency", month = MONTHS;
  for (let m = 1; m <= MONTHS; m++) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "col";
    b.innerHTML = '<span class="sum"></span><span class="bk new"><i></i><i></i></span><span class="bk old"><i></i><i></i></span><span class="m">M' + m + "</span>";
    b.addEventListener("click", () => { month = m; hero(); });
    cols.append(b);
  }
  function hero() {
    const t = TEAMS[team];
    let sum = 0, through = 0;
    [...cols.children].forEach((b, i) => {
      const add = t.months[i], before = sum;
      sum += add;
      if (i + 1 === month) through = sum;
      $(".new", b).style.setProperty("--n", add / t.row);
      $(".old", b).style.setProperty("--n", before / t.row);
      $(".sum", b).textContent = usd(sum);
      b.classList.toggle("after", i + 1 > month);
      b.setAttribute("aria-pressed", String(i + 1 === month));
      b.setAttribute("aria-label", "Month " + (i + 1) + ": " + usd(add) + " top-up, " + usd(sum) + " so far, " + cents(sum * RATE) + " to you");
    });
    $("#key-unit").textContent = "1 square = " + usd(t.row / 5) + " of top-ups";
    $("#slip-who").textContent = t.name;
    $("#slip-month").textContent = "Month " + month + " of " + MONTHS;
    $("#slip-top").textContent = cents(through);
    $("#slip-pay").textContent = cents(through * RATE);
    $("#slip-note").textContent = t.note + (through * RATE < 100 ? " Under $100, it waits for the payout minimum." : "");
  }
  personas.forEach((b) => b.addEventListener("click", () => { team = b.dataset.p; month = MONTHS; press(personas, b); hero(); }));
  hero();

  /* calculator */
  const rc = $("#r-clicks"), rv = $("#r-conv"), rt = $("#r-top"), presets = $$("#presets button"), modes = $$("#modes button"), coh = $("#coh");
  let mode = "single";
  const cells = [], amts = [];
  for (let r = 0; r < MONTHS; r++) for (let c = 0; c < MONTHS; c++) { const i = document.createElement("i"); coh.append(i); cells.push([r, c, i]); }
  for (let c = 1; c <= MONTHS; c++) { const s = document.createElement("span"); s.textContent = "M" + c; coh.append(s); }
  for (let c = 0; c < MONTHS; c++) { const s = document.createElement("span"); s.className = "amt"; coh.append(s); amts.push(s); }
  function calc() {
    const clicks = +rc.value, conv = +rv.value, top = +rt.value, stacked = mode === "stacked";
    const cust = Math.round(clicks * conv) / 100;
    const perMonth = Math.round(cust * top * RATE * 100) / 100;
    const window6 = perMonth * MONTHS;
    const units = stacked ? (MONTHS * (MONTHS + 1)) / 2 : MONTHS;
    const total = perMonth * units, steady = stacked ? window6 : perMonth;
    [rc, rv, rt].forEach((r) => r.style.setProperty("--f", ((r.value - r.min) / (r.max - r.min)) * 100 + "%"));
    $("#o-clicks").textContent = num(clicks);
    $("#o-conv").textContent = conv + "%";
    $("#o-top").textContent = usd(top);
    rv.setAttribute("aria-valuetext", conv + "%");
    rt.setAttribute("aria-valuetext", usd(top));
    const tt = $("#t-total");
    tt.textContent = usd(total);
    tt.classList.toggle("long", tt.textContent.length > 7);
    $("#t-label").textContent = stacked ? "Commission over your first 6 months of publishing" : "Commission over 6 months";
    $("#s-month-l").textContent = stacked ? "Commission in month 6" : "Commission each month";
    $("#s-month").textContent = usd(steady);
    $("#s-epc").textContent = cents((window6 / clicks) * 100);
    $("#s-cust-l").textContent = stacked ? "Customers in month 6" : "Paying customers";
    $("#s-cust").textContent = num(stacked ? cust * MONTHS : cust);
    cells.forEach(([r, c, i]) => { i.className = (stacked ? c >= r : r === 0) ? (r === 0 ? "on first" : "on") : ""; });
    amts.forEach((s, c) => { s.textContent = short(perMonth * (stacked ? c + 1 : 1)); });
    coh.setAttribute("aria-label", stacked
      ? "Six cohorts stacking up: commission grows from " + usd(perMonth) + " in month 1 to " + usd(steady) + " in month 6"
      : "One cohort paying " + usd(perMonth) + " in each of 6 months");
    $("#coh-key").textContent = "Bright top row: month 1 cohort. " + (stacked ? "Emerald rows: stacking monthly cohorts." : "Steady publishing fills the rows below.");
    $("#formula").textContent = stacked
      ? num(cust) + " customers x " + usd(top) + " x 20% x 21 cohort months = " + usd(total)
      : num(cust) + " customers x " + usd(top) + " x 20% x 6 months = " + usd(total);
    $("#formula-note").textContent = (stacked
      ? "The same clicks every month. Each lit block is one month of customers paying: 1+2+3+4+5+6\u00a0=\u00a021. EPC counts each click's full 6-month window."
      : "One month of clicks, followed for its full 6 months.")
      + (steady < 100 ? " A month under $100 waits until your balance reaches the $100 minimum." : "");
  }
  [rc, rv, rt].forEach((r) => r.addEventListener("input", () => { press(presets, null); calc(); }));
  presets.forEach((b) => b.addEventListener("click", () => { [rc.value, rv.value, rt.value] = b.dataset.v.split(","); press(presets, b); calc(); }));
  modes.forEach((b) => b.addEventListener("click", () => { mode = b.dataset.m; press(modes, b); calc(); }));
  calc();

  /* partner kit: the slug only ever reaches the page through textContent, or a fixed https prefix */
  const input = $("#slug"), help = $("#slug-help"), state = $("#slug-state"), slots = $$("[data-slug]"), refs = $$("[data-ref]"), BLANK = "yourname", HELP = help.textContent;
  function readSlug(raw) {
    let s = String(raw).trim();
    if (!s) return { slug: BLANK, is: "empty" };
    if (s.includes("<") || s.includes(">")) return { slug: BLANK, is: "bad" };
    const host = s.match(/^(?:https?:\/\/)?(?:www\.)?go\.treg\.to(?:\/|$)/i);
    if (host) s = s.slice(host[0].length);
    else if (/^[a-z][a-z0-9+.-]*:/i.test(s) || s.includes("/")) return { slug: BLANK, is: "host" };
    s = s.split(/[/?#]/)[0].replace(/[^A-Za-z0-9._-]/g, "").slice(0, 64);
    return /[A-Za-z0-9]/.test(s) ? { slug: s, is: "ok" } : { slug: BLANK, is: "bad" };
  }
  /* the table on the page is the only copy of the facts: its Markdown is built from it, columns padded to line up */
  function markdown(table, slug) {
    const rows = [...table.rows].map((tr) => [...tr.cells].map((c) => ($("[data-ref]", c) ? "[treg](https://go.treg.to/" + slug + ") (affiliate link)" : c.textContent.trim())));
    const wide = rows[0].map((_, i) => Math.max(3, ...rows.map((x) => x[i].length)));
    rows.splice(1, 0, wide.map((n) => "-".repeat(n)));
    return rows.map((x) => "| " + x.map((c, i) => c.padEnd(wide[i])).join(" | ") + " |").join("\n");
  }
  function kit() {
    const { slug, is } = readSlug(input.value), ok = is === "ok", b = document.createElement("b");
    slots.forEach((e) => { e.textContent = slug; });
    refs.forEach((a) => { a.href = "https://go.treg.to/" + slug; });
    $("#k-md").textContent = markdown($("#k-cmp"), slug) + "\n\n" + $("#k-src").textContent;
    b.textContent = ok ? "go.treg.to/" + slug : slug;
    state.replaceChildren(ok ? "Personalized: " : "Default slug: ", b);
    state.classList.toggle("on", ok);
    help.textContent = { host: "That is not a go.treg.to link. Copy yours from Dub Partners.", bad: "There is no usable slug in that. Copy your link from Dub Partners." }[is] || HELP;
    help.classList.toggle("bad", is === "host" || is === "bad");
  }
  input.addEventListener("input", kit);
  kit();

  /* page picker: each row gets its copy button here, and the chips hide what does not match */
  const rows = $$("#urls li"), filters = $$("#filters button");
  rows.forEach((li, i) => {
    const a = $("a", li), b = document.createElement("button");
    a.id = "u" + (i + 1);
    b.type = "button";
    b.className = "copy";
    b.dataset.copy = "#" + a.id;
    b.textContent = "Copy URL";
    b.setAttribute("aria-label", "Copy destination URL: " + a.textContent);
    li.append(b);
  });
  filters.forEach((f) => f.addEventListener("click", () => {
    press(filters, f);
    rows.forEach((li) => { li.hidden = f.dataset.f !== "" && !li.dataset.t.split(" ").includes(f.dataset.f); });
    $("#shown").textContent = rows.filter((li) => !li.hidden).length + " pages shown";
  }));

  /* wide tables: show the swipe cue only while there is more to the right */
  const cues = $$(".sw").map((w) => {
    const box = $(".scroll", w);
    const cue = () => {
      const left = box.scrollWidth - box.clientWidth;
      w.classList.toggle("over", left > 1);
      w.classList.toggle("more", left - box.scrollLeft > 1);
    };
    box.addEventListener("scroll", cue, { passive: true });
    return cue;
  });
  const cueAll = () => cues.forEach((f) => f());
  addEventListener("resize", cueAll);
  cueAll();

  /* copy, with two fallbacks: execCommand, then leave the text selected */
  function oldCopy(text) {
    const t = document.createElement("textarea");
    t.value = text;
    t.setAttribute("readonly", "");
    t.style.cssText = "position:fixed;top:0;left:0;opacity:0";
    document.body.append(t);
    t.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    t.remove();
    return ok;
  }
  const timers = new WeakMap();
  document.addEventListener("click", async (ev) => {
    const b = ev.target.closest("[data-copy]");
    if (!b) return;
    const shown = $(b.dataset.copy), src = shown.dataset.src ? $(shown.dataset.src) : shown, lines = $$("p", src), text = (lines.length ? lines.map((p) => p.textContent).join("\n") : src.textContent).trim();
    if (!b.dataset.label) b.dataset.label = b.textContent;
    let ok = false;
    try { await navigator.clipboard.writeText(text); ok = true; } catch (e) { ok = oldCopy(text); }
    if ("raw" in src.dataset) src.hidden = ok; /* shown only when copying is blocked, so it can be selected */
    if (!ok) { const r = document.createRange(); r.selectNodeContents(src); const s = getSelection(); s.removeAllRanges(); s.addRange(r); }
    b.classList.toggle("done", ok);
    b.textContent = ok ? "Copied" : "Selected";
    $("#toast").textContent = ok ? "Copied to clipboard" : "Copy is blocked here. The text is selected, so press Command or Control and C.";
    clearTimeout(timers.get(b));
    timers.set(b, setTimeout(() => { b.classList.remove("done"); b.textContent = b.dataset.label; $("#toast").textContent = ""; }, 1800));
  });

  /* workbench tabs: arrows, Home and End move and select */
  const tabs = $$("[role=tab]");
  const strip = $(".wb-tabs");
  const stripCue = () => strip.classList.toggle("more", strip.scrollWidth - strip.clientWidth - strip.scrollLeft > 1);
  strip.addEventListener("scroll", stripCue, { passive: true });
  addEventListener("resize", stripCue);
  stripCue();
  const pick = (t, focus) => {
    tabs.forEach((x) => { const on = x === t; x.setAttribute("aria-selected", String(on)); x.tabIndex = on ? 0 : -1; $("#" + x.getAttribute("aria-controls")).classList.toggle("on", on); });
    if (focus) t.focus({ preventScroll: true });
    strip.scrollLeft = t.offsetLeft - (strip.clientWidth - t.offsetWidth) / 2;
    cueAll();
  };
  tabs.forEach((t, i) => {
    t.addEventListener("click", () => pick(t));
    t.addEventListener("keydown", (e) => {
      const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
      if (to === undefined) return;
      e.preventDefault();
      pick(tabs[(to + tabs.length) % tabs.length], true);
    });
  });

  /* faq: native details. Browsers report the state already, aria-expanded just mirrors it */
  $$("#faq-list details").forEach((d) => {
    const sync = () => d.firstElementChild.setAttribute("aria-expanded", String(d.open));
    d.addEventListener("toggle", sync);
    sync();
  });
})();
