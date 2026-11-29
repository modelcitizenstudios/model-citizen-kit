"""One entry point per tool. Each opens a short read-only connection and never raises to the caller."""
from __future__ import annotations

from . import secrets
from .checks import preflight as _preflight
from .config import Config
from .health import health as _health
from .obs import OBS, OBSError


def _client(cfg: Config, meters: bool = False) -> OBS:
    return OBS(cfg.url, lambda: secrets.password(cfg), read_only=True, protected=cfg.protected,
               meters=meters, timeout_s=cfg.timeout_s)


def _down(e: Exception, cfg: Config) -> dict:
    return {"connected": False, "error": str(e), "password_source": secrets.password_source(cfg)}


async def status(cfg: Config) -> dict:
    try:
        async with _client(cfg) as obs:
            stream = await obs.req("GetStreamStatus")
            rec = await obs.req("GetRecordStatus")
            scene = await obs.req("GetCurrentProgramScene")
            return {"connected": True, **obs.version,
                    "streaming": bool(stream.get("outputActive")),
                    "stream_timecode": stream.get("outputTimecode") if stream.get("outputActive") else None,
                    "recording": bool(rec.get("outputActive")), "record_paused": bool(rec.get("outputPaused")),
                    "record_timecode": rec.get("outputTimecode") if rec.get("outputActive") else None,
                    "scene": scene.get("currentProgramSceneName")}
    except OBSError as e:
        return _down(e, cfg)


async def preflight(cfg: Config, listen_seconds: float = 5.0, expect_recording: bool = False) -> dict:
    try:
        async with _client(cfg, meters=listen_seconds > 0) as obs:
            return (await _preflight(obs, cfg, listen_seconds, expect_recording)).to_dict()
    except OBSError as e:
        return {"ready": False, **_down(e, cfg),
                "checks": [{"id": "obs_connected", "status": "fail", "detail": str(e),
                            "fix": "Open OBS; enable Tools → WebSocket Server Settings; set the password (README)"}]}


async def health(cfg: Config, window_seconds: float = 5.0) -> dict:
    try:
        async with _client(cfg) as obs:
            return {"connected": True, **await _health(obs, cfg, window_seconds)}
    except OBSError as e:
        return {"status": "fail", **_down(e, cfg)}
