// Section Nettoyage : petits composants partagés par ses onglets.
import { h } from "../dom.js";
import { ico, openPopover } from "../ui.js";

/** Remplace le contenu d'un élément ; null, undefined et false sont ignorés
 *  (replaceChildren les écrirait en texte). */
export function fill(el, ...children) {
  el.replaceChildren(...children.flat(Infinity).filter((c) => c != null && c !== false));
  return el;
}

/** Taille comme l'Explorateur (unités de 1 024). */
export function bytes(n) {
  if (n == null) return "";
  if (n < 1024) return `${n} octet${n > 1 ? "s" : ""}`;
  const units = ["Ko", "Mo", "Go", "To"];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i += 1; }
  return `${v.toLocaleString("fr-FR", { maximumFractionDigits: v < 10 ? 1 : 0 })} ${units[i]}`;
}

export const num = (n) => Number(n || 0).toLocaleString("fr-FR");

/** « 12 éléments », « 1 élément ». */
export function count(n, one, many) {
  return `${num(n)} ${n > 1 ? many : one}`;
}

/** Date courte : « 25 nov. 2026 ». */
export function shortDate(iso) {
  if (!iso) return "";
  const d = new Date(iso.length === 10 ? `${iso}T12:00:00` : iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString("fr-FR", { day: "numeric", month: "short", year: "numeric" });
}

/** « il y a 3 jours », « aujourd'hui »… */
export function ago(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  const days = Math.floor((Date.now() - d.getTime()) / 86400000);
  if (days <= 0) return `aujourd'hui à ${d.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" })}`;
  if (days === 1) return "hier";
  if (days < 30) return `il y a ${days} jours`;
  if (days < 365) return `il y a ${Math.round(days / 30)} mois`;
  return `il y a ${Math.round(days / 365)} an${days >= 730 ? "s" : ""}`;
}

/** Case à cocher (bouton) : state true | false | "mixed". */
export function checkbox(state, onToggle, label = "") {
  const el = h("button", { class: "cl-check", type: "button", role: "checkbox", "aria-label": label || null,
    onClick: (ev) => { ev.stopPropagation(); onToggle(el.getAttribute("aria-checked") !== "true", ev); } });
  setCheck(el, state);
  return el;
}

export function setCheck(el, state) {
  el.setAttribute("aria-checked", state === "mixed" ? "mixed" : state ? "true" : "false");
  fill(el, state === "mixed" ? ico("minus", 12, 2.5) : state ? ico("check", 12, 2.5) : "");
}

/** Interrupteur (activé / désactivé). */
export function toggle(on, onChange, label = "") {
  const el = h("button", { class: `switch${on ? " on" : ""}`, type: "button", role: "switch",
    "aria-checked": on ? "true" : "false", "aria-label": label || null,
    onClick: (ev) => { ev.stopPropagation(); onChange(!el.classList.contains("on")); } });
  return el;
}

export function setToggle(el, on, busy = false) {
  el.classList.toggle("on", !!on);
  el.setAttribute("aria-checked", on ? "true" : "false");
  el.classList.toggle("busy", !!busy);
  el.disabled = !!busy;
}

/** Étiquette (« Administrateur », « Introuvable »…). kind : "" | warn | bad | ok */
export function tag(text, kind = "", tip = "") {
  return h("span", { class: `cl-tag ${kind}`.trim(), text, dataset: tip ? { tip } : {} });
}

/** Icône d'un exécutable (data URL), ou une icône générique. */
export function appIcon(src, fallback = "app-window") {
  return h("span", { class: "cl-app-icon" }, src ? h("img", { src, alt: "" }) : ico(fallback, 18));
}

/** Barre de proportion (0…1). */
export function bar(fraction, kind = "") {
  const el = h("span", { class: `cl-bar ${kind}`.trim() }, h("span"));
  el.firstChild.style.width = `${Math.max(0, Math.min(1, fraction || 0)) * 100}%`;
  return el;
}

/** Icônes chargées par lots (Python lit l'icône de chaque exécutable). */
export function iconLoader(fetch) {
  const cache = new Map();
  const waiting = new Map();
  let timer = 0;
  async function flush() {
    timer = 0;
    const paths = [...waiting.keys()];
    const cbs = new Map(waiting);
    waiting.clear();
    let got = {};
    try { got = (await fetch(paths)) || {}; } catch { got = {}; }
    for (const p of paths) {
      cache.set(p, got[p] || null);
      for (const cb of cbs.get(p) || []) cb(got[p] || null);
    }
  }
  return (path, cb) => {
    if (!path) return;
    if (cache.has(path)) { cb(cache.get(path)); return; }
    if (!waiting.has(path)) waiting.set(path, []);
    waiting.get(path).push(cb);
    if (!timer) timer = setTimeout(flush, 30);
  };
}

/** Bulle « Qu'est-ce que c'est ? » : réponse d'Ollama au fil de l'eau (événement cleaner:explain). */
export function explainPopover(ctx, anchor, key, title, facts) {
  const text = h("div", { class: "cl-explain-text" }, h("span", { class: "muted", text: "Ollama réfléchit…" }));
  const model = h("span", { class: "cl-explain-model" });
  const body = h("div", { class: "cl-explain" },
    h("div", { class: "cl-explain-head" }, ico("sparkles", 14), h("b", { text: title }), model), text,
    h("div", { class: "cl-explain-foot", text: "Réponse d'un modèle local : à vérifier avant de supprimer quoi que ce soit." }));
  let off = () => {};
  const panel = openPopover(body, anchor, {
    cls: "cl-explain-pop", label: title,
    onClose: () => { off(); ctx.api.cleaner_explain_stop(key); },
  });
  off = ctx.on("cleaner:explain", (d) => {
    if (d.key !== key) return;
    if (d.error && !d.text) text.replaceChildren(h("span", { class: "error-text", text: d.error }));
    else text.textContent = d.text || "";
    if (d.done) off();
  });
  ctx.api.cleaner_explain(key, facts).then((r) => {
    if (r?.error) text.replaceChildren(h("span", { class: "error-text", text: r.error }));
    else if (r?.model) model.textContent = r.model;
  });
  return panel;
}
