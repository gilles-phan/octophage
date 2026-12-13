"""Serveur local de l'application (bibliothèque standard uniquement).

L'interface (octophage/web/app.*) est une page web affichée dans une fenêtre
native (pywebview) ou, à défaut, dans le navigateur. Elle dialogue avec ce
serveur par une petite API JSON.

Sécurité : le serveur n'écoute que sur 127.0.0.1 et exige, pour toute l'API, un
jeton aléatoire transmis dans l'en-tête ``X-Octophage-Token``. Une page web
quelconque ouverte dans le navigateur ne peut pas l'envoyer (en-tête
personnalisé = requête « preflight » CORS, à laquelle on ne répond pas), ni
contourner la vérification de l'en-tête Host (attaque par rebinding DNS).
"""

from __future__ import annotations

import json
import mimetypes
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from . import __version__, mcp_server
from .estimate import estimate_scan
from .report import ReportOptions, build_report_data, render_html
from .scanner import ScanOptions, ScanProgress, Scanner, normalize_root
from .store import Store, default_db_path

WEB_DIR = Path(__file__).parent / "web"
_STATIC_TYPES = {".html", ".css", ".js", ".png", ".svg", ".ico", ".json"}

# Options du rapport dans l'application : plus de détail que le HTML autonome,
# puisque chaque niveau est recalculé à la demande.
APP_REPORT = ReportOptions(max_nodes=2500, min_fraction=0.0005, files_pool=500)


# -- Tâche de scan en arrière-plan ---------------------------------------------------

class ScanJob:
    """Un scan exécuté dans un thread, avec sa dernière progression connue."""

    def __init__(self, db_path: Path, options: ScanOptions):
        self.db_path = db_path
        self.options = options
        self.cancel_event = threading.Event()
        self.progress: Optional[ScanProgress] = None
        self.estimate: Optional[dict] = None
        self.scan_id: Optional[int] = None
        self.result: Optional[dict] = None
        self.error: Optional[str] = None
        self.started = time.time()
        self.thread = threading.Thread(target=self._run, name="octophage-scan", daemon=True)

    @property
    def state(self) -> str:
        if self.error:
            return "error"
        if self.result:
            return "done"
        return "running"

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        try:
            with Store(self.db_path) as store:
                est = estimate_scan(store, self.options.root)
                if est:
                    self.estimate = {"size": est.size, "files": est.files, "label": est.label}
                scanner = Scanner(store, self.options, progress=self._on_progress,
                                  cancel_event=self.cancel_event, estimate=est, progress_interval=0.2)
                res = scanner.run()
                self.scan_id = res.scan_id
                self.result = {
                    "scanId": res.scan_id, "status": res.status, "files": res.files,
                    "dirs": res.dirs, "size": res.size, "errors": res.errors, "elapsed": res.elapsed,
                }
        except Exception as exc:  # remonté à l'interface
            self.error = f"{exc.__class__.__name__}: {exc}"

    def _on_progress(self, p: ScanProgress) -> None:
        self.progress = p

    def to_json(self) -> dict:
        p = self.progress
        prog = None
        if p is not None:
            prog = asdict(p)
            prog["fraction"] = p.fraction
            prog["eta"] = p.eta
        return {
            "state": self.state, "root": self.options.root, "progress": prog,
            "estimate": self.estimate, "result": self.result, "error": self.error,
            "cancelling": self.cancel_event.is_set(),
        }


# -- Actions sur les fichiers -----------------------------------------------------------

def reveal_label() -> str:
    if sys.platform == "darwin":
        return "Afficher dans le Finder"
    if os.name == "nt":
        return "Afficher dans l'Explorateur"
    return "Ouvrir le dossier"


def reveal(path: str) -> None:
    """Montre le fichier dans le gestionnaire de fichiers du système."""
    if sys.platform == "darwin":
        subprocess.run(["open", "-R", path], check=True, timeout=15)
    elif os.name == "nt":
        subprocess.run(["explorer", "/select,", path], timeout=15)  # code retour non fiable
    else:
        target = path if os.path.isdir(path) else os.path.dirname(path)
        subprocess.run(["xdg-open", target], check=True, timeout=15)


def move_to_trash(path: str) -> None:
    """Met un fichier ou un dossier à la corbeille (récupérable)."""
    if sys.platform == "darwin":
        try:  # pyobjc est présent avec pywebview : pas de demande d'autorisation
            from Foundation import NSFileManager, NSURL  # type: ignore
            ok, _, err = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(
                NSURL.fileURLWithPath_(path), None, None)
            if not ok:
                raise OSError(str(err))
            return
        except ImportError:
            pass
        # Repli : le Finder via AppleScript (chemin passé en argument, jamais interpolé).
        subprocess.run(
            ["osascript", "-e", "on run argv",
             "-e", 'tell application "Finder" to delete (POSIX file (item 1 of argv) as alias)',
             "-e", "end run", path],
            check=True, capture_output=True, timeout=60)
    elif shutil.which("gio"):
        subprocess.run(["gio", "trash", path], check=True, capture_output=True, timeout=60)
    else:
        raise OSError("Corbeille non prise en charge sur cette plateforme pour l'instant.")


def volumes_list() -> list[dict]:
    """Disques montés proposés comme cibles de scan (macOS : /Volumes)."""
    out = []
    base = "/Volumes" if sys.platform == "darwin" else None
    if base and os.path.isdir(base):
        for name in sorted(os.listdir(base)):
            p = os.path.join(base, name)
            if os.path.islink(p) or not os.path.isdir(p):
                continue  # « Macintosh HD » est un lien vers /
            try:
                u = shutil.disk_usage(p)
                out.append({"path": p, "name": name, "used": u.total - u.free, "total": u.total})
            except OSError:
                continue
    return out


# -- Application HTTP -----------------------------------------------------------------

class AppServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, db_path: Path, port: int = 0, token: Optional[str] = None):
        super().__init__(("127.0.0.1", port), AppHandler)
        self.db_path = Path(db_path)
        self.token = token or secrets.token_urlsafe(24)
        self.job: Optional[ScanJob] = None
        self.lock = threading.Lock()
        # Base créée d'emblée (et scans « running » orphelins d'une session précédente).
        with Store(self.db_path) as store:
            store.mark_stale_running()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/?t={self.token}"

    def store(self) -> Store:
        return Store(self.db_path)


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class AppHandler(BaseHTTPRequestHandler):
    server: AppServer
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:  # silence
        pass

    # -- utilitaires ----------------------------------------------------------------

    def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: Any, status: int = 200) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1_000_000:
            raise ApiError(413, "Requête trop volumineuse.")
        raw = self.rfile.read(n) if n else b"{}"
        try:
            data = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            raise ApiError(400, "JSON invalide.")
        if not isinstance(data, dict):
            raise ApiError(400, "Objet JSON attendu.")
        return data

    def _host_ok(self) -> bool:
        port = self.server.server_address[1]
        return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

    def _authorized(self) -> bool:
        return secrets.compare_digest(self.headers.get("X-Octophage-Token", ""), self.server.token)

    # -- routage ----------------------------------------------------------------------

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        try:
            if not self._host_ok():
                raise ApiError(403, "Hôte refusé.")
            url = urlparse(self.path)
            if method == "GET" and url.path == "/":
                return self._page(parse_qs(url.query))
            if method == "GET" and url.path.startswith("/static/"):
                return self._static(url.path[len("/static/"):])
            if not url.path.startswith("/api/"):
                raise ApiError(404, "Introuvable.")
            if not self._authorized():
                raise ApiError(403, "Jeton invalide.")
            self._api(method, url.path[len("/api/"):], parse_qs(url.query))
        except ApiError as e:
            self._json({"error": str(e)}, e.status)
        except BrokenPipeError:
            pass
        except Exception as e:  # erreur inattendue : renvoyée à l'interface
            self._json({"error": f"{e.__class__.__name__}: {e}"}, 500)

    def _page(self, query: dict) -> None:
        if query.get("t", [""])[0] != self.server.token:
            raise ApiError(403, "Lien invalide : relancez l'application.")
        html = (WEB_DIR / "app.html").read_text(encoding="utf-8")
        html = html.replace("__TOKEN__", self.server.token).replace("__VERSION__", __version__)
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")

    def _static(self, rel: str) -> None:
        target = (WEB_DIR / rel).resolve()
        if WEB_DIR.resolve() not in target.parents or target.suffix not in _STATIC_TYPES or not target.is_file():
            raise ApiError(404, "Introuvable.")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send(200, target.read_bytes(), ctype)

    def _api(self, method: str, path: str, query: dict) -> None:
        parts = [p for p in path.split("/") if p]
        route = (method, parts[0] if parts else "")
        if route == ("GET", "info"):
            return self._json(self._info())
        if route == ("GET", "scans") and len(parts) == 1:
            return self._json(self._scans())
        if route == ("GET", "scans") and len(parts) == 3 and parts[2] == "view":
            return self._json(self._view(_int(parts[1]), query))
        if route == ("GET", "scans") and len(parts) == 3 and parts[2] == "errors":
            with self.server.store() as st:
                return self._json(st.errors(_int(parts[1]), limit=20000))
        if route == ("DELETE", "scans") and len(parts) == 2:
            return self._json(self._delete(_int(parts[1])))
        if route == ("POST", "scans") and len(parts) == 3 and parts[2] == "export":
            return self._json(self._export(_int(parts[1])))
        if route == ("POST", "scan") and len(parts) == 1:
            return self._json(self._start(self._body()))
        if route == ("GET", "scan") and parts[1:] == ["status"]:
            job = self.server.job
            return self._json(job.to_json() if job else {"state": "idle"})
        if route == ("POST", "scan") and parts[1:] == ["cancel"]:
            if self.server.job:
                self.server.job.cancel_event.set()
            return self._json({"ok": True})
        if route == ("POST", "reveal"):
            body = self._body()
            path = self._checked_path(body)
            reveal(path)
            return self._json({"ok": True})
        if route == ("GET", "highlights"):
            return self._json(self._highlights())
        if route == ("POST", "highlights"):
            return self._json(self._highlight(self._body()))
        if route == ("DELETE", "highlights"):
            with self.server.store() as st:
                st.remove_highlight(_str(self._body().get("path")))
            return self._json({"ok": True})
        if route == ("GET", "notes"):
            with self.server.store() as st:
                return self._json([{
                    "path": n["path"], "text": n["text"], "author": n["author"], "size": n["size"],
                    "updatedAt": n["updated_at"],
                } for n in st.list_notes()])
        if route == ("DELETE", "notes"):
            with self.server.store() as st:
                st.delete_note(_str(self._body().get("path")))
            return self._json({"ok": True})
        if route == ("GET", "mcp"):
            return self._json(self._mcp_info())
        if route == ("POST", "mcp") and parts[1:] == ["install"]:
            try:
                path = mcp_server.install_in_claude(self._db_arg())
            except (ValueError, OSError) as e:
                raise ApiError(409, str(e))
            return self._json({"ok": True, "path": str(path)})
        if route == ("POST", "trash"):
            body = self._body()
            path = self._checked_path(body, for_trash=True)
            move_to_trash(path)
            return self._json({"ok": True})
        raise ApiError(404, "Route inconnue.")

    # -- points d'entrée ----------------------------------------------------------------

    def _info(self) -> dict:
        home = str(Path.home())
        root = os.path.abspath(os.sep)
        try:
            u = shutil.disk_usage(root)
            disk = {"used": u.total - u.free, "total": u.total}
        except OSError:
            disk = None
        return {
            "version": __version__, "platform": sys.platform, "home": home,
            "root": root, "disk": disk, "volumes": volumes_list(),
            "db": str(self.server.db_path), "revealLabel": reveal_label(),
            "canTrash": sys.platform == "darwin" or bool(shutil.which("gio")),
        }

    def _scans(self) -> list[dict]:
        with self.server.store() as st:
            return [{
                "id": s.id, "root": s.root, "status": s.status, "startedAt": s.started_at,
                "duration": s.duration, "size": s.total_size, "files": s.file_count,
                "errors": s.error_count,
            } for s in st.list_scans()]

    def _view(self, scan_id: int, query: dict) -> dict:
        dir_id = query.get("dir", [None])[0]
        with self.server.store() as st:
            if st.get_scan(scan_id) is None:
                raise ApiError(404, "Scan introuvable.")
            data = build_report_data(st, scan_id, APP_REPORT,
                                     root_id=_int(dir_id) if dir_id is not None else None)
        return data

    def _delete(self, scan_id: int) -> dict:
        job = self.server.job
        if job and job.state == "running" and job.scan_id == scan_id:
            raise ApiError(409, "Ce scan est en cours.")
        with self.server.store() as st:
            st.delete_scan(scan_id)
        return {"ok": True}

    def _export(self, scan_id: int) -> dict:
        """Écrit le rapport HTML autonome (hors ligne) dans Téléchargements."""
        with self.server.store() as st:
            data = build_report_data(st, scan_id)
        folder = Path.home() / "Downloads"
        if not folder.is_dir():
            folder = Path.home()
        out = folder / f"octophage-scan-{scan_id}.html"
        out.write_text(render_html(data, offline=True), encoding="utf-8")
        return {"path": str(out)}

    def _start(self, body: dict) -> dict:
        root = body.get("root")
        if not isinstance(root, str) or not root.strip():
            raise ApiError(400, "Dossier à analyser manquant.")
        root = normalize_root(root.strip())
        if not os.path.isdir(root):
            raise ApiError(400, f"« {root} » n'est pas un dossier accessible.")
        with self.server.lock:
            job = self.server.job
            if job and job.state == "running":
                raise ApiError(409, "Un scan est déjà en cours.")
            options = ScanOptions(root=root, include_volumes=bool(body.get("includeVolumes")))
            self.server.job = ScanJob(self.server.db_path, options)
            self.server.job.start()
        return {"ok": True}

    def _highlights(self) -> list[dict]:
        """Dossiers mis en avant (le premier est le dossier courant), avec le scan
        le plus récent qui les contient pour pouvoir les rouvrir."""
        out = []
        with self.server.store() as st:
            notes = {n["path"] for n in st.list_notes()}
            for i, h in enumerate(st.list_highlights()):
                found = st.locate_dir(h["path"])
                out.append({
                    "path": h["path"], "createdAt": h["created_at"], "current": i == 0,
                    "scanId": found[0].id if found else None, "dirId": found[1].id if found else None,
                    "size": found[1].size if found else None, "hasNote": h["path"] in notes,
                })
        return out

    def _highlight(self, body: dict) -> dict:
        """Met en avant un dossier d'un scan (identifié par son chemin dans ce scan)."""
        scan_id = _int(body.get("scanId"))
        path = _str(body.get("path"))
        with self.server.store() as st:
            scan = st.get_scan(scan_id)
            if scan is None:
                raise ApiError(404, "Scan introuvable.")
            row = st.find_path(scan_id, scan.root, path)
            if row is None:
                raise ApiError(404, "Dossier inconnu de ce scan.")
            canonical = st.dir_path(scan_id, row.id)
            st.add_highlight(canonical, scan_id)
        return {"ok": True, "path": canonical}

    def _db_arg(self) -> Optional[Path]:
        return None if self.server.db_path == default_db_path() else self.server.db_path

    def _mcp_info(self) -> dict:
        return {
            "snippet": mcp_server.config_snippet(self._db_arg()),
            "configPath": str(mcp_server.claude_config_path()),
            "installed": mcp_server.is_installed(),
        }

    def _checked_path(self, body: dict, for_trash: bool = False) -> str:
        """Vérifie qu'un chemin d'action appartient bien à un scan enregistré.

        On n'agit que sur des chemins connus de la base (gros fichiers mémorisés ou
        dossiers parcourus) : l'interface ne peut pas viser un chemin arbitraire.
        """
        scan_id = _int(body.get("scanId"))
        path = body.get("path")
        if not isinstance(path, str) or not os.path.isabs(path):
            raise ApiError(400, "Chemin invalide.")
        with self.server.store() as st:
            scan = st.get_scan(scan_id)
            if scan is None:
                raise ApiError(404, "Scan introuvable.")
            if not st.path_in_scan(scan_id, scan.root, path):
                raise ApiError(403, "Chemin inconnu de ce scan.")
        if not os.path.lexists(path):
            raise ApiError(410, "Ce chemin n'existe plus.")
        if for_trash:
            protected = {normalize_root(scan.root), os.path.abspath(os.sep), str(Path.home())}
            if normalize_root(path) in protected:
                raise ApiError(403, "Ce dossier ne peut pas être mis à la corbeille.")
        return path


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ApiError(400, "Identifiant invalide.")


def _str(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ApiError(400, "Chemin invalide.")
    return value


def make_server(db_path: Path, port: int = 0) -> AppServer:
    return AppServer(db_path, port)


__all__ = ["AppServer", "make_server", "ScanJob", "reveal", "move_to_trash"]
