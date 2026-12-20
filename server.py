"""Servidor local del dashboard de GitHub (solo librería estándar de Python)."""
import json
import logging
import mimetypes
import os
import re
import signal
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import db
import github_sync

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
REPORTS_DIR = (BASE_DIR / "daemon" / "informes").resolve()

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))
DB_PATH = os.environ.get("DB_PATH") or str(BASE_DIR / "data" / "dashboard.db")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip() or None
GITHUB_USER = os.environ.get("GITHUB_USER", "").strip() or None
AFFILIATIONS = [a.strip().upper() for a in os.environ.get("GITHUB_AFFILIATIONS", "OWNER").split(",") if a.strip()]
SYNC_INTERVAL_MINUTES = int(os.environ.get("SYNC_INTERVAL_MINUTES", "60"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("server")

_sync_lock = threading.Lock()
_wake_scheduler = threading.Event()


def sync_running():
    return _sync_lock.locked()


def do_sync():
    """Ejecuta una sincronización si no hay otra en curso. Devuelve False si ya había una."""
    if not _sync_lock.acquire(blocking=False):
        return False
    try:
        github_sync.run_sync(DB_PATH, GITHUB_TOKEN, GITHUB_USER, AFFILIATIONS)
    finally:
        _sync_lock.release()
    return True


def start_background_sync():
    if sync_running():
        return False
    threading.Thread(target=do_sync, name="sync", daemon=True).start()
    return True


def scheduler():
    """Sincroniza al arrancar (si los datos están viejos) y luego cada SYNC_INTERVAL_MINUTES."""
    interval = SYNC_INTERVAL_MINUTES * 60
    _, last_ok = db.last_sync_runs(DB_PATH)
    if last_ok and interval > 0:
        finished = datetime.strptime(last_ok["finished_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - finished).total_seconds()
        wait = max(0, interval - age)
    elif last_ok:
        wait = None  # sincronización periódica desactivada y ya hay datos
    else:
        wait = 0
    while True:
        if wait is None:
            return
        if wait > 0:
            _wake_scheduler.wait(wait)
            _wake_scheduler.clear()
        do_sync()
        if interval <= 0:
            return
        wait = interval


class Handler(BaseHTTPRequestHandler):
    server_version = "GitHubDashboard/1.0"

    def log_message(self, fmt, *args):
        log.info("%s - %s", self.address_string(), fmt % args)

    def _json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _static(self, rel_path):
        target = (STATIC_DIR / rel_path).resolve()
        if STATIC_DIR not in target.parents or not target.is_file():
            self.send_error(404)
            return
        body = target.read_bytes()
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _status_payload(self):
        last, last_ok = db.last_sync_runs(DB_PATH)
        return {
            "syncing": sync_running(),
            "last_run": last,
            "last_ok": last_ok,
            "mode": "token" if GITHUB_TOKEN else "public",
            "user": GITHUB_USER,
            "sync_interval_minutes": SYNC_INTERVAL_MINUTES,
        }

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._static("index.html")
        if path.startswith("/static/"):
            return self._static(path[len("/static/"):])
        if path == "/api/status":
            return self._json(200, self._status_payload())
        if path == "/api/repos":
            repos, orphan_packages = db.load_dashboard(DB_PATH)
            return self._json(200, {"repos": repos, "orphan_packages": orphan_packages, **self._status_payload()})
        if path == "/healthz":
            return self._json(200, {"ok": True})
        m = re.fullmatch(r"/informes/(\d+)", path)
        if m:
            return self._report(int(m.group(1)))
        self.send_error(404)

    def _report(self, build_id):
        """Informe HTML de pytest de una compilación local (generado por el demonio)."""
        stored = db.report_path(DB_PATH, build_id)
        target = Path(stored).resolve() if stored else None
        if not target or REPORTS_DIR not in target.parents or not target.is_file():
            self.send_error(404, "Informe no encontrado")
            return
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = urlparse(self.path).path
        # Evita que otra web abierta en el navegador dispare peticiones a este servidor.
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            return self._json(403, {"error": "Origen no permitido"})
        if path == "/api/sync":
            started = start_background_sync()
            return self._json(202, {"started": started, "syncing": True})
        self.send_error(404)


def main():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    db.init_db(DB_PATH)
    if not GITHUB_TOKEN and not GITHUB_USER:
        log.warning("No hay GITHUB_TOKEN ni GITHUB_USER en config.env: no se podrá sincronizar.")
    threading.Thread(target=scheduler, name="scheduler", daemon=True).start()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)

    def _on_sigterm(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _on_sigterm)
    log.info("Dashboard escuchando en http://%s:%d (BD: %s, modo: %s)",
             HOST, PORT, DB_PATH, "token" if GITHUB_TOKEN else "público")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        log.info("Servidor detenido.")


if __name__ == "__main__":
    main()
