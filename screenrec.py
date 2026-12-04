"""
screenrec.py – Enregistreur, onglet Vidéo : capture de l'écran ou d'une
fenêtre en vidéo MP4 (H.264), avec le son du PC et/ou le micro en option.

Capture :
  · écran : « Desktop Duplication » (filtre ddagrab du ffmpeg de PyAV, le GPU
    copie l'image : ~30 i/s même en 4K, là où BitBlt plafonne à ~14) ;
  · fenêtre : PrintWindow (PW_RENDERFULLCONTENT), comme les miniatures de
    winutil.py — suit la fenêtre si elle bouge, même cachée par d'autres ;
    une fenêtre qui refuse (lancée en administrateur) est prise à l'écran.

Deux threads : la capture date chaque image (horloge murale, pauses retirées)
et la passe à l'encodage (réduction à la taille choisie, H.264 libx264) par une
file courte — si l'encodage prend du retard, des images sont sautées, la durée
reste juste. La vidéo est écrite au fil de l'eau en MP4 fragmenté (lisible même
après un arrêt brutal) ; le son est enregistré à part par recorder.Session (WAV
temporaire), puis les deux sont réunis à l'arrêt dans le MP4 final (vidéo
recopiée telle quelle, son encodé en AAC).

Pendant la capture d'un écran, les fenêtres de Boostache peuvent en être
exclues (SetWindowDisplayAffinity, Windows 10 2004+) : on peut arrêter
l'enregistrement depuis Boostache sans qu'il apparaisse dans la vidéo.
"""

import ctypes
import heapq
import io
import os
import queue
import threading
import time
from ctypes import wintypes
from datetime import datetime
from fractions import Fraction
from pathlib import Path
from urllib.parse import quote

from clipboard_listener import set_clipboard_files
from engine import logger
from storage import CACHE_DIR, DATA_DIR, settings
from winutil import WNDENUMPROC, recycle, reveal_in_explorer

import recorder
from recorder import INVALID_NAME, SOURCE_LABELS, _duration, _unique, link_folder

try:
    import av
    import numpy as np
    MISSING = "" if "ddagrab" in av.filter.filters_available else "capture d'écran absente de PyAV (filtre ddagrab)"
except ImportError as e:
    MISSING = f"librairie '{e.name}' absente (pip install {e.name})"

VIDEO_EXTS = {".mp4"}
TARGETS = ("screen", "window")
AUDIO_CHOICES = ("none", "output", "both", "mic")       # sans son, son du PC, PC + micro, micro seul
FPS_CHOICES = (15, 30, 60)
FPS_DEFAULT = 30
SIZE_CHOICES = (720, 1080, 1440, 0)                      # hauteur maximale (0 : taille réelle)
SIZE_DEFAULT = 1080
QUEUE_FRAMES = 3                # images en attente d'encodage (au-delà : sautées)
TIME_BASE = Fraction(1, 1000)   # horodatage des images : millisecondes
STATE_EVERY = 0.25              # temps écoulé envoyé à l'interface
REOPEN_FOR = 15.0               # écran perdu (UAC, changement de résolution…) : nouveaux essais
AUDIO_RATE = 48000
AUDIO_BITRATE = 160_000
THUMB_SIZE = (320, 180)
LINK = DATA_DIR / "videos"      # jonction vers le dossier des vidéos (lecture dans la page)
TEMP_DIR = CACHE_DIR / "video"  # son en cours d'enregistrement

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32")
# Handles 64 bits : chaque fonction déclarée (sinon OverflowError sur les grands handles)
user32.IsWindow.argtypes = user32.IsIconic.argtypes = user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
user32.DrawIconEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.HICON, ctypes.c_int,
                              ctypes.c_int, wintypes.UINT, wintypes.HBRUSH, wintypes.UINT]
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
SRCCOPY, CAPTUREBLT = 0x00CC0020, 0x40000000
WDA_NONE, WDA_EXCLUDEFROMCAPTURE = 0x0, 0x11
CURSOR_SHOWING = 0x1
DI_NORMAL = 0x3


class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("hCursor", wintypes.HANDLE), ("ptScreenPos", wintypes.POINT)]


class ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD), ("yHotspot", wintypes.DWORD),
                ("hbmMask", wintypes.HBITMAP), ("hbmColor", wintypes.HBITMAP)]


user32.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
user32.GetIconInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(ICONINFO)]


def own_windows() -> list[int]:
    """Fenêtres visibles de Boostache (fenêtre principale, panneau épinglé…)."""
    import winutil
    found = []

    def visit(hwnd, _):
        if user32.IsWindowVisible(hwnd) and winutil._own_window(hwnd):
            found.append(int(hwnd))
        return True

    user32.EnumWindows(WNDENUMPROC(visit), 0)
    return found


def default_folder() -> Path:
    try:
        from platformdirs import user_videos_dir
        videos = Path(user_videos_dir())
    except Exception:
        videos = Path.home() / "Videos"
    return videos / "Boostache"


# ─────────────────────────────────────────────
#  Écrans (sorties DXGI, dans l'ordre de ddagrab)
# ─────────────────────────────────────────────
class _DXGI_OUTPUT_DESC(ctypes.Structure):
    _fields_ = [("DeviceName", wintypes.WCHAR * 32), ("DesktopCoordinates", wintypes.RECT),
                ("AttachedToDesktop", wintypes.BOOL), ("Rotation", ctypes.c_int), ("Monitor", wintypes.HMONITOR)]


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


_IID_IDXGIFactory1 = _GUID(0x770aae78, 0xf26f, 0x4dba, (ctypes.c_ubyte * 8)(0xa8, 0x29, 0x25, 0x3c, 0x83, 0xd1, 0xb3, 0x87))


def _vcall(obj, index: int, restype, *args):
    """Appel de la méthode n° `index` de la table virtuelle d'un objet COM."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *[ctypes.c_void_p if isinstance(a, int) else type(a)
                                                           for a in args])
    return proto(vtable[index])(obj, *args)


def _release(obj):
    if obj:
        _vcall(obj, 2, ctypes.c_ulong)


def screens() -> list[dict]:
    """Écrans de la carte graphique principale, numérotés comme ddagrab les capture
    (output_idx) : [{index, name, width, height, left, top, primary}], en pixels physiques."""
    from winutil import _PhysicalPixels
    with _PhysicalPixels():
        found = _dxgi_outputs()
    for n, s in enumerate(found, 1):
        s["name"] = f"Écran {n}"
    return found


def _dxgi_outputs() -> list[dict]:
    found = []
    factory = ctypes.c_void_p()
    try:
        if ctypes.windll.dxgi.CreateDXGIFactory1(ctypes.byref(_IID_IDXGIFactory1), ctypes.byref(factory)):
            return []
    except OSError:
        return []
    adapter = ctypes.c_void_p()
    try:
        if _vcall(factory, 7, ctypes.c_long, ctypes.c_uint(0), ctypes.addressof(adapter)):   # EnumAdapters
            return []
        for i in range(16):
            output = ctypes.c_void_p()
            if _vcall(adapter, 7, ctypes.c_long, ctypes.c_uint(i), ctypes.addressof(output)):  # EnumOutputs
                break
            desc = _DXGI_OUTPUT_DESC()
            try:
                if _vcall(output, 7, ctypes.c_long, ctypes.addressof(desc)) == 0:             # GetDesc
                    r = desc.DesktopCoordinates
                    found.append({"index": i, "device": desc.DeviceName, "width": r.right - r.left,
                                  "height": r.bottom - r.top, "left": r.left, "top": r.top,
                                  "primary": r.left == 0 and r.top == 0})
            finally:
                _release(output)
    finally:
        _release(adapter)
        _release(factory)
    return found


# ─────────────────────────────────────────────
#  Sources d'images
# ─────────────────────────────────────────────
class ScreenSource:
    """Un écran, par Desktop Duplication (ddagrab) : images BGRA à la cadence voulue,
    pointeur de la souris compris si demandé."""

    def __init__(self, index: int, fps: int, cursor: bool):
        self.index, self.fps, self.cursor = index, fps, cursor
        self._container = None
        self._frames = None

    def open(self):
        spec = (f"ddagrab=output_idx={self.index}:framerate={self.fps}:draw_mouse={int(self.cursor)},"
                "hwdownload,format=bgra")
        self._container = av.open(spec, format="lavfi")
        self._frames = self._container.decode(self._container.streams.video[0])

    def read(self):
        """Prochaine image (av.VideoFrame) ; bloque jusqu'à la suivante (≤ 1/fps)."""
        return next(self._frames)

    def close(self):
        if self._container:
            try:
                self._container.close()
            except Exception:
                pass
        self._container = self._frames = None


class WindowSource:
    """Une fenêtre, par PrintWindow : suit la fenêtre où qu'elle soit, même cachée.
    Réduite : la dernière image est répétée ; fermée : read() renvoie None."""

    def __init__(self, hwnd: int, fps: int, cursor: bool):
        import winutil
        self._w = winutil
        self.hwnd, self.fps, self.cursor = hwnd, fps, cursor
        self._canvas = None
        self._size = (0, 0)
        self._last = None
        self._next = 0.0
        self._hotspots: dict[int, tuple[int, int]] = {}
        self._screen_fallback = False

    def open(self):
        if not user32.IsWindow(self.hwnd):
            raise OSError("cette fenêtre a été fermée")
        # Coordonnées physiques dans ce thread, même sur un écran à une autre échelle
        if self._w._set_thread_dpi:
            self._w._set_thread_dpi(self._w.DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
        self._next = time.monotonic()

    def size(self) -> tuple[int, int]:
        rect = self._frame_rect()
        return (rect.right - rect.left, rect.bottom - rect.top) if rect else (0, 0)

    def _frame_rect(self):
        rect = wintypes.RECT()
        if not user32.GetWindowRect(self.hwnd, ctypes.byref(rect)):
            return None
        return self._w._frame(self.hwnd, rect)

    def read(self):
        # Cadence : une image tous les 1/fps (moins si la fenêtre est lente à se dessiner)
        delay = self._next - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        self._next = max(self._next + 1 / self.fps, time.monotonic() - 1 / self.fps)
        if not user32.IsWindow(self.hwnd):
            return None
        if user32.IsIconic(self.hwnd):
            return self._last
        frame = self._grab()
        if frame is not None:
            self._last = frame
        return self._last

    def _grab(self):
        rect = wintypes.RECT()
        if not user32.GetWindowRect(self.hwnd, ctypes.byref(rect)):
            return None
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width <= 8 or height <= 8:
            return None
        if self._size != (width, height):
            self._close_canvas()
            self._canvas = self._w._Canvas(width, height).__enter__()
            self._size = (width, height)
        canvas = self._canvas
        frame = self._w._frame(self.hwnd, rect)
        if not self._screen_fallback:
            if not user32.PrintWindow(self.hwnd, canvas.dc, self._w.PW_RENDERFULLCONTENT):
                self._screen_fallback = True
        if self._screen_fallback:
            # Fenêtre qui refuse PrintWindow (administrateur) : les pixels de l'écran à sa place
            screen = user32.GetDC(None)
            gdi32.BitBlt(canvas.dc, 0, 0, width, height, screen, rect.left, rect.top, SRCCOPY | CAPTUREBLT)
            user32.ReleaseDC(None, screen)
        if self.cursor:
            self._draw_cursor(canvas.dc, rect)
        gdi32.GdiFlush()
        pixels = np.ctypeslib.as_array(ctypes.cast(canvas.bits, ctypes.POINTER(ctypes.c_uint8)), (height, width, 4))
        # Sans les bordures invisibles (mise à l'échelle des applications qui ne gèrent pas le DPI comprise)
        scale = self._w._render_scale(self.hwnd)
        x0, y0 = max(0, round((frame.left - rect.left) * scale)), max(0, round((frame.top - rect.top) * scale))
        x1, y1 = min(width, round((frame.right - rect.left) * scale)), min(height, round((frame.bottom - rect.top) * scale))
        if x1 - x0 > 8 and y1 - y0 > 8:
            pixels = pixels[y0:y1, x0:x1]
        image = np.ascontiguousarray(pixels)
        image[..., 3] = 255
        return av.VideoFrame.from_ndarray(image, format="bgra")

    def _draw_cursor(self, dc, rect):
        info = CURSORINFO(ctypes.sizeof(CURSORINFO))
        if not user32.GetCursorInfo(ctypes.byref(info)) or not info.flags & CURSOR_SHOWING or not info.hCursor:
            return
        x, y = info.ptScreenPos.x - rect.left, info.ptScreenPos.y - rect.top
        if not (-64 < x < rect.right - rect.left and -64 < y < rect.bottom - rect.top):
            return
        handle = int(info.hCursor)
        hotspot = self._hotspots.get(handle)
        if hotspot is None:
            icon = ICONINFO()
            hotspot = (0, 0)
            if user32.GetIconInfo(info.hCursor, ctypes.byref(icon)):
                hotspot = (icon.xHotspot, icon.yHotspot)
                for bitmap in (icon.hbmMask, icon.hbmColor):
                    if bitmap:
                        gdi32.DeleteObject(bitmap)
            self._hotspots[handle] = hotspot
        user32.DrawIconEx(dc, x - hotspot[0], y - hotspot[1], info.hCursor, 0, 0, 0, None, DI_NORMAL)

    def _close_canvas(self):
        if self._canvas:
            self._canvas.__exit__()
            self._canvas = None

    def close(self):
        self._close_canvas()
        self._last = None


def output_size(width: int, height: int, limit: int) -> tuple[int, int]:
    """Taille de la vidéo : réduite à `limit` lignes au plus (0 : taille réelle),
    jamais agrandie, dimensions paires (exigées par H.264 en 4:2:0)."""
    if limit and height > limit:
        width, height = width * limit / height, limit
    return max(2, int(width) // 2 * 2), max(2, int(height) // 2 * 2)


def fit_frame(frame, width: int, height: int):
    """Image à la taille de la vidéo, en YUV 4:2:0 : réduite, et entourée de noir
    si ses proportions diffèrent (fenêtre redimensionnée pendant l'enregistrement)."""
    if frame.width == width and frame.height == height:
        return frame.reformat(format="yuv420p", dst_colorspace="ITU709")
    scale = min(width / frame.width, height / frame.height)
    w, h = max(2, round(frame.width * scale)), max(2, round(frame.height * scale))
    if abs(w - width) <= 2 and abs(h - height) <= 2:
        return frame.reformat(width=width, height=height, format="yuv420p", interpolation="AREA",
                              dst_colorspace="ITU709")
    inner = frame.reformat(width=w, height=h, format="bgra", interpolation="AREA").to_ndarray()
    canvas = np.zeros((height, width, 4), np.uint8)
    canvas[..., 3] = 255
    x, y = (width - w) // 2, (height - h) // 2
    canvas[y:y + h, x:x + w] = inner[:, :w]
    return av.VideoFrame.from_ndarray(canvas, format="bgra").reformat(format="yuv420p", dst_colorspace="ITU709")


# ─────────────────────────────────────────────
#  Un enregistrement
# ─────────────────────────────────────────────
class VideoSession:
    def __init__(self, service, path: Path, target: str, screen: int, hwnd: int, title: str,
                 fps: int, size: int, cursor: bool):
        self._service = service
        self.path = path                  # MP4 écrit pendant l'enregistrement (fragmenté)
        self.target, self.screen, self.hwnd = target, screen, hwnd
        self.title = title                # « Écran 1 », ou le titre de la fenêtre
        self.fps, self.size_limit, self.cursor = fps, size, cursor
        self.width = self.height = 0
        self.audio = None                 # recorder.Session (son), ou None
        self.audio_source = "none"
        self.audio_start = 0.0            # instant (monotonic) où le son commence
        self.video_start = 0.0            # instant de la première image
        self.paused = False
        self.seconds = 0.0
        self.frames = 0
        self.dropped = 0
        self.error = ""
        self.ready = threading.Event()
        self.done = threading.Event()
        self._stop = threading.Event()
        self._queue: queue.Queue = queue.Queue(QUEUE_FRAMES)
        self._source = None
        self._container = None
        self._stream = None
        self._last_pts = -1
        self._capture = threading.Thread(target=self._run_capture, daemon=True, name="video-capture")
        self._encode = threading.Thread(target=self._run_encode, daemon=True, name="video-encode")

    def start(self):
        self._capture.start()

    def stop(self):
        self._stop.set()

    # ── Capture ────────────────────────────────
    def _new_source(self):
        if self.target == "window":
            return WindowSource(self.hwnd, self.fps, self.cursor)
        return ScreenSource(self.screen, self.fps, self.cursor)

    def _run_capture(self):
        try:
            self._source = self._new_source()
            self._source.open()
            first = self._source.read()
            if first is None:
                raise OSError("aucune image")
            self.width, self.height = output_size(first.width, first.height, self.size_limit)
            self._open_output()
        except Exception as e:
            self.error = _error_text(e)
            if self._source:
                self._source.close()
            self.ready.set()
            self.done.set()
            return
        self.ready.set()
        self._encode.start()
        paused_total, paused_at = 0.0, None
        self.video_start = time.monotonic()
        self._push(first, 0.0)
        lost_since = None
        while not self._stop.is_set():
            try:
                frame = self._source.read() if self._source else None
                if frame is None and self.target == "window":
                    self.error = "la fenêtre a été fermée"
                    break
            except Exception as e:
                # Écran perdu (UAC, changement de résolution, jeu en plein écran…) : nouvel essai
                now = time.monotonic()
                if lost_since is None:
                    lost_since = now
                    logger.warning(f"Vidéo : capture interrompue ({_error_text(e)}), nouvel essai…")
                if self._source:
                    self._source.close()
                    self._source = None
                if now - lost_since > REOPEN_FOR:
                    self.error = f"capture impossible ({_error_text(e)})"
                    break
                time.sleep(0.5)
                try:
                    self._source = self._new_source()
                    self._source.open()
                    lost_since = None
                except Exception:
                    self._source = None
                continue
            now = time.monotonic()
            if self.paused:
                if paused_at is None:
                    paused_at = now
                continue
            if paused_at is not None:
                paused_total += now - paused_at
                paused_at = None
            if frame is not None:
                self._push(frame, now - self.video_start - paused_total)
        if self._source:
            self._source.close()
        self._queue.put(None)
        self._encode.join()
        try:
            self._service.session_ended(self)
        finally:
            self.done.set()

    def _push(self, frame, at: float):
        self.seconds = at
        try:
            self._queue.put_nowait((frame, at))
        except queue.Full:
            self.dropped += 1

    # ── Encodage ───────────────────────────────
    def _open_output(self):
        self._container = av.open(str(self.path), "w", format="mp4",
                                  options={"movflags": "frag_keyframe+empty_moov+default_base_moof"})
        stream = self._container.add_stream("libx264", rate=self.fps, options={
            "preset": "veryfast", "crf": "23", "g": str(self.fps * 2),
            "x264-params": "colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
        })
        stream.width, stream.height = self.width, self.height
        stream.pix_fmt = "yuv420p"
        stream.codec_context.time_base = TIME_BASE
        self._stream = stream

    def _run_encode(self):
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    break
                frame, at = item
                pts = int(at * 1000)
                if pts <= self._last_pts:
                    continue
                out = fit_frame(frame, self.width, self.height)
                out.pts, out.time_base = pts, TIME_BASE
                self._last_pts = pts
                for packet in self._stream.encode(out):
                    self._container.mux(packet)
                self.frames += 1
            for packet in self._stream.encode():
                self._container.mux(packet)
        except Exception as e:
            logger.log(f"Vidéo : encodage interrompu ({e})")
            self.error = self.error or f"encodage impossible ({_error_text(e)})"
            self._stop.set()
            while self._queue.get() is not None:        # libère la capture
                pass
        finally:
            try:
                self._container.close()
            except Exception:
                pass


def _error_text(e: Exception) -> str:
    """Message lisible (sans la description du filtre que PyAV ajoute à ses erreurs)."""
    text = getattr(e, "strerror", None) or str(e) or type(e).__name__
    return text.split(": '")[0]


# ─────────────────────────────────────────────
#  Son + vidéo réunis
# ─────────────────────────────────────────────
def merge(video: Path, wav: Path | None, target: Path, audio_offset: float = 0.0):
    """MP4 final : la vidéo recopiée telle quelle (+faststart : lecture immédiate),
    le son du WAV encodé en AAC. audio_offset : secondes de son à sauter au début
    (le son a commencé avant la première image)."""
    with av.open(str(video)) as src, av.open(str(target), "w", format="mp4",
                                             options={"movflags": "+faststart"}) as out:
        vin = src.streams.video[0]
        vout = out.add_stream_from_template(vin)
        streams = [_video_packets(src, vin, vout)]
        wav_in = None
        if wav and wav.exists() and wav.stat().st_size > 44:
            wav_in = av.open(str(wav))
            aout = out.add_stream("aac", rate=AUDIO_RATE, layout="stereo")
            aout.bit_rate = AUDIO_BITRATE
            streams.append(_audio_packets(wav_in, aout, audio_offset))
        try:
            for _, _, packet in heapq.merge(*streams):
                out.mux(packet)
        finally:
            if wav_in:
                wav_in.close()


def _video_packets(src, vin, vout):
    for n, packet in enumerate(src.demux(vin)):
        if packet.dts is None:
            continue
        packet.stream = vout
        yield float(packet.dts * packet.time_base), n, packet


def _audio_packets(wav_in, aout, offset: float):
    """Paquets AAC du WAV, les `offset` premières secondes sautées."""
    ain = wav_in.streams.audio[0]
    resampler = av.AudioResampler(format="fltp", layout="stereo", rate=AUDIO_RATE)
    skip = max(0, int(offset * AUDIO_RATE))
    pts = 0
    n = 0

    def encoded(frame):
        nonlocal n
        for packet in aout.encode(frame):
            n += 1
            if packet.pts is not None:
                yield float(packet.pts * packet.time_base), -n, packet

    for frame in wav_in.decode(ain):
        for out in resampler.resample(frame):
            if skip:
                if out.samples <= skip:
                    skip -= out.samples
                    continue
                arr = out.to_ndarray()[:, skip:]
                skip = 0
                out = av.AudioFrame.from_ndarray(np.ascontiguousarray(arr), format="fltp", layout="stereo")
                out.sample_rate = AUDIO_RATE
            out.pts, out.time_base = pts, Fraction(1, AUDIO_RATE)
            pts += out.samples
            yield from encoded(out)
    for out in resampler.resample(None):
        out.pts, out.time_base = pts, Fraction(1, AUDIO_RATE)
        pts += out.samples
        yield from encoded(out)
    yield from encoded(None)


def probe(path: str) -> dict:
    """Durée et dimensions d'une vidéo (None si illisible)."""
    try:
        with av.open(path) as c:
            v = c.streams.video[0] if c.streams.video else None
            duration = c.duration / 1_000_000 if c.duration else (
                float(v.duration * v.time_base) if v and v.duration else None)
            return {"duration": duration, "width": v.width if v else None, "height": v.height if v else None,
                    "audio": bool(c.streams.audio)}
    except Exception:
        return {"duration": None, "width": None, "height": None, "audio": False}


def thumbnail(path: str) -> bytes | None:
    """Miniature JPEG : une image vers la première seconde (le tout début est souvent noir)."""
    try:
        with av.open(path) as c:
            v = c.streams.video[0]
            v.thread_type = "AUTO"
            at = 1.0
            if c.duration and c.duration / 1_000_000 < 2:
                at = 0
            if at:
                c.seek(int(at * 1_000_000), any_frame=False)
            image = None
            for frame in c.decode(v):
                image = frame.to_image()
                if frame.time is None or frame.time >= at - 0.05:
                    break
        if image is None:
            return None
        image.thumbnail(THUMB_SIZE)
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=80)
        return buf.getvalue()
    except Exception:
        return None


# ─────────────────────────────────────────────
#  Service
# ─────────────────────────────────────────────
class VideoService:
    def __init__(self, bridge, is_visible, hwnds=None):
        self._bridge = bridge
        self._is_visible = is_visible
        self._hwnds = hwnds or own_windows      # fenêtres de Boostache (masquées dans la vidéo)
        self._lock = threading.Lock()
        self._session: VideoSession | None = None
        self._finishing: set[str] = set()       # vidéos en cours de finalisation (son ajouté)
        self._probes: dict[tuple[str, int], dict] = {}
        self._thumbs: dict[tuple[str, int], str | None] = {}
        self._hidden: list[int] = []
        self._shutting_down = False
        self._served: Path | None = None
        self._last_state = 0.0
        self.playback_host = ""                 # hôte virtuel WebView2 du dossier (app.py)
        self.on_state = None                    # changement d'état (icône du tray, main.py)

    @property
    def available(self) -> bool:
        return not MISSING

    @property
    def recording(self) -> bool:
        return self._session is not None

    @property
    def paused(self) -> bool:
        return bool(self._session and self._session.paused)

    def folder(self) -> Path:
        path = Path(settings.get("video_dir") or default_folder())
        path.mkdir(parents=True, exist_ok=True)
        return path

    def toast(self, text: str, kind: str = "info"):
        self._bridge.emit("toast", {"text": text, "kind": kind})

    # ── État ───────────────────────────────────
    def snapshot(self) -> dict:
        try:
            folder = str(self.folder())
        except OSError:
            folder = str(settings.get("video_dir") or default_folder())
        return {
            "available": self.available,
            "reason": MISSING,
            "audio_available": not recorder.MISSING,
            "folder": folder,
            "session": self._session_state(),
            "fps_choices": FPS_CHOICES,
            "size_choices": SIZE_CHOICES,
            "files": self.files(),
        }

    def _session_state(self) -> dict | None:
        s = self._session
        if not s or not s.ready.is_set() or s.error:
            return None
        a = s.audio
        return {"name": s.path.name, "seconds": s.seconds, "paused": s.paused, "target": s.target,
                "title": s.title, "width": s.width, "height": s.height, "fps": s.fps,
                "audio": s.audio_source if a else "none",
                "device": a.device_name if a else "", "mic": a.mic_name if a and a.mic else ""}

    def emit_state(self):
        self._bridge.emit("vid:state", {"session": self._session_state()})
        if self.on_state:
            self.on_state()

    def emit_files(self):
        self._bridge.emit("vid:files", {"files": self.files()})

    # Appelés par recorder.Session (le son de la vidéo)
    def emit_level(self, seconds: float, out: float | None, mic: float | None):
        s = self._session
        if s and self._is_visible():
            self._last_state = time.monotonic()
            self._bridge.emit("vid:level", {"seconds": s.seconds, "out": out, "mic": mic})

    def session_ended(self, session):
        if isinstance(session, VideoSession):
            self._video_ended(session)

    # ── Choix ──────────────────────────────────
    def targets(self) -> dict:
        """Écrans et fenêtres qu'on peut enregistrer."""
        import winutil
        return {"screens": screens(), "windows": winutil.list_windows(details=True, limit=40)}

    @staticmethod
    def settings_audio() -> str:
        value = settings.get("video_audio")
        return value if value in AUDIO_CHOICES else "output"

    def describe(self) -> str:
        """Ce que lancerait le menu du tray (écran choisi, son)."""
        index = settings.get("video_screen") or 0
        name = next((s["name"] for s in screens() if s["index"] == index), "Écran 1")
        audio = self.settings_audio()
        return name + ("" if audio == "none" else f" + {SOURCE_LABELS[audio].lower()}")

    # ── Enregistrement ─────────────────────────
    def start(self, target: str = "screen", screen: int = 0, hwnd: int = 0, audio: str = "output",
              device_id: str = "", mic_id: str = "", fps: int = FPS_DEFAULT, size: int = SIZE_DEFAULT,
              cursor: bool = True, hide_app: bool = True) -> dict:
        if MISSING:
            return {"error": MISSING}
        target = target if target in TARGETS else "screen"
        audio = audio if audio in AUDIO_CHOICES else "none"
        if audio != "none" and recorder.MISSING:
            audio = "none"
        fps = fps if fps in FPS_CHOICES else FPS_DEFAULT
        size = size if size in SIZE_CHOICES else SIZE_DEFAULT
        if target == "window":
            if not hwnd or not user32.IsWindow(hwnd):
                return {"error": "Choisissez la fenêtre à enregistrer."}
            import winutil
            title = winutil._title(hwnd) or "Fenêtre"
        else:
            listed = screens()
            if listed and not any(s["index"] == screen for s in listed):
                screen = listed[0]["index"]
            title = next((s["name"] for s in listed if s["index"] == screen), f"Écran {screen + 1}")
        with self._lock:
            if self._session:
                return {"error": "Une vidéo est déjà en cours d'enregistrement."}
            try:
                path = self._new_path()
            except OSError as e:
                return {"error": f"Dossier inaccessible ({e.strerror or e})"}
            session = VideoSession(self, path, target, screen, hwnd, title, fps, size, cursor)
            self._session = session
        # Le son d'abord : la première image le suit de près (décalage retiré à la fin)
        if audio != "none":
            try:
                TEMP_DIR.mkdir(parents=True, exist_ok=True)
                wav = _unique(TEMP_DIR / f"{path.stem}.wav")
                sound = recorder.Session(self, wav, audio, device_id or "", mic_id or "")
                sound.start()
                if not sound.ready.wait(10) or sound.error:
                    self.toast(f"Son indisponible ({sound.error or 'le périphérique ne répond pas'}) : "
                               "vidéo sans le son.", "error")
                    sound.stop()
                else:
                    session.audio, session.audio_source = sound, audio
                    session.audio_start = time.monotonic()
            except Exception as e:
                self.toast(f"Son indisponible ({e}) : vidéo sans le son.", "error")
        if hide_app and target == "screen":
            self._hide_app(True)
        session.start()
        if not session.ready.wait(15) or session.error:
            error = session.error or "la capture ne répond pas"
            session.stop()
            self._stop_audio(session, discard=True)
            self._hide_app(False)
            with self._lock:
                self._session = None
            path.unlink(missing_ok=True)
            logger.log(f"Vidéo : démarrage impossible ({error})")
            return {"error": f"Enregistrement vidéo impossible : {error}"}
        settings.set("video_target", target)
        if target == "screen":
            settings.set("video_screen", screen)
        settings.set("video_audio", audio if session.audio or audio == "none" else settings.get("video_audio"))
        settings.set("video_fps", fps)
        settings.set("video_size", size)
        settings.set("video_cursor", bool(cursor))
        settings.set("video_hide_app", bool(hide_app))
        sound_info = f", son : {SOURCE_LABELS[session.audio_source]}" if session.audio else ""
        logger.log(f"Vidéo : début ({title}, {session.width}×{session.height}, {fps} i/s{sound_info}) → {path.name}")
        self.emit_state()
        threading.Thread(target=self._tick, args=(session,), daemon=True, name="video-tick").start()
        return {"ok": True, "session": self._session_state()}

    def _tick(self, session: VideoSession):
        """Temps écoulé envoyé à la page (le son, quand il y en a, l'envoie avec ses niveaux)."""
        while not session.done.wait(STATE_EVERY):
            if self._is_visible() and time.monotonic() - self._last_state > STATE_EVERY * 2:
                self._bridge.emit("vid:level", {"seconds": session.seconds, "out": None, "mic": None})

    def pause(self, paused: bool):
        s = self._session
        if s:
            s.paused = bool(paused)
            if s.audio:
                s.audio.paused = bool(paused)
            self.emit_state()

    def stop(self) -> bool:
        s = self._session
        if not s:
            return False
        s.stop()
        s.done.wait(15)
        return True

    def shutdown(self):
        """Fermeture de l'application : la vidéo est gardée (sans attendre la fusion
        du son : le WAV est rangé à côté)."""
        self._shutting_down = True
        self.stop()

    def _stop_audio(self, session: VideoSession, discard: bool = False):
        sound = session.audio
        if not sound:
            return
        sound.stop()
        sound.join(10)
        if discard:
            sound.path.unlink(missing_ok=True)

    def _hide_app(self, hide: bool):
        """Fenêtres de Boostache exclues de la capture de l'écran (ou rendues)."""
        if hide:
            self._hidden = []
            for hwnd in self._hwnds():
                if user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE):
                    self._hidden.append(hwnd)
                else:
                    logger.log(f"Vidéo : fenêtre {hwnd} non masquée (erreur {ctypes.get_last_error()})")
        else:
            for hwnd in self._hidden:
                if user32.IsWindow(hwnd):
                    user32.SetWindowDisplayAffinity(hwnd, WDA_NONE)
            self._hidden = []

    def _video_ended(self, session: VideoSession):
        """Thread de capture, vidéo fermée : le son est arrêté, puis réuni à la vidéo."""
        self._stop_audio(session)
        self._hide_app(False)
        with self._lock:
            if self._session is session:
                self._session = None
        self.emit_state()
        if session.error:
            self.toast(f"Enregistrement vidéo arrêté : {session.error}",
                       "info" if session.error.startswith("la fenêtre") else "error")
        if session.frames == 0 or not session.path.exists():
            session.path.unlink(missing_ok=True)
            if session.audio:
                session.audio.path.unlink(missing_ok=True)
            self.emit_files()
            return
        dropped = f", {session.dropped} images sautées" if session.dropped else ""
        logger.log(f"Vidéo : fin, {_duration(session.seconds)}, {session.frames} images{dropped} → {session.path.name}")
        wav = session.audio.path if session.audio else None
        offset = max(0.0, session.video_start - session.audio_start) if wav else 0.0
        if self._shutting_down:
            # Pas le temps de réunir son et vidéo : le son est rangé à côté
            if wav and wav.exists():
                try:
                    os.replace(wav, _unique(session.path.with_suffix(".wav")))
                except OSError:
                    pass
            return
        self._finish(session.path, wav, offset)

    def _finish(self, video: Path, wav: Path | None, offset: float):
        with self._lock:
            self._finishing.add(video.name)
        self.emit_files()

        def run():
            temp = video.with_name(video.stem + ".tmp")
            try:
                merge(video, wav, temp, offset)
                os.replace(temp, video)
                self.toast(f"Vidéo enregistrée : {video.name}", "success")
            except Exception as e:
                temp.unlink(missing_ok=True)
                logger.log(f"Vidéo : finalisation impossible ({e}), vidéo gardée telle quelle.")
                if wav and wav.exists():
                    self.toast("Son non ajouté à la vidéo : il est gardé à côté (WAV).", "error")
                    try:
                        os.replace(wav, _unique(video.with_suffix(".wav")))
                    except OSError:
                        pass
                else:
                    self.toast(f"Vidéo enregistrée : {video.name}", "success")
            finally:
                if wav:
                    wav.unlink(missing_ok=True)
                with self._lock:
                    self._finishing.discard(video.name)
                self.emit_files()

        threading.Thread(target=run, daemon=True, name="video-finish").start()

    def _new_path(self) -> Path:
        stamp = datetime.now().strftime("%Y-%m-%d %Hh%M")
        return _unique(self.folder() / f"Vidéo {stamp}.mp4")

    # ── Fichiers ───────────────────────────────
    def files(self) -> list[dict]:
        try:
            entries = list(os.scandir(self.folder()))
        except OSError:
            return []
        current = self._session.path.name if self._session else None
        with self._lock:
            finishing = set(self._finishing)
        files = []
        for entry in entries:
            ext = os.path.splitext(entry.name)[1].lower()
            if ext not in VIDEO_EXTS or entry.name == current or not entry.is_file():
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            busy = entry.name in finishing
            info = {} if busy else self._probe(entry.path, entry.name, st.st_mtime_ns)
            files.append({
                "name": entry.name,
                "title": Path(entry.name).stem,
                "size": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                "duration": info.get("duration"),
                "width": info.get("width"),
                "height": info.get("height"),
                "audio": info.get("audio", False),
                "finishing": busy,
                "version": st.st_mtime_ns,
                "url": None if busy else self._url(entry.name, st.st_mtime_ns),
            })
        files.sort(key=lambda f: f["mtime"], reverse=True)
        return files

    def _probe(self, path: str, name: str, version: int) -> dict:
        key = (name, version)
        if key not in self._probes:
            self._probes[key] = probe(path)
        return self._probes[key]

    def thumb(self, name: str) -> str | None:
        """Miniature (data URL JPEG), gardée en mémoire tant que le fichier ne change pas."""
        import base64
        path = self._file(name)
        if not path or name in self._finishing:
            return None
        key = (name, path.stat().st_mtime_ns)
        if key not in self._thumbs:
            data = thumbnail(str(path))
            self._thumbs[key] = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii") if data else None
        return self._thumbs[key]

    def _url(self, name: str, version: int) -> str | None:
        if not self.playback_host:
            return None
        return f"https://{self.playback_host}/{quote(name)}?v={version}"

    def _file(self, name: str) -> Path | None:
        if not isinstance(name, str) or not name or os.path.basename(name) != name:
            return None
        path = self.folder() / name
        return path if path.suffix.lower() in VIDEO_EXTS and path.is_file() else None

    def _busy(self, name: str) -> bool:
        with self._lock:
            return name in self._finishing or (self._session is not None and self._session.path.name == name)

    def rename(self, name: str, title: str) -> dict:
        path = self._file(name)
        if not path:
            return {"error": "Ce fichier n'existe plus."}
        if self._busy(name):
            return {"error": "Vidéo en cours d'enregistrement."}
        title = (title or "").strip().rstrip(".")
        if not title or INVALID_NAME.search(title):
            return {"error": 'Nom invalide (caractères interdits : \\ / : * ? " < > |).'}
        target = path.with_name(title + path.suffix)
        if target.name == path.name:
            return {"ok": True}
        if target.exists() and target.name.lower() != path.name.lower():
            return {"error": "Un fichier porte déjà ce nom."}
        try:
            path.rename(target)
        except OSError as e:
            return {"error": f"Renommage impossible ({e.strerror or e})"}
        self.emit_files()
        return {"ok": True, "name": target.name}

    def delete(self, name: str) -> bool:
        path = self._file(name)
        if not path or self._busy(name):
            return False
        ok = recycle(str(path))
        if ok:
            logger.log(f"Vidéo : {name} envoyée à la corbeille.")
        self.emit_files()
        return ok

    def reveal(self, name: str | None):
        path = self._file(name) if name else None
        reveal_in_explorer(str(path or self.folder()))

    def copy_file(self, name: str) -> bool:
        path = self._file(name)
        return bool(path) and set_clipboard_files([str(path)])

    def open_file(self, name: str) -> bool:
        """Ouvre la vidéo dans le lecteur de Windows."""
        path = self._file(name)
        if path:
            os.startfile(str(path))
        return bool(path)

    def set_folder(self, path: str) -> str | None:
        if not path or not os.path.isdir(path):
            return None
        settings.set("video_dir", "" if Path(path) == default_folder() else str(Path(path)))
        folder = str(self.folder())
        if self.playback_host and not (self._served == LINK and link_folder(LINK, self.folder())):
            self.playback_host = ""
        self.emit_files()
        return folder

    def served_folder(self) -> Path:
        """Dossier servi à la page (au démarrage) : la jonction, ou le dossier lui-même."""
        self._served = LINK if link_folder(LINK, self.folder()) else self.folder()
        return self._served
