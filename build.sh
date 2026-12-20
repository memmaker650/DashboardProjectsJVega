#!/usr/bin/env bash
# Genera el paquete versionado del dashboard en dist/.
#
# Uso:
#   ./build.sh v1.2.0               -> dist/dashboard-projects-1.2.0.tar.gz, .zip y .sha256
#   ./build.sh                      -> versión sacada de git (git describe), p. ej. 1.2.0-3-gabc123
#   GIT_REF=v1.0 ./build.sh v1.0    -> empaqueta el código tal como estaba en ese tag
#   OUT_DIR=/otra/carpeta ./build.sh -> deja los paquetes en otra carpeta
#
# Solo se empaquetan ficheros guardados en git: los cambios sin commit NO entran.
# Lo usan el workflow .github/workflows/release.yml y el demonio de daemon/.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

NAME="dashboard-projects"
FILES=(server.py db.py github_sync.py start.sh stop.sh config.env.example README.txt static daemon)

GIT_REF="${GIT_REF:-HEAD}"
PYTHON="${PYTHON:-python3}"

# --- Versión ---------------------------------------------------------------
VERSION="${1:-}"
if [[ -z "$VERSION" ]]; then
  VERSION="$(git describe --tags --always "$GIT_REF" 2>/dev/null || echo "dev")"
fi
VERSION="${VERSION#v}"   # v1.2.0 -> 1.2.0
if [[ ! "$VERSION" =~ ^[0-9A-Za-z._-]+$ ]]; then
  echo "Versión no válida: '$VERSION'" >&2
  exit 1
fi
if ! git rev-parse -q --verify "$GIT_REF^{commit}" >/dev/null; then
  echo "No existe en git: '$GIT_REF'" >&2
  exit 1
fi
PKG="$NAME-$VERSION"
echo "Construyendo $PKG (desde $GIT_REF = $(git rev-parse --short "$GIT_REF^{commit}"))"

# --- Extraer los ficheros desde git -----------------------------------------
PATHS=()
for p in "${FILES[@]}"; do
  if git cat-file -e "$GIT_REF:$p" 2>/dev/null; then
    PATHS+=("$p")
  else
    echo "  Aviso: '$p' no existe en $GIT_REF, se omite."
  fi
done

OUT="${OUT_DIR:-$DIR/dist}"   # OUT_DIR permite elegir otra carpeta de salida
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
mkdir -p "$OUT"
git archive --format=tar --prefix="$PKG/" "$GIT_REF" -- "${PATHS[@]}" | tar -x -C "$STAGE"

# --- Comprobaciones ----------------------------------------------------------
"$PYTHON" -W ignore -m compileall -q "$STAGE/$PKG" >/dev/null
find "$STAGE/$PKG" -name "__pycache__" -type d -prune -exec rm -rf {} +
for s in "$STAGE/$PKG"/*.sh "$STAGE/$PKG"/daemon/*.sh; do
  [[ -f "$s" ]] && bash -n "$s"
done

# --- Empaquetado -------------------------------------------------------------
echo "$VERSION" > "$STAGE/$PKG/VERSION"
export COPYFILE_DISABLE=1   # sin ficheros ._* de macOS dentro del tar
rm -f "$OUT/$PKG.tar.gz" "$OUT/$PKG.zip" "$OUT/$PKG.sha256"
tar -czf "$OUT/$PKG.tar.gz" -C "$STAGE" "$PKG"
(cd "$STAGE" && zip -qrX "$OUT/$PKG.zip" "$PKG")
(cd "$OUT" && shasum -a 256 "$PKG.tar.gz" "$PKG.zip" > "$PKG.sha256")

echo "Paquetes generados:"
ls -lh "$OUT/$PKG".*
