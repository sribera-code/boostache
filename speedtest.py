"""Test de débit Internet pour l'onglet Analyse du réseau : latence et gigue,
débit descendant et montant, latence en charge (le réseau ralentit-il quand
il est plein ?).

Les mesures se font contre les serveurs de test de Cloudflare
(speed.cloudflare.com, ceux de son propre test en ligne) : téléchargement de
données aléatoires (__down) et envoi (__up), sur plusieurs connexions en
parallèle pendant une durée fixe, pour qu'une connexion lente ne fasse pas
durer le test. Le débit retenu est celui du régime établi (après la montée en
charge des connexions). Rien n'est envoyé d'autre que des octets aléatoires.
"""
from __future__ import annotations

import os
import socket
import statistics
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import psutil

import storage
from engine import logger

BASE = "https://speed.cloudflare.com"
HEADERS = {"Referer": f"{BASE}/", "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Boostache"}
STREAMS = 4                  # connexions en parallèle
PHASE_SECONDS = 8.0          # durée du téléchargement, puis de l'envoi
REQUEST_BYTES = 25_000_000   # taille d'une requête (la suivante enchaîne)
CHUNK = 64 * 1024
LATENCY_PINGS = 12
LOADED_EVERY = 0.5           # s entre deux mesures de latence en charge
TICK = 0.25                  # s entre deux points de la courbe
STEADY_FROM = 0.3            # le débit retenu ignore les 30 premiers % (montée en charge)
HISTORY_FILE = storage.DATA_DIR / "speedtests.json"
HISTORY_MAX = 50


def _client(timeout: float = 15.0):
    import ssl
    import httpx
    try:
        import truststore
        verify = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        verify = True
    return httpx.Client(timeout=httpx.Timeout(timeout, write=timeout), verify=verify, headers=HEADERS,
                        follow_redirects=False)


def server_ms(header: str) -> float:
    """Temps passé par le serveur d'après l'en-tête Server-Timing (le plus long des « dur= »)."""
    best = 0.0
    for part in (header or "").split(","):
        for kv in part.split(";"):
            kv = kv.strip()
            if kv.startswith("dur="):
                try:
                    best = max(best, float(kv[4:]))
                except ValueError:
                    pass
    return best


def jitter(values: list[float]) -> float:
    """Gigue : écart moyen entre deux mesures de latence successives, sans les
    20 % d'écarts les plus grands (un seul ping retardé ne fait pas la gigue)."""
    diffs = sorted(abs(b - a) for a, b in zip(values, values[1:]))
    if not diffs:
        return 0.0
    keep = diffs[:max(1, len(diffs) - len(diffs) // 5)]
    return sum(keep) / len(keep)


def steady_rate(points: list[tuple[float, int]], duration: float) -> float:
    """Débit (octets/s) du régime établi : entre STEADY_FROM × durée et la fin.
    points : (secondes depuis le début, octets cumulés)."""
    if len(points) < 2:
        return 0.0
    start = next((p for p in points if p[0] >= duration * STEADY_FROM), points[0])
    end = points[-1]
    if end[0] - start[0] < 0.5:
        start = points[0]
    dt = end[0] - start[0]
    return max(0.0, (end[1] - start[1]) / dt) if dt > 0 else 0.0


def local_interface(host: str) -> tuple[str, str]:
    """(nom de la carte réseau, adresse locale) qu'utilise Windows pour joindre host."""
    try:
        info = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)[0]
        with socket.socket(info[0], socket.SOCK_DGRAM) as s:
            s.connect(info[4][:2])
            ip = s.getsockname()[0]
    except OSError:
        return "", ""
    for name, addrs in psutil.net_if_addrs().items():
        if any(a.address.split("%")[0] == ip for a in addrs):
            return name, ip
    return "", ip


class SpeedTest:
    def __init__(self, bridge, wifi=None):
        self._bridge = bridge
        self._wifi = wifi
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._state: dict = {"running": False}

    # ── Interface ───────────────────────────
    def state(self) -> dict:
        with self._lock:
            return dict(self._state)

    def history(self) -> list[dict]:
        data = storage.read_json(HISTORY_FILE)
        return data if isinstance(data, list) else []

    def clear_history(self) -> bool:
        return storage.write_json(HISTORY_FILE, [])

    def start(self) -> dict:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return dict(self._state)
            self._stop.clear()
            self._state = {"running": True, "phase": "start", "down": None, "up": None, "ping": None,
                           "jitter": None, "series": {"down": [], "up": []}, "progress": 0.0}
            self._thread = threading.Thread(target=self._run, name="speedtest", daemon=True)
            self._thread.start()
            return dict(self._state)

    def stop(self):
        self._stop.set()

    # ── Déroulement ─────────────────────────
    def _set(self, emit: bool = True, **kw):
        with self._lock:
            self._state.update(kw)
            snap = dict(self._state)
        if emit:
            self._bridge.emit("net:speed", snap)

    def _run(self):
        started = time.time()
        try:
            self._set(phase="meta")
            meta = self._meta()
            self._set(server=meta)
            if self._stop.is_set():
                raise _Stopped
            self._set(phase="ping")
            pings = self._latency()
            if not pings:
                raise RuntimeError("Le serveur de test ne répond pas : vérifiez la connexion à Internet.")
            ping = statistics.median(pings)
            self._set(ping=round(ping, 1), jitter=round(jitter(pings), 1))
            down = self._phase("down")
            up = self._phase("up")
            name, ip = local_interface(urlparse(BASE).hostname)
            result = {
                "when": started, "down": down["rate"], "up": up["rate"], "ping": round(ping, 1),
                "jitter": round(jitter(pings), 1), "ping_down": down["loaded"], "ping_up": up["loaded"],
                "bytes": down["bytes"] + up["bytes"], "iface": name, "ip": ip, "isp": meta.get("isp", ""),
                "colo": meta.get("colo", ""), "connection": self._connection_label(name),
            }
            hist = [result] + self.history()
            storage.write_json(HISTORY_FILE, hist[:HISTORY_MAX])
            logger.log(f"Analyse du réseau : ↓ {result['down'] * 8 / 1e6:.1f} Mbit/s, "
                       f"↑ {result['up'] * 8 / 1e6:.1f} Mbit/s, latence {result['ping']} ms")
            self._set(running=False, phase="done", result=result, progress=1.0)
        except _Stopped:
            self._set(running=False, phase="stopped")
        except Exception as e:
            logger.log(f"Analyse du réseau : test de débit impossible : {e}", level="warning")
            self._set(running=False, phase="error", error=_explain(e))

    def _connection_label(self, iface: str) -> dict:
        """Wi-Fi (avec le réseau et le signal) ou carte filaire utilisée pour le test."""
        try:
            st = self._wifi.status() if self._wifi else {}
        except Exception:
            st = {}
        conn = st.get("connection") or {}
        if conn.get("ssid") and conn.get("iface") and conn.get("iface") == iface:
            return {"kind": "wifi", "ssid": conn["ssid"], "rssi": conn.get("rssi"), "band": conn.get("band", ""),
                    "channel": conn.get("channel")}
        return {"kind": "wired" if iface else "", "name": iface}

    def _meta(self) -> dict:
        out = {}
        try:
            with _client(8) as c:
                m = c.get(f"{BASE}/meta").json()
                out = {"isp": m.get("asOrganization", ""), "city": m.get("city", ""), "country": m.get("country", ""),
                       "ip": m.get("clientIp", "")}
                trace = c.get(f"{BASE}/cdn-cgi/trace").text
                for line in trace.splitlines():
                    if line.startswith("colo="):
                        out["colo"] = line[5:].strip()
        except Exception as e:
            logger.log(f"Analyse du réseau : informations du serveur illisibles : {e}", level="warning")
        return out

    def _ping_once(self, client) -> float | None:
        t = time.perf_counter()
        r = client.get(f"{BASE}/__down", params={"bytes": 0})
        elapsed = (time.perf_counter() - t) * 1000
        if r.status_code != 200:
            return None
        srv = server_ms(r.headers.get("server-timing", ""))
        # le temps du serveur ne doit pas manger toute la mesure (horloges différentes)
        return max(elapsed - srv, elapsed * 0.5)

    def _latency(self) -> list[float]:
        out = []
        with _client(5) as c:
            try:
                self._ping_once(c)                     # connexion et TLS : non compté
            except Exception:
                return []
            for i in range(LATENCY_PINGS):
                if self._stop.is_set():
                    raise _Stopped
                try:
                    v = self._ping_once(c)
                except Exception:
                    v = None
                if v is not None:
                    out.append(v)
                self._set(progress=0.1 * (i + 1) / LATENCY_PINGS)
        return out

    def _phase(self, kind: str) -> dict:
        """Téléchargement (down) ou envoi (up) sur STREAMS connexions pendant PHASE_SECONDS."""
        self._set(phase=kind)
        total = [0]
        lock = threading.Lock()
        t0 = time.perf_counter()
        deadline = t0 + PHASE_SECONDS
        done = threading.Event()
        errors: list[str] = []

        def add(n):
            with lock:
                total[0] += n

        def worker():
            payload = os.urandom(CHUNK)
            try:
                with _client(PHASE_SECONDS + 5) as c:
                    while not done.is_set() and time.perf_counter() < deadline:
                        if kind == "down":
                            with c.stream("GET", f"{BASE}/__down", params={"bytes": REQUEST_BYTES}) as r:
                                if r.status_code != 200:
                                    errors.append(f"HTTP {r.status_code}")
                                    return
                                for part in r.iter_raw(CHUNK):
                                    add(len(part))
                                    if done.is_set() or time.perf_counter() >= deadline:
                                        break
                        else:
                            def body():
                                sent = 0
                                while sent < REQUEST_BYTES and not done.is_set() and time.perf_counter() < deadline:
                                    yield payload
                                    sent += len(payload)
                                    add(len(payload))
                            r = c.post(f"{BASE}/__up", content=body())
                            if r.status_code != 200:
                                errors.append(f"HTTP {r.status_code}")
                                return
            except Exception as e:
                if not done.is_set() and time.perf_counter() < deadline:
                    errors.append(str(e) or type(e).__name__)

        loaded: list[float] = []

        def pinger():
            try:
                with _client(5) as c:
                    while not done.is_set() and time.perf_counter() < deadline:
                        try:
                            v = self._ping_once(c)
                            if v is not None:
                                loaded.append(v)
                        except Exception:
                            pass
                        done.wait(LOADED_EVERY)
            except Exception:
                pass

        threads = [threading.Thread(target=worker, daemon=True, name=f"speed-{kind}") for _ in range(STREAMS)]
        threads.append(threading.Thread(target=pinger, daemon=True, name=f"speed-{kind}-ping"))
        for t in threads:
            t.start()
        points: list[tuple[float, int]] = [(0.0, 0)]
        base_progress = 0.1 if kind == "down" else 0.55
        try:
            while time.perf_counter() < deadline:
                if self._stop.is_set():
                    raise _Stopped
                time.sleep(TICK)
                now = time.perf_counter() - t0
                with lock:
                    points.append((now, total[0]))
                # débit instantané : sur la dernière seconde
                ref = next((p for p in points if p[0] >= now - 1.0), points[0])
                inst = (points[-1][1] - ref[1]) / (now - ref[0]) if now > ref[0] else 0.0
                with self._lock:
                    self._state["series"][kind].append([round(now, 2), round(inst)])
                    self._state["progress"] = base_progress + 0.45 * min(1.0, now / PHASE_SECONDS)
                    self._state["live"] = round(inst)
                    if errors and not total[0]:
                        break
                self._set()
        finally:
            done.set()
        for t in threads:
            t.join(timeout=2.0)          # une requête bloquée finit seule (fil de fond)
        if not total[0] and errors:
            raise RuntimeError(errors[0])
        rate = round(steady_rate(points, PHASE_SECONDS))
        res = {"rate": rate, "bytes": total[0], "loaded": round(statistics.median(loaded), 1) if loaded else None}
        self._set(**{kind: rate, f"ping_{kind}": res["loaded"], "live": None})
        return res


class _Stopped(Exception):
    pass


def _explain(e: Exception) -> str:
    text = str(e) or type(e).__name__
    low = text.lower()
    if "429" in text:
        return "Le serveur de test refuse pour l'instant (trop de tests) : réessayez dans quelques minutes."
    if "getaddrinfo" in low or "name resolution" in low or "11001" in text:
        return "Pas d'accès à Internet (adresse du serveur de test introuvable)."
    if "timed out" in low or "timeout" in low:
        return "Le serveur de test ne répond pas assez vite : la connexion est peut-être coupée."
    return text
