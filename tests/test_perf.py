"""Section Performances (perf.py) : lecture des processus,
regroupement en applications, mesures, fin de tâche. Le seul processus arrêté
est celui que le test lance ; les refus (Boostache, processus de Windows) sont
vérifiés sans rien arrêter."""

from tests import _env  # noqa: F401  (données temporaires)

import os
import subprocess
import sys
import time
import unittest
from unittest import mock

import gpu
import perf


def _spawn_sleeper() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            creationflags=subprocess.CREATE_NO_WINDOW)


class ReadProcessesTest(unittest.TestCase):
    def test_reads_every_process_in_one_call(self):
        raw = perf.read_processes()
        pids = {p["pid"] for p in raw}
        self.assertIn(os.getpid(), pids)
        self.assertIn(4, pids)                       # System
        me = next(p for p in raw if p["pid"] == os.getpid())
        self.assertTrue(me["name"].lower().startswith("python"))
        self.assertGreater(me["mem"], 1 << 20)       # mémoire privée
        self.assertGreater(me["threads"], 0)
        self.assertGreater(me["cpu"], 0)             # temps processeur (100 ns)

    def test_performance_info(self):
        info = perf.performance_info()
        self.assertGreater(info["commit"], 0)
        self.assertGreater(info["commit_limit"], info["commit"])
        self.assertGreater(info["processes"], 10)

    def test_disk_label(self):
        self.assertEqual(perf.disk_label("PhysicalDrive1", {1: ["D:", "C:"]}), "Disque 1 (C: D:)")
        self.assertEqual(perf.disk_label("PhysicalDrive3", {}), "Disque 3")
        self.assertEqual(perf.disk_label("autre", {}), "autre")


class GroupsTest(unittest.TestCase):
    def setUp(self):
        self.svc = perf.PerfService()
        self.child = _spawn_sleeper()

    def tearDown(self):
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait()

    def test_groups_and_categories(self):
        self.svc._read_procs()
        time.sleep(0.3)
        res = self.svc._read_procs()
        groups = res["groups"]
        by_key = {g["key"]: g for g in groups}
        own = by_key[perf.OWN_KEY]
        self.assertEqual(own["label"], "Boostache")
        self.assertEqual([p["pid"] for p in own["procs"]], [os.getpid()])
        # Le processus lancé est dans le groupe de son exécutable, pas dans celui de Boostache
        other = next(g for g in groups if any(p["pid"] == self.child.pid for p in g["procs"]))
        self.assertNotEqual(other["key"], perf.OWN_KEY)
        self.assertEqual(other["kind"], "background")
        # Processus de Windows : System, csrss…
        system = next(g for g in groups if any(p["pid"] == 4 for p in g["procs"]))
        self.assertEqual(system["kind"], "windows")
        self.assertTrue(system["critical"])
        self.assertTrue(all(g["cpu"] >= 0 and g["mem"] >= 0 for g in groups))
        self.assertGreater(res["totals"]["processes"], 10)

    def test_windowed_process_is_an_app(self):
        with mock.patch.object(perf, "app_windows", return_value=({self.child.pid: ["Ma fenêtre"]}, set())):
            res = self.svc._read_procs()
        g = next(g for g in res["groups"] if any(p["pid"] == self.child.pid for p in g["procs"]))
        self.assertEqual(g["kind"], "apps")
        self.assertEqual(g["windows"], ["Ma fenêtre"])

    def test_details_cmdline(self):
        got = self.svc.details([self.child.pid])
        self.assertIn("time.sleep(60)", got[str(self.child.pid)].get("cmdline", ""))


class EndTaskTest(unittest.TestCase):
    def setUp(self):
        self.svc = perf.PerfService()

    def test_ends_spawned_process(self):
        child = _spawn_sleeper()
        try:
            res = self.svc.end([child.pid], force=True)
            self.assertTrue(res["ok"], res)
            self.assertIsNotNone(child.wait(timeout=5))
        finally:
            if child.poll() is None:
                child.kill()

    def test_refuses_boostache(self):
        res = self.svc.end([os.getpid()], force=True)
        self.assertFalse(res["ok"])
        self.assertIn("Boostache", res["error"])

    def test_refuses_critical_windows_process(self):
        csrss = [p["pid"] for p in perf.read_processes() if p["name"].lower() == "csrss.exe"]
        self.assertTrue(csrss)
        with mock.patch.object(perf.kernel32, "TerminateProcess") as term:
            res = self.svc.end(csrss[:1], force=True)
        self.assertFalse(res["ok"])
        term.assert_not_called()

    def test_ignores_gone_and_system_pids(self):
        res = self.svc.end([0, 4, 999_999_999], force=True)
        self.assertEqual(res, {"ok": True, "left": []})


class GpuTest(unittest.TestCase):
    ADAPTERS = [{"id": "gpu0", "luid": "0x00000000_0x00017e70"}, {"id": "gpu1", "luid": "0x00000000_0x00018258"}]

    def test_summarize_like_task_manager(self):
        intel = "luid_0x00000000_0x00017E70_phys_0"
        nv = "luid_0x00000000_0x00018258_phys_0"
        engines = [
            (f"pid_10_{intel}_eng_0_engtype_3D", 30.0),
            (f"pid_11_{intel}_eng_0_engtype_3D", 25.0),         # même moteur : les processus s'additionnent
            (f"pid_10_{intel}_eng_2_engtype_VideoDecode", 70.0),
            (f"pid_12_{nv}_eng_0_engtype_3D", 12.5),
            (f"pid_12_{nv}_eng_3_engtype_Copy", 4.0),
            (f"pid_13_{nv}_eng_9_engtype_", 0.0),
            ("pid_14_luid_0x00000000_0x000181E5_phys_0_eng_0_engtype_3D", 99.0),   # carte logicielle : ignorée
        ]
        gpus, pids = gpu.summarize(engines, [(intel, 0), (nv, 6e9)], [(intel, 1e9), (nv, 2e8)],
                                   [(f"pid_12_{nv}", 5e9), (f"pid_4_{nv}", 4e6)], self.ADAPTERS)
        self.assertEqual(gpus["gpu0"]["u"], 70.0)                     # moteur le plus occupé
        self.assertEqual(gpus["gpu0"]["e"], {"3D": 55.0, "VideoDecode": 70.0})
        self.assertEqual((gpus["gpu0"]["d"], gpus["gpu0"]["s"]), (0, 1_000_000_000))
        self.assertEqual(gpus["gpu1"]["u"], 12.5)
        self.assertEqual(gpus["gpu1"]["d"], 6_000_000_000)
        self.assertNotIn("", gpus["gpu1"]["e"])
        self.assertEqual(pids[10], {"gpu0": [70.0, 0]})
        self.assertEqual(pids[11], {"gpu0": [25.0, 0]})
        self.assertEqual(pids[12], {"gpu1": [12.5, 5_000_000_000]})
        self.assertEqual(pids[4], {"gpu1": [0.0, 4_000_000]})
        self.assertNotIn(14, pids)

    def test_live_reading(self):
        mon = gpu.GpuMonitor()
        adapters = mon.adapters()
        if not adapters:
            self.skipTest("aucune carte graphique matérielle")
        try:
            mon.sample()
            time.sleep(0.5)
            gpus, _ = mon.sample()
        finally:
            mon.close()
        self.assertEqual(set(gpus), {a["id"] for a in adapters})
        for v in gpus.values():
            self.assertTrue(0 <= v["u"] <= 100)
            self.assertGreaterEqual(v["d"] + v["s"], 0)

    def test_groups_carry_gpu(self):
        svc = perf.PerfService()
        svc._gpu_pids = {os.getpid(): {"gpu0": [42.0, 1 << 20]}}
        groups = svc._read_procs()["groups"]
        own = next(g for g in groups if g["key"] == perf.OWN_KEY)
        self.assertEqual(own["gpu"], 42.0)
        self.assertEqual(own["gpus"], {"gpu0": [42.0, 1 << 20]})
        self.assertEqual(own["procs"][0]["gpu"], 42.0)
        self.assertTrue(all(g["gpus"] == {} for g in groups if g["key"] != perf.OWN_KEY and not g["gpu"]
                            and all(p["pid"] not in svc._gpu_pids for p in g["procs"])))


class SamplingTest(unittest.TestCase):
    def test_poll_history_and_idle_stop(self):
        svc = perf.PerfService()
        with mock.patch.object(perf, "TICK", 0.2), mock.patch.object(perf, "IDLE_STOP", 1.0):
            svc.poll()
            time.sleep(1.0)
            r = svc.poll()
            self.assertGreaterEqual(len(r["samples"]), 2)
            s = r["samples"][-1]
            self.assertTrue(0 <= s["cpu"] <= 100)
            self.assertEqual(len(s["cores"]), os.cpu_count())
            self.assertGreater(s["mem"]["total"], s["mem"]["used"])
            self.assertIsNotNone(r["procs"])
            self.assertIsInstance(s["gpu"], dict)
            # Lecture suivante : seulement les nouvelles mesures
            again = svc.poll(s["seq"], r["procs"]["seq"])
            self.assertTrue(all(x["seq"] > s["seq"] for x in again["samples"]))
            # Plus personne ne lit : le fil s'arrête
            time.sleep(1.8)
            self.assertIsNone(svc._thread)

    def test_pause_stops_new_samples(self):
        svc = perf.PerfService()
        with mock.patch.object(perf, "TICK", 0.2), mock.patch.object(perf, "IDLE_STOP", 5.0):
            svc.poll()
            time.sleep(0.7)
            svc.set_paused(True)
            time.sleep(0.3)
            seq = svc.poll()["samples"][-1]["seq"]
            time.sleep(0.6)
            self.assertEqual(svc.poll()["samples"][-1]["seq"], seq)
            svc.set_paused(False)
            time.sleep(0.6)
            self.assertGreater(svc.poll()["samples"][-1]["seq"], seq)
            svc._last_read = 0                       # arrêt du fil à la mesure suivante


if __name__ == "__main__":
    unittest.main()
