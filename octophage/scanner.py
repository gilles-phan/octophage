"""Moteur de scan : parcours du disque et écriture des agrégats dans le Store.

Points clés :
- parcours itératif (pile explicite) avec ``os.scandir`` : pas de limite de
  récursion, et les liens symboliques ne sont jamais suivis ;
- taille réelle sur disque = ``st_blocks * 512`` (fichiers creux, compression
  APFS, blocs alloués…) ; ``st_size`` est conservé comme taille « apparente » ;
- un inode n'est compté qu'une fois (liens physiques / hardlinks) ;
- les erreurs (permissions, fichiers disparus pendant le scan…) sont collectées,
  jamais fatales ;
- le scan est annulable (``cancel_event``) et publie sa progression via un
  callback : c'est l'API que réutilisera l'IHM de la V2.
"""

from __future__ import annotations

import heapq
import os
import platform
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Callable, Optional

from .categories import normalize_ext
from .mounts import Mount, mount_excludes, read_mounts
from .store import Store

if TYPE_CHECKING:  # évite l'import circulaire (estimate importe scanner)
    from .estimate import Estimate

# Attribut Windows des points de réanalyse (jonctions, liens symboliques NTFS…).
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_IS_WINDOWS = os.name == "nt"

# Nombre de lignes accumulées avant écriture groupée dans SQLite.
_BATCH = 20_000


@dataclass
class ScanOptions:
    """Options d'un scan."""

    root: str = "/"
    include_volumes: bool = False          # parcourir /Volumes (disques externes, réseau…)
    default_excludes: bool = True          # appliquer les exclusions système par défaut
    extra_excludes: list[str] = field(default_factory=list)
    one_file_system: bool = False          # ne pas changer de système de fichiers
    keep_files: int = 1000                 # nombre de plus gros fichiers conservés

    def to_dict(self) -> dict:
        return {
            "root": self.root,
            "include_volumes": self.include_volumes,
            "default_excludes": self.default_excludes,
            "extra_excludes": list(self.extra_excludes),
            "one_file_system": self.one_file_system,
            "keep_files": self.keep_files,
        }


@dataclass
class ScanProgress:
    """Instantané de progression transmis au callback."""

    files: int
    dirs: int
    size: int
    errors: int
    current: str
    elapsed: float
    done: bool = False
    cancelled: bool = False
    expected_size: Optional[int] = None    # estimation (voir estimate.py), si disponible
    expected_files: Optional[int] = None

    @property
    def fraction(self) -> Optional[float]:
        """Avancement entre 0 et 1, ou None sans estimation.

        Moyenne des avancements en octets et en fichiers quand les deux sont
        connus : les octets seuls avancent par à-coups (gros fichiers), les
        fichiers seuls aussi (dossiers de milliers de petits fichiers).
        """
        if self.done and not self.cancelled:
            return 1.0
        parts = []
        if self.expected_size:
            parts.append(self.size / self.expected_size)
        if self.expected_files:
            parts.append(self.files / self.expected_files)
        if not parts:
            return None
        # Plafond à 99 % : l'estimation peut être un peu sous-évaluée.
        return min(0.99, sum(parts) / len(parts))

    @property
    def eta(self) -> Optional[float]:
        """Temps restant estimé en secondes (None tant que ce n'est pas fiable)."""
        f = self.fraction
        if f is None or self.done or f < 0.03 or self.elapsed < 3:
            return None
        return self.elapsed * (1 - f) / f


@dataclass
class ScanResult:
    scan_id: int
    status: str                # complete | interrupted
    files: int
    dirs: int
    size: int
    apparent: int
    errors: int
    hardlinks_skipped: int
    elapsed: float
    excluded_hit: list[list[str]]   # [chemin, raison]


def normalize_root(path: str) -> str:
    """Chemin absolu, sans séparateur final (sauf pour la racine du disque)."""
    p = os.path.abspath(os.path.expanduser(path))
    drive, rest = os.path.splitdrive(p)
    if rest not in (os.sep, "/", ""):
        p = p.rstrip("/\\")
    return p


def default_excludes(root: str, include_volumes: bool = False,
                     platform_name: Optional[str] = None) -> list[str]:
    """Exclusions système par défaut, selon la plateforme et la racine du scan.

    macOS (APFS) : le volume système (/) et le volume de données
    (/System/Volumes/Data) sont fusionnés par des « firmlinks » : /Users,
    /Applications, /private… sont en réalité dans /System/Volumes/Data. Partir
    de / et parcourir aussi /System/Volumes/Data compterait tout deux fois.
    """
    plat = platform_name or sys.platform
    root = normalize_root(root)
    candidates: list[str] = []
    if plat == "darwin":
        if root == "/":
            candidates.append("/System/Volumes/Data")   # doublon des firmlinks
        candidates += [
            "/dev",                    # pseudo-système de fichiers devfs
            "/private/var/vm",         # swap et image de mise en veille
            "/System/Volumes/VM",      # idem sur les macOS récents (volume VM dédié)
        ]
        if not include_volumes:
            candidates.append("/Volumes")  # disques externes, réseau, images montées
    elif plat.startswith("linux"):
        candidates += ["/proc", "/sys", "/dev", "/run"]
        if not include_volumes:
            candidates += ["/mnt", "/media"]
    # Windows : rien pour l'instant (V2).
    # On ne garde que ce qui est strictement sous la racine : partir
    # explicitement de /Volumes doit fonctionner.
    return [c for c in candidates if _is_strictly_under(c, root)]


def _is_strictly_under(path: str, root: str) -> bool:
    if path == root:
        return False
    prefix = root if root.endswith(("/", "\\")) else root + os.sep
    return path.startswith(prefix)


class _Frame:
    """Dossier en cours de parcours (vit sur la pile jusqu'à sa clôture)."""

    __slots__ = ("id", "parent", "depth", "name", "path", "own_size", "own_apparent",
                 "own_files", "size", "apparent", "files", "dirs", "ext", "error")

    def __init__(self, id_: int, parent: Optional["_Frame"], depth: int, name: str, path: str):
        self.id = id_
        self.parent = parent
        self.depth = depth
        self.name = name
        self.path = path
        self.own_size = 0
        self.own_apparent = 0
        self.own_files = 0
        self.size = 0          # cumul du sous-arbre (complété à la clôture des enfants)
        self.apparent = 0
        self.files = 0
        self.dirs = 0
        self.ext: dict[str, list[int]] = {}   # ext -> [taille, nombre] (fichiers directs)
        self.error = 0


ProgressCallback = Callable[[ScanProgress], None]

# Marqueurs de la pile de parcours.
_ENTER = 0
_EXIT = 1


class Scanner:
    """Parcourt une arborescence et enregistre le résultat dans un Store."""

    def __init__(self, store: Store, options: ScanOptions,
                 progress: Optional[ProgressCallback] = None,
                 cancel_event: Optional[threading.Event] = None,
                 progress_interval: float = 0.15,
                 estimate: Optional["Estimate"] = None,
                 mount_points: Optional[list[Mount]] = None):
        self.store = store
        self.estimate = estimate
        self.options = options
        self.progress_cb = progress
        self.cancel_event = cancel_event or threading.Event()
        self.progress_interval = progress_interval

        self.root = normalize_root(options.root)
        # Chemins à ne pas parcourir -> raison affichée (consultation en O(1) par entrée).
        self.excludes: dict[str, str] = {}
        for e in options.extra_excludes:
            self.excludes[normalize_root(e)] = "exclusion demandée"
        if options.default_excludes:
            for e in default_excludes(self.root, options.include_volumes):
                self.excludes.setdefault(e, "exclusion système")
            mounts = mount_points if mount_points is not None else read_mounts()
            self.excludes.update(mount_excludes(
                self.root, mounts, options.include_volumes, already_excluded=set(self.excludes)))
        # Exclusions rencontrées pendant le scan : [chemin, raison].
        self.excluded_hit: list[list[str]] = []

        # Compteurs globaux
        self.n_files = 0
        self.n_dirs = 0
        self.total_size = 0
        self.total_apparent = 0
        self.hardlinks_skipped = 0
        self.n_errors = 0

        self._seen_inodes: set[tuple[int, int]] = set()
        self._top: list[tuple[int, int, tuple]] = []  # tas min (taille, compteur, ligne)
        self._top_counter = 0
        self._dir_rows: list[tuple] = []
        self._ext_rows: list[tuple] = []
        self._err_rows: list[tuple] = []
        self._next_id = 0
        self._root_dev: Optional[int] = None
        self._last_progress = 0.0
        self._t0 = 0.0
        self.scan_id = -1

    # -- API publique -----------------------------------------------------------

    def run(self) -> ScanResult:
        if not os.path.isdir(self.root):
            raise NotADirectoryError(f"{self.root} n'est pas un dossier accessible")
        if self.options.one_file_system:
            self._root_dev = os.stat(self.root).st_dev

        self._t0 = time.monotonic()
        self.scan_id = self.store.begin_scan(
            self.root, self.options.to_dict(), socket.gethostname(), platform.platform()
        )
        status = "complete"
        try:
            self._walk()
            if self.cancel_event.is_set():
                status = "interrupted"
            self._flush(force=True)
            self._write_top_files()
        except BaseException:
            # Erreur inattendue ou interruption brutale : on garde une trace du scan.
            try:
                self._flush(force=True)
                self.store.finish_scan(self.scan_id, "failed", self._totals(), self.excluded_hit)
            except Exception:
                pass
            raise
        self.store.finish_scan(self.scan_id, status, self._totals(), self.excluded_hit)
        elapsed = time.monotonic() - self._t0
        self._emit_progress("", force=True, done=True)
        return ScanResult(
            scan_id=self.scan_id, status=status, files=self.n_files, dirs=self.n_dirs,
            size=self.total_size, apparent=self.total_apparent, errors=self.n_errors,
            hardlinks_skipped=self.hardlinks_skipped, elapsed=elapsed,
            excluded_hit=list(self.excluded_hit),
        )

    # -- parcours ---------------------------------------------------------------

    def _walk(self) -> None:
        # Pile d'actions : (_ENTER, parent_frame, name, path, depth) ou (_EXIT, frame).
        # Les enfants d'un dossier sont empilés après son marqueur _EXIT : ils sont
        # donc tous traités avant sa clôture, et avant ses frères -> la numérotation
        # en pré-ordre donne des identifiants contigus par sous-arbre.
        root_name = self.root
        stack: list[tuple] = [(_ENTER, None, root_name, self.root, 0)]
        cancel = self.cancel_event
        while stack:
            item = stack.pop()
            if item[0] == _EXIT:
                self._close(item[1])
                continue
            if cancel.is_set():
                # Annulation : on n'ouvre plus de nouveaux dossiers mais on continue
                # à dépiler pour clôturer proprement ceux déjà ouverts.
                continue
            _, parent, name, path, depth = item
            frame = _Frame(self._next_id, parent, depth, name, path)
            self._next_id += 1
            self.n_dirs += 1
            subdirs = self._scan_dir(frame)
            stack.append((_EXIT, frame))
            # Ordre inverse pour traiter les sous-dossiers dans l'ordre alphabétique.
            for sub_name, sub_path in reversed(subdirs):
                stack.append((_ENTER, frame, sub_name, sub_path, depth + 1))

    def _scan_dir(self, frame: _Frame) -> list[tuple[str, str]]:
        """Lit un dossier : comptabilise ses fichiers, renvoie ses sous-dossiers."""
        subdirs: list[tuple[str, str]] = []
        excludes = self.excludes
        try:
            it = os.scandir(frame.path)
        except OSError as exc:
            self._record_error(frame.path, exc)
            frame.error = 1
            return subdirs
        with it:
            while True:
                try:
                    entry = next(it)
                except StopIteration:
                    break
                except OSError as exc:  # erreur en cours de lecture du dossier
                    self._record_error(frame.path, exc)
                    frame.error = 1
                    break
                try:
                    reason = excludes.get(entry.path)
                    if reason is not None:
                        self.excluded_hit.append([entry.path, reason])
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if self._should_descend(entry):
                            subdirs.append((entry.name, entry.path))
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue  # liens symboliques, sockets, FIFO, périphériques
                    st = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    self._record_error(entry.path, exc)
                    continue
                self._add_file(frame, entry, st)
        self._emit_progress(frame.path)
        subdirs.sort(key=lambda t: t[0].lower())
        return subdirs

    def _should_descend(self, entry: os.DirEntry) -> bool:
        if not _IS_WINDOWS and self._root_dev is None:
            return True
        st = entry.stat(follow_symlinks=False)
        if _IS_WINDOWS and getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
            return False  # jonction ou lien NTFS : équivalent d'un symlink
        if self._root_dev is not None and st.st_dev != self._root_dev:
            self.excluded_hit.append([entry.path, "autre système de fichiers (-x)"])
            return False
        return True

    def _add_file(self, frame: _Frame, entry: os.DirEntry, st: os.stat_result) -> None:
        # Lien physique : un même inode peut apparaître sous plusieurs noms.
        if st.st_nlink > 1:
            key = (st.st_dev, st.st_ino)
            if key in self._seen_inodes:
                self.hardlinks_skipped += 1
                return
            self._seen_inodes.add(key)
        blocks = getattr(st, "st_blocks", None)
        # Windows n'expose pas st_blocks : on se rabat sur la taille logique.
        size = blocks * 512 if blocks is not None else st.st_size
        apparent = st.st_size
        ext = normalize_ext(entry.name)

        frame.own_size += size
        frame.own_apparent += apparent
        frame.own_files += 1
        agg = frame.ext.get(ext)
        if agg is None:
            frame.ext[ext] = [size, 1]
        else:
            agg[0] += size
            agg[1] += 1

        self.n_files += 1
        self.total_size += size
        self.total_apparent += apparent

        # Top N des plus gros fichiers (tas min de taille bornée).
        keep = self.options.keep_files
        if keep > 0 and (len(self._top) < keep or size > self._top[0][0]):
            self._top_counter += 1
            row = (frame.id, entry.path, size, apparent, st.st_mtime, ext)
            if len(self._top) < keep:
                heapq.heappush(self._top, (size, self._top_counter, row))
            else:
                heapq.heapreplace(self._top, (size, self._top_counter, row))

    def _close(self, frame: _Frame) -> None:
        """Clôture un dossier : tous ses descendants ont été traités."""
        frame.size += frame.own_size
        frame.apparent += frame.own_apparent
        frame.files += frame.own_files
        hi = self._next_id - 1
        self._dir_rows.append((
            frame.id, hi, frame.parent.id if frame.parent else None, frame.depth,
            frame.name, frame.size, frame.apparent, frame.files, frame.dirs,
            frame.own_size, frame.own_files, frame.error,
        ))
        for ext, (size, count) in frame.ext.items():
            self._ext_rows.append((frame.id, ext, size, count))
        parent = frame.parent
        if parent is not None:
            parent.size += frame.size
            parent.apparent += frame.apparent
            parent.files += frame.files
            parent.dirs += frame.dirs + 1
        frame.ext = {}  # libère la mémoire
        self._flush()

    # -- utilitaires ------------------------------------------------------------

    def _record_error(self, path: str, exc: OSError) -> None:
        self.n_errors += 1
        msg = exc.strerror or exc.__class__.__name__
        self._err_rows.append((path, f"{exc.__class__.__name__}: {msg}"))

    def _flush(self, force: bool = False) -> None:
        if force or len(self._dir_rows) >= _BATCH:
            if self._dir_rows:
                self.store.insert_dirs(self.scan_id, self._dir_rows)
                self._dir_rows = []
        if force or len(self._ext_rows) >= _BATCH:
            if self._ext_rows:
                self.store.insert_dir_ext(self.scan_id, self._ext_rows)
                self._ext_rows = []
        if force or len(self._err_rows) >= _BATCH:
            if self._err_rows:
                self.store.insert_errors(self.scan_id, self._err_rows)
                self._err_rows = []
        if force:
            self.store.commit()

    def _write_top_files(self) -> None:
        rows = [r for (_, _, r) in sorted(self._top, reverse=True)]
        if rows:
            self.store.insert_files(self.scan_id, rows)
        self.store.commit()

    def _totals(self) -> dict:
        return {
            "size": self.total_size, "apparent": self.total_apparent,
            "files": self.n_files, "dirs": self.n_dirs, "errors": self.n_errors,
            "hardlinks_skipped": self.hardlinks_skipped,
        }

    def _emit_progress(self, current: str, force: bool = False, done: bool = False) -> None:
        if self.progress_cb is None:
            return
        now = time.monotonic()
        if not force and now - self._last_progress < self.progress_interval:
            return
        self._last_progress = now
        self.progress_cb(ScanProgress(
            files=self.n_files, dirs=self.n_dirs, size=self.total_size,
            errors=self.n_errors, current=current, elapsed=now - self._t0, done=done,
            cancelled=self.cancel_event.is_set(),
            expected_size=self.estimate.size if self.estimate else None,
            expected_files=self.estimate.files if self.estimate else None,
        ))


def scan(store: Store, options: ScanOptions, progress: Optional[ProgressCallback] = None,
         cancel_event: Optional[threading.Event] = None) -> ScanResult:
    """Raccourci : lance un scan complet et renvoie son résultat."""
    return Scanner(store, options, progress, cancel_event).run()


__all__ = [
    "ScanOptions", "ScanProgress", "ScanResult", "Scanner", "scan",
    "default_excludes", "normalize_root",
]
