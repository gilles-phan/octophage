#!/bin/bash
# Construit OctoPhage.app (macOS) avec PyInstaller, dans dist/.
#
#   ./packaging/macos/build_app.sh
#
# Prérequis : Python 3.9+ (python.org ou Homebrew). Le script crée un
# environnement virtuel dans build/venv-app et y installe pywebview et PyInstaller.
# L'app n'est pas signée : au premier lancement, clic droit › Ouvrir
# (ou Réglages Système › Confidentialité et sécurité › Ouvrir quand même).
set -euo pipefail

cd "$(dirname "$0")/../.."
ROOT="$(pwd)"
PY="${PYTHON:-python3}"
VENV="$ROOT/build/venv-app"

if [ ! -x "$VENV/bin/python" ]; then
  "$PY" -m venv "$VENV"
fi
"$VENV/bin/python" -m pip install --upgrade pip >/dev/null
"$VENV/bin/python" -m pip install "pywebview>=5" "pyinstaller>=6" >/dev/null

VERSION="$("$VENV/bin/python" -c 'import sys; sys.path.insert(0, "."); import octophage; print(octophage.__version__)')"

"$VENV/bin/pyinstaller" --noconfirm --clean --windowed \
  --name OctoPhage \
  --icon "$ROOT/packaging/macos/OctoPhage.icns" \
  --osx-bundle-identifier com.octophage.app \
  --paths "$ROOT" \
  --add-data "$ROOT/octophage/web:octophage/web" \
  --add-data "$ROOT/octophage/templates:octophage/templates" \
  --workpath build/pyinstaller --distpath dist --specpath build \
  "$ROOT/packaging/launcher.py"

# Version et nom affichés par le Finder.
PLIST="dist/OctoPhage.app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VERSION" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :CFBundleDisplayName string OctoPhage" "$PLIST" 2>/dev/null || true

echo
echo "Application construite : dist/OctoPhage.app"
echo "Pour l'installer : glissez-la dans /Applications, puis accordez-lui l'Accès complet au disque"
echo "(Réglages Système › Confidentialité et sécurité › Accès complet au disque)."
