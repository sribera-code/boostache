"""Section Performances : processeur, mémoire, disques, réseau, cartes
graphiques (gpu.py) et applications ouvertes, comme le Gestionnaire des tâches.

L'échantillonnage (une mesure par seconde, 60 s d'historique) ne tourne que
tant que la page le lit : sans lecture pendant IDLE_STOP secondes, le fil
s'arrête. Les processus sont lus d'un seul appel (NtQuerySystemInformation,
comme le Gestionnaire des tâches) : temps processeur, mémoire privée, E/S,
même pour les processus protégés qu'on ne peut pas ouvrir.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import threading
import time
import winreg
from collections import deque
from ctypes import wintypes

import psutil

import gpu
import startup
import winutil
from engine import logger

HISTORY = 60            # mesures gardées (une par seconde)
TICK = 1.0              # s entre deux mesures
PROC_EVERY = 2          # processus relus toutes les N mesures
IDLE_STOP = 15          # s sans lecture → arrêt de l'échantillonnage
CLOSE_WAIT = 5.0        # s laissées à une application pour fermer ses fenêtres

# Processus qu'on refuse de terminer : Windows s'arrêterait ou planterait
CRITICAL = {n.lower() for n in (
    "System", "Registry", "Memory Compression", "Secure System", "smss.exe", "csrss.exe", "wininit.exe",
    "services.exe", "lsass.exe", "lsaiso.exe", "winlogon.exe", "svchost.exe", "fontdrvhost.exe", "dwm.exe",
    "MsMpEng.exe", "NisSrv.exe", "MsSense.exe", "SecurityHealthService.exe", "sihost.exe", "ctfmon.exe",
)}
OWN_KEY = "::boostache"   # groupe du processus de Boostache (séparé des autres python.exe)
SYSTEM_NAMES = {"system idle process", "system", "registry", "memory compression", "secure system", "interrupts"}

ntdll = ctypes.WinDLL("ntdll")
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)
psapi = ctypes.WinDLL("psapi")

PROCESS_TERMINATE = 0x0001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
SystemProcessInformation = 5


class UNICODE_STRING(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]


class SYSTEM_PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("NextEntryOffset", wintypes.ULONG), ("NumberOfThreads", wintypes.ULONG),
        ("WorkingSetPrivateSize", ctypes.c_longlong), ("HardFaultCount", wintypes.ULONG),
        ("NumberOfThreadsHighWatermark", wintypes.ULONG), ("CycleTime", ctypes.c_ulonglong),
        ("CreateTime", ctypes.c_longlong), ("UserTime", ctypes.c_longlong), ("KernelTime", ctypes.c_longlong),
        ("ImageName", UNICODE_STRING), ("BasePriority", ctypes.c_long),
        ("UniqueProcessId", ctypes.c_void_p), ("InheritedFromUniqueProcessId", ctypes.c_void_p),
        ("HandleCount", wintypes.ULONG), ("SessionId", wintypes.ULONG), ("UniqueProcessKey", ctypes.c_void_p),
        ("PeakVirtualSize", ctypes.c_size_t), ("VirtualSize", ctypes.c_size_t), ("PageFaultCount", wintypes.ULONG),
        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t), ("PrivatePageCount", ctypes.c_size_t),
        ("ReadOperationCount", ctypes.c_longlong), ("WriteOperationCount", ctypes.c_longlong),
        ("OtherOperationCount", ctypes.c_longlong), ("ReadTransferCount", ctypes.c_longlong),
        ("WriteTransferCount", ctypes.c_longlong), ("OtherTransferCount", ctypes.c_longlong),
    ]


class PERFORMANCE_INFORMATION(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("CommitTotal", ctypes.c_size_t), ("CommitLimit", ctypes.c_size_t),
                ("CommitPeak", ctypes.c_size_t), ("PhysicalTotal", ctypes.c_size_t),
                ("PhysicalAvailable", ctypes.c_size_t), ("SystemCache", ctypes.c_size_t),
                ("KernelTotal", ctypes.c_size_t), ("KernelPaged", ctypes.c_size_t),
                ("KernelNonpaged", ctypes.c_size_t), ("PageSize", ctypes.c_size_t),
                ("HandleCount", wintypes.DWORD), ("ProcessCount", wintypes.DWORD), ("ThreadCount", wintypes.DWORD)]


ntdll.NtQuerySystemInformation.argtypes = [wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
ntdll.NtQuerySystemInformation.restype = wintypes.ULONG
psapi.GetPerformanceInfo.argtypes = [ctypes.POINTER(PERFORMANCE_INFORMATION), wintypes.DWORD]
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                 ctypes.POINTER(wintypes.DWORD)]
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
user32.FindWindowExW.restype = wintypes.HWND
WM_CLOSE = 0x0010

_SYSROOT = os.path.normcase(os.environ.get("SystemRoot", r"C:\Windows")) + os.sep


# ─────────────────────────────────────────────
#  Processus
# ─────────────────────────────────────────────
_buf_size = 1 << 20


def read_processes() -> list[dict]:
    """Tous les processus, d'un seul appel : pid, parent, nom, threads, handles,
    mémoire privée (comme la colonne Mémoire du Gestionnaire des tâches), temps
    processeur (100 ns) et octets lus / écrits."""
    global _buf_size
    while True:
        buf = ctypes.create_string_buffer(_buf_size)
        need = wintypes.ULONG(0)
        status = ntdll.NtQuerySystemInformation(SystemProcessInformation, buf, _buf_size, ctypes.byref(need))
        if status == STATUS_INFO_LENGTH_MISMATCH:
            _buf_size = max(_buf_size * 2, need.value + (64 << 10))
            continue
        if status:
            raise OSError(f"NtQuerySystemInformation : 0x{status:08X}")
        break
    out = []
    base = ctypes.addressof(buf)
    offset = 0
    while True:
        p = SYSTEM_PROCESS_INFORMATION.from_address(base + offset)
        pid = p.UniqueProcessId or 0
        if p.ImageName.Buffer and p.ImageName.Length:
            name = ctypes.wstring_at(p.ImageName.Buffer, p.ImageName.Length // 2)
        else:
            name = "System Idle Process" if pid == 0 else ""
        out.append({
            "pid": pid, "ppid": p.InheritedFromUniqueProcessId or 0, "name": name,
            "threads": p.NumberOfThreads, "handles": p.HandleCount, "session": p.SessionId,
            "mem": p.WorkingSetPrivateSize, "wset": p.WorkingSetSize, "commit": p.PagefileUsage,
            "cpu": p.UserTime + p.KernelTime, "created": p.CreateTime,
            "io": p.ReadTransferCount + p.WriteTransferCount,
        })
        if not p.NextEntryOffset:
            break
        offset += p.NextEntryOffset
    return out


def process_path(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        return buf.value if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) else ""
    finally:
        kernel32.CloseHandle(h)


def app_windows() -> tuple[dict[int, list[str]], set[str]]:
    """Fenêtres de la barre des tâches : pid → titres, et chemins des
    applications (celle du Store derrière ApplicationFrameHost)."""
    by_pid: dict[int, list[str]] = {}
    paths: set[str] = set()

    def visit(hwnd, _):
        try:
            if winutil._is_app_window(hwnd):
                cls = winutil._class_name(hwnd)
                title = winutil._title(hwnd)
                path = winutil._app_path(hwnd, cls)
                pid = wintypes.DWORD()
                if cls == winutil.UWP_FRAME_CLASS:
                    core = user32.FindWindowExW(hwnd, None, winutil.UWP_CORE_CLASS, None)
                    user32.GetWindowThreadProcessId(core or hwnd, ctypes.byref(pid))
                else:
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                by_pid.setdefault(pid.value, []).append(title)
                if path:
                    paths.add(os.path.normcase(path))
        except Exception:
            pass
        return True
    user32.EnumWindows(WNDENUMPROC(visit), 0)
    return by_pid, paths


def performance_info() -> dict:
    pi = PERFORMANCE_INFORMATION(cb=ctypes.sizeof(PERFORMANCE_INFORMATION))
    if not psapi.GetPerformanceInfo(ctypes.byref(pi), pi.cb):
        return {}
    page = pi.PageSize
    return {"commit": pi.CommitTotal * page, "commit_limit": pi.CommitLimit * page, "cached": pi.SystemCache * page,
            "paged": pi.KernelPaged * page, "nonpaged": pi.KernelNonpaged * page,
            "handles": pi.HandleCount, "processes": pi.ProcessCount, "threads": pi.ThreadCount}


# ─────────────────────────────────────────────
#  Informations fixes (processeur, disques, cartes réseau)
# ─────────────────────────────────────────────
def cpu_name() -> tuple[str, int]:
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            name = str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
            try:
                mhz = int(winreg.QueryValueEx(k, "~MHz")[0])
            except OSError:
                mhz = 0
            return " ".join(name.split()), mhz
    except OSError:
        return "", 0


class STORAGE_DEVICE_NUMBER(ctypes.Structure):
    _fields_ = [("DeviceType", wintypes.DWORD), ("DeviceNumber", wintypes.DWORD), ("PartitionNumber", wintypes.DWORD)]


kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                 wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                     ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x2D1080
INVALID_HANDLE = wintypes.HANDLE(-1).value


def drive_letters() -> dict[int, list[str]]:
    """Numéro de disque physique → lettres de ses volumes (« C: »)."""
    out: dict[int, list[str]] = {}
    for part in psutil.disk_partitions(all=False):
        letter = part.device[:2]
        if len(letter) != 2 or letter[1] != ":":
            continue
        h = kernel32.CreateFileW(f"\\\\.\\{letter}", 0, 3, None, 3, 0, None)
        if not h or h == INVALID_HANDLE:
            continue
        try:
            num = STORAGE_DEVICE_NUMBER()
            got = wintypes.DWORD()
            if kernel32.DeviceIoControl(h, IOCTL_STORAGE_GET_DEVICE_NUMBER, None, 0, ctypes.byref(num),
                                        ctypes.sizeof(num), ctypes.byref(got), None):
                out.setdefault(num.DeviceNumber, []).append(letter)
        finally:
            kernel32.CloseHandle(h)
    return out


def disk_label(name: str, letters: dict[int, list[str]]) -> str:
    """« PhysicalDrive0 » → « Disque 0 (C: D:) »."""
    if name.lower().startswith("physicaldrive") and name[13:].isdigit():
        n = int(name[13:])
        vols = letters.get(n, [])
        return f"Disque {n}" + (f" ({' '.join(sorted(vols))})" if vols else "")
    return name


def interfaces() -> list[dict]:
    """Cartes réseau actives (hors boucle locale) : nom, débit, adresses."""
    stats = psutil.net_if_stats()
    addrs = psutil.net_if_addrs()
    out = []
    for name, st in stats.items():
        if not st.isup or "loopback" in name.lower():
            continue
        ipv4, ipv6, mac = [], [], ""
        for a in addrs.get(name, []):
            if a.family == psutil.AF_LINK:
                mac = a.address
            elif a.family.name == "AF_INET":
                ipv4.append(a.address)
            elif a.family.name == "AF_INET6" and not a.address.lower().startswith("fe80"):
                ipv6.append(a.address.split("%")[0])
        out.append({"name": name, "speed": st.speed, "ipv4": ipv4, "ipv6": ipv6, "mac": mac})
    return out


# ─────────────────────────────────────────────
#  Service
# ─────────────────────────────────────────────
class PerfService:
    def __init__(self):
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._last_read = 0.0
        self._seq = 0
        self._samples: deque[dict] = deque(maxlen=HISTORY)
        self._procs: dict = {"seq": 0, "groups": []}
        self._prev_net = None
        self._prev_disk = None
        self._prev_procs: dict[tuple[int, int], tuple[int, int]] = {}
        self._prev_procs_at = 0.0
        self._paths: dict[tuple[int, int], str] = {}
        self._ncpu = psutil.cpu_count() or 1
        self._letters: dict[int, list[str]] = {}
        self._ifnames: set[str] | None = None       # cartes réseau actives (mesurées)
        self._own = {os.getpid()}
        self._gpu = gpu.GpuMonitor()
        self._gpu_pids: dict[int, dict[str, list]] = {}   # pid → {carte: [%, mémoire dédiée]}
        self.paused = False

    # ── Lecture par la page ──────────────────
    def poll(self, since: int = 0, procs_since: int = 0) -> dict:
        """Mesures plus récentes que `since`, et la liste des applications si
        elle a changé depuis `procs_since`. Relance l'échantillonnage."""
        self._last_read = time.monotonic()
        self._ensure()
        with self._lock:
            samples = [s for s in self._samples if s["seq"] > since]
            procs = self._procs if self._procs["seq"] > procs_since else None
        return {"samples": samples, "procs": procs, "paused": self.paused}

    def set_paused(self, on: bool) -> bool:
        self.paused = bool(on)
        return self.paused

    def info(self) -> dict:
        name, mhz = cpu_name()
        self._letters = drive_letters()
        mem = psutil.virtual_memory()
        try:
            disks = sorted(psutil.disk_io_counters(perdisk=True) or {})
        except Exception:
            disks = []
        return {
            "cpu": {"name": name, "mhz": mhz, "cores": psutil.cpu_count(logical=False) or 0, "logical": self._ncpu},
            "mem_total": mem.total, "boot": psutil.boot_time(),
            "disks": [{"id": d, "label": disk_label(d, self._letters)} for d in disks],
            "interfaces": self._interfaces(),
            "gpus": [{k: a[k] for k in ("id", "index", "name", "vendor", "dedicated", "shared")}
                     for a in self._gpu.adapters(refresh=True)],
        }

    def _interfaces(self) -> list[dict]:
        found = interfaces()
        self._ifnames = {i["name"] for i in found}
        return found

    def connections(self) -> list[dict]:
        """Applications qui ont des connexions réseau : connexions TCP établies,
        ports en écoute, sockets UDP, hôtes distants différents."""
        try:
            conns = psutil.net_connections("inet")
        except Exception as e:
            logger.log(f"Performances : connexions illisibles : {e}", level="warning")
            return []
        by_pid: dict[int, dict] = {}
        for c in conns:
            if not c.pid:
                continue
            d = by_pid.setdefault(c.pid, {"pid": c.pid, "established": 0, "listen": 0, "udp": 0, "hosts": set()})
            if c.type == 2:            # SOCK_DGRAM
                d["udp"] += 1
            elif c.status == "LISTEN":
                d["listen"] += 1
            elif c.status == "ESTABLISHED":
                d["established"] += 1
                if c.raddr and c.raddr.ip not in ("127.0.0.1", "::1"):
                    d["hosts"].add(c.raddr.ip)
        names = {p["pid"]: p["name"] for p in self._last_raw()}
        groups: dict[str, dict] = {}
        for pid, d in by_pid.items():
            name = names.get(pid) or f"PID {pid}"
            g = groups.setdefault(name.lower(), {"name": name, "pids": [], "established": 0, "listen": 0, "udp": 0,
                                                 "hosts": set(), "path": ""})
            g["pids"].append(pid)
            for k in ("established", "listen", "udp"):
                g[k] += d[k]
            g["hosts"] |= d["hosts"]
            if not g["path"]:
                g["path"] = self._path_of(pid)
        out = []
        for g in groups.values():
            g["hosts"] = len(g["hosts"])
            g["label"] = (startup.file_info(g["path"]).get("description") if g["path"] else "") or _pretty(g["name"])
            out.append(g)
        out.sort(key=lambda g: (-g["established"], -g["hosts"], g["label"].lower()))
        return out

    def details(self, pids: list[int]) -> dict:
        """Ligne de commande et compte de chaque processus (ceux qu'on peut lire)."""
        out = {}
        for pid in pids[:200]:
            try:
                p = psutil.Process(int(pid))
                with p.oneshot():
                    d = {}
                    try:
                        d["cmdline"] = subprocess.list2cmdline(p.cmdline())
                    except (psutil.AccessDenied, OSError):
                        pass
                    try:
                        d["user"] = p.username()
                    except (psutil.AccessDenied, OSError):
                        pass
                out[str(pid)] = d
            except (psutil.NoSuchProcess, psutil.AccessDenied, ValueError, OSError):
                out[str(pid)] = {}
        return out

    @staticmethod
    def icons(paths: list[str]) -> dict:
        return {p: winutil.exe_icon(p) for p in paths[:64] if p}

    # ── Fin de tâche ─────────────────────────
    def end(self, pids: list[int], force: bool = True) -> dict:
        """Termine les processus (force) ou ferme poliment leurs fenêtres.
        Rend {ok, left: pids encore là, denied: pids refusés, error}."""
        pids = {int(p) for p in pids if int(p) > 4}
        raw = {p["pid"]: p for p in read_processes()}
        names = {pid: raw[pid]["name"] for pid in pids if pid in raw}
        refused = [pid for pid, n in names.items() if n.lower() in CRITICAL or pid in self._own]
        if refused:
            if refused[0] in self._own:
                return {"ok": False, "error": "Boostache ne peut pas s'arrêter lui-même : quittez-le depuis son icône."}
            return {"ok": False, "error": f"{_pretty(names[refused[0]])} ne peut pas être arrêté : Windows en a besoin pour fonctionner."}
        pids = set(names)
        if not pids:
            return {"ok": True, "left": []}
        denied = []
        if force:
            for pid in pids:
                h = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
                if not h:
                    denied.append(pid)
                    continue
                try:
                    if not kernel32.TerminateProcess(h, 1):
                        denied.append(pid)
                finally:
                    kernel32.CloseHandle(h)
        else:
            def visit(hwnd, _):
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value in pids and user32.IsWindowVisible(hwnd):
                    user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                return True
            user32.EnumWindows(WNDENUMPROC(visit), 0)
        deadline = time.monotonic() + (2.0 if force else CLOSE_WAIT)
        left = pids
        while time.monotonic() < deadline:
            alive = {p["pid"] for p in read_processes()}
            left = pids & alive
            if not left or force and left <= set(denied):
                break
            time.sleep(0.25)
        label = _pretty(next(iter(names.values())))
        logger.log(f"Performances : {'fin de tâche' if force else 'fermeture'} de {label} "
                   f"({len(pids)} processus, {len(left)} restant{'s' if len(left) > 1 else ''})")
        res = {"ok": not left, "left": sorted(left)}
        if denied and left:
            res["error"] = f"Accès refusé : {label} tourne en administrateur ou est protégé."
        return res

    @staticmethod
    def restart_explorer() -> dict:
        """Redémarre l'Explorateur (barre des tâches, bureau)."""
        for p in read_processes():
            if p["name"].lower() == "explorer.exe":
                h = kernel32.OpenProcess(PROCESS_TERMINATE, False, p["pid"])
                if h:
                    kernel32.TerminateProcess(h, 1)
                    kernel32.CloseHandle(h)
        time.sleep(1.0)
        if not any(p["name"].lower() == "explorer.exe" for p in read_processes()):
            subprocess.Popen([os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")],
                             close_fds=True, creationflags=subprocess.DETACHED_PROCESS)
        logger.log("Performances : Explorateur redémarré")
        return {"ok": True}

    # ── Échantillonnage ──────────────────────
    def _ensure(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._loop, name="perf", daemon=True)
            self._thread.start()

    def _loop(self):
        psutil.cpu_percent(percpu=True)      # premier appel : référence
        self._prev_net = self._prev_disk = None
        self._prev_procs.clear()
        if self._ifnames is None:
            try:
                self._interfaces()
            except Exception:
                self._ifnames = set()
        tick = 0
        next_at = time.monotonic()
        while True:
            if time.monotonic() - self._last_read > IDLE_STOP:
                with self._lock:
                    self._thread = None
                    self._samples.clear()
                self._gpu.close()
                self._gpu_pids = {}
                return
            next_at += TICK
            time.sleep(max(0.05, next_at - time.monotonic()))
            if next_at < time.monotonic() - TICK:      # veille, gros retard : on repart d'ici
                next_at = time.monotonic()
            if self.paused:
                psutil.cpu_percent(percpu=True)
                continue
            try:
                sample = self._sample()
                procs = self._read_procs() if tick % PROC_EVERY == 0 else None
            except Exception as e:
                logger.log(f"Performances : mesure impossible : {e}", level="warning")
                continue
            tick += 1
            if tick % 30 == 0:                 # carte réseau branchée ou débranchée
                try:
                    self._interfaces()
                except Exception:
                    pass
            with self._lock:
                self._seq += 1
                sample["seq"] = self._seq
                self._samples.append(sample)
                if procs is not None:
                    self._procs = {"seq": self._seq, **procs}

    def _sample(self) -> dict:
        now = time.monotonic()
        cores = psutil.cpu_percent(percpu=True)
        cpu = sum(cores) / len(cores) if cores else 0.0
        vm = psutil.virtual_memory()
        perf = performance_info()
        mem = {"total": vm.total, "used": vm.total - vm.available, "avail": vm.available, **perf}
        net = {}
        counters = psutil.net_io_counters(pernic=True) or {}
        if self._prev_net:
            dt = now - self._prev_net[0]
            for name, c in counters.items():
                old = self._prev_net[1].get(name)
                if old and name in (self._ifnames or ()):
                    rx = max(0, c.bytes_recv - old.bytes_recv) / dt
                    tx = max(0, c.bytes_sent - old.bytes_sent) / dt
                    net[name] = [round(rx), round(tx)]
        self._prev_net = (now, counters)
        disk = {}
        try:
            dcount = psutil.disk_io_counters(perdisk=True) or {}
        except Exception:
            dcount = {}
        if self._prev_disk:
            dt = now - self._prev_disk[0]
            for name, c in dcount.items():
                old = self._prev_disk[1].get(name)
                if old:
                    r = max(0, c.read_bytes - old.read_bytes) / dt
                    w = max(0, c.write_bytes - old.write_bytes) / dt
                    busy = max(0, c.read_time + c.write_time - old.read_time - old.write_time) / (dt * 10)
                    disk[name] = [round(r), round(w), round(min(100.0, busy), 1)]
        self._prev_disk = (now, dcount)
        try:
            gpus, self._gpu_pids = self._gpu.sample()
        except Exception as e:
            logger.log(f"Performances : carte graphique illisible : {e}", level="warning")
            gpus, self._gpu_pids = {}, {}
        return {"t": time.time(), "cpu": round(cpu, 1), "cores": [round(c, 1) for c in cores], "mem": mem,
                "net": net, "disk": disk, "gpu": gpus}

    def _last_raw(self) -> list[dict]:
        try:
            return read_processes()
        except OSError:
            return []

    def _path_of(self, pid: int, created: int | None = None) -> str:
        key = (pid, created)
        if created is not None and key in self._paths:
            return self._paths[key]
        path = process_path(pid)
        if created is not None:
            self._paths[key] = path
        return path

    def _read_procs(self) -> dict:
        now = time.monotonic()
        raw = read_processes()
        dt = now - self._prev_procs_at if self._prev_procs_at else 0.0
        windows, app_paths = app_windows()
        gpu_pids = self._gpu_pids
        prev = self._prev_procs
        seen = {}
        groups: dict[str, dict] = {}
        totals = {"processes": 0, "threads": 0, "handles": 0}
        for p in raw:
            pid = p["pid"]
            totals["threads"] += p["threads"]
            totals["handles"] += p["handles"]
            if pid == 0:
                continue
            totals["processes"] += 1
            key = (pid, p["created"])
            seen[key] = (p["cpu"], p["io"])
            old = prev.get(key)
            cpu = io = 0.0
            if old and dt > 0:
                cpu = max(0, p["cpu"] - old[0]) / 1e7 / dt / self._ncpu * 100
                io = max(0, p["io"] - old[1]) / dt
            path = self._path_of(pid, p["created"]) if pid > 4 else ""
            name = p["name"] or f"PID {pid}"
            own = pid in self._own
            gkey = OWN_KEY if own else os.path.normcase(path) if path else name.lower()
            g = groups.get(gkey)
            if not g:
                g = groups[gkey] = {"key": gkey, "name": name, "path": path, "cpu": 0.0, "mem": 0, "io": 0.0,
                                    "gpu": 0.0, "gpus": {}, "threads": 0, "handles": 0, "procs": [], "windows": []}
            pg = gpu_pids.get(pid) or {}
            pgpu = max((v[0] for v in pg.values()), default=0.0)
            for gid, (u, ded) in pg.items():
                slot = g["gpus"].setdefault(gid, [0.0, 0])
                slot[0] += u
                slot[1] += ded
            g["cpu"] += cpu
            g["mem"] += p["mem"]
            g["io"] += io
            g["gpu"] += pgpu
            g["threads"] += p["threads"]
            g["handles"] += p["handles"]
            titles = windows.get(pid, [])
            g["windows"] += titles
            g["procs"].append({"pid": pid, "ppid": p["ppid"], "cpu": round(cpu, 2), "mem": p["mem"], "io": round(io),
                               "gpu": pgpu, "threads": p["threads"], "handles": p["handles"], "titles": titles,
                               "own": own})
        self._prev_procs = seen
        self._prev_procs_at = now
        for k in [k for k in self._paths if k not in seen]:
            del self._paths[k]
        out = []
        for g in groups.values():
            nk = g["name"].lower()
            path_nc = os.path.normcase(g["path"]) if g["path"] else ""
            if g["windows"] or path_nc in app_paths:
                kind = "apps"
            elif not path_nc and (nk in SYSTEM_NAMES or nk in CRITICAL) or path_nc.startswith(_SYSROOT):
                kind = "windows"
            else:
                kind = "background"
            info = startup.file_info(g["path"]) if g["path"] else {}
            g["kind"] = kind
            g["label"] = "Boostache" if g["key"] == OWN_KEY else info.get("description") or _pretty(g["name"])
            g["company"] = info.get("company", "")
            g["critical"] = nk in CRITICAL
            g["own"] = any(pr["own"] for pr in g["procs"])
            g["cpu"] = round(g["cpu"], 2)
            g["io"] = round(g["io"])
            g["gpu"] = round(min(100.0, g["gpu"]), 1)
            g["gpus"] = {gid: [round(min(100.0, u), 1), ded] for gid, (u, ded) in g["gpus"].items() if u or ded}
            g["procs"].sort(key=lambda pr: -pr["mem"])
            out.append(g)
        return {"groups": out, "totals": totals}


def _pretty(name: str) -> str:
    base = name[:-4] if name.lower().endswith(".exe") else name
    return base[:1].upper() + base[1:] if base else name
