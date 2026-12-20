#!/usr/bin/env bash
# Para el demonio de compilación local y quita su arranque automático.
# No borra nada más: los paquetes generados, el historial (data/builds.db),
# los logs y el entorno daemon/.venv se quedan donde están.
set -euo pipefail

LABEL="local.dashboard.compilador"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null; then
  echo "Demonio detenido."
else
  echo "El demonio no estaba en marcha."
fi
if [[ -f "$PLIST" ]]; then
  rm -f "$PLIST"
  echo "Arranque automático eliminado ($PLIST)."
fi
