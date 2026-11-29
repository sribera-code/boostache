// Vue Conversations : chat avec les modèles Ollama.
import { h, throttle, plural, parseDate, formatHour, formatShort, formatDay, formatFullDate, isTyping } from "../dom.js";
import { ico, iconButton, openLightbox, openMenu, openMenuBelow, TabStrip, toast, kbdCombo } from "../ui.js";
import { renderMarkdown, renderMarkdownForCopy, splitThinking } from "../markdown.js";
import { createComposer, createSuggestions, conversationSpeech } from "../composer.js";
import { flashNode, markFound } from "../palette.js";

const wordCount = (s) => (s.trim().match(/\S+/g) || []).length;

// Suggestions au-dessus du champ (gardées quand la conversation avance) : sur la dernière
// réponse, sur les pièces jointes, et des demandes à compléter (« … »)
const FOLLOW_UPS = [
  { icon: "list-checks", label: "Résumer", ask: "Résume ta dernière réponse en quelques points clés." },
  { icon: "lightbulb", label: "Plus simplement", ask: "Explique plus simplement, sans jargon." },
  { icon: "sparkles", label: "Un exemple", ask: "Donne un exemple concret." },
  { icon: "arrow-down", label: "Développer", ask: "Développe davantage." },
];
const ON_IMAGE = [
  { icon: "image", label: "Décrire l'image", ask: "Décris cette image." },
  { icon: "text-select", label: "Lire le texte de l'image", ask: "Recopie le texte visible sur cette image." },
];
const ON_FILE = [{ icon: "file-text", label: "Résumer le document", ask: "Résume ce document en quelques points." }];
const STARTERS = [
  { icon: "type", label: "Corriger un texte", fill: "Corrige l'orthographe et la grammaire de ce texte, sans changer le style :\n…" },
  { icon: "mail", label: "Rédiger un e-mail", fill: "Rédige un e-mail court et poli pour …" },
  { icon: "scroll-text", label: "Résumer un texte", fill: "Résume ce texte en quelques points :\n…" },
  { icon: "message-square", label: "Traduire", fill: "Traduis en anglais :\n…" },
];

/** Heure d'un message : "14:32", la date complète au survol ; masquée s'il n'en a pas
 *  (conversations d'avant l'horodatage, réponse en cours). */
function setStamp(el, iso) {
  const d = parseDate(iso);
  el.hidden = !d;
  if (!d) return;
  el.dateTime = iso;
  el.textContent = formatHour(d);
  el.dataset.tip = formatFullDate(d);
}

function stamp(iso) {
  const el = h("time", { class: "msg-time" });
  setStamp(el, iso);
  return el;
}

export function createChatView(ctx, state) {
  const { api, on } = ctx;
  const S = {
    tabs: new Map(),                 // id → état de l'onglet
    order: [],
    active: null,
    models: state.chat.models || [],
    modelsError: state.chat.models_error || "",
    defaultModel: state.chat.default_model || "",
  };

  // ── Structure ───────────────────────────────
  const strip = new TabStrip({
    onSelect: select,
    onClose: closeTab,
    onNew: () => newTab(),
    onRename: rename,
    onMenu: tabMenu,
    newLabel: "Nouvelle conversation",
    placeholder: "Nouvelle conversation",
  });
  const body = h("div", { class: "chat-body" });
  const toBottom = h("button", { class: "to-bottom", type: "button", hidden: true, "aria-label": "Aller en bas",
    onClick: () => { const t = activeTab(); if (t) scrollToBottom(t, true); } }, ico("arrow-down", 16));
  const dropOverlay = h("div", { class: "drop-overlay" },
    h("div", { class: "inner" }, ico("paperclip", 22), "Déposez les fichiers pour les joindre"));
  body.append(toBottom, dropOverlay);

  const attRow = h("div", { class: "attachments", hidden: true });
  const modelName = h("span", { class: "name" });
  const modelBtn = h("button", { class: "model-pill", type: "button", dataset: { tip: "Choisir le modèle" },
    onClick: (ev) => openMenuBelow(modelItems(activeTab()), ev.currentTarget) },
    ico("sparkles", 14), modelName, ico("chevron-down", 14));
  const helpBar = h("div", { class: "help-bar", hidden: true });   // aide contextuelle : propositions
  const composer = createComposer(ctx, {
    label: "Message", placeholder: "Écrivez un message…", top: attRow,
    tools: [
      iconButton("paperclip", "Joindre un fichier", attachDialog),
      iconButton("scan", "Capture d'écran", () => { const t = activeTab(); if (t) api.chat_screenshot(t.id); }),
      iconButton("mic", "Dictée vocale", dictate, { kbd: "Win+H" }),
      modelBtn,
    ],
    speakKey: "chat_speak",
    // Activée pendant une réponse : elle est lue tout de suite
    onAutoRead: (on) => { const t = activeTab(); if (on && t?.stream) t.stream.read(); },
    read: {
      // Lectures de l'onglet affiché : toute la conversation, ou une réponse
      match: (source) => {
        const t = activeTab();
        return !!t && (source === `chat:${t.id}` || source.startsWith(`chat-msg:${t.id}:`));
      },
      speak: (mode) => readAll(activeTab(), mode),
    },
    hasContent: (text) => !!text.trim() || !!activeTab()?.data.attachments?.length,
    onSend: () => send(),
    onStop: () => { const t = activeTab(); if (t) api.chat_stop(t.id); },
    sendTip: "Envoyer", stopTip: "Arrêter la génération",
  });
  const { input } = composer;
  const suggest = createSuggestions(composer, (text) => send(text));

  const el = h("section", {},
    h("header", { class: "view-head" }, strip.el),
    body,
    h("div", { class: "composer-wrap" }, helpBar, suggest.el, composer.el));

  // ── Onglets ─────────────────────────────────
  const activeTab = () => S.tabs.get(S.active);

  function makeTab(data) {
    const pane = h("div", { class: "chat-pane" });
    const t = { id: data.id, data, pane, stick: true, draft: "", stream: null, partial: null,
      helpHidden: false, helpUsed: new Set(), editing: false, day: null };
    t.renderPartial = throttle(() => {
      if (t.stream && t.partial) t.stream.update(t.partial.content, t.partial.thinking, true);
      autoScroll(t);
    }, 60);
    pane.addEventListener("scroll", () => onScroll(t), { passive: true });
    pane.addEventListener("contextmenu", (ev) => paneMenu(t, ev));
    body.insertBefore(pane, toBottom);
    S.tabs.set(t.id, t);
    renderPane(t);
    return t;
  }

  function renderStrip() {
    strip.render(S.order.map((id) => {
      const t = S.tabs.get(id);
      return { id, title: t.data.title, label: t.data.label, busy: t.data.streaming };
    }), S.active);
    ctx.setBadge("chat", [...S.tabs.values()].some((t) => t.data.streaming) ? "dot" : null);
  }

  function select(id) {
    const t = S.tabs.get(id);
    if (!t) return;
    const prev = activeTab();
    if (prev && prev !== t) prev.draft = input.value;
    S.active = id;
    for (const x of S.tabs.values()) x.pane.classList.toggle("active", x === t);
    composer.setValue(t.draft);
    renderStrip();
    renderAttachments();
    updateComposer();
    renderHelp();
    toBottom.hidden = t.stick;
    if (ctx.isFocused("chat")) input.focus();
  }

  async function newTab(afterId = null) {
    const data = await api.chat_new(afterId);
    if (!data) return;
    const t = makeTab(data);
    const idx = afterId ? S.order.indexOf(afterId) : -1;
    if (idx >= 0) S.order.splice(idx + 1, 0, t.id);
    else S.order.push(t.id);
    select(t.id);
    return t;
  }

  // ── Destination d'un envoi (Captures, Enregistreur…) ──
  const tabName = (t) => t.data.label || t.data.title || "Nouvelle conversation";

  /** Onglet sans rien dedans (ni message, ni brouillon, ni pièce jointe) : équivaut à une nouvelle conversation. */
  function isBlank(t) {
    const draft = t.id === S.active ? input.value : t.draft;
    return !t.data.messages.length && !t.data.streaming && !t.data.help
      && !(t.data.attachments || []).length && !(draft || "").trim();
  }

  ctx.targets.chat = {
    list: () => S.order.map((id) => S.tabs.get(id)).filter((t) => !isBlank(t))
      .map((t) => ({ id: t.id, name: tabName(t), shown: t.id === S.active && ctx.isActive("chat") })),
  };

  /** Onglet choisi, ou pour "new" un onglet vide (celui affiché de préférence), sinon un nouveau. */
  async function destination(id) {
    if (id && id !== "new") return S.tabs.get(id) || null;
    const active = activeTab();
    if (active && isBlank(active)) return active;
    const blank = S.order.map((x) => S.tabs.get(x)).find(isBlank);
    return blank || await newTab();
  }

  async function closeTab(id) {
    const res = await api.chat_close(id);
    const t = S.tabs.get(id);
    if (!res || !t) return;
    if (res.reset) {
      t.data = res.reset;
      t.draft = "";
      t.helpUsed.clear();
      if (S.active === id) composer.setValue("");
      renderPane(t);
      toast("Conversation effacée.", "info");
    } else if (res.removed) {
      const idx = S.order.indexOf(id);
      S.order.splice(idx, 1);
      S.tabs.delete(id);
      t.pane.remove();
      if (S.active === id) select(S.order[Math.max(0, idx - 1)]);
    }
    renderStrip();
    updateComposer();
    renderHelp();
  }

  async function rename(id, label) {
    const data = await api.chat_rename(id, label);
    const t = S.tabs.get(id);
    if (data && t) Object.assign(t.data, { label: data.label, title: data.title });
    renderStrip();
  }

  function tabMenu(id, ev) {
    openMenu([
      { label: "Nouvelle conversation", icon: "plus", onSelect: () => newTab(id) },
      { label: "Renommer…", icon: "pencil", hint: "F2", onSelect: () => strip.rename(id) },
      "-",
      { label: "Fermer la conversation", icon: "x", onSelect: () => closeTab(id) },
    ], ev.clientX, ev.clientY);
  }

  // ── Rendu des messages ──────────────────────
  function emptyState() {
    const model = effectiveModel(activeTab() || { data: {} });
    return h("div", { class: "empty" },
      h("div", { class: "glyph" }, ico("sparkles", 22)),
      h("h3", { text: "Nouvelle conversation" }),
      h("p", { text: model ? `Vous discutez avec ${model}, en local via Ollama.`
        : (S.modelsError || "Chargement des modèles…") }),
      h("div", { class: "hints" },
        h("span", {}, ico("paperclip", 13), "Glissez-déposez des fichiers"),
        h("span", {}, ico("scan", 13), "Capture d'écran"),
        h("span", {}, ...kbdCombo("shift+enter"), " nouvelle ligne")));
  }

  /** Conversation d'aide pas encore commencée : la fenêtre capturée. */
  function helpIntro(t) {
    const { help } = t.data;
    const shot = t.data.attachments.find((a) => a.type === "image" && a.thumb);
    return h("div", { class: "empty help-intro" },
      shot ? h("img", { class: "help-shot zoomable", src: shot.thumb, alt: "",
        onClick: () => openAttachment(t, shot) })
        : h("div", { class: "glyph" }, ico("scan", 22)),
      h("h3", { text: help.window || help.app || "Écran entier" }),
      h("p", { text: "Choisissez une des propositions ci-dessous ou décrivez l'aide souhaitée : "
        + "la capture et le texte de la fenêtre accompagnent votre question." }));
  }

  /** index : position du message dans la conversation (sert à le retrouver côté Python). */
  function userMessage(t, m, index) {
    let images = 0;
    const files = (m.attachments || []).map((a) => {
      const el = a.type === "image" && a.thumb
        ? h("img", { src: a.thumb, alt: a.name, dataset: { tip: a.name } })
        : h("span", { class: "chip small" },
          h("span", { class: "chip-icon" }, ico(a.type === "image" ? "image" : "file-text", 13)),
          h("span", { class: "name", text: a.name }));
      if (a.type === "image") {
        const k = images++;   // rang parmi les images du message
        el.classList.add("zoomable");
        el.addEventListener("click", () => openLightbox({ src: api.chat_image_url(t.id, index, k),
          preview: a.thumb, title: a.name, actions: imageActions(t, index, k, a.name) }));
        el.addEventListener("contextmenu", (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          openMenu(imageActions(t, index, k, a.name), ev.clientX, ev.clientY);
        });
      }
      return el;
    });
    const copy = () => copyUserMessage(t, index);
    const fork = () => forkAt(t, index);
    const edit = () => editMessage(t, root, m, index);
    const editBtn = iconButton("pencil", "Modifier la question", edit, { size: 15, cls: "sm" });
    const forkBtn = iconButton("git-branch", "Fork dans un nouvel onglet", fork, { size: 15, cls: "sm" });
    const root = h("div", { class: "msg msg-user", dataset: { msg: String(index) } },
      files.length ? h("div", { class: "msg-files" }, files) : null,
      m.text ? h("div", { class: "bubble", text: m.text }) : null,
      h("div", { class: "msg-foot" },
        h("div", { class: "msg-actions" },
          editBtn,
          forkBtn,
          iconButton("copy", images ? "Copier le message et ses images" : "Copier", copy, { size: 15, cls: "sm" })),
        stamp(m.time)));
    Object.assign(root, { copyMessage: copy, forkMessage: fork, editMessage: edit, editBtn, forkBtn });
    return root;
  }

  async function copyUserMessage(t, index) {
    if (await api.chat_copy_message(t.id, index)) toast("Message copié");
    else toast("Copie impossible : le presse-papiers est occupé.", "error");
  }

  /** Actions sur une image envoyée : menu contextuel et barre de la visionneuse. */
  function imageActions(t, index, k, name) {
    return [
      { label: "Copier l'image", icon: "copy", onSelect: async () => {
        if (await api.chat_copy_image(t.id, index, k)) toast("Image copiée");
        else toast("Image introuvable ou presse-papiers occupé.", "error");
      } },
      { label: "Ouvrir dans Captures", icon: "palette", close: true, onSelect: async () => {
        if (!await api.chat_image_to_captures(t.id, index, k, name)) toast("Image introuvable.", "error");
      } },
    ];
  }

  /** Image jointe pas encore envoyée, en grand. */
  function openAttachment(t, a) {
    openLightbox({ src: api.chat_attachment_url(t.id, a.id), preview: a.thumb, title: a.name,
      actions: a.path ? [{ label: "Afficher dans l'explorateur", icon: "folder-open",
        onSelect: () => api.reveal_path(a.path) }] : [] });
  }

  /** Modification de la dernière question, à la place de sa bulle : la réponse est regénérée. */
  function editMessage(t, root, m, index) {
    if (t.data.streaming || t.editing || root.editBtn.hidden) return;
    const area = h("textarea", { rows: "1", spellcheck: "true", "aria-label": "Modifier la question" });
    area.value = m.text;
    const fit = () => {
      area.style.height = "auto";
      area.style.height = `${Math.min(area.scrollHeight, 300)}px`;
    };
    const submitBtn = h("button", { class: "btn primary sm", type: "button", dataset: { kbd: "Entrée" },
      onClick: () => submit() }, "Envoyer");
    const box = h("div", { class: "msg-edit" }, area,
      h("div", { class: "msg-edit-bar" },
        h("button", { class: "btn ghost sm", type: "button", dataset: { kbd: "Échap" }, onClick: () => cancel() },
          "Annuler"),
        submitBtn));
    // Les pièces jointes restent affichées : elles repartent avec la question
    const replaced = [...root.children].filter((c) => !c.classList.contains("msg-files"));
    for (const c of replaced) c.hidden = true;
    root.classList.add("editing");
    root.append(box);
    t.editing = true;

    function cancel() {
      box.remove();
      for (const c of replaced) c.hidden = false;
      root.classList.remove("editing");
      t.editing = false;
    }
    async function submit() {
      const text = area.value;
      if (!text.trim() && !m.attachments?.length) { toast("La question est vide.", "error"); return; }
      const model = effectiveModel(t);
      if (!model) { noModel(); return; }
      submitBtn.disabled = true;
      const res = await api.chat_edit(t.id, index, text, model);
      submitBtn.disabled = false;
      // Réussite : chat:tab reconstruit la conversation
      if (!res?.ok && res?.error) toast(res.error, "error");
    }
    area.addEventListener("input", fit);
    area.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); submit(); }
      else if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); cancel(); }
    });
    requestAnimationFrame(() => {
      fit();
      area.focus();
      area.setSelectionRange(area.value.length, area.value.length);
    });
  }

  /** Nouvel onglet avec la conversation jusqu'à cette question et sa réponse. */
  async function forkAt(t, index) {
    const data = await api.chat_fork(t.id, index);
    if (!data) { toast("Fork impossible : la conversation a changé entre-temps.", "error"); return; }
    const nt = makeTab(data);
    S.order.splice(S.order.indexOf(t.id) + 1, 0, nt.id);
    select(nt.id);
  }

  /** Seule la dernière question se modifie ; pendant une réponse, ni elle ni son fork. */
  function refreshActions(t) {
    const users = [...t.pane.querySelectorAll(".thread > .msg-user")];
    users.forEach((el, i) => {
      const last = i === users.length - 1;
      el.editBtn.hidden = !last || t.data.streaming;
      el.forkBtn.hidden = last && t.data.streaming;
    });
  }

  /** Réponse n° index de la conversation ; live : en cours de génération (lisible
   *  dès son début, la lecture suit le texte qui arrive). */
  function botMessage(t, m, live = false, index = t.data.messages.length) {
    const root = h("div", { class: "msg msg-bot", dataset: { msg: String(index) } });
    const thinkLabel = h("span", { class: "label" });
    const thinkBody = h("div", { class: "thinking-body" });
    const summary = h("summary", {}, h("span", { class: "chev" }, ico("chevron-right", 13)), ico("brain", 14), thinkLabel);
    const think = h("details", { class: "thinking", hidden: true }, summary, thinkBody);
    const content = h("div", { class: "md" });
    // Source stable : la bulle reconstruite garde sa lecture (et la suite de la réponse)
    const source = `chat-msg:${t.id}:${index}`;
    const speakBtn = iconButton("volume-2", "Lire",
      () => ctx.toggleSpeak(state_.text, source, true, state_.streaming), { size: 15, cls: "sm" });
    speakBtn.dataset.speakSource = source;
    speakBtn.dataset.tipIdle = "Lire";
    // Texte Markdown (éditeurs, champs de saisie) + HTML mis en forme (Word, Outlook, mails…)
    const copy = async () => {
      if (!state_.text) return;
      if (await api.copy_rich(state_.text, renderMarkdownForCopy(state_.text))) toast("Réponse copiée");
      else toast("Copie impossible : le presse-papiers est occupé.", "error");
    };
    const copyBtn = iconButton("copy", "Copier la réponse", copy, { size: 15, cls: "sm" });
    const actions = h("div", { class: "msg-actions" }, copyBtn, speakBtn);
    // Lecture de la réponse (Lecture auto, menu) ; en cours d'écriture, elle suit la suite
    const read = () => ctx.speak(state_.text, source, true, state_.streaming);
    root.copyMessage = copy;
    root.speakMessage = read;
    const time = stamp(m.time);
    root.append(
      h("div", { class: "msg-meta" }, h("span", { class: "avatar" }, ico("sparkles", 13)),
        h("span", { class: "msg-model", text: m.model || t.data.model || "Assistant" }), time),
      think, content, actions);
    summary.addEventListener("click", () => { think.dataset.touched = "1"; });

    const state_ = { text: "", streaming: false };
    function update(text, thinking, streaming) {
      let answer = text || "";
      let reasoning = thinking || "";
      let reasoningOpen = false;
      if (!reasoning) {
        const split = splitThinking(answer);
        if (split.thinking || split.open) {
          reasoning = split.thinking;
          answer = split.content;
          reasoningOpen = split.open;
        }
      }
      state_.text = answer;
      // Lecture au fil de l'eau : la suite de la réponse (complète à la fin)
      if (streaming || state_.streaming) ctx.feed(source, answer, !streaming);
      state_.streaming = streaming;
      if (reasoning) {
        const thinkingNow = streaming && (!answer || reasoningOpen);
        think.hidden = false;
        think.classList.toggle("live", thinkingNow);
        thinkLabel.textContent = thinkingNow ? "Réflexion…" : `Réflexion · ${plural(wordCount(reasoning), "mot", "mots")}`;
        const atEnd = thinkBody.scrollHeight - thinkBody.scrollTop - thinkBody.clientHeight < 30;
        thinkBody.textContent = reasoning;
        if (!think.dataset.touched) think.open = thinkingNow;
        if (thinkingNow && atEnd) thinkBody.scrollTop = thinkBody.scrollHeight;
      } else {
        think.hidden = true;
      }
      if (streaming && !answer) {
        content.innerHTML = reasoning ? "" : '<div class="waiting"><i></i><i></i><i></i></div>';
      } else {
        content.innerHTML = renderMarkdown(answer, { highlight: !streaming, caret: streaming });
      }
      // Pendant la génération : seulement « Lire », qui suit la réponse
      copyBtn.hidden = streaming;
    }
    update(m.text, m.thinking, live);
    return { root, update, read, setTime: (iso) => setStamp(time, iso),
      /** Génération finie sans réponse : la lecture qui l'attendait s'arrête. */
      finish: () => { if (state_.streaming) { state_.streaming = false; ctx.feed(source, state_.text, true); } } };
  }

  function notice(text, kind = "") {
    return h("div", { class: `notice ${kind}` }, ico(kind === "error" ? "triangle-alert" : "info", 14), text);
  }

  /** Séparateur de date avant un message d'un autre jour que le précédent ; avant le
   *  premier, seulement s'il n'est pas d'aujourd'hui. t.day : jour du dernier message affiché. */
  function daySep(t, iso) {
    const d = parseDate(iso);
    if (!d) {
      t.day ??= "?";      // message sans heure : jour inconnu
      return null;
    }
    const key = d.toDateString();
    const first = t.day === null;
    const changed = key !== t.day;
    t.day = key;
    if (!changed || (first && key === new Date().toDateString())) return null;
    return h("div", { class: "day-sep" }, h("span", { text: formatDay(d) }));
  }

  function renderPane(t) {
    const d = t.data;
    t.stream = null;
    t.editing = false;
    t.day = null;
    if (!d.messages.length && !d.streaming) {
      t.pane.replaceChildren(d.help ? helpIntro(t) : emptyState());
      return;
    }
    const thread = h("div", { class: "thread" });
    d.messages.forEach((m, i) => {
      const sep = daySep(t, m.time);
      if (sep) thread.append(sep);
      thread.append(m.role === "user" ? userMessage(t, m, i) : botMessage(t, m, false, i).root);
    });
    if (d.streaming) {
      t.partial = { content: d.partial?.content || "", thinking: d.partial?.thinking || "" };
      t.stream = botMessage(t, { text: t.partial.content, thinking: t.partial.thinking, model: d.partial?.model || d.model }, true);
      thread.append(t.stream.root);
    }
    t.pane.replaceChildren(thread);
    refreshActions(t);
    scrollToBottom(t, true);
    ctx.emit("speak-sources-changed");
  }

  function appendNotice(t, text, kind) {
    const thread = t.pane.querySelector(".thread");
    if (!thread) return;
    thread.append(notice(text, kind));
    autoScroll(t);
  }

  // ── Défilement ──────────────────────────────
  function onScroll(t) {
    t.stick = t.pane.scrollHeight - t.pane.scrollTop - t.pane.clientHeight < 60;
    if (t.id === S.active) toBottom.hidden = t.stick;
  }
  function autoScroll(t) {
    if (t.stick) t.pane.scrollTop = t.pane.scrollHeight;
  }
  function scrollToBottom(t, force) {
    if (force) t.stick = true;
    requestAnimationFrame(() => {
      t.pane.scrollTop = t.pane.scrollHeight;
      if (t.id === S.active) toBottom.hidden = true;
    });
  }

  // ── Composition ─────────────────────────────
  function effectiveModel(t) {
    const wanted = t?.data?.model;
    if (wanted && S.models.includes(wanted)) return wanted;
    if (S.defaultModel && S.models.includes(S.defaultModel)) return S.defaultModel;
    return S.models[0] || "";
  }

  /** Envoi impossible faute de modèle : un modèle vient peut-être d'être installé, Ollama est retesté. */
  function noModel() {
    toast(S.modelsError || "Aucun modèle disponible.", "error");
    api.chat_check();
  }

  function updateComposer() {
    const t = activeTab();
    composer.update({ busy: !!t?.data.streaming, ready: !!t });
    const model = effectiveModel(t);
    modelName.textContent = model || (S.modelsError ? "Aucun modèle" : "Chargement…");
    composer.setPlaceholder(t?.data.help && !t.data.messages.length
      ? "Ou décrivez l'aide souhaitée…" : "Écrivez un message…");
    renderSuggest(t, model);
    // Autre onglet : le bouton Lire montre ses lectures à lui
    const source = t ? `chat:${t.id}` : "";
    if (composer.readBtn.dataset.speakSource !== source) {
      composer.readBtn.dataset.speakSource = source;
      ctx.emit("speak-sources-changed");
    }
  }

  function renderAttachments() {
    const t = activeTab();
    const list = t?.data.attachments || [];
    attRow.hidden = !list.length;
    attRow.replaceChildren(...list.map((a) => {
      const image = a.type === "image";
      const chip = h("span", { class: `chip${image ? " zoomable" : ""}`, dataset: { tip: a.path || a.name } },
        image && a.thumb ? h("img", { class: "thumb", src: a.thumb, alt: "" })
          : h("span", { class: "chip-icon" }, ico(image ? "image" : "file-text", 13)),
        h("span", { class: "name", text: a.name }),
        iconButton("x", "Retirer", () => api.chat_detach(t.id, a.id), { size: 13, cls: "sm" }));
      if (image) {
        chip.addEventListener("click", (ev) => { if (!ev.target.closest(".icon-btn")) openAttachment(t, a); });
      }
      chip.addEventListener("contextmenu", (ev) => {
        ev.preventDefault();
        openMenu([
          image ? { label: "Ouvrir", icon: "image", onSelect: () => openAttachment(t, a) } : null,
          { label: "Afficher dans l'explorateur", icon: "folder-open", disabled: !a.path,
            onSelect: () => api.reveal_path(a.path) },
          "-",
          { label: "Retirer", icon: "x", onSelect: () => api.chat_detach(t.id, a.id) },
        ], ev.clientX, ev.clientY);
      });
      return chip;
    }));
    updateComposer();
  }

  /** chosen : texte d'une proposition d'aide, envoyé sans toucher à la saisie. */
  async function send(chosen = null) {
    const t = activeTab();
    if (!t) return;
    if (t.data.streaming) { if (chosen === null) api.chat_stop(t.id); return; }
    const text = chosen ?? input.value;
    if (!text.trim() && !t.data.attachments.length) return;
    const model = effectiveModel(t);
    if (!model) { noModel(); return; }
    if (chosen === null) {
      composer.setValue("");
      t.draft = "";
    }
    updateComposer();
    const res = await api.chat_send(t.id, text, model);
    if (!res?.ok) {
      if (res?.error) toast(res.error, "error");
      if (chosen === null && !input.value) { composer.setValue(text); t.draft = text; updateComposer(); }
      return false;
    }
    return true;
  }

  async function attachDialog() {
    const t = activeTab();
    if (!t) return;
    const res = await api.chat_attach_dialog(t.id);
    for (const err of res?.errors || []) toast(err, "error");
  }

  function dictate() {
    input.focus();
    api.dictate();
  }

  function modelItems(t) {
    const current = effectiveModel(t);
    const items = S.models.length
      ? S.models.map((m) => ({ label: m, checked: m === current, onSelect: () => setModel(t, m) }))
      : [{ label: S.modelsError || "Aucun modèle", disabled: true }];
    return [{ section: "Modèle" }, ...items, "-",
      { label: "Rafraîchir la liste", icon: "refresh-cw", onSelect: () => api.chat_refresh_models() },
      { label: "Gérer les modèles…", icon: "settings", onSelect: () => ctx.navigate("ollama") }];
  }

  function setModel(t, model) {
    if (!t) return;
    t.data.model = model;
    if (!t.data.help) S.defaultModel = model;   // modèle de l'aide : retenu à part
    api.chat_set_model(t.id, model).then(() => {
      // Propositions impossibles avec l'ancien modèle : nouvel essai avec celui-ci
      if (t.data.help?.status === "error" && !t.data.messages.length) api.chat_help_suggest(t.id);
    });
    updateComposer();
  }

  /** Suggestions de l'onglet : sur la dernière réponse et les pièces jointes, puis des demandes à
   *  compléter (l'aide contextuelle a ses propositions à elle, au-dessus). */
  function renderSuggest(t, model) {
    if (!t) { suggest.set([]); return; }
    const answered = t.data.messages.some((m) => m.role !== "user");
    const files = t.data.attachments || [];
    const items = [];
    if (files.some((a) => a.type === "image")) items.push(...ON_IMAGE);
    if (files.some((a) => a.type !== "image")) items.push(...ON_FILE);
    if (answered) items.push(...FOLLOW_UPS);
    if (!t.data.help) items.push(...STARTERS);
    suggest.set(items, !!t.data.streaming || !model);
  }

  // ── Aide contextuelle (Ctrl+Impr. écran) ────
  function renderHelp() {
    const t = activeTab();
    const help = t?.data.help;
    helpBar.hidden = !help || t.helpHidden;
    if (helpBar.hidden) { helpBar.replaceChildren(); return; }
    const loading = help.status === "loading";
    const head = h("div", { class: "help-head" },
      ico("scan", 14),
      h("span", { class: "help-title", text: `Aide sur « ${help.window || help.app || "l'écran"} »` }),
      h("div", { class: "head-spacer" }),
      loading ? null : iconButton("refresh-cw", `Autres propositions (${effectiveModel(t)})`,
        () => api.chat_help_suggest(t.id), { size: 14, cls: "sm" }),
      iconButton("x", "Masquer les propositions", () => { t.helpHidden = true; renderHelp(); },
        { size: 14, cls: "sm" }));
    let content;
    if (loading) {
      content = h("span", { class: "pane-status" }, h("span", { class: "pane-busy" }),
        `Lecture de la fenêtre et propositions avec ${help.model}…`);
    } else if (help.status === "error") {
      content = h("span", { class: "pane-status error" }, ico("triangle-alert", 14), help.error || "Échec.");
    } else {
      content = h("div", { class: "help-list" }, ...help.suggestions.map((text) => {
        const chip = h("button", { class: `pane-reply${t.helpUsed.has(text) ? " used" : ""}`, type: "button",
          text, disabled: t.data.streaming, dataset: { tip: "Clic : demander · clic droit : modifier avant" },
          onClick: () => askHelp(t, text) });
        chip.addEventListener("contextmenu", (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          openMenu([
            { label: "Demander", icon: "arrow-up", disabled: t.data.streaming, onSelect: () => askHelp(t, text) },
            { label: "Modifier avant d'envoyer", icon: "pencil", onSelect: () => editHelp(text) },
          ], ev.clientX, ev.clientY);
        });
        return chip;
      }));
    }
    helpBar.replaceChildren(head, content);
  }

  async function askHelp(t, text) {
    if (t.data.streaming || t !== activeTab()) return;
    if (await send(text)) {
      t.helpUsed.add(text);
      renderHelp();
    }
  }

  function editHelp(text) {
    composer.setValue(text);
    input.focus();
    input.setSelectionRange(text.length, text.length);
    const t = activeTab();
    if (t) t.draft = text;
    updateComposer();
  }

  // ── Lecture & copie ─────────────────────────
  function conversationText(t) {
    return t.data.messages.map((m) => {
      const d = parseDate(m.time);
      const when = d ? ` (${formatShort(d)})` : "";
      return m.role === "user"
        ? `Vous${when} :\n${m.text}`
        : `${m.model || "Assistant"}${when} :\n${splitThinking(m.text).content}`;
    }).join("\n\n");
  }

  /** Texte lu par le bouton de la zone de saisie : toutes les réponses ou toute la
   *  conversation, réponse en cours comprise (le texte ne fait que s'allonger : lecture
   *  au fil de l'eau). */
  function speakText(t, mode) {
    const turns = t.data.messages.map((m) => (m.role === "user" ? { ask: m.text }
      : { answer: splitThinking(m.text).content }));
    if (t.data.streaming && t.partial) turns.push({ answer: splitThinking(t.partial.content).content });
    return conversationSpeech(turns, mode);
  }

  function readAll(t, mode) {
    if (!t) return;
    t.speakMode = mode;
    ctx.speak(speakText(t, mode), `chat:${t.id}`, true, !!t.data.streaming);
  }

  function paneMenu(t, ev) {
    if (isTyping(ev.target)) return;   // question en cours de modification : menu natif (correcteur)
    ev.preventDefault();
    const sel = window.getSelection().toString();
    const has = t.data.messages.length > 0;
    const msg = ev.target.closest(".msg");
    openMenu([
      { label: `Modèle : ${effectiveModel(t) || "—"}`, icon: "sparkles", submenu: modelItems(t) },
      "-",
      { label: "Copier la sélection", icon: "copy", hint: "Ctrl+C", disabled: !sel, onSelect: () => ctx.copy(sel) },
      msg?.copyMessage ? { label: msg.classList.contains("msg-user") ? "Copier ce message" : "Copier cette réponse",
        icon: "copy", onSelect: msg.copyMessage } : null,
      msg?.editBtn && !msg.editBtn.hidden && !t.editing
        ? { label: "Modifier la question", icon: "pencil", onSelect: msg.editMessage } : null,
      msg?.forkBtn && !msg.forkBtn.hidden
        ? { label: "Fork dans un nouvel onglet", icon: "git-branch", onSelect: msg.forkMessage } : null,
      { label: "Copier toute la conversation", icon: "copy", disabled: !has,
        onSelect: () => ctx.copy(conversationText(t), "Conversation copiée") },
      "-",
      { label: "Lire la sélection", icon: "volume-2", disabled: !sel, onSelect: () => ctx.speak(sel, `chat:${t.id}`) },
      msg?.speakMessage ? { label: "Lire cette réponse", icon: "volume-2", onSelect: msg.speakMessage } : null,
      { label: "Lire toutes les réponses", icon: "volume-2", disabled: !has, onSelect: () => readAll(t, "answers") },
      { label: "Lire toute la conversation", icon: "volume-2", disabled: !has, onSelect: () => readAll(t, "all") },
    ], ev.clientX, ev.clientY);
  }

  // ── Évènements du composer ──────────────────
  input.addEventListener("input", () => {
    const t = activeTab();
    if (t) t.draft = input.value;
  });
  input.addEventListener("paste", async (ev) => {
    const types = [...(ev.clipboardData?.types || [])];
    if (!types.includes("Files")) return;
    const t = activeTab();
    if (!t) return;
    ev.preventDefault();
    const text = ev.clipboardData.getData("text/plain");
    const handled = await api.chat_paste(t.id);
    if (!handled && text) document.execCommand("insertText", false, text);
  });

  // ── Évènements Python ───────────────────────
  on("chat:tab", (data) => {
    const t = S.tabs.get(data.id);
    if (!t) return;
    const previous = t.data.messages.length;
    const thread = t.pane.querySelector(".thread");
    const started = data.streaming && !t.data.streaming;    // nouvelle réponse (envoi, question modifiée)
    t.data = data;
    if (thread && !t.editing && data.streaming && data.messages.length === previous + 1) {
      // Envoi d'un message : on ajoute la question et la bulle de réponse,
      // sans reconstruire toute la conversation
      const m = data.messages[previous];
      const sep = daySep(t, m.time);
      if (sep) thread.append(sep);
      thread.append(userMessage(t, m, previous));
      t.partial = { content: "", thinking: "" };
      t.stream = botMessage(t, { text: "", thinking: "", model: data.partial?.model || data.model }, true);
      thread.append(t.stream.root);
      refreshActions(t);
      scrollToBottom(t, true);
    } else {
      renderPane(t);
    }
    // Lecture auto : la réponse est lue dès ses premières phrases
    if (started && composer.autoRead()) t.stream?.read();
    renderStrip();
    if (t.id === S.active) { renderAttachments(); updateComposer(); renderHelp(); }
  });

  on("chat:delta", ({ tab, content, thinking }) => {
    const t = S.tabs.get(tab);
    if (!t || !t.data.streaming || !t.partial) return;
    t.partial.content += content;
    t.partial.thinking += thinking;
    t.renderPartial();
    if (ctx.feeding(`chat:${t.id}`)) ctx.feed(`chat:${t.id}`, speakText(t, t.speakMode));
  });

  on("chat:done", ({ tab, message, error, stopped, title }) => {
    const t = S.tabs.get(tab);
    if (!t) return;
    t.data.streaming = false;
    t.data.partial = null;
    t.partial = null;
    const stream = t.stream;
    t.stream = null;
    if (message) t.data.messages.push(message);
    ctx.feed(`chat:${t.id}`, speakText(t, t.speakMode), true);
    if (message) {
      if (stream) {
        stream.update(message.text, message.thinking, false);
        stream.setTime(message.time);
        const sep = daySep(t, message.time);   // réponse finie après minuit
        if (sep) stream.root.before(sep);
      } else {
        renderPane(t);   // pas de bulle en cours (interface rechargée entre-temps)
      }
    } else {
      stream?.finish();
      stream?.root.remove();
    }
    if (error) appendNotice(t, error, "error");
    else if (stopped) appendNotice(t, message ? "Réponse interrompue." : "Génération interrompue.");
    refreshActions(t);
    if (title !== undefined) t.data.title = title;
    renderStrip();
    if (t.id === S.active) { updateComposer(); renderHelp(); }
    autoScroll(t);
  });

  on("chat:attachments", ({ tab, attachments }) => {
    const t = S.tabs.get(tab);
    if (!t) return;
    t.data.attachments = attachments;
    if (t.id === S.active) renderAttachments();
  });

  on("chat:models", ({ models, error, default_model }) => {
    S.models = models || [];
    S.modelsError = error || "";
    if (default_model) S.defaultModel = default_model;
    updateComposer();
    for (const t of S.tabs.values()) {
      if (!t.data.messages.length && !t.data.streaming) renderPane(t);
    }
  });

  // Modèle de l'onglet supprimé (section Ollama) : l'onglet passe à un autre
  on("chat:tab-model", ({ tab, model }) => {
    const t = S.tabs.get(tab);
    if (!t) return;
    t.data.model = model;
    if (t.id === S.active) updateComposer();
  });

  on("layout", () => { const t = activeTab(); if (t) autoScroll(t); });

  // Aide contextuelle : nouvelle conversation sur la capture de la fenêtre active
  on("chat:help-open", (data) => {
    if (S.tabs.has(data.id)) return;
    const t = makeTab(data);
    S.order.push(t.id);
    ctx.navigate("chat");
    select(t.id);
  });

  on("chat:help", ({ tab, help }) => {
    const t = S.tabs.get(tab);
    if (!t) return;
    t.data.help = help;
    if (t.id === S.active) renderHelp();
  });

  // Fichiers envoyés depuis une autre section (capture, transcription…) :
  // tab = onglet choisi, "new" (onglet vide ou nouveau) ou absent (onglet affiché)
  on("chat:attach", async ({ paths, tab }) => {
    const t = tab ? await destination(tab) : activeTab();
    if (!t) { toast("Cette conversation n'existe plus.", "error"); return; }
    ctx.navigate("chat");
    select(t.id);
    const res = await api.chat_attach_paths(t.id, paths);
    for (const err of res?.errors || []) toast(err, "error");
  });

  // ── Initialisation ──────────────────────────
  for (const data of state.chat.tabs) {
    const t = makeTab(data);
    S.order.push(t.id);
  }
  select(S.order[0]);

  return {
    el,
    onShow() {
      const t = activeTab();
      if (t) autoScroll(t);
      api.chat_check();     // Ollama retesté s'il n'a pas répondu récemment
    },
    focus() { input.focus(); },
    /** Recherche (Ctrl+K) : l'onglet, et le message trouvé ; action "new" : nouvelle conversation. */
    reveal(target, words) {
      if (target?.action === "new") { newTab(S.active); return; }
      const t = S.tabs.get(target?.tab);
      if (!t) return;
      select(t.id);
      const node = target.message != null ? t.pane.querySelector(`[data-msg="${target.message}"]`) : null;
      if (!node) { markFound(t.pane, words); return; }
      t.stick = false;
      toBottom.hidden = false;
      flashNode(node);
      markFound(node, words);
    },
    onDrop(paths) {
      const t = activeTab();
      if (!t) return;
      api.chat_attach_paths(t.id, paths).then((res) => {
        for (const err of res?.errors || []) toast(err, "error");
      });
    },
  };
}
