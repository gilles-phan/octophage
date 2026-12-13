"""Serveur MCP d'OctoPhage : Claude (Desktop, Code…) lit la base des analyses.

Protocole : MCP sur stdio (JSON-RPC 2.0, un message JSON par ligne), implémenté
avec la bibliothèque standard. Claude Desktop lance ce serveur lui-même ; on le
déclare dans son fichier de configuration (``octophage mcp --config`` affiche le
bloc à ajouter, l'application peut l'ajouter elle-même).

Fonctionnement voulu : dans l'application, on « met en avant » un dossier ; dans
Claude, on demande « explique-moi le dossier courant ». Claude appelle
``dossier_courant``, rédige son compte rendu et l'enregistre avec
``enregistrer_compte_rendu`` : l'application l'affiche à côté du dossier.

Rien n'est envoyé ailleurs que vers Claude, et seulement à sa demande : chemins,
noms, tailles, dates et types de fichiers. Le contenu des fichiers n'est jamais lu.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any, BinaryIO, Callable, Optional

from . import __version__
from .describe import describe_dir, describe_scans, fmt_date, fmt_size
from .scanner import normalize_root
from .store import Store, default_db_path

SERVER_NAME = "octophage"
# Du plus récent au plus ancien : on répond avec la version demandée si on la connaît.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
NOTE_AUTHOR = "Claude (MCP)"
MAX_NOTE_CHARS = 20_000

INSTRUCTIONS = """\
OctoPhage analyse l'occupation des disques de l'utilisateur. Ces outils lisent sa base \
d'analyses : chemins, tailles, sous-dossiers, types et plus gros fichiers, et la liste des \
entrées d'un dossier sur le disque. Jamais le contenu des fichiers.

Quand l'utilisateur parle du « dossier courant », du dossier « mis en avant » ou \
« sélectionné dans OctoPhage », appelle dossier_courant. Pour regarder un sous-dossier, un \
parent ou comparer, appelle decrire_dossier avec son chemin complet.

Compte rendu en français, concis, avec ces parties :
1. **Ce que c'est** : le logiciel ou l'usage qui a créé ce dossier, d'après le chemin, les \
noms et les types de fichiers.
2. **Ce qu'il contient** : l'essentiel du volume, en chiffres.
3. **Peut-on le supprimer ou le réduire ?** Distingue ce qui se régénère (caches, médias \
optimisés ou proxys, rendus, fichiers temporaires, copies) de ce qui est unique (originaux, \
documents, photos, projets). Donne la méthode propre, depuis le logiciel concerné quand il \
en a une, plutôt que la Corbeille. Signale ce qu'il faut vérifier avant.
4. **Gain possible** : ce que l'opération libérerait.
Dis-le quand tu déduis d'après les noms sans en être sûr. Les chiffres datent de l'analyse \
indiquée.

Ensuite, enregistre ce compte rendu avec enregistrer_compte_rendu (même chemin) : OctoPhage \
l'affiche à côté du dossier. Markdown simple : paragraphes, **gras**, listes à tirets, titres ###.
"""

_NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}
_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}

TOOLS: list[dict] = [
    {
        "name": "dossier_courant",
        "title": "Dossier courant d'OctoPhage",
        "description": (
            "Décrit le dossier que l'utilisateur a mis en avant en dernier dans OctoPhage : "
            "chemin, tailles, sous-dossiers, types de fichiers, plus gros fichiers, contenu actuel "
            "sur le disque et compte rendu déjà enregistré. À appeler quand l'utilisateur parle du "
            "« dossier courant » ou du dossier « mis en avant »."
        ),
        "inputSchema": _NO_ARGS,
        "annotations": _READ_ONLY,
    },
    {
        "name": "dossiers_mis_en_avant",
        "title": "Dossiers mis en avant",
        "description": "Liste les dossiers mis en avant dans OctoPhage, du plus récent au plus ancien.",
        "inputSchema": {
            "type": "object",
            "properties": {"limite": {"type": "integer", "minimum": 1, "maximum": 100,
                                      "description": "Nombre maximal de dossiers (défaut : 20)."}},
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "decrire_dossier",
        "title": "Décrire un dossier",
        "description": (
            "Décrit n'importe quel dossier analysé par OctoPhage, d'après l'analyse la plus récente "
            "qui le contient : pour descendre dans un sous-dossier, remonter ou comparer."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"chemin": {"type": "string", "description": "Chemin complet du dossier."}},
            "required": ["chemin"],
            "additionalProperties": False,
        },
        "annotations": _READ_ONLY,
    },
    {
        "name": "lister_analyses",
        "title": "Analyses enregistrées",
        "description": "Liste les analyses enregistrées dans OctoPhage (racine, date, taille, statut).",
        "inputSchema": _NO_ARGS,
        "annotations": _READ_ONLY,
    },
    {
        "name": "enregistrer_compte_rendu",
        "title": "Enregistrer un compte rendu",
        "description": (
            "Enregistre (ou remplace) le compte rendu d'un dossier dans OctoPhage, qui l'affiche à "
            "côté du dossier. Markdown simple : paragraphes, **gras**, listes à tirets, titres ###."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "chemin": {"type": "string", "description": "Chemin complet du dossier."},
                "texte": {"type": "string", "description": "Le compte rendu."},
            },
            "required": ["chemin", "texte"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True,
                        "openWorldHint": False},
    },
]

PROMPTS: list[dict] = [
    {
        "name": "expliquer_dossier_courant",
        "title": "Expliquer le dossier courant d'OctoPhage",
        "description": "Compte rendu du dossier mis en avant : ce que c'est, si on peut le supprimer, le gain.",
        "arguments": [],
    },
]

_PROMPT_TEXT = (
    "Explique-moi le dossier que j'ai mis en avant dans OctoPhage : à quoi il correspond, ce "
    "qu'il contient, s'il peut être supprimé ou réduit sans risque (et comment), et ce que ça "
    "libérerait. Fais un compte rendu concis, puis enregistre-le dans OctoPhage."
)


class ToolError(Exception):
    """Erreur renvoyée à Claude dans le résultat de l'outil (isError)."""


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


class McpServer:
    """Traite les messages JSON-RPC. Une connexion SQLite par appel : on voit
    immédiatement ce que l'application vient d'écrire."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.tools: dict[str, Callable[[dict], str]] = {
            "dossier_courant": self._current,
            "dossiers_mis_en_avant": self._highlights,
            "decrire_dossier": self._describe,
            "lister_analyses": self._scans,
            "enregistrer_compte_rendu": self._save_note,
        }

    # -- JSON-RPC -------------------------------------------------------------------------

    def handle(self, message: Any) -> Optional[Any]:
        """Réponse à un message (ou à un lot), None pour une notification."""
        if isinstance(message, list):
            replies = [r for r in (self.handle(m) for m in message) if r is not None]
            return replies or None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, -32600, "Requête JSON-RPC invalide.")
        method = message.get("method")
        msg_id = message.get("id")
        if not isinstance(method, str):
            return None if msg_id is None else _error(msg_id, -32600, "Méthode manquante.")
        is_notification = "id" not in message
        try:
            result = self._dispatch(method, message.get("params") or {})
        except RpcError as e:
            return None if is_notification else _error(msg_id, e.code, str(e))
        except Exception as e:  # ne jamais tuer le serveur
            traceback.print_exc(file=sys.stderr)
            return None if is_notification else _error(msg_id, -32603, f"{e.__class__.__name__}: {e}")
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _dispatch(self, method: str, params: dict) -> Any:
        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}, "prompts": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": "OctoPhage", "version": __version__},
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method.startswith("notifications/"):
            return None
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            return self._call_tool(params)
        if method == "prompts/list":
            return {"prompts": PROMPTS}
        if method == "prompts/get":
            if params.get("name") != "expliquer_dossier_courant":
                raise RpcError(-32602, f"Prompt inconnu : {params.get('name')}")
            return {
                "description": PROMPTS[0]["description"],
                "messages": [{"role": "user", "content": {"type": "text", "text": _PROMPT_TEXT}}],
            }
        raise RpcError(-32601, f"Méthode non prise en charge : {method}")

    def _call_tool(self, params: dict) -> dict:
        name = params.get("name")
        fn = self.tools.get(name) if isinstance(name, str) else None
        if fn is None:
            raise RpcError(-32602, f"Outil inconnu : {name}")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise RpcError(-32602, "Arguments invalides.")
        try:
            text = fn(args)
        except ToolError as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}
        return {"content": [{"type": "text", "text": text}], "isError": False}

    # -- Outils -----------------------------------------------------------------------------

    def _store(self) -> Store:
        if not self.db_path.exists():
            raise ToolError(f"Aucune base OctoPhage à {self.db_path} : lancez d'abord une analyse "
                            "dans l'application.")
        return Store(self.db_path)

    def _current(self, args: dict) -> str:
        with self._store() as st:
            h = st.current_highlight()
            if h is None:
                raise ToolError(
                    "Aucun dossier n'est mis en avant. Dans OctoPhage, ouvrez une analyse, "
                    "sélectionnez un dossier puis cliquez sur « Mettre en avant ».")
            found = st.locate_dir(h["path"])
            if found is None:
                raise ToolError(f"Le dossier mis en avant ({h['path']}) ne figure plus dans aucune "
                                "analyse enregistrée : relancez une analyse qui le contient.")
            scan, row = found
            return describe_dir(st, scan, row, highlighted_at=h["created_at"])

    def _highlights(self, args: dict) -> str:
        limit = args.get("limite", 20)
        if not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ToolError("« limite » doit être un entier entre 1 et 100.")
        with self._store() as st:
            items = st.list_highlights(limit)
            if not items:
                return "Aucun dossier mis en avant pour l'instant."
            out = []
            for i, h in enumerate(items):
                found = st.locate_dir(h["path"])
                size = fmt_size(found[1].size) if found else "absent des analyses"
                note = " · compte rendu enregistré" if st.get_note(h["path"]) else ""
                tag = " (dossier courant)" if i == 0 else ""
                out.append(f"- {h['path']}{tag} — {size} · mis en avant le {fmt_date(h['created_at'])}{note}")
            return "\n".join(out) + "\n"

    def _describe(self, args: dict) -> str:
        path = _path_arg(args)
        with self._store() as st:
            found = st.locate_dir(path)
            if found is None:
                raise ToolError(f"« {path} » ne figure dans aucune analyse enregistrée (dossier "
                                "inconnu, ou chemin de fichier). Vérifiez le chemin complet.")
            scan, row = found
            highlighted = {h["path"]: h["created_at"] for h in st.list_highlights()}
            return describe_dir(st, scan, row, highlighted_at=highlighted.get(path))

    def _scans(self, args: dict) -> str:
        with self._store() as st:
            return describe_scans(st)

    def _save_note(self, args: dict) -> str:
        path = _path_arg(args)
        text = args.get("texte")
        if not isinstance(text, str) or not text.strip():
            raise ToolError("Le compte rendu (« texte ») est vide.")
        if len(text) > MAX_NOTE_CHARS:
            raise ToolError(f"Compte rendu trop long ({len(text)} caractères, {MAX_NOTE_CHARS} au plus).")
        with self._store() as st:
            found = st.locate_dir(path)
            if found is None:
                raise ToolError(f"« {path} » ne figure dans aucune analyse enregistrée : "
                                "compte rendu non enregistré.")
            scan, row = found
            canonical = st.dir_path(scan.id, row.id)
            st.set_note(canonical, text.strip(), author=NOTE_AUTHOR, scan_id=scan.id, size=row.size)
        return (f"Compte rendu enregistré pour {canonical}. Il s'affiche dans OctoPhage quand ce "
                "dossier est sélectionné.")

    # -- Boucle stdio --------------------------------------------------------------------------

    def serve(self, stdin: BinaryIO, stdout: BinaryIO) -> None:
        for raw in stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                reply: Any = _error(None, -32700, "JSON invalide.")
            else:
                reply = self.handle(message)
            if reply is not None:
                stdout.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
                stdout.flush()


def _path_arg(args: dict) -> str:
    path = args.get("chemin")
    if not isinstance(path, str) or not path.strip():
        raise ToolError("Indiquez le chemin complet du dossier (« chemin »).")
    path = path.strip()
    if not os.path.isabs(os.path.expanduser(path)):
        raise ToolError(f"« {path} » n'est pas un chemin complet.")
    return normalize_root(path)


def _error(msg_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


# -- Configuration de Claude Desktop ------------------------------------------------------------

def claude_config_path() -> Path:
    """Fichier de configuration de Claude Desktop."""
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", home / "AppData" / "Roaming")) / "Claude" / "claude_desktop_config.json"
    return Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")) / "Claude" / "claude_desktop_config.json"


def server_entry(db_path: Optional[Path] = None) -> dict:
    """Bloc « octophage » de mcpServers : lance ce serveur avec l'interpréteur courant."""
    extra = ["--db", str(db_path)] if db_path and Path(db_path) != default_db_path() else []
    if getattr(sys, "frozen", False):  # application empaquetée (PyInstaller)
        return {"command": sys.executable, "args": ["mcp", *extra]}
    package_parent = str(Path(__file__).resolve().parent.parent)
    return {
        "command": sys.executable,
        "args": ["-m", "octophage", "mcp", *extra],
        "env": {"PYTHONPATH": package_parent},
    }


def config_snippet(db_path: Optional[Path] = None) -> str:
    return json.dumps({"mcpServers": {SERVER_NAME: server_entry(db_path)}}, ensure_ascii=False, indent=2)


def install_in_claude(db_path: Optional[Path] = None, config_path: Optional[Path] = None) -> Path:
    """Ajoute (ou met à jour) le serveur dans la configuration de Claude Desktop.

    Le fichier existant est conservé tel quel à côté (.bak) ; un fichier illisible
    n'est jamais écrasé.
    """
    path = Path(config_path) if config_path else claude_config_path()
    data: dict = {}
    if path.exists():
        raw = path.read_text(encoding="utf-8")
        try:
            data = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as e:
            raise ValueError(f"{path} n'est pas du JSON valide ({e}) : corrigez-le ou ajoutez le bloc à la main.")
        if not isinstance(data, dict):
            raise ValueError(f"{path} : objet JSON attendu.")
        path.with_name(path.name + ".bak").write_text(raw, encoding="utf-8")
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    servers[SERVER_NAME] = server_entry(db_path)
    data["mcpServers"] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def is_installed(config_path: Optional[Path] = None) -> bool:
    path = Path(config_path) if config_path else claude_config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and isinstance(data.get("mcpServers"), dict) \
        and SERVER_NAME in data["mcpServers"]


def run(db_path: Optional[Path] = None) -> int:
    server = McpServer(Path(db_path) if db_path else default_db_path())
    print(f"OctoPhage MCP {__version__} : base {server.db_path}", file=sys.stderr, flush=True)
    try:
        server.serve(sys.stdin.buffer, sys.stdout.buffer)
    except KeyboardInterrupt:
        pass
    return 0
