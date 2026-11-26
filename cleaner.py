"""
cleaner.py – Section Nettoyage, onglet Nettoyage : mesurer puis effacer les
fichiers inutiles (règles de cleanrules.py) et les catégories du Nettoyage de
disque de Windows (volcache.py, dans un processus à part).

Garde-fous : un fichier n'est supprimé que sous un dossier autorisé
(cleanrules.allowed_bases), les liens et jonctions ne sont jamais suivis ni
supprimés, les données d'une application ouverte ne sont pas touchées (elle
est signalée, avec de quoi la fermer), les téléchargements et raccourcis
partent à la corbeille.
"""

import ctypes
import fnmatch
import heapq
import os
import sqlite3
import stat
import threading
import time
import winreg
from ctypes import wintypes

import admin
import regclean
import startup
import cleanrules
import volcache
from cleanrules import Rule, Target
from engine import logger
from storage import settings

ITEMS_SHOWN   = 60          # plus gros fichiers montrés pour une règle
ENTRIES_SHOWN = 2000        # éléments listés (Téléchargements, raccourcis)
CLOSE_WAIT    = 6.0         # fermeture d'une application (s)
REPARSE       = stat.FILE_ATTRIBUTE_REPARSE_POINT
DRIVE_FIXED   = 3

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)


class SHQUERYRBINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("i64Size", ctypes.c_longlong), ("i64NumItems", ctypes.c_longlong)]


shell32.SHQueryRecycleBinW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(SHQUERYRBINFO)]
shell32.SHQueryRecycleBinW.restype = ctypes.c_long
shell32.SHEmptyRecycleBinW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.DWORD]
shell32.SHEmptyRecycleBinW.restype = ctypes.c_long
SHERB_SILENT = 0x1 | 0x2 | 0x4          # sans confirmation, progression ni son


# ─────────────────────────────────────────────
#  Parcours sûr des dossiers
# ─────────────────────────────────────────────
def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def inside(path: str, bases: list[str]) -> bool:
    """Le chemin est sous l'un des dossiers autorisés (jamais l'un d'eux sans être vidé)."""
    p = _norm(path)
    return any(p == b or p.startswith(b.rstrip("\\") + "\\") for b in bases)


def _age_hours(st, now: float) -> float:
    born = getattr(st, "st_birthtime", st.st_ctime)
    return (now - max(st.st_mtime, born)) / 3600


def _is_link(entry) -> bool:
    try:
        return entry.is_symlink() or entry.is_junction() or bool(
            entry.stat(follow_symlinks=False).st_file_attributes & REPARSE)
    except OSError:
        return True


def _root_ok(path: str) -> bool:
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not st.st_file_attributes & REPARSE


def walk_files(t: Target, now: float, stop=None):
    """(chemin, taille) des fichiers visés par la cible, liens et jonctions exclus."""
    if not _root_ok(t.root):
        return
    stack = [t.root]
    pattern = t.pattern.lower()
    while stack:
        if stop is not None and stop.is_set():
            return
        folder = stack.pop()
        try:
            it = os.scandir(folder)
        except OSError:
            continue
        with it:
            for e in it:
                if _is_link(e):
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        if t.recurse:
                            stack.append(e.path)
                        continue
                    if pattern != "*" and not fnmatch.fnmatch(e.name.lower(), pattern):
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if t.min_age and _age_hours(st, now) < t.min_age:
                    continue
                yield e.path, st.st_size


def _remove_file(path: str) -> bool:
    try:
        os.remove(path)
        return True
    except PermissionError:
        try:
            os.chmod(path, stat.S_IWRITE)       # lecture seule
            os.remove(path)
            return True
        except OSError:
            return False
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _remove_empty_dirs(t: Target, now: float):
    """Dossiers vidés (du plus profond au moins profond) ; la racine selon keep_root."""
    if not t.recurse or not _root_ok(t.root):
        return
    order = []
    stack = [t.root]
    while stack:
        folder = stack.pop()
        try:
            with os.scandir(folder) as it:
                for e in it:
                    if not _is_link(e) and e.is_dir(follow_symlinks=False):
                        order.append(e.path)
                        stack.append(e.path)
        except OSError:
            continue
    for d in reversed(order):
        try:
            # Date de création seulement : vider un dossier rajeunit sa date de modification
            st = os.stat(d)
            if t.min_age and (now - getattr(st, "st_birthtime", st.st_ctime)) / 3600 < t.min_age:
                continue
            os.rmdir(d)
        except OSError:
            pass
    if not t.keep_root:
        try:
            os.rmdir(t.root)
        except OSError:
            pass


def _entry_size(path: str) -> int:
    """Taille d'un fichier, ou d'un dossier avec son contenu (liens exclus)."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size
    return sum(size for _, size in walk_files(Target(path), time.time()))


def _unique(targets: list[Target]) -> list[Target]:
    seen, out = set(), []
    for t in targets:
        key = (_norm(t.root), t.pattern.lower(), t.recurse)
        if key not in seen:
            seen.add(key)
            out.append(t)
    return out


# ─────────────────────────────────────────────
#  Processus (applications ouvertes)
# ─────────────────────────────────────────────
class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]


kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
WM_CLOSE = 0x0010


def processes() -> dict[str, list[int]]:
    """Nom d'exécutable (minuscules) → pid."""
    out: dict[str, list[int]] = {}
    snap = kernel32.CreateToolhelp32Snapshot(0x2, 0)
    if not snap or snap == wintypes.HANDLE(-1).value:
        return out
    try:
        entry = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            out.setdefault(entry.szExeFile.lower(), []).append(entry.th32ProcessID)
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return out


def close_apps(exes: list[str], force: bool = False) -> list[str]:
    """Ferme les fenêtres des applications (comme un clic sur la croix), ou les
    termine (force). Rend celles qui tournent encore."""
    exes = [e.lower() for e in exes]
    pids = {pid for e in exes for pid in processes().get(e, [])}
    if not pids:
        return []
    if force:
        for pid in pids:
            h = kernel32.OpenProcess(0x0001, False, pid)
            if h:
                kernel32.TerminateProcess(h, 1)
                kernel32.CloseHandle(h)
    else:
        def visit(hwnd, _):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and user32.IsWindowVisible(hwnd):
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            return True
        user32.EnumWindows(WNDENUMPROC(visit), 0)
    deadline = time.monotonic() + CLOSE_WAIT
    while time.monotonic() < deadline:
        running = processes()
        left = [e for e in exes if running.get(e)]
        if not left:
            return []
        time.sleep(0.3)
    return left


# ─────────────────────────────────────────────
#  Actions particulières
# ─────────────────────────────────────────────
def recycle_bin_info() -> tuple[int, int]:
    info = SHQUERYRBINFO(cbSize=ctypes.sizeof(SHQUERYRBINFO))
    if shell32.SHQueryRecycleBinW(None, ctypes.byref(info)) != 0:
        return 0, 0
    return int(info.i64Size), int(info.i64NumItems)


MRU_KEYS = [r"Software\Microsoft\Windows\CurrentVersion\Explorer\RunMRU",
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\TypedPaths",
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\WordWheelQuery"]
RECENT_DOCS_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\RecentDocs"


def _key_values(path: str, recurse: bool = False) -> list[tuple[str, str]]:
    """(clé, nom de valeur) sous HKCU (valeur par défaut exclue)."""
    out = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as k:
            n_keys, n_values, _ = winreg.QueryInfoKey(k)
            names = [winreg.EnumValue(k, i)[0] for i in range(n_values)]
            subs = [winreg.EnumKey(k, i) for i in range(n_keys)] if recurse else []
    except OSError:
        return out
    out += [(path, n) for n in names if n]
    for s in subs:
        out += _key_values(path + "\\" + s, True)
    return out


def _delete_values(pairs: list[tuple[str, str]]) -> int:
    done = 0
    for path, name in pairs:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, name)
                done += 1
        except OSError:
            pass
    return done


def _clipboard_has_data() -> bool:
    return user32.CountClipboardFormats() > 0


def _empty_clipboard() -> bool:
    for _ in range(10):
        if user32.OpenClipboard(None):
            try:
                return bool(user32.EmptyClipboard())
            finally:
                user32.CloseClipboard()
        time.sleep(0.05)
    return False


def _flush_dns() -> bool:
    try:
        return bool(ctypes.WinDLL("dnsapi").DnsFlushResolverCache())
    except OSError:
        return False


def _fixed_drive(path: str) -> bool:
    drive = os.path.splitdrive(path)[0]
    if len(drive) != 2:
        return False                             # réseau (\\serveur) : peut-être juste hors ligne
    return kernel32.GetDriveTypeW(drive + "\\") == DRIVE_FIXED


def broken_shortcuts(stop=None) -> list[dict]:
    """Raccourcis du Bureau et du menu Démarrer (votre compte) dont la cible
    locale n'existe plus. Cible vide (applications du Store, raccourcis MSI) ou
    sur un lecteur amovible ou réseau : gardés."""
    import comtypes
    import comtypes.client
    folders = [cleanrules.desktop_dir(),
               os.path.join(cleanrules.env("APPDATA"), "Microsoft", "Windows", "Start Menu", "Programs")]
    links = []
    for f in folders:
        if os.path.isdir(f):
            links += [p for p, _ in walk_files(Target(f, "*.lnk"), time.time(), stop)]
    if not links:
        return []
    comtypes.CoInitialize()
    out = []
    try:
        shell = comtypes.client.CreateObject("WScript.Shell", dynamic=True)
        for p in links:
            if stop is not None and stop.is_set():
                break
            try:
                target = shell.CreateShortcut(p).TargetPath or ""
            except Exception:
                continue
            target = os.path.expandvars(target)
            if not target or not os.path.isabs(target) or not _fixed_drive(target):
                continue
            if not os.path.exists(target):
                try:
                    size = os.path.getsize(p)
                except OSError:
                    size = 0
                out.append({"path": p, "size": size, "target": target})
        del shell
    finally:
        comtypes.CoUninitialize()
    return out


def recycle_many(paths: list[str]) -> set[str]:
    """Envoie à la corbeille ; rend les chemins qui ont bien disparu."""
    from winutil import recycle
    gone = set()
    for p in paths:
        recycle(p)
        if not os.path.lexists(p):
            gone.add(p)
    return gone


# ─────────────────────────────────────────────
#  SQLite des navigateurs
# ─────────────────────────────────────────────
def _tables(con) -> set[str]:
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _count_sql(q) -> str:
    sql = q.count
    if q.where and " where " not in sql.lower():
        sql += " WHERE " + q.where
    return sql


def locked(path: str, write: bool = False) -> bool:
    """Fichier ouvert en exclusivité par une autre application (navigateur, antivirus…).
    SQLite insisterait plusieurs secondes avant d'abandonner."""
    try:
        with open(path, "r+b" if write else "rb"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


LOCKED = -1


def sql_count(q) -> int | None:
    """Nombre d'éléments, None si la base manque, LOCKED si elle est verrouillée."""
    if not os.path.isfile(q.path):
        return None
    if locked(q.path):
        return LOCKED
    try:
        uri = "file:" + q.path.replace("\\", "/").replace("?", "%3F").replace("#", "%23") + "?mode=ro&immutable=1"
        con = sqlite3.connect(uri, uri=True, timeout=1)
        try:
            return int(con.execute(_count_sql(q), q.params if q.where else ()).fetchone()[0])
        finally:
            con.close()
    except sqlite3.Error:
        return None


def sql_clean(q) -> tuple[int, int]:
    """(lignes effacées, octets gagnés par VACUUM). sqlite3.Error si la base est utilisée."""
    if not os.path.isfile(q.path):
        return 0, 0
    if locked(q.path, write=True):
        raise sqlite3.OperationalError("fichier verrouillé par une autre application")
    before = os.path.getsize(q.path)
    con = sqlite3.connect(q.path, timeout=2)
    try:
        con.execute("PRAGMA busy_timeout = 2000")
        existing = _tables(con)
        rows = 0
        with con:
            for t in q.tables:
                if t not in existing:
                    continue
                sql = f'DELETE FROM "{t}"' + (f" WHERE {q.where}" if q.where else "")
                rows += con.execute(sql, q.params if q.where else ()).rowcount
            for s in q.statements:
                try:
                    con.execute(s)
                except sqlite3.OperationalError:
                    pass                          # colonne ou table absente dans cette version
        con.execute("VACUUM")
    finally:
        con.close()
    return rows, max(0, before - os.path.getsize(q.path))


# ─────────────────────────────────────────────
#  Mesure et nettoyage d'une règle
# ─────────────────────────────────────────────
def _running(rule: Rule, procs: dict) -> list[str]:
    return [e for e in rule.apps if procs.get(e)]


def _download_entries(rule: Rule, now: float, stop=None) -> list[dict]:
    t = rule.targets[0]
    if not _root_ok(t.root):
        return []
    out = []
    try:
        it = os.scandir(t.root)
    except OSError:
        return []
    with it:
        for e in it:
            if stop is not None and stop.is_set():
                break
            if _is_link(e) or e.name.lower() == "desktop.ini":
                continue
            try:
                is_dir = e.is_dir(follow_symlinks=False)
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if st.st_file_attributes & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM):
                continue
            if cleanrules.download_kind(e.name, is_dir) not in rule.kinds:
                continue
            if rule.min_days and _age_hours(st, now) < rule.min_days * 24:
                continue
            size = _entry_size(e.path) if is_dir else st.st_size
            out.append({"path": e.path, "size": size, "dir": is_dir,
                        "date": max(st.st_mtime, getattr(st, "st_birthtime", st.st_ctime))})
    out.sort(key=lambda x: -x["size"])
    return out


def measure(rule: Rule, procs: dict, stop=None) -> dict:
    """Ce que la règle effacerait : {size, count, items, running, error}."""
    now = time.time()
    res = {"id": rule.id, "size": 0, "count": 0, "items": [], "running": _running(rule, procs)}
    bases = cleanrules.allowed_bases()
    try:
        if rule.special == "recycle_bin":
            res["size"], res["count"] = recycle_bin_info()
            return res
        if rule.special == "dns":
            return res
        if rule.special == "clipboard":
            res["count"] = 1 if _clipboard_has_data() else 0
            return res
        if rule.special == "explorer_mru":
            res["count"] = sum(len(_key_values(k)) for k in MRU_KEYS)
            return res
        if rule.special == "shortcuts":
            items = broken_shortcuts(stop)
            res.update(count=len(items), size=sum(i["size"] for i in items), items=items[:ENTRIES_SHOWN])
            return res
        if rule.entries:
            items = _download_entries(rule, now, stop)
            res.update(count=len(items), size=sum(i["size"] for i in items), items=items[:ENTRIES_SHOWN])
            return res
        heap = []
        for t in _unique(rule.targets):
            if not inside(t.root, bases):
                continue
            for path, size in walk_files(t, now, stop):
                res["size"] += size
                res["count"] += 1
                item = (size, path)
                if len(heap) < ITEMS_SHOWN:
                    heapq.heappush(heap, item)
                elif item > heap[0]:
                    heapq.heapreplace(heap, item)
        res["items"] = [{"path": p, "size": s} for s, p in sorted(heap, reverse=True)]
        if rule.special == "recent_docs":
            res["count"] += len(_key_values(RECENT_DOCS_KEY, True))
        if rule.sql:
            counts = [sql_count(q) for q in rule.sql]
            if LOCKED in counts:
                res["locked"] = True
            res["rows"] = sum(c for c in counts if c is not None and c >= 0)
            if not rule.targets:
                res["count"] = res["rows"]
    except Exception as e:
        logger.error(f"Nettoyage : mesure de {rule.id}")
        res["error"] = str(e)
    return res


def clean(rule: Rule, procs: dict, exclude: set[str] = frozenset(), stop=None) -> dict:
    """Efface ce que la règle vise : {freed, count, failed, error, skipped}."""
    now = time.time()
    res = {"id": rule.id, "freed": 0, "count": 0, "failed": 0}
    running = _running(rule, procs)
    if running:
        res["skipped"] = f"{rule.app_name or running[0]} est ouvert"
        return res
    bases = cleanrules.allowed_bases()
    try:
        if rule.special == "recycle_bin":
            size, count = recycle_bin_info()
            if count:
                shell32.SHEmptyRecycleBinW(None, None, SHERB_SILENT)
            left, left_count = recycle_bin_info()
            res.update(freed=max(0, size - left), count=max(0, count - left_count))
            return res
        if rule.special == "dns":
            if not _flush_dns():
                res["error"] = "Cache DNS non vidé."
            return res
        if rule.special == "clipboard":
            res["count"] = 1 if _empty_clipboard() else 0
            return res
        if rule.special == "explorer_mru":
            res["count"] = _delete_values([v for k in MRU_KEYS for v in _key_values(k)])
            return res
        if rule.special == "shortcuts" or rule.entries:
            items = broken_shortcuts(stop) if rule.special == "shortcuts" else _download_entries(rule, now, stop)
            items = [i for i in items if i["path"] not in exclude and inside(i["path"], bases)]
            gone = recycle_many([i["path"] for i in items])
            res["freed"] = sum(i["size"] for i in items if i["path"] in gone)
            res["count"] = len(gone)
            res["failed"] = len(items) - len(gone)
            return res
        for t in _unique(rule.targets):
            if not inside(t.root, bases) or (_norm(t.root) in bases and not t.keep_root):
                continue
            for path, size in list(walk_files(t, now, stop)):
                if stop is not None and stop.is_set():
                    break
                if _remove_file(path):
                    res["freed"] += size
                    res["count"] += 1
                else:
                    res["failed"] += 1
            _remove_empty_dirs(t, now)
        if rule.special == "recent_docs":
            res["count"] += _delete_values(_key_values(RECENT_DOCS_KEY, True))
        for q in rule.sql:
            try:
                rows, gained = sql_clean(q)
                res["count"] += rows
                res["freed"] += gained
            except sqlite3.Error as e:
                res["failed"] += 1
                res["error"] = f"Base de données utilisée ({os.path.basename(q.path)}) : {e}"
    except Exception as e:
        logger.error(f"Nettoyage de {rule.id}")
        res["error"] = str(e)
    return res


# ─────────────────────────────────────────────
#  Service de la section
# ─────────────────────────────────────────────
DOWNLOAD_DAYS = (0, 7, 30, 90, 365)


class CleanerService:
    def __init__(self, bridge):
        self._bridge = bridge
        self._lock = threading.Lock()
        self._job: threading.Thread | None = None
        self._stop = threading.Event()
        self._rules: dict[str, Rule] = {}
        self._results: dict[str, dict] = {}
        self._handlers = volcache.available()
        self._system: dict[str, dict] = {}        # dernière mesure des catégories de Windows
        self._busy = {"kind": "", "label": "", "done": 0, "total": 0}

    # ── Règles et réglages ─────────────────────
    def _build(self) -> list[Rule]:
        rules = cleanrules.build(self.keep_cookies(), self.download_days(), self._handlers)
        with self._lock:
            self._rules = {r.id: r for r in rules}
        return rules

    @staticmethod
    def keep_cookies() -> list[str]:
        v = settings.get("cleaner_keep_cookies", []) or []
        return [d for d in v if isinstance(d, str) and d.strip()]

    @staticmethod
    def download_days() -> int:
        v = settings.get("cleaner_download_days", 0)
        return v if v in DOWNLOAD_DAYS else 0

    @staticmethod
    def checked() -> dict:
        v = settings.get("cleaner_checked", {}) or {}
        return v if isinstance(v, dict) else {}

    def state(self) -> dict:
        rules = self._build()
        checked = self.checked()
        procs = processes()
        groups = [{"id": g, "label": label, "icon": icon} for g, label, icon in cleanrules.GROUPS]
        browsers = [{"id": g, "label": label, "icon": "globe", "parent": "browsers"}
                    for g, label in cleanrules.browser_groups()]
        with self._lock:
            results = dict(self._results)
            busy = dict(self._busy)
        return {
            "groups": groups, "browsers": browsers,
            "rules": [{**r.public(), "checked": bool(checked.get(r.id, r.default)),
                       "running": _running(r, procs)} for r in rules],
            "results": results, "busy": busy,
            "keep_cookies": self.keep_cookies(), "download_days": self.download_days(),
            "download_choices": list(DOWNLOAD_DAYS),
            "last": settings.get("cleaner_last", None), "elevated": admin.is_elevated(),
        }

    def snapshot(self) -> dict:
        return {"last": settings.get("cleaner_last", None)}

    def set_checked(self, ids: list[str], on: bool):
        checked = self.checked()
        for i in ids:
            checked[str(i)] = bool(on)
        settings.set("cleaner_checked", checked)

    def set_keep_cookies(self, domains: list[str]) -> list[str]:
        clean = []
        for d in domains or []:
            d = str(d).strip().lower().lstrip(".")
            for prefix in ("https://", "http://"):
                d = d.removeprefix(prefix)
            d = d.split("/")[0]
            if d and d not in clean:
                clean.append(d)
        settings.set("cleaner_keep_cookies", clean[:200])
        return clean

    def set_download_days(self, days) -> int:
        days = int(days) if days in DOWNLOAD_DAYS else 0
        settings.set("cleaner_download_days", days)
        return days

    def running(self) -> dict:
        procs = processes()
        with self._lock:
            rules = list(self._rules.values())
        return {r.id: _running(r, procs) for r in rules if r.apps}

    def close_apps(self, exes: list[str], force: bool = False) -> dict:
        left = close_apps([str(e) for e in exes or []], bool(force))
        return {"left": left, "running": self.running()}

    # ── Tâches ────────────────────────────────
    def _start(self, kind: str, fn, *args) -> bool:
        with self._lock:
            if self._job and self._job.is_alive():
                return False
            self._stop = threading.Event()
            self._busy = {"kind": kind, "label": "", "done": 0, "total": 0}
            self._job = threading.Thread(target=self._run, args=(kind, fn, *args), daemon=True,
                                         name=f"cleaner-{kind}")
            self._job.start()
        return True

    def _run(self, kind, fn, *args):
        summary = {"kind": kind}
        try:
            summary.update(fn(*args) or {})
        except Exception as e:
            logger.error("Nettoyage")
            summary["error"] = str(e)
        summary["stopped"] = self._stop.is_set()
        with self._lock:
            self._busy = {"kind": "", "label": "", "done": 0, "total": 0}
        self._bridge.emit("cleaner:finished", summary)

    def _progress(self, label: str, done: int, total: int):
        with self._lock:
            self._busy.update(label=label, done=done, total=total)
            busy = dict(self._busy)
        self._bridge.emit("cleaner:busy", busy)

    def stop(self):
        self._stop.set()

    def analyze(self, ids: list[str] | None = None, elevated: bool = False) -> bool:
        return self._start("analyze", self._analyze, ids, bool(elevated))

    def clean(self, ids: list[str], exclude: dict | None = None) -> bool:
        return self._start("clean", self._clean, [str(i) for i in ids or []], exclude or {})

    def _select(self, ids) -> list[Rule]:
        self._build()
        with self._lock:
            rules = list(self._rules.values())
        if ids is None:
            checked = self.checked()
            return [r for r in rules if checked.get(r.id, r.default)]
        wanted = set(ids)
        return [r for r in rules if r.id in wanted]

    def _analyze(self, ids, elevated):
        rules = self._select(ids)
        own = [r for r in rules if not r.system]
        system = [r for r in rules if r.system]
        procs = processes()
        total = len(own) + len(system)
        for i, r in enumerate(own):
            if self._stop.is_set():
                break
            self._progress(r.app_name and f"{r.app_name} : {r.label}" or r.label, i, total)
            res = measure(r, procs, self._stop)
            with self._lock:
                self._results[r.id] = res
            self._bridge.emit("cleaner:measure", res)
        if system and not self._stop.is_set():
            self._measure_system(system, len(own), total, elevated)
        return {"total": total}

    def _measure_system(self, rules: list[Rule], offset: int, total: int, elevated: bool):
        names = [r.system for r in rules]
        by_name = {r.system: r for r in rules}
        seen = set()

        def progress(d):
            name = d.get("name")
            if name in by_name and d.get("phase") == "scan" and name not in seen:
                seen.add(name)
                self._progress(by_name[name].label, offset + len(seen) - 1, total)
            if d.get("phase") == "scanned" and name in by_name:
                self._emit_system(by_name[name], d, elevated)

        try:
            out = admin.run(volcache.__file__, "scan", {"names": names}, elevated=elevated,
                            progress=progress, stop=self._stop, timeout=1800)
        except PermissionError as e:
            self._bridge.emit("cleaner:notice", {"kind": "error", "text": str(e)})
            return
        except Exception as e:
            logger.error("Nettoyage : catégories de Windows")
            for r in rules:
                self._emit_system(r, {"error": str(e)}, elevated)
            return
        for name, d in (out.get("handlers") or {}).items():
            if name in by_name:
                self._emit_system(by_name[name], d, out.get("elevated", elevated))

    def _emit_system(self, rule: Rule, d: dict, elevated: bool):
        res = {"id": rule.id, "size": int(d.get("size") or 0), "count": 0, "items": [], "running": [],
               "hide": bool(d.get("hide")), "measured_elevated": bool(elevated)}
        if d.get("error"):
            res["error"] = d["error"]
            res["needs_admin"] = bool(d.get("admin"))
        with self._lock:
            self._results[rule.id] = res
        self._bridge.emit("cleaner:measure", res)

    def _clean(self, ids, exclude):
        rules = self._select(ids)
        # Corbeille d'abord : les téléchargements et raccourcis qui y partent restent récupérables
        rules.sort(key=lambda r: (r.special != "recycle_bin", bool(r.system), r.entries))
        own = [r for r in rules if not r.system]
        system = [r for r in rules if r.system]
        procs = processes()
        total = len(rules)
        freed = 0
        count = 0
        for i, r in enumerate(own):
            if self._stop.is_set():
                break
            self._progress(r.app_name and f"{r.app_name} : {r.label}" or r.label, i, total)
            res = clean(r, procs, set(exclude.get(r.id) or []), self._stop)
            freed += res["freed"]
            count += res["count"]
            self._bridge.emit("cleaner:cleaned", res)
            if not res.get("skipped"):
                after = measure(r, processes(), self._stop)
                with self._lock:
                    self._results[r.id] = after
                self._bridge.emit("cleaner:measure", after)
        if system and not self._stop.is_set():
            freed += self._purge_system(system, len(own), total)
        settings.set("cleaner_last", {"when": time.strftime("%Y-%m-%dT%H:%M:%S"), "freed": freed})
        logger.log(f"Nettoyage : {freed / 1e6:.1f} Mo libérés ({count} éléments).")
        return {"freed": freed, "count": count, "last": settings.get("cleaner_last")}

    def _purge_system(self, rules: list[Rule], offset: int, total: int) -> int:
        freed = 0
        by_name = {r.system: r for r in rules}
        user = [r.system for r in rules if not r.admin]
        elevated = [r.system for r in rules if r.admin]
        done = set()

        def progress(d):
            name = d.get("name")
            if name in by_name and d.get("phase") == "purge" and name not in done:
                done.add(name)
                self._progress(by_name[name].label, offset + len(done) - 1, total)

        for names, elev in ((user, False), (elevated, True)):
            if not names or self._stop.is_set():
                continue
            try:
                out = admin.run(volcache.__file__, "purge", {"names": names}, elevated=elev,
                                progress=progress, stop=self._stop, timeout=3 * 3600)
            except PermissionError as e:
                for n in names:
                    self._bridge.emit("cleaner:cleaned", {"id": by_name[n].id, "freed": 0, "count": 0,
                                                          "failed": 0, "skipped": str(e)})
                continue
            except Exception as e:
                logger.error("Nettoyage : catégories de Windows")
                for n in names:
                    self._bridge.emit("cleaner:cleaned", {"id": by_name[n].id, "freed": 0, "count": 0,
                                                          "failed": 1, "error": str(e)})
                continue
            for n, d in (out.get("handlers") or {}).items():
                if n not in by_name:
                    continue
                f = int(d.get("freed") or 0)
                freed += f
                res = {"id": by_name[n].id, "freed": f, "count": 0, "failed": 0}
                if d.get("error"):
                    res["error"] = d["error"]
                self._bridge.emit("cleaner:cleaned", res)
                after = {"id": by_name[n].id, "size": int(d.get("left") or 0), "count": 0, "items": [],
                         "running": [], "measured_elevated": elev}
                with self._lock:
                    self._results[by_name[n].id] = after
                self._bridge.emit("cleaner:measure", after)
        return freed


# ─────────────────────────────────────────────
#  Registre (regclean.py)
# ─────────────────────────────────────────────
class RegistryService:
    def __init__(self, data_dir):
        self._folder = os.path.join(str(data_dir), "cleaner", "registre")
        self._lock = threading.Lock()
        self._issues: dict[str, dict] = {}

    @staticmethod
    def rules() -> list[str]:
        v = settings.get("cleaner_registry_rules", None)
        if not isinstance(v, list):
            return list(regclean.RULE_IDS)
        return [r for r in v if r in regclean.RULE_IDS]

    def state(self) -> dict:
        return {"rules": [{"id": i, "label": l, "desc": d} for i, l, d in regclean.RULES],
                "enabled": self.rules(), "backups": self.backups(), "elevated": admin.is_elevated()}

    def set_rules(self, ids: list[str]) -> list[str]:
        ids = [r for r in regclean.RULE_IDS if r in set(ids or [])]
        settings.set("cleaner_registry_rules", ids)
        return ids

    def scan(self) -> dict:
        started = time.monotonic()
        issues = regclean.scan(self.rules())
        with self._lock:
            self._issues = {i["id"]: i for i in issues}
        return {"issues": issues, "seconds": round(time.monotonic() - started, 2)}

    def fix(self, ids: list[str]) -> dict:
        with self._lock:
            chosen = [self._issues[i] for i in ids or [] if i in self._issues]
        if not chosen:
            return {"fixed": [], "failed": [], "gone": []}
        backup = regclean.write_backup(chosen, self._folder)
        local = [i for i in chosen if not i["admin"]]
        elevated = [i for i in chosen if i["admin"]]
        out = {"fixed": [], "failed": [], "gone": [], "backup": backup}
        if local:
            r = regclean.fix_local(local)
            for k in ("fixed", "failed", "gone"):
                out[k] += r.get(k, [])
        if elevated:
            try:
                r = admin.run(regclean.__file__, "fix", {"issues": elevated}, elevated=True, timeout=600)
                for k in ("fixed", "failed", "gone"):
                    out[k] += r.get(k, [])
            except PermissionError as e:
                out["failed"] += [{"id": i["id"], "error": str(e)} for i in elevated]
                out["denied"] = True
            except Exception as e:
                logger.error("Registre : correction en administrateur")
                out["failed"] += [{"id": i["id"], "error": str(e)} for i in elevated]
        with self._lock:
            for i in out["fixed"] + out["gone"]:
                self._issues.pop(i, None)
        if not out["fixed"]:
            try:
                os.remove(backup)                 # rien n'a changé : sauvegarde inutile
            except OSError:
                pass
            out["backup"] = None
        logger.log(f"Registre : {len(out['fixed'])} entrée(s) corrigée(s)"
                   + (f", sauvegarde {os.path.basename(backup)}." if out["backup"] else "."))
        return out

    def backups(self) -> list[dict]:
        try:
            names = sorted((n for n in os.listdir(self._folder) if n.lower().endswith(".reg")), reverse=True)
        except OSError:
            return []
        out = []
        for n in names[:50]:
            p = os.path.join(self._folder, n)
            try:
                with open(p, encoding="utf-16") as f:
                    text = f.read()
                st = os.stat(p)
            except (OSError, UnicodeError):
                continue
            out.append({"path": p, "name": n, "size": st.st_size, "date": time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(st.st_mtime)), "keys": text.count("\n["),
                        "admin": "[HKEY_LOCAL_MACHINE" in text})
        return out

    def restore(self, path: str) -> dict:
        path = os.path.abspath(str(path or ""))
        if not inside(path, [_norm(self._folder)]) or not os.path.isfile(path):
            return {"error": "Sauvegarde introuvable."}
        b = next((x for x in self.backups() if _norm(x["path"]) == _norm(path)), None)
        try:
            if b and b["admin"]:
                admin.run(regclean.__file__, "restore", {"path": path}, elevated=True, timeout=300)
            else:
                r = regclean.restore_local(path)
                if r.get("error"):
                    return r
        except OSError as e:                      # PermissionError compris (fenêtre UAC refusée)
            return {"error": str(e)}
        logger.log(f"Registre : sauvegarde {os.path.basename(path)} restaurée.")
        return {"ok": True}

    def delete_backup(self, path: str) -> bool:
        path = os.path.abspath(str(path or ""))
        if inside(path, [_norm(self._folder)]) and path.lower().endswith(".reg"):
            try:
                os.remove(path)
                return True
            except OSError:
                pass
        return False

    def folder(self) -> str:
        os.makedirs(self._folder, exist_ok=True)
        return self._folder


# ─────────────────────────────────────────────
#  Démarrage (startup.py)
# ─────────────────────────────────────────────
class StartupService:
    def list(self, include_microsoft: bool = False) -> dict:
        out = {"programs": [], "tasks": [], "services": []}
        for key, fn in (("programs", startup.programs), ("tasks", startup.tasks),
                        ("services", lambda: startup.services(include_microsoft))):
            try:
                out[key] = fn()
            except Exception as e:
                logger.error(f"Démarrage : liste ({key}) indisponible")
                out[f"{key}_error"] = str(e)
        return out

    @staticmethod
    def icons(paths: list[str]) -> dict:
        from winutil import exe_icon
        return {p: exe_icon(p) for p in [str(x) for x in paths or []][:300] if p and os.path.isfile(p)}

    def act(self, payload: dict) -> dict:
        payload = {k: payload.get(k) for k in ("kind", "id", "op", "value")}
        needs_admin = payload["kind"] == "service"
        if payload["kind"] == "program":
            p = startup._find_program(payload["id"])
            needs_admin = bool(p and p["admin"])
        if not needs_admin or admin.is_elevated():
            try:
                res = startup.act(payload)
            except PermissionError:
                res = {"error": "denied"}
            except OSError as e:
                text = getattr(e, "strerror", None) or str(e)
                res = {"error": "denied" if "refus" in text.lower() or "denied" in text.lower() else text}
            if res.get("error") != "denied":
                return res
        try:
            return admin.run(startup.__file__, "act", payload, elevated=True, timeout=120)
        except OSError as e:
            return {"error": str(e)}


# ─────────────────────────────────────────────
#  « Qu'est-ce que c'est ? » (Ollama)
# ─────────────────────────────────────────────
EXPLAIN_PROMPT = (
    "Tu aides quelqu'un à décider s'il garde un élément de son PC Windows. En français, en 3 à 5 phrases "
    "courtes et sans titre : dis ce qu'est probablement cet élément (logiciel, éditeur, rôle), s'il est utile "
    "et ce qui se passe si on le désactive ou le supprime. Si tu ne le reconnais pas, dis-le simplement et "
    "explique ce que les informations permettent de deviner, sans inventer. Ne commence pas par « Voici »."
)


class ExplainService:
    def __init__(self, bridge, chat):
        self._bridge = bridge
        self._chat = chat
        self._stops: dict[str, threading.Event] = {}

    def model(self) -> str:
        models = self._chat.models if self._chat else []
        wanted = (settings.get("cleaner_model", ""), settings.get("files_model", ""), settings.get("rag_model", ""),
                  settings.get("assistant_model", ""), settings.get("last_model", ""))
        return next((m for m in wanted if m and m in models), models[0] if models else "")

    def explain(self, key: str, facts: dict) -> dict:
        model = self.model()
        if not model or not self._chat or not self._chat.available:
            return {"error": "Ollama ne répond pas."}
        self.stop(key)
        stop = self._stops[key] = threading.Event()
        lines = [f"{k} : {v}" for k, v in (facts or {}).items() if v not in (None, "", [])][:14]
        threading.Thread(target=self._run, args=(key, model, "\n".join(lines), stop), daemon=True,
                         name="cleaner-explain").start()
        return {"model": model}

    def stop(self, key: str):
        ev = self._stops.pop(key, None)
        if ev:
            ev.set()

    def _run(self, key, model, facts, stop):
        import llm
        from chat import keep_alive, num_ctx
        text = ""
        try:
            stream = llm.chat("Nettoyage : explication", model=model, stream=True, think=False, stop=stop,
                              messages=[{"role": "system", "content": EXPLAIN_PROMPT},
                                        {"role": "user", "content": facts}],
                              options={"temperature": 0.2, "num_ctx": num_ctx()}, keep_alive=keep_alive())
            for chunk in stream:
                if stop.is_set():
                    break
                delta = chunk.message.content or ""
                if delta:
                    text += delta
                    self._bridge.emit("cleaner:explain", {"key": key, "text": text})
            self._bridge.emit("cleaner:explain", {"key": key, "text": text, "done": True})
        except Exception as e:
            logger.error("Nettoyage : explication par Ollama")
            self._bridge.emit("cleaner:explain", {"key": key, "text": text, "done": True, "error": str(e)})
        finally:
            if self._stops.get(key) is stop:
                self._stops.pop(key, None)
