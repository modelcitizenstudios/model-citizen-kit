"""Producer config. Every key has a default; override in a TOML file.

Path: --config, else $PRODUCER_CONFIG, else ./producer.toml if it exists.
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


@dataclass
class Config:
    # connection
    host: str = "127.0.0.1"
    port: int = 4455
    timeout_s: float = 3.0
    # password sources, first hit wins (see secrets.py). The password itself never lives here.
    password_env: str = "OBS_WS_PASSWORD"
    keychain_service: str = "model-citizen-producer"
    keychain_account: str = "obs-websocket"
    password_from_obs_config: bool = False  # opt-in: read OBS's own local websocket config.json

    # audio
    mic_input: str = "Mic/Aux"
    game_input: str | None = "Desktop Audio"  # "" disables the game-below-mic check
    protected_inputs: list[str] = field(default_factory=list)  # always includes mic_input
    mic_pass_min_db: float = -20.0
    mic_pass_max_db: float = -6.0
    mic_quiet_db: float = -30.0
    mic_silent_db: float = -60.0
    mic_clip_db: float = -1.0
    mic_fader_warn_db: float = -10.0
    game_max_fader_db: float = -6.0

    # video / scenes / disk
    min_height: int = 1080
    fps: int | None = None
    required_scenes: list[str] = field(default_factory=list)
    allowed_scenes: list[str] = field(default_factory=list)  # scene_switch targets; empty = any existing scene
    min_free_gb: float = 40.0
    warn_free_gb: float = 20.0

    # health
    lag_warn_pct: float = 1.0
    lag_fail_pct: float = 5.0
    cpu_warn_pct: float = 85.0

    # write tools
    record_verify_s: float = 2.0          # after record_start, how long to watch the timecode move
    markers_dir: str | None = None        # sidecar markers.jsonl folder; default = OBS's record folder

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}"

    @property
    def protected(self) -> set[str]:
        return {self.mic_input, *self.protected_inputs}


def load(path: str | os.PathLike | None = None) -> Config:
    p = Path(path) if path else (Path(os.environ["PRODUCER_CONFIG"]) if os.environ.get("PRODUCER_CONFIG")
                                 else Path("producer.toml"))
    if not p.exists():
        if path:
            raise FileNotFoundError(p)
        return Config()
    raw = tomllib.loads(p.read_text())
    flat: dict = {}
    for k, v in raw.items():  # allow [obs] / [audio] / ... tables or flat keys
        if isinstance(v, dict):
            flat.update(v)
        else:
            flat[k] = v
    known = {f.name for f in fields(Config)}
    unknown = set(flat) - known
    if unknown:
        raise ValueError(f"unknown config keys in {p}: {', '.join(sorted(unknown))}")
    if flat.get("game_input") == "":
        flat["game_input"] = None
    return Config(**flat)
