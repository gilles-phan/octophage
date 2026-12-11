"""Normalisation des extensions et regroupement par familles de fichiers."""

from __future__ import annotations

import re

# Clé utilisée pour les fichiers sans extension (stockée telle quelle en base).
NO_EXT = ""
NO_EXT_LABEL = "(sans extension)"
OTHER_FAMILY = "autres"

# Une extension « raisonnable » : courte, sans espace ni ponctuation exotique.
# Au-delà, il s'agit presque toujours d'un nom contenant un point
# (« Rapport v2.final version », « com.apple.foo… ») : on le classe « sans extension ».
_EXT_RE = re.compile(r"^\.[a-z0-9_+\-]{1,15}$")

# Familles de fichiers. L'ordre compte : il sert d'ordre d'affichage.
FAMILIES: dict[str, tuple[str, ...]] = {
    "vidéo": (
        "mp4", "m4v", "mov", "avi", "mkv", "wmv", "flv", "webm", "mpg", "mpeg",
        "m2ts", "mts", "ts", "3gp", "vob", "ogv", "prores", "mxf", "braw", "r3d",
    ),
    "photo": (
        "jpg", "jpeg", "png", "gif", "heic", "heif", "webp", "tif", "tiff", "bmp",
        "avif", "jxl", "ico", "icns", "svg", "psd", "psb", "xcf", "exr", "hdr",
    ),
    "raw": (
        "cr2", "cr3", "crw", "nef", "nrw", "arw", "srf", "sr2", "raf", "orf",
        "rw2", "pef", "dng", "x3f", "3fr", "fff", "iiq", "mrw", "erf", "kdc",
        "dcr", "mos", "srw", "rwl",
    ),
    "audio": (
        "mp3", "m4a", "aac", "wav", "aif", "aiff", "flac", "alac", "ogg", "oga",
        "opus", "wma", "caf", "mid", "midi", "amr", "ape", "dsf", "logicx", "band",
    ),
    "code": (
        "py", "pyc", "pyi", "js", "mjs", "cjs", "ts", "tsx", "jsx", "java", "class",
        "kt", "swift", "m", "mm", "h", "hpp", "c", "cc", "cpp", "cs", "go", "rs",
        "rb", "php", "pl", "lua", "sh", "zsh", "bash", "ps1", "bat", "sql", "r",
        "scala", "dart", "vue", "svelte", "css", "scss", "sass", "less", "html",
        "htm", "xml", "json", "yaml", "yml", "toml", "ini", "cfg", "conf", "map",
        "ipynb", "gradle", "cmake", "mk", "o", "a", "swiftmodule", "pch", "d",
    ),
    "documents": (
        "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "odp",
        "pages", "numbers", "key", "rtf", "txt", "md", "csv", "tsv", "epub",
        "mobi", "tex", "log",
    ),
    "archives": (
        "zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "tbz", "xz", "txz", "zst",
        "lz", "lz4", "lzma", "cab", "jar", "war", "xip", "sit", "sitx", "cpio",
        "rpm", "deb", "whl", "nupkg",
    ),
    "images disque": (
        "dmg", "iso", "img", "sparseimage", "sparsebundle", "vmdk", "vdi", "vhd",
        "vhdx", "qcow2", "hdd", "toast", "pkg", "mpkg", "msi", "appx", "msix",
    ),
    "applications": (
        "app", "exe", "dll", "so", "dylib", "framework", "bundle", "plugin",
        "kext", "sys", "bin", "car", "nib", "storyboardc", "appex", "metallib",
        "node", "wasm",
    ),
    "polices": ("ttf", "otf", "ttc", "woff", "woff2", "dfont", "fon", "pfb"),
    "bases de données": (
        "db", "sqlite", "sqlite3", "sqlite-wal", "sqlite-shm", "db-wal", "db-shm",
        "realm", "mdb", "accdb", "ldb", "frm", "ibd", "dat", "store", "storedata",
    ),
    "3d / design": (
        "blend", "fbx", "obj", "stl", "glb", "gltf", "usd", "usdz", "3ds", "max",
        "c4d", "ma", "mb", "skp", "dwg", "dxf", "ai", "eps", "indd", "sketch",
        "fig", "xd", "afdesign", "afphoto", "prproj", "aep", "fcpbundle",
    ),
    "caches / temporaires": ("cache", "tmp", "temp", "bak", "old", "swp", "part", "crdownload"),
}

# Index inverse extension (avec le point) -> famille.
# Une extension présente dans plusieurs familles garde la première rencontrée.
_EXT_TO_FAMILY: dict[str, str] = {}
for _family, _exts in FAMILIES.items():
    for _e in _exts:
        _EXT_TO_FAMILY.setdefault("." + _e, _family)

FAMILY_ORDER: tuple[str, ...] = tuple(FAMILIES) + (OTHER_FAMILY, NO_EXT_LABEL)


def normalize_ext(name: str) -> str:
    """Renvoie l'extension en minuscules avec son point (« .jpg »), ou NO_EXT.

    Les fichiers cachés sans autre point (« .bashrc ») sont « sans extension »,
    comme le fait os.path.splitext.
    """
    # Les suffixes purement numériques sont des numéros de version ou de rotation :
    # « libssl.so.3 » -> « .so », « access.log.1 » -> « .log ».
    for _ in range(6):
        dot = name.rfind(".")
        if dot <= 0:  # pas de point, ou nom commençant par un point uniquement
            return NO_EXT
        ext = name[dot:].lower()
        if ext[1:].isdigit():
            name = name[:dot]
            continue
        return ext if _EXT_RE.match(ext) else NO_EXT
    return NO_EXT


def family_of(ext: str) -> str:
    """Famille d'une extension normalisée (« .jpg » -> « photo »)."""
    if ext == NO_EXT:
        return NO_EXT_LABEL
    return _EXT_TO_FAMILY.get(ext, OTHER_FAMILY)


def ext_label(ext: str) -> str:
    """Libellé affichable d'une extension."""
    return NO_EXT_LABEL if ext == NO_EXT else ext
