"""Capa de acceso a SQLite para el dashboard de GitHub."""
import sqlite3
from datetime import datetime
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
    full_name            TEXT PRIMARY KEY,
    name                 TEXT NOT NULL,
    owner                TEXT,
    description          TEXT,
    html_url             TEXT,
    is_private           INTEGER DEFAULT 0,
    is_fork              INTEGER DEFAULT 0,
    is_archived          INTEGER DEFAULT 0,
    language             TEXT,
    stars                INTEGER DEFAULT 0,
    default_branch       TEXT,
    pushed_at            TEXT,
    updated_at           TEXT,
    latest_tag           TEXT,
    latest_tag_date      TEXT,
    latest_release_name  TEXT,
    latest_release_tag   TEXT,
    latest_release_date  TEXT,
    latest_release_url   TEXT,
    synced_at            TEXT
);

CREATE TABLE IF NOT EXISTS release_assets (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_full_name  TEXT NOT NULL REFERENCES repos(full_name) ON DELETE CASCADE,
    name            TEXT,
    size            INTEGER,
    download_count  INTEGER,
    download_url    TEXT,
    created_at      TEXT
);

CREATE TABLE IF NOT EXISTS packages (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_full_name      TEXT REFERENCES repos(full_name) ON DELETE CASCADE,
    name                TEXT,
    package_type        TEXT,
    latest_version      TEXT,
    version_created_at  TEXT,
    html_url            TEXT
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT,
    finished_at  TEXT,
    status       TEXT,      -- running | ok | error
    mode         TEXT,      -- token | public
    repo_count   INTEGER,
    message      TEXT
);

CREATE INDEX IF NOT EXISTS idx_assets_repo ON release_assets(repo_full_name);
CREATE INDEX IF NOT EXISTS idx_packages_repo ON packages(repo_full_name);
"""

REPO_COLUMNS = [
    "full_name", "name", "owner", "description", "html_url", "is_private",
    "is_fork", "is_archived", "language", "stars", "default_branch",
    "pushed_at", "updated_at", "latest_tag", "latest_tag_date",
    "latest_release_name", "latest_release_tag", "latest_release_date",
    "latest_release_url", "synced_at",
]


def connect(path):
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def session(path):
    """Abre una conexión, hace commit al salir (rollback si hay error) y la cierra."""
    conn = connect(path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(path):
    with session(path) as conn:
        conn.executescript(SCHEMA)
        # Si el servidor se cortó a mitad de una sincronización, no dejarla "running".
        conn.execute(
            "UPDATE sync_runs SET status='error', message='Interrumpida' WHERE status='running'"
        )


def start_sync_run(path, mode, started_at):
    with session(path) as conn:
        cur = conn.execute(
            "INSERT INTO sync_runs (started_at, status, mode) VALUES (?, 'running', ?)",
            (started_at, mode),
        )
        return cur.lastrowid


def finish_sync_run(path, run_id, status, finished_at, repo_count=None, message=None):
    with session(path) as conn:
        conn.execute(
            "UPDATE sync_runs SET status=?, finished_at=?, repo_count=?, message=? WHERE id=?",
            (status, finished_at, repo_count, message, run_id),
        )


def replace_all(path, repos, packages):
    """Sustituye el contenido completo en una sola transacción."""
    with session(path) as conn:
        conn.execute("DELETE FROM packages")
        conn.execute("DELETE FROM release_assets")
        conn.execute("DELETE FROM repos")

        placeholders = ", ".join("?" for _ in REPO_COLUMNS)
        for repo in repos:
            conn.execute(
                f"INSERT INTO repos ({', '.join(REPO_COLUMNS)}) VALUES ({placeholders})",
                [repo.get(c) for c in REPO_COLUMNS],
            )
            for a in repo.get("assets", []):
                conn.execute(
                    "INSERT INTO release_assets (repo_full_name, name, size, download_count, download_url, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (repo["full_name"], a.get("name"), a.get("size"), a.get("download_count"),
                     a.get("download_url"), a.get("created_at")),
                )

        known = {r["full_name"] for r in repos}
        for p in packages:
            repo_name = p.get("repo_full_name")
            conn.execute(
                "INSERT INTO packages (repo_full_name, name, package_type, latest_version, version_created_at, html_url)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (repo_name if repo_name in known else None, p.get("name"), p.get("package_type"),
                 p.get("latest_version"), p.get("version_created_at"), p.get("html_url")),
            )


def load_dashboard(path):
    with session(path) as conn:
        repos = [dict(r) for r in conn.execute("SELECT * FROM repos ORDER BY pushed_at DESC")]
        by_name = {r["full_name"]: r for r in repos}
        for r in repos:
            r["assets"] = []
            r["packages"] = []

        for a in conn.execute("SELECT * FROM release_assets ORDER BY created_at DESC"):
            repo = by_name.get(a["repo_full_name"])
            if repo is not None:
                repo["assets"].append(dict(a))

        orphan_packages = []
        for p in conn.execute("SELECT * FROM packages ORDER BY version_created_at DESC"):
            repo = by_name.get(p["repo_full_name"])
            (repo["packages"] if repo is not None else orphan_packages).append(dict(p))

        attach_local_tags(conn, repos)
        attach_local_builds(conn, repos)
        return repos, orphan_packages


def _when(iso):
    """Fecha ISO -> segundos (GitHub mezcla fechas en UTC y con zona horaria)."""
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() if iso else 0


def attach_local_tags(conn, repos):
    """Si el tag más reciente está en este Mac pero no en GitHub, es el que se muestra
    como último tag, con tag_local=True. Los tags locales los apunta el demonio."""
    for r in repos:
        r["tag_local"] = False
    if "date" not in [c["name"] for c in conn.execute("PRAGMA table_info(daemon_refs)")]:
        return
    latest = {}
    for t in conn.execute("""
        SELECT lower(d.full_name) AS fn, substr(f.ref, length('refs/tags/') + 1) AS tag, f.date
        FROM daemon_refs f JOIN daemon_repos d ON d.repo = f.repo
        WHERE f.ref LIKE 'refs/tags/%' AND f.date IS NOT NULL AND d.full_name IS NOT NULL
        ORDER BY f.date, f.ref"""):
        latest[t["fn"]] = t
    for r in repos:
        t = latest.get(r["full_name"].lower())
        if t and t["tag"] != r["latest_tag"] and _when(t["date"]) > _when(r["latest_tag_date"]):
            r.update(latest_tag=t["tag"], latest_tag_date=t["date"], tag_local=True)


BUILD_COLUMNS = ("id", "repo", "kind", "ref", "sha", "status", "version", "build_ok", "finished_at",
                 "tests_total", "tests_passed", "tests_failed", "tests_errors", "tests_skipped",
                 "report_path", "message")


def attach_local_builds(conn, repos):
    """Añade a cada repo su última compilación local (la que hace el demonio de daemon/)."""
    for r in repos:
        r["local_build"] = None
        r["local_building"] = False
    has_builds = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='builds'").fetchone()
    if not has_builds:
        return
    latest = {}
    for b in conn.execute(f"""
        SELECT lower(b.full_name) AS fn, {', '.join('b.' + c for c in BUILD_COLUMNS)}
        FROM builds b
        JOIN (SELECT lower(full_name) AS fn, MAX(id) AS id FROM builds
              WHERE full_name IS NOT NULL AND status NOT IN ('pendiente', 'en curso')
              GROUP BY lower(full_name)) last ON b.id = last.id"""):
        build = dict(b)
        build["has_report"] = bool(build.pop("report_path"))
        latest[build.pop("fn")] = build
    building = {row[0] for row in conn.execute(
        "SELECT DISTINCT lower(full_name) FROM builds WHERE status IN ('pendiente', 'en curso')")}
    for r in repos:
        key = r["full_name"].lower()
        r["local_build"] = latest.get(key)
        r["local_building"] = key in building


def report_path(path, build_id):
    """Ruta del informe HTML de tests de una compilación, o None."""
    with session(path) as conn:
        has_builds = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='builds'").fetchone()
        if not has_builds:
            return None
        row = conn.execute("SELECT report_path FROM builds WHERE id=?", (build_id,)).fetchone()
        return row["report_path"] if row else None


def last_sync_runs(path):
    """Devuelve (última ejecución, última ejecución correcta)."""
    with session(path) as conn:
        last = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()
        last_ok = conn.execute(
            "SELECT * FROM sync_runs WHERE status='ok' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return (dict(last) if last else None), (dict(last_ok) if last_ok else None)
