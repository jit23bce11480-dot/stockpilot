"use strict";
// Tiny dependency-free SVG charts: single-series line, vertical bar and horizontal bar,
// each with a hover tooltip. Markup: <div class="chart" data-chart="line|bar|hbar"
// data-format="money|int" data-points='[{"label":..,"value":..}]'>
(function () {
  const NS = "http://www.w3.org/2000/svg";
  const fmt = {
    money: (v) => "$" + Number(v).toLocaleString(undefined, { maximumFractionDigits: v >= 1000 ? 0 : 2 }),
    moneyShort: (v) => v >= 1e6 ? `$${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `$${(v / 1e3).toFixed(v >= 1e4 ? 0 : 1)}k` : `$${Math.round(v)}`,
    int: (v) => Number(v).toLocaleString(),
  };
  const el = (tag, attrs, parent) => {
    const n = document.createElementNS(NS, tag);
    for (const k in attrs) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  };
  function niceMax(v) {
    if (v <= 0) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v)));
    return [1, 2, 2.5, 5, 10].map((m) => m * p).find((m) => m >= v);
  }
  // A bar whose data end has 4px rounded corners and whose baseline end is square.
  function barPath(x, y, w, h, horizontal) {
    const r = Math.min(4, horizontal ? h / 2 : w / 2, horizontal ? w : h);
    if (horizontal) return `M${x},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h - r}Q${x + w},${y + h} ${x + w - r},${y + h}H${x}Z`;
    return `M${x},${y + h}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${y + h}Z`;
  }
  function tooltip(box) {
    const t = document.createElement("div");
    t.className = "tip"; t.hidden = true; box.appendChild(t);
    return {
      show(x, y, label, value) { t.innerHTML = ""; const b = document.createElement("b"); b.textContent = value; t.append(b, label); t.style.left = x + "px"; t.style.top = y + "px"; t.hidden = false; },
      hide() { t.hidden = true; },
    };
  }

  function render(box) {
    const pts = JSON.parse(box.dataset.points || "[]");
    const kind = box.dataset.chart;
    const f = fmt[box.dataset.format] || fmt.int;
    const short = box.dataset.format === "money" ? fmt.moneyShort : fmt.int;
    box.querySelectorAll("svg,.tip").forEach((n) => n.remove());
    if (!pts.length) { box.textContent = "No data yet."; return; }
    const W = Math.max(260, box.clientWidth || 600);
    const tip = tooltip(box);

    if (kind === "hbar") {
      const rowH = 30, gap = 2, labelW = Math.min(130, W * 0.35), valW = 64;
      const H = pts.length * rowH;
      const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img" }, box);
      const max = Math.max(...pts.map((p) => p.value)) || 1;
      const span = W - labelW - valW;
      pts.forEach((p, i) => {
        const y = i * rowH + 6, h = rowH - 12 - gap;
        el("text", { x: 0, y: y + h / 2 + 4, class: "axis-text" }, svg).textContent = p.label;
        const w = Math.max(2, (p.value / max) * span);
        const bar = el("path", { d: barPath(labelW, y, w, h, true), class: "bar" }, svg);
        el("text", { x: labelW + w + 6, y: y + h / 2 + 4, class: "val" }, svg).textContent = short(p.value);
        const hit = el("rect", { x: 0, y: i * rowH, width: W, height: rowH, fill: "transparent" }, svg);
        hit.addEventListener("mouseenter", () => { bar.classList.add("hover"); tip.show(((labelW + w / 2) / W) * box.clientWidth, (y / H) * box.clientHeight, p.label, f(p.value)); });
        hit.addEventListener("mouseleave", () => { bar.classList.remove("hover"); tip.hide(); });
      });
      return;
    }

    const H = Math.round(Math.min(260, Math.max(170, W * 0.36)));
    const padL = 48, padR = 8, padT = 10, padB = 24;
    const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img" }, box);
    const max = niceMax(Math.max(...pts.map((p) => p.value)));
    const iw = W - padL - padR, ih = H - padT - padB;
    const yOf = (v) => padT + ih - (v / max) * ih;
    for (let k = 0; k <= 4; k++) {
      const v = (max / 4) * k, y = yOf(v);
      el("line", { x1: padL, x2: W - padR, y1: y, y2: y, class: "grid-line" }, svg);
      el("text", { x: padL - 8, y: y + 4, class: "axis-text", "text-anchor": "end" }, svg).textContent = short(v);
    }
    const step = iw / pts.length;
    const every = Math.ceil(pts.length / Math.max(2, Math.floor(iw / 70)));
    pts.forEach((p, i) => {
      // regular ticks, plus the last point; drop a regular tick that would crowd the last one
      if ((i % every === 0 && pts.length - 1 - i >= every / 2) || i === pts.length - 1) {
        el("text", { x: padL + step * i + step / 2, y: H - 6, class: "axis-text", "text-anchor": "middle" }, svg).textContent = p.label;
      }
    });

    if (kind === "bar") {
      const bw = Math.max(2, step - 2);  // 2px gap between bars
      const bars = pts.map((p, i) => el("path", { d: barPath(padL + step * i + 1, yOf(p.value), bw, Math.max(0, padT + ih - yOf(p.value)), false), class: "bar" }, svg));
      pts.forEach((p, i) => {
        const hit = el("rect", { x: padL + step * i, y: padT, width: step, height: ih, fill: "transparent" }, svg);
        hit.addEventListener("mouseenter", () => { bars[i].classList.add("hover"); tip.show(((padL + step * i + step / 2) / W) * box.clientWidth, (yOf(p.value) / H) * box.clientHeight, p.label, f(p.value)); });
        hit.addEventListener("mouseleave", () => { bars[i].classList.remove("hover"); tip.hide(); });
      });
      return;
    }

    // line
    const xs = pts.map((_, i) => padL + step * i + step / 2);
    const d = pts.map((p, i) => `${i ? "L" : "M"}${xs[i]},${yOf(p.value)}`).join("");
    el("path", { d: `${d}L${xs[xs.length - 1]},${padT + ih}L${xs[0]},${padT + ih}Z`, class: "area" }, svg);
    el("path", { d, class: "line" }, svg);
    const cross = el("line", { y1: padT, y2: padT + ih, class: "cross", visibility: "hidden" }, svg);
    const dot = el("circle", { r: 4.5, class: "dot", visibility: "hidden" }, svg);
    const hit = el("rect", { x: padL, y: padT, width: iw, height: ih, fill: "transparent" }, svg);
    const move = (evt) => {
      const r = svg.getBoundingClientRect();
      const x = ((evt.clientX - r.left) / r.width) * W;
      const i = Math.max(0, Math.min(pts.length - 1, Math.floor((x - padL) / step)));
      cross.setAttribute("x1", xs[i]); cross.setAttribute("x2", xs[i]); cross.setAttribute("visibility", "visible");
      dot.setAttribute("cx", xs[i]); dot.setAttribute("cy", yOf(pts[i].value)); dot.setAttribute("visibility", "visible");
      tip.show((xs[i] / W) * box.clientWidth, (yOf(pts[i].value) / H) * box.clientHeight - 6, pts[i].label, f(pts[i].value));
    };
    hit.addEventListener("pointermove", move);
    hit.addEventListener("pointerleave", () => { cross.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); tip.hide(); });
  }

  const boxes = () => document.querySelectorAll(".chart[data-chart]");
  const all = () => boxes().forEach(render);
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", all); else all();
  let t;
  window.addEventListener("resize", () => { clearTimeout(t); t = setTimeout(all, 120); });
})();
