"""Tests du serveur MCP (protocole, outils) et de la configuration de Claude Desktop."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from octophage import mcp_server  # noqa: E402
from octophage.mcp_server import McpServer  # noqa: E402
from octophage.scanner import ScanOptions, Scanner  # noqa: E402
from octophage.store import Store  # noqa: E402


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))


class McpTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.tree = base / "Disque"
        self.hq = self.tree / "Lib.fcpbundle" / "Event" / "Transcoded Media" / "High Quality Media"
        _write(self.hq / "C0001.mov", 200_000)
        _write(self.hq / "C0002.mov", 100_000)
        _write(self.tree / "Lib.fcpbundle" / "Event" / "Original Media" / "C0001.MP4", 50_000)
        _write(self.tree / "Documents" / "notes.txt", 2_000)
        self.db = base / "octo.db"
        self.scan_id = self.run_scan()
        self.srv = McpServer(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def run_scan(self) -> int:
        with Store(self.db) as st:
            return Scanner(st, ScanOptions(root=str(self.tree))).run().scan_id

    def rpc(self, method, params=None, msg_id=1):
        msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            msg["params"] = params
        return self.srv.handle(msg)

    def call(self, name, **args):
        res = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        return res["isError"], res["content"][0]["text"]

    # -- protocole --------------------------------------------------------------------
    def test_initialize_and_lists(self):
        init = self.rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "0"}})["result"]
        self.assertEqual(init["protocolVersion"], "2025-03-26")
        self.assertIn("tools", init["capabilities"])
        self.assertIn("dossier_courant", init["instructions"])
        # Version inconnue : on propose la plus récente.
        init = self.rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]
        self.assertEqual(init["protocolVersion"], mcp_server.PROTOCOL_VERSIONS[0])
        self.assertIsNone(self.srv.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self.rpc("ping")["result"], {})
        names = {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(names, {"dossier_courant", "dossiers_mis_en_avant", "decrire_dossier",
                                 "lister_analyses", "enregistrer_compte_rendu"})
        prompt = self.rpc("prompts/get", {"name": "expliquer_dossier_courant"})["result"]
        self.assertIn("mis en avant", prompt["messages"][0]["content"]["text"])

    def test_protocol_errors(self):
        self.assertEqual(self.rpc("nope")["error"]["code"], -32601)
        self.assertEqual(self.rpc("tools/call", {"name": "nope"})["error"]["code"], -32602)
        self.assertEqual(self.srv.handle({"id": 1, "method": "ping"})["error"]["code"], -32600)
        batch = self.srv.handle([{"jsonrpc": "2.0", "id": 1, "method": "ping"},
                                 {"jsonrpc": "2.0", "method": "notifications/initialized"}])
        self.assertEqual(batch, [{"jsonrpc": "2.0", "id": 1, "result": {}}])

    # -- outils ---------------------------------------------------------------------------
    def test_current_folder_flow(self):
        err, text = self.call("dossier_courant")
        self.assertTrue(err)
        self.assertIn("Mettre en avant", text)

        with Store(self.db) as st:
            st.add_highlight(str(self.hq), self.scan_id)
        err, text = self.call("dossier_courant")
        self.assertFalse(err, text)
        self.assertIn(f"# Dossier : {self.hq}", text)
        self.assertIn("Transcoded Media", text)            # parents
        self.assertIn("C0001.mov", text)                    # plus gros fichiers / contenu
        self.assertIn("| .mov | vidéo |", text)
        self.assertIn("Contenu actuel sur le disque", text)

        # Compte rendu : chemin avec séparateur final accepté, chemin inconnu refusé.
        err, text = self.call("enregistrer_compte_rendu", chemin=str(self.hq) + "/", texte="**Médias optimisés**")
        self.assertFalse(err, text)
        err, _ = self.call("enregistrer_compte_rendu", chemin=str(self.tree / "zzz"), texte="x")
        self.assertTrue(err)
        err, _ = self.call("enregistrer_compte_rendu", chemin="relatif", texte="x")
        self.assertTrue(err)
        err, _ = self.call("enregistrer_compte_rendu", chemin=str(self.hq), texte="  ")
        self.assertTrue(err)
        with Store(self.db) as st:
            note = st.get_note(str(self.hq))
        self.assertEqual(note["text"], "**Médias optimisés**")
        self.assertEqual(note["author"], mcp_server.NOTE_AUTHOR)
        self.assertGreater(note["size"], 290_000)
        # Le compte rendu revient dans la description suivante.
        self.assertIn("Compte rendu déjà enregistré", self.call("dossier_courant")[1])
        self.assertIn("compte rendu enregistré", self.call("dossiers_mis_en_avant")[1])

    def test_describe_and_rescan(self):
        err, text = self.call("decrire_dossier", chemin=str(self.tree))
        self.assertFalse(err, text)
        self.assertIn("Lib.fcpbundle/", text)
        self.assertIn("Documents/", text)
        err, _ = self.call("decrire_dossier", chemin=str(self.tree / "Documents" / "notes.txt"))
        self.assertTrue(err)  # un fichier n'est pas un dossier analysé
        self.assertIn(str(self.tree), self.call("lister_analyses")[1])

        # Mise en avant indexée par chemin : après un nouveau scan et la suppression de
        # l'ancien, le dossier courant est lu dans le nouveau scan.
        with Store(self.db) as st:
            st.add_highlight(str(self.hq), self.scan_id)
        _write(self.hq / "C0003.mov", 400_000)
        new_id = self.run_scan()
        with Store(self.db) as st:
            st.delete_scan(self.scan_id)
        text = self.call("dossier_courant")[1]
        self.assertIn(f"scan n°{new_id}", text)
        self.assertIn("C0003.mov", text)

    def test_missing_db(self):
        srv = McpServer(Path(self.tmp.name) / "absent.db")
        res = srv.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": "dossier_courant", "arguments": {}}})["result"]
        self.assertTrue(res["isError"])
        self.assertFalse((Path(self.tmp.name) / "absent.db").exists())  # pas de base créée

    def test_stdio_subprocess(self):
        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "decrire_dossier", "arguments": {"chemin": str(self.hq)}}},
        ]
        stdin = "\n".join(json.dumps(m, ensure_ascii=False) for m in msgs) + "\nnot json\n"
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        proc = subprocess.run([sys.executable, "-m", "octophage", "mcp", "--db", str(self.db)],
                              input=stdin.encode("utf-8"), capture_output=True, env=env, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = [json.loads(l) for l in proc.stdout.decode("utf-8").splitlines()]
        self.assertEqual([r.get("id") for r in replies], [1, 2, None])
        self.assertIn("High Quality Media", replies[1]["result"]["content"][0]["text"])
        self.assertEqual(replies[2]["error"]["code"], -32700)


class ClaudeConfigTest(unittest.TestCase):
    def test_install_merges_and_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "claude_desktop_config.json"
            cfg.write_text(json.dumps({"mcpServers": {"autre": {"command": "x"}}, "theme": "dark"}), encoding="utf-8")
            mcp_server.install_in_claude(config_path=cfg)
            data = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(data["theme"], "dark")
            self.assertEqual(set(data["mcpServers"]), {"autre", "octophage"})
            entry = data["mcpServers"]["octophage"]
            self.assertEqual(entry["command"], sys.executable)
            self.assertEqual(entry["args"][-3:], ["-m", "octophage", "mcp"][-3:])
            self.assertTrue((Path(tmp) / "claude_desktop_config.json.bak").exists())
            self.assertTrue(mcp_server.is_installed(cfg))
            # Base non standard : transmise au serveur.
            mcp_server.install_in_claude(db_path=Path(tmp) / "x.db", config_path=cfg)
            args = json.loads(cfg.read_text(encoding="utf-8"))["mcpServers"]["octophage"]["args"]
            self.assertEqual(args[-2:], ["--db", str(Path(tmp) / "x.db")])

    def test_install_refuses_invalid_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "claude_desktop_config.json"
            cfg.write_text("{oops", encoding="utf-8")
            with self.assertRaises(ValueError):
                mcp_server.install_in_claude(config_path=cfg)
            self.assertEqual(cfg.read_text(encoding="utf-8"), "{oops")


if __name__ == "__main__":
    unittest.main()
