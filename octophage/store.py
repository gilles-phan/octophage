"""Persistance des scans dans SQLite.

Modèle de données
-----------------
Chaque dossier reçoit un identifiant ``id`` attribué en **pré-ordre** pendant le
parcours en profondeur, et ``hi`` = plus grand identifiant de son sous-arbre.
Le sous-arbre d'un dossier est donc exactement l'intervalle ``[id, hi]`` :
agréger un sous-arbre (extensions, gros fichiers…) devient une simple requête
par intervalle, sans récursion. C'est ce qui permettra à l'IHM (V2) d'interroger
n'importe quel dossier à la demande.

Tables :
- ``scans``    : une ligne par scan (racine, dates, totaux, options, statut) ;
- ``dirs``     : un dossier par ligne, tailles cumulées (sous-arbre) et propres ;
- ``dir_ext``  : répartition par extension des fichiers *directement* dans le dossier ;
- ``files``    : les N plus gros fichiers du scan ;
- ``errors``   : chemins illisibles (permissions…) et message d'erreur ;
- ``highlights`` : dossiers « mis en avant » depuis l'application (le plus récent
  est le « dossier courant » que Claude lit par le serveur MCP) ;
- ``notes``    : comptes rendus rédigés sur un dossier (par Claude, via MCP).

Mises en avant et comptes rendus sont indexés par **chemin**, pas par scan : ils
survivent à un nouveau scan ou à la suppression de l'ancien, et s'appliquent au
scan le plus récent qui contient le dossier.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

# Une table ajoutée (CREATE TABLE IF NOT EXISTS) ne change pas la version : les
# versions précédentes ignorent simplement les tables qu'elles ne connaissent pas.
SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS scans (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    root            TEXT    NOT NULL,
    status          TEXT    NOT NULL,          -- running | complete | interrupted | failed
    started_at      REAL    NOT NULL,          -- timestamp Unix
    finished_at     REAL,
    hostname        TEXT,
    platform        TEXT,
    total_size      INTEGER DEFAULT 0,         -- taille réelle sur disque (octets)
    total_apparent  INTEGER DEFAULT 0,         -- somme des st_size
    file_count      INTEGER DEFAULT 0,
    dir_count       INTEGER DEFAULT 0,
    error_count     INTEGER DEFAULT 0,
    hardlinks_skipped INTEGER DEFAULT 0,
    options_json    TEXT,                      -- options du scan (exclusions, etc.)
    excluded_json   TEXT                       -- exclusions effectivement rencontrées
);

CREATE TABLE IF NOT EXISTS dirs (
    scan_id     INTEGER NOT NULL,
    id          INTEGER NOT NULL,              -- rang en pré-ordre
    hi          INTEGER NOT NULL,              -- dernier id du sous-arbre
    parent_id   INTEGER,                       -- NULL pour la racine
    depth       INTEGER NOT NULL,
    name        TEXT    NOT NULL,
    size        INTEGER NOT NULL,              -- sous-arbre, octets sur disque
    apparent    INTEGER NOT NULL,              -- sous-arbre, st_size cumulés
    file_count  INTEGER NOT NULL,              -- sous-arbre
    dir_count   INTEGER NOT NULL,              -- sous-dossiers (sous-arbre)
    own_size    INTEGER NOT NULL,              -- fichiers directs uniquement
    own_files   INTEGER NOT NULL,
    error       INTEGER NOT NULL DEFAULT 0,    -- 1 si le dossier n'a pas pu être lu
    PRIMARY KEY (scan_id, id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_dirs_parent ON dirs (scan_id, parent_id);

CREATE TABLE IF NOT EXISTS dir_ext (
    scan_id     INTEGER NOT NULL,
    dir_id      INTEGER NOT NULL,
    ext         TEXT    NOT NULL,              -- « .jpg », ou '' si sans extension
    size        INTEGER NOT NULL,
    file_count  INTEGER NOT NULL,
    PRIMARY KEY (scan_id, dir_id, ext)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS files (
    scan_id     INTEGER NOT NULL,
    dir_id      INTEGER NOT NULL,
    path        TEXT    NOT NULL,
    size        INTEGER NOT NULL,
    apparent    INTEGER NOT NULL,
    mtime       REAL,
    ext         TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_files_scan ON files (scan_id, size DESC);

CREATE TABLE IF NOT EXISTS errors (
    scan_id     INTEGER NOT NULL,
    path        TEXT    NOT NULL,
    message     TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_errors_scan ON errors (scan_id);

CREATE TABLE IF NOT EXISTS highlights (
    path        TEXT    PRIMARY KEY,           -- chemin complet du dossier
    scan_id     INTEGER,                       -- scan depuis lequel il a été mis en avant
    created_at  REAL    NOT NULL               -- le plus récent = dossier courant
);

CREATE TABLE IF NOT EXISTS notes (
    path        TEXT    PRIMARY KEY,           -- chemin complet du dossier
    text        TEXT    NOT NULL,              -- compte rendu (Markdown simple)
    author      TEXT,                          -- « Claude (MCP) »…
    scan_id     INTEGER,                       -- scan dont les chiffres ont servi
    size        INTEGER,                       -- taille du dossier à ce moment-là
    created_at  REAL    NOT NULL,
    updated_at  REAL    NOT NULL
);
"""


def default_db_path() -> Path:
    """Emplacement par défaut de la base, selon la plateforme."""
    home = Path.home()
    if sys.platform == "darwin":
        base = home / "Library" / "Application Support" / "Octophage"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA", home / "AppData" / "Local")) / "Octophage"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", home / ".local" / "share")) / "octophage"
    return base / "octophage.db"


@dataclass
class ScanInfo:
    """Métadonnées d'un scan (une ligne de la table ``scans``)."""

    id: int
    root: str
    status: str
    started_at: float
    finished_at: Optional[float]
    hostname: Optional[str]
    platform: Optional[str]
    total_size: int
    total_apparent: int
    file_count: int
    dir_count: int
    error_count: int
    hardlinks_skipped: int
    options: dict
    excluded: list

    @property
    def duration(self) -> Optional[float]:
        if self.finished_at is None:
            return None
        return self.finished_at - self.started_at


@dataclass
class DirRow:
    """Un dossier tel que stocké en base."""

    id: int
    hi: int
    parent_id: Optional[int]
    depth: int
    name: str
    size: int
    apparent: int
    file_count: int
    dir_count: int
    own_size: int
    own_files: int
    error: int


_DIR_COLUMNS = "id, hi, parent_id, depth, name, size, apparent, file_count, dir_count, own_size, own_files, error"


class Store:
    """Accès à la base SQLite. Une instance = une connexion (pas de partage entre threads)."""

    def __init__(self, path: os.PathLike | str):
        self.path = Path(path)
        if str(self.path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=OFF")
        self._init_schema()

    # -- cycle de vie ---------------------------------------------------------

    def _init_schema(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Base {self.path} créée par une version plus récente d'octophage "
                f"(schéma {version} > {SCHEMA_VERSION})."
            )
        self.conn.executescript(_SCHEMA)
        self.conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- écriture (utilisée par le scanner) -----------------------------------

    def begin_scan(self, root: str, options: dict, hostname: str, platform: str) -> int:
        # Pendant le scan on privilégie la vitesse : une coupure de courant
        # ferait perdre le scan en cours, pas les précédents (WAL).
        self.conn.execute("PRAGMA synchronous=OFF")
        cur = self.conn.execute(
            "INSERT INTO scans (root, status, started_at, hostname, platform, options_json) "
            "VALUES (?, 'running', ?, ?, ?, ?)",
            (root, time.time(), hostname, platform, json.dumps(options, ensure_ascii=False)),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def insert_dirs(self, scan_id: int, rows: Sequence[tuple]) -> None:
        """rows : (id, hi, parent_id, depth, name, size, apparent, file_count,
        dir_count, own_size, own_files, error)."""
        self.conn.executemany(
            f"INSERT INTO dirs (scan_id, {_DIR_COLUMNS}) VALUES ({scan_id}, ?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )

    def insert_dir_ext(self, scan_id: int, rows: Sequence[tuple]) -> None:
        """rows : (dir_id, ext, size, file_count)."""
        self.conn.executemany(
            f"INSERT INTO dir_ext (scan_id, dir_id, ext, size, file_count) VALUES ({scan_id}, ?,?,?,?)",
            rows,
        )

    def insert_files(self, scan_id: int, rows: Sequence[tuple]) -> None:
        """rows : (dir_id, path, size, apparent, mtime, ext)."""
        self.conn.executemany(
            f"INSERT INTO files (scan_id, dir_id, path, size, apparent, mtime, ext) VALUES ({scan_id}, ?,?,?,?,?,?)",
            rows,
        )

    def insert_errors(self, scan_id: int, rows: Sequence[tuple]) -> None:
        """rows : (path, message)."""
        self.conn.executemany(
            f"INSERT INTO errors (scan_id, path, message) VALUES ({scan_id}, ?, ?)", rows
        )

    def commit(self) -> None:
        self.conn.commit()

    def finish_scan(self, scan_id: int, status: str, totals: dict, excluded: list) -> None:
        self.conn.execute(
            "UPDATE scans SET status=?, finished_at=?, total_size=?, total_apparent=?, "
            "file_count=?, dir_count=?, error_count=?, hardlinks_skipped=?, excluded_json=? "
            "WHERE id=?",
            (
                status,
                time.time(),
                totals.get("size", 0),
                totals.get("apparent", 0),
                totals.get("files", 0),
                totals.get("dirs", 0),
                totals.get("errors", 0),
                totals.get("hardlinks_skipped", 0),
                json.dumps(excluded, ensure_ascii=False),
                scan_id,
            ),
        )
        self.conn.commit()
        self.conn.execute("PRAGMA synchronous=NORMAL")

    # -- lecture --------------------------------------------------------------

    @staticmethod
    def _scan_from_row(r: sqlite3.Row) -> ScanInfo:
        return ScanInfo(
            id=r["id"],
            root=r["root"],
            status=r["status"],
            started_at=r["started_at"],
            finished_at=r["finished_at"],
            hostname=r["hostname"],
            platform=r["platform"],
            total_size=r["total_size"] or 0,
            total_apparent=r["total_apparent"] or 0,
            file_count=r["file_count"] or 0,
            dir_count=r["dir_count"] or 0,
            error_count=r["error_count"] or 0,
            hardlinks_skipped=r["hardlinks_skipped"] or 0,
            options=json.loads(r["options_json"] or "{}"),
            excluded=json.loads(r["excluded_json"] or "[]"),
        )

    def list_scans(self) -> list[ScanInfo]:
        rows = self.conn.execute("SELECT * FROM scans ORDER BY id DESC").fetchall()
        return [self._scan_from_row(r) for r in rows]

    def get_scan(self, scan_id: int) -> Optional[ScanInfo]:
        r = self.conn.execute("SELECT * FROM scans WHERE id=?", (scan_id,)).fetchone()
        return self._scan_from_row(r) if r else None

    def latest_scan(self, root: Optional[str] = None) -> Optional[ScanInfo]:
        """Dernier scan exploitable (terminé ou interrompu), éventuellement pour une racine."""
        sql = "SELECT * FROM scans WHERE status IN ('complete', 'interrupted')"
        args: tuple = ()
        if root is not None:
            sql += " AND root=?"
            args = (root,)
        r = self.conn.execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
        return self._scan_from_row(r) if r else None

    def get_dir(self, scan_id: int, dir_id: int) -> Optional[DirRow]:
        r = self.conn.execute(
            f"SELECT {_DIR_COLUMNS} FROM dirs WHERE scan_id=? AND id=?", (scan_id, dir_id)
        ).fetchone()
        return DirRow(*r) if r else None

    def root_dir(self, scan_id: int) -> Optional[DirRow]:
        r = self.conn.execute(
            # La racine est toujours le premier dossier numéroté (pré-ordre).
            f"SELECT {_DIR_COLUMNS} FROM dirs WHERE scan_id=? AND id=0", (scan_id,)
        ).fetchone()
        return DirRow(*r) if r else None

    def children(self, scan_id: int, dir_id: int) -> list[DirRow]:
        rows = self.conn.execute(
            # INDEXED BY : sans statistiques, SQLite préfère la clé primaire (filtre sur
            # scan_id seul) et parcourt tout le scan à chaque appel — 17 ms au lieu de
            # quelques microsecondes sur 500 000 dossiers.
            f"SELECT {_DIR_COLUMNS} FROM dirs INDEXED BY idx_dirs_parent "
            "WHERE scan_id=? AND parent_id=? ORDER BY size DESC",
            (scan_id, dir_id),
        ).fetchall()
        return [DirRow(*r) for r in rows]

    def find_dir(self, scan_id: int, parts: Sequence[str]) -> Optional[DirRow]:
        """Retrouve un dossier par son chemin relatif à la racine du scan."""
        row = self.root_dir(scan_id)
        for name in parts:
            if row is None:
                return None
            r = self.conn.execute(
                f"SELECT {_DIR_COLUMNS} FROM dirs INDEXED BY idx_dirs_parent "
                "WHERE scan_id=? AND parent_id=? AND name=?",
                (scan_id, row.id, name),
            ).fetchone()
            row = DirRow(*r) if r else None
        return row

    def ancestors(self, scan_id: int, dir_id: int) -> list[DirRow]:
        """Ancêtres d'un dossier, de la racine du scan à son parent."""
        chain: list[DirRow] = []
        row = self.get_dir(scan_id, dir_id)
        while row is not None and row.parent_id is not None:
            row = self.get_dir(scan_id, row.parent_id)
            if row is not None:
                chain.append(row)
        return list(reversed(chain))

    def find_path(self, scan_id: int, root: str, path: str) -> Optional[DirRow]:
        """Dossier de ce scan correspondant à un chemin complet (None s'il n'y est pas)."""
        if path == root:
            return self.root_dir(scan_id)
        prefix = root if root.endswith(("/", "\\")) else root + os.sep
        if not path.startswith(prefix):
            return None
        parts = [p for p in path[len(prefix):].replace("\\", "/").split("/") if p]
        return self.find_dir(scan_id, parts) if parts else None

    def path_in_scan(self, scan_id: int, root: str, path: str) -> bool:
        """Le chemin est-il connu de ce scan (gros fichier mémorisé ou dossier parcouru) ?"""
        if path == root:
            return True
        if self.conn.execute("SELECT 1 FROM files WHERE scan_id=? AND path=? LIMIT 1",
                             (scan_id, path)).fetchone():
            return True
        return self.find_path(scan_id, root, path) is not None

    def locate_dir(self, path: str, prefer_scan: Optional[int] = None
                   ) -> Optional[tuple[ScanInfo, DirRow]]:
        """Scan le plus récent (terminé ou interrompu) contenant ce dossier.

        ``prefer_scan`` : scan à essayer en premier (celui que l'on regarde).
        """
        scans = [s for s in self.list_scans() if s.status in ("complete", "interrupted")]
        if prefer_scan is not None:
            scans.sort(key=lambda s: s.id != prefer_scan)  # tri stable : le préféré d'abord
        for scan in scans:
            row = self.find_path(scan.id, scan.root, path)
            if row is not None:
                return scan, row
        return None

    def dir_path(self, scan_id: int, dir_id: int) -> str:
        """Reconstruit le chemin complet d'un dossier en remontant ses parents."""
        scan = self.get_scan(scan_id)
        names: list[str] = []
        current: Optional[int] = dir_id
        while current is not None:
            r = self.conn.execute(
                "SELECT parent_id, name FROM dirs WHERE scan_id=? AND id=?", (scan_id, current)
            ).fetchone()
            if r is None:
                break
            if r["parent_id"] is None:
                break  # la racine est représentée par scan.root
            names.append(r["name"])
            current = r["parent_id"]
        root = scan.root if scan else ""
        return os.path.join(root, *reversed(names)) if names else root

    def iter_dir_ext(self, scan_id: int, lo: int = 0, hi: int = 2**62) -> Iterator[tuple[int, str, int, int]]:
        """Itère (dir_id, ext, size, file_count) dans l'ordre des dir_id, sur [lo, hi]."""
        cur = self.conn.execute(
            "SELECT dir_id, ext, size, file_count FROM dir_ext "
            "WHERE scan_id=? AND dir_id BETWEEN ? AND ? ORDER BY dir_id",
            (scan_id, lo, hi),
        )
        for r in cur:
            yield (r[0], r[1], r[2], r[3])

    def ext_breakdown(self, scan_id: int, lo: int, hi: int) -> list[tuple[str, int, int]]:
        """Répartition par extension d'un sous-arbre [lo, hi] : (ext, size, file_count)."""
        rows = self.conn.execute(
            "SELECT ext, SUM(size), SUM(file_count) FROM dir_ext "
            "WHERE scan_id=? AND dir_id BETWEEN ? AND ? GROUP BY ext ORDER BY 2 DESC",
            (scan_id, lo, hi),
        ).fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

    def top_files(self, scan_id: int, limit: int = 50, lo: Optional[int] = None,
                  hi: Optional[int] = None) -> list[sqlite3.Row]:
        sql = "SELECT dir_id, path, size, apparent, mtime, ext FROM files WHERE scan_id=?"
        args: list = [scan_id]
        if lo is not None and hi is not None:
            sql += " AND dir_id BETWEEN ? AND ?"
            args += [lo, hi]
        sql += " ORDER BY size DESC LIMIT ?"
        args.append(limit)
        return self.conn.execute(sql, args).fetchall()

    def errors(self, scan_id: int, limit: Optional[int] = None) -> list[tuple[str, str]]:
        sql = "SELECT path, message FROM errors WHERE scan_id=? ORDER BY path"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        return [(r[0], r[1]) for r in self.conn.execute(sql, (scan_id,))]

    # -- mises en avant et comptes rendus ---------------------------------------

    def add_highlight(self, path: str, scan_id: Optional[int]) -> None:
        """Met un dossier en avant ; le remettre en avant en refait le dossier courant."""
        self.conn.execute(
            "INSERT INTO highlights (path, scan_id, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET scan_id=excluded.scan_id, created_at=excluded.created_at",
            (path, scan_id, time.time()),
        )
        self.conn.commit()

    def remove_highlight(self, path: str) -> bool:
        cur = self.conn.execute("DELETE FROM highlights WHERE path=?", (path,))
        self.conn.commit()
        return cur.rowcount > 0

    def list_highlights(self, limit: int = 100) -> list[dict]:
        """Dossiers mis en avant, du plus récent (le dossier courant) au plus ancien."""
        rows = self.conn.execute(
            "SELECT path, scan_id, created_at FROM highlights ORDER BY created_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def current_highlight(self) -> Optional[dict]:
        rows = self.list_highlights(limit=1)
        return rows[0] if rows else None

    def set_note(self, path: str, text: str, author: Optional[str] = None,
                 scan_id: Optional[int] = None, size: Optional[int] = None) -> dict:
        now = time.time()
        self.conn.execute(
            "INSERT INTO notes (path, text, author, scan_id, size, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET text=excluded.text, author=excluded.author, "
            "scan_id=excluded.scan_id, size=excluded.size, updated_at=excluded.updated_at",
            (path, text, author, scan_id, size, now, now),
        )
        self.conn.commit()
        return self.get_note(path) or {}

    def get_note(self, path: str) -> Optional[dict]:
        r = self.conn.execute("SELECT * FROM notes WHERE path=?", (path,)).fetchone()
        return dict(r) if r else None

    def list_notes(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM notes ORDER BY updated_at DESC")]

    def delete_note(self, path: str) -> bool:
        cur = self.conn.execute("DELETE FROM notes WHERE path=?", (path,))
        self.conn.commit()
        return cur.rowcount > 0

    # -- maintenance ----------------------------------------------------------

    def delete_scan(self, scan_id: int) -> None:
        for table, col in (("dirs", "scan_id"), ("dir_ext", "scan_id"), ("files", "scan_id"),
                           ("errors", "scan_id"), ("scans", "id")):
            self.conn.execute(f"DELETE FROM {table} WHERE {col}=?", (scan_id,))
        self.conn.commit()

    def mark_stale_running(self) -> int:
        """Marque « failed » les scans restés « running » (processus tué)."""
        cur = self.conn.execute("UPDATE scans SET status='failed' WHERE status='running'")
        self.conn.commit()
        return cur.rowcount

    def vacuum(self) -> None:
        self.conn.execute("VACUUM")

