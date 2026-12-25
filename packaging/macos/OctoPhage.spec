# Recette PyInstaller d'OctoPhage.app (lancée par build_app.sh).
#
# Version, nom et textes d'autorisation sont donnés ici, et non ajoutés après coup :
# PyInstaller signe l'app en dernier, et toute retouche d'Info.plist ensuite
# invaliderait la signature (macOS peut alors ignorer l'Accès complet au disque).

import re
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parents[1]
VERSION = re.search(r'__version__ = "([^"]+)"',
                    (ROOT / "octophage" / "__init__.py").read_text(encoding="utf-8")).group(1)
WHY = "OctoPhage mesure la taille des fichiers de ce dossier ; leur contenu n'est jamais lu."

a = Analysis(
    [str(ROOT / "packaging" / "launcher.py")],
    pathex=[str(ROOT)],
    datas=[
        (str(ROOT / "octophage" / "web"), "octophage/web"),
        (str(ROOT / "octophage" / "templates"), "octophage/templates"),
    ],
)
exe = EXE(PYZ(a.pure), a.scripts, exclude_binaries=True, name="OctoPhage", console=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="OctoPhage", upx=False)
app = BUNDLE(
    coll,
    name="OctoPhage.app",
    icon=str(ROOT / "packaging" / "macos" / "OctoPhage.icns"),
    bundle_identifier="com.octophage.app",
    version=VERSION,
    info_plist={
        "CFBundleDisplayName": "OctoPhage",
        "CFBundleVersion": VERSION,
        "LSApplicationCategoryType": "public.app-category.utilities",
        "NSDesktopFolderUsageDescription": WHY,
        "NSDocumentsFolderUsageDescription": WHY,
        "NSDownloadsFolderUsageDescription": WHY,
        "NSRemovableVolumesUsageDescription": WHY,
        "NSNetworkVolumesUsageDescription": WHY,
    },
)
