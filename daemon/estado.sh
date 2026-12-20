#!/usr/bin/env bash
# Muestra si el demonio está en marcha, qué proyectos vigila y las últimas compilaciones.
# Uso: ./estado.sh [número de compilaciones a mostrar, por defecto 15]
set -uo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LABEL="local.dashboard.compilador"
DB="$DIR/../data/builds.db"
N="${1:-15}"
[[ "$N" =~ ^[0-9]+$ ]] || N=15

if info="$(launchctl print "gui/$(id -u)/$LABEL" 2>/dev/null)"; then
  state="$(echo "$info" | awk -F' = ' '/^\tstate/{print $2; exit}')"
  pid="$(echo "$info" | awk -F' = ' '/^\tpid/{print $2; exit}')"
  echo "Demonio: ${state:-?}${pid:+ (PID $pid)}"
else
  echo "Demonio: NO instalado (ejecuta $DIR/instalar.sh)"
fi

if [[ ! -f "$DB" ]]; then
  echo "Aún no hay historial ($DB)."
  exit 0
fi

echo
echo "Proyectos vigilados:"
sqlite3 "$DB" "SELECT '  ' || repo || '  (' || path || ')' FROM repos ORDER BY repo;"

echo
echo "Últimas $N compilaciones:"
sqlite3 -header -column "$DB" "
  SELECT id, repo AS proyecto, kind AS tipo, ref, substr(sha,1,7) AS commit_,
         version AS versión, status AS estado, coalesce(finished_at, started_at, detected_at) AS cuando,
         coalesce(message, '') AS detalle
  FROM builds ORDER BY id DESC LIMIT $N;"

echo
echo "Log del demonio:        $DIR/logs/compilador.log"
echo "Log de cada compilación: $DIR/logs/builds/<proyecto>/"
