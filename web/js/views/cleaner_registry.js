// Section Nettoyage, onglet Registre : entrées qui désignent un fichier ou un
// programme disparu (regclean.py), corrigées après une sauvegarde .reg.
import { h } from "../dom.js";
import { ico, iconButton, toast, openModal, openPopover } from "../ui.js";
import { fill, bytes, count, ago, checkbox, setCheck, tag } from "./cleaner_common.js";

export function createRegistryPanel(ctx) {
  const { api } = ctx;
  let st = null;                     // registry_state()
  let issues = null;                 // dernière analyse
  const unchecked = new Set();       // problèmes décochés
  const collapsed = new Set();
  let busy = "";
  let lastFix = null;

  const statusIcon = h("span", { class: "cl-status-icon" }, ico("list-tree", 22));
  const statusText = h("div", { class: "cl-status-text" });
  const statusSub = h("div", { class: "cl-status-sub" });
  const scanBtn = h("button", { class: "btn", type: "button", onClick: () => scan() }, ico("search", 15), "Rechercher les problèmes");
  const fixBtn = h("button", { class: "btn primary", type: "button", onClick: () => confirmFix() }, ico("wrench", 15), h("span", { text: "Corriger" }));
  const status = h("div", { class: "cl-status" }, statusIcon, h("div", { class: "cl-status-main" }, statusText, statusSub),
    h("div", { class: "cl-status-actions" }, scanBtn, fixBtn));
  const rulesBox = h("div", { class: "cl-reg-rules" });
  const listBox = h("div", { class: "cl-groups" });
  const note = h("div", { class: "cl-note" }, ico("info", 14), h("span", {},
    "Microsoft rappelle que nettoyer le registre n'accélère pas Windows : on retire des restes de programmes supprimés. ",
    "Seules les entrées dont le fichier visé est sûrement absent (disque fixe, chemin complet) sont signalées, ",
    "et une sauvegarde .reg est faite avant chaque correction."));
  const el = h("div", { class: "cl-panel cl-registry" }, status, note,
    h("div", { class: "cl-split" }, listBox, h("aside", { class: "cl-details" }, rulesBox)));
  const backupsBtn = h("button", { class: "btn ghost sm", type: "button", onClick: () => showBackups() },
    ico("archive-restore", 14), "Sauvegardes");

  async function load() {
    st = await api.registry_state();
    render();
  }

  const enabled = () => new Set(st?.enabled || []);
  const ruleLabel = (id) => st.rules.find((r) => r.id === id)?.label || id;
  const chosen = () => (issues || []).filter((i) => !unchecked.has(i.id));

  function render() {
    if (!st) return;
    renderStatus();
    renderRules();
    renderIssues();
  }

  function renderStatus() {
    scanBtn.disabled = !!busy;
    const n = chosen().length;
    fixBtn.hidden = !issues || !issues.length;
    fixBtn.disabled = !!busy || !n;
    fixBtn.lastChild.textContent = n ? `Corriger ${n === issues.length ? "tout" : "la sélection"} (${n})` : "Corriger";
    statusIcon.className = `cl-status-icon${busy ? " busy" : lastFix ? " ok" : ""}`;
    fill(statusIcon, ico(busy ? "loader-circle" : lastFix ? "circle-check" : "list-tree", 22));
    if (busy) {
      statusText.textContent = busy === "scan" ? "Recherche en cours…" : "Correction en cours…";
      statusSub.textContent = busy === "fix" ? "Une fenêtre UAC peut s'ouvrir pour les entrées de tous les comptes." : "";
    } else if (lastFix) {
      statusText.textContent = `${count(lastFix.fixed.length, "entrée corrigée", "entrées corrigées")}`;
      statusSub.textContent = [lastFix.failed.length ? `${count(lastFix.failed.length, "échec", "échecs")}${lastFix.denied ? " (droits refusés)" : ""}` : "",
        lastFix.backup ? `sauvegarde ${lastFix.backup.split("\\").pop()}` : ""].filter(Boolean).join(" · ");
    } else if (issues) {
      statusText.textContent = issues.length ? `${count(issues.length, "problème trouvé", "problèmes trouvés")}` : "Aucun problème trouvé";
      const admin = chosen().filter((i) => i.admin).length;
      statusSub.textContent = issues.length ? (admin && !st.elevated
        ? `${count(admin, "entrée demande", "entrées demandent")} les droits d'administrateur (une fenêtre UAC)` : "Décochez ce que vous voulez garder.")
        : "Le registre ne contient pas de restes pour les règles cochées.";
    } else {
      statusText.textContent = "Recherchez les restes de programmes supprimés";
      const last = st.backups?.[0];
      statusSub.textContent = last ? `Dernière sauvegarde ${ago(last.date)}` : "Rien n'est modifié avant d'appuyer sur « Corriger ».";
    }
  }

  function renderRules() {
    const on = enabled();
    const all = st.rules.every((r) => on.has(r.id));
    fill(rulesBox, 
      h("div", { class: "cl-reg-rules-head" },
        checkbox(all ? true : on.size ? "mixed" : false, (v) => setRules(v ? st.rules.map((r) => r.id) : []), "Toutes les règles"),
        h("b", { text: "Règles analysées" }), h("span", { class: "head-spacer" }), backupsBtn),
      ...st.rules.map((r) => {
        const n = (issues || []).filter((i) => i.rule === r.id).length;
        return h("div", { class: "cl-reg-rule", dataset: { tip: r.desc } },
          checkbox(on.has(r.id), (v) => { const s = enabled(); if (v) s.add(r.id); else s.delete(r.id); setRules([...s]); }, r.label),
          h("span", { class: "cl-reg-rule-label", text: r.label }),
          issues && on.has(r.id) ? h("span", { class: `cl-reg-n${n ? " some" : ""}`, text: n ? String(n) : "0" }) : null);
      }));
  }

  function renderIssues() {
    if (!issues) {
      fill(listBox, h("div", { class: "empty" }, h("div", { class: "glyph" }, ico("list-tree", 26)),
        h("h3", { text: "Registre de Windows" }),
        h("p", { text: "La recherche lit le registre sans rien modifier : programmes désinstallés encore listés, démarrages, "
          + "règles du pare-feu, polices, sons et composants qui désignent un fichier supprimé." })));
      return;
    }
    if (!issues.length) {
      fill(listBox, h("div", { class: "empty" }, h("div", { class: "glyph ok" }, ico("circle-check", 26)),
        h("h3", { text: "Rien à corriger" })));
      return;
    }
    const groups = st.rules.map((r) => ({ ...r, items: issues.filter((i) => i.rule === r.id) })).filter((g) => g.items.length);
    fill(listBox, ...groups.map((g) => {
      const open = !collapsed.has(g.id);
      const on = g.items.filter((i) => !unchecked.has(i.id)).length;
      const card = h("div", { class: "cl-group" },
        h("div", { class: "cl-group-head", onClick: () => { if (collapsed.has(g.id)) collapsed.delete(g.id); else collapsed.add(g.id); renderIssues(); } },
          checkbox(on === 0 ? false : on === g.items.length ? true : "mixed", (v) => {
            for (const i of g.items) { if (v) unchecked.delete(i.id); else unchecked.add(i.id); }
            render();
          }, g.label),
          h("span", { class: "cl-group-title", text: g.label }),
          h("span", { class: "cl-group-count", text: String(g.items.length) }),
          h("span", { class: "head-spacer" }),
          h("span", { class: `cl-chevron${open ? " open" : ""}` }, ico("chevron-down", 14))));
      if (open) {
        card.append(h("div", { class: "cl-rules" }, ...g.items.map((i) => {
          const cb = checkbox(!unchecked.has(i.id), (v) => {
            if (v) unchecked.delete(i.id); else unchecked.add(i.id);
            setCheck(cb, v);
            renderStatus();
            renderRules();
          }, i.label);
          const key = `${i.hive}\\${i.key}${i.value ? ` → ${i.value || "(par défaut)"}` : ""}`;
          return h("div", { class: "cl-issue", dataset: { tip: key } }, cb,
            h("div", { class: "cl-issue-main" },
              h("div", { class: "cl-issue-label" }, h("span", { text: i.label }), i.admin && !st.elevated
                ? h("span", { class: "cl-admin", dataset: { tip: "Demande les droits d'administrateur" } }, ico("shield", 12)) : null),
              detailLine(i.detail)),
            iconButton("copy", "Copier la clé", (ev) => { ev.stopPropagation(); ctx.copy(`${i.hive === "HKCU" ? "HKEY_CURRENT_USER" : "HKEY_LOCAL_MACHINE"}\\${i.key}`); }, { size: 13, cls: "sm" }));
        })));
      }
      return card;
    }));
  }

  /** « Introuvable : C:\…\x.exe » → texte, puis chemin en police à chasse fixe. */
  function detailLine(detail) {
    const m = /^(.*?) : ([A-Za-z]:\\.*|\\\\.*)$/.exec(detail || "");
    if (!m) return h("div", { class: "cl-issue-detail prose", text: detail });
    return h("div", { class: "cl-issue-detail" }, h("span", { class: "prose", text: `${m[1]} : ` }), h("span", { text: m[2] }));
  }

  async function setRules(ids) {
    st.enabled = await api.registry_rules(ids);
    render();
  }

  async function scan() {
    busy = "scan";
    lastFix = null;
    renderStatus();
    try {
      const res = await api.registry_scan();
      issues = res.issues || [];
      unchecked.clear();
    } finally {
      busy = "";
      render();
    }
  }

  function confirmFix() {
    const list = chosen();
    if (!list.length) return;
    const admin = list.some((i) => i.admin) && !st.elevated;
    openModal({
      title: "Corriger le registre ?",
      body: h("div", { class: "cl-confirm" },
        h("p", {}, `${count(list.length, "entrée sera supprimée", "entrées seront supprimées")} (ou vidée pour un son). `,
          "Une sauvegarde .reg est enregistrée avant : elle se restaure depuis « Sauvegardes » ou par un double clic."),
        admin ? h("p", { class: "muted" }, ico("shield", 13), " Les entrées de tous les comptes, du pare-feu et des services demandent les droits d'administrateur : une fenêtre UAC va s'ouvrir.") : null),
      width: 480,
      actions: [{ label: "Annuler", kind: "ghost" }, { label: `Corriger (${list.length})`, kind: "primary", icon: "wrench", onClick: () => { fix(list); } }],
    });
  }

  async function fix(list) {
    busy = "fix";
    renderStatus();
    let res;
    try {
      res = await api.registry_fix(list.map((i) => i.id));
    } finally {
      busy = "";
    }
    lastFix = res;
    const done = new Set([...(res.fixed || []), ...(res.gone || [])]);
    issues = issues.filter((i) => !done.has(i.id));
    st = await api.registry_state();
    render();
    if (res.fixed?.length) toast(`${count(res.fixed.length, "entrée corrigée", "entrées corrigées")}.`);
    if (res.failed?.length) toast(res.denied ? "Droits d'administrateur refusés : certaines entrées restent." : `${count(res.failed.length, "entrée n'a", "entrées n'ont")} pas pu être corrigée${res.failed.length > 1 ? "s" : ""} : ${res.failed[0].error}`, "error");
  }

  async function showBackups() {
    const backups = await api.registry_backups();
    const box = h("div", { class: "cl-backups" });
    const renderList = (items) => fill(box, 
      h("div", { class: "cl-backups-head" }, h("b", { text: "Sauvegardes du registre" }), h("span", { class: "head-spacer" }),
        h("button", { class: "btn ghost sm", type: "button", onClick: () => api.registry_open_folder() }, ico("folder-open", 13), "Dossier")),
      items.length ? null : h("p", { class: "muted", text: "Aucune sauvegarde : elles sont créées à chaque correction." }),
      ...items.map((b) => h("div", { class: "cl-backup" },
        h("div", { class: "cl-backup-main" }, h("div", { text: ago(b.date) }),
          h("div", { class: "muted", text: `${count(b.keys, "clé", "clés")} · ${bytes(b.size)}${b.admin ? " · tous les comptes" : ""}` })),
        h("button", { class: "btn sm", type: "button", onClick: async (ev) => {
          ev.currentTarget.disabled = true;
          const r = await api.registry_restore(b.path);
          if (r?.error) toast(`Restauration impossible : ${r.error}`, "error");
          else { toast("Sauvegarde restaurée."); if (issues) scan(); }
          panel.close();
        } }, ico("undo-2", 13), "Restaurer"),
        iconButton("trash-2", "Supprimer la sauvegarde", async () => {
          if (await api.registry_delete_backup(b.path)) renderList(await api.registry_backups());
        }, { size: 13, cls: "sm" }))));
    renderList(backups);
    const panel = openPopover(box, backupsBtn, { cls: "cl-backups-pop", label: "Sauvegardes du registre" });
  }

  let loaded = false;
  return {
    el,
    actions: [],
    async onShow() { if (!loaded) { loaded = true; await load(); } },
  };
}
