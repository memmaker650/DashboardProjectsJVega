"""Descarga de GitHub la información de los repositorios y la guarda en SQLite.

Dos modos:
  * token  -> GITHUB_TOKEN definido. Usa GraphQL (repos públicos y privados, último
              tag ordenado por fecha, última release y sus ficheros) y la API REST
              de GitHub Packages (requiere el scope read:packages).
  * public -> sin token, solo GITHUB_USER. Usa la API REST pública (solo repos
              públicos, límite de 60 peticiones/hora).
"""
import json
import logging
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import db

API = "https://api.github.com"
PACKAGE_TYPES = ["container", "npm", "maven", "rubygems", "nuget", "docker"]
log = logging.getLogger("github_sync")


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ssl_context():
    ctx = ssl.create_default_context()
    # El Python de python.org en macOS a veces no trae certificados: usa los del sistema.
    for cafile in ("/etc/ssl/cert.pem", "/opt/homebrew/etc/ca-certificates/cert.pem"):
        if os.path.exists(cafile):
            try:
                ctx.load_verify_locations(cafile)
            except Exception:
                pass
    return ctx


class GitHubError(Exception):
    pass


class GitHub:
    def __init__(self, token=None):
        self.token = token or None
        self.ctx = _ssl_context()

    def request(self, method, url, body=None):
        if not url.startswith("http"):
            url = API + url
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "local-github-dashboard",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30, context=self.ctx) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else None), resp.headers
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                payload = json.loads(raw) if raw else None
            except ValueError:
                payload = {"message": raw.decode(errors="replace")}
            return e.code, payload, e.headers
        except urllib.error.URLError as e:
            raise GitHubError(f"No se pudo conectar con GitHub: {e.reason}") from e

    @staticmethod
    def _raise_for(status, payload, headers, what):
        msg = (payload or {}).get("message", "") if isinstance(payload, dict) else ""
        if status == 401:
            raise GitHubError("Token de GitHub inválido o caducado (401).")
        if status in (403, 429) and headers.get("X-RateLimit-Remaining") == "0":
            reset = headers.get("X-RateLimit-Reset")
            when = datetime.fromtimestamp(int(reset)).strftime("%H:%M") if reset else "?"
            raise GitHubError(f"Límite de peticiones de GitHub agotado. Se renueva a las {when}.")
        raise GitHubError(f"Error {status} al consultar {what}: {msg}")

    def get(self, path, params=None):
        if params:
            path += ("&" if "?" in path else "?") + urllib.parse.urlencode(params)
        return self.request("GET", path)

    def get_paginated(self, path, params=None):
        status, data, headers = self.get(path, params)
        if status != 200:
            self._raise_for(status, data, headers, path)
        items = list(data)
        next_url = self._next_link(headers.get("Link"))
        while next_url:
            status, data, headers = self.request("GET", next_url)
            if status != 200:
                self._raise_for(status, data, headers, path)
            items.extend(data)
            next_url = self._next_link(headers.get("Link"))
        return items

    @staticmethod
    def _next_link(link_header):
        if not link_header:
            return None
        m = re.search(r'<([^>]+)>;\s*rel="next"', link_header)
        return m.group(1) if m else None

    def graphql(self, query, variables=None):
        status, data, headers = self.request("POST", "/graphql", {"query": query, "variables": variables or {}})
        if status != 200:
            self._raise_for(status, data, headers, "GraphQL")
        if data.get("errors"):
            raise GitHubError("GraphQL: " + "; ".join(e.get("message", "?") for e in data["errors"]))
        return data["data"]


# --------------------------------------------------------------------------- token

REPOS_QUERY = """
query($cursor: String, $affiliations: [RepositoryAffiliation]) {
  viewer {
    login
    repositories(first: 50, after: $cursor, ownerAffiliations: $affiliations,
                 orderBy: {field: PUSHED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        nameWithOwner
        owner { login }
        description
        url
        isPrivate
        isFork
        isArchived
        stargazerCount
        pushedAt
        updatedAt
        primaryLanguage { name }
        defaultBranchRef { name }
        refs(refPrefix: "refs/tags/", first: 1,
             orderBy: {field: TAG_COMMIT_DATE, direction: DESC}) {
          nodes {
            name
            target {
              __typename
              ... on Commit { committedDate }
              ... on Tag {
                tagger { date }
                target { ... on Commit { committedDate } }
              }
            }
          }
        }
        latestRelease {
          name
          tagName
          publishedAt
          url
          releaseAssets(first: 30) {
            nodes { name size downloadCount downloadUrl createdAt }
          }
        }
      }
    }
  }
}
"""


def _tag_date(target):
    if not target:
        return None
    if target.get("__typename") == "Commit":
        return target.get("committedDate")
    if target.get("__typename") == "Tag":
        return (target.get("tagger") or {}).get("date") or (target.get("target") or {}).get("committedDate")
    return None


def fetch_repos_token(gh, affiliations):
    repos, cursor, now = [], None, utcnow()
    login = None
    while True:
        data = gh.graphql(REPOS_QUERY, {"cursor": cursor, "affiliations": affiliations})
        viewer = data["viewer"]
        login = viewer["login"]
        page = viewer["repositories"]
        for n in page["nodes"]:
            tag = (n.get("refs") or {}).get("nodes") or []
            tag = tag[0] if tag else None
            rel = n.get("latestRelease")
            repos.append({
                "full_name": n["nameWithOwner"],
                "name": n["name"],
                "owner": n["owner"]["login"],
                "description": n.get("description"),
                "html_url": n["url"],
                "is_private": int(n["isPrivate"]),
                "is_fork": int(n["isFork"]),
                "is_archived": int(n["isArchived"]),
                "language": (n.get("primaryLanguage") or {}).get("name"),
                "stars": n.get("stargazerCount", 0),
                "default_branch": (n.get("defaultBranchRef") or {}).get("name"),
                "pushed_at": n.get("pushedAt"),
                "updated_at": n.get("updatedAt"),
                "latest_tag": tag["name"] if tag else None,
                "latest_tag_date": _tag_date(tag.get("target")) if tag else None,
                "latest_release_name": rel.get("name") if rel else None,
                "latest_release_tag": rel.get("tagName") if rel else None,
                "latest_release_date": rel.get("publishedAt") if rel else None,
                "latest_release_url": rel.get("url") if rel else None,
                "synced_at": now,
                "assets": [
                    {
                        "name": a["name"],
                        "size": a["size"],
                        "download_count": a["downloadCount"],
                        "download_url": a["downloadUrl"],
                        "created_at": a["createdAt"],
                    }
                    for a in ((rel or {}).get("releaseAssets") or {}).get("nodes", [])
                ],
            })
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    return login, repos


def fetch_packages_token(gh):
    """Paquetes de GitHub Packages del usuario. Devuelve (paquetes, aviso|None)."""
    packages = []
    for ptype in PACKAGE_TYPES:
        status, data, headers = gh.get("/user/packages", {"package_type": ptype, "per_page": 100})
        if status in (401, 403):
            msg = (data or {}).get("message", "") if isinstance(data, dict) else ""
            return packages, (
                "No se pudieron leer los GitHub Packages (el token necesita el scope "
                f"'read:packages' y debe ser un token clásico). Detalle: {msg}"
            )
        if status != 200:
            continue  # tipo no soportado / sin paquetes
        for p in data:
            name = p["name"]
            latest_version = None
            version_date = p.get("updated_at")
            html_url = p.get("html_url")
            vstatus, versions, _ = gh.get(
                f"/user/packages/{ptype}/{urllib.parse.quote(name, safe='')}/versions",
                {"per_page": 1},
            )
            if vstatus == 200 and versions:
                v = versions[0]
                tags = (((v.get("metadata") or {}).get("container") or {}).get("tags")) or []
                latest_version = tags[0] if tags else v.get("name")
                version_date = v.get("created_at") or version_date
                html_url = v.get("html_url") or html_url
            packages.append({
                "repo_full_name": (p.get("repository") or {}).get("full_name"),
                "name": name,
                "package_type": ptype,
                "latest_version": latest_version,
                "version_created_at": version_date,
                "html_url": html_url,
            })
    return packages, None


# -------------------------------------------------------------------------- public

def fetch_repos_public(gh, user):
    now = utcnow()
    raw = gh.get_paginated(f"/users/{urllib.parse.quote(user)}/repos",
                           {"per_page": 100, "type": "owner", "sort": "pushed"})
    repos = []
    for r in raw:
        full = r["full_name"]
        repo = {
            "full_name": full,
            "name": r["name"],
            "owner": r["owner"]["login"],
            "description": r.get("description"),
            "html_url": r["html_url"],
            "is_private": int(r.get("private", False)),
            "is_fork": int(r.get("fork", False)),
            "is_archived": int(r.get("archived", False)),
            "language": r.get("language"),
            "stars": r.get("stargazers_count", 0),
            "default_branch": r.get("default_branch"),
            "pushed_at": r.get("pushed_at"),
            "updated_at": r.get("updated_at"),
            "latest_tag": None,
            "latest_tag_date": None,
            "latest_release_name": None,
            "latest_release_tag": None,
            "latest_release_date": None,
            "latest_release_url": None,
            "synced_at": now,
            "assets": [],
        }
        status, tags, headers = gh.get(f"/repos/{full}/tags", {"per_page": 1})
        if status == 200 and tags:
            repo["latest_tag"] = tags[0]["name"]
        elif status not in (200, 404, 409):
            gh._raise_for(status, tags, headers, f"tags de {full}")

        status, rel, headers = gh.get(f"/repos/{full}/releases/latest")
        if status == 200 and rel:
            repo.update({
                "latest_release_name": rel.get("name"),
                "latest_release_tag": rel.get("tag_name"),
                "latest_release_date": rel.get("published_at"),
                "latest_release_url": rel.get("html_url"),
                "assets": [
                    {
                        "name": a["name"],
                        "size": a["size"],
                        "download_count": a["download_count"],
                        "download_url": a["browser_download_url"],
                        "created_at": a["created_at"],
                    }
                    for a in rel.get("assets", [])
                ],
            })
        elif status not in (200, 404):
            gh._raise_for(status, rel, headers, f"release de {full}")
        repos.append(repo)
    return repos


# ---------------------------------------------------------------------------- sync

def run_sync(db_path, token=None, user=None, affiliations=("OWNER",)):
    mode = "token" if token else "public"
    run_id = db.start_sync_run(db_path, mode, utcnow())
    try:
        gh = GitHub(token)
        warnings = []
        if token:
            login, repos = fetch_repos_token(gh, list(affiliations))
            packages, warn = fetch_packages_token(gh)
            if warn:
                warnings.append(warn)
            message = f"Usuario {login}."
        else:
            if not user:
                raise GitHubError("Define GITHUB_TOKEN (recomendado) o GITHUB_USER en config.env.")
            repos = fetch_repos_public(gh, user)
            packages = []
            message = f"Usuario {user} (solo repos públicos, sin token)."
        db.replace_all(db_path, repos, packages)
        if warnings:
            message += " " + " ".join(warnings)
        db.finish_sync_run(db_path, run_id, "ok", utcnow(), len(repos), message)
        log.info("Sincronización OK: %d repos, %d paquetes. %s", len(repos), len(packages), message)
        return True
    except Exception as e:  # noqa: BLE001 - queremos registrar cualquier fallo
        log.exception("Error en la sincronización")
        db.finish_sync_run(db_path, run_id, "error", utcnow(), None, str(e))
        return False
