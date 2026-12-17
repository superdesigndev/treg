"use strict";
const navWrap = document.querySelector(".navwrap");
function updateNav() {
  navWrap.classList.toggle("scrolled", window.scrollY > 8);
}
updateNav();
window.addEventListener("scroll", updateNav, { passive: true });

const registry = document.body.dataset.registry;
const host = registry.replace(/^https?:[/][/]/, "");
document.getElementById("registry-host").textContent = host;
const $ = (id) => document.getElementById(id),
  icons = {
    check: "M5 12l4 4L19 6",
    link: "M9 15l6-6M7 11l-2 2a4.25 4.25 0 0 0 6 6l2-2M11 7l2-2a4.25 4.25 0 0 1 6 6l-2 2",
    at: "M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0V8m0 4v1a3 3 0 0 0 6 0v-1a10 10 0 1 0-5 8.66",
    person:
      "M14.5 19a6 6 0 0 0-12 1M12 7a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0M20 14a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0m-1 3 3 3",
    mail: "M4 5h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2ZM3 7l9 6 9-6",
    phone: "M7 3H4Q2 3 3 8q3 11 14 13 4 1 4-2v-3l-5-2-2 2q-4-2-6-6l2-2-2-5Z",
    company: "M2 21h20M4 21V3h11v18m0-12h5v12M8 7h3m-3 4h3m-3 4h3",
    next: "M3 12h17m-6-6 6 6-6 6",
    down: "m6 9 6 6 6-6",
    x: "M6 6 18 18M6 18 18 6",
    desc: "M12 3v18m-6-6 6 6 6-6",
  };
const icon = (k) => `<svg viewBox="0 0 24 24" class="ico" aria-hidden="true"><path d="${icons[k]}"/></svg>`;
document.querySelectorAll("i[data-icon]").forEach((i) => (i.outerHTML = icon(i.dataset.icon)));
const cost = (x) =>
  x == null
    ? "N/A"
    : x === 0
      ? "$0"
      : "$" + Number(x.toPrecision(7)).toLocaleString("en-US", { maximumFractionDigits: 7 });
const escapeHTML = (x) =>
  String(x)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
const dialog = $("dialog");
function modal(tag, title, body) {
  $("vendor-action").hidden = true;
  $("content").innerHTML = `<div class="eyebrow">${tag}</div><h2 id="title">${title}</h2>${body}`;
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
}
const preview = (text) =>
  `<textarea readonly aria-label="Prompt text" class="prompt" id="preview">${escapeHTML(text)}</textarea>`;
const agentIcons = document.querySelector(".gb-h .agicons");
const setupLink = document.querySelector(".nav .candy");
if (setupLink.search) {
  setupLink.append(" in", agentIcons.cloneNode(true));
}
function confirmCopy(button) {
  const original = [...button.childNodes];
  button.classList.add("copied");
  button.innerHTML = icon("check") + "<span>Copied</span>";
  $("try-label").textContent = "Paste it into your";
  setTimeout(() => {
    button.classList.remove("copied");
    button.replaceChildren(...original);
    $("try-label").textContent = "Try in";
  }, 3000);
}
async function copy(text, button) {
  if (button.classList.contains("copied")) return;
  let ok = false;
  try {
    await navigator.clipboard.writeText(text);
    ok = true;
  } catch {
    const t = document.createElement("textarea");
    t.value = text;
    t.style.cssText = "position:fixed;left:0;top:0;opacity:0";
    (dialog.open ? dialog : document.body).append(t);
    t.select();
    try {
      ok = document.execCommand("copy");
    } catch {}
    t.remove();
  }
  if (ok) {
    if (!button.classList.contains("copied")) confirmCopy(button);
  } else {
    if (!dialog.open) modal("Treg Smart Router", "Copy prompt", preview(text));
    $("preview").focus();
    $("preview").select();
    $("title").textContent = "Select and copy this prompt";
  }
}
document.addEventListener("click", (e) => {
  const button = e.target.closest("[data-action]");
  if (button?.dataset.action === "close") dialog.close();
  if (button?.dataset.action === "short-copy") copy($("short-prompt").textContent, button);
});
dialog.onclick = (e) => {
  if (e.target === dialog) {
    const r = dialog.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
      dialog.close();
  }
};
// Position the vendor field around the actual text and prompt, including when they wrap.
function network() {
  const field = $("vendor-field");
  const prompt = document.querySelector(".compare");
  const title = $("hero-title");
  const sides = [
    ["firecrawl", "bravesearch", "exa", "perplexity", "tavily", "apify", "serpapi",
      "openrouter", "dataforseo", "hunter", "enrow", "findymail", "icypeas", "crunchbase",
      "brightdata", "semrush", "moz", "crawl4ai"],
    ["blitzapi", "quickenrich", "leadocean", "crustdata", "lusha", "contactout", "oceanio",
      "airscale", "leadsforge", "linkedin", "fiber-ai", "wiza", "leadmagic", "aiark",
      "companyenrich", "forager", "pdl", "apollo"],
  ];
  // Position across the side gutter, height in the field, and relative tile size.
  const positions = [
    [0.28, 0.11, 45], [0.34, 0.32, 48], [0.72, 0.40, 58],
    [0.04, 0.24, 33], [0.58, 0.07, 32], [0.85, 0.18, 42],
    [0.15, 0.47, 38], [0.50, 0.49, 32], [0.65, 0.24, 29],
    [0.78, 0.67, 53], [0.43, 0.75, 42], [0.27, 0.91, 46],
    [0.12, 0.68, 32], [0.37, 0.60, 39], [0.87, 0.51, 32],
    [0.65, 0.94, 34], [0.88, 0.83, 36], [0.03, 0.96, 26],
  ];
  const caps = [
    ["x", "instagram", "google-ads", "youtube", "google", "slack", "facebook", "tiktok", "meta-ads"],
    ["serper", "datagma", "dropleads", "anymailfinder", "seranking", "branddev", "surfe", "linkup", "zerobounce"],
  ];
  const draw = () => {
    const w = field.clientWidth, h = field.clientHeight;
    if (w < 120 || !h) return;
    const gap = (w - prompt.offsetWidth) / 2;
    const wide = gap >= 138;
    const scale = Math.min(1, Math.max(0.68, gap / 330));
    const middle = w / 2, top = title.offsetTop, bottom = prompt.offsetTop + prompt.offsetHeight;
    const nodes = [], paths = [];
    function tile(name, x, y, size, end = false) {
      const index = nodes.length;
      const src = name === "google" ? "/media/home-v2/plat/google.svg" : `/logos/${name}.svg`;
      nodes.push(`<span class="brand-node${end ? " destination" : ""}" style="left:${x}px;top:${y}px;--size:${size}px;--turn:${(index * 7) % 13 - 6}deg;--delay:${(index * 83) % 420}ms">
        <img alt="" src="${src}">${end ? icon("check") : ""}</span>`);
      return [x, y];
    }
    function line(points, route = false) {
      const d = "M" + points.map(([x, y]) => `${x.toFixed(1)} ${y.toFixed(1)}`).join(" L");
      paths.push(`<path d="${d}" class="${route ? "route" : "spoke"}"/>`);
      if (route || paths.length % 3 === 0) {
        const delay = -((paths.length * 0.79) % 4);
        paths.push(`<path d="${d}" pathLength="100" class="pulse${route ? " routed" : ""}" style="animation-delay:${delay}s"/>`);
        if (route) {
          paths.push(`<path d="${d}" pathLength="100" class="pulse routed spark" style="animation-delay:${delay}s"/>`);
        }
      }
    }
    if (wide) {
      sides.forEach((vendors, side) => {
        const edge = (distance) => side ? w - distance : distance;
        const extent = gap - 48;
        const points = positions.map(([u, v, size], i) => {
          if (gap < 245 && i >= 13) return;
          if (gap < 210 && [3, 4, 8].includes(i)) return;
          const y = side && gap >= 210 ? v + [0.035, -0.025, -0.04, -0.01][i % 4] : v;
          const x = side && gap >= 210 ? u + [0.05, -0.02, -0.04][i % 3] : u;
          return tile(vendors[i], edge(24 + extent * x), h * y, size * scale, i === 0 || i === 11);
        });
        points.forEach((point, i) => {
          if (!point) return;
          const y = prompt.offsetTop + prompt.offsetHeight * (0.09 + positions[i][1] * 0.82);
          line([[edge(gap + 5), y], point]);
        });
        line([[edge(gap + 3), prompt.offsetTop + 22], points[2], points[1], points[0]], true);
        line([[edge(gap + 3), bottom - 24], points[9], points[10], points[11]], true);
      });
    }
    caps.forEach((names, row) => {
      const span = wide ? prompt.offsetWidth : w - 56;
      const count = Math.min(names.length, Math.floor(span / 45) + 1);
      const points = [];
      const start = paths.length;
      for (let i = 0; i < count; i++) {
        const t = i / (count - 1);
        const x = middle + (t - 0.5) * span;
        const depth = [0.35, 0.68, 0.23, 0.55, 0.32, 0.72, 0.42, 0.22, 0.62][row ? count - 1 - i : i];
        const y = row ? bottom + (h - bottom) * (1 - depth) : top * depth;
        const size = (wide ? 1 : 0.8) * [36, 43, 32, 39, 46, 34, 42, 32, 36][i];
        const point = tile(names[i], x, y, size, !wide && i === (row ? count - 1 : 0));
        points.push(point);
        line([[middle + (x - middle) * 0.65, row ? bottom - 3 : top + 6], point]);
      }
      if (!wide) {
        const route = row ? points.slice(-3) : points.slice(0, 3).reverse();
        line([[middle, row ? bottom : top + 6], ...route], true);
      }
      if (!row) paths.push(`<g mask="url(#title-fade)">${paths.splice(start).join("")}</g>`);
    });
    field.innerHTML = `<svg width="100%" height="100%" fill="none">
      <defs>
        <linearGradient id="fade-out" gradientUnits="userSpaceOnUse" x1="0" x2="0" y1="${top * 0.65}" y2="${top}">
          <stop stop-color="white"/><stop offset="1" stop-color="white" stop-opacity="0"/>
        </linearGradient>
        <mask id="title-fade"><rect width="100%" height="100%" fill="url(#fade-out)"/></mask>
      </defs>${paths.join("")}</svg>` + nodes.join("");
  };
  const observer = new ResizeObserver(draw);
  observer.observe(field);
  observer.observe(prompt);
}
document.querySelector(".agent-setup").append(agentIcons.cloneNode(true));
network();

const vendorCTA = document.querySelector(".vendor-cta");
vendorCTA.append(agentIcons.cloneNode(true));
vendorCTA.addEventListener("click", event => {
  if (!event.metaKey && !event.ctrlKey && !event.shiftKey) dialog.close();
});

function showBenchmarks(data) {
  const { names } = data;
  const jobs = data.jobs.map(job => {
    function setInput(input) {
      const panel = job.boards[input];
      Object.assign(job, {
        input,
        dims: panel.dims,
        cost: panel.cost,
        tested: panel.tested,
        win: job.boards.length === 1 ? job.month + " · " + panel.label : job.month,
        ys: panel.rows[0].r != null,
        rows: panel.rows.map(r => [r.v, r.s, r.c, r.n, r.r, r.w]),
      });
    }
    setInput(0);
    job.setInput = setInput;
    return job;
  });

  function tryVendor(job, vendor, segment) {
    const panel = job.boards[job.input];
    const row = panel.rows.find(r => r.v === vendor);
    const name = names[vendor];
    const accuracy = row.r == null ? "" : `Right ${row.r.toFixed(1)}% · Wrong ${row.w.toFixed(1)}%<br>`;
    const latency = row.seconds == null ? "" : ` · Median ${row.seconds}s`;
    const score = segment?.c.find(([id]) => id === vendor)?.[1];
    const details = score == null ? "" :
      `<p>${escapeHTML(segment.l)} · <b>${score.toFixed(1)}</b> net per 100</p>`;
    const charge = row.c === 0 ? "$0 in this test" : cost(row.c);
    const unit = job.cap === "people.enrich" ? "Cost per net useful answer" : panel.cost;
    const note = row.c == null ? " (no net useful answers)" : "";
    const prompt = `Help me with one task: ${job.name}. Input type: ${panel.label}.${segment ? " The benchmark segment I selected was " + segment.l + ". Confirm the actual inputs with me." : ""}
Use ${name} through Treg with the tool ${row.e}. Check the current schema, availability and pricing in my configured Treg integration or ${registry}/llms.txt. If unavailable, stop and tell me what is needed. Never request a secret in chat.
Ask for the missing inputs and my definition of a useful result. Confirm the inputs, estimated charges and spending cap before sending data or spending money. Only use this vendor. Do not switch providers.
Once approved, run one request. Show the result, how well it matches and actual charges including misses. Mark unreported charges as unknown.`;
    modal(escapeHTML(row.e), `<img src="/logos/${vendor}.svg" width="28" height="28" alt="">${escapeHTML(name)}`,
      `<p>${escapeHTML(job.name + " · " + panel.label)}</p>${details}
       <p>Overall · <b>${row.s.toFixed(1)}</b> net per 100 · ${row.n.toLocaleString("en-US")} cases<br>
       ${accuracy}${unit} · <b>${charge}</b>${note}${latency}</p>
       <p>Paste this prompt into your agent to try this API. You approve any spend first.</p>
       ${preview(prompt)}`);
    $("vendor-label").textContent = `Use ${name} in`;
    $("vendor-action").hidden = false;
    $("preview").onclick = e => e.target.select();
  }
  mountBenchmark({ jobs, names }, tryVendor);
}


function showPlatforms(inputs) {
  const tabs = $("study-tasks"),
    chart = $("study-chart"),
    input = $("study-inputs"),
    vendor = $("study-vendor"),
    route = $("study-route");
  const params = new URLSearchParams(location.search);
  const marks = {
    Treg: "/media/home-v2/logos/treg.svg",
    Clay: "/media/home-v2/v/clay.png",
    Composio: "/media/home-v2/b/composio.png",
    Deepline: "/media/home-v2/b/deepline.png",
    Firecrawl: "/logos/firecrawl.svg",
    Monid: "/media/compare/logos/monid.svg",
    FullEnrich: "/media/treg-router/fullenrich.svg",
  };
  const vendors = Object.keys(inputs[0].competitors)
    .filter((name) => Object.hasOwn(marks, name))
    .sort();
  const requested = params.get("case") === "people-domain" ? "people-linkedin" : params.get("case");
  const tasks = [
    ["Phone number", "phone", ["phone-linkedin", "phone-domain"]],
    ["Work email", "mail", ["work-domain", "work-linkedin"]],
    ["Personal email", "at", ["personal-linkedin"]],
    ["People enrichment", "person", ["people-linkedin", "people-email"]],
    ["Company enrichment", "company", ["company-domain"]],
  ].map(([title, glyph, cases]) => {
    const group = cases.map((id) => inputs.find((r) => r.id === id)).filter(Boolean);
    return { title, glyph, group, selected: group.find((r) => r.id === requested) || group[0] };
  }).filter((task) => task.group.length);
  let active = tasks.find((t) => t.selected.id === requested) || tasks[0];
  let strategy = params.get("route") === "default" ? "default" : "best";
  for (const name of vendors) vendor.add(new Option(name, name));
  vendor.value = [params.get("vs"), params.get("route")].find((name) => vendors.includes(name)) || "Clay";
  tabs.innerHTML = tasks
    .map(
      ({ title, glyph }, i) =>
        `<button role="tab" id="study-task-${i}" aria-controls="study-panel">${icon(glyph)}${title}</button>`,
    )
    .join("");

  const routes = Object.fromEntries([...route.options].map((opt) => [opt.value, opt.textContent]));
  const mark = (key) => `<img src="${marks[key]}" alt="">`;
  // Native menus can display brand marks in browsers with customizable selects.
  if (CSS.supports("appearance", "base-select")) {
    for (const select of [vendor, route]) {
      for (const option of select.options) {
        option.insertAdjacentHTML("afterbegin", mark(select === route ? "Treg" : option.value));
      }
    }
  }
  const activities = {
    phone: "finding phone numbers",
    mail: "finding work emails",
    at: "finding personal emails",
    person: "people enrichment",
    company: "company enrichment",
  };
  function verdict(row) {
    const own = row[strategy] || row.best;
    const points = results(row);
    const rank = 1 + points.filter(p => p.score > own.score).length;
    const tied = points.filter(p => p.score === own.score).length > 1;
    const place = (tied ? "Tied for #" : "#") + rank;
    const other = row.competitors[vendor.value].cost;
    let price = "same cost as";
    if (own.cost !== other) {
      if (other === 0) {
        price = cost(own.cost) + " more than";
      } else if (own.cost >= 3 * other) {
        price = (own.cost / other).toFixed(1) + "× the cost of";
      } else {
        const change = Math.round(100 * Math.abs(other - own.cost) / other);
        const percent = change === 0 ? "<1%" : change === 100 && own.cost > 0 && own.cost < other
          ? ">99%" : change + "%";
        price = percent + (own.cost < other ? " cheaper than" : " more expensive than");
      }
    }
    const preposition = tied ? "in" : "for";
    return `${place} ${preposition} ${activities[active.glyph]},\n${price} ${vendor.value}`;
  }

  function results(row) {
    // LinkedIn people enrichment has a single published result for the two routes.
    const entries = row.default
      ? [
          { key: "best", name: routes.best, ...row.best },
          { key: "default", name: routes.default, ...row.default },
        ]
      : [{ key: "shared", name: `${routes.best} / ${routes.default}`, ...row.best }];
    return [...entries, ...vendors.map((key) => ({ key, name: key, ...row.competitors[key] }))].sort(
      (a, b) => b.score - a.score,
    );
  }
  function drawChart(row) {
    const points = results(row);
    const top = points[0].score;
    const high = Math.min(100, Math.ceil((top + 1) / 5) * 5);
    const low = Math.floor(Math.max(top - 40, points.at(-1).score) / 5) * 5;
    const position = (score) => (100 * (Math.max(low, score) - low)) / (high - low);
    const maxCost = Math.max(...points.map((p) => p.cost)) || 1;
    for (const key of ["best", "default"])
      chart.style.setProperty("--" + key, position((row[key] || row.best).score) + "%");
    chart.setAttribute("aria-label", row.task + " by " + row.input);
    $("study-scale").textContent = `${low}–${high}`;
    $("study-rows").innerHTML = points
      .map((p) => {
        const name = escapeHTML(p.name);
        const own = Boolean(routes[p.key]) || p.key === "shared";
        const key = escapeHTML(p.key);
        const button =
          p.key === "shared"
            ? `${mark("Treg")}<span>${routes.best}<br>${routes.default}</span>`
            : `<button data-compare="${key}" aria-label="${own ? "Select" : "Compare against"} ${name}">${mark(own ? "Treg" : p.key)}<span>${name}</span></button>`;
        return `<div role="row" class="study-row ${own ? "own" : "rival"}">
        <span role="rowheader">${button}</span>
        <span role="cell"><i class="study-score" aria-hidden="true"><i style="left:${position(p.score)}%" class="${p.score < low ? "clipped" : ""}"></i></i>${p.score.toFixed(1)}</span>
        <span role="cell"><i class="study-bar" aria-hidden="true" style="--width:${(100 * p.cost) / maxCost}%"></i>${cost(p.cost)}</span>
      </div>`;
      })
      .join("");
  }
  function highlight() {
    const row = active.selected;
    $("study-route-name").innerHTML = mark("Treg") + routes[strategy];
    $("study-vendor-name").innerHTML = mark(vendor.value) + escapeHTML(vendor.value);
    route.value = strategy;
    chart.style.setProperty("--guide", `var(--${strategy})`);
    const path = strategy === "default" && row.defaultRoute ? row.defaultRoute : row.route;
    $("study-path").innerHTML =
      `${mark("Treg")}<strong>${row.default ? routes[strategy] : "Shared result"}</strong><span>${escapeHTML(path.join(" → "))}</span>`;
    $("study-verdict").textContent = verdict(row);
    for (const line of chart.querySelectorAll(".study-row:not(.study-columns)")) {
      const button = line.querySelector("[data-compare]");
      const selected = !button || button.dataset.compare === (line.classList.contains("own") ? strategy : vendor.value);
      button?.setAttribute("aria-pressed", selected);
      line.classList.toggle("chosen", selected);
    }
    $("share-manual").hidden = true;
  }
  function render() {
    const row = active.selected;
    tasks.forEach((task, i) => {
      const tab = tabs.children[i];
      tab.setAttribute("aria-selected", task === active);
      tab.tabIndex = task === active ? 0 : -1;
      if (task === active) $("study-panel").setAttribute("aria-labelledby", tab.id);
    });
    input.replaceChildren(...active.group.map((r) =>
      new Option(r.input === "Name + domain" ? "Name + Domain" : r.input, r.id),
    ));
    input.value = row.id;
    input.disabled = active.group.length === 1;
    drawChart(row);
    highlight();
  }
  function switchTask(index) {
    active = tasks[index];
    render();
    tabs.children[index].focus({ preventScroll: true });
    tabs.children[index].scrollIntoView({ block: "nearest", inline: "nearest" });
  }
  tabs.onclick = (e) => {
    const tab = e.target.closest("button");
    if (tab) switchTask([...tabs.children].indexOf(tab));
  };
  tabs.onkeydown = (e) => {
    const i = tasks.indexOf(active),
      n = tasks.length;
    const next = { ArrowLeft: (i + n - 1) % n, ArrowRight: (i + 1) % n, Home: 0, End: n - 1 }[e.key];
    if (next !== undefined) {
      e.preventDefault();
      switchTask(next);
    }
  };
  input.onchange = () => {
    active.selected = active.group.find((r) => r.id === input.value);
    drawChart(active.selected);
    highlight();
  };
  route.onchange = () => {
    strategy = route.value;
    highlight();
  };
  vendor.onchange = highlight;
  chart.onclick = (e) => {
    const button = e.target.closest(".study-row")?.querySelector("[data-compare]");
    if (!button) return;
    if (routes[button.dataset.compare]) strategy = button.dataset.compare;
    else vendor.value = button.dataset.compare;
    highlight();
  };

  $("export-study").onclick = () => {
    const header = ["Date", "Test", "Task", "Input", "Platform", "Quality score", "USD per correct result"];
    const row = active.selected;
    const lines = results(row).map((p) => [
      "2026-12-16",
      "Offline replay",
      row.task,
      row.input,
      p.name,
      p.score.toFixed(1),
      p.cost,
    ]);
    const csv = [header, ...lines]
      .map((line) => line.map((value) => '"' + String(value).replaceAll('"', '""') + '"').join(","))
      .join("\r\n");
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([csv], { type: "text/csv;charset=utf-8" }));
    link.download = `treg-${row.id}.csv`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  };
  const share = $("share-comparison");
  let feedback;
  share.onclick = async () => {
    const url = new URL("/treg-router", registry);
    url.search = new URLSearchParams({ case: active.selected.id, route: strategy, vs: vendor.value });
    url.hash = "platforms";
    try {
      await navigator.clipboard.writeText(url.href);
      share.innerHTML = icon("check") + "Copied";
      clearTimeout(feedback);
      feedback = setTimeout(() => (share.innerHTML = icon("link") + "Copy link"), 2000);
    } catch {
      const manual = $("share-manual");
      manual.hidden = false;
      manual.value = url.href;
      manual.select();
    }
  };
  render();
  $("platforms").hidden = false;
  if (location.hash === "#platforms") {
    requestAnimationFrame(() => {
      const tab = tabs.querySelector('[aria-selected="true"]');
      tabs.scrollLeft = Math.max(0, tab.offsetLeft - tabs.offsetLeft - 12);
      $("platforms").scrollIntoView();
    });
  }
}

async function loadComparison() {
  try {
    const response = await fetch("/media/treg-router/benchmarks.json");
    if (!response.ok) throw new Error("Benchmark request failed");
    const data = await response.json();
    showPlatforms(data.comparison);
    showBenchmarks(data);
    $("load-status").hidden = true;
  } catch (error) {
    $("board").textContent = "The vendor benchmark is unavailable.";
    $("load-status").hidden = false;
    $("load-status").innerHTML =
      'The comparison is unavailable. <a href="/treg-router">Retry</a> or <a href="/catalog">browse the catalog</a>.';
    console.error(error);
  }
}
loadComparison();

// The receipt totals the four visible examples. Prices stay in the page markup.
function animateProof() {
  const roll = $("receipt-roll");
  const toggle = $("receipt-toggle");
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  let visible = false,
    paused = false,
    interval;
  function updateTotal() {
    let amount = 0;
    [...roll.children].forEach((row, index) => {
      row.setAttribute("aria-hidden", index >= 4);
      if (index < 4) amount += Number(row.querySelector("data").value);
    });
    $("receipt-total").textContent = "$" + Number(amount.toFixed(5));
  }
  function advance() {
    const distance = roll.firstElementChild.offsetHeight;
    const slide = roll.animate([{ transform: "none" }, { transform: `translateY(-${distance}px)` }], {
      duration: 480,
      easing: "cubic-bezier(.22,.75,.3,1)",
    });
    slide.onfinish = () => {
      roll.append(roll.firstElementChild);
      updateTotal();
    };
  }
  function refresh() {
    clearInterval(interval);
    toggle.hidden = reduced.matches;
    toggle.setAttribute("aria-label", paused ? "Play receipt animation" : "Pause receipt animation");
    toggle.innerHTML =
      '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path stroke-width="3" d="' +
      (paused ? "M7 4l12 8-12 8z" : "M8 5v14M16 5v14") +
      '"/></svg>';
    if (visible && !paused && !reduced.matches && !document.hidden) interval = setInterval(advance, 2300);
  }
  toggle.onclick = () => {
    paused = !paused;
    refresh();
  };
  reduced.addEventListener("change", refresh);
  document.addEventListener("visibilitychange", refresh);
  updateTotal();
  const onScreen = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) entry.target.classList.add("revealed");
        if (entry.target.id === "pricing") {
          visible = entry.isIntersecting;
          refresh();
        }
      }
    },
    { threshold: 0.1 },
  );
  document.querySelectorAll("#platforms, .proof, .rate-band").forEach((section) => onScreen.observe(section));
}
animateProof();
