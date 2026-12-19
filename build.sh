#!/usr/bin/env bash
# Genera el paquete versionado del dashboard en dist/.
#
# Uso:
#   ./build.sh v1.2.0     -> dist/dashboard-projects-1.2.0.tar.gz y .zip
#   ./build.sh            -> versión sacada de git (git describe), p. ej. 1.2.0-3-gabc123
#
# Lo usa el workflow .github/workflows/release.yml, pero también se puede
# ejecutar a mano en local.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

NAME="dashboard-projects"
FILES=(server.py db.py github_sync.py start.sh stop.sh config.env.example README.txt static)

# --- Versión ---------------------------------------------------------------
VERSION="${1:-}"
if [[ -z "$VERSION" ]]; then
  VERSION="$(git describe --tags --always --dirty 2>/dev/null || echo "dev")"
fi
VERSION="${VERSION#v}"   # v1.2.0 -> 1.2.0
if [[ ! "$VERSION" =~ ^[0-9A-Za-z._-]+$ ]]; then
  echo "Versión no válida: '$VERSION'" >&2
  exit 1
fi
PKG="$NAME-$VERSION"
echo "Construyendo $PKG"

# --- Comprobaciones ----------------------------------------------------------
PYTHON="${PYTHON:-python3}"
"$PYTHON" -m py_compile server.py db.py github_sync.py
bash -n start.sh stop.sh
rm -rf __pycache__

# --- Empaquetado -------------------------------------------------------------
OUT="$DIR/dist"
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$OUT" "$STAGE/$PKG"
cp -R "${FILES[@]}" "$STAGE/$PKG/"
echo "$VERSION" > "$STAGE/$PKG/VERSION"

# Evita los ficheros ._* de macOS dentro del tar.
export COPYFILE_DISABLE=1
rm -f "$OUT/$PKG.tar.gz" "$OUT/$PKG.zip"
tar -czf "$OUT/$PKG.tar.gz" -C "$STAGE" "$PKG"
(cd "$STAGE" && zip -qrX "$OUT/$PKG.zip" "$PKG")

(cd "$OUT" && shasum -a 256 "$PKG.tar.gz" "$PKG.zip" > "$PKG.sha256")

echo "Paquetes generados:"
ls -lh "$OUT/$PKG".*
