"""
cleanrules.py – Ce que la section Nettoyage sait nettoyer : règles des
fichiers de Windows, des navigateurs, des applications et des
téléchargements (les catégories du Nettoyage de disque de Windows sont dans
volcache.py).

Une règle vise des dossiers (avec un motif de fichiers, un âge minimal), des
bases SQLite de navigateur (lignes effacées, le reste du fichier gardé) ou une
action particulière (corbeille, presse-papiers, cache DNS…). Les règles sont
construites à chaque analyse d'après ce qui est installé : seules les
applications présentes apparaissent.

Les chemins viennent des variables d'environnement (LOCALAPPDATA, APPDATA,
TEMP, USERPROFILE) : les tests les font pointer vers un dossier temporaire.
"""

import ctypes
import glob
import os
import uuid
from ctypes import wintypes
from dataclasses import dataclass, field


@dataclass
class Target:
    root: str                       # dossier visé (variables déjà remplacées)
    pattern: str = "*"              # fichiers retenus (fnmatch, sans tenir compte de la casse)
    recurse: bool = True
    min_age: float = 0              # heures depuis la création ou la modification
    keep_root: bool = True          # le dossier lui-même reste (vidé)


@dataclass
class Sql:
    path: str                       # base SQLite
    tables: tuple = ()              # tables vidées (celles qui existent)
    count: str = ""                 # requête du nombre d'éléments
    where: str = ""                 # filtre des lignes effacées (sinon toutes), même filtre pour count
    params: tuple = ()
    statements: tuple = ()          # requêtes supplémentaires (après les tables)


@dataclass
class Rule:
    id: str
    group: str
    label: str
    desc: str = ""
    default: bool = True
    warn: str = ""                  # mise en garde (étiquette orange)
    targets: list = field(default_factory=list)
    sql: list = field(default_factory=list)
    unit: str = ""                  # éléments comptés par sql ou special (« pages », « cookies »…)
    special: str = ""               # recycle_bin | clipboard | dns | explorer_mru | recent_docs | shortcuts
    apps: tuple = ()                # exécutables qui doivent être fermés (minuscules)
    app_name: str = ""
    recycle: bool = False           # à la corbeille plutôt que supprimé
    entries: bool = False           # éléments du premier niveau listés un par un (décochables)
    kinds: tuple = ()               # Téléchargements : types retenus
    min_days: float = 0             # Téléchargements : âge minimal (jours)
    system: str = ""                # catégorie du Nettoyage de disque (volcache.HANDLERS)
    admin: bool = False

    def public(self) -> dict:
        return {"id": self.id, "group": self.group, "label": self.label, "desc": self.desc,
                "default": self.default, "warn": self.warn, "unit": self.unit, "apps": list(self.apps),
                "app_name": self.app_name, "recycle": self.recycle, "entries": self.entries,
                "system": self.system, "admin": self.admin, "special": self.special}


GROUPS = [
    ("windows", "Windows", "monitor"),
    ("browsers", "Navigateurs", "globe"),
    ("apps", "Applications", "app-window"),
    ("dev", "Développement", "square-terminal"),
    ("downloads", "Téléchargements", "download"),
    ("system", "Nettoyage de disque de Windows", "hard-drive"),
]


def env(name: str) -> str:
    return os.environ.get(name, "")


def _p(*parts) -> str:
    return os.path.join(*parts)


# ─────────────────────────────────────────────
#  Dossiers connus de Windows
# ─────────────────────────────────────────────
class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


FOLDERID_DOWNLOADS = "{374DE290-123F-4565-9164-39C4925E467B}"
FOLDERID_DESKTOP = "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"


def known_folder(folder_id: str, fallback: str) -> str:
    """SHGetKnownFolderPath (dossier déplacé, OneDrive) ; BOOSTACHE_DOWNLOADS pour les tests."""
    if folder_id == FOLDERID_DOWNLOADS and env("BOOSTACHE_DOWNLOADS"):
        return env("BOOSTACHE_DOWNLOADS")
    if folder_id == FOLDERID_DESKTOP and env("BOOSTACHE_DESKTOP"):
        return env("BOOSTACHE_DESKTOP")
    try:
        u = uuid.UUID(folder_id)
        g = _GUID.from_buffer_copy(u.bytes_le)
        out = ctypes.c_wchar_p()
        shell32 = ctypes.windll.shell32
        if shell32.SHGetKnownFolderPath(ctypes.byref(g), 0, None, ctypes.byref(out)) == 0:
            path = out.value
            ctypes.windll.ole32.CoTaskMemFree(out)
            if path:
                return path
    except Exception:
        pass
    return fallback


def downloads_dir() -> str:
    return known_folder(FOLDERID_DOWNLOADS, _p(env("USERPROFILE"), "Downloads"))


def desktop_dir() -> str:
    return known_folder(FOLDERID_DESKTOP, _p(env("USERPROFILE"), "Desktop"))


def allowed_bases() -> list[str]:
    """Seuls endroits où une règle peut supprimer (garde-fou contre une règle fausse)."""
    up = env("USERPROFILE")
    bases = [env("LOCALAPPDATA"), env("APPDATA"), env("TEMP"), env("TMP"),
             _p(up, "AppData", "LocalLow") if up else "", downloads_dir(), desktop_dir()]
    return [os.path.normcase(os.path.abspath(b)) for b in bases if b]


# ─────────────────────────────────────────────
#  Windows
# ─────────────────────────────────────────────
def windows_rules() -> list[Rule]:
    local, roaming = env("LOCALAPPDATA"), env("APPDATA")
    recent = _p(roaming, "Microsoft", "Windows", "Recent")
    rules = [
        Rule("win.recycle", "windows", "Corbeille",
             "Fichiers supprimés gardés dans la corbeille de tous les lecteurs : effacés définitivement.",
             special="recycle_bin", unit="éléments"),
        Rule("win.temp", "windows", "Fichiers temporaires",
             "Dossier temporaire de votre compte (%TEMP%) : fichiers de plus de 24 heures, "
             "laissés par les installations et les applications.",
             targets=[Target(env("TEMP") or _p(local, "Temp"), min_age=24)]),
        Rule("win.inetcache", "windows", "Cache Internet de Windows",
             "Fichiers temporaires d'Internet utilisés par Windows, Office et les anciennes applications.",
             targets=[Target(_p(local, "Microsoft", "Windows", "INetCache"))]),
        Rule("win.crash", "windows", "Rapports de plantage des applications",
             "Vidages mémoire et rapports d'erreurs de vos applications (CrashDumps, rapports Windows).",
             targets=[Target(_p(local, "CrashDumps")),
                      Target(_p(local, "Microsoft", "Windows", "WER"))]),
        Rule("win.dns", "windows", "Cache DNS",
             "Adresses des sites mémorisées par Windows : redemandées à la prochaine visite.",
             special="dns"),
        Rule("win.clipboard", "windows", "Presse-papiers",
             "Ce qui est copié en ce moment (texte, image, fichiers).", default=False, special="clipboard"),
        Rule("win.recent", "windows", "Documents récents",
             "Fichiers ouverts récemment (Accès rapide, menu Démarrer). Les fichiers eux-mêmes ne sont pas touchés.",
             default=False, special="recent_docs", unit="éléments",
             targets=[Target(recent, "*.lnk", recurse=False)]),
        Rule("win.jumplists", "windows", "Listes de raccourcis de la barre des tâches",
             "Éléments récents affichés par un clic droit sur une application de la barre des tâches.",
             default=False, warn="Éléments épinglés à ces listes perdus",
             targets=[Target(_p(recent, "AutomaticDestinations"), recurse=False),
                      Target(_p(recent, "CustomDestinations"), recurse=False)]),
        Rule("win.mru", "windows", "Historique de Exécuter et de l'Explorateur",
             "Commandes tapées dans Win+R, chemins et recherches tapés dans l'Explorateur.",
             default=False, special="explorer_mru", unit="entrées"),
        Rule("win.shortcuts", "windows", "Raccourcis cassés",
             "Raccourcis du Bureau et du menu Démarrer dont le programme ou le fichier n'existe plus "
             "(envoyés à la corbeille).", default=False, special="shortcuts", recycle=True, unit="raccourcis"),
    ]
    return rules


# ─────────────────────────────────────────────
#  Navigateurs
# ─────────────────────────────────────────────
CHROMIUM = [
    # id, nom, dossier des données (sous LOCALAPPDATA ou APPDATA), exécutables
    ("chrome", "Google Chrome", ("LOCALAPPDATA", "Google", "Chrome", "User Data"), ("chrome.exe",)),
    ("edge", "Microsoft Edge", ("LOCALAPPDATA", "Microsoft", "Edge", "User Data"), ("msedge.exe",)),
    ("brave", "Brave", ("LOCALAPPDATA", "BraveSoftware", "Brave-Browser", "User Data"), ("brave.exe",)),
    ("vivaldi", "Vivaldi", ("LOCALAPPDATA", "Vivaldi", "User Data"), ("vivaldi.exe",)),
    ("opera", "Opera", ("APPDATA", "Opera Software", "Opera Stable"), ("opera.exe",)),
    ("operagx", "Opera GX", ("APPDATA", "Opera Software", "Opera GX Stable"), ("opera.exe",)),
]

CHROMIUM_CACHE = ("Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache",
                  "Media Cache", "Application Cache", _p("Service Worker", "CacheStorage"),
                  _p("Service Worker", "ScriptCache"))
CHROMIUM_ROOT_CACHE = ("GrShaderCache", "GraphiteDawnCache", "ShaderCache", "GPUPersistentCache")
CHROMIUM_HISTORY_FILES = ("Visited Links", "Top Sites", "Top Sites-journal", "Shortcuts", "Shortcuts-journal",
                          "Network Action Predictor", "Network Action Predictor-journal", "History Provider Cache",
                          "JumpListIconsMostVisited", "JumpListIconsRecentClosed")
CHROMIUM_HISTORY_TABLES = ("urls", "visits", "visit_source", "visited_links", "keyword_search_terms", "segments",
                           "segment_usage", "content_annotations", "context_annotations", "clusters",
                           "clusters_and_visits", "cluster_keywords", "cluster_visit_duplicates")
CHROMIUM_DOWNLOAD_TABLES = ("downloads", "downloads_url_chains", "downloads_slices")
CHROMIUM_SESSION = ("Sessions", "Current Session", "Current Tabs", "Last Session", "Last Tabs")
CHROMIUM_SITE_DATA = ("Local Storage", "Session Storage", "IndexedDB", "File System", "WebStorage",
                      "Shared Dictionary", "databases", "Service Worker")


def _entry(folder: str, name: str) -> Target:
    """Un fichier ou un dossier (supprimé avec son contenu) d'un dossier."""
    path = _p(folder, name)
    if os.path.isdir(path):
        return Target(path, keep_root=False)
    return Target(folder, name, recurse=False)


def chromium_profiles(root: str) -> list[str]:
    """Profils d'un navigateur Chromium : dossiers qui contiennent « Preferences »."""
    found = []
    names = sorted(os.listdir(root)) if os.path.isdir(root) else []
    for name in ["", "Default", *names]:
        if name and not (name == "Default" or name.startswith("Profile ") or name in ("Guest Profile",)):
            continue
        path = _p(root, name) if name else root
        if os.path.isfile(_p(path, "Preferences")) and path not in found:
            found.append(path)
    return found


def cookie_filter(keep: list[str], column: str) -> tuple[str, tuple]:
    """Cookies gardés : le domaine et ses sous-domaines."""
    parts, params = [], []
    for d in keep:
        d = d.strip().lstrip(".").lower()
        if not d:
            continue
        parts.append(f"(lower({column}) = ? OR lower({column}) = ? OR lower({column}) LIKE ?)")
        params += [d, "." + d, "%." + d]
    if not parts:
        return "", ()
    return "NOT (" + " OR ".join(parts) + ")", tuple(params)


def chromium_rules(keep_cookies: list[str]) -> list[Rule]:
    rules = []
    for bid, name, (base_env, *rel), exes in CHROMIUM:
        if not env(base_env):
            continue
        root = _p(env(base_env), *rel)
        profiles = chromium_profiles(root)
        if not profiles:
            continue
        # Opera garde son cache sous LOCALAPPDATA, à côté de ses données
        local_roots = [root]
        if bid.startswith("opera") and env("LOCALAPPDATA"):
            local_roots.append(_p(env("LOCALAPPDATA"), *rel))
        cache = [Target(_p(r, c)) for r in local_roots for c in CHROMIUM_ROOT_CACHE]
        for p in profiles:
            for r in local_roots:
                q = _p(r, os.path.relpath(p, root)) if r != root else p
                cache += [Target(_p(q, c)) for c in CHROMIUM_CACHE]
        group = f"browser.{bid}"
        common = dict(group=group, apps=exes, app_name=name)
        rules.append(Rule(f"{bid}.cache", label="Cache",
                          desc="Pages, images et scripts gardés pour afficher les sites plus vite ; "
                               "retéléchargés au besoin.", targets=cache, **common))
        rules.append(Rule(f"{bid}.history", label="Historique",
                          desc="Pages visitées, recherches tapées, sites les plus visités. "
                               "Avec la synchronisation, l'historique du compte reste en ligne.",
                          unit="pages",
                          sql=[Sql(_p(p, "History"), CHROMIUM_HISTORY_TABLES, "SELECT COUNT(*) FROM urls")
                               for p in profiles],
                          targets=[_entry(p, f) for p in profiles for f in CHROMIUM_HISTORY_FILES],
                          **common))
        rules.append(Rule(f"{bid}.downloads", label="Historique des téléchargements",
                          desc="Liste des fichiers téléchargés (les fichiers eux-mêmes restent).", unit="téléchargements",
                          sql=[Sql(_p(p, "History"), CHROMIUM_DOWNLOAD_TABLES, "SELECT COUNT(*) FROM downloads")
                               for p in profiles], **common))
        where, params = cookie_filter(keep_cookies, "host_key")
        cookie_dbs = []
        for p in profiles:
            for c in (_p(p, "Network", "Cookies"), _p(p, "Cookies")):
                if os.path.isfile(c):
                    cookie_dbs.append(Sql(c, ("cookies",), "SELECT COUNT(*) FROM cookies", where, params))
        rules.append(Rule(f"{bid}.cookies", label="Cookies", default=False, unit="cookies",
                          desc="Connexions aux sites, préférences, pistage publicitaire."
                               + (" Les sites gardés (réglage) restent connectés." if where else ""),
                          warn="Déconnecte des sites", sql=cookie_dbs, **common))
        rules.append(Rule(f"{bid}.session", label="Session", default=False,
                          desc="Onglets et fenêtres ouverts, rouverts au prochain lancement.",
                          warn="Les onglets ne seront pas rouverts",
                          targets=[_entry(p, s) for p in profiles for s in CHROMIUM_SESSION],
                          **common))
        rules.append(Rule(f"{bid}.forms", label="Saisies des formulaires", default=False, unit="saisies",
                          desc="Textes proposés pendant la frappe dans les formulaires (adresses, noms…). "
                               "Les mots de passe et cartes enregistrés ne sont pas touchés.",
                          sql=[Sql(_p(p, "Web Data"), ("autofill",), "SELECT COUNT(*) FROM autofill")
                               for p in profiles], **common))
        rules.append(Rule(f"{bid}.sitedata", label="Données des sites", default=False,
                          desc="Stockage local des sites (IndexedDB, Local Storage, Service Workers) : "
                               "brouillons, données hors connexion, connexions de certains sites.",
                          warn="Déconnecte de certains sites",
                          targets=[Target(_p(p, s), keep_root=False) for p in profiles for s in CHROMIUM_SITE_DATA],
                          **common))
    return rules


def firefox_profiles() -> list[tuple[str, str]]:
    """(profil itinérant, profil local) de chaque profil Firefox."""
    roaming = _p(env("APPDATA"), "Mozilla", "Firefox", "Profiles")
    local = _p(env("LOCALAPPDATA"), "Mozilla", "Firefox", "Profiles")
    if not os.path.isdir(roaming):
        return []
    out = []
    for name in sorted(os.listdir(roaming)):
        p = _p(roaming, name)
        if os.path.isdir(p) and (os.path.isfile(_p(p, "prefs.js")) or os.path.isfile(_p(p, "places.sqlite"))):
            out.append((p, _p(local, name)))
    return out


def firefox_rules(keep_cookies: list[str]) -> list[Rule]:
    profiles = firefox_profiles()
    if not profiles:
        return []
    common = dict(group="browser.firefox", apps=("firefox.exe",), app_name="Mozilla Firefox")
    where, params = cookie_filter(keep_cookies, "host")
    return [
        Rule("firefox.cache", label="Cache",
             desc="Pages, images et scripts gardés pour afficher les sites plus vite ; retéléchargés au besoin.",
             targets=[Target(_p(l, c)) for _, l in profiles for c in ("cache2", "startupCache", "thumbnails",
                                                                       "jumpListCache")]
                     + [Target(_p(r, "shader-cache")) for r, _ in profiles], **common),
        # Historique : les visites sont effacées, les adresses restent pour les favoris
        # (Firefox retire lui-même celles qui ne servent plus)
        Rule("firefox.history", label="Historique", unit="visites",
             desc="Pages visitées et adresses tapées. Les favoris ne sont pas touchés.",
             sql=[Sql(_p(r, "places.sqlite"), ("moz_historyvisits", "moz_inputhistory"),
                      "SELECT COUNT(*) FROM moz_historyvisits",
                      statements=("UPDATE moz_places SET visit_count = 0, last_visit_date = NULL",))
                  for r, _ in profiles], **common),
        Rule("firefox.downloads", label="Historique des téléchargements", unit="téléchargements",
             desc="Liste des fichiers téléchargés (les fichiers eux-mêmes restent).",
             sql=[Sql(_p(r, "places.sqlite"), ("moz_annos",),
                      "SELECT COUNT(*) FROM moz_annos WHERE anno_attribute_id IN "
                      "(SELECT id FROM moz_anno_attributes WHERE name LIKE 'downloads/%')",
                      "anno_attribute_id IN (SELECT id FROM moz_anno_attributes WHERE name LIKE 'downloads/%')")
                  for r, _ in profiles], **common),
        Rule("firefox.cookies", label="Cookies", default=False, unit="cookies", warn="Déconnecte des sites",
             desc="Connexions aux sites, préférences, pistage publicitaire.",
             sql=[Sql(_p(r, "cookies.sqlite"), ("moz_cookies",), "SELECT COUNT(*) FROM moz_cookies", where, params)
                  for r, _ in profiles], **common),
        Rule("firefox.session", label="Session", default=False, warn="Les onglets ne seront pas rouverts",
             desc="Onglets et fenêtres ouverts, rouverts au prochain lancement.",
             targets=[Target(r, "sessionstore.jsonlz4", recurse=False) for r, _ in profiles]
                     + [Target(_p(r, "sessionstore-backups")) for r, _ in profiles], **common),
        Rule("firefox.forms", label="Saisies des formulaires", default=False, unit="saisies",
             desc="Textes proposés pendant la frappe dans les formulaires. Les mots de passe ne sont pas touchés.",
             sql=[Sql(_p(r, "formhistory.sqlite"), ("moz_formhistory",), "SELECT COUNT(*) FROM moz_formhistory")
                  for r, _ in profiles], **common),
    ]


def browser_groups() -> list[tuple[str, str]]:
    """Groupes des navigateurs présents (id, nom), dans l'ordre de CHROMIUM."""
    out = []
    for bid, name, (base_env, *rel), _ in CHROMIUM:
        if env(base_env) and chromium_profiles(_p(env(base_env), *rel)):
            out.append((f"browser.{bid}", name))
    if firefox_profiles():
        out.append(("browser.firefox", "Mozilla Firefox"))
    return out


# ─────────────────────────────────────────────
#  Applications
# ─────────────────────────────────────────────
ELECTRON_CACHE = ("Cache", "Code Cache", "GPUCache", "DawnCache", "DawnGraphiteCache", "DawnWebGPUCache",
                  _p("Service Worker", "CacheStorage"), _p("Service Worker", "ScriptCache"))

# id, nom, dossiers (variable, chemin…), exécutables, dossiers en plus (relatifs), description
ELECTRON_APPS = [
    ("vscode", "Visual Studio Code", [("APPDATA", "Code")], ("code.exe",),
     ("CachedData", "CachedExtensionVSIXs", "logs"),
     "Cache, copies des extensions téléchargées, code précompilé et journaux."),
    ("cursor", "Cursor", [("APPDATA", "Cursor")], ("cursor.exe",), ("CachedData", "CachedExtensionVSIXs", "logs"),
     "Cache, copies des extensions téléchargées, code précompilé et journaux."),
    ("claude", "Claude", [("APPDATA", "Claude")], ("claude.exe",), (), ""),
    ("discord", "Discord", [("APPDATA", "discord")], ("discord.exe",), (), ""),
    ("slack", "Slack", [("APPDATA", "Slack")], ("slack.exe",), ("logs",), ""),
    ("teams", "Microsoft Teams (classique)", [("APPDATA", "Microsoft", "Teams")], ("teams.exe",), ("logs",), ""),
    ("teams2", "Microsoft Teams", [("LOCALAPPDATA", "Packages", "MSTeams_8wekyb3d8bbwe", "LocalCache", "Microsoft",
                                    "MSTeams", "EBWebView", "Default")], ("ms-teams.exe",), (), ""),
    ("notion", "Notion", [("APPDATA", "Notion")], ("notion.exe",), ("logs",), ""),
    ("obsidian", "Obsidian", [("APPDATA", "obsidian")], ("obsidian.exe",), (), ""),
    ("figma", "Figma", [("APPDATA", "Figma")], ("figma.exe",), (), ""),
    ("github", "GitHub Desktop", [("APPDATA", "GitHub Desktop")], ("githubdesktop.exe",), ("logs",), ""),
    ("postman", "Postman", [("APPDATA", "Postman")], ("postman.exe",), ("logs",), ""),
    ("ledger", "Ledger Wallet", [("APPDATA", "Ledger Live"), ("APPDATA", "Ledger Wallet")],
     ("ledger live.exe", "ledger wallet.exe"), (), "Cache de l'interface seulement : comptes et réglages restent."),
    ("unityhub", "Unity Hub", [("APPDATA", "UnityHub")], ("unity hub.exe",), ("logs",), ""),
    ("steam", "Steam", [("LOCALAPPDATA", "Steam", "htmlcache")], ("steam.exe", "steamwebhelper.exe"), (),
     "Cache de la boutique et de la communauté (navigateur intégré)."),
]

GPU = [
    ("gpu.nvidia", "Cache des nuanceurs NVIDIA", [("LOCALAPPDATA", "NVIDIA", "DXCache"),
                                                ("LOCALAPPDATA", "NVIDIA", "GLCache"),
                                                ("LOCALAPPDATA", "NVIDIA Corporation", "NV_Cache"),
                                                ("LOCALLOW", "NVIDIA", "PerDriverVersion", "DXCache"),
                                                ("LOCALLOW", "NVIDIA", "DXCache")]),
    ("gpu.amd", "Cache des nuanceurs AMD", [("LOCALAPPDATA", "AMD", "DxCache"), ("LOCALAPPDATA", "AMD", "DxcCache"),
                                          ("LOCALAPPDATA", "AMD", "GLCache"), ("LOCALAPPDATA", "AMD", "VkCache")]),
    ("gpu.intel", "Cache des nuanceurs Intel", [("LOCALLOW", "Intel", "ShaderCache")]),
]

DEV = [
    ("dev.npm", "npm", [("LOCALAPPDATA", "npm-cache", "_cacache"), ("LOCALAPPDATA", "npm-cache", "_logs")],
     "Paquets JavaScript téléchargés : retéléchargés au prochain « npm install »."),
    ("dev.pip", "pip", [("LOCALAPPDATA", "pip", "cache"), ("LOCALAPPDATA", "pip", "Cache")],
     "Paquets Python téléchargés : retéléchargés à la prochaine installation."),
    ("dev.uv", "uv", [("LOCALAPPDATA", "uv", "cache")], "Paquets Python mis en cache par uv."),
    ("dev.yarn", "Yarn", [("LOCALAPPDATA", "Yarn", "Cache")], "Paquets JavaScript mis en cache par Yarn."),
    ("dev.nuget", "NuGet", [("LOCALAPPDATA", "NuGet", "v3-cache"), ("LOCALAPPDATA", "NuGet", "plugins-cache"),
                            ("LOCALAPPDATA", "NuGet", "Cache")],
     "Réponses du serveur NuGet et paquets téléchargés (les paquets installés des projets restent)."),
    ("dev.go", "Go", [("LOCALAPPDATA", "go-build")], "Compilations mises en cache par Go."),
    ("dev.unity", "Unity", [("LOCALAPPDATA", "Unity", "cache")],
     "Paquets du gestionnaire de paquets d'Unity mis en cache (les projets ne sont pas touchés)."),
    ("dev.jetbrains", "IDE JetBrains", [("LOCALAPPDATA", "JetBrains", "*", "caches"),
                                        ("LOCALAPPDATA", "JetBrains", "*", "log")],
     "Index et journaux d'IntelliJ, PyCharm, Rider… (index recréé à l'ouverture d'un projet)."),
]


def _resolve(parts) -> list[str]:
    """(variable, chemin…) → dossiers existants ; « * » accepté dans le chemin."""
    base_env, *rel = parts
    base = (_p(env("USERPROFILE"), "AppData", "LocalLow") if base_env == "LOCALLOW" and env("USERPROFILE")
            else env(base_env))
    if not base:
        return []
    path = _p(base, *rel)
    if "*" in path:
        return [p for p in sorted(glob.glob(path)) if os.path.isdir(p)]
    return [path] if os.path.isdir(path) else []


def app_rules() -> list[Rule]:
    rules = []
    for aid, name, bases, exes, extra, desc in ELECTRON_APPS:
        roots = [r for b in bases for r in _resolve(b)]
        targets = [Target(_p(r, c)) for r in roots for c in (*ELECTRON_CACHE, *extra) if os.path.isdir(_p(r, c))]
        if targets:
            rules.append(Rule(f"app.{aid}", "apps", name, desc or "Cache de l'application, recréé au besoin.",
                              targets=targets, apps=exes, app_name=name))
    for rid, name, bases in GPU:
        targets = [Target(r) for b in bases for r in _resolve(b)]
        if targets:
            rules.append(Rule(rid, "apps", name, "Nuanceurs compilés par le pilote pour les jeux et applications 3D, "
                                                 "recompilés au besoin (premier lancement un peu plus lent).",
                              default=False, targets=targets))
    for rid, name, bases, desc in DEV:
        targets = [Target(r) for b in bases for r in _resolve(b)]
        if targets:
            rules.append(Rule(rid, "dev", name, desc, default=False, targets=targets))
    return rules


# ─────────────────────────────────────────────
#  Téléchargements (à la corbeille)
# ─────────────────────────────────────────────
DOWNLOAD_KINDS = [
    ("installers", "Programmes d'installation", (".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle",
                                                 ".msp", ".apk", ".dmg")),
    ("archives", "Archives et images disque", (".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".bz2", ".xz",
                                               ".zst", ".iso", ".img", ".cab")),
    ("documents", "Documents", (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".odt", ".ods",
                                ".odp", ".rtf", ".txt", ".csv", ".md", ".epub", ".json", ".xml", ".html", ".htm")),
    ("images", "Images", (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg", ".heic", ".tif", ".tiff",
                          ".ico", ".avif", ".psd", ".raw", ".cr2", ".nef")),
    ("media", "Audio et vidéo", (".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wma", ".mp4", ".mkv",
                                 ".avi", ".mov", ".webm", ".wmv", ".m4v", ".mpg", ".mpeg")),
    ("others", "Autres fichiers et dossiers", ()),
]
_KIND_OF = {ext: k for k, _, exts in DOWNLOAD_KINDS for ext in exts}


def download_kind(name: str, is_dir: bool) -> str:
    return "others" if is_dir else _KIND_OF.get(os.path.splitext(name)[1].lower(), "others")


def download_rules(min_days: float) -> list[Rule]:
    folder = downloads_dir()
    if not os.path.isdir(folder):
        return []
    return [Rule(f"downloads.{k}", "downloads", label,
                 "Éléments du dossier Téléchargements" + (f" de plus de {_days(min_days)}" if min_days else "")
                 + ", envoyés à la corbeille. Décochez ceux à garder dans la liste.",
                 default=False, recycle=True, entries=True, kinds=(k,), min_days=min_days,
                 targets=[Target(folder, recurse=False)])
            for k, label, _ in DOWNLOAD_KINDS]


def _days(d: float) -> str:
    d = int(d)
    if d % 365 == 0:
        return "1 an" if d == 365 else f"{d // 365} ans"
    if d % 30 == 0:
        return f"{d // 30} mois"
    if d % 7 == 0:
        return "1 semaine" if d == 7 else f"{d // 7} semaines"
    return f"{d} jours"


# ─────────────────────────────────────────────
#  Nettoyage de disque de Windows
# ─────────────────────────────────────────────
USER_HANDLERS = {"D3D Shader Cache", "Thumbnail Cache"}     # vidés sans droits d'administrateur


def system_rules(names: list[str]) -> list[Rule]:
    import volcache
    rules = []
    for n in names:
        label, desc, default = volcache.HANDLERS[n]
        rules.append(Rule(f"sys.{n}", "system", label, desc, default=default, system=n,
                          admin=n not in USER_HANDLERS))
    return rules


def build(keep_cookies: list[str], download_days: float, handlers: list[str]) -> list[Rule]:
    return [*windows_rules(), *chromium_rules(keep_cookies), *firefox_rules(keep_cookies), *app_rules(),
            *download_rules(download_days), *system_rules(handlers)]
