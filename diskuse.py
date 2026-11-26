"""
diskuse.py – Section Nettoyage, onglets Espace disque et Doublons.

Espace disque : parcours d'un lecteur ou d'un dossier, taille de chaque
dossier (on descend de dossier en dossier, du plus gros au plus petit),
répartition par type de fichier et plus gros fichiers. Les petits dossiers
(moins de PRUNE_BELOW) ne gardent pas le détail de leurs sous-dossiers, relu
à la demande : la mémoire reste modeste même pour un disque entier.

Doublons : fichiers au contenu identique (même taille, puis même début et
fin, puis même empreinte complète). Les liens physiques (un seul fichier sous
deux noms) ne comptent pas ; les fichiers OneDrive en ligne seulement ne sont
pas lus (ce serait les télécharger).

Liens et jonctions ne sont jamais suivis. Ce qui est supprimé part à la corbeille.
"""

import hashlib
import heapq
import os
import shutil
import stat
import string
import threading
import time
from ctypes import windll

from engine import logger
from files import CATEGORY_LABELS, ONLINE_ONLY, _category

PRUNE_BELOW = 8 << 20        # dossiers plus petits : sous-dossiers relus à la demande
TOP_FILES = 100
CHILDREN_MAX = 300
EMIT_EVERY = 0.4
PARTIAL = 64 << 10           # doublons : début et fin comparés d'abord
BLOCK = 1 << 20
REPARSE = stat.FILE_ATTRIBUTE_REPARSE_POINT
DRIVE_TYPES = {2: "removable", 3: "fixed", 4: "network", 5: "cdrom", 6: "ramdisk"}


def drives() -> list[dict]:
    out = []
    mask = windll.kernel32.GetLogicalDrives()
    for i, letter in enumerate(string.ascii_uppercase):
        if not mask >> i & 1:
            continue
        root = f"{letter}:\\"
        kind = DRIVE_TYPES.get(windll.kernel32.GetDriveTypeW(root), "")
        if kind not in ("fixed", "removable"):
            continue
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        label = (windll.kernel32 and _volume_label(root)) or ("Disque local" if kind == "fixed" else "Lecteur amovible")
        out.append({"root": root, "label": label, "kind": kind, "total": usage.total, "free": usage.free,
                    "used": usage.total - usage.free})
    return out


def _volume_label(root: str) -> str:
    import ctypes
    buf = ctypes.create_unicode_buffer(261)
    if windll.kernel32.GetVolumeInformationW(root, buf, 261, None, None, None, None, 0):
        return buf.value
    return ""


def _skip(entry) -> bool:
    try:
        if entry.is_symlink() or entry.is_junction():
            return True
        return bool(entry.stat(follow_symlinks=False).st_file_attributes & REPARSE)
    except OSError:
        return True


# ─────────────────────────────────────────────
#  Espace disque
# ─────────────────────────────────────────────
class DiskScan:
    def __init__(self, root: str, bridge):
        self.root = os.path.abspath(root)
        self._bridge = bridge
        self.cancel = threading.Event()
        self.done = False
        self.dirs: dict[str, list] = {}          # chemin → [taille, fichiers, sous-dossiers (chemins) | None]
        self.cloud = [0, 0]                      # fichiers en ligne seulement : nombre, taille
        self.errors = 0
        self.files = 0
        self.size = 0
        self.cats: dict[str, list[int]] = {}
        self.largest: list = []
        self.started = time.monotonic()
        self.current = ""
        self.thread = threading.Thread(target=self._run, daemon=True, name="disk-scan")

    def _run(self):
        try:
            self._walk()
        except Exception:
            logger.error("Espace disque : parcours interrompu")
        self.done = True
        self._emit()

    def _walk(self):
        last = time.monotonic()
        # Parcours en profondeur, chaque dossier refermé après ses sous-dossiers
        stack = [("enter", self.root)]
        pending: dict[str, list] = {}           # dossier ouvert → [taille propre, fichiers, sous-dossiers]
        while stack and not self.cancel.is_set():
            op, path = stack.pop()
            if op == "exit":
                own, count, children = pending.pop(path)
                total = own + sum(self.dirs[c][0] for c in children if c in self.dirs)
                files = count + sum(self.dirs[c][1] for c in children if c in self.dirs)
                if total < PRUNE_BELOW and path != self.root:
                    for c in children:
                        self._drop(c)
                    children = None
                self.dirs[path] = [total, files, children]
                continue
            self.current = path
            own = count = 0
            children = []
            try:
                it = os.scandir(path)
            except OSError:
                self.errors += 1
                self.dirs[path] = [0, 0, []]
                continue
            with it:
                for e in it:
                    if _skip(e):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            children.append(e.path)
                            continue
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        self.errors += 1
                        continue
                    if st.st_file_attributes & ONLINE_ONLY:
                        self.cloud[0] += 1
                        self.cloud[1] += st.st_size
                        continue
                    n = st.st_size
                    own += n
                    count += 1
                    cat = self.cats.setdefault(_category(e.name), [0, 0])
                    cat[0] += 1
                    cat[1] += n
                    item = (n, e.path)
                    if len(self.largest) < TOP_FILES:
                        heapq.heappush(self.largest, item)
                    elif item > self.largest[0]:
                        heapq.heapreplace(self.largest, item)
            self.files += count
            self.size += own
            pending[path] = [own, count, children]
            stack.append(("exit", path))
            stack.extend(("enter", c) for c in reversed(children))
            if time.monotonic() - last >= EMIT_EVERY:
                last = time.monotonic()
                self._emit()

    def _drop(self, path: str):
        entry = self.dirs.pop(path, None)
        if entry and entry[2]:
            for c in entry[2]:
                self._drop(c)

    def summary(self) -> dict:
        return {
            "root": self.root, "done": self.done, "cancelled": self.cancel.is_set(), "files": self.files,
            "size": self.size, "errors": self.errors, "cloud": {"count": self.cloud[0], "size": self.cloud[1]},
            "current": "" if self.done else self.current, "seconds": round(time.monotonic() - self.started, 1),
            "categories": sorted(({"key": k, "label": CATEGORY_LABELS[k], "count": c, "size": s}
                                  for k, (c, s) in self.cats.items()), key=lambda c: -c["size"]),
        }

    def _emit(self):
        self._bridge.emit("disk:scan", self.summary())

    def children(self, path: str) -> dict:
        """Sous-dossiers (taille connue) et fichiers d'un dossier, du plus gros au plus petit."""
        path = os.path.abspath(path)
        entry = self.dirs.get(path)
        subdirs = []
        if entry and entry[2] is not None:
            for c in entry[2]:
                d = self.dirs.get(c)
                if d:
                    subdirs.append({"path": c, "name": os.path.basename(c), "size": d[0], "files": d[1],
                                    "dir": True, "detailed": d[2] is not None})
        else:
            # Petit dossier (détail non gardé) : relu maintenant
            sub = DiskScan(path, _NullBridge())
            sub._walk()
            for c in (sub.dirs.get(path) or [0, 0, []])[2] or []:
                d = sub.dirs.get(c)
                if d:
                    subdirs.append({"path": c, "name": os.path.basename(c), "size": d[0], "files": d[1],
                                    "dir": True, "detailed": False})
        files = []
        try:
            with os.scandir(path) as it:
                for e in it:
                    if _skip(e):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            continue
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    files.append({"path": e.path, "name": e.name, "size": st.st_size, "dir": False,
                                  "cloud": bool(st.st_file_attributes & ONLINE_ONLY), "modified": st.st_mtime})
        except OSError:
            pass
        items = sorted(subdirs + files, key=lambda x: -x["size"])
        total = entry[0] if entry else sum(i["size"] for i in items if not i.get("cloud"))
        return {"path": path, "size": total, "items": items[:CHILDREN_MAX], "more": max(0, len(items) - CHILDREN_MAX),
                "parent": os.path.dirname(path) if path.rstrip("\\") != self.root.rstrip("\\") else None}

    def largest_files(self) -> list[dict]:
        return [{"path": p, "name": os.path.basename(p), "size": s} for s, p in sorted(self.largest, reverse=True)
                if os.path.exists(p)]

    def forget(self, path: str, size: int):
        """Élément supprimé : tailles des dossiers parents mises à jour."""
        path = os.path.abspath(path)
        self.dirs.pop(path, None)
        parent = os.path.dirname(path)
        while True:
            entry = self.dirs.get(parent)
            if entry:
                entry[0] = max(0, entry[0] - size)
                if entry[2] and path in entry[2]:
                    entry[2].remove(path)
            if parent.rstrip("\\") == self.root.rstrip("\\") or os.path.dirname(parent) == parent:
                break
            path, parent = parent, os.path.dirname(parent)
        self.size = max(0, self.size - size)
        self.largest = [x for x in self.largest if x[1] != path]
        heapq.heapify(self.largest)


class _NullBridge:
    def emit(self, *_):
        pass


# ─────────────────────────────────────────────
#  Doublons
# ─────────────────────────────────────────────
def default_folders() -> list[str]:
    home = os.environ.get("USERPROFILE", "")
    out = []
    for name in ("Desktop", "Documents", "Downloads", "Pictures", "Videos", "Music", "OneDrive"):
        p = os.path.join(home, name)
        if os.path.isdir(p):
            out.append(p)
    return out


def _digest(path: str, partial: bool) -> str | None:
    h = hashlib.blake2b(digest_size=20)
    try:
        with open(path, "rb") as f:
            if partial:
                h.update(f.read(PARTIAL))
                size = os.fstat(f.fileno()).st_size
                if size > 2 * PARTIAL:
                    f.seek(-PARTIAL, os.SEEK_END)
                    h.update(f.read(PARTIAL))
            else:
                while block := f.read(BLOCK):
                    h.update(block)
    except OSError:
        return None
    return h.hexdigest()


class DuplicateSearch:
    def __init__(self, folders: list[str], min_size: int, bridge):
        self.folders = [os.path.abspath(f) for f in folders if os.path.isdir(f)]
        self.min_size = max(1, int(min_size))
        self._bridge = bridge
        self.cancel = threading.Event()
        self.done = False
        self.groups: list[dict] = []
        self.phase = "list"
        self.scanned = 0
        self.hashed = 0
        self.to_hash = 0
        self.started = time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True, name="duplicates")

    def summary(self, groups: bool = False) -> dict:
        out = {"done": self.done, "cancelled": self.cancel.is_set(), "phase": self.phase, "scanned": self.scanned,
               "hashed": self.hashed, "to_hash": self.to_hash, "folders": self.folders,
               "seconds": round(time.monotonic() - self.started, 1), "count": len(self.groups),
               "wasted": sum(g["size"] * (len(g["files"]) - 1) for g in self.groups)}
        if groups:
            out["groups"] = self.groups
        return out

    def _emit(self, final=False):
        self._bridge.emit("dupes:progress", self.summary(groups=final))

    def _run(self):
        try:
            self._search()
        except Exception:
            logger.error("Doublons : recherche interrompue")
        self.done = True
        self._emit(final=True)

    def _search(self):
        last = time.monotonic()
        by_size: dict[int, list] = {}
        seen_dirs = set()
        stack = list(self.folders)
        while stack and not self.cancel.is_set():
            folder = stack.pop()
            key = os.path.normcase(folder)
            if key in seen_dirs:
                continue
            seen_dirs.add(key)
            try:
                it = os.scandir(folder)
            except OSError:
                continue
            with it:
                for e in it:
                    if _skip(e):
                        continue
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                            continue
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_size < self.min_size or st.st_file_attributes & ONLINE_ONLY:
                        continue
                    self.scanned += 1
                    by_size.setdefault(st.st_size, []).append((e.path, st.st_mtime))
            if time.monotonic() - last > EMIT_EVERY:
                last = time.monotonic()
                self._emit()
        candidates = {s: f for s, f in by_size.items() if len(f) > 1}
        self.phase = "hash"
        self.to_hash = sum(len(f) for f in candidates.values())
        groups = []
        for size, files in sorted(candidates.items(), key=lambda kv: -kv[0]):
            if self.cancel.is_set():
                break
            # Liens physiques : même fichier, compté une fois
            unique, inodes = [], set()
            for path, mtime in files:
                try:
                    st = os.stat(path)
                    ident = (st.st_dev, st.st_ino)
                except OSError:
                    continue
                if st.st_ino and ident in inodes:
                    continue
                inodes.add(ident)
                unique.append((path, mtime))
            for partial in (True, False):
                buckets: dict[str, list] = {}
                for path, mtime in unique:
                    if self.cancel.is_set():
                        break
                    d = _digest(path, partial)
                    if d:
                        buckets.setdefault(d, []).append((path, mtime))
                unique = [f for b in buckets.values() if len(b) > 1 for f in b]
                if partial and size <= 2 * PARTIAL:
                    break                         # tout le fichier déjà comparé
                if not unique:
                    break
            if partial is False or size <= 2 * PARTIAL:
                for b in buckets.values():
                    if len(b) > 1:
                        b.sort(key=lambda f: f[1])
                        groups.append({"size": size, "files": [{"path": p, "modified": m} for p, m in b]})
            self.hashed += len(files)
            if time.monotonic() - last > EMIT_EVERY:
                last = time.monotonic()
                self.groups = sorted(groups, key=lambda g: -g["size"] * (len(g["files"]) - 1))
                self._emit()
        self.groups = sorted(groups, key=lambda g: -g["size"] * (len(g["files"]) - 1))


# ─────────────────────────────────────────────
#  Service
# ─────────────────────────────────────────────
class DiskService:
    def __init__(self, bridge):
        self._bridge = bridge
        self._lock = threading.Lock()
        self.scan: DiskScan | None = None
        self.dupes: DuplicateSearch | None = None

    def drives(self) -> list[dict]:
        return drives()

    def start(self, root: str) -> dict:
        root = os.path.abspath(str(root or ""))
        if not os.path.isdir(root):
            return {"error": "Dossier introuvable."}
        with self._lock:
            if self.scan:
                self.scan.cancel.set()
            self.scan = DiskScan(root, self._bridge)
            self.scan.thread.start()
            return self.scan.summary()

    def stop(self):
        if self.scan:
            self.scan.cancel.set()

    def state(self) -> dict | None:
        return self.scan.summary() if self.scan else None

    def children(self, path: str) -> dict:
        if not self.scan:
            return {"error": "Aucune analyse."}
        return self.scan.children(str(path or self.scan.root))

    def largest(self) -> list[dict]:
        return self.scan.largest_files() if self.scan else []

    def recycle(self, paths: list[str]) -> dict:
        from winutil import recycle
        gone, failed = [], []
        for p in paths or []:
            p = str(p)
            size = 0
            try:
                st = os.stat(p, follow_symlinks=False)
                size = st.st_size if not stat.S_ISDIR(st.st_mode) else (
                    self.scan.dirs.get(os.path.abspath(p), [0])[0] if self.scan else 0)
            except OSError:
                pass
            recycle(p, warn_permanent=True)
            if os.path.lexists(p):
                failed.append(p)
            else:
                gone.append(p)
                if self.scan:
                    self.scan.forget(p, size)
                if self.dupes:
                    for g in self.dupes.groups:
                        g["files"] = [f for f in g["files"] if f["path"] != p]
                    self.dupes.groups = [g for g in self.dupes.groups if len(g["files"]) > 1]
        if gone:
            logger.log(f"Nettoyage : {len(gone)} élément(s) mis à la corbeille.")
        return {"gone": gone, "failed": failed}

    def dupes_start(self, folders: list[str], min_size: int) -> dict:
        with self._lock:
            if self.dupes:
                self.dupes.cancel.set()
            self.dupes = DuplicateSearch([str(f) for f in folders or []] or default_folders(), min_size,
                                         self._bridge)
            self.dupes.thread.start()
            return self.dupes.summary()

    def dupes_stop(self):
        if self.dupes:
            self.dupes.cancel.set()

    def dupes_state(self) -> dict:
        if not self.dupes:
            return {"folders": default_folders(), "idle": True}
        return self.dupes.summary(groups=True)
