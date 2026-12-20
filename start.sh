#!/usr/bin/env bash
# Arranca el dashboard de GitHub en segundo plano.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

PID_FILE="$DIR/run/server.pid"
LOG_FILE="$DIR/logs/server.log"
mkdir -p "$DIR/run" "$DIR/logs" "$DIR/data"

if [[ ! -f "$DIR/config.env" ]]; then
  cp "$DIR/config.env.example" "$DIR/config.env"
  chmod 600 "$DIR/config.env"
  echo "Se ha creado config.env a partir de config.env.example."
  echo "Edítalo y pon tu GITHUB_TOKEN (o al menos GITHUB_USER) y vuelve a ejecutar ./start.sh"
  exit 1
fi

set -a
# shellcheck disable=SC1091
source "$DIR/config.env"
set +a

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8765}"
PYTHON="${PYTHON:-python3}"

if [[ -f "$PID_FILE" ]]; then
  PID="$(cat "$PID_FILE")"
  if kill -0 "$PID" 2>/dev/null && ps -p "$PID" -o command= | grep -q "server.py"; then
    echo "El dashboard ya está en marcha (PID $PID): http://$HOST:$PORT"
    exit 0
  fi
  rm -f "$PID_FILE"
fi

if ! command -v "$PYTHON" >/dev/null 2>&1; then
  echo "No se encuentra $PYTHON. Instala Python 3 o define PYTHON en config.env." >&2
  exit 1
fi

if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "El puerto $PORT ya está ocupado por otro proceso. Cambia PORT en config.env." >&2
  exit 1
fi

echo "=== $(date '+%Y-%m-%d %H:%M:%S') arranque ===" >> "$LOG_FILE"
# En una sesión propia (setsid): así no se para al cerrar la terminal o el IDE desde
# el que se lanzó. El exec mantiene el mismo PID, que es el que se guarda en run/server.pid.
nohup "$PYTHON" -c 'import os, sys; os.setsid(); os.execv(sys.executable, [sys.executable, "-u", sys.argv[1]])' \
  "$DIR/server.py" >> "$LOG_FILE" 2>&1 &
PID=$!
echo "$PID" > "$PID_FILE"

# Espera a que responda (máx. ~10 s).
for _ in $(seq 1 20); do
  if ! kill -0 "$PID" 2>/dev/null; then
    echo "El servidor no ha podido arrancar. Últimas líneas del log:" >&2
    tail -n 20 "$LOG_FILE" >&2
    rm -f "$PID_FILE"
    exit 1
  fi
  if curl -fsS "http://$HOST:$PORT/healthz" >/dev/null 2>&1; then
    echo "Dashboard en marcha (PID $PID): http://$HOST:$PORT"
    echo "Log: $LOG_FILE"
    exit 0
  fi
  sleep 0.5
done

echo "El servidor (PID $PID) se ha lanzado pero aún no responde. Revisa $LOG_FILE" >&2
exit 1
