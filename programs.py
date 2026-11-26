"""
programs.py – Section Nettoyage, onglet Programmes : les applications
installées (comme « Applications installées » de Windows), leur
désinstallation, et les mises à jour disponibles par winget (le gestionnaire
de paquets de Windows), installées sans passer par chaque site d'éditeur.

Programmes classiques : clés Uninstall (HKLM, HKLM 32 bits, HKCU), sans les
composants système ni les mises à jour. Applications du Microsoft Store :
Get-AppxPackage, celles qui ont une entrée dans le menu Démarrer.
"""

import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime

import regclean
from engine import logger
from startup import file_info
from winutil import exe_icon

CREATE_NO_WINDOW = 0x08000000
WINGET_TIMEOUT = 120
UNINSTALL_WAIT = 3 * 3600


# ─────────────────────────────────────────────
#  Programmes installés
# ─────────────────────────────────────────────
def _icon_path(vals: dict) -> str:
    icon = vals.get("DisplayIcon")
    if isinstance(icon, str) and icon.strip():
        path = regclean._normalize(icon.split(",")[0])
        if os.path.isfile(path):
            return path
    target = regclean.command_target(vals.get("UninstallString") or "") if isinstance(
        vals.get("UninstallString"), str) else None
    loc = vals.get("InstallLocation")
    if isinstance(loc, str) and loc.strip() and os.path.isdir(regclean._normalize(loc)):
        exes = [f for f in os.listdir(regclean._normalize(loc)) if f.lower().endswith(".exe")
                and "unins" not in f.lower()]
        if len(exes) == 1:
            return os.path.join(regclean._normalize(loc), exes[0])
    return target if target and os.path.isfile(target) else ""


def _date(v) -> str:
    if isinstance(v, str) and re.fullmatch(r"\d{8}", v.strip()):
        v = v.strip()
        return f"{v[:4]}-{v[4:6]}-{v[6:]}"
    return ""


def installed() -> list[dict]:
    seen = {}
    for hive, path in regclean.UNINSTALL:
        for sub in regclean.subkeys(hive, path):
            key = f"{path}\\{sub}"
            vals = {n: d for n, d, _ in regclean.values(hive, key)}
            name = vals.get("DisplayName")
            if not isinstance(name, str) or not name.strip():
                continue
            if vals.get("SystemComponent") == 1 or vals.get("ParentKeyName") or vals.get("ReleaseType") in (
                    "Update", "Hotfix", "Security Update", "Update Rollup", "Service Pack"):
                continue
            uninstall = vals.get("UninstallString") if isinstance(vals.get("UninstallString"), str) else ""
            quiet = vals.get("QuietUninstallString") if isinstance(vals.get("QuietUninstallString"), str) else ""
            if not uninstall and not quiet:
                continue
            size = vals.get("EstimatedSize")
            entry = {
                "kind": "win32", "id": f"{hive}|{key}", "name": name.strip(),
                "publisher": str(vals.get("Publisher") or "").strip(),
                "version": str(vals.get("DisplayVersion") or "").strip(),
                "size": int(size) * 1024 if isinstance(size, int) and size > 0 else 0,
                "date": _date(vals.get("InstallDate")), "location": str(vals.get("InstallLocation") or ""),
                "uninstall": uninstall or quiet, "modify": not vals.get("NoModify") and bool(vals.get("ModifyPath")),
                "msi": bool(regclean.GUID_RE.match(sub)) and "msiexec" in (uninstall or "").lower(),
                "scope": "user" if hive == "HKCU" else "machine", "icon_path": _icon_path(vals),
            }
            if not entry["date"]:
                try:
                    import winreg
                    with regclean._open(hive, key) as k:
                        t = winreg.QueryInfoKey(k)[2]
                    entry["date"] = datetime.fromtimestamp(t / 1e7 - 11644473600).strftime("%Y-%m-%d")
                except OSError:
                    pass
            dedupe = (entry["name"].lower(), entry["version"])
            if dedupe in seen:                     # même programme dans deux vues du registre
                continue
            seen[dedupe] = entry
    return list(seen.values())


STORE_SCRIPT = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$start = @{}
Get-StartApps | ForEach-Object { $fam = ($_.AppID -split '!')[0]; if (-not $start.ContainsKey($fam)) { $start[$fam] = $_.Name } }
Get-AppxPackage | Where-Object { -not $_.IsFramework -and -not $_.NonRemovable -and $_.SignatureKind -ne 'System' -and $start.ContainsKey($_.PackageFamilyName) } |
  ForEach-Object { [pscustomobject]@{ name = $start[$_.PackageFamilyName]; full = $_.PackageFullName; family = $_.PackageFamilyName;
    version = $_.Version; publisher = $_.Publisher; location = $_.InstallLocation; date = $(try { (Get-Item $_.InstallLocation).CreationTime.ToString('yyyy-MM-dd') } catch { '' }) } } |
  ConvertTo-Json -Compress
"""


def _powershell(script: str, timeout: float = 60) -> str:
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-Command", script], capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=timeout)
    if r.returncode != 0:
        raise OSError(r.stderr.decode("utf-8", "replace").strip() or "PowerShell a échoué")
    return r.stdout.decode("utf-8", "replace")


def _publisher(cn: str) -> str:
    m = re.search(r"(?:^|,\s*)O=([^,]+)", cn or "") or re.search(r"CN=([^,]+)", cn or "")
    name = (m.group(1) if m else "").strip().strip('"')
    return "" if re.fullmatch(r"[0-9A-F-]{36}", name or "", re.I) else name


def store_apps() -> list[dict]:
    try:
        out = _powershell(STORE_SCRIPT).strip()
    except (OSError, subprocess.TimeoutExpired):
        logger.warning("Programmes : liste des applications du Store indisponible.")
        return []
    if not out:
        return []
    data = json.loads(out)
    if isinstance(data, dict):
        data = [data]
    return [{"kind": "store", "id": f"store|{d['full']}", "name": d["name"], "publisher": _publisher(d["publisher"]),
             "version": str(d.get("version") or ""), "size": 0, "date": d.get("date") or "",
             "location": d.get("location") or "", "package": d["full"], "family": d["family"], "scope": "user",
             "icon_path": ""} for d in data if d.get("name")]


def icons(paths: list[str]) -> dict:
    return {p: exe_icon(p) for p in paths if p and os.path.isfile(p)}


# ─────────────────────────────────────────────
#  Désinstallation
# ─────────────────────────────────────────────
def split_command(cmd: str) -> tuple[str, str]:
    """Ligne de commande → (exécutable, paramètres), pour ShellExecute."""
    cmd = cmd.strip()
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        return cmd[1:end], cmd[end + 1:].strip()
    target = regclean.command_target(cmd, hosts=False)
    if target and cmd.lower().startswith(target.lower()):
        return target, cmd[len(target):].strip()
    exe, _, rest = cmd.partition(" ")
    return exe, rest.strip()


def uninstall(entry: dict) -> dict:
    """Lance le désinstalleur du programme et attend sa fin."""
    if entry["kind"] == "store":
        try:
            _powershell(f"Remove-AppxPackage -Package '{entry['package']}'", timeout=600)
        except (OSError, subprocess.TimeoutExpired) as e:
            return {"error": str(e)}
        return {"ok": True}
    cmd = entry.get("uninstall") or ""
    if not cmd:
        return {"error": "Ce programme n'indique pas comment le désinstaller."}
    exe, params = split_command(os.path.expandvars(cmd))
    if entry.get("msi") and "/i" in params.lower().split():
        params = re.sub(r"(?i)/i(?=\s*\{)", "/X", params)        # « modifier » → « supprimer »
    ok = _shell_wait(exe, params)
    return {"ok": True} if ok else {"error": "Le désinstalleur n'a pas pu être lancé."}


def _shell_wait(exe: str, params: str) -> bool:
    """ShellExecuteEx (le désinstalleur demande lui-même l'élévation) puis attente."""
    import ctypes
    import admin
    info = admin.SHELLEXECUTEINFOW(cbSize=ctypes.sizeof(admin.SHELLEXECUTEINFOW),
                                   fMask=admin.SEE_MASK_NOCLOSEPROCESS | admin.SEE_MASK_NOASYNC,
                                   lpVerb="open", lpFile=exe, lpParameters=params or None, nShow=1)
    if not admin.shell32.ShellExecuteExW(ctypes.byref(info)):
        return False
    if info.hProcess:
        admin.kernel32.WaitForSingleObject(info.hProcess, UNINSTALL_WAIT * 1000)
        admin.kernel32.CloseHandle(info.hProcess)
    return True


# ─────────────────────────────────────────────
#  Mises à jour (winget)
# ─────────────────────────────────────────────
def _winget(args: list[str], timeout: float = WINGET_TIMEOUT) -> str:
    r = subprocess.run(["winget", *args, "--accept-source-agreements", "--disable-interactivity"],
                       capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=timeout)
    return r.stdout.decode("utf-8", "replace")


def parse_table(text: str) -> list[dict]:
    """Tableau de winget (colonnes alignées sous un en-tête souligné de tirets)."""
    lines = [l.rstrip("\r") for l in text.replace("\r\n", "\n").split("\n")]
    # Barres de progression réécrites avec \r : seul le dernier état compte
    lines = [l.split("\r")[-1] for l in lines]
    for i, line in enumerate(lines):
        if i and re.fullmatch(r"-{10,}", line.strip()):
            header = lines[i - 1]
            break
    else:
        return []
    starts = [m.start() for m in re.finditer(r"\S+", header)]
    names = [header[s:e].strip() for s, e in zip(starts, starts[1:] + [len(header) + 200])]
    rows = []
    for line in lines[i + 1:]:
        if not line.strip() or re.match(r"^\d+ (mises?|upgrades?|paquets?|packages?)", line.strip(), re.I):
            break
        cells = [line[s:e].strip() for s, e in zip(starts, starts[1:] + [len(line) + 200])]
        if len(cells) == len(names) and cells[1]:
            rows.append(dict(zip(names, cells)))
    return rows


def updates() -> list[dict]:
    """[{name, id, version, available, source}] ; [] si winget manque."""
    try:
        text = _winget(["upgrade", "--include-unknown"])
    except (OSError, subprocess.TimeoutExpired):
        return []
    out = []
    for row in parse_table(text):
        vals = list(row.values())
        if len(vals) < 4:
            continue
        out.append({"name": vals[0].rstrip("…").strip(), "truncated": vals[0].endswith("…"), "id": vals[1],
                    "version": vals[2], "available": vals[3], "source": vals[4] if len(vals) > 4 else ""})
    return out


PERCENT = re.compile(r"(\d{1,3})\s*%")
SIZE = re.compile(r"([\d.,]+)\s*([KMG]B|[KMG]o)\s*/\s*([\d.,]+)\s*([KMG]B|[KMG]o)", re.I)


def upgrade(package_id: str, progress, stop: threading.Event | None = None) -> dict:
    """winget upgrade d'un paquet ; progress({percent, line}). L'installateur peut
    afficher une fenêtre UAC."""
    if not re.fullmatch(r"[\w.+-]+", package_id or ""):
        return {"error": "Identifiant de paquet invalide."}
    args = ["winget", "upgrade", "--id", package_id, "--exact", "--silent", "--include-unknown",
            "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity"]
    try:
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                creationflags=CREATE_NO_WINDOW)
    except OSError as e:
        return {"error": f"winget introuvable : {e}"}
    buf = b""
    last = ""
    lines = []
    while True:
        chunk = proc.stdout.read1(4096) if hasattr(proc.stdout, "read1") else proc.stdout.read(256)
        if not chunk:
            break
        buf += chunk
        parts = re.split(rb"[\r\n]", buf)
        buf = parts.pop()
        for raw in parts:
            line = raw.decode("utf-8", "replace").strip()
            if not line or re.fullmatch(r"[-\\|/]", line):
                continue
            m = PERCENT.search(line)
            if line != last:
                last = line
                if not m and not SIZE.search(line):
                    lines.append(line)
                progress({"percent": int(m.group(1)) if m else None, "line": _clean_line(line)})
        if stop is not None and stop.is_set():
            proc.kill()
            break
    code = proc.wait()
    text = "\n".join(lines[-12:])
    if stop is not None and stop.is_set():
        return {"error": "Arrêté.", "log": text}
    if code != 0:
        return {"error": _winget_error(code, lines), "code": code, "log": text}
    return {"ok": True, "log": text}


def _clean_line(line: str) -> str:
    return re.sub(r"[█▒░■□▌▐]+", "", line).strip()


def _winget_error(code: int, lines: list[str]) -> str:
    known = {0x8A15002B: "Aucune mise à jour applicable (déjà à jour ?).",
             0x8A150011: "Le programme d'installation a échoué.",
             0x8A15010C: "Mise à jour bloquée par une épingle winget.",
             0x8A150056: "Le programme doit être fermé avant sa mise à jour.",
             0x8A150101: "Le programme d'installation a été annulé.",
             0x8A150109: "Redémarrage nécessaire pour terminer l'installation."}
    msg = known.get(code & 0xFFFFFFFF)
    if msg:
        return msg
    tail = [l for l in lines if l and not PERCENT.search(l)]
    return tail[-1] if tail else f"winget a échoué (code {code & 0xFFFFFFFF:#x})."


def match_updates(programs: list[dict], ups: list[dict]) -> None:
    """Rattache chaque mise à jour au programme du même nom (winget tronque les longs noms)."""
    def norm(s):
        return re.sub(r"[^a-z0-9]+", "", (s or "").lower())
    for up in ups:
        n = norm(up["name"])
        best = None
        for p in programs:
            pn = norm(p["name"])
            if pn == n or (up.get("truncated") and pn.startswith(n)) or (up["version"] and p["version"] ==
                                                                          up["version"] and n and n in pn):
                best = p
                break
        if best is not None:
            best["update"] = {"id": up["id"], "available": up["available"], "version": up["version"]}
            up["program"] = best["id"]


# ─────────────────────────────────────────────
#  Service
# ─────────────────────────────────────────────
class ProgramsService:
    def __init__(self, bridge):
        self._bridge = bridge
        self._lock = threading.Lock()
        self._list: dict[str, dict] = {}
        self._updates: list[dict] = []
        self._upgrading: dict[str, threading.Event] = {}
        self._queue: list[str] = []
        self._worker: threading.Thread | None = None

    def list(self) -> dict:
        progs = installed() + store_apps()
        with self._lock:
            ups = [dict(u) for u in self._updates]
        match_updates(progs, ups)
        with self._lock:
            self._list = {p["id"]: p for p in progs}
        return {"programs": progs, "updates": ups, "upgrading": list(self._upgrading)}

    def icons(self, paths: list[str]) -> dict:
        return icons([str(p) for p in paths or []][:400])

    def check_updates(self) -> dict:
        ups = updates()
        with self._lock:
            self._updates = ups
            progs = [dict(p) for p in self._list.values()]
        match_updates(progs, ups)
        return {"updates": ups, "checked": time.strftime("%Y-%m-%dT%H:%M:%S"), "winget": _has_winget()}

    def uninstall(self, pid: str) -> dict:
        with self._lock:
            entry = self._list.get(pid)
        if not entry:
            return {"error": "Programme introuvable : actualisez la liste."}
        logger.log(f"Programmes : désinstallation de {entry['name']}.")
        res = uninstall(entry)
        res["gone"] = not any(p["id"] == pid for p in (installed() if entry["kind"] == "win32" else store_apps()))
        return res

    def upgrade(self, ids: list[str]) -> bool:
        with self._lock:
            for i in ids:
                if i not in self._queue and i not in self._upgrading:
                    self._queue.append(i)
            if self._worker and self._worker.is_alive():
                return True
            self._worker = threading.Thread(target=self._upgrade_loop, daemon=True, name="programs-upgrade")
            self._worker.start()
        return True

    def stop_upgrade(self, package_id: str | None = None):
        with self._lock:
            if package_id is None:
                self._queue.clear()
                for ev in self._upgrading.values():
                    ev.set()
            else:
                if package_id in self._queue:
                    self._queue.remove(package_id)
                if package_id in self._upgrading:
                    self._upgrading[package_id].set()

    def _upgrade_loop(self):
        while True:
            with self._lock:
                if not self._queue:
                    return
                pid = self._queue.pop(0)
                stop = self._upgrading[pid] = threading.Event()
            self._bridge.emit("programs:upgrade", {"id": pid, "phase": "start", "queued": list(self._queue)})
            res = upgrade(pid, lambda d: self._bridge.emit("programs:upgrade", {"id": pid, "phase": "progress", **d}),
                          stop)
            with self._lock:
                self._upgrading.pop(pid, None)
                if res.get("ok"):
                    self._updates = [u for u in self._updates if u["id"] != pid]
            logger.log(f"Programmes : mise à jour de {pid} " + ("terminée." if res.get("ok") else
                                                                 f"impossible : {res.get('error')}"))
            self._bridge.emit("programs:upgrade", {"id": pid, "phase": "done", **res, "queued": list(self._queue)})


def _has_winget() -> bool:
    import shutil
    return bool(shutil.which("winget"))
