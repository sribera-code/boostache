// Section Nettoyage, onglets Espace disque et Doublons (diskuse.py).
import { h } from "../dom.js";
import { ico, iconButton, toast, openModal, openMenu, openMenuBelow } from "../ui.js";
import { fill, bytes, num, count, ago, checkbox, setCheck, bar } from "./cleaner_common.js";

const baseName = (p) => p.replace(/\\$/, "").split("\\").pop() || p;

// ─────────────────────────────────────────────
//  Espace disque
// ─────────────────────────────────────────────
export function createDiskPanel(ctx) {
  const { api, on } = ctx;
  let drives = [];
  let scan = null;                // résumé du parcours (disk:scan)
  let dir = null;                 // dossier affiché (disk_children)
  let largest = [];
  let side = "types";

  const head = h("div", { class: "cl-toolbar" });
  const progress = h("div", { class: "cl-progress", hidden: true }, h("span"));
  const content = h("div", { class: "cl-disk" });
  const el = h("div", { class: "cl-panel cl-diskp" }, head, progress, content);

  async function loadDrives() {
    drives = await api.disk_drives();
    const state = await api.disk_state();
    if (state) { scan = state; if (state.done) await open(null); }
    render();
  }

  async function start(root) {
    if (!root) return;
    dir = null;
    largest = [];
    const res = await api.disk_scan(root);
    if (res?.error) { toast(res.error, "error"); return; }
    scan = res;
    render();
  }

  async function pick() {
    const p = await api.disk_pick();
    if (p) start(p);
  }

  async function open(path) {
    const res = await api.disk_children(path);
    if (res?.error) { toast(res.error, "error"); return; }
    dir = res;
    if (!largest.length) largest = await api.disk_largest();
    render();
  }

  function render() {
    renderHead();
    if (!scan) { renderDrives(); return; }
    if (!scan.done) { renderScanning(); return; }
    renderResult();
  }

  function renderHead() {
    const running = scan && !scan.done;
    progress.hidden = !running;
    fill(head, 
      scan ? h("button", { class: "btn ghost sm", type: "button", disabled: running, onClick: () => { scan = null; dir = null; api.disk_stop(); loadDrives(); } },
        ico("arrow-left", 13), "Lecteurs") : h("span", { class: "cl-toolbar-title", text: "Choisissez un lecteur ou un dossier à analyser" }),
      scan ? h("span", { class: "cl-toolbar-title", text: scan.root }) : null,
      h("span", { class: "head-spacer" }),
      running ? h("button", { class: "btn sm", type: "button", onClick: () => api.disk_stop() }, ico("square", 12), "Arrêter") : null,
      scan?.done ? h("button", { class: "btn sm", type: "button", onClick: () => start(scan.root) }, ico("refresh-cw", 13), "Analyser de nouveau") : null,
      h("button", { class: "btn sm", type: "button", disabled: running, onClick: () => pick() }, ico("folder-search", 13), "Choisir un dossier…"));
  }

  function renderDrives() {
    fill(content, h("div", { class: "cl-drives" }, ...drives.map((d) => h("button", {
      class: "cl-drive", type: "button", onClick: () => start(d.root) },
      h("div", { class: "cl-drive-head" }, ico("hard-drive", 20), h("b", { text: `${d.label} (${d.root.replace("\\", "")})` })),
      bar(d.used / d.total, d.free / d.total < 0.1 ? "bad" : ""),
      h("div", { class: "cl-drive-sub", text: `${bytes(d.free)} libres sur ${bytes(d.total)}` }),
      h("div", { class: "cl-drive-go" }, ico("chart-pie", 13), "Analyser")))));
  }

  function renderScanning() {
    fill(content, h("div", { class: "cl-scanning" },
      h("div", { class: "cl-scan-big" }, ico("loader-circle", 20), h("b", { text: bytes(scan.size) }),
        h("span", { class: "muted", text: ` · ${count(scan.files, "fichier", "fichiers")} · ${Math.round(scan.seconds)} s` })),
      h("div", { class: "cl-scan-path", text: scan.current || "" })));
  }

  function renderResult() {
    if (!dir) { fill(content, h("div", { class: "cl-loading" }, ico("loader-circle", 18), "Lecture…")); return; }
    // Fil d'Ariane depuis la racine analysée
    const crumbs = [];
    const root = scan.root.replace(/\\$/, "");
    let p = dir.path.replace(/\\$/, "");
    while (p && p.length >= root.length) {
      crumbs.unshift(p);
      if (p.toLowerCase() === root.toLowerCase()) break;
      p = p.slice(0, p.lastIndexOf("\\"));
    }
    const crumbEl = h("div", { class: "cl-crumbs" }, ...crumbs.flatMap((c, i) => [
      i ? ico("chevron-right", 12) : null,
      h("button", { class: "cl-crumb", type: "button", onClick: () => open(c) }, i ? baseName(c) : c.length <= 3 ? c : baseName(c) || c)]),
      h("span", { class: "head-spacer" }), h("b", { class: "cl-size", text: bytes(dir.size) }));
    const max = Math.max(1, ...dir.items.map((i) => i.size));
    const rows = dir.items.map((it) => h("div", {
      class: `cl-du-row${it.dir ? " dir" : ""}`, dataset: { tip: it.path },
      onClick: () => it.dir && open(it.path), onContextmenu: (ev) => { ev.preventDefault(); itemMenu(it, ev.clientX, ev.clientY); } },
      h("span", { class: "cl-du-icon" }, ico(it.dir ? "folder" : "file", 14)),
      h("span", { class: "cl-du-name", text: it.name }),
      it.cloud ? h("span", { class: "cl-tag", text: "en ligne" }) : null,
      bar(it.size / max), h("span", { class: "cl-du-pct", text: dir.size ? `${Math.round(it.size / dir.size * 100)} %` : "" }),
      h("span", { class: "cl-size", text: bytes(it.size) }),
      iconButton("ellipsis", "Plus", (ev) => { ev.stopPropagation(); const r = ev.currentTarget.getBoundingClientRect(); itemMenu(it, r.left, r.bottom); }, { size: 14, cls: "sm" })));
    const list = h("div", { class: "cl-du-list" }, crumbEl, ...rows,
      dir.more ? h("div", { class: "cl-list-sum", text: `et ${count(dir.more, "autre élément plus petit", "autres éléments plus petits")}` }) : null,
      !dir.items.length ? h("div", { class: "muted cl-du-empty", text: "Dossier vide" }) : null);
    const sideSeg = h("div", { class: "segmented cl-seg" }, ...[["types", "Types"], ["largest", "Plus gros fichiers"]].map(([id, label]) =>
      h("button", { type: "button", class: side === id ? "active" : "", onClick: () => { side = id; renderResult(); } }, label)));
    const extra = [];
    if (scan.cloud?.count) extra.push(h("p", { class: "muted", text: `${count(scan.cloud.count, "fichier OneDrive", "fichiers OneDrive")} en ligne seulement (${bytes(scan.cloud.size)}) ne prennent pas de place.` }));
    if (scan.errors) extra.push(h("p", { class: "muted", text: `${count(scan.errors, "dossier illisible", "dossiers illisibles")} (droits).` }));
    const sideBody = side === "types" ? typesList() : largestList();
    fill(content, list, h("aside", { class: "cl-details" },
      h("div", { class: "cl-d-head" }, sideSeg), sideBody,
      h("div", { class: "cl-du-total muted", text: `${bytes(scan.size)} · ${count(scan.files, "fichier", "fichiers")} · ${Math.round(scan.seconds)} s` }),
      ...extra));
  }

  function typesList() {
    const max = Math.max(1, ...scan.categories.map((c) => c.size));
    return h("div", { class: "cl-types" }, ...scan.categories.map((c) => h("div", { class: "cl-type" },
      h("span", { class: "cl-type-name", text: c.label }), bar(c.size / max),
      h("span", { class: "cl-size", text: bytes(c.size) }),
      h("span", { class: "cl-type-n muted", text: num(c.count) }))));
  }

  function largestList() {
    const max = Math.max(1, ...largest.map((f) => f.size));
    return h("div", { class: "cl-types" }, ...largest.slice(0, 60).map((f) => h("div", {
      class: "cl-type file", dataset: { tip: f.path }, onContextmenu: (ev) => { ev.preventDefault(); itemMenu({ ...f, dir: false }, ev.clientX, ev.clientY); },
      onDblclick: () => api.reveal_path(f.path) },
      h("span", { class: "cl-type-name", text: f.name }), bar(f.size / max), h("span", { class: "cl-size", text: bytes(f.size) }))));
  }

  function itemMenu(it, x, y) {
    openMenu([
      it.dir ? { label: "Ouvrir", icon: "folder-open", onSelect: () => open(it.path) } : null,
      { label: "Afficher dans l'Explorateur", icon: "folder", onSelect: () => api.reveal_path(it.path) },
      { label: "Copier le chemin", icon: "copy", onSelect: () => ctx.copy(it.path) },
      "-",
      { label: "Mettre à la corbeille", icon: "trash-2", danger: true, onSelect: () => confirmRecycle(it) },
    ].filter(Boolean), x, y);
  }

  function confirmRecycle(it) {
    openModal({
      title: "Mettre à la corbeille ?",
      body: h("p", {}, h("b", { text: it.path }), ` (${bytes(it.size)}) part à la corbeille : récupérable tant qu'elle n'est pas vidée.`),
      width: 480,
      actions: [{ label: "Annuler", kind: "ghost" }, { label: "Mettre à la corbeille", kind: "danger", icon: "trash-2", onClick: async () => {
        const res = await api.disk_recycle([it.path]);
        if (res.failed?.length) toast("Impossible de le mettre à la corbeille (utilisé par une application ?).", "error");
        else { toast("Mis à la corbeille."); largest = largest.filter((f) => f.path !== it.path); open(dir.path); }
      } }],
    });
  }

  on("disk:scan", (s) => {
    scan = s;
    if (s.done) {
      largest = [];
      open(null);
    } else {
      progress.firstChild.style.width = "35%";
      render();
    }
  });

  let loaded = false;
  return { el, actions: [], async onShow() { if (!loaded) { loaded = true; await loadDrives(); } } };
}

// ─────────────────────────────────────────────
//  Doublons
// ─────────────────────────────────────────────
const MIN_SIZES = [[100 << 10, "100 Ko"], [1 << 20, "1 Mo"], [10 << 20, "10 Mo"], [100 << 20, "100 Mo"]];

export function createDupesPanel(ctx) {
  const { api, on } = ctx;
  let folders = [];
  let minSize = 1 << 20;
  let state = null;
  const marked = new Set();          // fichiers à mettre à la corbeille

  const folderBox = h("div", { class: "cl-folders" });
  const sizeSeg = h("div", { class: "segmented cl-seg" });
  const searchBtn = h("button", { class: "btn primary", type: "button", onClick: () => start() }, ico("search", 14), "Rechercher les doublons");
  const stopBtn = h("button", { class: "btn", type: "button", hidden: true, onClick: () => api.dupes_stop() }, ico("square", 12), "Arrêter");
  const setup = h("div", { class: "cl-dupes-setup" },
    h("div", { class: "cl-dupes-row" }, h("span", { class: "cl-label", text: "Dossiers" }), folderBox),
    h("div", { class: "cl-dupes-row" }, h("span", { class: "cl-label", text: "Taille minimale" }), sizeSeg,
      h("span", { class: "head-spacer" }), stopBtn, searchBtn));
  const summary = h("div", { class: "cl-status" });
  const listBox = h("div", { class: "cl-groups" });
  const el = h("div", { class: "cl-panel cl-dupes" }, setup, summary, listBox);

  async function load() {
    const s = await api.dupes_state();
    folders = s.folders || [];
    if (!s.idle) state = s;
    if (state?.groups) autoMark("oldest");
    render();
  }

  async function start() {
    if (!folders.length) { toast("Ajoutez au moins un dossier.", "info"); return; }
    marked.clear();
    state = await api.dupes_start(folders, minSize);
    render();
  }

  async function addFolder() {
    const p = await api.disk_pick();
    if (p && !folders.some((f) => f.toLowerCase() === p.toLowerCase())) { folders.push(p); render(); }
  }

  /** Garde un fichier par groupe (le plus ancien, le plus récent ou le chemin le plus court). */
  function autoMark(keep) {
    marked.clear();
    for (const g of state?.groups || []) {
      const files = [...g.files];
      const kept = keep === "newest" ? files.reduce((a, f) => (f.modified > a.modified ? f : a))
        : keep === "shortest" ? files.reduce((a, f) => (f.path.length < a.path.length ? f : a))
          : files.reduce((a, f) => (f.modified < a.modified ? f : a));
      for (const f of files) if (f !== kept) marked.add(f.path);
    }
  }

  const markedSize = () => (state?.groups || []).reduce((a, g) => a + g.files.filter((f) => marked.has(f.path)).length * g.size, 0);

  function render() {
    fill(folderBox, ...folders.map((f) => h("span", { class: "cl-chip", dataset: { tip: f } }, ico("folder", 13),
      h("span", { text: baseName(f) }), h("button", { type: "button", class: "cl-chip-x", "aria-label": "Retirer",
        onClick: () => { folders = folders.filter((x) => x !== f); render(); } }, ico("x", 11)))),
      h("button", { class: "btn ghost sm", type: "button", onClick: () => addFolder() }, ico("folder-plus", 13), "Ajouter"));
    fill(sizeSeg, ...MIN_SIZES.map(([v, label]) => h("button", { type: "button", class: v === minSize ? "active" : "",
      onClick: () => { minSize = v; render(); } }, label)));
    const running = state && !state.done;
    searchBtn.hidden = running;
    stopBtn.hidden = !running;
    renderSummary();
    renderGroups();
  }

  function renderSummary() {
    summary.hidden = !state;
    if (!state) return;
    if (!state.done) {
      const text = state.phase === "list" ? `Inventaire : ${count(state.scanned, "fichier", "fichiers")}`
        : `Comparaison : ${num(state.hashed)} / ${num(state.to_hash)} fichiers`;
      fill(summary, h("span", { class: "cl-status-icon busy" }, ico("loader-circle", 22)),
        h("div", { class: "cl-status-main" }, h("div", { class: "cl-status-text", text: "Recherche en cours…" }), h("div", { class: "cl-status-sub", text })));
      return;
    }
    const n = state.groups?.length || 0;
    const sel = [...marked].length;
    const recycleBtn = h("button", { class: "btn primary", type: "button", disabled: !sel, onClick: () => confirmRecycle() },
      ico("trash-2", 14), sel ? `Mettre ${count(sel, "fichier", "fichiers")} à la corbeille (${bytes(markedSize())})` : "Mettre à la corbeille");
    const keepBtn = h("button", { class: "btn", type: "button", disabled: !n, onClick: () => openMenuBelow([
      { section: "Dans chaque groupe, garder" },
      { label: "Le plus ancien", onSelect: () => { autoMark("oldest"); render(); } },
      { label: "Le plus récent", onSelect: () => { autoMark("newest"); render(); } },
      { label: "Le chemin le plus court", onSelect: () => { autoMark("shortest"); render(); } },
      "-", { label: "Tout décocher", onSelect: () => { marked.clear(); render(); } },
    ], keepBtn) }, ico("list-checks", 14), "Sélection", ico("chevron-down", 12));
    fill(summary, h("span", { class: `cl-status-icon${n ? "" : " ok"}` }, ico(n ? "files" : "circle-check", 22)),
      h("div", { class: "cl-status-main" },
        h("div", { class: "cl-status-text", text: n ? `${count(n, "groupe de doublons", "groupes de doublons")} · ${bytes(state.wasted)} en trop` : "Aucun doublon trouvé" }),
        h("div", { class: "cl-status-sub", text: `${count(state.scanned, "fichier comparé", "fichiers comparés")} en ${Math.round(state.seconds)} s${state.cancelled ? " (arrêté)" : ""}` })),
      n ? h("div", { class: "cl-status-actions" }, keepBtn, recycleBtn) : null);
  }

  function renderGroups() {
    const groups = state?.done ? state.groups || [] : [];
    fill(listBox, ...groups.slice(0, 400).map((g) => {
      const all = g.files.every((f) => marked.has(f.path));
      return h("div", { class: `cl-group${all ? " warn" : ""}` },
        h("div", { class: "cl-group-head static" }, ico("files", 15),
          h("span", { class: "cl-group-title", text: baseName(g.files[0].path) }),
          h("span", { class: "cl-group-count", text: `${g.files.length} × ${bytes(g.size)}` }),
          all ? h("span", { class: "cl-tag bad", text: "Aucun exemplaire gardé" }) : null),
        h("div", { class: "cl-rules" }, ...g.files.map((f) => {
          const cb = checkbox(marked.has(f.path), (v) => {
            if (v) marked.add(f.path); else marked.delete(f.path);
            render();
          }, f.path);
          return h("div", { class: "cl-file entry", dataset: { tip: f.path } }, cb,
            h("span", { class: "cl-file-name", text: f.path }),
            h("span", { class: "cl-file-date", text: ago(new Date(f.modified * 1000).toISOString()) }),
            iconButton("folder-open", "Afficher dans l'Explorateur", () => api.reveal_path(f.path), { size: 13, cls: "sm" }));
        })));
    }), groups.length > 400 ? h("div", { class: "cl-list-sum", text: `et ${count(groups.length - 400, "autre groupe", "autres groupes")}` }) : null);
  }

  function confirmRecycle() {
    const paths = [...marked];
    const lost = (state.groups || []).filter((g) => g.files.every((f) => marked.has(f.path)));
    openModal({
      title: "Mettre à la corbeille ?",
      body: h("div", { class: "cl-confirm" },
        h("p", { text: `${count(paths.length, "fichier part", "fichiers partent")} à la corbeille (${bytes(markedSize())}), récupérable${paths.length > 1 ? "s" : ""} tant qu'elle n'est pas vidée.` }),
        lost.length ? h("p", { class: "error-text", text: `Attention : pour ${count(lost.length, "groupe", "groupes")}, aucun exemplaire n'est gardé.` }) : null),
      width: 460,
      actions: [{ label: "Annuler", kind: "ghost" }, { label: "Mettre à la corbeille", kind: "danger", icon: "trash-2", onClick: async () => {
        const res = await api.disk_recycle(paths);
        for (const p of res.gone || []) marked.delete(p);
        state = await api.dupes_state();
        if (res.failed?.length) toast(`${count(res.failed.length, "fichier n'a", "fichiers n'ont")} pas pu être déplacé${res.failed.length > 1 ? "s" : ""}.`, "error");
        else toast(`${count(res.gone.length, "fichier mis", "fichiers mis")} à la corbeille.`);
        render();
      } }],
    });
  }

  on("dupes:progress", (s) => {
    state = { ...state, ...s };
    if (s.done && s.groups) autoMark("oldest");
    render();
  });

  let loaded = false;
  return { el, actions: [], async onShow() { if (!loaded) { loaded = true; await load(); } } };
}
