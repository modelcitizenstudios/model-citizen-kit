"""Where the OBS websocket password comes from. Never the repo, never a log line, never a tool result.

First hit wins:
  1. env var (Config.password_env, default OBS_WS_PASSWORD)
  2. macOS Keychain (Config.keychain_service / keychain_account)
     set it once:  security add-generic-password -U -s model-citizen-producer -a obs-websocket -w
     (nothing after -w: macOS prompts, so it never lands in shell history)
  3. only if password_from_obs_config = true: OBS's own local websocket config.json
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from .config import Config

OBS_WS_CONFIG = {
    "darwin": Path.home() / "Library/Application Support/obs-studio/plugin_config/obs-websocket/config.json",
    "linux": Path.home() / ".config/obs-studio/plugin_config/obs-websocket/config.json",
    "win32": Path(os.environ.get("APPDATA", "")) / "obs-studio/plugin_config/obs-websocket/config.json",
}


def _keychain(cfg: Config) -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", cfg.keychain_service,
                            "-a", cfg.keychain_account, "-w"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.rstrip("\n") or None


def _obs_config() -> str | None:
    p = OBS_WS_CONFIG.get(sys.platform)
    if p is None:
        return None
    try:
        return json.loads(p.read_text()).get("server_password") or None
    except (OSError, ValueError):
        return None


def password(cfg: Config) -> str | None:
    return (os.environ.get(cfg.password_env) or _keychain(cfg)
            or (_obs_config() if cfg.password_from_obs_config else None))


def password_source(cfg: Config) -> str:
    """Which source would be used: env | keychain | obs-config | missing. Never the value."""
    if os.environ.get(cfg.password_env):
        return "env"
    if _keychain(cfg):
        return "keychain"
    if cfg.password_from_obs_config and _obs_config():
        return "obs-config"
    return "missing"
