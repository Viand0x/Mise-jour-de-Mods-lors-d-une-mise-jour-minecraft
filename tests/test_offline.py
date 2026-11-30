"""Tests hors-ligne : faux serveur Fabric + API Modrinth/Mojang/Fabric simulées.

Lancer : python3 -m unittest discover -s tests -v
"""
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import mc_mod_migrator as mm  # noqa: E402

SODIUM, LITHIUM, OLDMOD, FABRIC_API = "AANobbMI", "gvQqBUqZ", "OLDMOD01", "P7dR8mSH"
VIAVERSION = "P1OZGk5p"
EPICGUARD, EPICPLUS, NEWMOD = "EPICGUA1", "EPICPLU1", "NEWMOD01"
SLUGS = {"epicguardplus": {"id": EPICPLUS, "slug": "epicguardplus", "title": "EpicGuard Plus"},
         "newmod": {"id": NEWMOD, "slug": "newmod", "title": "New Mod"}}


def make_jar(path, fabric_meta=None, extra=None):
    with zipfile.ZipFile(path, "w") as z:
        if fabric_meta:
            z.writestr("fabric.mod.json", json.dumps(fabric_meta))
        for name, content in (extra or {}).items():
            z.writestr(name, content)


def jar_bytes(files):
    """Jar reproductible (dates fixes) : même contenu => mêmes octets => même empreinte."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, content in files.items():
            z.writestr(zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0)), content)
    return buf.getvalue()


def protocol_class(versions):
    """Imitation minimale de ProtocolVersion.class : en-tête + chaînes UTF8 du constant pool."""
    out = b"\xca\xfe\xba\xbe\x00\x00\x00\x41"
    for v in ["MINECRAFT_1_21", "LEGACY"] + versions:
        out += b"\x01\x00" + bytes([len(v)]) + v.encode()
    return out


def velocity_jar(versions, impl=None):
    files = {mm.VELOCITY_PROTOCOL_CLASS: protocol_class(versions)}
    if impl:
        files["META-INF/MANIFEST.MF"] = "Manifest-Version: 1.0\nImplementation-Version: %s\n" % impl
    return jar_bytes(files)


def read(path):
    with open(path, "rb") as f:
        return f.read()


class FakeApis(object):
    """Simule Modrinth, Mojang et Fabric Meta.

    Versions disponibles (Minecraft 1.21.1 installé) :
      - Sodium : stable 0.6.5 pour 1.21.3 et 1.21.4, + bêta 0.7.0 plus récente pour 1.21.4
      - Lithium : le jar installé couvre déjà 1.21.3 et 1.21.4
      - Old Mod : stable pour 1.21.3, seulement une bêta pour 1.21.4 (modeur « lent »)
      - mystery.jar : inconnu
      - Fabric API : dépendance requise de Sodium, absente du dossier mods
    """

    def __init__(self, jars):
        self.jars = jars                      # nom -> contenu du jar installé
        self.h = {k: hashlib.sha1(v).hexdigest() for k, v in jars.items()}
        self.new_content = {}                 # url -> bytes

    def version(self, pid, ver, content, games, vtype="release", date="2026-01-01", deps=()):
        url = "https://cdn.example/%s-%s.jar" % (pid, ver)
        self.new_content[url] = content
        return {"project_id": pid, "version_number": ver, "game_versions": games,
                "loaders": ["fabric"], "version_type": vtype,
                "date_published": date + "T00:00:00Z",
                "files": [{"filename": "%s-%s.jar" % (pid, ver), "url": url, "primary": True,
                           "hashes": {"sha1": hashlib.sha1(content).hexdigest()}}],
                "dependencies": [{"project_id": d, "dependency_type": "required"} for d in deps]}

    def project_versions(self, pid):
        if pid == SODIUM:
            return [self.version(SODIUM, "0.7.0-beta", b"sodium-beta", ["1.21.4"], "beta",
                                 "2026-03-01", deps=[FABRIC_API]),
                    self.version(SODIUM, "0.6.5", b"sodium-new", ["1.21.3", "1.21.4"],
                                 date="2026-02-01", deps=[FABRIC_API]),
                    self.version(SODIUM, "1.0", self.jars["sodium"], ["1.21.1"], date="2025-01-01")]
        if pid == LITHIUM:
            return [self.version(LITHIUM, "1.0", self.jars["lithium"], ["1.21.1", "1.21.3", "1.21.4"])]
        if pid == EPICGUARD:
            return [self.version(EPICGUARD, "7.0", self.jars["epicguard"], ["1.20.2", "1.20.4"], date="2024-02-01")]
        if pid == EPICPLUS:
            return [self.version(EPICPLUS, "8.1", b"epic-plus", ["1.21.3", "1.21.4"], date="2026-10-01")]
        if pid == NEWMOD:
            return [self.version(NEWMOD, "1.0", b"new-mod", ["1.21.4"], date="2026-10-01")]
        if pid == OLDMOD and getattr(self, "no_oldmod_beta", False):
            return [self.version(OLDMOD, "2.0", b"old-new", ["1.21.3"], date="2026-02-01"),
                    self.version(OLDMOD, "1.0", self.jars["oldmod"], ["1.21.1"], date="2025-01-01")]
        if pid == OLDMOD:
            return [self.version(OLDMOD, "3.0-beta", b"old-beta", ["1.21.4"], "beta", "2026-03-01"),
                    self.version(OLDMOD, "2.0", b"old-new", ["1.21.3"], date="2026-02-01"),
                    self.version(OLDMOD, "1.0", self.jars["oldmod"], ["1.21.1"], date="2025-01-01")]
        if pid == VIAVERSION:
            top = getattr(self, "via_max", ["1.21.3", "1.21.4"])
            return [self.version(VIAVERSION, "5.2.0", b"via-new", top, date="2026-02-01",
                                 vtype=getattr(self, "via_type", "release")),
                    self.version(VIAVERSION, "5.0.0", self.jars["viaversion"], ["1.21.1"], date="2025-01-01")]
        if pid == FABRIC_API:
            return [self.version(FABRIC_API, "0.110.0", b"fabric-api", ["1.21.3", "1.21.4"])]
        raise AssertionError("projet inattendu %s" % pid)

    def __call__(self, url, method="GET", payload=None, **kw):
        if url == mm.MOJANG_MANIFEST:
            versions = [
                {"id": "1.21.4", "type": "release", "releaseTime": "2024-12-03"},
                {"id": "24w46a", "type": "snapshot", "releaseTime": "2024-11-13"},
                {"id": "1.21.3", "type": "release", "releaseTime": "2024-10-23"},
                {"id": "1.21.1", "type": "release", "releaseTime": "2024-08-08"},
            ]
            for v in versions:   # fiche de version (Java requis) seulement si le test le demande
                if v["id"] in getattr(self, "java_req", {}):
                    v["url"] = "https://piston.example/%s.json" % v["id"]
            return {"versions": versions}
        if url.startswith("https://piston.example/"):
            vid = url.rsplit("/", 1)[1][:-5]
            return {"id": vid, "javaVersion": {"component": "java-runtime", "majorVersion": self.java_req[vid]}}
        if url == mm.PAPER_FILL_VELOCITY:
            return {"versions": {"3.0.0": ["3.3.0-SNAPSHOT", "3.4.0-SNAPSHOT"],
                                 "4.0.0": ["4.0.0", "4.1.0-SNAPSHOT"]}}
        if url.startswith(mm.PAPER_FILL_VELOCITY + "/versions/") and url.endswith("/builds"):
            version = url.split("/versions/")[1].split("/")[0]

            def b(n, time, channel, supported):
                name = "velocity-%s-%d.jar" % (version, n)
                url = "https://fill.example/" + name
                content = velocity_jar(supported, impl=version)   # comme Velocity 3.5 : sans « -bNNN »
                self.new_content[url] = content
                return {"id": n, "time": time + "T10:00:00Z", "channel": channel, "downloads": {
                    "server:default": {"name": name, "url": url,
                                       "checksums": {"sha256": hashlib.sha256(content).hexdigest()}}}}
            mc = ["1.21", "1.21.1", "1.21.2", "1.21.3"]
            return {
                "3.3.0-SNAPSHOT": [b(300, "2024-01-01", "STABLE", ["1.20.4"])],
                "3.4.0-SNAPSHOT": [b(400, "2024-06-01", "STABLE", mc[:2]), b(450, "2025-01-10", "STABLE", mc)],
                "4.0.0": [b(5, "2025-02-01", "STABLE", mc), b(6, "2025-02-15", "BETA", mc)],
                "4.1.0-SNAPSHOT": [b(20, "2025-03-01", "ALPHA", mc + ["1.21.4"])],
            }[version]
        if url.endswith("/version_files"):
            found = {}
            if "viaversion" in self.h:
                found[self.h["viaversion"]] = {"project_id": VIAVERSION, "version_number": "5.0.0",
                                               "game_versions": ["1.21.1"]}
            if "epicguard" in self.h:
                found[self.h["epicguard"]] = {"project_id": EPICGUARD, "version_number": "7.0",
                                              "game_versions": ["1.20.2", "1.20.4"]}
            found.update({self.h["sodium"]: {"project_id": SODIUM, "version_number": "1.0",
                                       "game_versions": ["1.21", "1.21.1"]},
                    self.h["lithium"]: {"project_id": LITHIUM, "version_number": "1.0",
                                        "game_versions": ["1.21.1", "1.21.3", "1.21.4"]},
                    self.h["oldmod"]: {"project_id": OLDMOD, "version_number": "1.0",
                                       "game_versions": ["1.21", "1.21.1"]}})
            return {h: v for h, v in found.items() if h in payload["hashes"]}
        if "/projects?ids=" in url:
            recent = "2026-11-01T00:00:00Z"
            return [{"id": SODIUM, "title": "Sodium", "server_side": "unsupported", "updated": recent},
                    {"id": LITHIUM, "title": "Lithium", "server_side": "optional", "updated": recent},
                    {"id": OLDMOD, "title": "Old Mod", "server_side": "required",
                     "updated": "2025-02-01T00:00:00Z"},
                    {"id": FABRIC_API, "title": "Fabric API", "server_side": "required", "updated": recent},
                    {"id": VIAVERSION, "title": "ViaVersion", "server_side": "required", "updated": recent},
                    {"id": EPICGUARD, "title": "EpicGuard", "server_side": "required",
                     "updated": "2024-02-01T00:00:00Z"}]
        if "/project/" in url and "/version?" in url:
            return self.project_versions(url.split("/project/")[1].split("/")[0])
        if "/project/" in url:
            slug = url.split("/project/")[1]
            if slug not in SLUGS:
                raise mm.HttpError(404, "not found", url)
            return SLUGS[slug]
        if "/versions/loader/1.21." in url:
            return [{"loader": {"version": "0.16.9", "stable": True}}]
        if url.endswith("/versions/installer"):
            return [{"version": "1.0.1", "stable": True}]
        raise AssertionError("URL inattendue : %s" % url)

    def download(self, url, dest, expected=None, headers=None):
        with open(dest, "wb") as f:
            f.write(self.new_content.get(url, b"fabric-launcher"))


class OfflineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.srv = os.path.join(self.tmp, "survie")
        mods = os.path.join(self.srv, "mods")
        os.makedirs(mods)
        os.makedirs(os.path.join(self.srv, "logs"))
        with open(os.path.join(self.srv, "logs", "latest.log"), "w") as f:
            f.write("[Server thread/INFO]: Starting minecraft server version 1.21.1\n")
        with open(os.path.join(self.srv, "fabric-server-launcher.properties"), "w") as f:
            f.write("serverJar=server.jar\n")
        with open(os.path.join(self.srv, "server.properties"), "w") as f:
            f.write("motd=test\nserver-port=25566\n")
        make_jar(os.path.join(self.srv, "server.jar"), extra={"version.json": '{"id": "1.21.1"}'})
        make_jar(os.path.join(self.srv, "fabric-server-mc.1.21.1-loader.0.16.0-launcher.1.0.1.jar"))
        jars = {}
        for name in ("sodium", "lithium", "oldmod", "mystery"):
            p = os.path.join(mods, name + ".jar")
            make_jar(p, {"id": name, "name": name.title(), "version": "1.0",
                         "depends": {"minecraft": "~1.21.1"}})
            jars[name] = read(p)
        self.apis = FakeApis(jars)

    def make_proxy(self, port=25566, name="proxy", entry="survie", epicguard=False, homemade=False):
        px = os.path.join(self.tmp, name)
        os.makedirs(os.path.join(px, "logs"))
        os.makedirs(os.path.join(px, "plugins"))
        with open(os.path.join(px, "velocity.toml"), "w") as f:
            f.write('bind = "0.0.0.0:25577"\n[servers]\nlobby = "127.0.0.1:25570"\n'
                    '%s = "127.0.0.1:%d"\ntry = ["lobby"]\n[forced-hosts]\n' % (entry, port))
        with open(os.path.join(px, "logs", "latest.log"), "w") as f:
            f.write("[INFO]: Booting up Velocity 3.4.0-SNAPSHOT (git-1a2b3c4d-b400)...\n")
        with open(os.path.join(px, "velocity-3.4.0-SNAPSHOT-400.jar"), "wb") as f:
            f.write(velocity_jar(["1.20.6", "1.21", "1.21.1"]))
        via = os.path.join(px, "plugins", "ViaVersion-5.0.0.jar")
        make_jar(via, extra={"velocity-plugin.json": '{"id": "viaversion", "name": "ViaVersion", "version": "5.0.0"}'})
        self.apis.jars["viaversion"] = read(via)
        self.apis.h["viaversion"] = hashlib.sha1(read(via)).hexdigest()
        if homemade:   # plugin absent de Modrinth
            make_jar(os.path.join(px, "plugins", "MonPlugin-1.0.jar"),
                     extra={"velocity-plugin.json": '{"id": "monplugin", "name": "MonPlugin", "version": "1.0"}'})
        if epicguard:
            eg = os.path.join(px, "plugins", "EpicGuard-7.0.jar")
            make_jar(eg, extra={"velocity-plugin.json": '{"id": "epicguard", "name": "EpicGuard", "version": "7.0"}'})
            self.apis.jars["epicguard"] = read(eg)
            self.apis.h["epicguard"] = hashlib.sha1(read(eg)).hexdigest()
        return px

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_main(self, *extra, answers=None):
        """answers : fonction (question, défaut) -> bool pour les questions oui/non."""
        out = io.StringIO()
        patches = [mock.patch.object(mm, "http_request", self.apis),
                   mock.patch.object(mm, "download_file", self.apis.download)]
        if answers:
            patches.append(mock.patch.object(mm, "ask_yes_no", answers))
        for p in patches:
            p.start()
        try:
            with redirect_stdout(out):
                code = mm.main(["--server-dir", self.srv, "-y"] + list(extra))
        finally:
            for p in patches:
                p.stop()
        return code, out.getvalue()

    def new_mods(self, target):
        return sorted(os.listdir(os.path.join(self.srv + "_" + target, "mods")))

    def test_detection(self):
        mods = mm.scan_mods(os.path.join(self.srv, "mods"))
        self.assertEqual(mm.detect_loader(self.srv, mods)[0], "fabric")
        self.assertEqual(mm.detect_mc_version(self.srv)[0], ("logs/latest.log", "1.21.1"))
        self.assertEqual(mods[0].meta["mc_dep"], "~1.21.1")

    def test_survey_stable_vs_beta(self):
        code, out = self.run_main("--analyse-only")
        self.assertIn("1.21.4      2 stables,  1 bêta/alpha seulement,  0 absents  (sur 3)", out)
        self.assertIn("1.21.3      3 stables,  0 bêta/alpha seulement,  0 absents  (sur 3)", out)
        self.assertIn("bêta/alpha : Old Mod\n", out)   # le mod en bêta est nommé
        self.assertNotIn("24w46a", out)
        # Même couverture (3/3) : on privilégie la version où tout est stable
        self.assertIn("Migration envisagée : fabric 1.21.1 -> 1.21.3", out)

    def test_analyse_prefers_stable(self):
        code, out = self.run_main("--target", "1.21.4", "--analyse-only")
        self.assertEqual(code, 0, out)
        self.assertIn("0.6.5", out)              # Sodium : stable, pas la bêta plus récente
        self.assertNotIn("0.7.0-beta", out)
        self.assertIn("3.0-beta", out)           # Old Mod : seulement une bêta
        self.assertIn("n'existe qu'en BETA pour 1.21.4", out)
        self.assertIn("2 à mettre à jour (dont 1 en bêta/alpha), 0 remplacé(s), 1 déjà compatibles", out)
        self.assertIn("CLIENT UNIQUEMENT", out)
        self.assertIn("Fabric API", out)
        self.assertFalse(os.path.exists(self.srv + "_1.21.4"))

    def test_allow_unstable(self):
        code, out = self.run_main("--target", "1.21.4", "--analyse-only", "--allow-unstable")
        self.assertIn("0.7.0-beta", out)

    def test_beta_accepted(self):
        questions = []

        def answers(q, d=True):
            questions.append(q)
            return True
        code, out = self.run_main("--target", "1.21.4", answers=answers)
        self.assertEqual(code, 0, out)
        self.assertTrue(any("Old Mod : prendre la beta 3.0-beta" in q for q in questions), questions)
        self.assertEqual(self.new_mods("1.21.4"),
                         ["AANobbMI-0.6.5.jar", "OLDMOD01-3.0-beta.jar", "P7dR8mSH-0.110.0.jar",
                          "lithium.jar"])

    def test_beta_declined(self):
        def answers(q, d=True):
            return "prendre la beta" not in q
        code, out = self.run_main("--target", "1.21.4", answers=answers)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.new_mods("1.21.4"),
                         ["AANobbMI-0.6.5.jar", "P7dR8mSH-0.110.0.jar", "lithium.jar"])
        new = self.srv + "_1.21.4"
        retired = [d for d in os.listdir(new) if d.startswith("mods_retires_1.21.1_")][0]
        self.assertEqual(sorted(os.listdir(os.path.join(new, retired))),
                         ["mystery.jar", "oldmod.jar", "server.jar", "sodium.jar"])

    def test_full_migration_local(self):
        # --yes répond "non" à "Continuer malgré tout ?" (mystery.jar non identifié)
        code, out = self.run_main("--target", "1.21.3")
        self.assertIn("Abandon", out)
        self.assertFalse(os.path.exists(self.srv + "_1.21.3"))

        code, out = self.run_main("--target", "1.21.3", answers=lambda q, d=True: True)
        self.assertEqual(code, 0, out)
        new = self.srv + "_1.21.3"
        self.assertEqual(self.new_mods("1.21.3"),
                         ["AANobbMI-0.6.5.jar", "OLDMOD01-2.0.jar", "P7dR8mSH-0.110.0.jar",
                          "lithium.jar"])
        self.assertTrue(os.path.exists(os.path.join(
            new, "fabric-server-mc.1.21.3-loader.0.16.9-launcher.1.0.1.jar")))
        self.assertTrue(any(f.startswith("rapport_migration_") for f in os.listdir(new)))
        # Le serveur d'origine est intact
        self.assertEqual(len(os.listdir(os.path.join(self.srv, "mods"))), 4)
        self.assertTrue(os.path.exists(os.path.join(self.srv, "server.jar")))

    def test_choose_is_mandatory_without_default(self):
        with mock.patch.object(mm, "ASSUME_YES", False), \
                mock.patch("builtins.input", side_effect=["", "9", "2"]), redirect_stdout(io.StringIO()):
            self.assertEqual(mm.choose("Serveur", ["a", "b", "c"]), 1)
        with mock.patch.object(mm, "ASSUME_YES", True), redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit):
                mm.choose("Serveur", ["a", "b"])

    def test_velocity_supported_versions(self):
        jar = os.path.join(self.tmp, "v.jar")
        with open(jar, "wb") as f:
            f.write(velocity_jar(["1.21.2", "1.21.3", "26.1"]))
        self.assertEqual(mm.velocity_supported_versions(jar), {"1.21.2", "1.21.3", "26.1"})
        make_jar(jar)  # jar sans ProtocolVersion
        self.assertIsNone(mm.velocity_supported_versions(jar))

    def test_proxy_before_version_choice(self):
        px = self.make_proxy()
        code, out = self.run_main("--analyse-only", "--proxy-dir", px)
        self.assertEqual(code, 0, out)
        # Le proxy est analysé AVANT le choix de la version
        self.assertLess(out.index("3. Proxy"), out.index("4. Version Minecraft visée"))
        self.assertIn("Ce serveur y est déclaré sous : survie (port 25566)", out)
        self.assertIn("Velocity en place : 3.4.0-SNAPSHOT, build 400 (du 2024-06-01)", out)
        self.assertIn("accepte Minecraft 1.20.6 à 1.21.1", out)
        self.assertIn("3.4.0-SNAPSHOT     build 450   (2025-01-10) [snapshot]  accepte 1.21 à 1.21.3", out)
        self.assertIn("4.0.0              build 5     (2025-02-01) [stable]  accepte 1.21 à 1.21.3", out)
        self.assertIn("4.0.0              build 6     (2025-02-15) [canal beta]", out)
        self.assertIn("4.1.0-SNAPSHOT     build 20    (2025-03-01) [snapshot, canal alpha]  accepte 1.21 à 1.21.4", out)
        self.assertNotIn("build 300", out)
        lines = out.splitlines()
        i = next(n for n, l in enumerate(lines) if ") 1.21.4" in l)
        self.assertIn("MISE À JOUR requise (seulement en snapshot/expérimental)", lines[i + 1])
        j = next(n for n, l in enumerate(lines) if ") 1.21.3" in l)
        self.assertIn("MISE À JOUR requise (build stable disponible)", lines[j + 1])
        self.assertIn("Migration envisagée : fabric 1.21.1 -> 1.21.3", out)
        self.assertIn("[MAJ] ViaVersion", out)
        # Rien n'est installé pendant une analyse
        self.assertTrue(os.path.exists(os.path.join(px, "velocity-3.4.0-SNAPSHOT-400.jar")))
        self.assertEqual([f for f in os.listdir(px) if f.endswith(".jar")], ["velocity-3.4.0-SNAPSHOT-400.jar"])

    def test_unsupported_choice_needs_confirmation(self):
        px = self.make_proxy()
        real = self.apis.__call__

        def no_41(url, *a, **kw):
            res = real(url, *a, **kw)
            if url == mm.PAPER_FILL_VELOCITY:
                res["versions"]["4.0.0"] = ["4.0.0"]
            return res
        self.apis = mock.Mock(side_effect=no_41, download=self.apis.download)
        # 1.21.4 choisi -> avertissement, et la version compatible est proposée (acceptée)
        with mock.patch.object(mm, "ask", lambda q, d=None: "1" if q == "Version visée" else d):
            code, out = self.run_main("--analyse-only", "--proxy-dir", px)
        self.assertIn("proxy : AUCUN build de Velocity compatible", out)
        self.assertIn("Le proxy proxy n'accepte pas 1.21.4 (aucun build de Velocity ne l'accepte). "
                      "Le serveur risque d'être INACCESSIBLE via le proxy.", out)
        self.assertIn("Prendre plutôt 1.21.3, la version la plus haute compatible avec le proxy ?", out)
        self.assertIn("Migration envisagée : fabric 1.21.1 -> 1.21.3", out)
        # Refus de la proposition, puis on garde quand même 1.21.4
        with mock.patch.object(mm, "ask", lambda q, d=None: "1" if q == "Version visée" else d):
            code, out = self.run_main("--analyse-only", "--proxy-dir", px,
                                      answers=lambda q, d=True: "Prendre plutôt" not in q)
        self.assertIn("Migration envisagée : fabric 1.21.1 -> 1.21.4", out)

    def test_plugin_limits_proxy_max(self):
        px = self.make_proxy()
        self.apis.via_max = ["1.21.2", "1.21.3"]   # Velocity 4.1 accepte 1.21.4, mais pas ViaVersion
        code, out = self.run_main("--analyse-only", "--proxy-dir", px)
        self.assertEqual(code, 0, out)
        self.assertIn("ViaVersion                   5.0.0              déclaré jusqu'à Minecraft 1.21.3", out)
        self.assertIn("=> Minecraft maximal avec ce proxy : 1.21.3 (limité par : ViaVersion)", out)
        self.assertIn("proxy : plugin(s) pas encore compatible(s) : ViaVersion", out)
        self.assertIn("Migration envisagée : fabric 1.21.1 -> 1.21.3", out)
        self.assertNotIn("à vérifier", out)
        # Version forcée au-delà : avertissement + proposition
        code, out = self.run_main("--target", "1.21.4", "--analyse-only", "--proxy-dir", px,
                                  answers=lambda q, d=True: d if "Prendre" not in q and "Garder" not in q
                                  else False)
        self.assertIn("plugin(s) pas encore compatible(s) : ViaVersion (jusqu'à 1.21.3)", out)
        self.assertIn("Abandon", out)

    def test_staleness_and_links(self):
        self.assertEqual(mm.parse_modrinth_ref("https://modrinth.com/plugin/epicguardplus/versions"),
                         "epicguardplus")
        self.assertEqual(mm.parse_modrinth_ref("modrinth.com/mod/sodium"), "sodium")
        self.assertEqual(mm.parse_modrinth_ref("epicguardplus"), "epicguardplus")
        self.assertIsNone(mm.parse_modrinth_ref("https://github.com/x/y/releases"))
        self.assertEqual(mm.mc_major("1.21.3"), (1, 21))
        self.assertEqual(mm.mc_major("26.1.2"), (26,))
        item = mock.Mock(project_updated="2026-11-01T00:00:00Z")   # récent
        reasons = mm.staleness(item, "1.20.4", ["26.3", "26.1", "1.21.11", "1.21", "1.20.4"])
        self.assertEqual(reasons, ["déclaré jusqu'à Minecraft 1.20.4 seulement, 2 versions majeures de retard"])
        self.assertEqual(mm.staleness(item, "1.21.11", ["26.3", "26.1", "1.21.11"]), [])

    def run_replacing(self, link, *extra):
        def answers(q, d=True):
            return True if ("remplaçant" in q or "Remplacer" in q or "--analyse-only" not in extra) else d

        def ask(q, d=None):
            return link if q.startswith("Lien Modrinth") else d
        with mock.patch.object(mm, "ask", ask):
            return self.run_main(*extra, answers=answers)

    def test_stale_plugin_without_replacement(self):
        px = self.make_proxy(epicguard=True)
        code, out = self.run_main("--analyse-only", "--proxy-dir", px)   # -y : pas de remplaçant
        self.assertIn("EpicGuard semble ancien : pas de mise à jour depuis", out)
        self.assertIn("=> Minecraft maximal avec ce proxy : 1.20.4 (limité par : EpicGuard)", out)

    def test_stale_plugin_replaced(self):
        px = self.make_proxy(epicguard=True)
        code, out = self.run_replacing("https://modrinth.com/plugin/epicguardplus", "--analyse-only",
                                       "--proxy-dir", px)
        self.assertEqual(code, 0, out)
        self.assertIn("-> EpicGuard sera remplacé par « EpicGuard Plus » (déclaré jusqu'à Minecraft 1.21.4)", out)
        self.assertIn("remplacé par « EpicGuard Plus » : déclaré jusqu'à Minecraft 1.21.4", out)
        self.assertIn("=> Minecraft maximal avec ce proxy : 1.21.4", out)
        self.assertIn("[REM] EpicGuard", out)

    def test_replacement_named_in_limit(self):
        px = self.make_proxy(epicguard=True)
        self.apis.via_max = ["1.21.3", "1.21.4"]
        real = self.apis.project_versions

        def plus_until_1213(pid):   # le remplaçant ne va que jusqu'à 1.21.3
            if pid == EPICPLUS:
                return [self.apis.version(EPICPLUS, "8.1", b"epic-plus", ["1.21.3"], date="2026-10-01")]
            return real(pid)
        self.apis.project_versions = plus_until_1213
        code, out = self.run_replacing("epicguardplus", "--analyse-only", "--proxy-dir", px)
        self.assertIn("limité par : EpicGuard Plus (remplace EpicGuard))", out)
        self.assertIn("proxy : plugin(s) pas encore compatible(s) : EpicGuard Plus (remplace EpicGuard)", out)

    def test_unverifiable_plugin_removed_from_clone(self):
        px = self.make_proxy(homemade=True)
        code, out = self.run_main("--target", "1.21.3", "--analyse-only", "--proxy-dir", px)
        self.assertIn("absent de Modrinth : non vérifiable, son retrait du clone sera proposé", out)
        self.assertIn("(sans compter : MonPlugin, non vérifiable)", out)
        asked = []
        code, out = self.run_main("--target", "1.21.3", "--proxy-dir", px,
                                  answers=lambda q, d=True: asked.append(q) or True)
        self.assertEqual(code, 0, out)
        self.assertTrue(any(q.startswith("Les retirer du clone du proxy ?") for q in asked), asked)
        self.assertIn("Plugin MonPlugin retiré du clone du proxy : à réinstaller à la main", out)
        clone = px + "_1.21.3"
        self.assertEqual(os.listdir(os.path.join(clone, "plugins")), ["P1OZGk5p-5.2.0.jar"])
        old = [f for f in os.listdir(clone) if f.startswith("anciens_fichiers_")][0]
        self.assertIn("MonPlugin-1.0.jar", os.listdir(os.path.join(clone, old)))
        self.assertIn("MonPlugin-1.0.jar", os.listdir(os.path.join(px, "plugins")))   # original intact

    def test_beta_plugin_declined_is_kept(self):
        px = self.make_proxy()
        self.apis.via_type = "beta"
        asked = []
        code, out = self.run_main("--target", "1.21.3", "--proxy-dir", px,
                                  answers=lambda q, d=True: asked.append(q) or "prendre la beta" not in q)
        self.assertEqual(code, 0, out)
        self.assertTrue(any(q.startswith("Plugin ViaVersion : prendre la beta 5.2.0 ?") for q in asked), asked)
        self.assertEqual(os.listdir(os.path.join(px + "_1.21.3", "plugins")), ["ViaVersion-5.0.0.jar"])

    def test_stale_plugin_replaced_in_proxy_clone(self):
        px = self.make_proxy(epicguard=True)
        code, out = self.run_replacing("epicguardplus", "--target", "1.21.3", "--proxy-dir", px)
        self.assertEqual(code, 0, out)
        clone = px + "_1.21.3"
        self.assertEqual(sorted(os.listdir(os.path.join(clone, "plugins"))),
                         ["EPICPLU1-8.1.jar", "P1OZGk5p-5.2.0.jar"])
        self.assertEqual(sorted(os.listdir(os.path.join(px, "plugins"))),     # original intact
                         ["EpicGuard-7.0.jar", "ViaVersion-5.0.0.jar"])

    def test_unknown_link_is_refused(self):
        px = self.make_proxy(epicguard=True)
        links = iter(["https://github.com/x/epic/releases", "introuvable", ""])

        def ask(q, d=None):
            return next(links) if q.startswith("Lien Modrinth") else d
        with mock.patch.object(mm, "ask", ask):
            code, out = self.run_main("--analyse-only", "--proxy-dir", px,
                                      answers=lambda q, d=True: True if "remplaçant" in q else d)
        self.assertIn("Seuls les liens Modrinth sont gérés automatiquement", out)
        self.assertIn("Projet « introuvable » introuvable sur Modrinth.", out)
        self.assertIn("limité par : EpicGuard", out)

    def test_stale_mod_replaced(self):
        self.apis.no_oldmod_beta = True    # Old Mod : rien pour 1.21.4, projet sans mise à jour
        code, out = self.run_replacing("https://modrinth.com/mod/newmod", "--target", "1.21.4")
        self.assertEqual(code, 0, out)
        self.assertIn("Old Mod semble ancien : pas de mise à jour depuis", out)
        self.assertIn("Plan mis à jour avec les remplaçants :", out)
        self.assertIn("^ remplacé par « New Mod »", out)
        self.assertIn("NEWMOD01-1.0.jar", self.new_mods("1.21.4"))
        self.assertNotIn("oldmod.jar", self.new_mods("1.21.4"))

    def test_proxy_analysis_target(self):
        px = self.make_proxy()
        code, out = self.run_main("--target", "1.21.4", "--analyse-only", "--proxy-dir", px)
        self.assertEqual(code, 0, out)
        self.assertIn("Le Velocity en place n'accepte PAS 1.21.4 : la mise à jour du proxy est nécessaire "
                      "(aucun build stable ne l'accepte, seulement des snapshots)", out)
        code, out = self.run_main("--target", "1.21.3", "--analyse-only", "--proxy-dir", px)
        self.assertIn("Le Velocity en place n'accepte PAS 1.21.3 : la mise à jour du proxy est nécessaire.", out)
        self.assertIn("[OK] Espace suffisant.", out)
        self.assertTrue(os.path.exists(os.path.join(px, "velocity-3.4.0-SNAPSHOT-400.jar")))

    def test_proxy_other_port(self):
        px = self.make_proxy(port=30000)
        code, out = self.run_main("--target", "1.21.4", "--analyse-only", "--proxy-dir", px)
        self.assertIn("aucun ne déclare le port 25566", out)

    def test_proxy_clone_then_migration(self):
        px = self.make_proxy()
        code, out = self.run_main("--target", "1.21.3", "--proxy-dir", px, answers=lambda q, d=True: True)
        self.assertEqual(code, 0, out)
        # Recommandé : le build stable (4.0.0 b5) avant le snapshot de la même branche
        self.assertIn("4.0.0 build 5 (2025-02-01) [stable], accepte 1.21 à 1.21.3  <- recommandé", out)
        self.assertIn("3.4.0-SNAPSHOT build 450", out)
        self.assertIn("3) 4.1.0-SNAPSHOT build 20", out)  # snapshots proposés, mais après
        self.assertIn("Changement de version MAJEURE de Velocity (3 -> 4)", out)
        self.assertIn("Clone du proxy : Velocity 4.0.0 build 5 installé", out)
        # Le proxy d'origine est intact
        self.assertEqual(sorted(f for f in os.listdir(px) if f.endswith(".jar")),
                         ["velocity-3.4.0-SNAPSHOT-400.jar"])
        self.assertEqual(os.listdir(os.path.join(px, "plugins")), ["ViaVersion-5.0.0.jar"])
        # Le clone est à jour
        clone = px + "_1.21.3"
        self.assertEqual(sorted(f for f in os.listdir(clone) if f.endswith(".jar")), ["velocity-4.0.0-5.jar"])
        self.assertEqual(os.listdir(os.path.join(clone, "plugins")), ["P1OZGk5p-5.2.0.jar"])
        old = [f for f in os.listdir(clone) if f.startswith("anciens_fichiers_")][0]
        self.assertEqual(sorted(os.listdir(os.path.join(clone, old))),
                         ["ViaVersion-5.0.0.jar", "velocity-3.4.0-SNAPSHOT-400.jar"])
        # La migration du serveur a bien eu lieu après
        self.assertIn("OLDMOD01-2.0.jar", self.new_mods("1.21.3"))
        self.assertIn("puis démarre le proxy « proxy_1.21.3 » et le clone du serveur", out)
        self.assertIn("Retour arrière", out)

    def test_running_proxy_is_default(self):
        p1 = self.make_proxy(name="proxyfifi", entry="famille")
        p2 = self.make_proxy(name="proxyfifi2", entry="famille")
        with mock.patch.object(mm, "is_dir_running", lambda d: d == p1):
            # Réponses : loader OK, version OK, Entrée (= proxy en service), version visée 2
            code, out = self.run_with_inputs(["", "", "", "2"], "--analyse-only",
                                             "--proxy-dir", p1, "--proxy-dir", p2)
        self.assertIn("1) proxyfifi (en service) : entrée « famille »", out)
        self.assertIn("2) proxyfifi2 (arrêté) : entrée « famille »", out)
        self.assertIn("Proxy en service détecté : proxyfifi", out)
        self.assertIn("Proxy : proxyfifi  (", out)

    def test_proxy_clone_via_crafty(self):
        px = self.make_proxy(name="proxyfifi", entry="famille")
        proxy = mm.load_proxy("proxyfifi", px, "prx")
        proxy.plugins = []
        proxy.latest = {"name": "velocity-4.0.0-5.jar", "url": "https://fill.example/velocity-4.0.0-5.jar",
                        "sha256": "x", "version": "4.0.0", "build": 5}
        self.apis.new_content[proxy.latest["url"]] = b"new-velocity"
        clone_dir = os.path.join(self.tmp, "clone-uuid")
        calls = []

        class FakeCrafty(object):
            running = True

            def stats(self, sid):
                return {"running": self.running}

            def stop_and_wait(self, sid):
                calls.append(("stop", sid))
                self.running = False
                return True

            def clone(self, sid):
                calls.append(("clone", sid))
                assert not self.running, "Crafty refuse de cloner un serveur allumé"
                shutil.copytree(px, clone_dir)
                return "clone-uuid"

            def action(self, sid, action):
                calls.append((action, sid))

            def server(self, sid):
                return {"path": clone_dir, "server_name": "proxyfifi (Copy)",
                        "executable": "velocity-3.4.0-SNAPSHOT-400.jar",
                        "execution_command": "java -jar velocity-3.4.0-SNAPSHOT-400.jar"}

            def patch(self, sid, fields):
                calls.append(("patch", sid, fields))

        with mock.patch.object(mm, "download_file", self.apis.download), \
                mock.patch.object(mm, "ask_yes_no", lambda q, d=True: True), redirect_stdout(io.StringIO()):
            log, info = mm.clone_and_update_proxy(proxy, FakeCrafty(), [], "26.3", "stamp")
        self.assertEqual(calls[:3], [("stop", "prx"), ("clone", "prx"), ("start_server", "prx")])
        # Seul le renommage est envoyé à Crafty : le jar garde le nom de la commande de lancement
        self.assertEqual([c for c in calls if c[0] == "patch"],
                         [("patch", "clone-uuid", {"server_name": "proxyfifi - MC 26.3"})])
        self.assertEqual(info, {"name": "proxyfifi - MC 26.3", "dir": clone_dir, "id": "clone-uuid"})
        self.assertNotEqual(read(os.path.join(px, "velocity-3.4.0-SNAPSHOT-400.jar")), b"new-velocity")
        self.assertEqual(read(os.path.join(clone_dir, "velocity-3.4.0-SNAPSHOT-400.jar")), b"new-velocity")
        old = [f for f in os.listdir(clone_dir) if f.startswith("anciens_fichiers_")][0]
        self.assertEqual(os.listdir(os.path.join(clone_dir, old)), ["velocity-3.4.0-SNAPSHOT-400.jar"])
        self.assertIn(("ok", "Clone du proxy : Velocity 4.0.0 build 5 installé sous le nom "
                             "velocity-3.4.0-SNAPSHOT-400.jar (celui de la commande de lancement, "
                             "ancien mis de côté)"), log)

    def test_clone_names(self):
        self.assertEqual(mm.clone_name("Fabric 1.21.6", "26.1.2"), "Fabric 1.21.6 - MC 26.1.2")
        self.assertEqual(mm.clone_name("Fabric 1.21.6 - MC 26.1.2", "26.3"), "Fabric 1.21.6 - MC 26.3")
        self.assertEqual(mm.clone_name("proxyfifi - MC 26.1.2 (Copy)", "26.3"), "proxyfifi - MC 26.3")
        self.assertEqual(mm.clone_name("Survie - MC 1.21.4 - MC 1.21.8 (Copy 2)", "26.3"), "Survie - MC 26.3")
        self.assertEqual(mm.clone_name("Lobby", "26.3"), "Lobby - MC 26.3")
        self.assertEqual(mm.clone_dir("/srv/survie", "1.21.3"), "/srv/survie_1.21.3")
        self.assertEqual(mm.clone_dir("/srv/survie_1.21.3/", "1.21.4"), "/srv/survie_1.21.4")
        self.assertEqual(mm.clone_dir("/srv/serveur-26", "26.1"), "/srv/serveur-26_26.1")

    def test_unique_names(self):
        crafty = mock.Mock()
        crafty.servers.return_value = [{"server_id": "a", "server_name": "proxyfifi - MC 26.1.2"},
                                       {"server_id": "b", "server_name": "proxyfifi - MC 26.1.2 #2"}]
        self.assertEqual(mm.unique_name(crafty, "proxyfifi - MC 26.1.2"), "proxyfifi - MC 26.1.2 #3")
        self.assertEqual(mm.unique_name(crafty, "proxyfifi - MC 26.1.2", ignore_id="a"), "proxyfifi - MC 26.1.2")
        self.assertEqual(mm.clone_name("proxyfifi - MC 26.1.2 #2", "26.3"), "proxyfifi - MC 26.3")

    def test_plugin_update_required_even_if_velocity_ok(self):
        """Cas Geyser : Velocity accepte déjà la version visée, mais la version INSTALLÉE d'un plugin
        ne la déclare pas ; seule une bêta plus récente la déclare."""
        px = self.make_proxy()
        with open(os.path.join(px, "velocity-3.4.0-SNAPSHOT-400.jar"), "wb") as f:
            f.write(velocity_jar(["1.21.1", "1.21.3"]))           # Velocity en place : déjà OK pour 1.21.3
        self.apis.via_type = "beta"
        asked = []
        code, out = self.run_main("--analyse-only", "--proxy-dir", px)
        lines = out.splitlines()
        j = next(n for n, l in enumerate(lines) if ") 1.21.3" in l)
        self.assertIn("proxy : MISE À JOUR de plugin(s) requise : ViaVersion", lines[j + 1])
        code, out = self.run_main("--target", "1.21.3", "--proxy-dir", px,
                                  answers=lambda q, d=True: asked.append((q, d)) or True)
        self.assertEqual(code, 0, out)
        self.assertIn("Plugin ViaVersion : la version installée (5.0.0, déclarée jusqu'à Minecraft 1.21.1) "
                      "n'est pas prévue pour 1.21.3, sa mise à jour est NÉCESSAIRE.", out)
        proxy_q = [d for q, d in asked if q.startswith("Créer le clone")]
        self.assertEqual(proxy_q, [True])                           # oui par défaut
        self.assertTrue(any(q.startswith("Plugin ViaVersion : prendre la beta 5.2.0 ? (sans elle, ViaVersion "
                                         "5.0.0 (déclaré jusqu'à 1.21.1) n'est pas prévu pour 1.21.3)")
                            for q, d in asked), asked)
        self.assertEqual(os.listdir(os.path.join(px + "_1.21.3", "plugins")), ["P1OZGk5p-5.2.0.jar"])

    def make_fake_crafty(self, px, existing=()):
        tmp = self.tmp
        srv = self.srv

        class FakeCrafty(object):
            def __init__(self, *a, **kw):
                self.token = None
                self.items = {
                    "srv": {"server_id": "srv", "server_name": "Survie", "path": srv,
                            "executable": "fabric-server-launch.jar",
                            "execution_command": "java -Xmx2G -jar fabric-server-launch.jar nogui"},
                    "prx": {"server_id": "prx", "server_name": "Proxy", "path": px,
                            "executable": "velocity.jar", "execution_command": "java -jar velocity.jar"},
                }
                for i, name in enumerate(existing):
                    self.items["old%d" % i] = {"server_id": "old%d" % i, "server_name": name,
                                               "path": "/nulle/part"}
                self.patches = []

            def servers(self):
                return [dict(v) for v in self.items.values()]

            def server(self, sid):
                return dict(self.items[sid])

            def stats(self, sid):
                return {"running": False, "version": ""}

            def action(self, sid, action, timeout=60):
                return {}

            def stop_and_wait(self, sid):
                return True

            def clone(self, sid):
                new_id = "clone-%s" % sid
                path = os.path.join(tmp, new_id)
                shutil.copytree(self.items[sid]["path"], path)
                self.items[new_id] = dict(self.items[sid], server_id=new_id, path=path,
                                          server_name=self.items[sid]["server_name"] + " (Copy)")
                return new_id

            def patch(self, sid, fields):
                self.patches.append((sid, fields))
                fields = dict(fields)
                if "java_selection" in fields:   # comme Crafty : 1er mot de la commande remplacé
                    cmd = self.items[sid]["execution_command"].split(" ", 1)
                    self.items[sid]["execution_command"] = '"%s" %s' % (fields.pop("java_selection"), cmd[1])
                self.items[sid].update(fields)
        return FakeCrafty

    def test_full_migration_with_crafty(self):
        px = self.make_proxy()
        os.rename(os.path.join(px, "velocity-3.4.0-SNAPSHOT-400.jar"), os.path.join(px, "velocity.jar"))
        os.rename(os.path.join(self.srv, "fabric-server-mc.1.21.1-loader.0.16.0-launcher.1.0.1.jar"),
                  os.path.join(self.srv, "fabric-server-launch.jar"))
        Fake = self.make_fake_crafty(px, existing=["Survie - MC 1.21.3"])
        fake = Fake()
        out = io.StringIO()
        with self.java_setup({21: "/jvm/21/bin/java", 25: "/jvm/25/bin/java"}), \
                mock.patch.object(mm, "Crafty", lambda *a, **kw: fake), \
                mock.patch.object(mm, "http_request", self.apis), \
                mock.patch.object(mm, "download_file", self.apis.download), \
                mock.patch.object(mm, "ask_yes_no", lambda q, d=True: True), redirect_stdout(out):
            code = mm.main(["--crafty-url", "https://crafty", "--crafty-token", "x", "--crafty-server", "srv",
                            "--target", "1.21.3", "-y"])
        out = out.getvalue()
        self.assertEqual(code, 0, out)
        names = sorted(v["server_name"] for v in fake.items.values())
        self.assertIn("Proxy - MC 1.21.3", names)
        self.assertIn("Survie - MC 1.21.3 #2", names)              # « Survie - MC 1.21.3 » existait déjà
        # Aucun changement de nom de jar ; seul le Java du clone du serveur est réglé
        self.assertEqual([f for _sid, f in fake.patches if "execution_command" in f or "executable" in f], [])
        self.assertIn(("clone-srv", {"java_selection": "/jvm/25/bin/java"}), fake.patches)
        self.assertEqual(fake.items["clone-srv"]["execution_command"],
                         '"/jvm/25/bin/java" -Xmx2G -jar fabric-server-launch.jar nogui')
        self.assertEqual(fake.items["srv"]["execution_command"], "java -Xmx2G -jar fabric-server-launch.jar nogui")
        self.assertIn("Crafty : clone réglé sur /jvm/25/bin/java", out)
        self.assertEqual(read(os.path.join(self.tmp, "clone-srv", "fabric-server-launch.jar")), b"fabric-launcher")
        self.assertEqual(mm.velocity_supported_versions(os.path.join(self.tmp, "clone-prx", "velocity.jar")),
                         {"1.21", "1.21.1", "1.21.2", "1.21.3"})

    def test_java_helpers(self):
        self.assertEqual(mm._java_major("25.0.5"), 25)
        self.assertEqual(mm._java_major("1.8.0_402"), 8)
        self.assertEqual(mm.command_java('"/usr/lib/jvm/t25/bin/java" -Xmx2G -jar a.jar nogui'),
                         "/usr/lib/jvm/t25/bin/java")
        self.assertEqual(mm.command_java("java -jar a.jar"), "java")
        jvm = os.path.join(self.tmp, "jvm", "temurin-25-jre", "bin")
        os.makedirs(jvm)
        open(os.path.join(jvm, "java"), "w").close()
        with open(os.path.join(self.tmp, "jvm", "temurin-25-jre", "release"), "w") as f:
            f.write('IMPLEMENTOR="Eclipse Adoptium"\nJAVA_VERSION="25.0.5"\n')
        self.assertEqual(mm.java_major_of(os.path.join(jvm, "java")), 25)
        # Java du serveur : ligne « - java 21 » de la liste des mods de Fabric
        with open(os.path.join(self.srv, "logs", "latest.log"), "a") as f:
            f.write("[main/INFO]: Loading 74 mods:\n\t- fabric-api 0.1\n\t- java 21\n")
        self.assertEqual(mm.current_java(self.srv, "java -jar x.jar"), (21, "logs/latest.log (dernier démarrage)"))
        # Un chemin explicite dans la commande prime sur le log
        self.assertEqual(mm.current_java(self.srv, '"%s" -jar x.jar' % os.path.join(jvm, "java"))[0], 25)

    def java_setup(self, installs):
        self.apis.java_req = {"1.21.3": 25, "1.21.4": 25}
        with open(os.path.join(self.srv, "logs", "latest.log"), "a") as f:
            f.write("\t- java 21\n")
        return mock.patch.object(mm, "java_installs", lambda: (installs, True))

    def test_java_analysis(self):
        with self.java_setup({21: "/jvm/21/bin/java", 25: "/jvm/25/bin/java"}):
            code, out = self.run_main("--target", "1.21.3", "--analyse-only")
        self.assertIn("Minecraft 1.21.3 requiert Java 25 (manifeste Mojang).", out)
        self.assertIn("Le serveur utilise Java 21 (d'après : logs/latest.log (dernier démarrage)).", out)
        self.assertIn("Java installés : 21 (/jvm/21/bin/java), 25 (/jvm/25/bin/java)", out)
        self.assertIn("Java 21 ne suffit pas : le clone sera réglé sur Java 25 (/jvm/25/bin/java).", out)

    def test_java_missing_aborts_by_default(self):
        with self.java_setup({21: "/jvm/21/bin/java"}):
            code, out = self.run_main("--target", "1.21.3",
                                      answers=lambda q, d=True: d if q.startswith("Java 25") else True)
        self.assertIn("Aucun Java 25 ou plus récent n'est installé", out)
        self.assertIn("Abandon", out)
        self.assertFalse(os.path.exists(self.srv + "_1.21.3"))

    def test_java_local_mode_note(self):
        with self.java_setup({21: "/jvm/21/bin/java", 25: "/jvm/25/bin/java"}):
            code, out = self.run_main("--target", "1.21.3", answers=lambda q, d=True: True)
        self.assertIn("Lance le clone avec Java 25 : /jvm/25/bin/java", out)

    def test_velocity_boot_line(self):
        old = "[INFO]: Booting up Velocity 3.4.0-SNAPSHOT (git-6d3f6a27-b521)..."
        new = "[15:28:48 INFO]: Booting up Velocity 3.5.1..."
        self.assertEqual(mm.VELOCITY_BOOT_RE.findall(old), [("3.4.0-SNAPSHOT", "521")])
        self.assertEqual(mm.VELOCITY_BOOT_RE.findall(new), [("3.5.1", "")])

    def make_updated_proxy(self):
        """Proxy déjà migré : vieux jar 400 qui traîne, jar lancé au nom trompeur contenant 4.0.0 b5."""
        px = self.make_proxy()
        builds = self.apis(mm.PAPER_FILL_VELOCITY + "/versions/4.0.0/builds")
        b5 = next(b for b in builds if b["id"] == 5)["downloads"]["server:default"]
        with open(os.path.join(px, "velocity-3.4.0-SNAPSHOT.jar"), "wb") as f:
            f.write(self.apis.new_content[b5["url"]])
        with open(os.path.join(px, "logs", "latest.log"), "w") as f:
            f.write("[15:28:48 INFO]: Booting up Velocity 4.0.0...\n")
        return px

    def test_launched_jar_from_crafty_command(self):
        px = self.make_updated_proxy()
        crafty = mock.Mock()
        crafty.servers.return_value = [
            {"server_id": "prx", "server_name": "proxy", "path": px,
             "execution_command": "java -Xmx2G -jar velocity-3.4.0-SNAPSHOT.jar nogui"},
            {"server_id": "srv", "server_name": "survie", "path": self.srv}]
        crafty.stats.return_value = {"running": True}
        out = io.StringIO()
        with mock.patch.object(mm, "http_request", self.apis), \
                mock.patch.object(mm, "download_file", self.apis.download), redirect_stdout(out):
            px_obj = mm.check_proxy(crafty, [], [], self.srv, [], self.tmp, "srv", "survie")
        out = out.getvalue()
        self.assertEqual(px_obj.jar, "velocity-3.4.0-SNAPSHOT.jar")         # pas le vieux jar 400
        self.assertIn("Velocity en place : 4.0.0, build 5 (du 2025-02-01)", out)  # build retrouvé par empreinte
        self.assertIn("accepte Minecraft 1.21 à 1.21.3", out)
        self.assertNotIn("4.0.0              build 5", out)                  # pas reproposé
        self.assertEqual(mm.proxy_support(px_obj, "1.21.3"), "maj_plugins")  # Velocity OK, reste ViaVersion

    def test_launched_jar_local_mode_newest(self):
        px = self.make_updated_proxy()
        old = os.path.join(px, "velocity-3.4.0-SNAPSHOT-400.jar")
        os.utime(old, (1000000000, 1000000000))                          # le vieux jar est plus ancien
        p = mm.load_proxy("proxy", px)
        self.assertEqual((p.jar, p.version, p.build), ("velocity-3.4.0-SNAPSHOT.jar", "4.0.0", None))

    def test_proxy_left_alone_when_already_ok(self):
        """Proxy déjà migré (Velocity et plugins OK pour la version visée) : pas de question."""
        px = self.make_updated_proxy()                       # Velocity 4.0.0 b5 : accepte 1.21.3
        os.remove(os.path.join(px, "velocity-3.4.0-SNAPSHOT-400.jar"))
        self.apis.jars["viaversion"] = read(os.path.join(px, "plugins", "ViaVersion-5.0.0.jar"))
        real = self.apis.__call__
        via_sha1 = self.apis.h["viaversion"]

        def via_ok(url, *a, **kw):                           # ViaVersion installé déclare déjà 1.21.3
            res = real(url, *a, **kw)
            if url.endswith("/version_files") and via_sha1 in res:
                res[via_sha1]["game_versions"] = ["1.21.1", "1.21.3"]
            return res
        self.apis = mock.Mock(side_effect=via_ok, download=self.apis.download)
        asked = []
        code, out = self.run_main("--target", "1.21.3", "--proxy-dir", px,
                                  answers=lambda q, d=True: asked.append(q) or True)
        self.assertEqual(code, 0, out)
        self.assertIn("[OK] Le proxy proxy convient déjà à 1.21.3 : il n'est pas modifié", out)
        self.assertFalse(any(q.startswith("Créer le clone") for q in asked), asked)
        self.assertFalse(os.path.exists(px + "_1.21.3"))
        # Forcé avec --update-proxy : la question revient
        asked.clear()
        code, out = self.run_main("--target", "1.21.3", "--proxy-dir", px, "--dry-run", "--update-proxy",
                                  "--dest-dir", os.path.join(self.tmp, "autre"),
                                  answers=lambda q, d=True: asked.append(q) or
                                  (False if q.startswith("Créer le clone") else True))
        self.assertTrue(any(q.startswith("Créer le clone") for q in asked), asked)

    def test_launch_jar_name(self):
        self.assertEqual(mm.launch_jar_name("java -Xms1024M -Xmx2048M -jar fabric-server-launch.jar nogui"),
                         "fabric-server-launch.jar")
        self.assertEqual(mm.launch_jar_name('java -jar "mon serveur.jar"'), "mon serveur.jar")
        self.assertIsNone(mm.launch_jar_name("./start.sh"))

    def test_fabric_launcher_keeps_crafty_name(self):
        new_dir = os.path.join(self.tmp, "clone")
        backup = os.path.join(new_dir, "retires")
        os.makedirs(backup)
        with open(os.path.join(new_dir, "fabric-server-launch.jar"), "wb") as f:
            f.write(b"ancien-lanceur")
        with open(os.path.join(new_dir, "server-1.21.1.jar"), "wb") as f:
            f.write(b"vanilla-1.21.1")
        with open(os.path.join(new_dir, "fabric-server-launcher.properties"), "w") as f:
            f.write("#Fabric\nserverJar=server-1.21.1.jar\n")
        patches = []

        class FakeCrafty(object):
            def server(self, sid):
                return {"executable": "fabric-server-launch.jar",
                        "execution_command": "java -Xms1024M -Xmx2048M -jar fabric-server-launch.jar nogui"}

            def patch(self, sid, fields):
                patches.append(fields)
        with mock.patch.object(mm, "http_request", self.apis), \
                mock.patch.object(mm, "download_file", self.apis.download):
            log = mm.update_server_jar("fabric", "1.21.3", new_dir, backup, FakeCrafty(), "id", current="1.21.1")
        self.assertEqual(patches, [])                                  # rien à changer dans Crafty
        self.assertEqual(read(os.path.join(new_dir, "fabric-server-launch.jar")), b"fabric-launcher")
        self.assertEqual(sorted(os.listdir(backup)), ["fabric-server-launch.jar", "server-1.21.1.jar"])
        with open(os.path.join(new_dir, "fabric-server-launcher.properties")) as f:
            self.assertIn("serverJar=server-1.21.3.jar", f.read())
        self.assertIn(("ok", "fabric-server-launcher.properties : serverJar=server-1.21.1.jar -> "
                             "server-1.21.3.jar"), log)

    def run_with_inputs(self, inputs, *extra):
        """Lance le script SANS -y, en fournissant les réponses tapées au clavier."""
        it = iter(inputs)
        out = io.StringIO()
        with mock.patch.object(mm, "http_request", self.apis), \
                mock.patch.object(mm, "download_file", self.apis.download), \
                mock.patch("builtins.input", lambda prompt="": next(it)), redirect_stdout(out):
            code = mm.main(["--server-dir", self.srv] + list(extra))
        return code, out.getvalue()

    def test_two_proxies_same_port_needs_choice(self):
        p1 = self.make_proxy(name="proxyfifi", entry="famille")
        p2 = self.make_proxy(name="proxyfifi2", entry="survie2")
        # Réponses : loader OK, version OK, [Entrée vide refusée], choix 2 (proxyfifi2), version visée 2
        code, out = self.run_with_inputs(["", "", "", "2", "2"], "--analyse-only",
                                         "--proxy-dir", p1, "--proxy-dir", p2)
        self.assertEqual(code, 0, out)
        self.assertIn("proxyfifi : entrée « famille » (127.0.0.1:25566)", out)
        self.assertIn("proxyfifi2 : entrée « survie2 » (127.0.0.1:25566)", out)
        self.assertIn("Aucune : ce serveur ne passe par aucun de ces proxys", out)
        self.assertIn("Choix invalide", out)          # pas de valeur par défaut
        self.assertIn("Proxy : proxyfifi2", out)
        self.assertIn("déclaré sous : survie2", out)

    def test_proxy_choice_none(self):
        p1 = self.make_proxy(name="proxyfifi", entry="famille")
        p2 = self.make_proxy(name="proxyfifi2", entry="survie2")
        code, out = self.run_with_inputs(["", "", "3", "2"], "--analyse-only",
                                         "--proxy-dir", p1, "--proxy-dir", p2)
        self.assertIn("vérification du proxy ignorée", out)
        self.assertNotIn("Proxy : proxyfifi", out)

    def test_shared_port_with_other_crafty_server(self):
        px = self.make_proxy(name="proxyfifi", entry="famille")
        famille = os.path.join(self.tmp, "famille")
        os.makedirs(famille)
        with open(os.path.join(famille, "server.properties"), "w") as f:
            f.write("server-port=25566\n")

        class FakeCrafty(object):
            def servers(self):
                return [{"server_id": "fab", "server_name": "Fabric 1.21.6", "path": self_srv},
                        {"server_id": "fam", "server_name": "Java Famille", "path": famille},
                        {"server_id": "prx", "server_name": "proxyfifi", "path": px}]
        self_srv = self.srv
        prompts = []
        out = io.StringIO()
        with mock.patch.object(mm, "http_request", self.apis), \
                mock.patch.object(mm, "download_file", self.apis.download), \
                mock.patch.object(mm, "ASSUME_YES", False), \
                mock.patch("builtins.input", lambda prompt="": prompts.append(prompt) or "1"), \
                redirect_stdout(out):
            res = mm.check_proxy(FakeCrafty(), [], [], self.srv, [], self.tmp, "fab", "Fabric 1.21.6")
        out = out.getvalue()
        # Une seule entrée, mais le port est partagé : la question est quand même posée
        self.assertIn("Le port 25566 est aussi utilisé par : Java Famille", out)
        self.assertIn("Quelle entrée correspond à « Fabric 1.21.6 » ? : ", prompts)
        self.assertEqual(res.entries, ["famille"])

    def test_disk_insufficient(self):
        usage = shutil.disk_usage(self.tmp)._replace(free=1024)
        with mock.patch.object(mm.shutil, "disk_usage", return_value=usage):
            code, out = self.run_main("--target", "1.21.3",
                                      answers=lambda q, d=True: "Espace disque" not in q)
        self.assertIn("Espace insuffisant", out)
        self.assertIn("Abandon", out)
        self.assertFalse(os.path.exists(self.srv + "_1.21.3"))

    def test_map_path(self):
        self.assertEqual(mm.map_path("/crafty/servers/abc", [("/crafty/servers", "/opt/c/servers")]),
                         "/opt/c/servers/abc")
        self.assertEqual(mm.map_path("/crafty/serversX", [("/crafty/servers", "/x")]), "/crafty/serversX")


if __name__ == "__main__":
    unittest.main()
