"""Description textuelle d'un dossier, destinée à une IA (serveur MCP).

Tout vient de la base (scan) : tailles, sous-dossiers, types de fichiers, plus
gros fichiers mémorisés. S'y ajoute, si le dossier est accessible, la liste de
ses entrées lue directement sur le disque (noms, tailles et dates seulement :
jamais le contenu d'un fichier), utile quand le dossier ne contient que de petits
fichiers que le scan n'a pas mémorisés.
"""

from __future__ import annotations

import os
import time
from typing import Optional

from .categories import ext_label, family_of
from .store import DirRow, ScanInfo, Store

MAX_CHILDREN = 40        # sous-dossiers directs détaillés
MAX_GRANDCHILDREN = 5    # sous-sous-dossiers détaillés pour chacun des plus gros sous-dossiers
GRANDCHILD_PARENTS = 8
MAX_SIBLINGS = 15
MAX_EXT = 25
MAX_FILES = 25
MAX_LISTING = 60
MAX_ERRORS = 5

STATUS_LABEL = {"complete": "terminé", "interrupted": "interrompu (résultats partiels)",
                "running": "en cours", "failed": "échec"}


def fmt_size(n: float) -> str:
    """Taille lisible, unités décimales comme le Finder : « 132 Go », « 4,52 Mo »."""
    units = ["o", "Ko", "Mo", "Go", "To", "Po"]
    v = float(n)
    i = 0
    while v >= 1000 and i < len(units) - 1:
        v /= 1000
        i += 1
    if i == 0:
        return f"{int(v)} o"
    digits = 2 if v < 10 else (1 if v < 100 else 0)
    return f"{v:.{digits}f}".replace(".", ",") + " " + units[i]


def fmt_int(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def fmt_pct(part: int, whole: int) -> str:
    if not whole:
        return "–"
    p = 100 * part / whole
    if 0 < p < 0.1:
        return "< 0,1 %"
    return f"{p:.1f}".replace(".", ",") + " %"


def fmt_date(ts: Optional[float], with_time: bool = True) -> str:
    if not ts:
        return "–"
    return time.strftime("%d/%m/%Y %H:%M" if with_time else "%d/%m/%Y", time.localtime(ts))


def _n(count: int, word: str) -> str:
    return f"{fmt_int(count)} {word}{'s' if count > 1 else ''}"


def _rel(path: str, base: str) -> str:
    prefix = base if base.endswith(("/", "\\")) else base + os.sep
    return path[len(prefix):] if path.startswith(prefix) else path


def _dir_line(row: DirRow, whole: int) -> str:
    parts = [fmt_size(row.size), fmt_pct(row.size, whole), f"{fmt_int(row.file_count)} fichiers"]
    if row.dir_count:
        parts.append(f"{fmt_int(row.dir_count)} sous-dossiers")
    if row.error:
        parts.append("illisible")
    return f"{row.name}/ — " + " · ".join(parts)


def describe_dir(store: Store, scan: ScanInfo, row: DirRow, highlighted_at: Optional[float] = None,
                 live: bool = True) -> str:
    """Compte rendu factuel d'un dossier (Markdown), à partir d'un scan."""
    path = store.dir_path(scan.id, row.id)
    out: list[str] = [f"# Dossier : {path}", ""]
    host = f" sur {scan.hostname}" if scan.hostname else ""
    out.append(f"Données du scan n°{scan.id} du {fmt_date(scan.started_at)}{host} "
               f"(racine {scan.root}, {STATUS_LABEL.get(scan.status, scan.status)}).")
    if highlighted_at:
        out.append(f"Mis en avant dans OctoPhage le {fmt_date(highlighted_at)}.")
    out.append("")

    # -- Chiffres -------------------------------------------------------------------
    out.append("## Chiffres")
    out.append(f"- Taille sur disque : {fmt_size(row.size)} ({fmt_int(row.size)} octets), "
               f"{fmt_pct(row.size, scan.total_size)} de l'analyse")
    if row.apparent and abs(row.apparent - row.size) > 0.05 * max(row.size, 1):
        out.append(f"- Taille apparente : {fmt_size(row.apparent)} "
                   "(écart dû à la compression APFS, à des fichiers creux ou non téléchargés)")
    out.append(f"- Fichiers : {fmt_int(row.file_count)} dans tout le sous-arbre, dont "
               f"{fmt_int(row.own_files)} directement dans le dossier ({fmt_size(row.own_size)})")
    kids = store.children(scan.id, row.id)
    if row.dir_count:
        out.append(f"- Sous-dossiers : {fmt_int(row.dir_count)} au total, dont {fmt_int(len(kids))} directs")
    else:
        out.append("- Aucun sous-dossier")
    if row.error:
        out.append("- ⚠ Le dossier n'a pas pu être lu pendant le scan (permissions).")
    out.append("")

    # -- Emplacement : parents et voisins ----------------------------------------------
    ancestors = store.ancestors(scan.id, row.id)
    if ancestors:
        out.append("## Emplacement (dossiers parents, de la racine de l'analyse au parent direct)")
        for i, a in enumerate(ancestors):
            label = scan.root if i == 0 else a.name
            out.append(f"{'  ' * i}- {label} — {fmt_size(a.size)}")
        parent = ancestors[-1]
        siblings = [s for s in store.children(scan.id, parent.id) if s.id != row.id]
        if siblings:
            out.append("")
            out.append(f"Autres sous-dossiers du parent ({len(siblings)}) :")
            for s in siblings[:MAX_SIBLINGS]:
                out.append(f"- {_dir_line(s, parent.size)}")
            if len(siblings) > MAX_SIBLINGS:
                rest = siblings[MAX_SIBLINGS:]
                out.append(f"- … et {len(rest)} autres ({fmt_size(sum(s.size for s in rest))})")
        out.append("")

    # -- Sous-dossiers ----------------------------------------------------------------
    if kids:
        out.append(f"## Sous-dossiers directs ({len(kids)}, du plus gros au plus petit)")
        for i, k in enumerate(kids[:MAX_CHILDREN]):
            out.append(f"- {_dir_line(k, row.size)}")
            if i < GRANDCHILD_PARENTS and k.dir_count:
                grand = store.children(scan.id, k.id)
                for g in grand[:MAX_GRANDCHILDREN]:
                    out.append(f"  - {_dir_line(g, k.size)}")
                if len(grand) > MAX_GRANDCHILDREN:
                    rest = grand[MAX_GRANDCHILDREN:]
                    out.append(f"  - … et {len(rest)} autres ({fmt_size(sum(g.size for g in rest))})")
        if len(kids) > MAX_CHILDREN:
            rest = kids[MAX_CHILDREN:]
            out.append(f"- … et {len(rest)} autres sous-dossiers ({fmt_size(sum(k.size for k in rest))})")
        out.append("")

    # -- Types de fichiers ----------------------------------------------------------------
    exts = store.ext_breakdown(scan.id, row.id, row.hi)
    if exts:
        total = sum(e[1] for e in exts) or 1
        fams: dict[str, list[int]] = {}
        for ext, size, count in exts:
            f = fams.setdefault(family_of(ext), [0, 0])
            f[0] += size
            f[1] += count
        out.append("## Types de fichiers (tout le sous-arbre)")
        out.append("Familles : " + " · ".join(
            f"{name} {fmt_pct(s, total)}" for name, (s, _) in sorted(fams.items(), key=lambda kv: -kv[1][0])))
        out.append("")
        out.append("| Extension | Famille | Taille | Part | Fichiers |")
        out.append("|---|---|---:|---:|---:|")
        for ext, size, count in exts[:MAX_EXT]:
            out.append(f"| {ext_label(ext)} | {family_of(ext)} | {fmt_size(size)} | "
                       f"{fmt_pct(size, total)} | {fmt_int(count)} |")
        if len(exts) > MAX_EXT:
            rest = exts[MAX_EXT:]
            out.append(f"| {len(rest)} autres extensions | | {fmt_size(sum(e[1] for e in rest))} | "
                       f"{fmt_pct(sum(e[1] for e in rest), total)} | {fmt_int(sum(e[2] for e in rest))} |")
        out.append("")

    # -- Plus gros fichiers ------------------------------------------------------------------
    files = store.top_files(scan.id, limit=MAX_FILES, lo=row.id, hi=row.hi)
    if files:
        out.append("## Plus gros fichiers (parmi les plus gros mémorisés par le scan)")
        for f in files:
            out.append(f"- {_rel(f['path'], path)} — {fmt_size(f['size'])} · modifié le "
                       f"{fmt_date(f['mtime'], with_time=False)}")
        out.append("")

    # -- Contenu actuel du dossier, lu sur le disque ------------------------------------------
    if live:
        out.extend(_live_listing(path))

    # -- Erreurs de lecture ---------------------------------------------------------------------
    errs = _errors_under(store, scan.id, path)
    if errs:
        out.append(f"## Chemins illisibles sous ce dossier ({len(errs)})")
        for p, msg in errs[:MAX_ERRORS]:
            out.append(f"- {_rel(p, path)} : {msg}")
        out.append("")

    # -- Compte rendu existant -----------------------------------------------------------------
    note = store.get_note(path)
    if note:
        out.append(f"## Compte rendu déjà enregistré (le {fmt_date(note['updated_at'])}"
                   + (f", dossier de {fmt_size(note['size'])} à l'époque" if note.get("size") else "") + ")")
        out.append(note["text"])
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def _live_listing(path: str) -> list[str]:
    """Entrées du dossier lues sur le disque maintenant (noms, tailles, dates)."""
    out = ["## Contenu actuel sur le disque (lecture directe : noms seulement, pas le contenu)"]
    try:
        with os.scandir(path) as it:
            entries = list(it)
    except FileNotFoundError:
        return out + ["Le dossier n'existe plus, ou le disque qui le contient n'est pas branché.", ""]
    except PermissionError:
        return out + ["Lecture refusée (permissions) : seules les données du scan sont disponibles.", ""]
    except OSError as e:
        return out + [f"Lecture impossible : {e}", ""]
    if not entries:
        return out + ["Le dossier est vide aujourd'hui.", ""]
    rows = []
    for e in entries:
        try:
            is_dir = e.is_dir(follow_symlinks=False)
            st = e.stat(follow_symlinks=False)
        except OSError:
            continue
        rows.append((not is_dir, e.name.lower(), e.name, is_dir, e.is_symlink(), st.st_size, st.st_mtime))
    rows.sort()
    n_dirs = sum(1 for r in rows if r[3])
    out.append(f"{_n(len(rows), 'entrée')} aujourd'hui ({_n(n_dirs, 'dossier')}, {_n(len(rows) - n_dirs, 'fichier')})"
               + (f", {MAX_LISTING} premières par ordre alphabétique, dossiers d'abord :" if len(rows) > MAX_LISTING else " :"))
    for _, _, name, is_dir, is_link, size, mtime in rows[:MAX_LISTING]:
        if is_link:
            out.append(f"- {name} (lien symbolique)")
        elif is_dir:
            out.append(f"- {name}/ — modifié le {fmt_date(mtime, with_time=False)}")
        else:
            out.append(f"- {name} — {fmt_size(size)} · modifié le {fmt_date(mtime, with_time=False)}")
    out.append("")
    return out


def _errors_under(store: Store, scan_id: int, path: str) -> list[tuple[str, str]]:
    prefix = path if path.endswith(("/", "\\")) else path + os.sep
    rows = store.conn.execute(
        "SELECT path, message FROM errors WHERE scan_id=? AND (path=? OR substr(path, 1, ?)=?) "
        "ORDER BY path LIMIT 200",
        (scan_id, path, len(prefix), prefix),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def describe_scans(store: Store) -> str:
    scans = store.list_scans()
    if not scans:
        return "Aucune analyse enregistrée : lancez d'abord une analyse dans OctoPhage."
    out = ["| N° | Date | Racine | Taille | Fichiers | Statut |", "|---:|---|---|---:|---:|---|"]
    for s in scans:
        out.append(f"| {s.id} | {fmt_date(s.started_at)} | {s.root} | {fmt_size(s.total_size)} | "
                   f"{fmt_int(s.file_count)} | {STATUS_LABEL.get(s.status, s.status)} |")
    return "\n".join(out) + "\n"
