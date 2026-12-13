"""Tests du serveur local de l'application (API JSON, jeton, garde-fous)."""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from octophage import server as server_mod  # noqa: E402
from octophage.server import make_server  # noqa: E402


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.tree = base / "tree"
        for rel, size in [("a/big.bin", 300_000), ("a/b/clip.mov", 120_000), ("c/notes.txt", 5_000)]:
            p = self.tree / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(os.urandom(size))
        self.server = make_server(base / "app.db")
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    # -- utilitaires -------------------------------------------------------------------
    def request(self, method, path, body=None, token=True, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Host": host or f"127.0.0.1:{self.port}"}
        if token:
            headers["X-Octophage-Token"] = self.server.token
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        ctype = res.getheader("Content-Type", "")
        return res.status, (json.loads(raw) if ctype.startswith("application/json") else raw)

    def api(self, method, path, body=None, expect=200):
        status, data = self.request(method, "/api/" + path, body)
        self.assertEqual(status, expect, data)
        return data

    def scan(self, root):
        self.api("POST", "scan", {"root": str(root)})
        for _ in range(200):
            st = self.api("GET", "scan/status")
            if st["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual(st["state"], "done", st)
        return st["result"]["scanId"]

    # -- tests -------------------------------------------------------------------------
    def test_page_requires_token(self):
        status, _ = self.request("GET", "/", token=False)
        self.assertEqual(status, 403)
        status, body = self.request("GET", f"/?t={self.server.token}", token=False)
        self.assertEqual(status, 200)
        self.assertIn(self.server.token.encode(), body)
        self.assertNotIn(b"__TOKEN__", body)

    def test_api_requires_token_and_local_host(self):
        status, _ = self.request("GET", "/api/info", token=False)
        self.assertEqual(status, 403)
        # Protection contre le « DNS rebinding » : un autre nom d'hôte est refusé.
        status, _ = self.request("GET", "/api/info", host=f"evil.example:{self.port}")
        self.assertEqual(status, 403)
        info = self.api("GET", "info")
        self.assertIn("version", info)

    def test_static_files(self):
        status, body = self.request("GET", "/static/app.js", token=False)
        self.assertEqual(status, 200)
        self.assertIn(b"OctoReport", body)
        for bad in ("/static/../server.py", "/static/%2e%2e/server.py", "/static/../../pyproject.toml"):
            status, _ = self.request("GET", bad, token=False)
            self.assertEqual(status, 404, bad)

    def test_scan_view_and_delete(self):
        scan_id = self.scan(self.tree)
        scans = self.api("GET", "scans")
        self.assertEqual([s["id"] for s in scans], [scan_id])
        self.assertEqual(scans[0]["files"], 3)

        view = self.api("GET", f"scans/{scan_id}/view")
        self.assertEqual(view["scan"]["root"], str(self.tree))
        self.assertEqual(view["ancestors"], [])
        child = next(n for n in view["nodes"] if n["n"] == "a")
        sub = self.api("GET", f"scans/{scan_id}/view?dir={child['lo']}")
        self.assertEqual(sub["nodes"][0]["path"], str(self.tree / "a"))
        self.assertEqual([a[2] for a in sub["ancestors"]], [str(self.tree)])
        self.assertEqual({Path(f[0]).name for f in sub["files"]}, {"big.bin", "clip.mov"})

        self.api("GET", "scans/999/view", expect=404)
        self.api("DELETE", f"scans/{scan_id}")
        self.assertEqual(self.api("GET", "scans"), [])

    def test_start_scan_rejects_bad_root(self):
        self.api("POST", "scan", {"root": str(self.tree / "nope")}, expect=400)
        self.api("POST", "scan", {}, expect=400)

    def test_trash_guards(self):
        scan_id = self.scan(self.tree)
        with mock.patch.object(server_mod, "move_to_trash") as trash:
            # Chemin inconnu du scan : refusé, même s'il existe.
            self.api("POST", "trash", {"scanId": scan_id, "path": str(Path(self.tmp.name) / "app.db")}, expect=403)
            # Racine du scan : protégée.
            self.api("POST", "trash", {"scanId": scan_id, "path": str(self.tree)}, expect=403)
            # Chemin relatif : invalide.
            self.api("POST", "trash", {"scanId": scan_id, "path": "a/big.bin"}, expect=400)
            trash.assert_not_called()
            # Fichier mémorisé et dossier parcouru : acceptés.
            self.api("POST", "trash", {"scanId": scan_id, "path": str(self.tree / "a" / "big.bin")})
            self.api("POST", "trash", {"scanId": scan_id, "path": str(self.tree / "c")})
            self.assertEqual([c.args[0] for c in trash.call_args_list],
                             [str(self.tree / "a" / "big.bin"), str(self.tree / "c")])
        # Chemin disparu depuis le scan.
        (self.tree / "c" / "notes.txt").unlink()
        self.api("POST", "trash", {"scanId": scan_id, "path": str(self.tree / "c" / "notes.txt")}, expect=410)

    def test_export_writes_offline_report(self):
        scan_id = self.scan(self.tree)
        with mock.patch.object(Path, "home", return_value=Path(self.tmp.name)):
            out = self.api("POST", f"scans/{scan_id}/export")["path"]
        html = Path(out).read_text(encoding="utf-8")
        self.assertIn("OctoReport.mount", html)
        self.assertNotIn("cdn.jsdelivr.net", html)  # ECharts embarqué

    def test_highlights_and_notes(self):
        scan_id = self.scan(self.tree)
        a = str(self.tree / "a")
        self.assertEqual(self.api("GET", "highlights"), [])
        # Dossier inconnu du scan, fichier, scan inexistant : refusés.
        self.api("POST", "highlights", {"scanId": scan_id, "path": str(self.tree / "zzz")}, expect=404)
        self.api("POST", "highlights", {"scanId": scan_id, "path": str(self.tree / "a" / "big.bin")}, expect=404)
        self.api("POST", "highlights", {"scanId": 999, "path": a}, expect=404)
        self.api("POST", "highlights", {"scanId": scan_id}, expect=400)

        self.api("POST", "highlights", {"scanId": scan_id, "path": a})
        self.api("POST", "highlights", {"scanId": scan_id, "path": str(self.tree / "c")})
        hl = self.api("GET", "highlights")
        self.assertEqual([h["path"] for h in hl], [str(self.tree / "c"), a])  # le dernier = courant
        self.assertEqual([h["current"] for h in hl], [True, False])
        self.assertEqual(hl[1]["scanId"], scan_id)
        self.assertGreater(hl[1]["size"], 300_000)
        # Le remettre en avant en refait le dossier courant.
        self.api("POST", "highlights", {"scanId": scan_id, "path": a})
        self.assertEqual(self.api("GET", "highlights")[0]["path"], a)

        with self.server.store() as st:
            st.set_note(a, "Compte rendu", author="Claude (MCP)", scan_id=scan_id, size=1)
        notes = self.api("GET", "notes")
        self.assertEqual([(n["path"], n["text"]) for n in notes], [(a, "Compte rendu")])
        self.assertTrue(self.api("GET", "highlights")[0]["hasNote"])
        self.api("DELETE", "notes", {"path": a})
        self.assertEqual(self.api("GET", "notes"), [])

        self.api("DELETE", "highlights", {"path": a})
        self.assertEqual([h["path"] for h in self.api("GET", "highlights")], [str(self.tree / "c")])
        # Supprimer le scan ne supprime pas la mise en avant (indexée par chemin).
        self.api("DELETE", f"scans/{scan_id}")
        self.assertIsNone(self.api("GET", "highlights")[0]["scanId"])

    def test_mcp_config_install(self):
        cfg = Path(self.tmp.name) / "Claude" / "claude_desktop_config.json"
        with mock.patch.object(server_mod.mcp_server, "claude_config_path", return_value=cfg):
            info = self.api("GET", "mcp")
            self.assertFalse(info["installed"])
            self.assertIn('"octophage"', info["snippet"])
            self.api("POST", "mcp/install")
            self.assertTrue(self.api("GET", "mcp")["installed"])
            # Un fichier illisible n'est jamais écrasé.
            cfg.write_text("{ pas du json", encoding="utf-8")
            self.api("POST", "mcp/install", expect=409)
            self.assertEqual(cfg.read_text(encoding="utf-8"), "{ pas du json")


if __name__ == "__main__":
    unittest.main()
