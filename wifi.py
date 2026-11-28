"""Wi-Fi pour l'onglet Analyse du réseau (section Performances) : connexion en
cours (signal, canal, débit du lien, sécurité), réseaux à proximité et
encombrement des canaux, comme un analyseur Wi-Fi.

Tout passe par l'API Wi-Fi native de Windows (wlanapi.dll), sans droits
d'administrateur. Depuis Windows 11 24H2, Windows peut exiger l'autorisation
« Localisation » pour donner les noms des réseaux : on le signale alors.
"""
from __future__ import annotations

import ctypes
import math
import threading
import time
import winreg
from ctypes import wintypes

ERROR_ACCESS_DENIED = 5
ERROR_NDIS_DOT11_POWER_STATE_INVALID = 0x80342002     # radio coupée

WLAN_OPCODE_CURRENT_CONNECTION = 7
WLAN_OPCODE_CHANNEL = 8
WLAN_OPCODE_RSSI = 0x10000102
DOT11_BSS_TYPE_ANY = 3
WLAN_STATE_CONNECTED = 1
SCAN_WAIT = 4.0          # s laissées au pilote pour balayer les canaux

STATES = {0: "non prêt", 1: "connecté", 2: "connexion ad hoc", 3: "déconnexion…", 4: "déconnecté",
          5: "association…", 6: "recherche…", 7: "authentification…"}
PHY = {4: "802.11a", 5: "802.11b", 6: "802.11g", 7: "Wi-Fi 4 (802.11n)", 8: "Wi-Fi 5 (802.11ac)",
       9: "802.11ad", 10: "Wi-Fi 6 (802.11ax)", 11: "Wi-Fi 7 (802.11be)"}
AUTH = {1: "Ouvert", 2: "WEP", 3: "WPA-Entreprise", 4: "WPA-Personnel", 6: "WPA2-Entreprise", 7: "WPA2-Personnel",
        8: "WPA3-Entreprise 192 bits", 9: "WPA3-Personnel", 10: "Ouvert chiffré (OWE)", 11: "WPA3-Entreprise"}
CIPHER = {0: "aucun", 1: "WEP", 2: "TKIP", 4: "AES (CCMP)", 5: "WEP", 8: "GCMP", 9: "GCMP-256", 10: "CCMP-256",
          0x100: "WEP"}
WEAK_AUTH = {1, 2, 3, 4}            # ouvert, WEP, WPA : à signaler

NET_CLASS = r"SYSTEM\CurrentControlSet\Control\Network\{4D36E972-E325-11CE-BFC1-08002BE10318}"


# ─────────────────────────────────────────────
#  Structures de wlanapi.h
# ─────────────────────────────────────────────
class GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]

    def __str__(self):
        d = bytes(self.Data4)
        return f"{{{self.Data1:08X}-{self.Data2:04X}-{self.Data3:04X}-{d[:2].hex().upper()}-{d[2:].hex().upper()}}}"


class WLAN_INTERFACE_INFO(ctypes.Structure):
    _fields_ = [("InterfaceGuid", GUID), ("strInterfaceDescription", wintypes.WCHAR * 256), ("isState", ctypes.c_int)]


class WLAN_INTERFACE_INFO_LIST(ctypes.Structure):
    _fields_ = [("dwNumberOfItems", wintypes.DWORD), ("dwIndex", wintypes.DWORD),
                ("InterfaceInfo", WLAN_INTERFACE_INFO * 1)]


class DOT11_SSID(ctypes.Structure):
    _fields_ = [("uSSIDLength", wintypes.ULONG), ("ucSSID", ctypes.c_ubyte * 32)]


class WLAN_ASSOCIATION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("dot11Ssid", DOT11_SSID), ("dot11BssType", ctypes.c_int), ("dot11Bssid", ctypes.c_ubyte * 6),
                ("dot11PhyType", ctypes.c_int), ("uDot11PhyIndex", wintypes.ULONG),
                ("wlanSignalQuality", wintypes.ULONG), ("ulRxRate", wintypes.ULONG), ("ulTxRate", wintypes.ULONG)]


class WLAN_SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("bSecurityEnabled", wintypes.BOOL), ("bOneXEnabled", wintypes.BOOL),
                ("dot11AuthAlgorithm", ctypes.c_int), ("dot11CipherAlgorithm", ctypes.c_int)]


class WLAN_CONNECTION_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("isState", ctypes.c_int), ("wlanConnectionMode", ctypes.c_int),
                ("strProfileName", wintypes.WCHAR * 256),
                ("wlanAssociationAttributes", WLAN_ASSOCIATION_ATTRIBUTES),
                ("wlanSecurityAttributes", WLAN_SECURITY_ATTRIBUTES)]


class WLAN_RATE_SET(ctypes.Structure):
    _fields_ = [("uRateSetLength", wintypes.ULONG), ("usRateSet", wintypes.USHORT * 126)]


class WLAN_BSS_ENTRY(ctypes.Structure):
    _fields_ = [("dot11Ssid", DOT11_SSID), ("uPhyId", wintypes.ULONG), ("dot11Bssid", ctypes.c_ubyte * 6),
                ("dot11BssType", ctypes.c_int), ("dot11BssPhyType", ctypes.c_int), ("lRssi", wintypes.LONG),
                ("uLinkQuality", wintypes.ULONG), ("bInRegDomain", ctypes.c_ubyte), ("usBeaconPeriod", wintypes.USHORT),
                ("ullTimestamp", ctypes.c_ulonglong), ("ullHostTimestamp", ctypes.c_ulonglong),
                ("usCapabilityInformation", wintypes.USHORT), ("ulChCenterFrequency", wintypes.ULONG),
                ("wlanRateSet", WLAN_RATE_SET), ("ulIeOffset", wintypes.ULONG), ("ulIeSize", wintypes.ULONG)]


class WLAN_BSS_LIST(ctypes.Structure):
    _fields_ = [("dwTotalSize", wintypes.DWORD), ("dwNumberOfItems", wintypes.DWORD),
                ("wlanBssEntries", WLAN_BSS_ENTRY * 1)]


_wlan = None


def _api():
    global _wlan
    if _wlan is None:
        w = ctypes.WinDLL("wlanapi")
        w.WlanOpenHandle.argtypes = [wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
                                     ctypes.POINTER(wintypes.HANDLE)]
        w.WlanCloseHandle.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        w.WlanEnumInterfaces.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                         ctypes.POINTER(ctypes.POINTER(WLAN_INTERFACE_INFO_LIST))]
        w.WlanQueryInterface.argtypes = [wintypes.HANDLE, ctypes.POINTER(GUID), ctypes.c_int, ctypes.c_void_p,
                                         ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_void_p),
                                         ctypes.c_void_p]
        w.WlanScan.argtypes = [wintypes.HANDLE, ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        w.WlanGetNetworkBssList.argtypes = [wintypes.HANDLE, ctypes.POINTER(GUID), ctypes.c_void_p, ctypes.c_int,
                                            wintypes.BOOL, ctypes.c_void_p, ctypes.POINTER(ctypes.POINTER(WLAN_BSS_LIST))]
        w.WlanFreeMemory.argtypes = [ctypes.c_void_p]
        for f in ("WlanOpenHandle", "WlanCloseHandle", "WlanEnumInterfaces", "WlanQueryInterface", "WlanScan",
                  "WlanGetNetworkBssList"):
            getattr(w, f).restype = wintypes.DWORD
        _wlan = w
    return _wlan


# ─────────────────────────────────────────────
#  Fonctions pures (testées sans carte Wi-Fi)
# ─────────────────────────────────────────────
def mac(raw) -> str:
    return ":".join(f"{b:02x}" for b in bytes(raw))


def ssid_text(s: DOT11_SSID) -> str:
    raw = bytes(s.ucSSID[:min(32, s.uSSIDLength)])
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def channel_of(freq_mhz: float) -> tuple[int, str]:
    """Fréquence centrale (MHz) → (canal, bande)."""
    f = round(freq_mhz)
    if f == 2484:
        return 14, "2.4"
    if 2400 <= f < 2500:
        return (f - 2407) // 5, "2.4"
    if 5000 <= f < 5925:
        return (f - 5000) // 5, "5"
    if 5925 <= f <= 7125:
        return (f - 5950) // 5, "6"
    return 0, ""


def rssi_quality(rssi: int) -> str:
    if rssi >= -55:
        return "excellent"
    if rssi >= -67:
        return "bon"
    if rssi >= -75:
        return "moyen"
    if rssi >= -82:
        return "faible"
    return "très faible"


def parse_ies(data: bytes, capability: int) -> dict:
    """Éléments d'information d'une balise : sécurité (RSN, WPA), largeur du canal
    (HT, VHT, HE en 6 GHz)."""
    rsn = wpa = None
    width = 20
    i = 0
    while i + 2 <= len(data):
        eid, n = data[i], data[i + 1]
        body = data[i + 2:i + 2 + n]
        i += 2 + n
        if len(body) < n:
            break
        if eid == 48:                                   # RSN : WPA2 / WPA3
            rsn = _rsn_akms(body)
        elif eid == 221 and body[:4] == b"\x00\x50\xf2\x01":   # WPA (ancien)
            wpa = True
        elif eid == 61 and len(body) >= 2:              # HT : 40 MHz
            if body[1] & 0x03 in (1, 3) and body[1] & 0x04:
                width = max(width, 40)
        elif eid == 192 and len(body) >= 3:             # VHT : 80 / 160 MHz
            width = max(width, _vht_width(body[0], body[1], body[2]))
        elif eid == 255 and len(body) >= 7 and body[0] == 36:     # HE Operation
            params = body[1] | body[2] << 8 | body[3] << 16
            off = 7
            if params & (1 << 14) and len(body) >= off + 3:
                width = max(width, _vht_width(body[off], body[off + 1], body[off + 2]))
                off += 3
            if params & (1 << 15):
                off += 1
            if params & (1 << 17) and len(body) >= off + 2:
                width = max(width, (20, 40, 80, 160)[body[off + 1] & 0x03])
    return {"security": _security_label(rsn, wpa, capability), "width": width}


def _vht_width(w: int, ccfs0: int, ccfs1: int) -> int:
    if w == 1:
        return 160 if ccfs1 and abs(ccfs1 - ccfs0) == 8 else 80
    if w in (2, 3):
        return 160
    return 20


def _rsn_akms(body: bytes) -> set[int]:
    """Types d'authentification (AKM) annoncés dans l'élément RSN."""
    try:
        off = 2 + 4                                      # version, chiffrement de groupe
        n = int.from_bytes(body[off:off + 2], "little")
        off += 2 + 4 * n
        n = int.from_bytes(body[off:off + 2], "little")
        off += 2
        return {body[off + 4 * k + 3] for k in range(n) if off + 4 * k + 4 <= len(body)}
    except (IndexError, ValueError):
        return set()


def _security_label(rsn: set[int] | None, wpa: bool | None, capability: int) -> str:
    if rsn is not None:
        sae = bool(rsn & {8, 24})
        psk = bool(rsn & {2, 6})
        ent = bool(rsn & {1, 3, 5, 11, 12, 13})
        if rsn & {18}:
            return "OWE"
        if sae and psk:
            return "WPA2/WPA3"
        if sae:
            return "WPA3"
        if rsn & {12, 13}:
            return "WPA3-Entreprise"
        if ent:
            return "WPA2-Entreprise"
        return "WPA2"
    if wpa:
        return "WPA"
    return "WEP" if capability & 0x10 else "Ouvert"


# Blocs de canaux 5 GHz occupés selon la largeur (canaux de 20 MHz)
_BLOCKS_5 = {
    40: [(36, 40), (44, 48), (52, 56), (60, 64), (100, 104), (108, 112), (116, 120), (124, 128), (132, 136),
         (140, 144), (149, 153), (157, 161), (165, 169)],
    80: [(36, 48), (52, 64), (100, 112), (116, 128), (132, 144), (149, 161)],
    160: [(36, 64), (100, 128), (149, 177)],
}
CANDIDATES = {"2.4": [1, 6, 11], "5": [36, 40, 44, 48, 52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128,
                                       132, 136, 140, 149, 153, 157, 161]}
DFS = set(range(52, 145))           # canaux 5 GHz soumis à la détection de radars


def span(ch: int, band: str, width: int) -> tuple[int, int]:
    """Canaux de 20 MHz (premier, dernier) couverts par un réseau."""
    if band == "2.4":
        half = 2 if width < 40 else 4                    # 20 MHz ≈ ±2 canaux, 40 MHz ≈ ±4
        return ch - half, ch + half
    if width > 20 and band == "5":
        for lo, hi in _BLOCKS_5.get(width, []):
            if lo <= ch <= hi:
                return lo, hi
    if width > 20 and band == "6":
        step = width // 20 * 4
        lo = 1 + (ch - 1) // step * step
        return lo, lo + step - 4
    return ch, ch


def channel_report(networks: list[dict], own_ssid: str = "") -> dict:
    """Encombrement par bande : pour chaque canal candidat, la gêne des autres
    réseaux (somme de leurs puissances reçues sur ce canal), et le meilleur.
    Les points d'accès du réseau auquel on est connecté ne comptent pas."""
    out = {}
    for band, candidates in CANDIDATES.items():
        others = [n for n in networks if n["band"] == band and not (own_ssid and n["ssid"] == own_ssid)]
        if not [n for n in networks if n["band"] == band]:
            continue
        rows = []
        for c in candidates:
            power = 0.0
            count = 0
            for n in others:
                lo, hi = span(n["channel"], band, n["width"])
                if band == "2.4":
                    # recouvrement partiel en 2,4 GHz : gêne proportionnelle
                    overlap = max(0.0, 1 - abs(c - n["channel"]) / (hi - n["channel"] + 3))
                else:
                    overlap = 1.0 if lo <= c <= hi else 0.0
                if overlap > 0:
                    count += 1
                    power += overlap * 10 ** (n["rssi"] / 10)
            rows.append({"channel": c, "count": count, "score": round(10 * math.log10(power), 1) if power else None,
                         "dfs": band == "5" and c in DFS})
        def key(r):
            return (r["score"] if r["score"] is not None else -200, r["dfs"], r["channel"])
        best = min(rows, key=key)
        out[band] = {"channels": rows, "best": best["channel"]}
    return out


# ─────────────────────────────────────────────
#  Lecture
# ─────────────────────────────────────────────
def friendly_name(guid: str) -> str:
    """Nom de la carte dans Windows (« Wi-Fi ») d'après son GUID."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{NET_CLASS}\{guid}\Connection") as k:
            return str(winreg.QueryValueEx(k, "Name")[0])
    except OSError:
        return ""


class WifiService:
    def __init__(self):
        self._lock = threading.Lock()
        self._handle = None
        self._scan_lock = threading.Lock()
        self._last_scan: dict | None = None

    def _open(self):
        if self._handle is None:
            h = wintypes.HANDLE()
            ver = wintypes.DWORD()
            err = _api().WlanOpenHandle(2, None, ctypes.byref(ver), ctypes.byref(h))
            if err:
                raise OSError(err, "WlanOpenHandle")
            self._handle = h
        return self._handle

    def close(self):
        with self._lock:
            if self._handle is not None:
                try:
                    _api().WlanCloseHandle(self._handle, None)
                except OSError:
                    pass
                self._handle = None

    def _interfaces(self) -> list[tuple[GUID, str, int]]:
        w = _api()
        pl = ctypes.POINTER(WLAN_INTERFACE_INFO_LIST)()
        if w.WlanEnumInterfaces(self._open(), None, ctypes.byref(pl)):
            return []
        try:
            n = pl.contents.dwNumberOfItems
            arr = ctypes.cast(ctypes.addressof(pl.contents.InterfaceInfo), ctypes.POINTER(WLAN_INTERFACE_INFO))
            out = []
            for i in range(n):
                g = GUID()
                ctypes.memmove(ctypes.byref(g), ctypes.byref(arr[i].InterfaceGuid), ctypes.sizeof(GUID))
                out.append((g, arr[i].strInterfaceDescription, arr[i].isState))
            return out
        finally:
            w.WlanFreeMemory(pl)

    def _query(self, guid: GUID, opcode: int, ctype):
        w = _api()
        size = wintypes.DWORD()
        ptr = ctypes.c_void_p()
        err = w.WlanQueryInterface(self._open(), ctypes.byref(guid), opcode, None, ctypes.byref(size),
                                   ctypes.byref(ptr), None)
        if err or not ptr:
            return None, err
        try:
            val = ctype.from_address(ptr.value)
            copy = ctype()
            ctypes.memmove(ctypes.byref(copy), ctypes.byref(val), ctypes.sizeof(ctype))
            return copy, 0
        finally:
            w.WlanFreeMemory(ptr)

    def _bss_list(self, guid: GUID) -> tuple[list[dict], int]:
        w = _api()
        bl = ctypes.POINTER(WLAN_BSS_LIST)()
        err = w.WlanGetNetworkBssList(self._open(), ctypes.byref(guid), None, DOT11_BSS_TYPE_ANY, False, None,
                                      ctypes.byref(bl))
        if err:
            return [], err
        try:
            base = ctypes.addressof(bl.contents.wlanBssEntries)
            out = []
            for k in range(bl.contents.dwNumberOfItems):
                addr = base + k * ctypes.sizeof(WLAN_BSS_ENTRY)
                e = WLAN_BSS_ENTRY.from_address(addr)
                ies = ctypes.string_at(addr + e.ulIeOffset, e.ulIeSize) if e.ulIeSize else b""
                freq = e.ulChCenterFrequency / 1000
                ch, band = channel_of(freq)
                info = parse_ies(ies, e.usCapabilityInformation)
                out.append({"ssid": ssid_text(e.dot11Ssid), "bssid": mac(e.dot11Bssid), "rssi": int(e.lRssi),
                            "quality": int(e.uLinkQuality), "freq": round(freq), "channel": ch, "band": band,
                            "phy": PHY.get(e.dot11BssPhyType, ""), "width": info["width"],
                            "security": info["security"]})
            return out, 0
        finally:
            w.WlanFreeMemory(bl)

    def status(self) -> dict:
        """Cartes Wi-Fi et connexion en cours (lu chaque seconde par l'onglet)."""
        with self._lock:
            try:
                ifaces = self._interfaces()
            except OSError as e:
                return {"available": False, "error": _wlan_error(e.args[0] if e.args else 0)}
            except Exception:
                return {"available": False}
            if not ifaces:
                return {"available": False}
            cards = []
            conn = None
            for guid, desc, state in ifaces:
                cards.append({"guid": str(guid), "description": desc, "state": STATES.get(state, str(state)),
                              "name": friendly_name(str(guid))})
                if conn is None and state == WLAN_STATE_CONNECTED:
                    conn = self._connection(guid, cards[-1])
            return {"available": True, "cards": cards, "connection": conn}

    def _connection(self, guid: GUID, card: dict) -> dict | None:
        attrs, err = self._query(guid, WLAN_OPCODE_CURRENT_CONNECTION, WLAN_CONNECTION_ATTRIBUTES)
        if attrs is None:
            return {"error": _wlan_error(err)} if err == ERROR_ACCESS_DENIED else None
        a = attrs.wlanAssociationAttributes
        s = attrs.wlanSecurityAttributes
        rssi, _ = self._query(guid, WLAN_OPCODE_RSSI, wintypes.LONG)
        chan, _ = self._query(guid, WLAN_OPCODE_CHANNEL, wintypes.ULONG)
        bssid = mac(a.dot11Bssid)
        conn = {
            "ssid": ssid_text(a.dot11Ssid), "profile": attrs.strProfileName, "bssid": bssid,
            "signal": int(a.wlanSignalQuality), "rssi": int(rssi.value) if rssi is not None else None,
            "phy": PHY.get(a.dot11PhyType, ""), "rx": a.ulRxRate // 1000, "tx": a.ulTxRate // 1000,
            "auth": AUTH.get(s.dot11AuthAlgorithm, str(s.dot11AuthAlgorithm)),
            "cipher": CIPHER.get(s.dot11CipherAlgorithm, str(s.dot11CipherAlgorithm)),
            "weak": s.dot11AuthAlgorithm in WEAK_AUTH, "channel": int(chan.value) if chan is not None else 0,
            "card": card["description"], "iface": card["name"],
        }
        if conn["rssi"] is not None:
            conn["level"] = rssi_quality(conn["rssi"])
        # Fréquence et largeur : dans la liste des points d'accès gardée par Windows (sans balayage)
        try:
            bss, _ = self._bss_list(guid)
        except OSError:
            bss = []
        me = next((b for b in bss if b["bssid"] == bssid), None)
        if me:
            conn.update(freq=me["freq"], band=me["band"], width=me["width"])
            conn["channel"] = conn["channel"] or me["channel"]
        return conn

    def scan(self) -> dict:
        """Balaye les canaux puis rend les réseaux à proximité et l'encombrement des canaux."""
        if not self._scan_lock.acquire(blocking=False):
            with self._scan_lock:          # un balayage est déjà en cours : on attend son résultat
                return self._last_scan or {"networks": []}
        try:
            with self._lock:
                try:
                    ifaces = self._interfaces()
                except OSError as e:
                    return {"networks": [], "error": _wlan_error(e.args[0] if e.args else 0)}
                if not ifaces:
                    return {"networks": [], "error": "Aucune carte Wi-Fi."}
                guid = ifaces[0][0]
                err = _api().WlanScan(self._open(), ctypes.byref(guid), None, None, None)
            if err == ERROR_NDIS_DOT11_POWER_STATE_INVALID or ifaces[0][2] == 0 and err:
                return {"networks": [], "error": "Le Wi-Fi est désactivé."}
            time.sleep(SCAN_WAIT)
            with self._lock:
                nets, err = self._bss_list(guid)
                own = ""
                if ifaces[0][2] == WLAN_STATE_CONNECTED:
                    attrs, _ = self._query(guid, WLAN_OPCODE_CURRENT_CONNECTION, WLAN_CONNECTION_ATTRIBUTES)
                    if attrs is not None:
                        own = ssid_text(attrs.wlanAssociationAttributes.dot11Ssid)
                        own_bssid = mac(attrs.wlanAssociationAttributes.dot11Bssid)
                        for n in nets:
                            n["connected"] = n["bssid"] == own_bssid
            if err:
                return {"networks": [], "error": _wlan_error(err)}
            nets.sort(key=lambda n: -n["rssi"])
            res = {"networks": nets, "own": own, "channels": channel_report(nets, own), "at": time.time()}
            self._last_scan = res
            return res
        finally:
            self._scan_lock.release()


def _wlan_error(code: int) -> str:
    if code == ERROR_ACCESS_DENIED:
        return ("Windows refuse de donner les réseaux Wi-Fi : autorisez la localisation pour les applications "
                "de bureau (Paramètres › Confidentialité et sécurité › Localisation).")
    if code == 1062:            # ERROR_SERVICE_NOT_ACTIVE
        return "Le service Configuration automatique WLAN est arrêté."
    return f"Wi-Fi illisible (code {code})."
