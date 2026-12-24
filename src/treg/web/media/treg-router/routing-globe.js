"use strict";

// The launch film's Fibonacci mesh and travelling camera, projected at the
// viewport's actual size so every scroll position has a frame in either direction.
function createRoutingGlobe(stage, marks, nearby) {
  const canvas = stage.querySelector("canvas");
  const ctx = canvas.getContext("2d");
  const clamp = (x) => Math.max(0, Math.min(1, x));
  const mix = (a, b, t) => a + (b - a) * t;
  const smooth = (t) => t * t * (3 - 2 * t);
  const radius = 430;
  const count = 420;
  const points = Array.from({ length: count }, (_, i) => {
    const y = 1 - 2 * (i + .5) / count;
    const theta = i * Math.PI * (3 - Math.sqrt(5));
    const d = radius + 10 * Math.sin(137 * i);
    const r = Math.sqrt(1 - y * y) * d;
    return { x: r * Math.cos(theta), y: y * d, z: r * Math.sin(theta) };
  });
  const edges = [];
  // Fibonacci neighbours on the middle latitudes, with shorter steps at the poles.
  points.forEach((a, i) => {
    for (const stride of [1, 2, 3, 5, 8, 13, 21, 34]) {
      const b = points[i + stride];
      if (b && Math.hypot(a.x - b.x, a.y - b.y, a.z - b.z) < 97) edges.push([i, i + stride]);
    }
  });
  const path = [214, 235, 256, 290, 311, 298, 264, 230, 196, 183].slice(0, marks.length);
  const neighbours = new Set();
  for (const [i, j] of edges) {
    if (path.includes(i) && !path.includes(j)) neighbours.add(j);
    if (path.includes(j) && !path.includes(i)) neighbours.add(i);
  }
  const satellites = [...neighbours].slice(0, nearby.length).map((id, i) => {
    const logo = nearby[i].cloneNode();
    logo.style.removeProperty("left");
    logo.style.removeProperty("top");
    stage.append(logo);
    return { id, logo };
  });
  const tiles = marks.slice(-path.length).map((logo) => {
    const tile = document.createElement("div");
    tile.append(logo.cloneNode());
    stage.append(tile);
    return tile;
  });

  function along(t) {
    const u = clamp(t) * (path.length - 1);
    const i = Math.floor(u);
    const a = points[path[i]];
    const b = points[path[i + 1]] || a;
    const k = mix(u - i, smooth(u - i), .66);
    return { x: mix(a.x, b.x, k), y: mix(a.y, b.y, k), z: mix(a.z, b.z, k), u: i + k };
  }

  function camera(t) {
    // Smooth the target through turns, looking along the surface as we descend.
    const a = along(t - .075), b = along(t), c = along(t + .075);
    const z = (a.z + 2 * b.z + c.z) / 4;
    const yaw = Math.atan2(a.x + 2 * b.x + c.x, 4 * z) + Math.PI;
    const pitch = Math.atan2(a.y + 2 * b.y + c.y, 4 * z * Math.cos(yaw) +
      (a.x + 2 * b.x + c.x) * Math.sin(yaw)) + Math.PI;
    const cy = Math.cos(yaw), sy = Math.sin(yaw), cp = Math.cos(pitch), sp = Math.sin(pitch);
    function rotate(p) {
      const z = p.x * sy + p.z * cy;
      return { x: p.x * cy - p.z * sy, y: p.y * cp - z * sp, z: p.y * sp + z * cp };
    }
    const zoom = smooth(clamp(t * 5));
    const prev = rotate(along(t - .13)), next = rotate(along(t + .13));
    const roll = -Math.atan2(next.x - prev.x, prev.y - next.y) * zoom;
    const cr = Math.cos(roll), sr = Math.sin(roll);
    const tilt = zoom * .71;
    const dist = mix(1500, 435, zoom);
    const scale = mix(.96, 3.45, zoom);
    return points.map((point) => {
      const p = rotate(point);
      const x = p.x * cr - p.y * sr, y = p.x * sr + p.y * cr, depth = p.z + radius;
      const k = dist / (dist + depth * Math.cos(tilt) - y * Math.sin(tilt));
      return { x: x * k * scale, y: (y * Math.cos(tilt) + depth * Math.sin(tilt)) * k * scale,
        size: k * scale, alpha: 1 - .84 * clamp(depth / (2 * radius)) };
    });
  }

  // The logo handoff holds the camera still. Reuse its canvas and projections
  // until the camera moves or the viewport changes.
  let lastT, lastW, lastH, lastRatio;
  return (travel) => {
    const w = stage.clientWidth, h = stage.clientHeight;
    const ratio = Math.min(devicePixelRatio, 2);
    const k = h / 745;
    if (!ctx || !w || !h) return;
    const t = clamp(travel * 1.075);
    if (t === lastT && w === lastW && h === lastH && ratio === lastRatio) return;
    lastT = t;
    lastW = w;
    lastH = h;
    lastRatio = ratio;
    if (canvas.width !== Math.round(w * ratio) || canvas.height !== Math.round(h * ratio)) {
      canvas.width = Math.round(w * ratio);
      canvas.height = Math.round(h * ratio);
    }
    ctx.setTransform(k * ratio, 0, 0, k * ratio, w * ratio / 2, h * ratio / 2);
    ctx.clearRect(-w / k, -h / k, 2 * w / k, 2 * h / k);
    // Cull offscreen geometry after projection, preserving edges across the viewport.
    const xLimit = w / (2 * k) + 12, yLimit = h / (2 * k) + 12;
    const projection = camera(t);
    const u = along(t).u;
    function line(a, b, width) {
      ctx.lineWidth = width;
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.stroke();
    }
    ctx.strokeStyle = "#c7daf4";
    for (const [i, j] of edges) {
      const a = projection[i], b = projection[j];
      if ((a.x > xLimit && b.x > xLimit) || (a.x < -xLimit && b.x < -xLimit) ||
          (a.y > yLimit && b.y > yLimit) || (a.y < -yLimit && b.y < -yLimit)) continue;
      ctx.globalAlpha = a.alpha * .38;
      line(a, b, Math.max(1, .7 * Math.min(a.size, b.size)));
    }
    ctx.fillStyle = "#dce8ff";
    projection.forEach((p, i) => {
      if (Math.abs(p.x) > xLimit || Math.abs(p.y) > yLimit) return;
      ctx.globalAlpha = p.alpha * .8;
      ctx.beginPath();
      ctx.arc(p.x, p.y, Math.min(10, p.size * (i % 7 ? 2.5 : 4)), 0, 2 * Math.PI);
      ctx.fill();
    });
    ctx.globalAlpha = 1;
    ctx.strokeStyle = "#9bcaff";
    for (const { id, logo } of satellites) {
      const p = projection[id];
      const size = Math.min(1.25, .45 + .22 * p.size);
      logo.style.transform = `translate(${p.x * k}px, ${p.y * k}px) scale(${size})`;
      let visibility = .61 * p.alpha;
      for (const stop of path) {
        const other = projection[stop];
        const gap = Math.hypot(other.x - p.x, other.y - p.y) * k;
        visibility *= clamp((gap - 65 * k - 10) / 18);
      }
      logo.style.opacity = visibility;
    }
    tiles.forEach((tile, i) => {
      const p = projection[path[i]];
      const lit = smooth(clamp(1 - Math.abs(i - u) * 1.8));
      const size = mix(39, 102, smooth(clamp(t * 5))) + 36 * lit;
      tile.style.setProperty("--lit", lit);
      tile.style.transform = `translate(${p.x * k}px, ${p.y * k}px) scale(${size * k / 60})`;
      if (i >= u) return;
      const q = projection[path[i + 1]];
      const x = mix(p.x, q.x, clamp(u - i)), y = mix(p.y, q.y, clamp(u - i));
      line(p, { x, y }, 5);
      if (u < i + 1) {
        ctx.shadowColor = "#86bcff";
        ctx.shadowBlur = 18 * ratio;
        ctx.fillStyle = "white";
        ctx.beginPath();
        ctx.arc(x, y, 11, 0, 2 * Math.PI);
        ctx.fill();
        ctx.shadowBlur = 0;
      }
    });
  };
}
