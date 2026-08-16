#!/usr/bin/env python3
"""qgis-agent — a terminal app for driving QGIS with an LLM.

Prompting happens here; the agent loop, model access and billing are handled by
the `opencode` CLI (your opencode Go subscription), which we drive headlessly
with `opencode run --format json` and render ourselves. All QGIS work goes
through the MCP server in qgis_mcp_server.py, which shells out to qgis_process.

Standard library only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import qgis_common as qc  # noqa: E402
import qgis_secrets as secrets  # noqa: E402
from qgis_ui import CursesUI, PlainConsole  # noqa: E402

APP_HOME = qc.APP_HOME
GEN_DIR = APP_HOME / "generated"


def gen_dir(workspace: Path) -> Path:
    """Config directory keyed by workspace.

    Two agents running at once must not share one generated config: whichever
    wrote last would otherwise capture both, and every output would land in that
    one workspace.
    """
    import hashlib

    key = hashlib.sha1(str(workspace).encode()).hexdigest()[:10]
    path = GEN_DIR / key
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_atomic(path: Path, text: str) -> Path:
    """Never let another process read a half-written config."""
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    return path
SETTINGS_PATH = APP_HOME / "settings.json"
HISTORY_PATH = APP_HOME / "history"

MODEL_PREFERENCES = [
    "opencode-go/gpt-5.6-luna",
    "opencode-go/kimi-k3",
    "opencode-go/glm-5.3",
    "opencode-go/qwen3.8-max",
    "opencode-go/minimax-m3",
    "opencode-go/kimi-k2.7-code",
    "opencode-go/grok-4.5",
    "opencode-go/deepseek-v4-pro",
]

CONSOLE = PlainConsole()  # replaced at startup


def say(text: str = "", style: str = "") -> None:
    CONSOLE.line(text, style)


def fmt_tokens(n: float) -> str:
    """842 · 21.4k · 1.2M"""
    n = float(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return f"{n:.0f}"


# --------------------------------------------------------------------------
# settings + models
# --------------------------------------------------------------------------


def load_settings() -> dict:
    if SETTINGS_PATH.exists():
        try:
            return json.loads(SETTINGS_PATH.read_text())
        except json.JSONDecodeError:
            pass
    return {}


def save_settings(data: dict) -> None:
    APP_HOME.mkdir(parents=True, exist_ok=True)
    SETTINGS_PATH.write_text(json.dumps(data, indent=2))


def available_models(refresh: bool = False) -> list[str]:
    cache = APP_HOME / "cache" / "models.txt"
    if not refresh and cache.exists() and time.time() - cache.stat().st_mtime < 6 * 3600:
        return [l for l in cache.read_text().splitlines() if l.strip()]
    try:
        out = subprocess.run(
            ["opencode", "models"], capture_output=True, text=True, timeout=60
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    models = [l.strip() for l in out.splitlines() if "/" in l and not l.startswith(" ")]
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text("\n".join(models))
    return models


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _subsequence(needle: str, haystack: str) -> bool:
    it = iter(haystack)
    return all(ch in it for ch in needle)


def resolve_model(query: str, models: list[str] | None = None) -> tuple[str | None, list[str]]:
    """Map loose input onto a real model id.

    'deepseek flash', 'dsf', 'deepseekflash' → opencode-go/deepseek-v4-flash.
    Returns (best match or None, candidates worth showing the user).
    """
    models = models if models is not None else available_models()
    if not models:
        return (query if "/" in query else None), []

    q_raw = query.strip()
    if q_raw in models:  # a real id always wins, prefix and all
        return q_raw, [q_raw]
    q = _norm(q_raw.split("/", 1)[1] if "/" in q_raw else q_raw)
    if not q:
        return None, []
    wanted_provider = _norm(q_raw.split("/", 1)[0]) if "/" in q_raw else ""
    tokens = [_norm(t) for t in re.split(r"[\s\-_./]+", q_raw) if _norm(t)]

    scored: list[tuple[int, str]] = []
    for model in models:
        provider, _, name = model.partition("/")
        n_name, n_provider = _norm(name), _norm(provider)
        if wanted_provider and not n_provider.startswith(wanted_provider):
            continue

        if q in (n_name, n_provider + n_name):
            score = 1000
        elif n_name.startswith(q):
            score = 600
        elif q in n_name:
            score = 400
        elif len(tokens) > 1 and all(t in n_name for t in tokens):
            score = 350
        elif _subsequence(q, n_name):
            score = 200
        else:
            continue

        if wanted_provider and n_provider == wanted_provider:
            score += 200  # you named the provider exactly — honour it
        elif provider == "opencode-go":  # otherwise subscription models come first
            score += 60
        if name.endswith("-free"):
            score -= 30
        score -= max(0, len(n_name) - len(q)) // 4  # prefer the tightest fit
        scored.append((score, model))

    if not scored:
        return None, []
    scored.sort(key=lambda s: (-s[0], s[1]))
    best_score, best = scored[0]
    close = [m for s, m in scored if s >= best_score - 25][:6]
    if len(close) > 1 and scored[0][0] - scored[1][0] < 10:
        return None, close  # genuinely ambiguous — let the user choose
    return best, close


def pick_model(settings: dict) -> str:
    models = available_models()
    for source in (os.environ.get("QGIS_AGENT_MODEL"), settings.get("model")):
        if not source:
            continue
        match, _ = resolve_model(source, models)
        if match:  # also repairs a stale/misspelled saved model
            return match
    for pref in MODEL_PREFERENCES:
        if pref in models:
            return pref
    subs = [m for m in models if m.startswith("opencode-go/")]
    return subs[0] if subs else (models[0] if models else "opencode-go/kimi-k3")


# --------------------------------------------------------------------------
# generated opencode config + system prompt
# --------------------------------------------------------------------------


def provider_table(catalogue: dict) -> str:
    rows = []
    for pid, prov in sorted((catalogue.get("providers") or {}).items()):
        algos = prov.get("algorithms") or {}
        if not algos:
            continue
        rows.append(
            f"  - `{pid}:` — {prov.get('long_name', pid)}, {len(algos)} algorithms"
            f" (default vector output .{prov.get('default_vector_file_extension', 'gpkg')})"
        )
    return "\n".join(rows)


def plugin_section() -> str:
    """What the model should know about this machine's plugins, generated live."""
    lines: list[str] = []
    try:
        installed = qc.installed_plugins()
    except Exception:
        installed = []
    providers = []
    try:
        cat = qc.algorithm_catalogue()
        for pid, prov in sorted((cat.get("providers") or {}).items()):
            n = len(prov.get("algorithms") or {})
            if n and prov.get("is_active", True):
                providers.append(f"{pid} ({n})")
    except Exception:
        pass
    if providers:
        lines.append("Active algorithm providers: " + ", ".join(providers) + ".")
    if installed:
        usable = [p for p in installed if p["processing"]]
        gui = [p for p in installed if not p["processing"]]
        if usable:
            lines.append(
                "Plugin providers you can call: "
                + ", ".join(f"{p.get('name', p['id'])} ({p['id']})" for p in usable)
                + ". If one is installed but its algorithms are missing, load it with qgis_enable_plugin."
            )
        if gui:
            lines.append(
                "Installed but GUI-only (no algorithms, cannot be driven headlessly): "
                + ", ".join(f"{p.get('name', p['id'])}" for p in gui) + "."
            )
    try:
        basemaps = qc.basemap_catalogue()
    except Exception:
        basemaps = []
    if basemaps:
        provs = sorted({b["provider"] for b in basemaps})
        lines.append(
            f"The Basemaps plugin catalogue is wired in: {len(basemaps)} basemaps from "
            f"{len(provs)} providers ({', '.join(provs[:8])}"
            + (", …" if len(provs) > 8 else "")
            + ") via qgis_list_basemaps / qgis_add_basemap."
        )
    return "\n".join(f"- {l}" for l in lines) or "- No extra plugins are installed."


def render_system_prompt(workspace: Path) -> Path:
    install = qc.find_install()
    catalogue = qc.algorithm_catalogue(install=install)
    versions = qc.version_info(install=install)
    template = (HERE / "system_prompt.md").read_text()
    filled = (
        template.replace("{{QGIS_VERSION}}", versions.get("qgis", "?"))
        .replace("{{GDAL_VERSION}}", versions.get("gdal", "?"))
        .replace("{{PROJ_VERSION}}", versions.get("proj", "?"))
        .replace("{{GEOS_VERSION}}", versions.get("geos", "?"))
        .replace("{{QGIS_PROCESS}}", str(install["process"]))
        .replace("{{ALGO_COUNT}}", str(len(qc.flat_algorithms(catalogue))))
        .replace("{{PROVIDER_TABLE}}", provider_table(catalogue))
        .replace("{{PLUGIN_SECTION}}", plugin_section())
        .replace("{{WORKSPACE}}", str(workspace))
        .replace("{{TODAY}}", dt.date.today().isoformat())
    )
    return write_atomic(gen_dir(workspace) / "system-prompt.md", filled)


def global_mcp_names() -> list[str]:
    """Other MCP servers configured globally — disabled for our sessions."""
    names = []
    for name in ("opencode.json", "opencode.jsonc"):
        p = Path.home() / ".config" / "opencode" / name
        if not p.exists():
            continue
        try:
            text = re.sub(r"^\s*//.*$", "", p.read_text(), flags=re.M)
            cfg = json.loads(text)
            names.extend((cfg.get("mcp") or {}).keys())
        except (json.JSONDecodeError, OSError):
            continue
    return [n for n in names if n != "qgis"]


def render_config(workspace: Path, model: str, allow_bash: bool,
                  approval_socket: str = "") -> Path:
    prompt_path = render_system_prompt(workspace)
    mcp: dict = {
        "qgis": {
            "type": "local",
            "command": [sys.executable, str(HERE / "qgis_mcp_server.py")],
            "enabled": True,
            "environment": {
                "QGIS_AGENT_WORKSPACE": str(workspace),
                "QGIS_AGENT_HOME": str(APP_HOME),
                **({"QGIS_AGENT_APPROVAL_SOCKET": approval_socket} if approval_socket else {}),
                **({"QGIS_PROCESS": os.environ["QGIS_PROCESS"]} if os.environ.get("QGIS_PROCESS") else {}),
            },
        }
    }
    for other in global_mcp_names():  # keep the QGIS session's context clean
        mcp[other] = {"enabled": False}

    providers = secrets.config_block()
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "mcp": mcp,
        **({"provider": providers} if providers else {}),
        "agent": {
            "qgis": {
                "mode": "primary",
                "description": "Runs QGIS Processing algorithms on local geodata.",
                "model": model,
                "prompt": f"{{file:{prompt_path}}}",
                "tools": {
                    "write": False,
                    "edit": False,
                    "patch": False,
                    "bash": bool(allow_bash),
                    "task": False,
                    "webfetch": False,
                    "todowrite": False,
                    "todoread": False,
                },
                "permission": {
                    "edit": "deny",
                    "bash": "allow" if allow_bash else "deny",
                    "webfetch": "deny",
                },
            }
        },
    }
    return write_atomic(gen_dir(workspace) / "opencode.json", json.dumps(cfg, indent=2))


# --------------------------------------------------------------------------
# event rendering
# --------------------------------------------------------------------------

QGIS_TOOL_RE = re.compile(r"^qgis[_\-.]?(?P<name>.+)$")


def short_tool_name(name: str) -> str:
    m = QGIS_TOOL_RE.match(name or "")
    return m.group("name") if m else (name or "tool")


def tool_headline(name: str, args: dict) -> str:
    short = short_tool_name(name)
    if short == "run_algorithm":
        return f"{short} {args.get('algorithm', '?')}"
    if short == "algorithm_help":
        return f"{short} {args.get('algorithm', '?')}"
    if short == "list_algorithms":
        return f"{short} {args.get('query', '')!r}"
    if short in ("inspect_data", "read_text_file", "write_text_file"):
        return f"{short} {args.get('path', '')}"
    if short == "open_in_qgis":
        return f"{short} {', '.join(args.get('paths', []) or [])}"
    if name in ("read", "list", "glob", "grep"):
        target = args.get("filePath") or args.get("path") or args.get("pattern") or ""
        return f"{name} {target}"
    if name == "bash":
        return f"bash {args.get('command', '')[:80]}"
    return short


def summarise_tool(name: str, args: dict, output: str, ok: bool) -> str:
    """One line saying what a tool call actually did."""
    short = short_tool_name(name)
    first = next((l.strip() for l in output.splitlines() if l.strip()), "")
    if not ok:
        return first[:140] or "failed"

    if short == "run_algorithm":
        alg = args.get("algorithm", "?")
        made = [l for l in output.splitlines() if l.strip().startswith("verified ")]
        if made:
            bits = made[0].split(":", 1)[-1].strip()
            path, _, detail = bits.partition(" (")
            summary = Path(path.strip()).name
            if "—" in detail:
                summary += " — " + detail.split("—", 1)[1].strip()
            return f"{alg} → {summary}"
        return f"{alg} → " + (first.replace("OK: ", "").replace(" completed.", "") or "done")
    if short == "list_algorithms":
        return first.replace(" match(es) for", " matches for")
    if short == "algorithm_help":
        return args.get("algorithm", first[:60])
    if short == "inspect_data":
        crs = next((l.split(":", 1)[1].strip() for l in output.splitlines() if l.strip().startswith("CRS:")), "")
        feats = next(
            (l.split("features:")[1].strip() for l in output.splitlines() if "features:" in l), ""
        )
        parts = [p for p in (f"{feats} features" if feats else "", crs) if p]
        return f"{Path(str(args.get('path', ''))).name}" + (" — " + ", ".join(parts) if parts else "")
    if short == "list_basemaps":
        return first
    if short == "add_basemap":
        return first.replace("OK: wrote ", "")
    if short in ("write_text_file", "read_text_file"):
        return first[:120]
    if short == "list_workspace":
        return f"{max(0, len(output.splitlines()) - 2)} files"
    if short == "open_in_qgis":
        return first[:120]
    if short == "delete_files":
        return first[:120]
    return first[:120]


def render_tool(part: dict, verbose: bool, console) -> None:
    name = part.get("tool") or "tool"
    state = part.get("state") or {}
    status = state.get("status")
    args = state.get("input") or {}
    if status in ("pending", "running"):
        console.busy(short_tool_name(name) + "…")
        return

    ok = status == "completed"
    console.mark_block("tool")
    output = state.get("output") or state.get("error") or ""
    if not isinstance(output, str):
        output = json.dumps(output, default=str)

    if not verbose:  # one line per call: what it was and what came of it
        console.line(
            ("▸ " if ok else "✗ ") + short_tool_name(name) + "  " + summarise_tool(name, args, output, ok),
            "cyan" if ok else "red",
        )
        return

    console.line(("▸ " if ok else "✗ ") + tool_headline(name, args), "cyan" if ok else "red")
    if args:
        for line in json.dumps(args, indent=2, default=str).splitlines()[:60]:
            console.line("    " + line, "dim")
    lines = [l for l in output.strip().splitlines() if l.strip()]
    for line in lines[:100]:
        console.line("    " + line, "dim" if ok else "yellow")
    if len(lines) > 100:
        console.line(f"    … {len(lines) - 100} more lines", "dim")
    console.line()


INLINE_MD_RE = re.compile(r"\*\*(.+?)\*\*|`([^`]+)`|(?<![\w*])\*([^*\n]+)\*(?![\w*])")


def strip_inline_md(text: str) -> str:
    return INLINE_MD_RE.sub(lambda m: m.group(1) or m.group(2) or m.group(3) or "", text)


def render_markdown(text: str, width: int = 100) -> list[tuple[str, str]]:
    """Replies go through as written.

    Inline **bold**, *italics* and `code` are styled by the renderer when the
    line is drawn; nothing else is transformed.
    """
    return [(line, "") for line in text.splitlines()]


def flush_thought(state: dict, console) -> None:
    """Collapse a stretch of reasoning into one 'thought' line the user can expand."""
    buf = state.pop("reasoning", None)
    if not buf:
        return
    text = "\n".join(buf).strip()
    seconds = max(0, int(time.time() - state.pop("reasoning_start", time.time())))
    tokens = max(1, len(text) // 4)
    header = f"◆ thought for {seconds}s · ~{fmt_tokens(tokens)} tokens"
    console.mark_block("thought")
    if hasattr(console, "show_thinking"):
        console.has_thinking = True
        console.line(header, "thought")
        for line in text.splitlines():
            console.line("    " + line, "thinking")
    else:
        console.line(header, "dim")
        if state.get("verbose"):
            for line in text.splitlines():
                console.line("    " + line, "dim")


def render_event(evt: dict, state: dict, verbose: bool, console) -> None:
    etype = evt.get("type")
    part = evt.get("part") or {}
    state["verbose"] = verbose
    if evt.get("sessionID"):
        state["session"] = evt["sessionID"]
    if etype in ("text", "tool_use", "step_finish", "error", "session_error"):
        flush_thought(state, console)

    if etype == "text":
        text = part.get("text") or ""
        if text.strip():
            console.idle()
            console.mark_block("reply")
            for body, style in render_markdown(text.strip(), console.width()):
                console.line(body, style)
            console.line()
    elif etype == "reasoning":
        text = (part.get("text") or "").strip()
        if not text:
            return
        buf = state.setdefault("reasoning", [])
        if not buf:
            state["reasoning_start"] = time.time()
        buf.append(text)
    elif etype == "tool_use":
        running = state.setdefault("running_tools", {})
        call_id = part.get("callID") or part.get("id")
        status = (part.get("state") or {}).get("status")
        if status in ("pending", "running"):
            running[call_id] = part
        else:
            running.pop(call_id, None)
        render_tool(part, verbose, console)
    elif etype == "step_start":
        console.busy("thinking")
    elif etype == "step_finish":
        tokens = part.get("tokens") or {}
        # Each step re-sends the whole conversation, so summing 'input' across
        # steps says nothing useful about size. Track context and output apart.
        cache_in = int((tokens.get("cache") or {}).get("read") or 0)
        state["ctx"] = max(state.get("ctx", 0), int(tokens.get("input") or 0) + cache_in)
        state["out"] = state.get("out", 0) + int(tokens.get("output") or 0)
        state["billed"] = state.get("billed", 0) + int(tokens.get("total") or 0)
        state["steps"] = state.get("steps", 0) + 1
        state["cached"] = state.get("cached", 0) + cache_in
    elif etype in ("error", "session_error"):
        console.idle()
        detail = json.dumps(evt.get("error") or part, default=str)
        console.line("error: " + detail[:1500], "red")
    elif verbose:
        console.line(f"[{etype}] {json.dumps(evt)[:400]}", "dim")


# --------------------------------------------------------------------------
# the agent
# --------------------------------------------------------------------------


SETUP_PROMPT = """
List my installed QGIS plugins and tell me, in three or four sentences, which of
them you can drive from here and which are GUI-only. If any installed plugin
provides Processing algorithms but is not loaded, load it. Do not run any
geoprocessing.
"""

APPROVAL_MODES = {
    "manual": "ask before every action the agent takes",
    "auto": "run the safe ones, ask before deleting or overwriting",
    "free": "run everything without asking",
}

ALWAYS_ASK = {"delete_files"}  # even on auto


class Approvals:
    """Answers the MCP server's approval questions over a unix socket."""

    def __init__(self, console, mode: str = "auto"):
        self.console = console
        self.mode = mode if mode in APPROVAL_MODES else "auto"
        self.session_allowed: set[str] = set()
        self.path = str(APP_HOME / f"approve-{os.getpid()}.sock")
        self._server = None

    def start(self) -> str:
        import socket
        import threading

        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        APP_HOME.mkdir(parents=True, exist_ok=True)
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(self.path)
        os.chmod(self.path, 0o600)
        self._server.listen(8)
        threading.Thread(target=self._serve, daemon=True).start()
        return self.path

    def stop(self) -> None:
        if self._server:
            self._server.close()
        try:
            os.unlink(self.path)
        except OSError:
            pass

    def _serve(self) -> None:
        import json as _json

        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            try:
                data = conn.recv(65536).decode()
                request = _json.loads(data or "{}")
                decision = self.decide(request.get("tool", ""), request.get("summary", ""))
                conn.sendall(_json.dumps({"decision": decision}).encode() + b"\n")
            except (OSError, ValueError):
                pass
            finally:
                conn.close()

    def decide(self, tool: str, summary: str) -> str:
        if self.mode == "free":
            return "allow"
        if tool in self.session_allowed:
            return "allow"
        if self.mode == "auto" and tool not in ALWAYS_ASK:
            return "allow"
        answer = self.console.approve(summary or tool, tool)
        if answer == "session":
            self.session_allowed.add(tool)
            return "allow"
        return "allow" if answer == "allow" else "deny"


class Agent:
    def __init__(self, workspace: Path, model: str, allow_bash: bool, verbose: bool, console):
        self.workspace = workspace
        self.model = model
        self.allow_bash = allow_bash
        self.verbose = verbose
        self.console = console
        self.session: str | None = None
        self.first_turn = True
        self.approval_socket = ""
        self.config_path = render_config(workspace, model, allow_bash)
        self.last_ctx = 0
        self.total_billed = 0
        self.ws_note = ""
        self.resumed = False
        self.effort = load_settings().get("effort", "low")  # shorter deliberation by default
        self._proc: subprocess.Popen | None = None
        self._cancelled = False
        self._cancel_quiet = False

    def refresh_config(self) -> None:
        self.config_path = render_config(self.workspace, self.model, self.allow_bash,
                                         self.approval_socket)

    def env(self) -> dict:
        env = dict(os.environ)
        env.update(secrets.environment())  # provider keys, process-local only
        env["OPENCODE_CONFIG"] = str(self.config_path)
        env["QGIS_AGENT_WORKSPACE"] = str(self.workspace)
        env["QGIS_AGENT_HOME"] = str(APP_HOME)
        return env

    def cancel(self, quiet: bool = False) -> None:
        """Stop the turn — including the MCP server and any qgis_process it started.

        opencode runs in its own process group; terminating just the leader left
        children (the MCP server, and whatever qgis_process it was running) alive,
        so the work carried on after the interrupt.
        """
        self._cancelled = True
        self._cancel_quiet = quiet
        proc = self._proc
        if not proc or proc.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            proc.terminate()
        try:
            proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()

    def preamble(self) -> str:
        """Concrete situational context injected once per session."""
        listing = []
        for p in scan_files(self.workspace, limit=60):
            try:
                listing.append(f"  {p.relative_to(self.workspace)} ({p.stat().st_size / 1024:.0f} KB)")
            except OSError:
                continue
        files = "\n".join(listing) if listing else "  (no files)"
        return (
            f"[session context]\nWorkspace: {self.workspace}\nFiles currently in the workspace:\n"
            f"{files}\n[end session context]\n\n"
        )

    def send(self, message: str) -> None:
        if self.first_turn:
            message = self.preamble() + message
            self.first_turn = False

        cmd = [
            "opencode", "run",
            "--format", "json",
            "--agent", "qgis",
            "--model", self.model,
            "--auto",
            "--thinking",
            "--dir", str(self.workspace),
        ]
        if self.effort and self.effort != "default":
            cmd += ["--variant", self.effort]
        if self.session:
            cmd += ["-s", self.session]
        cmd += ["--", message]

        state: dict = {"session": self.session}
        self._cancelled = False
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,  # never let opencode read our keystrokes
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self.env(),
            cwd=str(self.workspace),
            start_new_session=True,
        )
        self._proc = proc
        self.console.busy("thinking")
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                if not line.startswith("{"):
                    if self.verbose:
                        self.console.line(line[:400], "dim")
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                render_event(evt, state, self.verbose, self.console)
            proc.wait(timeout=30)
        except (KeyboardInterrupt, subprocess.TimeoutExpired):
            self.cancel()
        finally:
            self.console.idle()
            if proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            self._proc = None

        for part in (state.get("running_tools") or {}).values():
            args = (part.get("state") or {}).get("input") or {}
            self.console.line(
                "⚠ " + tool_headline(part.get("tool") or "tool", args) + "  — still running when the turn stopped",
                "yellow",
            )
        if self._cancelled and not self._cancel_quiet:
            self.console.line("interrupted — the session is kept, ask something else", "yellow")

        stderr = (proc.stderr.read() if proc.stderr else "") or ""
        if not self._cancelled and proc.returncode not in (0, None) and stderr.strip():
            self.console.line("opencode: " + stderr.strip()[:1200], "red")
        elif stderr.strip() and self.verbose:
            self.console.line(stderr.strip()[:1200], "dim")

        if state.get("session"):
            self.session = state["session"]
            settings = load_settings()
            if settings.get("last_session") != self.session:
                settings["last_session"] = self.session
                save_settings(settings)
        self.last_ctx = state.get("ctx", 0)
        self.total_billed += state.get("billed", 0)
        if state.get("billed"):
            cached = f" · {fmt_tokens(state['cached'])} cached" if state.get("cached") else ""
            self.console.line(
                f"  [context {fmt_tokens(state.get('ctx', 0))} · replies {fmt_tokens(state.get('out', 0))}"
                f" · {state.get('steps', 0)} steps → {fmt_tokens(state['billed'])} billed{cached}]",
                "dim",
            )


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------

COMMANDS = {
    "/help": "show this help",
    "/new": "start a fresh session (clears the agent's memory of this chat)",
    "/connect": "connect an API key — OpenAI, Claude, a custom endpoint or a local model",
    "/providers": "list connected providers (never shows the keys)",
    "/disconnect": "remove a provider and delete its stored key",
    "/model": "show or set the model, e.g. /model dsf",
    "/models": "list models available on your opencode subscription",
    "/move": "browse for a new workspace directory (arrow keys)",
    "/ws": "show the workspace, or set it by path: /ws ~/data/project",
    "/ls": "list files in the workspace",
    "/open": "open a workspace file in QGIS Desktop, e.g. /open result.gpkg",
    "/algos": "search QGIS algorithms locally without asking the model",
    "/tools": "list the QGIS tools exposed to the model",
    "/plugin": "connect and verify every installed QGIS plugin (re-run after installing one)",
    "/clean": "delete the workspace's _intermediate/ scratch files",
    "/env": "show QGIS/opencode diagnostics",
    "/verbose": "toggle verbose output (raw events, full tool output, reasoning)",
    "/cost": "token usage so far in this run",
    "/select": "copy a whole message without the mouse (Ctrl-V; ↑↓ choose, y copy)",
    "/copy": "copy the agent's last reply to the clipboard",
    "/thinking": "show or hide the model's reasoning (or click a 'thought' line)",
    "/effort": "how hard the model thinks: minimal|low|medium|high|max|default",
    "/mode": "approval mode: manual (ask every time), auto (default), free (never ask)",
    "/resume": "print the command that resumes this session elsewhere",
    "/clear": "clear the screen",
    "/quit": "exit (also: /exit, Ctrl-C, Ctrl-D)",
}

SPATIAL_SUFFIXES = {
    ".gpkg", ".shp", ".geojson", ".json", ".tif", ".tiff", ".csv", ".qgs", ".qgz",
    ".kml", ".gml", ".vrt", ".las", ".laz", ".fgb", ".parquet", ".asc", ".nc",
}


BROAD_DIRS = {Path.home(), Path("/"), Path("/Users"), Path("/Applications"), Path("/tmp")}

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache", "Library"}


def choose_workspace(flag: str | None) -> tuple[Path, str]:
    """Where the agent works: the flag, then $QGIS_AGENT_WORKSPACE, then the
    directory you launched from, then ~/qgis-agent-workspace as a fallback."""
    for candidate in (flag, os.environ.get("QGIS_AGENT_WORKSPACE")):
        if candidate:
            return Path(os.path.expanduser(candidate)).resolve(), ""

    cwd = Path.cwd().resolve()
    if os.access(cwd, os.W_OK):
        note = ""
        if cwd in BROAD_DIRS:
            note = f"workspace is {cwd} — the agent may read and write anywhere below it"
        return cwd, note

    fallback = Path(qc.DEFAULT_WORKSPACE).expanduser().resolve()
    return fallback, f"{cwd} is not writable — using {fallback} instead"


def scan_files(root: Path, limit: int = 60, max_depth: int = 3) -> list[Path]:
    """Bounded walk — launching in a huge directory must not stall the app."""
    found: list[Path] = []
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        dirnames[:] = (
            [] if depth >= max_depth
            else sorted(d for d in dirnames if not d.startswith(".") and d not in SKIP_DIRS)
        )
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            found.append(Path(dirpath) / name)
            if len(found) >= limit:
                return found
    return found


def banner(agent: Agent, versions: dict, algo_count: int, console) -> None:
    w = min(console.width(), 110)
    inner = w - 4
    rows = [
        ("bold", "QGIS Agent"),
        ("dim", f"QGIS {versions.get('qgis', '?')} · {algo_count} algorithms · {agent.model}"),
        ("dim", f"workspace: {agent.workspace}"),
    ]
    console.line("╭" + "─" * (w - 2) + "╮", "cyan")
    for style, text in rows:
        text = unicodedata.normalize("NFC", text)
        if len(text) > inner:
            text = text[: inner - 1] + "…"
        console.line("│ " + text + " " * (inner - len(text)) + " │", style if style != "dim" else "dim")
    console.line("╰" + "─" * (w - 2) + "╯", "cyan")
    console.line("Ask for geoprocessing in plain language. /help for commands.", "dim")
    if getattr(agent, "resumed", False) and agent.session:
        console.line(f"resumed session {agent.session}", "green")
    if getattr(agent, "ws_note", ""):
        console.line("! " + agent.ws_note, "yellow")
    console.line()


def apply_workspace(agent: Agent, new: Path) -> None:
    """Point the agent at a different workspace and start a clean session."""
    new = new.expanduser().resolve()
    try:
        new.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        say(f"  cannot use {new}: {exc}", "red")
        return
    if not os.access(new, os.W_OK):
        say(f"  {new} is not writable — pick another folder", "red")
        return

    agent.workspace = new
    os.environ["QGIS_AGENT_WORKSPACE"] = str(new)
    agent.refresh_config()
    agent.session = None
    agent.first_turn = True
    spatial = [p for p in new.iterdir() if p.is_file() and p.suffix.lower() in SPATIAL_SUFFIXES]
    say(f"  workspace: {new}", "green")
    say(f"  {len(spatial)} spatial file(s) here · new session started", "dim")


def cmd_env(agent: Agent) -> None:
    install = qc.find_install()
    versions = qc.version_info(install=install)
    say("─── environment " + "─" * 40, "dim")
    for k, v in [
        ("qgis_process", install["process"]),
        ("QGIS", versions.get("qgis")),
        ("GDAL / PROJ / GEOS", f"{versions.get('gdal')} / {versions.get('proj')} / {versions.get('geos')}"),
        ("PROJ_DATA", install.get("proj_data")),
        ("GDAL_DATA", install.get("gdal_data")),
        ("workspace", agent.workspace),
        ("model", agent.model),
        ("session", agent.session or "(new)"),
        ("opencode config", agent.config_path),
        ("system prompt", agent.config_path.parent / "system-prompt.md"),
        ("bash tool", "enabled" if agent.allow_bash else "disabled"),
    ]:
        say(f"  {k:<20} {v}")


def connect_provider(agent: Agent, console, arg: str = "") -> None:
    """Walk the user through adding a provider, storing the key in the keychain."""
    catalogue = list(secrets.KNOWN_PROVIDERS.items())
    labels = [f"{meta['name']:<22} key from {meta['hint']}" for _, meta in catalogue]
    endpoints = list(secrets.ENDPOINT_PRESETS.items())
    labels += [f"{meta['name']:<22} {meta['base_url']}" for _, meta in endpoints]
    labels += [f"{meta['name']:<22} {meta['base_url']}" for meta in secrets.LOCAL_PRESETS.values()]
    labels.append("Custom OpenAI-compatible endpoint (any host or local server)")

    if arg and arg.lower() in secrets.KNOWN_PROVIDERS:
        pick = [pid for pid, _ in catalogue].index(arg.lower())
    else:
        say("Connect a model provider:", "bold")
        pick = console.choose("Which provider?", labels)
    if pick < 0:
        say("  cancelled", "dim")
        return

    endpoints_start = len(catalogue)
    locals_start = endpoints_start + len(endpoints)
    if pick < endpoints_start:                                # a known cloud provider
        provider, meta = catalogue[pick]
        key = console.ask(f"Paste your {meta['name']} API key:", secret=True)
        if not key:
            say("  cancelled — nothing stored", "dim")
            return
        where = secrets.connect(provider, secret=key)
        say(f"  {meta['name']} connected — key stored in the {where}", "green")
    elif pick < locals_start:                                  # a vendor endpoint
        provider, meta = endpoints[pick - endpoints_start]
        base = console.ask(f"Base URL [{meta['base_url']}]:") or meta["base_url"]
        models = console.ask(f"Model name(s), comma separated [{meta['example_model']}]:") or meta["example_model"]
        key = console.ask("API key:", secret=True)
        where = secrets.connect(provider, secret=key or None, base_url=base,
                                models=[m.strip() for m in models.split(",") if m.strip()],
                                display=meta["name"])
        say(f"  {meta['name']} connected at {base}" + (f" — key stored in the {where}" if key else ""), "green")
    elif pick < locals_start + len(secrets.LOCAL_PRESETS):     # a local runtime
        provider = list(secrets.LOCAL_PRESETS)[pick - locals_start]
        meta = secrets.LOCAL_PRESETS[provider]
        base = console.ask(f"Base URL [{meta['base_url']}]:") or meta["base_url"]
        models = console.ask(f"Model name(s), comma separated [{meta['example_model']}]:") or meta["example_model"]
        secrets.connect(provider, base_url=base, models=[m.strip() for m in models.split(",") if m.strip()],
                        display=meta["name"])
        say(f"  {meta['name']} connected at {base} — no key needed", "green")
    else:                                                      # anything else
        provider = console.ask("Short id for this provider (letters and digits):").lower()
        if not provider:
            say("  cancelled", "dim")
            return
        base = console.ask("Base URL (e.g. https://api.example.com/v1):")
        if not base:
            say("  cancelled — a base URL is required", "yellow")
            return
        models = console.ask("Model name(s), comma separated:")
        key = console.ask("API key (leave blank if the endpoint needs none):", secret=True)
        where = secrets.connect(provider, secret=key or None, base_url=base,
                                models=[m.strip() for m in models.split(",") if m.strip()],
                                display=provider)
        say(f"  {provider} connected at {base}" + (f" — key stored in the {where}" if key else ""), "green")

    agent.refresh_config()
    available_models(refresh=True)
    say("  run /models to see what it offers, then /model <name> to use it", "dim")


def setup_plugins(agent: Agent) -> None:
    """Load every installed Processing plugin, re-index, and tell the model about it."""
    say("checking installed plugins…", "dim")
    try:
        installed = qc.installed_plugins()
    except Exception as exc:
        say(f"  could not scan plugins: {exc}", "red")
        return

    before = {
        pid: len(prov.get("algorithms") or {})
        for pid, prov in (qc.algorithm_catalogue().get("providers") or {}).items()
    }

    results: list[tuple[str, str]] = []
    for plugin in installed:
        label = f"{plugin.get('name', plugin['id'])} v{plugin.get('version', '?')}"
        if not plugin["processing"]:
            results.append((label, "GUI only — no Processing algorithms"))
            continue
        rc, out, err = qc.run_process(["plugins", "enable", plugin["id"]])
        results.append((label, "loaded" if rc == 0 else f"could not load: {(err or out).strip()[:80]}"))

    catalogue = qc.algorithm_catalogue(refresh=True)
    after = {
        pid: len(prov.get("algorithms") or {})
        for pid, prov in (catalogue.get("providers") or {}).items()
    }

    for label, status in results:
        say(f"  {label:<34} {status}")

    say("")
    say("  algorithm providers now active:", "dim")
    for pid in sorted(after):
        if not after[pid]:
            continue
        delta = after[pid] - before.get(pid, 0)
        say(f"    {pid:<16} {after[pid]:>4} algorithms" + (f"  (+{delta} new)" if delta > 0 else ""))

    try:
        basemaps = qc.basemap_catalogue()
        if basemaps:
            provs = sorted({b['provider'] for b in basemaps})
            say(f"    basemaps         {len(basemaps):>4} from {len(provs)} providers "
                f"({', '.join(provs[:5])}{'…' if len(provs) > 5 else ''})")
    except Exception:
        pass

    report = {
        "checked": dt.datetime.now().isoformat(timespec="seconds"),
        "plugins": [{"id": p["id"], "name": p.get("name"), "processing": p["processing"]} for p in installed],
        "providers": {k: v for k, v in after.items() if v},
    }
    (APP_HOME / "plugins.json").write_text(json.dumps(report, indent=2))

    agent.refresh_config()  # rewrites the system prompt with what is now available
    agent.session = None
    agent.first_turn = True
    say("")
    say(f"  {fmt_tokens(sum(after.values()))} algorithms indexed · the agent has been briefed "
        "· new session started", "green")


def handle_command(line: str, agent: Agent, console) -> bool:
    """Returns False when the app should exit."""
    parts = line.strip().split(maxsplit=1)
    cmd = parts[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/quit", "/exit", "/q"):
        return False
    if cmd == "/help":
        say("─── commands " + "─" * 43, "dim")
        for name, desc in COMMANDS.items():
            say(f"  {name:<22} {desc}")
        say(f"  {'\\ at line end':<22} continue on the next line")
    elif cmd == "/new":
        agent.session = None
        agent.first_turn = True
        say("  started a new session", "dim")
    elif cmd == "/connect":
        connect_provider(agent, console, arg)
    elif cmd == "/providers":
        rows = secrets.status()
        if not rows:
            say("  nothing connected — /connect adds a provider", "dim")
        for row in rows:
            extra = f"  {row['base_url']}" if row["base_url"] else ""
            say(f"  {row['provider']:<14} {row['name']:<26} key: {row['key']}{extra}")
            if row["models"]:
                say(f"  {'':<14} models: {', '.join(row['models'])}", "dim")
        say("  keys live in the macOS keychain and are passed only to the model process", "dim")
    elif cmd == "/disconnect":
        target = arg or ""
        if not target:
            rows = secrets.status()
            if not rows:
                say("  nothing connected", "dim")
                return True
            pick = console.choose("Disconnect which?", [f"{r['provider']} ({r['name']})" for r in rows])
            if pick < 0:
                say("  cancelled", "dim")
                return True
            target = rows[pick]["provider"]
        if secrets.disconnect(target):
            agent.refresh_config()
            say(f"  disconnected {target} and deleted its stored key", "green")
        else:
            say(f"  {target} is not connected", "yellow")
    elif cmd == "/models":
        provider = None
        for m in available_models(refresh=True):
            head, name = m.split("/", 1)
            if head != provider:
                provider = head
                say(f"  {provider}", "dim")
            say(f"    {name}" + ("   ← current" if m == agent.model else ""))
        say("  set one with /model <name> — prefix optional, abbreviations fine", "dim")
    elif cmd == "/model":
        if not arg:
            say(f"  model: {agent.model}")
        else:
            match, candidates = resolve_model(arg)
            if match is None and candidates:
                say(f"  {arg!r} matches several models — be more specific:", "yellow")
                for m in candidates:
                    say(f"    {m}")
            elif match is None:
                say(f"  no model matches {arg!r}. /models lists what you have.", "red")
            else:
                agent.model = match
                agent.refresh_config()
                settings = load_settings()
                settings["model"] = match
                save_settings(settings)
                extra = f"  ({arg} → {match})" if _norm(arg) != _norm(match) else ""
                say(f"  model set to {match} (saved){extra}", "green")
    elif cmd == "/ws":
        if not arg:
            say(f"  workspace: {agent.workspace}")
            say("  /move browses for a different one", "dim")
        else:
            apply_workspace(agent, Path(os.path.expanduser(arg)))
    elif cmd == "/move":
        start = Path(os.path.expanduser(arg)) if arg else agent.workspace
        if not start.is_dir():
            start = agent.workspace
        if hasattr(console, "browse"):
            chosen = console.browse(start)
        else:
            import qgis_browser

            chosen = qgis_browser.pick_directory(start)
        if chosen is None:
            say("  cancelled — workspace unchanged", "dim")
        elif chosen.resolve() == agent.workspace:
            say(f"  already working in {agent.workspace}", "dim")
        else:
            apply_workspace(agent, chosen)
    elif cmd == "/ls":
        root = agent.workspace
        files = scan_files(root, limit=200)
        for p in files:
            say(f"  {p.relative_to(root)}  {p.stat().st_size / 1024:.0f} KB")
        if not files:
            say(f"  {root} is empty — copy data in, or ask the agent to create some", "dim")
        elif len(files) >= 200:
            say("  … more (listing capped at 200)", "dim")
    elif cmd == "/open":
        if not arg:
            say("  usage: /open <file>", "yellow")
        else:
            target = Path(os.path.expanduser(arg))
            if not target.is_absolute():
                target = agent.workspace / arg
            if not target.exists():
                say(f"  {target} not found", "red")
            else:
                install = qc.find_install()
                app = install.get("app")
                cmdline = (
                    ["open", "-a", str(app), str(target)]
                    if sys.platform == "darwin" and app
                    else [str(install["process"].parent / "qgis"), str(target)]
                )
                subprocess.Popen(cmdline, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                say(f"  opening {target} in QGIS Desktop", "green")
    elif cmd == "/algos":
        if not arg:
            say("  usage: /algos <keywords>", "yellow")
        else:
            hits = qc.search_algorithms(arg, limit=25)
            if not hits:
                say(f"  no algorithms matched {arg!r}", "dim")
            for r in hits:
                say(f"  {r['id']:<46} {r['name']}", "cyan")
                if r["description"]:
                    say(f"  {'':<46} {r['description'][:70]}", "dim")
    elif cmd == "/tools":
        import qgis_mcp_server as srv

        for t in srv.TOOL_DEFS:
            label = "qgis_" + t["name"]
            say(f"  {label:<32} {t['description'][:70]}", "cyan")
    elif cmd in ("/plugin", "/plugins"):
        setup_plugins(agent)
    elif cmd == "/clean":
        scratch = agent.workspace / "_intermediate"
        files = sorted(p for p in scratch.rglob("*") if p.is_file()) if scratch.exists() else []
        if not files:
            say("  nothing to clean", "dim")
        else:
            total = sum(p.stat().st_size for p in files) / 1024
            if console.confirm(f"delete {len(files)} intermediate files ({total:.0f} KB)?"):
                shutil.rmtree(scratch)
                say(f"  removed {scratch}", "green")
            else:
                say("  kept", "dim")
    elif cmd == "/cost":
        say(f"  last turn context: {fmt_tokens(agent.last_ctx)} tokens")
        say(f"  billed this run:   {fmt_tokens(agent.total_billed)} tokens")
    elif cmd == "/thinking":
        if hasattr(console, "toggle_thinking"):
            console.toggle_thinking()
        else:
            agent.verbose = not agent.verbose
            say(f"  reasoning {'shown' if agent.verbose else 'hidden'}", "dim")
    elif cmd == "/select":
        if hasattr(console, "enter_select"):
            console.enter_select()
        else:
            say("  select mode needs the full-screen UI (not --plain)", "yellow")
    elif cmd == "/copy":
        if not hasattr(console, "blocks"):
            say("  in --plain mode use your terminal's own selection", "yellow")
        else:
            console._drain()
            target = next(
                (i for i in range(len(console.blocks) - 1, -1, -1)
                 if console.blocks[i]["kind"] == "reply"), None
            )
            if target is None:
                say("  no reply to copy yet", "dim")
            else:
                keep, console.select_idx = console.select_idx, target
                console.copy_selection()
                console.select_idx = keep
                say(f"  {console.notice}", "green")
    elif cmd == "/mode":
        approvals = getattr(agent, "approvals", None)
        if not approvals:
            say("  approvals are only available in the full-screen app", "yellow")
        elif not arg:
            say(f"  mode: {approvals.mode}")
            for name, meaning in APPROVAL_MODES.items():
                say(f"    {name:<7} {meaning}", "dim")
        elif arg.lower() not in APPROVAL_MODES:
            say(f"  pick one of: {', '.join(APPROVAL_MODES)}", "yellow")
        else:
            approvals.mode = arg.lower()
            approvals.session_allowed.clear()
            settings = load_settings()
            settings["approval_mode"] = approvals.mode
            save_settings(settings)
            say(f"  approval mode: {approvals.mode} — {APPROVAL_MODES[approvals.mode]} (saved)", "green")
    elif cmd == "/effort":
        levels = ("minimal", "low", "medium", "high", "max", "default")
        if not arg:
            say(f"  effort: {agent.effort}   (options: {', '.join(levels)})")
        elif arg.lower() not in levels:
            say(f"  pick one of: {', '.join(levels)}", "yellow")
        else:
            agent.effort = arg.lower()
            settings = load_settings()
            settings["effort"] = agent.effort
            save_settings(settings)
            say(f"  effort set to {agent.effort} (saved)", "green")
    elif cmd == "/resume":
        if agent.session:
            say("  resume this session with:", "dim")
            say(f"  qgis session {agent.session}", "cyan")
        else:
            say("  nothing to resume yet — ask something first", "dim")
    elif cmd == "/env":
        cmd_env(agent)
    elif cmd == "/verbose":
        agent.verbose = not agent.verbose
        say(f"  verbose {'on' if agent.verbose else 'off'}", "dim")
    elif cmd == "/clear":
        if hasattr(console, "raw"):
            console.raw.clear()
            console._wrapped = None
        else:
            os.system("clear")
    else:
        say(f"  unknown command {cmd} — /help for the list", "yellow")
    return True


# --------------------------------------------------------------------------
# front-ends
# --------------------------------------------------------------------------


class App:
    """Wires the curses UI to the agent, keeping model work off the UI thread."""

    def __init__(self, ui: CursesUI, agent: Agent, versions: dict, algo_count: int):
        self.ui = ui
        self.agent = agent
        self.versions = versions
        self.algo_count = algo_count
        self.steer: str | None = None
        self.worker: threading.Thread | None = None
        ui.on_submit = self.on_submit
        ui.on_interrupt = agent.cancel

    def status(self) -> None:
        ctx = f" · ctx {fmt_tokens(self.agent.last_ctx)}" if self.agent.last_ctx else ""
        self.ui.status = f"{self.agent.model} · {self.agent.workspace.name}{ctx}"

    def setup(self) -> None:
        banner(self.agent, self.versions, self.algo_count, self.ui)
        self.status()
        self.ui.draw()
        if not load_settings().get("setup_done"):
            self.first_run()

    def first_run(self) -> None:
        """Once per installation: connect a model, then survey the QGIS plugins."""
        ui = self.ui
        ui.line("First run — two things to set up.", "bold")
        ui.line()

        if not secrets.status():
            ui.line("1. A model. Without one the agent cannot do anything.", "")
            if ui.confirm("Connect a provider now?"):
                connect_provider(self.agent, ui)
            else:
                ui.line("  skipped — run /connect when you are ready", "dim")
        else:
            ui.line("1. Model provider: already connected.", "dim")

        ui.line()
        ui.line("2. Your QGIS plugins. I can look at what you have installed, load the", "")
        ui.line("   ones that provide Processing algorithms, and write what it finds into", "")
        ui.line("   the agent's briefing so it knows what is available on this machine.", "")
        ui.line()
        ui.line("   It will send this to the model:", "dim")
        for line in SETUP_PROMPT.strip().splitlines():
            ui.line(f"     {line}", "dim")
        ui.line()
        if ui.confirm("Run that now?"):
            setup_plugins(self.agent)
            self.on_submit(SETUP_PROMPT.strip())
        else:
            ui.line("  skipped — /plugin runs it later", "dim")

        settings = load_settings()
        settings["setup_done"] = True
        save_settings(settings)
        ui.line()
        ui.line("Setup done. Ask for geoprocessing whenever you are ready.", "green")

    def busy(self) -> bool:
        return bool(self.worker and self.worker.is_alive())

    SAFE_WHILE_BUSY = {"/thinking", "/cost", "/verbose", "/clear", "/help", "/ls", "/resume", "/env"}

    def on_submit(self, text: str) -> None:
        self.ui.mark_block("you")
        self.ui.line("qgis ❯ " + text, "magenta")
        if text.startswith("/"):
            if self.busy() and text.split()[0].lower() not in self.SAFE_WHILE_BUSY:
                self.ui.line("  that command has to wait until the turn finishes", "yellow")
                return
            if not handle_command(text, self.agent, self.ui):
                self.ui.quit = True
            self.status()
            return
        if self.busy():
            # a new instruction takes over: stop the current turn and act on it
            self.steer = text
            self.ui.line("  interrupting — switching to this instead", "yellow")
            self.agent.cancel(quiet=True)
            return
        self.worker = threading.Thread(target=self._run, args=(text,), daemon=True)
        self.worker.start()

    def _run(self, text: str) -> None:
        while True:
            try:
                self.agent.send(text)
            except Exception as exc:  # keep the UI alive
                self.ui.idle()
                self.ui.line(f"error: {exc}", "red")
            self.status()
            follow = self.steer
            self.steer = None
            if not follow:
                return
            self.ui.mark_block("you")
            text = (
                "(The user interrupted you mid-task with a new instruction. Abandon what you "
                "were doing unless it still helps, keep anything already produced, and do this "
                "instead.)\n\n" + follow
            )


def run_plain(agent: Agent, console: PlainConsole, versions: dict, algo_count: int) -> None:
    """Line-based mode: native scrollback, readline editing."""
    try:
        import readline

        APP_HOME.mkdir(parents=True, exist_ok=True)
        try:
            readline.read_history_file(HISTORY_PATH)
        except OSError:
            pass
        readline.set_history_length(2000)

        def completer(text: str, idx: int):
            buf = readline.get_line_buffer()
            if buf.startswith("/") and " " not in buf:
                opts = [c for c in COMMANDS if c.startswith(text)]
            else:
                try:
                    opts = [p.name for p in agent.workspace.iterdir() if p.name.startswith(text)]
                except OSError:
                    opts = []
            return opts[idx] if idx < len(opts) else None

        readline.set_completer(completer)
        readline.parse_and_bind("tab: complete")
        import atexit

        atexit.register(lambda: _save_history(readline))
    except ImportError:
        pass

    banner(agent, versions, algo_count, console)
    while True:
        try:
            line = input("\033[1;35mqgis ❯ \033[0m" if console.use_color else "qgis > ")
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            print()
            break
        line = line.strip()
        if not line:
            continue
        while line.endswith("\\"):
            try:
                line = line[:-1] + "\n" + input("  … ")
            except (EOFError, KeyboardInterrupt):
                break
        if line.startswith("/"):
            if not handle_command(line, agent, console):
                break
            continue
        print()
        try:
            agent.send(line)
        except KeyboardInterrupt:
            console.idle()
            console.line("interrupted", "yellow")
    farewell(agent)


def farewell(agent: Agent) -> None:
    """Closing line — the resume command is on its own line so it copies cleanly."""
    if agent.total_billed:
        print(f"{fmt_tokens(agent.total_billed)} tokens billed this run · resume with:")
    elif agent.session:
        print("resume with:")
    if agent.session:
        print(f"qgis session {agent.session}")


def _save_history(readline_mod) -> None:
    try:
        readline_mod.write_history_file(HISTORY_PATH)
    except OSError:
        pass


def preflight(workspace: Path) -> dict:
    problems = []
    if not shutil.which("opencode"):
        problems.append("opencode CLI not found on PATH. Install it: brew install sst/tap/opencode")
    auth = Path.home() / ".local" / "share" / "opencode" / "auth.json"
    try:
        providers = list(json.loads(auth.read_text()).keys()) if auth.exists() else []
    except (json.JSONDecodeError, OSError):
        providers = []
    if not providers:
        problems.append("No opencode credentials found. Run: opencode auth login")

    try:
        install = qc.find_install()
    except qc.QgisNotFound as exc:
        print(exc)
        sys.exit(1)

    for p in problems:
        print("! " + p)
    if problems:
        print()
    workspace.mkdir(parents=True, exist_ok=True)
    return install


def main() -> None:
    global CONSOLE

    ap = argparse.ArgumentParser(
        prog="qgis-agent", description="Prompt an LLM to run QGIS geoprocessing for you."
    )
    ap.add_argument("-w", "--workspace", help="data/output directory (default ~/qgis-agent-workspace)")
    ap.add_argument("-m", "--model", help="provider/model, or an abbreviation like dsf")
    ap.add_argument("--allow-bash", action="store_true", help="let the model run shell commands too")
    ap.add_argument("--verbose", action="store_true", help="show raw events and full tool output")
    ap.add_argument("--refresh", action="store_true", help="rebuild the cached algorithm catalogue")
    ap.add_argument("--plain", action="store_true", help="line-by-line mode with native scrollback")
    ap.add_argument("-s", "--session", help="resume a session id (also: qgis session ses_...)")
    ap.add_argument("-c", "--continue", dest="continue_last", action="store_true",
                    help="resume the most recent session")
    ap.add_argument("prompt", nargs="*", help="run a single prompt non-interactively and exit")
    args = ap.parse_args()

    settings = load_settings()

    # "qgis session ses_abc123" — the form printed on exit, pasted straight back
    resume = args.session
    if len(args.prompt) >= 2 and args.prompt[0].lower() in ("session", "resume"):
        resume = args.prompt[1]
        args.prompt = args.prompt[2:]
    elif len(args.prompt) == 1 and args.prompt[0].startswith("ses_"):
        resume = args.prompt[0]
        args.prompt = []
    if resume is not None and args.session is None and not re.fullmatch(r"ses_[A-Za-z0-9]+", resume or ""):
        print(f"not a session id: {resume!r} — expected something like ses_ff58...")
        sys.exit(1)
    if args.continue_last and not resume:
        resume = settings.get("last_session")
        if not resume:
            print("no previous session to continue")
            sys.exit(1)

    workspace, ws_note = choose_workspace(args.workspace)
    os.environ["QGIS_AGENT_WORKSPACE"] = str(workspace)
    workspace = qc.workspace_root()

    install = preflight(workspace)
    if args.refresh:
        print("rebuilding algorithm catalogue…")
        qc.algorithm_catalogue(refresh=True, install=install)

    if args.model:
        model, candidates = resolve_model(args.model)
        if model is None:
            print(f"no model matches {args.model!r}" + (
                "; did you mean " + ", ".join(candidates) + "?" if candidates else ""
            ))
            sys.exit(1)
    else:
        model = pick_model(settings)

    catalogue = qc.algorithm_catalogue(install=install)
    versions = qc.version_info(install=install)
    algo_count = len(qc.flat_algorithms(catalogue))

    def build_agent(console):
        agent = Agent(workspace, model, args.allow_bash, args.verbose, console)
        agent.ws_note = ws_note
        if resume:
            agent.session = resume
            agent.resumed = True
        return agent

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    if args.prompt or args.plain or not interactive:
        console = PlainConsole()
        CONSOLE = console
        agent = build_agent(console)
        if args.prompt:
            agent.send(" ".join(args.prompt))
            farewell(agent)
            return
        run_plain(agent, console, versions, algo_count)
        return

    ui = CursesUI(args.verbose)
    CONSOLE = ui
    agent = build_agent(ui)
    agent.approvals = Approvals(ui, settings.get("approval_mode", "auto"))
    agent.approval_socket = agent.approvals.start()
    agent.refresh_config()
    app = App(ui, agent, versions, algo_count)
    try:
        ui.run(app.setup)
    finally:
        agent.approvals.stop()
    farewell(agent)


if __name__ == "__main__":
    main()
