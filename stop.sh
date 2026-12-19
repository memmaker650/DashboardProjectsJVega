#!/usr/bin/env bash
# Para el dashboard de GitHub.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$DIR/run/server.pid"

if [[ ! -f "$PID_FILE" ]]; then
  echo "El dashboard no está en marcha (no hay fichero PID)."
  exit 0
fi

PID="$(cat "$PID_FILE")"

if ! kill -0 "$PID" 2>/dev/null; then
  echo "El proceso $PID ya no existe. Limpiando fichero PID."
  rm -f "$PID_FILE"
  exit 0
fi

# Comprueba que el PID es realmente nuestro servidor (por si el PID se ha reutilizado).
if ! ps -p "$PID" -o command= | grep -q "server.py"; then
  echo "El PID $PID no corresponde al dashboard. Limpiando fichero PID sin matar nada."
  rm -f "$PID_FILE"
  exit 0
fi

kill -TERM "$PID"
for _ in $(seq 1 20); do
  if ! kill -0 "$PID" 2>/dev/null; then
    rm -f "$PID_FILE"
    echo "Dashboard detenido (PID $PID)."
    exit 0
  fi
  sleep 0.5
done

echo "No se ha detenido a tiempo; forzando cierre (SIGKILL)."
kill -KILL "$PID" 2>/dev/null || true
rm -f "$PID_FILE"
echo "Dashboard detenido (PID $PID)."
