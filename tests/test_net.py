"""Onglet Analyse du réseau : wifi.py (canaux, éléments des balises, encombrement,
lecture réelle si une carte Wi-Fi est là) et speedtest.py (calculs, déroulement
avec un faux serveur : aucun octet n'est envoyé sur Internet)."""

from tests import _env  # noqa: F401  (données temporaires)

import time
import unittest
from unittest import mock

import speedtest
import wifi


def _ie(eid: int, body: bytes) -> bytes:
    return bytes([eid, len(body)]) + body


def _rsn(*akms: int) -> bytes:
    body = b"\x01\x00" + b"\x00\x0f\xac\x04" + b"\x01\x00" + b"\x00\x0f\xac\x04"
    body += len(akms).to_bytes(2, "little") + b"".join(b"\x00\x0f\xac" + bytes([a]) for a in akms)
    return _ie(48, body + b"\x00\x00")


class ChannelTest(unittest.TestCase):
    def test_channel_of(self):
        self.assertEqual(wifi.channel_of(2412), (1, "2.4"))
        self.assertEqual(wifi.channel_of(2462), (11, "2.4"))
        self.assertEqual(wifi.channel_of(2484), (14, "2.4"))
        self.assertEqual(wifi.channel_of(5300), (60, "5"))
        self.assertEqual(wifi.channel_of(5745), (149, "5"))
        self.assertEqual(wifi.channel_of(5955), (1, "6"))
        self.assertEqual(wifi.channel_of(1000), (0, ""))

    def test_rssi_quality(self):
        self.assertEqual(wifi.rssi_quality(-50), "excellent")
        self.assertEqual(wifi.rssi_quality(-70), "moyen")
        self.assertEqual(wifi.rssi_quality(-90), "très faible")

    def test_span(self):
        self.assertEqual(wifi.span(6, "2.4", 20), (4, 8))
        self.assertEqual(wifi.span(11, "2.4", 40), (7, 15))
        self.assertEqual(wifi.span(60, "5", 160), (36, 64))
        self.assertEqual(wifi.span(44, "5", 80), (36, 48))
        self.assertEqual(wifi.span(157, "5", 40), (157, 161))
        self.assertEqual(wifi.span(36, "5", 20), (36, 36))
        self.assertEqual(wifi.span(37, "6", 80), (33, 45))


class IeTest(unittest.TestCase):
    def test_security(self):
        self.assertEqual(wifi.parse_ies(_rsn(2), 0x11)["security"], "WPA2")
        self.assertEqual(wifi.parse_ies(_rsn(8), 0x11)["security"], "WPA3")
        self.assertEqual(wifi.parse_ies(_rsn(2, 8), 0x11)["security"], "WPA2/WPA3")
        self.assertEqual(wifi.parse_ies(_rsn(1), 0x11)["security"], "WPA2-Entreprise")
        self.assertEqual(wifi.parse_ies(_ie(221, b"\x00\x50\xf2\x01\x01\x00"), 0x11)["security"], "WPA")
        self.assertEqual(wifi.parse_ies(b"", 0x11)["security"], "WEP")
        self.assertEqual(wifi.parse_ies(b"", 0x01)["security"], "Ouvert")

    def test_width(self):
        ht40 = _ie(61, bytes([6, 0x05]) + bytes(20))         # canal secondaire au-dessus, largeur 40 permise
        self.assertEqual(wifi.parse_ies(ht40, 0)["width"], 40)
        vht80 = _ie(192, bytes([1, 42, 0, 0, 0]))
        self.assertEqual(wifi.parse_ies(ht40 + vht80, 0)["width"], 80)
        vht160 = _ie(192, bytes([1, 42, 50, 0, 0]))
        self.assertEqual(wifi.parse_ies(vht160, 0)["width"], 160)
        # HE en 6 GHz : informations 6 GHz présentes (bit 17), largeur 160
        params = (1 << 17).to_bytes(3, "little")
        he = _ie(255, bytes([36]) + params + bytes([0, 0, 0]) + bytes([37, 0x03, 47, 0, 0]))
        self.assertEqual(wifi.parse_ies(he, 0)["width"], 160)
        self.assertEqual(wifi.parse_ies(b"\x30\xff", 0)["width"], 20)        # élément tronqué : ignoré

    def test_channel_report(self):
        nets = [
            {"ssid": "Moi", "band": "2.4", "channel": 1, "width": 20, "rssi": -40},
            {"ssid": "Voisin A", "band": "2.4", "channel": 1, "width": 20, "rssi": -60},
            {"ssid": "Voisin B", "band": "2.4", "channel": 6, "width": 20, "rssi": -55},
            {"ssid": "Voisin C", "band": "5", "channel": 36, "width": 80, "rssi": -70},
        ]
        rep = wifi.channel_report(nets, own_ssid="Moi")
        self.assertEqual(rep["2.4"]["best"], 11)               # 1 et 6 occupés par des voisins
        ch1 = next(r for r in rep["2.4"]["channels"] if r["channel"] == 1)
        self.assertEqual(ch1["count"], 1)                      # le réseau « Moi » ne compte pas
        self.assertEqual(rep["5"]["best"], 149)                # 36-48 occupés, puis canaux DFS écartés
        self.assertNotIn("6", rep)


class WifiLiveTest(unittest.TestCase):
    def test_status_shape(self):
        st = wifi.WifiService().status()
        self.assertIn("available", st)
        if not st["available"]:
            self.skipTest("pas de carte Wi-Fi")
        self.assertTrue(st["cards"])
        c = st.get("connection")
        if c and not c.get("error"):
            self.assertTrue(0 <= c["signal"] <= 100)
            self.assertTrue(c["ssid"])
            self.assertRegex(c["bssid"], r"^([0-9a-f]{2}:){5}[0-9a-f]{2}$")


class SpeedMathTest(unittest.TestCase):
    def test_server_ms(self):
        h = 'cfSpeedEdge;dur=6, cfSpeedWorker;dur=25, cfL4;desc="?proto=TCP&rtt=50517"'
        self.assertEqual(speedtest.server_ms(h), 25.0)
        self.assertEqual(speedtest.server_ms(""), 0.0)

    def test_jitter_ignores_one_spike(self):
        self.assertAlmostEqual(speedtest.jitter([20, 22, 20, 22]), 2.0)
        self.assertLess(speedtest.jitter([20, 21, 20, 21, 20, 2000, 20, 21, 20, 21, 20]), 5)
        self.assertEqual(speedtest.jitter([20]), 0.0)

    def test_steady_rate_skips_ramp_up(self):
        # 0-3 s : montée (1 Mo/s), puis 10 Mo/s régulier
        pts = [(0.0, 0)]
        for i in range(1, 41):
            t = i * 0.25
            b = int(t * 1e6) if t <= 3 else int(3e6 + (t - 3) * 10e6)
            pts.append((t, b))
        self.assertAlmostEqual(speedtest.steady_rate(pts, 10.0), 10e6, delta=1e5)
        self.assertEqual(speedtest.steady_rate([(0, 0)], 10.0), 0.0)


class _FakeResponse:
    def __init__(self, status=200, headers=None, chunks=()):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = chunks

    def json(self):
        return {"asOrganization": "FAI", "city": "Paris", "country": "FR", "clientIp": "192.0.2.1"}

    @property
    def text(self):
        return "colo=CDG\n"

    def iter_raw(self, size):
        for c in self._chunks:
            time.sleep(0.01)
            yield c

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeClient:
    def __init__(self, *a, **kw):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, params=None):
        return _FakeResponse(headers={"server-timing": "cfSpeedWorker;dur=1"})

    def stream(self, method, url, params=None):
        return _FakeResponse(chunks=[b"x" * 65536] * 50)

    def post(self, url, content=None):
        for _ in content:
            time.sleep(0.005)
        return _FakeResponse()


class SpeedRunTest(unittest.TestCase):
    def test_full_run_with_fake_server(self):
        events = []
        bridge = mock.Mock()
        bridge.emit.side_effect = lambda ev, p: events.append((ev, p))
        wf = mock.Mock()
        wf.status.return_value = {"connection": {"ssid": "Box", "iface": "Wi-Fi", "rssi": -50, "band": "5", "channel": 36}}
        with mock.patch.object(speedtest, "_client", _FakeClient), \
                mock.patch.object(speedtest, "PHASE_SECONDS", 1.0), \
                mock.patch.object(speedtest, "local_interface", return_value=("Wi-Fi", "192.0.2.1")), \
                mock.patch.object(speedtest.storage, "write_json", return_value=True) as save, \
                mock.patch.object(speedtest.SpeedTest, "history", return_value=[]):
            st = speedtest.SpeedTest(bridge, wf)
            st.start()
            st._thread.join(timeout=15)
        s = st.state()
        self.assertFalse(s["running"])
        self.assertEqual(s["phase"], "done", s.get("error"))
        r = s["result"]
        self.assertGreater(r["down"], 0)
        self.assertGreater(r["up"], 0)
        self.assertEqual(r["isp"], "FAI")
        self.assertEqual(r["colo"], "CDG")
        self.assertEqual(r["connection"]["kind"], "wifi")
        self.assertEqual(r["connection"]["ssid"], "Box")
        self.assertTrue(s["series"]["down"] and s["series"]["up"])
        self.assertIn("net:speed", {e for e, _ in events})
        save.assert_called_once()

    def test_stop(self):
        bridge = mock.Mock()
        with mock.patch.object(speedtest, "_client", _FakeClient), mock.patch.object(speedtest, "PHASE_SECONDS", 5.0):
            st = speedtest.SpeedTest(bridge)
            st.start()
            time.sleep(0.5)
            st.stop()
            st._thread.join(timeout=10)
        self.assertEqual(st.state()["phase"], "stopped")

    def test_explain_errors(self):
        self.assertIn("réessayez", speedtest._explain(RuntimeError("HTTP 429")))
        self.assertIn("Internet", speedtest._explain(OSError("[Errno 11001] getaddrinfo failed")))


if __name__ == "__main__":
    unittest.main()
