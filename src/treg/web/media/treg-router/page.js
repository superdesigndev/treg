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
const auditPrompt = document.getElementById("audit-text").content.textContent.replaceAll("treg.to", host);
const $ = (id) => document.getElementById(id),
  icons = {
    check: "M5 12l4 4L19 6",
    globe: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M2 12h20M12 2c-6 5-6 15 0 20 6-5 6-15 0-20",
    link: "M9 15l6-6M7 11l-2 2a4.25 4.25 0 0 0 6 6l2-2M11 7l2-2a4.25 4.25 0 0 1 6 6l-2 2",
    sliders:
      "M3 7h4m5 0h9M3 17h9m5 0h4M12 7a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0M17 17a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0",
    school: "M2 9l10-5 10 5-10 5zM6 11v6q6 5 12 0v-6M22 9v7",
    bank: "M2 9l10-6 10 6zM5 12v6m5-6v6m4-6v6m5-6v6M2 21h20",
    health: "M9 3h6v6h6v6h-6v6H9v-6H3V9h6z",
    factory: "M3 21V4h4l1 9 6-4v4l7-4v12zM7 17h1m4 0h1m4 0h1",
    radio:
      "M8 8a6 6 0 0 0 0 8M16 8a6 6 0 0 1 0 8M5 5a10 10 0 0 0 0 14M19 5a10 10 0 0 1 0 14M14 12a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
    briefcase: "M3 7h18v13H3zM8 7V4h8v3M3 12q9 3 18 0M12 13v2",
    shop: "M4 10v11h16V10M3 10l2-7h14l2 7q-3 5-6 0-3 5-6 0-3 5-6 0M10 21v-5h4v5",
    code: "M7 7l-5 5 5 5m10-10 5 5-5 5M14 4l-4 16",
    truck:
      "M3 17V5h12v12H8m7-9h4l3 5v4h-2m-12 1a2 2 0 1 1-4 0 2 2 0 1 1 4 0m12 0a2 2 0 1 1-4 0 2 2 0 1 1 4 0",
    pencil: "M4 16 16 4a2.8 2.8 0 0 1 4 4L8 20l-5 1 1-5ZM14 6l4 4",
    file: "M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8l-6-6Zm0 0v6h6M8 12h8m-8 4h6",
    info: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M12 11v5m0-9v.3",
    at: "M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0V8m0 4v1a3 3 0 0 0 6 0v-1a10 10 0 1 0-5 8.66",
    person:
      "M14.5 19a6 6 0 0 0-12 1M12 7a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0M20 14a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0m-1 3 3 3",
    mail: "M4 5h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2ZM3 7l9 6 9-6",
    phone: "M7 3H4Q2 3 3 8q3 11 14 13 4 1 4-2v-3l-5-2-2 2q-4-2-6-6l2-2-2-5Z",
    enrich:
      "M3 20v-1a6 6 0 0 1 6-6h2a6 6 0 0 1 6 6v1M13.5 6.5a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0M17 9h5m-2.5-2.5v5",
    company: "M2 21h20M4 21V3h11v18m0-12h5v12M8 7h3m-3 4h3m-3 4h3",
    search: "M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0M16 16l5 5",
    copy: "M10 8h9q2 0 2 2v9q0 2-2 2h-9q-2 0-2-2v-9q0-2 2-2ZM4 16q-1 0-1-2V5q0-2 2-2h9q2 0 2 1",
    next: "M3 12h17m-6-6 6 6-6 6",
    out: "M5 19 19 5M6 5h13v13",
    down: "m6 9 6 6 6-6",
    right: "m9 6 6 6-6 6",
    x: "M6 6 18 18M6 18 18 6",
    desc: "M12 3v18m-6-6 6 6 6-6",
    asc: "M12 21V3m6 6-6-6-6 6",
    both: "m6 9 6-6 6 6m-12 6 6 6 6-6",
  };
const icon = (k) => `<svg viewBox="0 0 24 24" class="ico" aria-hidden="true"><path d="${icons[k]}"/></svg>`;
document.querySelectorAll("i[data-icon]").forEach((i) => (i.outerHTML = icon(i.dataset.icon)));
let jobs, names;
const logo = (r) => `<img class="badge" src="/logos/${r.v}.svg" alt="">`;
let j = 0,
  idx = 0,
  key = "s",
  dir = -1;
const job = () => jobs[j],
  board = () => job().boards[idx],
  company = () => j === 6,
  discovery = () => j === 5,
  scoreName = () => (company() ? "Accuracy" : j === 4 ? "Core score" : "Net score");
const cost = (x) =>
  x == null
    ? "N/A"
    : x === 0
      ? "$0"
      : "$" + Number(x.toPrecision(7)).toLocaleString("en-US", { maximumFractionDigits: 7 });
const taskTitles = [
  "Find Work Email",
  "Find personal email",
  "Find phone number",
  "Search for people",
  "Enrich a person’s profile",
  "Search for companies",
  "Enrich a company profile",
];
const priceName = () =>
  discovery() ? "Price per 10 companies" : j === 4 ? "Cost per useful answer" : "Cost per correct result";
const extraMetric = (r) => (discovery() ? "±" + r.l.toFixed(1) : company() ? cost(r.l) : time(r.l));
const fmt = (x) => Number(x).toFixed(1) + "%",
  time = (x) => (x >= 1 ? Number(x.toFixed(2)) + " s" : Math.round(x * 1000) + " ms");
const escapeHTML = (x) =>
  String(x)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
function label(r) {
  return names[r.v] || r.v;
}
function variant(r) {
  return board().rows.filter((a) => a.v === r.v).length > 1 ? r.e.split(".").slice(1).join(".") : "";
}
const countryCodes = {
  Australia: "AU",
  Brazil: "BR",
  Canada: "CA",
  France: "FR",
  Germany: "DE",
  India: "IN",
  Netherlands: "NL",
  Spain: "ES",
  "United Kingdom": "GB",
  "United States": "US",
};
const industryIcons = {
  "Education, gov and nonprofit": "school",
  "Finance and insurance": "bank",
  "Health care": "health",
  "Manufacturing and industrial": "factory",
  "Media and telecom": "radio",
  "Professional services": "briefcase",
  "Real estate and construction": "company",
  "Retail and consumer": "shop",
  "Software and IT": "code",
  "Transport and logistics": "truck",
};
const inputIcons = {
  "LinkedIn URL": "link",
  "Company domain": "globe",
  "Search description": "search",
  "Structured filters": "sliders",
  "Job title, no company": "briefcase",
  "Work email": "mail",
  "Personal email": "at",
};
function choiceIcon(name) {
  const code = countryCodes[name];
  if (code) {
    const flag = Array.from(code, (c) => String.fromCodePoint(127397 + c.charCodeAt(0))).join("");
    return `<span class="flag" aria-hidden="true">${flag}</span>`;
  }
  return icon(industryIcons[name] || inputIcons[name] || (name ? "person" : "globe"));
}
const vendorCount = (b) => new Set(b.rows.map((r) => r.v)).size;
const mobilePicker = matchMedia("(max-width: 650px)");

function picker(id, title, value, body) {
  const label = `<span class="field-name">${title}</span>${choiceIcon(value)}<span class="field-value">${escapeHTML(value || "All")}</span>`;
  if (!body) return `<span class="field single" id="${id}">${label}</span>`;
  return `<button class="field" id="${id}" popovertarget="${id}-choices" aria-haspopup="dialog">${label}${icon("down")}</button>
    <div popover="auto" role="dialog" aria-label="Choose ${title.toLowerCase()}" class="choices" id="${id}-choices">
      <div class="sheet-head">${title}<button popovertarget="${id}-choices" popovertargetaction="hide" aria-label="Close">${icon("x")}</button></div>
      ${body}
    </div>`;
}

function renderControls() {
  const boards = job().boards;
  const inputs = boards.filter((b) => !b.segment);
  const current = inputs.find((b) => b.label === board().label && b.variant === board().variant);
  const segments = boards
    .filter((b) => b.segment && b.variant === current.variant && b.label === current.label)
    .sort((a, b) => a.segment.localeCompare(b.segment, "en"));
  function option(b, segment = false) {
    const name = segment ? b.segment : b.label;
    const selected = b === (segment ? board() : current);
    return `<button data-board="${boards.indexOf(b)}" aria-pressed="${selected}">
      ${choiceIcon(name)}<span>${escapeHTML(name || "All segments")}</span>
      ${segment ? "" : `<small>${vendorCount(b)} vendors</small>`}${icon("check")}</button>`;
  }
  function group(name, list) {
    return `<section aria-label="${name}"><h3>${name}</h3>${list.map((b) => option(b, true)).join("")}</section>`;
  }
  const inputMenu = inputs.length > 1 ? inputs.map((b) => option(b)).join("") : "";
  let html = picker("input", "Input", current.label, inputMenu);
  if (segments.length) {
    const menu = `<label class="choice-search">${icon("search")}
        <input type="search" aria-label="Find a country or industry" placeholder="Find a country or industry" autocomplete="off" spellcheck="false"></label>
      ${option(current, true)}
      <div class="choice-groups">
        ${group(
          "Country",
          segments.filter((b) => countryCodes[b.segment]),
        )}
        ${group(
          "Industry",
          segments.filter((b) => !countryCodes[b.segment]),
        )}
      </div>
      <p class="no-choices" role="status" hidden>No matching segments</p>`;
    html += picker("group", "Segment", board().segment, menu);
  }
  $("controls").innerHTML = html;
  for (const panel of $("controls").querySelectorAll(".choices")) {
    const search = panel.querySelector("input");
    if (search) {
      panel.addEventListener("beforetoggle", (event) => {
        if (event.newState === "open") {
          search.value = "";
          filterSegments(panel, "");
        }
      });
    }
    panel.addEventListener("toggle", () => {
      if (!panel.matches(":popover-open")) return;
      positionPicker(panel);
      const selected = panel.querySelector('[aria-pressed="true"]');
      (search && !mobilePicker.matches ? search : selected).focus({ preventScroll: true });
      panel.scrollTop = 0;
    });
  }
}

function positionPicker(panel) {
  if (mobilePicker.matches) {
    panel.removeAttribute("style");
    return;
  }
  const trigger = panel.previousElementSibling.getBoundingClientRect();
  const top = document.querySelector(".navwrap").getBoundingClientRect().bottom;
  if (trigger.bottom <= top || trigger.top >= innerHeight) {
    panel.hidePopover();
    return;
  }
  const above = trigger.top - top - 18,
    below = innerHeight - trigger.bottom - 18;
  const opensUp = below < panel.scrollHeight + 2 && above > below;
  panel.style.left = Math.max(12, Math.min(trigger.left, innerWidth - panel.offsetWidth - 12)) + "px";
  panel.style.maxHeight = (opensUp ? above : below) + "px";
  panel.style.top = opensUp ? "auto" : trigger.bottom + 7 + "px";
  panel.style.bottom = opensUp ? innerHeight - trigger.top + 7 + "px" : "auto";
}
function repositionPicker() {
  const panel = $("controls").querySelector(".choices:popover-open");
  if (panel) positionPicker(panel);
}
window.addEventListener("resize", repositionPicker);
window.addEventListener("scroll", repositionPicker, { passive: true });

function filterSegments(panel, query) {
  const q = query.trim().toLowerCase();
  const code = { uk: "GB", usa: "US" }[q] || q.toUpperCase();
  const isCode = Object.values(countryCodes).includes(code);
  const options = panel.querySelectorAll("[data-board]");
  for (const button of options) {
    const name = job().boards[button.dataset.board].segment;
    button.hidden = isCode
      ? countryCodes[name] !== code
      : !(name || "All segments").toLowerCase().includes(q);
  }
  for (const group of panel.querySelectorAll("section")) {
    group.hidden = !group.querySelector("[data-board]:not([hidden])");
  }
  panel.querySelector(".no-choices").hidden = !!panel.querySelector("[data-board]:not([hidden])");
  panel.scrollTop = 0;
}
$("controls").oninput = (e) => filterSegments(e.target.closest(".choices"), e.target.value);
$("controls").onclick = (e) => {
  const choice = e.target.closest("[data-board]");
  if (!choice) return;
  const panel = choice.closest(".choices");
  const id = panel.previousElementSibling.id;
  const next = Number(choice.dataset.board);
  panel.hidePopover();
  if (choice.getAttribute("aria-pressed") !== "true") switchBoard(j, next);
  $(id).focus({ preventScroll: true });
};
$("controls").onkeydown = (e) => {
  const panel = e.target.closest(".choices");
  if (!panel) return;
  const options = [...panel.querySelectorAll("[data-board]:not([hidden])")];
  if (e.isComposing) return;
  if (e.target.matches("input") && e.key === "Enter") {
    e.preventDefault();
    options[0]?.click();
  }
  if (!options.length || !["ArrowDown", "ArrowUp"].includes(e.key)) return;
  e.preventDefault();
  const index = options.indexOf(e.target);
  const offset = e.key === "ArrowDown" ? 1 : -1;
  options[
    index < 0 ? (offset > 0 ? 0 : options.length - 1) : (index + offset + options.length) % options.length
  ].focus();
};
function switchBoard(i, k = 0) {
  j = i;
  idx = k;
  key = "s";
  dir = -1;
  $("filter").value = "";
  $("tasks")
    .querySelectorAll("button")
    .forEach((b, n) => b.setAttribute("aria-pressed", n === i));
  renderControls();
  const count = vendorCount(board());
  $("heading").textContent = taskTitles[j];
  const details = [`${count > 10 ? "Top 10 of " + count : count} ${count === 1 ? "vendor" : "vendors"}`];
  if (board().cases) details.push(board().cases.toLocaleString("en-US") + " cases");
  if (discovery() && board().topTier > 1) details.push(board().topTier + " tied for first");
  $("meta").textContent = details.join(" · ");
  $("foot").textContent = discovery()
    ? "Net score is correct minus wrong searches per 100. Equal ranks indicate a statistical tie. Prices cover 10 companies at Dec 11 catalog rates."
    : j === 4
      ? "Core score covers job title, employer and location. Cost per useful answer divides spend by useful answers minus harmful answers. N/A means there were no net useful answers."
      : (company()
          ? "Accuracy covers five company fields. "
          : "Net score is correct minus wrong answers per 100 requests. ") +
        "Costs include paid misses. $0 means no charge was recorded in the test. Current rates may differ." +
        (board().rows.some((r) => r.c == null) ? " N/A means there were no correct matches." : "");
  document.querySelector(".scroll").scrollLeft = 0;
  table();
}

function table() {
  const cols = [
    ["v", "Vendor"],
    ["s", scoreName()],
    ["r", company() ? "No result" : "Correct"],
    ["w", company() ? "Wrong company" : "Wrong"],
    ["l", discovery() ? "95% margin" : company() ? "Cost / call" : "Median time"],
    ["c", priceName()],
  ];
  $("head").innerHTML =
    "<tr><th>#</th>" +
    cols
      .map(
        ([id, t]) =>
          `<th ${key === id ? `aria-sort="${dir > 0 ? "ascending" : "descending"}"` : ""}><button data-sort="${id}">${t}${icon(id === key ? (dir > 0 ? "asc" : "desc") : "both")}</button></th>`,
      )
      .join("") +
    "<th></th></tr>";
  const q = $("filter").value.toLowerCase().trim();
  const rows = board()
    .rows.map((r, i) => ({ ...r, i }))
    .filter((r) => (label(r) + " " + r.e).toLowerCase().includes(q));
  const compact = rows.filter((r) => !r.top);
  $("more").innerHTML = compact.length
    ? `<h3>More APIs<span>${priceName()}</span></h3><div class="prices">${compact
        .map((r) => {
          const desc = label(r) + (variant(r) ? " · " + variant(r) : "");
          return `<button data-small="${r.i}" title="${desc}" aria-label="${desc}, ${cost(r.c)}">${logo(r)}<span>${cost(r.c)}</span></button>`;
        })
        .join("")}</div>`
    : "";
  const list = rows
    .filter((r) => r.top)
    .sort((a, b) =>
      a[key] == null
        ? b[key] == null
          ? 0
          : 1
        : b[key] == null
          ? -1
          : dir * (key === "v" ? label(a).localeCompare(label(b)) : a[key] - b[key]),
    );
  $("body").innerHTML =
    list
      .map((r, n) => {
        return `<tr data-row="${r.i}" style="--delay:${Math.min(n, 9) * 22}ms"><td>${r.rank ?? n + 1}</td><td><button class="vendor" aria-label="View ${r.e}">${logo(r)}<span>${label(r)}<small>${variant(r)}</small></span></button></td>
 <td><div class="score"><div class="track"><div class="bar ${r.s < 0 ? "neg" : ""}" style="width:${Math.abs(r.s)}%"></div></div><b>${r.s.toFixed(1)}</b></div></td>
 <td>${fmt(r.r)}</td><td>${fmt(r.w)}</td><td>${extraMetric(r)}</td><td class="${r.c == null ? "dash" : ""}">${cost(r.c)}</td><td>${icon("right")}</td></tr>`;
      })
      .join("") ||
    (compact.length ? "" : '<tr><td class="empty" colspan="8">No vendors match that search.</td></tr>');
  $("head").hidden = !list.length;
  document.querySelector(".scroll").hidden = !list.length;
}
$("filter").oninput = table;
const dialog = $("dialog");
function modal(tag, title, body) {
  dialog.classList.remove("long-prompt");
  $("vendor-action").hidden = true;
  $("content").innerHTML = `<div class="eyebrow">${tag}</div><h2 id="title">${title}</h2>${body}`;
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
}
const preview = (text) =>
  `<textarea readonly aria-label="Prompt text" class="prompt" id="preview">${escapeHTML(text)}</textarea>`;
const agentIcons = document.querySelector(".gb-h .agicons");
function taskPrompt(r) {
  const task = j < 3 ? taskTitles[j].replace(/^Find /, "find a ").toLowerCase() : taskTitles[j].toLowerCase();
  const tool = company() ? "looking up the supported company enrichment tool for this provider" : "using " + r.e;
  return `Help me with one task: ${task}.
Input type: ${board().label}.${board().segment ? " The benchmark I selected covers " + board().segment + ". Confirm the actual inputs with me." : ""}
Ask for the missing inputs and my definition of a usable result. Use ${label(r)} directly through Treg, ${tool}. Check the current tool schema, availability and pricing in my configured Treg integration or ${registry}/llms.txt first. If unavailable, stop and tell me what is needed. Never request a secret in chat.
Before sending data or making a paid request, confirm the inputs, estimated charges and total spending cap with me. Use only this vendor. Do not switch providers automatically. Once approved, run one request. Show me the result, how well it matches, the providers actually attempted in order, and actual total charges including misses. Mark anything Treg does not report as unknown. Do not infer route order or charges from a leaderboard.`;
}
function view(r) {
  const details = !r.top
    ? `<p>${priceName()} · <b>${cost(r.c)}</b></p>`
    : `<p>${scoreName()} <b>${r.s.toFixed(1)}${discovery() ? " " + extraMetric(r) : ""}</b>${r.n ? " · " + r.n.toLocaleString("en-US") + " cases" : ""}</p>
       <p>${company() ? "No result" : "Correct"} ${fmt(r.r)} · Wrong ${fmt(r.w)}${discovery() ? "" : company() ? " · " + cost(r.l) + " per call" : " · " + time(r.l) + " median time"}<br>${priceName()} · <b>${cost(r.c)}</b></p>`;
  modal(
    company() ? "Company enrichment / " + label(r) : r.e,
    logo(r) + label(r),
    `${details}<p>Paste this prompt into your agent to try this API directly. You approve any spend first.</p>
      ${preview(taskPrompt(r))}`,
  );
  $("vendor-label").textContent = `Use ${label(r)} in`;
  $("vendor-action").hidden = false;
}
function confirmCopy(button) {
  const original = [...button.childNodes];
  const hero = button.dataset.action === "short-copy";
  button.classList.add("copied");
  button.innerHTML = icon("check") + "<span>Copied</span>";
  if (hero) {
    $("try-label").textContent = "Paste it into your";
  } else {
    button.querySelector("span").textContent = "Copied. Paste it into your";
    button.append(agentIcons.cloneNode(true));
  }
  setTimeout(() => {
    button.classList.remove("copied");
    button.replaceChildren(...original);
    if (hero) $("try-label").textContent = "Try in";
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
  const a = e.target.closest("[data-action],[data-job],[data-row],[data-small],[data-sort]");
  if (!a) return;
  const d = a.dataset;
  if (d.job != null) return switchBoard(+d.job);
  if (d.small != null) return view(board().rows[+d.small]);
  if (d.row != null) return view(board().rows[+d.row]);
  if (d.sort) {
    dir = d.sort === key ? -dir : d.sort === "s" || (d.sort === "r" && !company()) ? -1 : 1;
    key = d.sort;
    table();
    $("head")
      .querySelector('[data-sort="' + key + '"]')
      .focus({ preventScroll: true });
    return;
  }
  switch (d.action) {
    case "audit":
      audit();
      break;
    case "close":
      dialog.close();
      break;
    case "confirm":
      copy($("preview").value, a);
      break;
    case "short-copy":
      copy($("short-prompt").textContent, a);
      break;
  }
});
dialog.onclick = (e) => {
  if (e.target === dialog) {
    const r = dialog.getBoundingClientRect();
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom)
      dialog.close();
  }
};
function showLinkedTask() {
  if (location.hash === "#benchmarks" && $("tasks").querySelector("[aria-pressed]")) return;
  const i = jobs.findIndex((task) => task.cap === location.hash.slice(1));
  switchBoard(i < 0 ? 0 : i);
  if (i >= 0) requestAnimationFrame(() => $("benchmarks").scrollIntoView());
}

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
for (const link of document.querySelectorAll(".agent-setup, .vendor-cta")) {
  link.append(agentIcons.cloneNode(true));
}
// Close the native dialog so the shared sign-up modal can receive focus.
document.querySelector(".vendor-cta").addEventListener("click", (event) => {
  if (!event.metaKey && !event.ctrlKey && !event.shiftKey) dialog.close();
});
function audit() {
  modal(
    "Treg Smart Router",
    "Detailed comparison prompt",
    `<p>Paste this into an agent that can read your workflow files. The page only copies the prompt.</p>${preview(auditPrompt)}
 <div class="bottom"><button class="btn primary-copy" data-action="confirm" aria-live="polite">${icon("copy")}Copy detailed prompt</button></div>`,
  );
  dialog.classList.add("long-prompt");
}
network();

function showPlatforms(inputs) {
  const tabs = $("study-tasks"),
    chart = $("study-chart"),
    vendor = $("study-vendor"),
    route = $("study-route");
  const params = new URLSearchParams(location.search);
  const vendors = Object.keys(inputs[0].competitors).sort();
  const tasks = [
    ["Phone number", "Phone number", "phone", "phone lookup"],
    ["Work email", "Work email", "mail", "work email lookup"],
    ["Personal email", "Personal email", "at", "personal email lookup"],
    ["People enrichment", "People enrichment", "person"],
    ["Company enrichment", "Company enrichment", "company"],
  ].map(([task, title, glyph, description = title.toLowerCase()]) => {
    const group = inputs.filter((r) => r.task === task);
    return { title, glyph, description, group, selected: group.find((r) => r.id === params.get("case")) || group[0] };
  });
  let active = tasks.find((t) => t.selected.id === params.get("case")) || tasks[0];
  let strategy = params.get("route") === "default" ? "default" : "best";
  for (const name of vendors) vendor.add(new Option(name, name));
  vendor.value = [params.get("vs"), params.get("route")].find((name) => vendors.includes(name)) || "Clay";
  tabs.innerHTML = tasks
    .map(
      ({ title, glyph }, i) =>
        `<button role="tab" id="study-task-${i}" aria-controls="study-panel">${icon(glyph)}${title}</button>`,
    )
    .join("");

  const marks = {
    Treg: "/media/home-v2/logos/treg.svg",
    Clay: "/media/home-v2/v/clay.png",
    Apollo: "/media/home-v2/b/apollo.svg",
    Composio: "/media/home-v2/b/composio.png",
    Deepline: "/media/home-v2/b/deepline.png",
    Exa: "/media/home-v2/b/exa.svg",
    Firecrawl: "/logos/firecrawl.svg",
    Monid: "/media/compare/logos/monid.svg",
    FullEnrich: "/media/treg-router/fullenrich.svg",
  };
  const routes = { best: "Treg Router Max", default: "Treg Router" };
  const mark = (key) => `<img src="${marks[key]}" alt="">`;
  // Native menus can display brand marks in browsers with customizable selects.
  if (CSS.supports("appearance", "base-select")) {
    for (const select of [vendor, route]) {
      for (const option of select.options) {
        option.insertAdjacentHTML("afterbegin", mark(select === route ? "Treg" : option.value));
      }
    }
  }
  function headline(row) {
    const own = row[strategy] || row.best;
    const other = row.competitors[vendor.value];
    const points = results(row);
    const rank = 1 + points.filter((p) => p.score > own.score).length;
    const tied = points.filter((p) => p.score === own.score).length > 1;
    $("study-rank").innerHTML =
      `${tied ? "ties for" : "ranks"} <strong>#${rank}</strong> ${tied ? "in" : "for"} ${active.description}`;

    $("study-rank").classList.toggle("leader", rank === 1);
    const gap = Number((own.score - other.score).toFixed(1));
    const direction = gap > 0 ? "higher" : "lower";
    const score = gap === 0 ? "Same score" : `${gap > 0 ? "+" : "−"}${Math.abs(gap)} pts`;
    const quality = gap === 0 ? "earns the same quality score" :
      `scores <b>${Math.abs(gap)} ${Math.abs(gap) === 1 ? "point" : "points"} ${direction}</b> on quality`;
    const less = own.cost < other.cost;
    let price = "Same cost";
    let spend = "costs the same";
    if (own.cost !== other.cost) {
      const ratio = other.cost ? own.cost / other.cost : null;
      const pct = other.cost ? Math.round((100 * Math.abs(own.cost - other.cost)) / other.cost) : 0;
      if (ratio === null || (less && pct === 100 && own.cost > 0)) {
        price = `${cost(Math.abs(own.cost - other.cost))} ${less ? "less" : "more"}`;
        spend = `costs <b>${price}</b>`;
      } else if (ratio >= 3) {
        price = `${ratio.toFixed(1)}× the cost`;
        spend = `costs <b>${ratio.toFixed(1)} times as much</b>`;
      } else {
        price = `${pct || "<1"}% ${less ? "lower" : "higher"}`;
        spend = `costs <b>${pct || "under 1"}% ${less ? "less" : "more"}</b>`;
      }
    }
    $("study-verdict").innerHTML =
      `it <span class="${gap > 0 ? "gain" : ""}">${quality}</span> and <span class="${less ? "gain" : ""}">${spend}</span> per correct result.`;
    $("study-quality").textContent = score;
    $("study-quality").classList.toggle("gain", gap > 0);
    $("study-cost").textContent = price;
    $("study-cost").classList.toggle("gain", less);
  }

  function results(row) {
    // LinkedIn people enrichment has a single published result for the two routes.
    const entries = row.default
      ? [
          { key: "best", name: routes.best, ...row.best },
          { key: "default", name: routes.default, ...row.default },
        ]
      : [{ key: "shared", name: "Treg Router Max / Treg Router", ...row.best }];
    return [...entries, ...vendors.map((key) => ({ key, name: key, ...row.competitors[key] }))].sort(
      (a, b) => b.score - a.score,
    );
  }
  function drawChart(row) {
    const points = results(row);
    chart.setAttribute("aria-label", row.task + " by " + row.input);
    $("study-score-definition").textContent =
      row.task === "People enrichment" ? "Job title, employer and location score" : "Percent correct minus percent wrong";
    drawBars($("quality-plot"), points, "score");
    drawBars(
      $("cost-plot"),
      [...points].sort((a, b) => a.cost - b.cost),
      "cost",
    );
  }

  function drawBars(plot, points, metric) {
    const quality = metric === "score";
    // The net score can fall below zero. Keep a true zero baseline on both charts.
    const minimum = quality ? Math.min(0, Math.floor(points.at(-1).score / 10) * 10) : 0;
    const maximum = quality ? 100 : points.at(-1).cost || 1;
    const scale = 100 / (maximum - minimum);
    const zero = -minimum * scale;
    plot.style.setProperty("--zero", zero + "%");
    plot.innerHTML = points
      .map((p, index) => {
        const own = Boolean(routes[p.key]) || p.key === "shared";
        const name = escapeHTML(p.name);
        const key = escapeHTML(p.key);
        const value = p[metric];
        const height = Math.abs(value) * scale;
        const label = quality ? p.score.toFixed(1) : cost(p.cost);
        const logo = mark(own ? "Treg" : p.key);
        const shared = p.key === "shared";
        const action = shared ? "Shared result" : own ? "Select route" : "Compare against this vendor";
        const accessible = `${name}, quality score ${p.score.toFixed(1)}, ${cost(p.cost)} per right result. ${action}`;
        const inside = quality && height >= 18 && value > 0;
        const stagger = !quality && index % 2 === 1 && (label.length > 7 || cost(points[index - 1].cost).length > 7);
        return `<button type="button" class="study-column ${own ? "own" : "rival"}"
            data-compare="${key}" aria-label="${accessible}" ${shared ? 'aria-disabled="true"' : ""}
            style="--height:${height}%;--base:${value < 0 ? zero - height : zero}%">
            <span class="study-fill ${value < 0 ? "negative" : ""}" aria-hidden="true"></span>
            <span class="study-value ${inside ? "inside" : stagger ? "stagger" : ""}">${label}</span>
            ${logo}
            <span class="study-name">${shared ? "Treg Router<br>+ Max" : name}</span>
            <span class="study-tip ${index < points.length / 2 ? "align-left" : "align-right"}" aria-hidden="true">
              <b>${logo}${name}</b>
              <span>Quality score <strong>${p.score.toFixed(1)}</strong></span>
              <span>Cost per right result <strong>${cost(p.cost)}</strong></span>
            </span>
          </button>`;
      })
      .join("");
  }

  function highlight() {
    const row = active.selected;
    $("study-route-name").innerHTML = mark("Treg") + routes[strategy];
    $("study-vendor-name").innerHTML = mark(vendor.value) + escapeHTML(vendor.value);
    route.value = strategy;
    const path = strategy === "default" && row.defaultRoute ? row.defaultRoute : row.route;
    $("study-path").innerHTML =
      `${mark("Treg")}<strong>${row.default ? routes[strategy] : "Shared result"}</strong><span>${escapeHTML(path.join(" → "))}</span>`;
    headline(row);
    for (const button of chart.querySelectorAll("[data-compare]")) {
      const key = button.dataset.compare;
      const selected = key === "shared" || key === strategy || key === vendor.value;
      button.setAttribute("aria-pressed", selected);
      button.classList.toggle("chosen", selected);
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
    $("study-inputs").innerHTML =
      "Input " +
      (active.group.length === 1
        ? `<span>${escapeHTML(row.input)}</span>`
        : active.group
            .map((r) => `<button data-case="${r.id}" aria-pressed="${r === row}">${escapeHTML(r.input)}</button>`)
            .join(""));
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
  $("study-inputs").onclick = (e) => {
    const button = e.target.closest("[data-case]");
    if (!button) return;
    active.selected = active.group.find((r) => r.id === button.dataset.case);
    render();
    $("study-inputs").querySelector('[aria-pressed="true"]').focus({ preventScroll: true });
  };
  route.onchange = () => {
    strategy = route.value;
    highlight();
  };
  vendor.onchange = highlight;
  chart.onclick = (e) => {
    const button = e.target.closest("[data-compare]");
    if (!button || button.dataset.compare === "shared") return;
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

async function loadBenchmarks() {
  try {
    const response = await fetch("/media/treg-router/benchmarks.json");
    if (!response.ok) throw new Error("Benchmark request failed");
    const data = await response.json();
    ({ jobs, names } = data);
    $("tasks").innerHTML = jobs
      .map(
        (job, n) =>
          `<button data-job="${n}">${icon(["mail", "at", "phone", "person", "enrich", "search", "company"][n])}${job.name}</button>`,
      )
      .join("");
    $("results").hidden = false;
    $("load-status").hidden = true;
    if (data.comparison) showPlatforms(data.comparison);
    showLinkedTask();
    window.addEventListener("hashchange", showLinkedTask);
  } catch (error) {
    $("results").hidden = true;
    $("load-status").hidden = false;
    $("load-status").innerHTML =
      'Benchmarks are unavailable. <a href="/treg-router">Retry</a> or <a href="/catalog">browse the catalog</a>.';
    console.error(error);
  }
}
loadBenchmarks();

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
