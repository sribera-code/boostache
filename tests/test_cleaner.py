"""Section Nettoyage : règles et suppression (cleanrules.py, cleaner.py), registre
(regclean.py : lecture des commandes, sauvegarde .reg), winget (programs.py) et
doublons (diskuse.py). Tout se passe dans des dossiers temporaires : la variable
d'environnement des règles est remplacée, rien de réel n'est nettoyé ; le
registre n'est que lu."""

from tests import _env  # noqa: F401  (données temporaires)

import ctypes
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
import winreg
from ctypes import wintypes
from pathlib import Path
from unittest import mock

import cleaner
import cleanrules
import diskuse
import programs
import regclean
import volcache

_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_k32.CreateFileW.restype = wintypes.HANDLE
_k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                             wintypes.DWORD, wintypes.HANDLE]
_k32.SetFileTime.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
_k32.CloseHandle.argtypes = [wintypes.HANDLE]


def age(path: Path, hours: float):
    """Dates de création et de modification reculées."""
    t = time.time() - hours * 3600
    os.utime(path, (t, t))
    ft = ctypes.c_ulonglong(int((t + 11644473600) * 10_000_000))
    h = _k32.CreateFileW(str(path), 0x100, 7, None, 3, 0x02000000, None)
    _k32.SetFileTime(h, ctypes.byref(ft), None, ctypes.byref(ft))
    _k32.CloseHandle(h)


def write(path: Path, size=100, hours=0.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    if hours:
        age(path, hours)
    return path


class FakeEnv(unittest.TestCase):
    """LOCALAPPDATA, APPDATA, TEMP, USERPROFILE, Téléchargements dans un dossier temporaire."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="boostache-cleaner-"))
        self.env = {"LOCALAPPDATA": self.root / "Local", "APPDATA": self.root / "Roaming",
                    "TEMP": self.root / "Local" / "Temp", "TMP": self.root / "Local" / "Temp",
                    "USERPROFILE": self.root / "home", "BOOSTACHE_DOWNLOADS": self.root / "home" / "Downloads",
                    "BOOSTACHE_DESKTOP": self.root / "home" / "Desktop"}
        for p in self.env.values():
            p.mkdir(parents=True, exist_ok=True)
        patcher = mock.patch.object(cleanrules, "env", lambda n: str(self.env[n]) if n in self.env else os.environ.get(n, ""))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(shutil.rmtree, self.root, True)

    def rule(self, rid, keep=(), days=0):
        return next(r for r in cleanrules.build(list(keep), days, []) if r.id == rid)


class TempRuleTest(FakeEnv):
    def test_age_uses_creation_time_and_junctions_are_not_followed(self):
        temp = self.env["TEMP"]
        old = write(temp / "old.tmp", 1000, hours=48)
        sub_old = write(temp / "sub" / "old.log", 500, hours=30)
        age(temp / "sub", 30)
        fresh = write(temp / "fresh.tmp", 700)
        # Fichier ancien (modification) mais créé à l'instant : extrait d'une archive, gardé
        extracted = write(temp / "extrait.dll", 300)
        os.utime(extracted, (time.time() - 90 * 86400,) * 2)
        precious = write(self.root / "precious" / "keep.txt", 50, hours=500)
        subprocess.run(["cmd", "/c", "mklink", "/J", str(temp / "lien"), str(precious.parent)], capture_output=True,
                       check=True)
        r = self.rule("win.temp")
        m = cleaner.measure(r, {})
        self.assertEqual((m["count"], m["size"]), (2, 1500))
        res = cleaner.clean(r, {})
        self.assertEqual((res["count"], res["freed"], res["failed"]), (2, 1500, 0))
        self.assertFalse(old.exists() or sub_old.exists())
        self.assertFalse((temp / "sub").exists(), "dossier vidé et ancien : supprimé")
        self.assertTrue(fresh.exists() and extracted.exists())
        self.assertTrue((temp / "lien").exists() and precious.exists(), "jonction et sa cible intactes")

    def test_running_app_is_skipped(self):
        write(self.env["APPDATA"] / "Code" / "Cache" / "data", 10)
        r = self.rule("app.vscode")
        res = cleaner.clean(r, {"code.exe": [123]})
        self.assertIn("skipped", res)
        self.assertTrue((self.env["APPDATA"] / "Code" / "Cache" / "data").exists())

    def test_targets_outside_allowed_folders_are_ignored(self):
        outside = write(self.root / "ailleurs" / "important.doc", 10)
        r = cleanrules.Rule("x", "windows", "test", targets=[cleanrules.Target(str(outside.parent))])
        self.assertEqual(cleaner.measure(r, {})["count"], 0)
        cleaner.clean(r, {})
        self.assertTrue(outside.exists())
        # Un dossier autorisé lui-même n'est jamais supprimé (seulement vidé)
        r = cleanrules.Rule("y", "windows", "test", targets=[cleanrules.Target(str(self.env["APPDATA"]), keep_root=False)])
        cleaner.clean(r, {})
        self.assertTrue(self.env["APPDATA"].exists())

    def test_duplicate_targets_counted_once(self):
        write(self.env["LOCALAPPDATA"] / "pip" / "cache" / "a.whl", 100)
        r = self.rule("dev.pip")
        self.assertEqual(cleaner.measure(r, {})["size"], 100)


class BrowserTest(FakeEnv):
    def make_profile(self):
        p = self.env["LOCALAPPDATA"] / "Google" / "Chrome" / "User Data" / "Default"
        (p / "Network").mkdir(parents=True)
        (p / "Preferences").write_text("{}")
        con = sqlite3.connect(p / "History")
        con.executescript("CREATE TABLE urls(url); CREATE TABLE visits(v); CREATE TABLE downloads(d); CREATE TABLE meta(k);"
                          "INSERT INTO urls VALUES ('a'),('b'); INSERT INTO visits VALUES (1); "
                          "INSERT INTO downloads VALUES ('x'); INSERT INTO meta VALUES ('v');")
        con.commit()
        con.close()
        con = sqlite3.connect(p / "Network" / "Cookies")
        con.executescript("CREATE TABLE cookies(host_key, name); INSERT INTO cookies VALUES "
                          "('.google.com','a'),('accounts.google.com','b'),('.notgoogle.com','c'),('.pub.fr','d');")
        con.commit()
        con.close()
        write(p / "Cache" / "Cache_Data" / "f_1", 200)
        write(p / "JumpListIconsMostVisited" / "x.ico", 20)
        return p

    def test_history_downloads_cookies(self):
        p = self.make_profile()
        hist, dls = self.rule("chrome.history"), self.rule("chrome.downloads")
        cookies = self.rule("chrome.cookies", keep=["google.com"])
        self.assertEqual(cleaner.measure(hist, {})["rows"], 2)
        self.assertEqual(cleaner.measure(cookies, {})["rows"], 2)
        cleaner.clean(hist, {})
        con = sqlite3.connect(p / "History")
        self.assertEqual([con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("urls", "visits", "downloads", "meta")],
                         [0, 0, 1, 1], "historique effacé, téléchargements et méta gardés")
        con.close()
        self.assertFalse((p / "JumpListIconsMostVisited").exists())
        cleaner.clean(dls, {})
        cleaner.clean(cookies, {})
        con = sqlite3.connect(p / "Network" / "Cookies")
        self.assertEqual(sorted(r[0] for r in con.execute("SELECT host_key FROM cookies")),
                         [".google.com", "accounts.google.com"], "notgoogle.com n'est pas google.com")
        con.close()

    def test_locked_database_is_reported(self):
        p = self.make_profile()
        r = self.rule("chrome.history")
        with mock.patch.object(cleaner, "locked", return_value=True):
            self.assertTrue(cleaner.measure(r, {}).get("locked"))
            res = cleaner.clean(r, {})
        self.assertIn("verrouillé", res.get("error", ""))

    def test_rules_only_for_installed_browsers(self):
        ids = {r.group for r in cleanrules.build([], 0, [])}
        self.assertNotIn("browser.chrome", ids)
        self.make_profile()
        self.assertIn("browser.chrome", {r.group for r in cleanrules.build([], 0, [])})


class DownloadsTest(FakeEnv):
    def test_kinds_age_and_exclusions(self):
        dl = self.env["BOOSTACHE_DOWNLOADS"]
        a = write(dl / "setup.exe", 100, hours=24 * 40)
        b = write(dl / "photos.zip", 100, hours=24 * 40)
        write(dl / "neuf.zip", 100)
        write(dl / "doc.pdf", 100, hours=24 * 40)
        r = self.rule("downloads.archives", days=30)
        self.assertEqual([os.path.basename(i["path"]) for i in cleaner.measure(r, {})["items"]], ["photos.zip"])
        moved = []
        with mock.patch.object(cleaner, "recycle_many", lambda paths: (moved.extend(paths), set(paths))[1]):
            res = cleaner.clean(r, {}, exclude={str(b)})
            self.assertEqual(res["count"], 0, "élément décoché : gardé")
            res = cleaner.clean(self.rule("downloads.installers", days=30), {})
        self.assertEqual(moved, [str(a)])


class RegistryTest(unittest.TestCase):
    def test_command_target(self):
        ct = regclean.command_target
        self.assertEqual(ct(r'"C:\Program Files\A b\x.exe" --y'), r"C:\Program Files\A b\x.exe")
        self.assertEqual(ct(r"C:\Program Files\A b\x.exe --y"), r"C:\Program Files\A b\x.exe")
        self.assertEqual(ct(r"rundll32.exe C:\Tools\a.dll,Run"), r"C:\Tools\a.dll")
        self.assertIsNone(ct("notepad.exe"), "relatif : inconnu")
        self.assertIsNone(ct(r"C:\Windows\system32\msiexec.exe /x{GUID}"), "hôte sans cible claire")
        self.assertEqual(ct(r"C:\Windows\system32\msiexec.exe /x", hosts=False), r"C:\Windows\system32\msiexec.exe")
        self.assertEqual(ct(r"\SystemRoot\System32\drivers\x.sys").lower(),
                         os.path.join(os.environ["SystemRoot"], "System32", "drivers", "x.sys").lower())

    def test_missing_is_conservative(self):
        self.assertTrue(regclean.missing(r"C:\nexiste\pas\x.exe"))
        self.assertFalse(regclean.missing(r"\\serveur\partage\x.exe"), "réseau : peut-être hors ligne")
        self.assertFalse(regclean.missing("x.exe"))
        self.assertFalse(regclean.missing(os.path.join(os.environ["SystemRoot"], "System32", "kernel32.dll")))
        with mock.patch.object(regclean.os, "stat", side_effect=PermissionError):
            self.assertFalse(regclean.missing(r"C:\Windows\System32\config\systemprofile\x"), "accès refusé : inconnu")

    def test_reg_values(self):
        line = regclean.reg_value_line
        self.assertEqual(line("", r'C:\a "b"', winreg.REG_SZ), r'@="C:\\a \"b\""')
        self.assertEqual(line("n", 255, winreg.REG_DWORD), '"n"=dword:000000ff')
        self.assertEqual(line("n", b"\x02\x00", winreg.REG_BINARY), '"n"=hex:02,00')
        self.assertEqual(line("n", "%x%", winreg.REG_EXPAND_SZ), '"n"=hex(2):25,00,78,00,25,00,00,00')
        self.assertEqual(line("n", ["a"], winreg.REG_MULTI_SZ), '"n"=hex(7):61,00,00,00,00,00')
        self.assertEqual(line("n", 1, winreg.REG_QWORD), '"n"=hex(b):01,00,00,00,00,00,00,00')

    def test_scan_runs_read_only(self):
        issues = regclean.scan(regclean.RULE_IDS)
        for it in issues:
            self.assertIn(it["rule"], regclean.RULE_IDS)
            self.assertIn(it["action"], ("delete_value", "delete_key", "clear_value", "firewall", "service"))
            self.assertTrue(it["hive"] == "HKLM" or not it["admin"] or it["action"] in ("firewall", "service"))

    def test_fix_only_what_scan_finds_again(self):
        """Un problème demandé que l'analyse ne retrouve pas (déjà corrigé, ou inventé) n'est pas touché."""
        fake = regclean.issue("muicache", "HKCU", regclean.MUI, "C:\\inventé.exe.FriendlyAppName", "delete_value", "x", "")
        with mock.patch.object(regclean, "apply") as apply:
            r = regclean.fix_local([fake])
        apply.assert_not_called()
        self.assertEqual(r["gone"], [fake["id"]])


class StartupGuardTest(unittest.TestCase):
    def test_windows_tasks_and_vital_services_are_refused(self):
        import startup
        with mock.patch.object(startup, "set_service_start") as sc, mock.patch.object(startup, "_schtasks") as st:
            r = startup.act({"kind": "task", "id": "\\Microsoft\\Windows\\Defrag\\ScheduledDefrag", "op": "enable",
                             "value": False})
            self.assertIn("error", r)
            for value in ("manual", "disabled"):
                self.assertIn("error", startup.act({"kind": "service", "id": "RpcSs", "op": "start", "value": value}))
            self.assertIn("error", startup.act({"kind": "service", "id": "RpcSs", "op": "start", "value": "boot"}))
        sc.assert_not_called()
        st.assert_not_called()


class WingetTest(unittest.TestCase):
    TABLE = ("   \r  - \r  \\ \r"
             "Nom                    ID                    Version   Disponible Source\r\n"
             "------------------------------------------------------------------------\r\n"
             "Google Chrome          Google.Chrome         158.0.1   158.0.2    winget\r\n"
             "Un nom très très lon…  Editeur.Produit       1.0       2.0        winget\r\n"
             "2 mises à niveau disponibles.\r\n")

    def test_parse_and_match(self):
        rows = programs.parse_table(self.TABLE)
        self.assertEqual([r["ID"] for r in rows], ["Google.Chrome", "Editeur.Produit"])
        with mock.patch.object(programs, "_winget", return_value=self.TABLE):
            ups = programs.updates()
        self.assertTrue(ups[1]["truncated"])
        progs = [{"id": "1", "name": "Google Chrome", "version": "158.0.1"},
                 {"id": "2", "name": "Un nom très très long pour winget", "version": "1.0"}]
        programs.match_updates(progs, ups)
        self.assertEqual([p.get("update", {}).get("id") for p in progs], ["Google.Chrome", "Editeur.Produit"])

    def test_split_command(self):
        self.assertEqual(programs.split_command(r'"C:\P F\unins000.exe" /SILENT'), (r"C:\P F\unins000.exe", "/SILENT"))
        self.assertEqual(programs.split_command("MsiExec.exe /X{ABC}"), ("MsiExec.exe", "/X{ABC}"))

    def test_upgrade_rejects_odd_ids(self):
        self.assertIn("error", programs.upgrade("x & calc", lambda d: None))


class DuplicatesTest(unittest.TestCase):
    def test_groups_and_hard_links(self):
        root = Path(tempfile.mkdtemp(prefix="boostache-dupes-"))
        self.addCleanup(shutil.rmtree, root, True)
        data = os.urandom(200_000)
        (root / "a").mkdir()
        (root / "b").mkdir()
        (root / "a" / "x.bin").write_bytes(data)
        (root / "b" / "x.bin").write_bytes(data)
        (root / "b" / "y.bin").write_bytes(data[:-1] + b"!")       # même taille, contenu différent
        os.link(root / "a" / "x.bin", root / "a" / "lien.bin")      # même fichier sous deux noms
        search = diskuse.DuplicateSearch([str(root)], 1, mock.Mock())
        search._search()
        self.assertEqual(len(search.groups), 1)
        self.assertEqual(len(search.groups[0]["files"]), 2)


class VolumeCachesTest(unittest.TestCase):
    def test_dangerous_handlers_are_never_offered(self):
        for name in ("DownloadsFolder", "User file versions", "Recycle Bin"):
            self.assertNotIn(name, volcache.HANDLERS)
        self.assertTrue(set(volcache.available()) <= set(volcache.HANDLERS))


if __name__ == "__main__":
    unittest.main()
