#!/bin/bash
# Construit OctoPhage.app (macOS) avec PyInstaller, et l'installe si on le demande.
#
#   ./packaging/macos/build_app.sh             construit dist/OctoPhage.app
#   ./packaging/macos/build_app.sh --install   construit, puis installe dans Applications
#                                              (ou remplace la version déjà installée)
#
# Prérequis : Python 3.9+ (python.org, Homebrew ou outils Xcode). Le script crée un
# environnement virtuel dans build/venv-app et y installe pywebview et PyInstaller.
#
# Variables facultatives :
#   PYTHON=python3.12          interpréteur à utiliser
#   INSTALL_DIR=~/Applications dossier d'installation (défaut : /Applications)
#   CODESIGN_IDENTITY="…"      certificat du trousseau avec lequel signer l'app ; l'Accès
#                              complet au disque survit alors aux mises à jour
set -euo pipefail

fail() { echo "Erreur : $*" >&2; exit 1; }

INSTALL=0
case "${1:-}" in
  "") ;;
  --install) INSTALL=1 ;;
  *) fail "option inconnue « $1 » (seule option : --install)." ;;
esac

[ "$(uname -s)" = Darwin ] || fail "OctoPhage.app se construit sur un Mac."

cd "$(dirname "$0")/../.."
ROOT="$(pwd)"
PY="${PYTHON:-python3}"
VENV="$ROOT/build/venv-app"
APP="$ROOT/dist/OctoPhage.app"
BUNDLE_ID="com.octophage.app"
IDENTITY="${CODESIGN_IDENTITY:-}"
DEST_DIR="${INSTALL_DIR:-/Applications}"
DEST="$DEST_DIR/OctoPhage.app"

# Vérifié avant la construction, pour ne pas échouer au bout de plusieurs minutes.
if [ "$INSTALL" = 1 ]; then
  mkdir -p "$DEST_DIR"
  [ -w "$DEST_DIR" ] || fail "pas le droit d'écrire dans $DEST_DIR. Essayez : INSTALL_DIR=~/Applications $0 --install"
fi
check_not_running() {
  # Ligne de commande exacte : ne vise pas le serveur MCP lancé par Claude Desktop (« … mcp »).
  if pgrep -fx "$DEST/Contents/MacOS/OctoPhage" >/dev/null; then
    fail "OctoPhage est ouvert : quittez-le, puis relancez cette commande."
  fi
}
[ "$INSTALL" = 0 ] || check_not_running

"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))' \
  || fail "Python 3.9 ou plus récent est nécessaire (« $PY » ne convient pas)."

echo "1/3  Préparation des outils (quelques minutes la première fois)…"
# Recréé s'il manque ou si le Python d'origine a disparu (mise à jour de Homebrew).
if ! "$VENV/bin/python" -c '' 2>/dev/null; then
  "$PY" -m venv --clear "$VENV"
fi
"$VENV/bin/python" -m pip install --quiet --upgrade pip
"$VENV/bin/python" -m pip install --quiet "pywebview>=5" "pyinstaller>=6"

echo "2/3  Construction de l'application…"
"$VENV/bin/python" -m PyInstaller --noconfirm --clean --log-level WARN \
  --workpath build/pyinstaller --distpath dist packaging/macos/OctoPhage.spec
rm -rf dist/OctoPhage  # étape intermédiaire de PyInstaller, déjà copiée dans l'app

if [ -n "$IDENTITY" ]; then
  codesign --force --deep --sign "$IDENTITY" "$APP"
fi

echo "3/3  Vérification…"
codesign --verify --deep --strict "$APP" || fail "la signature de l'app est invalide."
"$APP/Contents/MacOS/OctoPhage" mcp --config >/dev/null 2>&1 \
  || fail "l'app construite ne démarre pas. Détail : \"$APP/Contents/MacOS/OctoPhage\" mcp --config"

if [ "$INSTALL" = 0 ]; then
  echo
  echo "Application construite : dist/OctoPhage.app"
  echo "Pour l'installer : glissez-la dans Applications, ou relancez avec --install."
  exit 0
fi

# Déplacée plutôt que copiée : deux OctoPhage.app feraient doublon dans Spotlight.
check_not_running
UPDATE=0
NEW="$DEST_DIR/.OctoPhage.new.app"
OLD="$DEST_DIR/.OctoPhage.old.app"
rm -rf "$NEW" "$OLD"
mv "$APP" "$NEW"
if [ -e "$DEST" ]; then
  UPDATE=1
  if ! mv "$DEST" "$OLD"; then
    mv "$NEW" "$APP"
    fail "macOS refuse de remplacer $DEST (l'ancienne version est intacte).
Autorisez votre terminal dans Réglages Système › Confidentialité et sécurité › Gestion des apps, ou
glissez vous-même dist/OctoPhage.app dans Applications."
  fi
fi
mv "$NEW" "$DEST"
rm -rf "$OLD"

echo
echo "OctoPhage est installé : $DEST"
if [ "$UPDATE" = 1 ] && [ -n "$IDENTITY" ]; then
  exit 0
fi
if [ "$UPDATE" = 1 ]; then
  # Sans certificat, l'autorisation est liée à la version exacte de l'app : l'ancienne
  # resterait cochée dans les Réglages sans avoir d'effet. On la retire.
  tccutil reset SystemPolicyAllFiles "$BUNDLE_ID" >/dev/null 2>&1 || true
  echo "L'app a changé : redonnez-lui l'Accès complet au disque (si elle est encore dans la"
  echo "liste, retirez-la avec « – » d'abord)."
else
  echo "Pour analyser tout le disque, donnez-lui l'Accès complet au disque :"
fi
echo "Réglages Système › Confidentialité et sécurité › Accès complet au disque › « + » › OctoPhage."
