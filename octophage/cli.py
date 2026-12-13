"""Interface en ligne de commande d'octophage.

Exemples :
    octophage scan                      # scanne / et génère le rapport HTML
    octophage scan ~/Movies --open      # scanne un dossier et ouvre le rapport
    octophage report                    # régénère le rapport du dernier scan, sans rescanner
    octophage list                      # liste les scans enregistrés
    octophage mcp --config              # bloc à ajouter à la configuration de Claude Desktop
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Optional

from . import __version__
from .estimate import estimate_scan
from .report import ReportOptions, write_report
from .scanner import ScanOptions, ScanProgress, Scanner, normalize_root
from .store import Store, default_db_path

_SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


# -- Formatage -------------------------------------------------------------------

def format_size(n: float, iec: bool = False) -> str:
    """Taille lisible à la française : « 12,4 Go » (ou « 11,5 Gio » en binaire)."""
    base = 1024 if iec else 1000
    units = ["o", "Kio", "Mio", "Gio", "Tio", "Pio"] if iec else ["o", "Ko", "Mo", "Go", "To", "Po"]
    v = float(n)
    i = 0
    while v >= base and i < len(units) - 1:
        v /= base
        i += 1
    if i == 0:
        return f"{int(v)} {units[0]}"
    digits = 2 if v < 10 else (1 if v < 100 else 0)
    return f"{v:.{digits}f}".replace(".", ",") + " " + units[i]


def format_int(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def format_duration(s: float) -> str:
    if s < 60:
        return f"{s:.1f} s".replace(".", ",")
    m, sec = divmod(int(s), 60)
    if m < 60:
        return f"{m} min {sec:02d} s"
    h, m = divmod(m, 60)
    return f"{h} h {m:02d} min"


def _ellipsize_middle(text: str, width: int) -> str:
    if width <= 1:
        return ""
    if len(text) <= width:
        return text
    keep = width - 1
    left = keep // 3
    return text[:left] + "…" + text[len(text) - (keep - left):]


# -- Progression -----------------------------------------------------------------

_BAR_PARTIALS = " ▏▎▍▌▋▊▉█"


def render_bar(fraction: float, width: int = 24) -> str:
    """Barre de progression en caractères Unicode, précise au huitième de case."""
    fraction = max(0.0, min(1.0, fraction))
    eighths = int(round(fraction * width * 8))
    full, part = divmod(eighths, 8)
    bar = "█" * full
    if full < width:
        bar += _BAR_PARTIALS[part] + " " * (width - full - 1)
    return "▕" + bar + "▏"


def render_progress(p: ScanProgress, width: int, iec: bool = False, spinner: str = "") -> str:
    """Ligne de progression ajustée à ``width`` colonnes.

    Les éléments sont ajoutés par ordre d'importance tant qu'il reste de la place ;
    le dossier courant occupe ce qui reste, tronqué au milieu.
    """
    frac = p.fraction
    segments: list[str] = []
    if frac is not None:
        pct = f"{int(frac * 100):>3d} %"
        segments.append(f"{render_bar(frac)} {pct}")
        size = format_size(p.size, iec)
        if p.expected_size:
            size += f" / ≈ {format_size(p.expected_size, iec)}"
        segments.append(size)
        segments.append(f"{format_int(p.files)} fichiers")
        eta = p.eta
        if eta is not None:
            segments.append(f"reste ≈ {format_duration(eta)}")
    else:
        segments.append(f"{format_int(p.files)} fichiers")
        segments.append(f"{format_int(p.dirs)} dossiers")
        segments.append(format_size(p.size, iec))
    if p.errors:
        segments.append(f"{format_int(p.errors)} erreurs")
    if p.elapsed > 0:
        segments.append(f"{format_int(int(p.files / p.elapsed))} fich./s")

    line = spinner + " " if spinner else ""
    for i, seg in enumerate(segments):
        piece = seg if i == 0 else " · " + seg
        if len(line) + len(piece) > width - 1:
            break
        line += piece
    room = width - len(line) - 3
    if p.current and room > 10:
        line += "  " + _ellipsize_middle(p.current, room)
    return line[: width - 1]


class ProgressPrinter:
    """Affiche la progression sur une ligne (terminal) ou périodiquement (fichier/pipe)."""

    def __init__(self, stream=sys.stderr, iec: bool = False, quiet: bool = False):
        self.stream = stream
        self.iec = iec
        self.quiet = quiet
        self.tty = stream.isatty()
        self._tick = 0
        self._last_line = 0.0

    def __call__(self, p: ScanProgress) -> None:
        if self.quiet:
            return
        if self.tty:
            self._tick += 1
            spin = "✓" if p.done else _SPINNER[self._tick % len(_SPINNER)]
            width = shutil.get_terminal_size((100, 20)).columns
            self.stream.write("\r\x1b[2K" + render_progress(p, width, self.iec, spin))
            if p.done:
                self.stream.write("\n")
            self.stream.flush()
        elif p.done or time.monotonic() - self._last_line > 5:
            self._last_line = time.monotonic()
            line = render_progress(p, 200, self.iec)
            self.stream.write(f"[{format_duration(p.elapsed)}] {line}\n")
            self.stream.flush()


# -- Commandes ---------------------------------------------------------------------

def _open_store(args: argparse.Namespace) -> Store:
    return Store(Path(args.db).expanduser() if args.db else default_db_path())


def _report_options(args: argparse.Namespace) -> ReportOptions:
    return ReportOptions(
        max_nodes=args.max_nodes, min_fraction=args.min_percent / 100.0,
        top_files=args.top_files, units="iec" if args.iec else "si",
        group="family" if args.by_family else "ext", depth=args.depth,
    )


def _default_report_path(scan_id: int) -> Path:
    return Path.cwd() / f"octophage-scan-{scan_id}.html"


def _generate_report(store: Store, scan_id: int, args: argparse.Namespace) -> Path:
    echarts_js: Optional[str] = None
    if args.echarts_js:
        echarts_js = Path(args.echarts_js).expanduser().read_text(encoding="utf-8")
    out = Path(args.output).expanduser() if args.output else _default_report_path(scan_id)
    t0 = time.monotonic()
    write_report(store, scan_id, out, _report_options(args), echarts_js, offline=args.offline)
    print(f"Rapport HTML : {out.resolve()}  ({format_duration(time.monotonic() - t0)})")
    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return out


def cmd_scan(args: argparse.Namespace) -> int:
    options = ScanOptions(
        root=normalize_root(args.path),
        include_volumes=args.include_volumes,
        default_excludes=not args.no_default_excludes,
        extra_excludes=args.exclude or [],
        one_file_system=args.one_file_system,
        keep_files=args.keep_files,
    )
    store = _open_store(args)
    printer = ProgressPrinter(iec=args.iec, quiet=args.quiet)
    cancel = threading.Event()
    estimate = None if args.no_estimate else estimate_scan(store, options.root)
    scanner = Scanner(store, options, progress=printer, cancel_event=cancel, estimate=estimate)

    # Premier Ctrl+C : arrêt propre (résultats partiels enregistrés).
    # Second Ctrl+C : arrêt immédiat.
    def on_sigint(signum, frame):
        if cancel.is_set():
            signal.signal(signal.SIGINT, signal.default_int_handler)
            raise KeyboardInterrupt
        cancel.set()
        sys.stderr.write("\nInterruption demandée : finalisation des résultats partiels "
                         "(Ctrl+C à nouveau pour abandonner)…\n")

    previous = signal.signal(signal.SIGINT, on_sigint)
    if not args.quiet:
        print(f"Scan de {options.root}", file=sys.stderr)
        by_reason: dict[str, list[str]] = {}
        for path, reason in sorted(scanner.excludes.items()):
            by_reason.setdefault(reason, []).append(path)
        for reason, paths in by_reason.items():
            shown = ", ".join(paths[:6]) + (f", … (+{len(paths) - 6})" if len(paths) > 6 else "")
            print(f"  Exclus ({reason}) : {shown}", file=sys.stderr)
        print(f"Base : {store.path}", file=sys.stderr)
        if estimate is None:
            print("Estimation : aucune (premier scan de ce dossier) — progression sans pourcentage.",
                  file=sys.stderr)
        else:
            what = f"≈ {format_size(estimate.size, args.iec)}"
            if estimate.files:
                what += f", {format_int(estimate.files)} fichiers"
            print(f"Estimation : {what} ({estimate.label})", file=sys.stderr)
    try:
        result = scanner.run()
    except KeyboardInterrupt:
        print("\nScan abandonné.", file=sys.stderr)
        return 130
    finally:
        signal.signal(signal.SIGINT, previous)

    iec = args.iec
    print()
    status = "terminé" if result.status == "complete" else "INTERROMPU (résultats partiels)"
    print(f"Scan n°{result.scan_id} {status} en {format_duration(result.elapsed)}")
    print(f"  Taille sur disque : {format_size(result.size, iec)}"
          f"   (apparente : {format_size(result.apparent, iec)})")
    print(f"  {format_int(result.files)} fichiers, {format_int(result.dirs)} dossiers")
    if result.hardlinks_skipped:
        print(f"  {format_int(result.hardlinks_skipped)} liens physiques déjà comptés ignorés")
    if result.excluded_hit:
        print("  Non parcourus :")
        for path, reason in result.excluded_hit:
            print(f"    {path}  — {reason}")
    _print_errors(store, result.scan_id, result.errors, limit=args.show_errors)

    if not args.no_report:
        _generate_report(store, result.scan_id, args)
    store.close()
    return 0 if result.status == "complete" else 2


def _print_errors(store: Store, scan_id: int, count: int, limit: int) -> None:
    if not count:
        print("  Aucune erreur de lecture.")
        return
    print(f"  {format_int(count)} chemin(s) illisible(s), ignoré(s) :")
    for path, msg in store.errors(scan_id, limit=limit):
        print(f"    {path}  — {msg}")
    if count > limit:
        print(f"    … et {format_int(count - limit)} autres : octophage errors {scan_id}")
    if sys.platform == "darwin":
        print("  Astuce macOS : accordez l'« Accès complet au disque » à votre terminal "
              "(Réglages Système › Confidentialité et sécurité) pour en réduire le nombre.")


def _resolve_scan_id(store: Store, args: argparse.Namespace) -> Optional[int]:
    if getattr(args, "scan_id", None) is not None:
        if store.get_scan(args.scan_id) is None:
            print(f"Scan {args.scan_id} introuvable.", file=sys.stderr)
            return None
        return args.scan_id
    root = normalize_root(args.root) if getattr(args, "root", None) else None
    scan = store.latest_scan(root)
    if scan is None:
        where = f" pour {root}" if root else ""
        print(f"Aucun scan exploitable{where} dans {store.path}. Lancez d'abord « octophage scan ».",
              file=sys.stderr)
        return None
    return scan.id


def cmd_report(args: argparse.Namespace) -> int:
    store = _open_store(args)
    scan_id = _resolve_scan_id(store, args)
    if scan_id is None:
        return 1
    _generate_report(store, scan_id, args)
    store.close()
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    store = _open_store(args)
    scans = store.list_scans()
    if not scans:
        print(f"Aucun scan dans {store.path}.")
        return 0
    print(f"Base : {store.path}")
    print(f"{'ID':>4}  {'Date':16}  {'Statut':11}  {'Taille':>10}  {'Fichiers':>12}  {'Erreurs':>8}  Racine")
    for s in scans:
        date = time.strftime("%Y-%m-%d %H:%M", time.localtime(s.started_at))
        print(f"{s.id:>4}  {date:16}  {s.status:11}  {format_size(s.total_size, args.iec):>10}  "
              f"{format_int(s.file_count):>12}  {format_int(s.error_count):>8}  {s.root}")
    store.close()
    return 0


def cmd_errors(args: argparse.Namespace) -> int:
    store = _open_store(args)
    scan_id = _resolve_scan_id(store, args)
    if scan_id is None:
        return 1
    for path, msg in store.errors(scan_id):
        print(f"{path}\t{msg}")
    store.close()
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    store = _open_store(args)
    for sid in args.scan_ids:
        if store.get_scan(sid) is None:
            print(f"Scan {sid} introuvable.", file=sys.stderr)
            continue
        store.delete_scan(sid)
        print(f"Scan {sid} supprimé.")
    if args.vacuum:
        store.vacuum()
    store.close()
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    """Ne garde que les N derniers scans exploitables de chaque racine."""
    store = _open_store(args)
    stale = store.mark_stale_running() if args.stale else 0
    by_root: dict[str, list] = {}
    for s in store.list_scans():  # du plus récent au plus ancien
        by_root.setdefault(s.root, []).append(s)
    removed = 0
    for root, scans in by_root.items():
        for s in scans[args.keep:]:
            store.delete_scan(s.id)
            removed += 1
    store.vacuum()
    print(f"{removed} scan(s) supprimé(s)" + (f", {stale} scan(s) bloqué(s) marqué(s) en échec" if stale else "") + ".")
    store.close()
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """Serveur MCP sur stdio (lancé par Claude Desktop), ou aide à sa configuration."""
    from . import mcp_server  # import tardif : la CLI n'en a pas besoin
    db = Path(args.db).expanduser() if args.db else None
    if args.install:
        path = mcp_server.install_in_claude(db)
        print(f"OctoPhage ajouté à {path} (ancienne version : {path.name}.bak).\n"
              "Quittez puis relancez Claude Desktop pour en tenir compte.")
        return 0
    if args.config:
        print(f"À fusionner dans {mcp_server.claude_config_path()} :\n", file=sys.stderr)
        print(mcp_server.config_snippet(db))
        return 0
    return mcp_server.run(db)


# -- Analyse des arguments -------------------------------------------------------------

def _add_report_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("rapport HTML")
    g.add_argument("-o", "--output", help="fichier HTML à écrire (défaut : ./octophage-scan-<id>.html)")
    g.add_argument("--open", action="store_true", help="ouvrir le rapport dans le navigateur")
    g.add_argument("--max-nodes", type=int, default=3000,
                   help="nombre maximal de dossiers détaillés dans le rapport (défaut : 3000)")
    g.add_argument("--min-percent", type=float, default=0.01,
                   help="taille minimale d'un dossier détaillé, en %% du total (défaut : 0.01)")
    g.add_argument("--depth", type=int, default=4, choices=range(2, 8), metavar="2-7",
                   help="nombre d'anneaux affichés au départ (défaut : 4)")
    g.add_argument("--top-files", type=int, default=50, help="nombre de gros fichiers listés (défaut : 50)")
    g.add_argument("--by-family", action="store_true",
                   help="afficher d'abord la répartition par famille (vidéo, photo, RAW…)")
    g.add_argument("--offline", action="store_true",
                   help="embarquer ECharts dans le HTML (rapport lisible hors ligne, +1 Mo)")
    g.add_argument("--echarts-js", metavar="FICHIER",
                   help="embarquer cette copie d'echarts.min.js plutôt que celle d'octophage")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="octophage",
        description="Analyse l'occupation d'un disque et génère un rapport HTML interactif.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    # Options communes, acceptées après le nom de la commande.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help=f"base SQLite (défaut : {default_db_path()})")
    common.add_argument("--iec", action="store_true",
                        help="unités binaires (Gio = 2^30) au lieu de Go = 10^9")
    sub = parser.add_subparsers(dest="command", metavar="COMMANDE")

    p = sub.add_parser("scan", parents=[common], help="scanner un dossier (défaut : /) puis générer le rapport")
    p.add_argument("path", nargs="?", default=os.path.abspath(os.sep), help="dossier à analyser (défaut : /)")
    p.add_argument("--include-volumes", action="store_true",
                   help="inclure /Volumes (disques externes, réseau) — /mnt et /media sous Linux")
    p.add_argument("--exclude", action="append", metavar="CHEMIN", help="exclure ce chemin (répétable)")
    p.add_argument("--no-default-excludes", action="store_true",
                   help="désactiver les exclusions système par défaut (/dev, /private/var/vm…)")
    p.add_argument("-x", "--one-file-system", action="store_true",
                   help="rester sur le système de fichiers de départ (déconseillé sur / avec macOS : "
                        "le volume de données APFS serait ignoré)")
    p.add_argument("--keep-files", type=int, default=1000,
                   help="nombre de plus gros fichiers mémorisés (défaut : 1000)")
    p.add_argument("--no-report", action="store_true", help="ne pas générer le rapport HTML")
    p.add_argument("--no-estimate", action="store_true",
                   help="ne pas estimer le volume à scanner (pas de pourcentage)")
    p.add_argument("--show-errors", type=int, default=20, metavar="N",
                   help="nombre d'erreurs affichées en fin de scan (défaut : 20)")
    p.add_argument("-q", "--quiet", action="store_true", help="pas d'affichage de progression")
    _add_report_args(p)
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("report", parents=[common], help="générer le rapport HTML d'un scan existant (sans rescanner)")
    p.add_argument("scan_id", nargs="?", type=int, help="identifiant du scan (défaut : le plus récent)")
    p.add_argument("--root", help="prendre le dernier scan de cette racine")
    _add_report_args(p)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("list", parents=[common], help="lister les scans enregistrés")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("errors", parents=[common], help="lister tous les chemins illisibles d'un scan")
    p.add_argument("scan_id", nargs="?", type=int)
    p.add_argument("--root")
    p.set_defaults(func=cmd_errors)

    p = sub.add_parser("delete", parents=[common], help="supprimer des scans")
    p.add_argument("scan_ids", nargs="+", type=int)
    p.add_argument("--vacuum", action="store_true", help="compacter la base ensuite")
    p.set_defaults(func=cmd_delete)

    # « app » : les options sont celles de gui.main (octophage app --help).
    sub.add_parser("app", add_help=False, help="ouvrir l'application (fenêtre native ou navigateur)")

    p = sub.add_parser("mcp", parents=[common],
                       help="serveur MCP pour Claude (expliquer le dossier mis en avant dans l'app)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--config", action="store_true",
                   help="afficher le bloc à ajouter à la configuration de Claude Desktop")
    g.add_argument("--install", action="store_true",
                   help="l'ajouter directement à la configuration de Claude Desktop")
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("prune", parents=[common], help="ne garder que les derniers scans de chaque racine")
    p.add_argument("--keep", type=int, default=1, help="scans conservés par racine (défaut : 1)")
    p.add_argument("--stale", action="store_true",
                   help="marquer en échec les scans restés « en cours » (processus tué)")
    p.set_defaults(func=cmd_prune)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["app"]:
        from . import gui  # import tardif : la CLI n'en a pas besoin
        return gui.main(argv[1:])
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    try:
        return args.func(args)
    except (NotADirectoryError, FileNotFoundError, ValueError) as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrompu.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
