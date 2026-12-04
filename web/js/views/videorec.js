// Enregistreur, onglet Vidéo : enregistre un écran ou une fenêtre en MP4, avec le
// son du PC et/ou le micro (les périphériques choisis dans l'onglet Audio) ;
// liste, lecture, renommage des vidéos du dossier choisi (Vidéos\Boostache par défaut).
import { h, plural, isTyping } from "../dom.js";
import { ico, iconButton, openMenu, openMenuBelow, openModal, toast } from "../ui.js";

const AUDIO = [
  ["none", "Aucun", "Vidéo muette"],
  ["output", "Son du PC", "Tout ce que vous entendez : vidéos, jeux, appels"],
  ["both", "PC + micro", "Le son du PC et votre voix, pour commenter"],
  ["mic", "Micro", "Seulement votre voix"],
];
const SIZES = { 720: "720p", 1080: "1080p", 1440: "1440p", 0: "Taille réelle" };
const SIZE_TIPS = {
  720: "Vidéo réduite à 720 lignes : fichiers légers",
  1080: "Vidéo réduite à 1080 lignes (Full HD) : conseillé",
  1440: "Vidéo réduite à 1440 lignes",
  0: "Taille réelle de l'écran ou de la fenêtre : en 4K, l'ordinateur peut ne pas suivre (images sautées)",
};

function clock(seconds) {
  const s = Math.max(0, Math.floor(seconds || 0));
  const mm = String(Math.floor(s / 60) % 60).padStart(s >= 3600 ? 2 : 1, "0");
  const ss = String(s % 60).padStart(2, "0");
  return s >= 3600 ? `${Math.floor(s / 3600)}:${mm}:${ss}` : `${mm}:${ss}`;
}

function size(bytes) {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} Ko`;
  const mb = bytes / (1024 * 1024);
  if (mb >= 1024) return `${(mb / 1024).toLocaleString("fr-FR", { maximumFractionDigits: 1 })} Go`;
  return `${mb.toLocaleString("fr-FR", { maximumFractionDigits: mb < 10 ? 1 : 0 })} Mo`;
}

function when(iso) {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const time = d.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
  const today = new Date();
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
  if (d.toDateString() === today.toDateString()) return `Aujourd'hui, ${time}`;
  if (d.toDateString() === yesterday.toDateString()) return `Hier, ${time}`;
  const opts = { day: "numeric", month: "short", ...(d.getFullYear() !== today.getFullYear() ? { year: "numeric" } : {}) };
  return `${d.toLocaleDateString("fr-FR", opts)}, ${time}`;
}

function meterWidth(peak) {
  if (!peak || peak <= 0) return 0;
  return Math.max(0, Math.min(1, (20 * Math.log10(peak) + 60) / 60));
}

/** Onglet Vidéo. onSession(recording) : la section suit l'état (pastille de la barre latérale). */
export function createVideoPanel(ctx, state, { onSession } = {}) {
  const { api, on, store } = ctx;
  const init = state.video || {};
  const st = store.settings;
  const S = {
    available: !!init.available,
    audioAvailable: !!init.audio_available,
    folder: init.folder || "",
    files: init.files || [],
    session: init.session || null,
    target: st.video_target === "window" ? "window" : "screen",
    screen: Number.isInteger(st.video_screen) ? st.video_screen : 0,
    win: null,                  // fenêtre choisie {hwnd, title, app} (pas gardée d'une fois sur l'autre)
    audio: AUDIO.some(([id]) => id === st.video_audio) ? st.video_audio : "output",
    fps: (init.fps_choices || [15, 30, 60]).includes(st.video_fps) ? st.video_fps : 30,
    size: (init.size_choices || [720, 1080, 1440, 0]).includes(st.video_size) ? st.video_size : 1080,
    cursor: st.video_cursor !== false,
    hideApp: st.video_hide_app !== false,
    screens: [],
    windows: [],
    starting: false,
    selected: null,
    renaming: null,
  };
  if (!S.audioAvailable) S.audio = "none";
  const thumbs = new Map();       // nom + version → data URL (ou null)

  // ── Panneau d'enregistrement ────────────────
  const recBtn = h("button", { class: "rec-btn", type: "button", onClick: toggleRecording });
  const pauseBtn = iconButton("pause", "Pause", togglePause, { size: 18, cls: "rec-pause" });
  const timeEl = h("div", { class: "rec-time", text: "0:00" });
  const stateEl = h("div", { class: "rec-state" });
  const meter = (label, iconName) => {
    const fill = h("div", { class: "rec-meter-fill" });
    const row = h("div", { class: "rec-meter" }, ico(iconName, 14),
      h("span", { class: "rec-meter-label", text: label }), h("div", { class: "rec-meter-track" }, fill));
    return { row, fill, peak: 0 };
  };
  const outMeter = meter("PC", "volume-2");
  const micMeter = meter("Micro", "mic");
  const meters = h("div", { class: "rec-meters" }, outMeter.row, micMeter.row);

  const targetSeg = h("div", { class: "segmented" });
  const targetBtn = h("button", { class: "btn sm rec-source", type: "button", onClick: targetMenu });
  const audioSeg = h("div", { class: "segmented" });
  const fpsSeg = h("div", { class: "segmented" });
  const sizeSeg = h("div", { class: "segmented" });
  const cursorBtn = h("button", { class: "btn ghost sm vid-toggle", type: "button",
    onClick: () => setOption("cursor", "video_cursor", !S.cursor) });
  const hideBtn = h("button", { class: "btn ghost sm vid-toggle", type: "button",
    onClick: () => setOption("hideApp", "video_hide_app", !S.hideApp) });
  // Commandes d'une ligne repliées sous elles-mêmes (pas sous l'intitulé) quand la place manque
  const optRow = (label, ...ctrls) => h("div", { class: "rec-opt-row" },
    h("span", { class: "rec-opt-label", text: label }), h("div", { class: "rec-opt-ctrls" }, ...ctrls));
  const options = h("div", { class: "rec-options" },
    optRow("Capturer", targetSeg, targetBtn),
    optRow("Son", audioSeg),
    optRow("Image", sizeSeg, fpsSeg),
    optRow("Options", cursorBtn, hideBtn));
  const deck = h("div", { class: "rec-deck" },
    h("div", { class: "rec-main" }, recBtn, h("div", { class: "rec-status" }, timeEl, stateEl), pauseBtn),
    meters, options);

  // ── Liste ───────────────────────────────────
  const count = h("span", { class: "view-sub" });
  const folderBtn = h("button", { class: "rec-folder", type: "button", onClick: () => api.vid_reveal(null),
    dataset: { tip: "Ouvrir le dossier dans l'explorateur" } });
  const list = h("div", { class: "rec-list", role: "listbox", tabindex: "0", "aria-label": "Vidéos" });
  const body = h("div", { class: "rec-body" }, deck,
    h("div", { class: "rec-list-head" }, h("span", { class: "rec-list-title", text: "Vidéos" }), folderBtn,
      h("button", { class: "btn ghost sm", type: "button", onClick: pickFolder }, ico("folder-input", 14), "Changer de dossier")),
    list);
  const unavailable = h("div", { class: "empty" },
    h("div", { class: "glyph" }, ico("video", 22)),
    h("h3", { text: "Enregistrement vidéo indisponible" }),
    h("p", { text: `L'écran ne peut pas être capturé : ${init.reason || "erreur inconnue"}.` }));
  const el = h("div", { class: "rec-pane" }, S.available ? body : unavailable);
  const actions = [h("button", { class: "btn ghost sm", type: "button", onClick: () => api.vid_reveal(null) },
    ico("folder-open", 14), "Ouvrir le dossier")];

  list.addEventListener("keydown", onKey);
  list.addEventListener("contextmenu", (ev) => {
    if (ev.target.closest(".rec-item")) return;
    ev.preventDefault();
    openMenu([
      { label: "Ouvrir le dossier", icon: "folder-open", onSelect: () => api.vid_reveal(null) },
      { label: "Changer de dossier…", icon: "folder-input", onSelect: pickFolder },
    ], ev.clientX, ev.clientY);
  });

  // ── Enregistrement ──────────────────────────
  async function toggleRecording() {
    if (S.session) { recBtn.disabled = true; await api.vid_stop(); recBtn.disabled = false; return; }
    if (S.starting) return;
    if (S.target === "window" && !S.win) { targetMenu({ currentTarget: targetBtn }); return; }
    S.starting = true;
    renderDeck();
    const res = await api.vid_start({
      target: S.target, screen: S.screen, hwnd: S.win?.hwnd || 0, audio: S.audio,
      fps: S.fps, size: S.size, cursor: S.cursor, hide_app: S.hideApp,
    });
    S.starting = false;
    if (res?.error) toast(res.error, "error");
    else if (res?.session) setSession(res.session);
    renderDeck();
  }

  function togglePause() {
    if (S.session) api.vid_pause(!S.session.paused);
  }

  function setSession(session) {
    const was = !!S.session;
    S.session = session;
    if (!session) {
      for (const m of [outMeter, micMeter]) {
        m.peak = 0;
        m.fill.style.transform = "";
        m.row.classList.remove("hot");
      }
      if (was) loadFiles();
    }
    onSession?.(!!session);
    renderDeck();
  }

  // Choix gardés dès la sélection : le menu du tray lance le même enregistrement (écran)
  function setOption(field, key, value) {
    if (S.session) return;
    S[field] = value;
    ctx.saveSetting(key, value);
    renderDeck();
  }

  async function loadTargets() {
    const res = await api.vid_targets();
    S.screens = res?.screens || [];
    S.windows = res?.windows || [];
    if (S.screens.length && !S.screens.some((s) => s.index === S.screen)) S.screen = S.screens[0].index;
    if (S.win && !S.windows.some((w) => w.hwnd === S.win.hwnd)) S.win = null;
    renderDeck();
  }

  /** Écran ou fenêtre à enregistrer. */
  async function targetMenu(ev) {
    if (S.session) return;
    const anchor = ev.currentTarget;
    await loadTargets();
    if (S.target === "screen") {
      openMenuBelow([{ section: "Écran à enregistrer" }, ...S.screens.map((s) => ({
        label: screenLabel(s), checked: s.index === S.screen,
        onSelect: () => setOption("screen", "video_screen", s.index),
      }))], anchor);
      return;
    }
    if (!S.windows.length) { toast("Aucune fenêtre à enregistrer.", "info"); return; }
    openMenuBelow([{ section: "Fenêtre à enregistrer" }, ...S.windows.map((w) => ({
      label: w.title.length > 70 ? `${w.title.slice(0, 68)}…` : w.title, hint: w.app,
      checked: S.win?.hwnd === w.hwnd,
      onSelect: () => { S.win = { hwnd: w.hwnd, title: w.title, app: w.app }; renderDeck(); },
    }))], anchor);
  }

  function screenLabel(s) {
    return `${s.name} — ${s.width}×${s.height}${s.primary ? " (principal)" : ""}`;
  }

  function targetLabel() {
    if (S.session) return S.session.title;
    if (S.target === "window") return S.win ? S.win.title : "Choisir la fenêtre…";
    const s = S.screens.find((x) => x.index === S.screen);
    return s ? screenLabel(s) : `Écran ${S.screen + 1}`;
  }

  function renderDeck() {
    const rec = !!S.session;
    const paused = rec && S.session.paused;
    deck.classList.toggle("recording", rec && !paused);
    deck.classList.toggle("paused", paused);
    recBtn.replaceChildren(h("span", { class: rec ? "rec-glyph stop" : "rec-glyph" }));
    recBtn.disabled = S.starting;
    recBtn.dataset.tip = rec ? "Arrêter et enregistrer la vidéo" : "Enregistrer la vidéo";
    recBtn.setAttribute("aria-label", recBtn.dataset.tip);
    pauseBtn.hidden = !rec;
    pauseBtn.replaceChildren(ico(paused ? "play" : "pause", 18));
    pauseBtn.dataset.tip = paused ? "Reprendre" : "Pause";
    pauseBtn.setAttribute("aria-label", pauseBtn.dataset.tip);
    timeEl.textContent = clock(rec ? S.session.seconds : 0);

    const target = rec ? S.session.target : S.target;
    const audio = rec ? S.session.audio : S.audio;
    if (S.starting) stateEl.textContent = "Démarrage…";
    else if (paused) stateEl.textContent = "En pause — rien n'est enregistré";
    else if (rec) {
      const s = S.session;
      const sound = s.audio === "none" ? "sans le son" : `avec ${s.mic ? `${s.device} + ${s.mic}` : s.device}`;
      stateEl.textContent = `Enregistrement de « ${s.title} » — ${s.width}×${s.height}, ${s.fps} i/s, ${sound}`;
    } else {
      stateEl.textContent = (target === "window"
        ? "La fenêtre est suivie même si elle bouge ou passe derrière une autre."
        : S.hideApp ? "Boostache n'apparaît pas dans la vidéo : vous pouvez l'arrêter d'ici."
          : "Tout ce qui s'affiche sur l'écran, Boostache compris.")
        + " Arrêt aussi depuis le menu de l'icône, près de l'horloge.";
    }

    meters.hidden = !rec || audio === "none";
    outMeter.row.hidden = !rec || audio === "mic" || audio === "none";
    micMeter.row.hidden = !rec || !(audio === "mic" || (audio === "both" && S.session?.mic));

    const locked = rec || S.starting;
    targetSeg.replaceChildren(...[["screen", "Écran", "monitor"], ["window", "Fenêtre", "app-window"]].map(([id, label, icon]) =>
      h("button", { type: "button", class: target === id ? "active" : "", disabled: locked && target !== id,
        onClick: () => { if (!locked && S.target !== id) { setOption("target", "video_target", id); if (id === "window" && !S.win) targetMenu({ currentTarget: targetBtn }); } } },
        ico(icon, 13), label)));
    targetBtn.disabled = locked;
    targetBtn.replaceChildren(ico(target === "window" ? "app-window" : "monitor", 14),
      h("span", { class: "rec-source-name", text: targetLabel() }), ico("chevron-down", 14));
    targetBtn.dataset.tip = target === "window" ? "Fenêtre à enregistrer" : "Écran à enregistrer";

    audioSeg.replaceChildren(...AUDIO.map(([id, label, tip]) => h("button", {
      type: "button", class: audio === id ? "active" : "", text: label,
      disabled: (locked && audio !== id) || (!S.audioAvailable && id !== "none"),
      dataset: { tip: id === "none" ? tip : `${tip} — sortie et micro choisis dans l'onglet Audio` },
      onClick: () => setOption("audio", "video_audio", id) })));
    sizeSeg.replaceChildren(...[720, 1080, 1440, 0].map((v) => h("button", {
      type: "button", class: S.size === v ? "active" : "", text: SIZES[v], disabled: locked && S.size !== v,
      dataset: { tip: SIZE_TIPS[v] }, onClick: () => setOption("size", "video_size", v) })));
    fpsSeg.replaceChildren(...[15, 30, 60].map((v) => h("button", {
      type: "button", class: S.fps === v ? "active" : "", text: `${v} i/s`, disabled: locked && S.fps !== v,
      dataset: { tip: v === 15 ? "Images par seconde : assez pour un tutoriel, fichiers plus légers"
        : v === 30 ? "Images par seconde : conseillé" : "Images par seconde : mouvements fluides (jeux), plus lourd pour l'ordinateur" },
      onClick: () => setOption("fps", "video_fps", v) })));
    cursorBtn.disabled = locked;
    cursorBtn.classList.toggle("on", S.cursor);
    cursorBtn.replaceChildren(ico(S.cursor ? "check" : "mouse-pointer-2", 14), "Pointeur de la souris");
    cursorBtn.dataset.tip = S.cursor ? "Le pointeur de la souris apparaît dans la vidéo" : "Le pointeur n'apparaît pas dans la vidéo";
    hideBtn.hidden = target !== "screen";
    hideBtn.disabled = locked;
    hideBtn.classList.toggle("on", S.hideApp);
    hideBtn.replaceChildren(ico(S.hideApp ? "check" : "eye", 14), "Masquer Boostache");
    hideBtn.dataset.tip = S.hideApp ? "Les fenêtres de Boostache n'apparaissent pas dans la vidéo (vous les voyez toujours)"
      : "Les fenêtres de Boostache apparaissent dans la vidéo";
  }

  function onLevel({ seconds, out, mic }) {
    if (!S.session) return;
    S.session.seconds = seconds;
    timeEl.textContent = clock(seconds);
    if (out == null && mic == null) return;        // temps seul (vidéo sans le son)
    const decay = S.session.paused ? 0 : 0.8;
    outMeter.peak = Math.max(out || 0, outMeter.peak * decay);
    micMeter.peak = Math.max(mic || 0, micMeter.peak * decay);
    for (const m of [outMeter, micMeter]) {
      m.fill.style.transform = `scaleX(${1 - meterWidth(m.peak)})`;
      m.row.classList.toggle("hot", m.peak >= 0.99);
    }
  }

  // ── Fichiers ────────────────────────────────
  async function loadFiles() {
    setFiles(await api.vid_files());
  }

  function setFiles(files) {
    S.files = files || [];
    if (S.selected && !S.files.some((f) => f.name === S.selected)) S.selected = null;
    renderList();
  }

  async function pickFolder() {
    const folder = await api.vid_pick_folder();
    if (!folder) return;
    S.folder = folder;
    await loadFiles();
  }

  const fileOf = (name) => S.files.find((f) => f.name === name);

  function metaText(f) {
    const parts = [when(f.mtime)];
    if (f.duration != null) parts.push(clock(f.duration));
    parts.push(size(f.size));
    if (f.width && f.height) parts.push(`${f.width}×${f.height}`);
    if (!f.audio) parts.push("muette");
    return parts.join(" · ");
  }

  /** Miniature : demandée une fois par version du fichier, quand la ligne est dessinée. */
  function thumbBox(f) {
    const box = h("button", { class: "vid-thumb", type: "button", disabled: f.finishing || !f.url,
      dataset: { tip: f.finishing ? "Ajout du son…" : "Regarder" },
      onClick: (ev) => { ev.stopPropagation(); play(f.name); } });
    const key = `${f.name}|${f.version}`;
    const show = (url) => {
      box.replaceChildren(url ? h("img", { src: url, alt: "" }) : ico("video", 18),
        f.finishing ? null : h("span", { class: "vid-thumb-play" }, ico("play", 14)));
    };
    if (f.finishing) { box.replaceChildren(ico("loader-circle", 18)); return box; }
    if (thumbs.has(key)) show(thumbs.get(key));
    else {
      show(null);
      api.vid_thumb(f.name).then((url) => { thumbs.set(key, url || null); if (url) show(url); });
    }
    return box;
  }

  function row(f) {
    const title = S.renaming === f.name ? renameInput(f) : h("div", { class: "rec-title", text: f.title, dataset: { tip: f.name } });
    const meta = h("div", { class: "rec-meta" }, h("span", { class: "rec-meta-text",
      text: f.finishing ? "Ajout du son à la vidéo…" : metaText(f) }));
    const actionsEl = f.finishing ? null : h("div", { class: "rec-actions" },
      iconButton("external-link", "Ouvrir avec le lecteur vidéo de Windows", () => api.vid_open(f.name), { size: 15, cls: "sm" }),
      iconButton("copy", "Copier le fichier (à coller dans un dossier, un e-mail…)", () => copyFile(f.name), { size: 15, cls: "sm" }),
      iconButton("folder-open", "Afficher dans l'explorateur", () => api.vid_reveal(f.name), { size: 15, cls: "sm" }),
      iconButton("pencil", "Renommer", () => startRename(f.name), { size: 15, cls: "sm", kbd: "F2" }),
      iconButton("trash-2", "Supprimer (corbeille)", () => remove(f.name), { size: 15, cls: "sm", kbd: "Suppr" }));
    const item = h("div", { class: `rec-item vid-item${f.name === S.selected ? " selected" : ""}${f.finishing ? " busy" : ""}`,
      role: "option", dataset: { name: f.name } },
      thumbBox(f), h("div", { class: "rec-text" }, title, meta), actionsEl);
    item.addEventListener("click", () => setSelected(f.name));
    item.addEventListener("dblclick", (ev) => { if (!ev.target.closest("button, input")) play(f.name); });
    item.addEventListener("contextmenu", (ev) => {
      ev.preventDefault();
      setSelected(f.name);
      if (f.finishing) return;
      openMenu([
        { label: "Regarder", icon: "play", hint: "Entrée", disabled: !f.url, onSelect: () => play(f.name) },
        { label: "Ouvrir avec le lecteur de Windows", icon: "external-link", onSelect: () => api.vid_open(f.name) },
        { label: "Copier le fichier", icon: "copy", hint: "Ctrl+C", onSelect: () => copyFile(f.name) },
        { label: "Afficher dans l'explorateur", icon: "folder-open", onSelect: () => api.vid_reveal(f.name) },
        { label: "Renommer…", icon: "pencil", hint: "F2", onSelect: () => startRename(f.name) },
        "-",
        { label: "Supprimer", icon: "trash-2", hint: "Suppr", danger: true, onSelect: () => remove(f.name) },
      ], ev.clientX, ev.clientY);
    });
    return item;
  }

  function renderList() {
    count.textContent = S.files.length ? plural(S.files.length, "vidéo", "vidéos") : "";
    folderBtn.replaceChildren(ico("folder", 13), h("span", { text: S.folder }));
    if (!S.files.length) {
      list.replaceChildren(h("div", { class: "empty rec-empty" },
        h("div", { class: "glyph" }, ico("video", 22)),
        h("h3", { text: "Aucune vidéo" }),
        h("p", { text: "Lancez un enregistrement avec le bouton rouge : la vidéo apparaîtra ici à l'arrêt." })));
      return;
    }
    if (list.contains(document.activeElement) && document.activeElement.tagName === "INPUT") return;
    list.replaceChildren(...S.files.map(row));
  }

  function setSelected(name) {
    S.selected = name;
    for (const n of list.querySelectorAll(".rec-item")) n.classList.toggle("selected", n.dataset.name === name);
    list.querySelector(".rec-item.selected")?.scrollIntoView({ block: "nearest" });
  }

  function onKey(ev) {
    if (isTyping(ev.target)) return;
    const idx = S.files.findIndex((f) => f.name === S.selected);
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      ev.preventDefault();
      const next = S.files[Math.min(S.files.length - 1, Math.max(0, idx + (ev.key === "ArrowDown" ? 1 : -1)))];
      if (next) setSelected(next.name);
      return;
    }
    if (!S.selected) return;
    if (ev.key === " " || ev.key === "Enter") { ev.preventDefault(); play(S.selected); }
    else if (ev.key === "F2") { ev.preventDefault(); startRename(S.selected); }
    else if (ev.key === "Delete") { ev.preventDefault(); remove(S.selected); }
    else if (ev.key.toLowerCase() === "c" && ev.ctrlKey) { ev.preventDefault(); copyFile(S.selected); }
  }

  /** Lecture dans une fenêtre de l'application. */
  function play(name) {
    const f = fileOf(name);
    if (!f || f.finishing) return;
    if (!f.url) { api.vid_open(name); return; }
    setSelected(name);
    const video = h("video", { class: "vid-player", src: f.url, controls: true, autoplay: true, preload: "auto" });
    video.addEventListener("error", () => toast("Lecture impossible dans Boostache : ouvrez la vidéo avec le lecteur de Windows.", "error"));
    const modal = openModal({
      title: f.title,
      subtitle: metaText(f),
      body: video,
      width: 1000,
      onClose: () => { video.pause(); video.removeAttribute("src"); video.load(); },
      actions: [
        { label: "Afficher dans l'explorateur", icon: "folder-open", kind: "ghost", left: true, iconOnly: true,
          onClick: () => { api.vid_reveal(name); return false; } },
        { label: "Copier le fichier", icon: "copy", kind: "ghost", left: true, iconOnly: true,
          onClick: () => { copyFile(name); return false; } },
        { label: "Ouvrir avec le lecteur de Windows", icon: "external-link", kind: "ghost",
          onClick: () => { video.pause(); api.vid_open(name); } },
        { label: "Fermer", kind: "primary", onClick: () => {} },
      ],
    });
    modal.el.classList.add("vid-modal");
  }

  async function copyFile(name) {
    if (await api.vid_copy_file(name)) toast("Fichier copié : collez-le dans un dossier, un e-mail ou une discussion");
    else toast("Copie impossible.", "error");
  }

  async function remove(name) {
    const f = fileOf(name);
    if (!f || f.finishing) return;
    if (await api.vid_delete(name)) toast(`« ${f.title} » envoyée à la corbeille`, "info");
    else toast("Suppression impossible : la vidéo est peut-être ouverte ailleurs.", "error");
  }

  function startRename(name) {
    const f = fileOf(name);
    if (!f || f.finishing) return;
    S.renaming = name;
    renderList();
    const input = list.querySelector(".rec-rename");
    input?.focus();
    input?.select();
  }

  function renameInput(f) {
    const input = h("input", { class: "rec-rename", type: "text", value: f.title, spellcheck: "false", "aria-label": "Nouveau nom" });
    let done = false;
    const finish = async (commit) => {
      if (done) return;
      done = true;
      S.renaming = null;
      const title = input.value.trim();
      if (commit && title && title !== f.title) {
        const res = await api.vid_rename(f.name, title);
        if (res?.error) toast(res.error, "error");
        else if (res?.name) S.selected = res.name;
      }
      input.blur();
      await loadFiles();
      list.focus();
    };
    input.addEventListener("keydown", (ev) => {
      ev.stopPropagation();
      if (ev.key === "Enter") { ev.preventDefault(); finish(true); }
      else if (ev.key === "Escape") { ev.preventDefault(); finish(false); }
    });
    input.addEventListener("blur", () => finish(true));
    input.addEventListener("click", (ev) => ev.stopPropagation());
    return input;
  }

  // ── Événements Python ───────────────────────
  on("vid:state", ({ session }) => setSession(session));
  on("vid:level", onLevel);
  on("vid:files", ({ files }) => setFiles(files));

  renderDeck();
  renderList();

  return {
    el,
    count,
    actions,
    get recording() { return !!S.session; },
    onShow() {
      if (!S.available) return;
      loadTargets();
      loadFiles();
    },
    focus() { if (S.available && !(isTyping() && el.contains(document.activeElement))) list.focus(); },
  };
}
