"use strict";

function priceQualityPoints(row) {
  const points = [{ name: "Treg Router Pro", ...row.best }];
  if (row.default?.cost > 0) points.push({ name: "Treg Router Flash", ...row.default, flash: true });
  for (const name of ["Firecrawl", "FullEnrich", "Deepline", "Clay", "Monid"]) {
    const result = row.competitors[name];
    if (result?.cost > 0) points.push({ name, ...result });
  }
  return points;
}

function createPriceQuality(figure, reducedMotion, money) {
  const plane = figure.querySelector(".plot-plane");
  const caption = figure.querySelector(".plot-caption");
  const replay = figure.querySelector(".plot-replay");

  const clamp = (v) => Math.max(0, Math.min(1, v));
  const ease = (v) => v * v * (3 - 2 * v);
  const duration = 4000;
  let start,
    frame,
    visible = false,
    started = false,
    row,
    draw;
  const render = (ms) => {
    cancelAnimationFrame(frame);
    draw(ms);
    if (started && ms < duration) frame = requestAnimationFrame((now) => render(now - start));
  };
  function play() {
    started = true;
    start = performance.now();
    render(reducedMotion.matches ? duration : 0);
  }
  function positionLabels(points, treg, clay, w, left, top, bottom) {
    const mark = treg.node;
    // Avoid covering nearby marks when two measured scores are close.
    const boxes = points.map((p) => {
      const r = p === treg
        ? mark.offsetWidth / 2
        : parseFloat(getComputedStyle(p.node, "::before").width) / 2;
      p.radius = r;
      return [p.x - r, p.y - r, p.x + r, p.y + r];
    });
    const placements = [];
    for (const p of [treg, clay, ...points.slice(1).filter((d) => d !== clay)]) {
      const label = p.node.querySelector(".plot-name");
      const width = label.offsetWidth,
        height = label.offsetHeight;
      const gap = p.radius + (p === treg ? 9 : p.flash ? 7 : 5);
      const offsets = [
        [gap, -height / 2],
        [-width - gap, -height / 2],
        [gap, -height - 3],
        [-width - gap, -height - 3],
      ];
      for (let distance = gap; distance <= gap + 28; distance += 7) {
        for (const dx of [-width / 2, -width + 5, -5]) {
          const shift = Math.min(w - width - 6, Math.max(left + 4, p.x + dx)) - p.x;
          offsets.push([shift, distance], [shift, -distance - height]);
        }
      }
      const choices = offsets.map(([dx, dy]) => {
        const a = p.x + dx,
          b = p.y + dy,
          c = a + width,
          d = b + height;
        const overflow = Math.max(0, left + 2 - a, c - w + 5, top - 14 - b, d - bottom + 3);
        const collisions = boxes.filter(
          ([l, t, r, u]) => a < r + 3 && c > l - 3 && b < u + 2 && d > t - 2,
        ).length;
        return { dx, dy, box: [a, b, c, d], penalty: overflow * 3 + collisions * 1000 };
      });
      const best = choices.sort((a, b) => a.penalty - b.penalty)[0];
      boxes.push(best.box);
      placements.push({ label, best, width });
    }
    // Finish measuring all labels before invalidating layout.
    for (const { label, best, width } of placements) {
      label.style.left = `calc(50% + ${best.dx}px)`;
      label.style.top = `calc(50% + ${best.dy}px)`;
      // Keep the tap readout inside the chart even for the outermost vendors.
      const center = best.box[0] + width / 2;
      const shift = Math.max(65, Math.min(w - 65, center)) - center;
      label.style.setProperty("--tip-shift", shift + "px");
    }
  }

  function layout() {
    if (!row || !plane.clientWidth) return;
    const w = plane.clientWidth,
      h = plane.clientHeight,
      small = w < 570;
    const left = small ? 48 : w * 0.097,
      right = w - (small ? 27 : w * 0.115),
      top = small ? 45 : Math.max(51, h * 0.158),
      bottom = h - (small ? 56 : Math.max(86, h * 0.19));
    const points = priceQualityPoints(row);
    const [treg, ...data] = points;
    const clay = data.find((p) => p.name === "Clay");
    const prices = points.map((p) => p.cost);
    const scores = points.map((p) => p.score);
    const span = Math.max(1, Math.max(...scores) - Math.min(...scores));
    const step = span > 17 ? 10 : span > 10 ? 5 : 2;
    const low = Math.min(...scores) - span * (w < 330 ? 0.14 : 0.24);
    const high = Math.min(100, Math.max(...scores) + span * 0.17);
    const spread = Math.max(...prices) / Math.min(...prices);
    const maxPrice = Math.max(...prices) * Math.max(1.35, spread ** 0.16);
    const minPrice = Math.min(...prices) / Math.max(1.18, spread ** (small ? 0.135 : 0.195));
    const x = (c) => left + ((right - left) * Math.log(c / minPrice)) / Math.log(maxPrice / minPrice);
    const y = (s) => bottom - ((bottom - top) * (s - low)) / (high - low);
    for (const p of points) {
      p.x = x(p.cost);
      p.y = y(p.score);
    }
    const ticks = [];
    for (let s = Math.ceil((low + step * 0.25) / step) * step; s <= high; s += step)
      ticks.push({ v: s, pos: y(s), vertical: true });
    for (const c of [0.001, 0.003, 0.01, 0.03, 0.1, 0.3, 1, 3]) {
      if (x(c) > left + 8 && x(c) < right - 8 && !ticks.some((t) => !t.vertical && x(c) - t.pos < 42))
        ticks.push({ v: c, pos: x(c), vertical: false });
    }
    const tickMarkup = ticks
      .map(({ v, pos, vertical }) =>
        vertical
          ? `<g><path d="M${left} ${pos}h-6"/><text x="${left - (small ? 13 : 18)}" y="${pos + 4}" text-anchor="end">${v}</text></g>`
          : `<g><path d="M${pos} ${bottom}v6"/><text x="${pos}" y="${bottom + (small ? 21 : 25)}" text-anchor="middle">${money(v)}</text></g>`,
      )
      .join("");
    const priceTitle = row.task === "Phone number" ? "Price per correct number" : "Price per correct result";
    plane.innerHTML = `
      <svg class="plot-axes" aria-hidden="true">
        <g class="plot-base" stroke="#d7dde6" stroke-width="1.2" fill="none">
          <path pathLength="1" stroke-dasharray="1" d="M${left} ${bottom}V${top - 9}"/>
          <path pathLength="1" stroke-dasharray="1" d="M${left} ${bottom}H${right + 9}"/>
        </g>
        <g class="plot-ticks" fill="none" stroke="none">${tickMarkup}
          <text class="axis-title" x="${left - 12}" y="${top - (small ? 23 : 27)}">↑ Quality score</text>
          <text class="axis-title" x="${right + 9}" y="${bottom + (small ? 43 : 49)}" text-anchor="end">${priceTitle} →</text>
        </g>
        <path class="plot-trace" stroke="#edf6ff" stroke-width="3" stroke-linecap="round" fill="none"/>
        <path class="plot-guides" stroke="#c0dfff" stroke-opacity=".56" stroke-dasharray="4 4" fill="none"/>
      </svg>
      <span class="plot-value"></span><span class="plot-value"></span>
      <div class="plot-mark">
        <img src="/media/home-v2/logos/treg.svg" alt="">
        <span class="plot-name">${treg.name}<small>${treg.score.toFixed(1)} · ${money(treg.cost)}</small></span>
        <svg viewBox="0 0 24 24" class="plot-cursor" aria-hidden="true"><path d="M4 2.5V19L8.4 15 11.2 21.3 14 20 11.3 13.9 17.2 13.6Z" fill="white" stroke="#05080b" stroke-linejoin="round"/></svg>
      </div>`;
    const el = (sel) => plane.querySelector(sel);
    const axes = el(".plot-base"),
      trace = el(".plot-trace"),
      guides = el(".plot-guides"),
      tickGroup = el(".plot-ticks");
    const [price, score] = plane.querySelectorAll(".plot-value");
    const mark = el(".plot-mark"),
      cursor = el(".plot-cursor"),
      name = el(".plot-name");
    treg.node = mark;
    for (const p of data) {
      const btn = document.createElement("button");
      btn.className = "plot-vendor";
      if (p === clay) btn.classList.add("clay");
      if (p.flash) btn.classList.add("flash");
      btn.type = "button";
      btn.style.left = p.x + "px";
      btn.style.top = p.y + "px";
      btn.setAttribute(
        "aria-label",
        `${p.name}, quality score ${p.score}, ${money(p.cost)} per correct result`,
      );
      btn.innerHTML = `<span class="plot-name" data-values="${p.score.toFixed(1)} · ${money(p.cost)}">${p.name}</span>`;
      if (p.flash && !small) {
        const label = btn.querySelector(".plot-name");
        label.appendChild(document.createElement("small")).textContent = label.dataset.values;
      }
      btn.onclick = () => btn.focus({ preventScroll: true });
      btn.onkeydown = (e) => {
        if (e.key === "Escape") btn.blur();
      };
      plane.append(btn);
      p.node = btn;
    }

    positionLabels(points, treg, clay, w, left, top, bottom);

    // Project the same point the camera follows through the CSS perspective matrix.
    const perspective = new DOMMatrix();
    perspective.m34 = -1 / (w * (small ? 3.6 : 1.04));
    const [pitch, yaw, roll] = small ? [14, -6, 3] : [24, -18, 7];
    const tickLabels = plane.querySelectorAll(".plot-ticks g text");
    const tickMarks = plane.querySelectorAll(".plot-ticks g path");
    const hint = document.createElement("span");
    hint.className = "plot-hint";
    hint.setAttribute("aria-hidden", "true");
    mark.append(hint);
    const deltaX = treg.x - clay.x,
      deltaY = treg.y - clay.y;
    draw = (ms) => {
      const tween = (begin, end) => ease(clamp((ms - begin) / (end - begin)));
      const axesIn = tween(0, 440),
        appear = tween(650, 930);
      const drag = (a, b) => {
        const t = clamp((ms - a) / (b - a));
        return t < 0.5 ? 4 * t ** 3 : 1 - 4 * (1 - t) ** 3;
      };
      const xProgress = drag(1100, 2060),
        yProgress = drag(2140, 3120);
      const settle = tween(duration - 800, duration),
        angle = 1 - settle,
        focus = tween(750, 1300) * angle;
      const tilt = perspective.rotate(pitch * angle, yaw * angle, roll * angle);
      const px = clay.x + deltaX * xProgress,
        py = clay.y + deltaY * yProgress;
      const target = tilt.transformPoint({ x: px - w / 2, y: py - h / 2 });
      // Leave room for the tilted price axis until the camera moves in.
      const opening = 1 - tween(750, 1300);
      const zoom = 1 + focus * (small ? 0.25 : 0.58) - opening * (small ? 0.05 : 0.14);
      const dx = focus * (0.085 * w - (zoom * target.x) / target.w);
      const dy =
        focus * (0.12 * h - (zoom * target.y) / target.w) - opening * h * (small ? 0.035 : 0.055);
      plane.parentElement.style.setProperty("--defocus", focus);

      plane.style.transform = settle === 1 ? "none" : `translate(${dx}px,${dy}px) scale(${zoom}) ${tilt}`;
      axes.style.strokeDashoffset = 1 - axesIn;
      tickGroup.style.opacity = axesIn;
      ticks.forEach(({ pos, vertical }, i) => {
        const distance = Math.abs((vertical ? py : px) - pos);
        const reached = vertical ? pos >= py && pos <= clay.y : pos >= px && pos <= clay.x;
        tickMarks[i].style.strokeWidth = reached ? "2" : "1";
        tickMarks[i].style.transform = reached ? (vertical ? "scaleX(1.7)" : "scaleY(1.7)") : "";
        tickLabels[i].style.opacity =
          1 - appear * clamp((vertical ? 34 - distance : 65 - distance) / (vertical ? 9 : 15));
      });
      data.forEach((p, i) => {
        const entry = p.flash ? settle : tween(190 + i * 50, 500 + i * 50);
        p.node.style.opacity =
          entry * (1 - 0.52 * focus) * (p === clay ? 1 - appear * (1 - tween(1140, 1480)) : 1);
        p.node.style.scale = 0.7 + 0.3 * entry;
        p.node.style.filter = focus ? `blur(${focus * 1.1}px)` : "";
      });
      trace.setAttribute("d", `M${clay.x} ${bottom}H${px}M${left} ${clay.y}V${py}`);
      guides.setAttribute("d", `M${left} ${py}H${px}V${bottom}`);
      guides.style.opacity = appear;
      mark.style.left = price.style.left = px + "px";
      mark.style.top = score.style.top = py + "px";
      price.style.top = bottom + 18 + "px";
      score.style.left = left * 0.52 + "px";
      mark.style.opacity = price.style.opacity = score.style.opacity = appear;
      const value = clay.cost * (treg.cost / clay.cost) ** xProgress;
      const displayPrice = xProgress === 1 ? money(treg.cost) : "$" + value.toFixed(value < 0.1 ? 4 : 2);
      if (price.textContent !== displayPrice) price.textContent = displayPrice;
      const displayScore = (clay.score + (treg.score - clay.score) * yProgress).toFixed(1);
      if (score.textContent !== displayScore) score.textContent = displayScore;
      const horizontal = ms < 2130;
      const direction = horizontal
        ? deltaX < 0
          ? "← cheaper"
          : "costlier →"
        : deltaY === 0
          ? "same score"
          : "↑ better";
      if (hint.textContent !== direction) hint.textContent = direction;
      hint.style.opacity = tween(990, 1220) * (1 - tween(2920, 3230));
      price.classList.toggle("active", focus > 0.4 && horizontal);
      score.classList.toggle("active", focus > 0.4 && !horizontal);
      name.style.opacity = settle;
      cursor.style.opacity = tween(690, 910) * (1 - tween(3670, 4000));
      cursor.style.transform = `translate(${(1 - tween(690, 1100)) * 100}px,${(1 - tween(690, 1100)) * 55}px)`;
      const text = horizontal
        ? deltaX < 0
          ? "Absurdly cheap."
          : "Higher cost."
        : deltaY === 0
          ? "Same score."
          : "Best quality.";
      if (caption.textContent !== text) caption.textContent = text;
      caption.style.opacity = horizontal
        ? tween(1100, 1350) * (1 - tween(1840, 2090))
        : tween(2160, 2410) * (1 - tween(2940, 3200));
      if (plane.inert !== ms < duration) plane.inert = ms < duration;
    };
    if (visible && !started) play();
    else render(started || reducedMotion.matches ? duration : 0);
  }

  new ResizeObserver(layout).observe(plane);
  // A font swap can change the label widths without resizing the chart.
  document.fonts.addEventListener("loadingdone", () => {
    if (row && !figure.hidden && (!started || performance.now() - start >= duration)) layout();
  });
  new IntersectionObserver(
    ([entry]) => {
      visible = entry.intersectionRatio >= 0.3;
      if (visible && !started && draw) play();
      if (!entry.isIntersecting && draw && started) render(duration);
    },
    { threshold: [0, 0.3] },
  ).observe(figure);
  replay.onclick = play;
  function motionChanged() {
    replay.hidden = reducedMotion.matches;
    if (draw && reducedMotion.matches) render(duration);
  }
  reducedMotion.addEventListener("change", motionChanged);
  motionChanged();
  return (next, title) => {
    row = next;
    figure.querySelector(".plot-task").textContent = title;
    if (!next.competitors.Clay?.cost || !next.best.cost) {
      figure.hidden = true;
      cancelAnimationFrame(frame);
      draw = null;
      return;
    }
    figure.setAttribute(
      "aria-label",
      title + " · Quality score versus price per correct result, logarithmic price scale",
    );
    figure.hidden = false;
    started = false;
    layout();
  };
}
