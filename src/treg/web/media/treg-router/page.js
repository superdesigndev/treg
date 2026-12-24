"use strict";
// Render the hero with the system fallback while the external typefaces load.
document.getElementById("router-fonts").media = "all";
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
    copy: "M9 9h11v12H9z M15 6V3H4v12h2",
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
function network(marks) {
  const field = $("vendor-field");
  const hero = field.parentNode;
  // Follow the same two ellipses as the SVG, including after a resize.
  const { width, height } = field.querySelector("svg").viewBox.baseVal;
  field.querySelectorAll("ellipse").forEach((ellipse, i) => {
    const rx = 100 * ellipse.rx.baseVal.value / width;
    const ry = 100 * ellipse.ry.baseVal.value / height;
    field.style.setProperty("--orbit-" + i, `ellipse(${rx}% ${ry}% at 50% 50%)`);
  });
  // The decorative icons share a single download with their silver treatment baked in.
  const logos = Object.entries(marks).map(([name, src]) => {
    const img = new Image();
    img.alt = "";
    img.dataset.name = name;
    img.onerror = () => img.parentElement?.remove();
    img.src = src;
    return img;
  });
  // Stagger the two tracks by half a slot. Equal lap times keep the gap
  // between neighbouring marks stable even on the narrow ends of the ellipse.
  const perTrack = Math.ceil(logos.length / 2);
  const slots = [12, 14, 19, 21, 3, 8, 10].map((n) => (2 * Math.round((n * perTrack) / 22)) % (2 * perTrack));
  const order = [...new Set([...slots, ...Array.from({ length: 2 * perTrack }, (_, i) => i)])];
  logos.forEach((img, index) => {
    const slot = order[index];
    const tile = document.createElement("span");
    tile.className = slot % 2 ? "vendor distant" : "vendor";
    const size = [42, 36, 39, 42, 37, 38, 40][index] ?? (slot % 2 ? 26 : 31);
    tile.style.setProperty("--start", ((slot + 0.31) / (2 * perTrack)) * 100 + "%");
    tile.style.setProperty("--tilt", ((slot * 5) % 7) - 3 + "deg");
    tile.style.setProperty("--size", size);
    tile.append(img);
    field.append(tile);
  });

  // Clip the rear arc in the unrotated coordinate system of the static still.
  const stage = document.createElement("div");
  stage.className = "orbit-stage";
  const viewport = document.createElement("div");
  viewport.className = "orbit-viewport";
  field.before(viewport);
  viewport.append(stage);
  stage.append(field);
  const art = hero.querySelector(".hero-bg");
  function layout() {
    const bounds = stage.getBoundingClientRect();
    const bg = art.getBoundingClientRect();
    // The rim in the 1920x1080 still is centred on (960,580), radius 468.
    stage.style.setProperty("--globe-y", bg.top - bounds.top + (bg.height * 580) / 1080 + "px");
    stage.style.setProperty("--radius", (bg.width * 468) / 1920 + "px");
  }
  const resize = new ResizeObserver(layout);
  resize.observe(stage);
  resize.observe(art);
  layout();
}
document.querySelector(".agent-setup").append(agentIcons.cloneNode(true));

function motionButton(button, label, paused) {
  button.setAttribute("aria-label", (paused ? "Play " : "Pause ") + label + " animation");
  button.innerHTML = '<svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path stroke-width="3" d="' +
    (paused ? "M7 4l12 8-12 8z" : "M8 5v14M16 5v14") + '"/></svg>';
}

const galaxy = document.querySelector(".fusion");
const pause = $("motion-toggle");
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
let stopped = false;
let galaxyOnScreen = true;
function updateGalaxy() {
  pause.hidden = reduceMotion.matches;
  motionButton(pause, "galaxy", stopped);
  galaxy.classList.toggle("paused", stopped || document.hidden || !galaxyOnScreen);
}
pause.onclick = () => {
  stopped = !stopped;
  updateGalaxy();
};
reduceMotion.addEventListener("change", updateGalaxy);
document.addEventListener("visibilitychange", updateGalaxy);
new IntersectionObserver(([entry]) => {
  galaxyOnScreen = entry.isIntersecting;
  updateGalaxy();
}).observe(galaxy);
updateGalaxy();

const vendorCTA = document.querySelector(".vendor-cta");
vendorCTA.append(agentIcons.cloneNode(true));
vendorCTA.addEventListener("click", event => {
  if (!event.metaKey && !event.ctrlKey && !event.shiftKey) dialog.close();
});

// Match each mark to its own live screen coordinates, including the table's
// perspective and the globe camera. All positions follow scroll in both directions.
function createLogoMoves(scene, vendors, lines) {
  const layer = document.createElement("div");
  layer.className = "demo-moves";
  layer.setAttribute("aria-hidden", "true");
  scene.append(layer);

  function token(source, target, hub = false) {
    const tile = document.createElement("span");
    const trail = document.createElement("i");
    layer.prepend(trail);
    // Clone only the artwork. The network's position and scale belong to the source.
    const logo = source.cloneNode();
    logo.style.removeProperty("left");
    logo.style.removeProperty("top");
    tile.append(logo);
    if (hub) tile.className = "move-hub";
    else tile.append(target.cloneNode());
    layer.append(tile);
    return { tile, trail, source, target };
  }
  const hub = token(scene.querySelector(".demo-hub img"), scene.querySelector(".demo-caption img"), true);
  const tokens = vendors.map((img, i) => token(img, lines[i].querySelector("img")));
  let current;
  function center(rect, origin) {
    return [rect.left - origin.left + rect.width / 2, rect.top - origin.top + rect.height / 2];
  }
  return (mode, progress) => {
    if (mode !== current) {
      current = mode;
      scene.dataset.move = mode;
      layer.hidden = !mode;
      hub.tile.hidden = mode !== "rank";
      hub.trail.style.display = mode === "rank" ? "" : "none";
    }
    if (!mode) return;
    const rank = mode === "rank";
    const origin = scene.getBoundingClientRect();
    const destinations = rank ? [] : [...scene.querySelectorAll(".demo-globe div")].reverse();
    // Read all bounding boxes together before changing any moving element.
    const moving = rank ? [hub, ...tokens] : tokens;
    const boxes = moving.map(({ source, target }, i) => [
      (rank ? source : target).getBoundingClientRect(),
      (rank ? target : destinations[i]).getBoundingClientRect(),
    ]);
    moving.forEach(({ tile, trail }, i) => {
      const isHub = rank && i === 0;
      const [from, to] = boxes[i];
      const [x0, y0] = center(from, origin);
      const [x1, y1] = center(to, origin);
      const order = i / Math.max(1, moving.length - 1);
      const delay = isHub ? 0 : .04 + order * (rank ? .29 : .34);
      const t = Math.max(0, Math.min(1, (progress - delay) / (isHub ? .60 : rank ? .67 : .62)));
      const u = t * t * (3 - 2 * t);
      const lift = 4 * u * (1 - u);
      // Bow each trajectory slightly so adjacent marks arrive in a wave.
      const dx = x1 - x0, dy = y1 - y0;
      const arch = Math.sin(order * Math.PI);
      const bx = rank ? -dy * (order - .5) * .32 : -arch * origin.width * .04;
      const by = rank
        ? dx * (order - .5) * .32 - (isHub ? 32 : 14)
        : origin.height * (.22 * order - .08 - .31 * arch);
      const x = x0 + dx * u + lift * bx;
      const y = y0 + dy * u + lift * by;
      const size = from.width + (to.width - from.width) * u + lift * (isHub ? 8 : Math.min(12, origin.width * .02));
      const board = rank ? u ** 5 : (1 - u) ** 5;
      tile.style.transform = `translate3d(${x}px,${y}px,0) scale(${size / 40})`;
      tile.style.setProperty("--badge", board);
      tile.style.setProperty("--light", lift);
      tile.style.setProperty("--plate", rank ? lift : 1 - board);
      tile.style.opacity = rank
        ? (isHub ? 1 : .9 + u * .1)
        : (i < 3 ? 1 : .53 + u * .47);
      const tail = Math.max(0, u - .12 * lift);
      const curve = 4 * tail * (1 - tail);
      // Transform a fixed strip rather than invalidating an SVG path on every frame.
      const tx = x0 + dx * tail + bx * curve - x;
      const ty = y0 + dy * tail + by * curve - y;
      trail.style.transform = `translate(${x}px,${y}px) rotate(${Math.atan2(ty, tx)}rad) scaleX(${Math.hypot(tx, ty) / 100})`;
      trail.style.opacity = lift * (isHub ? .8 : .36);
    });
  };
}

// The film starts with a list of matching companies and searches each domain by title.
// The AU × Software & IT net score is measured directly, never averaged from the columns.
function routingExample(data) {
  const demo = $("route-demo");
  const panel = data.routingExample;
  if (!panel?.rows.length) return;
  const slots = [1, 5, 9, 14, 18, 22, 26, 29, 33, 37];
  const rows = panel.rows.slice(0, slots.length);
  const steps = [...demo.querySelectorAll(".demo-controls button")];
  const titles = [...demo.querySelectorAll("h2 span")];
  const prompt = demo.querySelector(".demo-prompt p");
  prompt.innerHTML = prompt.textContent.replace("Series A", "Series A").split(" ").map((word, i) =>
    `<span style="--i:${i}">${escapeHTML(word)}</span>`).join(" ");

  // Reuse the same monochrome marks as the hero, with the paths ending at their centres.
  const network = demo.querySelector(".demo-network");
  const marks = [...document.querySelectorAll("#vendor-field .vendor img")];
  // Spread the ten measured vendors across the three tiers, in row order.
  const featured = rows.map(({ v }) => {
    const mark = marks.find((img) => img.dataset.name === v);
    if (mark) return mark;
    // A newly ranked vendor may not be in the hero yet.
    const img = new Image();
    img.src = "/logos/" + encodeURIComponent(v) + ".svg";
    img.dataset.name = v;
    img.alt = "";
    return img;
  });
  const others = marks.filter((img) => !featured.includes(img));
  const networkVendors = [];
  const paths = [];
  const counts = [12, 13, 14];
  let index = 0;
  counts.forEach((count, ring) => {
    for (let i = 0; i < count; i++) {
      const slot = slots.indexOf(index++);
      const img = (slot >= 0 ? featured[slot] : others.shift())?.cloneNode();
      if (!img) continue;
      if (slot >= 0) {
        img.classList.add("matched");
        networkVendors.push(img);
      }
      const t = (i + 0.5) / count;
      const x = 1000 * t;
      const y = 46 + ring * 66 + 32 * Math.sin(Math.PI * t);
      const delay = ring * .25 + Math.abs(t - .5);
      img.style.left = x / 10 + "%";
      img.style.top = (y / 220) * 100 + "%";
      img.style.setProperty("--delay", delay);
      img.style.setProperty("--size", 22 + ((i * 7 + ring) % 4) * 5 + "px");
      network.append(img);
      paths.push(`<path d="M500 0 C500 ${y * 0.45},${x} ${y * 0.28},${x} ${y}" pathLength="1" style="--delay:${delay}"/>`);
    }
  });
  network.querySelector("svg").innerHTML = paths.join("");

  const pin = demo.querySelector(".demo-pin");
  const request = demo.querySelector(".demo-request");
  const board = demo.querySelector(".demo-board");
  const route = demo.querySelector(".demo-route");
  let globe;
  const countsText = [...route.querySelectorAll("strong")];
  const counterFormat = new Intl.NumberFormat("en-US");
  const totals = countsText.map((el) => Number(el.textContent.replace(/\D/g, "")));
  const vendor = (row) => {
    const name = row.v === "getleadsio" ? "GetLeads" : data.names[row.v];
    return `<img loading="lazy" src="/logos/${encodeURIComponent(row.v)}.svg" alt="">${escapeHTML(name)}`;
  };
  board.querySelector("tbody").innerHTML = rows.map((r) => `
    <tr>
      <th scope="row"><span>${vendor(r)}</span></th>
      <td>${r.au.toFixed(1)}</td><td>${r.it.toFixed(1)}</td><td>${r.headcount.toFixed(1)}</td>
      <td><span><i style="--score:${r.s}%"></i><b>${r.s.toFixed(1)}</b></span></td>
    </tr>`).join("");
  const lines = [...board.querySelectorAll("tbody tr")];
  board.querySelector(".demo-note").textContent =
    `Net score = right % − wrong % across ${panel.cases} Australian software & IT searches. Headcount accuracy is measured separately. ${panel.month}.`;
  route.querySelector(".demo-choice").innerHTML =
    `People search ${icon("next")} <strong>${vendor(rows[0])}</strong> · ${cost(rows[0].c)} per correct search`;

  // All four scenes share one reversible scroll timeline. The buttons seek to held frames.
  const scene = demo.querySelector(".demo-scene");
  const moveLogos = createLogoMoves(scene, networkVendors, lines);
  const starts = [0, .13, .375, .665, 1];
  const stops = [.04, .285, .545, .99];
  const phase = (p, a, b) => Math.min(1, Math.max(0, (p - a) / (b - a)));
  const ease = (p) => p * p * (3 - 2 * p);
  let active = -1, lastProgress = 0;
  function draw(p) {
    lastProgress = p;
    const step = starts.slice(1, -1).filter((at) => p >= at).length;
    const rank = phase(p, .30, .455);
    const launch = phase(p, .605, .735);
    if (step !== active) {
      active = step;
      demo.dataset.step = step;
      steps.forEach((button, i) => {
        button.setAttribute("aria-pressed", i === step);
        titles[i].setAttribute("aria-hidden", i !== step);
      });
      request.setAttribute("aria-hidden", step > 1);
      board.setAttribute("aria-hidden", step !== 2);
      route.setAttribute("aria-hidden", step !== 3);
    }
    steps.forEach((button, i) => {
      button.style.setProperty("--progress", phase(p, starts[i], starts[i + 1]));
      const enter = i ? ease(phase(p, starts[i] - .003, starts[i] + .016)) : 1;
      const exit = i === 3 ? 0 : ease(phase(p, starts[i + 1] - .016, starts[i + 1] + .003));
      titles[i].style.opacity = enter * (1 - exit);
      titles[i].style.transform = `translateY(${(1 - enter - exit) * 18}px)`;
      titles[i].style.filter = `blur(${(1 - enter + exit) * 3}px)`;
    });

    // Keep both scenes measurable for each handoff, even when the user reverses.
    request.hidden = rank === 1;
    board.hidden = rank === 0 || launch === 1;
    route.hidden = launch === 0;
    if (!request.hidden) {
      request.style.setProperty("--words", phase(p, -.16, 0) * 13);
      request.style.setProperty("--rise", ease(phase(p, .085, .18)));
      request.style.setProperty("--spread", phase(p, .155, .29) * 2.5);
      request.style.setProperty("--pull", ease(phase(rank, 0, .56)));
    }
    if (!board.hidden) {
      const enter = ease(phase(p, .337, .505));
      const focus = ease(phase(p, .535, .605));
      board.style.setProperty("--enter", enter);
      board.style.setProperty("--sweep", phase(p, .372, .458));
      board.style.setProperty("--focus", focus);
      board.style.setProperty("--leave", ease(phase(launch, 0, .64)));
      board.style.opacity = ease(phase(rank, .35, .7)) * (1 - ease(phase(launch, .08, .63)));
      lines.forEach((line, i) => {
        const t = .371 + i * .046 / lines.length;
        line.style.setProperty("--reveal", ease(phase(p, t, t + .041)));
        line.style.setProperty("--fill", ease(phase(p, t + .016, t + .084)));
      });
    }
    if (!route.hidden) {
      const travel = phase(p, .735, .973);
      const count = 1 - (1 - phase(p, .645, .92)) ** 3;
      countsText.forEach((el, i) => {
        const text = counterFormat.format(Math.round(totals[i] * count)) + "+";
        if (text !== el.textContent) el.textContent = text;
      });
      route.style.setProperty("--enter", ease(phase(launch, .33, .82)));
      route.style.setProperty("--arrive", ease(phase(travel, .8, 1)));
      if (!globe) {
        globe = createRoutingGlobe(
          route.querySelector(".demo-globe"),
          [...featured].reverse(),
          [...network.querySelectorAll("img")].filter((img) => !rows.some((r) => r.v === img.dataset.name)),
        );
      }
      globe(travel);
    }
    if (rank > 0 && rank < 1) moveLogos("rank", rank);
    else if (launch > 0 && launch < 1) moveLogos("launch", launch);
    else moveLogos("");
  }

  function position() {
    const distance = demo.offsetHeight - pin.offsetHeight;
    const offset = parseFloat(getComputedStyle(pin).top) - demo.getBoundingClientRect().top;
    return { distance, offset };
  }
  let frame;
  function update() {
    frame = null;
    const { distance, offset } = position();
    const progress = distance > 0
      ? Math.max(-.16, Math.min(1, offset / distance))
      : stops[Math.max(0, active)];
    if (active < 0 || progress !== lastProgress) draw(progress);
  }
  function schedule() {
    if (!frame) frame = requestAnimationFrame(update);
  }
  steps.forEach((button, i) => button.onclick = () => {
    const { distance, offset } = position();
    if (distance <= 0) draw(stops[i]);
    else window.scrollBy({ top: distance * stops[i] - offset, behavior: "smooth" });
  });
  demo.hidden = false;
  if (location.hash === "#route-demo") demo.scrollIntoView({ behavior: "instant" });
  update();
  // Stop reading sticky layout on every scroll elsewhere on the page.
  new IntersectionObserver(([entry]) => {
    if (entry.isIntersecting) window.addEventListener("scroll", schedule, { passive: true });
    else window.removeEventListener("scroll", schedule);
    schedule();
  }, { rootMargin: "200px" }).observe(demo);
  window.addEventListener("resize", () => {
    lastProgress = null;
    schedule();
  });
  reduceMotion.addEventListener("change", schedule);
}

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
  // Keep the below-fold table and full-size SVG fetches off the critical path.
  const observer = new IntersectionObserver(([entry]) => {
    if (!entry.isIntersecting) return;
    observer.disconnect();
    mountBenchmark({ jobs, names }, tryVendor);
  }, { rootMargin: "1200px" });
  observer.observe($("benchmarks"));
}


function showPlatforms(inputs) {
  const picker = $("study-tasks");
  const cases = new Map(inputs.filter((row) => row.best && row.competitors.Clay).map((row) => [row.id, row]));
  const requested = new URLSearchParams(location.search).get("case");
  const tasks = [
    ["Phone numbers", "phone", ["phone-linkedin", "phone-domain"]],
    ["Work emails", "mail", ["work-domain", "work-linkedin"]],
    ["Personal emails", "at", ["personal-linkedin"]],
    ["People enrichment", "person", ["people-linkedin", "people-email"]],
    ["Company enrichment", "company", ["company-domain"]],
  ]
    .map(([title, glyph, ids]) => {
      const group = ids.map((id) => cases.get(id)).filter(Boolean);
      return { title, glyph, selected: group.find((row) => row.id === requested) ?? group[0] };
    })
    .filter((task) => task.selected);
  if (!tasks.length) return;
  let active = tasks.find((task) => task.selected.id === requested) ?? tasks[0];

  picker.replaceChildren(...tasks.map((task) => new Option(task.title, task.selected.id)));
  picker.value = active.selected.id;
  const chart = $("study-chart");
  const plot = createPriceQuality(document.querySelector(".price-quality"), reduceMotion, cost);

  function roll(el, value) {
    if (el.textContent === value) return;
    const previous = el.textContent;
    el.textContent = value;
    if (previous && !reduceMotion.matches) {
      el.getAnimations().forEach((a) => a.cancel());
      el.animate(
        [
          {
            transform: "perspective(420px) translateY(22%) rotateX(-35deg)",
            opacity: 0.25,
            filter: "blur(3px)",
          },
          { transform: "none", opacity: 1, filter: "blur(0)" },
        ],
        { duration: 435, easing: "cubic-bezier(.18,.75,.22,1)" },
      );
    }
  }
  function difference(own, other, metric) {
    if (own === other) return metric === "quality" ? "Same score" : "Same cost";
    if (other <= 0) return metric === "quality" ? (own - other).toFixed(1) + " pts" : "Higher cost";
    const pct = Math.round((Math.abs(own - other) / other) * 100);
    const word =
      metric === "quality" ? (own > other ? "better" : "worse") : own < other ? "cheaper" : "costlier";
    return (pct || "<1") + "% " + word;
  }
  function render() {
    const row = active.selected;
    const points = [row.best, row.competitors.Clay];
    plot(row, active.title);
    $("task-name").innerHTML = icon(active.glyph) + active.title;
    chart.setAttribute(
      "aria-label",
      active.title + " from " + row.input + ". Treg Router Pro compared with Clay.",
    );
    const [treg, clay] = points;
    const ceiling = Math.ceil(Math.max(treg.cost, clay.cost) * 10) / 10 || 0.1;
    roll($("quality-gap"), difference(treg.score, clay.score, "quality"));
    roll($("cost-gap"), difference(treg.cost, clay.cost, "cost"));
    points.forEach((p, i) => {
      const line = $("study-rows").children[i];
      for (const [key, label, value] of [
        ["quality", p.score.toFixed(1), p.score / 100],
        ["price", cost(p.cost), p.cost / ceiling],
      ]) {
        const measure = line.querySelector("." + key);
        measure.style.setProperty("--ratio", value);
        roll(measure.querySelector("span"), label);
      }
    });
    $("share-manual").hidden = true;
  }
  picker.onchange = () => {
    active = tasks[picker.selectedIndex];
    render();
  };
  $("export-study").onclick = () => {
    const header = ["Date", "Test", "Task", "Input", "Platform", "Quality score", "USD per correct result"];
    const row = active.selected;
    const lines = priceQualityPoints(row).map((p) => [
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
    const url = new URL(location.pathname, location.origin);
    url.search = new URLSearchParams({ case: active.selected.id, route: "best", vs: "Clay" });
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
    requestAnimationFrame(() => $("platforms").scrollIntoView());
  }
}

async function loadComparison() {
  // The hero can appear while the benchmark data is still loading.
  const marksReady = fetch("/media/treg-router/orbit-marks.json")
    .then((response) => {
      if (!response.ok) throw new Error("Vendor icons unavailable");
      return response.json();
    })
    .then(network)
    .catch((error) => console.warn(error));
  let snapshot;
  try {
    const response = await fetch("/media/treg-router/benchmarks.json");
    if (!response.ok) throw new Error("Benchmark request failed");
    const data = await response.json();
    snapshot = data;
    showPlatforms(data.comparison);
    showBenchmarks(data);
    $("load-status").hidden = true;
  } catch (error) {
    $("board").textContent = "The vendor benchmark is unavailable.";
    $("load-status").hidden = false;
    $("load-status").innerHTML =
      'The comparison is unavailable. <a href="/smart-router">Retry</a> or <a href="/catalog">browse the catalog</a>.';
    console.error(error);
  }
  await marksReady;
  if (snapshot) routingExample(snapshot);
}
loadComparison();

// The receipt totals the four visible examples. Prices stay in the page markup.
function animateProof() {
  const roll = $("receipt-roll");
  const toggle = $("receipt-toggle");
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
    toggle.hidden = reduceMotion.matches;
    motionButton(toggle, "receipt", paused);
    if (visible && !paused && !reduceMotion.matches && !document.hidden) interval = setInterval(advance, 2300);
  }
  toggle.onclick = () => {
    paused = !paused;
    refresh();
  };
  reduceMotion.addEventListener("change", refresh);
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
