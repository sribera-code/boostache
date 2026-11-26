// Section Nettoyage : ce que fait CCleaner. Onglets Nettoyage (fichiers inutiles,
// navigateurs, applications, Téléchargements, Nettoyage de disque de Windows),
// Registre, Démarrage, Programmes, Espace disque et Doublons.
import { h } from "../dom.js";
import { ico, iconButton, toast, openModal, openMenuBelow } from "../ui.js";
import { fill, bytes, count, ago, checkbox, setCheck, tag, bar } from "./cleaner_common.js";
import { createRegistryPanel } from "./cleaner_registry.js";
import { createStartupPanel } from "./cleaner_startup.js";
import { createProgramsPanel } from "./cleaner_programs.js";
import { createDiskPanel, createDupesPanel } from "./cleaner_disk.js";

const TABS = [
  ["junk", "Nettoyage", "brush-cleaning", (ctx, state) => createJunkPanel(ctx, state)],
  ["registry", "Registre", "list-tree", createRegistryPanel],
  ["startup", "Démarrage", "rocket", createStartupPanel],
  ["programs", "Programmes", "package", createProgramsPanel],
  ["disk", "Espace disque", "chart-pie", createDiskPanel],
  ["dupes", "Doublons", "files", createDupesPanel],
];

export function createCleanerView(ctx, state) {
  const { store } = ctx;
  let current = TABS.some((t) => t[0] === store.settings.cleaner_tab) ? store.settings.cleaner_tab : "junk";
  const panels = new Map();
  const tabs = h("div", { class: "segmented cl-tabs", role: "tablist" }, ...TABS.map(([id, label, icon]) => h("button", {
    type: "button", role: "tab", dataset: { tab: id, tip: label }, "aria-label": label, onClick: () => show(id),
  }, ico(icon, 14), h("span", { class: "cl-tab-label", text: label }))));
  const actions = h("div", { class: "cl-head-actions" });
  const head = h("header", { class: "view-head cl-head" }, h("span", { class: "view-title", text: "Nettoyage" }), tabs,
    h("span", { class: "head-spacer" }), actions);
  const body = h("div", { class: "cl-body" });
  const el = h("section", { class: "cl", tabindex: "-1" }, head, body);

  function show(id, save = true) {
    if (current !== id) panels.get(current)?.onHide?.();
    current = id;
    for (const b of tabs.children) {
      b.classList.toggle("active", b.dataset.tab === id);
      b.setAttribute("aria-selected", b.dataset.tab === id ? "true" : "false");
    }
    if (!panels.has(id)) {
      const create = TABS.find((t) => t[0] === id)[3];
      const panel = create(ctx, state);
      panels.set(id, panel);
      body.append(panel.el);
    }
    for (const [pid, p] of panels) p.el.hidden = pid !== id;
    fill(actions, ...(panels.get(id).actions || []));
    panels.get(id).onShow?.();
    if (save && store.settings.cleaner_tab !== id) ctx.saveSetting("cleaner_tab", id);
  }

  let shown = false;
  return {
    el,
    onShow() {
      if (!shown) { shown = true; show(current, false); }
      else panels.get(current)?.onShow?.();
    },
    onHide() { panels.get(current)?.onHide?.(); },
    onWindowShown() { if (ctx.isActive("cleaner")) panels.get(current)?.onWindowShown?.(); },
    focus() { el.focus({ preventScroll: true }); },
    reveal(target) {
      if (target?.tab && TABS.some((t) => t[0] === target.tab)) show(target.tab);
      if (!shown) shown = true;
      if (target?.action) panels.get(current)?.run?.(target.action);
    },
  };
}

// ─────────────────────────────────────────────
//  Onglet Nettoyage
// ─────────────────────────────────────────────
const AGE_LABELS = { 0: "Tous", 7: "1 semaine", 30: "1 mois", 90: "3 mois", 365: "1 an" };

function createJunkPanel(ctx) {
  const { api, on } = ctx;
  let st = null;                       // cleaner_state()
  const rules = new Map();             // id → règle (avec checked, running)
  const results = new Map();           // id → mesure
  const cleaned = new Map();           // id → résultat du nettoyage
  const collapsed = new Set();         // groupes repliés (au départ : Développement et Téléchargements sans case cochée)
  let firstRender = true;
  const exclude = new Map();           // id → Set(chemins décochés) (Téléchargements, raccourcis)
  let selected = null;
  let busy = { kind: "" };
  let lastSummary = null;
  let notice = "";

  const statusIcon = h("span", { class: "cl-status-icon" });
  const statusText = h("div", { class: "cl-status-text" });
  const statusSub = h("div", { class: "cl-status-sub" });
  const progress = h("div", { class: "cl-progress", hidden: true }, h("span"));
  const analyzeBtn = h("button", { class: "btn", type: "button", onClick: () => analyze() }, ico("search", 15), "Analyser");
  const cleanBtn = h("button", { class: "btn primary", type: "button", onClick: () => confirmClean() },
    ico("brush-cleaning", 15), h("span", { text: "Nettoyer" }));
  const stopBtn = h("button", { class: "btn", type: "button", hidden: true, onClick: () => api.cleaner_stop() },
    ico("square", 13), "Arrêter");
  const status = h("div", { class: "cl-status" }, statusIcon,
    h("div", { class: "cl-status-main" }, statusText, statusSub), h("div", { class: "cl-status-actions" }, stopBtn, analyzeBtn, cleanBtn),
    progress);
  const list = h("div", { class: "cl-groups" });
  const details = h("aside", { class: "cl-details" });
  const el = h("div", { class: "cl-panel cl-junk" }, status, h("div", { class: "cl-split" }, list, details));

  const cookiesBtn = iconButton("cookie", "Cookies à garder", () => editCookies(), { size: 15, cls: "sm" });

  // ── Données ──────────────────────────────
  async function load() {
    st = await api.cleaner_state();
    rules.clear();
    for (const r of st.rules) rules.set(r.id, r);
    for (const [id, res] of Object.entries(st.results || {})) results.set(id, res);
    busy = st.busy || { kind: "" };
    render();
  }

  const checkedRules = () => [...rules.values()].filter((r) => r.checked);
  const measured = (r) => results.get(r.id);
  const blocked = (r) => (measured(r)?.running?.length ?? r.running?.length) > 0;
  const hidden = (r) => r.system && measured(r)?.hide;

  function cleanable(r) {
    const m = measured(r);
    if (!r.checked || blocked(r) || !m || m.error && !m.size) return 0;
    let size = m.size || 0;
    const ex = exclude.get(r.id);
    if (ex?.size && m.items) size -= m.items.filter((i) => ex.has(i.path)).reduce((a, i) => a + i.size, 0);
    return Math.max(0, size);
  }
  const totalCleanable = () => [...rules.values()].reduce((a, r) => a + cleanable(r), 0);

  // ── Rendu ────────────────────────────────
  function groupsOf() {
    const out = [];
    for (const g of st.groups) {
      if (g.id === "browsers") {
        const subs = st.browsers.map((b) => ({ ...b, rules: [...rules.values()].filter((r) => r.group === b.id) }))
          .filter((b) => b.rules.length);
        if (subs.length) out.push({ ...g, subs, rules: subs.flatMap((s) => s.rules) });
        continue;
      }
      const rs = [...rules.values()].filter((r) => r.group === g.id && !hidden(r));
      if (rs.length) out.push({ ...g, rules: rs });
    }
    return out;
  }

  function render() {
    if (!st) return;
    renderStatus();
    const groups = groupsOf();
    if (firstRender) {
      firstRender = false;
      for (const g of groups) if (["dev", "downloads"].includes(g.id) && !g.rules.some((r) => r.checked)) collapsed.add(g.id);
    }
    fill(list, ...groups.map(renderGroup));
    if (selected && !rules.has(selected)) selected = null;
    renderDetails();
  }

  function sumSize(rs) {
    return rs.reduce((a, r) => a + (r.checked && !blocked(r) ? (measured(r)?.size || 0) : 0), 0);
  }

  function groupCheck(rs) {
    const on = rs.filter((r) => r.checked).length;
    return on === 0 ? false : on === rs.length ? true : "mixed";
  }

  function renderGroup(g) {
    const open = !collapsed.has(g.id);
    const size = sumSize(g.rules);
    const anyMeasured = g.rules.some((r) => measured(r));
    const check = checkbox(groupCheck(g.rules), (on) => setChecked(g.rules.map((r) => r.id), on), `Tout ${g.label}`);
    const extra = [];
    if (g.id === "browsers") extra.push(cookiesBtn);
    if (g.id === "downloads") extra.push(ageButton());
    if (g.id === "system") {
      const needAdmin = g.rules.some((r) => measured(r)?.needs_admin);
      if (needAdmin && !st.elevated) {
        extra.push(h("button", { class: "btn ghost sm", type: "button", disabled: !!busy.kind,
          dataset: { tip: "Certaines catégories ne se mesurent qu'en administrateur (fenêtre UAC)" },
          onClick: (ev) => { ev.stopPropagation(); analyze(g.rules.map((r) => r.id), true); } },
          ico("shield", 13), "Mesurer en administrateur"));
      }
    }
    const header = h("div", { class: "cl-group-head", onClick: () => toggleGroup(g.id) },
      check, h("span", { class: "cl-group-icon" }, ico(g.icon, 15)), h("span", { class: "cl-group-title", text: g.label }),
      h("span", { class: "cl-group-count", text: `${g.rules.filter((r) => r.checked).length}/${g.rules.length}` }),
      h("span", { class: "head-spacer" }), ...extra,
      h("span", { class: "cl-size", text: anyMeasured ? bytes(size) : "" }),
      h("span", { class: `cl-chevron${open ? " open" : ""}` }, ico("chevron-down", 14)));
    const card = h("div", { class: "cl-group", dataset: { group: g.id } }, header);
    if (open) {
      if (g.subs) {
        for (const s of g.subs) card.append(renderSubgroup(s));
      } else {
        card.append(h("div", { class: "cl-rules" }, ...g.rules.map(renderRule)));
      }
    }
    return card;
  }

  function renderSubgroup(s) {
    const running = s.rules.find((r) => blocked(r));
    const appName = running?.app_name || s.label;
    const check = checkbox(groupCheck(s.rules), (on) => setChecked(s.rules.map((r) => r.id), on), `Tout ${s.label}`);
    const head = h("div", { class: "cl-sub-head" }, check, h("span", { class: "cl-sub-title", text: s.label }),
      h("span", { class: "head-spacer" }),
      h("span", { class: "cl-size", text: s.rules.some((r) => measured(r)) ? bytes(sumSize(s.rules)) : "" }));
    const box = h("div", { class: "cl-sub" }, head);
    if (running) {
      const exes = running.apps;
      const closeBtn = h("button", { class: "btn sm", type: "button", onClick: () => closeApp(exes, appName, false, closeBtn) },
        ico("x", 13), `Fermer ${appName}`);
      box.append(h("div", { class: "cl-running" }, ico("triangle-alert", 14),
        h("span", { text: `${appName} est ouvert : ses données ne seront pas nettoyées.` }), closeBtn));
    }
    box.append(h("div", { class: "cl-rules" }, ...s.rules.map(renderRule)));
    return box;
  }

  function renderRule(r) {
    const m = measured(r);
    const c = cleaned.get(r.id);
    const right = [];
    if (busy.kind && busy.label && busyRule() === r.id) right.push(h("span", { class: "cl-spin" }, ico("loader-circle", 13)));
    if (m?.error && !m.size) right.push(tag(m.needs_admin ? "Administrateur" : "Erreur", m.needs_admin ? "warn" : "bad", m.error));
    else if (m?.locked) right.push(tag("Verrouillé", "warn", "Fichier utilisé par une autre application (antivirus, navigateur en arrière-plan…)"));
    if (c?.freed && !m?.size) right.push(h("span", { class: "cl-freed", text: `${bytes(c.freed)} libérés` }));
    const info = m ? ruleInfo(r, m) : "";
    const row = h("div", { class: `cl-rule${selected === r.id ? " selected" : ""}${blocked(r) ? " blocked" : ""}`,
      dataset: { id: r.id }, onClick: () => select(r.id) },
      checkbox(r.checked, (on) => setChecked([r.id], on), r.label),
      h("span", { class: "cl-rule-label" }, h("span", { text: r.label }),
        r.warn ? tag(r.warn, "warn") : null, r.admin && !st.elevated ? h("span", { class: "cl-admin", dataset: { tip: "Demande les droits d'administrateur (fenêtre UAC)" } }, ico("shield", 12)) : null,
        r.recycle ? h("span", { class: "cl-admin", dataset: { tip: "Envoyé à la corbeille" } }, ico("trash-2", 12)) : null),
      ...right,
      h("span", { class: "cl-rule-info", text: info }),
      h("span", { class: "cl-size", text: m && (m.size || !r.unit) ? bytes(m.size || 0) : "" }));
    return row;
  }

  function ruleInfo(r, m) {
    if (r.special === "dns" || r.id === "win.dns") return "";
    if (r.unit && m.rows != null) return count(m.rows, r.unit.replace(/s$/, ""), r.unit);
    if (r.unit) return m.count ? count(m.count, r.unit.replace(/s$/, ""), r.unit) : "";
    if (r.system) return "";
    return m.count ? count(m.count, "fichier", "fichiers") : "";
  }

  function busyRule() {
    const label = busy.label || "";
    for (const r of rules.values()) {
      const full = r.app_name ? `${r.app_name} : ${r.label}` : r.label;
      if (full === label) return r.id;
    }
    return null;
  }

  function renderStatus() {
    const total = totalCleanable();
    const anyMeasured = results.size > 0;
    const running = busy.kind;
    analyzeBtn.hidden = !!running;
    cleanBtn.hidden = !!running;
    stopBtn.hidden = !running;
    cleanBtn.disabled = !anyMeasured || !cleanList().length;
    cleanBtn.lastChild.textContent = total > 0 ? `Nettoyer ${bytes(total)}` : "Nettoyer";
    progress.hidden = !running;
    if (running) {
      const frac = busy.total ? busy.done / busy.total : 0;
      progress.firstChild.style.width = `${Math.round(frac * 100)}%`;
      fill(statusIcon, ico("loader-circle", 22));
      statusIcon.className = "cl-status-icon busy";
      statusText.textContent = running === "analyze" ? "Analyse en cours…" : "Nettoyage en cours…";
      statusSub.textContent = busy.label ? `${busy.label}${busy.total ? ` (${busy.done + 1}/${busy.total})` : ""}` : "";
      return;
    }
    if (lastSummary?.kind === "clean") {
      fill(statusIcon, ico("circle-check", 22));
      statusIcon.className = "cl-status-icon ok";
      statusText.textContent = lastSummary.freed ? `${bytes(lastSummary.freed)} libérés` : "Nettoyage terminé";
      const skipped = [...cleaned.values()].filter((c) => c.skipped);
      const failed = [...cleaned.values()].reduce((a, c) => a + (c.failed || 0), 0);
      statusSub.textContent = [
        lastSummary.count ? count(lastSummary.count, "élément effacé", "éléments effacés") : "",
        failed ? `${count(failed, "fichier utilisé", "fichiers utilisés")} laissé${failed > 1 ? "s" : ""}` : "",
        skipped.length ? `${count(skipped.length, "catégorie sautée", "catégories sautées")} (${skipped[0].skipped})` : "",
      ].filter(Boolean).join(" · ") || notice;
      return;
    }
    statusIcon.className = "cl-status-icon";
    if (anyMeasured) {
      fill(statusIcon, ico("brush-cleaning", 22));
      statusText.textContent = total > 0 ? `${bytes(total)} peuvent être libérés` : "Rien à nettoyer dans la sélection";
      const n = checkedRules().filter((r) => cleanable(r) > 0).length;
      statusSub.textContent = [n ? count(n, "catégorie", "catégories") + " cochée" + (n > 1 ? "s" : "") : "",
        lastLine()].filter(Boolean).join(" · ") || notice;
    } else {
      fill(statusIcon, ico("brush-cleaning", 22));
      statusText.textContent = "Analysez pour voir ce qui peut être libéré";
      statusSub.textContent = lastLine() || "Rien n'est effacé avant d'appuyer sur « Nettoyer ».";
    }
  }

  function lastLine() {
    const last = st?.last;
    return last?.when ? `Dernier nettoyage ${ago(last.when)}${last.freed ? ` (${bytes(last.freed)})` : ""}` : "";
  }

  // ── Détails de la règle choisie ──────────
  function select(id) {
    selected = selected === id ? null : id;
    for (const row of list.querySelectorAll(".cl-rule")) row.classList.toggle("selected", row.dataset.id === selected);
    renderDetails();
  }

  function renderDetails() {
    const r = selected && rules.get(selected);
    if (!r) {
      fill(details, h("div", { class: "cl-details-empty" }, ico("info", 18),
        h("p", { text: "Cliquez sur une catégorie pour voir ce qu'elle contient et ce qui sera effacé." }),
        h("p", { class: "muted", text: "Les données d'une application ouverte ne sont jamais touchées ; les liens et jonctions ne sont pas suivis." })));
      return;
    }
    const m = measured(r);
    const head = h("div", { class: "cl-d-head" },
      h("div", { class: "cl-d-title" }, r.app_name ? h("span", { class: "muted", text: `${r.app_name} · ` }) : null, r.label),
      iconButton("x", "Fermer", () => select(r.id), { size: 14, cls: "sm" }));
    const facts = [];
    if (m) {
      if (m.size || !r.unit) facts.push(["Taille", bytes(m.size || 0)]);
      const info = ruleInfo(r, m);
      if (info) facts.push(["Contenu", info]);
      if (m.error) facts.push(["Remarque", m.error]);
      if (m.locked) facts.push(["Remarque", "Base utilisée par une autre application : elle ne peut pas être nettoyée maintenant."]);
      if (m.running?.length) facts.push(["Remarque", `${r.app_name || m.running[0]} est ouvert : rien ne sera effacé.`]);
    } else facts.push(["Taille", "pas encore mesurée"]);
    const c = cleaned.get(r.id);
    if (c) facts.push(["Dernier nettoyage", c.skipped ? `sauté : ${c.skipped}` : c.error ? c.error
      : `${bytes(c.freed)} libérés${c.failed ? `, ${count(c.failed, "élément utilisé laissé", "éléments utilisés laissés")}` : ""}`]);
    const nodes = [head, h("p", { class: "cl-d-desc", text: r.desc }),
      h("dl", { class: "cl-d-facts" }, ...facts.flatMap(([k, v]) => [h("dt", { text: k }), h("dd", { text: v })]))];
    if (m?.items?.length) nodes.push(r.entries || r.special === "shortcuts" ? entryList(r, m) : fileList(m));
    fill(details, ...nodes);
  }

  function fileList(m) {
    const max = m.items[0]?.size || 1;
    return h("div", { class: "cl-d-files" },
      h("div", { class: "cl-d-files-title", text: m.items.length < m.count ? `Les ${m.items.length} plus gros fichiers` : "Fichiers" }),
      ...m.items.map((i) => h("div", { class: "cl-file", dataset: { tip: i.path }, onDblclick: () => api.reveal_path(i.path) },
        h("span", { class: "cl-file-name", text: shortPath(i.path) }), bar(i.size / max), h("span", { class: "cl-size", text: bytes(i.size) }))));
  }

  function entryList(r, m) {
    const ex = exclude.get(r.id) || new Set();
    exclude.set(r.id, ex);
    const rows = m.items.map((i) => {
      const cb = checkbox(!ex.has(i.path), (on) => {
        if (on) ex.delete(i.path); else ex.add(i.path);
        setCheck(cb, on);
        renderStatus();
      }, i.path);
      return h("div", { class: "cl-file entry", dataset: { tip: i.target ? `${i.path}\n→ ${i.target}` : i.path } }, cb,
        h("span", { class: "cl-file-icon" }, ico(i.dir ? "folder" : "file", 13)),
        h("span", { class: "cl-file-name", text: baseName(i.path) }),
        i.date ? h("span", { class: "cl-file-date", text: ago(new Date(i.date * 1000).toISOString()) }) : null,
        iconButton("folder-open", "Afficher dans l'Explorateur", () => api.reveal_path(i.path), { size: 13, cls: "sm" }),
        h("span", { class: "cl-size", text: bytes(i.size) }));
    });
    return h("div", { class: "cl-d-files" },
      h("div", { class: "cl-d-files-title", text: r.special === "shortcuts" ? "Raccourcis cassés (décochez ceux à garder)" : "Éléments (décochez ceux à garder)" }), ...rows);
  }

  const baseName = (p) => p.split("\\").pop();
  function shortPath(p) {
    const parts = p.split("\\");
    return parts.length > 4 ? `${parts.slice(0, 2).join("\\")}\\…\\${parts.slice(-2).join("\\")}` : p;
  }

  // ── Actions ──────────────────────────────
  function setChecked(ids, on) {
    for (const id of ids) { const r = rules.get(id); if (r) r.checked = on; }
    api.cleaner_check(ids, on);
    render();
  }

  function toggleGroup(id) {
    if (collapsed.has(id)) collapsed.delete(id); else collapsed.add(id);
    render();
  }

  async function analyze(ids = null, elevated = false) {
    lastSummary = null;
    cleaned.clear();
    notice = "";
    if (!ids) results.clear();
    const ok = await api.cleaner_analyze(ids, elevated);
    if (!ok) { toast("Une analyse ou un nettoyage est déjà en cours.", "info"); return; }
    busy = { kind: "analyze", label: "", done: 0, total: 0 };
    render();
  }

  /** Règles cochées qui ont quelque chose à effacer (taille, lignes, entrées), ou une action sans taille. */
  function cleanList() {
    return checkedRules().filter((r) => {
      const m = measured(r);
      if (blocked(r) || !m) return false;
      if (r.id === "win.dns") return true;
      return cleanable(r) > 0 || (m.rows || 0) > 0 || (r.unit || r.special === "clipboard") && (m.count || 0) > 0;
    });
  }

  function confirmClean() {
    const chosen = cleanList();
    if (!chosen.length) { toast("Rien à nettoyer dans la sélection.", "info"); return; }
    const total = chosen.reduce((a, r) => a + cleanable(r), 0);
    const recycled = chosen.filter((r) => r.recycle);
    const admin = chosen.some((r) => r.admin) && !st.elevated;
    const warns = chosen.filter((r) => r.warn);
    const body = h("div", { class: "cl-confirm" },
      h("p", {}, `${count(chosen.length, "catégorie", "catégories")} : `, h("b", { text: bytes(total) }),
        " seront libérés. Ce qui est effacé ne peut pas être récupéré",
        recycled.length ? " (sauf les éléments envoyés à la corbeille : Téléchargements, raccourcis)." : "."),
      warns.length ? h("ul", {}, ...warns.map((r) => h("li", {}, h("b", { text: `${r.app_name ? `${r.app_name} · ` : ""}${r.label}` }), ` : ${r.warn.toLowerCase()}.`))) : null,
      admin ? h("p", { class: "muted" }, ico("shield", 13), " Les catégories de Windows demandent les droits d'administrateur : une fenêtre UAC va s'ouvrir.") : null);
    openModal({
      title: "Nettoyer ?", body, width: 480,
      actions: [
        { label: "Annuler", kind: "ghost" },
        { label: `Nettoyer ${bytes(total)}`, kind: "primary", icon: "brush-cleaning", onClick: () => { clean(chosen); } },
      ],
    });
  }

  async function clean(chosen) {
    cleaned.clear();
    lastSummary = null;
    const ex = {};
    for (const [id, set] of exclude) if (set.size) ex[id] = [...set];
    const ok = await api.cleaner_clean(chosen.map((r) => r.id), ex);
    if (!ok) { toast("Une analyse ou un nettoyage est déjà en cours.", "info"); return; }
    busy = { kind: "clean", label: "", done: 0, total: chosen.length };
    render();
  }

  async function closeApp(exes, appName, force, btn) {
    btn.disabled = true;
    const res = await api.cleaner_close_apps(exes, force);
    btn.disabled = false;
    applyRunning(res.running);
    if (res.left?.length) {
      openModal({
        title: `${appName} est toujours ouvert`,
        body: h("p", { text: `${appName} n'a pas fermé ses fenêtres ou continue en arrière-plan. Le forcer à se fermer peut faire perdre ce qui n'est pas enregistré (il proposera de rouvrir les onglets).` }),
        width: 440,
        actions: [{ label: "Annuler", kind: "ghost" },
          { label: "Forcer la fermeture", kind: "danger", onClick: () => { closeApp(exes, appName, true, btn); } }],
      });
    } else toast(`${appName} fermé.`);
  }

  function applyRunning(map) {
    for (const [id, running] of Object.entries(map || {})) {
      const r = rules.get(id);
      if (r) r.running = running;
      const m = results.get(id);
      if (m) m.running = running;
    }
    render();
  }

  function ageButton() {
    const days = st.download_days || 0;
    const btn = h("button", { class: "btn ghost sm", type: "button", dataset: { tip: "Âge minimal des éléments du dossier Téléchargements" },
      onClick: (ev) => {
        ev.stopPropagation();
        openMenuBelow([{ section: "Plus anciens que" }, ...st.download_choices.map((d) => ({
          label: AGE_LABELS[d] || `${d} jours`, checked: d === days,
          onSelect: async () => { await api.cleaner_download_days(d); await load(); analyze([...rules.values()].filter((r) => r.group === "downloads").map((r) => r.id)); },
        }))], btn, "right");
      } }, ico("clock", 13), days ? `Plus de ${AGE_LABELS[days]}` : "Tous", ico("chevron-down", 12));
    return btn;
  }

  function editCookies() {
    const area = h("textarea", { class: "field cl-cookies-area", rows: 8, placeholder: "google.com\nyoutube.com\nmabanque.fr",
      spellcheck: "false" });
    area.value = (st.keep_cookies || []).join("\n");
    openModal({
      title: "Cookies à garder",
      subtitle: "Un site par ligne : ses cookies (et ceux de ses sous-domaines) restent, vous restez connecté.",
      body: h("div", {}, area, h("p", { class: "muted cl-cookies-note", text: "Les cookies ne sont effacés que si la catégorie « Cookies » d'un navigateur est cochée." })),
      width: 460,
      actions: [{ label: "Annuler", kind: "ghost" }, {
        label: "Enregistrer", kind: "primary", onClick: async () => {
          const saved = await api.cleaner_keep_cookies(area.value.split(/[\s,;]+/).filter(Boolean));
          st.keep_cookies = saved;
          toast(saved.length ? `${count(saved.length, "site gardé", "sites gardés")}.` : "Aucun site gardé.");
          await load();
        },
      }],
    });
    setTimeout(() => area.focus(), 0);
  }

  // ── Événements de Python ─────────────────
  on("cleaner:measure", (res) => {
    results.set(res.id, res);
    const r = rules.get(res.id);
    if (r) r.running = res.running || [];
    scheduleRender();
  });
  on("cleaner:cleaned", (res) => { cleaned.set(res.id, res); scheduleRender(); });
  on("cleaner:busy", (b) => { busy = b; scheduleStatus(); });
  on("cleaner:notice", (n) => { toast(n.text, n.kind || "info"); notice = n.text; });
  on("cleaner:finished", (s) => {
    busy = { kind: "" };
    if (s.error) toast(`Nettoyage : ${s.error}`, "error");
    if (s.kind === "clean") {
      lastSummary = s;
      if (s.last && st) st.last = s.last;
      if (!s.stopped) toast(s.freed ? `${bytes(s.freed)} libérés.` : "Nettoyage terminé.");
      for (const set of exclude.values()) set.clear();
    }
    render();
  });

  let renderTimer = 0;
  function scheduleRender() {
    if (renderTimer) return;
    renderTimer = requestAnimationFrame(() => { renderTimer = 0; render(); });
  }
  let statusTimer = 0;
  function scheduleStatus() {
    if (statusTimer) return;
    statusTimer = requestAnimationFrame(() => {
      statusTimer = 0;
      renderStatus();
      for (const row of list.querySelectorAll(".cl-rule")) {
        const spin = row.querySelector(".cl-spin");
        const on = busy.kind && busyRule() === row.dataset.id;
        if (on && !spin) row.querySelector(".cl-rule-info").before(h("span", { class: "cl-spin" }, ico("loader-circle", 13)));
        if (!on && spin) spin.remove();
      }
    });
  }

  let loaded = false;
  return {
    el,
    actions: [],
    async onShow() {
      if (!loaded) { loaded = true; await load(); }
      else if (!busy.kind) applyRunning(await api.cleaner_running());
    },
    async onWindowShown() { if (loaded && !busy.kind) applyRunning(await api.cleaner_running()); },
    run(action) { if (action === "analyze" && !busy.kind) analyze(); },
  };
}

