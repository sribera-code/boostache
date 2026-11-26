"""
admin.py – Faire tourner une commande d'un module de Boostache dans un
processus à part, en administrateur (fenêtre UAC) ou non, et suivre sa
progression.

Côté Boostache, `run()` écrit les paramètres dans un fichier JSON, lance
`pythonw <module> <commande> <entrée> <sortie> <progression> <arrêt>` et lit
la progression (lignes JSON ajoutées au fichier) jusqu'à la fin. Côté module,
`serve()` lit les paramètres, appelle la commande et écrit son résultat.
Un processus élevé ne peut pas recevoir de tube de Boostache : tout passe par
ces fichiers, et l'arrêt demandé par un fichier « stop » que la commande
surveille (`job.stopped()`).

Bibliothèque standard seulement : importé aussi par les modules lancés à part.
"""

import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

ELEVATE_VERB = "runas"           # tests : "open" (pas de fenêtre UAC)
ERROR_CANCELLED = 1223           # fenêtre UAC refusée
SEE_MASK_NOCLOSEPROCESS = 0x40
SEE_MASK_NOASYNC = 0x100
SW_HIDE = 0
WAIT_TIMEOUT = 0x102
CREATE_NO_WINDOW = 0x08000000
POLL = 0.2                       # lecture de la progression (s)


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]


shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
shell32.ShellExecuteExW.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD
kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]


def is_elevated() -> bool:
    try:
        return bool(shell32.IsUserAnAdmin())
    except Exception:
        return False


def python_exe() -> str:
    """pythonw.exe à côté de python.exe : pas de fenêtre de console."""
    exe = sys.executable
    if exe.lower().endswith("python.exe") and os.path.isfile(exe[:-10] + "pythonw.exe"):
        exe = exe[:-10] + "pythonw.exe"
    return exe


class _Process:
    """Processus lancé par ShellExecuteEx (élevé) ou subprocess (non élevé)."""

    def __init__(self, args: list[str], elevated: bool):
        self._popen = None
        self._handle = None
        if elevated:
            info = SHELLEXECUTEINFOW(cbSize=ctypes.sizeof(SHELLEXECUTEINFOW),
                                     fMask=SEE_MASK_NOCLOSEPROCESS | SEE_MASK_NOASYNC, lpVerb=ELEVATE_VERB,
                                     lpFile=args[0], lpParameters=subprocess.list2cmdline(args[1:]), nShow=SW_HIDE)
            if not shell32.ShellExecuteExW(ctypes.byref(info)):
                err = ctypes.get_last_error()
                if err == ERROR_CANCELLED:
                    raise PermissionError("Droits d'administrateur refusés.")
                raise OSError(f"Lancement en administrateur impossible (erreur {err}).")
            if not info.hProcess:
                raise OSError("Lancement en administrateur impossible.")
            self._handle = info.hProcess
        else:
            self._popen = subprocess.Popen(args, creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def wait(self, seconds: float) -> bool:
        """True : le processus est terminé."""
        if self._popen is not None:
            try:
                self._popen.wait(seconds)
                return True
            except subprocess.TimeoutExpired:
                return False
        return kernel32.WaitForSingleObject(self._handle, int(seconds * 1000)) != WAIT_TIMEOUT

    def exit_code(self) -> int:
        if self._popen is not None:
            return self._popen.returncode
        code = wintypes.DWORD()
        kernel32.GetExitCodeProcess(self._handle, ctypes.byref(code))
        return code.value

    def kill(self):
        try:
            if self._popen is not None:
                self._popen.kill()
            else:
                kernel32.TerminateProcess(self._handle, 1)
        except OSError:
            pass

    def close(self):
        if self._handle:
            kernel32.CloseHandle(self._handle)
            self._handle = None


def run(script: str, command: str, payload: dict, *, elevated: bool = True, progress=None,
        stop: threading.Event | None = None, timeout: float = 3600) -> dict:
    """Lance `script command` dans un processus à part et rend son résultat.

    elevated : en administrateur (fenêtre UAC, sauf si Boostache l'est déjà).
    progress(dict) : appelé pour chaque `job.report(...)` de la commande.
    stop : demandé, la commande le voit par `job.stopped()` (30 s pour finir).
    PermissionError si la fenêtre UAC est refusée, OSError si la commande échoue."""
    fd, base = tempfile.mkstemp(prefix="boostache-job-")
    os.close(fd)
    paths = {k: f"{base}-{k}.json" for k in ("in", "out", "progress", "stop")}
    try:
        with open(paths["in"], "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        open(paths["progress"], "w").close()
        args = [python_exe(), os.path.abspath(script), command,
                paths["in"], paths["out"], paths["progress"], paths["stop"]]
        proc = _Process(args, elevated=elevated and not is_elevated())
        offset = 0
        deadline = time.monotonic() + timeout
        stop_sent = None
        try:
            while True:
                done = proc.wait(POLL)
                offset = _read_progress(paths["progress"], offset, progress)
                if done:
                    break
                if stop is not None and stop.is_set() and stop_sent is None:
                    stop_sent = time.monotonic()
                    open(paths["stop"], "w").close()
                if (stop_sent and time.monotonic() - stop_sent > 30) or time.monotonic() > deadline:
                    proc.kill()
                    proc.wait(5)
                    raise TimeoutError("La commande ne répond plus : arrêtée.")
            code = proc.exit_code()
        finally:
            proc.close()
        try:
            with open(paths["out"], encoding="utf-8") as f:
                text = f.read()
        except OSError:
            text = ""
        if not text:
            raise OSError(f"La commande a échoué (code {code}).")
        result = json.loads(text)
        if isinstance(result, dict) and "error" in result and len(result) == 1:
            raise OSError(result["error"])
        return result
    finally:
        for p in (base, *paths.values()):
            try:
                os.remove(p)
            except OSError:
                pass


def _read_progress(path: str, offset: int, progress) -> int:
    """Lignes complètes ajoutées depuis offset → progress(dict)."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        return offset
    end = data.rfind(b"\n")
    if end < 0:
        return offset
    if progress is not None:
        for line in data[:end].splitlines():
            try:
                progress(json.loads(line))
            except Exception:
                pass
    return offset + end + 1


# ─────────────────────────────────────────────
#  Côté processus lancé
# ─────────────────────────────────────────────
class Job:
    def __init__(self, progress_path: str, stop_path: str):
        self._progress = progress_path
        self._stop = stop_path
        self._last = 0.0

    def report(self, force: bool = False, **data):
        """Progression lue par Boostache (au plus 5 par seconde, sauf force)."""
        now = time.monotonic()
        if not force and now - self._last < POLL:
            return
        self._last = now
        try:
            with open(self._progress, "a", encoding="utf-8") as f:
                f.write(json.dumps(data, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def stopped(self) -> bool:
        return os.path.exists(self._stop)


def serve(commands: dict):
    """Point d'entrée du module lancé : `commands[nom](payload, job)` → résultat (dict)."""
    command, src, out, progress, stop = sys.argv[1:6]
    try:
        with open(src, encoding="utf-8") as f:
            payload = json.load(f)
        fn = commands.get(command)
        result = fn(payload, Job(progress, stop)) if fn else {"error": f"commande inconnue : {command}"}
    except Exception as e:
        result = {"error": f"{type(e).__name__} : {e}"}
    with open(out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)


def is_job_argv() -> bool:
    return len(sys.argv) == 6
