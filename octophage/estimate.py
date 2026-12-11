"""Estimation du volume à scanner, pour afficher une vraie barre de progression.

Sources, de la plus fiable à la moins fiable :
1. un scan précédent en base, de la même racine ou d'un dossier parent : on
   retrouve le sous-arbre et on connaît sa taille *et* son nombre de fichiers ;
2. l'espace utilisé du volume, quand on scanne la racine d'un volume (« / »,
   un disque externe…) : taille seulement, et légèrement surévaluée (instantanés,
   swap, métadonnées) — la barre finira donc un peu avant 100 % ;
3. rien : pour un sous-dossier jamais scanné, l'espace du volume serait un
   majorant trompeur ; on se contente des compteurs.
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass
from typing import Optional

from .scanner import _is_strictly_under, normalize_root
from .store import Store


@dataclass
class Estimate:
    size: int                 # octets attendus (taille sur disque)
    files: Optional[int]      # nombre de fichiers attendus, si connu
    source: str               # "scan" | "volume"
    label: str                # description lisible de la source


def estimate_from_history(store: Store, root: str) -> Optional[Estimate]:
    """Cherche le scan exploitable le plus récent couvrant ``root``."""
    root = normalize_root(root)
    for scan in store.list_scans():  # du plus récent au plus ancien
        if scan.status != "complete":
            continue
        if scan.root == root:
            if scan.total_size <= 0:
                continue
            return Estimate(scan.total_size, scan.file_count, "scan", _label(scan.id, scan.started_at))
        if _is_strictly_under(root, scan.root):
            rel = os.path.relpath(root, scan.root)
            parts = [p for p in rel.replace("\\", "/").split("/") if p]
            row = store.find_dir(scan.id, parts)
            if row is not None and row.size > 0:
                return Estimate(row.size, row.file_count, "scan",
                                _label(scan.id, scan.started_at) + f" de {scan.root}")
    return None


def estimate_from_volume(root: str) -> Optional[Estimate]:
    """Espace utilisé du volume, si ``root`` en est la racine."""
    root = normalize_root(root)
    if not os.path.ismount(root):
        return None
    try:
        usage = shutil.disk_usage(root)
    except OSError:
        return None
    # total - free (= f_bavail) et non usage.used : sur APFS, « used » ne compte que
    # le volume interrogé (quelques Go pour le volume système scellé de « / »),
    # alors que total - free couvre tout le conteneur, volume de données compris.
    used = usage.total - usage.free
    if used <= 0:
        return None
    return Estimate(used, None, "volume", "espace utilisé du volume")


def estimate_scan(store: Store, root: str) -> Optional[Estimate]:
    return estimate_from_history(store, root) or estimate_from_volume(root)


def _label(scan_id: int, started_at: float) -> str:
    return f"scan n°{scan_id} du {time.strftime('%d/%m/%Y', time.localtime(started_at))}"
