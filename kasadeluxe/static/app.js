"use strict";
const $ = (id) => document.getElementById(id);
const DAYS = ["S", "M", "T", "W", "T", "F", "S"];
const RANGES = [[0.25, "15m"], [1, "1h"], [6, "6h"], [24, "24h"], [168, "7d"], [720, "30d"]];
const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch {} },
};

const devices = new Map(); // id -> summary
let plugSettings = null; // the open plug's settings and when they were read: { s, at }
let view = null, devId = null, currency = "$", prices = null, overview = null, hist = null;
let hours = +store.get("kasaHours") || 1, oHours = +store.get("kasaOverviewHours") || 1;
let es = null, loginRequired = false;

// ------------------------------------------------------------------ helpers
function toast(msg, bad) {
  const t = $("toast"); t.textContent = msg; t.style.background = bad ? "var(--bad)" : ""; t.classList.add("show");
  clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove("show"), bad ? 6000 : 3000);
}

class Cancelled extends Error {}
/** Ask before cutting power to a plug marked "ask before turning off". Resolves to true only on an explicit yes. */
function confirmOff(path, message) {
  const id = decodeURIComponent(path.split("/")[3]), now = /\/(power|toggle)$/.test(path), dlg = $("dConfirm");
  if (dlg.open) return Promise.resolve(false);
  $("kName").textContent = devices.get(id)?.name || id; $("kMsg").textContent = message;
  $("kYes").textContent = now ? "Turn off" : "Continue"; dlg.querySelector("h2").firstChild.data = now ? "Turn off " : "Allow power to be cut to ";
  return new Promise((done) => {
    dlg.returnValue = "";
    $("kYes").onclick = () => dlg.close("yes"); $("kNo").onclick = () => dlg.close();
    dlg.onclose = () => done(dlg.returnValue === "yes"); // Escape counts as no
    dlg.showModal();
  });
}

async function api(path, opts = {}) {
  const r = await fetch(path, {
    ...opts, headers: opts.body ? { "Content-Type": "application/json" } : {}, body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (!r.ok) {
    const j = await r.json().catch(() => ({}));
    if (r.status === 401 && j.detail === "login required") showLogin();
    const d = j.detail;
    if (r.status === 409 && d?.code === "confirm_off") {
      if (!await confirmOff(path, d.message)) throw new Cancelled();
      return api(path + (path.includes("?") ? "&" : "?") + "confirm=true", opts);
    }
    throw new Error(typeof d === "string" ? d : Array.isArray(d) ? d.map((e) => e.msg).join("; ") : r.statusText);
  }
  return r.json();
}
const devPath = (id, p = "") => `/api/devices/${encodeURIComponent(id)}${p}`;
const dev = (p) => devPath(devId, p);
async function act(fn, ok) { try { await fn(); if (ok) toast(ok); } catch (e) { if (!(e instanceof Cancelled)) toast(e.message, true); } setTimeout(refreshPlug, 400); }

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (v, d = 1) => v == null ? "–" : Number(v).toFixed(d);
const fmtW = (v) => fmt(v, v != null && v > 0 && v < 10 ? 2 : 1);
const fmtWh = (wh) => wh == null ? "–" : wh >= 1000 ? (wh / 1000).toFixed(2) + " kWh" : Math.round(wh) + " Wh";
const fmtMin = (m) => m == null ? "–" : m >= 60 ? `${Math.floor(m / 60)}h ${m % 60}m` : `${m}m`;
const money = (v) => v == null ? "–" : currency + v.toFixed(2);
const cost = (o) => !o ? "–" : o.cost == null ? (o.cost_complete ? money(0) : "no price") : money(o.cost) + (o.cost_complete ? "" : "*");
const rateText = (r) => r == null ? "not set" : `${currency}${+r.toFixed(4)}`;
const hhmm = (m) => `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;
const tstr = (ts, long) => new Date(ts * 1000).toLocaleString([], long ? { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" } : { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
const isEditing = (id) => $(id).contains(document.activeElement);
/** Hours and minutes dropdowns inside `root`, up to 24 h. get() and set() work in minutes. */
function durationPicker(root, name, start) {
  const options = (n) => Array.from({ length: n }, (_, i) => `<option>${i}</option>`).join("");
  root.innerHTML = `<select aria-label="${name}, hours">${options(25)}</select> h <select aria-label="${name}, minutes">${options(60)}</select> min`;
  const [h, m] = root.querySelectorAll("select");
  const cap = h.onchange = () => { m.disabled = h.value === "24"; if (m.disabled) m.value = "0"; };
  const set = (min) => { h.value = String(Math.floor((min || 0) / 60)); m.value = String((min || 0) % 60); cap(); };
  set(start);
  return { set, get: () => +h.value * 60 + +m.value };
}
const setStat = (id, v) => { $(id).textContent = v; };
const eventRow = (e, named) => `<tr><td class="muted" style="white-space:nowrap">${tstr(e.ts, true)}</td>${named ? `<td>${esc(e.name)}</td>` : ""}<td>${esc(e.kind.replace("_", " "))}</td><td class="muted">${esc(e.detail)}</td></tr>`;
const NO_EVENTS = `<tr><td class="muted">No activity yet</td></tr>`;

function segmented(root, items, current, pick) {
  root.innerHTML = items.map(([v, label]) => `<button type="button" data-v="${v}" class="${String(v) === String(current) ? "active" : ""}">${label}</button>`).join("");
  root.onclick = (ev) => {
    const b = ev.target.closest("button"); if (!b) return;
    root.querySelectorAll("button").forEach((x) => x.classList.toggle("active", x === b)); pick(b.dataset.v);
  };
}

/** "today / all history / date" picker used when changing a price. */
function startPicker(root) {
  root.innerHTML = `<select aria-label="Applies from"><option value="today">today</option><option value="all">all history</option><option value="date">a date…</option></select> <input type="date" aria-label="Start date" hidden>`;
  const [sel, inp] = root.children;
  inp.value = iso(new Date());
  sel.onchange = () => { inp.hidden = sel.value !== "date"; };
  return {
    get: () => sel.value === "date" ? inp.value || "today" : sel.value,
    reset() { sel.value = "today"; inp.hidden = true; inp.value = iso(new Date()); },
  };
}

// ------------------------------------------------------------------ charts
function niceMax(v) { if (v <= 0) return 10; const e = Math.pow(10, Math.floor(Math.log10(v))); for (const m of [1, 2, 2.5, 5, 10]) if (m * e >= v) return m * e; return 10 * e; }
function frame(svg, h) {
  const bb = svg.getBoundingClientRect(), W = Math.round(bb.width) || 800, H = Math.round(bb.height) || h;
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  return [W, H];
}
/** Split points into runs, breaking where readings are missing. */
function runs(pts, bucket) {
  const gap = Math.max((bucket || 5) * 3, 30), segs = [];
  pts.forEach((p, i) => { if (!i || p.t - pts[i - 1].t > gap) segs.push([]); segs[segs.length - 1].push(p); });
  return segs;
}

function lineChart(svg, tip, h, span, peaks) {
  const [W, H] = frame(svg, 240), L = 44, R = 8, T = 8, B = 22;
  const pts = (h ? h.points : []).filter((p) => p.power_w != null);
  if (!pts.length) { svg.innerHTML = `<text x="${W / 2}" y="${H / 2}" text-anchor="middle">No readings recorded in this range yet</text>`; tip.textContent = ""; return; }
  const peakOf = (p) => p.power_max_w ?? p.power_w;
  const ymax = niceMax(Math.max(...pts.map(peakOf), 1));
  const x = (t) => L + (t - h.since) / (h.until - h.since) * (W - L - R), y = (v) => T + (1 - v / ymax) * (H - T - B);
  const axis = (ts) => new Date(ts * 1000).toLocaleString([], span > 24 ? { month: "short", day: "numeric" } : { hour: "numeric", minute: "2-digit" });
  let g = "";
  for (let i = 0; i <= 4; i++) { const v = ymax * i / 4; g += `<line class="grid" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end">${v >= 1000 ? (v / 1000).toFixed(1) + "k" : +v.toFixed(1)}</text>`; }
  const ticks = W < 500 ? 3 : 5;
  for (let i = 0; i <= ticks; i++) { const t = h.since + (h.until - h.since) * i / ticks; g += `<text x="${x(t)}" y="${H - 6}" text-anchor="${i === 0 ? "start" : i === ticks ? "end" : "middle"}">${axis(t)}</text>`; }
  for (const s of runs(pts, h.bucket_s)) {
    const path = (f) => s.map((p) => `${x(p.t).toFixed(1)},${y(f(p)).toFixed(1)}`).join(" ");
    const line = path((p) => p.power_w);
    g += `<polygon fill="var(--chart-fill)" points="${x(s[0].t)},${y(0)} ${line} ${x(s[s.length - 1].t)},${y(0)}"/>`;
    if (peaks) g += `<polyline fill="none" stroke="var(--chart-peak)" stroke-width="1" points="${path(peakOf)}"/>`;
    g += `<polyline fill="none" stroke="var(--chart)" stroke-width="1.8" stroke-linejoin="round" points="${line}"/>`;
  }
  g += `<line class="grid cross" y1="${T}" y2="${H - B}" style="display:none;stroke:var(--muted)"/><rect class="hit" x="${L}" y="${T}" width="${W - L - R}" height="${H - T - B}" fill="transparent"/>`;
  svg.innerHTML = g;
  const avg = pts.reduce((a, p) => a + p.power_w, 0) / pts.length;
  const summary = `Avg ${fmt(avg)} W · peak ${fmt(Math.max(...pts.map(peakOf)))} W` + (h.energy_wh != null ? ` · ${fmtWh(h.energy_wh)} used in range` : "");
  tip.textContent = summary;
  const hit = svg.querySelector(".hit"), c = svg.querySelector(".cross");
  hit.onmousemove = (ev) => {
    const r = svg.getBoundingClientRect(), t = h.since + (ev.clientX - r.left - L) / (r.width - L - R) * (h.until - h.since);
    let best = pts[0]; for (const p of pts) if (Math.abs(p.t - t) < Math.abs(best.t - t)) best = p;
    c.style.display = ""; c.setAttribute("x1", x(best.t)); c.setAttribute("x2", x(best.t));
    tip.textContent = `${tstr(best.t, true)} · ${fmt(best.power_w)} W` + (best.voltage_v ? ` · ${fmt(best.voltage_v)} V` : "") + (peaks && best.power_max_w != null ? ` · peak ${fmt(best.power_max_w)} W` : "");
  };
  hit.onmouseleave = () => { c.style.display = "none"; tip.textContent = summary; };
}

function sparkline(svg, points, o) {
  const [W, H] = frame(svg, 44), pts = points.filter((p) => p.power_w != null);
  if (!pts.length) { svg.innerHTML = `<text class="muted" x="0" y="${H / 2}" fill="var(--muted)" font-size="11">No recent readings</text>`; return; }
  const max = Math.max(...pts.map((p) => p.power_w), 1);
  const x = (t) => (t - o.since) / (o.until - o.since) * W, y = (v) => 2 + (1 - v / max) * (H - 4);
  svg.innerHTML = runs(pts, o.bucket_s).map((s) => {
    const line = s.map((p) => `${x(p.t).toFixed(1)},${y(p.power_w).toFixed(1)}`).join(" ");
    return `<polygon fill="var(--chart-fill)" points="${x(s[0].t)},${H} ${line} ${x(s[s.length - 1].t)},${H}"/><polyline fill="none" stroke="var(--chart)" stroke-width="1.5" points="${line}"/>`;
  }).join("");
}

function barChart(svg, tip, rep, mode) {
  const [W, H] = frame(svg, 200), L = 48, B = 20, T = 6;
  const data = rep.series.map((s) => mode === "cost" ? s.cost || 0 : s.wh / 1000), n = data.length;
  const show = (v) => mode === "cost" ? money(v) : fmt(v, v >= 10 ? 1 : 2) + " kWh";
  const label = (t, long) => rep.unit === "hour" ? new Date(t * 1000).toLocaleTimeString([], { hour: "numeric" })
    : rep.unit === "day" ? new Date(t + "T00:00").toLocaleDateString([], long ? { weekday: "short", month: "short", day: "numeric" } : { month: "short", day: "numeric" })
      : new Date(t + "-01T00:00").toLocaleDateString([], long ? { month: "long", year: "numeric" } : { month: "short" });
  const top = Math.max(...data);
  if (!(top > 0)) {
    const why = mode === "cost" && rep.wh > 0 && rep.cost == null ? "Set a price per kWh to see costs" : rep.wh > 0 ? "No detail saved for this range" : "No energy used in this range";
    svg.innerHTML = `<text x="${W / 2}" y="${H / 2}" text-anchor="middle">${why}</text>`; tip.textContent = ""; return;
  }
  const ymax = niceMax(top), bw = (W - L) / n, dp = ymax / 3 < 0.05 ? 3 : ymax < 10 ? 2 : 0;
  let g = "";
  for (let i = 0; i <= 3; i++) { const v = ymax * i / 3, yy = T + (1 - v / ymax) * (H - T - B); g += `<line class="grid" x1="${L}" x2="${W}" y1="${yy}" y2="${yy}"/><text x="${L - 6}" y="${yy + 4}" text-anchor="end">${mode === "cost" ? esc(currency) : ""}${v.toFixed(dp)}</text>`; }
  const step = Math.ceil(n / Math.max(3, Math.floor((W - L) / 70)));
  data.forEach((v, i) => {
    const h = v / ymax * (H - T - B);
    g += `<rect x="${L + i * bw + bw * .15}" y="${H - B - h}" width="${bw * .7}" height="${Math.max(h, v ? 1 : 0)}" rx="2" fill="var(--chart)"/><rect x="${L + i * bw}" y="${T}" width="${bw}" height="${H - T - B}" fill="transparent" data-i="${i}"/>`;
    if (i % step === 0) g += `<text x="${Math.min(L + i * bw + bw / 2, W - 20)}" y="${H - 5}" text-anchor="middle">${label(rep.series[i].t)}</text>`;
  });
  svg.innerHTML = g;
  const per = `${mode === "cost" ? "Cost" : "kWh"} per ${rep.unit}`;
  tip.textContent = per;
  svg.querySelectorAll("rect[data-i]").forEach((r) => {
    r.onmouseenter = () => { const s = rep.series[+r.dataset.i]; tip.textContent = `${label(s.t, true)}: ${show(data[+r.dataset.i])} · ${mode === "cost" ? fmtWh(s.wh) : cost(s)}`; };
    r.onmouseleave = () => { tip.textContent = per; };
  });
}

// ------------------------------------------------------------------ energy & cost panel
class EnergyPanel {
  constructor(root, forAll) {
    this.root = root; this.forAll = forAll; this.range = "month"; this.mode = "cost"; this.filter = ""; this.rep = null; this.seq = 0;
    root.innerHTML = `
      <div class="row"><h2 style="margin:0">Energy &amp; cost${forAll ? ", all plugs" : ""}</h2><span class="spacer"></span>
        <select data-k="filter" aria-label="Plug" ${forAll ? "" : "hidden"}></select><div class="seg" data-k="range"></div></div>
      <div class="row" data-k="custom" hidden>From <input type="date" data-k="from" aria-label="From"> to <input type="date" data-k="to" aria-label="To"></div>
      <div class="stats" style="margin-bottom:12px">
        <div class="stat"><div class="k">Cost</div><div class="v" data-k="cost">–</div></div>
        <div class="stat"><div class="k">Energy</div><div class="v" data-k="wh">–</div></div>
        <div class="stat"><div class="k">Average per day</div><div class="v" data-k="avg">–</div></div>
      </div>
      <div class="row"><div class="seg" data-k="mode"></div><span class="spacer"></span><a class="btn" data-k="csv">CSV</a></div>
      <svg class="chart" style="height:200px" preserveAspectRatio="none"></svg><div class="tip"></div>
      <div class="note warn" data-k="note"></div>
      <table ${forAll ? "" : "hidden"}><thead><tr><th>Plug</th><th class="num">Energy</th><th class="num">Share</th><th class="num">Price/kWh</th><th class="num">Cost</th></tr></thead><tbody data-k="rows"></tbody></table>`;
    this.el = Object.fromEntries([...root.querySelectorAll("[data-k]")].map((e) => [e.dataset.k, e]));
    const today = new Date();
    this.el.from.value = iso(new Date(today.getFullYear(), today.getMonth(), 1)); this.el.to.value = iso(today);
    segmented(this.el.range, [["today", "Today"], ["week", "7 days"], ["month", "This month"], ["last", "Last month"], ["year", "This year"], ["custom", "Custom"]], this.range,
      (v) => { this.range = v; this.el.custom.hidden = v !== "custom"; this.load(); });
    segmented(this.el.mode, [["cost", "Cost"], ["wh", "kWh"]], this.mode, (v) => { this.mode = v; this.draw(); });
    this.el.from.onchange = this.el.to.onchange = () => this.load();
    this.el.filter.onchange = () => { this.filter = this.el.filter.value; this.load(); };
  }
  dates() {
    const n = new Date(), y = n.getFullYear(), m = n.getMonth();
    const [a, b] = { today: [n, n], week: [new Date(y, m, n.getDate() - 6), n], month: [new Date(y, m, 1), n], last: [new Date(y, m - 1, 1), new Date(y, m, 0)], year: [new Date(y, 0, 1), n], custom: [null, null] }[this.range];
    return this.range === "custom" ? [this.el.from.value, this.el.to.value] : [iso(a), iso(b)];
  }
  setPlugs() {
    if (this.filter && !devices.has(this.filter)) this.filter = "";
    this.el.filter.innerHTML = `<option value="">All plugs</option>` + [...devices.values()].map((d) => `<option value="${esc(d.id)}">${esc(d.name)}</option>`).join("");
    this.el.filter.value = this.filter;
  }
  reset() { this.seq++; this.rep = null; for (const k of ["cost", "wh", "avg"]) this.el[k].textContent = "–"; this.root.querySelector("svg").innerHTML = ""; }
  async load() {
    const [from, to] = this.dates(); if (!from || !to) return;
    const id = this.forAll ? this.filter : devId, seq = ++this.seq;
    const q = `from=${from}&to=${to}` + (id ? `&device=${encodeURIComponent(id)}` : "");
    this.el.csv.href = "/api/energy.csv?" + q;
    try { const rep = await api("/api/energy?" + q); if (seq !== this.seq) return; this.rep = rep; this.el.note.textContent = ""; this.draw(); }
    catch (e) { if (seq === this.seq) this.el.note.textContent = e.message; }
  }
  draw() {
    const r = this.rep; if (!r) return;
    this.el.cost.textContent = cost(r); this.el.wh.textContent = fmtWh(r.wh);
    this.el.avg.innerHTML = `${esc(money(r.avg_day_cost))} <small>${fmtWh(r.avg_day_wh)}</small>`;
    barChart(this.root.querySelector("svg"), this.root.querySelector(".tip"), r, this.mode);
    const notes = [];
    if (!r.cost_complete) notes.push("* Some of this energy has no price set, so the cost is incomplete.");
    if (r.no_daily_detail_wh) notes.push(`${fmtWh(r.no_daily_detail_wh)} is only known per month, so it is in the total but not in the daily bars.`);
    this.el.note.textContent = notes.join(" ");
    this.el.rows.innerHTML = [...r.devices].sort((a, b) => b.wh - a.wh).map((d) => `<tr><td>${esc(devices.get(d.id)?.name ?? d.id)}</td><td class="num">${fmtWh(d.wh)}</td><td class="num">${r.wh ? Math.round(d.wh / r.wh * 100) + "%" : "–"}</td><td class="num">${esc(rateText(d.rate))}</td><td class="num">${esc(cost(d))}</td></tr>`).join("");
  }
}

// ------------------------------------------------------------------ overview
function buildCards() {
  $("plugs").innerHTML = [...devices.values()].map((d) => `<section class="card plug" data-id="${esc(d.id)}">
      <div class="top"><a class="name" href="#/plug/${encodeURIComponent(d.id)}"></a><span class="pill"></span><button class="switch small" aria-label="Power"></button></div>
      <div class="watts"><span>–</span> <small>W</small></div>
      <svg class="spark" preserveAspectRatio="none"></svg>
      <div class="stats">
        <div class="stat"><div class="k">Voltage</div><div class="v" data-f="volt">–</div></div><div class="stat"><div class="k">Current</div><div class="v" data-f="amps">–</div></div>
        <div class="stat"><div class="k">Today</div><div class="v" data-f="today">–</div></div><div class="stat"><div class="k">This month</div><div class="v" data-f="month">–</div></div>
      </div><div class="note" data-f="note"></div></section>`).join("");
  for (const id of devices.keys()) updateCard(id);
}
const cardOf = (id) => [...$("plugs").children].find((c) => c.dataset.id === id);
function updateCard(id) {
  const d = devices.get(id), c = cardOf(id); if (!d || !c) return;
  const s = d.sample || {}, o = overview?.devices[id], online = d.status === "online", set = (f, v) => { c.querySelector(`[data-f=${f}]`).innerHTML = v; };
  c.classList.toggle("stale", !online);
  const name = c.querySelector(".name"); name.textContent = (d.confirm_off ? "🔒 " : "") + d.name; name.title = d.name + (d.confirm_off ? " (asks before turning off)" : "");
  const pill = c.querySelector(".pill"); pill.className = "pill " + d.status; pill.textContent = !online ? d.status.replace("_", " ") : s.on ? "on" : "off";
  const sw = c.querySelector(".switch"); sw.disabled = !online; sw.classList.toggle("on", !!s.on); sw.setAttribute("aria-pressed", !!s.on); sw.setAttribute("aria-label", `Power for ${d.name}`);
  c.querySelector(".watts span").textContent = fmtW(s.power_w);
  set("volt", s.voltage_v == null ? "–" : fmt(s.voltage_v) + " V"); set("amps", s.current_a == null ? "–" : fmt(s.current_a, 2) + " A");
  for (const k of ["today", "month"]) set(k, o ? `${fmtWh(o[k].wh)} <small>${esc(cost(o[k]))}</small>` : "–");
  set("note", online || !d.last_ok ? "" : `Last reading ${tstr(d.last_ok, true)}`);
}
function liveTotals() {
  const on = [...devices.values()].filter((d) => d.status === "online");
  $("oPower").textContent = fmtW(on.reduce((a, d) => a + (d.sample?.power_w || 0), 0)) + " W";
  $("oOn").textContent = `${on.filter((d) => d.sample?.on).length} of ${devices.size}`;
  $("oOnline").textContent = `${on.length} online`;
  const behind = [...devices.values()].filter((d) => d.status !== "online" && d.status !== "starting").map((d) => d.name), notes = [];
  if (behind.length) notes.push(`Totals only include ${behind.join(", ")} up to the last reading.`);
  if (overview && !overview.month.cost_complete) notes.push("* Some energy has no price set, so the cost is incomplete.");
  $("oNote").textContent = notes.join(" ");
}
async function loadOverview() {
  let o; const asked = oHours;
  try { o = await api(`/api/overview?hours=${asked}`); } catch (e) { $("oTip").textContent = e.message; return; }
  if (asked !== oHours) return;
  overview = o;
  if (view === "plug") return showCosts();
  if (view !== "overview") return;
  setStat("oMonthCost", cost(o.month)); setStat("oMonthWh", fmtWh(o.month.wh));
  setStat("oTodayCost", cost(o.today)); setStat("oTodayWh", fmtWh(o.today.wh));
  setStat("oAvgWh", fmtWh(o.month.avg_day_wh)); setStat("oAvgCost", o.month.avg_day_cost == null ? "" : money(o.month.avg_day_cost));
  for (const id of devices.keys()) { updateCard(id); const c = cardOf(id); if (c) sparkline(c.querySelector(".spark"), o.devices[id]?.points || [], o); }
  lineChart($("oChart"), $("oTip"), o, oHours, false); liveTotals();
}
async function loadAllEvents() { try { $("oEvents").innerHTML = (await api("/api/events?limit=100")).map((e) => eventRow(e, true)).join("") || NO_EVENTS; } catch {} }
$("plugs").onclick = async (ev) => {
  const sw = ev.target.closest(".switch"); if (!sw) return;
  const id = sw.closest(".plug").dataset.id, on = !sw.classList.contains("on");
  sw.disabled = true; if (on || !devices.get(id)?.confirm_off) sw.classList.toggle("on", on);
  try { await api(devPath(id, "/power"), { method: "POST", body: { on } }); const d = devices.get(id); if (d?.sample) d.sample.on = on; } catch (e) { if (!(e instanceof Cancelled)) toast(e.message, true); }
  updateCard(id); loadAllEvents();
};

// ------------------------------------------------------------------ plug page
function setStatus(st, err) {
  const p = $("status"); p.hidden = false; p.className = "pill " + st; p.textContent = st.replace("_", " ");
  const b = $("banner");
  if (st === "auth_failed" || st === "locked") {
    b.style.display = "block";
    b.innerHTML = `<b>Plug login ${st === "locked" ? "locked" : "failed"}.</b> ${esc(err)}<br>
      Polling is paused so repeated attempts don't lock the plug. Fix the account in config.toml and restart, or press Reconnect to try once more.`;
  } else if (st === "offline") {
    b.style.display = "block"; b.innerHTML = `<b>Plug unreachable.</b> ${esc(err)} Retrying. Figures below are the last saved ones.`;
  } else b.style.display = "none";
}
function showSample(s, online) {
  const sw = $("sw"); sw.disabled = !online || !s; sw.classList.toggle("on", !!s?.on); sw.setAttribute("aria-pressed", !!s?.on);
  s = s || {};
  setStat("power", fmtW(s.power_w)); setStat("volt", s.voltage_v == null ? "–" : fmt(s.voltage_v) + " V"); setStat("amps", s.current_a == null ? "–" : fmt(s.current_a, 3) + " A");
  setStat("runtime", fmtMin(s.today_runtime_min)); setStat("monthRuntime", s.month_runtime_min == null ? "" : fmtMin(s.month_runtime_min) + " this month");
  // Some firmware reports an RSSI of 0; the plug's own signal level still works then.
  const level = s.signal_level == null ? "" : "Level " + s.signal_level;
  setStat("rssi", s.rssi ? s.rssi + " dBm" : level || "–"); setStat("signal", s.rssi ? level : "");
  showNext(online ? s : {});
}
/** Seconds until a schedule rule next runs, on the plug's own clock; null if it won't or can't be worked out. */
function scheduleIn(r, region, now) {
  if (r.s_type && r.s_type !== "normal") return null; // sunrise and sunset times aren't known here
  let clock = new Date(now);
  try { if (region) clock = new Date(clock.toLocaleString("en-US", { timeZone: region })); } catch {}
  for (let i = 0; i <= 7; i++) {
    const t = new Date(clock.getFullYear(), clock.getMonth(), clock.getDate() + i, 0, r.s_min || 0);
    const due = r.mode === "once" ? t.getFullYear() === r.year && t.getMonth() + 1 === r.month && t.getDate() === r.day
      : (r.week_day ?? 127) & (1 << t.getDay());
    if (due && t > clock) return (t - clock) / 1000;
  }
  return null;
}
/** The soonest thing that will actually switch the plug: { left, why }. Ties go to the timer, then schedules, then auto-off. */
function nextChange(sample, read, now) {
  if (sample.on == null) return null;
  const s = read?.s || {}, cd = s.get_countdown_rules || {}, sc = s.get_schedule_rules || {}, found = [];
  const add = (on, left, why) => { if (on !== sample.on && left != null && left > 0) found.push({ left, why }); };
  for (const r of cd.rule_list || []) if (r.enable) add(!!r.desired_states?.on, (r.remain ?? r.delay) - (now - read.at) / 1000, "Timer");
  if (sc.enable !== false) for (const r of sc.rule_list || []) if (r.enable) add(!!r.desired_states?.on, scheduleIn(r, s.get_device_time?.region, now), `Schedule, ${hhmm(r.s_min || 0)}`);
  add(false, sample.auto_off_remain_s, "Auto-off");
  return found.sort((a, b) => a.left - b.left)[0] || null;
}
function showNext(sample) {
  const next = nextChange(sample, plugSettings, Date.now());
  $("nextStat").hidden = !next; if (!next) return;
  const min = Math.ceil(next.left / 60);
  setStat("nextWhat", sample.on ? "Turns off in" : "Turns on in"); setStat("nextWhy", next.why);
  setStat("nextLeft", min >= 1440 ? `${Math.floor(min / 1440)}d ${Math.floor(min % 1440 / 60)}h` : fmtMin(min));
}
function showCosts() {
  const o = overview?.devices[devId];
  setStat("today", o ? fmtWh(o.today.wh) : "–"); setStat("month", o ? fmtWh(o.month.wh) : "–");
  setStat("todayCost", o ? cost(o.today) : ""); setStat("monthCost", o ? cost(o.month) : "");
}
function showSummary(d) {
  $("title").textContent = d.name; document.title = d.name + " · Kasa Deluxe";
  setStatus(d.status, d.error); showSample(d.sample, d.status === "online");
  const i = d.info || {}, tp = d.tpap || {};
  const rows = [["Model", i.model ? `${i.model} (${i.type || "?"})` : null], ["Firmware", i.fw_ver], ["Hardware", i.hw_ver], ["IP / host", d.host + (d.port === 80 ? "" : ":" + d.port)], ["Account", d.account],
    ["MAC", i.mac || tp.mac], ["Wi-Fi", i.ssid ? i.ssid + (i.rssi ? ` (${i.rssi} dBm)` : "") : null], ["On for", i.device_on ? fmtMin(Math.round((i.on_time || 0) / 60)) : "off"],
    ["Overcurrent", i.overcurrent_status], ["Overload", i.power_protection_status], ["Charging", i.charging_status], ["Region", i.region],
    ["TPAP", tp.pake ? `pake ${JSON.stringify(tp.pake)}, tls ${tp.tls}` : null], ["Last poll", d.last_ok ? tstr(d.last_ok, true) : "never"]];
  $("devinfo").innerHTML = rows.filter((r) => r[1] != null).map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("");
  if (!isEditing("nick")) $("nick").value = d.tplink_name || "";
  if (!isEditing("local")) $("local").value = d.name_override || "";
  $("local").placeholder = d.tplink_name || "same as TP-Link name"; $("localClear").hidden = !d.name_override;
  $("confirmOff").checked = !!d.confirm_off;
  const ds = i.default_states;
  if (ds && !isEditing("defState")) $("defState").value = ds.type === "custom" ? (ds.state?.on ? "on" : "off") : "last_states";
}
async function loadHistory() {
  const id = devId, h = hours; if (!id) return;
  $("csv").href = dev(`/history.csv?hours=${Math.max(h, 1)}`);
  try { const got = await api(dev(`/history?hours=${h}&points=300`)); if (id !== devId || h !== hours) return; hist = got; drawHistory(); }
  catch (e) { if (id === devId) $("tip").textContent = e.message; }
}
const drawHistory = () => lineChart($("chart"), $("tip"), hist, hours, hours > 1);
function pushLive(s) {
  if (!hist || hours > 1 || s.power_w == null) return;
  hist.points.push({ t: s.ts, power_w: s.power_w, power_max_w: s.power_w, voltage_v: s.voltage_v });
  hist.until = s.ts; hist.since = s.ts - hours * 3600; hist.points = hist.points.filter((p) => p.t >= hist.since); drawHistory();
}
async function refreshPlug() {
  const id = devId; if (!id || view !== "plug") return;
  const mine = (fn) => (v) => { if (id === devId) fn(v); };
  await Promise.allSettled([
    api(dev("/settings")).then(mine(showSettings)), api(dev("/usage")).then(mine(showUsage)),
    api(dev("/events?limit=60")).then(mine((ev) => { $("events").innerHTML = ev.map((e) => eventRow(e)).join("") || NO_EVENTS; })),
    api(dev("")).then((d) => { if (devices.has(id)) devices.set(id, d); mine(showSummary)(d); }),
  ]);
}
function showUsage(u) {
  const g = u.get_device_usage || {}, pu = g.power_usage || {}, tu = g.time_usage || {};
  const rows = [["Last 7 days", pu.past7, tu.past7], ["Last 30 days", pu.past30, tu.past30]].filter((r) => r[1] != null);
  $("usage").innerHTML = rows.map(([k, e, t]) => `<dt>${k}</dt><dd>${fmtWh(e)} · on ${fmtMin(t)}</dd>`).join("");
}
function showSettings(s) {
  plugSettings = { s, at: s.saved_at ? s.saved_at * 1000 : Date.now() };
  const d = devices.get(devId); showNext(d?.status === "online" && d.sample || {});
  $("savedNote").textContent = s.saved_at ? `Plug not reachable. Showing settings saved ${tstr(s.saved_at, true)}.` : "";
  const led = s.get_led_info || {}; document.querySelectorAll("#led button").forEach((b) => b.classList.toggle("active", b.dataset.v === led.led_rule));
  const ao = s.get_auto_off_config || {}; if (!isEditing("aoMin") && !isEditing("aoOn")) { $("aoOn").checked = !!ao.enable; aoTime.set(ao.delay_min); }
  const pp = s.get_protection_power || {}, mx = (s.get_max_power || {}).max_power;
  if (!isEditing("ppW") && !isEditing("ppOn")) { $("ppOn").checked = !!pp.enabled; $("ppW").value = pp.protection_power || ""; }
  $("ppMax").textContent = mx ? `(max ${mx})` : ""; if (mx) $("ppW").max = mx;
  const active = ((s.get_countdown_rules || {}).rule_list || []).find((r) => r.enable);
  $("cdState").textContent = active ? `Will turn ${active.desired_states?.on ? "on" : "off"} in ${fmtMin(Math.ceil((active.remain ?? active.delay) / 60))}` : "No timer running";
  const sc = (s.get_schedule_rules || {}).rule_list || [];
  $("scList").innerHTML = sc.map((r) => `<tr><td>${hhmm(r.s_min || 0)}</td><td>turn ${r.desired_states?.on ? "on" : "off"}</td><td class="muted">${weekdays(r.week_day)}</td>
      <td><input type="checkbox" ${r.enable ? "checked" : ""} data-sid="${esc(r.id)}" title="enabled"></td><td><button class="btn danger" data-del="${esc(r.id)}">Delete</button></td></tr>`).join("") || `<tr><td class="muted">No schedules</td></tr>`;
  const m = s.get_matter_setup_info || {}, fw = s.get_latest_fw || {};
  const extra = [["Matter pairing code", m.setup_code ? m.setup_code.replace(/^(\d{4})(\d{3})(\d+)$/, "$1-$2-$3") : null], ["Matter QR payload", m.setup_payload],
    ["Firmware update", fw.need_to_upgrade ? `available: ${fw.fw_ver}` : fw.fw_ver ? "up to date" : null]];
  $("devextra").innerHTML = extra.filter((r) => r[1]).map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("");
}
function weekdays(mask) { if (mask === 127 || mask == null) return "every day"; if (mask === 62) return "weekdays"; if (mask === 65) return "weekends"; return DAYS.map((d, i) => mask & (1 << i) ? d : "·").join(""); }

$("sw").onclick = () => { const on = !$("sw").classList.contains("on"); if (on || !devices.get(devId)?.confirm_off) $("sw").classList.toggle("on", on); act(() => api(dev("/power"), { method: "POST", body: { on } })); };
document.querySelectorAll("#led button").forEach((b) => b.onclick = () => act(() => api(dev("/led"), { method: "PUT", body: { rule: b.dataset.v } }), "LED updated"));
$("nickSave").onclick = () => act(() => api(dev("/name"), { method: "PUT", body: { name: $("nick").value.trim() } }), "Plug renamed");
$("confirmOff").onchange = () => { const on = $("confirmOff").checked; act(() => api(dev(""), { method: "PATCH", body: { confirm_off: on } }), on ? "Will ask before turning off" : "Will turn off without asking"); };
const setLocalName = (name) => { $("local").blur(); act(() => api(dev(""), { method: "PATCH", body: { name } }), "Name saved"); };
$("localSave").onclick = () => setLocalName($("local").value.trim() || null);
$("localClear").onclick = () => setLocalName(null);
const aoTime = durationPicker($("aoMin"), "Auto-off after", 0), cdTime = durationPicker($("cdMin"), "Timer", 30);
const NO_TIME = "Choose a time of at least 1 minute";
$("aoSave").onclick = () => {
  const enable = $("aoOn").checked, min = aoTime.get();
  if (enable && !min) return toast(NO_TIME, true);
  act(() => api(dev("/auto-off"), { method: "PUT", body: { enable, delay_min: min || null } }), "Auto-off saved");
};
$("ppSave").onclick = () => act(() => api(dev("/protection"), { method: "PUT", body: { enabled: $("ppOn").checked, threshold_w: +$("ppW").value || null } }), "Overload protection saved");
$("defSave").onclick = () => { const v = $("defState").value; $("defState").blur(); act(() => api(dev("/default-state"), { method: "PUT", body: v === "last_states" ? { type: v } : { type: "custom", on: v === "on" } }), "Saved"); };
$("cdSet").onclick = () => {
  const min = cdTime.get(), on = $("cdAct").value === "1";
  if (!min) return toast(NO_TIME, true);
  act(() => api(dev("/countdown"), { method: "POST", body: { seconds: min * 60, on } }), "Timer started");
};
$("cdCancel").onclick = () => act(() => api(dev("/countdown"), { method: "DELETE" }), "Timer cancelled");
$("scDays").innerHTML = DAYS.map((d, i) => `<label><input type="checkbox" value="${i}" checked><span>${d}</span></label>`).join("");
$("scAdd").onclick = () => {
  const [h, m] = $("scTime").value.split(":").map(Number);
  const mask = [...$("scDays").querySelectorAll("input:checked")].reduce((a, c) => a | (1 << +c.value), 0);
  if (!mask) return toast("Pick at least one day", true);
  act(() => api(dev("/schedules"), { method: "POST", body: { minute_of_day: h * 60 + m, on: $("scAct").value === "1", week_days: mask } }), "Schedule added");
};
$("scList").onclick = (ev) => {
  const del = ev.target.dataset.del, sid = ev.target.dataset.sid;
  if (del && confirm("Delete this schedule?")) act(() => api(dev(`/schedules/${encodeURIComponent(del)}`), { method: "DELETE" }), "Deleted");
  if (sid) act(() => api(dev(`/schedules/${encodeURIComponent(sid)}`), { method: "PATCH", body: { enabled: ev.target.checked } }));
};
$("reconnect").onclick = () => act(() => api(dev("/reconnect"), { method: "POST" }), "Reconnecting…");
$("reboot").onclick = () => (devices.get(devId)?.confirm_off || confirm("Reboot the plug? Power to the load is interrupted briefly.")) && act(() => api(dev("/reboot"), { method: "POST" }), "Rebooting");
$("remove").onclick = () => { $("rName").textContent = devices.get(devId)?.name || ""; $("dRemove").showModal(); };
$("rYes").onclick = async () => {
  const id = devId; $("dRemove").close();
  try { await api(devPath(id), { method: "DELETE" }); gone(id); toast("Plug removed"); } catch (e) { toast(e.message, true); }
};

// ------------------------------------------------------------------ prices
const priceStart = startPicker($("priceStart")), sharedStart = startPicker($("pStart"));
const SOURCES = { plug: "this plug", all: "all plugs", kasa: "Kasa app" };
async function loadPrices() { try { usePrices(await api("/api/prices")); } catch {} }
function usePrices(p) {
  prices = p; currency = p.currency;
  const all = p.all.at(-1)?.[1];
  if (!isEditing("pRate")) $("pRate").value = all ?? "";
  $("pClear").hidden = all == null;
  if (!isEditing("pCur")) $("pCur").value = p.currency;
  $("pList").innerHTML = [...devices.values()].map((d) => { const x = p.devices[d.id] || {}; return `<tr><td>${esc(d.name)}</td><td class="num">${esc(rateText(x.rate))}</td><td class="muted">${SOURCES[x.source] || "–"}</td></tr>`; }).join("");
  showPlugPrice();
}
function showPlugPrice() {
  const x = prices?.devices[devId]; if (!x) return;
  const own = x.app.at(-1)?.[1];
  if (!isEditing("price")) $("price").value = own ?? "";
  $("price").placeholder = x.rate ?? ""; $("priceClear").hidden = own == null;
  $("priceNote").textContent = x.time_of_use && x.rate == null ? "This plug uses time-of-use pricing in the Kasa app, which isn't supported here. Enter a flat price."
    : x.rate == null ? "No price set yet." : `Using ${rateText(x.rate)} per kWh, set for ${SOURCES[x.source]}.`.replace("set for Kasa app", "from the Kasa app");
}
async function changePrice(path, opts, msg) {
  try { usePrices(await api(path, opts)); toast(msg); priceStart.reset(); sharedStart.reset(); loadOverview(); panel()?.load(); } catch (e) { toast(e.message, true); }
}
function readRate(id) { const v = $(id).value.trim(); if (v === "" || !(+v >= 0)) { toast("Enter a price per kWh, such as 0.16", true); return null; } $(id).blur(); return +v; }
$("priceSave").onclick = () => { const rate = readRate("price"); if (rate != null) changePrice(dev("/price"), { method: "PUT", body: { rate, start: priceStart.get() } }, "Price saved"); };
$("priceClear").onclick = () => changePrice(dev("/price?start=" + priceStart.get()), { method: "DELETE" }, "Price removed");
$("pSave").onclick = () => { const rate = readRate("pRate"); if (rate != null) changePrice("/api/prices", { method: "PUT", body: { rate, start: sharedStart.get() } }, "Price saved"); };
$("pClear").onclick = () => changePrice("/api/prices", { method: "PUT", body: { rate: null, start: sharedStart.get() } }, "Price removed");
$("pCurSave").onclick = () => { $("pCur").blur(); changePrice("/api/prices", { method: "PUT", body: { currency: $("pCur").value.trim() || "$" } }, "Currency saved"); };
$("pricesBtn").onclick = () => { loadPrices(); $("dPrices").showModal(); };

// ------------------------------------------------------------------ add / change address
async function fillAccounts(sel, current) {
  const names = await api("/api/accounts");
  if (current && !names.includes(current)) names.push(current);
  sel.innerHTML = names.map((n) => `<option>${esc(n)}</option>`).join(""); if (current) sel.value = current;
  return names;
}
async function openAdd() {
  $("aErr").textContent = ""; $("aFound").innerHTML = ""; $("dAdd").showModal();
  try { if (!(await fillAccounts($("aAccount"))).length) $("aErr").textContent = "No TP-Link account in config.toml yet. Add one under [[account]] and restart."; } catch (e) { $("aErr").textContent = e.message; }
}
$("addBtn").onclick = $("addFirst").onclick = openAdd;
$("aScan").onclick = async () => {
  const b = $("aScan"); b.disabled = true; b.textContent = "Scanning…"; $("aErr").textContent = ""; $("aFound").innerHTML = "";
  try {
    const r = await api("/api/scan", { method: "POST", body: { subnet: $("aSubnet").value.trim() || null, port: +$("aPort").value || 80 } });
    $("aFound").innerHTML = r.found.map((f) => `<tr><td>${esc(f.host)}<div class="note">${esc(f.mac.match(/../g)?.join(":") || "")}</div></td><td class="muted">${f.id ? esc(f.name) + (f.moved ? ", at a new address" : "") : f.seen_before ? "had before; history will return" : "new"}</td>
      <td class="num">${f.id && !f.moved ? "added" : `<button class="btn primary" data-host="${esc(f.host)}" data-port="${f.port}">${f.moved ? "Update address" : "Add"}</button>`}</td></tr>`).join("")
      || `<tr><td class="muted">No plugs found on ${esc(r.subnet)}</td></tr>`;
  } catch (e) { $("aErr").textContent = e.message; }
  b.disabled = false; b.textContent = "Scan";
};
async function addPlug(host, port, btn) {
  if (btn.disabled) return; // one click, one login attempt
  const buttons = [...$("dAdd").querySelectorAll("#aFound button, #aManual button")];
  buttons.forEach((b) => { b.disabled = true; }); $("aErr").textContent = "";
  try {
    const d = await api("/api/devices", { method: "POST", body: { host, port, account: $("aAccount").value || null } });
    if (!devices.has(d.id)) devices.set(d.id, d); // the live stream may already have newer state
    $("dAdd").close(); $("aHost").value = ""; toast(`${d.name} added`);
    const target = devices.size > 1 ? "#/" : ""; if (target && location.hash !== target) location.hash = target; else route(true);
  } catch (e) { $("aErr").textContent = e.message; }
  buttons.forEach((b) => { b.disabled = false; });
}
$("aFound").onclick = (ev) => { const b = ev.target.closest("button"); if (b) addPlug(b.dataset.host, +b.dataset.port, b); };
$("aManual").onsubmit = (ev) => { ev.preventDefault(); addPlug($("aHost").value.trim(), +$("aPort").value || 80, $("aManual").querySelector("button")); };
$("address").onclick = async () => {
  const d = devices.get(devId); if (!d) return;
  $("cErr").textContent = ""; $("cHost").value = d.host; $("cPort").value = d.port; $("dAddress").showModal();
  try { await fillAccounts($("cAccount"), d.account); } catch (e) { $("cErr").textContent = e.message; }
};
$("cForm").onsubmit = async (ev) => {
  ev.preventDefault(); $("cErr").textContent = "";
  const b = ev.submitter; if (b) b.disabled = true;
  try { const d = await api(dev(""), { method: "PATCH", body: { host: $("cHost").value.trim(), port: +$("cPort").value, account: $("cAccount").value } }); $("dAddress").close(); toast("Saved"); }
  catch (e) { $("cErr").textContent = e.message; }
  if (b) b.disabled = false;
};
document.querySelectorAll("[data-close]").forEach((b) => b.onclick = () => b.closest("dialog").close());

// ------------------------------------------------------------------ colours
const DEFAULT_TINT = { h: 262, c: 1 }; // where the sliders start: close to the standard blue
const PRESETS = [["Red", 25], ["Orange", 55], ["Gold", 90], ["Green", 145], ["Teal", 190], ["Blue", 255], ["Purple", 300], ["Pink", 350]];
function setTint(t) {
  applyTint(t);
  try { t ? localStorage.setItem("kasaTint", JSON.stringify(t)) : localStorage.removeItem("kasaTint"); } catch {}
  const s = t || DEFAULT_TINT;
  $("hue").value = s.h; $("strength").value = s.c;
  if (!isEditing("exact")) $("exact").value = accentHex();
  $("strength").style.background = `linear-gradient(90deg, oklch(.65 0 ${s.h}), oklch(.65 .2 ${s.h}))`;
}
function accentHex() {
  const g = document.createElement("canvas").getContext("2d");
  g.fillStyle = getComputedStyle($("colorBtn")).backgroundColor; g.fillRect(0, 0, 1, 1);
  return "#" + [...g.getImageData(0, 0, 1, 1).data].slice(0, 3).map((v) => v.toString(16).padStart(2, "0")).join("");
}
/** Hue and strength of an sRGB "#rrggbb" colour, through the OKLab colour space. */
function tintOf(hex) {
  const [r, g, b] = [1, 3, 5].map((i) => { const v = parseInt(hex.slice(i, i + 2), 16) / 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b), m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b), s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  const A = 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s, B = 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s;
  return { h: Math.round((Math.atan2(B, A) * 180 / Math.PI + 360) % 360), c: +Math.min(1.25, Math.hypot(A, B) / 0.2).toFixed(2) };
}
$("hue").style.background = `linear-gradient(90deg, ${Array.from({ length: 25 }, (_, i) => `oklch(.68 .18 ${i * 15})`).join(", ")})`;
$("swatches").innerHTML = PRESETS.map(([n, h]) => `<button type="button" data-h="${h}" title="${n}" aria-label="${n}" style="background:oklch(.65 .19 ${h})"></button>`).join("");
$("swatches").onclick = (ev) => { const h = ev.target.dataset.h; if (h) setTint({ h: +h, c: 1 }); };
$("hue").oninput = $("strength").oninput = () => setTint({ h: +$("hue").value, c: +$("strength").value });
$("exact").oninput = () => setTint(tintOf($("exact").value));
$("colorReset").onclick = () => setTint(null);
$("colorBtn").onclick = () => { setTint(savedTint()); $("dColor").showModal(); };
window.addEventListener("storage", (ev) => { if (ev.key === "kasaTint") applyTint(savedTint()); }); // keep other tabs in step

// ------------------------------------------------------------------ navigation
const plugEnergy = new EnergyPanel($("plugEnergy"), false), allEnergy = new EnergyPanel($("allEnergy"), true);
const panel = () => view === "plug" ? plugEnergy : view === "overview" ? allEnergy : null;

function show(name) {
  view = name;
  for (const v of ["Login", "Empty", "Overview", "Plug"]) $("v" + v).hidden = v.toLowerCase() !== name;
  document.querySelector("header").hidden = name === "login"; $("tools").hidden = name === "login"; $("logout").hidden = !loginRequired;
  $("back").hidden = !(name === "plug" && devices.size > 1);
  if (name !== "plug") { devId = null; $("status").hidden = true; $("title").textContent = ""; document.title = "Kasa Deluxe"; }
}
function showLogin() {
  if (view === "login") return;
  if (es) { es.close(); es = null; }
  document.querySelectorAll("dialog[open]").forEach((d) => d.close());
  devices.clear(); loginRequired = true; show("login"); $("pw").focus();
}
/** Show the page for the current address. With a single plug there is no overview. */
function route(force) {
  if (view === "login") return;
  if (!devices.size) return show("empty");
  const m = location.hash.match(/^#\/plug\/(.+)$/);
  let id = null; try { id = m && decodeURIComponent(m[1]); } catch {}
  if (!devices.has(id)) id = devices.size === 1 ? [...devices.keys()][0] : null;
  if (id) {
    const changed = view !== "plug" || devId !== id;
    devId = id; show("plug"); if (changed || force) openPlug();
  } else if (view !== "overview" || force) {
    show("overview"); buildCards(); allEnergy.setPlugs(); loadOverview(); loadAllEvents(); allEnergy.load(); liveTotals(); loadPrices();
  }
}
function openPlug() {
  // Clear everything first so nothing from the previous plug stays on screen.
  hist = null; priceStart.reset(); document.activeElement?.blur?.();
  for (const el of ["devextra", "usage", "events", "scList", "chart"]) $(el).innerHTML = "";
  for (const el of ["tip", "cdState", "ppMax", "savedNote", "priceNote"]) $(el).textContent = "";
  plugSettings = null; aoTime.set(0);
  for (const el of ["ppW", "price"]) $(el).value = "";
  $("aoOn").checked = $("ppOn").checked = false; document.querySelectorAll("#led button").forEach((b) => b.classList.remove("active"));
  plugEnergy.reset(); window.scrollTo(0, 0);
  showSummary(devices.get(devId)); showCosts(); showPlugPrice();
  loadHistory(); refreshPlug(); plugEnergy.load(); loadOverview(); loadPrices();
}
function gone(id) {
  if (!devices.delete(id)) return;
  if (devId === id) { devId = null; view = null; document.querySelectorAll("dialog[open]").forEach((d) => d.close()); if (location.hash !== "#/") { location.hash = "#/"; return; } }
  route(true);
}
window.addEventListener("hashchange", () => route());
let resizing; window.addEventListener("resize", () => { clearTimeout(resizing); resizing = setTimeout(() => {
  if (view === "plug" && hist) drawHistory(); else if (view === "overview" && overview) loadOverview(); panel()?.draw();
}, 150); });

// ------------------------------------------------------------------ live updates
function connectStream() {
  if (es) es.close();
  const mine = es = new EventSource("/api/stream");
  let opened = false;
  es.onopen = () => { if (opened) loadDevices().catch(() => {}); opened = true; if (view === "plug" && devices.has(devId)) setStatus(devices.get(devId).status, devices.get(devId).error); };
  es.onmessage = (ev) => {
    const m = JSON.parse(ev.data), d = devices.get(m.device);
    if (m.kind === "added" || (m.kind === "summary" && !d)) { const had = !!d; devices.set(m.device, m.data); if (!had) route(true); return; }
    if (m.kind === "removed") return gone(m.device);
    if (m.kind === "prices") { loadPrices().then(() => { loadOverview(); panel()?.load(); }); return; }
    if (!d) return;
    if (m.kind === "summary") devices.set(m.device, m.data);
    else if (m.kind === "sample") { d.sample = m.data; d.last_ok = m.data.ts; }
    else if (m.kind === "status") { d.status = m.data.status; d.error = m.data.error; }
    if (view === "overview") {
      updateCard(m.device); liveTotals();
      if (m.kind === "summary") allEnergy.setPlugs();
      if (m.kind === "status") loadAllEvents();
      if (m.kind === "synced") { loadOverview(); allEnergy.load(); }
    } else if (view === "plug" && m.device === devId) {
      if (m.kind === "summary") showSummary(m.data);
      else if (m.kind === "sample") { showSample(m.data, d.status === "online"); pushLive(m.data); }
      else if (m.kind === "status") { setStatus(d.status, d.error); showSample(d.sample, d.status === "online"); if (d.status === "online") refreshPlug(); }
      else if (m.kind === "synced") { loadOverview(); plugEnergy.load(); loadPrices(); }
    }
  };
  es.onerror = () => {
    if (es !== mine) return;
    $("status").hidden = false; $("status").className = "pill offline"; $("status").textContent = "server lost";
    // The browser gives up after an HTTP error (e.g. the session expired), so check and start over.
    if (mine.readyState === EventSource.CLOSED) setTimeout(() => { if (es === mine) start().catch(() => mine.onerror()); }, 5000);
  };
}
async function loadDevices() {
  const list = await api("/api/devices"), before = [...devices.keys()].join("\n");
  devices.clear(); list.forEach((d) => devices.set(d.id, d));
  if (view !== "plug") $("status").hidden = true;
  if ([...devices.keys()].join("\n") !== before) route(true);
}

$("vLogin").onsubmit = async (ev) => {
  ev.preventDefault(); $("loginErr").textContent = "";
  try { await api("/api/login", { method: "POST", body: { password: $("pw").value } }); $("pw").value = ""; view = null; await start(); }
  catch (e) { $("loginErr").textContent = e.message; }
};
$("logout").onclick = async () => { try { await api("/api/logout", { method: "POST" }); } catch {} showLogin(); };

segmented($("range"), RANGES, hours, (v) => { hours = +v; store.set("kasaHours", v); loadHistory(); });
segmented($("oRange"), RANGES, oHours, (v) => { oHours = +v; store.set("kasaOverviewHours", v); loadOverview(); });

setInterval(() => { if (view === "overview" && oHours <= 1) loadOverview(); }, 15000);
setInterval(() => {
  if (view === "plug") { if (hours > 1) loadHistory(); refreshPlug(); loadOverview(); }
  else if (view === "overview") { if (oHours > 1) loadOverview(); loadAllEvents(); }
  if (panel()?.range !== "custom") panel()?.load();
}, 60000);

async function start() {
  const s = await api("/api/session");
  loginRequired = s.login_required;
  if (!s.logged_in) return showLogin();
  if (view === "login") view = null;
  await loadDevices(); await loadPrices(); route(true); connectStream();
}
$("headLogo").innerHTML = $("logo").innerHTML; // same artwork, laid out sideways by the stylesheet
start().catch((e) => { document.querySelector("header").hidden = false; $("status").hidden = false; $("status").textContent = "server lost"; toast(e.message, true); });
