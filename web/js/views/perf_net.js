// Onglet Analyse du réseau (section Performances) : test de débit Internet
// (descendant, montant, latence à vide et en charge, historique) et Wi-Fi
// (connexion en cours, signal, réseaux à proximité, encombrement des canaux).
// Python : speedtest.py, wifi.py.
import { h } from "../dom.js";
import { ico, toast, openModal } from "../ui.js";
import { fill, bytes, tag, bar } from "./cleaner_common.js";

const WIFI_EVERY = 2000;             // ms entre deux lectures de la connexion Wi-Fi
const SIGNAL_POINTS = 60;            // points de la courbe du signal (2 min)
const PHASES = {
  start: "Préparation…", meta: "Recherche du serveur…", ping: "Mesure de la latence…",
  down: "Débit descendant…", up: "Débit montant…",
};
const BANDS = [["2.4", "2,4 GHz"], ["5", "5 GHz"], ["6", "6 GHz"]];
const PALETTE = ["#9ec1ff", "#e6b660", "#7cc48f", "#c3a6f2", "#ef9ab8", "#6fd0d0", "#f0a070", "#b8d870", "#a0a8ff", "#e88"];

// ── Mise en forme ──────────────────────────
const fr = (v, digits = 1) => Number(v || 0).toLocaleString("fr-FR", { maximumFractionDigits: digits });
/** octets/s → « 112 Mbit/s » */
function mbps(bps) {
  if (bps == null) return "–";
  const m = (bps * 8) / 1e6;
  return m >= 1000 ? `${fr(m / 1000, 2)} Gbit/s` : `${fr(m, m < 10 ? 2 : m < 100 ? 1 : 0)} Mbit/s`;
}
function mbpsParts(bps) {
  if (bps == null) return ["–", "Mbit/s"];
  const m = (bps * 8) / 1e6;
  return m >= 1000 ? [fr(m / 1000, 2), "Gbit/s"] : [fr(m, m < 10 ? 2 : m < 100 ? 1 : 0), "Mbit/s"];
}
const ms = (v) => (v == null ? "–" : `${fr(v, v < 10 ? 1 : 0)} ms`);
const bandLabel = (b) => BANDS.find((x) => x[0] === b)?.[1] || "";
const LEVEL_KIND = { excellent: "ok", bon: "ok", moyen: "warn", faible: "bad", "très faible": "bad" };

function when(sec) {
  const d = new Date(sec * 1000);
  const today = new Date();
  const time = d.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === today.toDateString()) return `Aujourd'hui ${time}`;
  return `${d.toLocaleDateString("fr-FR", { day: "numeric", month: "short", year: d.getFullYear() === today.getFullYear() ? undefined : "numeric" })} ${time}`;
}

function hashColor(s) {
  let x = 0;
  for (const c of s || "?") x = (x * 31 + c.charCodeAt(0)) >>> 0;
  return PALETTE[x % PALETTE.length];
}

/** Ce que permet un débit descendant (octets/s) et une latence (ms). */
function verdict(r) {
  const down = (r.down * 8) / 1e6;
  const up = (r.up * 8) / 1e6;
  const ok = [];
  if (down >= 25) ok.push("vidéo 4K");
  else if (down >= 5) ok.push("vidéo HD");
  if (down >= 3 && up >= 3 && r.ping < 100) ok.push("visioconférence HD");
  if (r.ping < 40 && r.jitter < 15) ok.push("jeux en ligne");
  if (up >= 20) ok.push("envoi rapide de gros fichiers");
  const notes = [];
  const loaded = Math.max(r.ping_down || 0, r.ping_up || 0);
  if (loaded && loaded - r.ping > 100) {
    notes.push(`La latence passe de ${ms(r.ping)} à ${ms(loaded)} quand la connexion est chargée : appels et jeux saccadent pendant un téléchargement (« bufferbloat »). Activer la QoS ou SQM de la box peut l'éviter.`);
  }
  if (r.jitter >= 30) notes.push(`La gigue est forte (${ms(r.jitter)}) : la latence varie beaucoup, gênant pour les appels.`);
  if (down < 5) notes.push("Débit faible : les vidéos risquent de se mettre en pause.");
  return { ok, notes };
}

// ── Courbes ────────────────────────────────
function cssVar(el, name, fallback) {
  return getComputedStyle(el).getPropertyValue(name).trim() || fallback;
}

function setupCanvas(canvas) {
  const w = canvas.clientWidth;
  const hgt = canvas.clientHeight;
  if (!w || !hgt) return null;
  const dpr = window.devicePixelRatio || 1;
  const W = Math.round(w * dpr), H = Math.round(hgt * dpr);
  if (canvas.width !== W) canvas.width = W;
  if (canvas.height !== H) canvas.height = H;
  const c = canvas.getContext("2d");
  c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.clearRect(0, 0, w, hgt);
  return { c, w, hgt };
}

function grid(c, w, hgt, line, rows = 4) {
  c.strokeStyle = line;
  c.lineWidth = 1;
  c.beginPath();
  for (let i = 1; i < rows; i += 1) { const y = Math.round((hgt * i) / rows) + 0.5; c.moveTo(0, y); c.lineTo(w, y); }
  c.stroke();
}

/** Lignes (x, y) sur une échelle fixe. series : [{points: [[x, y]], color, fill, dash}] */
function drawLines(canvas, series, { xMax, yMin = 0, yMax }) {
  const g = setupCanvas(canvas);
  if (!g) return;
  const { c, w, hgt } = g;
  grid(c, w, hgt, cssVar(canvas, "--line", "rgba(255,255,255,.07)"));
  const X = (x) => (x / xMax) * w;
  const Y = (y) => hgt - 1 - Math.max(0, Math.min(1, (y - yMin) / (yMax - yMin))) * (hgt - 2);
  for (const s of series) {
    const pts = s.points;
    if (!pts.length) continue;
    c.beginPath();
    pts.forEach(([x, y], i) => (i ? c.lineTo(X(x), Y(y)) : c.moveTo(X(x), Y(y))));
    if (s.fill) {
      c.save();
      c.lineTo(X(pts[pts.length - 1][0]), hgt);
      c.lineTo(X(pts[0][0]), hgt);
      c.closePath();
      c.globalAlpha = 0.16;
      c.fillStyle = s.color;
      c.fill();
      c.restore();
      c.beginPath();
      pts.forEach(([x, y], i) => (i ? c.lineTo(X(x), Y(y)) : c.moveTo(X(x), Y(y))));
    }
    c.setLineDash(s.dash ? [4, 3] : []);
    c.strokeStyle = s.color;
    c.lineWidth = 1.5;
    c.lineJoin = "round";
    c.stroke();
  }
  c.setLineDash([]);
}

/** Canaux de 20 MHz affichés pour une bande (abscisses régulières, trous compressés). */
function axisChannels(band) {
  if (band === "2.4") return [-1, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15];
  if (band === "5") {
    const out = [];
    for (let c = 32; c <= 68; c += 4) out.push(c);
    for (let c = 96; c <= 144; c += 4) out.push(c);
    for (let c = 149; c <= 177; c += 4) out.push(c);
    return out;
  }
  const out = [];
  for (let c = 1; c <= 233; c += 4) out.push(c);
  return out;
}

/** Canaux couverts par un réseau (même calcul que wifi.span). */
function span(n) {
  const { channel: ch, band, width } = n;
  if (band === "2.4") { const half = width >= 40 ? 4 : 2; return [ch - half, ch + half]; }
  if (band === "5" && width > 20) {
    const blocks = {
      40: [[36, 40], [44, 48], [52, 56], [60, 64], [100, 104], [108, 112], [116, 120], [124, 128], [132, 136], [140, 144], [149, 153], [157, 161], [165, 169]],
      80: [[36, 48], [52, 64], [100, 112], [116, 128], [132, 144], [149, 161]],
      160: [[36, 64], [100, 128], [149, 177]],
    }[width] || [];
    const b = blocks.find(([lo, hi]) => lo <= ch && ch <= hi);
    if (b) return b;
  }
  if (band === "6" && width > 20) {
    const step = (width / 20) * 4;
    const lo = 1 + Math.floor((ch - 1) / step) * step;
    return [lo, lo + step - 4];
  }
  return [ch, ch];
}

/** Analyseur de canaux : chaque réseau est une bosse sur les canaux qu'il occupe, haute de son signal. */
function drawChannels(canvas, networks, band) {
  const g = setupCanvas(canvas);
  if (!g) return;
  const { c, w, hgt } = g;
  const padB = 18, padL = 34, padT = 16;
  const W = w - padL - 6, H = hgt - padB - padT;
  const axis = axisChannels(band);
  const pos = (ch) => {
    // position continue d'un canal sur l'axe (interpolée entre deux canaux affichés)
    let i = axis.findIndex((a) => a >= ch);
    if (i < 0) i = axis.length - 1;
    if (axis[i] === ch || i === 0) return i;
    const a = axis[i - 1], b = axis[i];
    return i - 1 + (ch - a) / (b - a);
  };
  const X = (p) => padL + (p / (axis.length - 1)) * W;
  const Y = (rssi) => padT + H - Math.max(0, Math.min(1, (rssi + 100) / 70)) * H;
  const line = cssVar(canvas, "--line", "rgba(255,255,255,.07)");
  const fg3 = cssVar(canvas, "--fg-3", "#888");
  c.font = "11px system-ui, sans-serif";
  c.lineWidth = 1;
  c.strokeStyle = line;
  c.fillStyle = fg3;
  c.textAlign = "right";
  c.textBaseline = "middle";
  for (const db of [-30, -50, -70, -90]) {
    const y = Math.round(Y(db)) + 0.5;
    c.beginPath(); c.moveTo(padL, y); c.lineTo(w - 6, y); c.stroke();
    c.fillText(`${db}`, padL - 6, y);
  }
  c.textAlign = "center";
  c.textBaseline = "top";
  const labels = band === "2.4" ? [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13]
    : band === "5" ? [36, 44, 52, 60, 100, 108, 116, 124, 132, 140, 149, 157, 165] : axis.filter((ch) => (ch - 1) % 32 === 0);
  for (const ch of labels) c.fillText(String(ch), X(pos(ch)), hgt - padB + 4);

  const nets = networks.filter((n) => n.band === band).sort((a, b) => a.rssi - b.rssi);
  const placed = [];
  for (const n of nets) {
    const [lo, hi] = span(n);
    const x0 = X(pos(lo) - (band === "2.4" ? 0 : 0.45));
    const x1 = X(pos(hi) + (band === "2.4" ? 0 : 0.45));
    const top = Y(n.rssi);
    const base = Y(-100);
    const color = hashColor(n.ssid || n.bssid);
    c.beginPath();
    if (band === "2.4") {
      // forme en cloche : le signal déborde sur les canaux voisins
      // points de contrôle placés pour que le sommet de la courbe tombe pile sur le signal
      const ctrl = (top - 0.25 * base) / 0.75;
      c.moveTo(x0, base);
      c.bezierCurveTo(x0 + (x1 - x0) * 0.3, ctrl, x0 + (x1 - x0) * 0.7, ctrl, x1, base);
    } else {
      const r = Math.min(8, (x1 - x0) / 4);
      c.moveTo(x0, base);
      c.lineTo(x0, top + r);
      c.quadraticCurveTo(x0, top, x0 + r, top);
      c.lineTo(x1 - r, top);
      c.quadraticCurveTo(x1, top, x1, top + r);
      c.lineTo(x1, base);
    }
    c.save();
    c.globalAlpha = n.connected ? 0.28 : 0.12;
    c.fillStyle = color;
    c.fill();
    c.restore();
    c.strokeStyle = color;
    c.lineWidth = n.connected ? 2.5 : 1.3;
    c.stroke();
    // nom au-dessus de la bosse, décalé s'il chevauche un autre
    const label = n.ssid || "(masqué)";
    const cx = (x0 + x1) / 2;
    const tw = c.measureText(label).width;
    let ty = top - 14;
    while (placed.some((p) => Math.abs(p.x - cx) < (p.w + tw) / 2 + 4 && Math.abs(p.y - ty) < 12)) ty -= 12;
    ty = Math.max(1, ty);
    placed.push({ x: cx, y: ty, w: tw });
    c.fillStyle = color;
    c.font = n.connected ? "600 11px system-ui, sans-serif" : "11px system-ui, sans-serif";
    c.fillText(label, cx, ty);
  }
}

// ─────────────────────────────────────────────
export function createNetPanel(ctx) {
  const { api, on } = ctx;
  let speed = { running: false };
  let history = [];
  let wifi = null;
  let scan = null;
  let scanning = false;
  let band = null;                     // bande affichée dans l'analyseur de canaux
  let active = false;
  let windowVisible = true;
  let polling = false;
  const signal = [];                   // [t, rssi]

  // ── Test de débit ────────────────────────
  const startBtn = h("button", { class: "btn primary", type: "button", onClick: () => toggleTest() });
  const serverLine = h("span", { class: "nt-server" });
  const metric = (cls, label, iconName) => {
    const value = h("span", { class: "nt-m-value" });
    const unit = h("span", { class: "nt-m-unit" });
    const sub = h("span", { class: "nt-m-sub" });
    const el = h("div", { class: `nt-metric ${cls}` },
      h("span", { class: "nt-m-label" }, ico(iconName, 13), label), h("span", { class: "nt-m-line" }, value, unit), sub);
    return { el, value, unit, sub };
  };
  const mDown = metric("down", "Descendant", "arrow-down");
  const mUp = metric("up", "Montant", "arrow-up");
  const mPing = metric("ping", "Latence", "clock");
  const mLoaded = metric("loaded", "Latence en charge", "gauge");
  const progress = h("div", { class: "nt-progress" }, h("span"));
  const phase = h("span", { class: "nt-phase" });
  const speedChart = h("canvas", { class: "nt-speed-chart" });
  const legend = h("div", { class: "pf-legend nt-legend" },
    h("span", { class: "pf-legend-item" }, h("span", { class: "pf-swatch nt-sw-down" }), "Descendant"),
    h("span", { class: "pf-legend-item" }, h("span", { class: "pf-swatch dash nt-sw-up" }), "Montant"));
  const verdictBox = h("div", { class: "nt-verdict" });
  const histBox = h("div", { class: "nt-history" });
  const speedCard = h("div", { class: "nt-card" },
    h("div", { class: "nt-card-head" }, h("span", { class: "nt-card-title" }, ico("globe", 15), "Débit Internet"),
      serverLine, h("span", { class: "head-spacer" }), startBtn),
    h("div", { class: "nt-metrics" }, mDown.el, mUp.el, mPing.el, mLoaded.el),
    h("div", { class: "nt-run" }, phase, progress),
    h("div", { class: "nt-chart-wrap" }, speedChart, legend),
    verdictBox, histBox);

  function toggleTest() {
    if (speed.running) { api.net_speed_stop(); return; }
    run("speedtest");
  }

  async function startTest() {
    if (speed.running) return;
    speed = await api.net_speed_start();
    renderSpeed();
  }

  function renderSpeed() {
    const s = speed;
    const r = s.result;
    fill(startBtn, ico(s.running ? "square" : "play", 13), s.running ? "Arrêter" : r || history.length ? "Relancer le test" : "Lancer le test");
    startBtn.classList.toggle("primary", !s.running);
    const srv = s.server || (r ? { isp: r.isp, colo: r.colo } : null) || (history[0] ? { isp: history[0].isp, colo: history[0].colo } : null);
    serverLine.textContent = srv ? [srv.isp, srv.colo ? `serveur Cloudflare ${srv.colo}` : ""].filter(Boolean).join(" · ") : "Serveurs de test de Cloudflare";

    const shown = s.running || s.phase === "done" ? s : (history[0] ? { ...history[0], series: null } : {});
    const live = s.running ? s.live : null;
    const [dv, du] = mbpsParts(s.running && s.phase === "down" ? live : shown.down);
    mDown.value.textContent = dv; mDown.unit.textContent = du;
    const [uv, uu] = mbpsParts(s.running && s.phase === "up" ? live : shown.up);
    mUp.value.textContent = uv; mUp.unit.textContent = uu;
    mDown.el.classList.toggle("live", s.running && s.phase === "down");
    mUp.el.classList.toggle("live", s.running && s.phase === "up");
    mPing.value.textContent = shown.ping == null ? "–" : fr(shown.ping, shown.ping < 10 ? 1 : 0);
    mPing.unit.textContent = "ms";
    mPing.sub.textContent = shown.jitter == null ? "" : `gigue ${ms(shown.jitter)}`;
    const loaded = [shown.ping_down, shown.ping_up].filter((v) => v != null);
    mLoaded.value.textContent = loaded.length ? fr(Math.max(...loaded), 0) : "–";
    mLoaded.unit.textContent = "ms";
    mLoaded.sub.textContent = loaded.length ? `↓ ${ms(shown.ping_down)} · ↑ ${ms(shown.ping_up)}` : "pendant les transferts";
    mDown.sub.textContent = !s.running && shown.when ? when(shown.when) : "";
    mUp.sub.textContent = !s.running && shown.bytes ? `${bytes(shown.bytes)} échangés` : "";

    phase.textContent = s.running ? PHASES[s.phase] || "" : s.phase === "error" ? s.error : s.phase === "stopped" ? "Test arrêté." : "";
    phase.classList.toggle("error", s.phase === "error");
    progress.hidden = !s.running;
    progress.firstChild.style.width = `${Math.round((s.progress || 0) * 100)}%`;

    const series = s.series;
    const hasCurve = series && (series.down.length || series.up.length);
    speedChart.parentElement.hidden = !hasCurve;
    if (hasCurve) {
      const all = [...series.down, ...series.up].map((p) => p[1]);
      const max = niceMbps(Math.max(1, ...all));
      const xMax = Math.max(8, ...series.down.map((p) => p[0]), ...series.up.map((p) => p[0]));
      drawLines(speedChart, [
        { points: series.down, color: cssVar(speedChart, "--nt-down", "#9ec1ff"), fill: true },
        { points: series.up, color: cssVar(speedChart, "--nt-up", "#7cc48f"), dash: true },
      ], { xMax, yMax: max });
      speedChart.dataset.tip = `Échelle : ${mbps(max)}`;
    }

    const res = s.running ? null : s.phase === "done" ? r : history[0];
    if (res) {
      const v = verdict(res);
      fill(verdictBox,
        v.ok.length ? h("div", { class: "nt-ok" }, ico("circle-check", 14), `Suffisant pour : ${v.ok.join(", ")}.`) : null,
        ...v.notes.map((t) => h("div", { class: "nt-note" }, ico("triangle-alert", 14), t)),
        conn(res) ? h("div", { class: "nt-conn muted", text: `Mesuré ${conn(res)}.` }) : null);
    } else fill(verdictBox);
    renderHistory();
  }

  function conn(r) {
    const c = r.connection || {};
    if (c.kind === "wifi") return `en Wi-Fi sur « ${c.ssid} »${c.band ? ` (${bandLabel(c.band)}` : ""}${c.rssi != null ? `, ${c.rssi} dBm` : ""}${c.band ? ")" : ""}`;
    if (c.kind === "wired") return `par « ${c.name} »`;
    return "";
  }

  /** Graduation ronde en octets/s au-dessus de v (1, 2, 5 × 10ⁿ Mbit/s). */
  function niceMbps(v) {
    const m = (v * 8) / 1e6;
    let unit = 1;
    while (m / unit >= 10) unit *= 10;
    for (const f of [1, 2, 5, 10]) if (f * unit >= m) return (f * unit * 1e6) / 8;
    return (10 * unit * 1e6) / 8;
  }

  function renderHistory() {
    if (!history.length) { fill(histBox); return; }
    const best = Math.max(...history.map((r) => r.down || 0), 1);
    fill(histBox,
      h("div", { class: "nt-sub-head" }, h("span", { class: "pf-extra-title", text: "Tests précédents" }), h("span", { class: "head-spacer" }),
        h("button", { class: "btn ghost sm", type: "button", onClick: clearHistory }, ico("trash-2", 13), "Effacer")),
      h("div", { class: "nt-table nt-hist" },
        h("div", { class: "nt-tr nt-th" }, ...["Date", "Connexion", "Descendant", "Montant", "Latence", "En charge"].map((t) => h("span", { text: t }))),
        ...history.slice(0, 12).map((r) => {
          const c = r.connection || {};
          const label = c.kind === "wifi" ? `Wi-Fi ${c.ssid}${c.band ? ` · ${bandLabel(c.band)}` : ""}` : c.name || r.iface || "";
          const loaded = Math.max(r.ping_down || 0, r.ping_up || 0);
          return h("div", { class: "nt-tr" },
            h("span", { class: "nt-date", text: when(r.when) }),
            h("span", { class: "nt-ellipsis", text: label, dataset: { tip: [r.isp, r.ip].filter(Boolean).join(" · ") } }),
            h("span", { class: "nt-num nt-bar-cell" }, bar((r.down || 0) / best), mbps(r.down)),
            h("span", { class: "nt-num", text: mbps(r.up) }),
            h("span", { class: "nt-num", text: ms(r.ping) }),
            h("span", { class: `nt-num${loaded && loaded - r.ping > 100 ? " nt-warn" : ""}`, text: loaded ? ms(loaded) : "–" }));
        })));
  }

  function clearHistory() {
    openModal({
      title: "Effacer les tests précédents ?",
      body: h("p", { text: `Les ${history.length} résultats enregistrés seront supprimés.` }),
      width: 420,
      actions: [{ label: "Annuler", kind: "ghost" }, { label: "Effacer", kind: "danger", icon: "trash-2", onClick: async () => {
        await api.net_speed_clear();
        history = [];
        renderSpeed();
      } }],
    });
  }

  on("net:speed", (s) => {
    const finished = speed.running && !s.running;
    speed = s;
    if (finished && s.phase === "done" && s.result) history = [s.result, ...history.filter((r) => r.when !== s.result.when)];
    if (finished && s.phase === "error") toast(s.error || "Test de débit impossible.", "error");
    renderSpeed();
  });

  // ── Wi-Fi : connexion en cours ───────────
  const wifiTitle = h("span", { class: "nt-card-title" });
  const wifiLevel = h("span");
  const wifiFacts = h("dl", { class: "pf-facts nt-facts" });
  const signalValue = h("span", { class: "nt-signal-val" });
  const signalChart = h("canvas", { class: "nt-signal-chart" });
  const wifiAdvice = h("div", { class: "nt-advice" });
  const signalBox = h("div", { class: "nt-signal" },
    h("div", { class: "nt-signal-head" }, h("span", { class: "pf-extra-title", text: "Signal" }), h("span", { class: "head-spacer" }), signalValue),
    signalChart, h("div", { class: "nt-signal-scale" }, h("span", { text: "2 minutes" }), h("span", { text: "−90 à −30 dBm" })));
  const wifiBody = h("div", { class: "nt-wifi-body" }, wifiFacts, signalBox);
  const wifiCard = h("div", { class: "nt-card" },
    h("div", { class: "nt-card-head" }, wifiTitle, wifiLevel), wifiBody, wifiAdvice);

  function renderWifi() {
    const c = wifi?.connection;
    if (!wifi) {
      fill(wifiTitle, ico("wifi", 15), "Wi-Fi");
      fill(wifiFacts, h("dd", { class: "muted", text: "Lecture…" }));
      return;
    }
    if (!wifi.available || !c || c.error) {
      fill(wifiTitle, ico("wifi-off", 15), "Wi-Fi");
      fill(wifiLevel);
      signalBox.hidden = true;
      const card = wifi.cards?.[0];
      fill(wifiFacts, h("dd", { class: "muted", text: c?.error || wifi.error
        || (!wifi.available ? "Aucune carte Wi-Fi sur ce PC." : `Pas connecté en Wi-Fi${card ? ` (${card.description} : ${card.state})` : ""}.`) }));
      fill(wifiAdvice);
      return;
    }
    signalBox.hidden = false;
    fill(wifiTitle, ico("wifi", 15), `Wi-Fi « ${c.ssid} »`);
    fill(wifiLevel, c.level ? tag(`Signal ${c.level}`, LEVEL_KIND[c.level] || "") : null);
    const where = [c.band ? bandLabel(c.band) : "", c.channel ? `canal ${c.channel}` : "", c.width ? `${c.width} MHz` : ""].filter(Boolean).join(" · ");
    const rows = [
      ["Signal", `${c.signal} %${c.rssi != null ? ` · ${c.rssi} dBm` : ""}`],
      where ? ["Fréquence", where] : null,
      c.phy ? ["Norme", c.phy] : null,
      ["Débit du lien", `↓ ${fr(c.rx, 0)} Mbit/s · ↑ ${fr(c.tx, 0)} Mbit/s`],
      ["Sécurité", `${c.auth}${c.cipher && c.cipher !== "aucun" ? ` · ${c.cipher}` : ""}`],
      ["Point d'accès", c.bssid],
      ["Carte", c.card],
    ];
    fill(wifiFacts, ...rows.filter(Boolean).flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v, dataset: k === "Débit du lien" ? { tip: "Vitesse négociée entre la carte et la box, pas le débit Internet" } : {} })]));
    signalValue.textContent = c.rssi != null ? `${c.rssi} dBm` : `${c.signal} %`;
    drawLines(signalChart, [{ points: signal.map(([t, v], i) => [i + (SIGNAL_POINTS - signal.length), v]), color: cssVar(signalChart, "--nt-down", "#9ec1ff"), fill: true }],
      { xMax: SIGNAL_POINTS - 1, yMin: -90, yMax: -30 });
    fill(wifiAdvice, ...wifiTips(c).map(([kind, text]) => h("div", { class: kind === "warn" ? "nt-note" : "nt-tip" }, ico(kind === "warn" ? "triangle-alert" : "lightbulb", 14), text)));
  }

  /** Conseils sur la connexion Wi-Fi d'après le signal, la bande et la sécurité. */
  function wifiTips(c) {
    const tips = [];
    if (c.rssi != null && c.rssi < -75) tips.push(["warn", "Le signal est faible : rapprochez-vous de la box, évitez murs et meubles entre les deux, ou ajoutez un répéteur."]);
    if (c.weak) tips.push(["warn", `La sécurité « ${c.auth} » est dépassée : choisissez WPA2 ou WPA3 dans les réglages de la box.`]);
    if (c.band === "2.4" && scan?.networks?.some((n) => n.ssid === c.ssid && n.band !== "2.4")) {
      tips.push(["tip", "Votre box émet aussi en 5 GHz : plus rapide et moins encombré à courte distance. Windows choisit la bande, vous pouvez préférer le 5 GHz dans les propriétés avancées de la carte Wi-Fi (« Bande préférée »)."]);
    }
    const rep = scan?.channels?.[c.band];
    if (rep && c.channel && c.band === "2.4") {
      const cur = rep.channels.find((r) => r.channel === c.channel);
      const best = rep.channels.find((r) => r.channel === rep.best);
      if (best && rep.best !== c.channel && (cur?.count || 0) > (best.count || 0)) {
        tips.push(["tip", `Le canal ${c.channel} est partagé avec ${cur ? cur.count : "d'autres"} réseau(x) voisin(s) ; le canal ${rep.best} l'est moins. Le canal se règle dans l'interface de la box.`]);
      }
    }
    return tips;
  }

  // ── Wi-Fi : réseaux à proximité ──────────
  const scanBtn = h("button", { class: "btn sm", type: "button", onClick: () => run("scan") });
  const bandTabs = h("div", { class: "segmented nt-bands" });
  const chanChart = h("canvas", { class: "nt-chan-chart" });
  const chanAdvice = h("div", { class: "nt-chan-advice" });
  const netList = h("div", { class: "nt-table nt-nets" });
  const scanInfo = h("span", { class: "nt-server" });
  const netsCard = h("div", { class: "nt-card" },
    h("div", { class: "nt-card-head" }, h("span", { class: "nt-card-title" }, ico("network", 15), "Réseaux à proximité"), scanInfo,
      h("span", { class: "head-spacer" }), bandTabs, scanBtn),
    h("div", { class: "nt-chan-wrap" }, chanChart), chanAdvice, netList);

  async function doScan() {
    if (scanning) return;
    scanning = true;
    renderScan();
    try {
      scan = await api.net_scan();
      if (scan?.error) toast(scan.error, "error");
    } catch (e) {
      scan = { networks: [], error: String(e) };
    } finally {
      scanning = false;
    }
    const own = scan?.networks?.find((n) => n.connected);
    if (!band || !scan.networks.some((n) => n.band === band)) band = own?.band || scan.networks[0]?.band || "2.4";
    renderScan();
    renderWifi();
  }

  function renderScan() {
    fill(scanBtn, ico(scanning ? "loader-circle" : "refresh-cw", 13), scanning ? "Analyse…" : scan ? "Réanalyser" : "Analyser");
    scanBtn.disabled = scanning;
    scanBtn.classList.toggle("spinning", scanning);
    const nets = scan?.networks || [];
    scanInfo.textContent = scan?.at ? `${nets.length} point${nets.length > 1 ? "s" : ""} d'accès · ${new Date(scan.at * 1000).toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" })}` : "";
    const bands = BANDS.filter(([b]) => nets.some((n) => n.band === b));
    fill(bandTabs, ...bands.map(([b, label]) => h("button", { type: "button", class: b === band ? "active" : "",
      onClick: () => { band = b; renderScan(); } }, `${label} (${nets.filter((n) => n.band === b).length})`)));
    bandTabs.hidden = bands.length < 2;
    chanChart.parentElement.hidden = !nets.length;
    if (!nets.length) {
      fill(chanAdvice);
      fill(netList, h("div", { class: "muted nt-empty", text: scanning ? "Analyse des canaux Wi-Fi (quelques secondes)…" : scan?.error || (scan ? "Aucun réseau Wi-Fi trouvé." : "") }));
      return;
    }
    drawChannels(chanChart, nets, band);
    renderChanAdvice();
    const shown = nets.filter((n) => n.band === band);
    fill(netList,
      h("div", { class: "nt-tr nt-th" }, ...["Réseau", "Signal", "Canal", "Largeur", "Norme", "Sécurité"].map((t) => h("span", { text: t }))),
      ...shown.map((n) => h("div", { class: `nt-tr${n.connected ? " connected" : ""}`, dataset: { tip: `${n.bssid} · ${n.freq} MHz` } },
        h("span", { class: "nt-ssid" }, h("span", { class: "nt-dot", style: { background: hashColor(n.ssid || n.bssid) } }),
          h("span", { class: `nt-ellipsis${n.ssid ? "" : " muted"}`, text: n.ssid || "(réseau masqué)" }),
          n.connected ? tag("connecté", "ok") : null),
        h("span", { class: "nt-num nt-bar-cell" }, bar((n.rssi + 100) / 70, n.rssi >= -67 ? "good" : n.rssi >= -80 ? "mid" : "low"), `${n.rssi} dBm`),
        h("span", { class: "nt-num", text: String(n.channel) }),
        h("span", { class: "nt-num", text: `${n.width} MHz` }),
        h("span", { class: "nt-ellipsis", text: (n.phy || "").replace(/ \(.*\)/, "") }),
        h("span", {}, n.security === "Ouvert" || n.security === "WEP" || n.security === "WPA" ? tag(n.security, "warn") : n.security))));
  }

  function renderChanAdvice() {
    const rep = scan?.channels?.[band];
    if (!rep || band === "6") { fill(chanAdvice); return; }
    const own = scan.networks.find((n) => n.connected && n.band === band);
    const cur = own ? rep.channels.find((r) => r.channel === own.channel) : null;
    const best = rep.channels.find((r) => r.channel === rep.best);
    const others = scan.networks.filter((n) => n.band === band && n.ssid !== scan.own).length;
    const parts = [];
    if (!others) {
      fill(chanAdvice, ico("info", 14), h("span", { text: `Aucun réseau voisin en ${bandLabel(band)} : pas d'encombrement.` }));
      return;
    }
    parts.push(`${others} réseau${others > 1 ? "x" : ""} voisin${others > 1 ? "s" : ""} en ${bandLabel(band)}.`);
    if (best) {
      const free = best.count === 0;
      parts.push(`Canal le moins encombré : ${rep.best}${free ? " (libre)" : ""}${best.dfs ? " — canal DFS, la box peut devoir en changer si elle détecte un radar" : ""}.`);
    }
    if (own && cur) parts.push(cur.count ? `Votre réseau (canal ${own.channel}) le partage avec ${cur.count} autre${cur.count > 1 ? "s" : ""}.` : `Votre réseau (canal ${own.channel}) n'est gêné par aucun voisin.`);
    if (band === "2.4") parts.push("En 2,4 GHz, seuls les canaux 1, 6 et 11 ne se chevauchent pas.");
    fill(chanAdvice, ico("info", 14), h("span", { text: parts.join(" ") }));
  }

  // ── Lecture régulière du Wi-Fi ───────────
  const sleep = (t) => new Promise((r) => setTimeout(r, t));
  async function pollWifi() {
    if (polling) return;
    polling = true;
    try {
      while (active && windowVisible) {
        try {
          wifi = await api.net_wifi();
          const c = wifi?.connection;
          if (c && !c.error) {
            signal.push([Date.now(), c.rssi != null ? c.rssi : c.signal / 2 - 100]);
            if (signal.length > SIGNAL_POINTS) signal.splice(0, signal.length - SIGNAL_POINTS);
          }
          renderWifi();
        } catch (e) {
          console.warn("net_wifi", e);
        }
        await sleep(WIFI_EVERY);
      }
    } finally {
      polling = false;
    }
  }

  on("window:hidden", () => { windowVisible = false; });
  on("window:shown", () => { if (!windowVisible) { windowVisible = true; if (active) pollWifi(); } });

  // Courbes redessinées à la bonne taille quand la largeur change (pas la hauteur : le rendu la modifie)
  let lastWidth = 0;
  const resize = new ResizeObserver((entries) => {
    const w = Math.round(entries[0].contentRect.width);
    if (w === lastWidth) return;
    lastWidth = w;
    renderSpeed(); renderWifi(); if (scan) renderScan();
  });

  const el = h("div", { class: "cl-panel pf nt" }, speedCard, wifiCard, netsCard);
  resize.observe(el);
  renderSpeed();
  renderWifi();
  renderScan();

  let loaded = false;
  async function load() {
    if (loaded) return;
    loaded = true;
    const [st, hist] = await Promise.all([api.net_speed_state(), api.net_speed_history()]);
    history = hist || [];
    if (st?.running || st?.phase) speed = st;
    renderSpeed();
    if (!scan && !scanning) doScan();
  }

  function run(action) {
    if (action === "speedtest") startTest();
    else if (action === "scan") doScan();
  }

  return {
    el,
    actions: [],
    async onShow() {
      active = true;
      pollWifi();
      await load();
    },
    onHide() { active = false; },
    onWindowShown() { if (active) pollWifi(); },
    run,
  };
}
