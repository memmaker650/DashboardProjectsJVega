#!/usr/bin/env bash
# Pide al demonio que compile ya (paquete + tests + informe) el commit actual de los
# proyectos indicados, sin esperar a un commit nuevo.
# Uso: ./compilar.sh                 -> todos los proyectos vigilados
#      ./compilar.sh BolsaPy RuneQuest
#      ./compilar.sh BolsaPy@v1.0   -> genera la versión de un tag que ya existe
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="$(command -v python3.11 || command -v python3)"
exec "$PY" "$DIR/compilador.py" --compilar "$@"
