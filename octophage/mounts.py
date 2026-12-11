"""Points de montage à ne pas parcourir pour éviter le double comptage.

Un point de montage sous la racine du scan peut contenir des données déjà
comptées ailleurs :
- une **image disque montée** (runtimes des simulateurs Xcode dans
  /Library/Developer/CoreSimulator/Volumes, Cryptexes de macOS…) : le fichier
  image (.dmg, .cryptex…) est déjà compté, son contenu le serait une seconde fois ;
- un **instantané** ou un second montage d'un volume déjà parcouru
  (/System/Volumes/Update/mnt1 sur macOS, montages « bind » sous Linux) ;
- un système de fichiers **virtuel** (devfs, autofs, proc, sysfs…).

Sur macOS, on ne garde que les volumes du même conteneur APFS que la racine
(« disk3s1 », « disk3s4 »… pour le conteneur « disk3 »), chacun une seule fois.
C'est ce que mesure « Macintosh HD » dans les Réglages.

La table des montages est lue avec la commande ``mount`` (macOS) ou
``/proc/self/mounts`` (Linux) ; en cas d'échec, on s'en passe.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional

_VIRTUAL_FS = {
    # macOS
    "devfs", "autofs", "nullfs", "fdesc",
    # Linux
    "proc", "sysfs", "devtmpfs", "devpts", "cgroup", "cgroup2", "securityfs", "pstore",
    "debugfs", "tracefs", "mqueue", "hugetlbfs", "fusectl", "configfs", "binfmt_misc",
    "bpf", "nsfs", "efivarfs", "rpc_pipefs", "selinuxfs",
}
_IMAGE_FS_LINUX = {"squashfs", "iso9660", "udf"}  # snaps, images ISO montées

DATA_VOLUME = "/System/Volumes/Data"

REASON_IMAGE = "image disque montée ou autre disque"
REASON_SNAPSHOT = "volume déjà compté (instantané ou second montage)"
REASON_VIRTUAL = "système de fichiers virtuel"


@dataclass
class Mount:
    device: str
    path: str
    fstype: str


# -- Lecture de la table des montages --------------------------------------------

_MACOS_LINE = re.compile(r"^(?P<dev>.+?) on (?P<path>.+) \((?P<fstype>[^,()]+)(?:,[^()]*)?\)$")


def parse_macos_mount(text: str) -> list[Mount]:
    """Analyse la sortie de ``mount`` : « /dev/disk3s1s1 on / (apfs, sealed, …) »."""
    mounts = []
    for line in text.splitlines():
        m = _MACOS_LINE.match(line.strip())
        if m:
            mounts.append(Mount(m["dev"], m["path"], m["fstype"].strip()))
    return mounts


def _unescape_proc(s: str) -> str:
    # /proc/mounts encode espaces, tabulations… en octal (« \\040 »).
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def parse_proc_mounts(text: str) -> list[Mount]:
    mounts = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            mounts.append(Mount(_unescape_proc(parts[0]), _unescape_proc(parts[1]), parts[2]))
    return mounts


def read_mounts(platform_name: Optional[str] = None) -> list[Mount]:
    plat = platform_name or sys.platform
    try:
        if plat == "darwin":
            out = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=10)
            return parse_macos_mount(out.stdout)
        if plat.startswith("linux"):
            with open("/proc/self/mounts", encoding="utf-8", errors="replace") as f:
                return parse_proc_mounts(f.read())
    except (OSError, subprocess.SubprocessError):
        pass
    return []  # Windows : pas encore géré (V2)


# -- Décision ----------------------------------------------------------------------

_APFS_DEV = re.compile(r"/dev/(disk\d+)(s\d+)?")


def _apfs_ids(device: str) -> tuple[Optional[str], str]:
    """(conteneur, volume) d'un périphérique macOS.

    « /dev/disk3s1s1 » (instantané scellé du volume système) -> (« disk3 », « disk3s1 ») ;
    « com.apple.os.update-…@/dev/disk3s1 » -> idem.
    """
    m = _APFS_DEV.search(device)
    if not m:
        return None, device
    return m.group(1), m.group(1) + (m.group(2) or "")


def _under(path: str, root: str) -> bool:
    """``path`` est-il strictement sous ``root`` ?"""
    if path == root:
        return False
    prefix = root if root.endswith(("/", "\\")) else root + os.sep
    return path.startswith(prefix)


def _covered(path: str, excluded: set[str]) -> bool:
    return path in excluded or any(_under(path, e) for e in excluded)


def mount_excludes(root: str, mounts: list[Mount], include_volumes: bool = False,
                   already_excluded: Optional[set[str]] = None,
                   platform_name: Optional[str] = None) -> dict[str, str]:
    """Points de montage sous ``root`` à exclure, avec la raison : {chemin: raison}."""
    plat = platform_name or sys.platform
    excluded = set(already_excluded or ())
    out: dict[str, str] = {}
    if not mounts:
        return out

    def aliases(m: Mount) -> list[str]:
        # Sur macOS, un montage déclaré sous /System/Volumes/Data/… est atteint
        # par le scan via son firmlink (/Library/…, /Users/…).
        paths = [m.path]
        if plat == "darwin" and _under(m.path, DATA_VOLUME):
            paths.append(m.path[len(DATA_VOLUME):])  # « /System/Volumes/Data/X » -> « /X »
        return paths

    # Montage contenant la racine : le plus long préfixe.
    root_mount = None
    for m in mounts:
        for p in aliases(m):
            if (p == root or _under(root, p)) and (
                    root_mount is None or len(p) > len(root_mount[1])):
                root_mount = (m, p)
    if root_mount is None:
        return out
    rm = root_mount[0]

    if plat == "darwin":
        root_container, root_volume = _apfs_ids(rm.device)
        counted = {root_volume}
        if root == os.sep:
            # Partir de / parcourt le volume de données via les firmlinks.
            for m in mounts:
                if m.path == DATA_VOLUME:
                    counted.add(_apfs_ids(m.device)[1])
    else:
        root_container = None
        counted = {rm.device} if rm.device.startswith("/dev/") else set()

    candidates = sorted(((p, m) for m in mounts for p in aliases(m) if _under(p, root)),
                        key=lambda pm: pm[0].count(os.sep))
    for path, m in candidates:
        if _covered(path, excluded):
            continue
        reason = None
        if m.fstype in _VIRTUAL_FS:
            reason = REASON_VIRTUAL
        elif plat == "darwin":
            container, volume = _apfs_ids(m.device)
            external_ok = include_volumes and _under(path, "/Volumes")
            if container != root_container and not external_ok:
                reason = REASON_IMAGE
            elif volume in counted:
                reason = REASON_SNAPSHOT
            else:
                counted.add(volume)
        elif plat.startswith("linux"):
            if m.fstype in _IMAGE_FS_LINUX:
                reason = REASON_IMAGE
            elif m.device.startswith("/dev/") and m.device in counted:
                reason = REASON_SNAPSHOT
            elif m.device.startswith("/dev/"):
                counted.add(m.device)
        if reason:
            out[path] = reason
            excluded.add(path)
    return out
