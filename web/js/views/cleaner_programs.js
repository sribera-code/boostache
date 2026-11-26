// Section Nettoyage, onglet Programmes : applications installées, désinstallation
// et mises à jour par winget (programs.py).
import { h, debounce } from "../dom.js";
import { ico, iconButton, toast, openModal, openMenuBelow } from "../ui.js";
import { fill, bytes, count, shortDate, ago, tag, appIcon, iconLoader, explainPopover } from "./cleaner_common.js";

const SORTS = [["name", "Nom"], ["size", "Taille"], ["date", "Date d'installation"], ["publisher", "Éditeur"]];

export function createProgramsPanel(ctx) {
  const { api, on, store } = ctx;
  let programs = null;
  let updates = [];
  let checked = null;          // dernière recherche de mises à jour
  let checking = false;
  let filter = "all";
  let sort = "name";
  let query = "";
  const upgrading = new Map(); // id winget → {percent, line, queued}
  const busy = new Set();      // désinstallations en cours
  const icon = iconLoader((paths) => api.programs_icons(paths));

  const search = h("input", { class: "field cl-search", type: "search", placeholder: "Rechercher un programme…",
    onInput: debounce(() => { query = search.value.trim().toLowerCase(); renderList(); }, 120) });
  const seg = h("div", { class: "segmented cl-seg" }, ...[["all", "Tous"], ["updates", "Mises à jour"], ["store", "Microsoft Store"]]
    .map(([id, label]) => h("button", { type: "button", dataset: { f: id }, onClick: () => { filter = id; render(); } },
      h("span", { text: label }), h("span", { class: "cl-seg-n" }))));
  const sortBtn = h("button", { class: "btn ghost sm", type: "button", onClick: () => openMenuBelow(SORTS.map(([id, label]) => ({
    label, checked: sort === id, onSelect: () => { sort = id; render(); } })), sortBtn, "right") });
  const checkBtn = h("button", { class: "btn sm", type: "button", onClick: () => checkUpdates() }, ico("refresh-cw", 13), "Rechercher les mises à jour");
  const allBtn = h("button", { class: "btn primary sm", type: "button", onClick: () => upgradeAll() }, ico("circle-arrow-up", 14), h("span"));
  const toolbar = h("div", { class: "cl-toolbar" }, search, seg, h("span", { class: "head-spacer" }), sortBtn, checkBtn, allBtn);
  const info = h("div", { class: "cl-note" });
  const listBox = h("div", { class: "cl-list" });
  const el = h("div", { class: "cl-panel cl-programs" }, toolbar, info, listBox);

  async function load() {
    const res = await api.programs_list();
    programs = res.programs || [];
    if (res.updates?.length) updates = res.updates;
    render();
  }

  async function checkUpdates() {
    checking = true;
    render();
    try {
      const res = await api.programs_check_updates();
      updates = res.updates || [];
      checked = res.checked;
      if (!res.winget) toast("winget (gestionnaire de paquets de Windows) est introuvable : installez « App Installer » depuis le Microsoft Store.", "error");
      const list = await api.programs_list();
      programs = list.programs || programs;
      updates = list.updates || updates;
    } finally {
      checking = false;
      render();
    }
  }

  const updateFor = (p) => p.update && updates.find((u) => u.id === p.update.id);

  function render() {
    const n = { all: programs?.length || 0, updates: updates.length, store: (programs || []).filter((p) => p.kind === "store").length };
    for (const b of seg.children) {
      b.classList.toggle("active", b.dataset.f === filter);
      b.querySelector(".cl-seg-n").textContent = programs || b.dataset.f === "updates" ? String(n[b.dataset.f]) : "";
    }
    fill(sortBtn, ico("arrow-up-down", 13), SORTS.find((s) => s[0] === sort)[1]);
    checkBtn.disabled = checking;
    fill(checkBtn, ico(checking ? "loader-circle" : "refresh-cw", 13), checking ? "Recherche…" : "Rechercher les mises à jour");
    checkBtn.classList.toggle("spinning", checking);
    const pendingAll = updates.filter((u) => !upgrading.has(u.id));
    allBtn.hidden = filter !== "updates" || !updates.length;
    allBtn.disabled = !pendingAll.length;
    allBtn.lastChild.textContent = `Tout mettre à jour (${pendingAll.length})`;
    info.hidden = filter !== "updates";
    fill(info, ico("info", 14), h("span", { text: checked
      ? `Mises à jour trouvées par winget, le gestionnaire de paquets de Windows (vérifié ${ago(checked)}). Chaque installateur peut demander les droits d'administrateur.`
      : "Les mises à jour viennent de winget, le gestionnaire de paquets de Windows : appuyez sur « Rechercher les mises à jour »." }));
    renderList();
  }

  function sortKey(p) {
    if (sort === "size") return -(p.size || 0);
    if (sort === "date") return -(Date.parse(p.date || 0) || 0);
    if (sort === "publisher") return (p.publisher || "~").toLowerCase();
    return p.name.toLowerCase();
  }

  function renderList() {
    if (!programs) {
      fill(listBox, h("div", { class: "cl-loading" }, ico("loader-circle", 18), "Lecture des programmes installés…"));
      return;
    }
    if (filter === "updates") { renderUpdates(); return; }
    let items = programs.filter((p) => filter === "all" || p.kind === "store");
    if (query) items = items.filter((p) => `${p.name} ${p.publisher}`.toLowerCase().includes(query));
    items.sort((a, b) => { const x = sortKey(a), y = sortKey(b); return x < y ? -1 : x > y ? 1 : 0; });
    const total = items.reduce((a, p) => a + (p.size || 0), 0);
    fill(listBox, 
      h("div", { class: "cl-list-sum", text: `${count(items.length, "programme", "programmes")}${total ? ` · ${bytes(total)} déclarés` : ""}` }),
      ...items.map(programRow));
  }

  function programRow(p) {
    const img = appIcon(null, p.kind === "store" ? "box" : "package");
    if (p.icon_path) icon(p.icon_path, (src) => { if (src) fill(img, h("img", { src, alt: "" })); });
    const up = updateFor(p);
    const state = up && upgrading.get(up.id);
    const sub = [p.publisher, p.version ? `version ${p.version}` : "", p.date ? `installé le ${shortDate(p.date)}` : ""].filter(Boolean).join(" · ");
    const actions = [];
    if (up) actions.push(updateControl(up, state));
    const uninstallBtn = h("button", { class: "btn sm", type: "button", disabled: busy.has(p.id),
      onClick: () => confirmUninstall(p) }, ico(busy.has(p.id) ? "loader-circle" : "trash-2", 13), busy.has(p.id) ? "Désinstallation…" : "Désinstaller");
    actions.push(uninstallBtn);
    const more = iconButton("ellipsis", "Plus", () => openMenuBelow([
      ...(store.ollama ? [{ label: "Qu'est-ce que c'est ?", icon: "sparkles", onSelect: () => explain(p, more) }] : []),
      { label: "Ouvrir le dossier d'installation", icon: "folder-open", disabled: !p.location, onSelect: () => api.reveal_path(p.location) },
      { label: "Copier le nom", icon: "copy", onSelect: () => ctx.copy(p.name) },
    ], more, "right"), { size: 15, cls: "sm" });
    return h("div", { class: "cl-item" }, img,
      h("div", { class: "cl-item-main" },
        h("div", { class: "cl-item-title" }, h("span", { class: "cl-item-name", text: p.name }),
          p.kind === "store" ? tag("Microsoft Store") : null, p.scope === "user" && p.kind !== "store" ? tag("Votre compte") : null,
          up ? tag(`${up.available} disponible`, "ok") : null),
        sub ? h("div", { class: "cl-item-sub", text: sub }) : null,
        state ? progressLine(state) : null),
      h("span", { class: "cl-size", text: p.size ? bytes(p.size) : "" }), ...actions, more);
  }

  function updateControl(up, state) {
    if (state) {
      return h("button", { class: "btn sm", type: "button", dataset: { tip: "Arrêter" }, onClick: () => api.programs_stop_upgrade(up.id) },
        ico("loader-circle", 13), state.queued ? "En attente…" : state.percent != null ? `${state.percent} %` : "Mise à jour…");
    }
    return h("button", { class: "btn primary sm", type: "button", onClick: () => upgrade([up.id]) }, ico("circle-arrow-up", 13), "Mettre à jour");
  }

  function progressLine(state) {
    const el = h("div", { class: "cl-upgrade" });
    if (state.percent != null) {
      const b = h("span", { class: "cl-bar" }, h("span"));
      b.firstChild.style.width = `${state.percent}%`;
      el.append(b);
    }
    el.append(h("span", { class: "cl-upgrade-line", text: state.queued ? "En attente de la mise à jour précédente" : state.line || "Préparation…" }));
    return el;
  }

  function renderUpdates() {
    if (!updates.length) {
      fill(listBox, h("div", { class: "empty" }, h("div", { class: "glyph" }, ico("circle-arrow-up", 26)),
        h("h3", { text: checked ? "Tout est à jour" : "Mises à jour" }),
        h("p", { text: checked ? "winget ne connaît aucune version plus récente de vos programmes." : "Recherchez les nouvelles versions de vos programmes, installées sans passer par le site de chaque éditeur." }),
        checked ? null : h("div", { class: "empty-actions" }, h("button", { class: "btn primary", type: "button", onClick: () => checkUpdates() }, ico("refresh-cw", 14), "Rechercher les mises à jour"))));
      return;
    }
    fill(listBox, ...updates.map((u) => {
      const p = programs.find((x) => x.id === u.program);
      const img = appIcon(null, "package");
      if (p?.icon_path) icon(p.icon_path, (src) => { if (src) fill(img, h("img", { src, alt: "" })); });
      const state = upgrading.get(u.id);
      return h("div", { class: "cl-item" }, img,
        h("div", { class: "cl-item-main" },
          h("div", { class: "cl-item-title" }, h("span", { class: "cl-item-name", text: p?.name || u.name }),
            h("span", { class: "cl-version" }, h("span", { text: u.version }), ico("arrow-right", 12), h("b", { text: u.available }))),
          h("div", { class: "cl-item-sub", text: [p?.publisher, u.id].filter(Boolean).join(" · ") }),
          state ? progressLine(state) : u.error ? h("div", { class: "error-text", text: u.error }) : null),
        updateControl(u, state));
    }));
  }

  function upgrade(ids) {
    for (const id of ids) upgrading.set(id, { queued: true });
    api.programs_upgrade(ids);
    render();
  }

  function upgradeAll() {
    const ids = updates.filter((u) => !upgrading.has(u.id)).map((u) => u.id);
    if (!ids.length) return;
    openModal({
      title: `Mettre à jour ${count(ids.length, "programme", "programmes")} ?`,
      body: h("p", { text: "Les mises à jour s'installent l'une après l'autre, sans fenêtre d'installation. Fermez les programmes concernés : un programme ouvert peut empêcher sa mise à jour. Des fenêtres UAC peuvent s'ouvrir." }),
      width: 460,
      actions: [{ label: "Annuler", kind: "ghost" }, { label: "Tout mettre à jour", kind: "primary", icon: "circle-arrow-up", onClick: () => { upgrade(ids); } }],
    });
  }

  function confirmUninstall(p) {
    openModal({
      title: `Désinstaller ${p.name} ?`,
      body: h("p", { text: p.kind === "store"
        ? "L'application sera retirée de votre compte. Ses données peuvent être perdues."
        : "Le programme de désinstallation de l'éditeur va s'ouvrir : suivez ses étapes. Il peut demander les droits d'administrateur." }),
      width: 440,
      actions: [{ label: "Annuler", kind: "ghost" }, { label: "Désinstaller", kind: "danger", icon: "trash-2", onClick: () => { uninstall(p); } }],
    });
  }

  async function uninstall(p) {
    busy.add(p.id);
    renderList();
    let res;
    try {
      res = await api.programs_uninstall(p.id);
    } finally {
      busy.delete(p.id);
    }
    if (res?.error) toast(res.error, "error");
    else if (res?.gone) toast(`${p.name} désinstallé.`);
    else {
      // Beaucoup de désinstalleurs se relancent depuis une copie et rendent la main tout de suite
      toast(`Désinstallation de ${p.name} : la liste se met à jour quand le désinstalleur a fini.`, "info", 6000);
      for (const s of [10, 30, 60, 120]) setTimeout(() => load(), s * 1000);
    }
    await load();
  }

  function explain(p, anchor) {
    explainPopover(ctx, anchor, `program:${p.id}`, p.name, {
      "Type": p.kind === "store" ? "application du Microsoft Store" : "programme installé",
      "Nom": p.name, "Éditeur": p.publisher, "Version": p.version, "Taille": p.size ? bytes(p.size) : "",
      "Installé le": p.date, "Dossier": p.location,
    });
  }

  on("programs:upgrade", (d) => {
    if (d.phase === "start") upgrading.set(d.id, { percent: null, line: "Téléchargement…" });
    else if (d.phase === "progress") {
      const s = upgrading.get(d.id) || {};
      upgrading.set(d.id, { ...s, queued: false, percent: d.percent ?? s.percent, line: d.line || s.line });
    } else if (d.phase === "done") {
      upgrading.delete(d.id);
      const u = updates.find((x) => x.id === d.id);
      if (d.ok) {
        updates = updates.filter((x) => x.id !== d.id);
        toast(`${u?.name || d.id} mis à jour.`);
        load();
      } else {
        if (u) u.error = d.error;
        toast(`${u?.name || d.id} : ${d.error}`, "error");
      }
    }
    for (const id of d.queued || []) if (!upgrading.has(id)) upgrading.set(id, { queued: true });
    scheduleRender();
  });

  let timer = 0;
  function scheduleRender() {
    if (timer) return;
    timer = requestAnimationFrame(() => { timer = 0; render(); });
  }

  let loaded = false;
  return {
    el,
    actions: [],
    async onShow() {
      if (loaded) return;
      loaded = true;
      await load();
      if (!checked) checkUpdates();
    },
  };
}
