"""Scanner agent: read a repository and report what is in it, without judging.

This stage is deliberately interpretation-free. It answers "what files,
dependencies, routes and data stores exist here", and nothing about what the
app is *for* -- that is the intent agent's job. Keeping the split clean means a
wrong classification can be corrected without re-reading the repo, and the
scan can be cached.

Everything it reports carries an `Evidence` citation, because a route or a
dependency that cannot be pointed at is not a finding, it is a guess.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path

from intently.contracts import Dependency, Evidence, Route, ScanResult

# Directories that are never application source.
SKIP_DIRS = {
    ".git", ".github", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "env", "dist", "build", ".next", ".nuxt", "target", "vendor", ".terraform",
    ".pytest_cache", ".mypy_cache", "coverage", ".idea", ".vscode", "out",
}

LANGUAGE_BY_EXT = {
    ".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript",
    ".ts": "TypeScript", ".tsx": "TypeScript", ".go": "Go", ".rb": "Ruby",
    ".java": "Java", ".kt": "Kotlin", ".rs": "Rust", ".php": "PHP",
    ".cs": "C#", ".html": "HTML", ".css": "CSS", ".scss": "CSS",
    ".sql": "SQL", ".sh": "Shell",
}

# A dependency name -> the framework it implies. Order is not significant.
FRAMEWORK_BY_DEP = {
    "fastapi": "FastAPI", "flask": "Flask", "django": "Django",
    "starlette": "Starlette", "tornado": "Tornado",
    "express": "Express", "koa": "Koa", "fastify": "Fastify",
    "next": "Next.js", "nuxt": "Nuxt", "react": "React", "vue": "Vue",
    "svelte": "Svelte", "@angular/core": "Angular", "vite": "Vite",
    "gin-gonic/gin": "Gin", "fiber": "Fiber",
    "rails": "Rails", "sinatra": "Sinatra", "laravel/framework": "Laravel",
    "spring-boot-starter-web": "Spring Boot",
}

# A dependency name -> the data store it implies.
DATASTORE_BY_DEP = {
    "psycopg2": "postgres", "psycopg2-binary": "postgres", "psycopg": "postgres",
    "asyncpg": "postgres", "pg": "postgres", "postgres": "postgres",
    "prisma": "postgres", "@prisma/client": "postgres",
    "mysqlclient": "mysql", "pymysql": "mysql", "mysql2": "mysql",
    "redis": "redis", "ioredis": "redis",
    "pymongo": "mongodb", "mongoose": "mongodb", "mongodb": "mongodb",
    "elasticsearch": "elasticsearch", "boto3": "aws-sdk",
}

MIGRATION_DIRS = {"migrations", "migrate", "alembic", "db/migrate", "prisma"}

MAX_FILE_BYTES = 512_000  # don't read generated bundles or fixtures


# --------------------------------------------------------------------------
# Acquiring the repository
# --------------------------------------------------------------------------


def _is_remote(repo: str) -> bool:
    return repo.startswith(("http://", "https://", "git@", "ssh://"))


def clone(repo: str, dest: Path | None = None) -> Path:
    """Shallow-clone a remote repo, or return a local path unchanged.

    `--depth 1` because history tells us nothing about how to deploy the app
    and a full clone of a large repo would dominate the scan time.
    """
    if not _is_remote(repo):
        path = Path(repo).expanduser().resolve()
        if not path.is_dir():
            raise FileNotFoundError(f"{repo} is not a directory")
        return path

    dest = dest or Path(tempfile.mkdtemp(prefix="intently-"))
    proc = subprocess.run(
        ["git", "clone", "--depth", "1", "--quiet", repo, str(dest)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError(f"git clone failed for {repo}: {proc.stderr.strip()}")
    return dest


def _head_ref(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=15,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        return ""


# --------------------------------------------------------------------------
# Walking
# --------------------------------------------------------------------------


def _walk(root: Path):
    """Yield (absolute_path, path_relative_to_root) for real source files."""
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        parts = set(path.relative_to(root).parts)
        if parts & SKIP_DIRS:
            continue
        yield path, path.relative_to(root).as_posix()


def _read(path: Path) -> str:
    if path.stat().st_size > MAX_FILE_BYTES:
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _line_of(text: str, needle: str) -> int | None:
    for i, line in enumerate(text.splitlines(), start=1):
        if needle in line:
            return i
    return None


# --------------------------------------------------------------------------
# Manifests
# --------------------------------------------------------------------------


def _deps_from_package_json(text: str, rel: str) -> list[Dependency]:
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        return []
    out = []
    for section in ("dependencies", "devDependencies"):
        for name, version in (doc.get(section) or {}).items():
            out.append(
                Dependency(
                    name=name,
                    version=str(version),
                    ecosystem="npm",
                    evidence=Evidence(file=rel, line=_line_of(text, f'"{name}"')),
                )
            )
    return out


_PY_REQ = re.compile(r"^\s*([A-Za-z0-9._-]+)\s*(?:\[[^\]]*\])?\s*([<>=!~]=?.*)?$")


def _deps_from_requirements(text: str, rel: str) -> list[Dependency]:
    out = []
    for i, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = _PY_REQ.match(line)
        if not m:
            continue
        out.append(
            Dependency(
                name=m.group(1),
                version=(m.group(2) or "").strip(),
                ecosystem="pypi",
                evidence=Evidence(file=rel, line=i),
            )
        )
    return out


def _deps_from_pyproject(text: str, rel: str) -> list[Dependency]:
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    raw: list[str] = list(doc.get("project", {}).get("dependencies", []) or [])
    poetry = doc.get("tool", {}).get("poetry", {}).get("dependencies", {}) or {}
    raw += [k for k in poetry if k.lower() != "python"]
    out = []
    for spec in raw:
        m = _PY_REQ.match(str(spec).strip())
        if m:
            out.append(
                Dependency(name=m.group(1), version=(m.group(2) or "").strip(),
                           ecosystem="pypi",
                           evidence=Evidence(file=rel, line=_line_of(text, m.group(1))))
            )
    return out


_GO_REQ = re.compile(r"^\s*([\w./-]+)\s+(v[\w.+-]+)")


def _deps_from_go_mod(text: str, rel: str) -> list[Dependency]:
    out = []
    for i, line in enumerate(text.splitlines(), start=1):
        if line.strip().startswith(("module ", "go ", "require (", ")")):
            continue
        m = _GO_REQ.match(line.replace("require ", ""))
        if m:
            out.append(Dependency(name=m.group(1), version=m.group(2),
                                  ecosystem="go", evidence=Evidence(file=rel, line=i)))
    return out


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------

ROUTE_PATTERNS = [
    # FastAPI / Flask: @app.get("/path"), @router.post('/path')
    re.compile(r"@\w+\.(get|post|put|patch|delete)\(\s*[\"']([^\"']+)[\"']", re.I),
    # Express / Koa / Fastify: app.get("/path", ...)
    re.compile(r"\b(?:app|router|server)\.(get|post|put|patch|delete)\(\s*[\"']([^\"']+)[\"']", re.I),
    # React Router: <Route path="/posts/:slug"
    re.compile(r"<Route\s+[^>]*path=[\"']([^\"']+)[\"']", re.I),
]

# Django's path()/re_path() is indistinguishable by regex from pathlib.Path()
# and from any local helper called path(), so it is only applied inside the
# urls.py files Django's own convention requires. Without this scoping, a
# script doing Path("release-notes.md") is reported as an HTTP route.
DJANGO_URLS_PATTERN = re.compile(r"\b(?:path|re_path)\(\s*[\"']([^\"']*)[\"']", re.I)


def _routes_from(text: str, rel: str) -> list[Route]:
    patterns = list(ROUTE_PATTERNS)
    if Path(rel).name == "urls.py":
        patterns.append(DJANGO_URLS_PATTERN)

    found: dict[tuple[str, str], Route] = {}
    for i, line in enumerate(text.splitlines(), start=1):
        for pattern in patterns:
            for m in pattern.finditer(line):
                groups = m.groups()
                if len(groups) == 2:
                    method, path = groups[0].upper(), groups[1]
                else:
                    method, path = "GET", groups[0]
                if not path.startswith("/"):
                    path = "/" + path
                path = path.rstrip("/") or "/"
                key = (method, path)
                if key not in found:
                    found[key] = Route(
                        path=path, method=method,
                        evidence=Evidence(file=rel, line=i, excerpt=line.strip()[:120]),
                    )
    return list(found.values())


# --------------------------------------------------------------------------
# Misc signals
# --------------------------------------------------------------------------

ENV_PATTERNS = [
    re.compile(r"process\.env\.([A-Z][A-Z0-9_]{2,})"),
    re.compile(r"os\.environ(?:\.get)?[\[\(]\s*[\"']([A-Z][A-Z0-9_]{2,})[\"']"),
    re.compile(r"os\.getenv\(\s*[\"']([A-Z][A-Z0-9_]{2,})[\"']"),
]
EXPOSE_RE = re.compile(r"^\s*EXPOSE\s+(\d{2,5})", re.M | re.I)
PORT_RE = re.compile(r"(?:--port[=\s]+|port\s*[=:]\s*)(\d{4,5})")


def _env_from(text: str) -> set[str]:
    out: set[str] = set()
    for pattern in ENV_PATTERNS:
        out.update(pattern.findall(text))
    return out


def _env_from_dotenv(text: str) -> set[str]:
    out = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            key = line.split("=", 1)[0].strip()
            if re.fullmatch(r"[A-Z][A-Z0-9_]{2,}", key):
                out.add(key)
    return out


# --------------------------------------------------------------------------
# The scan
# --------------------------------------------------------------------------


def scan(repo: str, *, keep_clone: bool = False) -> ScanResult:
    """Read `repo` (a local path or a git URL) and report what is in it."""
    root = clone(repo)
    cloned = _is_remote(repo)
    try:
        return _scan_tree(root, repo)
    finally:
        if cloned and not keep_clone:
            shutil.rmtree(root, ignore_errors=True)


def _scan_tree(root: Path, label: str) -> ScanResult:
    result = ScanResult(repo=label, ref=_head_ref(root))

    deps: list[Dependency] = []
    routes: dict[tuple[str, str], Route] = {}
    env: set[str] = set()
    datastores: set[str] = set()
    compose_images: list[str] = []

    for path, rel in _walk(root):
        name = path.name
        suffix = path.suffix.lower()
        result.file_count += 1

        if lang := LANGUAGE_BY_EXT.get(suffix):
            result.languages[lang] = result.languages.get(lang, 0) + path.stat().st_size

        # ---- manifests ----
        if name == "package.json":
            text = _read(path)
            deps += _deps_from_package_json(text, rel)
            try:
                scripts = json.loads(text).get("scripts", {}) or {}
                if any("vite build" in s or "next build" in s or "react-scripts build" in s
                       for s in scripts.values()):
                    result.build_output_dir = result.build_output_dir or "dist"
            except json.JSONDecodeError:
                result.warnings.append(f"{rel} is not valid JSON")
        elif name in ("requirements.txt", "requirements-prod.txt"):
            deps += _deps_from_requirements(_read(path), rel)
        elif name == "pyproject.toml":
            deps += _deps_from_pyproject(_read(path), rel)
        elif name == "go.mod":
            deps += _deps_from_go_mod(_read(path), rel)
        elif name.lower() in ("dockerfile", "containerfile"):
            result.has_dockerfile = True
            result.dockerfile_path = rel
            text = _read(path)
            if m := EXPOSE_RE.search(text):
                result.listens_on_port = int(m.group(1))
        elif name in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"):
            text = _read(path)
            compose_images += re.findall(r"^\s*image:\s*([\w./-]+)", text, re.M)
            env |= _env_from_dotenv(text)
        elif name.startswith(".env"):
            env |= _env_from_dotenv(_read(path))

        # ---- migrations ----
        rel_parts = set(Path(rel).parts)
        if rel_parts & MIGRATION_DIRS or name.endswith((".migration.sql",)):
            result.has_migrations = True

        # ---- source files ----
        if suffix in (".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rb"):
            text = _read(path)
            if not text:
                continue
            result.loc += text.count("\n") + 1
            for route in _routes_from(text, rel):
                routes.setdefault((route.method, route.path), route)
            env |= _env_from(text)
            if result.listens_on_port is None:
                if m := PORT_RE.search(text):
                    port = int(m.group(1))
                    if 1024 <= port <= 65535:
                        result.listens_on_port = port
        elif suffix == ".sql":
            result.loc += _read(path).count("\n") + 1

    # ---- derive ----
    result.dependencies = deps
    result.routes = sorted(routes.values(), key=lambda r: (r.path, r.method))
    result.env_vars = sorted(env)

    dep_names = {d.name.lower() for d in deps}
    for dep, store in DATASTORE_BY_DEP.items():
        if dep in dep_names:
            datastores.add(store)
    for image in compose_images:
        base = image.split(":")[0].split("/")[-1].lower()
        if base in ("postgres", "mysql", "redis", "mongo", "mongodb", "mariadb"):
            datastores.add({"mongo": "mongodb", "mariadb": "mysql"}.get(base, base))
    if any(v in ("DATABASE_URL", "POSTGRES_URL", "PG_URL") for v in result.env_vars):
        datastores.add("postgres")
    result.databases = sorted(datastores)

    frameworks = {FRAMEWORK_BY_DEP[d] for d in dep_names if d in FRAMEWORK_BY_DEP}
    for dep in dep_names:  # go modules carry full import paths
        for key, fw in FRAMEWORK_BY_DEP.items():
            if "/" in key and dep.endswith(key):
                frameworks.add(fw)
    result.frameworks = sorted(frameworks)

    if not result.dependencies:
        result.warnings.append("no dependency manifest found; stack detection is weak")
    if not result.routes:
        result.warnings.append("no HTTP routes detected")
    if any(f in result.frameworks for f in ("FastAPI", "Express", "Fastify", "Koa")):
        result.warnings.append(
            "route paths are as written at the decorator; router mount prefixes "
            "(include_router(prefix=...), app.use('/x', router)) are not resolved"
        )

    return result
