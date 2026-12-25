<p align="center"><img src="octophage/web/img/logo.png" alt="" width="120"></p>

# OctoPhage

Analyse de l'occupation d'un disque : scan rapide en Python (bibliothèque standard
uniquement), résultats mémorisés dans SQLite, rapport interactif (ECharts) dans une
application de bureau ou une page HTML autonome.

![Application : historique des analyses, sunburst des dossiers, répartition par type du dossier sélectionné](docs/app.png)

- **Taille réelle sur disque** (`st_blocks × 512`) : fichiers creux, compression APFS et
  fichiers iCloud non téléchargés sont comptés pour ce qu'ils occupent vraiment ;
  la taille « apparente » (`st_size`) est aussi conservée.
- **Pas de double comptage** : liens symboliques jamais suivis, liens physiques
  (hardlinks) comptés une seule fois, `/System/Volumes/Data` exclu quand on part de `/`
  sur macOS (voir plus bas).
- **Erreurs non bloquantes** : les chemins illisibles sont ignorés, listés en fin de
  scan, stockés en base et affichés dans le rapport.
- **Agrégation par dossier** : taille cumulée et répartition par extension (en
  minuscules, « sans extension » à part), avec regroupement par famille (vidéo, photo,
  RAW, audio, code, documents, archives, images disque…).
- **Rapport HTML autonome** : sunburst des dossiers (clic pour descendre, clic au centre
  pour remonter, fil d'Ariane), camembert + tableau des extensions du dossier
  sélectionné, top 50 des plus gros fichiers (global ou du dossier sélectionné),
  unités Go/Mo (décimales comme le Finder) ou Gio/Mio, thème clair/sombre.

## Installation

Python 3.9 ou plus récent, aucune dépendance.

```bash
pip install .
```

Sans installation, depuis le dépôt :

```bash
python3 -m octophage --help
```

## Application

La fenêtre native demande pywebview. Avec le Python de Homebrew (ou de macOS), `pip`
refuse d'installer hors d'un environnement virtuel (« externally-managed-environment ») :
on en crée un dans le dépôt, une fois pour toutes.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install pywebview
.venv/bin/python -m octophage app
```

Ensuite, seule la dernière ligne sert à relancer l'app. Sans pywebview,
`python3 -m octophage app` fonctionne aussi, dans le navigateur.

- **Accueil** : disque entier, dossier personnel, disques externes de `/Volumes` ou
  n'importe quel dossier (sélecteur natif). Si le dossier a déjà été analysé, on peut
  rouvrir le résultat au lieu de rescanner.
- **Analyse** : barre de progression (estimation d'après le scan précédent ou l'espace
  utilisé du volume), temps restant, dossier en cours ; « Arrêter » garde les résultats
  partiels.
- **Résultats** : le même rapport que la page HTML, mais chaque dossier est recalculé
  à la demande — on peut descendre aussi profond que l'on veut. Boutons
  « Afficher dans le Finder » et « Corbeille… » (après confirmation, récupérable depuis
  la Corbeille) sur les dossiers et les plus gros fichiers ; export HTML autonome dans
  Téléchargements.
- **Historique** des analyses dans la barre latérale (suppression possible : la base
  seulement, jamais les fichiers).

Sans pywebview, `octophage app` ouvre l'interface dans le navigateur par défaut
(`--browser` pour le forcer). Le serveur n'écoute que sur `127.0.0.1`, avec un jeton
aléatoire par lancement ; la corbeille n'accepte que des chemins présents dans un
scan enregistré, jamais la racine du scan, `/` ni le dossier personnel.

### Faire expliquer un dossier par Claude

OctoPhage contient un **serveur MCP** : Claude Desktop (ou Claude Code) peut lire la base
des analyses et vous expliquer un dossier, sans coût par demande au-delà de votre
abonnement Claude.

1. **Connecter, une fois pour toutes** : dans la barre latérale, section « Mis en avant »,
   cliquez sur **Claude…** puis **Ajouter à Claude Desktop**. OctoPhage déclare son
   serveur dans `~/Library/Application Support/Claude/claude_desktop_config.json`
   (l'ancienne version du fichier est gardée en `.bak`). Quittez puis relancez Claude
   Desktop. En ligne de commande : `octophage mcp --install`, ou `octophage mcp --config`
   pour afficher le bloc et l'ajouter à la main.
2. **Mettre en avant** : sélectionnez un dossier dans les résultats, puis cliquez sur
   **☆ Mettre en avant**. Il devient le « dossier courant » et rejoint la liste
   « Mis en avant » de la barre latérale.
3. **Demander à Claude** : dans Claude Desktop, « Explique-moi le dossier courant
   d'OctoPhage » (ou le prompt *Expliquer le dossier courant d'OctoPhage* du menu +).
   Claude rédige un compte rendu (ce que c'est, ce qu'il contient, si on peut le
   supprimer et comment, le gain) et l'enregistre : il s'affiche dans OctoPhage sous le
   dossier, quelques secondes plus tard.

Outils proposés à Claude :

| Outil | Rôle |
|---|---|
| `dossier_courant` | décrit le dernier dossier mis en avant |
| `decrire_dossier` | décrit n'importe quel dossier analysé (pour descendre, remonter, comparer) |
| `dossiers_mis_en_avant` | liste des dossiers mis en avant |
| `lister_analyses` | analyses enregistrées |
| `enregistrer_compte_rendu` | range le compte rendu d'un dossier dans OctoPhage |

Claude reçoit le chemin, les tailles, les sous-dossiers (et leurs voisins), la
répartition par type de fichier, les plus gros fichiers mémorisés et la liste des
entrées du dossier lue sur le disque : noms, tailles et dates, **jamais le contenu des
fichiers**. Mises en avant et comptes rendus sont indexés par chemin : ils restent
valables après une nouvelle analyse, et sont lus dans l'analyse la plus récente qui
contient le dossier.

Claude Desktop lance le serveur avec l'interpréteur Python d'OctoPhage (le `.venv`, ou
l'exécutable de `OctoPhage.app`) : refaites l'étape 1 si vous déplacez l'un ou l'autre.
Pour lire en direct un disque externe ou un dossier protégé, macOS peut demander une
autorisation pour Claude ; sans elle, Claude se contente des données de l'analyse.

### Installer OctoPhage.app (macOS)

L'app se construit sur votre Mac à partir du code (Python 3.9+), puis s'installe dans
Applications. Depuis le dépôt :

```bash
./packaging/macos/build_app.sh --install
```

Elle s'ouvre ensuite comme n'importe quelle app (Launchpad, Spotlight), sans Terminal ni
`.venv`, et retrouve les analyses déjà faites. Pour analyser tout le disque, accordez-lui
l'**Accès complet au disque** (Réglages Système › Confidentialité et sécurité). Si Claude
Desktop était déjà connecté, refaites « Claude… › Mettre à jour » depuis l'app installée.

- **Mettre à jour** : `git pull`, quittez OctoPhage, puis relancez la même commande.
  L'app n'étant pas signée par un certificat, macOS oublie l'Accès complet au disque à
  chaque nouvelle version : il faut le redonner. Pour l'éviter, signez avec un certificat
  de signature de code du trousseau : `CODESIGN_IDENTITY="nom du certificat"` devant la
  commande.
- **Construire sans installer** : la même commande sans `--install` laisse l'app dans
  `dist/OctoPhage.app`.
- **Désinstaller** : mettez l'app à la corbeille ; les analyses sont dans
  `~/Library/Application Support/Octophage`.

L'app est faite pour le Mac qui l'a construite (même type de processeur). Téléchargée sur
un autre Mac, elle serait bloquée par Gatekeeper, faute de notarisation.

Les icônes (`packaging/macos/OctoPhage.icns`, `packaging/windows/OctoPhage.ico`,
`octophage/web/img/`) sont générées à partir de la planche de marque
`assets/brand/octophage-brand-sheet.jpg` par `scripts/make_icons.py` (Pillow et numpy,
uniquement pour le développement).

## Ligne de commande

![Rapport HTML autonome](docs/capture.png)

Scanner tout le disque et ouvrir le rapport :

```bash
octophage scan --open
```

Scanner un dossier précis :

```bash
octophage scan ~/Movies -o ~/Desktop/films.html
```

Régénérer le rapport du dernier scan **sans rescanner** (autres réglages d'affichage) :

```bash
octophage report --by-family --depth 5 --open
```

Serveur MCP pour Claude (voir « Faire expliquer un dossier par Claude ») :

```bash
octophage mcp --install
```

Lister les scans enregistrés, voir toutes les erreurs d'un scan, faire le ménage :

```bash
octophage list
```

```bash
octophage errors 3
```

```bash
octophage prune --keep 2
```

Pendant le scan, une barre de progression s'affiche avec le pourcentage, le volume lu
sur le volume attendu et le temps restant estimé. L'estimation vient, par ordre de
fiabilité :

1. d'un **scan précédent** en base, de la même racine ou d'un dossier parent (taille et
   nombre de fichiers du sous-arbre) : à partir du deuxième scan, la barre est précise ;
2. de l'**espace utilisé du volume** quand on scanne `/` ou un disque entier : un peu
   surévalué (instantanés Time Machine, espace purgeable, swap…), la barre se termine
   donc avant 100 % puis saute à la fin ;
3. sinon (premier scan d'un sous-dossier), pas de pourcentage : compteurs seuls.

`--no-estimate` désactive l'estimation. **Ctrl+C** arrête proprement : les résultats partiels sont
enregistrés (statut « interrupted ») et le rapport est quand même généré ; un second
Ctrl+C abandonne immédiatement.

### Options principales

| Commande | Option | Effet |
|---|---|---|
| `scan` | `--include-volumes` | parcourt aussi `/Volumes` (disques externes, réseau) |
| `scan` | `--exclude CHEMIN` | exclut un chemin (répétable) |
| `scan` | `--no-default-excludes` | désactive les exclusions système et le filtrage des points de montage |
| `scan` | `-x`, `--one-file-system` | reste sur le système de fichiers de départ (déconseillé sur `/` avec macOS) |
| `scan` | `--keep-files N` | nombre de gros fichiers mémorisés (défaut 1000) |
| `scan` | `--no-report` | scan seul, rapport plus tard avec `report` |
| `scan` | `--no-estimate` | pas d'estimation, donc pas de pourcentage |
| `scan`, `report` | `--by-family` | camembert par famille plutôt que par extension au départ |
| `scan`, `report` | `--max-nodes`, `--min-percent` | finesse du sunburst (défaut : 3000 dossiers, ≥ 0,01 % du total) |
| `scan`, `report` | `--echarts-js FICHIER` | embarque ECharts dans le HTML (rapport lisible hors ligne) |
| toutes | `--db FICHIER` | base SQLite à utiliser |
| toutes | `--iec` | unités binaires (Gio) |

Base par défaut : `~/Library/Application Support/Octophage/octophage.db` (macOS),
`%LOCALAPPDATA%\Octophage\octophage.db` (Windows), `~/.local/share/octophage/` (Linux).

## macOS : ce qu'il faut savoir

- **APFS et firmlinks.** Depuis Catalina, `/` (volume système, lecture seule) et
  `/System/Volumes/Data` (vos données) sont fusionnés : `/Users`, `/Applications`,
  `/private`… sont physiquement dans le volume Data. En partant de `/`, octophage
  parcourt ces dossiers via leur chemin habituel et **exclut `/System/Volumes/Data`**
  pour ne pas tout compter deux fois.
- **Exclusions par défaut** : `/dev`, `/Volumes` (sauf `--include-volumes`),
  `/private/var/vm` et `/System/Volumes/VM` (swap, image de veille). Elles ne
  s'appliquent qu'en dessous de la racine scannée : `octophage scan /Volumes/Disque`
  fonctionne normalement.
- **Points de montage.** La table des montages est lue au démarrage (`mount`). Seuls
  les volumes du même conteneur APFS que la racine sont parcourus, chacun une seule
  fois : c'est ce que mesure « Macintosh HD » dans les Réglages. Sont donc sautés :
  - les images disque montées, dont le fichier est déjà compté : runtimes des simulateurs
    Xcode (`/Library/Developer/CoreSimulator/Volumes`), Cryptexes de macOS ;
  - les instantanés et seconds montages d'un volume déjà parcouru
    (`/System/Volumes/Update/mnt1`) ;
  - les autres conteneurs (`/System/Volumes/xarts`, `iSCPreboot`, `Hardware` sur Apple
    Silicon) et les systèmes de fichiers virtuels (`/dev`, autofs).

  Chaque chemin sauté est listé en fin de scan et dans le rapport, avec la raison.
- **Accès complet au disque.** Sans lui, macOS refuse l'accès à de nombreux dossiers
  (Mail, Messages, Safari, Photos…). Ces refus sont listés à la fin ; pour les éviter,
  ajoutez votre terminal dans *Réglages Système › Confidentialité et sécurité › Accès
  complet au disque*.
- **Limites connues** : les clones APFS (`cp -c`, copies du Finder) partagent leurs
  blocs mais sont comptés chacun en entier ; les instantanés Time Machine locaux et
  l'espace « purgeable » ne sont pas visibles par un parcours de fichiers ; les dossiers
  cachés propres au volume Data (`.Spotlight-V100`, `.DocumentRevisions-V100`…) sont
  exclus avec lui.

## Architecture

```
octophage/
  scanner.py     moteur de scan (os.scandir, pile explicite, callback de progression, annulation)
  estimate.py    estimation du volume à scanner (scan précédent ou espace du volume)
  mounts.py      points de montage à sauter (images disque, instantanés, autres disques)
  store.py       stockage SQLite (scans, dossiers, extensions, gros fichiers, erreurs,
                 dossiers mis en avant, comptes rendus)
  report.py      sélection des dossiers significatifs + agrégats, génération HTML
  categories.py  normalisation des extensions et familles
  cli.py         ligne de commande
  server.py      serveur local de l'application (API JSON, scan en arrière-plan, Finder, corbeille)
  mcp_server.py  serveur MCP sur stdio pour Claude (JSON-RPC, bibliothèque standard)
  describe.py    description d'un dossier destinée à Claude (chiffres, arborescence, types)
  gui.py         lanceur : fenêtre pywebview ou navigateur
  templates/report.html   page autonome (ECharts via CDN ou embarqué)
  web/           interface : report.js (composant rapport partagé avec la page autonome),
                 app.html/app.js/app.css, thème, logo, ECharts embarqué (vendor/)
packaging/       script de construction de l'app macOS, icônes
```

**Numérotation en pré-ordre.** Chaque dossier reçoit un identifiant attribué à
l'entrée pendant le parcours en profondeur, et `hi` = dernier identifiant de son
sous-arbre. Tout le sous-arbre d'un dossier est donc l'intervalle `[id, hi]` :
répartition par extension, gros fichiers d'un dossier… sont de simples requêtes par
intervalle sur des tables indexées, sans récursion. Seules les extensions des fichiers
*directement* dans chaque dossier sont stockées (`dir_ext`), ce qui garde la base
compacte ; les cumuls se calculent à la demande.

**Rapport.** Un disque compte des centaines de milliers de dossiers : le rapport
retient les plus gros (file de priorité, 3000 par défaut) et résume le reste de chaque
dossier par deux secteurs gris : « (fichiers) » (fichiers directs) et « (N petits
dossiers) ». Les répartitions par extension de tous ces nœuds sont calculées en une
seule passe sur `dir_ext`.

### Tests

```bash
python3 -m unittest discover -s tests
```

## Feuille de route

**Windows.** L'application (pywebview utilise WebView2) et l'icône `.ico` sont prêtes ;
il reste côté scan à remplacer `st_blocks` (absent) par `GetCompressedFileSizeW`,
dédupliquer les liens physiques via l'index de fichier NTFS, définir les exclusions
système (`C:\$Recycle.Bin`, `pagefile.sys`, `hiberfil.sys`…) et brancher la corbeille
(`SHFileOperationW`). Les jonctions NTFS sont déjà ignorées comme des liens symboliques.

**Signature et notarisation** de l'app macOS (compte développeur Apple requis).

**Plus tard.** Persister les répartitions (camemberts) calculées pour ne pas les
recalculer, comparer deux scans d'une même racine (ce qui a grossi), recherche de
doublons.
