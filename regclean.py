"""
regclean.py – Section Nettoyage, onglet Registre : les entrées du registre
qui désignent un fichier, un programme ou une classe qui n'existent plus
(programmes désinstallés, raccourcis d'applications, polices, sons, règles du
pare-feu, services…), comme les règles du nettoyeur de registre de CCleaner.

Prudence avant tout : une entrée n'est signalée que si le fichier visé est
sûrement absent — chemin complet sur un disque fixe local (un lecteur amovible
ou réseau peut juste être débranché), lu sans ambiguïté dans la commande.
Chaque correction est précédée d'une sauvegarde (fichier .reg, réimportable
depuis la section ou par un double clic).

Microsoft rappelle qu'un nettoyage du registre n'accélère pas Windows : il
retire des restes, rien de plus.

Les entrées de HKEY_LOCAL_MACHINE, les règles du pare-feu et les services ne
se corrigent qu'en administrateur : ce module se relance alors élevé
(`admin.run(regclean.py fix …)`), refait l'analyse et ne corrige que les
entrées demandées qu'il retrouve. Bibliothèque standard seulement (et admin.py).
"""

import ctypes
import hashlib
import os
import re
import subprocess
import sys
import time
import winreg
from ctypes import wintypes

HKCU, HKLM = winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE
HIVES = {"HKCU": HKCU, "HKLM": HKLM}
HIVE_NAMES = {"HKCU": "HKEY_CURRENT_USER", "HKLM": "HKEY_LOCAL_MACHINE"}
VIEW = winreg.KEY_WOW64_64KEY          # chemins WOW6432Node écrits en clair
DRIVE_FIXED = 3
CREATE_NO_WINDOW = 0x08000000

RULES = [
    # id (comme CCleaner), libellé, description
    ("runatstartup", "Programmes au démarrage",
     "Lancements au démarrage (clés Run) dont le programme n'existe plus, et états "
     "« activé/désactivé » laissés par le Gestionnaire des tâches pour des entrées disparues."),
    ("obsoletesoftware", "Programmes désinstallés",
     "Programmes encore listés dans « Applications installées » alors que leur dossier "
     "et leur désinstalleur ont disparu."),
    ("applicationpaths", "Chemins des applications",
     "Raccourcis « App Paths » (lancement par Win+R) vers un programme supprimé."),
    ("muicache", "Noms des applications (MUI Cache)",
     "Noms d'applications mémorisés par l'Explorateur pour des programmes supprimés."),
    ("invalidfileextensions", "Extensions de fichiers inutilisées",
     "Extensions de fichiers associées à un type de fichier qui n'existe plus."),
    ("openwithapplication", "Applications « Ouvrir avec »",
     "Applications proposées dans « Ouvrir avec » dont le programme a été supprimé."),
    ("missingshareddlls", "DLL partagées manquantes",
     "Compteurs d'utilisation de bibliothèques partagées qui ont disparu du disque."),
    ("fonts", "Polices",
     "Polices déclarées dont le fichier a été supprimé."),
    ("helpfiles", "Fichiers d'aide",
     "Fichiers d'aide (.hlp, .chm) déclarés mais absents."),
    ("installers", "Dossiers d'installation",
     "Dossiers mémorisés par Windows Installer qui n'existent plus."),
    ("soundevents", "Événements sonores",
     "Sons du thème (notifications, erreurs…) dont le fichier .wav a disparu : le son est vidé, "
     "l'événement garde son nom."),
    ("firewallrules", "Règles du pare-feu",
     "Autorisations du pare-feu Windows pour des programmes supprimés."),
    ("windowsservices", "Services Windows",
     "Services dont le programme a été supprimé : ils ne peuvent plus démarrer."),
    ("interface", "Classes COM et bibliothèques de types",
     "Composants COM (ActiveX) déclarés pour votre compte dont la DLL ou le programme a disparu."),
    ("browserhelper", "Extensions d'Internet Explorer",
     "Objets d'aide du navigateur (BHO) dont la classe n'est plus déclarée."),
]
RULE_IDS = [r[0] for r in RULES]

HOSTS = {"rundll32.exe", "rundll32", "msiexec.exe", "msiexec", "cmd.exe", "cmd", "powershell.exe", "powershell",
         "pwsh.exe", "wscript.exe", "cscript.exe", "mshta.exe", "regsvr32.exe", "explorer.exe", "conhost.exe",
         "svchost.exe", "dllhost.exe"}
EXTS = (".exe", ".dll", ".com", ".bat", ".cmd", ".vbs", ".js", ".ps1", ".sys", ".cpl", ".scr", ".lnk", ".ocx",
        ".msc", ".jar", ".py", ".pyw", ".wav", ".ttf", ".otf", ".fon", ".ttc", ".hlp", ".chm", ".tlb", ".olb")

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]


# ─────────────────────────────────────────────
#  Chemins
# ─────────────────────────────────────────────
def _windir() -> str:
    return os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows"


def _fixed(path: str) -> bool:
    drive = os.path.splitdrive(path)[0]
    if len(drive) != 2:
        return False
    return kernel32.GetDriveTypeW(drive + "\\") == DRIVE_FIXED


def _normalize(path: str) -> str:
    path = os.path.expandvars(path.strip().strip('"').strip())
    if path.startswith("\\??\\"):
        path = path[4:]
    low = path.lower()
    if low.startswith("\\systemroot\\"):
        path = _windir() + path[11:]
    elif low.startswith("system32\\") or low.startswith("syswow64\\"):
        path = os.path.join(_windir(), path)
    return path


def _present(path: str) -> bool:
    """Absent seulement si Windows répond « introuvable » : un accès refusé (dossier
    d'un autre compte, du système) ne permet pas de conclure."""
    try:
        os.stat(path)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    except ValueError:
        return True


def exists(path: str) -> bool:
    """Le fichier existe (ou on ne peut pas le savoir), vu d'un programme 64 ou 32 bits
    (System32 ↔ SysWOW64)."""
    if _present(path):
        return True
    low = path.lower()
    win = _windir().lower()
    s32, w64, nat = win + "\\system32\\", win + "\\syswow64\\", win + "\\sysnative\\"
    for a, b in ((s32, w64), (w64, s32), (nat, s32)):
        if low.startswith(a) and _present(b + path[len(a):]):
            return True
    return False


def command_target(cmd: str, hosts: bool = True) -> str | None:
    """Fichier lancé par une ligne de commande, None si on ne peut pas le savoir
    sûrement (commande relative, hôte comme rundll32 sans DLL claire…).
    hosts=False : l'exécutable lui-même, même rundll32 ou msiexec."""
    if not cmd or not isinstance(cmd, str):
        return None
    cmd = os.path.expandvars(cmd.strip())
    if not cmd:
        return None
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        if end < 0:
            return None
        first, rest = cmd[1:end], cmd[end + 1:].strip()
    else:
        first, rest = None, ""
        low = cmd.lower()
        # Chemin sans guillemets avec des espaces : jusqu'à la première extension connue
        for m in re.finditer(r"\.(exe|dll|com|bat|cmd|vbs|js|ps1|sys|cpl|scr|lnk|ocx|msc|wav)(?=$|[\s,])", low):
            first, rest = cmd[:m.end()], cmd[m.end():].strip()
            break
        if first is None:
            parts = cmd.split(" ", 1)
            first, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    path = _normalize(first)
    name = os.path.basename(path).lower()
    if not hosts:
        return path if os.path.isabs(path) and os.path.splitdrive(path)[0] else None
    if name in HOSTS or (not os.path.isabs(path) and name.split(".")[0] in {h.split(".")[0] for h in HOSTS}):
        if name.startswith("rundll32"):
            dll = rest.split(",", 1)[0].strip().strip('"')
            dll = _normalize(dll)
            return dll if os.path.isabs(dll) else None
        if name.startswith(("wscript", "cscript")):
            for tok in re.findall(r'"([^"]+)"|(\S+)', rest):
                t = _normalize(tok[0] or tok[1])
                if t.lower().endswith((".vbs", ".js", ".wsf")):
                    return t if os.path.isabs(t) else None
        return None
    if not os.path.isabs(path) or not os.path.splitdrive(path)[0]:
        return None
    return path


def missing(path: str | None) -> bool:
    """Sûrement absent : chemin complet, disque fixe local, introuvable."""
    if not path or not os.path.isabs(path) or not _fixed(path):
        return False
    return not exists(path)


def indirect(text: str) -> str:
    """« @dll,-123 » → texte (SHLoadIndirectString)."""
    if not text or not text.startswith("@"):
        return text or ""
    buf = ctypes.create_unicode_buffer(512)
    try:
        if ctypes.windll.shlwapi.SHLoadIndirectString(text, buf, 512, None) == 0:
            return buf.value
    except OSError:
        pass
    return text


# ─────────────────────────────────────────────
#  Lecture du registre
# ─────────────────────────────────────────────
def _open(hive: str, path: str, access=winreg.KEY_READ):
    return winreg.OpenKey(HIVES[hive], path, 0, access | VIEW)


def values(hive: str, path: str) -> list[tuple[str, object, int]]:
    try:
        with _open(hive, path) as k:
            out = []
            i = 0
            while True:
                try:
                    out.append(winreg.EnumValue(k, i))
                except OSError:
                    break
                i += 1
            return out
    except OSError:
        return []


def subkeys(hive: str, path: str) -> list[str]:
    try:
        with _open(hive, path) as k:
            out = []
            i = 0
            while True:
                try:
                    out.append(winreg.EnumKey(k, i))
                except OSError:
                    break
                i += 1
            return out
    except OSError:
        return []


def value(hive: str, path: str, name: str = ""):
    try:
        with _open(hive, path) as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def key_exists(hive: str, path: str) -> bool:
    try:
        with _open(hive, path):
            return True
    except OSError:
        return False


# ─────────────────────────────────────────────
#  Problèmes
# ─────────────────────────────────────────────
def issue(rule: str, hive: str, key: str, name: str | None, action: str, label: str, detail: str,
          extra: dict | None = None) -> dict:
    ident = hashlib.sha1(f"{rule}|{hive}|{key.lower()}|{name}|{action}".encode("utf-8")).hexdigest()[:16]
    return {"id": ident, "rule": rule, "hive": hive, "key": key, "value": name, "action": action,
            "label": label, "detail": detail, "admin": hive != "HKCU" or action in ("firewall", "service"),
            **(extra or {})}


RUN_KEYS = [("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run"),
            ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\RunOnce"),
            ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run"),
            ("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce"),
            ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"),
            ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\RunOnce")]
APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved"


def startup_folders() -> list[str]:
    return [os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup"),
            os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"),
                         r"Microsoft\Windows\Start Menu\Programs\StartUp")]


def scan_runatstartup() -> list[dict]:
    out = []
    for hive, path in RUN_KEYS:
        for name, data, _ in values(hive, path):
            if not name or not isinstance(data, str):
                continue
            target = command_target(data)
            if missing(target):
                out.append(issue("runatstartup", hive, path, name, "delete_value", name, f"Introuvable : {target}"))
    # États du Gestionnaire des tâches pour des entrées disparues
    run_names = {h: {n.lower() for n, _, _ in values(h, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run")}
                 for h in ("HKCU", "HKLM")}
    run32 = {n.lower() for n, _, _ in values("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run")}
    folder_files = set()
    for f in startup_folders():
        try:
            folder_files |= {n.lower() for n in os.listdir(f)}
        except OSError:
            pass
    for hive in ("HKCU", "HKLM"):
        for sub, present in (("Run", run_names[hive]), ("Run32", run32 if hive == "HKLM" else set()),
                             ("StartupFolder", folder_files)):
            path = f"{APPROVED}\\{sub}"
            if hive == "HKLM":
                path = "SOFTWARE" + path[8:]
            for name, data, _ in values(hive, path):
                # Désactivée (premier octet impair) : gardée, l'application pourrait revenir
                enabled = isinstance(data, bytes) and data[:1] and not data[0] & 1
                if name and name.lower() not in present and enabled:
                    out.append(issue("runatstartup", hive, path, name, "delete_value", name,
                                     "État de démarrage d'une entrée qui n'existe plus"))
    return out


UNINSTALL = [("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
             ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
             ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Uninstall")]
GUID_RE = re.compile(r"^\{[0-9A-Fa-f-]{36}\}$")


def _msi_known(product: str) -> bool | None:
    """Produit connu de Windows Installer ; None si msi.dll ne répond pas."""
    try:
        state = ctypes.windll.msi.MsiQueryProductStateW(product)
    except OSError:
        return None
    return state != -1                            # INSTALLSTATE_UNKNOWN


def scan_obsoletesoftware() -> list[dict]:
    out = []
    for hive, path in UNINSTALL:
        for sub in subkeys(hive, path):
            key = f"{path}\\{sub}"
            vals = {n: d for n, d, _ in values(hive, key)}
            name = vals.get("DisplayName")
            if not isinstance(name, str) or not name.strip() or vals.get("SystemComponent") == 1:
                continue
            uninstall = vals.get("UninstallString")
            location = vals.get("InstallLocation")
            if isinstance(location, str) and location.strip():
                loc = _normalize(location)
                if not os.path.isabs(loc) or not _fixed(loc) or exists(loc):
                    continue                     # dossier présent (ou invérifiable)
            if GUID_RE.match(sub) and isinstance(uninstall, str) and "msiexec" in uninstall.lower():
                if _msi_known(sub) is not False:
                    continue
                detail = "Inconnu de Windows Installer"
            else:
                target = command_target(uninstall) if isinstance(uninstall, str) else None
                if not missing(target):
                    continue
                detail = f"Désinstalleur introuvable : {target}"
            out.append(issue("obsoletesoftware", hive, key, None, "delete_key", name.strip(), detail))
    return out


def scan_applicationpaths() -> list[dict]:
    out = []
    for hive, path in (("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
                       ("HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"),
                       ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\App Paths")):
        for sub in subkeys(hive, path):
            data = value(hive, f"{path}\\{sub}")
            if isinstance(data, str) and data.strip():
                target = _normalize(data)
                if missing(target):
                    out.append(issue("applicationpaths", hive, f"{path}\\{sub}", None, "delete_key", sub,
                                     f"Introuvable : {target}"))
    return out


MUI = r"Software\Classes\Local Settings\Software\Microsoft\Windows\Shell\MuiCache"


def scan_muicache() -> list[dict]:
    out = []
    for name, data, _ in values("HKCU", MUI):
        if not name or name.startswith("@") or ",-" in name or name.lower() == "langid":
            continue
        base = re.sub(r"\.(FriendlyAppName|ApplicationCompany)$", "", name, flags=re.I)
        target = _normalize(base)
        if missing(target):
            out.append(issue("muicache", "HKCU", MUI, name, "delete_value",
                             data if isinstance(data, str) and data else os.path.basename(target),
                             f"Introuvable : {target}"))
    return out


def _class_exists(name: str) -> bool:
    return any(key_exists(h, f"Software\\Classes\\{name}") for h in ("HKCU", "HKLM"))


def scan_invalidfileextensions() -> list[dict]:
    out = []
    for hive in ("HKCU", "HKLM"):
        base = "Software\\Classes" if hive == "HKCU" else "SOFTWARE\\Classes"
        for sub in subkeys(hive, base):
            if not sub.startswith(".") or len(sub) < 2:
                continue
            key = f"{base}\\{sub}"
            if subkeys(hive, key):
                continue                         # OpenWithProgids, ShellNew… : encore utilisée
            vals = values(hive, key)
            if len(vals) != 1 or vals[0][0] != "" or not isinstance(vals[0][1], str) or not vals[0][1].strip():
                continue
            progid = vals[0][1].strip()
            if not _class_exists(progid):
                out.append(issue("invalidfileextensions", hive, key, None, "delete_key", sub,
                                 f"Type de fichier « {progid} » introuvable"))
    return out


def scan_openwithapplication() -> list[dict]:
    out = []
    for hive, base in (("HKCU", r"Software\Classes\Applications"), ("HKLM", r"SOFTWARE\Classes\Applications")):
        for app in subkeys(hive, base):
            key = f"{base}\\{app}"
            commands = []
            for verb in subkeys(hive, key + r"\shell"):
                cmd = value(hive, f"{key}\\shell\\{verb}\\command")
                if isinstance(cmd, str) and cmd.strip():
                    commands.append(cmd)
            if not commands:
                continue
            targets = [command_target(c) for c in commands]
            if all(missing(t) for t in targets):
                out.append(issue("openwithapplication", hive, key, None, "delete_key", app,
                                 f"Introuvable : {targets[0]}"))
    return out


def scan_missingshareddlls() -> list[dict]:
    out = []
    for path in (r"SOFTWARE\Microsoft\Windows\CurrentVersion\SharedDLLs",
                 r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\SharedDLLs"):
        for name, _, _ in values("HKLM", path):
            target = _normalize(name)
            if missing(target):
                out.append(issue("missingshareddlls", "HKLM", path, name, "delete_value",
                                 os.path.basename(target), f"Introuvable : {target}"))
    return out


def scan_fonts() -> list[dict]:
    out = []
    fonts = os.path.join(_windir(), "Fonts")
    for hive, path in (("HKLM", r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Fonts"),
                       ("HKCU", r"Software\Microsoft\Windows NT\CurrentVersion\Fonts")):
        for name, data, _ in values(hive, path):
            if not isinstance(data, str) or not data.strip():
                continue
            target = _normalize(data)
            if not os.path.isabs(target):
                target = os.path.join(fonts, target)
            if missing(target):
                out.append(issue("fonts", hive, path, name, "delete_value", name, f"Introuvable : {target}"))
    return out


def scan_helpfiles() -> list[dict]:
    out = []
    for path in (r"SOFTWARE\Microsoft\Windows\Help", r"SOFTWARE\Microsoft\Windows\HTML Help",
                 r"SOFTWARE\WOW6432Node\Microsoft\Windows\Help", r"SOFTWARE\WOW6432Node\Microsoft\Windows\HTML Help"):
        for name, data, _ in values("HKLM", path):
            if not name or not isinstance(data, str) or not data.strip():
                continue
            target = os.path.join(_normalize(data), name)
            if missing(target):
                out.append(issue("helpfiles", "HKLM", path, name, "delete_value", name, f"Introuvable : {target}"))
    return out


def scan_installers() -> list[dict]:
    out = []
    path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Installer\Folders"
    for name, _, _ in values("HKLM", path):
        target = _normalize(name).rstrip("\\")
        if len(target) > 3 and missing(target):
            out.append(issue("installers", "HKLM", path, name, "delete_value", os.path.basename(target) or target,
                             f"Dossier introuvable : {target}"))
    return out


def scan_soundevents() -> list[dict]:
    out = []
    base = r"AppEvents\Schemes\Apps"
    for app in subkeys("HKCU", base):
        for event in subkeys("HKCU", f"{base}\\{app}"):
            key = f"{base}\\{app}\\{event}\\.Current"
            data = value("HKCU", key)
            if not isinstance(data, str) or not data.strip():
                continue
            target = _normalize(data)
            if not os.path.isabs(target):
                target = os.path.join(_windir(), "Media", target)
            if missing(target):
                label = value("HKCU", f"{base}\\{app}\\{event}") or event
                out.append(issue("soundevents", "HKCU", key, "", "clear_value", indirect(str(label)) or event,
                                 f"Son introuvable : {target}"))
    return out


FIREWALL = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy\FirewallRules"


def _firewall_fields(data: str) -> dict:
    out = {}
    for part in data.split("|"):
        if "=" in part:
            k, v = part.split("=", 1)
            out.setdefault(k, v)
    return out


def scan_firewallrules() -> list[dict]:
    out = []
    for name, data, _ in values("HKLM", FIREWALL):
        if not isinstance(data, str):
            continue
        f = _firewall_fields(data)
        app = f.get("App", "")
        if not app or app.lower() == "system":
            continue
        target = _normalize(app)
        if missing(target):
            label = indirect(f.get("Name", "")) or name
            out.append(issue("firewallrules", "HKLM", FIREWALL, name, "firewall", label, f"Introuvable : {target}"))
    return out


SERVICES = r"SYSTEM\CurrentControlSet\Services"


def scan_windowsservices() -> list[dict]:
    out = []
    for svc in subkeys("HKLM", SERVICES):
        key = f"{SERVICES}\\{svc}"
        vals = {n: d for n, d, _ in values("HKLM", key)}
        if vals.get("Type") not in (0x10, 0x20, 0x110, 0x120):
            continue                             # pilotes et autres : jamais touchés
        image = vals.get("ImagePath")
        if not isinstance(image, str) or not image.strip():
            continue
        target = command_target(image)
        if missing(target):
            label = indirect(str(vals.get("DisplayName") or "")) or svc
            out.append(issue("windowsservices", "HKLM", key, None, "service", label, f"Introuvable : {target}",
                             {"service": svc}))
    return out


def scan_interface() -> list[dict]:
    out = []
    base = r"Software\Classes\CLSID"
    for clsid in subkeys("HKCU", base):
        key = f"{base}\\{clsid}"
        servers = []
        for s in ("InprocServer32", "LocalServer32", "InprocHandler32"):
            data = value("HKCU", f"{key}\\{s}")
            if isinstance(data, str) and data.strip():
                servers.append(command_target(data) if s == "LocalServer32" else _normalize(data))
        if servers and all(missing(t) for t in servers):
            label = value("HKCU", key)
            out.append(issue("interface", "HKCU", key, None, "delete_key",
                             label if isinstance(label, str) and label else clsid, f"Introuvable : {servers[0]}"))
    base = r"Software\Classes\TypeLib"
    for lib in subkeys("HKCU", base):
        files = []
        for ver in subkeys("HKCU", f"{base}\\{lib}"):
            for lcid in subkeys("HKCU", f"{base}\\{lib}\\{ver}"):
                for plat in ("win32", "win64"):
                    data = value("HKCU", f"{base}\\{lib}\\{ver}\\{lcid}\\{plat}")
                    if isinstance(data, str) and data.strip():
                        files.append(_normalize(data))
        if files and all(missing(t) for t in files):
            out.append(issue("interface", "HKCU", f"{base}\\{lib}", None, "delete_key", lib,
                             f"Bibliothèque de types introuvable : {files[0]}"))
    return out


def scan_browserhelper() -> list[dict]:
    out = []
    for path, classes in ((r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\Browser Helper Objects",
                           r"SOFTWARE\Classes\CLSID"),
                          (r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Explorer\Browser Helper Objects",
                           r"SOFTWARE\Classes\WOW6432Node\CLSID")):
        for clsid in subkeys("HKLM", path):
            if not key_exists("HKLM", f"{classes}\\{clsid}"):
                out.append(issue("browserhelper", "HKLM", f"{path}\\{clsid}", None, "delete_key", clsid,
                                 "Classe introuvable"))
    return out


SCANNERS = {r: globals()[f"scan_{r}"] for r in RULE_IDS}


def scan(rules: list[str], stop=None, progress=None) -> list[dict]:
    out = []
    for i, r in enumerate(rules):
        if r not in SCANNERS or (stop is not None and stop()):
            continue
        if progress:
            progress(r, i, len(rules))
        try:
            out += SCANNERS[r]()
        except Exception:
            pass
    seen, unique = set(), []
    for it in out:
        if it["id"] not in seen:
            seen.add(it["id"])
            unique.append(it)
    return unique


# ─────────────────────────────────────────────
#  Sauvegarde (.reg)
# ─────────────────────────────────────────────
def _reg_string(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _hex(data: bytes, kind: int | None) -> str:
    head = "hex:" if kind is None else f"hex({kind:x}):"
    return head + ",".join(f"{b:02x}" for b in data)


def reg_value_line(name: str, data, kind: int) -> str:
    left = "@" if name == "" else _reg_string(name)
    if kind == winreg.REG_SZ and isinstance(data, str) and not any(c in data for c in "\r\n\0"):
        right = _reg_string(data)
    elif kind == winreg.REG_DWORD and isinstance(data, int):
        right = f"dword:{data & 0xFFFFFFFF:08x}"
    elif kind == winreg.REG_QWORD and isinstance(data, int):
        right = _hex((data & (2 ** 64 - 1)).to_bytes(8, "little"), 0xB)
    elif kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
        right = _hex((str(data or "") + "\0").encode("utf-16-le"), kind)
    elif kind == winreg.REG_MULTI_SZ:
        right = _hex(("\0".join(data or []) + "\0\0").encode("utf-16-le"), 7)
    elif kind == winreg.REG_BINARY:
        right = _hex(bytes(data or b""), None)
    elif isinstance(data, (bytes, bytearray)):
        right = _hex(bytes(data), kind)
    elif data is None:
        right = _hex(b"", kind)
    else:
        right = _hex(str(data).encode("utf-16-le"), kind)
    return f"{left}={right}"


def _export_key(hive: str, path: str, lines: list[str], depth: int = 0):
    if depth > 32:
        return
    lines.append(f"[{HIVE_NAMES[hive]}\\{path}]")
    lines += [reg_value_line(n, d, t) for n, d, t in values(hive, path)]
    lines.append("")
    for sub in subkeys(hive, path):
        _export_key(hive, f"{path}\\{sub}", lines, depth + 1)


def backup_text(issues: list[dict]) -> str:
    lines = ["Windows Registry Editor Version 5.00", ""]
    single: dict[tuple, list[str]] = {}
    for it in issues:
        if it["action"] in ("delete_key", "service"):
            lines.append(f"; {it['label']} — {it['detail']}")
            _export_key(it["hive"], it["key"], lines)
        else:
            single.setdefault((it["hive"], it["key"]), []).append(it["value"] or "")
    for (hive, key), names in single.items():
        vals = {n: (d, t) for n, d, t in values(hive, key)}
        kept = [reg_value_line(n, *vals[n]) for n in names if n in vals]
        if kept:
            lines += [f"[{HIVE_NAMES[hive]}\\{key}]", *kept, ""]
    return "\r\n".join(lines) + "\r\n"


def write_backup(issues: list[dict], folder: str) -> str:
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, time.strftime("registre-%Y-%m-%d-%H%M%S.reg"))
    with open(path, "w", encoding="utf-16") as f:          # UTF-16 LE avec BOM, comme regedit
        f.write(backup_text(issues))
    return path


# ─────────────────────────────────────────────
#  Corrections
# ─────────────────────────────────────────────
def _delete_tree(hive: str, path: str):
    for sub in subkeys(hive, path):
        _delete_tree(hive, f"{path}\\{sub}")
    parent, _, leaf = path.rpartition("\\")
    with _open(hive, parent, winreg.KEY_WRITE) as k:
        winreg.DeleteKeyEx(k, leaf, VIEW, 0)


def _run(args: list[str]) -> subprocess.CompletedProcess:
    # Sorties de reg.exe, sc.exe, PowerShell : page de code de la console (OEM)
    return subprocess.run(args, capture_output=True, text=True, encoding="oem", errors="replace",
                          creationflags=CREATE_NO_WINDOW, timeout=60)


def apply(it: dict):
    """Corrige un problème (OSError en cas d'échec)."""
    action, hive, key = it["action"], it["hive"], it["key"]
    if action == "delete_value":
        with _open(hive, key, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, it["value"])
    elif action == "clear_value":
        with _open(hive, key, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, it["value"] or "", 0, winreg.REG_EXPAND_SZ, "")
    elif action == "delete_key":
        _delete_tree(hive, key)
    elif action == "firewall":
        r = _run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                  f"Remove-NetFirewallRule -Name '{it['value'].replace(chr(39), chr(39) * 2)}' -ErrorAction Stop"])
        if r.returncode != 0:
            with _open(hive, key, winreg.KEY_SET_VALUE) as k:   # règle introuvable par son nom
                winreg.DeleteValue(k, it["value"])
    elif action == "service":
        r = _run(["sc.exe", "delete", it["service"]])
        if r.returncode != 0:
            raise OSError((r.stdout or r.stderr or "").strip() or f"sc delete {it['service']} a échoué")
    else:
        raise OSError(f"action inconnue : {action}")


def fix_local(wanted: list[dict], stop=None) -> dict:
    """Refait l'analyse des règles concernées et corrige les problèmes demandés
    qu'elle retrouve (rien d'autre)."""
    ids = {it["id"] for it in wanted}
    rules = sorted({it["rule"] for it in wanted if it.get("rule") in SCANNERS}, key=RULE_IDS.index)
    fresh = [it for it in scan(rules) if it["id"] in ids]
    fixed, failed = [], []
    for it in fresh:
        if stop is not None and stop():
            break
        try:
            apply(it)
            fixed.append(it["id"])
        except OSError as e:
            failed.append({"id": it["id"], "error": getattr(e, "strerror", None) or str(e)})
    gone = ids - {it["id"] for it in fresh}       # déjà corrigés entre-temps
    return {"fixed": fixed, "failed": failed, "gone": sorted(gone)}


def _job_fix(payload: dict, job) -> dict:
    return fix_local(payload.get("issues") or [], job.stopped)


def _job_restore(payload: dict, job) -> dict:
    path = payload.get("path") or ""
    if not path.lower().endswith(".reg") or not os.path.isfile(path):
        return {"error": "Sauvegarde introuvable."}
    r = _run(["reg.exe", "import", path])
    if r.returncode != 0:
        return {"error": (r.stderr or r.stdout or "").strip() or "Import impossible."}
    return {"ok": True}


def restore_local(path: str) -> dict:
    return _job_restore({"path": path}, None)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import admin
    if admin.is_job_argv():
        admin.serve({"fix": _job_fix, "restore": _job_restore})
    else:
        for it in scan(RULE_IDS):
            print(f"{it['rule']:22} {it['hive']} {it['key']} [{it['value']}] {it['label']} — {it['detail']}")
