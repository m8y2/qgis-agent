"""Shared QGIS discovery, environment and qgis_process plumbing.

Pure standard library on purpose: this has to run under whatever python3 is on
PATH without an install step.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

HOME = Path.home()
APP_HOME = Path(os.environ.get("QGIS_AGENT_HOME", HOME / ".qgis-agent"))
CACHE_DIR = APP_HOME / "cache"
DEFAULT_WORKSPACE = Path(
    os.environ.get("QGIS_AGENT_WORKSPACE", HOME / "qgis-agent-workspace")
)

LIST_CACHE_TTL = 24 * 3600  # qgis_process list is slow (~3s) and rarely changes


class QgisNotFound(RuntimeError):
    pass


# --------------------------------------------------------------------------
# discovery
# --------------------------------------------------------------------------


def _candidate_apps() -> list[Path]:
    pats = [
        "/Applications/QGIS*.app",
        "/Applications/QGIS/QGIS*.app",
        str(HOME / "Applications" / "QGIS*.app"),
    ]
    apps: list[Path] = []
    for pat in pats:
        apps.extend(Path(p) for p in glob.glob(pat))
    # newest install first
    apps.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    return apps


def find_install() -> dict:
    """Locate qgis_process plus the resource dirs it needs.

    Honours QGIS_PROCESS / QGIS_APP overrides, then a macOS .app bundle, then
    a plain PATH lookup (Linux packages, OSGeo4W under a shim, etc).
    """
    override = os.environ.get("QGIS_PROCESS")
    if override and Path(override).exists():
        exe = Path(override)
        return _from_exe(exe)

    app_override = os.environ.get("QGIS_APP")
    apps = [Path(app_override)] if app_override else _candidate_apps()
    for app in apps:
        exe = app / "Contents" / "MacOS" / "qgis_process"
        if exe.exists():
            return _from_exe(exe, app)

    on_path = shutil.which("qgis_process")
    if on_path:
        return _from_exe(Path(on_path))

    raise QgisNotFound(
        "qgis_process not found. Install QGIS, or set QGIS_PROCESS=/path/to/qgis_process"
    )


def _first_existing(*paths: Path) -> Path | None:
    for p in paths:
        if p and p.exists():
            return p
    return None


def _from_exe(exe: Path, app: Path | None = None) -> dict:
    bindir = exe.parent
    if app is None and "/Contents/MacOS/" in str(exe):
        app = exe.parents[2]
    res = (app / "Contents" / "Resources") if app else None

    proj = gdal = None
    if res:
        proj = _first_existing(res / "qgis" / "proj", res / "proj")
        gdal = _first_existing(res / "qgis" / "gdal", res / "gdal")

    return {
        "app": app,
        "process": exe,
        "bindir": bindir,
        "ogrinfo": _first_existing(bindir / "ogrinfo") or shutil.which("ogrinfo"),
        "gdalinfo": _first_existing(bindir / "gdalinfo") or shutil.which("gdalinfo"),
        "proj_data": proj,
        "gdal_data": gdal,
    }


def build_env(install: dict | None = None) -> dict:
    """Environment for headless qgis_process / GDAL calls."""
    install = install or find_install()
    env = dict(os.environ)
    env.setdefault("QT_QPA_PLATFORM", "offscreen")
    if install.get("proj_data"):
        env["PROJ_DATA"] = str(install["proj_data"])
        env["PROJ_LIB"] = str(install["proj_data"])  # PROJ < 9.1 spelling
    if install.get("gdal_data"):
        env["GDAL_DATA"] = str(install["gdal_data"])
    env.setdefault("PYTHONWARNINGS", "ignore")
    return env


# --------------------------------------------------------------------------
# invocation
# --------------------------------------------------------------------------


def run_process(
    args: list[str],
    stdin: str | None = None,
    timeout: int = 900,
    install: dict | None = None,
) -> tuple[int, str, str]:
    """Run qgis_process with the given args. Returns (returncode, stdout, stderr)."""
    install = install or find_install()
    cmd = [str(install["process"])] + args
    if os.environ.get("QGIS_AGENT_FAST") == "1" and args[:1] != ["plugins"]:
        cmd.insert(1, "--skip-loading-plugins")
    try:
        proc = subprocess.run(
            cmd,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=build_env(install),
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"qgis_process timed out after {timeout}s: {' '.join(cmd[1:])}"
    return proc.returncode, proc.stdout, proc.stderr


def run_gdal_tool(
    tool: str, args: list[str], timeout: int = 300, install: dict | None = None
) -> tuple[int, str, str]:
    install = install or find_install()
    exe = install.get(tool)
    if not exe:  # any binary shipped alongside qgis_process (gdal_translate, gdalsrsinfo, …)
        bindir = install.get("bindir")
        candidate = (Path(bindir) / tool) if bindir else None
        exe = candidate if candidate and candidate.exists() else shutil.which(tool)
    if not exe:
        return 127, "", f"{tool} not available in this QGIS install"
    try:
        proc = subprocess.run(
            [str(exe)] + args,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=build_env(install),
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"{tool} timed out after {timeout}s"
    return proc.returncode, proc.stdout, proc.stderr


# --------------------------------------------------------------------------
# cached algorithm catalogue
# --------------------------------------------------------------------------


def _cache_path(name: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return CACHE_DIR / name


def algorithm_catalogue(refresh: bool = False, install: dict | None = None) -> dict:
    """Parsed `qgis_process list --json`, cached on disk."""
    cache = _cache_path("algorithms.json")
    if not refresh and cache.exists() and (time.time() - cache.stat().st_mtime) < LIST_CACHE_TTL:
        try:
            return json.loads(cache.read_text())
        except (json.JSONDecodeError, OSError):
            pass

    rc, out, err = run_process(["list", "--json"], install=install)
    if rc != 0 or not out.strip():
        if cache.exists():  # stale beats nothing
            return json.loads(cache.read_text())
        raise RuntimeError(f"qgis_process list failed (rc={rc}): {err.strip()[:400]}")
    data = json.loads(out)
    cache.write_text(json.dumps(data))
    return data


def flat_algorithms(catalogue: dict | None = None) -> list[dict]:
    """[{id, name, provider, group, description, tags}] across all providers."""
    catalogue = catalogue or algorithm_catalogue()
    rows: list[dict] = []
    for pid, prov in (catalogue.get("providers") or {}).items():
        if not prov.get("is_active", True):
            continue
        for aid, alg in (prov.get("algorithms") or {}).items():
            rows.append(
                {
                    "id": aid,
                    "name": alg.get("name") or "",
                    "provider": pid,
                    "group": alg.get("group") or "",
                    "description": alg.get("short_description") or "",
                    "tags": alg.get("tags") or [],
                    "deprecated": bool(alg.get("deprecated")),
                }
            )
    rows.sort(key=lambda r: r["id"])
    return rows


def search_algorithms(query: str, rows: list[dict] | None = None, limit: int = 40) -> list[dict]:
    """Token-scored search over id / name / group / tags / description."""
    rows = rows if rows is not None else flat_algorithms()
    terms = [t for t in query.lower().replace(",", " ").split() if t]
    if not terms:
        return rows[:limit]

    scored = []
    for r in rows:
        hay_id = r["id"].lower()
        hay_name = r["name"].lower()
        hay_tags = " ".join(r["tags"]).lower()
        hay_rest = f"{r['group']} {r['description']}".lower()
        score = 0
        for t in terms:
            if t in hay_id:
                score += 10
            if t in hay_name:
                score += 8
            if t in hay_tags:
                score += 4
            if t in hay_rest:
                score += 2
        if score:
            if r["deprecated"]:
                score -= 5
            if r["provider"] == "native":
                score += 3  # prefer the fast, dependency-free provider
            scored.append((score, r))
    scored.sort(key=lambda s: (-s[0], s[1]["id"]))
    return [r for _, r in scored[:limit]]


def version_info(install: dict | None = None) -> dict:
    """QGIS/GDAL/PROJ/GEOS versions, from the (cached) catalogue when possible."""
    try:
        cat = algorithm_catalogue(install=install)
    except Exception:
        cat = {}
    info = {
        "gdal": cat.get("gdal_version", "?"),
        "proj": cat.get("proj_version", "?"),
        "geos": cat.get("geos_version", "?"),
        "qgis": "?",
    }
    cache = _cache_path("version.txt")
    if cache.exists() and (time.time() - cache.stat().st_mtime) < LIST_CACHE_TTL:
        text = cache.read_text()
    else:
        rc, out, _ = run_process(["--version"], install=install)
        text = out if rc == 0 else ""
        if text:
            cache.write_text(text)
    for line in text.splitlines():
        if line.startswith("QGIS ") and "revision" not in line:
            info["qgis"] = line.replace("QGIS ", "").strip()
            break
    return info


# --------------------------------------------------------------------------
# installed plugins and their basemap catalogues
# --------------------------------------------------------------------------


def profile_dirs() -> list[Path]:
    """QGIS user profiles on this machine (QGIS4/QGIS3, all profiles)."""
    roots = [
        HOME / "Library" / "Application Support" / "QGIS",  # macOS
        HOME / ".local" / "share" / "QGIS",  # Linux
        Path(os.environ.get("APPDATA", "")) / "QGIS" if os.environ.get("APPDATA") else None,
    ]
    out: list[Path] = []
    for root in roots:
        if not root or not root.exists():
            continue
        for profiles in sorted(root.glob("QGIS*/profiles/*")):
            if profiles.is_dir():
                out.append(profiles)
    return out


def installed_plugins() -> list[dict]:
    """User-installed plugins with the bits of metadata.txt that matter."""
    plugins: list[dict] = []
    for profile in profile_dirs():
        pdir = profile / "python" / "plugins"
        if not pdir.is_dir():
            continue
        for entry in sorted(pdir.iterdir()):
            meta = entry / "metadata.txt"
            if not entry.is_dir() or not meta.exists():
                continue
            info = {"id": entry.name, "profile": profile.name, "path": entry}
            try:
                for line in meta.read_text(errors="replace").splitlines():
                    key, sep, value = line.partition("=")
                    key = key.strip().lower()
                    if sep and key in ("name", "version", "description", "hasprocessingprovider"):
                        info[key] = value.strip()
            except OSError:
                pass
            info["processing"] = str(info.get("hasprocessingprovider", "")).lower() in ("yes", "true", "1")
            plugins.append(info)
    return plugins


def parse_simple_yaml(text: str):
    """Indent-based parser for the small YAML subset the Basemaps plugin ships.

    Handles nested maps, lists of maps, list of scalars and wrapped values —
    enough for provider catalogues, and it never raises on odd input.
    """
    def unquote(value: str) -> str:
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            return value[1:-1]
        return value

    root: dict = {}
    # frames of [indent, container, holder, key_in_holder]
    stack: list[list] = [[-1, root, None, None]]
    last_scalar: tuple | None = None  # (container, key) for wrapped values

    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()

        is_item = line.startswith("- ") or line == "-"
        while len(stack) > 1:
            top_indent, container, holder, _key = stack[-1]
            if indent > top_indent:
                break
            # YAML allows "- item" at the same indent as the key it belongs to
            if (
                indent == top_indent
                and is_item
                and holder is not None
                and (isinstance(container, list) or (isinstance(container, dict) and not container))
            ):
                break
            stack.pop()
        frame = stack[-1]
        parent = frame[1]

        if is_item:
            if not isinstance(parent, list):
                # a key whose value turns out to be a sequence, not a mapping
                if isinstance(parent, dict) and not parent and frame[2] is not None:
                    parent = []
                    frame[2][frame[3]] = parent
                    frame[1] = parent
                else:
                    continue
            item = line[2:].strip()
            if item and ":" in item and not item.startswith(("http", "//")):
                key, _, value = item.partition(":")
                key = key.strip()
                entry: dict = {}
                parent.append(entry)
                stack.append([indent + 1, entry, None, None])
                if value.strip():
                    entry[key] = unquote(value)
                    last_scalar = (entry, key)
                else:
                    child: dict = {}
                    entry[key] = child
                    stack.append([indent + 2, child, entry, key])
                    last_scalar = None
            elif item:
                parent.append(unquote(item))
                last_scalar = None
            continue

        if ":" in line and not isinstance(parent, list):
            key, _, value = line.partition(":")
            key, value = key.strip(), value.strip()
            if not isinstance(parent, dict):
                continue
            if value:
                parent[key] = unquote(value)
                last_scalar = (parent, key)
            else:
                container: dict = {}
                parent[key] = container
                stack.append([indent, container, parent, key])
                last_scalar = None
        elif last_scalar is not None:  # wrapped continuation of the previous value
            holder, key = last_scalar
            if isinstance(holder.get(key), str):
                holder[key] = f"{holder[key]} {unquote(line)}".strip()

    return root


def _coerce_list(node) -> list:
    if isinstance(node, list):
        return node
    if isinstance(node, dict):
        return [node]
    return []


def basemap_catalogue() -> list[dict]:
    """Basemaps offered by the user's Basemaps plugin (default + custom)."""
    entries: list[dict] = []
    for plugin in installed_plugins():
        if plugin["id"] != "basemaps":
            continue
        for yaml_file in sorted((plugin["path"] / "resources" / "providers").rglob("*.yaml")):
            try:
                data = parse_simple_yaml(yaml_file.read_text(errors="replace"))
            except Exception:
                continue
            custom = yaml_file.parent.name == "user"
            for kind in ("xyz", "wms"):
                for provider, body in (data.get(kind) or {}).items():
                    if not isinstance(body, dict):
                        continue
                    token_param = body.get("token_param")
                    token = body.get("token") or ""
                    for item in _coerce_list(body.get("basemaps")) + _coerce_list(body.get("layers")):
                        if not isinstance(item, dict):
                            continue
                        url = item.get("url") or item.get("resource_url") or body.get("url")
                        name = item.get("name") or item.get("layer_title") or item.get("layer_name")
                        if not url or not name:
                            continue
                        tags = item.get("tags")
                        entries.append(
                            {
                                "provider": provider,
                                "name": name,
                                "url": url,
                                "kind": "xyz" if kind == "xyz" and "{z}" in url else kind,
                                "tags": tags if isinstance(tags, list) else ([tags] if tags else []),
                                "custom": custom,
                                "token_param": token_param,
                                "needs_token": bool(token_param) and not token,
                                "token": token,
                            }
                        )
    return entries


def workspace_root() -> Path:
    ws = Path(os.environ.get("QGIS_AGENT_WORKSPACE", DEFAULT_WORKSPACE)).expanduser()
    ws.mkdir(parents=True, exist_ok=True)
    return ws.resolve()


def inside_workspace(path: Path, ws: Path | None = None) -> bool:
    ws = ws or workspace_root()
    try:
        Path(os.path.abspath(os.path.expanduser(str(path)))).relative_to(ws)
        return True
    except ValueError:
        return False
