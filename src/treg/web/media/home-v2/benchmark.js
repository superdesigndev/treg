"use strict";

// Home supplies its original rankings inline. The router passes the newer per-input
// results and a callback for trying the selected endpoint.
function mountBenchmark({ jobs, names, logos }, onTry) {
  const rail = document.getElementById("rail");
  const board = document.getElementById("board");
  const params = new URLSearchParams(location.search);
  const selectedIndex = (key, items) => {
    const i = Number(params.get(key));
    return Number.isInteger(i) && items[i] ? i : 0;
  };
  let jobIndex = selectedIndex("job", jobs);
  let tab = selectedIndex("tab", [null, ...jobs[jobIndex].dims]);
  let all = !onTry && params.has("all");
  const money = (v) => {
    if (onTry) return v == null ? "N/A" : "$" + Number(v.toPrecision(7));
    return v == null
      ? ""
      : v === 0
        ? "$0"
        : "$" + (v < 0.01 ? parseFloat(v.toPrecision(3)) : v.toFixed(v < 1 ? 3 : 2));
  };
  // Snapshot strings can appear in text and double-quoted attributes.
  const escapeHTML = (value) =>
    String(value).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  const tile = (p) => {
    if (p === "treg")
      return '<span class="tile full"><img src="/media/home-v2/logos/treg.svg" alt=""></span>';
    const src = onTry ? "/logos/" + p + ".svg" : logos[p] && "/media/home-v2/b/" + logos[p];
    return `<span class="tile">${src ? `<img src="${escapeHTML(src)}" alt="">` : escapeHTML(names[p][0])}</span>`;
  };
  const strip = (ok, no, score = false) =>
    `<span class="strip${score ? " q" : ""}" style="--ok:${escapeHTML(ok)};--no:${escapeHTML(no)}"></span>`;
  const countries = {
    Spain: "ES",
    Australia: "AU",
    Mexico: "MX",
    "United Kingdom": "UK",
    Japan: "JP",
    Netherlands: "NL",
    "United States": "US",
    France: "FR",
    Italy: "IT",
    India: "IN",
    Germany: "DE",
    Brazil: "BR",
    Canada: "CA",
    Belgium: "BE",
    Switzerland: "CH",
    Sweden: "SE",
  };
  const sectors = {
    "Software & IT": "Software",
    "Software and IT": "Software",
    "Healthcare & life sciences": "Health",
    "Health care": "Health",
    "Financial services": "Finance",
    "Finance and insurance": "Finance",
    "Manufacturing & industrial": "Industrial",
    "Manufacturing and industrial": "Industrial",
    "Professional services": "Prof. services",
    "Real estate & construction": "Real estate",
    "Real estate and construction": "Real estate",
    "Marketing & media": "Marketing",
    "Retail & consumer": "Retail",
    "Retail and consumer": "Retail",
    "Education, gov and nonprofit": "Education",
    "Media and telecom": "Media",
    "Transport and logistics": "Transport",
    "Education & non-profit": "Education",
    "Other companies": "Other",
  };

  function vendorRow(vendor, k, classes, cells) {
    const tag = onTry ? "button" : "div";
    const attrs = onTry ? `type="button" data-vendor="${escapeHTML(vendor)}" aria-haspopup="dialog"` : "";
    return `<${tag} ${attrs} class="${classes}${vendor === "treg" ? " me" : ""}${k >= 10 ? " extra" : ""}" style="--k:${Math.min(k, 14)}">${cells}</${tag}>`;
  }

  function grid(j, dim) {
    const columns = dim.segs.map((s) => new Map(s.c.map((c) => [c[0], c])));
    const best = dim.segs.map((s) => Math.max(...s.c.map((c) => c[1])));
    const max = Math.max(1, ...best);
    const vendors = [
      ...new Set([...j.rows.map((r) => r[0]), ...dim.segs.flatMap((s) => s.c.map((c) => c[0]))]),
    ].filter((p) => columns.some((column) => column.has(p)));
    const headings = dim.segs
      .map((s) => {
        const label =
          ((dim.segs.length > 10 || (onTry && dim.segs.length >= 10)) && countries[s.l]) ||
          sectors[s.l] ||
          s.l;
        return `<em title="${escapeHTML(s.l)}">${escapeHTML(label)}${s.n ? `<small>n=${escapeHTML(s.n)}</small>` : ""}</em>`;
      })
      .join("");
    const rows = vendors
      .map((p, k) => {
        const cells = columns
          .map((column, i) => {
            if (!column.has(p)) return '<i class="hc na">·</i>';
            const [, score, price, judged] = column.get(p);
            const extra = judged == null ? "" : `, ${money(price)} per right answer, ${judged} judged`;
            const title = `${names[p]}, ${dim.segs[i].l}: ${score.toFixed(1)}${extra}`;
            return `<i class="hc${score === best[i] ? " best" : ""}" style="--a:${(Math.max(0, score) / max) * 0.42}" title="${escapeHTML(title)}">${onTry ? score.toFixed(1) : Math.round(score)}</i>`;
          })
          .join("");
        return vendorRow(p, k, "mr", `${tile(p)}<span class="nm">${escapeHTML(names[p])}</span>${cells}`);
      })
      .join("");
    return [
      vendors.length,
      `<div class="mxw"><div class="mx" style="--n:${dim.segs.length}">
      <div class="mr th"><span></span><span>Vendor</span>${headings}</div>${rows}</div></div>`,
    ];
  }

  let sortBy = "score";
  let direction = -1;
  function sortButton(key, label) {
    const active = key === sortBy;
    const arrow = active ? (direction === 1 ? "↑" : "↓") : "↕";
    const next = active ? -direction : key === "score" ? -1 : 1;
    return `<button type="button" data-sort="${key}" aria-pressed="${active}"
      aria-label="Sort by ${escapeHTML(label)}, ${next === 1 ? "ascending" : "descending"}">
      ${escapeHTML(label)}<span aria-hidden="true">${arrow}</span></button>`;
  }

  function overall(j) {
    const heading = `<div class="tr th"><span>#</span><span></span><span>Vendor</span>
      <span>${j.ys ? "Answers per 100" : onTry ? "Net per 100" : ""}</span>
      ${
        onTry
          ? sortButton("score", "Score") + sortButton("cost", j.cost)
          : `<b>${j.ys ? "Net per 100" : escapeHTML(j.metric)}</b><em>Cost per right answer</em><em>Judged</em>`
      }</div>`;
    const col = sortBy === "score" ? 1 : 2;
    const ordered = onTry
      ? [...j.rows].sort((a, b) => {
          if (a[col] == null || b[col] == null) return Number(a[col] == null) - Number(b[col] == null);
          return direction * (a[col] - b[col]);
        })
      : j.rows;
    const rows = ordered
      .map(([p, score, price, n, right, wrong], i) =>
        vendorRow(
          p,
          i,
          i ? "tr" : "tr top",
          `<span class="num">${String(i + 1).padStart(2, "0")}</span>
        ${tile(p)}<span class="nm">${escapeHTML(names[p])}</span>
        ${j.ys ? strip(right, wrong) : strip(Math.max(0, score), 0, true)}
        <b>${score.toFixed(1)}${j.ys || onTry ? "" : "%"}</b><em>${money(price)}</em>${onTry ? "" : `<em>${escapeHTML(n)}</em>`}`,
        ),
      )
      .join("");
    return [j.rows.length, heading + rows];
  }

  function render() {
    const j = jobs[jobIndex],
      dim = j.dims[tab - 1];
    const [n, body] = dim ? grid(j, dim) : overall(j);
    rail.querySelectorAll("button").forEach((b, i) => b.setAttribute("aria-selected", i === jobIndex));
    board.classList.toggle("all", all);
    const key = dim
      ? `<span><i style="background:var(--acc)"></i>${onTry ? "best shown" : "best in column"}</span>`
      : j.ys
        ? `<span><i style="background:var(--acc)"></i>right</span><span><i style="background:var(--bad)"></i>wrong</span>
       <span><i style="background:rgba(16,17,15,.14)"></i>${onTry ? "other" : "no answer"}</span>`
        : "";
    const options = j.boards?.map(
      (b, i) => `<option value="${i}" ${i === j.input ? "selected" : ""}>${escapeHTML(b.label)}</option>`,
    );
    const input = !options
      ? ""
      : options.length > 1
        ? `<select aria-label="Benchmark input">${options.join("")}</select>`
        : "";
    const filters = j.dims.length
      ? `<div class="tabs" role="tablist" aria-label="Breakdown">
      ${["Overall", ...j.dims.map((d) => "By " + d.l)]
        .map((label, i) => `<button role="tab" data-t="${i}" aria-selected="${i === tab}">${escapeHTML(label)}</button>`)
        .join("")}</div>`
      : "";
    const count = !onTry
      ? `${j.rows.length} vendors tested`
      : j.tested > n
        ? `Top ${n} of ${j.tested} vendors`
        : `${n} vendors tested`;
    board.innerHTML = `<div class="tt"><div><b>${escapeHTML(j.name)}</b><span class="lab">${escapeHTML(count)} · ${escapeHTML(j.win)}</span></div>${input}
      ${key ? `<span class="key">${key}</span>` : ""}</div>${filters}${body}
      <div class="end"><p class="ft">${escapeHTML(j.metric)}${j.ys && !dim ? " · net = right minus wrong" : ""}${onTry && !dim && j.rows.some((r) => r[2] === 0) ? " · $0 reflects test pricing" : ""}</p>
      ${onTry ? '<span class="ft try-hint">Select a vendor to try it →</span>' : n > 10 ? `<button class="more" id="more">${all ? "Show the top 10" : `Show all ${escapeHTML(n)} vendors`}</button>` : ""}</div>`;
  }

  jobs.forEach((j, i) => {
    const button = document.createElement("button");
    const name = document.createElement("span");
    const leader = document.createElement("span");
    const count = document.createElement("small");
    name.textContent = j.name;
    leader.textContent = `${names[j.rows[0][0]]} · ${j.rows[0][1].toFixed(1)}`;
    count.textContent = j.tested || j.rows.length;
    name.append(leader);
    button.append(name, count);
    button.setAttribute("role", "tab");
    button.onclick = () => {
      jobIndex = i;
      tab = 0;
      all = false;
      render();
    };
    rail.append(button);
  });
  board.addEventListener("change", (event) => {
    if (!event.target.matches("select")) return;
    const j = jobs[jobIndex];
    j.setInput(Number(event.target.value));
    const button = rail.querySelector('[aria-selected="true"]');
    button.querySelector("span span").textContent = `${names[j.rows[0][0]]} · ${j.rows[0][1].toFixed(1)}`;
    button.querySelector("small").textContent = j.tested;
    tab = 0;
    render();
    board.querySelector("select").focus({ preventScroll: true });
  });
  board.addEventListener("click", (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    const j = jobs[jobIndex];
    if (button.dataset.sort) {
      const next = button.dataset.sort;
      direction = sortBy === next ? -direction : next === "score" ? -1 : 1;
      sortBy = next;
      render();
      board.querySelector('[data-sort][aria-pressed="true"]').focus({ preventScroll: true });
    } else if (button.dataset.vendor) {
      const seg = button.closest(".mr") && event.target.closest(".hc:not(.na)");
      const segment = seg
        ? j.dims[tab - 1].segs[Array.from(button.querySelectorAll(".hc")).indexOf(seg)]
        : null;
      onTry(j, button.dataset.vendor, segment);
    } else if (button.hasAttribute("data-t")) {
      tab = Number(button.dataset.t);
      all = false;
      render();
      board.querySelector('[aria-selected="true"]').focus({ preventScroll: true });
    } else if (button.id === "more") {
      all = !all;
      render();
    }
  });
  render();
}

const homeData = document.getElementById("home-benchmark-data");
if (homeData) {
  const snapshot = JSON.parse(homeData.textContent);
  snapshot.jobs = snapshot.jobs.filter((j) => j.cap !== "people.email.verify");
  mountBenchmark(snapshot);
}
