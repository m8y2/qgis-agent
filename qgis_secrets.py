"""Provider credentials: stored in the OS keychain, never in the repo.

On macOS keys live in the login keychain (`security`); elsewhere they fall back
to a 0600 file under ~/.qgis-agent. Either way the key only ever reaches the
model process through its environment — it is never written into a config file,
a log, or the transcript.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import qgis_common as qc

SERVICE = "qgis-agent"
PROVIDERS_FILE = qc.APP_HOME / "providers.json"
FALLBACK_FILE = qc.APP_HOME / "credentials.json"

# Providers opencode knows natively: give it the standard env var and it works.
KNOWN_PROVIDERS: dict[str, dict] = {
    "anthropic": {"name": "Anthropic (Claude)", "env": "ANTHROPIC_API_KEY",
                  "hint": "console.anthropic.com/settings/keys"},
    "opencode": {"name": "opencode Zen", "env": "OPENCODE_API_KEY",
                 "hint": "opencode.ai/auth — or run: opencode auth login"},
    "openai": {"name": "OpenAI", "env": "OPENAI_API_KEY",
               "hint": "platform.openai.com/api-keys"},
    "google": {"name": "Google (Gemini)", "env": "GEMINI_API_KEY",
               "hint": "aistudio.google.com/apikey"},
    "openrouter": {"name": "OpenRouter", "env": "OPENROUTER_API_KEY",
                   "hint": "openrouter.ai/keys"},
    "xai": {"name": "xAI (Grok)", "env": "XAI_API_KEY", "hint": "console.x.ai"},
    "groq": {"name": "Groq", "env": "GROQ_API_KEY", "hint": "console.groq.com/keys"},
    "mistral": {"name": "Mistral", "env": "MISTRAL_API_KEY", "hint": "console.mistral.ai/api-keys"},
    "deepseek": {"name": "DeepSeek", "env": "DEEPSEEK_API_KEY", "hint": "platform.deepseek.com"},
}

# Local runtimes speak the OpenAI API; no key needed by default.
# Endpoints that speak a vendor API directly, for gateways and proxies.
ENDPOINT_PRESETS: dict[str, dict] = {
    "anthropic-endpoint": {"name": "Anthropic API endpoint (custom base URL)",
                           "base_url": "https://api.anthropic.com/v1",
                           "example_model": "claude-sonnet-4-5"},
    "openai-endpoint": {"name": "OpenAI API endpoint (custom base URL)",
                        "base_url": "https://api.openai.com/v1",
                        "example_model": "gpt-4o"},
}

LOCAL_PRESETS: dict[str, dict] = {
    "ollama": {"name": "Ollama (local)", "base_url": "http://localhost:11434/v1",
               "example_model": "llama3.2"},
    "lmstudio": {"name": "LM Studio (local)", "base_url": "http://localhost:1234/v1",
                 "example_model": "local-model"},
    "llamacpp": {"name": "llama.cpp server (local)", "base_url": "http://localhost:8080/v1",
                 "example_model": "local-model"},
}


# --------------------------------------------------------------------------
# secret storage
# --------------------------------------------------------------------------


def _keychain_available() -> bool:
    return sys.platform == "darwin" and bool(_which("security"))


def _which(name: str) -> str | None:
    import shutil

    return shutil.which(name)


def set_secret(provider: str, secret: str) -> str:
    """Store a key. Returns a human-readable description of where it went."""
    if _keychain_available():
        proc = subprocess.run(
            ["security", "add-generic-password", "-U", "-s", SERVICE, "-a", provider,
             "-w", secret, "-D", "qgis-agent API key"],
            capture_output=True, text=True,
        )
        if proc.returncode == 0:
            return "macOS keychain"
    qc.APP_HOME.mkdir(parents=True, exist_ok=True)
    data = _read_fallback()
    data[provider] = secret
    FALLBACK_FILE.write_text(json.dumps(data, indent=2))
    os.chmod(FALLBACK_FILE, 0o600)
    return str(FALLBACK_FILE) + " (0600)"


def get_secret(provider: str) -> str | None:
    if _keychain_available():
        proc = subprocess.run(
            ["security", "find-generic-password", "-s", SERVICE, "-a", provider, "-w"],
            capture_output=True, text=True,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    return _read_fallback().get(provider)


def delete_secret(provider: str) -> None:
    if _keychain_available():
        subprocess.run(
            ["security", "delete-generic-password", "-s", SERVICE, "-a", provider],
            capture_output=True, text=True,
        )
    data = _read_fallback()
    if data.pop(provider, None) is not None:
        FALLBACK_FILE.write_text(json.dumps(data, indent=2))
        os.chmod(FALLBACK_FILE, 0o600)


def _read_fallback() -> dict:
    if not FALLBACK_FILE.exists():
        return {}
    try:
        return json.loads(FALLBACK_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


# --------------------------------------------------------------------------
# provider registry (no secrets in here)
# --------------------------------------------------------------------------


def load_providers() -> dict:
    if not PROVIDERS_FILE.exists():
        return {}
    try:
        return json.loads(PROVIDERS_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return {}


def save_providers(data: dict) -> None:
    qc.APP_HOME.mkdir(parents=True, exist_ok=True)
    PROVIDERS_FILE.write_text(json.dumps(data, indent=2))


def connect(provider: str, secret: str | None = None, base_url: str = "",
            models: list[str] | None = None, display: str = "") -> str:
    """Record a provider and stash its key. Returns where the key was stored."""
    entry: dict = {"kind": "builtin" if provider in KNOWN_PROVIDERS else "custom"}
    if base_url:
        entry["kind"] = "custom"
        entry["base_url"] = base_url
        entry["models"] = models or []
        entry["name"] = display or provider
    entry["has_key"] = bool(secret)

    where = set_secret(provider, secret) if secret else "no key needed"
    providers = load_providers()
    providers[provider] = entry
    save_providers(providers)
    return where


def disconnect(provider: str) -> bool:
    providers = load_providers()
    if provider not in providers:
        return False
    delete_secret(provider)
    providers.pop(provider)
    save_providers(providers)
    return True


def env_var_for(provider: str) -> str:
    known = KNOWN_PROVIDERS.get(provider)
    if known:
        return known["env"]
    safe = "".join(c if c.isalnum() else "_" for c in provider).upper()
    return f"QGIS_AGENT_KEY_{safe}"


def environment() -> dict:
    """Env vars carrying the stored keys, for the model subprocess only."""
    env: dict[str, str] = {}
    for provider, entry in load_providers().items():
        if not entry.get("has_key"):
            continue
        secret = get_secret(provider)
        if secret:
            env[env_var_for(provider)] = secret
    return env


def config_block() -> dict:
    """`provider` entries for opencode: custom endpoints and their models."""
    block: dict = {}
    for provider, entry in load_providers().items():
        if entry.get("kind") != "custom":
            continue  # built-ins work from the environment variable alone
        options: dict = {"baseURL": entry.get("base_url", "")}
        if entry.get("has_key"):
            options["apiKey"] = "{env:" + env_var_for(provider) + "}"
        block[provider] = {
            "npm": "@ai-sdk/openai-compatible",
            "name": entry.get("name", provider),
            "options": options,
            "models": {m: {"name": m} for m in entry.get("models", [])},
        }
    return block


def status() -> list[dict]:
    """What is connected, for display. Never includes the keys themselves."""
    rows = []
    for provider, entry in sorted(load_providers().items()):
        rows.append({
            "provider": provider,
            "name": entry.get("name") or KNOWN_PROVIDERS.get(provider, {}).get("name", provider),
            "kind": entry.get("kind", "builtin"),
            "base_url": entry.get("base_url", ""),
            "models": entry.get("models", []),
            "key": "stored" if (entry.get("has_key") and get_secret(provider)) else
                   ("missing!" if entry.get("has_key") else "none needed"),
        })
    return rows
