#!/usr/bin/env bash
# Instala el demonio de compilación local como agente de macOS (launchd):
# arranca ya y cada vez que inicies sesión, y se reinicia solo si se cae.
# Volver a ejecutarlo lo reinstala (útil tras mover la carpeta o actualizar).
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LABEL="local.dashboard.compilador"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

# 1) Entorno Python propio del demonio (con Briefcase para generar los .dmg).
PY="$(command -v python3.11 || command -v python3)"
if [[ ! -x "$DIR/.venv/bin/python" ]]; then
  echo "Creando entorno Python en daemon/.venv con $PY ..."
  "$PY" -m venv "$DIR/.venv"
fi
echo "Instalando/actualizando Briefcase ..."
"$DIR/.venv/bin/python" -m pip install -q --upgrade pip briefcase

# 2) PATH que verá el demonio: el de las herramientas que usan los build.sh.
TOOLS_PATH="$DIR/.venv/bin"
for tool in git python3 python3.11 zip shasum tar; do
  d="$(dirname "$(command -v "$tool" 2>/dev/null || echo /usr/bin/x)")"
  [[ ":$TOOLS_PATH:" == *":$d:"* ]] || TOOLS_PATH="$TOOLS_PATH:$d"
done
TOOLS_PATH="$TOOLS_PATH:/usr/bin:/bin:/usr/sbin:/sbin"

mkdir -p "$DIR/logs" "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$DIR/.venv/bin/python</string>
    <string>-u</string>
    <string>$DIR/compilador.py</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$TOOLS_PATH</string>
    <key>LANG</key><string>es_ES.UTF-8</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$DIR/logs/launchd.out.log</string>
  <key>StandardErrorPath</key><string>$DIR/logs/launchd.err.log</string>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null

# 3) (Re)cargar el agente.
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
# bootout es asíncrono: espera a que el servicio anterior desaparezca antes de cargarlo otra vez.
for _ in $(seq 1 30); do
  launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 || break
  sleep 0.5
done
launchctl bootstrap "$DOMAIN" "$PLIST"
sleep 2
if launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -q "state = running"; then
  echo "Demonio instalado y en marcha ($LABEL)."
  echo "Estado:      $DIR/estado.sh"
  echo "Desinstalar: $DIR/desinstalar.sh"
else
  echo "El demonio no ha arrancado. Revisa $DIR/logs/launchd.err.log" >&2
  exit 1
fi
