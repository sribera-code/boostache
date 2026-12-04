"""
recorder.py – Enregistreur : le son qui sort du PC (capture « loopback » d'une
sortie audio, wasapi.py), avec le micro en option, ou le micro seul.

L'enregistrement est écrit au fil de l'eau en WAV (16 bits, 48 kHz, stéréo),
en-tête mis à jour toutes les quelques secondes : un arrêt brutal laisse un
fichier lisible. À l'arrêt, il est converti en MP3 ou M4A par l'encodeur
intégré à Windows (Windows.Media.Transcoding, via PowerShell comme ocr.py) ;
le WAV est gardé si la conversion échoue. Un enregistrement peut aussi être
transcrit en texte (transcriber.py) : « nom.txt » à côté du fichier audio.

Texte en direct : aucun fichier audio, le son est transcrit pendant
l'enregistrement (transcriber.Live) et le texte écrit au fur et à mesure dans
« Transcription <date>.txt » ; ces textes seuls apparaissent dans la liste.

Dernières minutes : seules les N dernières minutes (30 par défaut) sont gardées,
en mémoire vive (son mono 24 kHz, texte transcrit en direct) — ce qui est plus
ancien disparaît, la mémoire ne grandit pas si l'enregistrement dure. À l'arrêt,
elles sont enregistrées : le fichier audio (converti) et son texte à côté.

Les fichiers sont rangés dans un dossier choisi par l'utilisateur (par défaut
Musique\\Boostache) : la liste affichée est celle des fichiers audio de ce
dossier, renommés ou ajoutés depuis l'explorateur compris.

La page les lit par un hôte virtuel WebView2 (app.py) posé sur une jonction
DATA_DIR\\recordings → dossier choisi : WebView2 n'applique un changement
d'hôte virtuel qu'au chargement suivant de la page, alors que la jonction peut
être réorientée à tout moment.
"""

import os
import re
import stat
import subprocess
import threading
import time
import wave
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from clipboard_listener import set_clipboard_files
from engine import logger
from minutes import minutes_path
from storage import DATA_DIR, settings
from transcriber import LANGUAGES, MISSING as STT_MISSING, MODELS, Transcriber
from winutil import recycle, reveal_in_explorer

try:
    import numpy as np
    import comtypes
    import wasapi
    MISSING = ""
except ImportError as e:
    MISSING = f"librairie '{e.name}' absente (pip install {e.name})"

FORMATS = ("mp3", "m4a", "wav")
AUDIO_EXTS = {".mp3", ".m4a", ".wav"}
SOURCES = ("output", "both", "mic")       # son du PC, son du PC + micro, micro seul
SOURCE_LABELS = {"output": "Son du PC", "both": "PC + micro", "mic": "Micro"}
POLL = 0.01                     # secondes entre deux lectures des flux
LEVEL_EVERY = 0.08              # niveaux envoyés à l'interface
HEADER_EVERY = 2.0              # mise à jour de l'en-tête WAV
RETRY_EVERY = 1.0               # sortie audio perdue : nouvel essai
MIC_PRIME = 0.05                # micro : avance gardée (s) pour absorber les à-coups
MIC_MAX = 0.3                   # au-delà, l'excédent est jeté (horloges différentes)
TRANSCODE_TIMEOUT = 1800
# Dernières minutes : son en mémoire en mono 24 kHz 16 bits (48 Ko/s, 86 Mo pour 30 minutes)
WINDOW_RATE = 24000
WINDOW_MINUTES = (5, 10, 15, 30, 60, 120)
WINDOW_DEFAULT = 30
LINK = DATA_DIR / "recordings"  # jonction vers le dossier des enregistrements
INVALID_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

_TRANSCODE = r"""
$ErrorActionPreference = 'Stop'
$SrcPath = $env:BOOSTACHE_SRC
$DstPath = $env:BOOSTACHE_DST
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Transcoding.MediaTranscoder, Windows.Media.Transcoding, ContentType = WindowsRuntime]
$null = [Windows.Media.MediaProperties.MediaEncodingProfile, Windows.Media.MediaProperties, ContentType = WindowsRuntime]
$ext = [System.WindowsRuntimeSystemExtensions].GetMethods()
$asTask = ($ext | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
$asTaskProgress = ($ext | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncActionWithProgress`1' })[0]
function Await($op, [Type]$type) {
  $task = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
  $null = $task.Wait(-1)
  $task.Result
}
$src = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($SrcPath)) ([Windows.Storage.StorageFile])
$folder = Await ([Windows.Storage.StorageFolder]::GetFolderFromPathAsync([IO.Path]::GetDirectoryName($DstPath))) ([Windows.Storage.StorageFolder])
$dst = Await ($folder.CreateFileAsync([IO.Path]::GetFileName($DstPath), [Windows.Storage.CreationCollisionOption]::ReplaceExisting)) ([Windows.Storage.StorageFile])
$quality = [Windows.Media.MediaProperties.AudioEncodingQuality]::High
if ($DstPath.ToLower().EndsWith('.mp3')) { $encoding = [Windows.Media.MediaProperties.MediaEncodingProfile]::CreateMp3($quality) }
else { $encoding = [Windows.Media.MediaProperties.MediaEncodingProfile]::CreateM4a($quality) }
$transcoder = New-Object Windows.Media.Transcoding.MediaTranscoder
$prepared = Await ($transcoder.PrepareFileTranscodeAsync($src, $dst, $encoding)) ([Windows.Media.Transcoding.PrepareTranscodeResult])
if (-not $prepared.CanTranscode) { [Console]::Error.WriteLine($prepared.FailureReason); exit 4 }
$task = $asTaskProgress.MakeGenericMethod([double]).Invoke($null, @($prepared.TranscodeAsync()))
$null = $task.Wait(-1)
"""


def default_folder() -> Path:
    try:
        from platformdirs import user_music_dir
        music = Path(user_music_dir())
    except Exception:
        music = Path.home() / "Music"
    return music / "Boostache"


def transcode(src: Path, dst: Path) -> str:
    """Convertit un WAV en MP3 ou M4A (extension de dst). Chaîne vide si c'est fait,
    sinon la cause de l'échec."""
    env = {**os.environ, "BOOSTACHE_SRC": str(src.resolve()), "BOOSTACHE_DST": str(dst.resolve())}
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _TRANSCODE],
            capture_output=True, encoding="utf-8", errors="replace", timeout=TRANSCODE_TIMEOUT,
            env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    except Exception as e:
        return str(e)
    if result.returncode or not dst.exists() or not dst.stat().st_size:
        lines = (result.stderr or "").strip().splitlines()
        return lines[0] if lines else f"code {result.returncode}"
    return ""


class WavWriter:
    """WAV PCM 16 bits écrit au fil de l'eau."""

    def __init__(self, path: Path, rate: int = 0, channels: int = 0):
        self.path = path
        self._rate, self._channels = rate or wasapi.RATE, channels or wasapi.CHANNELS
        self._file = open(path, "xb")
        self._bytes = 0
        self._file.write(self._header())

    def _header(self) -> bytes:
        rate, channels, width = self._rate, self._channels, 2
        le = lambda n, size: int(n).to_bytes(size, "little")
        return (b"RIFF" + le(36 + self._bytes, 4) + b"WAVEfmt " + le(16, 4) + le(1, 2) + le(channels, 2)
                + le(rate, 4) + le(rate * channels * width, 4) + le(channels * width, 2) + le(width * 8, 2)
                + b"data" + le(self._bytes, 4))

    def write(self, data: bytes):
        self._file.write(data)
        self._bytes += len(data)

    def update_header(self):
        """Tailles à jour : le fichier est lisible même si l'application s'arrête net."""
        end = self._file.tell()
        self._file.seek(0)
        self._file.write(self._header())
        self._file.seek(end)
        self._file.flush()

    def close(self):
        self.update_header()
        self._file.close()


class RingBuffer:
    """Les dernières minutes du son, en mémoire vive (mono WINDOW_RATE, 16 bits) :
    une fois pleine, chaque nouvel échantillon écrase le plus ancien."""

    def __init__(self, minutes: int):
        self.size = int(minutes * 60 * WINDOW_RATE)
        self._data = np.zeros(self.size, np.int16)     # pages réservées au fur et à mesure du remplissage
        self._pos = 0              # prochain échantillon écrit
        self.filled = 0
        self._rest = np.zeros(0, np.float32)            # 48 → 24 kHz : échantillon pas encore regroupé
        self._lock = threading.Lock()

    @property
    def seconds(self) -> float:
        return self.filled / WINDOW_RATE

    def write(self, samples):
        """Stéréo 48 kHz (float) → mono 24 kHz (moyennes), ajouté à la suite."""
        step = wasapi.RATE // WINDOW_RATE
        mono = np.concatenate((self._rest, samples.reshape(-1, wasapi.CHANNELS).mean(axis=1)))
        n = len(mono) // step * step
        self._rest = mono[n:]
        pcm = (np.clip(mono[:n].reshape(-1, step).mean(axis=1), -1.0, 1.0) * 32767).astype(np.int16)
        with self._lock:
            self._put(pcm)

    def _put(self, pcm):
        if len(pcm) >= self.size:
            pcm = pcm[-self.size:]
        first = min(len(pcm), self.size - self._pos)
        self._data[self._pos:self._pos + first] = pcm[:first]
        self._data[:len(pcm) - first] = pcm[first:]
        self._pos = (self._pos + len(pcm)) % self.size
        self.filled = min(self.size, self.filled + len(pcm))

    def last(self, seconds: float = 0):
        """Copie des `seconds` dernières secondes (0 : tout), du plus ancien au plus récent."""
        with self._lock:
            n = self.filled if not seconds else min(self.filled, int(seconds * WINDOW_RATE))
            start = (self._pos - n) % self.size
            if start + n <= self.size:
                return self._data[start:start + n].copy()
            return np.concatenate((self._data[start:], self._data[:self._pos]))

    def resize(self, minutes: int):
        """Autre durée : le plus récent est gardé (ce qui dépasse la nouvelle durée disparaît)."""
        with self._lock:
            n = self.filled
            start = (self._pos - n) % self.size
            keep = (self._data[start:start + n].copy() if start + n <= self.size
                    else np.concatenate((self._data[start:], self._data[:self._pos])))
            self.size = int(minutes * 60 * WINDOW_RATE)
            self._data = np.zeros(self.size, np.int16)
            self._pos = self.filled = 0
            self._put(keep)


class Session(threading.Thread):
    """Un enregistrement : lit la sortie (et le micro), ou le micro seul, mixe,
    écrit le WAV — ou (live) donne le son à la transcription en direct ; (ring)
    seulement les dernières minutes, en mémoire (avec le texte en direct)."""

    def __init__(self, service, path: Path | None, source: str, device_id: str, mic_id: str, live=None,
                 ring: RingBuffer | None = None):
        super().__init__(daemon=True, name="recorder")
        self._service = service
        self.path = path                  # WAV, ou texte de la transcription en direct
        self.source = source
        self.device_id = device_id
        self.device_name = ""
        self.mic = source == "both"       # micro mêlé au son du PC
        self.mic_id = mic_id
        self.mic_name = ""
        self.live = live                  # transcriber.Live : pas de fichier audio
        self.ring = ring                  # dernières minutes en mémoire : fichier écrit à l'arrêt
        self.window = round(ring.size / WINDOW_RATE / 60) if ring else 0     # leur durée (minutes)
        self.saved: Path | None = None    # fichier des dernières minutes, une fois écrit
        self.frames = 0
        self.paused = False
        self.error = ""
        self.ready = threading.Event()
        self._stop = threading.Event()
        self._out = self._silence = self._mic = None
        self._mic_buf = None
        self._mic_primed = False
        self._writer: WavWriter | None = None
        self._rest = np.zeros(0, np.float32)    # 48 → 16 kHz : échantillons pas encore regroupés

    @property
    def seconds(self) -> float:
        return self.frames / wasapi.RATE

    def stop(self):
        self._stop.set()

    # ── Flux ───────────────────────────────────
    def _open_output(self):
        """Flux principal : la sortie (loopback), ou le micro en « micro seul »."""
        if self.source == "mic":
            device, _id, self.device_name = wasapi.get_device(wasapi.E_CAPTURE, self.mic_id)
            self._out = wasapi.CaptureStream(device, loopback=False)
            return
        device, _id, self.device_name = wasapi.get_device(wasapi.E_RENDER, self.device_id)
        self._silence = wasapi.SilenceStream(device)
        self._out = wasapi.CaptureStream(device, loopback=True)

    def _close_output(self):
        for stream in (self._out, self._silence):
            if stream:
                stream.close()
        self._out = self._silence = None

    def _open_mic(self):
        try:
            device, _id, self.mic_name = wasapi.get_device(wasapi.E_CAPTURE, self.mic_id)
            self._mic = wasapi.CaptureStream(device, loopback=False)
            self._mic_buf = np.zeros(0, np.float32)
            self._mic_primed = False
        except comtypes.COMError as e:
            self._mic = None
            self.mic = False
            self._service.toast(f"Micro indisponible ({e.text or e.hresult}) : enregistrement sans le micro.")

    def _drop_mic(self, reason: str):
        if self._mic:
            self._mic.close()
        self._mic = None
        self.mic = False
        self._service.toast(f"Micro {reason} : l'enregistrement continue sans lui.")
        self._service.emit_state()

    # ── Boucle ─────────────────────────────────
    def run(self):
        with wasapi.com_thread():
            try:
                if not self.live and not self.ring:
                    self._writer = WavWriter(self.path)
                self._open_output()
                if self.mic:
                    self._open_mic()
            except Exception as e:
                self.error = getattr(e, "text", None) or str(e)
                self._close_output()
                if self._writer:
                    self._writer.close()
                    self.path.unlink(missing_ok=True)
                self.ready.set()
                return
            self.ready.set()
            try:
                self._loop()
            except Exception as e:
                logger.log(f"Enregistreur : arrêt sur erreur ({e})")
                self.error = str(e)
            finally:
                self._close_output()
                if self._mic:
                    self._mic.close()
                if self._writer:
                    self._writer.close()
        self._service.session_ended(self)

    def _loop(self):
        last_level = last_header = time.monotonic()
        peaks = [0.0, 0.0]
        lost = False
        while not self._stop.wait(POLL):
            if self.live and self.live.done.is_set():
                break           # transcription en échec : plus rien n'est transcrit ni enregistré
            now = time.monotonic()
            if lost:
                # Sortie débranchée ou changée : on reprend dès qu'une sortie répond
                if now - lost < RETRY_EVERY:
                    continue
                try:
                    self._open_output()
                    lost = False
                    logger.log(f"Enregistreur : capture reprise sur « {self.device_name} ».")
                    self._service.emit_state()
                except comtypes.COMError:
                    self._close_output()
                    lost = now
                    continue
            try:
                if self._silence:
                    self._silence.feed()
                data = self._out.read()
            except comtypes.COMError as e:
                if not wasapi.is_invalidated(e):
                    raise
                logger.warning(f"Enregistreur : « {self.device_name} » perdu, nouvel essai…")
                self._close_output()
                lost = now
                continue
            mic = self._read_mic()
            if data:
                out = np.frombuffer(data, np.float32)
                mixed = out
                if mic is not None:
                    m = self._take_mic(len(out))
                    peaks[1] = max(peaks[1], float(np.abs(m).max()) if len(m) else 0.0)
                    mixed = out + m
                if not self.paused:
                    peaks[0] = max(peaks[0], float(np.abs(out).max()))
                    if self._writer:
                        pcm = (np.clip(mixed, -1.0, 1.0) * 32767).astype("<i2")
                        self._writer.write(pcm.tobytes())
                    if self.live:
                        self.live.feed(self._speech(mixed))
                    if self.ring:
                        self.ring.write(mixed)
                    self.frames += len(out) // wasapi.CHANNELS
            if self._writer and now - last_header >= HEADER_EVERY:
                self._writer.update_header()
                last_header = now
            if now - last_level >= LEVEL_EVERY:
                if self.paused:
                    peaks = [0.0, 0.0]
                if self.source == "mic":          # flux principal = micro : sa jauge seule
                    self._service.emit_level(self.seconds, None, peaks[0])
                else:
                    self._service.emit_level(self.seconds, peaks[0], peaks[1] if self._mic else None)
                peaks = [0.0, 0.0]
                last_level = now

    def _speech(self, samples):
        """Stéréo 48 kHz → mono 16 kHz (moyenne de 3 échantillons), le format de Whisper."""
        mono = np.concatenate((self._rest, samples.reshape(-1, wasapi.CHANNELS).mean(axis=1)))
        n = len(mono) // 3 * 3
        self._rest = mono[n:]
        return mono[:n].reshape(-1, 3).mean(axis=1).astype(np.float32)

    def _read_mic(self):
        if not self._mic:
            return None
        try:
            data = self._mic.read()
        except comtypes.COMError as e:
            if not wasapi.is_invalidated(e):
                raise
            self._drop_mic("débranché")
            return None
        if data:
            self._mic_buf = np.concatenate((self._mic_buf, np.frombuffer(data, np.float32)))
        return self._mic_buf

    def _take_mic(self, count: int):
        """Échantillons du micro à ajouter à ceux de la sortie. Les deux
        périphériques n'ont pas tout à fait la même horloge : une petite avance
        est gardée, l'excédent jeté, et un manque comblé par du silence."""
        buf = self._mic_buf
        prime = int(MIC_PRIME * wasapi.RATE) * wasapi.CHANNELS
        if not self._mic_primed:
            if len(buf) < prime + count:
                return np.zeros(count, np.float32)
            self._mic_primed = True
        if len(buf) < count:
            self._mic_primed = False
            return np.zeros(count, np.float32)
        taken, buf = buf[:count], buf[count:]
        limit = int(MIC_MAX * wasapi.RATE) * wasapi.CHANNELS
        if len(buf) > limit:
            buf = buf[-prime:]
        self._mic_buf = buf
        return taken


class RecorderService:
    def __init__(self, bridge, is_visible):
        self._bridge = bridge
        self._is_visible = is_visible
        self._lock = threading.Lock()
        self._session: Session | None = None
        self._converting: set[str] = set()      # noms des WAV en cours de conversion
        self._live_names: set[str] = set()      # textes en cours de transcription en direct
        self._live_view: dict | None = None     # dernière transcription en direct (affichée)
        self._live_lock = threading.Lock()
        self._shutting_down = False
        self._served: Path | None = None
        self.playback_host = ""                 # hôte virtuel WebView2 du dossier (app.py)
        self.transcriber = Transcriber()
        self.on_state = None                    # changement d'état (icône du tray, main.py)

    @property
    def available(self) -> bool:
        return not MISSING

    @property
    def recording(self) -> bool:
        """Enregistrement en cours (ou en train de démarrer)."""
        return self._session is not None

    @property
    def paused(self) -> bool:
        return bool(self._session and self._session.paused)

    def folder(self) -> Path:
        path = Path(settings.get("audio_dir") or default_folder())
        path.mkdir(parents=True, exist_ok=True)
        return path

    def toast(self, text: str, kind: str = "info"):
        self._bridge.emit("toast", {"text": text, "kind": kind})

    # ── État envoyé à l'interface ──────────────
    def snapshot(self) -> dict:
        try:
            folder = str(self.folder())
        except OSError:
            folder = str(settings.get("audio_dir") or default_folder())
        return {
            "available": self.available,
            "reason":    MISSING,
            "folder":    folder,
            "format":    settings.get("audio_format"),
            "source":    self.source(),
            "device":    settings.get("audio_device"),
            "mic_device": settings.get("audio_mic_device"),
            "live":      bool(settings.get("audio_live")),
            "live_view": self._live_view,
            "session":   self._session_state(),
            "window":    bool(settings.get("audio_window")),
            "window_minutes": self.window_minutes(),
            "window_choices": WINDOW_MINUTES,
            "files":     self.files(),
            "transcribe": {
                "available": self.transcriber.available,
                "reason":    STT_MISSING,
                "model":     settings.get("transcribe_model"),
                "language":  settings.get("transcribe_language"),
                "auto":      bool(settings.get("audio_transcribe")),
                "models":    [{"id": k, "label": label, "size": size} for k, (label, size) in MODELS.items()],
                "languages": [{"id": k, "label": label} for k, label in LANGUAGES.items()],
            },
        }

    @staticmethod
    def source() -> str:
        """Source choisie (réglage d'avant : micro mêlé ou non au son du PC)."""
        source = settings.get("audio_source")
        return source if source in SOURCES else "both" if settings.get("audio_mic") else "output"

    def _session_state(self) -> dict | None:
        s = self._session
        if not s or not s.ready.is_set() or s.error:
            return None
        return {"name": s.path.name, "seconds": s.seconds, "paused": s.paused, "source": s.source,
                "device": s.device_name, "mic": s.mic_name if s.mic else "", "live": bool(s.live),
                "window": s.window}

    def emit_state(self):
        self._bridge.emit("rec:state", {"session": self._session_state()})
        if self.on_state:
            s = self._session
            self.on_state(s is not None, bool(s and s.paused))

    def emit_files(self):
        self._bridge.emit("rec:files", {"files": self.files()})

    def emit_level(self, seconds: float, out: float, mic: float | None):
        if self._is_visible():
            self._bridge.emit("rec:level", {"seconds": seconds, "out": out, "mic": mic})

    # ── Périphériques ──────────────────────────
    def devices(self) -> dict:
        if MISSING:
            return {"outputs": [], "mics": [], "mic": ""}
        with wasapi.com_thread():
            try:
                outputs = wasapi.list_devices(wasapi.E_RENDER)
            except Exception as e:
                logger.log(f"Enregistreur : liste des sorties audio impossible ({e})")
                outputs = []
            try:
                mics = wasapi.list_devices(wasapi.E_CAPTURE)
            except Exception:
                mics = []
        mic = next((d["name"] for d in mics if d["default"]), "")
        return {"outputs": outputs, "mics": mics, "mic": mic}

    def next_live(self) -> bool:
        """Prochain enregistrement lancé hors de l'Enregistreur (tray) : texte en direct ?"""
        return bool(settings.get("audio_live")) and self.transcriber.available

    def describe(self) -> str:
        """Source de l'enregistrement en cours, ou du prochain avec les derniers
        réglages (menu du tray)."""
        s = self._session
        return SOURCE_LABELS[s.source if s else self.source()]

    # ── Enregistrement ─────────────────────────
    def start(self, source: str = "output", device_id: str = "", mic_id: str = "", live: bool = False,
              window: bool = False) -> dict:
        """source : output (son du PC), both (+ micro), mic (micro seul) ; live : texte
        en direct au lieu d'un fichier audio ; window : seulement les dernières minutes
        (son en mémoire, texte en direct si la transcription est installée)."""
        if MISSING:
            return {"error": MISSING}
        if window:
            live = not STT_MISSING
        elif live and STT_MISSING:
            return {"error": STT_MISSING}
        source = source if source in SOURCES else "output"
        with self._lock:
            if self._session:
                return {"error": "Un enregistrement est déjà en cours."}
            try:
                path = self._new_path(live and not window)
            except OSError as e:
                return {"error": f"Dossier inaccessible ({e.strerror or e})"}
            minutes = self.window_minutes() if window else 0
            session = Session(self, path, source, device_id or "", mic_id or "",
                              ring=RingBuffer(minutes) if window else None)
            if live:
                self._live_names.add(path.name)
                session.live = self.transcriber.live(settings.get("transcribe_model"), settings.get("transcribe_language"),
                                                     lambda transcript: self._on_live(session, transcript),
                                                     window=minutes * 60)
            self._session = session
        session.start()
        if not session.ready.wait(10) or session.error:
            with self._lock:
                self._session = None
                self._live_names.discard(path.name)
            if session.live:
                session.live.cancel()
                self._live_view = None
                self._bridge.emit("rec:live", None)
            error = session.error or "le périphérique audio ne répond pas"
            logger.log(f"Enregistreur : démarrage impossible ({error})")
            return {"error": f"Enregistrement impossible : {error}"}
        settings.set("audio_source", source)
        settings.set("audio_device", device_id or "")
        settings.set("audio_mic_device", mic_id or "")
        settings.set("audio_window", bool(window))
        if not window:
            settings.set("audio_live", bool(live))
        mic_info = f" + micro « {session.mic_name} »" if session.mic else ""
        what = (f"{session.window} dernières minutes" if window else "texte en direct" if live else "audio")
        logger.log(f"Enregistreur : début ({session.device_name}{mic_info}, {what}) → {path.name}")
        self.emit_state()
        return {"ok": True, "session": self._session_state()}

    def pause(self, paused: bool):
        s = self._session
        if s:
            s.paused = bool(paused)
            self.emit_state()

    def stop(self) -> bool:
        s = self._session
        if not s:
            return False
        s.stop()
        s.join(10)
        return True

    def session_ended(self, session: Session):
        """Appelé par le thread de l'enregistrement une fois le WAV fermé."""
        with self._lock:
            if self._session is session:
                self._session = None
        self.emit_state()
        if session.error:
            self.toast(f"Enregistrement interrompu : {session.error}", "error")
        if session.ring:
            # Dernières minutes : le son gardé devient un fichier (mémoire libérée) ;
            # le texte, une fois la transcription finie, est écrit à côté (_on_live)
            ring, session.ring = session.ring, None
            session.saved = self._save_ring(ring) if session.frames else None
            if session.saved:
                self._finish(session.saved, transcribe=not session.live)
            else:
                self.emit_files()
            if not session.live:
                return
        if session.live:
            # Le son déjà reçu est transcrit jusqu'au bout (à la fermeture de
            # l'application : le texte obtenu jusque-là est gardé)
            if self._shutting_down:
                session.live.cancel()
            else:
                session.live.finish()
            target = (session.saved or session.path).name
            logger.log(f"Enregistreur : fin, {_duration(session.seconds)} de son transcrit → {target}")
            self._on_live(session, session.live)
            return
        if not session.path.exists():
            self.emit_files()
            return
        if session.frames == 0:
            session.path.unlink(missing_ok=True)
            self.emit_files()
            return
        logger.log(f"Enregistreur : fin, {_duration(session.seconds)} → {session.path.name}")
        self._finish(session.path)

    def _finish(self, wav: Path, transcribe: bool = True):
        """WAV terminé : converti au format choisi, puis transcrit si demandé
        (transcribe : faux quand le texte vient de la transcription en direct)."""
        fmt = settings.get("audio_format")
        if fmt in ("mp3", "m4a") and not self._shutting_down:
            self._convert(wav, fmt, transcribe)
        else:
            self.emit_files()
            if transcribe:
                self._auto_transcribe(wav)

    def shutdown(self):
        """Fermeture de l'application : l'enregistrement en cours est gardé en WAV
        (dernières minutes : ce qui est en mémoire)."""
        self._shutting_down = True
        self.stop()

    # ── Dernières minutes ──────────────────────
    @staticmethod
    def window_minutes() -> int:
        minutes = settings.get("audio_window_minutes")
        return minutes if minutes in WINDOW_MINUTES else WINDOW_DEFAULT

    def next_window(self) -> bool:
        """Prochain enregistrement lancé hors de l'Enregistreur (tray) : seulement les dernières minutes ?"""
        return bool(settings.get("audio_window"))

    def window_resize(self, minutes: int):
        """Nouvelle durée (réglage audio_window_minutes) appliquée à l'enregistrement
        en cours : ce qui dépasse disparaît tout de suite."""
        s = self._session
        ring = s.ring if s else None
        if ring:
            ring.resize(minutes)
            s.window = minutes
            if s.live:
                s.live.window = minutes * 60
            self.emit_state()

    def _save_ring(self, ring: RingBuffer) -> Path | None:
        """Le son gardé en mémoire (les dernières minutes) écrit dans un WAV,
        nommé d'après l'heure de son début."""
        pcm = ring.last()
        if len(pcm) < WINDOW_RATE // 2:
            return None
        seconds = len(pcm) / WINDOW_RATE
        try:
            path = self._new_path(when=datetime.now() - timedelta(seconds=seconds))
            writer = WavWriter(path, WINDOW_RATE, 1)
            writer.write(pcm.astype("<i2").tobytes())
            writer.close()
        except OSError as e:
            logger.log(f"Enregistreur : dernières minutes non enregistrées ({e})")
            self.toast(f"Dernières minutes non enregistrées : {e.strerror or e}", "error")
            return None
        logger.log(f"Enregistreur : {_duration(seconds)} gardées (dernières minutes) → {path.name}")
        return path

    # ── Transcription en direct ────────────────
    def _on_live(self, session: Session, live):
        """Avancement de la transcription en direct : texte écrit au fur et à mesure
        (rien n'est perdu si l'application s'arrête), affiché par la page.
        Dernières minutes : écrit seulement à la fin, à côté du son gardé."""
        key = session.path.name
        path = session.saved.with_suffix(".txt") if session.window and session.saved else session.path
        with self._live_lock:
            writable = not session.window or (live.done.is_set() and session.saved is not None)
            if writable and live.text and live.text != getattr(session, "written", ""):
                try:
                    path.write_text(live.text + "\n", encoding="utf-8")
                    session.written = live.text
                except OSError as e:
                    if not getattr(session, "write_failed", False):
                        session.write_failed = True
                        logger.log(f"Enregistreur : texte non enregistré ({e})")
                        self.toast(f"Texte non enregistré : {e.strerror or e}", "error")
            view = {"name": path.name, "title": path.stem, "state": live.state, "text": live.text,
                    "pending": round(live.pending, 1), "error": live.error,
                    "recording": self._session is session, "saved": path.exists(),
                    "window": session.window}
            finished = live.done.is_set() and key in self._live_names
            if finished:
                with self._lock:
                    self._live_names.discard(key)
            self._live_view = view
        self._bridge.emit("rec:live", view)
        if finished:
            self._live_finished(session, live, path)

    def _live_finished(self, session: Session, live, path: Path):
        if self._shutting_down:
            return
        if live.state == "error":
            self.toast(f"Transcription en direct interrompue : {live.error}", "error")
        elif not live.text.strip() and live.state == "done":
            self.toast("Aucune parole reconnue : pas de texte enregistré.", "info")
        elif path.exists():
            self.toast(f"Texte enregistré : {path.name}", "success")
        self.emit_files()

    def close_live(self):
        """La page ferme le panneau de la dernière transcription en direct."""
        if self._live_view and not self._live_view.get("recording") and self._live_view.get("state") not in ("run", "load", "download"):
            self._live_view = None

    def _convert(self, wav: Path, fmt: str, transcribe: bool = True):
        with self._lock:
            self._converting.add(wav.name)
        self.emit_files()

        def run():
            target = _unique(wav.with_suffix(f".{fmt}"))
            error = transcode(wav, target)
            if error:
                target.unlink(missing_ok=True)
                logger.log(f"Enregistreur : conversion en {fmt.upper()} impossible ({error}), WAV gardé.")
                self.toast(f"Conversion en {fmt.upper()} impossible : l'enregistrement reste en WAV.", "error")
            else:
                try:
                    wav.unlink()
                except OSError:
                    pass
                self.toast(f"Enregistré : {target.name}", "success")
            with self._lock:
                self._converting.discard(wav.name)
            self.emit_files()
            if transcribe:
                self._auto_transcribe(wav if error else target)

        threading.Thread(target=run, daemon=True, name="recorder-convert").start()

    def _new_path(self, live: bool = False, when: datetime | None = None) -> Path:
        stamp = (when or datetime.now()).strftime("%Y-%m-%d %Hh%M")
        folder = self.folder()
        # Ni un audio ni un texte au même nom : un texte seul passerait pour sa transcription
        if live:
            return _unique(folder / f"Transcription {stamp}.txt", also=FORMATS)
        return _unique(folder / f"Enregistrement {stamp}.wav", also=FORMATS + ("txt",))

    # ── Fichiers ───────────────────────────────
    def files(self) -> list[dict]:
        try:
            folder = self.folder()
            entries = list(os.scandir(folder))
        except OSError:
            return []
        current = self._session.path.name if self._session else None
        with self._lock:
            converting = set(self._converting)
            writing = set(self._live_names)
        # Fichier en cours d'écriture par une conversion : masqué jusqu'à la fin
        pending = {Path(n).stem.lower() for n in converting}
        texts = {Path(e.name).stem.lower() for e in entries if e.name.lower().endswith(".txt")}
        audios = {Path(e.name).stem.lower() for e in entries if os.path.splitext(e.name)[1].lower() in AUDIO_EXTS}
        files = []
        for entry in entries:
            ext = os.path.splitext(entry.name)[1].lower()
            # Texte seul (transcription en direct), une fois fini
            if ext == ".txt" and entry.is_file() and Path(entry.name).stem.lower() not in audios \
                    and entry.name not in writing:
                try:
                    st = entry.stat()
                except OSError:
                    continue
                files.append({"name": entry.name, "title": Path(entry.name).stem, "format": "TXT", "text": True,
                              "size": st.st_size, "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                              "duration": None, "converting": False, "transcript": True, "transcribing": None,
                              "url": None})
                continue
            if ext not in AUDIO_EXTS or not entry.is_file() or entry.name == current:
                continue
            if ext != ".wav" and Path(entry.name).stem.lower() in pending:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            job = self.transcriber.job(entry.path)
            files.append({
                "name":         entry.name,
                "title":        Path(entry.name).stem,
                "format":       ext[1:].upper(),
                "size":         st.st_size,
                "mtime":        datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                "duration":     _wav_seconds(entry.path) if ext == ".wav" else None,
                "converting":   entry.name in converting,
                "transcript":   Path(entry.name).stem.lower() in texts,
                "transcribing": _job_state(job),
                "url":          self._url(entry.name, st.st_mtime_ns),
            })
        files.sort(key=lambda f: f["mtime"], reverse=True)
        return files

    def _url(self, name: str, version: int) -> str | None:
        if not self.playback_host:
            return None
        return f"https://{self.playback_host}/{quote(name)}?v={version}"

    def _file(self, name: str) -> Path | None:
        """Fichier audio (ou texte seul) du dossier (jamais en dehors), None s'il n'existe pas."""
        if not isinstance(name, str) or not name or os.path.basename(name) != name:
            return None
        path = self.folder() / name
        return path if path.suffix.lower() in AUDIO_EXTS | {".txt"} and path.is_file() else None

    def _busy(self, name: str) -> bool:
        if self.transcriber.job(str(self.folder() / name)):
            return True
        with self._lock:
            return (name in self._converting or name in self._live_names
                    or (self._session is not None and self._session.path.name == name))

    def rename(self, name: str, title: str) -> dict:
        path = self._file(name)
        if not path:
            return {"error": "Ce fichier n'existe plus."}
        if self._busy(name):
            return {"error": "Fichier en cours d'utilisation."}
        title = (title or "").strip().rstrip(".")
        if not title or INVALID_NAME.search(title):
            return {"error": 'Nom invalide (caractères interdits : \\ / : * ? " < > |).'}
        target = path.with_name(title + path.suffix)
        if target.name == path.name:
            return {"ok": True}
        if target.exists() and target.name.lower() != path.name.lower():
            return {"error": "Un fichier porte déjà ce nom."}
        # Texte seul : pas au nom d'un enregistrement (il passerait pour sa transcription)
        if path.suffix.lower() == ".txt" and any(target.with_suffix(ext).exists() for ext in AUDIO_EXTS):
            return {"error": "Un enregistrement porte déjà ce nom."}
        try:
            path.rename(target)
        except OSError as e:
            return {"error": f"Renommage impossible ({e.strerror or e})"}
        # La transcription et le compte rendu suivent leur enregistrement
        for old, new in ((path.with_suffix(".txt"), target.with_suffix(".txt")),
                         (minutes_path(path), minutes_path(target))):
            if path.suffix.lower() == ".txt" and old.suffix == ".txt":
                continue                # texte seul : c'est lui qui vient d'être renommé
            if old.is_file() and (not new.exists() or new.name.lower() == old.name.lower()):
                try:
                    old.rename(new)
                except OSError:
                    pass
        self.emit_files()
        return {"ok": True, "name": target.name}

    def delete(self, name: str) -> bool:
        path = self._file(name)
        if not path or self._busy(name):
            return False
        ok = recycle(str(path))
        if ok:
            logger.log(f"Enregistreur : {name} envoyé à la corbeille.")
            for other in (path.with_suffix(".txt"), minutes_path(path)):
                if other != path and other.is_file():
                    recycle(str(other))
        self.emit_files()
        return ok

    # ── Transcription ──────────────────────────
    def transcribe(self, name: str) -> dict:
        """Met l'enregistrement en file de transcription (modèle et langue des réglages)."""
        if STT_MISSING:
            return {"error": STT_MISSING}
        path = self._file(name)
        if not path:
            return {"error": "Ce fichier n'existe plus."}
        if path.suffix.lower() == ".txt":
            return {"error": "C'est déjà du texte."}
        with self._lock:
            if name in self._converting:
                return {"error": "Conversion en cours : la transcription pourra suivre."}
        job = self.transcriber.submit(str(path), settings.get("transcribe_model"),
                                      settings.get("transcribe_language"),
                                      self._on_transcribe_progress, self._on_transcribed)
        if job is None:
            return {"error": "Transcription déjà en cours."}
        self._on_transcribe_progress(job)
        return {"ok": True}

    def cancel_transcription(self, name: str) -> bool:
        return self.transcriber.cancel(str(self.folder() / name))

    def _auto_transcribe(self, path: Path):
        if settings.get("audio_transcribe") and not STT_MISSING and path.exists() and not self._shutting_down:
            self.transcribe(path.name)

    def _on_transcribe_progress(self, job):
        self._bridge.emit("rec:transcribe", {"name": os.path.basename(job.path), **_job_state(job)})

    def _on_transcribed(self, job, text: str | None, error: str):
        path = Path(job.path)
        if text is not None:
            if not text.strip():
                text = "(aucune parole reconnue)"
            try:
                path.with_suffix(".txt").write_text(text + "\n", encoding="utf-8")
                self._bridge.emit("rec:transcribed", {"name": path.name, "title": path.stem})
            except OSError as e:
                self.toast(f"Transcription non enregistrée : {e.strerror or e}", "error")
        elif error and error != "cancelled":
            self.toast(f"Transcription impossible : {error}", "error")
        self.emit_files()

    def transcript(self, name: str) -> dict | None:
        """Texte de la transcription (et chemin du fichier texte)."""
        path = self._file(name)
        text = path.with_suffix(".txt") if path else None
        if not text or not text.is_file():
            return None
        try:
            return {"text": text.read_text(encoding="utf-8-sig", errors="replace").strip(), "path": str(text)}
        except OSError:
            return None

    def open_transcript(self, name: str) -> bool:
        info = self.transcript(name)
        if info:
            os.startfile(info["path"])
        return bool(info)

    def reveal(self, name: str):
        path = self._file(name)
        reveal_in_explorer(str(path or self.folder()))

    def copy_file(self, name: str) -> bool:
        path = self._file(name)
        return bool(path) and set_clipboard_files([str(path)])

    def set_folder(self, path: str) -> str | None:
        if not path or not os.path.isdir(path):
            return None
        settings.set("audio_dir", "" if Path(path) == default_folder() else str(Path(path)))
        folder = str(self.folder())
        # Page servie par la jonction : elle suit le nouveau dossier. Sinon
        # (dossier servi directement), la lecture attend le prochain démarrage.
        if self.playback_host and not (self._served == LINK and self._link()):
            self.playback_host = ""
        self.emit_files()
        return folder

    def served_folder(self) -> Path:
        """Dossier à servir à la page (une seule fois, au démarrage) : la jonction,
        ou le dossier lui-même si elle est impossible (lecteur réseau…)."""
        self._served = LINK if self._link() else self.folder()
        return self._served

    def _link(self) -> bool:
        """(Ré)oriente la jonction vers le dossier des enregistrements."""
        return link_folder(LINK, self.folder())


def link_folder(link: Path, folder: Path) -> bool:
    """(Ré)oriente la jonction `link` vers `folder` (lecture dans la page par un
    hôte virtuel WebView2 fixe, voir l'en-tête). Faux si c'est impossible."""
    try:
        if _is_junction(link):
            os.rmdir(link)          # retire le lien seul, jamais le contenu
        elif link.exists():
            return False            # vrai dossier à ce nom : on n'y touche pas
        import _winapi
        _winapi.CreateJunction(str(folder), str(link))
        return True
    except OSError as e:
        logger.log(f"Jonction vers « {folder} » impossible ({e})")
        return False


def _job_state(job) -> dict | None:
    """Transcription en attente ou en cours, pour l'interface."""
    return {"state": job.state, "progress": round(job.progress, 3)} if job else None


def _is_junction(path: Path) -> bool:
    try:
        return os.lstat(path).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    except OSError:
        return False


def _unique(path: Path, also=()) -> Path:
    """Chemin libre : « nom (2).ext », « nom (3).ext »… (aussi libre sous les extensions `also`)."""
    def taken(p: Path) -> bool:
        return p.exists() or any(p.with_suffix(f".{ext}").exists() for ext in also)

    candidate, n = path, 2
    while taken(candidate):
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
        n += 1
    return candidate


def _wav_seconds(path: str) -> float | None:
    """Durée d'un WAV d'après son en-tête (les autres formats : lue par l'interface)."""
    try:
        with wave.open(path, "rb") as f:
            return f.getnframes() / f.getframerate()
    except Exception:
        return None


def _duration(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"
