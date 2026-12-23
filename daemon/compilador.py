"""Demonio de compilación local.

Vigila los repositorios Git de la carpeta de proyectos y, en cada compilación:
  * ejecuta build.sh (paquete de código) o, en los proyectos que no lo tienen,
    su build_dmg.sh (app .dmg);
  * pasa los tests con pytest y genera un informe HTML (pytest-html);
  * en los tags de las apps Briefcase, genera también la app .dmg.

Qué dispara una compilación:
  * un commit nuevo en cualquier rama -> paquete de prueba en <proyecto>/dist/dev/
    (se conservan los últimos N);
  * un tag nuevo (v*)                 -> <proyecto>/dist/<Proyecto>-<versión>.*
  * a mano: compilador.py --compilar [proyecto ...]  (o daemon/compilar.sh)

Los tests se ejecutan en un entorno Python propio de cada proyecto (daemon/envs/),
con las dependencias de su requirements.txt o de su pyproject.toml de Briefcase, que
se reconstruye solo cuando esas dependencias cambian.

Lee Git sin modificarlo: el código se saca con "git archive" a una carpeta temporal.
Guarda estado e historial en la base de datos del dashboard (data/dashboard.db,
tablas daemon_repos, daemon_refs y builds) y avisa con notificaciones de macOS.

Configuración: daemon/config.json. Ver README.txt, sección 9.
"""
import argparse
import fnmatch
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("COMPILADOR_CONFIG", BASE / "config.json"))
DB_PATH = Path(os.environ.get("COMPILADOR_DB", BASE.parent / "data" / "dashboard.db"))
LOG_DIR = Path(os.environ.get("COMPILADOR_LOGS", BASE / "logs"))
REPORTS_DIR = Path(os.environ.get("COMPILADOR_INFORMES", BASE / "informes"))
ENVS_DIR = Path(os.environ.get("COMPILADOR_ENVS", BASE / "envs"))
BUILD_TIMEOUT = 45 * 60
# El bash de macOS, con ruta completa: si en el PATH hay otro solo para Intel (p. ej. en
# /usr/local/bin), todo lo que lance correría como Intel y las apps saldrían solo para Intel.
BASH = "/bin/bash"
TESTS_TIMEOUT = 30 * 60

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
    "python_tests": "python3.11",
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
CREATE TABLE IF NOT EXISTS daemon_repos (
    repo TEXT PRIMARY KEY, path TEXT, full_name TEXT, first_seen TEXT
);
CREATE TABLE IF NOT EXISTS daemon_refs (
    repo TEXT, ref TEXT, sha TEXT,
    date TEXT,               -- fecha del commit o del tag (UTC)
    PRIMARY KEY (repo, ref)
);
CREATE TABLE IF NOT EXISTS builds (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    repo          TEXT,      -- nombre de la carpeta local
    full_name     TEXT,      -- usuario/repo en GitHub (para cruzarlo en el dashboard)
    path          TEXT,
    kind          TEXT,      -- commit | tag | manual
    ref           TEXT,      -- rama o tag
    sha           TEXT,
    status        TEXT,      -- pendiente | en curso | ok | tests fallidos | error
    detected_at   TEXT,
    started_at    TEXT,
    finished_at   TEXT,
    version       TEXT,
    build_ok      INTEGER,   -- 1 compilación correcta, 0 fallida
    tests_total   INTEGER,   -- NULL = el proyecto no tiene tests
    tests_passed  INTEGER,
    tests_failed  INTEGER,
    tests_errors  INTEGER,
    tests_skipped INTEGER,
    report_path   TEXT,      -- informe HTML de pytest
    artifacts     TEXT,      -- JSON con las rutas generadas
    log_path      TEXT,
    message       TEXT
);
CREATE INDEX IF NOT EXISTS idx_builds_repo ON builds(repo, id);
CREATE INDEX IF NOT EXISTS idx_builds_full_name ON builds(full_name, id);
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
        if "date" not in [r["name"] for r in conn.execute("PRAGMA table_info(daemon_refs)")]:
            conn.execute("ALTER TABLE daemon_refs ADD COLUMN date TEXT")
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


def ref_dates(repo):
    """Fecha de cada rama y tag, en UTC y con el mismo formato que usa GitHub."""
    out = git(repo, "for-each-ref", "--format=%(refname) %(creatordate:unix)", "refs/heads", "refs/tags")
    dates = {}
    for line in out.splitlines():
        ref, _, stamp = line.rpartition(" ")
        if stamp.isdigit():
            dates[ref] = datetime.fromtimestamp(int(stamp), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return dates


def github_full_name(repo):
    """usuario/repo a partir del remoto origin (https o ssh), o None."""
    try:
        url = git(repo, "remote", "get-url", "origin").strip()
    except Exception:  # noqa: BLE001
        return None
    m = re.search(r"github\.com[:/]+([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else None


def export_tree(repo, ref, dest):
    """Copia el contenido de un commit/tag a dest sin tocar el repositorio."""
    dest.mkdir(parents=True, exist_ok=True)
    archive = subprocess.Popen(["git", "-C", str(repo), "archive", "--format=tar", ref],
                               stdout=subprocess.PIPE)
    subprocess.run(["tar", "-x", "-C", str(dest)], stdin=archive.stdout, check=True)
    archive.stdout.close()
    if archive.wait() != 0:
        raise RuntimeError(f"git archive {ref} falló")


def compatible_build_sh(path):
    """Solo se usan los build.sh que saben compilar un commit concreto (GIT_REF)
    y dejar el resultado donde se les diga (OUT_DIR). Otros build.sh (p. ej. de
    proyectos que se compilan con otras herramientas) se ignoran."""
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return False
    return "GIT_REF" in text and "OUT_DIR" in text


def is_buildable(path):
    """Un proyecto se vigila si tiene un build.sh compatible o un build_dmg.sh
    (recibe la versión como argumento y deja el .dmg en dist/)."""
    return compatible_build_sh(path / "build.sh") or (path / "build_dmg.sh").is_file()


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
        if (d / ".git").exists() and is_buildable(d) and d.name not in cfg["excluir"]:
            repos.setdefault(d.name, d)
    return repos


# -------------------------------------------------------------------- detección

def scan(cfg):
    repos = discover(cfg)
    pattern = cfg["patron_tags"]
    found = False
    with db() as conn:
        for name, path in repos.items():
            try:
                refs = current_refs(path)
                dates = ref_dates(path)
            except Exception as e:  # noqa: BLE001
                log.warning("No se pudo leer %s: %s", name, e)
                continue
            known = {r["ref"]: r["sha"] for r in conn.execute("SELECT ref, sha FROM daemon_refs WHERE repo=?", (name,))}
            is_new_repo = conn.execute("SELECT 1 FROM daemon_repos WHERE repo=?", (name,)).fetchone() is None
            if is_new_repo:
                # Primera vez que se ve: se toma la foto actual sin compilar nada.
                conn.execute("INSERT INTO daemon_repos (repo, path, full_name, first_seen) VALUES (?, ?, ?, ?)",
                             (name, str(path), github_full_name(path), now()))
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
                            "SELECT 1 FROM builds WHERE repo=? AND kind IN ('commit','manual') AND sha=?"
                            " AND status IN ('ok','tests fallidos','pendiente','en curso')", (name, sha)).fetchone()
                        if not already:
                            # Si la rama avanzó otra vez antes de compilar, solo vale el último commit.
                            conn.execute("DELETE FROM builds WHERE repo=? AND kind='commit' AND ref=? AND status='pendiente'",
                                         (name, branch))
                            enqueue(conn, name, path, "commit", branch, sha)
                            found = True
            conn.execute("DELETE FROM daemon_refs WHERE repo=?", (name,))
            conn.executemany("INSERT INTO daemon_refs (repo, ref, sha, date) VALUES (?, ?, ?, ?)",
                             [(name, r, s, dates.get(r)) for r, s in refs.items()])
    if found:
        _work.set()


def enqueue(conn, name, path, kind, ref, sha):
    conn.execute(
        "INSERT INTO builds (repo, full_name, path, kind, ref, sha, status, detected_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 'pendiente', ?)",
        (name, github_full_name(path), str(path), kind, ref, sha, now()))
    log.info("Encolado %s en %s: %s (%s)", kind, name, ref, sha[:7])


def enqueue_manual(names):
    """Encola el commit actual (HEAD) de los proyectos indicados (o de todos), o un
    tag que ya existe si se escribe Proyecto@tag. Devuelve False si algo no se pudo."""
    cfg = load_config()
    init_db()
    repos = discover(cfg)
    ok = True
    with db() as conn:
        for item in names or repos:
            name, _, tag = item.partition("@")
            if name not in repos:
                print(f"No vigilado: {name} (¿sin build.sh compatible ni build_dmg.sh, o excluido?)")
                ok = False
                continue
            path = repos[name]
            if tag:
                try:
                    sha = git(path, "rev-parse", "--verify", f"refs/tags/{tag}").strip()
                except RuntimeError:
                    print(f"{name} no tiene el tag {tag}")
                    ok = False
                    continue
                enqueue(conn, name, path, "tag", tag, sha)
                print(f"Encolado {name} (tag {tag})")
            else:
                branch = git(path, "rev-parse", "--abbrev-ref", "HEAD").strip()
                sha = git(path, "rev-parse", "HEAD").strip()
                enqueue(conn, name, path, "manual", branch, sha)
                print(f"Encolado {name} ({branch} @ {sha[:7]})")
    print("El demonio compila la cola de uno en uno. Sigue el progreso con daemon/estado.sh")
    return ok


# ------------------------------------------------------------------------ tests

def _read_requirements(path):
    reqs = []
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line and not line.startswith("-"):
            reqs.append(line)
    return reqs


def _briefcase_requirements(pyproject):
    data = tomllib.loads(pyproject.read_text())
    apps = data.get("tool", {}).get("briefcase", {}).get("app", {})
    if not apps:
        return None
    app = next(iter(apps.values()))
    return app.get("requires", []) + app.get("test_requires", []) + app.get("macOS", {}).get("requires", [])


def test_plan(src, repo_path, pcfg):
    """(carpeta donde ejecutar pytest, dependencias) o None si el proyecto no tiene tests."""
    if pcfg.get("tests") is False:
        return None
    rel = pcfg.get("tests_dir", pcfg.get("dmg") or ".")
    tdir = src / rel
    if not ((tdir / "tests").is_dir() or any(tdir.glob("test_*.py"))):
        return None
    reqs = None
    # requirements.txt del commit o, si aún no está commiteado, el de la carpeta de trabajo.
    for base in (tdir, repo_path / rel):
        if (base / "requirements.txt").is_file():
            reqs = _read_requirements(base / "requirements.txt")
            break
    if reqs is None and (tdir / "pyproject.toml").is_file():
        reqs = _briefcase_requirements(tdir / "pyproject.toml")
    reqs = list(reqs or [])
    drop = {d.lower() for d in pcfg.get("sin_dependencias", [])}
    reqs = [r for r in reqs if re.split(r"[<>=~!\[; ]", r, 1)[0].lower() not in drop]
    reqs += pcfg.get("dependencias_extra", []) + ["pytest", "pytest-html"]
    return tdir, list(dict.fromkeys(reqs))


def ensure_env(name, reqs, python, logf):
    """Entorno Python del proyecto con esas dependencias. Se reconstruye si cambian."""
    env_dir = ENVS_DIR / name
    key = hashlib.sha256(json.dumps([python, sorted(reqs)]).encode()).hexdigest()
    marker = env_dir / ".dependencias"
    py = env_dir / "bin" / "python"
    if py.exists() and marker.exists() and marker.read_text() == key:
        return py
    logf.write(f"\n===== Preparando entorno de tests ({python}) =====\n{chr(10).join(reqs)}\n")
    logf.flush()
    shutil.rmtree(env_dir, ignore_errors=True)
    ENVS_DIR.mkdir(parents=True, exist_ok=True)
    steps = [[python, "-m", "venv", str(env_dir)],
             [str(py), "-m", "pip", "install", "-q", "--upgrade", "pip"],
             [str(py), "-m", "pip", "install", "-q", *reqs]]
    for cmd in steps:
        r = subprocess.run(cmd, stdout=logf, stderr=subprocess.STDOUT, timeout=TESTS_TIMEOUT)
        if r.returncode != 0:
            shutil.rmtree(env_dir, ignore_errors=True)
            raise RuntimeError("no se pudieron instalar las dependencias de los tests")
    marker.write_text(key)
    return py


def parse_junit(xml_path):
    root = ET.parse(xml_path).getroot()
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    tot = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for s in suites:
        for k in tot:
            tot[k] += int(s.get(k, 0) or 0)
    return tot


def run_tests(name, src, repo_path, pcfg, cfg, build_id, logf, env):
    """Devuelve dict con los resultados, o None si el proyecto no tiene tests."""
    plan = test_plan(src, repo_path, pcfg)
    if plan is None:
        logf.write("\n===== Tests: el proyecto no tiene tests =====\n")
        return None
    tdir, reqs = plan
    res = {"tests_total": 0, "tests_passed": 0, "tests_failed": 0, "tests_errors": 0,
           "tests_skipped": 0, "report_path": None, "error": None}
    try:
        py = ensure_env(name, reqs, pcfg.get("python") or cfg["python_tests"], logf)
    except Exception as e:  # noqa: BLE001
        res["error"] = str(e)
        return res
    if pcfg.get("pythonpath"):
        env = dict(env, PYTHONPATH=str(tdir / pcfg["pythonpath"]))
    reports = REPORTS_DIR / name
    reports.mkdir(parents=True, exist_ok=True)
    report = reports / f"{name}_{build_id}.html"
    xml = Path(tempfile.mkdtemp(prefix="junit-")) / "junit.xml"
    cmd = [str(py), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
           f"--junitxml={xml}", f"--html={report}", "--self-contained-html"]
    logf.write(f"\n===== Tests (pytest) en {tdir.relative_to(src) if tdir != src else '.'} =====\n$ {' '.join(cmd)}\n")
    logf.flush()
    try:
        r = subprocess.run(cmd, cwd=tdir, env=env, stdout=logf, stderr=subprocess.STDOUT, timeout=TESTS_TIMEOUT)
        logf.write(f"----- código de salida: {r.returncode}\n")
        if r.returncode == 5:      # pytest: no se ha recogido ningún test
            return None
        if xml.exists():
            t = parse_junit(xml)
            res.update(tests_total=t["tests"], tests_failed=t["failures"], tests_errors=t["errors"],
                       tests_skipped=t["skipped"],
                       tests_passed=t["tests"] - t["failures"] - t["errors"] - t["skipped"])
        if r.returncode not in (0, 1) or not xml.exists():
            res["error"] = f"pytest terminó con código {r.returncode}"
    except subprocess.TimeoutExpired:
        res["error"] = "los tests tardaron demasiado"
    finally:
        shutil.rmtree(xml.parent, ignore_errors=True)
    res["report_path"] = str(report) if report.exists() else None
    prune_files(reports, "*.html", cfg["logs_por_proyecto_a_conservar"])
    return res


# ---------------------------------------------------------------- compilación

def run_step(title, cmd, logf, cwd, env=None):
    logf.write(f"\n===== {title} =====\n$ {' '.join(map(str, cmd))}\n")
    logf.flush()
    r = subprocess.run(cmd, cwd=cwd, env=env, stdout=logf, stderr=subprocess.STDOUT, timeout=BUILD_TIMEOUT)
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


def prune_files(folder, pattern, keep):
    files = sorted(folder.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[keep:]:
        old.unlink(missing_ok=True)


def move_dmgs(origin, out_dir):
    """Mueve los .dmg recién generados a la carpeta dist del proyecto."""
    moved = []
    for d in sorted(origin.glob("*.dmg")):
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / d.name
        shutil.move(str(d), target)
        moved.append(str(target))
    return moved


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
    is_tag = kind == "tag"
    version = ref[1:] if is_tag and ref.startswith("v") else None
    tests = None

    env = dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy")
    with open(log_path, "w") as logf, tempfile.TemporaryDirectory(prefix=f"compilador-{name}-") as tmp:
        logf.write(f"{name} | {kind} {ref} | {sha} | {now()}\n")
        src = Path(tmp) / "src"
        export_tree(path, sha, src)

        out_dir = path / "dist" if is_tag else path / "dist" / "dev"
        has_build_sh = compatible_build_sh(path / "build.sh")
        has_dmg_sh = (src / "build_dmg.sh").is_file()
        if not has_build_sh and not has_dmg_sh:
            problems.append("este commit no tiene build.sh ni build_dmg.sh")

        # 1) Paquete de código
        if has_build_sh:
            benv = dict(env, OUT_DIR=str(out_dir), GIT_REF=ref if is_tag else sha)
            args = [BASH, "build.sh"] + ([ref] if is_tag else [])
            if run_step("Paquete de código (build.sh)", args, logf, path, benv):
                artifacts += new_files(out_dir, started)
                if not is_tag:
                    prune_dev(out_dir, cfg["paquetes_commit_a_conservar"])
            else:
                problems.append("build.sh falló")

        # 2a) .dmg con el build_dmg.sh del proyecto: en los tags y, si no hay build.sh
        #     (es su única forma de compilar), también en los commits.
        if has_dmg_sh and (is_tag or not has_build_sh):
            app_src = Path(tmp) / "app"
            export_tree(path, sha, app_src)
            label = ref if is_tag else git(path, "describe", "--tags", "--always", sha).strip()
            ok = run_step("App de macOS (build_dmg.sh)", [BASH, "build_dmg.sh", label], logf, app_src, env)
            dmgs = move_dmgs(app_src / "dist", out_dir) if ok else []
            artifacts += dmgs
            if not dmgs:
                problems.append("build_dmg.sh falló" if not ok else "build_dmg.sh no dejó ningún .dmg en dist/")
            elif not is_tag:
                prune_files(out_dir, "*.dmg", cfg["paquetes_commit_a_conservar"])

        # 2b) .dmg con otro script del proyecto que parte de un tag ("dmg_script"). Se
        #     ejecuta en un clon temporal: no toca ni la carpeta ni el git del proyecto.
        dmg_script = pcfg.get("dmg_script")
        if is_tag and dmg_script:
            clone = Path(tmp) / "clon"
            senv = dict(env, PYTHON=pcfg.get("python") or cfg["python_tests"])
            cmd = [a.replace("{tag}", ref) for a in shlex.split(dmg_script)]
            ok = (run_step("Clon temporal", ["git", "clone", "--quiet", "--shared", str(path), str(clone)], logf, tmp, env)
                  and run_step(f"App de macOS ({cmd[0]})", [BASH, *cmd], logf, clone, senv))
            dmgs = move_dmgs(clone / "dist", out_dir) if ok else []
            artifacts += dmgs
            if not dmgs:
                problems.append(f"{cmd[0]} falló" if not ok else f"{cmd[0]} no dejó ningún .dmg en dist/")

        # 2c) App de macOS con Briefcase (solo en tags)
        app_dir = pcfg.get("dmg")
        if is_tag and app_dir is not None and not has_dmg_sh and not dmg_script:
            app_src = Path(tmp) / "app"
            export_tree(path, sha, app_src)
            app = app_src / app_dir
            n = set_version(app / "pyproject.toml", version or ref)
            logf.write(f"\nversion = {version or ref} en pyproject.toml ({n} cambio)\n")
            briefcase = Path(cfg["briefcase"])
            if not briefcase.is_absolute():
                briefcase = BASE / briefcase
            ok = run_step("App de macOS (.dmg con Briefcase)",
                          [str(briefcase), "package", "macOS", "--packaging-format", "dmg",
                           "--adhoc-sign", "--no-input"], logf, app, env)
            dmgs = move_dmgs(app / "dist", out_dir) if ok else []
            artifacts += dmgs
            if not dmgs:
                problems.append(".dmg falló")

        # 3) Tests con informe HTML
        tests = run_tests(name, src, path, pcfg, cfg, row["id"], logf, env)

        if version is None:
            # La misma versión que pone build.sh: git describe sin la "v" inicial.
            try:
                version = re.sub(r"^v", "", git(path, "describe", "--tags", "--always", sha).strip())
            except Exception:  # noqa: BLE001
                version = sha[:7]

    prune_files(repo_logs, "*.log", cfg["logs_por_proyecto_a_conservar"])
    build_ok = not problems
    tests_ok = tests is None or (not tests["error"] and tests["tests_failed"] == 0 and tests["tests_errors"] == 0)
    if tests and tests["error"]:
        problems.append(tests["error"])
    elif tests and not tests_ok:
        problems.append(f"tests: {tests['tests_passed']}/{tests['tests_total']}")
    if not build_ok:
        status = "error"
    elif not tests_ok:
        status = "tests fallidos"
    else:
        status = "ok"
    return {
        "status": status, "version": version, "build_ok": int(build_ok),
        "artifacts": json.dumps(artifacts), "log_path": str(log_path),
        "message": "; ".join(problems) or None,
        **({k: tests[k] for k in ("tests_total", "tests_passed", "tests_failed", "tests_errors",
                                  "tests_skipped", "report_path")} if tests else {}),
    }


def notify(cfg, title, text):
    if not cfg["notificaciones"]:
        return
    subprocess.run(["osascript", "-e", "on run argv", "-e",
                    "display notification (item 2 of argv) with title (item 1 of argv)",
                    "-e", "end run", title, text], capture_output=True)


def worker():
    while not _stop.is_set():
        _work.wait(timeout=20)
        _work.clear()
        while not _stop.is_set():
            with db() as conn:
                row = conn.execute("SELECT * FROM builds WHERE status='pendiente' ORDER BY id LIMIT 1").fetchone()
                if row is None:
                    break
                conn.execute("UPDATE builds SET status='en curso', started_at=? WHERE id=?", (now(), row["id"]))
            cfg = load_config()
            label = f"{row['repo']} {row['ref']}" + ("" if row["kind"] == "tag" else f" ({row['sha'][:7]})")
            log.info("Compilando %s %s", row["kind"], label)
            try:
                result = build(row, cfg)
            except Exception as e:  # noqa: BLE001
                log.exception("Error compilando %s", label)
                result = {"status": "error", "build_ok": 0, "message": str(e)}
            result["finished_at"] = now()
            cols = ", ".join(f"{k}=?" for k in result)
            with db() as conn:
                conn.execute(f"UPDATE builds SET {cols} WHERE id=?", [*result.values(), row["id"]])
            log.info("Resultado %s: %s %s", label, result["status"], result.get("message") or "")
            what = "Versión" if row["kind"] == "tag" else "Commit"
            tests = (f", tests {result['tests_passed']}/{result['tests_total']}"
                     if result.get("tests_total") is not None else "")
            version = result.get("version") or row["ref"]
            if result["status"] == "ok":
                notify(cfg, f"🟢 {row['repo']}", f"{what} {version} compilado{tests}")
            else:
                notify(cfg, f"🔴 {row['repo']}", f"{what} {version}: {result.get('message')}")


# --------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser(description="Demonio de compilación local")
    parser.add_argument("--compilar", nargs="*", metavar="PROYECTO",
                        help="encola el commit actual de esos proyectos (sin nombres: todos), "
                             "o un tag existente con PROYECTO@TAG")
    args = parser.parse_args()
    if args.compilar is not None:
        sys.exit(0 if enqueue_manual(args.compilar) else 1)

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG_DIR / "compilador.log", maxBytes=1_000_000, backupCount=3)
    logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler(sys.stdout)],
                        format="%(asctime)s %(levelname)s %(message)s")
    init_db()
    signal.signal(signal.SIGTERM, lambda *_: _stop.set())
    signal.signal(signal.SIGINT, lambda *_: _stop.set())

    cfg = load_config()
    log.info("Demonio arrancado. Vigilando %s cada %ss (BD: %s)",
             cfg["carpeta_proyectos"], cfg["intervalo_segundos"], DB_PATH)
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
