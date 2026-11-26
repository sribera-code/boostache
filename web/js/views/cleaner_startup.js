// Section Nettoyage, onglet Démarrage : programmes, tâches planifiées et services
// lancés avec Windows (startup.py).
import { h } from "../dom.js";
import { ico, iconButton, toast, openModal, openMenuBelow } from "../ui.js";
import { fill, ago, checkbox, toggle, setToggle, tag, appIcon, iconLoader, explainPopover } from "./cleaner_common.js";

const KINDS = [["programs", "Programmes"], ["tasks", "Tâches planifiées"], ["services", "Services"]];
const START_LABELS = { auto: "Automatique", delayed: "Automatique (différé)", manual: "Manuel", disabled: "Désactivé" };

export function createStartupPanel(ctx) {
  const { api, store } = ctx;
  let data = null;
  let kind = "programs";
  let microsoft = false;
  let loading = false;
  const pending = new Set();
  const icon = iconLoader((paths) => api.startup_icons(paths));

  const seg = h("div", { class: "segmented cl-seg" }, ...KINDS.map(([id, label]) => h("button", {
    type: "button", dataset: { kind: id }, onClick: () => { kind = id; render(); } }, h("span", { text: label }), h("span", { class: "cl-seg-n" }))));
  const msToggle = h("label", { class: "cl-inline-check" });
  const refreshBtn = iconButton("refresh-cw", "Actualiser", () => load(), { size: 15, cls: "sm" });
  const toolbar = h("div", { class: "cl-toolbar" }, seg, h("span", { class: "head-spacer" }), msToggle, refreshBtn);
  const intro = h("div", { class: "cl-note" });
  const listBox = h("div", { class: "cl-list" });
  const el = h("div", { class: "cl-panel cl-startup" }, toolbar, intro, listBox);

  async function load() {
    loading = true;
    render();
    try {
      data = await api.startup_list(microsoft);
    } finally {
      loading = false;
      render();
    }
  }

  function render() {
    for (const b of seg.children) {
      b.classList.toggle("active", b.dataset.kind === kind);
      const n = data ? (data[b.dataset.kind] || []).filter((x) => x.enabled).length : null;
      b.querySelector(".cl-seg-n").textContent = n == null ? "" : String(n);
    }
    refreshBtn.disabled = loading;
    msToggle.hidden = kind !== "services";
    fill(msToggle, checkbox(microsoft, (v) => { microsoft = v; load(); }, "Services de Microsoft"),
      h("span", { text: "Services de Microsoft" }));
    fill(intro, ico("info", 14), h("span", { text: {
      programs: "Programmes lancés à l'ouverture de session. Désactiver ne supprime rien : c'est le même réglage que le Gestionnaire des tâches.",
      tasks: "Tâches planifiées installées par vos programmes (celles de Windows sont masquées). Une tâche désactivée ne se lance plus.",
      services: "Services installés par vos programmes. « Manuel » : démarré seulement quand une application en a besoin. Modifier un service demande les droits d'administrateur.",
    }[kind] }));
    if (!data) {
      fill(listBox, h("div", { class: "cl-loading" }, ico("loader-circle", 18), "Lecture…"));
      return;
    }
    const items = data[kind] || [];
    const error = data[`${kind}_error`];
    if (error) { fill(listBox, h("div", { class: "error-text", text: error })); return; }
    if (!items.length) {
      fill(listBox, h("div", { class: "empty" }, h("div", { class: "glyph" }, ico("rocket", 26)), h("h3", { text: "Rien ici" })));
      return;
    }
    const sorted = [...items].sort((a, b) => (b.enabled - a.enabled) || a.title.localeCompare(b.title, "fr"));
    fill(listBox, ...sorted.map(row));
  }

  function row(it) {
    const img = appIcon(null, kind === "services" ? "cpu" : kind === "tasks" ? "calendar-clock" : "app-window");
    if (it.target) icon(it.target, (src) => { if (src) fill(img, h("img", { src, alt: "" })); });
    const tags = [];
    if (it.missing) tags.push(tag("Programme introuvable", "bad", it.target));
    if (it.kind === "task" && it.triggers?.length) tags.push(tag(it.triggers.join(", ")));
    if (it.kind === "service" && it.running) tags.push(tag("En cours", "ok"));
    if (it.admin) tags.push(h("span", { class: "cl-admin", dataset: { tip: "Demande les droits d'administrateur" } }, ico("shield", 12)));
    const sub = [it.publisher, it.kind === "program" ? it.source_label : "", it.kind === "task" && it.last_run ? `dernière exécution ${ago(it.last_run)}` : "",
      it.title !== it.name && it.kind !== "task" ? it.name : ""].filter(Boolean).join(" · ");
    const key = `${it.kind}:${it.id}`;
    let control;
    if (it.kind === "service") {
      control = h("button", { class: "btn sm cl-start-btn", type: "button", disabled: pending.has(key),
        onClick: () => openMenuBelow(Object.entries(START_LABELS).map(([v, label]) => ({
          label, checked: it.start === v, onSelect: () => act(it, "start", v) })), control, "right") },
        START_LABELS[it.start] || it.start, ico("chevron-down", 12));
    } else {
      control = toggle(it.enabled, (on) => act(it, "enable", on), it.enabled ? "Désactiver" : "Activer");
      setToggle(control, it.enabled, pending.has(key));
    }
    const more = iconButton("ellipsis", "Plus", () => openMenuBelow(menu(it, more), more, "right"), { size: 15, cls: "sm" });
    return h("div", { class: `cl-item${it.enabled ? "" : " off"}` }, img,
      h("div", { class: "cl-item-main" },
        h("div", { class: "cl-item-title" }, h("span", { class: "cl-item-name", text: it.title }), ...tags),
        sub ? h("div", { class: "cl-item-sub", text: sub }) : null,
        it.command ? h("div", { class: "cl-item-cmd", text: it.command, dataset: { tip: it.command } }) : null),
      control, more);
  }

  function menu(it, anchor) {
    const items = [];
    if (store.ollama) items.push({ label: "Qu'est-ce que c'est ?", icon: "sparkles", onSelect: () => explain(it, anchor) });
    items.push(
      { label: "Afficher dans l'Explorateur", icon: "folder-open", disabled: !it.target || it.missing,
        onSelect: () => api.reveal_path(it.kind === "program" && it.file ? it.file : it.target) },
      { label: "Copier la commande", icon: "copy", disabled: !it.command, onSelect: () => ctx.copy(it.command) });
    if (it.kind !== "service") {
      items.push("-", { label: it.kind === "task" ? "Supprimer la tâche" : "Supprimer du démarrage", icon: "trash-2", danger: true,
        onSelect: () => confirmDelete(it) });
    }
    return items;
  }

  function explain(it, anchor) {
    const facts = {
      "Type": { program: "programme lancé à l'ouverture de session", task: "tâche planifiée", service: "service Windows" }[it.kind],
      "Nom": it.title, "Identifiant": it.name !== it.title ? it.name : "", "Éditeur": it.publisher, "Commande": it.command,
      "Déclencheurs": it.triggers?.join(", "), "Description": it.description,
      "Démarrage": it.kind === "service" ? START_LABELS[it.start] : "", "Fichier introuvable": it.missing ? "oui" : "",
    };
    explainPopover(ctx, anchor, `startup:${it.kind}:${it.id}`, it.title, facts);
  }

  function confirmDelete(it) {
    openModal({
      title: it.kind === "task" ? "Supprimer la tâche ?" : "Supprimer du démarrage ?",
      body: h("p", { text: it.kind === "task"
        ? `La tâche « ${it.title} » sera supprimée du Planificateur de tâches. Le programme reste installé.`
        : `« ${it.title} » ne sera plus lancé au démarrage, et l'entrée disparaîtra de cette liste${it.source.startsWith("folder") ? " (raccourci envoyé à la corbeille)" : ""}. Le programme reste installé. Pour seulement l'empêcher de démarrer, désactivez-le plutôt.` }),
      width: 460,
      actions: [{ label: "Annuler", kind: "ghost" }, { label: "Supprimer", kind: "danger", icon: "trash-2", onClick: () => { act(it, "delete"); } }],
    });
  }

  async function act(it, op, value = null) {
    const key = `${it.kind}:${it.id}`;
    pending.add(key);
    render();
    let res;
    try {
      res = await api.startup_act(it.kind, it.id, op, value);
    } finally {
      pending.delete(key);
    }
    if (res?.error) toast(res.error, "error");
    else if (op === "delete") toast("Supprimé.");
    await load();
  }

  let loaded = false;
  return {
    el,
    actions: [],
    async onShow() { if (!loaded) { loaded = true; await load(); } },
  };
}
