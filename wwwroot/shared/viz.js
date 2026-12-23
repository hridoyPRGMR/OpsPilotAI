"use strict";
// Shared by the chat page and the boards page: DOM helper, display formatting, charts (inline SVG).
// The model never draws; a chart is chosen by fixed rules from the shape of the result.

function h(tag, attrs, ...kids) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) node.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return node;
}

// Lucide icons, inlined (no CDN). Monochrome: colour comes from the surrounding text.
const ICONS = {
  "corner-down-right": '<polyline points="15 10 20 15 15 20"/><path d="M4 4v7a4 4 0 0 0 4 4h12"/>',
  info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
  code: '<path d="m18 16 4-4-4-4"/><path d="m6 8-4 4 4 4"/><path d="m14.5 4-5 16"/>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" x2="12" y1="15" y2="3"/>',
  bookmark: '<path d="m19 21-7-4-7 4V5a2 2 0 0 1 2-2h10a2 2 0 0 1 2 2v16z"/>',
  "thumbs-up": '<path d="M7 10v12"/><path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z"/>',
  "thumbs-down": '<path d="M17 14V2"/><path d="M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z"/>',
  lock: '<rect width="18" height="11" x="3" y="11" rx="2" ry="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
  "triangle-alert": '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
  "circle-x": '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6"/><path d="m9 9 6 6"/>',
  upload: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" x2="12" y1="3" y2="15"/>',
  "file-spreadsheet": '<path d="M15 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7Z"/><path d="M14 2v4a2 2 0 0 0 2 2h4"/><path d="M8 13h2"/><path d="M14 13h2"/><path d="M8 17h2"/><path d="M14 17h2"/>',
  copy: '<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>',
};
function icon(name) {
  const n = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  n.setAttribute("viewBox", "0 0 24 24"); n.setAttribute("class", "ico"); n.setAttribute("aria-hidden", "true");
  n.innerHTML = ICONS[name]; return n;
}
// Dark tooltip for anything with data-tip (chart marks): replaces the slow native title tooltip.
(function () {
  let tip = null;
  const hide = () => { if (tip) tip.style.display = "none"; };
  document.addEventListener("mouseover", e => {
    const el = e.target.closest && e.target.closest("[data-tip]");
    if (!el) return hide();
    tip ??= document.body.appendChild(h("div", { class: "tip", role: "tooltip" }));
    tip.textContent = el.getAttribute("data-tip"); tip.style.display = "block";
  });
  document.addEventListener("mousemove", e => {
    if (!tip || tip.style.display === "none") return;
    const w = tip.offsetWidth, x = Math.min(e.clientX + 14, innerWidth - w - 8);
    tip.style.left = Math.max(8, x) + "px"; tip.style.top = (e.clientY + 16 + tip.offsetHeight > innerHeight ? e.clientY - tip.offsetHeight - 10 : e.clientY + 16) + "px";
  });
  document.addEventListener("mouseout", e => { if (!e.relatedTarget || !(e.relatedTarget.closest && e.relatedTarget.closest("[data-tip]"))) hide(); });
})();

// ── formatting (display only: CSV and "Copy SQL" keep the raw values) ───────────
const MONEY = /(amount|total|price|revenue|cost|sales|balance|fee|salary|payment|profit|spend|charge|income|expense)/i;
const NOT_MONEY = /(count|qty|quantity|number|^num_|average_?count)/i;
// Numbers that are codes, not quantities: ids, years, status/type enums, zip and phone numbers.
const PLAIN_NUM = /(^|_)id$|[a-z]Id$|(^|_)year$|[a-z]Year$|zip|postal|phone|(^|_)(status|type|kind|code|flag|state)$|[a-z](Status|Type|Kind|Code|Flag|State)$/i;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/, ISO_TIME = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/;
const nfCache = {};
const nf = d => nfCache[d] ??= new Intl.NumberFormat("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });

// `spec` is what the model declared about each column (role: total|rate|id|label|time, unit: money|percent|count|days|none).
// Where it says something, that wins; the name patterns above are only the fallback for columns it did not describe.
function describeColumns(cols, rows, spec = []) {
  const declared = new Map((spec || []).map(c => [String(c.name).toLowerCase(), c]));
  return cols.map(name => {
    const vals = rows.map(r => r[name]).filter(v => v !== null && v !== undefined);
    const d0 = declared.get(name.toLowerCase());
    const info = { name, kind: "text", decimals: 0, plain: d0 ? d0.role === "id" : PLAIN_NUM.test(name),
      percent: d0 ? d0.unit === "percent" : /(percent|pct)/i.test(name), rate: d0 ? d0.role === "rate" : undefined, declared: !!d0 };
    if (!vals.length) return info;
    if (vals.every(v => typeof v === "number" && Number.isFinite(v))) {
      info.kind = "number";
      const money = d0 ? d0.unit === "money" : MONEY.test(name) && !NOT_MONEY.test(name);
      let d = 0;
      for (const v of vals) { const t = String(v); if (!/e/i.test(t) && t.includes(".")) d = Math.max(d, t.split(".")[1].length); }
      info.decimals = Math.min(money ? Math.max(d, 2) : d, 4);
      info.money = money;
    } else if (vals.every(v => typeof v === "string" && ISO_DATE.test(v))) info.kind = "date";
    else if (vals.every(v => typeof v === "string" && ISO_TIME.test(v))) info.kind = "datetime";
    else if (vals.some(v => typeof v === "object")) info.kind = "json";
    return info;
  });
}
function fmt(info, v) {
  if (v === null || v === undefined) return "null";
  if (info.kind === "number" && typeof v === "number")
    return (info.plain ? String(v) : nf(info.decimals).format(v)) + (info.percent ? "%" : "");
  if (info.kind === "datetime" && typeof v === "string") return v.replace("T", " ").slice(0, 16);
  if (typeof v === "object") return JSON.stringify(v);
  return String(v);
}
function cellNode(info, v) { return v === null || v === undefined ? h("span", { class: "null" }, "null") : fmt(info, v); }

// ── charts: fixed rules on the result's shape, drawn as inline SVG; the model never draws ──
const SVGNS = "http://www.w3.org/2000/svg";
function svg(tag, attrs, ...kids) {
  const n = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs || {})) n.setAttribute(k, v);
  for (const kid of kids.flat()) if (kid != null) n.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return n;
}
// Colours come from CSS variables (viz.css) so charts follow the light and dark theme.
const PALETTE = ["var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c5)", "var(--c6)"];
const fillOf = c => `fill:${c}`;
const clip = (t, n) => t.length > n ? t.slice(0, n - 1) + "…" : t;
function niceTicks(lo, hi, count = 4) {
  if (lo === hi) { hi = lo + 1; }
  const raw = (hi - lo) / count, mag = 10 ** Math.floor(Math.log10(raw)), f = raw / mag;
  const step = (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * mag;
  const out = []; for (let t = Math.floor(lo / step) * step; t <= hi + step * 0.5; t += step) out.push(+t.toFixed(10));
  return out;
}
const compact = v => Math.abs(v) >= 1e9 ? (v / 1e9).toFixed(1) + "B" : Math.abs(v) >= 1e6 ? (v / 1e6).toFixed(1) + "M"
  : Math.abs(v) >= 1e4 ? (v / 1e3).toFixed(1) + "k" : nf(Number.isInteger(v) ? 0 : 2).format(v);

// A result can suit several charts: pickCharts returns them best-first, the UI lets the reader switch.
const CHART_NAMES = { bar: "Bars", line: "Line", donut: "Share", stack: "Stacked", group: "Grouped", scatter: "Scatter" };
function pickCharts(infos, rows, hint = "auto") {
  const out = [];
  if (rows.length < 2) return out;
  const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-/i;
  const idLike = i => i.plain || rows.some(r => typeof r[i.name] === "string" && UUID.test(r[i.name]));
  const distinct = i => new Set(rows.map(r => r[i.name])).size;
  const numeric = infos.filter(i => i.kind === "number" && !i.plain);
  // A year, month or quarter stored as a plain number is still a period on a time axis, not an id to hide.
  const PERIOD = /(^|_)(year|month|quarter|week|day|hour)$|[a-z](Year|Month|Quarter|Week|Day|Hour)$/;
  const period = infos.find(i => i.kind === "number" && PERIOD.test(i.name));
  const time = infos.find(i => i.kind === "date" || i.kind === "datetime") || period;
  const texty = infos.filter(i => i !== time && !idLike(i) && (i.kind === "text" || i.kind === "date" || i.kind === "datetime"));
  const label = texty[0], cat = texty.find(i => i !== label && distinct(i) > 1 && distinct(i) <= 6);
  // Ratings, scores and rates are not "how much": prefer real quantities as the measure, and never stack unrelated ones.
  const averageLike = i => i.rate ?? /(rating|score|star|rank|avg|average|mean|rate|ratio|pct|percent|level)/i.test(i.name);
  const measures = numeric.filter(i => !averageLike(i)).length ? numeric.filter(i => !averageLike(i)) : numeric;
  const fewLabels = label && distinct(label) <= 12;
  const wholeOk = i => !averageLike(i) && (i.declared || !/(min|max)/i.test(i.name));
  // several measures only share an axis when their sizes are comparable
  const peak = i => Math.max(...rows.map(r => Math.abs(typeof r[i.name] === "number" ? r[i.name] : 0)), 0);
  const comparable = measures.filter(i => { const p = peak(measures[0]), q = peak(i); return p > 0 && q > 0 && Math.max(p, q) / Math.min(p, q) < 20; }).slice(0, 4);

  if (time && measures.length) {
    const series = texty.find(i => distinct(i) > 1 && distinct(i) <= 6);   // e.g. channel: one line per value
    const line = series ? { type: "line", x: time, ys: [measures[0]], cat: series } : { type: "line", x: time, ys: comparable };
    const bars = !series && distinct(time) <= 15 && comparable.length === 1 ? { type: "bar", label: time, y: measures[0] } : null;
    // two or three periods read as a comparison; more read as a trend
    if (bars && distinct(time) <= 3) out.push(bars, line); else out.push(line, ...(bars ? [bars] : []));
  } else if (label && measures.length) {
    const y = measures[0], vals = rows.map(r => r[y.name]).filter(v => typeof v === "number");
    const parts = !cat && !(comparable.length >= 2 && fewLabels) && vals.length >= 2 && vals.length <= 6 && vals.every(v => v >= 0) && vals.some(v => v > 0) && wholeOk(y);
    if (parts) out.push({ type: "donut", label, y });
    if (cat && fewLabels) out.push({ type: "stack", label, cat, y });
    else if (comparable.length >= 2 && fewLabels) out.push({ type: "group", label, ys: comparable });
    out.push({ type: "bar", label, y });
  } else if (!label && !time && numeric.length >= 2 && rows.length >= 3) out.push({ type: "scatter", x: numeric[0], y: numeric[1] });

  // The question's intent (judged by the model from the question alone) reorders the options; the data decides
  // which ones exist, so a hint can never produce a chart the data does not support.
  if (hint === "share" && label && measures.length && !out.some(c => c.type === "donut")) {
    const vals = rows.map(r => r[measures[0].name]).filter(v => typeof v === "number");
    if (vals.length >= 2 && vals.length <= 8 && vals.every(v => v >= 0) && vals.some(v => v > 0) && wholeOk(measures[0])) out.push({ type: "donut", label, y: measures[0] });
  }
  if (hint === "ranking") out.forEach(c => { if (c.type === "bar") c.sort = "desc"; });
  const prefer = { trend: ["line"], comparison: ["bar", "group", "stack"], share: ["donut"], ranking: ["bar"] }[hint] || [];
  return [...out.filter(c => prefer.includes(c.type)), ...out.filter(c => !prefer.includes(c.type))];
}
function keyLegend(names) {
  return h("div", { class: "legend keys" }, names.map((n, k) => h("div", {}, h("i", { style: `background:${PALETTE[k % 6]}` }), h("span", {}, clip(n, 34)))));
}
function barChart(spec, rows) {
  let items = rows.map(r => ({ label: String(r[spec.label.name] ?? "null"), v: r[spec.y.name] })).filter(i => typeof i.v === "number");
  const total = items.length;
  if (spec.sort === "desc" || (spec.label.kind === "text" && items.length >= 4)) items = items.sort((a, b) => b.v - a.v).slice(0, 15);
  else if (spec.label.kind === "number") items = items.sort((a, b) => Number(a.label) - Number(b.label)).slice(0, 24);
  else if (items.length > 24) items = items.slice(0, 24);
  const lo = Math.min(0, ...items.map(i => i.v)), hi = Math.max(0, ...items.map(i => i.v)) || 1;
  const W = 640, left = 150, right = 70, rowH = 30, H = items.length * rowH + 4, plot = W - left - right;
  const best = Math.max(...items.map(i => i.v)), mark = () => false;
  const x = v => left + ((v - lo) / (hi - lo || 1)) * plot, zero = x(0);
  const node = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `Bar chart of ${spec.y.name} by ${spec.label.name}` },
    items.map((it, k) => {
      const y = k * rowH + 3, x1 = Math.min(zero, x(it.v)), w = Math.max(1, Math.abs(x(it.v) - zero));
      return svg("g", {},
        svg("title", {}, `${it.label}: ${fmt(spec.y, it.v)}`),
        svg("text", { class: "lbl", x: left - 12, y: y + 14, "text-anchor": "end" }, clip(it.label, 22)),
        svg("rect", { x: x1, y: y + 3, width: w, height: 15, rx: 4, style: fillOf(mark(it) ? PALETTE[1] : PALETTE[0]) }),
        svg("text", { class: "val", x: (it.v >= 0 ? x1 + w + 8 : x1 - 8), y: y + 14, "text-anchor": it.v >= 0 ? "start" : "end" }, compact(it.v)));
    }),
    svg("line", { x1: zero, x2: zero, y1: 0, y2: H, class: "base" }));
  return [node, total > items.length ? h("div", { class: "cap" }, `Showing ${items.length} of ${total}.`) : null];
}
// label x category (stacked) or label x several measures (grouped), as horizontal ledger bars
function seriesBars(spec, rows, stacked) {
  const names = stacked ? [...new Set(rows.map(r => String(r[spec.cat.name] ?? "null")))] : spec.ys.map(y => y.name);
  const labels = [...new Set(rows.map(r => String(r[spec.label.name] ?? "null")))];
  const val = (lab, k) => rows.reduce((a, r) => {
    if (String(r[spec.label.name] ?? "null") !== lab) return a;
    const v = stacked ? (String(r[spec.cat.name] ?? "null") === names[k] ? r[spec.y.name] : 0) : r[spec.ys[k].name];
    return a + (typeof v === "number" ? v : 0);
  }, 0);
  let data = labels.map(lab => ({ lab, vs: names.map((_, k) => val(lab, k)) }));
  data.forEach(d => d.total = d.vs.reduce((a, b) => a + b, 0));
  const all = data.length;
  if (data.length > 12) data = data.sort((a, b) => b.total - a.total).slice(0, 12);
  const unit = stacked ? spec.y : spec.ys[0];
  const hi = Math.max(...data.map(d => stacked ? d.total : Math.max(...d.vs)), 1);
  const W = 640, left = 150, right = 70, plot = W - left - right, bh = stacked ? 14 : 9;
  const rowH = stacked ? 32 : names.length * (bh + 2) + 16, H = data.length * rowH + 4, X = v => (Math.max(v, 0) / hi) * plot;
  const node = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `${stacked ? "Stacked" : "Grouped"} bar chart by ${spec.label.name}` },
    data.map((d, i) => {
      const y = i * rowH + 3; let off = left;
      const bars = stacked
        ? d.vs.map((v, k) => { const w = X(v), r = svg("rect", { x: off, y: y + 5, width: Math.max(0, w - (w > 3 ? 1.5 : 0)), height: bh + 4, style: fillOf(PALETTE[k % 6]) }, svg("title", {}, `${d.lab} · ${names[k]}: ${fmt(unit, v)}`)); off += w; return r; })
        : d.vs.map((v, k) => svg("rect", { x: left, y: y + 4 + k * (bh + 2), width: Math.max(1, X(v)), height: bh, rx: 3, style: fillOf(PALETTE[k % 6]) }, svg("title", {}, `${d.lab} · ${names[k]}: ${fmt(unit, v)}`)));
      return svg("g", {}, svg("text", { class: "lbl", x: left - 12, y: y + 17, "text-anchor": "end" }, clip(d.lab, 22)), bars,
        stacked ? svg("text", { class: "val", x: off + 8, y: y + 18 }, compact(d.total)) : null);
    }),
    svg("line", { x1: left, x2: left, y1: 0, y2: H, class: "base" }));
  return [node, keyLegend(names), all > data.length ? h("div", { class: "cap" }, `Showing the top ${data.length} of ${all}.`) : null];
}
// Monotone cubic curve through the points: smooth, but never overshoots the data.
function curvePath(p) {
  const n = p.length;
  if (n < 3) return "M" + p.map(q => q.join(",")).join("L");
  const dx = [], m = [], t = [];
  for (let i = 0; i < n - 1; i++) { dx[i] = p[i + 1][0] - p[i][0] || 1e-6; m[i] = (p[i + 1][1] - p[i][1]) / dx[i]; }
  t[0] = m[0]; t[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i++) t[i] = m[i - 1] * m[i] <= 0 ? 0 : (m[i - 1] + m[i]) / 2;
  for (let i = 0; i < n - 1; i++) {
    if (m[i] === 0) { t[i] = t[i + 1] = 0; continue; }
    const a = t[i] / m[i], b = t[i + 1] / m[i], s = a * a + b * b;
    if (s > 9) { const k = 3 / Math.sqrt(s); t[i] = k * a * m[i]; t[i + 1] = k * b * m[i]; }
  }
  let d = `M${p[0][0]},${p[0][1]}`;
  for (let i = 0; i < n - 1; i++)
    d += `C${p[i][0] + dx[i] / 3},${p[i][1] + t[i] * dx[i] / 3} ${p[i + 1][0] - dx[i] / 3},${p[i + 1][1] - t[i + 1] * dx[i] / 3} ${p[i + 1][0]},${p[i + 1][1]}`;
  return d;
}
const DAY = 864e5;
const toMs = t => Date.parse(t.replace(" ", "T") + (/[zZ]|[+-]\d\d:?\d\d$/.test(t) ? "" : "Z"));
let gradientSeq = 0;
function lineChart(spec, rows) {
  const keyOf = r => String(r[spec.x.name]);
  const names = spec.cat ? [...new Set(rows.map(r => String(r[spec.cat.name] ?? "null")))] : spec.ys.map(y => y.name);
  const ts = [...new Set(rows.map(keyOf))].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
  if (ts.length < 2) throw new Error("too few points");
  const ser = names.map((n, k) => {
    const m = new Map();
    for (const r of rows) {
      const v = spec.cat ? (String(r[spec.cat.name] ?? "null") === n ? r[spec.ys[0].name] : undefined) : r[spec.ys[k].name];
      if (typeof v === "number") m.set(keyOf(r), (m.get(keyOf(r)) || 0) + v);
    }
    return { n, pts: ts.map((t, i) => m.has(t) ? { i, t, v: m.get(t) } : null).filter(Boolean) };
  }).filter(s => s.pts.length);
  const unit = spec.ys[0], single = ser.length === 1;
  const W = 640, H = 260, L = 52, R = 18, T = 18, B = 32;
  const vals = ser.flatMap(s => s.pts.map(p => p.v)), lo = Math.min(0, ...vals), hi = Math.max(...vals);
  const ticks = niceTicks(lo, hi), yMax = ticks[ticks.length - 1], yMin = ticks[0];

  // Real dates sit where they belong on a time scale (a gap of a week looks like a week); other axes are evenly spaced.
  const isTime = (spec.x.kind === "date" || spec.x.kind === "datetime") && ts.every(t => Number.isFinite(toMs(t)));
  const ms = isTime ? ts.map(toMs) : null, t0 = isTime ? ms[0] : 0, t1 = isTime ? ms[ms.length - 1] : 1;
  const pos = i => isTime ? (ms[i] - t0) / (t1 - t0 || 1) : i / (ts.length - 1);
  const X = i => L + pos(i) * (W - L - R), Y = v => T + (1 - (v - yMin) / (yMax - yMin || 1)) * (H - T - B);
  const hasClock = isTime && spec.x.kind === "datetime" && ts.some(t => !/[T ]00:00(:00)?(\.0+)?$/.test(t));
  const span = isTime ? (t1 - t0) / DAY : 0;
  const dtf = o => new Intl.DateTimeFormat("en-GB", { timeZone: "UTC", ...o });
  const axisFmt = isTime ? (span < 2 && hasClock ? dtf({ hour: "2-digit", minute: "2-digit" }) : span <= 100 ? dtf({ day: "numeric", month: "short" }) : span <= 900 ? dtf({ month: "short", year: "numeric" }) : dtf({ year: "numeric" })) : null;
  const axisLabel = i => isTime ? axisFmt.format(ms[i]) : ts[i];
  const tipLabel = i => isTime ? dtf(hasClock ? { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" } : { day: "numeric", month: "short", year: "numeric" }).format(ms[i]) : ts[i];
  // up to five labels spread evenly along the axis (at exact time positions for dates); a label equal to its neighbour is dropped
  const want = Math.min(5, ts.length);
  const xticks = [];
  for (let k = 0; k < want; k++) {
    const f = k / (want - 1), i = Math.round(f * (ts.length - 1));
    const label = isTime ? axisFmt.format(t0 + f * (t1 - t0)) : ts[i];
    if (xticks.length && xticks[xticks.length - 1].label === label) continue;
    xticks.push({ x: L + (isTime ? f : i / (ts.length - 1)) * (W - L - R), label });
  }
  const gid = "g" + (++gradientSeq), base = Y(Math.max(yMin, 0));
  const showDots = ts.length <= 31;
  const node = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `Line chart of ${unit.name} over ${spec.x.name}` },
    svg("defs", {}, svg("linearGradient", { id: gid, x1: 0, y1: 0, x2: 0, y2: 1 },
      svg("stop", { offset: "0%", style: "stop-color:var(--c1)", "stop-opacity": .22 }), svg("stop", { offset: "100%", style: "stop-color:var(--c1)", "stop-opacity": 0 }))),
    ticks.map(t => svg("g", { class: "axis" }, svg("line", { x1: L, x2: W - R, y1: Y(t), y2: Y(t), class: "grid" }), svg("text", { x: L - 8, y: Y(t) + 4, "text-anchor": "end" }, compact(t)))),
    xticks.map((tk, k) => svg("g", { class: "axis" }, svg("text", { x: tk.x, y: H - 8, "text-anchor": k === 0 ? "start" : k === xticks.length - 1 ? "end" : "middle" }, tk.label))),
    svg("line", { x1: L, x2: W - R, y1: base, y2: base, class: "base" }),
    ser.map((s, k) => {
      const c = single ? PALETTE[0] : PALETTE[k % 6], last = s.pts[s.pts.length - 1], pts = s.pts.map(p => [X(p.i), Y(p.v)]);
      // Break the line where the data has a long hole, instead of inventing values across it.
      const gaps = pts.slice(1).map((q, j) => q[0] - pts[j][0]).sort((u, v) => u - v), typical = gaps[Math.floor(gaps.length / 2)] || 1;
      const runs = [[pts[0]]]; for (let j = 1; j < pts.length; j++) { if (pts[j][0] - pts[j - 1][0] > Math.max(typical * 6, 1) && isTime) runs.push([]); runs[runs.length - 1].push(pts[j]); }
      return svg("g", {},
        single ? runs.filter(r => r.length > 1).map(r => svg("path", { d: `${curvePath(r)}L${r[r.length - 1][0]},${base}L${r[0][0]},${base}Z`, style: `fill:url(#${gid})` })) : null,
        runs.map(r => r.length > 1 ? svg("path", { d: curvePath(r), fill: "none", style: `stroke:${c}`, "stroke-width": 2.2, "stroke-linecap": "round", "stroke-linejoin": "round" }) : svg("circle", { cx: r[0][0], cy: r[0][1], r: 3, style: fillOf(c) })),
        showDots ? s.pts.map(p => svg("circle", { cx: X(p.i), cy: Y(p.v), r: p === last && single ? 4.5 : 2.8, style: fillOf(c) })) : svg("circle", { cx: X(last.i), cy: Y(last.v), r: 4, style: fillOf(c) }),
        // invisible, generous hover targets carry the tooltip
        ts.length <= 400 ? s.pts.map(p => svg("circle", { class: "hit", cx: X(p.i), cy: Y(p.v), r: 9, style: "fill:transparent" }, svg("title", {}, `${single ? "" : s.n + " · "}${tipLabel(p.i)}: ${fmt(unit, p.v)}`))) : null,
        single ? svg("text", { class: "val", x: X(last.i) - 8, y: Y(last.v) - 10, "text-anchor": "end" }, compact(last.v)) : null);
    }));
  return [node, single ? null : keyLegend(ser.map(s => s.n))];
}
function donutChart(spec, rows) {
  const items = rows.map(r => ({ label: String(r[spec.label.name] ?? "null"), v: r[spec.y.name] })).filter(i => typeof i.v === "number" && i.v > 0);
  const total = items.reduce((a, i) => a + i.v, 0);
  const node = h("div", { class: "sharebar", role: "img", "aria-label": `Share of ${spec.y.name} by ${spec.label.name}` },
    items.map((it, k) => h("i", { style: `flex:${it.v};background:${PALETTE[k % 6]}`, "data-tip": `${it.label}: ${fmt(spec.y, it.v)} (${Math.round(it.v / total * 100)}%)` })));
  const legend = h("div", { class: "legend" }, items.map((it, k) => h("div", {},
    h("i", { style: `background:${PALETTE[k % 6]}` }), h("span", {}, clip(it.label, 34)), h("span", { class: "n" }, fmt(spec.y, it.v)), h("span", { class: "p" }, Math.round(it.v / total * 100) + "%"))));
  return [node, legend];
}
function scatterChart(spec, rows) {
  const pts = rows.map(r => ({ x: r[spec.x.name], y: r[spec.y.name] })).filter(p => typeof p.x === "number" && typeof p.y === "number");
  if (pts.length < 3) throw new Error("too few points");
  const W = 640, H = 260, L = 58, R = 14, T = 12, B = 34;
  const tx = niceTicks(Math.min(...pts.map(p => p.x)), Math.max(...pts.map(p => p.x))), ty = niceTicks(Math.min(...pts.map(p => p.y)), Math.max(...pts.map(p => p.y)));
  const X = v => L + (v - tx[0]) / (tx[tx.length - 1] - tx[0] || 1) * (W - L - R), Y = v => T + (1 - (v - ty[0]) / (ty[ty.length - 1] - ty[0] || 1)) * (H - T - B);
  return svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `Scatter plot of ${spec.y.name} against ${spec.x.name}` },
    ty.map(t => svg("g", { class: "axis" }, svg("line", { x1: L, x2: W - R, y1: Y(t), y2: Y(t), class: "grid" }), svg("text", { x: L - 6, y: Y(t) + 4, "text-anchor": "end" }, compact(t)))),
    tx.map(t => svg("g", { class: "axis" }, svg("text", { x: X(t), y: H - 16, "text-anchor": "middle" }, compact(t)))),
    svg("text", { class: "val", x: (L + W - R) / 2, y: H - 1, "text-anchor": "middle" }, `${spec.x.name} →  (vertical: ${spec.y.name})`),
    pts.map(p => svg("circle", { cx: X(p.x), cy: Y(p.y), r: 3.5, style: fillOf(PALETTE[0]), "fill-opacity": .62 }, svg("title", {}, `${fmt(spec.x, p.x)}, ${fmt(spec.y, p.y)}`))));
}
function buildChart(spec, rows) {
  const draw = { bar: barChart, line: lineChart, donut: donutChart, scatter: scatterChart,
    stack: (sp, r) => seriesBars(sp, r, true), group: (sp, r) => seriesBars(sp, r, false) }[spec.type];
  const nice = n => n.replace(/([a-z])([A-Z])/g, "$1 $2").replace(/_/g, " ").toLowerCase();
  const title = { line: () => `${nice(spec.cat ? spec.ys[0].name : spec.ys.map(y => y.name).join(", "))} over ${nice(spec.x.name)}${spec.cat ? `, by ${nice(spec.cat.name)}` : ""}`,
    bar: () => `${nice(spec.y.name)} by ${nice(spec.label.name)}`, donut: () => `${nice(spec.y.name)} by ${nice(spec.label.name)}`,
    stack: () => `${nice(spec.y.name)} by ${nice(spec.label.name)} and ${nice(spec.cat.name)}`, group: () => `${spec.ys.map(y => nice(y.name)).join(", ")} by ${nice(spec.label.name)}`,
    scatter: () => `${nice(spec.y.name)} against ${nice(spec.x.name)}` }[spec.type]();
  const box = h("div", { class: "card chart" }, h("div", { class: "ctitle" }, title), draw(spec, rows));
  box.querySelectorAll("title").forEach(t => { t.parentNode.setAttribute("data-tip", t.textContent); t.remove(); });
  return box;
}

// KPI strip, chart(s) with a switcher (every sensible chart for the shape, plus the table), or a table.
function renderResultView(res, opts = {}) {
  const meta = opts.meta ? h("span", { class: "qmeta" }, opts.meta) : null;
  const rows = res.results || [], cols = rows.length ? Object.keys(rows[0]) : [];
  const infos = describeColumns(cols, rows, res.columns);
  const table = () => h("div", { class: "card tablewrap" }, h("table", {},
    h("thead", {}, h("tr", {}, infos.map(i => h("th", { class: i.kind === "number" ? "num" : "" }, i.name)))),
    h("tbody", {}, rows.map(r => h("tr", {}, infos.map(i => h("td", { class: i.kind === "number" ? "num" : "", title: typeof r[i.name] === "string" ? r[i.name] : "" }, cellNode(i, r[i.name]))))))));
  const withMeta = nodes => meta ? [h("div", { class: "viewbar" }, meta), ...nodes] : nodes;
  if (!rows.length) return withMeta([h("div", { class: "card big" }, h("div", { class: "k" }, "No rows matched."))]);
  if (rows.length === 1 && cols.length <= 4 && infos.some(i => i.kind === "number"))
    return withMeta([h("div", { class: "card big strip" }, infos.map(i => h("div", {}, h("div", { class: "v" + (i.kind === "number" ? "" : " txt") }, fmt(i, rows[0][i.name])), h("div", { class: "k" }, i.name))))]);
  let charts = [];
  try { charts = pickCharts(infos, rows, res.presentation || "auto").map(spec => ({ spec, node: buildChart(spec, rows) })); } catch { charts = []; }   // any mismatch: just the table
  const tbl = table();
  // A cut-off result is only a part: say so under the chart, whose own "top N" is the top of that part.
  const partial = res.truncated ? h("div", { class: "cap warn" }, `Covers only the first ${rows.length.toLocaleString()}${res.totalRows ? " of " + Number(res.totalRows).toLocaleString() : ""} rows${res.ordered ? " (the top of the ordering)" : ", in the order the database returned them"}. Add a filter or narrow the question to see the rest.`) : null;
  if (!charts.length) return withMeta([tbl]);
  const views = [...charts.map(c => ({ name: CHART_NAMES[c.spec.type], node: c.node })), { name: "Table", node: tbl }];
  // A chart the data supports always comes first: a model's "table" guess must never hide it (the Table button is one click away).
  const holder = h("div", {}, views[0].node);
  const buttons = views.map((v, k) => h("button", { type: "button", "aria-pressed": String(k === 0) }, v.name));
  buttons.forEach((b, k) => b.addEventListener("click", () => { holder.replaceChildren(views[k].node); buttons.forEach((o, j) => o.setAttribute("aria-pressed", String(j === k))); }));
  return [h("div", { class: "viewbar" }, h("div", { class: "seg", role: "group", "aria-label": "View" }, buttons), meta), holder, partial].filter(Boolean);
}

// Findings of a database health analysis: what is wrong, why it matters, and the statement that would fix it.
function renderFindings(findings) {
  const LABEL = { high: "High", medium: "Medium", low: "Low", info: "Note" };
  const count = k => findings.filter(f => f.severity === k).length;
  const chips = ["high", "medium", "low"].filter(count).map(k => h("span", { class: `sev ${k}` }, `${count(k)} ${LABEL[k].toLowerCase()}`));
  return h("div", { class: "findings" },
    chips.length ? h("div", { class: "fchips" }, chips) : null,
    findings.map(f => {
      const fix = f.suggestion && /^(CREATE|DROP|VACUUM|ALTER)/i.test(f.suggestion) ? f.suggestion : null;
      const copy = fix ? h("button", { class: "quiet", type: "button", onclick: async e => { await navigator.clipboard?.writeText(fix); e.currentTarget.textContent = "Copied"; } }, "Copy") : null;
      return h("div", { class: `finding ${f.severity}` },
        h("span", { class: "dot", title: LABEL[f.severity] || f.severity }),
        h("div", {}, h("div", { class: "ft" }, f.title), h("div", { class: "fd" }, f.detail),
          fix ? h("div", { class: "fix" }, h("code", {}, fix), copy) : f.suggestion ? h("div", { class: "fd tip2" }, f.suggestion) : null));
    }));
}

function downloadCsv(cols, rows) {
  // A leading = + - @ makes spreadsheets treat a cell as a formula: neutralise it.
  const esc = v => { let s = v == null ? "" : typeof v === "object" ? JSON.stringify(v) : String(v);
    if (/^[=+\-@\t\r]/.test(s) && Number.isNaN(Number(s))) s = "'" + s;
    return /[",\n\r]/.test(s) ? `"${s.replaceAll('"', '""')}"` : s; };
  const csv = [cols.map(esc).join(","), ...rows.map(r => cols.map(c => esc(r[c])).join(","))].join("\r\n");
  const a = h("a", { href: URL.createObjectURL(new Blob(["\ufeff" + csv], { type: "text/csv" })), download: "result.csv" });
  document.body.append(a); a.click(); a.remove(); URL.revokeObjectURL(a.href);
}

