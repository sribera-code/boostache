"""Cartes graphiques pour la section Performances, comme le Gestionnaire des
tâches : utilisation de chaque moteur (3D, copie, vidéo…), mémoire dédiée et
partagée, et part de chaque processus. Aucun droit d'administrateur requis.

Les cartes (nom, mémoire, LUID) viennent de DXGI ; les mesures, des compteurs
de performance de Windows « GPU Engine », « GPU Adapter Memory » et « GPU
Process Memory » (PDH), dont les instances portent le LUID de la carte :
  pid_1234_luid_0x00000000_0x00017E70_phys_0_eng_0_engtype_3D
"""
from __future__ import annotations

import ctypes
import re
import threading
import time
from ctypes import wintypes

from engine import logger

DXGI_ADAPTER_FLAG_SOFTWARE = 2          # Microsoft Basic Render Driver
PDH_MORE_DATA = 0x800007D2
PDH_FMT_DOUBLE = 0x200
PDH_FMT_NOCAP100 = 0x8000

ENGINE_PATH = r"\GPU Engine(*)\Utilization Percentage"
ADAPTER_DEDICATED = r"\GPU Adapter Memory(*)\Dedicated Usage"
ADAPTER_SHARED = r"\GPU Adapter Memory(*)\Shared Usage"
PROCESS_DEDICATED = r"\GPU Process Memory(*)\Dedicated Usage"

_LUID_RE = re.compile(r"luid_(0x[0-9a-f]+_0x[0-9a-f]+)", re.I)
_PID_RE = re.compile(r"^pid_(\d+)_", re.I)
_ENGINE_RE = re.compile(r"luid_(0x[0-9a-f]+_0x[0-9a-f]+)_phys_(\d+)_eng_(\d+)_engtype_(.*)$", re.I)


# ─────────────────────────────────────────────
#  DXGI : liste des cartes
# ─────────────────────────────────────────────
class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class DXGI_ADAPTER_DESC1(ctypes.Structure):
    _fields_ = [("Description", wintypes.WCHAR * 128), ("VendorId", wintypes.UINT), ("DeviceId", wintypes.UINT),
                ("SubSysId", wintypes.UINT), ("Revision", wintypes.UINT), ("DedicatedVideoMemory", ctypes.c_size_t),
                ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                ("AdapterLuid", LUID), ("Flags", wintypes.UINT)]


class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


IID_IDXGIFactory1 = GUID(0x770AAE78, 0xF26F, 0x4DBA, (ctypes.c_ubyte * 8)(0xA8, 0x29, 0x25, 0x3C, 0x83, 0xD1, 0xB3, 0x87))

# Rangs dans les tables de méthodes COM
_RELEASE = 2
_FACTORY1_ENUM_ADAPTERS1 = 12
_ADAPTER1_GET_DESC1 = 10


def _method(obj: ctypes.c_void_p, index: int, *argtypes):
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)(vtbl[index])


def _release(obj: ctypes.c_void_p):
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtbl[_RELEASE])(obj)


def luid_key(high: int, low: int) -> str:
    """LUID écrit comme dans les noms d'instances PDH (« 0x00000000_0x00017e70 »)."""
    return f"0x{high & 0xFFFFFFFF:08x}_0x{low & 0xFFFFFFFF:08x}"


def list_adapters() -> list[dict]:
    """Cartes graphiques matérielles, dans l'ordre de DXGI : nom, fabricant,
    mémoire dédiée et partagée (octets), LUID."""
    try:
        dxgi = ctypes.WinDLL("dxgi")
    except OSError:
        return []
    factory = ctypes.c_void_p()
    if dxgi.CreateDXGIFactory1(ctypes.byref(IID_IDXGIFactory1), ctypes.byref(factory)) != 0 or not factory:
        return []
    out = []
    try:
        enum = _method(factory, _FACTORY1_ENUM_ADAPTERS1, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))
        i = 0
        while i < 16:
            adapter = ctypes.c_void_p()
            try:
                enum(factory, i, ctypes.byref(adapter))
            except OSError:          # DXGI_ERROR_NOT_FOUND : fin de la liste
                break
            i += 1
            try:
                desc = DXGI_ADAPTER_DESC1()
                _method(adapter, _ADAPTER1_GET_DESC1, ctypes.POINTER(DXGI_ADAPTER_DESC1))(adapter, ctypes.byref(desc))
            except OSError:
                continue
            finally:
                _release(adapter)
            if desc.Flags & DXGI_ADAPTER_FLAG_SOFTWARE:
                continue
            luid = luid_key(desc.AdapterLuid.HighPart, desc.AdapterLuid.LowPart)
            if any(a["luid"] == luid for a in out):      # même carte vue deux fois
                continue
            out.append({"name": " ".join(desc.Description.split()), "vendor": desc.VendorId,
                        "dedicated": desc.DedicatedVideoMemory, "shared": desc.SharedSystemMemory, "luid": luid})
    finally:
        _release(factory)
    for n, a in enumerate(out):
        a["id"] = f"gpu{n}"
        a["index"] = n
    return out


# ─────────────────────────────────────────────
#  PDH : compteurs de performance
# ─────────────────────────────────────────────
class _FMT_VALUE(ctypes.Union):
    _fields_ = [("longValue", wintypes.LONG), ("doubleValue", ctypes.c_double), ("largeValue", ctypes.c_longlong)]


class PDH_FMT_COUNTERVALUE(ctypes.Structure):
    _fields_ = [("CStatus", wintypes.DWORD), ("u", _FMT_VALUE)]


class PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [("szName", wintypes.LPWSTR), ("FmtValue", PDH_FMT_COUNTERVALUE)]


_pdh = None


def _pdh_dll():
    global _pdh
    if _pdh is None:
        pdh = ctypes.WinDLL("pdh")
        pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
        pdh.PdhOpenQueryW.restype = wintypes.DWORD
        pdh.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t,
                                              ctypes.POINTER(wintypes.HANDLE)]
        pdh.PdhAddEnglishCounterW.restype = wintypes.DWORD
        pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        pdh.PdhCollectQueryData.restype = wintypes.DWORD
        pdh.PdhGetFormattedCounterArrayW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                                     ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        pdh.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD
        pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
        pdh.PdhCloseQuery.restype = wintypes.DWORD
        _pdh = pdh
    return _pdh


def _read_array(counter) -> list[tuple[str, float]] | None:
    """(instance, valeur) d'un compteur à joker ; None si illisible cette fois."""
    pdh = _pdh_dll()
    size = wintypes.DWORD(0)
    count = wintypes.DWORD(0)
    fmt = PDH_FMT_DOUBLE | PDH_FMT_NOCAP100
    for _ in range(3):                    # des instances peuvent apparaître entre les deux appels
        status = pdh.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size), ctypes.byref(count), None)
        if status == 0:
            return []
        if status != PDH_MORE_DATA:
            return None
        buf = (ctypes.c_byte * size.value)()
        status = pdh.PdhGetFormattedCounterArrayW(counter, fmt, ctypes.byref(size), ctypes.byref(count), buf)
        if status == PDH_MORE_DATA:
            continue
        if status != 0:
            return None
        items = ctypes.cast(buf, ctypes.POINTER(PDH_FMT_COUNTERVALUE_ITEM_W))
        return [(items[i].szName or "", items[i].FmtValue.u.doubleValue)
                for i in range(count.value) if items[i].FmtValue.CStatus in (0, 1)]
    return None


def summarize(engines, adapter_ded, adapter_shared, process_ded, adapters: list[dict]):
    """Mesures brutes → par carte {u, d, s, e: {type: %}} et par pid {carte: [%, octets dédiés]}.

    Comme le Gestionnaire des tâches : un moteur vaut la somme de ses
    processus, une carte le plus occupé de ses moteurs, un type de moteur
    (3D, Copy…) le plus occupé des moteurs de ce type ; un processus vaut son
    moteur le plus occupé."""
    by_luid = {a["luid"]: a["id"] for a in adapters}
    engine_load: dict[tuple, float] = {}
    engine_type: dict[tuple, str] = {}
    pids: dict[int, dict[str, list]] = {}
    pid_engine: dict[tuple, float] = {}
    for name, value in engines or ():
        m = _ENGINE_RE.search(name)
        if not m:
            continue
        gid = by_luid.get(m.group(1).lower())
        if gid is None:
            continue
        eng = (gid, m.group(2), m.group(3))
        engine_load[eng] = engine_load.get(eng, 0.0) + value
        engine_type[eng] = m.group(4)
        pm = _PID_RE.match(name)
        if pm and value > 0:
            key = (int(pm.group(1)), eng)
            pid_engine[key] = pid_engine.get(key, 0.0) + value
    for (pid, (gid, _, _)), value in pid_engine.items():
        slot = pids.setdefault(pid, {}).setdefault(gid, [0.0, 0])
        slot[0] = max(slot[0], min(100.0, value))
    for name, value in process_ded or ():
        pm = _PID_RE.match(name)
        lm = _LUID_RE.search(name)
        gid = by_luid.get(lm.group(1).lower()) if lm else None
        if pm and gid is not None and value > 0:
            pids.setdefault(int(pm.group(1)), {}).setdefault(gid, [0.0, 0])[1] += int(value)

    out = {a["id"]: {"u": 0.0, "d": 0, "s": 0, "e": {}} for a in adapters}
    for eng, load in engine_load.items():
        g = out[eng[0]]
        load = min(100.0, load)
        g["u"] = max(g["u"], load)
        t = engine_type[eng]
        if t:
            g["e"][t] = max(g["e"].get(t, 0.0), load)
    for rows, field in ((adapter_ded, "d"), (adapter_shared, "s")):
        for name, value in rows or ():
            lm = _LUID_RE.search(name)
            gid = by_luid.get(lm.group(1).lower()) if lm else None
            if gid is not None:
                out[gid][field] += int(value)
    for g in out.values():
        g["u"] = round(g["u"], 1)
        g["e"] = {t: round(v, 1) for t, v in g["e"].items()}
    for per in pids.values():
        for slot in per.values():
            slot[0] = round(slot[0], 1)
    return out, pids


class GpuMonitor:
    """Lit les cartes une fois (DXGI), puis les compteurs à chaque mesure.
    sample() n'est appelé que par le fil d'échantillonnage de PerfService."""

    def __init__(self):
        self._lock = threading.Lock()
        self._adapters: list[dict] | None = None
        self._query = None
        self._counters: dict[str, object] = {}
        self._last: dict[str, list] = {}
        self._failed = False
        self._checked_at = 0.0

    def adapters(self, refresh: bool = False) -> list[dict]:
        with self._lock:
            if self._adapters is None or refresh:
                try:
                    self._adapters = list_adapters()
                except Exception as e:
                    logger.log(f"Performances : cartes graphiques illisibles : {e}", level="warning")
                    self._adapters = []
            return list(self._adapters)

    def _open(self) -> bool:
        if self._query is not None:
            return True
        if self._failed:
            return False
        pdh = _pdh_dll()
        q = wintypes.HANDLE()
        if pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0:
            self._failed = True
            return False
        counters = {}
        for path in (ENGINE_PATH, ADAPTER_DEDICATED, ADAPTER_SHARED, PROCESS_DEDICATED):
            c = wintypes.HANDLE()
            if pdh.PdhAddEnglishCounterW(q, path, 0, ctypes.byref(c)) == 0:
                counters[path] = c
        if ENGINE_PATH not in counters:
            pdh.PdhCloseQuery(q)
            self._failed = True
            logger.log("Performances : compteurs de la carte graphique indisponibles", level="warning")
            return False
        self._query = q
        self._counters = counters
        self._last = {}
        pdh.PdhCollectQueryData(q)          # référence : l'utilisation se mesure entre deux lectures
        return True

    def sample(self) -> tuple[dict, dict]:
        adapters = self.adapters()
        if not adapters or not self._open():
            return {}, {}
        if _pdh_dll().PdhCollectQueryData(self._query) != 0:
            return {}, {}
        raw = {}
        for path, counter in self._counters.items():
            rows = _read_array(counter)
            if rows is None:                 # lecture ratée (rare) : on garde la précédente
                rows = self._last.get(path, [])
            raw[path] = self._last[path] = rows
        if self._unknown_luid(raw.get(ADAPTER_DEDICATED), adapters):
            adapters = self.adapters(refresh=True)
        return summarize(raw.get(ENGINE_PATH), raw.get(ADAPTER_DEDICATED), raw.get(ADAPTER_SHARED),
                         raw.get(PROCESS_DEDICATED), adapters)

    def _unknown_luid(self, rows, adapters) -> bool:
        """Carte apparue ou LUID changé (pilote réinstallé…) : liste relue, au plus toutes les 30 s.
        Les cartes logicielles (Basic Render) ont aussi des instances : d'où le délai."""
        now = time.monotonic()
        if now - self._checked_at < 30:
            return False
        self._checked_at = now
        known = {a["luid"] for a in adapters}
        seen = {m.group(1).lower() for name, _ in rows or () if (m := _LUID_RE.search(name))}
        return bool(seen - known) and {a["luid"] for a in list_adapters()} != known

    def close(self):
        if self._query is not None:
            try:
                _pdh_dll().PdhCloseQuery(self._query)
            except Exception:
                pass
        self._query = None
        self._counters = {}
        self._last = {}
