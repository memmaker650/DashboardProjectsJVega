"""Demonio de compilación local.

Vigila los repositorios Git de la carpeta de proyectos y:
  * cuando una rama recibe un commit nuevo  -> ejecuta build.sh (paquete de prueba en
    dist/dev/, se conservan los últimos N) y, si está configurado, los tests;
  * cuando aparece un tag nuevo (v*)        -> ejecuta build.sh con la versión del tag
    (dist/<Proyecto>-<versión>.*) y, en las apps Briefcase, genera también el .dmg.

Solo trabaja sobre repos que tengan build.sh. Lee Git sin modificarlo: el código se
saca con "git archive" a una carpeta temporal. Guarda estado e historial en SQLite
(data/builds.db) y avisa con notificaciones de macOS.

Configuración: daemon/config.json. Ver README.txt, sección 9.
"""
import fnmatch
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("COMPILADOR_CONFIG", BASE / "config.json"))
DB_PATH = Path(os.environ.get("COMPILADOR_DB", BASE.parent / "data" / "builds.db"))
LOG_DIR = Path(os.environ.get("COMPILADOR_LOGS", BASE / "logs"))
BUILD_TIMEOUT = 45 * 60

log = logging.getLogger("compilador")
_stop = threading.Event()
_work = threading.Event()

DEFAULTS = {
    "carpeta_proyectos": "~/PycharmProjects",
    "intervalo_segundos": 15,
    "patron_tags": "v*",
    "paquetes_commit_a_conservar": 5,
    "logs_por_proyecto_a_conservar": 30,
    "notificaciones": True,
    "briefcase": ".venv/bin/briefcase",
    "excluir": [],
    "repos_extra": [],
    "proyectos": {},
}


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_config():
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    return cfg


# ----------------------------------------------------------------------------- BD

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    repo TEXT PRIMARY KEY, path TEXT, first_seen TEXT
);
CREATE TABLE IF NOT EXISTS refs (
    repo TEXT, ref TEXT, sha TEXT, PRIMARY KEY (repo, ref)
);
CREATE TABLE IF NOT EXISTS builds (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    repo        TEXT,
    path        TEXT,
    kind        TEXT,      -- commit | tag
    ref         TEXT,      -- rama o tag
    sha         TEXT,
    status      TEXT,      -- pendiente | en curso | ok | error | tests fallidos
    detected_at TEXT,
    started_at  TEXT,
    finished_at TEXT,
    version     TEXT,
    artifacts   TEXT,      -- JSON con las rutas generadas
    log_path    TEXT,
    message     TEXT
);
CREATE INDEX IF NOT EXISTS idx_builds_repo ON builds(repo, id);
"""


@contextmanager
def db():
    """Conexión que hace commit al salir (rollback si hay error) y se cierra."""
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(SCHEMA)
        # Lo que quedó a medias al parar el demonio se vuelve a hacer.
        conn.execute("UPDATE builds SET status='pendiente', started_at=NULL WHERE status='en curso'")


# ---------------------------------------------------------------------------- Git

def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout


def current_refs(repo):
    out = git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/heads", "refs/tags")
    refs = {}
    for line in out.splitlines():
        ref, sha = line.rsplit(" ", 1)
        refs[ref] = sha
    return refs


def export_tree(repo, ref, dest):
    """Copia el contenido de un commit/tag a dest sin tocar el repositorio."""
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(["git", "-C", str(repo), "archive", "--format=tar", ref],
                               stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(dest)], stdin=archive.stdout, check=True)
    archive.stdout.close()
    if archive.wait() != 0:
        raise RuntimeError(f"git archive {ref} falló")


def discover(cfg):
    base = Path(cfg["carpeta_proyectos"]).expanduser()
    candidates = []
    if base.is_dir():
        for d in sorted(base.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                candidates.append(d)
                candidates += [s for s in sorted(d.iterdir()) if s.is_dir() and not s.name.startswith(".")]
    candidates += [Path(p).expanduser() for p in cfg["repos_extra"]]
    repos = {}
    for d in candidates:
        if (d / ".git").exists() and compatible_build_sh(d / "build.sh") and d.name not in cfg["excluir"]:
            repos.setdefault(d.name, d)
    return repos


def compatible_build_sh(path):
    """Solo se usan los build.sh que saben compilar un commit concreto (GIT_REF)
    y dejar el resultado donde se les diga (OUT_DIR). Otros build.sh (p. ej. de
    proyectos que se compilan con otras herramientas) se ignoran."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return False
    return "GIT_REF" in text and "OUT_DIR" in text


# -------------------------------------------------------------------- detección

def scan(cfg):
    repos = discover(cfg)
    pattern = cfg["patron_tags"]
    found = False
    with db() as conn:
        for name, path in repos.items():
            try:
                refs = current_refs(path)
            except Exception as e:  # noqa: BLE001
                log.warning("No se pudo leer %s: %s", name, e)
                continue
            known = {r["ref"]: r["sha"] for r in conn.execute("SELECT ref, sha FROM refs WHERE repo=?", (name,))}
            is_new_repo = conn.execute("SELECT 1 FROM repos WHERE repo=?", (name,)).fetchone() is None
            if is_new_repo:
                # Primera vez que se ve: se toma la foto actual sin compilar nada.
                conn.execute("INSERT INTO repos (repo, path, first_seen) VALUES (?, ?, ?)", (name, str(path), now()))
                log.info("Nuevo proyecto vigilado: %s (%s), %d refs", name, path, len(refs))
            else:
                for ref, sha in refs.items():
                    if known.get(ref) == sha:
                        continue
                    if ref.startswith("refs/tags/"):
                        tag = ref[len("refs/tags/"):]
                        if fnmatch.fnmatch(tag, pattern):
                            enqueue(conn, name, path, "tag", tag, sha)
                            found = True
                    elif ref.startswith("refs/heads/"):
                        branch = ref[len("refs/heads/"):]
                        already = conn.execute(
                            "SELECT 1 FROM builds WHERE repo=? AND kind='commit' AND sha=?"
                            " AND status IN ('ok','tests fallidos','pendiente','en curso')", (name, sha)).fetchone()
                        if not already:
                            # Si la rama avanzó otra vez antes de compilar, solo vale el último commit.
                            conn.execute("DELETE FROM builds WHERE repo=? AND kind='commit' AND ref=? AND status='pendiente'",
                                         (name, branch))
                            enqueue(conn, name, path, "commit", branch, sha)
                            found = True
            conn.execute("DELETE FROM refs WHERE repo=?", (name,))
            conn.executemany("INSERT INTO refs (repo, ref, sha) VALUES (?, ?, ?)",
                             [(name, r, s) for r, s in refs.items()])
    if found:
        _work.set()


def enqueue(conn, name, path, kind, ref, sha):
    conn.execute(
        "INSERT INTO builds (repo, path, kind, ref, sha, status, detected_at) VALUES (?, ?, ?, ?, ?, 'pendiente', ?)",
        (name, str(path), kind, ref, sha, now()))
    log.info("Detectado %s en %s: %s (%s)", kind, name, ref, sha[:7])


# ---------------------------------------------------------------- compilación

def run_step(title, cmd, logf, cwd, env=None, shell=False):
    logf.write(f"\n===== {title} =====\n$ {cmd if shell else ' '.join(map(str, cmd))}\n")
    logf.flush()
    r = subprocess.run(cmd, cwd=cwd, env=env, shell=shell, stdout=logf, stderr=subprocess.STDOUT,
                       timeout=BUILD_TIMEOUT)
    logf.write(f"----- código de salida: {r.returncode}\n")
    logf.flush()
    return r.returncode == 0


def new_files(folder, since):
    if not folder.is_dir():
        return []
    return sorted(str(p) for p in folder.iterdir() if p.is_file() and p.stat().st_mtime >= since)


def prune_dev(folder, keep):
    tars = sorted(folder.glob("*.tar.gz"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in tars[keep:]:
        stem = old.name[: -len(".tar.gz")]
        for f in folder.glob(stem + ".*"):
            f.unlink(missing_ok=True)


def prune_logs(folder, keep):
    logs = sorted(folder.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in logs[keep:]:
        old.unlink(missing_ok=True)


def set_version(pyproject, version):
    text, n = re.subn(r'(?m)^version\s*=\s*"[^"]*"', f'version = "{version}"', pyproject.read_text(), count=1)
    pyproject.write_text(text)
    return n


def build(row, cfg):
    name, path, kind, ref, sha = row["repo"], Path(row["path"]), row["kind"], row["ref"], row["sha"]
    pcfg = cfg["proyectos"].get(name, {})
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_ref = re.sub(r"[^A-Za-z0-9._-]", "_", ref)
    repo_logs = LOG_DIR / "builds" / name
    repo_logs.mkdir(parents=True, exist_ok=True)
    log_path = repo_logs / f"{stamp}_{kind}_{safe_ref}.log"
    started = time.time()
    artifacts, problems = [], []
    version = ref[1:] if kind == "tag" and ref.startswith("v") else None

    env = dict(os.environ, GIT_REF=sha, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy")
    with open(log_path, "w") as logf, tempfile.TemporaryDirectory(prefix=f"compilador-{name}-") as tmp:
        logf.write(f"{name} | {kind} {ref} | {sha} | {now()}\n")
        if kind == "commit":
            out_dir = path / "dist" / "dev"
            env["OUT_DIR"] = str(out_dir)
            if run_step("Paquete de código (build.sh)", ["bash", "build.sh"], logf, path, env):
                artifacts += new_files(out_dir, started)
                prune_dev(out_dir, cfg["paquetes_commit_a_conservar"])
            else:
                problems.append("build.sh falló")
            tests = pcfg.get("tests")
            if tests:
                src = Path(tmp) / "src"
                export_tree(path, sha, src)
                cmd = tests.replace("{repo}", str(path))
                if not run_step("Tests", cmd, logf, src / pcfg.get("tests_dir", "."), env, shell=True):
                    problems.append("tests fallidos")
        else:  # tag
            out_dir = path / "dist"
            env["OUT_DIR"] = str(out_dir)
            env["GIT_REF"] = ref
            if run_step("Paquete de código (build.sh)", ["bash", "build.sh", ref], logf, path, env):
                artifacts += new_files(out_dir, started)
            else:
                problems.append("build.sh falló")
            app_dir = pcfg.get("dmg")
            if app_dir is not None:
                src = Path(tmp) / "src"
                export_tree(path, ref, src)
                app = src / app_dir
                n = set_version(app / "pyproject.toml", version or ref)
                logf.write(f"\nversion = {version or ref} en pyproject.toml ({n} cambio)\n")
                briefcase = Path(cfg["briefcase"])
                if not briefcase.is_absolute():
                    briefcase = BASE / briefcase
                ok = run_step("App de macOS (.dmg con Briefcase)",
                              [str(briefcase), "package", "macOS", "--packaging-format", "dmg",
                               "--adhoc-sign", "--no-input"], logf, app, env)
                dmgs = list((app / "dist").glob("*.dmg")) if ok else []
                if dmgs:
                    out_dir.mkdir(parents=True, exist_ok=True)
                    for d in dmgs:
                        target = out_dir / d.name
                        shutil.move(str(d), target)
                        artifacts.append(str(target))
                else:
                    problems.append(".dmg falló")
        if version is None:
            m = re.search(r"^Construyendo \S+?-(\S+)", log_path.read_text(), re.M)
            version = m.group(1) if m else sha[:7]

    prune_logs(repo_logs, cfg["logs_por_proyecto_a_conservar"])
    if not problems:
        status = "ok"
    elif problems == ["tests fallidos"]:
        status = "tests fallidos"
    else:
        status = "error"
    return status, version, artifacts, str(log_path), "; ".join(problems) or None


def notify(cfg, title, text):
    if not cfg["notificaciones"]:
        return
    subprocess.run(["osascript", "-e", "on run argv", "-e",
                    "display notification (item 2 of argv) with title (item 1 of argv)",
                    "-e", "end run", title, text], capture_output=True)


def worker():
    while not _stop.is_set():
        _work.wait(timeout=30)
        _work.clear()
        while not _stop.is_set():
            with db() as conn:
                row = conn.execute("SELECT * FROM builds WHERE status='pendiente' ORDER BY id LIMIT 1").fetchone()
                if row is None:
                    break
                conn.execute("UPDATE builds SET status='en curso', started_at=? WHERE id=?", (now(), row["id"]))
            cfg = load_config()
            label = f"{row['repo']} {row['ref']}" + (f" ({row['sha'][:7]})" if row["kind"] == "commit" else "")
            log.info("Compilando %s %s", row["kind"], label)
            try:
                status, version, artifacts, log_path, message = build(row, cfg)
            except Exception as e:  # noqa: BLE001
                log.exception("Error compilando %s", label)
                status, version, artifacts, log_path, message = "error", None, [], None, str(e)
            with db() as conn:
                conn.execute(
                    "UPDATE builds SET status=?, finished_at=?, version=?, artifacts=?, log_path=?, message=? WHERE id=?",
                    (status, now(), version, json.dumps(artifacts), log_path, message, row["id"]))
            log.info("Resultado %s: %s %s", label, status, message or "")
            what = "Versión" if row["kind"] == "tag" else "Commit"
            if status == "ok":
                notify(cfg, f"✅ {row['repo']}", f"{what} {version} compilado ({len(artifacts)} ficheros)")
            else:
                notify(cfg, f"❌ {row['repo']}", f"{what} {version or row['ref']}: {message}")


# --------------------------------------------------------------------- main

def main():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG_DIR / "compilador.log", maxBytes=1_000_000, backupCount=3)
    logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler(sys.stdout)],
                        format="%(asctime)s %(levelname)s %(message)s")
    init_db()
    signal.signal(signal.SIGTERM, lambda *_: _stop.set())
    signal.signal(signal.SIGINT, lambda *_: _stop.set())

    cfg = load_config()
    log.info("Demonio arrancado. Vigilando %s cada %ss (config: %s)",
             cfg["carpeta_proyectos"], cfg["intervalo_segundos"], CONFIG_PATH)
    t = threading.Thread(target=worker, name="worker", daemon=True)
    t.start()
    _work.set()  # retoma pendientes de una ejecución anterior
    while not _stop.is_set():
        try:
            cfg = load_config()
            scan(cfg)
        except Exception:  # noqa: BLE001
            log.exception("Error revisando los repositorios")
        _stop.wait(cfg.get("intervalo_segundos", 15))
    log.info("Demonio detenido.")


if __name__ == "__main__":
    main()
