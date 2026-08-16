#!/usr/bin/env python3
"""QGIS MCP server — exposes qgis_process (and friends) as MCP tools over stdio.

Zero third-party dependencies: implements the MCP JSON-RPC handshake directly so
it runs under the system python3 with no install step.

Tools (opencode namespaces these as `qgis_<name>`):
    list_algorithms   search the 700+ installed Processing algorithms
    algorithm_help    exact parameter schema for one algorithm
    run_algorithm     execute an algorithm via `qgis_process run <id> -` (JSON stdin)
    inspect_data      CRS / extent / fields / feature count for a layer
    list_workspace    what files exist in the workspace
    read_text_file    read a small text file
    write_text_file   write a text file inside the workspace
    open_in_qgis      open results in the QGIS Desktop GUI
    list_plugins      installed Processing plugin providers
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import qgis_common as qc  # noqa: E402

SERVER_NAME = "qgis"
SERVER_VERSION = "1.0.0"
FALLBACK_PROTOCOL = "2025-06-18"
MAX_TEXT = 60_000

_help_cache: dict[str, dict] = {}


# Tools that only read: never worth interrupting the user for.
READ_ONLY_TOOLS = {
    "list_algorithms", "algorithm_help", "inspect_data", "list_workspace",
    "read_text_file", "list_plugins", "list_basemaps", "check_job",
}


def request_approval(tool: str, args: dict) -> tuple[bool, str]:
    """Ask the app whether this call may proceed.

    The app owns the terminal, so approval happens there; we block on a unix
    socket until it answers. With no socket (a one-shot run, or another MCP
    client) everything is allowed, as before.
    """
    import socket

    path = os.environ.get("QGIS_AGENT_APPROVAL_SOCKET")
    if not path or tool in READ_ONLY_TOOLS:
        return True, ""
    summary = {
        "run_algorithm": lambda a: f"run {a.get('algorithm', '?')}",
        "delete_files": lambda a: "delete " + ", ".join(Path(str(x)).name for x in (a.get("paths") or [])[:4]),
        "write_text_file": lambda a: f"write {Path(str(a.get('path', ''))).name}",
        "style_layer": lambda a: f"style {Path(str(a.get('layer', ''))).name}",
        "make_project": lambda a: "open a project in QGIS Desktop",
        "open_in_qgis": lambda a: "open " + ", ".join(Path(str(x)).name for x in (a.get("paths") or [])[:4]),
        "add_basemap": lambda a: f"add basemap {a.get('basemap', '')}",
        "enable_plugin": lambda a: f"load plugin {a.get('plugin', '')}",
    }.get(tool, lambda a: tool)(args)

    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(600)
        client.connect(path)
        client.sendall(json.dumps({"tool": tool, "summary": summary}).encode() + b"\n")
        answer = b""
        while not answer.endswith(b"\n"):
            chunk = client.recv(1024)
            if not chunk:
                break
            answer += chunk
        client.close()
        reply = json.loads(answer.decode() or "{}")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        log(f"approval channel unavailable ({exc}); allowing {tool}")
        return True, ""
    if reply.get("decision") == "deny":
        return False, reply.get("reason") or "the user declined this action"
    return True, ""


def log(msg: str) -> None:
    print(f"[qgis-mcp] {msg}", file=sys.stderr, flush=True)


def ws() -> Path:
    return qc.workspace_root()


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def clip(text: str, limit: int = MAX_TEXT) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated, {len(text) - limit} more chars]"


def resolve_path(value: str, must_exist: bool = False) -> str:
    """Resolve a possibly-relative path against the workspace.

    Keeps QGIS layer suffixes (``file.gpkg|layername=roads``) intact.
    """
    base, sep, suffix = value.partition("|")
    p = Path(os.path.expanduser(base))
    if not p.is_absolute():
        candidate = (ws() / base).resolve()
        if candidate.exists() or not must_exist:
            p = candidate
    return f"{p}{sep}{suffix}"


def epsg_from_wkt(wkt: str) -> str:
    m = re.findall(r'ID\s*\[\s*"(EPSG)"\s*,\s*(\d+)', wkt or "")
    if m:
        return f"EPSG:{m[-1][1]}"
    m2 = re.search(r'AUTHORITY\s*\[\s*"EPSG"\s*,\s*"(\d+)"\s*\]\s*\]\s*$', wkt or "")
    if m2:
        return f"EPSG:{m2.group(1)}"
    m3 = re.match(r'\s*\w+\[\s*"([^"]+)"', wkt or "")
    return m3.group(1) if m3 else "unknown"


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n}B"


def quick_vector_summary(path: str) -> str:
    """One-line feature-count summary, used to verify algorithm outputs."""
    rc, out, _ = qc.run_gdal_tool("ogrinfo", ["-json", "-so", "-al", path], timeout=120)
    if rc != 0:
        return ""
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return ""
    bits = []
    for layer in data.get("layers", [])[:5]:
        gtype = ""
        gf = layer.get("geometryFields") or []
        if gf:
            gtype = gf[0].get("type", "")
        bits.append(
            f"{layer.get('name')} ({layer.get('featureCount', '?')} features, {gtype or 'no geometry'})"
        )
    return "; ".join(bits)


# --------------------------------------------------------------------------
# tools
# --------------------------------------------------------------------------


def tool_list_algorithms(args: dict) -> str:
    query = (args.get("query") or "").strip()
    provider = (args.get("provider") or "").strip()
    # Kept deliberately small: this output stays in the conversation and is
    # re-sent to the model on every later step of the turn.
    limit = max(1, min(int(args.get("limit") or 15), 60))

    rows = qc.flat_algorithms()
    if provider:
        rows = [r for r in rows if r["provider"] == provider]
    hits = qc.search_algorithms(query, rows, limit=limit) if query else rows[:limit]

    if not hits:
        avail = sorted({r["provider"] for r in qc.flat_algorithms()})
        return (
            f"No algorithms matched {query!r}"
            + (f" in provider {provider!r}" if provider else "")
            + f".\nTry broader/other wording. Providers: {', '.join(avail)}"
        )

    lines = [f"{len(hits)} match(es) for {query!r}" if query else f"first {len(hits)} algorithms"]
    for r in hits:
        flag = " [DEPRECATED]" if r["deprecated"] else ""
        desc = r["description"].split(".")[0][:70]
        lines.append(f"  {r['id']:<40} {r['name']}{flag} — {desc}")
    lines.append("Call qgis_algorithm_help on the chosen id before running it.")
    return "\n".join(lines)


def get_help(algorithm: str) -> dict:
    if algorithm in _help_cache:
        return _help_cache[algorithm]
    rc, out, err = qc.run_process(["help", algorithm, "--json"])
    if rc != 0 or not out.strip():
        raise RuntimeError(
            f"No help for {algorithm!r} (rc={rc}). {err.strip()[:300]}\n"
            "Check the id with qgis_list_algorithms — ids look like 'native:buffer'."
        )
    data = json.loads(out)
    _help_cache[algorithm] = data
    return data


def summarise_param(name: str, p: dict) -> list[str]:
    t = p.get("type") or {}
    raw = p.get("raw_definition") or {}
    kind = t.get("id", "?")
    default = p.get("default_value")
    if p.get("optional"):
        req = "optional"
    elif default in (None, ""):
        req = "REQUIRED"
    else:
        req = "has a default, pass only to override"
    if p.get("is_destination"):
        req = "OUTPUT DESTINATION" + ("" if default in (None, "") else f", {req}")
    # One line per parameter where possible — this output is re-sent to the
    # model on every subsequent step, so verbosity here is paid for repeatedly.
    bits = [f"({req})"]
    if p.get("description"):
        bits.append(p["description"][:80])
    if default not in (None, ""):
        bits.append(f"default {json.dumps(default)}")
    if raw.get("parent"):
        bits.append(f"of layer {raw['parent']}")
    lines = [f"  {name} <{kind}> " + " · ".join(bits)]
    if p.get("available_options"):
        opts = ", ".join(
            f"{k}={v}" for k, v in sorted(p["available_options"].items(), key=lambda kv: int(kv[0]))
        )
        multi = " (comma-separate for multiple)" if raw.get("allow_multiple") else ""
        lines.append(f"      values: {opts[:400]}{multi}")
    if kind in ("crs", "expression", "field", "multilayer", "matrix", "range", "coordinateoperation"):
        accept = t.get("acceptable_values") or []
        if accept:
            lines.append("      accepts: " + " | ".join(str(a) for a in accept[:3])[:200])
    return lines


def tool_algorithm_help(args: dict) -> str:
    algorithm = (args.get("algorithm") or "").strip()
    if not algorithm:
        return "ERROR: 'algorithm' is required, e.g. 'native:buffer'."
    data = get_help(algorithm)
    det = data.get("algorithm_details", {})
    params = data.get("parameters", {}) or {}
    outputs = data.get("outputs", {}) or {}

    lines = [
        f"{det.get('id')} — {det.get('name')}  [group: {det.get('group')}]",
        det.get("short_description", ""),
    ]
    if det.get("deprecated"):
        lines.append("!! DEPRECATED — prefer a newer algorithm if one exists.")
    if det.get("has_known_issues"):
        lines.append("!! This algorithm has known issues.")
    if det.get("requires_matching_crs"):
        lines.append("!! All input layers must share the same CRS — reproject first if they differ.")

    required = {k: v for k, v in params.items() if not v.get("optional")}
    optional = {k: v for k, v in params.items() if v.get("optional")}

    lines.append("\nPARAMETERS (names are case-sensitive, always UPPERCASE):")
    for name in sorted(required):
        lines += summarise_param(name, required[name])
    if optional:
        lines.append("\n  -- optional --")
        for name in sorted(optional):
            lines += summarise_param(name, optional[name])

    if outputs:
        lines.append("\nOUTPUTS returned by the run:")
        for name, o in sorted(outputs.items()):
            lines.append(f"  {name} <{o.get('type')}> — {o.get('description', '')}")

    essential = {
        k: v
        for k, v in required.items()
        if v.get("is_destination") or v.get("default_value") in (None, "")
    }
    example = {k: "…" for k in sorted(essential or required)}
    lines.append(
        "\nExample call:\n"
        + json.dumps({"algorithm": det.get("id"), "inputs": example}, indent=2)
    )
    return clip("\n".join(l for l in lines if l is not None))


TEMP_EXTENSIONS = {
    "sink": "gpkg",
    "vectorDestination": "gpkg",
    "rasterDestination": "tif",
    "pointCloudDestination": "copc.laz",
    "vectorTileDestination": "mbtiles",
    "fileDestination": "txt",
}

MEMORY_LAYER_RE = re.compile(r"^[A-Za-z][\w]*_[0-9a-fA-F]{8}[\w]*$")


def materialise_temp(algorithm: str, param: str, spec: dict) -> Path:
    """Turn TEMPORARY_OUTPUT into a real file path inside the workspace.

    qgis_process runs one algorithm per process, so an in-memory temporary layer
    cannot be handed to the next step — it has to land on disk.
    """
    kind = (spec.get("type") or {}).get("id", "sink")
    outdir = ws() / "_intermediate"
    outdir.mkdir(parents=True, exist_ok=True)
    if kind == "folderDestination":
        p = outdir / f"{algorithm.replace(':', '_')}_{param.lower()}_{int(time.time())}"
        p.mkdir(parents=True, exist_ok=True)
        return p
    ext = TEMP_EXTENSIONS.get(kind, "gpkg")
    stamp = time.strftime("%H%M%S")
    base = f"{algorithm.replace(':', '_')}_{param.lower()}_{stamp}"
    p = outdir / f"{base}.{ext}"
    n = 1
    while p.exists():
        p = outdir / f"{base}_{n}.{ext}"
        n += 1
    return p


MCP_CALL_BUDGET = 45  # opencode gives an MCP tool call 60s; stay well inside it
_jobs: dict[str, dict] = {}


def _start_job(algorithm: str, payload: dict) -> str:
    import threading

    job_id = f"job{len(_jobs) + 1}_{int(time.time()) % 100000}"
    job = {"algorithm": algorithm, "started": time.time(), "done": False, "result": None}
    _jobs[job_id] = job

    def worker():
        job["result"] = qc.run_process(["run", algorithm, "-"], stdin=json.dumps(payload), timeout=3600)
        job["done"] = True

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    job["thread"] = thread
    return job_id


def _await_job(job_id: str, budget: float) -> tuple[bool, tuple | None]:
    job = _jobs.get(job_id)
    if job is None:
        return True, None
    job["thread"].join(timeout=budget)
    return job["done"], job.get("result")


def tool_check_job(args: dict) -> str:
    job_id = (args.get("job_id") or "").strip()
    job = _jobs.get(job_id)
    if not job:
        return f"ERROR: no job called {job_id!r}. Jobs are listed in the run that started them."
    done, result = _await_job(job_id, MCP_CALL_BUDGET)
    elapsed = int(time.time() - job["started"])
    if not done:
        return (
            f"STILL RUNNING: {job['algorithm']} has been going for {elapsed}s. "
            f"Call qgis_check_job with job_id={job_id} again to keep waiting, and tell the user "
            "what you are waiting for if this is the second or third check."
        )
    _jobs.pop(job_id, None)
    return format_run_result(job["algorithm"], result, job.get("destinations", []),
                             job.get("materialised", []), job.get("resolved", {}), elapsed)


def format_run_result(algorithm, result, destinations, materialised, resolved, elapsed=0) -> str:
    rc, out, err = result
    if rc == 124:
        return (
            f"FAILED: {algorithm} timed out after {elapsed}s.\n"
            "Something in this run is far too heavy — most often a global XYZ basemap, which is "
            "billions of pixels at full zoom. Clip to a small extent first, or rebuild the basemap "
            "with a lower max_zoom."
        )
    if rc != 0 or not out.strip().startswith("{"):
        detail = (out + "\n" + err).strip()
        return clip(
            f"FAILED: {algorithm} (exit {rc})\n"
            f"inputs sent: {json.dumps(resolved, default=str)[:1200]}\n\n"
            f"{detail[:3000]}\n\n"
            "Recovery hints: re-read qgis_algorithm_help for exact parameter names/types; "
            "confirm input layers exist with qgis_inspect_data; check CRS match; "
            "enum values are integers; field names are case-sensitive.",
            16_000,
        )
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return clip(f"Completed but output was not JSON:\n{out}", 16_000)

    results = data.get("results") or {}
    lines = [f"OK: {algorithm} completed" + (f" in {elapsed}s." if elapsed else ".")]
    for key, path in materialised:
        lines.append(
            f"note: TEMPORARY_OUTPUT for {key} was written to {path} — "
            "use that exact path if a later step needs this layer."
        )
    if results:
        lines.append("results:")
        for k, v in results.items():
            lines.append(f"  {k} = {json.dumps(v, default=str)[:400]}")

    checked = 0
    for key, path in destinations:
        if checked >= 3:
            break
        p = Path(path)
        if p.exists():
            summary = quick_vector_summary(str(p))
            lines.append(f"verified {key}: {p} ({human_size(p.stat().st_size)})" + (f" — {summary}" if summary else ""))
            checked += 1
        else:
            lines.append(f"WARNING: expected output {key} at {p} was not created.")

    logtext = data.get("log")
    if logtext:
        lines.append(f"log: {json.dumps(logtext, default=str)[:1200]}")
    if err.strip():
        warn = "\n".join(l for l in err.strip().splitlines() if "GDAL_DATA" not in l)[:600]
        if warn:
            lines.append(f"stderr: {warn}")
    return clip("\n".join(lines), 16_000)


def tool_run_algorithm(args: dict) -> str:
    algorithm = (args.get("algorithm") or "").strip()
    inputs = args.get("inputs")
    if not algorithm:
        return "ERROR: 'algorithm' is required."
    if not isinstance(inputs, dict):
        return "ERROR: 'inputs' must be an object of PARAMETER=value pairs (uppercase keys)."

    try:
        helpdata = get_help(algorithm)
    except Exception as exc:  # unknown id — fail fast with a hint
        return f"ERROR: {exc}"

    schema = helpdata.get("parameters", {}) or {}
    unknown = [k for k in inputs if k not in schema]
    if unknown:
        return (
            f"ERROR: unknown parameter(s) for {algorithm}: {', '.join(sorted(unknown))}\n"
            f"Valid parameters: {', '.join(sorted(schema))}\n"
            "Call qgis_algorithm_help first and copy the names exactly."
        )

    workspace = ws()
    resolved: dict[str, object] = {}
    destinations: list[tuple[str, str]] = []
    materialised: list[tuple[str, str]] = []

    for key, value in inputs.items():
        spec = schema.get(key, {})
        is_dest = bool(spec.get("is_destination"))
        if isinstance(value, str) and value.strip():
            v = value.strip()
            if is_dest:
                if v.upper() == "TEMPORARY_OUTPUT":
                    # Every run is its own qgis_process; an in-memory temporary
                    # layer would vanish and could not be chained. Give it a real
                    # file in the workspace instead and report where it went.
                    full = str(materialise_temp(algorithm, key, spec))
                    resolved[key] = full
                    destinations.append((key, full))
                    materialised.append((key, full))
                    continue
                if v.lower().startswith(("memory:", "ogr:", "postgres:", "postgresql:")):
                    resolved[key] = v
                    continue
                full = resolve_path(v)
                if not qc.inside_workspace(Path(full.partition("|")[0])):
                    return (
                        f"ERROR: output {key}={v!r} is outside the workspace.\n"
                        f"Write outputs under {workspace} (relative paths are resolved there), "
                        "or use TEMPORARY_OUTPUT for intermediate results."
                    )
                Path(full.partition("|")[0]).parent.mkdir(parents=True, exist_ok=True)
                resolved[key] = full
                destinations.append((key, full.partition("|")[0]))
                continue
            # non-destination: substitute a path only when it really resolves to a file,
            # so values like "EPSG:4326" or "field:POP" are passed through untouched
            cand = resolve_path(v, must_exist=True)
            if Path(cand.partition("|")[0]).exists():
                resolved[key] = cand
                continue
            layerish = (spec.get("type") or {}).get("id", "") in (
                "source", "layer", "vector", "raster", "multilayer", "mesh", "pointcloud",
            )
            if layerish and MEMORY_LAYER_RE.match(v) and not Path(v).suffix:
                return (
                    f"ERROR: {key}={v!r} looks like an in-memory layer name from a previous run.\n"
                    "Each run is a separate qgis_process, so layers only survive as files. "
                    "Re-run the step that produced it with a real OUTPUT path in the workspace, "
                    "then pass that path here."
                )
            resolved[key] = v
        elif isinstance(value, list):
            out_list = []
            for item in value:
                if isinstance(item, str) and ("/" in item or Path(item).suffix):
                    cand = resolve_path(item, must_exist=True)
                    out_list.append(cand if Path(cand.partition("|")[0]).exists() else item)
                else:
                    out_list.append(item)
            resolved[key] = out_list
        else:
            resolved[key] = value

    payload: dict[str, object] = {"inputs": resolved}
    for extra in ("ellipsoid", "distance_units", "area_units"):
        if args.get(extra):
            payload[extra] = args[extra]
    if args.get("project_path"):
        payload["project_path"] = resolve_path(str(args["project_path"]), must_exist=True)

    job_id = _start_job(algorithm, payload)
    _jobs[job_id].update({"destinations": destinations, "materialised": materialised, "resolved": resolved})
    done, result = _await_job(job_id, MCP_CALL_BUDGET)
    elapsed = int(time.time() - _jobs[job_id]["started"]) if job_id in _jobs else 0
    if not done:
        return (
            f"STILL RUNNING: {algorithm} has been going for {elapsed}s and is continuing in the "
            f"background (job_id={job_id}).\n"
            f"Call qgis_check_job with job_id={job_id} to wait for it — do NOT start the same run "
            "again, and do not end your turn here.\n"
            "If it is a raster operation on a basemap, it is probably far too heavy: cancel it by "
            "clipping to a small extent instead, or rebuild the basemap with a lower max_zoom."
        )
    _jobs.pop(job_id, None)
    return format_run_result(algorithm, result, destinations, materialised, resolved, elapsed)


def tool_inspect_data(args: dict) -> str:
    raw = (args.get("path") or "").strip()
    if not raw:
        return "ERROR: 'path' is required."
    path = resolve_path(raw, must_exist=True)
    base = path.partition("|")[0]
    if not Path(base).exists():
        return (
            f"ERROR: {base} does not exist.\n"
            "Use qgis_list_workspace to see available files, or give an absolute path."
        )

    rc, out, err = qc.run_gdal_tool("ogrinfo", ["-json", "-so", "-al", path], timeout=300)
    if rc == 0 and out.strip().startswith("{"):
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            data = None
        if data and data.get("layers"):
            lines = [
                f"VECTOR {base}",
                f"driver: {data.get('driverShortName')}  size: {human_size(Path(base).stat().st_size)}",
            ]
            wanted = args.get("layer")
            for layer in data.get("layers", []):
                if wanted and layer.get("name") != wanted:
                    continue
                gf = (layer.get("geometryFields") or [{}])[0]
                crs = epsg_from_wkt((gf.get("coordinateSystem") or {}).get("wkt", ""))
                ext = gf.get("extent") or layer.get("extent")
                lines.append(f"\nlayer: {layer.get('name')}")
                lines.append(f"  geometry: {gf.get('type', 'none')}   features: {layer.get('featureCount', '?')}")
                lines.append(f"  CRS: {crs}")
                if ext:
                    lines.append(f"  extent: {json.dumps(ext)}")
                fields = layer.get("fields") or []
                if fields:
                    lines.append("  fields:")
                    for f in fields[:60]:
                        lines.append(f"    {f.get('name')} : {f.get('type')}")
                    if len(fields) > 60:
                        lines.append(f"    … {len(fields) - 60} more")
            return clip("\n".join(lines))

    rc2, out2, err2 = qc.run_gdal_tool("gdalinfo", ["-json", base], timeout=300)
    if rc2 == 0 and out2.strip().startswith("{"):
        d = json.loads(out2)
        size = d.get("size") or []
        crs = epsg_from_wkt((d.get("coordinateSystem") or {}).get("wkt", ""))
        lines = [
            f"RASTER {base}",
            f"driver: {d.get('driverShortName')}  size: {size[0] if size else '?'} x {size[1] if len(size) > 1 else '?'} px",
            f"CRS: {crs}",
            f"corners: {json.dumps(d.get('cornerCoordinates'))}",
        ]
        gt = d.get("geoTransform")
        if gt and len(gt) >= 6:
            lines.append(f"pixel size: {gt[1]} x {gt[5]}")
        for b in d.get("bands", [])[:12]:
            lines.append(
                f"  band {b.get('band')}: {b.get('type')} "
                f"nodata={b.get('noDataValue')} interp={b.get('colorInterpretation')}"
            )
        return clip("\n".join(lines))

    return clip(
        f"ERROR: could not read {base} as vector or raster.\n"
        f"ogrinfo: {(err or out).strip()[:600]}\ngdalinfo: {(err2 or out2).strip()[:600]}"
    )


def tool_list_workspace(args: dict) -> str:
    root = ws()
    sub = (args.get("subdir") or "").strip()
    target = (root / sub).resolve() if sub else root
    if not qc.inside_workspace(target):
        return f"ERROR: {target} is outside the workspace {root}."
    if not target.exists():
        return f"{target} does not exist yet."

    spatial = {
        ".gpkg", ".shp", ".geojson", ".json", ".kml", ".gml", ".csv", ".tif", ".tiff",
        ".vrt", ".asc", ".img", ".nc", ".las", ".laz", ".copc", ".fgb", ".parquet",
        ".qgs", ".qgz", ".model3", ".gpx", ".dxf", ".sqlite", ".mbtiles",
    }
    rows: list[str] = []
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = [d for d in sorted(dirnames) if not d.startswith(".")][:50]
        depth = len(Path(dirpath).relative_to(target).parts)
        if depth > 3:
            dirnames[:] = []
            continue
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            fp = Path(dirpath) / fn
            try:
                size = human_size(fp.stat().st_size)
            except OSError:
                continue
            mark = "*" if fp.suffix.lower() in spatial else " "
            rows.append(f" {mark} {fp.relative_to(root)}  ({size})")
            if len(rows) >= 300:
                break
        if len(rows) >= 300:
            rows.append("   … truncated")
            break
    if not rows:
        return f"workspace {root} is empty."
    return f"workspace {root}\n(* = spatial data)\n" + "\n".join(rows)


def tool_read_text_file(args: dict) -> str:
    raw = (args.get("path") or "").strip()
    if not raw:
        return "ERROR: 'path' is required."
    p = Path(resolve_path(raw, must_exist=True).partition("|")[0])
    if not p.exists():
        return f"ERROR: {p} does not exist."
    limit = max(1, min(int(args.get("max_bytes") or 40000), MAX_TEXT))
    try:
        data = p.read_bytes()[:limit]
        return f"{p}\n---\n" + data.decode("utf-8", errors="replace")
    except OSError as exc:
        return f"ERROR reading {p}: {exc}"


def tool_write_text_file(args: dict) -> str:
    raw = (args.get("path") or "").strip()
    content = args.get("content")
    if not raw or content is None:
        return "ERROR: 'path' and 'content' are required."
    if len(content) > 1_000_000:
        return "ERROR: refusing to write more than 1MB of text."
    p = Path(resolve_path(raw).partition("|")[0])
    if not qc.inside_workspace(p):
        return f"ERROR: {p} is outside the workspace {ws()}. Write inside the workspace only."
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    return f"wrote {p} ({human_size(p.stat().st_size)})"


DELETABLE_SUFFIXES = {
    ".gpkg", ".shp", ".shx", ".dbf", ".prj", ".cpg", ".qix", ".sbn", ".sbx",
    ".geojson", ".json", ".csv", ".tif", ".tiff", ".vrt", ".xml", ".asc", ".img",
    ".gml", ".kml", ".fgb", ".parquet", ".qml", ".qlr", ".aux", ".ovr", ".tfw",
}


def tool_delete_files(args: dict) -> str:
    """Remove superseded outputs so the workspace and the QGIS canvas stay clean."""
    paths = args.get("paths") or []
    if isinstance(paths, str):
        paths = [paths]
    if not paths:
        return "ERROR: 'paths' is required."

    removed, refused = [], []
    for raw in paths:
        p = Path(resolve_path(str(raw)).partition("|")[0])
        if not qc.inside_workspace(p):
            refused.append(f"{p} — outside the workspace")
            continue
        if p.is_dir():
            if p.name != "_intermediate":
                refused.append(f"{p} — directories other than _intermediate are never deleted")
                continue
            n = sum(1 for _ in p.rglob("*"))
            shutil.rmtree(p, ignore_errors=True)
            removed.append(f"{p}/ ({n} files)")
            continue
        if not p.exists():
            refused.append(f"{p} — does not exist")
            continue
        if p.suffix.lower() not in DELETABLE_SUFFIXES:
            refused.append(f"{p} — not a data file this tool will remove")
            continue
        try:
            size = human_size(p.stat().st_size)
            p.unlink()
            removed.append(f"{p} ({size})")
            for side in (".aux.xml", "-journal", "-wal"):  # sidecars GDAL leaves behind
                extra = Path(str(p) + side)
                if extra.exists():
                    extra.unlink()
        except OSError as exc:
            refused.append(f"{p} — {exc}")

    lines = []
    if removed:
        lines.append("deleted:")
        lines += [f"  {r}" for r in removed]
    if refused:
        lines.append("not deleted:")
        lines += [f"  {r}" for r in refused]
    return ("ERROR: nothing was deleted.\n" if not removed else "") + "\n".join(lines)


def layer_metadata(path: str) -> dict:
    """kind / crs / extent / layer name for a data file, via ogrinfo then gdalinfo."""
    base = path.partition("|")[0]
    rc, out, _ = qc.run_gdal_tool("ogrinfo", ["-json", "-so", "-al", path], timeout=180)
    if rc == 0 and out.strip().startswith("{"):
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            data = {}
        layers = data.get("layers") or []
        wanted = path.partition("layername=")[2] if "layername=" in path else None
        for layer in layers:
            if wanted and layer.get("name") != wanted:
                continue
            gf = (layer.get("geometryFields") or [{}])[0]
            geom = (gf.get("type") or "Unknown").replace("Multi", "").replace("3D ", "")
            geom = {"Point": "Point", "LineString": "Line", "Polygon": "Polygon"}.get(geom, "Unknown")
            crs = epsg_from_wkt((gf.get("coordinateSystem") or {}).get("wkt", ""))
            ext = gf.get("extent") or layer.get("extent")
            internal = layer.get("name") or ""
            generic = internal.lower() in ("contour", "output", "layer", "features", "result", "out")
            name = internal if (len(layers) > 1 and not generic) else Path(base).stem
            return {
                "kind": "vector",
                "geometry": geom,
                "crs": crs,
                "extent": ext,
                "name": name,
                "source": path if "layername=" in path or base.lower().endswith((".shp", ".geojson", ".json", ".gml", ".kml", ".csv"))
                          else f"{base}|layername={internal}" if internal else path,
                "provider": "ogr",
            }
    rc2, out2, _ = qc.run_gdal_tool("gdalinfo", ["-json", base], timeout=180)
    if rc2 == 0 and out2.strip().startswith("{"):
        d = json.loads(out2)
        corners = d.get("cornerCoordinates") or {}
        ul, lr = corners.get("upperLeft"), corners.get("lowerRight")
        extent = [min(ul[0], lr[0]), min(ul[1], lr[1]), max(ul[0], lr[0]), max(ul[1], lr[1])] if ul and lr else None
        return {
            "kind": "raster",
            "geometry": "",
            "crs": epsg_from_wkt((d.get("coordinateSystem") or {}).get("wkt", "")),
            "extent": extent,
            "name": Path(base).stem,
            "source": base,
            "provider": "gdal",
        }
    return {}


_crs_cache: dict[str, str] = {}


def crs_block(authid: str, indent: str = "      ") -> str:
    """A <spatialrefsys> QGIS will actually accept.

    An authid on its own is not enough — QGIS loads the layer with an invalid
    CRS, which puts layers in unrelated coordinate spaces on the canvas.
    """
    authid = (authid or "EPSG:4326").strip()
    if authid in _crs_cache:
        return _crs_cache[authid].replace("\n      ", "\n" + indent)

    wkt = proj4 = ""
    rc, out, _ = qc.run_gdal_tool("gdalsrsinfo", ["-o", "wkt1", "--single-line", authid], timeout=60)
    if rc == 0:
        wkt = out.strip()
    rc, out, _ = qc.run_gdal_tool("gdalsrsinfo", ["-o", "proj4", "--single-line", authid], timeout=60)
    if rc == 0:
        proj4 = out.strip()
    srid = authid.split(":")[-1] if ":" in authid else ""
    geographic = "true" if "GEOGCS" in wkt[:8] or wkt.startswith("GEOGCRS") else "false"
    description = ""
    if wkt:
        first = wkt.split('"')
        description = first[1] if len(first) > 1 else authid

    block = (
        "      <spatialrefsys nativeFormat=\"Wkt\">\n"
        f"        <wkt>{xml_escape(wkt)}</wkt>\n"
        f"        <proj4>{xml_escape(proj4)}</proj4>\n"
        f"        <srsid>{srid}</srsid>\n"
        f"        <srid>{srid}</srid>\n"
        f"        <authid>{xml_escape(authid)}</authid>\n"
        f"        <description>{xml_escape(description or authid)}</description>\n"
        f"        <geographicflag>{geographic}</geographicflag>\n"
        "      </spatialrefsys>"
    )
    _crs_cache[authid] = block
    return block.replace("\n      ", "\n" + indent)


def xml_escape(text: str) -> str:
    return (
        str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def hex_to_rgba(colour: str, opacity: float = 1.0) -> str:
    """'#B15928' -> '177,89,40,255' (the form .qml files want)."""
    text = str(colour).strip().lstrip("#")
    if "," in colour:  # already r,g,b(,a)
        parts = [p.strip() for p in colour.split(",")]
        while len(parts) < 4:
            parts.append("255")
        return ",".join(parts[:4])
    if len(text) == 3:
        text = "".join(c * 2 for c in text)
    if len(text) != 6:
        raise ValueError(f"{colour!r} is not a hex colour like #B15928")
    r, g, b = (int(text[i : i + 2], 16) for i in (0, 2, 4))
    return f"{r},{g},{b},{int(max(0.0, min(1.0, opacity)) * 255)}"


RASTER_QML = """<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>
<qgis version="{qgis_version}" styleCategories="Symbology" maxScale="0" minScale="1e+08">
  <pipe>
    <rasterrenderer type="singlebandpseudocolor" band="{band}" opacity="{opacity}"
                    classificationMin="{vmin}" classificationMax="{vmax}" alphaBand="-1" nodataColor="">
      <rastershader>
        <colorrampshader colorRampType="{ramp_type}" classificationMode="1" clip="0"
                         minimumValue="{vmin}" maximumValue="{vmax}" labelPrecision="2">
{items}
        </colorrampshader>
      </rastershader>
    </rasterrenderer>
    <blendMode>{blend}</blendMode>
  </pipe>
  <blendMode>{blend}</blendMode>
</qgis>
"""

BLEND_MODES = {"normal": 0, "lighten": 1, "screen": 2, "dodge": 3, "addition": 4,
               "darken": 5, "multiply": 6, "burn": 7, "overlay": 8, "soft-light": 9,
               "hard-light": 10, "difference": 11, "subtract": 12}


def band_range(path: Path, band: int = 1) -> tuple[float, float]:
    rc, out, _ = qc.run_gdal_tool("gdalinfo", ["-json", "-mm", str(path)], timeout=300)
    try:
        bands = json.loads(out).get("bands") or []
        info = bands[band - 1]
        lo, hi = info.get("computedMin"), info.get("computedMax")
        if lo is not None and hi is not None:
            return float(lo), float(hi)
    except (json.JSONDecodeError, IndexError, TypeError, ValueError):
        pass
    return 0.0, 255.0


def style_raster(path: Path, args: dict) -> str:
    """Colour a raster: an exact value map (masks, classes) or an interpolated ramp."""
    band = int(args.get("band") or 1)
    opacity = max(0.0, min(1.0, float(args.get("opacity") or 1.0)))
    blend = BLEND_MODES.get(str(args.get("blend_mode") or "normal").lower(), 0)

    values = args.get("values")          # {"1": "#E31A1C"} — exact match, rest transparent
    ramp = args.get("ramp") or ([args.get("colour") or args.get("color")] if args.get("colour") or args.get("color") else None)
    items, ramp_type = [], "INTERPOLATED"

    if values:
        ramp_type = "EXACT"
        try:
            pairs = sorted(((float(k), v) for k, v in values.items()), key=lambda kv: kv[0])
        except (TypeError, ValueError):
            return "ERROR: 'values' must map raster values to colours, e.g. {\"1\": \"#E31A1C\"}."
        vmin, vmax = pairs[0][0], pairs[-1][0]
        for value, colour in pairs:
            try:
                rgba = hex_to_rgba(colour, 1.0)
            except ValueError as exc:
                return f"ERROR: {exc}"
            r, g, b, a = rgba.split(",")
            items.append(
                f'          <item value="{value}" color="#{int(r):02x}{int(g):02x}{int(b):02x}"'
                f' alpha="{a}" label="{value:g}"/>'
            )
        # everything not listed stays invisible
        items.insert(0, f'          <item value="{vmin - 1}" color="#000000" alpha="0" label=""/>')
    elif ramp:
        vmin, vmax = band_range(path, band)
        if args.get("min") is not None:
            vmin = float(args["min"])
        if args.get("max") is not None:
            vmax = float(args["max"])
        colours = ramp if isinstance(ramp, list) else [ramp]
        if len(colours) == 1:
            colours = ["#000000", colours[0]]  # dark → colour, never white → white
        if len({c.strip().lower() for c in colours}) == 1:
            return (
                "ERROR: every stop in that ramp is the same colour, so the layer would render "
                "flat and blending it would do nothing. For a hillshade, call this with no "
                "'ramp' or 'values' at all — you get the correct black-to-white grey renderer, "
                "and can still set opacity and blend_mode."
            )
        step = (vmax - vmin) / max(1, len(colours) - 1)
        for i, colour in enumerate(colours):
            try:
                rgba = hex_to_rgba(colour, 1.0)
            except ValueError as exc:
                return f"ERROR: {exc}"
            r, g, b, a = rgba.split(",")
            value = vmin + i * step
            items.append(
                f'          <item value="{value}" color="#{int(r):02x}{int(g):02x}{int(b):02x}"'
                f' alpha="255" label="{value:.1f}"/>'
            )
    else:
        # No colours asked for: a plain grey renderer, which is what a hillshade
        # wants. This is the correct way to set only opacity and blend mode.
        vmin, vmax = band_range(path, band)
        items = [
            f'          <item value="{vmin}" color="#000000" alpha="255" label="{vmin:.1f}"/>',
            f'          <item value="{vmax}" color="#ffffff" alpha="255" label="{vmax:.1f}"/>',
        ]

    qml = RASTER_QML.format(
        qgis_version=qc.version_info().get("qgis", "3.40.0").split(" ")[0],
        band=band, opacity=opacity, vmin=vmin, vmax=vmax, ramp_type=ramp_type,
        items="\n".join(items), blend=blend,
    )
    qml_path = path.with_suffix(".qml")
    qml_path.write_text(qml)

    kind = "exact value map" if values else f"ramp across {vmin:.1f}–{vmax:.1f}"
    return (
        f"OK: wrote {qml_path}\n"
        f"  raster symbology — {kind}, opacity {opacity}"
        + (f", blend {args.get('blend_mode')}" if blend else "")
        + "\n  Values you did not list render transparent, so a mask sits cleanly over a hillshade.\n"
        "  QGIS applies this when the layer is added (qgis_make_project)."
    )


LABEL_QML = """
  <labeling type="simple">
    <settings calloutType="simple">
      <text-style fontFamily="Helvetica" fontSize="{size}" fontSizeUnit="Point" textColor="{colour}"
                  fontWeight="50" fontItalic="0" textOpacity="1" allowHtml="0" multilineHeight="1"
                  fieldName="{field}" isExpression="0" blendMode="0" namedStyle="Regular"
                  capitalization="0" fontUnderline="0" fontStrikeout="0" fontKerning="1"
                  forcedBold="0" forcedItalic="0" legendString="Aa">
        <text-buffer bufferDraw="{halo}" bufferSize="1" bufferSizeUnits="MM" bufferOpacity="1"
                     bufferColor="255,255,255,255" bufferJoinStyle="128" bufferNoFill="1"/>
        <text-mask maskEnabled="0"/>
        <background shapeDraw="0"/>
        <shadow shadowDraw="0"/>
      </text-style>
      <text-format plussign="0" addDirectionSymbol="0" formatNumbers="0" decimals="0"
                   multilineAlign="3" wrapChar="" autoWrapLength="0" useMaxLineLengthForAutoWrap="1"/>
      <placement placement="{placement}" placementFlags="10" dist="1" distUnits="MM"
                 repeatDistance="120" repeatDistanceUnits="MM" overrunDistance="0"
                 lineAnchorPercent="0.5" lineAnchorType="0" maxCurvedCharAngleIn="25"
                 maxCurvedCharAngleOut="-25" centroidWhole="0" preserveRotation="1"
                 rotationAngle="0" quadOffset="4" xOffset="0" yOffset="0" offsetType="0"
                 priority="5" allowDegraded="0" overlapHandling="PreventOverlap"/>
      <rendering scaleVisibility="0" drawLabels="1" labelPerPart="0" obstacle="1"
                 obstacleFactor="1" mergeLines="1" minFeatureSize="0" fontLimitPixelSize="0"
                 upsidedownLabels="0" zIndex="0"/>
      <dd_properties><Option type="Map"/></dd_properties>
    </settings>
  </labeling>"""

QML_TEMPLATE = """<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>
<qgis version="{qgis_version}" styleCategories="Symbology|Labeling">
  <renderer-v2 type="singleSymbol" symbollevels="0" forceraster="0" enableorderby="0">
    <symbols>
      <symbol type="{symbol_type}" name="0" alpha="1" clip_to_extent="1" force_rhr="0">
        <layer class="{layer_class}" enabled="1" pass="0" locked="0">
          <Option type="Map">
{options}
          </Option>
        </layer>
      </symbol>
    </symbols>
  </renderer-v2>{labelling}
</qgis>
"""


def tool_style_layer(args: dict) -> str:
    """Write a .qml beside a layer so QGIS picks the colours up automatically."""
    raw = (args.get("layer") or "").strip()
    if not raw:
        return "ERROR: 'layer' is required."
    path = Path(resolve_path(raw, must_exist=True).partition("|")[0])
    if not path.exists():
        return f"ERROR: {path} does not exist."
    if not qc.inside_workspace(path):
        return f"ERROR: {path} is outside the workspace."

    meta = layer_metadata(resolve_path(raw, must_exist=True))
    if not meta:
        return f"ERROR: could not read {path}."
    if meta["kind"] == "raster":
        return style_raster(path, args)

    geometry = (args.get("geometry") or meta.get("geometry") or "Polygon").capitalize()
    opacity = float(args.get("opacity") or 1.0)
    try:
        colour = hex_to_rgba(args.get("colour") or args.get("color") or "#1F78B4", opacity)
        stroke = hex_to_rgba(args.get("stroke") or args.get("outline") or "#404040", opacity)
    except ValueError as exc:
        return f"ERROR: {exc}"
    width = float(args.get("width") or (0.46 if geometry != "Point" else 2.0))

    if geometry == "Line":
        symbol_type, layer_class = "line", "SimpleLine"
        options = {"line_color": colour, "line_width": f"{width}", "line_style": "solid",
                   "capstyle": "round", "joinstyle": "round"}
    elif geometry == "Point":
        symbol_type, layer_class = "marker", "SimpleMarker"
        options = {"color": colour, "outline_color": stroke, "outline_width": "0.2",
                   "size": f"{width}", "name": args.get("marker") or "circle"}
    else:
        symbol_type, layer_class = "fill", "SimpleFill"
        options = {"color": colour, "outline_color": stroke, "outline_width": f"{width}",
                   "style": "solid", "outline_style": "solid"}

    body = "\n".join(
        f'            <Option name="{k}" type="QString" value="{xml_escape(v)}"/>'
        for k, v in options.items()
    )
    label_field = (args.get("label_field") or "").strip()
    labelling = ""
    if label_field:
        try:
            text_colour = hex_to_rgba(args.get("label_colour") or "#000000", 1.0)
        except ValueError as exc:
            return f"ERROR: {exc}"
        labelling = LABEL_QML.format(
            field=xml_escape(label_field),
            size=float(args.get("label_size") or 8),
            colour=text_colour,
            placement={"Line": 3, "Point": 1, "Polygon": 0}.get(geometry, 0),
            halo="1" if args.get("label_halo", True) else "0",
        )
    qml = QML_TEMPLATE.format(
        symbol_type=symbol_type, layer_class=layer_class, options=body, labelling=labelling,
        qgis_version=qc.version_info().get("qgis", "3.40.0").split(" ")[0] or "3.40.0",
    )
    qml_path = path.with_suffix(".qml")
    qml_path.write_text(qml)

    return (
        f"OK: wrote {qml_path}\n"
        f"  {geometry.lower()} symbology — fill {args.get('colour') or args.get('color') or '#1F78B4'}"
        f", outline {args.get('stroke') or args.get('outline') or '#404040'}, width {width}\n"
        "  QGIS loads a .qml sitting next to the data automatically, so this applies the next "
        "time the layer is added (qgis_make_project / qgis_open_in_qgis)."
    )


def tool_make_project(args: dict) -> str:
    """Write a .qgs with an explicit layer order and a canvas zoomed to the result."""
    layers = args.get("layers") or []
    if isinstance(layers, str):
        layers = [layers]
    if not layers:
        return "ERROR: 'layers' is required — paths in draw order, topmost first."

    metas = []
    for raw in layers:
        resolved = resolve_path(str(raw), must_exist=True)
        if not Path(resolved.partition("|")[0]).exists():
            return f"ERROR: {resolved.partition('|')[0]} does not exist."
        meta = layer_metadata(resolved)
        if not meta:
            return f"ERROR: could not read {resolved} as vector or raster."
        metas.append(meta)

    zoom_raw = (args.get("zoom_to") or "").strip()
    target = metas[0]
    if zoom_raw:
        wanted = Path(resolve_path(zoom_raw).partition("|")[0])
        target = next(
            (m for m in metas if Path(m["source"].partition("|")[0]) == wanted), metas[0]
        )
    extent = target.get("extent") or metas[0].get("extent")
    if not extent or len(extent) != 4:
        return f"ERROR: {target['name']} has no usable extent to zoom to."
    xmin, ymin, xmax, ymax = (float(v) for v in extent)
    pad = max((xmax - xmin), (ymax - ymin)) * 0.05 or 0.001
    xmin, ymin, xmax, ymax = xmin - pad, ymin - pad, xmax + pad, ymax + pad
    crs = target.get("crs") or "EPSG:4326"
    units = "degrees" if crs in ("EPSG:4326", "unknown") else "meters"

    out = (args.get("output") or "qgis_agent_view.qgs").strip()
    path = Path(resolve_path(out).partition("|")[0])
    if path.suffix.lower() not in (".qgs",):
        path = path.with_suffix(".qgs")
    if not qc.inside_workspace(path):
        return f"ERROR: {path} is outside the workspace {ws()}."

    tree, maplayers = [], []
    for i, meta in enumerate(metas):
        lid = f"layer_{i}_{abs(hash(meta['source'])) % 10**8}"
        src, name = xml_escape(meta["source"]), xml_escape(meta["name"])
        tree.append(
            f'    <layer-tree-layer id="{lid}" name="{name}" source="{src}" '
            f'providerKey="{meta["provider"]}" checked="Qt::Checked" expanded="1"/>'
        )
        geometry = f' geometry="{meta["geometry"]}"' if meta["kind"] == "vector" else ""
        lext = meta.get("extent") or [xmin, ymin, xmax, ymax]
        # inline the symbology rather than trusting QGIS to find the .qml sidecar
        style = ""
        qml_file = Path(meta["source"].partition("|")[0]).with_suffix(".qml")
        if qml_file.exists():
            try:
                text = qml_file.read_text()
                pattern = (r"<renderer-v2.*?</renderer-v2>|<labeling.*?</labeling>"
                           if meta["kind"] == "vector"
                           else r"<pipe>.*?</pipe>|<blendMode>\d+</blendMode>")
                found = re.findall(pattern, text, re.S)
                if found:
                    style = "".join("\n      " + f.replace("\n", "\n      ") for f in found)
            except OSError:
                pass
        maplayers.append(
            f'    <maplayer type="{meta["kind"]}"{geometry} hasScaleBasedVisibilityFlag="0">\n'
            f"      <id>{lid}</id>\n"
            f"      <datasource>{src}</datasource>\n"
            f"      <layername>{name}</layername>\n"
            f"      <provider>{meta['provider']}</provider>\n"
            f"      <srs>\n{crs_block(meta['crs'], '        ')}\n      </srs>\n"
            f"      <extent>\n"
            f"        <xmin>{lext[0]}</xmin><ymin>{lext[1]}</ymin>"
            f"<xmax>{lext[2]}</xmax><ymax>{lext[3]}</ymax>\n"
            f"      </extent>{style}\n"
            f"    </maplayer>"
        )

    crs_xml = crs_block(crs, "    ")
    qgis_version = qc.version_info().get("qgis", "3.40.0").split(" ")[0] or "3.40.0"
    project = f"""<?xml version="1.0" encoding="UTF-8"?>
<qgis version="{xml_escape(qgis_version)}" projectname="qgis-agent">
  <title>{xml_escape(args.get("title") or path.stem)}</title>
  <projectCrs>
{crs_xml}
  </projectCrs>
  <layer-tree-group>
{chr(10).join(tree)}
  </layer-tree-group>
  <mapcanvas name="theMapCanvas">
    <units>{units}</units>
    <extent><xmin>{xmin}</xmin><ymin>{ymin}</ymin><xmax>{xmax}</xmax><ymax>{ymax}</ymax></extent>
    <destinationsrs>
{crs_xml}
    </destinationsrs>
  </mapcanvas>
  <projectlayers>
{chr(10).join(maplayers)}
  </projectlayers>
</qgis>
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(project)

    lines = [f"OK: wrote {path}"]
    lines.append("  layer order (top to bottom): " + " · ".join(m["name"] for m in metas))
    lines.append(f"  canvas zoomed to {target['name']} in {crs}")
    if args.get("open", True):
        result = tool_open_in_qgis({"paths": [str(path)]})
        lines.append("  " + result.splitlines()[0])
        lines.append("  QGIS opens it with that order and extent already applied.")
    else:
        lines.append("  not opened — call qgis_open_in_qgis with this path when ready.")
    return clip("\n".join(lines), 4000)


def tool_open_in_qgis(args: dict) -> str:
    paths = args.get("paths") or []
    if isinstance(paths, str):
        paths = [paths]
    if not paths:
        return "ERROR: 'paths' (list of files) is required."
    resolved = []
    for raw in paths:
        p = Path(resolve_path(str(raw), must_exist=True).partition("|")[0])
        if not p.exists():
            return f"ERROR: {p} does not exist — nothing opened."
        resolved.append(str(p))

    install = qc.find_install()
    app = install.get("app")
    # QGIS puts each newly added layer at the top of the panel, so open them
    # bottom-first: the caller lists paths in draw order, topmost first.
    order = list(reversed(resolved))
    try:
        for i, path in enumerate(order):
            if sys.platform == "darwin" and app:
                cmd = ["open", "-a", str(app), path]
            else:
                cmd = [str(install["process"].parent / "qgis"), path]
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if i < len(order) - 1:
                time.sleep(1.2)  # let QGIS finish adding one before the next
    except OSError as exc:
        return f"ERROR launching QGIS Desktop: {exc}"

    lines = ["Opened in QGIS Desktop, top layer first:"]
    lines += [f"  {i + 1}. {Path(p).name}" for i, p in enumerate(resolved)]
    if len(resolved) > 1:
        lines.append(
            "Say this ordering to the user — if QGIS shows them in another order they can "
            "drag layers in the Layers panel."
        )
    return "\n".join(lines)


def tool_list_plugins(args: dict) -> str:
    rc, out, err = qc.run_process(["plugins"])
    lines = ["Plugins loaded by qgis_process (these add Processing algorithms):"]
    if rc == 0:
        lines.append(clip(out.strip() or "  none", 3000))
    else:
        lines.append(f"  (qgis_process plugins failed: {err.strip()[:200]})")

    installed = qc.installed_plugins()
    if installed:
        lines.append("\nPlugins installed in your QGIS profile:")
        for p in installed:
            kind = "Processing provider" if p["processing"] else "GUI only — no algorithms"
            lines.append(f"  {p['id']:<24} {p.get('name', p['id'])} v{p.get('version', '?')} — {kind}")
        lines.append(
            "\nGUI-only plugins cannot be driven headlessly. The exception is Basemaps: "
            "its tile catalogue is available through qgis_list_basemaps / qgis_add_basemap."
        )
    return clip("\n".join(lines), 8000)


def tool_enable_plugin(args: dict) -> str:
    name = (args.get("plugin") or "").strip()
    if not name:
        return "ERROR: 'plugin' is required (the plugin id, e.g. 'quickosm')."
    action = "disable" if args.get("disable") else "enable"
    rc, out, err = qc.run_process(["plugins", action, name])
    detail = (out + "\n" + err).strip()
    if rc != 0:
        return clip(
            f"ERROR: could not {action} {name!r} (rc={rc}).\n{detail[:800]}\n"
            "Only plugins declaring hasProcessingProvider=yes can be loaded by qgis_process — "
            "check qgis_list_plugins.",
            4000,
        )
    try:  # the algorithm list changes when a provider is added or removed
        qc.algorithm_catalogue(refresh=True)
    except Exception:
        pass
    return clip(f"{action}d plugin {name}. Algorithm catalogue refreshed.\n{detail[:600]}", 4000)


# the catalogue is American-spelled and uses its own vocabulary; a user asking
# for a "grey" basemap should not come away empty-handed
SYNONYMS = {
    "grey": ["gray", "grey", "light", "positron"],
    "gray": ["gray", "grey", "light", "positron"],
    "satellite": ["satellite", "imagery", "aerial", "orthophoto"],
    "imagery": ["imagery", "satellite", "aerial"],
    "aerial": ["aerial", "satellite", "imagery"],
    "street": ["street", "streets", "road", "roads", "osm"],
    "road": ["road", "roads", "street", "streets"],
    "terrain": ["terrain", "topo", "topographic", "relief", "hillshade"],
    "topo": ["topo", "terrain", "topographic"],
    "dark": ["dark", "night", "matter"],
    "label": ["label", "labels", "reference"],
    "colour": ["color", "colour"],
}


def _term_variants(term: str) -> list[str]:
    return SYNONYMS.get(term, [term])


def _basemap_matches(query: str, entries: list[dict]) -> list[dict]:
    terms = [t for t in query.lower().split() if t]
    if not terms:
        return entries
    scored = []
    for e in entries:
        hay = f"{e['provider']} {e['name']} {' '.join(e['tags'])}".lower()
        score = 0
        matched_terms = 0
        for t in terms:
            variants = _term_variants(t)
            if any(v in e["name"].lower() for v in variants):
                score += 6
                matched_terms += 1
            elif any(v in hay for v in variants):
                score += 3
                matched_terms += 1
        # every term should land somewhere; if none of them do, drop the entry
        if score and matched_terms == len(terms):
            if e["kind"] == "xyz":
                score += 4  # usable headlessly
            if e["url"].endswith(".pbf"):
                score -= 6  # vector tiles: viewer only
            if e["needs_token"]:
                score -= 5  # unusable until they add a key
            if e["kind"] != "xyz":
                score -= 3
            scored.append((score, e))
    if not scored and len(terms) > 1:  # nothing matched everything — try any term
        for e in entries:
            hay = f"{e['provider']} {e['name']} {' '.join(e['tags'])}".lower()
            score = sum(
                6 if any(v in e["name"].lower() for v in _term_variants(t)) else
                (3 if any(v in hay for v in _term_variants(t)) else 0)
                for t in terms
            )
            if score:
                if e["kind"] == "xyz":
                    score += 4
                if e["needs_token"]:
                    score -= 5
                scored.append((score, e))
    scored.sort(key=lambda s: (-s[0], s[1]["name"]))
    return [e for _, e in scored]


def tool_list_basemaps(args: dict) -> str:
    entries = qc.basemap_catalogue()
    if not entries:
        return (
            "No basemap catalogue found. This needs the Basemaps plugin installed in a QGIS "
            "user profile (Plugins → Manage and Install Plugins → Basemaps)."
        )
    query = (args.get("query") or "").strip()
    hits = _basemap_matches(query, entries)
    limit = max(1, min(int(args.get("limit") or 20), 60))
    if not hits:
        providers = sorted({e["provider"] for e in entries})
        return f"No basemap matched {query!r}. Providers available: {', '.join(providers)}"

    lines = [f"{len(hits)} of {len(entries)} basemaps match {query!r}:" if query else f"{len(entries)} basemaps:"]
    for e in hits[:limit]:
        flags = []
        if e["kind"] != "xyz":
            flags.append("WMTS/WMS — view only")
        if e["url"].endswith(".pbf"):
            flags.append("vector tiles — view only")
        if e["needs_token"]:
            flags.append(f"needs an API key ({e['token_param']}) set in the Basemaps plugin")
        if e["custom"]:
            flags.append("your custom entry")
        suffix = ("  [" + "; ".join(flags) + "]") if flags else ""
        lines.append(f"  {e['provider']} / {e['name']}{suffix}")
    if len(hits) > limit:
        lines.append(f"  … {len(hits) - limit} more")
    lines.append(
        "\nUse qgis_add_basemap with the exact name to write a layer into the workspace. "
        "Plain XYZ raster tiles work for processing and viewing; WMTS and vector-tile entries "
        "can only be viewed in QGIS Desktop."
    )
    return clip("\n".join(lines))


TMS_TEMPLATE = """<GDAL_WMS>
  <Service name="TMS">
    <ServerUrl>{url}</ServerUrl>
  </Service>
  <DataWindow>
    <UpperLeftX>-20037508.34</UpperLeftX>
    <UpperLeftY>20037508.34</UpperLeftY>
    <LowerRightX>20037508.34</LowerRightX>
    <LowerRightY>-20037508.34</LowerRightY>
    <TileLevel>{max_zoom}</TileLevel>
    <TileCountX>1</TileCountX>
    <TileCountY>1</TileCountY>
    <YOrigin>top</YOrigin>
  </DataWindow>
  <Projection>EPSG:3857</Projection>
  <BlockSizeX>256</BlockSizeX>
  <BlockSizeY>256</BlockSizeY>
  <BandsCount>3</BandsCount>
  <UserAgent>qgis-agent</UserAgent>
  <Cache/>
</GDAL_WMS>
"""


def tool_add_basemap(args: dict) -> str:
    name = (args.get("basemap") or "").strip()
    if not name:
        return "ERROR: 'basemap' is required — the name from qgis_list_basemaps."
    entries = qc.basemap_catalogue()
    if not entries:
        return "ERROR: no Basemaps plugin catalogue found on this machine."

    provider = (args.get("provider") or "").strip().lower()
    # accept the "Provider / Name" form exactly as qgis_list_basemaps prints it
    if "/" in name:
        left, _, right = name.partition("/")
        if left.strip().lower() in {e["provider"].lower() for e in entries}:
            provider = provider or left.strip().lower()
            name = right.strip()
    exact = [e for e in entries if e["name"].lower() == name.lower()]
    if provider:
        exact = [e for e in exact if e["provider"].lower() == provider] or exact
    chosen = exact[0] if exact else next(iter(_basemap_matches(name, entries)), None)
    if chosen is None:
        return f"ERROR: no basemap called {name!r}. Search first with qgis_list_basemaps."

    if chosen["needs_token"]:
        return (
            f"ERROR: {chosen['provider']} / {chosen['name']} needs an API key. Set it for the "
            f"{chosen['provider']} provider in the Basemaps plugin (it fills in '{chosen['token_param']}'), "
            "then try again — or pick a provider that needs no key."
        )
    if chosen["kind"] != "xyz" or "{z}" not in chosen["url"]:
        return (
            f"ERROR: {chosen['provider']} / {chosen['name']} is a {chosen['kind'].upper()} service. "
            "Those can be added in QGIS Desktop through the Basemaps plugin panel, but qgis_process "
            "cannot read them. Ask for a plain XYZ raster basemap instead "
            "(e.g. 'Open Street Map', 'World Imagery')."
        )
    if chosen["url"].endswith(".pbf"):
        return (
            f"ERROR: {chosen['name']} serves vector tiles (.pbf), which GDAL cannot rasterise. "
            "Pick a raster basemap such as 'World Imagery' or 'Open Street Map'."
        )

    out = (args.get("output") or "").strip() or re.sub(r"[^A-Za-z0-9]+", "_", chosen["name"]).strip("_") + ".xml"
    path = Path(resolve_path(out).partition("|")[0])
    if path.suffix.lower() != ".xml":
        path = path.with_suffix(".xml")
    if not qc.inside_workspace(path):
        return f"ERROR: {path} is outside the workspace {ws()}."

    max_zoom = max(1, min(int(args.get("max_zoom") or 18), 22))
    url = chosen["url"].replace("{z}", "${z}").replace("{x}", "${x}").replace("{y}", "${y}")
    url = url.replace("&", "&amp;")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TMS_TEMPLATE.format(url=url, max_zoom=max_zoom))

    rc, out_txt, err = qc.run_gdal_tool("gdalinfo", [str(path)], timeout=120)
    ok = rc == 0
    lines = [
        f"{'OK' if ok else 'WARNING'}: wrote {path}",
        "  NOT yet visible in QGIS Desktop — call qgis_open_in_qgis to display it, and list it "
        "last so it sits underneath your other layers.",
        f"  {chosen['provider']} / {chosen['name']} — XYZ raster tiles, EPSG:3857, zoom ≤ {max_zoom}",
        "  Use it like any raster: gdal:cliprasterbymasklayer, gdal:translate (-projwin), "
        "qgis_open_in_qgis to view it.",
        "  Tiles are fetched on demand, so clip to a small extent before doing anything heavy.",
    ]
    if not ok:
        lines.append(f"  gdalinfo could not open it: {(err or out_txt).strip()[:300]}")
    return clip("\n".join(lines), 4000)


TOOLS: list[dict] = [
    {
        "name": "list_algorithms",
        "description": (
            "Search the installed QGIS Processing algorithms by keyword (e.g. 'buffer', "
            "'clip raster', 'zonal statistics', 'reproject'). Returns algorithm ids such as "
            "'native:buffer' or 'gdal:cliprasterbymasklayer'. ALWAYS use this to discover the "
            "right algorithm id before running anything — never guess an id."
        ),
        "handler": tool_list_algorithms,
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords describing the operation."},
                "provider": {
                    "type": "string",
                    "description": "Optional provider filter: native, gdal, qgis, grass, pdal, 3d.",
                },
                "limit": {"type": "integer", "description": "Max results (default 40)."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "algorithm_help",
        "description": (
            "Get the exact parameter schema for one algorithm id: required vs optional "
            "parameters, types, enum option numbers, defaults and outputs. MANDATORY before "
            "the first run of any algorithm — parameter names are case-sensitive UPPERCASE."
        ),
        "handler": tool_algorithm_help,
        "inputSchema": {
            "type": "object",
            "properties": {
                "algorithm": {"type": "string", "description": "Algorithm id, e.g. 'native:buffer'."}
            },
            "required": ["algorithm"],
        },
    },
    {
        "name": "run_algorithm",
        "description": (
            "Execute a QGIS Processing algorithm headlessly (qgis_process run <id> - with JSON "
            "on stdin) and return its results plus a verification of the files produced. "
            "Relative paths resolve inside the workspace; outputs must stay in the workspace. "
            "Use 'TEMPORARY_OUTPUT' for intermediate results you do not need to keep."
        ),
        "handler": tool_run_algorithm,
        "inputSchema": {
            "type": "object",
            "properties": {
                "algorithm": {"type": "string", "description": "Algorithm id, e.g. 'native:buffer'."},
                "inputs": {
                    "type": "object",
                    "description": (
                        "Map of UPPERCASE parameter names to values, e.g. "
                        '{"INPUT": "roads.gpkg", "DISTANCE": 50, "OUTPUT": "roads_buffer.gpkg"}. '
                        "Enums take the integer option number; multi-value parameters take arrays."
                    ),
                },
                "project_path": {"type": "string", "description": "Optional .qgs/.qgz project to load."},
                "ellipsoid": {"type": "string", "description": "Optional ellipsoid, e.g. 'EPSG:7019'."},
                "distance_units": {"type": "string", "description": "Optional, e.g. 'meters', 'feet'."},
                "area_units": {"type": "string", "description": "Optional, e.g. 'm2', 'ha'."},
            },
            "required": ["algorithm", "inputs"],
        },
    },
    {
        "name": "check_job",
        "description": (
            "Wait for a long-running algorithm that reported STILL RUNNING. Call it repeatedly "
            "until it reports OK or FAILED — never re-run the algorithm instead, and never end "
            "your turn while a job is outstanding."
        ),
        "handler": tool_check_job,
        "inputSchema": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
        },
    },
    {
        "name": "inspect_data",
        "description": (
            "Inspect a vector or raster dataset: driver, CRS, extent, feature count, geometry "
            "type, field names and types (vector) or size, bands and nodata (raster). Use this "
            "before building parameters so field names, CRS and units are correct, and after a "
            "run to confirm the result looks right."
        ),
        "handler": tool_inspect_data,
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "File path; supports GeoPackage layer syntax 'file.gpkg|layername=roads'.",
                },
                "layer": {"type": "string", "description": "Optional single layer name to report."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "list_workspace",
        "description": "List the data files currently in the workspace directory (spatial files marked with *).",
        "handler": tool_list_workspace,
        "inputSchema": {
            "type": "object",
            "properties": {"subdir": {"type": "string", "description": "Optional subdirectory."}},
        },
    },
    {
        "name": "read_text_file",
        "description": "Read a text file (CSV header, .qml style, model definition, log, …).",
        "handler": tool_read_text_file,
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "max_bytes": {"type": "integer", "description": "Default 40000."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_text_file",
        "description": (
            "Write a text file inside the workspace — CSV inputs, WKT, .qml styles, Processing "
            "model or script files. Refuses paths outside the workspace."
        ),
        "handler": tool_write_text_file,
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
        },
    },
    {
        "name": "style_layer",
        "description": (
            "Give a layer real colours by writing a .qml beside it, which QGIS applies when the "
            "layer is added. Vectors: colour/stroke/width. Rasters: 'values' for an exact value "
            "→ colour map (masks and classes, unlisted values transparent) or 'ramp' for a "
            "colour ramp across the value range. Omitting both gives a plain black-to-white "
            "grey renderer, which is what a hillshade wants — call it that way when you only "
            "need opacity and blend_mode. Use colours from the reference palette."
        ),
        "handler": tool_style_layer,
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer": {"type": "string", "description": "Path to the vector layer."},
                "colour": {"type": "string", "description": "Fill/line/marker colour, e.g. '#B15928'."},
                "stroke": {"type": "string", "description": "Outline colour, e.g. '#404040'."},
                "width": {"type": "number", "description": "Line width / outline width in mm, or point size."},
                "opacity": {"type": "number", "description": "0-1, default 1."},
                "geometry": {"type": "string", "description": "Point, Line or Polygon (detected if omitted)."},
                "marker": {"type": "string", "description": "Point shape: circle, square, triangle, diamond."},
                "values": {
                    "type": "object",
                    "description": "RASTERS: exact value → colour, e.g. {\"1\": \"#E31A1C\"}. "
                                   "Unlisted values render transparent — the way to draw a mask.",
                },
                "ramp": {
                    "type": "array", "items": {"type": "string"},
                    "description": "RASTERS: hex colours spread across the value range, e.g. a "
                                   "sequential palette for elevation.",
                },
                "min": {"type": "number", "description": "RASTERS: ramp start value (default: band minimum)."},
                "max": {"type": "number", "description": "RASTERS: ramp end value (default: band maximum)."},
                "blend_mode": {"type": "string", "description": "e.g. 'multiply' to lay colour over a hillshade."},
                "band": {"type": "integer", "description": "RASTERS: band number, default 1."},
                "label_field": {
                    "type": "string",
                    "description": "VECTORS: field to label with, e.g. 'ELEV' on contours. Labels "
                                   "follow the line automatically — do not build a point layer for them.",
                },
                "label_size": {"type": "number", "description": "Label point size, default 8."},
                "label_colour": {"type": "string", "description": "Label colour, default black."},
                "label_halo": {"type": "boolean", "description": "White halo behind labels, default true."},
            },
            "required": ["layer", "colour"],
        },
    },
    {
        "name": "make_project",
        "description": (
            "Write a QGIS project (.qgs) with an explicit layer order and the canvas already "
            "zoomed to your result, then open it. USE THIS whenever you produce or change "
            "something the user should look at: it is the only way to control which layer sits "
            "on top and to make QGIS show the right area. List layers in draw order, topmost "
            "first, and set zoom_to to the layer whose extent matters."
        ),
        "handler": tool_make_project,
        "inputSchema": {
            "type": "object",
            "properties": {
                "layers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Paths in draw order, topmost first.",
                },
                "zoom_to": {"type": "string", "description": "Layer to zoom the canvas to (default: topmost)."},
                "output": {"type": "string", "description": "Project path, default qgis_agent_view.qgs."},
                "title": {"type": "string"},
                "open": {"type": "boolean", "description": "Open it in QGIS Desktop (default true)."},
            },
            "required": ["layers"],
        },
    },
    {
        "name": "delete_files",
        "description": (
            "Delete superseded data files inside the workspace — use it when you replace an "
            "output the user is already looking at, so stale layers do not pile up in QGIS "
            "Desktop. Refuses anything outside the workspace and any directory except "
            "_intermediate. Never delete the user's source data."
        ),
        "handler": tool_delete_files,
        "inputSchema": {
            "type": "object",
            "properties": {"paths": {"type": "array", "items": {"type": "string"}}},
            "required": ["paths"],
        },
    },
    {
        "name": "open_in_qgis",
        "description": (
            "Open data files or a .qgs/.qgz project in the QGIS Desktop GUI so the user can see "
            "them. LIST PATHS IN DRAW ORDER, TOPMOST FIRST — points/lines/labels above polygons, "
            "polygons above rasters, DEMs and basemaps last. Nothing appears in QGIS until you "
            "call this: producing a file does not display it."
        ),
        "handler": tool_open_in_qgis,
        "inputSchema": {
            "type": "object",
            "properties": {"paths": {"type": "array", "items": {"type": "string"}}},
            "required": ["paths"],
        },
    },
    {
        "name": "list_plugins",
        "description": (
            "List the user's QGIS plugins: which ones qgis_process has loaded as Processing "
            "providers, and which are installed in their profile but GUI-only."
        ),
        "handler": tool_list_plugins,
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "enable_plugin",
        "description": (
            "Enable (or with disable=true, disable) an installed plugin that provides Processing "
            "algorithms, then refresh the algorithm catalogue. Use when a needed algorithm belongs "
            "to a plugin that is installed but not loaded."
        ),
        "handler": tool_enable_plugin,
        "inputSchema": {
            "type": "object",
            "properties": {
                "plugin": {"type": "string", "description": "Plugin id, e.g. 'quickosm'."},
                "disable": {"type": "boolean", "description": "Disable instead of enable."},
            },
            "required": ["plugin"],
        },
    },
    {
        "name": "list_basemaps",
        "description": (
            "Search the basemaps the user's Basemaps plugin provides (Esri, Google, Bing, "
            "OpenStreetMap, CartoDB, USGS, EOX Sentinel-2, their own custom entries…). Use when "
            "they ask for satellite imagery, a street map, terrain or any background map."
        ),
        "handler": tool_list_basemaps,
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "e.g. 'satellite', 'street', 'terrain', 'esri'."},
                "limit": {"type": "integer", "description": "Max results (default 20)."},
            },
        },
    },
    {
        "name": "add_basemap",
        "description": (
            "Add a basemap to the workspace as a GDAL XYZ tile layer (.xml) that both QGIS Desktop "
            "and the raster algorithms can read. Tiles stream on demand — clip to the area of "
            "interest (gdal:cliprasterbymasklayer or gdal:translate -projwin) before heavy work."
        ),
        "handler": tool_add_basemap,
        "inputSchema": {
            "type": "object",
            "properties": {
                "basemap": {"type": "string", "description": "Exact name from qgis_list_basemaps."},
                "provider": {"type": "string", "description": "Disambiguate when two providers share a name."},
                "output": {"type": "string", "description": "Output .xml path (default: named after the basemap)."},
                "max_zoom": {"type": "integer", "description": "Deepest zoom level, default 18."},
            },
            "required": ["basemap"],
        },
    },
]

HANDLERS = {t["name"]: t["handler"] for t in TOOLS}
TOOL_DEFS = [{k: v for k, v in t.items() if k != "handler"} for t in TOOLS]


# --------------------------------------------------------------------------
# JSON-RPC / MCP plumbing
# --------------------------------------------------------------------------


def respond(msg_id, result=None, error=None) -> None:
    payload = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def handle(msg: dict) -> None:
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    if msg_id is None:  # notification
        return

    if method == "initialize":
        client_proto = params.get("protocolVersion") or FALLBACK_PROTOCOL
        respond(
            msg_id,
            {
                "protocolVersion": client_proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": (
                    "QGIS Processing tools. Workflow: list_algorithms → algorithm_help → "
                    "run_algorithm → inspect_data."
                ),
            },
        )
    elif method == "tools/list":
        respond(msg_id, {"tools": TOOL_DEFS})
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        handler = HANDLERS.get(name)
        if handler is None:
            respond(msg_id, error={"code": -32602, "message": f"unknown tool: {name}"})
            return
        try:
            allowed, why = request_approval(name, args)
            if not allowed:
                respond(msg_id, {
                    "content": [{"type": "text", "text":
                                 f"DECLINED: {why}. Do not retry it; ask what they would prefer."}],
                    "isError": True,
                })
                return
            text = handler(args)
            is_error = isinstance(text, str) and text.startswith(("ERROR", "FAILED"))
            respond(msg_id, {"content": [{"type": "text", "text": text}], "isError": is_error})
        except Exception as exc:  # never kill the server on a tool error
            log(traceback.format_exc())
            respond(
                msg_id,
                {
                    "content": [{"type": "text", "text": f"ERROR in {name}: {exc}"}],
                    "isError": True,
                },
            )
    elif method in ("resources/list", "resources/templates/list"):
        respond(msg_id, {"resources": [], "resourceTemplates": []})
    elif method == "prompts/list":
        respond(msg_id, {"prompts": []})
    elif method == "ping":
        respond(msg_id, {})
    else:
        respond(msg_id, error={"code": -32601, "message": f"method not found: {method}"})


def main() -> None:
    try:
        install = qc.find_install()
        log(f"using {install['process']}")
    except qc.QgisNotFound as exc:
        log(str(exc))

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            handle(msg)
        except Exception:
            log(traceback.format_exc())


if __name__ == "__main__":
    main()
