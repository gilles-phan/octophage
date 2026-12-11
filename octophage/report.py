"""Construction des données du rapport et génération du HTML autonome.

Un disque complet compte des centaines de milliers de dossiers : impossible de
tous les envoyer au navigateur. On retient les dossiers les plus significatifs
(file de priorité par taille, plafonnée à ``max_nodes``) ; pour chaque dossier
retenu, le reste est résumé par deux feuilles synthétiques :
- « fichiers » : les fichiers directement dans le dossier ;
- « petits dossiers » : les sous-dossiers non retenus.

La répartition par extension d'un dossier retenu porte sur tout son sous-arbre.
Elle est calculée en une seule passe sur ``dir_ext`` grâce à la numérotation en
pré-ordre (voir store.py).
"""

from __future__ import annotations

import heapq
import html
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .categories import FAMILY_ORDER, ext_label, family_of
from .store import DirRow, ScanInfo, Store

ECHARTS_CDN = "https://cdn.jsdelivr.net/npm/echarts@5.6.0/dist/echarts.min.js"
_TEMPLATE = Path(__file__).parent / "templates" / "report.html"
WEB_DIR = Path(__file__).parent / "web"

# Libellé de l'agrégat des extensions au-delà du top affiché.
OTHER_EXT = "(autres extensions)"


@dataclass
class ReportOptions:
    max_nodes: int = 3000          # dossiers réels envoyés au navigateur
    min_fraction: float = 0.0001   # taille minimale d'un dossier, en fraction du total
    top_ext: int = 40              # extensions détaillées par dossier
    top_files: int = 50            # gros fichiers affichés
    files_pool: int = 1000         # gros fichiers embarqués (filtrage par dossier)
    max_errors: int = 1000         # erreurs listées dans le HTML
    units: str = "si"              # si (Go = 10^9) | iec (Gio = 2^30)
    group: str = "ext"             # vue initiale du camembert : ext | family
    depth: int = 4                 # anneaux affichés initialement


@dataclass
class _Node:
    row: DirRow
    path: str
    parent: Optional["_Node"]
    children: list["_Node"] = field(default_factory=list)
    n_children: int = 0                      # sous-dossiers réels (retenus ou non)
    own_ext: dict = field(default_factory=dict)       # ext -> [taille, nombre]
    partial_ext: dict = field(default_factory=dict)   # fichiers directs + sous-dossiers non retenus
    rec_ext: dict = field(default_factory=dict)       # sous-arbre complet


def _select_nodes(store: Store, scan: ScanInfo, opts: ReportOptions,
                  root_row: DirRow, root_path: str) -> list[_Node]:
    """Retient les dossiers les plus gros (au plus max_nodes), en partant de ``root_row``."""
    min_size = max(1, int(root_row.size * opts.min_fraction))
    selected: list[_Node] = []
    counter = 0
    # Tas max sur la taille : (-taille, compteur, ligne, parent)
    heap: list = [(-root_row.size, counter, root_row, None)]
    while heap and len(selected) < opts.max_nodes:
        _, _, row, parent = heapq.heappop(heap)
        path = root_path if parent is None else _join(parent.path, row.name)
        node = _Node(row=row, path=path, parent=parent)
        if parent is not None:
            parent.children.append(node)
        selected.append(node)
        kids = store.children(scan.id, row.id)
        node.n_children = len(kids)
        for kid in kids:
            if kid.size >= min_size:
                counter += 1
                heapq.heappush(heap, (-kid.size, counter, kid, node))
    for n in selected:
        n.children.sort(key=lambda c: -c.row.size)
    return selected


def _join(parent: str, name: str) -> str:
    if parent.endswith(("/", "\\")):
        return parent + name
    sep = "\\" if ("\\" in parent and "/" not in parent) else "/"
    return parent + sep + name


def _add(agg: dict, ext: str, size: int, count: int) -> None:
    cur = agg.get(ext)
    if cur is None:
        agg[ext] = [size, count]
    else:
        cur[0] += size
        cur[1] += count


def _compute_ext(store: Store, scan_id: int, nodes: list[_Node]) -> None:
    """Répartition par extension de chaque nœud retenu, en une passe sur dir_ext."""
    by_id = sorted(nodes, key=lambda n: n.row.id)
    root = by_id[0]
    stack: list[_Node] = []
    idx = 0
    for dir_id, ext, size, count in store.iter_dir_ext(scan_id, root.row.id, root.row.hi):
        # Retire de la pile les nœuds dont le sous-arbre est terminé.
        while stack and dir_id > stack[-1].row.hi:
            stack.pop()
        # Empile les nœuds retenus qui commencent avant (ou à) ce dossier.
        while idx < len(by_id) and by_id[idx].row.id <= dir_id:
            n = by_id[idx]
            idx += 1
            while stack and n.row.id > stack[-1].row.hi:
                stack.pop()
            if n.row.hi >= dir_id:
                stack.append(n)
        target = stack[-1]  # le nœud retenu le plus profond contenant ce dossier
        _add(target.partial_ext, ext, size, count)
        if dir_id == target.row.id:
            _add(target.own_ext, ext, size, count)
    # Remontée : du plus profond (id le plus grand) vers la racine.
    for n in by_id:
        n.rec_ext = {k: list(v) for k, v in n.partial_ext.items()}
    for n in reversed(by_id):
        if n.parent is not None:
            for ext, (size, count) in n.rec_ext.items():
                _add(n.parent.rec_ext, ext, size, count)


def _subtract(a: dict, b: dict) -> dict:
    out = {}
    for ext, (size, count) in a.items():
        bs, bc = b.get(ext, (0, 0))
        if size - bs > 0 or count - bc > 0:
            out[ext] = [size - bs, count - bc]
    return out


def _ext_payload(agg: dict, top: int) -> dict:
    """Sérialise une répartition : extensions (top N + agrégat) et familles."""
    items = sorted(agg.items(), key=lambda kv: (-kv[1][0], kv[0]))
    ext_list = [[ext, s, c] for ext, (s, c) in items[:top]]
    if len(items) > top:
        rest = items[top:]
        ext_list.append([OTHER_EXT, sum(v[0] for _, v in rest), sum(v[1] for _, v in rest), len(rest)])
    fam: dict[str, list[int]] = {}
    for ext, (s, c) in items:
        _add(fam, family_of(ext), s, c)
    fam_list = sorted(([k, s, c] for k, (s, c) in fam.items()), key=lambda x: -x[1])
    return {"ext": ext_list, "fam": fam_list}


def build_report_data(store: Store, scan_id: int, opts: Optional[ReportOptions] = None,
                      root_id: Optional[int] = None) -> dict:
    """Assemble toutes les données (sérialisables en JSON) nécessaires au rapport.

    ``root_id`` : dossier à partir duquel construire la vue (défaut : racine du
    scan). L'application s'en sert pour descendre sans limite de profondeur : le
    détail est recalculé à chaque niveau.
    """
    opts = opts or ReportOptions()
    scan = store.get_scan(scan_id)
    if scan is None:
        raise ValueError(f"Scan {scan_id} introuvable.")
    root_row = store.root_dir(scan.id) if root_id is None else store.get_dir(scan.id, root_id)
    if root_row is None:
        raise ValueError(f"Dossier {root_id} introuvable dans le scan {scan.id}.")
    # Ancêtres de la vue (fil d'Ariane), de la racine du scan au parent : [id, nom, chemin].
    ancestors: list[list] = []
    path = scan.root
    for i, row in enumerate(store.ancestors(scan.id, root_row.id)):
        path = scan.root if i == 0 else _join(path, row.name)
        ancestors.append([row.id, scan.root if i == 0 else row.name, path])
    root_path = scan.root if root_row.parent_id is None else _join(path, root_row.name)
    nodes = _select_nodes(store, scan, opts, root_row, root_path)
    _compute_ext(store, scan.id, nodes)

    out_nodes: list[dict] = []
    index: dict[int, int] = {}  # id du dossier -> index dans out_nodes
    for n in nodes:  # ordre de sélection : un parent précède toujours ses enfants
        r = n.row
        i = len(out_nodes)
        index[r.id] = i
        out_nodes.append({
            "i": i, "p": index[n.parent.row.id] if n.parent else -1, "k": "d",
            "n": r.name if r.parent_id is not None else scan.root, "path": n.path,
            "s": r.size, "a": r.apparent, "f": r.file_count, "d": r.dir_count,
            "lo": r.id, "hi": r.hi, "err": r.error,
            **_ext_payload(n.rec_ext, opts.top_ext),
        })
    # Feuilles synthétiques, ajoutées après les dossiers réels.
    for n in nodes:
        r = n.row
        pi = index[r.id]
        if r.own_size > 0 or r.own_files > 0:
            out_nodes.append({
                "i": len(out_nodes), "p": pi, "k": "files", "n": "(fichiers)",
                "path": n.path, "s": r.own_size, "f": r.own_files, "d": 0,
                **_ext_payload(n.own_ext, opts.top_ext),
            })
        kept_size = sum(c.row.size for c in n.children)
        rest_size = r.size - r.own_size - kept_size
        rest_dirs = n.n_children - len(n.children)
        if rest_dirs > 0 and rest_size > 0:
            rest_files = r.file_count - r.own_files - sum(c.row.file_count for c in n.children)
            out_nodes.append({
                "i": len(out_nodes), "p": pi, "k": "rest",
                "n": f"({rest_dirs} petit{'s' if rest_dirs > 1 else ''} dossier{'s' if rest_dirs > 1 else ''})",
                "path": n.path, "s": rest_size, "f": rest_files, "d": rest_dirs,
                **_ext_payload(_subtract(n.partial_ext, n.own_ext), opts.top_ext),
            })

    files = [
        [r["path"], r["size"], r["apparent"], r["mtime"], r["dir_id"], ext_label(r["ext"])]
        for r in store.top_files(scan.id, limit=max(opts.files_pool, opts.top_files),
                                 lo=root_row.id, hi=root_row.hi)
    ]
    errors = store.errors(scan.id, limit=opts.max_errors)

    ext_seen = set()
    for nd in out_nodes:
        for e in nd["ext"]:
            ext_seen.add(e[0])
    return {
        "version": 1,
        "generatedAt": time.time(),
        "scan": {
            "id": scan.id, "root": scan.root, "status": scan.status,
            "startedAt": scan.started_at, "finishedAt": scan.finished_at,
            "duration": scan.duration, "hostname": scan.hostname, "platform": scan.platform,
            "size": scan.total_size, "apparent": scan.total_apparent,
            "files": scan.file_count, "dirs": scan.dir_count, "errors": scan.error_count,
            "hardlinksSkipped": scan.hardlinks_skipped, "excluded": scan.excluded,
            "options": scan.options,
        },
        "options": {
            "units": opts.units, "group": opts.group, "depth": opts.depth,
            "topFiles": opts.top_files, "maxNodes": opts.max_nodes,
        },
        "view": root_row.id,
        "ancestors": ancestors,
        "families": list(FAMILY_ORDER),
        "extFamily": {e: family_of(e) for e in ext_seen if e != OTHER_EXT},
        "nodes": out_nodes,
        "files": files,
        "errors": errors,
    }


def render_html(data: dict, echarts_js: Optional[str] = None, offline: bool = False) -> str:
    """Rapport HTML autonome : données, composant (report.js) et styles embarqués.

    ECharts : ``echarts_js`` (contenu fourni), sinon la copie livrée avec
    octophage si ``offline``, sinon le CDN.
    """
    template = _TEMPLATE.read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    # Empêche toute fermeture prématurée de la balise <script>.
    payload = payload.replace("</", "<\\/").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    if echarts_js is None and offline:
        echarts_js = (WEB_DIR / "vendor" / "echarts.min.js").read_text(encoding="utf-8")
    if echarts_js:
        tag = "<script>" + echarts_js.replace("</script", "<\\/script") + "</script>"
    else:
        tag = f'<script src="{ECHARTS_CDN}"></script>'
    styles = "\n".join((WEB_DIR / n).read_text(encoding="utf-8") for n in ("theme.css", "report.css"))
    script = (WEB_DIR / "report.js").read_text(encoding="utf-8").replace("</script", "<\\/script")
    title = f"OctoPhage — {data['scan']['root']}"
    # Remplacements séquentiels : les données sont injectées en dernier pour
    # qu'aucun marqueur présent dans un nom de fichier ne soit interprété.
    out = template.replace("__TITLE__", html.escape(title))
    out = out.replace("/*__CSS__*/", styles)
    out = out.replace("/*__REPORT_JS__*/", script)
    out = out.replace("<!--__ECHARTS__-->", tag)
    return out.replace("/*__DATA__*/", payload)


def write_report(store: Store, scan_id: int, output: Path, opts: Optional[ReportOptions] = None,
                 echarts_js: Optional[str] = None, offline: bool = False) -> Path:
    data = build_report_data(store, scan_id, opts)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_html(data, echarts_js, offline), encoding="utf-8")
    return output
