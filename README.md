# Mise à jour des mods lors d'une mise à jour Minecraft

`mc_mod_migrator.py` prépare la migration d'un serveur Minecraft moddé vers une nouvelle version,
**sans toucher au serveur d'origine** :

1. **Serveur source** : sélection via l'API de [Crafty Controller](https://craftycontrol.com/) (v4, API v2)
   ou via un simple dossier.
2. **Version actuelle et loader** : détection automatique (logs, jars, `libraries/`, métadonnées des mods),
   confirmée par l'utilisateur.
3. **Version visée** : liste des versions plus récentes (manifeste officiel Mojang), avec pour chacune
   le nombre de mods disponibles en version stable, ceux disponibles seulement en bêta/alpha,
   et ceux absents. La version proposée par défaut est la plus récente parmi celles qui couvrent
   le plus de mods, en privilégiant les versions stables.
4. **Analyse des mods** : chaque `.jar` de `mods/` est identifié par son empreinte SHA-1 sur Modrinth
   (et par empreinte sur CurseForge si une clé API est fournie). Pour chacun, le script cherche
   une version compatible avec la version visée et le loader, et repère les dépendances requises manquantes.
   La version stable est toujours préférée ; pour un mod qui n'existe qu'en bêta/alpha, le script
   demande s'il faut la prendre ou retirer le mod du clone.
5. **Proxy Velocity** (vérifié **avant** le choix de la version visée) : le script retrouve le proxy
   qui déclare ce serveur dans son `velocity.toml` (parmi les serveurs Crafty, ou via `--proxy-dir`),
   d'après son port. Si ce port est aussi utilisé par un autre serveur Crafty, ou si plusieurs entrées
   correspondent, il demande quelle entrée désigne ce serveur ; chaque proxy est marqué « en service »
   ou « arrêté » (Crafty, ou processus local), et celui en service est proposé par défaut.
   lit dans le jar en place la liste exacte des versions de Minecraft qu'il accepte (classe
   `ProtocolVersion`), puis fait de même pour quelques builds plus récents (API PaperMC),
   téléchargés dans un dossier temporaire : le dernier de la branche en place et, pour chaque
   version majeure, le plus récent et le plus récent stable (version sans `-SNAPSHOT`, canal stable).
   Au choix de la version visée, chaque version indique : proxy OK, mise à jour requise (build
   stable disponible, ou seulement snapshot/expérimental), ou aucun build compatible ; un proxy
   stable est privilégié pour le choix par défaut, et une version sans build compatible demande
   une confirmation. Au moment de la mise à jour, le build est choisi dans la liste (recommandé :
   le plus stable, de préférence dans la même version majeure ; un changement de version
   majeure est signalé).
   Les plugins du proxy sont analysés en même temps (version de Minecraft la plus haute déclarée sur
   Modrinth) : le script annonce la **version de Minecraft maximale atteignable avec ce proxy** et ce
   qui la limite (Velocity ou tel plugin). Une version au-delà n'est jamais proposée par défaut ; si
   elle est choisie quand même, le script avertit que le serveur risque d'être inaccessible et
   propose la version la plus haute compatible. Seuls les plugins absents de Modrinth restent
   « non vérifiables ». Les plugins du proxy (ViaVersion…) sont vérifiés sur Modrinth.
   Si le proxy (Velocity et plugins) convient déjà à la version visée, il n'est pas touché et aucune
   question n'est posée. Sinon, le script propose de **cloner** le proxy **avant** la migration du serveur : Crafty exige
   qu'il soit arrêté le temps de la copie, il est redémarré tel quel juste après. Seul le clone
   (renommé `<proxy> - MC <version>`) reçoit le nouveau Velocity et les plugins à jour, avec sa
   jar installé sous le nom que lance Crafty (comme pour le serveur). Le proxy d'origine reste intact : la bascule
   consiste à arrêter le proxy et le serveur d'origine puis démarrer les deux clones, et le retour
   arrière à faire l'inverse.
   **Plugins et mods anciens** : un plugin qui limite le proxy, ou un mod sans version pour la version
   visée, est jugé « ancien » si son projet n'a pas été mis à jour depuis plus de 6 mois
   (`--stale-months`) ou s'il a au moins 2 versions majeures de Minecraft de retard. Le script demande
   alors s'il existe un remplaçant (fork, nouveau projet) et son lien Modrinth : le remplaçant est
   vérifié, pris en compte dans le calcul du maximum, puis installé à la place de l'ancien (dans le clone).
   Un plugin absent de Modrinth (compatibilité non vérifiable) peut être retiré du clone du proxy
   (proposé par défaut) : il est conservé à part pour être réinstallé à la main. Les plugins qui
   n'existent qu'en bêta/alpha pour la version visée demandent confirmation, comme les mods.
   Si la version **installée** d'un plugin ne déclare pas la version visée alors qu'une version plus
   récente la déclare, sa mise à jour est jugée **nécessaire** (même si Velocity convient déjà) : le
   proxy est marqué « mise à jour de plugin(s) requise » et le clone du proxy est proposé par défaut.
6. **Java** : la version de Java requise par la version visée est lue dans le manifeste Mojang
   (ex. Java 25 pour 26.x) et comparée à celle du serveur (chemin dans la commande Crafty, sinon ligne
   `- java N` de `logs/latest.log`, sinon processus en cours, sinon `java` du terminal). Si elle ne
   suffit pas, le clone est réglé sur un Java installé adapté (même liste que Crafty :
   `update-alternatives --list java`), via le choix de Java de Crafty. Si aucun n'est installé, le
   script le signale et refuse de continuer par défaut.
7. **Espace disque** : la taille du serveur est comparée à l'espace libre (copie + 20 % + 500 Mo).
8. **Clonage** : clone le serveur dans Crafty (action `clone_server`, le clone est renommé
   `<nom> - MC <version>`) ou copie le dossier en mode local.
9. **Mise à jour du clone** : télécharge les nouvelles versions (empreintes vérifiées), met de côté
   les anciennes, les mods incompatibles et non identifiés dans `mods_retires_<ancienne version>_<date>/`,
   et écrit un rapport `rapport_migration_<date>.md`.
   Pour **Fabric**, le lanceur serveur est aussi téléchargé. Il est installé **sous le nom du jar que
   lance Crafty** (lu dans la commande d'exécution du serveur via l'API, ex.
   `java -Xmx2G -jar fabric-server-launch.jar nogui`), l'ancien étant mis de côté : rien à changer dans
   Crafty. La ligne `serverJar` de `fabric-server-launcher.properties` est renommée si elle porte
   l'ancienne version. Pour Forge / NeoForge / Quilt, le script indique la marche à suivre.

Loaders gérés : Fabric, Quilt, Forge, NeoForge.

## Prérequis

- Python 3.8+ (aucune dépendance externe).
- Accès Internet vers `api.modrinth.com`, `piston-meta.mojang.com`, `meta.fabricmc.net`
  (et `api.curseforge.com` si clé CurseForge).
- Avec Crafty : lancer le script **sur la machine qui héberge Crafty** (il lit et écrit directement
  dans les dossiers des serveurs), avec un utilisateur qui a les droits sur ces dossiers.
  L'utilisateur Crafty doit pouvoir créer des serveurs ; la modification de la commande
  de lancement demande un super-utilisateur (sinon le script indique quoi changer à la main).

## Utilisation

Commencer par une analyse, qui ne modifie rien :

```bash
python3 mc_mod_migrator.py --server-dir /srv/minecraft/survie --analyse-only
```

Avec Crafty (le mot de passe est demandé, ou lu dans `CRAFTY_PASSWORD`) :

```bash
python3 mc_mod_migrator.py --crafty-url https://localhost:8443 --crafty-user admin --insecure
```

`--insecure` accepte le certificat auto-signé que Crafty utilise par défaut.

Crafty dans Docker : les chemins vus par Crafty (`/crafty/servers/...`) ne sont pas ceux de l'hôte :

```bash
python3 mc_mod_migrator.py --crafty-url https://localhost:8443 --crafty-user admin --insecure --path-map /crafty/servers=/opt/crafty/servers
```

Options utiles :

| Option | Effet |
|---|---|
| `--target 1.21.4` | Version visée sans la demander |
| `--current 1.21.1` | Forcer la version actuelle |
| `--loader fabric` | Forcer le loader |
| `--curseforge-key KEY` | Identifier aussi les mods absents de Modrinth (ou `CURSEFORGE_API_KEY`) |
| `--allow-unstable` | Prendre la version la plus récente de chaque mod, même bêta/alpha, sans poser de question |
| `--keep-incompatible` | Laisser les mods non compatibles dans `mods/` |
| `--no-server-jar` | Ne pas toucher au jar serveur |
| `--proxy-dir DOSSIER` | Dossier d'un proxy Velocity hors Crafty (répétable) |
| `--no-proxy` | Ne pas vérifier le proxy |
| `--update-proxy` | Proposer de cloner/mettre à jour le proxy même s'il convient déjà à la version visée |
| `--stale-months N` | Mois sans mise à jour au-delà desquels un mod/plugin est jugé ancien (défaut 6) |
| `--dry-run` | Tout simuler, ni clone ni téléchargement |
| `--snapshots` | Proposer aussi les snapshots |
| `-y` | Valeurs par défaut partout (mais refuse de continuer si des mods sont incompatibles) |

## Noms des clones

Le clone est nommé `<nom d'origine> - MC <version visée>`. Si le serveur (ou le proxy) a déjà été migré
avec le script, les suffixes `- MC <version>` et `(Copy)` sont d'abord retirés :
« Fabric 1.21.6 - MC 26.1.2 » migré en 26.3 donne « Fabric 1.21.6 - MC 26.3 ». En mode dossier local,
`survie_26.1.2` donne `survie_26.3`. Si un serveur Crafty porte déjà ce nom, `#2`, `#3`… est ajouté
(et retiré à la migration suivante).

## Limites

- Proxy : seul Velocity est géré. Si la classe `ProtocolVersion` est introuvable dans le jar,
  la compatibilité est déduite de la date du build (« probablement OK »), à confirmer au démarrage.
  Cloner un proxy allumé impose de l'arrêter quelques secondes : tous les joueurs de tous les serveurs
  derrière lui sont déconnectés.
- Le clone garde le port de l'original : pour basculer, arrêter l'original puis démarrer le clone
  (l'entrée du proxy n'a pas à changer).

- Crafty refuse de cloner un serveur allumé : le script propose de l'arrêter.
- Certains auteurs CurseForge interdisent le téléchargement via l'API : ces mods sont signalés
  « téléchargement manuel », avec le lien.
- Les fichiers de `config/` ne sont pas migrés automatiquement : à vérifier si un mod change de format.
- Faire une sauvegarde du monde avant de lancer le clone : la conversion d'un monde vers une version
  plus récente est irréversible.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

Les tests sont hors-ligne : les API sont simulées.
