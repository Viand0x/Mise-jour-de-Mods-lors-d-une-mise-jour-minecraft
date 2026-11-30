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


def make_jar(path, fabric_meta=None, extra=None):
    with zipfile.ZipFile(path, "w") as z:
        if fabric_meta:
            z.writestr("fabric.mod.json", json.dumps(fabric_meta))
        for name, content in (extra or {}).items():
            z.writestr(name, content)


def sha1_of(path):
    with open(path, "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()


class FakeApis(object):
    """Simule Modrinth, Mojang et Fabric Meta."""

    def __init__(self, hashes):
        # hashes : nom logique -> sha1 du jar installé
        self.h = hashes
        self.new_content = {}  # url -> bytes
        self.beta = False

    def file(self, pid, ver, content):
        url = "https://cdn.example/%s-%s.jar" % (pid, ver)
        self.new_content[url] = content
        return {"filename": "%s-%s.jar" % (pid, ver), "url": url, "primary": True,
                "hashes": {"sha1": hashlib.sha1(content).hexdigest()}}

    def version(self, pid, ver, content, deps=(), vtype="release"):
        return {"project_id": pid, "version_number": ver, "game_versions": ["1.21.1"],
                "loaders": ["fabric"], "version_type": vtype,
                "date_published": "2026-01-01T00:00:00Z",
                "files": [self.file(pid, ver, content)],
                "dependencies": [{"project_id": d, "dependency_type": "required"} for d in deps]}

    def __call__(self, url, method="GET", payload=None, **kw):
        if url == mm.MOJANG_MANIFEST:
            return {"versions": [
                {"id": "1.21.4", "type": "release", "releaseTime": "2024-12-03"},
                {"id": "24w46a", "type": "snapshot", "releaseTime": "2024-11-13"},
                {"id": "1.21.3", "type": "release", "releaseTime": "2024-10-23"},
                {"id": "1.21.1", "type": "release", "releaseTime": "2024-08-08"},
            ]}
        if url.endswith("/version_files"):
            out = {}
            for name, pid in (("sodium", "AANobbMI"), ("lithium", "gvQqBUqZ"), ("oldmod", "OLDMOD01")):
                out[self.h[name]] = {"project_id": pid, "version_number": "1.0",
                                     "game_versions": ["1.21", "1.21.1"]}
            return out
        if "/projects?ids=" in url:
            return [{"id": "AANobbMI", "title": "Sodium", "server_side": "unsupported"},
                    {"id": "gvQqBUqZ", "title": "Lithium", "server_side": "optional"},
                    {"id": "OLDMOD01", "title": "Old Mod", "server_side": "required"},
                    {"id": "P7dR8mSH", "title": "Fabric API", "server_side": "required"}]
        if url.endswith("/version_files/update"):
            target = payload["game_versions"][0]
            out = {}
            if target in ("1.21.4", "1.21.3"):
                out[self.h["sodium"]] = self.version("AANobbMI", "0.6.5", b"sodium-new",
                                                     deps=["P7dR8mSH"])
                with open(self.lithium_path, "rb") as f:
                    lith = f.read()
                v = self.version("gvQqBUqZ", "1.0", lith)
                out[self.h["lithium"]] = v  # même fichier => déjà compatible
            if target == "1.21.3":
                out[self.h["oldmod"]] = self.version("OLDMOD01", "2.0", b"old-new")
            if target == "1.21.4" and self.beta:
                # L'API "update" renvoie une bêta alors qu'une stable existe
                out[self.h["sodium"]] = self.version("AANobbMI", "0.7.0-beta", b"sodium-beta",
                                                     deps=["P7dR8mSH"], vtype="beta")
            return out
        if "/project/AANobbMI/version" in url:
            return [self.version("AANobbMI", "0.7.0-beta", b"sodium-beta", vtype="beta"),
                    self.version("AANobbMI", "0.6.5", b"sodium-new", deps=["P7dR8mSH"])]
        if "/project/P7dR8mSH/version" in url:
            return [self.version("P7dR8mSH", "0.110.0", b"fabric-api")]
        if url.endswith("/versions/loader/1.21.4"):
            return [{"loader": {"version": "0.16.9", "stable": True}}]
        if url.endswith("/versions/installer"):
            return [{"version": "1.0.1", "stable": True}]
        raise AssertionError("URL inattendue : %s" % url)

    def download(self, url, dest, expected=None, headers=None):
        content = self.new_content.get(url, b"fabric-launcher")
        with open(dest, "wb") as f:
            f.write(content)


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
        make_jar(os.path.join(self.srv, "server.jar"), extra={"version.json": '{"id": "1.21.1"}'})
        make_jar(os.path.join(self.srv, "fabric-server-mc.1.21.1-loader.0.16.0-launcher.1.0.1.jar"))
        paths = {}
        for name in ("sodium", "lithium", "oldmod", "mystery"):
            paths[name] = os.path.join(mods, name + ".jar")
            make_jar(paths[name], {"id": name, "name": name.title(), "version": "1.0",
                                   "depends": {"minecraft": "~1.21.1"}})
        self.apis = FakeApis({k: sha1_of(p) for k, p in paths.items()})
        self.apis.lithium_path = paths["lithium"]

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_main(self, *extra):
        out = io.StringIO()
        with mock.patch.object(mm, "http_request", self.apis), \
                mock.patch.object(mm, "download_file", self.apis.download), \
                redirect_stdout(out):
            code = mm.main(["--server-dir", self.srv, "-y"] + list(extra))
        return code, out.getvalue()

    def test_detection(self):
        mods = mm.scan_mods(os.path.join(self.srv, "mods"))
        self.assertEqual(mm.detect_loader(self.srv, mods)[0], "fabric")
        self.assertEqual(mm.detect_mc_version(self.srv)[0], ("logs/latest.log", "1.21.1"))
        self.assertEqual(mods[0].meta["mc_dep"], "~1.21.1")

    def test_analyse_only(self):
        code, out = self.run_main("--target", "1.21.4", "--analyse-only")
        self.assertEqual(code, 0, out)
        self.assertIn("1 à mettre à jour, 1 déjà compatibles, 1 sans version", out)
        self.assertIn("CLIENT UNIQUEMENT", out)
        self.assertIn("Fabric API", out)
        self.assertFalse(os.path.exists(self.srv + "_1.21.4"))

    def test_survey_default_choice(self):
        # Sans --target : sondage, la plus récente parmi les mieux supportées = 1.21.3 (3/3)
        code, out = self.run_main("--analyse-only")
        self.assertIn("3/3 mods Modrinth compatibles", out)
        self.assertIn("Migration envisagée : fabric 1.21.1 -> 1.21.3", out)
        self.assertNotIn("24w46a", out)

    def test_full_migration_local(self):
        # --yes répond "non" à "Continuer malgré tout ?" (défaut prudent)
        code, out = self.run_main("--target", "1.21.4")
        self.assertIn("Abandon", out)
        self.assertFalse(os.path.exists(self.srv + "_1.21.4"))

        # On force la poursuite
        with mock.patch.object(mm, "ask_yes_no", lambda q, d=True: True):
            code, out = self.run_main("--target", "1.21.4")
        self.assertEqual(code, 0, out)
        new = self.srv + "_1.21.4"
        mods = sorted(os.listdir(os.path.join(new, "mods")))
        self.assertEqual(mods, ["AANobbMI-0.6.5.jar", "P7dR8mSH-0.110.0.jar", "lithium.jar"])
        retired = [d for d in os.listdir(new) if d.startswith("mods_retires_1.21.1_")]
        self.assertEqual(len(retired), 1)
        self.assertEqual(sorted(os.listdir(os.path.join(new, retired[0]))),
                         ["mystery.jar", "oldmod.jar", "server.jar", "sodium.jar"])
        self.assertTrue(os.path.exists(os.path.join(
            new, "fabric-server-mc.1.21.4-loader.0.16.9-launcher.1.0.1.jar")))
        self.assertTrue(any(f.startswith("rapport_migration_") for f in os.listdir(new)))
        # Le serveur d'origine est intact
        self.assertEqual(len(os.listdir(os.path.join(self.srv, "mods"))), 4)
        self.assertTrue(os.path.exists(os.path.join(self.srv, "server.jar")))

    def test_prefers_stable(self):
        self.apis.beta = True
        code, out = self.run_main("--target", "1.21.4", "--analyse-only")
        self.assertIn("0.6.5", out)
        self.assertNotIn("BETA", out)
        code, out = self.run_main("--target", "1.21.4", "--analyse-only", "--allow-unstable")
        self.assertIn("0.7.0-beta", out)
        self.assertIn("version BETA : pas de version stable", out)

    def test_map_path(self):
        self.assertEqual(mm.map_path("/crafty/servers/abc", [("/crafty/servers", "/opt/c/servers")]),
                         "/opt/c/servers/abc")
        self.assertEqual(mm.map_path("/crafty/serversX", [("/crafty/servers", "/x")]), "/crafty/serversX")


if __name__ == "__main__":
    unittest.main()
