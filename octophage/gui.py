"""Lanceur de l'application OctoPhage.

Démarre le serveur local (server.py) puis ouvre l'interface :
- dans une fenêtre native si pywebview est installé (``pip install pywebview``) :
  WebKit sur macOS, WebView2 sous Windows ;
- sinon dans le navigateur par défaut.

    octophage app                 # ou : python3 -m octophage app
    octophage app --browser       # forcer le navigateur
"""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from pathlib import Path
from typing import Optional

from .server import make_server
from .store import default_db_path


class JsApi:
    """Fonctions exposées au JavaScript de la fenêtre native (window.pywebview.api)."""

    def __init__(self) -> None:
        self.window = None

    def pick_folder(self) -> Optional[str]:
        """Sélecteur de dossier natif ; None si l'utilisateur annule."""
        import webview  # type: ignore
        kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
        if kind is None:  # pywebview < 5
            kind = webview.FOLDER_DIALOG
        result = self.window.create_file_dialog(kind)
        if not result:
            return None
        return result[0] if isinstance(result, (list, tuple)) else str(result)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="octophage app", description="Lance l'application OctoPhage.")
    parser.add_argument("--db", help=f"base SQLite (défaut : {default_db_path()})")
    parser.add_argument("--browser", action="store_true", help="ouvrir dans le navigateur plutôt qu'en fenêtre")
    parser.add_argument("--port", type=int, default=0, help="port local (défaut : choisi automatiquement)")
    parser.add_argument("--no-open", action="store_true", help="ne rien ouvrir, afficher l'adresse (tests)")
    args = parser.parse_args(argv)

    server = make_server(Path(args.db).expanduser() if args.db else default_db_path(), args.port)
    thread = threading.Thread(target=server.serve_forever, name="octophage-http", daemon=True)
    thread.start()

    webview = None
    if not args.browser and not args.no_open:
        try:
            import webview  # type: ignore
        except ImportError:
            print("pywebview n'est pas installé : ouverture dans le navigateur.\n"
                  "Pour une fenêtre native : python3 -m pip install pywebview", file=sys.stderr)

    try:
        if webview is not None:
            api = JsApi()
            api.window = webview.create_window(
                "OctoPhage", server.url, js_api=api,
                width=1440, height=920, min_size=(1000, 700), background_color="#f6f6f4")
            webview.start()  # bloque jusqu'à la fermeture de la fenêtre (thread principal requis sur macOS)
        else:
            print(f"OctoPhage : {server.url}", flush=True)
            if not args.no_open:
                webbrowser.open(server.url)
            print("Ctrl+C pour quitter.")
            thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        if server.job:
            server.job.cancel_event.set()
            server.job.thread.join(timeout=10)  # laisse le scan enregistrer ses résultats partiels
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
