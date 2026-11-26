"""
volcache.py – Les catégories du Nettoyage de disque de Windows (cleanmgr) :
mises à jour remplacées, optimisation de la distribution, anciens pilotes,
installation précédente de Windows, rapports d'erreurs, vidages mémoire…

Chaque catégorie est un gestionnaire COM déclaré sous la clé VolumeCaches
(interface IEmptyVolumeCache) : `GetSpaceUsed` mesure ce qu'il libérerait,
`Purge` l'efface. Windows fait lui-même le travail, avec ses règles (fichiers
utilisés, âge minimal, composants encore nécessaires).

Ces gestionnaires tournent dans le processus qui les appelle et certains
mettent longtemps ou exigent les droits d'administrateur : ils sont toujours
appelés dans un processus à part (`admin.run(volcache.py …)`), élevé quand
une catégorie le demande. Ce module n'importe rien de l'application.
"""

import ctypes
import os
import sys
import time
import winreg
from ctypes import POINTER, HRESULT, c_ulonglong, c_wchar_p, wintypes

ROOT = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Explorer\VolumeCaches"

E_ABORT = 0x80004004
E_NOINTERFACE = -2147467262
ERROR_ELEVATION_REQUIRED = -2147024156        # 0x800702E4
E_ACCESSDENIED = -2147024891                  # 0x80070005
EVCF_DONTSHOWIFZERO = 0x10

# Catégories proposées : nom de la clé → (libellé, description, cochée par défaut).
# Absentes exprès : DownloadsFolder (le dossier Téléchargements entier), Recycle Bin
# (cleaner.py s'en charge), User file versions (Historique des fichiers), BranchCache,
# Content Indexer Cleaner, Offline Pages Files (Internet Explorer).
HANDLERS = {
    "Update Cleanup": (
        "Nettoyage de Windows Update",
        "Anciennes versions des composants remplacés par des mises à jour. Les mises à jour "
        "installées ne pourront plus être désinstallées.", True),
    "Delivery Optimization Files": (
        "Fichiers d'optimisation de la distribution",
        "Mises à jour déjà téléchargées gardées pour les partager avec d'autres PC.", True),
    "Temporary Files": (
        "Fichiers temporaires de Windows",
        "Dossiers temporaires de Windows et journaux système, fichiers inutilisés depuis plus de 7 jours.", True),
    "Windows Error Reporting Files": (
        "Rapports d'erreurs de Windows",
        "Rapports envoyés ou en attente après le plantage d'une application.", True),
    "System error memory dump files": (
        "Vidage mémoire après un écran bleu",
        "Fichier MEMORY.DMP écrit lors d'un plantage de Windows, utile seulement pour l'analyser.", True),
    "System error minidump files": (
        "Mini-vidages après un écran bleu",
        "Petits fichiers de diagnostic des plantages de Windows.", True),
    "D3D Shader Cache": (
        "Cache des nuanceurs DirectX",
        "Recréé par les jeux et applications 3D au besoin (premier lancement un peu plus lent).", True),
    "Thumbnail Cache": (
        "Miniatures de l'Explorateur",
        "Aperçus des images et documents, recréés à l'affichage des dossiers.", False),
    "Windows Upgrade Log Files": (
        "Journaux de mise à niveau de Windows",
        "Traces de l'installation des versions de Windows, utiles seulement en cas de problème.", True),
    "Setup Log Files": (
        "Journaux d'installation",
        "Fichiers journaux laissés par l'installation de Windows et de ses composants.", True),
    "Temporary Setup Files": (
        "Fichiers d'installation temporaires",
        "Laissés par l'installation de Windows ou d'une mise à niveau.", True),
    "Active Setup Temp Folders": (
        "Fichiers temporaires des installations",
        "Laissés par un programme d'installation qui ne tourne plus.", True),
    "Old ChkDsk Files": (
        "Fragments récupérés par CHKDSK",
        "Morceaux de fichiers perdus retrouvés par la vérification du disque (dossiers FOUND.000).", True),
    "Downloaded Program Files": (
        "Programmes téléchargés (ActiveX)",
        "Contrôles ActiveX et applets Java d'anciennes pages web.", True),
    "Temporary Sync Files": (
        "Fichiers de synchronisation temporaires",
        "Laissés par la synchronisation des dossiers hors connexion.", True),
    "Diagnostic Data Viewer database files": (
        "Données de diagnostic affichées",
        "Base de la visionneuse des données de diagnostic de Windows.", False),
    "RetailDemo Offline Content": (
        "Contenu du mode démonstration",
        "Vidéos et applications du mode démonstration des magasins.", True),
    "Windows Defender": (
        "Fichiers de l'Antivirus Microsoft Defender",
        "Fichiers temporaires de Defender, sans effet sur la protection.", False),
    "Language Pack": (
        "Ressources linguistiques inutilisées",
        "Fichiers des langues qui ne sont ni installées ni utilisées.", False),
    "Device Driver Packages": (
        "Anciennes versions des pilotes",
        "Versions remplacées des pilotes : un pilote ne pourra plus revenir à sa version précédente.", False),
    "Previous Installations": (
        "Installation précédente de Windows",
        "Dossier Windows.old : sans lui, impossible de revenir à la version de Windows d'avant.", False),
    "Upgrade Discarded Files": (
        "Fichiers abandonnés par la mise à niveau",
        "Fichiers mis de côté pendant la mise à niveau de Windows.", False),
    "Windows ESD installation files": (
        "Fichiers d'installation de Windows (ESD)",
        "Nécessaires pour « Réinitialiser ce PC » : à garder sauf manque de place.", False),
}


def system_volume() -> str:
    return (os.environ.get("SystemDrive") or "C:") + "\\"


def available() -> list[str]:
    """Catégories proposées présentes sur ce Windows (lecture du registre, rapide)."""
    names = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ROOT) as root:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(root, i)
                except OSError:
                    break
                i += 1
                if name in HANDLERS:
                    names.append(name)
    except OSError:
        pass
    order = list(HANDLERS)
    return sorted(names, key=order.index)


# ─────────────────────────────────────────────
#  COM (dans le processus à part)
# ─────────────────────────────────────────────
def _interfaces():
    import comtypes
    from comtypes import COMMETHOD, GUID, IUnknown, COMObject

    class IEmptyVolumeCacheCallBack(IUnknown):
        _iid_ = GUID("{6E793361-73C6-11D0-8469-00AA00442901}")
        _methods_ = [
            COMMETHOD([], HRESULT, "ScanProgress", (["in"], c_ulonglong), (["in"], wintypes.DWORD),
                      (["in"], c_wchar_p)),
            COMMETHOD([], HRESULT, "PurgeProgress", (["in"], c_ulonglong), (["in"], c_ulonglong),
                      (["in"], wintypes.DWORD), (["in"], c_wchar_p)),
        ]

    class IEmptyVolumeCache(IUnknown):
        _iid_ = GUID("{8FCE5227-04DA-11d1-A004-00805F8ABE06}")
        _methods_ = [
            COMMETHOD([], HRESULT, "Initialize", (["in"], wintypes.HKEY), (["in"], c_wchar_p),
                      (["out"], POINTER(c_wchar_p)), (["out"], POINTER(c_wchar_p)),
                      (["in", "out"], POINTER(wintypes.DWORD))),
            COMMETHOD([], HRESULT, "GetSpaceUsed", (["out"], POINTER(c_ulonglong)),
                      (["in"], POINTER(IEmptyVolumeCacheCallBack))),
            COMMETHOD([], HRESULT, "Purge", (["in"], c_ulonglong), (["in"], POINTER(IEmptyVolumeCacheCallBack))),
            COMMETHOD([], HRESULT, "ShowProperties", (["in"], wintypes.HWND)),
            COMMETHOD([], HRESULT, "Deactivate", (["out"], POINTER(wintypes.DWORD))),
        ]

    class IEmptyVolumeCache2(IEmptyVolumeCache):
        _iid_ = GUID("{02b7e3ba-4db3-11d2-b2d9-00c04f8eec8c}")
        _methods_ = [
            COMMETHOD([], HRESULT, "InitializeEx", (["in"], wintypes.HKEY), (["in"], c_wchar_p), (["in"], c_wchar_p),
                      (["out"], POINTER(c_wchar_p)), (["out"], POINTER(c_wchar_p)), (["out"], POINTER(c_wchar_p)),
                      (["in", "out"], POINTER(wintypes.DWORD))),
        ]

    class Callback(COMObject):
        """Progression des gestionnaires ; E_ABORT quand l'arrêt est demandé."""
        _com_interfaces_ = [IEmptyVolumeCacheCallBack]

        def __init__(self, job, name, phase):
            super().__init__()
            self.job, self.name, self.phase = job, name, phase

        def IEmptyVolumeCacheCallBack_ScanProgress(self, this, used, flags, status):
            self.job.report(name=self.name, phase=self.phase, size=int(used))
            return E_ABORT if self.job.stopped() else 0

        def IEmptyVolumeCacheCallBack_PurgeProgress(self, this, freed, to_free, flags, status):
            self.job.report(name=self.name, phase=self.phase, freed=int(freed), total=int(to_free))
            return E_ABORT if self.job.stopped() else 0

    return comtypes, IEmptyVolumeCache, IEmptyVolumeCache2, IEmptyVolumeCacheCallBack, Callback


def _hresult(e) -> int:
    return getattr(e, "hresult", None) or (e.args[0] if e.args and isinstance(e.args[0], int) else 0)


def _error(e) -> dict:
    code = _hresult(e)
    if code in (ERROR_ELEVATION_REQUIRED, E_ACCESSDENIED):
        return {"error": "Droits d'administrateur nécessaires.", "admin": True}
    if code == E_ABORT - (1 << 32):
        return {"error": "Arrêté.", "stopped": True}
    text = (e.args[1] if len(e.args) > 1 and isinstance(e.args[1], str) else "") or str(e)
    return {"error": text.strip() or f"Erreur {code & 0xFFFFFFFF:#x}"}


def _open(name, volume, ifaces):
    comtypes, IEVC, IEVC2, _, _ = ifaces
    import comtypes.client
    key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, ROOT + "\\" + name)
    clsid = winreg.QueryValueEx(key, "")[0]
    obj = comtypes.client.CreateObject(clsid, interface=IEVC)
    try:
        obj2 = obj.QueryInterface(IEVC2)
        _display, _desc, _btn, flags = obj2.InitializeEx(key.handle, volume, name, 0)
    except comtypes.COMError as e:
        if e.hresult != E_NOINTERFACE:
            key.Close()
            raise
        _display, _desc, flags = obj.Initialize(key.handle, volume, 0)
    return key, obj, flags


def _deactivate(obj):
    try:
        obj.Deactivate()
    except Exception:
        pass


def scan(payload: dict, job) -> dict:
    """{names, volume} → {name: {size, hide} | {error, admin?}}."""
    ifaces = _interfaces()
    comtypes, _, _, ICB, Callback = ifaces
    comtypes.CoInitialize()
    volume = payload.get("volume") or system_volume()
    result = {}
    for name in payload.get("names") or []:
        if name not in HANDLERS:
            continue
        if job.stopped():
            break
        job.report(force=True, name=name, phase="scan", size=0)
        key = obj = None
        try:
            key, obj, flags = _open(name, volume, ifaces)
            cb = Callback(job, name, "scan")
            size = int(obj.GetSpaceUsed(cb.QueryInterface(ICB)))
            result[name] = {"size": size, "hide": bool(flags & EVCF_DONTSHOWIFZERO) and size == 0}
        except Exception as e:
            result[name] = _error(e)
        finally:
            if obj is not None:
                _deactivate(obj)
            if key is not None:
                key.Close()
        job.report(force=True, name=name, phase="scanned", **result[name])
    return {"handlers": result, "elevated": _elevated()}


def purge(payload: dict, job) -> dict:
    """{names, volume} → {name: {freed, before} | {error}}. Chaque gestionnaire est
    mesuré juste avant d'être vidé (Windows l'exige) puis remesuré."""
    ifaces = _interfaces()
    comtypes, _, _, ICB, Callback = ifaces
    comtypes.CoInitialize()
    volume = payload.get("volume") or system_volume()
    result = {}
    for name in payload.get("names") or []:
        if name not in HANDLERS:
            continue
        if job.stopped():
            result[name] = {"error": "Arrêté.", "stopped": True}
            continue
        job.report(force=True, name=name, phase="purge", freed=0, total=0)
        key = obj = None
        try:
            key, obj, _ = _open(name, volume, ifaces)
            before = int(obj.GetSpaceUsed(Callback(job, name, "measure").QueryInterface(ICB)))
            started = time.monotonic()
            if before:
                obj.Purge(c_ulonglong(-1).value, Callback(job, name, "purge").QueryInterface(ICB))
            result[name] = {"before": before, "seconds": round(time.monotonic() - started, 1)}
        except Exception as e:
            result[name] = _error(e)
        finally:
            if obj is not None:
                _deactivate(obj)
            if key is not None:
                key.Close()
        if "error" not in result[name]:
            # Ce qui reste (fichiers encore utilisés, trop récents…)
            after = scan({"names": [name], "volume": volume}, _Quiet(job)).get("handlers", {}).get(name, {})
            left = after.get("size", 0) if "error" not in after else 0
            result[name].update(freed=max(0, result[name]["before"] - left), left=left)
        job.report(force=True, name=name, phase="purged", **result[name])
    return {"handlers": result, "elevated": _elevated()}


class _Quiet:
    """Job sans progression (nouvelle mesure après le nettoyage)."""

    def __init__(self, job):
        self._job = job

    def report(self, force=False, **data):
        pass

    def stopped(self):
        return self._job.stopped()


def _elevated() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import admin
    if admin.is_job_argv():
        admin.serve({"scan": scan, "purge": purge})
    else:
        class _Print:
            def report(self, force=False, **data):
                pass

            def stopped(self):
                return False
        for n, r in scan({"names": available()}, _Print())["handlers"].items():
            print(f"{n:40} {r}")
