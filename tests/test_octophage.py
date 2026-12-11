"""Tests d'octophage (unittest, bibliothèque standard uniquement).

Lancement : python3 -m unittest discover -s tests
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from octophage import scanner as scanner_mod  # noqa: E402
from octophage.categories import NO_EXT, family_of, normalize_ext  # noqa: E402
from octophage.cli import format_size, main, render_bar, render_progress  # noqa: E402
from octophage.estimate import estimate_from_history, estimate_from_volume  # noqa: E402
from octophage.mounts import (REASON_IMAGE, REASON_SNAPSHOT, REASON_VIRTUAL, Mount,  # noqa: E402
                              mount_excludes, parse_macos_mount, parse_proc_mounts)
from octophage.report import ReportOptions, build_report_data, render_html  # noqa: E402
from octophage.scanner import ScanOptions, ScanProgress, Scanner, default_excludes  # noqa: E402
from octophage.store import Store  # noqa: E402


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))


def _disk(path: Path) -> int:
    st = os.lstat(path)
    return getattr(st, "st_blocks", 0) * 512 if hasattr(st, "st_blocks") else st.st_size


class CategoriesTest(unittest.TestCase):
    def test_normalize_ext(self):
        cases = {
            "photo.JPG": ".jpg",
            "archive.tar.gz": ".gz",
            ".bashrc": NO_EXT,
            "Makefile": NO_EXT,
            "libssl.so.3": ".so",
            "access.log.1": ".log",
            "Capture 2024.12.01": NO_EXT,
            "Rapport v2.version finale": NO_EXT,
            "IMG_0001.CR3": ".cr3",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(normalize_ext(name), expected)

    def test_families(self):
        self.assertEqual(family_of(".mov"), "vidéo")
        self.assertEqual(family_of(".heic"), "photo")
        self.assertEqual(family_of(".nef"), "raw")
        self.assertEqual(family_of(".flac"), "audio")
        self.assertEqual(family_of(".py"), "code")
        self.assertEqual(family_of(".xyz123"), "autres")
        self.assertEqual(family_of(NO_EXT), "(sans extension)")


class ExcludesTest(unittest.TestCase):
    def test_macos_root(self):
        ex = default_excludes("/", platform_name="darwin")
        self.assertIn("/System/Volumes/Data", ex)
        self.assertIn("/Volumes", ex)
        self.assertIn("/private/var/vm", ex)
        self.assertIn("/dev", ex)

    def test_macos_include_volumes(self):
        self.assertNotIn("/Volumes", default_excludes("/", include_volumes=True, platform_name="darwin"))

    def test_macos_data_only_from_root(self):
        # Hors de /, pas de doublon APFS : le volume de données n'est pas exclu.
        self.assertNotIn("/System/Volumes/Data", default_excludes("/System", platform_name="darwin"))
        # Partir explicitement d'un chemin exclu doit fonctionner.
        self.assertEqual(default_excludes("/Volumes", platform_name="darwin"), [])

    def test_only_under_root(self):
        self.assertEqual(default_excludes("/Users/moi", platform_name="darwin"), [])


MACOS_MOUNT = """\
/dev/disk3s1s1 on / (apfs, sealed, local, read-only, journaled)
devfs on /dev (devfs, local, nobrowse)
/dev/disk3s6 on /System/Volumes/VM (apfs, local, noexec, journaled, noatime, nobrowse)
/dev/disk3s2 on /System/Volumes/Preboot (apfs, local, journaled, nobrowse)
/dev/disk3s4 on /System/Volumes/Update (apfs, local, journaled, nobrowse)
/dev/disk1s2 on /System/Volumes/xarts (apfs, local, noexec, journaled, noatime, nobrowse)
/dev/disk1s1 on /System/Volumes/iSCPreboot (apfs, local, journaled, nobrowse)
/dev/disk1s3 on /System/Volumes/Hardware (apfs, local, journaled, nobrowse)
/dev/disk3s5 on /System/Volumes/Data (apfs, local, journaled, nobrowse, protect, root data)
map auto_home on /System/Volumes/Data/home (autofs, automounted, nobrowse)
/dev/disk3s1 on /System/Volumes/Update/mnt1 (apfs, sealed, local, journaled, nobrowse)
/dev/disk4s1 on /System/Volumes/Preboot/Cryptexes/OS (apfs, local, read-only, journaled, nobrowse)
/dev/disk5s1 on /Library/Developer/CoreSimulator/Volumes/iOS_21C62 (apfs, local, nodev, nosuid, read-only, journaled, noowners, noatime, nobrowse)
/dev/disk7s1 on /System/Volumes/Data/Library/Developer/CoreSimulator/Volumes/watchOS_21S364 (apfs, local, read-only, journaled, nobrowse)
/dev/disk9s1 on /Volumes/Clé USB (perso) (msdos, local, nodev, nosuid, noowners, noatime)
"""


class MountsTest(unittest.TestCase):
    def setUp(self):
        self.mounts = parse_macos_mount(MACOS_MOUNT)

    def test_parse_macos(self):
        self.assertEqual(len(self.mounts), 15)
        usb = self.mounts[-1]
        self.assertEqual((usb.device, usb.path, usb.fstype), ("/dev/disk9s1", "/Volumes/Clé USB (perso)", "msdos"))

    def test_macos_root(self):
        base = set(default_excludes("/", platform_name="darwin"))
        ex = mount_excludes("/", self.mounts, already_excluded=base, platform_name="darwin")
        self.assertEqual(ex, {
            "/home": REASON_VIRTUAL,                        # autofs (via /System/Volumes/Data/home)
            "/System/Volumes/xarts": REASON_IMAGE,          # autre conteneur (disk1)
            "/System/Volumes/iSCPreboot": REASON_IMAGE,
            "/System/Volumes/Hardware": REASON_IMAGE,
            "/System/Volumes/Update/mnt1": REASON_SNAPSHOT,  # volume système déjà parcouru
            "/System/Volumes/Preboot/Cryptexes/OS": REASON_IMAGE,
            "/Library/Developer/CoreSimulator/Volumes/iOS_21C62": REASON_IMAGE,
            # Déclaré sous /System/Volumes/Data, atteint par le scan via le firmlink /Library
            "/Library/Developer/CoreSimulator/Volumes/watchOS_21S364": REASON_IMAGE,
        })
        # Preboot et Update sont de vrais volumes du conteneur : parcourus.
        self.assertNotIn("/System/Volumes/Preboot", ex)
        self.assertNotIn("/System/Volumes/Update", ex)

    def test_macos_include_volumes(self):
        base = set(default_excludes("/", include_volumes=True, platform_name="darwin"))
        ex = mount_excludes("/", self.mounts, include_volumes=True, already_excluded=base,
                            platform_name="darwin")
        self.assertNotIn("/Volumes/Clé USB (perso)", ex)

    def test_macos_without_default_excludes(self):
        ex = mount_excludes("/", self.mounts, platform_name="darwin")
        self.assertEqual(ex["/System/Volumes/Data"], REASON_SNAPSHOT)  # déjà vu via les firmlinks
        self.assertEqual(ex["/dev"], REASON_VIRTUAL)
        self.assertEqual(ex["/Volumes/Clé USB (perso)"], REASON_IMAGE)

    def test_linux(self):
        mounts = parse_proc_mounts(
            "/dev/sda1 / ext4 rw 0 0\n"
            "proc /proc proc rw 0 0\n"
            "/dev/loop3 /snap/core/123 squashfs ro 0 0\n"
            "/dev/sda1 /srv/bind\\040dir ext4 rw 0 0\n"
            "/dev/sdb1 /data ext4 rw 0 0\n")
        ex = mount_excludes("/", mounts, platform_name="linux")
        self.assertEqual(ex, {"/proc": REASON_VIRTUAL, "/snap/core/123": REASON_IMAGE,
                              "/srv/bind dir": REASON_SNAPSHOT})


class ScanTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / "root"
        _write(self.root / "a.MOV", 300_000)
        _write(self.root / "notes.txt", 5_000)
        _write(self.root / "photos" / "x.jpg", 120_000)
        _write(self.root / "photos" / "y.JPEG", 80_000)
        _write(self.root / "photos" / "raw" / "z.cr3", 250_000)
        _write(self.root / "code" / "main.py", 4_000)
        _write(self.root / "code" / "Makefile", 1_000)
        _write(self.root / "code" / "deep" / "deeper" / "lib.so.1", 50_000)
        _write(self.root / "skipme" / "big.bin", 400_000)
        (self.root / "empty").mkdir()
        # Lien physique : ne doit être compté qu'une fois.
        os.link(self.root / "a.MOV", self.root / "photos" / "hardlink.mov")
        # Liens symboliques : jamais suivis, jamais comptés.
        os.symlink(self.root / "photos", self.root / "link_to_photos")
        os.symlink(self.root / "a.MOV", self.root / "link_to_file.mov")
        # Fichier creux : 10 Mo apparents, quasiment rien sur disque.
        with open(self.root / "sparse.img", "wb") as f:
            f.seek(10_000_000)
            f.write(b"x")
        self.db = self.base / "test.db"

    def tearDown(self):
        self.tmp.cleanup()

    def run_scan(self, **kw) -> tuple[Store, object]:
        store = Store(self.db)
        opts = ScanOptions(root=str(self.root), extra_excludes=[str(self.root / "skipme")], **kw)
        result = Scanner(store, opts).run()
        self.addCleanup(store.close)
        return store, result


class ScannerTest(ScanTestBase):
    def expected_files(self) -> list[Path]:
        files = [p for p in self.root.rglob("*") if p.is_file() and not p.is_symlink()
                 and "skipme" not in p.parts and p.name != "hardlink.mov"]
        return files

    def test_totals(self):
        store, res = self.run_scan()
        files = self.expected_files()
        self.assertEqual(res.status, "complete")
        self.assertEqual(res.files, len(files))
        self.assertEqual(res.size, sum(_disk(p) for p in files))
        self.assertEqual(res.apparent, sum(p.stat().st_size for p in files))
        self.assertEqual(res.hardlinks_skipped, 1)
        self.assertEqual(res.errors, 0)
        self.assertIn([str(self.root / "skipme"), "exclusion demandée"], res.excluded_hit)
        # Le fichier creux : st_blocks*512 bien inférieur à sa taille apparente.
        self.assertLess(res.size, res.apparent)

    def test_preorder_intervals_and_sums(self):
        store, res = self.run_scan()
        rows = store.conn.execute(
            "SELECT id, hi, parent_id, size, own_size, file_count, own_files FROM dirs WHERE scan_id=?",
            (res.scan_id,)).fetchall()
        by_id = {r["id"]: r for r in rows}
        self.assertEqual(len(rows), res.dirs)
        self.assertEqual(sorted(by_id), list(range(len(rows))))  # identifiants contigus
        for r in rows:
            kids = [k for k in rows if k["parent_id"] == r["id"]]
            # Taille = fichiers propres + sous-dossiers
            self.assertEqual(r["size"], r["own_size"] + sum(k["size"] for k in kids))
            self.assertEqual(r["file_count"], r["own_files"] + sum(k["file_count"] for k in kids))
            # Chaque enfant est inclus dans l'intervalle du parent
            for k in kids:
                self.assertTrue(r["id"] < k["id"] <= k["hi"] <= r["hi"])
        root = store.root_dir(res.scan_id)
        self.assertEqual(root.size, res.size)
        # La répartition par extension d'un sous-arbre retombe sur sa taille.
        for r in rows:
            ext_total = sum(s for _, s, _ in store.ext_breakdown(res.scan_id, r["id"], r["hi"]))
            self.assertEqual(ext_total, r["size"])

    def test_extensions(self):
        store, res = self.run_scan()
        root = store.root_dir(res.scan_id)
        exts = {e: (s, c) for e, s, c in store.ext_breakdown(res.scan_id, root.id, root.hi)}
        self.assertEqual(exts[".jpg"][1], 1)   # x.jpg
        self.assertEqual(exts[".jpeg"][1], 1)  # y.JPEG -> minuscules
        self.assertEqual(exts[".so"][1], 1)    # lib.so.1
        self.assertEqual(exts[NO_EXT][1], 1)   # Makefile
        self.assertNotIn(".bin", exts)         # exclu

    def test_top_files(self):
        store, res = self.run_scan(keep_files=3)
        top = store.top_files(res.scan_id, limit=10)
        self.assertEqual(len(top), 3)
        sizes = [r["size"] for r in top]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertTrue(top[0]["path"].endswith(("a.MOV", "hardlink.mov")))

    def test_mount_point_skipped(self):
        store = Store(self.db)
        self.addCleanup(store.close)
        photos = str(self.root / "photos")
        fake = [Mount("/dev/disk3s1", "/", "apfs"), Mount("/dev/disk5s1", photos, "apfs")]
        with mock.patch.object(scanner_mod.sys, "platform", "darwin"):
            sc = Scanner(store, ScanOptions(root=str(self.root)), mount_points=fake)
        res = sc.run()
        self.assertIn([photos, REASON_IMAGE], res.excluded_hit)
        names = {r[0] for r in store.conn.execute("SELECT name FROM dirs WHERE scan_id=?", (res.scan_id,))}
        self.assertNotIn("photos", names)

    def test_symlinks_not_followed(self):
        store, res = self.run_scan()
        names = {r[0] for r in store.conn.execute("SELECT name FROM dirs WHERE scan_id=?", (res.scan_id,))}
        self.assertNotIn("link_to_photos", names)

    def test_permission_error_is_collected(self):
        real_scandir = os.scandir
        denied = str(self.root / "photos")

        def fake_scandir(path):
            if str(path) == denied:
                raise PermissionError(13, "Permission denied", path)
            return real_scandir(path)

        with mock.patch.object(scanner_mod.os, "scandir", side_effect=fake_scandir):
            store, res = self.run_scan()
        self.assertEqual(res.status, "complete")
        self.assertEqual(res.errors, 1)
        errors = store.errors(res.scan_id)
        self.assertEqual(errors[0][0], denied)
        self.assertIn("PermissionError", errors[0][1])
        flagged = store.conn.execute(
            "SELECT error FROM dirs WHERE scan_id=? AND name='photos'", (res.scan_id,)).fetchone()
        self.assertEqual(flagged[0], 1)

    def test_cancel_keeps_consistent_partial_results(self):
        store = Store(self.db)
        self.addCleanup(store.close)
        cancel = threading.Event()
        seen = []

        def progress(p):
            seen.append(p)
            if p.dirs >= 2:
                cancel.set()

        res = Scanner(store, ScanOptions(root=str(self.root)), progress=progress,
                      cancel_event=cancel, progress_interval=0).run()
        self.assertEqual(res.status, "interrupted")
        root = store.root_dir(res.scan_id)
        self.assertEqual(root.size, res.size)
        self.assertEqual(store.get_scan(res.scan_id).status, "interrupted")


class ReportTest(ScanTestBase):
    def test_report_data_consistency(self):
        store, res = self.run_scan()
        data = build_report_data(store, res.scan_id, ReportOptions(min_fraction=0))
        nodes = data["nodes"]
        root = nodes[0]
        self.assertEqual(root["s"], res.size)
        self.assertEqual(sum(e[1] for e in root["ext"]), res.size)
        self.assertEqual(sum(f[1] for f in root["fam"]), res.size)
        children: dict[int, list] = {}
        for n in nodes:
            children.setdefault(n["p"], []).append(n)
        for n in nodes:
            kids = children.get(n["i"], [])
            if n["k"] == "d" and kids:
                # Dossiers retenus + feuilles synthétiques = taille du dossier
                self.assertEqual(sum(k["s"] for k in kids), n["s"], n["path"])
            self.assertEqual(sum(e[1] for e in n["ext"]), n["s"], n["path"])

    def test_pruning_creates_rest_leaf(self):
        store, res = self.run_scan()
        data = build_report_data(store, res.scan_id, ReportOptions(max_nodes=2, min_fraction=0))
        kinds = [n["k"] for n in data["nodes"]]
        self.assertEqual(kinds.count("d"), 2)
        self.assertIn("rest", kinds)
        root_kids = [n for n in data["nodes"] if n["p"] == 0]
        self.assertEqual(sum(k["s"] for k in root_kids), data["nodes"][0]["s"])

    def test_html_embeds_valid_json(self):
        store, res = self.run_scan()
        # Un nom de fichier piégé ne doit pas casser la page.
        _write(self.root / "</script><b>x.txt", 10)
        store2, res2 = self.run_scan()
        html_text = render_html(build_report_data(store2, res2.scan_id))
        m = re.search(r'<script id="octo-data" type="application/json">(.*?)</script>', html_text, re.S)
        self.assertIsNotNone(m)
        data = json.loads(m.group(1))
        self.assertEqual(data["scan"]["id"], res2.scan_id)
        self.assertIn("echarts", html_text)


class EstimateTest(ScanTestBase):
    def test_no_history(self):
        store = Store(self.db)
        self.addCleanup(store.close)
        self.assertIsNone(estimate_from_history(store, str(self.root)))
        # Un sous-dossier quelconque n'est pas la racine d'un volume.
        self.assertIsNone(estimate_from_volume(str(self.root)))

    def test_same_root(self):
        store, res = self.run_scan()
        est = estimate_from_history(store, str(self.root))
        self.assertEqual((est.size, est.files, est.source), (res.size, res.files, "scan"))

    def test_subfolder_of_previous_scan(self):
        store, res = self.run_scan()
        est = estimate_from_history(store, str(self.root / "photos"))
        photos = [p for p in (self.root / "photos").rglob("*")
                  if p.is_file() and p.name != "hardlink.mov"]
        self.assertEqual(est.files, len(photos))
        self.assertEqual(est.size, sum(_disk(p) for p in photos))
        self.assertIn(str(self.root), est.label)
        # Un chemin exclu lors du scan précédent n'y figure pas : pas d'estimation.
        self.assertIsNone(estimate_from_history(store, str(self.root / "skipme")))

    def test_volume_root(self):
        est = estimate_from_volume(os.path.abspath(os.sep))
        self.assertIsNotNone(est)
        self.assertGreater(est.size, 0)
        self.assertIsNone(est.files)

    def test_progress_fraction_and_bar(self):
        p = ScanProgress(files=50, dirs=1, size=300, errors=0, current="/x", elapsed=10,
                         expected_size=1000, expected_files=100)
        self.assertAlmostEqual(p.fraction, 0.4)        # moyenne octets (30 %) / fichiers (50 %)
        self.assertAlmostEqual(p.eta, 15.0)
        over = ScanProgress(files=500, dirs=1, size=5000, errors=0, current="", elapsed=1,
                            expected_size=1000, expected_files=100)
        self.assertEqual(over.fraction, 0.99)          # estimation dépassée : plafonnée
        done = ScanProgress(files=1, dirs=1, size=1, errors=0, current="", elapsed=1, done=True,
                            expected_size=1000)
        self.assertEqual(done.fraction, 1.0)
        unknown = ScanProgress(files=1, dirs=1, size=1, errors=0, current="", elapsed=1)
        self.assertIsNone(unknown.fraction)
        self.assertEqual(render_bar(0.5, width=4), "▕██  ▏")
        self.assertEqual(render_bar(1.0, width=4), "▕████▏")
        line = render_progress(p, 120)
        self.assertIn("40 %", line)
        self.assertIn("reste", line)
        self.assertLessEqual(len(render_progress(p, 40)), 39)


class CliTest(ScanTestBase):
    def test_scan_then_report_without_rescan(self):
        out1 = self.base / "r1.html"
        out2 = self.base / "r2.html"
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(main(["scan", str(self.root), "--db", str(self.db), "-o", str(out1), "-q"]), 0)
            self.assertEqual(main(["report", "--db", str(self.db), "-o", str(out2), "--iec"]), 0)
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(main(["list", "--db", str(self.db)]), 0)
        self.assertTrue(out1.exists() and out2.exists())
        self.assertIn(str(self.root), buf.getvalue())

    def test_format_size(self):
        self.assertEqual(format_size(0), "0 o")
        self.assertEqual(format_size(1_500_000_000), "1,50 Go")
        self.assertEqual(format_size(2**30, iec=True), "1,00 Gio")
        self.assertEqual(format_size(123_400_000), "123 Mo")


if __name__ == "__main__":
    unittest.main()
