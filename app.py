"""
app.py – Fenêtre principale de Boostache (interface web via pywebview/WebView2).

Assemble les services (conversations, consoles, notes, captures,
enregistreur, assistant de Gmail et WhatsApp, documents, presse-papiers…), gère le cycle de vie de la fenêtre (masquée au lieu d'être
fermée, rappelée depuis le tray ou un raccourci) et fournit l'état initial à
l'interface.
"""

import os
import re
import sys
import threading
from pathlib import Path

import webview
from webview.dom import DOMEventHandler

import custom_tasks
import diagnostics
import ducking
import llm
from api import Api
from assistant import AssistantService
from bridge import Bridge
from calc import CalcService
from captures import CapturesService, Snipper
from chat import CTX_SIZES, KEEP_ALIVE, ChatService, OLLAMA_OK
from clipboard_listener import ClipboardListener, get_clipboard_text, set_clipboard_text
from cleaner import CleanerService, ExplainService, RegistryService, StartupService
from compare import CompareService
from diskuse import DiskService
from perf import PerfService
from speedtest import SpeedTest
from wifi import WifiService
from engine import ICON_PATH, logger, tts, hotkey_manager
from files import FilesService
from gmail import GmailPane
from minutes import MinutesService
from notes import NotesService
from ollama_admin import OllamaAdmin, USES as MODEL_USES
from phone import PhoneService
from programs import ProgramsService
from rag import RagService
from weather import WeatherService
from recorder import WINDOW_MINUTES, FORMATS as AUDIO_FORMATS, SOURCES as AUDIO_SOURCES, RecorderService
from reminders import ReminderService
from screenrec import AUDIO_CHOICES as VIDEO_AUDIO, FPS_CHOICES, SIZE_CHOICES, TARGETS as VIDEO_TARGETS, VideoService
from search import SearchService
import speech
from transcriber import LANGUAGES, MODELS
from storage import DATA_DIR, settings, clipboard_history, protect, unprotect
from taskbar import Overlay
from terminals import TerminalService
from whatsapp import WhatsAppPane
from winutil import (MIN_OPACITY, ForegroundTracker, PrintScreenHook, active_window, bring_to_front,
                     dark_title_bar, is_maximized, is_minimized, restore_window, set_topmost,
                     window_screenshot, work_area_size)

WEB_DIR = Path(__file__).resolve().parent / "web"
VIRTUAL_HOST = "boostache.example"
AUDIO_HOST = "recordings.boostache.example"     # dossier des enregistrements (lecture dans la page)
VIDEO_HOST = "videos.boostache.example"         # dossier des vidéos (onglet Vidéo de l'Enregistreur)
MIN_SIZE = (760, 520)
TITLEBAR_RGB = (20, 20, 20)
PREVIEW_LEN = 2000
PRINT_SCREEN = "print screen"
CTRL_PRINT_SCREEN = "ctrl+print screen"
NO_OLLAMA_LIB = "librairie 'ollama' absente (pip install ollama)"
SESSION_END_WAIT = 4.0         # s laissées à la fermeture quand Windows s'arrête (il en accorde 5)
# Lecture auto des zones de saisie (réponses lues au fil de l'eau), une par section
SPEAK_SETTINGS = ("chat_speak", "assistant_speak", "rag_speak", "gmail_speak", "whatsapp_speak", "files_speak",
                  "calc_speak", "compare_speak")


def _force_dark_titlebar():
    """pywebview aligne la barre de titre sur le thème Windows ; l'interface
    étant toujours sombre, on la force en sombre."""
    try:
        from webview.platforms import winforms
        winforms.BrowserView.BrowserForm.is_dark_theme = lambda self: True
    except Exception:
        pass


def _interface_url(on_core=None) -> str:
    """URL de l'interface.

    WebView2 sert le dossier web/ directement depuis le disque via un hôte
    virtuel (https://boostache.example/), sans serveur HTTP : le serveur
    intégré de pywebview perd des requêtes quand le navigateur charge les
    modules en rafale. Repli sur un serveur local si l'accroche échoue.
    on_core(CoreWebView2) est appelé dans le thread de l'interface une fois
    le navigateur prêt (autres hôtes virtuels).

    Menu contextuel natif rétabli après pywebview (qui ne le laisse qu'en mode
    --debug) : seul ce menu montre les suggestions du correcteur orthographique
    (WebView2 n'en donne pas le texte à un menu dessiné par la page). La page
    le bloque en dehors des champs de saisie (main.js)."""
    try:
        from webview.platforms import edgechromium
        from Microsoft.Web.WebView2.Core import CoreWebView2HostResourceAccessKind

        original = edgechromium.EdgeChrome.on_webview_ready

        def on_webview_ready(self, sender, args):
            if args.IsSuccess:
                sender.CoreWebView2.SetVirtualHostNameToFolderMapping(
                    VIRTUAL_HOST, str(WEB_DIR), CoreWebView2HostResourceAccessKind.Allow)
                if on_core:
                    on_core(sender.CoreWebView2)
            result = original(self, sender, args)
            if args.IsSuccess:
                sender.CoreWebView2.Settings.AreDefaultContextMenusEnabled = True
            return result

        edgechromium.EdgeChrome.on_webview_ready = on_webview_ready
        return f"https://{VIRTUAL_HOST}/index.html"
    except Exception as e:
        logger.log(f"Hôte virtuel WebView2 indisponible ({e}) : serveur local utilisé.")
        return _start_local_server()


def _start_local_server() -> str:
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    class Handler(SimpleHTTPRequestHandler):
        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def log_message(self, *args):
            pass

    class Server(ThreadingHTTPServer):
        request_queue_size = 128
        daemon_threads = True

    server = Server(("127.0.0.1", 0), partial(Handler, directory=str(WEB_DIR)))
    threading.Thread(target=server.serve_forever, daemon=True, name="ui-http").start()
    return f"http://127.0.0.1:{server.server_address[1]}/index.html"


class BoostacheApp:
    def __init__(self, debug: bool = False, show_on_start: bool = False):
        self.debug = debug
        self.show_on_start = show_on_start
        self.window = None
        self._hwnd = 0
        self._visible = False
        self._was_minimized = False
        self._overlay = Overlay()
        self._badge = (None, "")     # pastille du bouton de la barre des tâches (image, description)
        self._quitting = False
        self._ending: threading.Thread | None = None    # arrêt de Windows : récupération de l'état de la page
        self._shutdown_lock = threading.Lock()
        self._shut_down = False
        self._size = tuple(settings.get("window_size", [980, 680]))
        self._size_timer: threading.Timer | None = None

        self.bridge = Bridge()
        # Appels à Ollama en cours et en attente (section Ollama, barre latérale)
        llm.gate.on_change = lambda snap: self.bridge.emit("ollama:activity", snap)
        logger.subscribe(self._on_log)
        tts.subscribe(lambda state: self.bridge.emit("tts", state))
        self._configure_tts()
        threading.Thread(target=speech.warm_up, args=(tts.engine,), daemon=True, name="tts-warm-up").start()
        tts.ducker.recover()      # volumes restés baissés par une annonce (arrêt pendant la lecture)

        self.snipper = Snipper()
        # Le service surveille lui-même le serveur Ollama (fonctions affichées tant qu'il répond)
        self.chat = ChatService(self.bridge, self.snipper) if OLLAMA_OK else None
        if not OLLAMA_OK:
            logger.log(f"Onglet Conversations masqué : {NO_OLLAMA_LIB}.")
        self.terminals = TerminalService(self.bridge)
        self.notes = NotesService()
        self.captures = CapturesService(self.bridge, self.snipper, show_window=self.show)
        self.recorder = RecorderService(self.bridge, is_visible=self.is_visible)
        self.video = VideoService(self.bridge, is_visible=self.is_visible)
        # Compte rendu d'un enregistrement transcrit (Ollama)
        self.minutes = MinutesService(self.bridge, self.chat, self.recorder)
        self.notifier = None     # notification Windows (titre, texte) : posée par le tray (main.py)
        # Sites intégrés, par clé (whatsapp, gmail)
        self.panes = {p.key: p for p in (WhatsAppPane(self), GmailPane(self))}
        # Questions sur Gmail et WhatsApp (Ollama), annonce des nouveaux messages (sans Ollama)
        self.assistant = AssistantService(self)
        # Section Documents : index des dossiers choisis, questions et résumés (Ollama)
        self.rag = RagService(self.bridge, self.chat)
        # Section Fichiers : fiche d'un fichier ou d'un dossier, résumé et questions (Ollama)
        self.files = FilesService(self.bridge, self.chat)
        # Section Calculatrice : console Python (processus à part), assistant (Ollama)
        self.calc = CalcService(self.bridge, self.chat)
        # Section Comparer : différences et fusion de deux textes, explication et choix par l'IA (Ollama)
        self.compare = CompareService(self.bridge, self.chat)
        # Section Météo : prévision sur 14 jours (Open-Meteo), position Windows ou ville choisie
        self.weather = WeatherService()
        # Section Smartphone : écran d'un téléphone branché (débogage USB), piloté depuis Boostache
        self.phone = PhoneService(self.bridge, self.post_message,
                                  set_clipboard=set_clipboard_text, get_clipboard=get_clipboard_text,
                                  add_capture=lambda image, name: self.captures.add_image(image, label=name))
        # Section Nettoyage : fichiers inutiles, registre, démarrage, programmes, espace disque, doublons
        self.cleaner = CleanerService(self.bridge)
        self.registry = RegistryService(DATA_DIR)
        self.startup = StartupService()
        self.programs = ProgramsService(self.bridge)
        self.disk = DiskService(self.bridge)
        self.explain = ExplainService(self.bridge, self.chat)
        self.perf = PerfService()
        self.wifi = WifiService()
        self.speedtest = SpeedTest(self.bridge, self.wifi)
        # Recherche dans toutes les sections (Ctrl+K)
        self.search = SearchService(self)
        # Rappels (message arrivé, section Tâches) : voix et notification Windows
        self.reminders = ReminderService(self.bridge)
        self.reminders.notifier = self._notify
        # Section Ollama : serveur, modèles, téléchargements
        self.ollama = (OllamaAdmin(self.bridge, self.chat, self.assistant, is_visible=self.is_visible,
                                   notify=self._notify, rag=self.rag) if self.chat else None)
        self._clip_listener: ClipboardListener | None = None
        self._print_screen: PrintScreenHook | None = None
        self.foreground = ForegroundTracker()      # dernière fenêtre active (menu du tray)
        self._keys_lock = threading.Lock()     # réglages (API) et Ollama (surveillance)
        self.api = Api(self)

    # ─────────────────────────────────────────
    #  Démarrage
    # ─────────────────────────────────────────
    def run(self):
        """Crée la fenêtre et lance la boucle d'interface (bloquant)."""
        custom_tasks.load_persisted()
        self._start_clipboard_listener()
        self.rag.start()
        self.phone.start()
        self.foreground.start()
        if self.chat:
            self.chat.on_available = self._set_screen_keys   # Ctrl+Impr. écran suit Ollama
        self._set_screen_keys()
        _force_dark_titlebar()

        w, h = self._initial_size()
        self.window = webview.create_window(
            "Boostache",
            url=_interface_url(on_core=self._on_core_ready),
            js_api=self.api,
            width=w,
            height=h,
            min_size=MIN_SIZE,
            hidden=True,
            on_top=bool(settings.get("always_on_top", True)),
            background_color="#161616",
            text_select=True,
        )
        self.bridge.attach(self.window)
        ev = self.window.events
        ev.before_show += self._on_before_show
        ev.closing += self._on_closing
        ev.minimized += self._on_minimized
        ev.resized += self._on_resized
        ev.loaded += self._on_loaded
        webview.start(self._after_start, gui="edgechromium", debug=self.debug,
                      icon=ICON_PATH, private_mode=True)
        self._shutdown()

    def _initial_size(self) -> tuple[int, int]:
        """Taille enregistrée, ramenée dans l'écran s'il est plus petit que celui
        où elle a été choisie (autre moniteur, bureau à distance…)."""
        w, h = int(self._size[0]), int(self._size[1])
        area = work_area_size()
        if area:
            w, h = min(w, int(area[0] * .95)), min(h, int(area[1] * .95))
        return max(MIN_SIZE[0], w), max(MIN_SIZE[1], h)

    def _after_start(self):
        # Après le tray (notification d'un rappel en retard dès le lancement)
        self.reminders.start()
        if self.show_on_start:
            self.window.events.loaded.wait(20)
            self.show()

    def _start_clipboard_listener(self):
        try:
            self._clip_listener = ClipboardListener(self._on_clipboard_update)
            self._clip_listener.start()
        except Exception as e:
            logger.log(f"Clipboard listener indisponible : {e}")
            self._clip_listener = None

    def _set_screen_keys(self):
        """Impr. écran → capture d'une zone, ouverte dans l'onglet Captures ;
        Ctrl+Impr. écran → aide contextuelle sur la fenêtre active. Chacune
        désactivable dans les paramètres (la touche retrouve alors son effet Windows).
        L'aide n'est proposée que si Ollama répond : sinon, Ctrl+Impr. écran revient à Windows."""
        with self._keys_lock:
            snip = self.captures.snip if settings.get("print_screen_capture", True) else None
            helper = (self.help_window if settings.get("help_capture", True)
                      and self.chat is not None and self.chat.available else None)
            if (snip or helper) and not self._print_screen:
                hook = PrintScreenHook()
                if not hook.start():
                    logger.log("Impr. écran : interception de la touche impossible.")
                    snip = helper = None
                else:
                    self._print_screen = hook
            elif not (snip or helper) and self._print_screen:
                self._print_screen.stop()
                self._print_screen = None
                logger.log("Impr. écran rendue à Windows.")
            if self._print_screen:
                self._print_screen.callback, self._print_screen.ctrl_callback = snip, helper
            listed = {e["combo"] for e in hotkey_manager.registered}
            for combo, action, label in (
                    (PRINT_SCREEN, snip, "Capturer une zone de l'écran (onglet Captures)"),
                    (CTRL_PRINT_SCREEN, helper, "Aide contextuelle sur la fenêtre active (Conversations)")):
                if not action:
                    hotkey_manager.unlist(combo)
                elif combo not in listed:
                    hotkey_manager.list_external(combo, action, label=label)

    def help_window(self):
        """Capture la fenêtre active et ouvre une conversation d'aide à son sujet.
        Appelé par Ctrl+Impr. écran : la capture est prise avant d'afficher Boostache."""
        window = active_window()
        image = window_screenshot(window["hwnd"]) if window else None
        if image is None:
            window = None
            try:
                from PIL import ImageGrab
                image = ImageGrab.grab()
            except Exception as e:
                logger.log(f"Aide contextuelle : capture impossible ({e})")
        chat = self.chat
        # Ollama arrêté depuis le dernier test ? (vérification rapide s'il répond)
        usable = chat is not None and chat.probe()
        if not usable or image is None:
            cause = NO_OLLAMA_LIB if chat is None else "Ollama injoignable"
            reason = f"Conversations indisponibles ({cause})" if not usable else "capture de l'écran impossible"
            self.bridge.emit("toast", {"text": f"Aide contextuelle : {reason}.", "kind": "error"})
            self.show()
            return
        title, app = (window["title"], window["app"]) if window else ("", "")
        logger.log(f"Aide contextuelle : {title or 'écran entier'} ({image.width} × {image.height} px)")
        chat.open_help(image, title, app)
        self.show()

    def _notify(self, title: str, text: str):
        if self.notifier:
            self.notifier(title, text)

    # ─────────────────────────────────────────
    #  Actions du menu du tray
    # ─────────────────────────────────────────
    def pin_target(self) -> dict | None:
        """Fenêtre visée par « Garder au premier plan » : la dernière fenêtre
        active, Boostache compris ({hwnd, title, topmost})."""
        target = self.foreground.window()
        if target and target["hwnd"] == self._hwnd:
            target["topmost"] = bool(settings.get("always_on_top", True))
        return target

    def toggle_topmost(self, target: dict):
        """Garde la fenêtre au premier plan, ou la libère. Boostache lui-même passe
        par son réglage : l'interface et le prochain démarrage suivent."""
        on = not target["topmost"]
        if target["hwnd"] == self._hwnd:
            value = self.set_setting("always_on_top", on)
            self.bridge.emit("setting", {"key": "always_on_top", "value": value})
            return
        done = set_topmost(target["hwnd"], on)
        if done is None:
            self._notify("Garder au premier plan", "Cette fenêtre a été fermée.")
        elif not done:
            self._notify("Garder au premier plan",
                         "Windows refuse de modifier cette fenêtre (application lancée en administrateur ?).")

    def toggle_recording(self):
        """Arrête l'enregistrement en cours, ou en démarre un avec les derniers
        réglages de l'Enregistreur (source, périphériques, texte en direct)."""
        rec = self.recorder
        if rec.stop():
            return
        live, window = rec.next_live(), rec.next_window()
        res = rec.start(rec.source(), settings.get("audio_device") or "",
                        settings.get("audio_mic_device") or "", live, window)
        session = res.get("session")
        if not session:
            self._notify("Enregistreur", res.get("error") or "Enregistrement impossible.")
        elif not self._visible:
            # Fenêtre masquée : rien d'autre n'indique que l'enregistrement a démarré
            device = f"{session['device']} + {session['mic']}" if session["mic"] else session["device"]
            what = "Transcription en direct" if live and not window else "Enregistrement"
            kept = f" (seules les {session['window']} dernières minutes sont gardées)" if window else ""
            self._notify("Enregistreur", f"{what} de « {device} » en cours{kept}.")

    def toggle_video_recording(self):
        """Arrête la vidéo en cours, ou en démarre une : l'écran et le son choisis en
        dernier dans l'onglet Vidéo (une fenêtre se choisit dans l'Enregistreur)."""
        vid = self.video
        if vid.stop():
            return
        res = vid.start("screen", settings.get("video_screen") or 0, 0, vid.settings_audio(),
                        settings.get("audio_device") or "", settings.get("audio_mic_device") or "",
                        settings.get("video_fps"), settings.get("video_size"),
                        bool(settings.get("video_cursor")), bool(settings.get("video_hide_app")))
        session = res.get("session")
        if not session:
            self._notify("Enregistreur", res.get("error") or "Enregistrement vidéo impossible.")
        elif not self._visible:
            self._notify("Enregistreur", f"Enregistrement vidéo de « {session['title']} » en cours.")

    def gmail_digest(self, scope: str):
        """Menu du tray : section Gmail affichée, résumé des e-mails non lus ou du
        jour lancé par son assistant (dans la conversation, avec son modèle)."""
        self.show()
        self.bridge.emit("reveal", {"section": "gmail", "target": {"action": "digest", "scope": scope}})

    # ─────────────────────────────────────────
    #  Événements fenêtre
    # ─────────────────────────────────────────
    def _on_core_ready(self, core):
        """Dossier des enregistrements servi à la page (lecture avec <audio>)."""
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2HostResourceAccessKind
            core.SetVirtualHostNameToFolderMapping(
                AUDIO_HOST, str(self.recorder.served_folder()), CoreWebView2HostResourceAccessKind.Allow)
            self.recorder.playback_host = AUDIO_HOST
        except Exception as e:
            logger.log(f"Enregistreur : lecture dans la fenêtre indisponible ({e})")
        try:
            from Microsoft.Web.WebView2.Core import CoreWebView2HostResourceAccessKind
            core.SetVirtualHostNameToFolderMapping(
                VIDEO_HOST, str(self.video.served_folder()), CoreWebView2HostResourceAccessKind.Allow)
            self.video.playback_host = VIDEO_HOST
        except Exception as e:
            logger.log(f"Vidéo : lecture dans la fenêtre indisponible ({e})")

    def _on_before_show(self, window):
        # Thread de l'interface : on peut lire le handle natif sans risque
        try:
            self._hwnd = int(window.native.Handle.ToInt64())
        except Exception:
            self._hwnd = 0
        dark_title_bar(self._hwnd, TITLEBAR_RGB)
        try:
            # Abonnés après pywebview : appelés après lui (et donc après _on_closing)
            window.native.FormClosing += self._on_form_closing
            window.native.FormClosed += self._on_form_closed
        except Exception as e:
            logger.log(f"Arrêt de Windows : fermeture non suivie ({e})")

    def _on_form_closing(self, sender, args):
        """Arrêt de Windows (WM_QUERYENDSESSION) : la fermeture que _on_closing vient
        d'annuler (✕ range dans le tray) est acceptée — annulée, Boostache empêcherait
        l'arrêt et Windows finirait par le tuer. L'état de la page est récupéré pendant
        que Windows interroge les autres applications."""
        from System.Windows.Forms import CloseReason
        if args.CloseReason != CloseReason.WindowsShutDown or self._quitting:
            return
        args.Cancel = False
        if self._ending is None or not self._ending.is_alive():
            self._ending = threading.Thread(target=self._collect_ui_state, daemon=True, name="session-end")
            self._ending.start()

    def _on_form_closed(self, sender, args):
        """Fin de la session Windows (WM_ENDSESSION) : Windows termine le processus peu
        après le retour de ce message, le thread principal n'irait pas au bout de
        _shutdown — ce que fait Quitter est fait ici, SESSION_END_WAIT s au plus."""
        from System.Windows.Forms import CloseReason
        if args.CloseReason != CloseReason.WindowsShutDown or self._quitting:
            return
        self._quitting = True
        logger.info("Arrêt de Windows : fermeture de Boostache.")
        collect = self._ending

        def end():
            if collect is not None:
                collect.join(1.0)
            self._shutdown()

        worker = threading.Thread(target=end, daemon=True, name="session-end")
        worker.start()
        worker.join(SESSION_END_WAIT)
        if worker.is_alive():
            logger.warning("Arrêt de Windows : fermeture pas terminée à temps.")
        diagnostics.close()        # marque de fin : session terminée avec Windows

    def _on_closing(self):
        # Exécuté dans le thread de l'interface : ne rien bloquer ici
        if self._quitting:
            return True
        threading.Thread(target=self.hide, daemon=True).start()
        return False

    def _on_minimized(self):
        # Réduite (bouton Réduire, Win+↓…) = rangée dans le tray, comme avec ✕ (restauration native
        # au prochain affichage)
        self._was_minimized = True
        self.hide()

    def _on_resized(self, width, height):
        # Taille normale seulement : agrandie, la fenêtre rouvrirait en plein
        # écran sans l'être vraiment
        if (self._visible and not is_minimized(self._hwnd) and not is_maximized(self._hwnd)
                and width >= MIN_SIZE[0] and height >= MIN_SIZE[1]):
            self._size = (width, height)
            # Enregistrée dès la fin du redimensionnement : un « Recharger » (le
            # nouveau processus lit les réglages avant que l'ancien ne ferme) ou
            # une fermeture de session Windows ne la perdent plus
            if self._size_timer:
                self._size_timer.cancel()
            self._size_timer = threading.Timer(1.0, self._save_size)
            self._size_timer.daemon = True
            self._size_timer.start()

    def _on_loaded(self):
        # Pas avant : pywebview remet l'opacité à 1 après avoir créé la fenêtre masquée
        self._set_opacity(self._opacity_setting())
        self.assistant.resume()      # sites chargés en arrière-plan : la fenêtre doit exister
        try:
            self.window.dom.document.events.drop += DOMEventHandler(
                self._on_drop, prevent_default=True)
        except Exception as e:
            logger.log(f"Glisser-déposer indisponible : {e}")

    def _on_drop(self, event):
        files = (event.get("dataTransfer") or {}).get("files") or []
        paths = [f.get("pywebviewFullPath") for f in files if f.get("pywebviewFullPath")]
        if paths:
            self.bridge.emit("files:dropped", {"paths": paths})

    # ─────────────────────────────────────────
    #  Affichage (appelable depuis n'importe quel thread)
    # ─────────────────────────────────────────
    def is_visible(self) -> bool:
        return self._visible

    def show(self):
        if not self.window or self._quitting:
            return
        try:
            self.window.show()
            if self._was_minimized or is_minimized(self._hwnd):
                restore_window(self._hwnd)
                self._was_minimized = False
            self._visible = True
            self._overlay.set(self._hwnd, *self._badge)     # perdue avec le bouton quand la fenêtre est masquée
            bring_to_front(self._hwnd)
            self.bridge.emit("window:shown")
        except Exception as e:
            logger.log(f"Affichage de la fenêtre impossible : {e}")
        if self.chat:
            self.chat.set_visible(self._visible)

    def set_badge(self, image, description: str = ""):
        """Pastille d'activité sur le bouton de la barre des tâches (celle du tray :
        main.py) ; None : aucune. Fenêtre masquée : posée au prochain affichage."""
        self._badge = (image, description)
        if self._visible:
            self._overlay.set(self._hwnd, image, description)

    def hide(self):
        if not self.window:
            return
        self.bridge.emit("window:hidden")
        try:
            self.window.hide()
        except Exception:
            pass
        self._visible = False
        if self.chat:
            self.chat.set_visible(False)
        self._save_size()

    def quit(self):
        """Ferme proprement l'application (depuis le tray)."""
        if self._quitting or not self.window:
            return
        self._collect_ui_state()
        self._quitting = True
        try:
            self.window.destroy()
        except Exception:
            pass

    def _collect_ui_state(self):
        """Récupère ce que l'interface n'a pas encore enregistré (notes en cours
        de frappe, contenu des terminaux) avant de fermer."""
        try:
            state = self.window.evaluate_js(
                "window.__boostache ? window.__boostache.collectState() : null")
        except Exception:
            state = None
        if not isinstance(state, dict):
            return
        for slot, content in (state.get("notes") or {}).items():
            self.notes.save(int(slot), content)
        for slot, buffer in (state.get("terminals") or {}).items():
            self.terminals.save_buffer(int(slot), buffer)
        for slot, images in (state.get("captures") or {}).items():
            try:
                self.captures.save(int(slot), images.get("image"), images.get("orig"))
            except Exception as e:
                logger.log(f"Capture {slot} non enregistrée : {e}")

    def _set_on_top(self, value: bool):
        """window.on_top de pywebview modifie la fenêtre WinForms depuis le
        thread appelant (non sûr, blocages possibles) : on passe par Invoke."""
        form = getattr(self.window, "native", None)
        if form is None:
            return
        try:
            from System import Func, Type

            def apply():
                form.TopMost = value
                return None

            form.Invoke(Func[Type](apply))
        except Exception as e:
            logger.log(f"Premier plan : réglage impossible ({e})")

    @staticmethod
    def _opacity_setting() -> int:
        try:
            return max(MIN_OPACITY, min(int(settings.get("window_opacity", 100)), 100))
        except (TypeError, ValueError):
            return 100

    def _set_opacity(self, percent: int):
        """Transparence de la fenêtre. Par Form.Opacity (via Invoke, comme
        _set_on_top) : WinForms recalcule lui-même le style de la fenêtre et
        effacerait une transparence posée directement en Win32."""
        form = getattr(self.window, "native", None)
        if form is None:
            return
        try:
            from System import Func, Type

            def apply():
                form.Opacity = percent / 100
                return None

            form.Invoke(Func[Type](apply))
        except Exception as e:
            logger.log(f"Transparence : réglage impossible ({e})")

    def _save_size(self):
        w, h = self._size
        if list(settings.get("window_size", [])) != [w, h]:
            settings.set("window_size", [w, h])

    def _shutdown(self):
        """Une seule fois (fin de webview.start, ou arrêt de Windows : l'autre appel
        attend qu'elle soit finie). D'abord ce qui laisserait une trace : enregistrement
        en cours, son des autres applications baissé par une annonce."""
        with self._shutdown_lock:
            if self._shut_down:
                return
            self._shut_down = True
            self._save_size()
            self.recorder.shutdown()
            self.video.shutdown()
            try:
                tts.shutdown()
            except Exception:
                pass
            if self._print_screen:
                self._print_screen.stop()
            self.foreground.stop()
            if self._clip_listener:
                try:
                    self._clip_listener.stop()
                except Exception:
                    pass
            self.terminals.shutdown()
            self.assistant.shutdown()
            self.reminders.shutdown()
            self.rag.shutdown()
            self.calc.shutdown()
            self.compare.shutdown()
            self.phone.shutdown()
            self.bridge.stop()

    # ─────────────────────────────────────────
    #  Données envoyées à l'interface
    # ─────────────────────────────────────────
    def ui_ready(self) -> dict:
        """État complet pour l'interface qui démarre. Les événements arrivés depuis
        attendent ui_started : distribués avant que les vues existent, personne ne les
        recevrait (la liste de Gmail, par exemple, n'est renvoyée que si elle change)."""
        self.bridge.discard_pending()
        self.phone.wait_listed(2.0)
        state = {
            "settings": {k: settings.get(k) for k in (
                "system_prompt", "clipboard_max_items", "always_on_top", "window_opacity",
                "console_shell", "tts_mode_answers", "tts_mode_console", "tts_mode_note",
                "sidebar_collapsed", "print_screen_capture", "help_capture", "assist_model",
                "layout", "assistant_announce", "assistant_gmail", "assistant_whatsapp",
                "assistant_content", "assistant_summary", "assistant_duck", "assistant_duck_level", *SPEAK_SETTINGS,
                "tts_engine", "tts_voice_gemini", "tts_voice_edge", "tts_voice_piper", "tts_voice_sapi", "tts_speed", "tts_volume",
                "last_model", "help_model", "assistant_model", "ollama_num_ctx", "ollama_keep_alive",
                "ollama_autostart", "digest_height", "rag_model", "rag_tree_width",
                "mail_list", "mail_list_width", "gmail_auto_summary", "files_model", "files_auto_summary",
                "calc_model", "recorder_model", "compare_model", "compare_auto_explain",
                "weather_span", "phone_screen_off", "phone_keep_awake", "phone_keep_connected",
                "cleaner_model", "cleaner_tab", "perf_card", "perf_tab", "recorder_tab",
                "video_target", "video_screen", "video_audio", "video_fps", "video_size",
                "video_cursor", "video_hide_app")},
            "data_dir":  str(DATA_DIR),
            "chat":      self.chat.snapshot() if self.chat else
                         {"available": False, "reason": NO_OLLAMA_LIB},
            "consoles":  self.terminals.snapshot(),
            "notes":     self.notes.snapshot(),
            "captures":  self.captures.snapshot(),
            "recorder":  self.recorder.snapshot(),
            "video":     self.video.snapshot(),
            "assistant": self.assistant.snapshot(),
            "rag":       self.rag.snapshot(),
            "files":     self.files.snapshot(),
            "calc":      self.calc.state(),
            "compare":   self.compare.snapshot(),
            "weather":   self.weather.snapshot(),
            "cleaner":   self.cleaner.snapshot(),
            "phone":     self.phone.snapshot(),
            "ollama":    self.ollama.boot_state() if self.ollama else
                         {"available": False, "reason": NO_OLLAMA_LIB},
            "panes":     {key: p.snapshot() for key, p in self.panes.items()},
            "clipboard": self.clipboard_items(),
            "logs":      logger.recent(),
            "tasks":     custom_tasks.rows(),
            "reminders": self.reminders.snapshot(),
            "hotkeys":   custom_tasks.hotkey_rows(),
            "tts":       tts.state(),
            "visible":   self._visible,
            "win_build": sys.getwindowsversion().build,
        }
        return state

    def ui_started(self):
        """L'interface a construit ses vues : les événements en attente partent."""
        self.bridge.set_ready(True)

    def set_setting(self, key: str, value):
        if key == "clipboard_max_items":
            try:
                value = max(1, min(int(value), 10000))
            except (TypeError, ValueError):
                return settings.get(key)
            settings.set(key, value)
            clipboard_history.trim(value)
            self.emit_clipboard()
        elif key == "always_on_top":
            value = bool(value)
            settings.set(key, value)
            self._set_on_top(value)
        elif key == "window_opacity":
            try:
                value = max(MIN_OPACITY, min(int(value), 100))
            except (TypeError, ValueError):
                return settings.get(key)
            settings.set(key, value)
            self._set_opacity(value)
        elif key in ("print_screen_capture", "help_capture"):
            settings.set(key, bool(value))
            self._set_screen_keys()
        elif key == "console_shell":
            if value not in self.terminals.shells:
                return settings.get(key)
            settings.set(key, value)
        elif key in ("tts_mode_console", "tts_mode_note"):
            if value not in ("last", "all", "sel"):
                return settings.get(key)
            settings.set(key, value)
        elif key == "tts_mode_answers":
            if value not in ("answers", "all"):
                return settings.get(key)
            settings.set(key, value)
        elif key == "tts_engine":
            if value not in speech.ENGINES:
                return settings.get(key)
            settings.set(key, value)
            self._configure_tts()
            threading.Thread(target=speech.warm_up, args=(value,), daemon=True).start()
        elif key in ("tts_voice_gemini", "tts_voice_edge", "tts_voice_piper", "tts_voice_sapi"):
            if not isinstance(value, str) or len(value) > 300:
                return settings.get(key)
            settings.set(key, value)
            self._configure_tts()
        elif key == "tts_speed":
            try:
                value = round(max(speech.MIN_SPEED, min(float(value), speech.MAX_SPEED)), 2)
            except (TypeError, ValueError):
                return settings.get(key)
            settings.set(key, value)
            tts.set_speed(value)
        elif key == "tts_volume":
            try:
                value = round(max(0, min(float(value), 100)))
            except (TypeError, ValueError):
                return settings.get(key)
            settings.set(key, value)
            tts.set_volume(value)
        elif key == "audio_format":
            if value not in AUDIO_FORMATS:
                return settings.get(key)
            settings.set(key, value)
        # Choix de l'Enregistreur gardés dès la sélection : repris par le menu du tray
        elif key == "audio_source":
            if value not in AUDIO_SOURCES:
                return settings.get(key)
            settings.set(key, value)
        elif key in ("audio_device", "audio_mic_device"):
            settings.set(key, str(value or ""))
        elif key == "audio_live":
            settings.set(key, bool(value))
        elif key == "audio_window":
            settings.set(key, bool(value))
        elif key == "audio_window_minutes":
            if value not in WINDOW_MINUTES:
                return settings.get(key)
            settings.set(key, value)
            self.recorder.window_resize(value)
        # Enregistreur, onglet Vidéo (choix gardés dès la sélection : repris par le menu du tray)
        elif key == "recorder_tab":
            if value not in ("audio", "video"):
                return settings.get(key)
            settings.set(key, value)
        elif key in ("video_target", "video_audio", "video_fps", "video_size", "video_screen"):
            allowed = {"video_target": VIDEO_TARGETS, "video_audio": VIDEO_AUDIO, "video_fps": FPS_CHOICES,
                       "video_size": SIZE_CHOICES, "video_screen": range(16)}[key]
            if value not in allowed or isinstance(value, bool):
                return settings.get(key)
            settings.set(key, value)
        elif key in ("video_cursor", "video_hide_app"):
            settings.set(key, bool(value))
        elif key in ("transcribe_model", "transcribe_language"):
            if value not in (MODELS if key == "transcribe_model" else LANGUAGES):
                return settings.get(key)
            settings.set(key, value)
        elif key in ("audio_transcribe", "assistant_content", "assistant_summary", "assistant_duck", "ollama_autostart",
                     *SPEAK_SETTINGS):
            settings.set(key, bool(value))
        elif key == "ollama_num_ctx":
            try:
                value = int(value)
            except (TypeError, ValueError):
                return settings.get(key)
            if value not in CTX_SIZES:
                return settings.get(key)
            settings.set(key, value)
        elif key == "assistant_duck_level":
            if value not in ducking.CHOICES:
                return settings.get(key)
            settings.set(key, value)
        elif key == "ollama_keep_alive":
            if value not in KEEP_ALIVE:
                return settings.get(key)
            settings.set(key, value)
        elif key in ("last_model", "help_model"):
            settings.set(key, str(value or ""))
            if key == "last_model" and self.chat:
                self.chat.emit_models()      # modèle des nouvelles conversations
        elif key == "assistant_announce":
            settings.set(key, bool(value))
            self.assistant.set_watching(bool(value))
        elif key in ("assistant_gmail", "assistant_whatsapp"):
            settings.set(key, bool(value))
            self.assistant.sources_changed()
        elif key == "assistant_model":
            settings.set(key, str(value or ""))
            self.assistant.refresh()
            self.rag.refresh()          # modèle des réponses par défaut
        elif key == "rag_model":
            settings.set(key, str(value or ""))
            self.rag.refresh()
        elif key in ("files_model", "calc_model", "recorder_model", "compare_model", "cleaner_model"):
            settings.set(key, str(value or ""))
        elif key == "cleaner_tab":
            # Section Nettoyage : onglet affiché
            if value not in ("junk", "registry", "startup", "programs", "disk", "dupes"):
                return settings.get(key)
            settings.set(key, value)
        elif key == "perf_tab":
            # Section Performances : onglet affiché
            if value not in ("monitor", "net"):
                return settings.get(key)
            settings.set(key, value)
        elif key == "perf_card":
            # Section Performances : détail affiché ("" : replié)
            if value not in ("", "cpu", "mem", "disk", "net") and not re.fullmatch(r"gpu\d{1,2}", str(value)):
                return settings.get(key)
            settings.set(key, value)
        elif key == "weather_span":
            # Section Météo : jours visibles à l'écran (zoom)
            if value not in (1, 3, 7):
                return settings.get(key)
            settings.set(key, value)
        elif key in ("phone_screen_off", "phone_keep_awake"):
            # Section Smartphone : écran du téléphone éteint, téléphone gardé éveillé
            settings.set(key, bool(value))
            self.phone.option_changed(key)
        elif key == "phone_keep_connected":
            # Section Smartphone : connexion gardée hors de la section (appliqué par la page)
            settings.set(key, bool(value))
        elif key == "rag_tree_width":
            # Largeur de l'arborescence de la section Documents (px)
            try:
                value = max(180, min(int(value), 1200))
            except (TypeError, ValueError):
                return settings.get(key)
            settings.set(key, value)
        elif key in ("system_prompt", "sidebar_collapsed", "assist_model"):
            settings.set(key, value)
        elif key in ("mail_list", "gmail_auto_summary", "files_auto_summary", "compare_auto_explain"):
            settings.set(key, bool(value))
        elif key == "mail_list_width":
            # Largeur de la liste des e-mails à côté de Gmail (px)
            try:
                value = max(220, min(int(value), 900))
            except (TypeError, ValueError):
                return settings.get(key)
            settings.set(key, value)
        elif key == "digest_height":
            # Hauteur du résumé des e-mails (Gmail), en px ; 0 = automatique
            try:
                value = max(0, min(int(value), 4000))
            except (TypeError, ValueError):
                return settings.get(key)
            settings.set(key, value)
        elif key == "layout":
            # Écran partagé : sections affichées (gauche, droite) et part du volet gauche
            if not isinstance(value, dict):
                return settings.get(key)
            panes = [p for p in value.get("panes") or [] if isinstance(p, str)][:2]
            try:
                ratio = max(0.1, min(float(value.get("ratio", 0.5)), 0.9))
            except (TypeError, ValueError):
                ratio = 0.5
            settings.set(key, {"panes": panes, "ratio": ratio})
        else:
            return None
        return settings.get(key)

    def set_gemini_key(self, key: str) -> dict:
        """Clé d'API Gemini vérifiée auprès de Google puis enregistrée chiffrée ; « » l'efface."""
        key = (key or "").strip()
        if key:
            error = speech.check_gemini_key(key)
            if error:
                return {"ok": False, "error": error}
        settings.set("gemini_api_key", protect(key))
        self._configure_tts()
        return {"ok": True, "set": speech.gemini_ready()}

    @staticmethod
    def _configure_tts():
        speech.set_gemini_key(unprotect(settings.get("gemini_api_key") or "")
                              or os.environ.get("GEMINI_API_KEY", ""))
        tts.configure(engine=settings.get("tts_engine"),
                      voices={e: settings.get(f"tts_voice_{e}") or "" for e in speech.ENGINES},
                      speed=settings.get("tts_speed"), volume=settings.get("tts_volume"))

    def focus_ui(self):
        """Rend le clavier à l'interface quand un site intégré l'a gardé
        (écran partagé : le site reste affiché à côté)."""
        form = getattr(self.window, "native", None)
        if form is None:
            return
        try:
            from System import Action

            def focus():
                form.browser.webview.Focus()

            form.BeginInvoke(Action(focus))
        except Exception as e:
            logger.log(f"Interface : focus impossible ({e})")

    def post_message(self, text: str, done=None) -> bool:
        """Message JSON envoyé à la page sans passer par bridge.py (vidéo du téléphone :
        des dizaines par seconde, window.addEventListener côté page). Non bloquant :
        posté au thread de l'interface, done() appelé une fois remis à WebView2."""
        form = getattr(self.window, "native", None)
        if form is None or self._quitting:
            return False
        try:
            from System import Action

            def deliver():
                try:
                    form.browser.webview.CoreWebView2.PostWebMessageAsJson(text)
                except Exception:
                    pass
                finally:
                    if done:
                        done()

            form.BeginInvoke(Action(deliver))
            return True
        except Exception:
            return False

    def clipboard_items(self) -> list[dict]:
        items = []
        for it in clipboard_history.all():
            text = it.get("text", "")
            items.append({
                "id":      it["id"],
                "ts":      it.get("ts", ""),
                "preview": text[:PREVIEW_LEN],
                "length":  len(text),
                "lines":   text.count("\n") + 1,
            })
        return items

    def emit_clipboard(self):
        self.bridge.emit("clipboard", {"items": self.clipboard_items()})

    def _on_clipboard_update(self, text: str):
        """Appelé depuis le thread Win32 du listener."""
        try:
            max_items = int(settings.get("clipboard_max_items", 100))
        except Exception:
            max_items = 100
        if clipboard_history.add(text, max_items=max_items):
            self.emit_clipboard()
        self.phone.pc_clipboard(text)       # téléphone affiché : même presse-papiers

    def _on_log(self, entry: dict):
        self.bridge.emit("log", entry)

    def diagnostic_report(self, client: dict) -> str:
        """Rapport de diagnostic (Journal → Copier le rapport) : état de l'application en plus."""
        chat = self.chat
        if chat is None:
            ollama = f"Ollama : {NO_OLLAMA_LIB}"
        elif chat.online:
            ollama = f"Ollama : en ligne, {len(chat.models)} modèle(s)"
        else:
            ollama = f"Ollama : {'injoignable' if chat.online is False else 'pas encore testé'}" \
                     + (f" ({chat.models_error})" if chat.models_error else "")
        layout = settings.get("layout") or {}
        sections = " | ".join(layout.get("panes") or []) or "?"
        rec = self.recorder
        return diagnostics.report(extra=[
            f"{ollama} · fenêtre {'affichée' if self._visible else 'masquée'} · sections : {sections}"
            + (" · enregistrement en cours" if rec.recording else ""),
        ], client=client)
