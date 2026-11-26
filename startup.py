"""
startup.py – Section Nettoyage, onglet Démarrage : ce qui se lance avec
Windows. Programmes (clés Run et dossiers Démarrage), tâches planifiées et
services qui ne viennent pas de Microsoft.

Activer ou désactiver un programme écrit le même état que le Gestionnaire des
tâches (clés StartupApproved : premier octet pair = activé, impair = désactivé
suivi de la date) : les deux restent d'accord. L'entrée elle-même n'est
supprimée que sur demande.

Ce qui touche HKEY_LOCAL_MACHINE, le dossier Démarrage commun, les tâches
d'autres comptes et les services demande les droits d'administrateur : ce
module se relance alors élevé (`admin.run(startup.py …)`), qui revérifie
l'élément avant d'agir. Bibliothèque standard seulement (et admin.py, regclean.py).
"""

import ctypes
import os
import struct
import subprocess
import sys
import time
import winreg
from ctypes import wintypes

import regclean

CREATE_NO_WINDOW = 0x08000000
APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved"
RUN = [  # (source, ruche, clé, sous-clé StartupApproved)
    ("run_user", "HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run", "Run"),
    ("run_machine", "HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\Run", "Run"),
    ("run_machine32", "HKLM", r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Run", "Run32"),
]
SOURCE_LABELS = {"run_user": "Registre (votre compte)", "run_machine": "Registre (tous les comptes)",
                 "run_machine32": "Registre (tous les comptes, 32 bits)", "folder_user": "Dossier Démarrage",
                 "folder_common": "Dossier Démarrage (tous les comptes)"}
START_TYPES = {2: "auto", 3: "manual", 4: "disabled"}
# Services sans lesquels Windows ne démarre plus, ou reste sans réseau ni protection : jamais arrêtés au démarrage
CRITICAL_SERVICES = {s.lower() for s in (
    "RpcSs", "RpcEptMapper", "DcomLaunch", "LSM", "PlugPlay", "Power", "ProfSvc", "SamSs", "EventLog", "Winmgmt",
    "BrokerInfrastructure", "SystemEventsBroker", "CoreMessagingRegistrar", "gpsvc", "Schedule", "BFE", "mpssvc",
    "WinDefend", "SecurityHealthService", "Dhcp", "Dnscache", "nsi", "CryptSvc", "AudioEndpointBuilder", "Audiosrv",
    "UserManager", "StateRepository", "TrustedInstaller", "msiserver", "wscsvc", "TimeBrokerSvc", "Netman", "netprofm")}


# ─────────────────────────────────────────────
#  Informations d'un exécutable
# ─────────────────────────────────────────────
_version = ctypes.WinDLL("version")
_version.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
_version.GetFileVersionInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
_version.VerQueryValueW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
                                    ctypes.POINTER(wintypes.UINT)]
_info_cache: dict[str, dict] = {}


def file_info(path: str) -> dict:
    """{company, description, version} de la ressource de version (vide si absente)."""
    if not path:
        return {}
    key = os.path.normcase(path)
    if key in _info_cache:
        return _info_cache[key]
    out = {}
    try:
        size = _version.GetFileVersionInfoSizeW(path, None)
        if size:
            buf = ctypes.create_string_buffer(size)
            if _version.GetFileVersionInfoW(path, 0, size, buf):
                ptr, n = ctypes.c_void_p(), wintypes.UINT()
                langs = []
                if _version.VerQueryValueW(buf, "\\VarFileInfo\\Translation", ctypes.byref(ptr), ctypes.byref(n)) \
                        and n.value >= 4:
                    raw = ctypes.string_at(ptr, n.value)
                    langs = [struct.unpack_from("<HH", raw, i) for i in range(0, n.value - 3, 4)]
                langs += [(0x040C, 1200), (0x0409, 1200), (0x0409, 1252), (0x0000, 1200)]
                for field, name in (("CompanyName", "company"), ("FileDescription", "description"),
                                    ("ProductName", "product"), ("FileVersion", "version")):
                    for lang, cp in langs:
                        q = f"\\StringFileInfo\\{lang:04x}{cp:04x}\\{field}"
                        if _version.VerQueryValueW(buf, q, ctypes.byref(ptr), ctypes.byref(n)) and n.value:
                            text = ctypes.wstring_at(ptr, n.value).split("\0", 1)[0].strip()
                            if text:
                                out[name] = text
                                break
    except OSError:
        pass
    _info_cache[key] = out
    return out


def is_microsoft(path: str) -> bool:
    return "microsoft" in (file_info(path).get("company") or "").lower()


def _shortcut_target(path: str) -> tuple[str, str]:
    """(cible, arguments) d'un raccourci .lnk."""
    import comtypes
    import comtypes.client
    comtypes.CoInitialize()
    try:
        shell = comtypes.client.CreateObject("WScript.Shell", dynamic=True)
        sc = shell.CreateShortcut(path)
        out = (sc.TargetPath or "", sc.Arguments or "")
        del sc, shell
        return out
    except Exception:
        return "", ""
    finally:
        comtypes.CoUninitialize()


# ─────────────────────────────────────────────
#  Programmes au démarrage
# ─────────────────────────────────────────────
def _approved_key(hive: str, sub: str) -> str:
    return ("SOFTWARE" + APPROVED[8:] if hive == "HKLM" else APPROVED) + "\\" + sub


def _approved(hive: str, sub: str, name: str) -> bool | None:
    data = regclean.value(hive, _approved_key(hive, sub), name)
    if isinstance(data, bytes) and data:
        return not data[0] & 1
    return None


def programs() -> list[dict]:
    out = []
    for source, hive, key, sub in RUN:
        for name, data, _ in regclean.values(hive, key):
            if not name or not isinstance(data, str):
                continue
            target = regclean.command_target(data)
            state = _approved(hive, sub, name)
            out.append(_program(source, hive, name, data, target, state is not False,
                                {"key": key, "approved": sub}))
    folders = regclean.startup_folders()
    for source, folder, hive in (("folder_user", folders[0], "HKCU"), ("folder_common", folders[1], "HKLM")):
        try:
            names = sorted(os.listdir(folder))
        except OSError:
            continue
        for name in names:
            path = os.path.join(folder, name)
            if name.lower() == "desktop.ini" or not os.path.isfile(path):
                continue
            target, args = _shortcut_target(path) if name.lower().endswith(".lnk") else (path, "")
            target = os.path.expandvars(target)
            state = _approved(hive, "StartupFolder", name)
            label = os.path.splitext(name)[0]
            out.append(_program(source, hive, label, f'"{target}" {args}'.strip() if target else path,
                                target or None, state is not False, {"file": path, "approved": "StartupFolder",
                                                                     "value_name": name}))
    return out


def _program(source, hive, name, command, target, enabled, extra) -> dict:
    info = file_info(target) if target and os.path.isfile(target) else {}
    return {"kind": "program", "source": source, "source_label": SOURCE_LABELS[source], "hive": hive,
            "name": name, "command": command, "target": target or "", "enabled": enabled,
            "missing": regclean.missing(target), "admin": hive == "HKLM",
            "title": info.get("description") or info.get("product") or name,
            "publisher": info.get("company") or "", **extra,
            "id": f"{source}|{extra.get('value_name') or name}"}


def _find_program(pid: str) -> dict | None:
    return next((p for p in programs() if p["id"] == pid), None)


def set_program_enabled(p: dict, on: bool):
    hive = p["hive"]
    key = _approved_key(hive, p["approved"])
    name = p.get("value_name") or p["name"]
    data = (b"\x02" + b"\0" * 11) if on else (b"\x03\0\0\0" + struct.pack("<Q", _filetime_now()))
    with winreg.CreateKeyEx(regclean.HIVES[hive], key, 0, winreg.KEY_SET_VALUE | regclean.VIEW) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_BINARY, data)


def delete_program(p: dict):
    if p["source"].startswith("folder"):
        from_path = p["file"]
        if not _recycle(from_path):
            os.remove(from_path)
    else:
        with regclean._open(p["hive"], p["key"], winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, p["name"])
    try:
        with regclean._open(p["hive"], _approved_key(p["hive"], p["approved"]), winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, p.get("value_name") or p["name"])
    except OSError:
        pass


def _recycle(path: str) -> bool:
    try:
        from winutil import recycle
    except Exception:
        return False
    return recycle(path) and not os.path.exists(path)


def _filetime_now() -> int:
    return int((time.time() + 11644473600) * 10_000_000)


# ─────────────────────────────────────────────
#  Tâches planifiées
# ─────────────────────────────────────────────
TRIGGERS = {0: "à un événement", 1: "à une heure précise", 2: "chaque jour", 3: "chaque semaine", 4: "chaque mois",
            5: "chaque mois", 6: "quand le PC est inactif", 7: "à sa création", 8: "au démarrage de Windows",
            9: "à l'ouverture de session", 11: "au déverrouillage de la session"}
TASK_STATES = {0: "inconnu", 1: "désactivée", 2: "en file d'attente", 3: "prête", 4: "en cours"}


def _task_date(v) -> str:
    try:
        if v is None or v.year < 2000:
            return ""
        return v.strftime("%Y-%m-%dT%H:%M:%S")
    except Exception:
        return ""


def tasks() -> list[dict]:
    """Tâches hors du dossier \\Microsoft (celles que l'on voit sans droits)."""
    import comtypes
    import comtypes.client
    comtypes.CoInitialize()
    out = []
    try:
        svc = comtypes.client.CreateObject("Schedule.Service", dynamic=True)
        svc.Connect()

        def walk(folder):
            coll = folder.GetTasks(1)                     # TASK_ENUM_HIDDEN
            for i in range(1, coll.Count + 1):
                try:
                    out.append(_task(coll.Item(i)))
                except Exception:
                    pass
            subs = folder.GetFolders(0)
            for i in range(1, subs.Count + 1):
                f = subs.Item(i)
                if not f.Path.lower().startswith("\\microsoft"):
                    walk(f)

        walk(svc.GetFolder("\\"))
        del svc
    finally:
        comtypes.CoUninitialize()
    return out


def _task(t) -> dict:
    d = t.Definition
    actions = []
    target = ""
    for i in range(1, d.Actions.Count + 1):
        a = d.Actions.Item(i)
        if a.Type == 0:                                  # TASK_ACTION_EXEC
            path = os.path.expandvars(a.Path or "").strip('"')
            actions.append(f'"{path}" {a.Arguments or ""}'.strip())
            target = target or path
    triggers = []
    for i in range(1, d.Triggers.Count + 1):
        trig = d.Triggers.Item(i)
        label = TRIGGERS.get(trig.Type, "")
        if label and label not in triggers:
            triggers.append(label)
    info = file_info(target) if target and os.path.isfile(target) else {}
    author = d.RegistrationInfo.Author or ""
    return {"kind": "task", "id": t.Path, "path": t.Path, "name": t.Name, "enabled": bool(t.Enabled),
            "state": TASK_STATES.get(t.State, ""), "command": " ; ".join(actions), "target": target,
            "missing": regclean.missing(target), "triggers": triggers,
            "last_run": _task_date(t.LastRunTime), "next_run": _task_date(t.NextRunTime),
            "title": t.Name, "publisher": info.get("company") or (author if not author.startswith("S-1-") else ""),
            "description": (d.RegistrationInfo.Description or "")[:300]}


def _schtasks(args: list[str]):
    r = subprocess.run(["schtasks.exe", *args], capture_output=True, text=True, encoding="oem", errors="replace",
                       creationflags=CREATE_NO_WINDOW, timeout=60)
    if r.returncode != 0:
        raise OSError((r.stderr or r.stdout or "").strip() or "schtasks a échoué")


def set_task_enabled(path: str, on: bool):
    _schtasks(["/Change", "/TN", path, "/ENABLE" if on else "/DISABLE"])


def delete_task(path: str):
    _schtasks(["/Delete", "/TN", path, "/F"])


# ─────────────────────────────────────────────
#  Services
# ─────────────────────────────────────────────
class SERVICE_STATUS_PROCESS(ctypes.Structure):
    _fields_ = [(n, wintypes.DWORD) for n in ("dwServiceType", "dwCurrentState", "dwControlsAccepted",
                                              "dwWin32ExitCode", "dwServiceSpecificExitCode", "dwCheckPoint",
                                              "dwWaitHint", "dwProcessId", "dwServiceFlags")]


class ENUM_SERVICE_STATUS_PROCESSW(ctypes.Structure):
    _fields_ = [("lpServiceName", wintypes.LPWSTR), ("lpDisplayName", wintypes.LPWSTR),
                ("ServiceStatusProcess", SERVICE_STATUS_PROCESS)]


_advapi = ctypes.WinDLL("advapi32", use_last_error=True)
_advapi.OpenSCManagerW.restype = wintypes.HANDLE
_advapi.OpenSCManagerW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
_advapi.EnumServicesStatusExW.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, wintypes.DWORD,
                                          ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                          ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
                                          wintypes.LPCWSTR]
_advapi.CloseServiceHandle.argtypes = [wintypes.HANDLE]
RUNNING = 4


def _service_states() -> dict[str, int]:
    scm = _advapi.OpenSCManagerW(None, None, 0x0004)          # SC_MANAGER_ENUMERATE_SERVICE
    if not scm:
        return {}
    try:
        needed, count, resume = wintypes.DWORD(), wintypes.DWORD(), wintypes.DWORD()
        _advapi.EnumServicesStatusExW(scm, 0, 0x30, 3, None, 0, ctypes.byref(needed), ctypes.byref(count),
                                      ctypes.byref(resume), None)
        buf = ctypes.create_string_buffer(needed.value + 4096)
        resume = wintypes.DWORD()
        if not _advapi.EnumServicesStatusExW(scm, 0, 0x30, 3, buf, len(buf), ctypes.byref(needed),
                                             ctypes.byref(count), ctypes.byref(resume), None):
            return {}
        arr = ctypes.cast(buf, ctypes.POINTER(ENUM_SERVICE_STATUS_PROCESSW))
        return {arr[i].lpServiceName.lower(): arr[i].ServiceStatusProcess.dwCurrentState for i in range(count.value)}
    finally:
        _advapi.CloseServiceHandle(scm)


def services(include_microsoft: bool = False) -> list[dict]:
    states = _service_states()
    out = []
    for svc in regclean.subkeys("HKLM", regclean.SERVICES):
        key = f"{regclean.SERVICES}\\{svc}"
        vals = {n: d for n, d, _ in regclean.values("HKLM", key)}
        if vals.get("Type") not in (0x10, 0x20, 0x50, 0x60, 0x110, 0x120) or svc.lower() not in states:
            continue
        start = vals.get("Start")
        if start not in START_TYPES:
            continue
        image = vals.get("ImagePath") if isinstance(vals.get("ImagePath"), str) else ""
        target = regclean.command_target(image, hosts=False) or ""
        if os.path.basename(target).lower() == "svchost.exe":
            dll = regclean.value("HKLM", key + r"\Parameters", "ServiceDll")
            target = regclean._normalize(dll) if isinstance(dll, str) else target
        info = file_info(target) if target and regclean.exists(target) else {}
        company = (info.get("company") or "").lower()
        microsoft = "microsoft" in company or (not company and target.lower().startswith(regclean._windir().lower()))
        if microsoft and not include_microsoft:
            continue
        kind = START_TYPES[start]
        if kind == "auto" and vals.get("DelayedAutostart") == 1:
            kind = "delayed"
        desc = regclean.indirect(str(vals.get("Description") or ""))
        out.append({"kind": "service", "id": svc, "name": svc,
                    "title": regclean.indirect(str(vals.get("DisplayName") or "")) or svc,
                    "publisher": info.get("company") or "", "command": image, "target": target,
                    "missing": regclean.missing(target), "start": kind, "running": states.get(svc.lower()) == RUNNING,
                    "enabled": kind in ("auto", "delayed"), "microsoft": microsoft, "description": desc[:300],
                    "admin": True})
    out.sort(key=lambda s: s["title"].lower())
    return out


def set_service_start(name: str, kind: str):
    sc = {"auto": "auto", "delayed": "delayed-auto", "manual": "demand", "disabled": "disabled"}[kind]
    r = subprocess.run(["sc.exe", "config", name, "start=", sc], capture_output=True, text=True, encoding="oem",
                       errors="replace", creationflags=CREATE_NO_WINDOW, timeout=60)
    if r.returncode != 0:
        raise OSError((r.stdout or r.stderr or "").strip() or "sc config a échoué")


# ─────────────────────────────────────────────
#  Actions (ici ou dans le processus élevé)
# ─────────────────────────────────────────────
def act(payload: dict) -> dict:
    """{kind, id, op, value} → {ok} ; l'élément est relu avant d'agir."""
    kind, ident, op = payload.get("kind"), payload.get("id"), payload.get("op")
    if kind == "program":
        p = _find_program(ident)
        if not p:
            return {"error": "Ce programme n'est plus dans la liste du démarrage."}
        if op == "enable":
            set_program_enabled(p, bool(payload.get("value")))
        elif op == "delete":
            delete_program(p)
        else:
            return {"error": f"opération inconnue : {op}"}
    elif kind == "task":
        if str(ident or "").lower().startswith("\\microsoft\\"):
            return {"error": "Les tâches de Windows ne sont pas modifiées ici."}
        if op == "enable":
            set_task_enabled(ident, bool(payload.get("value")))
        elif op == "delete":
            delete_task(ident)
        else:
            return {"error": f"opération inconnue : {op}"}
    elif kind == "service":
        if op != "start" or payload.get("value") not in ("auto", "delayed", "manual", "disabled"):
            return {"error": "opération inconnue"}
        if not regclean.key_exists("HKLM", f"{regclean.SERVICES}\\{ident}"):
            return {"error": "Service introuvable."}
        if str(ident).lower() in CRITICAL_SERVICES and payload["value"] in ("manual", "disabled"):
            return {"error": "Service indispensable à Windows : il reste automatique."}
        set_service_start(ident, payload["value"])
    else:
        return {"error": f"type inconnu : {kind}"}
    return {"ok": True}


def _job_act(payload: dict, job) -> dict:
    try:
        return act(payload)
    except OSError as e:
        return {"error": getattr(e, "strerror", None) or str(e)}


if __name__ == "__main__":
    import admin
    if admin.is_job_argv():
        admin.serve({"act": _job_act})
    else:
        for p in programs():
            print("P", p["enabled"], p["missing"], p["source"], p["name"], "|", p["title"], "|", p["publisher"])
        for t in tasks():
            print("T", t["enabled"], t["path"], t["triggers"], t["publisher"])
        for s in services():
            print("S", s["start"], s["running"], s["name"], "|", s["title"], "|", s["publisher"], s["missing"])
