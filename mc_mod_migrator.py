#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mc_mod_migrator.py - Migration des mods d'un serveur Minecraft vers une nouvelle version.

Étapes :
  1. Lit le serveur existant (via l'API de Crafty Controller ou un dossier local).
  2. Détecte le loader (Fabric / Quilt / Forge / NeoForge) et la version Minecraft actuelle.
  3. Liste les versions Minecraft disponibles plus récentes (manifeste Mojang) et indique,
     pour chacune, combien de mods ont déjà une version compatible.
  4. Analyse chaque mod du dossier mods/ (identification par empreinte SHA-1 sur Modrinth,
     puis par empreinte CurseForge si une clé API est fournie).
  5. Propose de cloner le serveur (action "clone_server" de Crafty, ou copie locale),
     puis télécharge les bonnes versions des mods dans le dossier mods/ du clone.

Uniquement la bibliothèque standard Python (3.8+). Aucun `pip install` nécessaire.
"""

import argparse
import atexit
import getpass
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections import Counter
from datetime import datetime

__version__ = "1.0.0"

USER_AGENT = "mc-mod-migrator/%s (python-urllib)" % __version__
MODRINTH_API = "https://api.modrinth.com/v2"
CURSEFORGE_API = "https://api.curseforge.com/v1"
MOJANG_MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
FABRIC_META = "https://meta.fabricmc.net/v2"
PAPER_FILL_VELOCITY = "https://fill.papermc.io/v3/projects/velocity"
PAPER_V2_VELOCITY = "https://api.papermc.io/v2/projects/velocity"
# Mods qui servent à recevoir les joueurs transférés par un proxy (Velocity)
PROXY_MOD_IDS = {"fabricproxy-lite", "fabricproxy", "proxy-compatible-forge", "pcf",
                 "neovelocity", "neoforwarding"}
CF_MINECRAFT_GAME_ID = 432
CF_LOADER_IDS = {"forge": 1, "fabric": 4, "quilt": 5, "neoforge": 6}
CF_LOADER_NAMES = {"forge": "Forge", "fabric": "Fabric", "quilt": "Quilt", "neoforge": "NeoForge"}
KNOWN_LOADERS = ("fabric", "quilt", "forge", "neoforge")

# Loaders acceptés côté Modrinth pour un loader de serveur donné
# (Quilt sait charger les mods Fabric).
MODRINTH_LOADERS = {
    "fabric": ["fabric"],
    "quilt": ["quilt", "fabric"],
    "forge": ["forge"],
    "neoforge": ["neoforge"],
}

ASSUME_YES = False  # positionné par --yes
STALE_MONTHS = 6    # au-delà, un projet sans mise à jour est considéré comme ancien (--stale-months)


# --------------------------------------------------------------------------- #
#  Affichage / saisie
# --------------------------------------------------------------------------- #

def say(msg=""):
    print(msg, flush=True)


def title(msg):
    say()
    say("=" * 78)
    say("  " + msg)
    say("=" * 78)


def warn(msg):
    say("[!] " + msg)


def die(msg, code=1):
    say("[ERREUR] " + msg)
    sys.exit(code)


def ask(question, default=None):
    suffix = " [Entrée = %s]" % default if default not in (None, "") else ""
    if ASSUME_YES:
        say("%s%s : %s" % (question, suffix, default if default is not None else ""))
        return default
    try:
        rep = input("%s%s : " % (question, suffix)).strip()
    except EOFError:
        rep = ""
    return rep if rep else default


def ask_yes_no(question, default=True):
    d = "O/n" if default else "o/N"
    if ASSUME_YES:
        say("%s (%s) : %s" % (question, d, "o" if default else "n"))
        return default
    while True:
        try:
            rep = input("%s (%s) : " % (question, d)).strip().lower()
        except EOFError:
            rep = ""
        if not rep:
            return default
        if rep in ("o", "oui", "y", "yes"):
            return True
        if rep in ("n", "non", "no"):
            return False


def choose(question, options, default_index=None):
    """options : liste de libellés. Renvoie l'index choisi.

    Sans default_index, la saisie d'un numéro est obligatoire.
    """
    for i, label in enumerate(options, 1):
        say("  %2d) %s" % (i, label))
    if ASSUME_YES and default_index is None:
        die("'%s' : choix obligatoire, impossible à deviner avec --yes "
            "(utilise l'option correspondante, ex. --crafty-server)." % question)
    while True:
        rep = ask(question, str(default_index + 1) if default_index is not None else None)
        if rep and rep.isdigit() and 1 <= int(rep) <= len(options):
            return int(rep) - 1
        if ASSUME_YES:
            return default_index
        warn("Choix invalide : entre un numéro entre 1 et %d." % len(options))


def short(text, width):
    text = str(text or "")
    return text if len(text) <= width else text[: width - 1] + "…"


# --------------------------------------------------------------------------- #
#  HTTP
# --------------------------------------------------------------------------- #

class HttpError(Exception):
    def __init__(self, status, body, url):
        super().__init__("HTTP %s sur %s : %s" % (status, url, body[:300]))
        self.status = status
        self.body = body
        self.url = url


def http_request(url, method="GET", payload=None, headers=None, ssl_ctx=None,
                 timeout=60, retries=4):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    last_exc = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                body = resp.read()
                if not body:
                    return None
                return json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if (e.code == 429 or e.code >= 500) and attempt < retries - 1:
                wait = 2 ** attempt
                if e.code == 429:
                    try:
                        wait = max(wait, int(e.headers.get("X-Ratelimit-Reset", "5")))
                    except ValueError:
                        wait = max(wait, 5)
                time.sleep(wait)
                continue
            raise HttpError(e.code, body, url) from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            last_exc = e
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
                continue
    raise last_exc


def download_file(url, dest, expected_hashes=None, headers=None):
    """Télécharge `url` vers `dest` en vérifiant les empreintes {algo: hex}."""
    hdrs = {"User-Agent": USER_AGENT}
    if headers:
        hdrs.update(headers)
    expected_hashes = {k: v.lower() for k, v in (expected_hashes or {}).items()
                       if k in ("sha1", "sha256", "sha512", "md5") and v}
    hashers = {algo: hashlib.new(algo) for algo in expected_hashes}
    tmp = dest + ".part"
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    for h in hashers.values():
                        h.update(chunk)
            break
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError):
            hashers = {algo: hashlib.new(algo) for algo in expected_hashes}
            if attempt == 2:
                if os.path.exists(tmp):
                    os.remove(tmp)
                raise
            time.sleep(2 ** attempt)
    for algo, h in hashers.items():
        if h.hexdigest() != expected_hashes[algo]:
            os.remove(tmp)
            raise ValueError("Empreinte %s invalide pour %s" % (algo, os.path.basename(dest)))
    os.replace(tmp, dest)


# --------------------------------------------------------------------------- #
#  Empreintes
# --------------------------------------------------------------------------- #

def murmur2_curseforge(data):
    """Empreinte CurseForge : MurmurHash2 (seed 1) des octets sans espaces/tab/CR/LF."""
    data = bytes(b for b in data if b not in (9, 10, 13, 32))
    m = 0x5BD1E995
    length = len(data)
    h = (1 ^ length) & 0xFFFFFFFF
    i = 0
    while length >= 4:
        k = data[i] | (data[i + 1] << 8) | (data[i + 2] << 16) | (data[i + 3] << 24)
        k = (k * m) & 0xFFFFFFFF
        k ^= k >> 24
        k = (k * m) & 0xFFFFFFFF
        h = (h * m) & 0xFFFFFFFF
        h ^= k
        i += 4
        length -= 4
    if length == 3:
        h ^= data[i + 2] << 16
    if length >= 2:
        h ^= data[i + 1] << 8
    if length >= 1:
        h ^= data[i]
        h = (h * m) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * m) & 0xFFFFFFFF
    h ^= h >> 15
    return h


# --------------------------------------------------------------------------- #
#  Lecture des jars de mods
# --------------------------------------------------------------------------- #

class Mod(object):
    def __init__(self, path):
        self.path = path
        self.filename = os.path.basename(path)
        with open(path, "rb") as f:
            raw = f.read()
        self.sha1 = hashlib.sha1(raw).hexdigest()
        self.sha512 = hashlib.sha512(raw).hexdigest()
        self.cf_fingerprint = None
        self._raw_len = len(raw)
        self.meta = read_jar_metadata(path)
        # Identification
        self.source = None            # "modrinth" | "curseforge" | None
        self.project_id = None
        self.project_name = None
        self.current_version = None
        self.current_game_versions = []
        self.server_side = None        # Modrinth : required/optional/unsupported
        self.web_url = None            # page CurseForge du projet
        # Résultat pour la version cible
        self.status = None             # "update" | "same" | "incompatible" | "unknown"
        self.declined = False          # bêta refusée par l'utilisateur
        self.project_updated = None    # date de dernière mise à jour du projet (Modrinth)
        self.replacement = None        # projet Modrinth de remplacement choisi par l'utilisateur
        self.new = None                # dict décrivant le fichier à télécharger

    def compute_cf_fingerprint(self):
        if self.cf_fingerprint is None:
            with open(self.path, "rb") as f:
                self.cf_fingerprint = murmur2_curseforge(f.read())
        return self.cf_fingerprint

    @property
    def display_name(self):
        return self.project_name or self.meta.get("name") or self.meta.get("id") or self.filename

    @property
    def display_version(self):
        return self.current_version or self.meta.get("version") or "?"


def _toml_value(text, key):
    m = re.search(r'^\s*%s\s*=\s*"([^"]*)"' % re.escape(key), text, re.M)
    return m.group(1) if m else None


def read_jar_metadata(path):
    meta = {"loaders": set(), "id": None, "name": None, "version": None,
            "mc_dep": None, "environment": None, "bad": False}
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        meta["bad"] = True
        return meta
    with z:
        names = set(z.namelist())

        def read(name):
            try:
                return z.read(name).decode("utf-8", "replace")
            except KeyError:
                return None

        if "fabric.mod.json" in names:
            meta["loaders"].add("fabric")
            try:
                j = json.loads(read("fabric.mod.json"), strict=False)
                meta["id"] = j.get("id")
                meta["name"] = j.get("name")
                meta["version"] = j.get("version")
                meta["environment"] = j.get("environment")
                dep = (j.get("depends") or {}).get("minecraft")
                meta["mc_dep"] = dep if isinstance(dep, str) else (", ".join(dep) if dep else None)
            except (ValueError, AttributeError):
                pass
        if "velocity-plugin.json" in names:
            meta["loaders"].add("velocity")
            try:
                j = json.loads(read("velocity-plugin.json"), strict=False)
                meta["id"] = meta["id"] or j.get("id")
                meta["name"] = meta["name"] or j.get("name")
                meta["version"] = meta["version"] or j.get("version")
            except (ValueError, AttributeError):
                pass
        if "quilt.mod.json" in names:
            meta["loaders"].add("quilt")
            try:
                j = json.loads(read("quilt.mod.json"), strict=False).get("quilt_loader", {})
                meta["id"] = meta["id"] or j.get("id")
                meta["version"] = meta["version"] or j.get("version")
                meta["name"] = meta["name"] or (j.get("metadata") or {}).get("name")
            except (ValueError, AttributeError):
                pass
        toml_name = None
        if "META-INF/neoforge.mods.toml" in names:
            meta["loaders"].add("neoforge")
            toml_name = "META-INF/neoforge.mods.toml"
        if "META-INF/mods.toml" in names:
            text = read("META-INF/mods.toml") or ""
            meta["loaders"].add("neoforge" if 'modId="neoforge"' in text.replace(" ", "") else "forge")
            toml_name = toml_name or "META-INF/mods.toml"
        if toml_name:
            text = read(toml_name) or ""
            body = text.split("[[mods]]", 1)[-1]
            meta["id"] = meta["id"] or _toml_value(body, "modId")
            meta["name"] = meta["name"] or _toml_value(body, "displayName")
            version = _toml_value(body, "version")
            if version and "${" in version:
                mf = read("META-INF/MANIFEST.MF") or ""
                mm = re.search(r"^Implementation-Version:\s*(\S+)", mf, re.M)
                version = mm.group(1) if mm else None
            meta["version"] = meta["version"] or version
    return meta


def scan_mods(mods_dir):
    mods = []
    if not os.path.isdir(mods_dir):
        die("Dossier de mods introuvable : %s" % mods_dir)
    for name in sorted(os.listdir(mods_dir), key=str.lower):
        p = os.path.join(mods_dir, name)
        if os.path.isfile(p) and name.lower().endswith(".jar"):
            mods.append(Mod(p))
    return mods


# --------------------------------------------------------------------------- #
#  Détection du loader et de la version actuelle
# --------------------------------------------------------------------------- #

def detect_loader(server_dir, mods):
    entries = [e.lower() for e in os.listdir(server_dir)]
    if os.path.isdir(os.path.join(server_dir, ".quilt")) or any(e.startswith("quilt-server") for e in entries):
        return "quilt", "fichiers Quilt à la racine du serveur"
    if ("fabric-server-launcher.properties" in entries
            or os.path.isdir(os.path.join(server_dir, ".fabric"))
            or any(e.startswith("fabric-server") for e in entries)):
        return "fabric", "fichiers Fabric à la racine du serveur"
    if os.path.isdir(os.path.join(server_dir, "libraries", "net", "neoforged")):
        return "neoforge", "libraries/net/neoforged"
    if os.path.isdir(os.path.join(server_dir, "libraries", "net", "minecraftforge", "forge")):
        return "forge", "libraries/net/minecraftforge"
    votes = Counter(l for m in mods for l in m.meta["loaders"])
    if votes:
        loader, n = votes.most_common(1)[0]
        return loader, "métadonnées de %d mod(s)" % n
    return None, "aucun indice"


VERSION_RE = r"(\d+\.\d+(?:\.\d+)?(?:-(?:pre|rc)\d+)?|\d\dw\d\d[a-z])"


def detect_mc_version(server_dir):
    """Renvoie une liste ordonnée de (source, version) candidates."""
    found = []

    def add(src, ver):
        if ver and all(v != ver for _, v in found):
            found.append((src, ver))

    log = os.path.join(server_dir, "logs", "latest.log")
    if os.path.isfile(log):
        try:
            with open(log, "r", encoding="utf-8", errors="replace") as f:
                head = f.read(200000)
            m = re.search(r"Starting minecraft server version " + VERSION_RE, head)
            if m:
                add("logs/latest.log", m.group(1))
        except OSError:
            pass

    vh = os.path.join(server_dir, "version_history.json")
    if os.path.isfile(vh):
        try:
            with open(vh, encoding="utf-8") as f:
                m = re.search(r"MC: " + VERSION_RE, f.read())
            if m:
                add("version_history.json", m.group(1))
        except OSError:
            pass

    libs = os.path.join(server_dir, "libraries", "net", "minecraft", "server")
    if os.path.isdir(libs):
        vers = [d.split("-")[0] for d in os.listdir(libs)]
        for v in sorted(vers, reverse=True):
            if re.fullmatch(VERSION_RE, v):
                add("libraries/net/minecraft/server", v)

    for e in sorted(os.listdir(server_dir)):
        low = e.lower()
        if not low.endswith(".jar"):
            continue
        for pat in (r"mc\.?" + VERSION_RE, r"^(?:forge|minecraft_server)[-.]" + VERSION_RE,
                    r"^(?:paper|purpur|spigot)-" + VERSION_RE):
            m = re.search(pat, low)
            if m:
                add("nom du jar %s" % e, m.group(1))
                break
        try:
            with zipfile.ZipFile(os.path.join(server_dir, e)) as z:
                if "version.json" in z.namelist():
                    j = json.loads(z.read("version.json").decode("utf-8", "replace"))
                    add("version.json dans %s" % e, j.get("id") or j.get("name"))
        except (zipfile.BadZipFile, OSError, ValueError):
            pass
    return found


# --------------------------------------------------------------------------- #
#  Versions de Minecraft disponibles
# --------------------------------------------------------------------------- #

def fetch_mc_versions(include_snapshots=False):
    """Liste des versions (plus récente en premier) : [{'id', 'type', 'releaseTime'}]."""
    try:
        data = http_request(MOJANG_MANIFEST)
        versions = data["versions"]
    except Exception as e:  # repli sur Modrinth
        warn("Manifeste Mojang indisponible (%s), repli sur Modrinth." % e)
        data = http_request(MODRINTH_API + "/tag/game_version")
        versions = [{"id": v["version"], "type": v["version_type"], "releaseTime": v["date"]}
                    for v in data]
        versions.sort(key=lambda v: v["releaseTime"], reverse=True)
    if not include_snapshots:
        versions = [v for v in versions if v["type"] == "release"]
    return versions


# --------------------------------------------------------------------------- #
#  Modrinth
# --------------------------------------------------------------------------- #

def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def modrinth_identify(mods):
    if not mods:
        return
    found = {}
    for chunk in _chunks([m.sha1 for m in mods], 200):
        found.update(http_request(MODRINTH_API + "/version_files", "POST",
                                  {"hashes": chunk, "algorithm": "sha1"}) or {})
    project_ids = set()
    for m in mods:
        v = found.get(m.sha1)
        if v:
            m.source = "modrinth"
            m.project_id = v["project_id"]
            m.current_version = v.get("version_number")
            m.current_game_versions = v.get("game_versions") or []
            project_ids.add(m.project_id)
    projects = modrinth_projects(project_ids)
    for m in mods:
        p = projects.get(m.project_id)
        if p:
            m.project_name = p.get("title")
            m.server_side = p.get("server_side")
            m.project_updated = p.get("updated")


def modrinth_projects(ids):
    out = {}
    ids = sorted(ids)
    for chunk in _chunks(ids, 80):
        url = MODRINTH_API + "/projects?ids=" + urllib.parse.quote(json.dumps(chunk))
        for p in http_request(url) or []:
            out[p["id"]] = p
    return out


class ModrinthVersions(object):
    """Toutes les versions de chaque projet Modrinth pour le loader du serveur (mis en cache).

    Une requête par projet suffit ensuite pour sonder n'importe quelle version de Minecraft.
    """

    def __init__(self, loaders):
        self.loaders = loaders
        self.cache = {}

    def all(self, project_id):
        if project_id not in self.cache:
            url = "%s/project/%s/version?loaders=%s&include_changelog=false" % (
                MODRINTH_API, project_id, urllib.parse.quote(json.dumps(self.loaders)))
            self.cache[project_id] = http_request(url) or []
        return self.cache[project_id]

    def for_target(self, project_id, target):
        """Renvoie (dernière version stable, dernière version tous types) pour `target`."""
        vs = [v for v in self.all(project_id) if target in (v.get("game_versions") or [])]
        vs.sort(key=lambda v: -_ts(v.get("date_published")))
        stable = next((v for v in vs if v.get("version_type") == "release"), None)
        return stable, (vs[0] if vs else None)


def _modrinth_file(version):
    files = version.get("files") or []
    if not files:
        return None
    f = next((x for x in files if x.get("primary")), files[0])
    return {
        "source": "modrinth",
        "project_id": version["project_id"],
        "version_number": version.get("version_number"),
        "version_type": version.get("version_type") or "release",
        "filename": f["filename"],
        "url": f["url"],
        "hashes": {k: v for k, v in (f.get("hashes") or {}).items() if k in ("sha1", "sha512")},
        "dependencies": version.get("dependencies") or [],
    }


def _ts(iso):
    for fmt, n in (("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(iso[:n], fmt).timestamp()
        except (TypeError, ValueError):
            continue
    return 0


# --------------------------------------------------------------------------- #
#  CurseForge (optionnel, clé API nécessaire)
# --------------------------------------------------------------------------- #

def cf_headers(key):
    return {"x-api-key": key}


def curseforge_identify(mods, key):
    if not mods or not key:
        return
    fps = {m.compute_cf_fingerprint(): m for m in mods}
    res = http_request("%s/fingerprints/%d" % (CURSEFORGE_API, CF_MINECRAFT_GAME_ID), "POST",
                       {"fingerprints": list(fps)}, headers=cf_headers(key))
    matches = (res or {}).get("data", {}).get("exactMatches", []) or []
    mod_ids = set()
    for match in matches:
        f = match.get("file") or {}
        m = fps.get(f.get("fileFingerprint"))
        if m:
            m.source = "curseforge"
            m.project_id = match.get("id") or f.get("modId")
            m.current_version = f.get("displayName")
            m.current_game_versions = f.get("gameVersions") or []
            mod_ids.add(m.project_id)
    if mod_ids:
        res = http_request(CURSEFORGE_API + "/mods", "POST", {"modIds": sorted(mod_ids)},
                           headers=cf_headers(key))
        infos = {p["id"]: p for p in (res or {}).get("data", [])}
        for m in mods:
            if m.source == "curseforge":
                p = infos.get(m.project_id) or {}
                m.project_name = p.get("name")
                m.web_url = (p.get("links") or {}).get("websiteUrl")


def curseforge_latest_for(mod_id, loader, target, key, web_url=None):
    url = "%s/mods/%s/files?gameVersion=%s&modLoaderType=%d&pageSize=50" % (
        CURSEFORGE_API, mod_id, urllib.parse.quote(target), CF_LOADER_IDS.get(loader, 0))
    files = (http_request(url, headers=cf_headers(key)) or {}).get("data", []) or []
    loader_tag = CF_LOADER_NAMES.get(loader, "").lower()
    ok = []
    for f in files:
        gv = [g.lower() for g in f.get("gameVersions") or []]
        if target.lower() not in gv:
            continue
        tags = [g for g in gv if g in [n.lower() for n in CF_LOADER_NAMES.values()]]
        if tags and loader_tag not in tags and not (loader == "quilt" and "fabric" in tags):
            continue
        if f.get("isAvailable") is False:
            continue
        ok.append(f)
    if not ok:
        return None
    ok.sort(key=lambda f: (f.get("releaseType", 3), -_ts(f.get("fileDate"))))
    f = ok[0]
    hashes = {}
    for h in f.get("hashes") or []:
        if h.get("algo") == 1:
            hashes["sha1"] = h.get("value")
        elif h.get("algo") == 2:
            hashes["md5"] = h.get("value")
    return {
        "source": "curseforge",
        "project_id": mod_id,
        "version_number": f.get("displayName"),
        "version_type": {1: "release", 2: "beta", 3: "alpha"}.get(f.get("releaseType"), "release"),
        "filename": f.get("fileName"),
        "url": f.get("downloadUrl"),   # None si l'auteur interdit la distribution via l'API
        "hashes": hashes,
        "dependencies": [],
        "page": "%s/files/%s" % (web_url, f.get("id")) if web_url else "CurseForge, projet %s" % mod_id,
    }


# --------------------------------------------------------------------------- #
#  Projets anciens et remplaçants
# --------------------------------------------------------------------------- #

def mc_major(version):
    """Version « majeure » de Minecraft : 1.21.3 -> (1, 21) ; 26.1 -> (26,)."""
    k = [int(x) for x in re.findall(r"\d+", version)]
    return tuple(k[:2]) if k and k[0] == 1 else tuple(k[:1])


def staleness(item, declared_max, releases):
    """Raisons de considérer un projet comme ancien (liste vide si ce n'est pas le cas).
    releases : versions officielles de Minecraft, la plus récente en premier."""
    reasons = []
    if item.project_updated:
        months = (time.time() - _ts(item.project_updated)) / (30.44 * 86400)
        if months >= STALE_MONTHS:
            reasons.append("pas de mise à jour depuis %d mois (%s)" % (months, item.project_updated[:10]))
    if declared_max and releases:
        newer = {mc_major(r) for r in releases
                 if RELEASE_RE.match(r) and _version_key(r) > _version_key(declared_max)}
        behind = len(newer - {mc_major(declared_max)})
        if behind >= 2:
            reasons.append("déclaré jusqu'à Minecraft %s seulement, %d versions majeures de retard"
                           % (declared_max, behind))
    return reasons


def parse_modrinth_ref(text):
    """Lien Modrinth (ou identifiant / slug) -> slug ; None si ce n'est pas un lien Modrinth."""
    text = (text or "").strip()
    m = re.match(r"^(?:https?://)?(?:www\.)?modrinth\.com/(?:mod|plugin|datapack|project|modpack|"
                 r"resourcepack|shader)/([^/?#]+)", text, re.I)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_.-]+", text):
        return text
    return None


def ask_replacement(name, reasons):
    """Demande s'il existe un remplaçant (fork…) et son lien Modrinth. Renvoie le projet ou None."""
    warn("%s semble ancien : %s." % (name, " ; ".join(reasons)))
    if not ask_yes_no("Existe-t-il un remplaçant pour %s (fork, nouveau projet) ?" % name, False):
        return None
    while True:
        ref = ask("Lien Modrinth du remplaçant (ex. https://modrinth.com/plugin/xxx), vide pour annuler")
        if not ref:
            return None
        slug = parse_modrinth_ref(ref)
        if not slug:
            warn("Seuls les liens Modrinth sont gérés automatiquement (compatibilité et empreinte "
                 "vérifiables). Pour un autre site, installe-le à la main après la migration.")
            continue
        try:
            proj = http_request("%s/project/%s" % (MODRINTH_API, urllib.parse.quote(slug)))
        except HttpError as e:
            if e.status == 404:
                warn("Projet « %s » introuvable sur Modrinth." % slug)
                continue
            raise
        if ask_yes_no("Remplacer %s par « %s » (https://modrinth.com/project/%s) ?"
                      % (name, proj.get("title"), proj.get("slug") or proj.get("id")), True):
            return proj


def _declared_max_of(versions):
    declared = {g for v in versions for g in (v.get("game_versions") or [])}
    return _max_release(declared), not declared


def propose_mod_replacements(mods, mrv, target, releases, allow_unstable=False):
    """Mods sans version pour `target` et anciens : proposition d'un remplaçant. Renvoie le nombre remplacé."""
    n = 0
    for m in mods:
        if m.status != "incompatible" or m.source != "modrinth" or m.declined:
            continue
        try:
            dmax, _agn = _declared_max_of(mrv.all(m.project_id))
        except Exception:
            dmax = _max_release(m.current_game_versions)
        reasons = staleness(m, dmax, releases)
        if not reasons:
            continue
        proj = ask_replacement(m.display_name, reasons)
        if not proj:
            continue
        try:
            stable, latest = mrv.for_target(proj["id"], target)
        except Exception as e:
            warn("« %s » : versions indisponibles (%s)" % (proj.get("title"), e))
            continue
        v = latest if allow_unstable else (stable or latest)
        if not v:
            warn("« %s » n'a pas non plus de version pour %s (loader du serveur) : %s reste retiré."
                 % (proj.get("title"), target, m.display_name))
            continue
        m.replacement, m.new, m.status = proj, _modrinth_file(v), "replace"
        n += 1
    return n


# --------------------------------------------------------------------------- #
#  Analyse de compatibilité
# --------------------------------------------------------------------------- #

def survey_versions(mods, mrv, candidates):
    """Pour chaque version candidate, les mods (Modrinth) classés en :
    'stable' (noms), 'unstable' ((nom, type) : seulement bêta/alpha), 'absent' (noms)."""
    mr = [m for m in mods if m.source == "modrinth"]
    result = {v: {"stable": [], "unstable": [], "absent": []} for v in candidates}
    for m in mr:
        try:
            for v in candidates:
                stable, latest = mrv.for_target(m.project_id, v)
                if stable:
                    result[v]["stable"].append(m.display_name)
                elif latest:
                    result[v]["unstable"].append((m.display_name, latest.get("version_type", "beta")))
                else:
                    result[v]["absent"].append(m.display_name)
        except Exception as e:
            warn("Versions de %s indisponibles : %s" % (m.display_name, e))
    return result, len(mr)


def is_unstable(new):
    return bool(new) and new.get("version_type", "release") != "release"


def analyse_target(mods, loader, target, mrv, cf_key=None, allow_unstable=False):
    """Choisit pour chaque mod la version à installer.

    Par défaut : la dernière version stable ; à défaut, la dernière bêta/alpha (signalée,
    l'utilisateur décidera ensuite). Avec allow_unstable : la plus récente, quel que soit son type.
    """
    for m in mods:
        m.status, m.new = None, None
        if m.source == "modrinth":
            try:
                stable, latest = mrv.for_target(m.project_id, target)
            except Exception as e:
                warn("%s : versions indisponibles (%s)" % (m.display_name, e))
                stable, latest = None, None
            v = latest if allow_unstable else (stable or latest)
            m.new = _modrinth_file(v) if v else None
        elif m.source == "curseforge":
            try:
                m.new = curseforge_latest_for(m.project_id, loader, target, cf_key, m.web_url)
            except Exception as e:
                warn("CurseForge %s : %s" % (m.display_name, e))
                m.new = None
        else:
            m.status = "unknown"
            continue
        if not m.new:
            m.status = "incompatible"
        elif m.new["hashes"].get("sha1") and m.new["hashes"]["sha1"] == m.sha1:
            m.status = "same"
        else:
            m.status = "update"
    return resolve_dependencies(mods, mrv, target)


def resolve_dependencies(mods, mrv, target):
    """Dépendances obligatoires (Modrinth) absentes du dossier mods : à ajouter."""
    known = {m.project_id for m in mods if m.source == "modrinth"}
    extra = []
    queue = [m.new for m in mods if m.new and m.new["source"] == "modrinth"]
    seen = set(known)
    while queue:
        nxt = []
        for new in queue:
            for dep in new.get("dependencies") or []:
                pid = dep.get("project_id")
                if dep.get("dependency_type") != "required" or not pid or pid in seen:
                    continue
                seen.add(pid)
                try:
                    stable, latest = mrv.for_target(pid, target)
                    v = stable or latest
                except Exception as e:
                    warn("Dépendance %s : %s" % (pid, e))
                    v = None
                entry = {"project_id": pid, "new": _modrinth_file(v) if v else None,
                         "name": pid}
                extra.append(entry)
                if entry["new"]:
                    nxt.append(entry["new"])
        queue = nxt
    if extra:
        projects = modrinth_projects({e["project_id"] for e in extra})
        for e in extra:
            e["name"] = (projects.get(e["project_id"]) or {}).get("title", e["project_id"])
    return extra


def confirm_unstable(mods, target):
    """Demande, mod par mod, s'il faut prendre une bêta/alpha faute de version stable."""
    unstable = [m for m in mods if m.status in ("update", "replace") and is_unstable(m.new)]
    if not unstable:
        return
    say()
    say("%d mod(s) n'existent qu'en bêta/alpha pour %s. Si tu refuses la bêta, le mod sera "
        "retiré du clone (mis de côté, pas supprimé)." % (len(unstable), target))
    for m in unstable:
        if not ask_yes_no("  %s : prendre la %s %s ?" % (
                m.display_name, m.new["version_type"], m.new["version_number"]), True):
            m.status, m.new = "incompatible", None
            m.declined = True


STATUS_LABEL = {
    "update": "[MAJ]",
    "same": "[ = ]",
    "incompatible": "[ X ]",
    "unknown": "[ ? ]",
    "replace": "[REM]",
}


def print_plan(mods, extra, target):
    say("%-6s %-32s %-20s %-20s %s" % ("", "Mod", "Version actuelle", "Pour " + target, "Source"))
    say("-" * 92)
    for m in mods:
        if m.status in ("update", "same", "replace"):
            newv = m.new["version_number"] if m.status != "same" else "(déjà OK)"
            if m.new and m.new["source"] == "curseforge" and not m.new.get("url"):
                newv += " *manuel*"
        elif m.status == "incompatible":
            newv = "bêta refusée" if m.declined else "aucune version"
        else:
            newv = "non identifié"
        src = {"modrinth": "Modrinth", "curseforge": "CurseForge"}.get(m.source, "-")
        say("%-6s %-32s %-20s %-20s %s" % (STATUS_LABEL[m.status], short(m.display_name, 32),
                                           short(m.display_version, 20), short(newv, 20), src))
        if m.server_side == "unsupported":
            say("       ^ mod marqué CLIENT UNIQUEMENT sur Modrinth : inutile côté serveur ?")
        if m.status == "replace":
            say("       ^ remplacé par « %s »" % m.replacement.get("title"))
        if m.status in ("update", "replace") and is_unstable(m.new):
            say("       ^ n'existe qu'en %s pour %s (pas de version stable)" % (m.new["version_type"].upper(), target))
    for e in extra:
        newv = e["new"]["version_number"] if e["new"] else "aucune version"
        say("%-6s %-32s %-20s %-20s %s" % ("[DEP]" if e["new"] else "[ X ]",
                                           short(e["name"], 32), "(absent)", short(newv, 20),
                                           "Modrinth (dépendance requise)"))
        if is_unstable(e["new"]):
            say("       ^ n'existe qu'en %s pour %s (pas de version stable)" % (e["new"]["version_type"].upper(), target))
    c = Counter(m.status for m in mods)
    n_unstable = len([m for m in mods if m.status == "update" and is_unstable(m.new)])
    say("-" * 92)
    say("Bilan : %d à mettre à jour (dont %d en bêta/alpha), %d remplacé(s), %d déjà compatibles, "
        "%d sans version pour %s, %d non identifiés, %d dépendance(s) à ajouter."
        % (c["update"], n_unstable, c["replace"], c["same"], c["incompatible"], target, c["unknown"],
           len([e for e in extra if e["new"]])))


# --------------------------------------------------------------------------- #
#  Espace disque
# --------------------------------------------------------------------------- #

def dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def human(n):
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if n < 1024 or unit == "To":
            return ("%.1f %s" % (n, unit)).replace(".0 ", " ")
        n /= 1024.0


def check_disk(src_dir, dest_parent):
    """Vérifie qu'il y a la place pour une copie complète du serveur (+ marge). Renvoie True/False."""
    size = dir_size(src_dir)
    free = shutil.disk_usage(dest_parent).free
    need = int(size * 1.2) + 500 * 1024 ** 2   # +20 % (conversion du monde) +500 Mo (jars, logs)
    say("Taille du serveur  : %s" % human(size))
    say("Espace libre       : %s (sur %s)" % (human(free), dest_parent))
    say("Nécessaire estimé  : %s (copie + 20 %% + 500 Mo de marge)" % human(need))
    if free >= need:
        say("[OK] Espace suffisant.")
        return True
    warn("Espace insuffisant pour cloner ce serveur sans risque.")
    return False


# --------------------------------------------------------------------------- #
#  Proxy Velocity
# --------------------------------------------------------------------------- #

class Proxy(object):
    def __init__(self, name, path, crafty_id=None):
        self.name = name
        self.dir = path
        self.crafty_id = crafty_id
        self.version = None        # ex. 3.4.0-SNAPSHOT
        self.build = None          # ex. 521
        self.jar = None            # nom du jar en place
        self.servers = {}          # entrées [servers] de velocity.toml : nom -> "hôte:port"
        self.entries = []          # entrées qui pointent vers le serveur migré
        self.plugins = []
        self.current_time = None
        self.supported_installed = None  # versions MC acceptées par le jar en place (set) ou None
        self.candidates = []             # builds plus récents évalués (dicts, avec "supported" et "local")
        self.api_ok = False              # l'API PaperMC a répondu
        self.plugin_mrv = None
        self.jar_sha256 = None
        self.latest = None         # build choisi pour la mise à jour (un des candidats)
        self.update_available = False


def server_port(server_dir):
    try:
        with open(os.path.join(server_dir, "server.properties"), encoding="utf-8", errors="replace") as f:
            m = re.search(r"^server-port\s*=\s*(\d+)", f.read(), re.M)
            if m:
                return int(m.group(1))
    except OSError:
        pass
    return 25565


def parse_velocity_servers(text):
    servers, in_section = {}, False
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line.startswith("["):
            in_section = line == "[servers]"
            continue
        if in_section:
            m = re.match(r'^"?([^"=\s]+)"?\s*=\s*"([^"]+)"', line)
            if m and m.group(1) != "try":
                servers[m.group(1)] = m.group(2)
    return servers


VELOCITY_BOOT_RE = re.compile(r"Booting up Velocity (\d[\w.\-+]*?)(?:\.{3})?(?: \(git-[0-9a-f]+-b(\d+)\))?(?:\.{3})?\s*$",
                              re.M)


def _cmdline_of(pid):
    try:
        with open("/proc/%s/cmdline" % pid, "rb") as f:
            return " ".join(a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a)
    except OSError:
        return None


def velocity_jar_version(jar_path):
    """(version, build) lus dans le manifeste du jar Velocity (Implementation-Version)."""
    try:
        with zipfile.ZipFile(jar_path) as z:
            mf = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace")
    except (KeyError, zipfile.BadZipFile, OSError):
        return None, None
    m = re.search(r"^Implementation-Version:\s*([^\s(]+)(?:\s*\(git-[0-9a-f]+-b(\d+)\))?", mf, re.M)
    if not m:
        return None, None
    return m.group(1), (int(m.group(2)) if m.group(2) else None)


def _sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def load_proxy(name, path, crafty_id=None, command=None):
    toml = os.path.join(path, "velocity.toml")
    if not os.path.isfile(toml):
        return None
    px = Proxy(name, path, crafty_id)
    with open(toml, encoding="utf-8", errors="replace") as f:
        px.servers = parse_velocity_servers(f.read())
    jars = [e for e in os.listdir(path) if e.lower().endswith(".jar") and os.path.isfile(os.path.join(path, e))]
    # 1. Le jar réellement lancé : commande Crafty, sinon processus en cours, sinon le plus récent
    for cmd in (command, _cmdline_of(find_pid_by_cwd(path)) if not command else None):
        j = launch_jar_name(cmd) if cmd else None
        if j and os.path.isfile(os.path.join(path, j)):
            px.jar = j
            break
    if not px.jar:
        velo = [e for e in jars if e.lower().startswith("velocity")]
        if velo:
            px.jar = max(velo, key=lambda e: os.path.getmtime(os.path.join(path, e)))
    # 2. Sa version : manifeste du jar, sinon log, sinon nom du fichier
    if px.jar:
        px.version, px.build = velocity_jar_version(os.path.join(path, px.jar))
    if not px.version:
        log = os.path.join(path, "logs", "latest.log")
        if os.path.isfile(log):
            with open(log, encoding="utf-8", errors="replace") as f:
                found = VELOCITY_BOOT_RE.findall(f.read(200000))
            if found:
                px.version, b = found[-1]
                px.build = int(b) if b else None
    if not px.version and px.jar:
        m = re.match(r"velocity-(.+?)(?:-(\d+))?\.jar$", px.jar, re.I)
        if m:
            px.version, px.build = m.group(1), (int(m.group(2)) if m.group(2) else None)
    return px


# --------------------------------------------------------------------------- #
#  Java
# --------------------------------------------------------------------------- #

UPDATE_ALTERNATIVES = ("/usr/bin/update-alternatives", "/usr/sbin/update-alternatives")
JVM_GLOB = "/usr/lib/jvm/*/bin/java"


def _java_major(text):
    """'25.0.5' -> 25 ; '1.8.0_402' -> 8."""
    m = re.match(r"(\d+)(?:\.(\d+))?", text or "")
    if not m:
        return None
    major = int(m.group(1))
    return int(m.group(2) or 0) if major == 1 else major


def java_major_of(java_bin):
    """Version majeure d'un binaire java : fichier « release » du JDK/JRE, sinon `java -version`."""
    real = os.path.realpath(java_bin)
    release = os.path.join(os.path.dirname(os.path.dirname(real)), "release")
    try:
        with open(release, encoding="utf-8", errors="replace") as f:
            m = re.search(r'^JAVA_VERSION="([^"]+)"', f.read(), re.M)
        if m:
            return _java_major(m.group(1))
    except OSError:
        pass
    try:
        res = subprocess.run([java_bin, "-version"], capture_output=True, text=True, timeout=20)
        m = re.search(r'version "([^"]+)"', res.stderr + res.stdout)
        return _java_major(m.group(1)) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


def java_installs():
    """Java installés : {version majeure: chemin du binaire java}, et True si la liste vient
    d'update-alternatives (la même que celle que Crafty propose)."""
    paths, from_ua = [], False
    for ua in UPDATE_ALTERNATIVES:
        if os.path.exists(ua):
            try:
                out = subprocess.check_output([ua, "--list", "java"], text=True, timeout=20,
                                              stderr=subprocess.DEVNULL)
                paths = [l.strip() for l in out.splitlines() if l.strip()]
                from_ua = bool(paths)
            except (OSError, subprocess.SubprocessError):
                pass
            break
    if not paths:
        paths = sorted(glob.glob(JVM_GLOB))
    found = {}
    for path in paths:
        major = java_major_of(path)
        if major and major not in found:
            found[major] = path
    return found, from_ua


def required_java(versions, target):
    """Version majeure de Java requise par une version de Minecraft (manifeste Mojang), ou None."""
    v = next((x for x in versions if x.get("id") == target), None)
    if not v or not v.get("url"):
        return None
    try:
        return ((http_request(v["url"]) or {}).get("javaVersion") or {}).get("majorVersion")
    except Exception:
        return None


def command_java(command):
    """Premier mot de la commande de lancement (« java » ou un chemin)."""
    try:
        parts = shlex.split(command or "")
    except ValueError:
        parts = (command or "").split()
    return parts[0] if parts else None


def find_pid_by_cwd(d):
    if not os.path.isdir("/proc"):
        return None
    d = os.path.realpath(d)
    for pid in os.listdir("/proc"):
        if pid.isdigit():
            try:
                if os.path.realpath(os.readlink("/proc/%s/cwd" % pid)) == d:
                    return pid
            except OSError:
                continue
    return None


def current_java(server_dir, command=None):
    """(version majeure, source) du Java utilisé par le serveur, du plus fiable au moins fiable."""
    first = command_java(command)
    if first and first != "java" and os.path.isfile(first):
        major = java_major_of(first)
        if major:
            return major, "commande de lancement (%s)" % first
    log = os.path.join(server_dir, "logs", "latest.log")
    if os.path.isfile(log):
        try:
            with open(log, encoding="utf-8", errors="replace") as f:
                m = re.search(r"^\s*- java (\d+)", f.read(300000), re.M)   # liste des mods de Fabric
            if m:
                return int(m.group(1)), "logs/latest.log (dernier démarrage)"
        except OSError:
            pass
    pid = find_pid_by_cwd(server_dir)
    if pid:
        try:
            exe = os.readlink("/proc/%s/exe" % pid)
            major = java_major_of(exe)
            if major:
                return major, "processus en cours (%s)" % exe
        except OSError:
            pass
    path = shutil.which("java")
    if path:
        major = java_major_of(path)
        if major:
            return major, "java de ce terminal (%s) : Crafty peut en utiliser un autre" % path
    return None, "inconnu"


def check_java(versions, target, server_dir, command=None):
    """Affiche le Java requis / utilisé / installé. Renvoie un dict :
    need, current, path (Java à imposer au clone, ou None), missing (bool), from_ua."""
    need = required_java(versions, target)
    cur, src = current_java(server_dir, command)
    installs, from_ua = java_installs()
    res = {"need": need, "current": cur, "path": None, "missing": False, "from_ua": from_ua}
    if not need:
        say("Version de Java requise par Minecraft %s : inconnue (manifeste Mojang sans l'information)." % target)
        return res
    say("Minecraft %s requiert Java %s (manifeste Mojang)." % (target, need))
    say("Le serveur utilise Java %s (d'après : %s)." % (cur or "?", src))
    if installs:
        say("Java installés : %s" % ", ".join("%s (%s)" % (k, v) for k, v in sorted(installs.items())))
    if cur and cur >= need:
        say("[OK] Pas de changement de Java nécessaire.")
        return res
    ok = sorted(k for k in installs if k >= need)
    if ok:
        res["path"] = installs[ok[0]]
        warn("Java %s ne suffit pas : le clone sera réglé sur Java %s (%s)." % (cur or "?", ok[0], res["path"]))
    else:
        res["missing"] = True
        warn("Aucun Java %s ou plus récent n'est installé : le clone NE DÉMARRERA PAS tant qu'il ne l'est pas "
             "(ex. paquet temurin-%s-jre, puis le choisir dans la configuration du serveur dans Crafty)."
             % (need, need))
    return res


def apply_java(crafty, sid, java_path, from_ua, label):
    """Règle le Java d'un serveur Crafty. Renvoie des lignes de journal."""
    if from_ua:
        # Même mécanisme que le menu « Java » de Crafty : la commande est réécrite avec ce chemin.
        try:
            crafty.patch(sid, {"java_selection": java_path})
            cmd = (crafty.server(sid) or {}).get("execution_command") or ""
            if java_path in cmd:
                return [("ok", "Crafty : %s réglé sur %s" % (label, java_path))]
        except Exception as e:
            return [("manuel", "Crafty n'a pas accepté le choix de Java (%s) : dans la configuration de %s, "
                               "choisis %s." % (e, label, java_path))]
    try:
        cmd = (crafty.server(sid) or {}).get("execution_command") or ""
        new_cmd = re.sub(r'^\s*("[^"]+"|\S+)', lambda m: '"%s"' % java_path, cmd, count=1)
        crafty.patch(sid, {"execution_command": new_cmd})
        return [("ok", "Crafty : commande de %s réglée sur %s" % (label, java_path))]
    except Exception as e:
        return [("manuel", "Impossible de régler Java automatiquement (%s) : dans la configuration de %s, "
                           "choisis %s." % (e, label, java_path))]


def is_dir_running(d):
    """Linux : un processus tourne-t-il avec ce dossier comme répertoire courant ?
    True / False, ou None si on ne peut pas le savoir (pas de /proc, droits insuffisants)."""
    if not os.path.isdir("/proc"):
        return None
    d = os.path.realpath(d)
    denied = False
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            if os.path.realpath(os.readlink("/proc/%s/cwd" % pid)) == d:
                return True
        except PermissionError:
            denied = True
        except OSError:
            continue
    return None if denied else False


def server_running(crafty, sid, d):
    if crafty and sid:
        try:
            return bool(crafty.stats(sid).get("running"))
        except Exception:
            pass
    return is_dir_running(d)


RUNNING_LABEL = {True: " (en service)", False: " (arrêté)", None: ""}


def crafty_server_dirs(crafty, mappings):
    """[(infos serveur, dossier local)] pour les serveurs Crafty accessibles depuis cette machine."""
    out = []
    for s in crafty.servers():
        path = s.get("path") or (crafty.server(s["server_id"]) or {}).get("path") or ""
        d = map_path(path, mappings)
        if d and os.path.isdir(d):
            out.append((s, d))
    return out


def find_proxies(crafty, mappings, proxy_dirs):
    out = []
    if crafty:
        for s, d in crafty_server_dirs(crafty, mappings):
            cmd = None
            if os.path.isfile(os.path.join(d, "velocity.toml")):
                cmd = s.get("execution_command")
                if not cmd:
                    try:
                        cmd = (crafty.server(s["server_id"]) or {}).get("execution_command")
                    except Exception:
                        cmd = None   # repli : processus en cours, puis jar le plus récent
            px = load_proxy(s.get("server_name"), d, s.get("server_id"), cmd)
            if px:
                out.append(px)
    for d in proxy_dirs or []:
        px = load_proxy(os.path.basename(os.path.normpath(d)), os.path.abspath(d))
        if px:
            out.append(px)
        else:
            warn("Pas de velocity.toml dans %s" % d)
    return out


def _version_key(v):
    return [int(x) for x in re.findall(r"\d+", v)]


def velocity_versions():
    for url in (PAPER_FILL_VELOCITY, PAPER_V2_VELOCITY):
        try:
            vs = (http_request(url) or {}).get("versions")
        except Exception:
            continue
        if isinstance(vs, dict):
            vs = [v for group in vs.values() for v in group]
        if vs:
            return sorted(set(vs), key=_version_key)
    return []


def velocity_builds(version):
    """Builds d'une version de Velocity, du plus ancien au plus récent."""
    q = urllib.parse.quote(version)
    try:  # API « Fill » (v3)
        data = http_request("%s/versions/%s/builds" % (PAPER_FILL_VELOCITY, q))
        builds = data if isinstance(data, list) else (data or {}).get("builds", [])
        out = []
        for b in builds:
            dls = b.get("downloads") or {}
            dl = dls.get("server:default") or next(iter(dls.values()), None)
            if dl and dl.get("url"):
                out.append({"build": int(b.get("id", b.get("build", 0))), "time": b.get("time"),
                            "channel": (b.get("channel") or "").lower(),
                            "name": dl.get("name"), "url": dl.get("url"),
                            "sha256": (dl.get("checksums") or {}).get("sha256")})
        if out:
            return sorted(out, key=lambda x: x["build"])
    except Exception:
        pass
    data = http_request("%s/versions/%s/builds" % (PAPER_V2_VELOCITY, q)) or {}  # ancienne API (v2)
    out = []
    for b in data.get("builds", []):
        app = (b.get("downloads") or {}).get("application") or {}
        if app.get("name"):
            out.append({"build": int(b["build"]), "time": b.get("time"), "name": app["name"],
                        "channel": (b.get("channel") or "").lower(),
                        "url": "%s/versions/%s/builds/%s/downloads/%s"
                               % (PAPER_V2_VELOCITY, q, b["build"], app["name"]),
                        "sha256": app.get("sha256")})
    return sorted(out, key=lambda x: x["build"])


VELOCITY_PROTOCOL_CLASS = "com/velocitypowered/api/network/ProtocolVersion.class"


def velocity_supported_versions(jar_path):
    """Versions de Minecraft acceptées par un jar Velocity, lues dans la classe ProtocolVersion.

    Les noms de versions ("1.21.4"…) sont des chaînes du « constant pool » de la classe
    (tag 1, longueur sur 2 octets). Renvoie un set, ou None si la classe est introuvable.
    """
    try:
        with zipfile.ZipFile(jar_path) as z:
            data = z.read(VELOCITY_PROTOCOL_CLASS)
    except (KeyError, zipfile.BadZipFile, OSError):
        return None
    found = set()
    for m in re.finditer(rb"\x01\x00([\x03-\x0a])", data):
        text = data[m.end():m.end() + m.group(1)[0]]
        if re.fullmatch(rb"\d+\.\d+(?:\.\d+)?", text):
            found.add(text.decode("ascii"))
    return found or None


def version_range(versions):
    vs = sorted(versions, key=_version_key)
    return "%s à %s" % (vs[0], vs[-1]) if vs else "?"


STABLE_CHANNELS = ("", "default", "stable", "recommended")


def build_is_stable(c):
    return "SNAPSHOT" not in c["version"].upper() and (c.get("channel") or "") in STABLE_CHANNELS


def build_kind(c):
    parts = []
    if "SNAPSHOT" in c["version"].upper():
        parts.append("snapshot")
    if (c.get("channel") or "") not in STABLE_CHANNELS:
        parts.append("canal %s" % c["channel"])
    return ", ".join(parts) or "stable"


def _major(version):
    k = _version_key(version or "")
    return k[0] if k else None


def velocity_candidates(px):
    """Quelques builds plus récents que celui en place, à évaluer :
    le dernier de la branche en place, et pour chaque version majeure le plus récent
    et le plus récent stable (version sans -SNAPSHOT, canal stable)."""
    lines = velocity_versions()
    if not lines:
        return []
    px.api_ok = True
    if px.version:
        lines = [l for l in lines if _version_key(l) >= _version_key(px.version)]
    else:
        lines = lines[-3:]
    wanted = [px.version] if px.version in lines else []
    for major in sorted({_major(l) for l in lines}):
        same = [l for l in lines if _major(l) == major]
        releases = [l for l in same if "SNAPSHOT" not in l.upper()]
        wanted += ([releases[-1]] if releases else []) + [same[-1]]
    out = []
    for line in dict.fromkeys(wanted):  # dédoublonne en gardant l'ordre
        builds = velocity_builds(line)
        stable = [b for b in builds if (b.get("channel") or "") in STABLE_CHANNELS]
        for b in ([stable[-1]] if stable else []) + ([builds[-1]] if builds else []):
            if line == px.version and px.build is not None and b["build"] <= px.build:
                continue
            if px.jar_sha256 and b.get("sha256") == px.jar_sha256:
                continue  # c'est exactement le jar déjà installé
            if not any(c["version"] == line and c["build"] == b["build"] for c in out):
                out.append(dict(b, version=line))
    return out


def assess_proxy(px, tmpdir):
    """Versions de Minecraft acceptées par le Velocity en place et par les builds plus récents."""
    if px.jar:
        px.supported_installed = velocity_supported_versions(os.path.join(px.dir, px.jar))
        try:
            px.jar_sha256 = _sha256_of(os.path.join(px.dir, px.jar))
        except OSError:
            px.jar_sha256 = None
    try:
        if px.version:
            for b in velocity_builds(px.version):
                # build connu : on cherche sa date ; inconnu : on le reconnaît à son empreinte
                if b["build"] == px.build or (px.build is None and px.jar_sha256 and b.get("sha256") == px.jar_sha256):
                    px.build, px.current_time = b["build"], b["time"]
        px.candidates = velocity_candidates(px)
    except Exception as e:
        warn("API PaperMC injoignable ou inattendue (%s) : vérifie Velocity à la main sur "
             "https://papermc.io/downloads/velocity" % e)
        px.candidates = []
    if px.candidates:
        say("Téléchargement de %d build(s) candidat(s) dans un dossier temporaire "
            "pour lire les versions qu'ils acceptent…" % len(px.candidates))
    for c in px.candidates:
        dest = os.path.join(tmpdir, c["name"])
        try:
            download_file(c["url"], dest, {"sha256": c.get("sha256")})
            c["local"] = dest
            c["supported"] = velocity_supported_versions(dest)
        except Exception as e:
            warn("Build %s %s : téléchargement impossible (%s)" % (c["version"], c["build"], e))
    px.candidates = [c for c in px.candidates if c.get("local")]
    px.update_available = bool(px.candidates)


PROXY_LABEL = {
    "ok": "proxy OK",
    "ok?": "proxy probablement OK",
    "maj": "proxy : MISE À JOUR requise (build stable disponible)",
    "maj_instable": "proxy : MISE À JOUR requise (seulement en snapshot/expérimental)",
    "non": "proxy : AUCUN build de Velocity compatible",
    "plugins": "proxy : plugin(s) pas encore compatible(s)",
    "maj_plugins": "proxy : MISE À JOUR de plugin(s) requise",
    "?": "proxy : inconnu",
}
# Pour le choix par défaut de la version visée : un proxy stable passe avant tout
PROXY_RANK = {"ok": 2, "ok?": 2, "maj": 2, "maj_instable": 1, "?": 1, "non": 0, "plugins": 0,
              "maj_plugins": 2}
PROXY_UPDATE_NEEDED = ("maj", "maj_instable", "maj_plugins")
PROXY_BLOCKING = ("non", "plugins")


def proxy_label(px, version, status):
    label = PROXY_LABEL[status]
    if status == "plugins":
        label += " : " + ", ".join(plugin_name(p) for p in proxy_blockers(px, version))
    elif status == "maj_plugins":
        label += " : " + ", ".join(plugin_name(p) for p in plugins_needing_update(px, version))
    return label


def proxy_fallback(px, target, best):
    """Version visée refusée par le proxy : avertit et propose la plus haute version compatible.
    Renvoie la version retenue, ou None pour reposer la question."""
    if velocity_support(px, target) == "non":
        why = "aucun build de Velocity ne l'accepte"
    else:
        why = "plugin(s) pas encore compatible(s) : %s" % ", ".join(
            "%s (jusqu'à %s)" % (plugin_name(p), p.declared_max) for p in proxy_blockers(px, target))
    warn("Le proxy %s n'accepte pas %s (%s). Le serveur risque d'être INACCESSIBLE via le proxy."
         % (px.name, target, why))
    if best and ask_yes_no("Prendre plutôt %s, la version la plus haute compatible avec le proxy ?" % best, True):
        return best
    if ask_yes_no("Garder quand même %s, en sachant que le serveur risque d'être inaccessible ?" % target, False):
        return target
    return None


def proxy_builds_for(px, version):
    """Builds candidats qui acceptent `version`, le plus recommandé en premier :
    stable d'abord, puis même version majeure que celui en place, puis le plus récent."""
    ok = [c for c in px.candidates if c.get("supported") and version in c["supported"]]
    return sorted(ok, key=lambda c: (build_is_stable(c), _major(c["version"]) == _major(px.version),
                                     _ts(c.get("time")), c["build"]), reverse=True)


def proxy_support(px, version, release_time=None):
    """Statut du proxy (Velocity + plugins) pour `version` : celui de Velocity, ou 'plugins'
    si Velocity convient mais qu'un plugin n'est pas encore déclaré compatible."""
    st = velocity_support(px, version, release_time)
    if st != "non" and proxy_blockers(px, version):
        return "plugins"
    if st in ("ok", "ok?") and plugins_needing_update(px, version):
        return "maj_plugins"
    return st


def velocity_support(px, version, release_time=None):
    """'ok' : le Velocity en place l'accepte ; 'maj' / 'maj_instable' : un build plus récent
    (stable / seulement instable) l'accepte ; 'non' : aucun build ; 'ok?' / '?' : date / inconnu."""
    if px.supported_installed is not None:
        if version in px.supported_installed:
            return "ok"
    elif px.current_time and release_time and _ts(px.current_time) >= _ts(release_time):
        return "ok?"
    ok = proxy_builds_for(px, version)
    if ok:
        return "maj" if build_is_stable(ok[0]) else "maj_instable"
    if px.api_ok and all(c.get("supported") is not None for c in px.candidates):
        return "non"
    return "?"


def choose_proxy_build(px, target):
    """Fait choisir le build de Velocity à installer. Renvoie False si aucun."""
    builds = proxy_builds_for(px, target) or sorted(
        px.candidates, key=lambda c: (build_is_stable(c), _ts(c.get("time"))), reverse=True)
    if not builds:
        px.latest = None
        return False
    labels = []
    for i, c in enumerate(builds):
        labels.append("%s build %s%s [%s], accepte %s%s" % (
            c["version"], c["build"], " (%s)" % c["time"][:10] if c.get("time") else "",
            build_kind(c), version_range(c.get("supported") or []),
            "  <- recommandé" if i == 0 else ""))
    say("Build de Velocity à installer :")
    c = builds[choose("Build", labels, 0)]
    if px.version and _major(c["version"]) != _major(px.version):
        warn("Changement de version MAJEURE de Velocity (%s -> %s) : vérifie que tes plugins "
             "sont compatibles avec Velocity %s." % (_major(px.version), _major(c["version"]),
                                                    _major(c["version"])))
    px.latest = c
    return True


RELEASE_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?$")


def _max_release(versions):
    vs = [v for v in versions if RELEASE_RE.match(v)]
    return max(vs, key=_version_key) if vs else None


def _le(a, b):
    return _version_key(a) <= _version_key(b)


def scan_proxy_plugins(px):
    """Identifie les plugins du proxy sur Modrinth et la version de Minecraft la plus haute
    que chacun déclare (toutes versions du plugin confondues)."""
    px.plugin_mrv = ModrinthVersions(["velocity"])
    pdir = os.path.join(px.dir, "plugins")
    if not os.path.isdir(pdir):
        return
    px.plugins = [Mod(os.path.join(pdir, f)) for f in sorted(os.listdir(pdir), key=str.lower)
                  if f.lower().endswith(".jar") and os.path.isfile(os.path.join(pdir, f))]
    for p in px.plugins:
        p.declared_max, p.agnostic, p.status = None, False, "unknown"
    if not px.plugins:
        return
    try:
        modrinth_identify(px.plugins)
    except Exception as e:
        warn("Plugins du proxy : Modrinth injoignable (%s)" % e)
        return
    for p in px.plugins:
        if p.source != "modrinth":
            continue
        try:
            allv = px.plugin_mrv.all(p.project_id)
        except Exception as e:
            warn("%s : versions indisponibles (%s)" % (p.display_name, e))
            continue
        declared = {g for v in allv for g in (v.get("game_versions") or [])}
        p.declared_max = _max_release(declared)
        p.agnostic = not declared


def propose_plugin_replacements(px, releases):
    """Plugins anciens qui limitent le proxy : proposition d'un remplaçant (lien Modrinth)."""
    latest = next((r for r in releases if RELEASE_RE.match(r)), None)
    for p in px.plugins:
        if p.source != "modrinth" or p.agnostic or not p.declared_max or not latest:
            continue
        if _le(latest, p.declared_max):
            continue  # déjà compatible avec la dernière version : rien à proposer
        reasons = staleness(p, p.declared_max, releases)
        if not reasons:
            continue
        proj = ask_replacement(p.display_name, reasons)
        if not proj:
            continue
        try:
            dmax, agnostic = _declared_max_of(px.plugin_mrv.all(proj["id"]))
        except Exception as e:
            warn("« %s » : versions indisponibles (%s)" % (proj.get("title"), e))
            continue
        if not px.plugin_mrv.all(proj["id"]):
            warn("« %s » n'a aucune version pour Velocity : remplacement impossible." % proj.get("title"))
            continue
        p.replacement, p.declared_max, p.agnostic = proj, dmax, agnostic
        say("  -> %s sera remplacé par « %s » (%s)." % (
            p.display_name, proj.get("title"),
            "déclaré jusqu'à Minecraft %s" % dmax if dmax else "indépendant de la version"))


def plugin_supports(p, version):
    """True / False selon la version de Minecraft la plus haute déclarée par le plugin,
    None si on ne peut pas le savoir (plugin absent de Modrinth)."""
    if p.source != "modrinth":
        return None
    if getattr(p, "agnostic", False):
        return True
    if not getattr(p, "declared_max", None):
        return None
    return _le(version, p.declared_max)


def plugin_name(p):
    """Nom à afficher : celui du remplaçant s'il y en a un."""
    if getattr(p, "replacement", None):
        return "%s (remplace %s)" % (p.replacement.get("title"), p.display_name)
    return p.display_name


def installed_max(p):
    """Version de Minecraft la plus haute déclarée par la version INSTALLÉE du plugin."""
    return _max_release(p.current_game_versions or [])


def plugin_needs_update(p, version):
    """La version installée ne déclare pas `version`, mais le projet (ou son remplaçant) oui :
    la mise à jour du plugin est nécessaire, pas seulement conseillée."""
    if getattr(p, "replacement", None):
        return plugin_supports(p, version) is True
    cur = installed_max(p)
    return (plugin_supports(p, version) is True and not getattr(p, "agnostic", False)
            and cur is not None and not _le(version, cur))


def plugins_needing_update(px, version):
    return [p for p in px.plugins if plugin_needs_update(p, version)]


def proxy_blockers(px, version):
    return [p for p in px.plugins if plugin_supports(p, version) is False]


def proxy_max(px):
    """Version de Minecraft la plus haute atteignable avec ce proxy (Velocity + plugins),
    et ce qui la limite. Renvoie (version ou None, [noms])."""
    supported = set(px.supported_installed or [])
    for c in px.candidates:
        supported |= set(c.get("supported") or [])
    limits = []
    vmax = _max_release(supported)
    if vmax:
        limits.append((vmax, "Velocity"))
    for p in px.plugins:
        if plugin_supports(p, "0.0") and p.declared_max and not p.agnostic:
            limits.append((p.declared_max, plugin_name(p)))
    if not limits:
        return None, []
    low = min((v for v, _n in limits), key=_version_key)
    return low, [n for v, n in limits if _version_key(v) == _version_key(low)]


def plan_proxy_plugins(px, target):
    """Choisit la version de chaque plugin pour `target`."""
    for p in px.plugins:
        p.new = None
        sup = plugin_supports(p, target)
        if sup is None:
            p.status = "unknown"
            continue
        if sup is False:
            p.status = "too_old"
            continue
        pid = p.replacement["id"] if p.replacement else p.project_id
        cur_max = _max_release(p.current_game_versions)
        if not p.replacement and (target in p.current_game_versions or (cur_max and _le(target, cur_max))):
            p.status = "same"
            continue
        try:
            stable, latest = px.plugin_mrv.for_target(pid, target)
            v = stable or latest
            if not v:
                # Version non listée telle quelle mais couverte (ex. 1.21.10 entre 1.21.9 et 1.21.11) :
                # on prend la plus récente qui déclare au moins cette version, stable de préférence.
                allv = [x for x in px.plugin_mrv.all(pid)
                        if p.agnostic or (_max_release(x.get("game_versions") or [])
                                          and _le(target, _max_release(x["game_versions"])))]
                allv.sort(key=lambda x: (x.get("version_type") == "release", _ts(x.get("date_published"))),
                          reverse=True)
                v = allv[0] if allv else None
        except Exception as e:
            warn("%s : %s" % (p.display_name, e))
            v = None
        if not v:
            p.status = "too_old"
            continue
        p.new = _modrinth_file(v)
        if p.replacement:
            p.status = "replace"
        else:
            p.status = "same" if p.new["hashes"].get("sha1") == p.sha1 else "update"


def print_proxy(px, port):
    say("Proxy : %s  (%s)" % (px.name, px.dir))
    say("  Ce serveur y est déclaré sous : %s (port %s)" % (", ".join(px.entries), port))
    if px.version:
        say("  Velocity en place : %s, build %s%s" % (
            px.version, px.build, " (du %s)" % px.current_time[:10] if px.current_time else ""))
    else:
        say("  Version de Velocity non trouvée (ni dans logs/latest.log, ni dans le nom du jar).")
    if px.supported_installed:
        say("    accepte Minecraft %s" % version_range(px.supported_installed))
    if px.candidates:
        say("  Builds plus récents :")
        for c in px.candidates:
            say("    %-18s build %-5s %-12s [%s]  accepte %s" % (
                c["version"], c["build"], "(%s)" % c["time"][:10] if c.get("time") else "",
                build_kind(c), version_range(c.get("supported") or []) if c.get("supported") else "?"))
    elif px.api_ok:
        say("  [OK] Velocity est déjà au dernier build.")
    if px.plugins:
        say("  Plugins :")
        for p in px.plugins:
            if p.source != "modrinth":
                info = "absent de Modrinth : compatibilité non vérifiable automatiquement"
            elif p.replacement:
                info = "remplacé par « %s » : %s" % (
                    p.replacement.get("title"),
                    "déclaré jusqu'à Minecraft %s" % p.declared_max if p.declared_max
                    else "indépendant de la version")
            elif p.agnostic:
                info = "ne dépend pas de la version de Minecraft"
            elif p.declared_max:
                info = "déclaré jusqu'à Minecraft %s" % p.declared_max
            else:
                info = "versions indisponibles"
            say("    %-28s %-18s %s" % (short(p.display_name, 28), short(p.display_version, 18), info))
    top, by = proxy_max(px)
    if top:
        say("  => Minecraft maximal avec ce proxy : %s (limité par : %s)" % (top, ", ".join(by)))
    unknown = [p.display_name for p in px.plugins if p.source != "modrinth"]
    if unknown:
        say("     (sans compter : %s, non vérifiable)" % ", ".join(unknown))


def print_proxy_target(px, target, release_time):
    st = velocity_support(px, target, release_time)
    if st == "ok":
        say("[OK] Le Velocity en place accepte déjà %s." % target)
    elif st == "ok?":
        say("[OK?] Build postérieur à la sortie de %s : probablement compatible (à confirmer)." % target)
    elif st in ("maj", "maj_instable"):
        warn("Le Velocity en place n'accepte PAS %s : la mise à jour du proxy est nécessaire%s." % (
            target, "" if st == "maj" else " (aucun build stable ne l'accepte, seulement des snapshots)"))
    elif st == "non":
        warn("AUCUN build de Velocity n'accepte encore %s : les joueurs ne pourront pas passer par le proxy."
             % target)
    else:
        say("[?] Compatibilité du proxy avec %s impossible à déterminer : à vérifier à la main." % target)
    if px.plugins:
        say("Plugins du proxy :")
        for p in px.plugins:
            label = {"update": "[MAJ]", "same": "[ = ]", "too_old": "[ X ]",
                     "replace": "[REM]"}.get(p.status, "[ ? ]")
            if p.status in ("update", "replace"):
                info = "-> %s%s" % ("« %s » " % p.replacement.get("title") if p.status == "replace" else "",
                                    p.new["version_number"])
                if is_unstable(p.new):
                    info += " (%s)" % p.new["version_type"]
            elif p.status == "same":
                info = "déjà compatible"
            elif p.status == "too_old":
                info = "PAS ENCORE compatible avec %s (déclaré jusqu'à %s)" % (target, p.declared_max)
            else:
                info = "absent de Modrinth : non vérifiable, son retrait du clone sera proposé"
            say("  %s %-28s %-18s %s" % (label, short(p.display_name, 28), short(p.display_version, 18), info))
        for p in plugins_needing_update(px, target):
            if p.replacement:
                continue
            warn("Plugin %s : la version installée (%s, déclarée jusqu'à Minecraft %s) n'est pas prévue pour "
                 "%s, sa mise à jour est NÉCESSAIRE." % (p.display_name, p.display_version, installed_max(p),
                                                         target))
        if any(p.status == "too_old" for p in px.plugins):
            warn("Au moins un plugin du proxy n'est pas compatible avec %s : le serveur risque d'être "
                 "inaccessible via le proxy." % target)
    return proxy_support(px, target, release_time)


def check_proxy(crafty, mappings, proxy_dirs, server_dir, mods, tmpdir, self_id=None, self_name=None,
                releases=None):
    """Trouve le proxy Velocity qui sert ce serveur et lit ce qu'il supporte. Renvoie un Proxy ou None.

    Le lien proxy -> serveur se fait par le port. Si ce port est partagé avec d'autres serveurs,
    ou si plusieurs entrées correspondent, l'utilisateur doit désigner la bonne entrée."""
    port = server_port(server_dir)
    proxy_mods = [m.display_name for m in mods if (m.meta.get("id") or "").lower() in PROXY_MOD_IDS]
    say("Port du serveur : %s" % port)
    if proxy_mods:
        say("Mod de connexion via proxy : %s" % ", ".join(proxy_mods))
    try:
        proxies = find_proxies(crafty, mappings, proxy_dirs)
    except Exception as e:
        warn("Recherche des proxys impossible : %s" % e)
        return None
    matches = []
    for px in proxies:
        for name, addr in px.servers.items():
            if addr.rsplit(":", 1)[-1] == str(port):
                matches.append((px, name))
    if not matches:
        if proxies:
            say("Proxy(s) Velocity trouvé(s) : %s, mais aucun ne déclare le port %s."
                % (", ".join(p.name for p in proxies), port))
        elif proxy_mods:
            warn("Un mod de proxy est installé mais aucun proxy Velocity n'a été trouvé "
                 "(indique son dossier avec --proxy-dir).")
        else:
            say("Aucun proxy Velocity ne semble servir ce serveur.")
        return None
    # Autres serveurs Crafty sur le même port : le port seul ne suffit plus à trancher
    others = []
    if crafty:
        try:
            for srv, d in crafty_server_dirs(crafty, mappings):
                if (srv.get("server_id") != self_id and os.path.abspath(d) != os.path.abspath(server_dir)
                        and not os.path.isfile(os.path.join(d, "velocity.toml")) and server_port(d) == port):
                    others.append("%s%s" % (srv.get("server_name"), RUNNING_LABEL[
                        server_running(crafty, srv.get("server_id"), d)]))
        except Exception as e:
            warn("Vérification des ports des autres serveurs impossible : %s" % e)
    if others:
        warn("Le port %s est aussi utilisé par : %s. Le port seul ne permet pas de savoir quelle entrée "
             "du proxy désigne ce serveur." % (port, ", ".join(others)))
    if len(matches) == 1 and not others:
        px, entry = matches[0]
    else:
        say("Entrées de proxy qui pointent vers le port %s :" % port)
        running = {}
        for px, _name in matches:
            if px.dir not in running:
                running[px.dir] = server_running(crafty, px.crafty_id, px.dir)
        options = ["%s%s : entrée « %s » (%s)" % (px.name, RUNNING_LABEL[running[px.dir]], name,
                                                  px.servers[name]) for px, name in matches]
        options.append("Aucune : ce serveur ne passe par aucun de ces proxys")
        # Par défaut : l'entrée du proxy en service, s'il est le seul en service et sans ambiguïté
        live = [i for i, (px, _n) in enumerate(matches) if running[px.dir]]
        default = live[0] if len(live) == 1 else None
        if default is not None:
            say("Proxy en service détecté : %s" % matches[default][0].name)
        idx = choose("Quelle entrée correspond à « %s » ?" % (self_name or os.path.basename(server_dir)),
                     options, default)
        if idx == len(matches):
            say("Pas de proxy pour ce serveur : vérification du proxy ignorée.")
            return None
        px, entry = matches[idx]
    px.entries = [entry]
    say("Vérification de Velocity (version en place et builds plus récents) et de ses plugins…")
    assess_proxy(px, tmpdir)
    scan_proxy_plugins(px)
    if releases:
        propose_plugin_replacements(px, releases)
    print_proxy(px, port)
    return px


def crafty_switch_jar(crafty, sid, new_jar, label):
    """Remplace le jar de lancement d'un serveur Crafty. Renvoie des lignes de journal."""
    srv = crafty.server(sid)
    old_exe = srv.get("executable") or ""
    cmd = srv.get("execution_command") or ""
    fields = {"executable": new_jar}
    if old_exe and old_exe in cmd:
        fields["execution_command"] = cmd.replace(old_exe, new_jar)
    try:
        crafty.patch(sid, fields)
        return [("ok", "Crafty : jar de lancement de %s remplacé par %s" % (label, new_jar))]
    except Exception as e:
        return [("manuel", "Crafty n'a pas accepté la modification de la commande (%s). "
                           "Dans Crafty > Config de %s, remplace '%s' par '%s'."
                 % (e, label, old_exe, new_jar))]


def confirm_proxy_plugins(px, target, allow_unstable=False):
    """Avant le clone du proxy : bêtas/alphas à accepter, plugins non vérifiables à retirer."""
    if not allow_unstable:
        for p in px.plugins:
            if p.status in ("update", "replace") and is_unstable(p.new):
                if plugin_needs_update(p, target) and not p.replacement:
                    risk = ("sans elle, %s %s (déclaré jusqu'à %s) n'est pas prévu pour %s"
                            % (p.display_name, p.display_version, installed_max(p), target))
                else:
                    risk = "sinon il reste en %s dans le clone" % p.display_version
                if not ask_yes_no("Plugin %s : prendre la %s %s ? (%s)" % (
                        plugin_name(p), p.new["version_type"], p.new["version_number"], risk), True):
                    p.status, p.new, p.replacement = "kept", None, None
    unknown = [p for p in px.plugins if p.status == "unknown"]
    if unknown:
        say("Plugin(s) absent(s) de Modrinth, compatibilité non vérifiable : %s"
            % ", ".join(p.display_name for p in unknown))
        if ask_yes_no("Les retirer du clone du proxy ? (conservés à part, à réinstaller à la main plus tard)",
                      True):
            for p in unknown:
                p.status = "remove"


CLONE_SUFFIX_RE = re.compile(r"(?:\s*-\s*MC\s+\d+(?:\.\d+){1,2}|\s*\((?:Copy|Copie)(?:\s+\d+)?\)|\s*#\d+)+\s*$",
                             re.I)
CLONE_DIR_SUFFIX_RE = re.compile(r"(?:_\d+(?:\.\d+){1,2})+$")


def clone_name(name, target):
    """Nom d'un clone : nom d'origine nettoyé des suffixes « - MC x.y » / « (Copy) » laissés par une
    migration précédente, puis « - MC <version visée> ».
    Ex. « Fabric 1.21.6 - MC 26.1.2 » -> « Fabric 1.21.6 - MC 26.3 »."""
    base = CLONE_SUFFIX_RE.sub("", name or "").strip() or (name or "").strip()
    return "%s - MC %s" % (base, target)


def clone_dir(path, target):
    """Dossier d'une copie locale : « survie_26.1.2 » -> « survie_26.3 » (pas « survie_26.1.2_26.3 »)."""
    path = path.rstrip("/\\")
    head, base = os.path.split(path)
    base = CLONE_DIR_SUFFIX_RE.sub("", base) or base
    return os.path.join(head, "%s_%s" % (base, target))


def unique_name(crafty, name, ignore_id=None):
    """Ajoute « #2 », « #3 »… si un autre serveur Crafty porte déjà ce nom."""
    try:
        names = {s.get("server_name") for s in crafty.servers() if s.get("server_id") != ignore_id}
    except Exception:
        return name
    candidate, n = name, 2
    while candidate in names:
        candidate, n = "%s #%d" % (name, n), n + 1
    return candidate


def proxy_clone_name(px, crafty, target):
    """Nom que portera le clone du proxy (serveur Crafty, ou dossier en mode local)."""
    if crafty and px.crafty_id:
        return unique_name(crafty, clone_name(px.name, target))
    return os.path.basename(clone_dir(px.dir, target))


def clone_and_update_proxy(px, crafty, mappings, target, stamp, dry_run=False):
    """Clone le proxy (Crafty, ou copie de dossier) puis met à jour Velocity et les plugins DU CLONE.
    Le proxy d'origine n'est pas modifié. Renvoie (journal, infos du clone ou None)."""
    log = []
    plugins = [p for p in px.plugins if p.status in ("update", "replace")]
    removed = [p for p in px.plugins if p.status == "remove"]
    if not (px.latest or plugins or removed):
        return [("ok", "Proxy déjà à jour.")], None
    new_name = proxy_clone_name(px, crafty, target)

    # 1. Clone
    if crafty and px.crafty_id:
        running = server_running(crafty, px.crafty_id, px.dir)
        if running:
            warn("Crafty refuse de cloner un serveur allumé : le proxy %s sera arrêté le temps de la copie "
                 "(tous les joueurs de tous ses serveurs sont déconnectés), puis redémarré tel quel." % px.name)
            if not ask_yes_no("Arrêter brièvement le proxy %s pour le cloner ?" % px.name, False):
                return [("manuel", "Clone du proxy annulé : à faire avant d'ouvrir le serveur en %s."
                         % target)], None
        if dry_run:
            log.append(("info", "[simulation] clone du proxy %s en « %s »" % (px.name, new_name)))
            if px.latest:
                log.append(("info", "[simulation] Velocity du clone -> %s" % px.latest["name"]))
            for p in plugins:
                log.append(("info", "[simulation] plugin du clone %s -> %s" % (p.display_name, p.new["filename"])))
            for p in removed:
                log.append(("info", "[simulation] plugin %s retiré du clone" % p.display_name))
            return log, None
        if running and not crafty.stop_and_wait(px.crafty_id):
            return [("erreur", "Le proxy ne s'est pas arrêté à temps, clone annulé.")], None
        try:
            new_id = crafty.clone(px.crafty_id)
        except (HttpError, RuntimeError) as e:
            new_id = None
            log.append(("erreur", "Échec du clonage du proxy : %s" % e))
        finally:
            if running:
                try:
                    crafty.action(px.crafty_id, "start_server")
                    log.append(("ok", "Proxy d'origine %s redémarré." % px.name))
                except Exception as e:
                    log.append(("erreur", "Redémarrage du proxy d'origine impossible : %s" % e))
        if not new_id:
            return log, None
        info = crafty.server(new_id)
        new_dir = map_path(info["path"], mappings)
        new_name = unique_name(crafty, clone_name(px.name, target), ignore_id=new_id)
        try:
            crafty.patch(new_id, {"server_name": new_name})
        except Exception as e:
            warn("Renommage du clone du proxy impossible (%s)." % e)
            new_name = info.get("server_name")
        log.append(("ok", "Proxy cloné : %s (%s)" % (new_name, new_id)))
    else:
        new_id = None
        new_dir = clone_dir(px.dir, target)
        new_name = os.path.basename(new_dir)
        if os.path.exists(new_dir):
            return [("erreur", "%s existe déjà : clone du proxy annulé." % new_dir)], None
        if dry_run:
            return [("info", "[simulation] copie du proxy vers %s" % new_dir)], None
        shutil.copytree(px.dir, new_dir, symlinks=True)
        log.append(("ok", "Proxy copié dans %s" % new_dir))
    if not os.path.isdir(new_dir):
        log.append(("erreur", "Dossier du clone du proxy introuvable : %s (vérifie --path-map)." % new_dir))
        return log, None

    # 2. Mise à jour du clone (les anciens fichiers du clone sont rangés à part)
    old = os.path.join(new_dir, "anciens_fichiers_%s" % stamp)
    os.makedirs(old, exist_ok=True)
    copy_owner(new_dir, old)
    if px.latest:
        def fetch(dest):
            if px.latest.get("local") and os.path.isfile(px.latest["local"]):
                shutil.copy2(px.latest["local"], dest)
            else:
                download_file(px.latest["url"], dest, {"sha256": px.latest.get("sha256")})
        # Nom du jar : celui de la commande de lancement Crafty du clone (rien à changer dans Crafty) ;
        # sans Crafty, celui en place s'il ne contient pas de numéro de version.
        if new_id:
            name = crafty_launch_jar(crafty, new_id)
        else:
            name = px.jar if px.jar and not (px.version and px.version in px.jar) else None
        keep = bool(name)
        name = name or px.latest["name"]
        try:
            replace_launch_jar(new_dir, name, old, fetch)
            if not keep and px.jar and px.jar != name and os.path.isfile(os.path.join(new_dir, px.jar)):
                shutil.move(os.path.join(new_dir, px.jar), os.path.join(old, px.jar))
            log.append(("ok", "Clone du proxy : Velocity %s build %s installé%s" % (
                px.latest["version"], px.latest["build"],
                " sous le nom %s (celui de la commande de lancement, ancien mis de côté)" % name
                if name != px.latest["name"] else "")))
            if not keep:
                if new_id:
                    log += crafty_switch_jar(crafty, new_id, name, "clone du proxy")
                else:
                    log.append(("manuel", "Lance le clone du proxy avec %s au lieu de %s." % (name, px.jar)))
        except Exception as e:
            log.append(("erreur", "Téléchargement de Velocity impossible (%s) : jar du clone inchangé." % e))
    pdir = os.path.join(new_dir, "plugins")
    for p in plugins:
        cur = os.path.join(pdir, p.filename)
        dest = os.path.join(pdir, p.new["filename"])
        try:
            if p.new["filename"] == p.filename:
                shutil.move(cur, os.path.join(old, p.filename))
            download_file(p.new["url"], dest, p.new.get("hashes"))
            copy_owner(pdir, dest)
            if p.new["filename"] != p.filename and os.path.exists(cur):
                shutil.move(cur, os.path.join(old, p.filename))
            log.append(("ok", "Plugin du clone %s -> %s%s" % (
                p.display_name, "« %s » " % p.replacement.get("title") if p.replacement else "",
                p.new["filename"])))
        except Exception as e:
            if not os.path.exists(cur) and os.path.exists(os.path.join(old, p.filename)):
                shutil.move(os.path.join(old, p.filename), cur)
            log.append(("erreur", "Plugin %s : échec (%s), ancienne version conservée dans le clone."
                        % (p.display_name, e)))
    for p in removed:
        cur = os.path.join(pdir, p.filename)
        if os.path.exists(cur):
            shutil.move(cur, os.path.join(old, p.filename))
        log.append(("manuel", "Plugin %s retiré du clone du proxy : à réinstaller à la main si besoin "
                              "(copie dans %s)" % (p.display_name, old)))
    return log, {"name": new_name, "dir": new_dir, "id": new_id}


# --------------------------------------------------------------------------- #
#  Crafty Controller (API v2)
# --------------------------------------------------------------------------- #

class Crafty(object):
    def __init__(self, url, insecure=False):
        self.base = url.rstrip("/")
        self.token = None
        self.ctx = None
        if insecure:
            self.ctx = ssl.create_default_context()
            self.ctx.check_hostname = False
            self.ctx.verify_mode = ssl.CERT_NONE

    def _call(self, method, path, payload=None, timeout=60):
        headers = {"Authorization": "Bearer %s" % self.token} if self.token else {}
        # Jamais de nouvel essai automatique sur une action (un clone en double, non merci).
        retries = 3 if method == "GET" else 1
        res = http_request(self.base + path, method, payload, headers=headers,
                           ssl_ctx=self.ctx, retries=retries, timeout=timeout)
        if isinstance(res, dict) and res.get("status") not in (None, "ok"):
            raise RuntimeError("Crafty : %s %s" % (res.get("error"), res.get("error_data", "")))
        return res.get("data") if isinstance(res, dict) else res

    def login(self, username, password, totp=None):
        payload = {"username": username, "password": password}
        if totp:
            payload["totp"] = totp
        data = self._call("POST", "/api/v2/auth/login", payload)
        self.token = data["token"]

    def servers(self):
        return self._call("GET", "/api/v2/servers") or []

    def server(self, sid):
        return self._call("GET", "/api/v2/servers/%s" % sid)

    def stats(self, sid):
        return self._call("GET", "/api/v2/servers/%s/stats" % sid) or {}

    def action(self, sid, action, timeout=60):
        return self._call("POST", "/api/v2/servers/%s/action/%s" % (sid, action), timeout=timeout)

    def patch(self, sid, fields):
        return self._call("PATCH", "/api/v2/servers/%s" % sid, fields)

    def stop_and_wait(self, sid, timeout=180):
        self.action(sid, "stop_server")
        t0 = time.time()
        while time.time() - t0 < timeout:
            time.sleep(3)
            if not self.stats(sid).get("running"):
                return True
        return False

    def clone(self, sid):
        before = {s["server_id"] for s in self.servers()}
        new_id = None
        try:
            # Crafty copie tout le dossier avant de répondre : la réponse peut être longue.
            data = self.action(sid, "clone_server", timeout=1800) or {}
            new_id = data.get("new_server_id") if isinstance(data, dict) else None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            warn("Pas de réponse de Crafty au clonage (%s), je surveille l'apparition du clone…" % e)
        t0 = time.time()
        while not new_id and time.time() - t0 < 1800:
            diff = {s["server_id"] for s in self.servers()} - before
            if diff:
                new_id = diff.pop()
                break
            time.sleep(3)
        if not new_id:
            raise RuntimeError("Impossible de retrouver le serveur cloné.")
        return new_id


def map_path(path, mappings):
    """Convertit un chemin vu par Crafty (ex. dans Docker) en chemin local."""
    for src, dst in mappings:
        if path == src or path.startswith(src.rstrip("/") + "/"):
            return dst.rstrip("/") + path[len(src.rstrip("/")):]
    return path


# --------------------------------------------------------------------------- #
#  Application des changements
# --------------------------------------------------------------------------- #

def copy_owner(ref_path, target_path):
    """Si on tourne en root, donne aux nouveaux fichiers le propriétaire du dossier de référence."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    try:
        st = os.stat(ref_path)
        os.chown(target_path, st.st_uid, st.st_gid)
    except OSError:
        pass


def apply_plan(mods, extra, mods_dir, backup_dir, keep_incompatible=False, dry_run=False):
    """Met à jour le dossier mods/ (d'un clone). Renvoie un journal [(niveau, texte)]."""
    log = []
    if not dry_run:
        os.makedirs(backup_dir, exist_ok=True)
        copy_owner(mods_dir, backup_dir)

    def move_away(m, why):
        dest = os.path.join(backup_dir, m.filename)
        if dry_run:
            log.append(("info", "[simulation] déplacerait %s vers %s (%s)" % (m.filename, backup_dir, why)))
            return
        shutil.move(os.path.join(mods_dir, m.filename), dest)
        log.append(("info", "%s déplacé dans %s (%s)" % (m.filename, os.path.basename(backup_dir), why)))

    def fetch(new, label):
        if not new.get("url"):
            log.append(("manuel", "%s : téléchargement manuel requis (distribution API interdite) : %s"
                        % (label, new.get("page", ""))))
            return False
        dest = os.path.join(mods_dir, new["filename"])
        if dry_run:
            log.append(("info", "[simulation] téléchargerait %s" % new["filename"]))
            return True
        try:
            download_file(new["url"], dest, new.get("hashes"))
            copy_owner(mods_dir, dest)
            log.append(("ok", "%s -> %s" % (label, new["filename"])))
            return True
        except Exception as e:
            log.append(("erreur", "%s : échec du téléchargement (%s)" % (label, e)))
            return False

    for m in mods:
        if m.status == "same":
            log.append(("ok", "%s conservé (déjà compatible)" % m.display_name))
        elif m.status in ("update", "replace"):
            # On télécharge d'abord, on ne retire l'ancien qu'en cas de succès.
            same_name = m.new["filename"] == m.filename
            if same_name and not dry_run:
                # Même nom de fichier : on sauvegarde d'abord l'ancien.
                move_away(m, "ancienne version")
                if not fetch(m.new, m.display_name):
                    shutil.move(os.path.join(backup_dir, m.filename), os.path.join(mods_dir, m.filename))
                    log.append(("erreur", "%s : ancienne version remise en place" % m.display_name))
            elif fetch(m.new, m.display_name):
                move_away(m, "ancienne version")
        elif m.status in ("incompatible", "unknown"):
            if keep_incompatible:
                log.append(("attention", "%s laissé en place alors qu'il n'est pas vérifié/compatible"
                            % m.display_name))
            else:
                move_away(m, "pas de version compatible" if m.status == "incompatible"
                          else "non identifié : à réinstaller à la main si besoin")
    for e in extra:
        if e["new"]:
            fetch(e["new"], "%s (dépendance)" % e["name"])
        else:
            log.append(("attention", "Dépendance requise %s introuvable pour cette version" % e["name"]))
    return log


def launch_jar_name(command):
    """Nom du jar dans une commande de lancement (« java -Xmx2G -jar fabric-server-launch.jar nogui »)."""
    m = re.search(r"-jar\s+(?:\"([^\"]+)\"|'([^']+)'|(\S+))", command or "")
    return (m.group(1) or m.group(2) or m.group(3)) if m else None


def crafty_launch_jar(crafty, sid):
    """Jar lancé par Crafty pour ce serveur, lu dans sa commande d'exécution (API)."""
    try:
        return launch_jar_name((crafty.server(sid) or {}).get("execution_command"))
    except Exception:
        return None


def replace_launch_jar(directory, jar_name, backup_dir, fetch):
    """Installe un nouveau jar SOUS LE MÊME NOM que l'ancien, qui est mis de côté.
    fetch(chemin) écrit le nouveau fichier ; s'il échoue, l'ancien jar n'est pas touché."""
    dest = os.path.join(directory, jar_name)
    tmp = dest + ".nouveau"
    fetch(tmp)
    if os.path.isfile(dest):
        shutil.move(dest, os.path.join(backup_dir, os.path.basename(jar_name)))
    os.replace(tmp, dest)
    copy_owner(directory, dest)


def fabric_launcher(target):
    """(URL, nom par défaut) du lanceur serveur Fabric pour `target`."""
    loaders = http_request("%s/versions/loader/%s" % (FABRIC_META, urllib.parse.quote(target)))
    if not loaders:
        raise RuntimeError("Fabric ne supporte pas encore %s" % target)
    loader = next((l["loader"]["version"] for l in loaders if l["loader"].get("stable")),
                  loaders[0]["loader"]["version"])
    installers = http_request(FABRIC_META + "/versions/installer")
    installer = next((i["version"] for i in installers if i.get("stable")), installers[0]["version"])
    name = "fabric-server-mc.%s-loader.%s-launcher.%s.jar" % (target, loader, installer)
    url = "%s/versions/loader/%s/%s/%s/server/jar" % (FABRIC_META, target, loader, installer)
    return url, name


def update_server_jar(loader, target, new_dir, backup_dir, crafty=None, new_id=None,
                      dry_run=False, current=None):
    """Remplace le lanceur serveur quand c'est automatisable (Fabric). Renvoie des lignes de journal.

    Le nouveau lanceur prend le NOM du jar que Crafty lance (lu dans sa commande d'exécution) :
    rien à changer dans Crafty. Sans Crafty, le nom du lanceur en place est gardé s'il ne contient
    pas de numéro de version."""
    log = []
    if loader != "fabric":
        hint = {
            "neoforge": "https://neoforged.net/ (installeur -> 'java -jar neoforge-XXX-installer.jar --installServer')",
            "forge": "https://files.minecraftforge.net/ (installeur -> 'java -jar forge-XXX-installer.jar --installServer')",
            "quilt": "https://quiltmc.org/install/server/",
        }.get(loader, "le site du loader")
        log.append(("manuel", "Jar serveur %s à mettre à jour à la main pour %s : %s" % (loader, target, hint)))
        return log
    url, default_name = fabric_launcher(target)
    if crafty and new_id:
        name = crafty_launch_jar(crafty, new_id)
    else:
        existing = sorted(e for e in os.listdir(new_dir)
                          if e.lower().startswith("fabric-server") and e.lower().endswith(".jar"))
        name = next((e for e in existing if not (current and current in e)), None)
    keep = bool(name)
    name = name or default_name
    if dry_run:
        log.append(("info", "[simulation] lanceur Fabric %s installé sous le nom %s" % (default_name, name)))
    else:
        replace_launch_jar(new_dir, name, backup_dir, lambda dest: download_file(url, dest))
        log.append(("ok", "Lanceur Fabric %s installé%s" % (
            default_name, " sous le nom %s (celui de la commande de lancement, ancien mis de côté)" % name
            if name != default_name else "")))
    if not keep:
        if crafty and new_id and not dry_run:
            log += crafty_switch_jar(crafty, new_id, name, "clone")
        elif not crafty:
            log.append(("manuel", "Pense à lancer le serveur avec %s au lieu de l'ancien jar." % name))

    # Minecraft « vanilla » utilisé par le lanceur : à re-télécharger, et à renommer s'il porte la version
    props = os.path.join(new_dir, "fabric-server-launcher.properties")
    vanilla = "server.jar"
    text = None
    if os.path.isfile(props):
        with open(props, encoding="utf-8", errors="replace") as f:
            text = f.read()
        m = re.search(r"^serverJar=(.+)$", text, re.M)
        if m:
            vanilla = m.group(1).strip()
    vpath = os.path.join(new_dir, vanilla)
    if os.path.isfile(vpath) and not dry_run:
        shutil.move(vpath, os.path.join(backup_dir, os.path.basename(vanilla)))
        log.append(("info", "%s (Minecraft %s) mis de côté : le lanceur Fabric téléchargera le %s"
                    % (vanilla, current or "d'origine", target)))
    if text is not None and current and current in vanilla:
        new_vanilla = vanilla.replace(current, target)
        if not dry_run:
            with open(props, "w", encoding="utf-8") as f:
                f.write(re.sub(r"^serverJar=.+$", "serverJar=" + new_vanilla, text, flags=re.M))
        log.append(("ok", "fabric-server-launcher.properties : serverJar=%s -> %s" % (vanilla, new_vanilla)))
    return log


def write_report(path, ctx, mods, extra, log):
    lines = [
        "# Migration des mods - %s" % datetime.now().strftime("%Y-%m-%d %H:%M"),
        "",
        "- Serveur source : `%s`" % ctx["source_dir"],
        "- Nouvelle installation : `%s`" % ctx["dest_dir"],
        "- Loader : %s" % ctx["loader"],
        "- Minecraft : %s -> %s" % (ctx["current"], ctx["target"]),
        "",
        "## Mods",
        "",
        "| État | Mod | Ancienne version | Nouvelle version | Source |",
        "|---|---|---|---|---|",
    ]
    for m in mods:
        newv = m.new["version_number"] if m.new else "-"
        lines.append("| %s | %s | %s | %s | %s |" % (
            STATUS_LABEL[m.status], m.display_name, m.display_version, newv, m.source or "-"))
    for e in extra:
        lines.append("| [DEP] | %s | (absent) | %s | modrinth |" % (
            e["name"], e["new"]["version_number"] if e["new"] else "-"))
    lines += ["", "## Journal", ""]
    lines += ["- **%s** : %s" % (lvl, txt) for lvl, txt in log]
    lines += ["", "## À vérifier", "",
              "- Démarrer le nouveau serveur et lire `logs/latest.log` (mods manquants, crash au démarrage).",
              "- Les fichiers de `config/` peuvent changer de format entre versions de mods.",
              "- Les clients doivent installer les mêmes versions de mods (côté client).",
              "- Faire une sauvegarde du monde avant de l'ouvrir dans la nouvelle version "
              "(une mise à jour de monde est irréversible).", ""]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


# --------------------------------------------------------------------------- #
#  Programme principal
# --------------------------------------------------------------------------- #

def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Met à jour les mods d'un serveur Minecraft pour une nouvelle version.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Exemples :
  # Avec Crafty Controller (mot de passe demandé, ou variable CRAFTY_PASSWORD)
  python3 mc_mod_migrator.py --crafty-url https://localhost:8443 --crafty-user admin --insecure

  # Crafty en Docker : chemin des serveurs dans le conteneur -> sur l'hôte
  python3 mc_mod_migrator.py --crafty-url https://localhost:8443 --crafty-user admin \\
      --insecure --path-map /crafty/servers=/opt/crafty/servers

  # Sans Crafty : dossier local, copie dans un nouveau dossier
  python3 mc_mod_migrator.py --server-dir /srv/minecraft/survie

  # Analyse seule (aucune modification)
  python3 mc_mod_migrator.py --server-dir /srv/minecraft/survie --analyse-only
""")
    src = p.add_argument_group("Serveur source")
    src.add_argument("--server-dir", help="Dossier du serveur (mode sans Crafty).")
    src.add_argument("--dest-dir", help="Dossier de la copie (mode sans Crafty). "
                                        "Défaut : <server-dir>_<version>.")
    cr = p.add_argument_group("Crafty Controller")
    cr.add_argument("--crafty-url", default=os.environ.get("CRAFTY_URL"),
                    help="URL de Crafty, ex. https://localhost:8443 (ou CRAFTY_URL).")
    cr.add_argument("--crafty-user", default=os.environ.get("CRAFTY_USER"))
    cr.add_argument("--crafty-token", default=os.environ.get("CRAFTY_TOKEN"),
                    help="Jeton API Crafty (évite le login ; ou CRAFTY_TOKEN).")
    cr.add_argument("--crafty-server", help="ID (UUID) ou nom du serveur dans Crafty.")
    cr.add_argument("--insecure", action="store_true",
                    help="Accepter le certificat auto-signé de Crafty.")
    cr.add_argument("--path-map", action="append", default=[], metavar="CRAFTY=LOCAL",
                    help="Correspondance de chemins si Crafty tourne en Docker (répétable).")
    opt = p.add_argument_group("Options")
    opt.add_argument("--target", help="Version Minecraft visée (sinon demandée).")
    opt.add_argument("--current", help="Forcer la version Minecraft actuelle.")
    opt.add_argument("--loader", choices=KNOWN_LOADERS, help="Forcer le loader.")
    opt.add_argument("--snapshots", action="store_true", help="Proposer aussi les snapshots.")
    opt.add_argument("--survey", type=int, default=20,
                     help="Nombre de versions à sonder pour la compatibilité (défaut 20, 0 = non).")
    opt.add_argument("--curseforge-key", default=os.environ.get("CURSEFORGE_API_KEY"),
                     help="Clé API CurseForge (ou CURSEFORGE_API_KEY) pour les mods absents de Modrinth.")
    opt.add_argument("--allow-unstable", action="store_true",
                     help="Prendre la version la plus récente de chaque mod, même si c'est une bêta/alpha "
                          "et qu'une stable existe (sans poser de question).")
    opt.add_argument("--keep-incompatible", action="store_true",
                     help="Laisser dans mods/ les mods incompatibles ou non identifiés.")
    opt.add_argument("--proxy-dir", action="append", default=[], metavar="DOSSIER",
                     help="Dossier d'un proxy Velocity (sinon cherché parmi les serveurs Crafty).")
    opt.add_argument("--no-proxy", action="store_true", help="Ne pas vérifier le proxy.")
    opt.add_argument("--update-proxy", action="store_true",
                     help="Proposer de cloner/mettre à jour le proxy même s'il convient déjà.")
    opt.add_argument("--stale-months", type=int, default=6,
                     help="Mois sans mise à jour au-delà desquels un mod/plugin est jugé ancien (défaut 6).")
    opt.add_argument("--no-server-jar", action="store_true",
                     help="Ne pas toucher au jar du serveur (Fabric).")
    opt.add_argument("--analyse-only", action="store_true", help="Analyse seule, aucune modification.")
    opt.add_argument("--dry-run", action="store_true",
                     help="Tout simuler : ni clone, ni copie, ni téléchargement.")
    opt.add_argument("-y", "--yes", action="store_true", help="Répondre oui / valeur par défaut partout.")
    p.add_argument("--version", action="version", version=__version__)
    return p.parse_args(argv)


def select_crafty_server(crafty, wanted):
    servers = crafty.servers()
    if not servers:
        die("Aucun serveur visible dans Crafty pour cet utilisateur.")
    if wanted:
        for s in servers:
            if wanted in (s.get("server_id"), s.get("server_name")):
                return s
        die("Serveur '%s' introuvable dans Crafty." % wanted)
    say("Serveurs Crafty :")
    idx = choose("Serveur à migrer", ["%s  (%s)" % (s.get("server_name"), s.get("server_id"))
                                      for s in servers])
    return servers[idx]


def main(argv=None):
    global ASSUME_YES
    args = parse_args(argv)
    ASSUME_YES = args.yes
    global STALE_MONTHS
    STALE_MONTHS = args.stale_months
    mappings = []
    for pm in args.path_map:
        if "=" not in pm:
            die("--path-map attend CRAFTY=LOCAL (reçu : %s)" % pm)
        mappings.append(tuple(pm.split("=", 1)))

    # ------------------------------------------------------------------ source
    crafty, server_info, server_dir = None, None, None
    title("1. Serveur source")
    if args.crafty_url:
        crafty = Crafty(args.crafty_url, args.insecure)
        try:
            if args.crafty_token:
                crafty.token = args.crafty_token
            else:
                user = args.crafty_user or ask("Utilisateur Crafty")
                pwd = os.environ.get("CRAFTY_PASSWORD") or getpass.getpass("Mot de passe Crafty : ")
                try:
                    crafty.login(user, pwd)
                except HttpError as e:
                    if "2FA" in e.body or "totp" in e.body.lower():
                        crafty.login(user, pwd, ask("Code 2FA"))
                    else:
                        raise
            server_info = select_crafty_server(crafty, args.crafty_server)
            server_info = crafty.server(server_info["server_id"])
        except ssl.SSLError as e:
            die("Certificat refusé (%s). Ajoute --insecure si Crafty utilise un certificat auto-signé." % e)
        except (HttpError, RuntimeError, urllib.error.URLError) as e:
            die("Connexion à Crafty impossible : %s" % e)
        server_dir = map_path(server_info["path"], mappings)
        say("Serveur : %s" % server_info.get("server_name"))
        say("Dossier : %s%s" % (server_dir, "" if server_dir == server_info["path"]
                                else "  (Crafty : %s)" % server_info["path"]))
        if not os.path.isdir(server_dir):
            die("Ce dossier n'est pas accessible depuis cette machine. Lance le script sur l'hôte "
                "de Crafty, ou utilise --path-map si Crafty tourne dans Docker.")
    else:
        server_dir = args.server_dir or ask("Dossier du serveur Minecraft")
        if not server_dir or not os.path.isdir(server_dir):
            die("Dossier introuvable : %s" % server_dir)
        server_dir = os.path.abspath(server_dir)
        say("Dossier : %s" % server_dir)

    # ------------------------------------------------------------- mods + loader
    title("2. Mods installés et version actuelle")
    mods_dir = os.path.join(server_dir, "mods")
    mods = scan_mods(mods_dir)
    if not mods:
        die("Aucun .jar dans %s" % mods_dir)
    disabled = [f for f in os.listdir(mods_dir) if f.lower().endswith((".disabled", ".jar.old"))]
    say("%d mod(s) trouvé(s) dans mods/%s" % (
        len(mods), " (+%d désactivé(s), ignoré(s))" % len(disabled) if disabled else ""))
    bad = [m.filename for m in mods if m.meta["bad"]]
    if bad:
        warn("Jar(s) illisible(s) : %s" % ", ".join(bad))

    loader, why = (args.loader, "forcé") if args.loader else detect_loader(server_dir, mods)
    if not loader:
        idx = choose("Loader non détecté, lequel utilises-tu", list(KNOWN_LOADERS))
        loader = KNOWN_LOADERS[idx]
    else:
        say("Loader détecté : %s (%s)" % (loader, why))
        if not ask_yes_no("C'est bien ça ?", True):
            loader = KNOWN_LOADERS[choose("Loader", list(KNOWN_LOADERS))]

    say("Identification des mods sur Modrinth…")
    try:
        modrinth_identify(mods)
    except Exception as e:
        die("Modrinth injoignable : %s" % e)
    unknown = [m for m in mods if not m.source]
    if unknown and args.curseforge_key:
        say("Recherche de %d mod(s) sur CurseForge…" % len(unknown))
        try:
            curseforge_identify(unknown, args.curseforge_key)
        except Exception as e:
            warn("CurseForge : %s" % e)
    n_id = len([m for m in mods if m.source])
    say("%d/%d mods identifiés." % (n_id, len(mods)))
    if len(mods) - n_id and not args.curseforge_key:
        say("    (astuce : --curseforge-key permet d'identifier les mods hors Modrinth)")

    # Version actuelle : indices du serveur + intersection des versions des mods
    detected = detect_mc_version(server_dir)
    if crafty:
        try:
            v = str(crafty.stats(server_info["server_id"]).get("version") or "")
            m = re.search(VERSION_RE, v)
            if m:
                detected.insert(0, ("Crafty (dernier ping)", m.group(1)))
        except Exception:
            pass
    common = None
    for m in mods:
        if m.current_game_versions:
            gv = set(m.current_game_versions)
            common = gv if common is None else common & gv
    for src, v in detected:
        say("  indice : %-40s -> %s" % (src, v))
    if common:
        say("  versions communes à tous les mods identifiés : %s" % ", ".join(sorted(common)))
    default_current = args.current or (detected[0][1] if detected else
                                       (sorted(common)[-1] if common else None))
    if args.current:
        current = args.current
    elif default_current:
        src = detected[0][0] if detected else "les versions communes des mods"
        if ask_yes_no("Version actuelle détectée : %s (d'après %s). Tu confirmes ?"
                      % (default_current, src), True):
            current = default_current
        else:
            current = ask("Quelle est la version Minecraft actuelle ? (ex. 1.21.1)")
    else:
        current = ask("Version actuelle non détectée. Quelle est-elle ? (ex. 1.21.1)")
    if not current:
        die("Version actuelle inconnue.")

    # ------------------------------------------------------------------- proxy
    try:
        versions = fetch_mc_versions(args.snapshots)
    except Exception as e:
        die("Impossible de récupérer la liste des versions : %s" % e)
    releases = [v["id"] for v in versions if v.get("type") == "release"]

    title("3. Proxy")
    proxy = None
    tmpdir = tempfile.mkdtemp(prefix="mc_mod_migrator_")
    atexit.register(shutil.rmtree, tmpdir, True)
    if args.no_proxy:
        say("Vérification du proxy désactivée (--no-proxy).")
    else:
        proxy = check_proxy(crafty, mappings, args.proxy_dir, server_dir, mods, tmpdir,
                            (server_info or {}).get("server_id"), (server_info or {}).get("server_name"),
                            releases)

    # ------------------------------------------------------------ version cible
    title("4. Version Minecraft visée")
    mrv = ModrinthVersions(MODRINTH_LOADERS[loader])
    ids = [v["id"] for v in versions]
    release = {v["id"]: v.get("releaseTime") for v in versions}
    if current in ids:
        newer = ids[: ids.index(current)]
    else:
        warn("Version actuelle '%s' absente du manifeste, toutes les versions sont proposées." % current)
        newer = ids[:20]
    target = args.target
    if not target:
        if not newer:
            say("Tu es déjà sur la dernière version (%s). Rien à migrer." % current)
            return 0
        shown = newer[:20]
        scores, total = ({}, 0)
        if args.survey:
            say("Récupération des versions des mods sur Modrinth…")
            scores, total = survey_versions(mods, mrv, shown[: args.survey])
        support = {v: proxy_support(proxy, v, release.get(v)) for v in shown} if proxy else {}
        best_ok = next((v for v in shown if support.get(v) not in PROXY_BLOCKING), None)
        labels = []
        pad = "\n" + " " * 17
        for v in shown:
            s = scores.get(v)
            label = v
            if s is not None:
                label = "%-10s %2d stables, %2d bêta/alpha seulement, %2d absents  (sur %d)" % (
                    v, len(s["stable"]), len(s["unstable"]), len(s["absent"]), total)
            if proxy:
                label += pad + proxy_label(proxy, v, support[v])
            if s is not None and s["unstable"]:
                label += pad + "bêta/alpha : " + ", ".join(
                    n if t == "beta" else "%s (%s)" % (n, t) for n, t in s["unstable"])
            if s is not None and s["absent"]:
                label += pad + "absents    : " + ", ".join(s["absent"])
            labels.append(label)
        if proxy:
            top, by = proxy_max(proxy)
            if top:
                say("Avec le proxy %s, Minecraft %s au maximum (limité par : %s)." % (proxy.name, top, ", ".join(by)))
        say("Versions plus récentes que %s (mods identifiés sur Modrinth) :" % current)
        default = 0
        # Par défaut : on écarte les versions qu'aucun build du proxy n'accepte, puis la plus récente
        # parmi celles qui couvrent le plus de mods, en privilégiant les stables.
        candidates = [v for v in shown if support.get(v) not in PROXY_BLOCKING] or shown
        if scores or support:
            def key(v):
                s = scores.get(v) or {"stable": [], "unstable": []}
                return (PROXY_RANK.get(support.get(v), 1),
                        len(s["stable"]) + len(s["unstable"]), len(s["stable"]))
            best = max(key(v) for v in candidates)
            default = shown.index(next(v for v in candidates if key(v) == best))
        else:
            default = shown.index(candidates[0])
        while True:
            target = shown[choose("Version visée", labels, default)]
            if not proxy or support.get(target) not in PROXY_BLOCKING:
                break
            target = proxy_fallback(proxy, target, best_ok)
            if target:
                break
            if ASSUME_YES:  # pas de réponse interactive possible : on ne boucle pas
                say("Aucune version compatible avec le proxy retenue (--yes). Abandon, rien n'a été modifié.")
                return 0
    else:
        if target not in ids:
            warn("'%s' n'est pas dans la liste officielle, on continue quand même." % target)
        if proxy and proxy_support(proxy, target, release.get(target)) in PROXY_BLOCKING:
            best_ok = next((v for v in newer if proxy_support(proxy, v, release.get(v)) not in PROXY_BLOCKING),
                           None)
            target = proxy_fallback(proxy, target, best_ok)
            if not target:
                say("Abandon. Rien n'a été modifié.")
                return 0
    say("Migration envisagée : %s %s -> %s" % (loader, current, target))

    # ----------------------------------------------------------------- analyse
    title("5. Compatibilité des mods avec %s" % target)
    extra = analyse_target(mods, loader, target, mrv, args.curseforge_key, args.allow_unstable)
    print_plan(mods, extra, target)
    if propose_mod_replacements(mods, mrv, target, releases, args.allow_unstable):
        extra = resolve_dependencies(mods, mrv, target)
        say()
        say("Plan mis à jour avec les remplaçants :")
        print_plan(mods, extra, target)

    proxy_status = None
    if proxy:
        title("6. Proxy %s pour %s" % (proxy.name, target))
        plan_proxy_plugins(proxy, target)
        proxy_status = print_proxy_target(proxy, target, release.get(target))

    # ------------------------------------------------------------ espace disque
    title("7. Java")
    java = check_java(versions, target, server_dir, (server_info or {}).get("execution_command"))

    # ------------------------------------------------------------ espace disque
    title("8. Espace disque")
    dest_parent = os.path.dirname(os.path.abspath(args.dest_dir) if args.dest_dir
                                  else server_dir.rstrip("/\\"))
    disk_ok = check_disk(server_dir, dest_parent)

    if args.analyse_only:
        say("\nAnalyse terminée (--analyse-only), aucune modification.")
        return 0
    if not args.allow_unstable:
        confirm_unstable(mods, target)
    blocking = [m for m in mods if m.status in ("incompatible", "unknown")]
    if blocking:
        warn("%d mod(s) n'ont pas de version vérifiée pour %s. Ils seront %s." % (
            len(blocking), target,
            "laissés en place" if args.keep_incompatible else "retirés de mods/ du clone (sauvegardés à côté)"))
        if not ask_yes_no("Continuer malgré tout ?", False):
            say("Abandon. Rien n'a été modifié.")
            return 0
    if not disk_ok and not ask_yes_no("Espace disque insuffisant. Continuer quand même ?", False):
        say("Abandon. Rien n'a été modifié.")
        return 0
    if java["missing"] and not ask_yes_no(
            "Java %s n'est pas installé : le clone ne pourra pas démarrer avant. Continuer quand même ?"
            % java["need"], False):
        say("Abandon. Rien n'a été modifié.")
        return 0

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    log = []
    proxy_clone = None
    plugin_updates = [p for p in proxy.plugins if p.status in ("update", "replace")] if proxy else []
    # On ne propose de toucher au proxy que si c'est nécessaire pour la version visée
    # (ou si l'utilisateur le demande avec --update-proxy).
    proxy_needed = bool(proxy) and (proxy_status in PROXY_UPDATE_NEEDED or bool(plugin_updates))
    if proxy and not proxy_needed and not args.update_proxy:
        say()
        say("[OK] Le proxy %s convient déjà à %s : il n'est pas modifié "
            "(--update-proxy pour le mettre à jour quand même)." % (proxy.name, target))
    elif proxy and (proxy.update_available or plugin_updates or args.update_proxy):
        say()
        proxy_new_name = proxy_clone_name(proxy, crafty, target)
        say("Le proxy %s va être cloné sous le nom « %s ». Seul ce clone sera mis à jour (Velocity, "
            "plugins) ; %s reste intact." % (proxy.name, proxy_new_name, proxy.name))
        if ask_yes_no("Créer le clone « %s » et le mettre à jour, AVANT la migration du serveur ?" % proxy_new_name,
                      proxy_status in PROXY_UPDATE_NEEDED):
            if proxy.update_available and not choose_proxy_build(proxy, target):
                proxy.latest = None
            confirm_proxy_plugins(proxy, target, args.allow_unstable)
            proxy_log, proxy_clone = clone_and_update_proxy(proxy, crafty, mappings, target, stamp,
                                                            args.dry_run)
            log += proxy_log
            for lvl, txt in log:
                say("  %-9s %s" % ("[" + lvl + "]", txt))
        else:
            log.append(("manuel", "Proxy %s non mis à jour." % proxy.name))
            if proxy_status in PROXY_UPDATE_NEEDED:
                warn("Sans mise à jour du proxy, les joueurs en %s ne pourront pas se connecter." % target)

    # ------------------------------------------------------------ clone / copie
    title("9. Nouvelle installation")
    new_dir, new_id = None, None
    if crafty:
        if not ask_yes_no("Cloner '%s' dans Crafty pour la version %s ?" % (
                server_info.get("server_name"), target), True):
            say("Abandon. Rien n'a été modifié.")
            return 0
        sid = server_info["server_id"]
        if args.dry_run:
            say("[simulation] clone Crafty non effectué, on travaille en lecture seule.")
            new_dir = server_dir
        else:
            if crafty.stats(sid).get("running"):
                warn("Le serveur tourne : Crafty exige qu'il soit arrêté pour le cloner.")
                if not ask_yes_no("L'arrêter maintenant ?", False):
                    say("Abandon. Rien n'a été modifié.")
                    return 0
                if not crafty.stop_and_wait(sid):
                    die("Le serveur ne s'est pas arrêté à temps.")
            say("Clonage en cours (copie complète du dossier, ça peut prendre un moment)…")
            try:
                new_id = crafty.clone(sid)
            except (HttpError, RuntimeError) as e:
                die("Échec du clonage : %s" % e)
            new_info = crafty.server(new_id)
            new_dir = map_path(new_info["path"], mappings)
            new_name = unique_name(crafty, clone_name(server_info.get("server_name"), target), ignore_id=new_id)
            try:
                crafty.patch(new_id, {"server_name": new_name})
            except Exception as e:
                warn("Renommage du clone impossible (%s)." % e)
                new_name = new_info.get("server_name")
            say("Clone créé : %s (%s)" % (new_name, new_id))
            say("Dossier    : %s" % new_dir)
            if not os.path.isdir(os.path.join(new_dir, "mods")):
                die("Le dossier mods/ du clone est introuvable : %s (vérifie --path-map)." % new_dir)
    else:
        default_dest = args.dest_dir or clone_dir(server_dir, target)
        if not ask_yes_no("Copier le serveur dans un nouveau dossier pour la version %s ?" % target, True):
            say("Abandon. Rien n'a été modifié.")
            return 0
        new_dir = os.path.abspath(ask("Dossier de destination", default_dest))
        if os.path.exists(new_dir):
            die("%s existe déjà : je préfère ne rien écraser." % new_dir)
        if args.dry_run:
            say("[simulation] copie non effectuée.")
            new_dir = server_dir
        else:
            say("Copie en cours…")
            shutil.copytree(server_dir, new_dir, symlinks=True)
            say("Copie terminée : %s" % new_dir)

    # ---------------------------------------------------------- téléchargements
    title("10. Mise à jour des mods dans la nouvelle installation")
    new_mods_dir = os.path.join(new_dir, "mods")
    backup_dir = os.path.join(new_dir, "mods_retires_%s_%s" % (current, stamp))
    # Les objets Mod pointent vers l'ancien dossier : seuls les noms de fichiers servent ici.
    proxy_log_len = len(log)
    log += apply_plan(mods, extra, new_mods_dir, backup_dir, args.keep_incompatible, args.dry_run)
    if not args.no_server_jar:
        try:
            log += update_server_jar(loader, target, new_dir, backup_dir, crafty, new_id, args.dry_run,
                                     current)
        except Exception as e:
            log.append(("erreur", "Mise à jour du jar serveur impossible : %s" % e))
    if java["path"]:
        if args.dry_run:
            log.append(("info", "[simulation] Java du clone -> %s" % java["path"]))
        elif crafty and new_id:
            log += apply_java(crafty, new_id, java["path"], java["from_ua"], "clone")
        else:
            log.append(("manuel", "Lance le clone avec Java %s : %s" % (java["need"], java["path"])))
    elif java["missing"]:
        log.append(("manuel", "Installe Java %s et choisis-le pour le clone avant de le démarrer." % java["need"]))
    for lvl, txt in log[proxy_log_len:]:
        say("  %-9s %s" % ("[" + lvl + "]", txt))

    report = os.path.join(new_dir, "rapport_migration_%s.md" % stamp)
    if not args.dry_run:
        write_report(report, {"source_dir": server_dir, "dest_dir": new_dir, "loader": loader,
                              "current": current, "target": target}, mods, extra, log)
        copy_owner(new_dir, report)

    title("Terminé")
    errors = [t for l, t in log if l in ("erreur", "manuel")]
    if args.dry_run:
        say("Simulation terminée, rien n'a été modifié.")
    else:
        say("Nouvelle installation : %s" % new_dir)
        say("Rapport              : %s" % report)
        say("Mods retirés         : %s" % backup_dir)
    if errors:
        warn("%d point(s) demandent une action manuelle (voir ci-dessus / le rapport)." % len(errors))
    say("Le serveur d'origine n'a pas été modifié%s." % (" (ni le proxy d'origine)" if proxy_clone else ""))
    port = server_port(new_dir)
    say("Le clone écoute sur le même port (%s) que l'original : ne démarre pas les deux en même temps." % port)
    if proxy_clone:
        say("Bascule : arrête le proxy %s et le serveur d'origine, puis démarre le proxy « %s » "
            "et le clone du serveur." % (proxy.name, proxy_clone["name"]))
        say("Retour arrière : l'inverse (arrête les clones, redémarre les originaux).")
    elif proxy:
        say("Bascule : arrête l'original, démarre le clone. L'entrée '%s' du proxy %s n'a pas à changer."
            % ("', '".join(proxy.entries), proxy.name))
    say("Surveille ensuite logs/latest.log du clone.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say("\nInterrompu.")
        sys.exit(130)
