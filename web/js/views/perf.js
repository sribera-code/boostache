// Section Performances : processeur, mémoire, disques, réseau et cartes
// graphiques en direct (60 dernières secondes), et applications ouvertes comme
// dans le Gestionnaire des tâches (perf.py, gpu.py).
import { h, debounce } from "../dom.js";
import { ico, iconButton, toast, openModal, openMenu, openMenuBelow } from "../ui.js";
import { fill, bytes, num, count, appIcon, iconLoader, explainPopover } from "./cleaner_common.js";
import { createNetPanel } from "./perf_net.js";

const HISTORY = 60;
const POLL_MS = 1000;
const CONN_EVERY = 3;                 // connexions relues toutes les N lectures (détail Réseau)
const CARDS = [
  ["cpu", "Processeur", "cpu"],
  ["mem", "Mémoire", "memory-stick"],
  ["disk", "Disques", "hard-drive"],
  ["net", "Réseau", "network"],
];
const KINDS = [
  ["apps", "Applications"],
  ["background", "Processus en arrière-plan"],
  ["windows", "Processus Windows"],
];
const COLS = [["name", "Nom"], ["cpu", "Processeur"], ["mem", "Mémoire"], ["io", "Disque"], ["gpu", "GPU"]];
const isGpu = (id) => /^gpu\d+$/.test(id || "");

// Moteurs des cartes graphiques : nom français, et ceux toujours montrés (dans l'ordre)
const ENGINES = {
  "3D": "3D", Copy: "Copie", VideoDecode: "Décodage vidéo", VideoEncode: "Encodage vidéo",
  VideoProcessing: "Traitement vidéo", Compute: "Calcul", Cuda: "CUDA", Graphics: "Graphismes",
  LegacyOverlay: "Superposition", Overlay: "Superposition", Security: "Sécurité", VR: "Réalité virtuelle",
  OFA: "Flux optique", Crypto: "Chiffrement",
};
const MAIN_ENGINES = ["3D", "Copy", "VideoDecode", "VideoEncode"];
function engineLabel(t) {
  const m = /^(.*?)(?:_(\d+))?$/.exec(t);
  const base = ENGINES[m[1]] || m[1].replace(/([a-z])([A-Z])/g, "$1 $2");
  return m[2] && m[2] !== "0" ? `${base} ${m[2]}` : base;
}

// ── Mise en forme ──────────────────────────
const fr = (v, digits = 1) => Number(v || 0).toLocaleString("fr-FR", { maximumFractionDigits: digits });
const pct = (v) => `${fr(v, v < 10 ? 1 : 0)} %`;

function rate(n) {
  n = Math.max(0, n || 0);
  if (n < 1024) return `${Math.round(n)} o/s`;
  return `${bytes(Math.round(n))}/s`;
}

function uptime(bootSec) {
  let s = Math.max(0, Math.floor(Date.now() / 1000 - bootSec));
  const d = Math.floor(s / 86400); s -= d * 86400;
  const hh = String(Math.floor(s / 3600)).padStart(2, "0"); s %= 3600;
  const mm = String(Math.floor(s / 60)).padStart(2, "0");
  const ss = String(s % 60).padStart(2, "0");
  return `${d ? `${d} j ` : ""}${hh}:${mm}:${ss}`;
}

/** Plus petite graduation « ronde » (1, 2, 5 × 1 024ⁿ) au-dessus de v. */
function niceMax(v, min) {
  const m = Math.max(v || 0, min);
  let unit = 1;
  while (m / unit >= 1024) unit *= 1024;
  for (const f of [1, 2, 5, 10, 20, 50, 100, 200, 500, 1000]) if (f * unit >= m) return f * unit;
  return 1024 * unit;
}

/** Arguments d'une ligne de commande, sans l'exécutable (déjà le nom du groupe). */
function args(cmdline) {
  const s = (cmdline || "").trim();
  const end = s.startsWith('"') ? s.indexOf('"', 1) + 1 : s.indexOf(" ");
  return end > 0 ? s.slice(end).trim() : "";
}

const CHROMIUM_TYPES = {
  renderer: "Onglet, extension ou fenêtre (rendu)", "gpu-process": "Carte graphique", "crashpad-handler": "Rapports de plantage",
  "broker": "Intermédiaire", "ppapi": "Module externe", "extension": "Extension",
};
const UTILITY_TYPES = [
  ["network", "Service réseau"], ["storage", "Service de stockage"], ["audio", "Service audio"],
  ["video_capture", "Caméra"], ["data_decoder", "Décodage de données"], ["unzip", "Décompression"],
  ["print", "Impression"], ["proxy_resolver", "Résolution du proxy"], ["edge_", "Service Edge"],
];

/** Rôle d'un processus d'après sa ligne de commande : type Chromium/Electron,
 *  service d'un svchost, sinon ses arguments. */
function role(cmdline) {
  const a = args(cmdline);
  const type = /--type=([\w-]+)/.exec(a)?.[1];
  if (type === "utility") {
    const sub = (/--utility-sub-type=([\w.]+)/.exec(a)?.[1] || "").toLowerCase();
    const hit = UTILITY_TYPES.find(([k]) => sub.includes(k));
    return hit ? hit[1] : `Service${sub ? ` ${sub.split(".")[0]}` : ""}`;
  }
  if (type) return CHROMIUM_TYPES[type] || type;
  if (/--(?:user-data-dir|profile-directory|flag-switches|no-startup-window|origin-trial)/.test(a) || a === "") return a ? "Processus principal" : "";
  const svc = /(?:^|\s)-s\s+(\S+)/.exec(a)?.[1];
  if (svc) return `Service ${svc}`;
  const group = /(?:^|\s)-k\s+(\S+)/.exec(a)?.[1];
  if (group) return `Services ${group}`;
  return a;
}

const sum = (obj, i) => Object.values(obj || {}).reduce((a, v) => a + (v[i] || 0), 0);

// ── Courbes (canvas) ───────────────────────
function cssVar(el, name, fallback) {
  return getComputedStyle(el).getPropertyValue(name).trim() || fallback;
}

/** Courbe des 60 dernières secondes, calée à droite. series : [{values, color, fill, dash}] */
function drawChart(canvas, series, { max = 100, grid = true } = {}) {
  const w = canvas.clientWidth;
  const hgt = canvas.clientHeight;
  if (!w || !hgt) return;
  const dpr = window.devicePixelRatio || 1;
  const W = Math.round(w * dpr);
  const H = Math.round(hgt * dpr);
  if (canvas.width !== W) canvas.width = W;
  if (canvas.height !== H) canvas.height = H;
  const c = canvas.getContext("2d");
  c.setTransform(dpr, 0, 0, dpr, 0, 0);
  c.clearRect(0, 0, w, hgt);
  if (grid) {
    c.strokeStyle = cssVar(canvas, "--line", "rgba(255,255,255,.07)");
    c.lineWidth = 1;
    c.beginPath();
    for (let i = 1; i < 4; i += 1) { const y = Math.round((hgt * i) / 4) + 0.5; c.moveTo(0, y); c.lineTo(w, y); }
    for (let i = 1; i < 6; i += 1) { const x = Math.round((w * i) / 6) + 0.5; c.moveTo(x, 0); c.lineTo(x, hgt); }
    c.stroke();
  }
  const step = w / (HISTORY - 1);
  for (const s of series) {
    const vals = s.values;
    if (!vals.length) continue;
    const x0 = w - (vals.length - 1) * step;
    const y = (v) => hgt - 1 - Math.max(0, Math.min(1, (v || 0) / max)) * (hgt - 2);
    c.beginPath();
    vals.forEach((v, i) => { const x = x0 + i * step; if (i) c.lineTo(x, y(v)); else c.moveTo(x, y(v)); });
    if (s.fill) {
      c.save();
      c.lineTo(w, hgt);
      c.lineTo(x0, hgt);
      c.closePath();
      c.globalAlpha = 0.16;
      c.fillStyle = s.color;
      c.fill();
      c.restore();
      c.beginPath();
      vals.forEach((v, i) => { const x = x0 + i * step; if (i) c.lineTo(x, y(v)); else c.moveTo(x, y(v)); });
    }
    c.setLineDash(s.dash ? [4, 3] : []);
    c.strokeStyle = s.color;
    c.lineWidth = 1.5;
    c.lineJoin = "round";
    c.stroke();
  }
  c.setLineDash([]);
}

const TABS = [
  ["monitor", "Moniteur", "gauge", createPerfPanel],
  ["net", "Analyse du réseau", "wifi", createNetPanel],
];

/** Section Performances : onglets Moniteur (Gestionnaire des tâches) et Analyse du réseau (débit, Wi-Fi). */
export function createPerfView(ctx) {
  const { store } = ctx;
  let current = TABS.some((t) => t[0] === store.settings.perf_tab) ? store.settings.perf_tab : "monitor";
  let visible = false;
  const panels = new Map();
  const tabs = h("div", { class: "segmented cl-tabs", role: "tablist" }, ...TABS.map(([id, label, icon]) => h("button", {
    type: "button", role: "tab", dataset: { tab: id, tip: label }, "aria-label": label, onClick: () => show(id),
  }, ico(icon, 14), h("span", { class: "cl-tab-label", text: label }))));
  const actions = h("div", { class: "cl-head-actions" });
  const body = h("div", { class: "cl-body" });
  const el = h("section", { class: "pf-view cl", tabindex: "-1" },
    h("header", { class: "view-head cl-head" }, h("span", { class: "view-title", text: "Performances" }), tabs,
      h("span", { class: "head-spacer" }), actions),
    body);

  function panel(id) {
    if (!panels.has(id)) {
      const p = TABS.find((t) => t[0] === id)[3](ctx);
      panels.set(id, p);
      body.append(p.el);
    }
    return panels.get(id);
  }

  function show(id, save = true) {
    if (current !== id && visible) panels.get(current)?.onHide?.();
    current = id;
    for (const b of tabs.children) {
      b.classList.toggle("active", b.dataset.tab === id);
      b.setAttribute("aria-selected", b.dataset.tab === id ? "true" : "false");
    }
    const p = panel(id);
    for (const [pid, x] of panels) x.el.hidden = pid !== id;
    fill(actions, ...(p.actions || []));
    if (visible) p.onShow?.();
    if (save && store.settings.perf_tab !== id) ctx.saveSetting("perf_tab", id);
  }
  show(current, false);

  return {
    el,
    onShow() { visible = true; panels.get(current)?.onShow?.(); },
    onHide() { visible = false; panels.get(current)?.onHide?.(); },
    onWindowShown: () => panels.get(current)?.onWindowShown?.(),
    focus() { el.focus({ preventScroll: true }); },
    reveal(target) {
      if (target?.tab && TABS.some((t) => t[0] === target.tab)) show(target.tab);
      if (target?.action) panels.get(current)?.run?.(target.action);
    },
  };
}

function createPerfPanel(ctx) {
  const { api, on, store } = ctx;
  let info = null;
  let hist = [];
  let lastSeq = 0;
  let procs = null;
  let procsSeq = 0;
  let conns = null;
  let selected = ["cpu", "mem", "disk", "net"].includes(store.settings.perf_card) || isGpu(store.settings.perf_card)
    ? store.settings.perf_card : "cpu";
  let detailOpen = store.settings.perf_card !== "";
  let paused = false;
  let active = false;
  let windowVisible = true;
  let looping = false;
  let polls = 0;
  let infoAt = 0;
  let query = "";
  let sort = { col: "mem", dir: -1 };
  const collapsedKinds = new Set(["windows"]);
  const expanded = new Set();
  const details = new Map();          // pid → {cmdline, user}
  const icon = iconLoader((paths) => api.perf_icons(paths));

  // ── Tuiles ───────────────────────────────
  const cards = new Map();
  function makeCard(id, label, iconName) {
    const value = h("span", { class: "pf-card-value" });
    const sub = h("span", { class: "pf-card-sub" });
    const spark = h("canvas", { class: "pf-spark" });
    const el = h("button", { class: `pf-card pf-${isGpu(id) ? "gpu" : id}`, type: "button", dataset: { card: id }, onClick: () => select(id, true) },
      h("span", { class: "pf-card-head" }, ico(iconName, 14), h("span", { class: "pf-card-title", text: label }),
        h("span", { class: "pf-card-chev" }, ico("chevron-down", 13))),
      value, sub, spark);
    cards.set(id, { el, value, sub, spark });
    return el;
  }
  const cardsBox = h("div", { class: "pf-cards" }, ...CARDS.map(([id, label, iconName]) => makeCard(id, label, iconName)));

  /** Une tuile par carte graphique (GPU 0, GPU 1…), après les quatre autres. */
  function syncGpuCards() {
    const gpus = info?.gpus || [];
    const ids = new Set(gpus.map((g) => g.id));
    for (const id of [...cards.keys()]) if (isGpu(id) && !ids.has(id)) { cards.get(id).el.remove(); cards.delete(id); }
    for (const g of gpus) if (!cards.has(g.id)) cardsBox.append(makeCard(g.id, `GPU ${g.index}`, "gpu"));
    cardsBox.style.setProperty("--pf-n", String(cards.size));
    cardsBox.classList.toggle("many", cards.size > 4);
    el.classList.toggle("pf-no-gpu", !gpus.length);
    select(isGpu(selected) && !ids.has(selected) ? "cpu" : selected);
    renderProcs();
  }

  // ── Détail de la tuile choisie ───────────
  const dTitle = h("span", { class: "pf-d-title" });
  const dSub = h("span", { class: "pf-d-sub" });
  const dScale = h("span", { class: "pf-d-scale" });
  const chart = h("canvas", { class: "pf-chart" });
  const legend = h("div", { class: "pf-legend" });
  const facts = h("dl", { class: "pf-facts" });
  const extra = h("div", { class: "pf-extra" });
  const detail = h("div", { class: "pf-detail" },
    h("div", { class: "pf-d-head" }, dTitle, dSub, h("span", { class: "head-spacer" }), dScale),
    h("div", { class: "pf-chart-wrap" }, chart, h("span", { class: "pf-chart-t", text: "60 secondes" }), h("span", { class: "pf-chart-0", text: "0" })),
    legend, h("div", { class: "pf-d-body" }, facts, extra));

  // ── Applications ─────────────────────────
  const search = h("input", { class: "field cl-search", type: "search", placeholder: "Rechercher une application…",
    onInput: debounce(() => { query = search.value.trim().toLowerCase(); renderProcs(); }, 120) });
  const procSummary = h("span", { class: "pf-proc-sum" });
  const thead = h("div", { class: "pf-row pf-thead" }, ...COLS.map(([id, label]) => h("button", {
    type: "button", class: `pf-th pf-c-${id}`, dataset: { col: id },
    onClick: () => { sort = sort.col === id ? { col: id, dir: -sort.dir } : { col: id, dir: id === "name" ? 1 : -1 }; renderProcs(true); },
  }, h("span", { class: "pf-th-total" }), h("span", { class: "pf-th-label" }, label, h("span", { class: "pf-th-arrow" })))), h("span"));
  const rowsBox = h("div", { class: "pf-rows" });
  const procBox = h("div", { class: "pf-procs" },
    h("div", { class: "cl-toolbar pf-proc-bar" }, search, h("span", { class: "head-spacer" }), procSummary), thead, rowsBox);

  const pausedTag = h("span", { class: "cl-tag warn pf-paused", text: "En pause", hidden: true });
  const el = h("div", { class: "cl-panel pf" }, cardsBox, detail, procBox);
  const pauseBtn = h("button", { class: "btn ghost sm", type: "button", onClick: () => setPaused(!paused) });
  renderPauseBtn();

  function renderPauseBtn() {
    fill(pauseBtn, ico(paused ? "play" : "pause", 13), paused ? "Reprendre" : "Pause");
    pauseBtn.dataset.tip = paused ? "Reprendre les mesures" : "Figer les courbes et la liste";
    pausedTag.hidden = !paused;
  }

  async function setPaused(on) {
    paused = await api.perf_pause(on);
    renderPauseBtn();
  }

  // ── Lecture régulière ────────────────────
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  async function loop() {
    if (looping) return;
    looping = true;
    try {
      while (active && windowVisible) {
        try {
          const r = await api.perf_poll(lastSeq, procsSeq);
          apply(r);
          polls += 1;
          if (selected === "net" && detailOpen && (polls % CONN_EVERY === 1 || !conns)) loadConnections();
        } catch (e) {
          console.warn("perf_poll", e);
        }
        await sleep(POLL_MS);
      }
    } finally {
      looping = false;
    }
  }

  function apply(r) {
    if (!r) return;
    if (r.paused !== paused) { paused = r.paused; renderPauseBtn(); }
    if (r.samples?.length) {
      for (const s of r.samples) hist.push(s);
      if (hist.length > HISTORY) hist = hist.slice(-HISTORY);
      lastSeq = hist[hist.length - 1].seq;
      checkInterfaces(hist[hist.length - 1]);
      renderLive();
    }
    if (r.procs) {
      procs = r.procs;
      procsSeq = r.procs.seq;
      renderProcs();
    }
  }

  async function loadInfo() {
    infoAt = Date.now();
    info = await api.perf_info();
    syncGpuCards();
  }

  /** Carte réseau apparue (Wi-Fi connecté…) : informations relues. */
  function checkInterfaces(s) {
    if (!info || Date.now() - infoAt < 10000) return;
    const known = new Set(info.interfaces.map((i) => i.name));
    const names = Object.keys(s.net || {});
    const gpus = Object.keys(s.gpu || {}).sort().join("|");
    if (names.length !== known.size || names.some((n) => !known.has(n))
      || gpus !== (info.gpus || []).map((g) => g.id).sort().join("|")) loadInfo();
  }

  async function loadConnections() {
    try {
      conns = await api.perf_connections();
    } catch {
      conns = [];
    }
    if (selected === "net") renderExtra(hist[hist.length - 1]);
  }

  // ── Rendu des mesures ────────────────────
  const series = (fn) => hist.map(fn);
  const color = (id) => cssVar(el, `--pf-${id}`, "#9ec1ff");

  function renderLive() {
    const s = hist[hist.length - 1];
    if (!s) {
      for (const c of cards.values()) { c.value.textContent = "…"; c.sub.textContent = ""; }
      return;
    }
    const memTotal = s.mem.total || info?.mem_total || 1;
    const rx = sum(s.net, 0), tx = sum(s.net, 1);
    const rd = sum(s.disk, 0), wr = sum(s.disk, 1);
    const ifaces = info?.interfaces || [];

    // Tuiles
    setCard("cpu", pct(s.cpu), info ? `${count(info.cpu.logical, "processeur logique", "processeurs logiques")}` : "",
      [{ values: series((x) => x.cpu), color: color("cpu"), fill: true }], 100);
    setCard("mem", pct((s.mem.used / memTotal) * 100), `${bytes(s.mem.used)} sur ${bytes(memTotal)}`,
      [{ values: series((x) => x.mem.used), color: color("mem"), fill: true }], memTotal);
    const diskMax = niceMax(Math.max(...series((x) => sum(x.disk, 0) + sum(x.disk, 1))), 1024 * 1024);
    setCard("disk", rate(rd + wr), `Lecture ${rate(rd)} · Écriture ${rate(wr)}`,
      [{ values: series((x) => sum(x.disk, 0) + sum(x.disk, 1)), color: color("disk"), fill: true }], diskMax);
    const netMax = niceMax(Math.max(...series((x) => Math.max(sum(x.net, 0), sum(x.net, 1)))), 100 * 1024);
    setCard("net", `↓ ${rate(rx)}`, `↑ ${rate(tx)}${ifaces.length ? ` · ${ifaces.map((i) => i.name).join(", ")}` : ""}`,
      [{ values: series((x) => sum(x.net, 0)), color: color("net"), fill: true },
        { values: series((x) => sum(x.net, 1)), color: color("net"), dash: true }], netMax);
    for (const g of info?.gpus || []) {
      const v = s.gpu?.[g.id];
      setCard(g.id, v ? pct(v.u) : "–", g.name, [{ values: series((x) => x.gpu?.[g.id]?.u || 0), color: color("gpu"), fill: true }], 100);
    }

    // Détail
    if (!detailOpen) return;
    if (isGpu(selected)) {
      renderGpu(s);
      renderExtra(s);
      return;
    }
    const d = {
      cpu: () => {
        dTitle.textContent = "Processeur";
        dSub.textContent = info?.cpu.name || "";
        dScale.textContent = "100 %";
        drawChart(chart, [{ values: series((x) => x.cpu), color: color("cpu"), fill: true }], { max: 100 });
        fill(legend);
        setFacts([
          ["Utilisation", pct(s.cpu)],
          info?.cpu.mhz ? ["Vitesse de base", `${fr(info.cpu.mhz / 1000, 2)} GHz`] : null,
          info ? ["Cœurs", `${info.cpu.cores} (${count(info.cpu.logical, "processeur logique", "processeurs logiques")})`] : null,
          ["Processus", num(s.mem.processes)], ["Threads", num(s.mem.threads)], ["Handles", num(s.mem.handles)],
          info ? ["Allumé depuis", uptime(info.boot)] : null,
        ]);
      },
      mem: () => {
        dTitle.textContent = "Mémoire";
        dSub.textContent = `${bytes(memTotal)} au total`;
        dScale.textContent = bytes(memTotal);
        drawChart(chart, [{ values: series((x) => x.mem.used), color: color("mem"), fill: true }], { max: memTotal });
        fill(legend);
        setFacts([
          ["Utilisée", `${bytes(s.mem.used)} (${pct((s.mem.used / memTotal) * 100)})`],
          ["Disponible", bytes(s.mem.avail)],
          s.mem.commit ? ["Validée", `${bytes(s.mem.commit)} sur ${bytes(s.mem.commit_limit)}`] : null,
          s.mem.cached ? ["En cache", bytes(s.mem.cached)] : null,
          s.mem.paged ? ["Réserve paginée", bytes(s.mem.paged)] : null,
          s.mem.nonpaged ? ["Réserve non paginée", bytes(s.mem.nonpaged)] : null,
        ]);
      },
      disk: () => {
        dTitle.textContent = "Disques";
        dSub.textContent = (info?.disks || []).map((x) => x.label).join(" · ");
        dScale.textContent = rate(diskMax);
        drawChart(chart, [
          { values: series((x) => sum(x.disk, 0)), color: color("disk"), fill: true },
          { values: series((x) => sum(x.disk, 1)), color: color("write"), dash: true },
        ], { max: diskMax });
        setLegend([["Lecture", color("disk")], ["Écriture", color("write"), true]]);
        setFacts([["Lecture", rate(rd)], ["Écriture", rate(wr)]]);
      },
      net: () => {
        dTitle.textContent = "Réseau";
        dSub.textContent = ifaces.map((i) => i.name).join(" · ") || "Aucune carte réseau active";
        dScale.textContent = rate(netMax);
        drawChart(chart, [
          { values: series((x) => sum(x.net, 0)), color: color("net"), fill: true },
          { values: series((x) => sum(x.net, 1)), color: color("net"), dash: true },
        ], { max: netMax });
        setLegend([["Réception", color("net")], ["Envoi", color("net"), true]]);
        setFacts([["Réception", rate(rx)], ["Envoi", rate(tx)]]);
      },
    };
    d[selected]();
    renderExtra(s);
  }

  function renderGpu(s) {
    const g = (info?.gpus || []).find((x) => x.id === selected);
    if (!g) return;
    const v = s.gpu?.[g.id] || { u: 0, d: 0, s: 0, e: {} };
    dTitle.textContent = `GPU ${g.index}`;
    dSub.textContent = g.name;
    dScale.textContent = "100 %";
    drawChart(chart, [{ values: series((x) => x.gpu?.[g.id]?.u || 0), color: color("gpu"), fill: true }], { max: 100 });
    fill(legend);
    const mem = (used, total) => (total ? `${bytes(used)} sur ${bytes(total)}` : bytes(used));
    setFacts([
      ["Utilisation", pct(v.u)],
      g.dedicated || v.d ? ["Mémoire dédiée", mem(v.d, g.dedicated)] : null,
      ["Mémoire partagée", mem(v.s, g.shared)],
      g.dedicated || v.d ? ["Mémoire du GPU", mem(v.d + v.s, g.dedicated + g.shared)] : null,
    ]);
  }

  function setCard(id, value, sub, ser, max) {
    const c = cards.get(id);
    if (!c) return;
    c.value.textContent = value;
    c.sub.textContent = sub;
    drawChart(c.spark, ser, { max, grid: false });
  }

  function setFacts(rows) {
    fill(facts, ...rows.filter(Boolean).flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })]));
  }

  function setLegend(items) {
    fill(legend, ...items.map(([label, c, dash]) => h("span", { class: "pf-legend-item" },
      h("span", { class: `pf-swatch${dash ? " dash" : ""}`, style: dash ? { borderColor: c } : { background: c } }), label)));
  }

  // Processeurs logiques (mini-courbes), disques, cartes réseau, applications connectées
  const coreCanvases = [];
  let engineSig = "";
  function renderExtra(s) {
    if (!s) return;
    if (isGpu(selected)) {
      renderGpuExtra(s);
      return;
    }
    engineSig = "";
    if (selected === "cpu") {
      const n = s.cores.length;
      if (coreCanvases.length !== n || !extra.querySelector(".pf-cores")) {
        coreCanvases.length = 0;
        const grid = h("div", { class: "pf-cores" });
        for (let i = 0; i < n; i += 1) {
          const cv = h("canvas", { class: "pf-core-chart" });
          const val = h("span", { class: "pf-core-val" });
          coreCanvases.push({ cv, val });
          grid.append(h("div", { class: "pf-core" }, h("span", { class: "pf-core-head" }, h("span", { text: `Processeur ${i}` }), val), cv));
        }
        fill(extra, h("div", { class: "pf-extra-title", text: "Processeurs logiques" }), grid);
      }
      coreCanvases.forEach(({ cv, val }, i) => {
        val.textContent = pct(s.cores[i] || 0);
        drawChart(cv, [{ values: series((x) => x.cores[i] || 0), color: color("cpu"), fill: true }], { max: 100, grid: false });
      });
      return;
    }
    coreCanvases.length = 0;
    if (selected === "mem") {
      const total = s.mem.total || 1;
      const used = s.mem.used;
      const cached = Math.min(s.mem.cached || 0, s.mem.avail);
      const free = Math.max(0, total - used - cached);
      const seg = (cls, v, label) => h("span", { class: `pf-mem-seg ${cls}`, style: { flexGrow: v / total },
        dataset: { tip: `${label} : ${bytes(v)}` } });
      const top = (procs?.groups || []).slice().sort((a, b) => b.mem - a.mem).slice(0, 6);
      fill(extra,
        h("div", { class: "pf-extra-title", text: "Composition" }),
        h("div", { class: "pf-mem-bar" }, seg("used", used, "Utilisée"), seg("cached", cached, "En cache"), seg("free", free, "Libre")),
        h("div", { class: "pf-legend" },
          ...[["Utilisée", "used"], ["En cache", "cached"], ["Libre", "free"]].map(([l, c]) => h("span", { class: "pf-legend-item" },
            h("span", { class: `pf-swatch block ${c}` }), l))),
        top.length ? h("div", { class: "pf-extra-title", text: "Les plus gourmandes" }) : null,
        ...top.map((g) => topRow(g, bytes(g.mem), g.mem / total)));
      return;
    }
    if (selected === "disk") {
      const rows = (info?.disks || []).map((dk) => {
        const v = s.disk[dk.id] || [0, 0, 0];
        return h("div", { class: "pf-dev" },
          h("span", { class: "pf-dev-name" }, ico("hard-drive", 14), dk.label),
          h("span", { class: "pf-dev-val", text: `Lecture ${rate(v[0])}` }),
          h("span", { class: "pf-dev-val", text: `Écriture ${rate(v[1])}` }),
          h("span", { class: "pf-dev-val", dataset: { tip: "Part du temps où le disque a travaillé (approximative)" }, text: `Activité ${pct(v[2])}` }));
      });
      const top = (procs?.groups || []).filter((g) => g.io > 0).sort((a, b) => b.io - a.io).slice(0, 6);
      const max = top[0]?.io || 1;
      fill(extra, h("div", { class: "pf-extra-title", text: "Disques physiques" }), ...rows,
        top.length ? h("div", { class: "pf-extra-title", text: "Applications qui lisent ou écrivent" }) : null,
        ...top.map((g) => topRow(g, rate(g.io), g.io / max)));
      return;
    }
    // Réseau
    const ifaces = (info?.interfaces || []).map((i) => {
      const v = s.net[i.name] || [0, 0];
      return h("div", { class: "pf-iface" },
        h("div", { class: "pf-dev" }, h("span", { class: "pf-dev-name" }, ico("network", 14), i.name),
          h("span", { class: "pf-dev-val", text: `↓ ${rate(v[0])}` }), h("span", { class: "pf-dev-val", text: `↑ ${rate(v[1])}` })),
        h("div", { class: "pf-iface-sub", text: [
          i.speed ? `${i.speed >= 1000 ? `${fr(i.speed / 1000)} Gbit/s` : `${i.speed} Mbit/s`}` : "",
          i.ipv4.length ? `IPv4 ${i.ipv4.join(", ")}` : "", i.ipv6.length ? `IPv6 ${i.ipv6[0]}${i.ipv6.length > 1 ? ` (+${i.ipv6.length - 1})` : ""}` : "",
          i.mac ? `MAC ${i.mac}` : ""].filter(Boolean).join(" · ") }));
    });
    const apps = conns || [];
    const shown = apps.filter((a) => a.established).slice(0, 12);
    fill(extra, h("div", { class: "pf-extra-title", text: "Cartes réseau" }),
      ...(ifaces.length ? ifaces : [h("div", { class: "muted", text: "Aucune carte réseau active." })]),
      h("div", { class: "pf-extra-title", text: "Applications connectées" }),
      conns == null ? h("div", { class: "muted", text: "Lecture…" })
        : shown.length ? h("div", { class: "pf-conns" }, ...shown.map(connRow))
          : h("div", { class: "muted", text: "Aucune connexion établie." }),
      h("div", { class: "pf-note", text: "Windows ne donne pas le débit de chaque application sans droits d'administrateur : la liste montre leurs connexions ouvertes." }));
  }

  /** Moteurs (3D, copie, vidéo… et ceux qui ont travaillé dans la minute), applications qui utilisent la carte. */
  function renderGpuExtra(s) {
    const gid = selected;
    const seen = new Set();
    for (const x of hist) for (const [t, v] of Object.entries(x.gpu?.[gid]?.e || {})) if (v > 0 || MAIN_ENGINES.includes(t)) seen.add(t);
    const types = [...seen].sort((a, b) => {
      const ia = MAIN_ENGINES.indexOf(a), ib = MAIN_ENGINES.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
    });
    const sig = `${gid}:${types.join("|")}`;
    if (sig !== engineSig || !extra.querySelector(".pf-gpu-users")) {
      engineSig = sig;
      coreCanvases.length = 0;
      const grid = h("div", { class: "pf-cores" });
      for (const t of types) {
        const cv = h("canvas", { class: "pf-core-chart" });
        const val = h("span", { class: "pf-core-val" });
        coreCanvases.push({ cv, val, t });
        grid.append(h("div", { class: "pf-core" }, h("span", { class: "pf-core-head" }, h("span", { text: engineLabel(t), dataset: { tip: t } }), val), cv));
      }
      fill(extra, h("div", { class: "pf-extra-title", text: "Moteurs" }),
        types.length ? grid : h("div", { class: "muted", text: "Lecture…" }), h("div", { class: "pf-gpu-users" }));
    }
    for (const { cv, val, t } of coreCanvases) {
      val.textContent = pct(s.gpu?.[gid]?.e?.[t] || 0);
      drawChart(cv, [{ values: series((x) => x.gpu?.[gid]?.e?.[t] || 0), color: color("gpu"), fill: true }], { max: 100, grid: false });
    }
    const users = extra.querySelector(".pf-gpu-users");
    const top = (procs?.groups || []).filter((g) => g.gpus?.[gid])
      .sort((a, b) => b.gpus[gid][0] - a.gpus[gid][0] || b.gpus[gid][1] - a.gpus[gid][1]).slice(0, 8);
    const maxMem = Math.max(1, ...top.map((g) => g.gpus[gid][1]));
    fill(users, h("div", { class: "pf-extra-title", text: "Applications qui l'utilisent" }),
      ...(top.length ? top.map((g) => {
        const [u, ded] = g.gpus[gid];
        return topRow(g, `${pct(u)}${ded ? ` · ${bytes(ded)}` : ""}`, u > 0 ? u / 100 : ded / maxMem / 4);
      }) : [h("div", { class: "muted", text: procs ? "Aucune application n'utilise cette carte en ce moment." : "Lecture…" })]),
      h("div", { class: "pf-note", text: "Pourcentage : moteur le plus occupé par l'application. Taille : mémoire dédiée de la carte qu'elle occupe." }));
  }

  function topRow(g, value, frac) {
    const img = appIcon(null, g.kind === "windows" ? "cpu" : "app-window");
    if (g.path) icon(g.path, (src) => { if (src) fill(img, h("img", { src, alt: "" })); });
    const b = h("span", { class: "cl-bar" }, h("span"));
    b.firstChild.style.width = `${Math.max(0, Math.min(1, frac)) * 100}%`;
    return h("div", { class: "pf-top", onClick: () => revealGroup(g.key) }, img,
      h("span", { class: "pf-top-name", text: g.label }), b, h("span", { class: "pf-top-val", text: value }));
  }

  function connRow(a) {
    const img = appIcon(null, "app-window");
    if (a.path) icon(a.path, (src) => { if (src) fill(img, h("img", { src, alt: "" })); });
    return h("div", { class: "pf-top", dataset: { tip: a.path || a.name } }, img,
      h("span", { class: "pf-top-name", text: a.label }),
      h("span", { class: "pf-top-val", text: count(a.established, "connexion", "connexions") }),
      h("span", { class: "pf-top-val muted", text: a.hosts ? count(a.hosts, "serveur", "serveurs") : "" }));
  }

  /** Tuile choisie ; un clic sur la tuile déjà choisie replie ou déplie le détail. */
  function select(id, user = false) {
    if (user && id === selected) detailOpen = !detailOpen;
    else if (user) detailOpen = true;
    selected = id;
    for (const [cid, c] of cards) {
      c.el.classList.toggle("active", cid === id);
      c.el.classList.toggle("closed", cid === id && !detailOpen);
      c.el.dataset.tip = cid === id ? (detailOpen ? "Replier le détail" : "Afficher le détail") : "";
    }
    detail.hidden = !detailOpen;
    fill(extra);
    coreCanvases.length = 0;
    if (id === "net" && detailOpen) { conns = null; loadConnections(); }
    if (user) {
      const value = detailOpen ? id : "";
      if (store.settings.perf_card !== value) ctx.saveSetting("perf_card", value);
    }
    renderLive();
  }

  // ── Liste des applications ───────────────
  const rows = new Map();            // clé de groupe → ligne
  const sections = new Map();        // catégorie → en-tête
  let order = "";

  function sortValue(g) {
    if (sort.col === "name") return g.label.toLowerCase();
    return g[sort.col] || 0;
  }

  function compare(a, b) {
    if (sort.col === "name") return sort.dir * a.label.localeCompare(b.label, "fr");
    return sort.dir * (sortValue(a) - sortValue(b)) || b.mem - a.mem || a.label.localeCompare(b.label, "fr");
  }

  function matches(g) {
    if (!query) return true;
    return g.label.toLowerCase().includes(query) || g.name.toLowerCase().includes(query)
      || g.windows.some((t) => t.toLowerCase().includes(query)) || g.procs.some((p) => String(p.pid) === query);
  }

  function renderProcs(resort = false) {
    for (const th of thead.querySelectorAll(".pf-th")) {
      const on = th.dataset.col === sort.col;
      th.classList.toggle("active", on);
      th.querySelector(".pf-th-arrow").replaceChildren(on ? ico(sort.dir < 0 ? "chevron-down" : "chevron-up", 12) : "");
    }
    if (!procs) {
      fill(rowsBox, h("div", { class: "cl-loading" }, ico("loader-circle", 18), "Lecture des applications…"));
      order = "";
      return;
    }
    const s = hist[hist.length - 1];
    const memTotal = s?.mem.total || info?.mem_total || 1;
    const totalIo = procs.groups.reduce((a, g) => a + g.io, 0);
    setTotal("cpu", s ? pct(s.cpu) : "");
    setTotal("mem", s ? pct((s.mem.used / memTotal) * 100) : "");
    setTotal("io", rate(totalIo));
    setTotal("gpu", s && info?.gpus?.length ? pct(Math.max(0, ...Object.values(s.gpu || {}).map((v) => v.u))) : "");
    const t = procs.totals || {};
    procSummary.textContent = `${count(t.processes || 0, "processus", "processus")} · ${count(t.threads || 0, "thread", "threads")}`;

    const live = new Set();
    const nodes = [];
    for (const [kind, label] of KINDS) {
      const groups = procs.groups.filter((g) => g.kind === kind && matches(g)).sort(compare);
      if (!groups.length) continue;
      const open = query || !collapsedKinds.has(kind);
      nodes.push(sectionHead(kind, label, groups.length, open));
      if (!open) continue;
      for (const g of groups) {
        live.add(g.key);
        const row = rows.get(g.key) || makeRow(g);
        rows.set(g.key, row);
        updateRow(row, g, memTotal);
        nodes.push(row.el);
      }
    }
    for (const key of [...rows.keys()]) if (!live.has(key)) rows.delete(key);
    if (!nodes.length) {
      fill(rowsBox, h("div", { class: "pf-empty muted", text: query ? "Aucune application ne correspond." : "Aucune application." }));
      order = "";
      return;
    }
    const sig = nodes.map((n) => n.dataset.key || n.dataset.kind).join("|");
    if (resort || sig !== order || rowsBox.children.length !== nodes.length) {
      rowsBox.replaceChildren(...nodes);
      order = sig;
    }
  }

  function setTotal(col, text) {
    const th = thead.querySelector(`.pf-c-${col} .pf-th-total`);
    if (th) th.textContent = text;
  }

  function sectionHead(kind, label, n, open) {
    let head = sections.get(kind);
    if (!head) {
      head = h("div", { class: "pf-section", dataset: { kind }, onClick: () => {
        if (collapsedKinds.has(kind)) collapsedKinds.delete(kind); else collapsedKinds.add(kind);
        renderProcs(true);
      } }, h("span", { class: "cl-chevron" }, ico("chevron-down", 14)), h("span", { class: "pf-section-label" }));
      sections.set(kind, head);
    }
    head.querySelector(".cl-chevron").classList.toggle("open", !!open);
    head.querySelector(".pf-section-label").textContent = `${label} (${n})`;
    return head;
  }

  function makeRow(g) {
    const chevron = h("span", { class: "cl-chevron pf-chev" }, ico("chevron-down", 13));
    const img = appIcon(null, g.kind === "windows" ? "cpu" : "app-window");
    if (g.path) icon(g.path, (src) => { if (src) fill(img, h("img", { src, alt: "" })); });
    const label = h("span", { class: "pf-label" });
    const n = h("span", { class: "pf-n" });
    const tags = h("span", { class: "pf-tags" });
    const sub = h("span", { class: "pf-sub" });
    const cells = { cpu: h("span", { class: "pf-cell pf-c-cpu" }), mem: h("span", { class: "pf-cell pf-c-mem" }),
      io: h("span", { class: "pf-cell pf-c-io" }), gpu: h("span", { class: "pf-cell pf-c-gpu" }) };
    const row = { g, chevron, img, label, n, tags, sub, cells };
    row.more = iconButton("ellipsis", "Plus", () => openMenuBelow(groupMenu(row.g), row.more, "right"), { size: 14, cls: "sm" });
    row.main = h("div", { class: "pf-row pf-group", dataset: { key: g.key },
      onClick: (ev) => { if (!ev.target.closest(".icon-btn, button")) toggleExpand(row.g); },
      onContextmenu: (ev) => { ev.preventDefault(); openMenu(groupMenu(row.g), ev.clientX, ev.clientY); } },
    h("span", { class: "pf-name" }, chevron, img, h("span", { class: "pf-name-text" },
      h("span", { class: "pf-name-line" }, label, n, tags), sub)),
    cells.cpu, cells.mem, cells.io, cells.gpu, row.more);
    row.children = h("div", { class: "pf-children" });
    row.el = h("div", { class: "pf-group-box", dataset: { key: g.key } }, row.main, row.children);
    return row;
  }

  function heat(cell, frac) {
    const a = frac > 0.005 ? Math.min(0.32, 0.06 + frac * 0.5) : 0;
    cell.style.background = a ? `rgba(230, 182, 96, ${a.toFixed(3)})` : "";
  }

  function updateRow(row, g, memTotal) {
    row.g = g;
    const many = g.procs.length > 1;
    row.label.textContent = g.label;
    row.n.textContent = many ? `(${g.procs.length})` : "";
    const tags = [];
    if (g.own) tags.push(h("span", { class: "cl-tag", text: "Boostache" }));
    fill(row.tags, ...tags);
    const sub = g.windows.length ? g.windows[0] + (g.windows.length > 1 ? ` (+${g.windows.length - 1})` : "") : g.company;
    row.sub.textContent = sub || "";
    row.sub.hidden = !sub;
    row.cells.cpu.textContent = pct(g.cpu);
    row.cells.mem.textContent = bytes(g.mem);
    row.cells.io.textContent = rate(g.io);
    row.cells.gpu.textContent = pct(g.gpu);
    row.cells.gpu.dataset.tip = gpuTip(g);
    heat(row.cells.cpu, g.cpu / 100);
    heat(row.cells.gpu, g.gpu / 100);
    heat(row.cells.mem, g.mem / memTotal * 4);
    heat(row.cells.io, g.io / (20 * 1024 * 1024));
    const open = expanded.has(g.key);
    row.chevron.classList.toggle("open", open);
    row.chevron.style.visibility = many || g.windows.length ? "" : "hidden";
    row.main.classList.toggle("expanded", open);
    row.children.hidden = !open;
    if (open) fill(row.children, ...g.procs.map((p) => childRow(g, p)));
    else if (row.children.firstChild) fill(row.children);
  }

  /** Infobulle de la cellule GPU : utilisation et mémoire dédiée sur chaque carte. */
  function gpuTip(g) {
    const names = new Map((info?.gpus || []).map((x) => [x.id, `GPU ${x.index}`]));
    return Object.entries(g.gpus || {})
      .map(([gid, [u, ded]]) => `${names.get(gid) || gid} : ${pct(u)}${ded ? `, ${bytes(ded)} de mémoire dédiée` : ""}`).join("\n");
  }

  function childRow(g, p) {
    const d = details.get(p.pid);
    const what = d?.cmdline ? role(d.cmdline) : "";
    const title = p.titles[0] || what || (g.procs.length > 1 ? "" : g.name);
    const end = iconButton("x", "Fin de tâche", () => endPids(g, [p.pid], true, `${g.label} (PID ${p.pid})`), { size: 13, cls: "sm" });
    end.disabled = g.critical || p.own;
    return h("div", { class: "pf-row pf-child", dataset: { tip: d?.cmdline || "" },
      onContextmenu: (ev) => {
        ev.preventDefault();
        openMenu([
          { label: "Fin de tâche", icon: "square", danger: true, disabled: g.critical || p.own, onSelect: () => endPids(g, [p.pid], true, `${g.label} (PID ${p.pid})`) },
          { label: "Copier la ligne de commande", icon: "copy", disabled: !d?.cmdline, onSelect: () => ctx.copy(d.cmdline) },
          { label: "Copier le PID", icon: "copy", onSelect: () => ctx.copy(String(p.pid)) },
        ], ev.clientX, ev.clientY);
      } },
    h("span", { class: "pf-name" }, h("span", { class: "pf-pid", text: `PID ${p.pid}` }),
      h("span", { class: `pf-child-title${!p.titles[0] && what && what === args(d?.cmdline) ? " mono" : ""}`, text: title })),
    h("span", { class: "pf-cell pf-c-cpu", text: pct(p.cpu) }), h("span", { class: "pf-cell pf-c-mem", text: bytes(p.mem) }),
    h("span", { class: "pf-cell pf-c-io", text: rate(p.io) }), h("span", { class: "pf-cell pf-c-gpu", text: pct(p.gpu) }), end);
  }

  async function toggleExpand(g) {
    if (g.procs.length < 2 && !g.windows.length) return;
    if (expanded.has(g.key)) expanded.delete(g.key);
    else {
      expanded.add(g.key);
      const missing = g.procs.map((p) => p.pid).filter((pid) => !details.has(pid));
      if (missing.length) {
        const got = await api.perf_details(missing);
        for (const [pid, d] of Object.entries(got || {})) details.set(Number(pid), d);
      }
    }
    const row = rows.get(g.key);
    const s = hist[hist.length - 1];
    if (row) updateRow(row, row.g, s?.mem.total || info?.mem_total || 1);
  }

  function revealGroup(key) {
    const g = procs?.groups.find((x) => x.key === key);
    if (!g) return;
    collapsedKinds.delete(g.kind);
    if (query) { query = ""; search.value = ""; }
    renderProcs(true);
    const row = rows.get(key);
    if (!row) return;
    row.el.scrollIntoView({ block: "center", behavior: "smooth" });
    row.main.classList.add("flash");
    setTimeout(() => row.main.classList.remove("flash"), 1400);
  }

  function groupMenu(g) {
    const items = [];
    const isExplorer = g.name.toLowerCase() === "explorer.exe";
    const blocked = g.critical || g.own;
    if (g.windows.length && !isExplorer) items.push({ label: "Fermer", icon: "x", disabled: g.own, onSelect: () => endPids(g, g.procs.map((p) => p.pid), false) });
    if (isExplorer) items.push({ label: "Redémarrer l'Explorateur", icon: "refresh-cw", onSelect: () => restartExplorer() });
    else items.push({ label: "Fin de tâche", icon: "square", danger: true, disabled: blocked,
      hint: g.own ? "Boostache" : g.critical ? "indispensable" : "", onSelect: () => confirmEnd(g) });
    items.push("-");
    if (store.ollama) items.push({ label: "Qu'est-ce que c'est ?", icon: "sparkles", onSelect: () => explain(g) });
    items.push(
      { label: "Afficher dans l'Explorateur", icon: "folder-open", disabled: !g.path, onSelect: () => api.reveal_path(g.path) },
      { label: "Copier le chemin", icon: "copy", disabled: !g.path, onSelect: () => ctx.copy(g.path) });
    return items;
  }

  function explain(g) {
    const facts = {
      "Type": "processus en cours d'exécution (le supprimer = fin de tâche)",
      "Nom": g.label, "Exécutable": g.name, "Chemin": g.path, "Éditeur": g.company,
      "Catégorie": KINDS.find((k) => k[0] === g.kind)?.[1],
      "Processus": g.procs.length > 1 ? String(g.procs.length) : "",
      "Fenêtres": g.windows.slice(0, 3).join(" ; "),
      "Mémoire": bytes(g.mem), "Processeur": pct(g.cpu), "Carte graphique": g.gpu ? pct(g.gpu) : "",
    };
    const row = rows.get(g.key);
    explainPopover(ctx, row?.more || row?.main || el, `perf:${g.key}`, g.label, facts);
  }

  function confirmEnd(g) {
    const pids = g.procs.map((p) => p.pid);
    if (g.kind === "apps") { endPids(g, pids, true); return; }
    openModal({
      title: `Arrêter ${g.label} ?`,
      body: h("p", { text: `${g.procs.length > 1 ? `Les ${g.procs.length} processus de « ${g.label} » seront arrêtés` : `« ${g.label} » sera arrêté`} immédiatement. `
        + (g.kind === "windows" ? "C'est un processus de Windows : l'arrêter peut rendre une fonction de Windows indisponible jusqu'au prochain redémarrage."
          : "Ce qu'il n'a pas enregistré sera perdu ; s'il s'agit d'un service, il peut redémarrer tout seul.") }),
      width: 460,
      actions: [{ label: "Annuler", kind: "ghost" }, { label: "Fin de tâche", kind: "danger", icon: "square", onClick: () => { endPids(g, pids, true); } }],
    });
  }

  async function endPids(g, pids, force, label = g.label) {
    const res = await api.perf_end(pids, force);
    if (res?.error) toast(res.error, "error");
    else if (res?.left?.length && !force) {
      openModal({
        title: `${label} est toujours ouvert`,
        body: h("p", { text: `${label} n'a pas fermé ses fenêtres : il attend peut-être une réponse (document à enregistrer). Le forcer à se fermer fait perdre ce qui n'est pas enregistré.` }),
        width: 440,
        actions: [{ label: "Annuler", kind: "ghost" },
          { label: "Fin de tâche", kind: "danger", onClick: () => { endPids(g, res.left, true, label); } }],
      });
    } else if (res?.ok) toast(force ? `${label} arrêté.` : `${label} fermé.`);
    refreshNow();
  }

  async function restartExplorer() {
    await api.perf_restart_explorer();
    toast("Explorateur redémarré.");
    refreshNow();
  }

  async function refreshNow() {
    procsSeq = 0;
    await sleep(1200);
    try { apply(await api.perf_poll(lastSeq, procsSeq)); } catch { /* lecture suivante */ }
  }

  // ── Visibilité ───────────────────────────
  function start() {
    active = true;
    loop();
  }
  function stop() { active = false; }

  on("window:hidden", () => { windowVisible = false; });
  on("window:shown", () => { if (!windowVisible) { windowVisible = true; if (active) restart(); } });

  /** Retour sur l'onglet : on reprend l'historique gardé par Python (vide après IDLE_STOP s). */
  function restart() {
    hist = [];
    lastSeq = 0;
    procsSeq = 0;
    start();
  }

  const resize = new ResizeObserver(debounce(() => renderLive(), 60));
  resize.observe(cardsBox);
  resize.observe(detail);

  select(selected);
  renderProcs();
  let loaded = false;
  return {
    el,
    actions: [pausedTag, pauseBtn],
    async onShow() {
      if (!loaded) { loaded = true; loadInfo(); }
      restart();
    },
    onHide() { stop(); },
    onWindowShown() { if (active && !looping) restart(); },
  };
}
